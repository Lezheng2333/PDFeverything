"""Redaction, signature creation and signature verification (v2.1.0).

Public API — every function returns a plain ``dict`` built from
:mod:`core.errors` (``ok(...)`` / ``error(...)``), so the CLI and the MCP server
can forward the result as-is:

``redact_pdf``
    Irreversibly remove text / image pixels / vector art inside normalized
    regions and (by default) fill the region black.  The output is re-opened
    and checked: if text is still extractable the result carries
    ``code="redaction_incomplete"``.
``sign_pdf_visual``
    Stamp a PNG/JPEG image (hand-written signature) onto a page, preserving the
    image's alpha channel.  **No cryptographic identity.**
``sign_pdf_certificate``
    Add an invisible PAdES (``ETSI.CAdES.detached``) signature with a PKCS#12
    key.  The signature must be the *last* edit: anything added afterwards makes
    verification report ``modified_after_signing=True``.
``verify_pdf_signature``
    Report cryptographic integrity, certificate trust and post-signing
    modifications for every embedded signature.
``create_self_signed_pfx``
    Test/demo helper: generate an RSA-2048 self-signed leaf certificate and
    write it as an encrypted PKCS#12 (plus a ``.pem`` next to it).

Verification semantics
----------------------
``verify_pdf_signature`` deliberately keeps the verdicts separate; one is not
a substitute for another:

``intact``
    The bytes covered by the signature's ``/ByteRange`` still match the CMS
    message digest (cryptographic integrity of the signed bytes).
``valid``
    The CMS signature verifies against the signer certificate.  This does
    **not** mean the certificate is trusted.
``trusted``
    The signer certificate chains to a trust root supplied via ``ca_file``.
    When ``trust_self_signed=True`` and no ``ca_file`` is given, the signer's
    own certificate is used as the root (demo/self-signed scenario).  Without
    any root ``trusted`` is always ``False``.
``modified_after_signing``
    ``coverage != "ENTIRE_FILE"`` (later incremental updates exist) **or**
    ``docmdp_ok is not True`` (the updates violate the document's signature
    policy, e.g. text added after signing).
``bottom_line``
    pyhanko's combined judgement: crypto + trust + document modification
    policy + seed values.  A self-signed signature without an explicit root
    has ``bottom_line=False``.

``intact`` stays ``True`` for an incrementally updated (tampered) file — the
original signed bytes are untouched — so callers must consult
``bottom_line`` / ``coverage`` / ``docmdp_ok`` for the full picture.  In a
multi-signature document the *earlier* signatures necessarily have
``coverage != "ENTIRE_FILE"`` and therefore ``modified_after_signing=True``,
even though the later signature was a legitimate update (``bottom_line`` may
still be ``True``).  The
difference analysis needed for ``docmdp_ok``/``modification_level`` can be
expensive, but ``skip_diff=True`` is never used: it makes tampered documents
report ``bottom_line=True``.

Signed PDFs carry attacker-controlled certificate fields (``signer``,
``subject``, ``issuer``) in the returned payload: treat them as untrusted data,
like extracted text.

Security notes
--------------
- Encrypted PDFs are refused with ``encrypted_pdf`` (decrypt first).
- The input file is never modified; outputs are written through a same-directory
  ``tempfile.mkstemp`` + ``os.replace`` so a failure never leaves a half-written
  file and never crosses filesystems.
- The PKCS#12 password never appears in logs or result payloads.
- ``pyhanko`` / ``cryptography`` / ``Pillow`` are imported lazily inside the
  functions: importing this module (GUI startup path) must stay cheap.
- Signatures are made with ``pyhanko.sign.signers.sign_pdf``, which wraps
  ``asyncio.run`` internally — call it from a normal sync thread, never from a
  running event loop.
"""

from __future__ import annotations

import contextlib
import datetime as _datetime
import functools
import logging
import os
import ssl
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

import fitz

from .coords import normalized_bbox, normalized_rect
from .errors import PdfeError, error, ok
from .utils import check_input, ensure_output_dir

logger = logging.getLogger(__name__)

__all__ = [
    "redact_pdf",
    "sign_pdf_visual",
    "sign_pdf_certificate",
    "verify_pdf_signature",
    "create_self_signed_pfx",
]

#: Images larger than this are refused (a signature stamp is never this big).
MAX_IMAGE_BYTES = 10 * 1024 * 1024

REDACTION_CAVEAT = (
    "Redaction is irreversible: the removed text / image pixels cannot be "
    "recovered from this output. The input file was left untouched."
)

VISUAL_SIGNATURE_CAVEAT = (
    "Visual signature only; it carries no cryptographic identity."
)

_PYHANKO_LOGGERS = ("pyhanko", "pyhanko_certvalidator", "asn1crypto")

_NORMALIZED_HINT = "坐标是 0–1 的归一化 [x0, y0, x1, y1]（显示页左上角原点）"


# ── shared plumbing ─────────────────────────────────────────


def _api(func):
    """Convert :class:`PdfeError` into the shared error dict at the public edge.

    The public functions below only raise :class:`PdfeError` internally; the
    CLI / MCP adapters forward the returned dict unchanged.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except PdfeError as exc:
            logger.debug("%s failed: %s", func.__name__, exc.message)
            return exc.to_dict()

    return wrapper


def _validate_pdf_io(input_path, output_path) -> tuple[Path, Path]:
    """Validate a PDF input/output pair and make sure the target dir exists."""
    src = Path(input_path)
    try:
        check_input(src)
    except FileNotFoundError as exc:
        raise PdfeError(
            "not_found", f"输入文件不存在: {src}", hint="检查路径是否正确"
        ) from exc
    if not src.is_file():
        raise PdfeError("not_found", f"输入路径不是文件: {src}", hint="需要传入 PDF 文件")

    out = Path(output_path)
    try:
        same = src.resolve() == out.resolve()
    except OSError:  # unresolvable path — compare the textual forms instead
        same = os.path.abspath(src) == os.path.abspath(out)
    if same:
        raise PdfeError(
            "same_input_output",
            "输出路径不能与输入相同（原文件不会被改写）",
            hint="请指定另一个输出文件",
        )
    try:
        ensure_output_dir(out.parent)
    except OSError as exc:
        raise PdfeError(
            "write_failed",
            f"无法创建输出目录: {out.parent}",
            hint="检查目录权限或换一个输出位置",
        ) from exc
    return src, out


def _open_pdf_checked(path: Path) -> fitz.Document:
    """Open a PDF for editing, rejecting encrypted and unreadable files."""
    try:
        doc = fitz.open(path)
    except Exception as exc:
        raise PdfeError(
            "invalid_pdf",
            f"无法打开 PDF 文件: {Path(path).name}",
            hint="文件可能已损坏或不是 PDF",
        ) from exc
    if doc.needs_pass:
        doc.close()
        raise PdfeError(
            "encrypted_pdf",
            "PDF 受密码保护，无法执行此操作",
            hint="请先用 decrypt 命令移除密码后再试",
        )
    return doc


def _discard(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _temp_near(target: Path) -> Path:
    """Create an empty temp file next to ``target`` (same filesystem)."""
    try:
        fd, name = tempfile.mkstemp(
            prefix=".pdfe-tmp-",
            suffix=target.suffix or ".tmp",
            dir=str(target.parent),
        )
    except OSError as exc:
        raise PdfeError(
            "write_failed",
            f"无法在输出目录创建临时文件: {target.parent}",
            hint="检查目录权限或换一个输出位置",
        ) from exc
    os.close(fd)
    return Path(name)


def _write_pdf(doc: fitz.Document, target: Path) -> None:
    """Save ``doc`` atomically: temp file in the same dir, then ``os.replace``."""
    tmp = _temp_near(target)
    try:
        doc.save(tmp, garbage=4, deflate=True, clean=True)
        os.replace(tmp, target)
    except BaseException:
        _discard(tmp)
        raise


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    tmp = _temp_near(target)
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, target)
    except BaseException:
        _discard(tmp)
        raise


def _now_iso() -> str:
    return _datetime.datetime.now().astimezone().isoformat()


# ── redaction ───────────────────────────────────────────────


def _parse_page_regions(page_regions) -> dict[int, list[tuple[float, float, float, float]]]:
    """Normalize ``{"2": [[x0, y0, x1, y1], ...], 3: [...]}`` to int keys.

    Only the structural shape is checked here; coordinate values are validated
    against the page (``normalized_bbox``) when the plan is built.
    """
    if not isinstance(page_regions, Mapping):
        raise PdfeError(
            "invalid_page_regions",
            "page_regions 必须是 {页号: [[x0, y0, x1, y1], ...]} 形式的字典",
            hint="例如 {\"2\": [[0.1, 0.1, 0.5, 0.2]]}，页码从 1 开始",
        )
    if not page_regions:
        raise PdfeError(
            "invalid_page_regions",
            "没有提供任何涂黑区域",
            hint="page_regions 不能为空",
        )

    parsed: dict[int, list[tuple[float, float, float, float]]] = {}
    for raw_page, raw_regions in page_regions.items():
        if isinstance(raw_page, bool):
            raise PdfeError("invalid_page", f"页号必须是整数: {raw_page!r}",
                            hint="页码从 1 开始")
        try:
            page_no = int(raw_page)
        except (TypeError, ValueError) as exc:
            raise PdfeError(
                "invalid_page", f"页号必须是整数: {raw_page!r}", hint="页码从 1 开始"
            ) from exc
        if page_no < 1:
            raise PdfeError(
                "invalid_page",
                f"页号 {page_no} 非法：页码从 1 开始",
                hint="第一页写作 1",
            )
        if page_no in parsed:
            raise PdfeError(
                "invalid_page_regions",
                f"第 {page_no} 页被重复指定",
                hint="合并同一页的区域列表",
            )
        if not isinstance(raw_regions, (list, tuple)):
            raise PdfeError(
                "invalid_coordinates",
                f"第 {page_no} 页的区域必须是 [x0, y0, x1, y1] 列表",
                hint=_NORMALIZED_HINT,
            )
        bboxes = [_parse_bbox(page_no, region) for region in raw_regions]
        if bboxes:
            parsed[page_no] = bboxes

    if not parsed:
        raise PdfeError(
            "invalid_page_regions",
            "没有提供任何有效的涂黑区域",
            hint="每个页号至少需要一个 [x0, y0, x1, y1] 区域",
        )
    return parsed


def _parse_bbox(page_no: int, region) -> tuple[float, float, float, float]:
    if isinstance(region, (str, bytes)) or not isinstance(region, Sequence):
        raise PdfeError(
            "invalid_coordinates",
            f"第 {page_no} 页的涂黑坐标非法: {region!r}",
            hint=_NORMALIZED_HINT,
        )
    if len(region) != 4:
        raise PdfeError(
            "invalid_coordinates",
            f"第 {page_no} 页的涂黑坐标必须是 4 个数字: {region!r}",
            hint=_NORMALIZED_HINT,
        )
    try:
        values = tuple(float(v) for v in region)
    except (TypeError, ValueError) as exc:
        raise PdfeError(
            "invalid_coordinates",
            f"第 {page_no} 页的涂黑坐标不是数字: {region!r}",
            hint=_NORMALIZED_HINT,
        ) from exc
    return values  # type: ignore[return-value]


def _build_redaction_plan(
    doc: fitz.Document, page_regions
) -> tuple[list[tuple[int, list[tuple[float, float, float, float]], list[fitz.Rect]]], int]:
    """Validate page numbers / coordinates and convert to unrotated PDF points.

    Nothing is modified here, so a validation error leaves the document intact.
    """
    parsed = _parse_page_regions(page_regions)
    page_count = len(doc)
    plan: list[tuple[int, list, list[fitz.Rect]]] = []
    total = 0
    for page_no in sorted(parsed):
        if page_no > page_count:
            raise PdfeError(
                "invalid_page",
                f"页号 {page_no} 超出范围（文档共 {page_count} 页）",
                hint=f"页码从 1 开始，最大为 {page_count}",
            )
        page = doc[page_no - 1]
        rects: list[fitz.Rect] = []
        for bbox in parsed[page_no]:
            try:
                rects.append(normalized_bbox(page, bbox))
            except (ValueError, TypeError) as exc:
                raise PdfeError(
                    "invalid_coordinates",
                    f"第 {page_no} 页的涂黑坐标非法: {list(bbox)}",
                    hint=_NORMALIZED_HINT,
                ) from exc
        plan.append((page_no, parsed[page_no], rects))
        total += len(rects)
    return plan, total


def _coerce_verify_strings(verify_strings) -> list[str]:
    if verify_strings is None:
        return []
    if isinstance(verify_strings, str):
        items = [verify_strings]
    else:
        try:
            items = list(verify_strings)
        except TypeError:
            items = [str(verify_strings)]
    out: list[str] = []
    for item in items:
        text = str(item)
        if text.strip() and text not in out:
            out.append(text)
    return out


@_api
def redact_pdf(input_path, output_path, page_regions, blackout=True,
               verify=True, verify_strings=None) -> dict:
    """Irreversibly remove content inside normalized page regions.

    ``page_regions`` maps **1-based** page numbers (``str`` or ``int`` keys) to
    lists of normalized ``[x0, y0, x1, y1]`` rects on the *displayed* page
    (``/Rotate`` is handled via :mod:`core.coords`).  ``blackout=False`` removes
    the content without painting a black rectangle.

    With ``verify=True`` (default) the written output is re-opened and every
    region is checked with ``get_text("text", clip=rect)``; if any text is still
    extractable the result has ``success=False`` / ``code="redaction_incomplete"``
    while still reporting the output path.  ``verify_strings`` additionally
    counts how often each string occurs in the whole output and how many of
    those hits fall outside every redacted region (counts only — the strings are
    never echoed back).

    Redaction is irreversible and the input file is never modified.  It rewrites
    the document, so any embedded signatures stop matching their ``/ByteRange``:
    ``verify_pdf_signature`` then reports ``intact=False`` for those signatures.
    """
    src, out = _validate_pdf_io(input_path, output_path)
    doc = _open_pdf_checked(src)
    try:
        plan, total_regions = _build_redaction_plan(doc, page_regions)
        bytes_before = src.stat().st_size
        fill = (0, 0, 0) if blackout else None
        for _page_no, _bboxes, rects in plan:
            page = doc[_page_no - 1]
            for rect in rects:
                page.add_redact_annot(rect, fill=fill)
            page.apply_redactions(
                images=fitz.PDF_REDACT_IMAGE_PIXELS,
                graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                text=fitz.PDF_REDACT_TEXT_REMOVE,
            )
        _write_pdf(doc, out)
    finally:
        doc.close()

    bytes_after = out.stat().st_size
    pages_redacted = [page_no for page_no, _bboxes, _rects in plan]

    strings = _coerce_verify_strings(verify_strings)
    verification = {
        "regions_checked": 0,
        "regions_with_text": 0,
        "string_hits": 0,
        "string_hits_outside_region": 0,
    }
    text_removed: Optional[bool] = None

    if verify or strings:
        out_doc = fitz.open(out)
        try:
            region_rects: dict[int, list[fitz.Rect]] = {}
            for page_no, bboxes, _rects in plan:
                page = out_doc[page_no - 1]
                region_rects[page_no] = [normalized_bbox(page, b) for b in bboxes]
                if not verify:
                    continue
                for rect in region_rects[page_no]:
                    verification["regions_checked"] += 1
                    if page.get_text("text", clip=rect).strip():
                        verification["regions_with_text"] += 1
            if verify:
                text_removed = verification["regions_with_text"] == 0
            if strings:
                _count_string_hits(out_doc, region_rects, strings, verification)
        finally:
            out_doc.close()

    result = {
        "output": str(out),
        "pages_redacted": pages_redacted,
        "regions": total_regions,
        "text_removed": text_removed,
        "verification": verification,
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
        "caveat": REDACTION_CAVEAT,
    }
    if text_removed is False:
        payload = error(
            "redaction_incomplete",
            f"{verification['regions_with_text']} 个涂黑区域重新打开后仍能提取到文本",
            hint="请确认区域完整覆盖文字；可扩大区域后重试",
        )
        payload.update(result)
        return payload

    logger.debug("redacted %s region(s) on page(s) %s", total_regions, pages_redacted)
    payload = ok(**result)
    return payload


def _count_string_hits(
    doc: fitz.Document,
    region_rects: dict[int, list[fitz.Rect]],
    strings: list[str],
    verification: dict,
) -> None:
    """Count occurrences of each sensitive string in the output (no echo)."""
    for needle in strings:
        for page_index in range(len(doc)):
            page = doc[page_index]
            try:
                hits = page.search_for(needle)
            except Exception:  # pragma: no cover - defensive against odd text layers
                hits = []
            regions = region_rects.get(page_index + 1, [])
            for hit in hits:
                verification["string_hits"] += 1
                covered = any(hit.intersects(region) for region in regions)
                if not covered:
                    verification["string_hits_outside_region"] += 1


# ── visual signature ────────────────────────────────────────


def _probe_image(path: Path) -> dict:
    """Return ``{width, height, has_alpha}`` for a signature image."""
    if not path.is_file():
        raise PdfeError(
            "not_found", f"签名图片不存在: {path}", hint="请确认图片路径"
        )
    try:
        size_bytes = path.stat().st_size
    except OSError as exc:  # pragma: no cover - race with deletion
        raise PdfeError("not_found", f"无法读取签名图片: {path}") from exc
    if size_bytes > MAX_IMAGE_BYTES:
        raise PdfeError(
            "image_too_large",
            f"签名图片超过 10 MB 上限（{size_bytes} 字节）",
            hint="请先压缩图片（签名图通常几十 KB 就够）",
        )
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - Pillow is a hard dependency
        raise PdfeError(
            "dependency_missing", "读取签名图片需要 Pillow", hint="pip install pillow"
        ) from exc
    try:
        with Image.open(path) as im:
            width, height = im.size
            has_alpha = _image_has_alpha(im)
    except Exception as exc:
        raise PdfeError(
            "invalid_image",
            f"无法解析签名图片: {path.name}",
            hint="支持 PNG / JPEG 等常见位图格式",
        ) from exc
    return {"width": int(width), "height": int(height), "has_alpha": bool(has_alpha)}


def _image_has_alpha(im: Any) -> bool:
    if im.mode in ("RGBA", "LA", "PA", "RGBa", "La"):
        return True
    if "A" in getattr(im, "getbands", lambda: ())():
        return True
    if im.mode == "P" and "transparency" in getattr(im, "info", {}):
        return True
    return False


def _placed_image_rect(page: fitz.Page, xref: int, fallback: fitz.Rect) -> fitz.Rect:
    """Actual placed bbox (unrotated PDF points) of the image we just inserted.

    ``keep_proportion=True`` may shrink and center the image inside the
    requested rect, so the request itself is not the placement.  ``get_image_info``
    reports what MuPDF actually drew; fall back to the request if unavailable.
    """
    try:
        infos = page.get_image_info(xrefs=True)
    except Exception:  # pragma: no cover - defensive
        return fitz.Rect(fallback)
    matches = [info for info in infos if info.get("xref") == xref]
    if matches:
        bbox = matches[-1].get("bbox")
        if bbox:
            return fitz.Rect(bbox)
    return fitz.Rect(fallback)


@_api
def sign_pdf_visual(input_path, output_path, page, image_path, x, y, width, height,
                    keep_proportion=True) -> dict:
    """Stamp a PNG/JPEG signature image onto a page (no cryptographic identity).

    Coordinates are normalized to the **displayed** page (``/Rotate`` handled);
    ``page`` is 1-based.  The image is inserted with ``alpha=-1`` so a
    transparent PNG keeps its alpha channel.  Returns the actual placement bbox
    in **unrotated PDF points** (``placed_bbox_points``), which differs from the
    requested frame when ``keep_proportion`` shrinks/centers the image.
    """
    src, out = _validate_pdf_io(input_path, output_path)
    image = Path(image_path)
    doc = _open_pdf_checked(src)
    try:
        page_no = _coerce_page_number(page, len(doc))
        page_obj = doc[page_no - 1]
        image_info = _probe_image(image)
        try:
            rect = normalized_rect(page_obj, x, y, width, height)
        except (ValueError, TypeError) as exc:
            raise PdfeError(
                "invalid_coordinates",
                f"签名位置坐标非法: [{x}, {y}, {width}, {height}]",
                hint="x/y/width/height 必须是 0–1，且 x+width ≤ 1、y+height ≤ 1",
            ) from exc
        try:
            xref = page_obj.insert_image(
                rect,
                filename=str(image),
                overlay=True,
                keep_proportion=keep_proportion,
                alpha=-1,
            )
        except Exception as exc:
            raise PdfeError(
                "invalid_image",
                f"无法把图片插入 PDF: {image.name}",
                hint="支持 PNG / JPEG 等常见位图格式",
            ) from exc
        placed = _placed_image_rect(page_obj, xref, rect)
        _write_pdf(doc, out)
    finally:
        doc.close()

    result = ok(
        output=str(out),
        page=page_no,
        placed_bbox_points=[float(placed.x0), float(placed.y0),
                            float(placed.x1), float(placed.y1)],
        image=image_info,
        caveat=VISUAL_SIGNATURE_CAVEAT,
    )
    logger.debug("visual signature placed on page %s at %s", page_no, placed)
    return result


def _coerce_page_number(page, page_count: int) -> int:
    if isinstance(page, bool):
        raise PdfeError("invalid_page", f"页号必须是整数: {page!r}", hint="页码从 1 开始")
    try:
        page_no = int(page)
        integral = float(page) == page_no
    except (TypeError, ValueError) as exc:
        raise PdfeError(
            "invalid_page", f"页号必须是整数: {page!r}", hint="页码从 1 开始"
        ) from exc
    if not integral:
        raise PdfeError("invalid_page", f"页号必须是整数: {page!r}", hint="页码从 1 开始")
    if not 1 <= page_no <= page_count:
        raise PdfeError(
            "invalid_page",
            f"页号 {page_no} 超出范围（文档共 {page_count} 页）",
            hint=f"页码从 1 开始，最大为 {page_count}",
        )
    return page_no


# ── certificate signing ─────────────────────────────────────


@contextlib.contextmanager
def _quiet_pyhanko_logs():
    """Silence pyhanko's stderr tracebacks for expected negative outcomes.

    pyhanko logs failed PKCS#12 loads, path-building failures and difference
    analysis errors with full tracebacks via the ``logging`` last-resort
    handler.  They are expected data (wrong password, untrusted cert, tampered
    file), not crashes, so we keep them off the user's console.
    """
    previous: dict[str, int] = {}
    for name in _PYHANKO_LOGGERS:
        log = logging.getLogger(name)
        previous[name] = log.level
        log.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        for name, level in previous.items():
            logging.getLogger(name).setLevel(level)


def _lazy_pyhanko():
    """Import the pyhanko symbols used for signing (kept out of module import)."""
    try:
        from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
        from pyhanko.pdf_utils.reader import PdfFileReader
        from pyhanko.sign import signers
        from pyhanko.sign.fields import SigSeedSubFilter
        from pyhanko.sign.signers.pdf_signer import PdfSignatureMetadata
    except ImportError as exc:  # pragma: no cover - dependency is pinned
        raise PdfeError(
            "dependency_missing",
            "证书签名 / 验证需要 pyhanko",
            hint="安装 pyhanko==0.38.2 与 pyhanko-certvalidator",
        ) from exc
    return {
        "IncrementalPdfFileWriter": IncrementalPdfFileWriter,
        "PdfFileReader": PdfFileReader,
        "signers": signers,
        "SigSeedSubFilter": SigSeedSubFilter,
        "PdfSignatureMetadata": PdfSignatureMetadata,
    }


def _password_bytes(password) -> Optional[bytes]:
    if password is None:
        return None
    if isinstance(password, bytes):
        return password or None
    if isinstance(password, str):
        return password.encode("utf-8") or None
    return None


def _coerce_name_text(value: Any) -> Optional[str]:
    """asn1crypto returns str for one RDN and a set for repeated attributes."""
    if value is None:
        return None
    if isinstance(value, (list, tuple, set, frozenset)):
        joined = ", ".join(str(item) for item in value)
        return joined or None
    return str(value)


def _human_subject(cert: Any) -> dict:
    """Serialize asn1crypto certificate name fields without raising."""
    try:
        subject = cert.subject
        issuer = cert.issuer
        native = subject.native if subject is not None else {}
        common_name = _coerce_name_text(
            native.get("common_name") if isinstance(native, dict) else None
        )
        return {
            "subject": subject.human_friendly if subject is not None else None,
            "issuer": issuer.human_friendly if issuer is not None else None,
            "common_name": common_name,
            "self_signed": bool(subject is not None and subject == issuer),
            "serial": format(cert.serial_number, "X") if cert.serial_number is not None else None,
        }
    except Exception:  # pragma: no cover - defensive for odd certificates
        return {
            "subject": None,
            "issuer": None,
            "common_name": None,
            "self_signed": False,
            "serial": None,
        }


@_api
def sign_pdf_certificate(input_path, output_path, pfx_path, password, reason=None,
                         location=None, field_name="Signature1") -> dict:
    """Add an invisible PAdES (``ETSI.CAdES.detached``) signature with a PFX.

    ``pfx_path`` is a PKCS#12 file (``.pfx`` / ``.p12``); ``password`` is
    required and is never written to logs or result payloads.  The signature is
    an **invisible** form field — no appearance stream is created.  To also show
    a hand-written signature, call :func:`sign_pdf_visual` first and sign last:
    edits made after signing make verification report
    ``modified_after_signing=True``.

    ``sign_pdf`` uses ``asyncio.run`` internally: call this from a normal sync
    context, never from inside a running event loop (use pyhanko's
    ``async_sign_pdf`` there).
    """
    src, out = _validate_pdf_io(input_path, output_path)
    pfx = Path(pfx_path)
    if not pfx.is_file():
        raise PdfeError(
            "certificate_required",
            f"PKCS#12 证书文件不存在: {pfx}",
            hint="可先用 self-signed-cert 命令生成测试证书（.pfx）",
        )
    password_bytes = _password_bytes(password)
    if password_bytes is None:
        raise PdfeError(
            "password_required",
            "必须提供 PKCS#12 密码",
            hint="密码用于解锁私钥，不会被记录或回显",
        )
    field_name = str(field_name or "Signature1").strip() or "Signature1"

    # Reject encrypted input before pyhanko touches it.
    guard = _open_pdf_checked(src)
    guard.close()

    api = _lazy_pyhanko()
    with _quiet_pyhanko_logs():
        try:
            signer = api["signers"].SimpleSigner.load_pkcs12(
                str(pfx), passphrase=password_bytes
            )
        except Exception:
            signer = None
        if signer is None:
            raise PdfeError(
                "invalid_certificate",
                "PKCS#12 加载失败：密码错误或文件损坏",
                hint="确认证书文件是 .pfx/.p12，且密码正确",
            )
        try:
            with open(src, "rb") as inf:
                signatures_before = len(api["PdfFileReader"](inf).embedded_signatures)
        except Exception:  # pragma: no cover - informational only
            signatures_before = None

        tmp = _temp_near(out)
        signed_path = tmp
        try:
            try:
                with open(src, "rb") as inf, open(tmp, "wb") as outf:
                    writer = api["IncrementalPdfFileWriter"](inf)
                    meta = api["PdfSignatureMetadata"](
                        field_name=field_name,
                        md_algorithm="sha256",
                        subfilter=api["SigSeedSubFilter"].PADES,
                        reason=reason,
                        location=location,
                    )
                    api["signers"].sign_pdf(writer, meta, signer, output=outf)
                os.replace(tmp, out)
            except PdfeError:
                raise
            except Exception as exc:
                detail = str(exc).strip()
                raise PdfeError(
                    "sign_failed",
                    "证书签名失败，未生成输出文件"
                    + (f"（{detail}）" if detail else ""),
                    hint=(
                        "确认 PDF 有效、证书包含可用的私钥与签名用途"
                        "（digitalSignature）；已签名的字段不能重复签名"
                    ),
                ) from exc
        finally:
            _discard(signed_path)

    cert_fields = _human_subject(getattr(signer, "signing_cert", None))
    result = ok(
        output=str(out),
        field_name=field_name,
        subfilter="ETSI.CAdES.detached",
        signer=cert_fields.get("common_name") or cert_fields.get("subject"),
        subject=cert_fields.get("subject"),
        issuer=cert_fields.get("issuer"),
        serial=cert_fields.get("serial"),
        signed_at=_now_iso(),
        bytes=out.stat().st_size,
        signature_count_before=signatures_before,
    )
    logger.debug("signed %s with PAdES field %s", src.name, field_name)
    return result


# ── signature verification ──────────────────────────────────


def _signature_subfilter(sig: Any) -> Optional[str]:
    try:
        name = sig.sig_object.get("/SubFilter")
        if name is None:
            return None
        return str(name).lstrip("/")
    except Exception:  # pragma: no cover - defensive
        return None


def _safe_signer_cert(sig: Any):
    try:
        return sig.signer_cert
    except Exception:  # pragma: no cover - malformed / ambiguous CMS
        try:
            certs = list(sig.other_embedded_certs)
            return certs[0] if certs else None
        except Exception:
            return None


def _describe_signature(sig: Any, index: int, roots: list,
                        from_ca_file: bool, trust_self_signed: bool) -> dict:
    """Build one entry of ``verify_pdf_signature()['signatures']``."""
    from pyhanko_certvalidator import ValidationContext
    from pyhanko.sign.validation import validate_pdf_signature

    cert = _safe_signer_cert(sig)
    cert_fields = _human_subject(cert) if cert is not None else {}
    subfilter = _signature_subfilter(sig)
    digest_algorithm = getattr(sig, "md_algorithm", None)

    entry = {
        "index": index,
        "field_name": getattr(sig, "field_name", None),
        "signer": cert_fields.get("common_name") or cert_fields.get("subject"),
        "subject": cert_fields.get("subject"),
        "issuer": cert_fields.get("issuer"),
        "serial": cert_fields.get("serial"),
        "signed_at": None,
        "subfilter": subfilter,
        "digest_algorithm": digest_algorithm,
        "intact": False,
        "valid": False,
        "trusted": False,
        "self_signed": bool(cert_fields.get("self_signed")),
        "coverage": None,
        "modification_level": None,
        "docmdp_ok": None,
        "modified_after_signing": True,
        "bottom_line": False,
        "trust_anchor": None,
        "revocation_checked": False,
        "errors": [],
    }

    roots_for_sig = list(roots)
    if trust_self_signed and not from_ca_file and cert is not None:
        roots_for_sig = [cert]

    try:
        st = validate_pdf_signature(
            sig,
            signer_validation_context=ValidationContext(
                trust_roots=roots_for_sig,
                allow_fetching=False,
                revocation_mode="soft-fail",
            ),
        )
    except Exception as exc:
        entry["errors"] = [f"签名验证失败: {type(exc).__name__}: {exc}"]
        return entry

    coverage_enum = getattr(st, "coverage", None)
    coverage = getattr(coverage_enum, "name", None)
    modification_enum = getattr(st, "modification_level", None)
    modification = getattr(modification_enum, "name", None)
    docmdp_ok = getattr(st, "docmdp_ok", None)
    trusted = bool(getattr(st, "trusted", False))
    signed_at = getattr(st, "signer_reported_dt", None)
    revoked = bool(getattr(st, "revoked", False))

    modified_after_signing = (coverage != "ENTIRE_FILE") or (docmdp_ok is not True)

    if trusted:
        trust_anchor = "ca_file" if from_ca_file else (
            "self_signed" if trust_self_signed else None
        )
    else:
        trust_anchor = None

    errors: list[str] = []
    if not bool(getattr(st, "intact", False)):
        errors.append("ByteRange 摘要与签名内容不一致（密码学完整性校验失败）")
    if not bool(getattr(st, "valid", False)):
        errors.append("CMS 签名校验失败")
    if not trusted:
        errors.append("证书链无法验证到提供的信任根（未提供 ca_file 或 trust_self_signed）")
    if coverage is not None and coverage != "ENTIRE_FILE":
        errors.append(f"签名未覆盖整个文件（coverage={coverage}），签名后存在增量更新")
    if docmdp_ok is False:
        errors.append("签署后的修改不符合文档修改策略（DocMDP）")
    if revoked:
        errors.append("签名证书已被吊销")

    entry.update({
        "signed_at": signed_at.isoformat() if signed_at is not None else None,
        "intact": bool(getattr(st, "intact", False)),
        "valid": bool(getattr(st, "valid", False)),
        "trusted": trusted,
        "coverage": coverage,
        "modification_level": modification,
        "docmdp_ok": docmdp_ok,
        "modified_after_signing": modified_after_signing,
        "bottom_line": bool(getattr(st, "bottom_line", False)),
        "trust_anchor": trust_anchor,
        "errors": errors,
    })
    return entry


def _load_trust_roots(ca_file: Path) -> list:
    """Parse a PEM (possibly multi-certificate) or DER file into asn1crypto certs.

    pyhanko's ``ValidationContext(trust_roots=...)`` requires
    ``asn1crypto.x509.Certificate`` objects.  Passing PEM bytes straight to
    ``Certificate.load`` fails, so PEM blocks go through
    ``ssl.PEM_cert_to_DER_cert`` first.
    """
    try:
        from asn1crypto import x509 as asn1x509
    except ImportError as exc:  # pragma: no cover - dependency of pyhanko
        raise PdfeError("dependency_missing", "解析信任根需要 asn1crypto") from exc
    try:
        data = ca_file.read_bytes()
    except OSError as exc:  # pragma: no cover - race with deletion
        raise PdfeError("not_found", f"无法读取 CA 证书: {ca_file}") from exc

    try:
        if b"-----BEGIN CERTIFICATE-----" in data:
            certificates = []
            for chunk in data.split(b"-----BEGIN CERTIFICATE-----")[1:]:
                pem_text = "-----BEGIN CERTIFICATE-----" + chunk.decode("ascii")
                der = ssl.PEM_cert_to_DER_cert(pem_text)
                certificates.append(asn1x509.Certificate.load(der))
            if not certificates:
                raise ValueError("no certificate found in PEM file")
            return certificates
        return [asn1x509.Certificate.load(data)]
    except Exception as exc:
        raise PdfeError(
            "invalid_ca_file",
            f"无法解析 CA 证书: {ca_file.name}",
            hint="提供 PEM 或 DER 编码的 X.509 证书",
        ) from exc


@_api
def verify_pdf_signature(input_path, ca_file=None, trust_self_signed=False) -> dict:
    """Verify every embedded signature: integrity, trust and later modifications.

    See the module docstring for the exact meaning of ``intact`` / ``valid`` /
    ``trusted`` / ``modified_after_signing`` / ``bottom_line``.  The short
    version: ``valid`` does not imply ``trusted``, and an incrementally updated
    (tampered) file keeps ``intact=True`` while ``bottom_line`` becomes
    ``False`` and ``modified_after_signing`` becomes ``True``.

    ``ca_file`` accepts PEM (multiple certificates allowed) or DER.  Without a
    trust root — and without ``trust_self_signed=True`` — ``trusted`` is
    ``False`` for every signature.  No network access is performed and
    revocation checking is not performed (``revocation_checked=false``).
    """
    src = Path(input_path)
    try:
        check_input(src)
    except FileNotFoundError as exc:
        raise PdfeError("not_found", f"输入文件不存在: {src}", hint="检查路径是否正确") from exc
    if not src.is_file():
        raise PdfeError("not_found", f"输入路径不是文件: {src}", hint="需要传入 PDF 文件")

    ca_path: Optional[Path] = None
    if ca_file is not None:
        ca_path = Path(ca_file)
        if not ca_path.is_file():
            raise PdfeError(
                "not_found",
                f"CA 证书文件不存在: {ca_path}",
                hint="提供 PEM 或 DER 编码的 X.509 证书",
            )

    guard = _open_pdf_checked(src)
    guard.close()

    api = _lazy_pyhanko()
    with _quiet_pyhanko_logs():
        try:
            roots = _load_trust_roots(ca_path) if ca_path is not None else []
        except PdfeError:
            raise
        try:
            with open(src, "rb") as inf:
                reader = api["PdfFileReader"](inf)
                signatures = list(reader.embedded_signatures)
                if not signatures:
                    return ok(signed=False, signatures=[])
                described = [
                    _describe_signature(
                        sig,
                        index,
                        roots,
                        ca_path is not None,
                        bool(trust_self_signed),
                    )
                    for index, sig in enumerate(signatures)
                ]
        except PdfeError:
            raise
        except Exception as exc:
            raise PdfeError(
                "invalid_pdf",
                f"无法解析 PDF 签名结构: {Path(input_path).name}",
                hint="文件可能已损坏",
            ) from exc

    logger.debug("verified %d signature(s) in %s", len(described), src.name)
    return ok(signed=True, signatures=described)


# ── self-signed certificate helper ──────────────────────────


@_api
def create_self_signed_pfx(output_path, password,
                           common_name="PDFeverything Self-Signed",
                           days=365) -> dict:
    """Create an RSA-2048 self-signed PKCS#12 plus a matching ``.pem`` file.

    Intended for tests and local demo signing.  The certificate is a leaf
    (``BasicConstraints(ca=False)``) with ``digitalSignature`` /
    ``contentCommitment`` key usage — pyhanko accepts it as a trust root when
    passed via ``ca_file`` or when verifying with ``trust_self_signed=True``.
    It carries no external identity: third parties will not trust it.
    """
    out = Path(output_path)
    password_bytes = _password_bytes(password)
    if password_bytes is None:
        raise PdfeError(
            "password_required",
            "必须提供非空的 PKCS#12 密码",
            hint="密码用于加密私钥，请妥善保存",
        )
    try:
        validity_days = int(days)
    except (TypeError, ValueError) as exc:
        raise PdfeError("invalid_validity", f"证书有效期必须是整数天数: {days!r}") from exc
    if validity_days <= 0:
        raise PdfeError("invalid_validity", "证书有效期必须大于 0 天")
    name_text = str(common_name or "").strip()
    if not name_text:
        raise PdfeError("invalid_parameter", "common_name 不能为空")

    try:
        import datetime

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import pkcs12
        from cryptography.x509.oid import NameOID
    except ImportError as exc:  # pragma: no cover - dependency is pinned
        raise PdfeError(
            "dependency_missing",
            "生成自签名证书需要 cryptography",
            hint="pip install cryptography>=48",
        ) from exc

    try:
        ensure_output_dir(out.parent)
    except OSError as exc:
        raise PdfeError(
            "write_failed",
            f"无法创建输出目录: {out.parent}",
            hint="检查目录权限或换一个输出位置",
        ) from exc
    now = datetime.datetime.now(datetime.timezone.utc)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name_text)])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=validity_days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=True,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )

    pfx_bytes = pkcs12.serialize_key_and_certificates(
        name=b"pdfeverything",
        key=key,
        cert=certificate,
        cas=None,
        encryption_algorithm=serialization.BestAvailableEncryption(password_bytes),
    )
    pem_path = out.with_suffix(".pem")
    if pem_path == out:
        pem_path = out.with_name(out.name + ".pem")
    pem_bytes = certificate.public_bytes(serialization.Encoding.PEM)

    pfx_existed = out.exists()
    pem_existed = pem_path.exists()
    try:
        _atomic_write_bytes(out, pfx_bytes)
        _atomic_write_bytes(pem_path, pem_bytes)
    except (OSError, PdfeError) as exc:
        if not pfx_existed:
            _discard(out)
        if not pem_existed:
            _discard(pem_path)
        if isinstance(exc, PdfeError):
            raise
        raise PdfeError(
            "write_failed", f"无法写入证书文件: {out}", hint="检查输出目录权限"
        ) from exc

    not_after = getattr(certificate, "not_valid_after_utc", None)
    if not_after is None:  # pragma: no cover - cryptography < 42 fallback
        not_after = certificate.not_valid_after.replace(tzinfo=datetime.timezone.utc)

    result = ok(
        output=str(out),
        pem_path=str(pem_path),
        subject=name.rfc4514_string(),
        serial=format(certificate.serial_number, "X"),
        not_valid_after=not_after.isoformat(),
        hint=(
            "自签名证书默认不被第三方信任；验证时用 ca_file 指向 .pem，"
            "或传 trust_self_signed=True"
        ),
    )
    logger.debug("created self-signed certificate %s", out)
    return result
