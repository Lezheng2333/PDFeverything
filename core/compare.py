"""PDF comparison — native PyMuPDF + difflib implementation (v2.1.0).

No third-party compare library is used: ``py-pdf-compare`` (import
``pdf_compare``) ships a **GPL-3.0** LICENSE inside its wheel even though the
PyPI metadata claims MIT, so it cannot enter this MIT bundle.  The text diff and
the optional pixel diff are implemented here from scratch:

* text mode — ``page.get_text("text", sort=True)``, page alignment with
  ``difflib.SequenceMatcher`` over page texts, then line-level opcodes per page;
* visual mode — ``page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)`` rendered
  into Pillow images, ``ImageChops.difference`` → threshold 32 → ``getbbox()``;
* reports — self-contained HTML (inline CSS, inline/external PNG thumbnails) or
  JSON.  A ``.pdf`` report is intentionally unsupported: there is no
  permissively-licensed vector diff renderer available in M1.

Public contract matches ``core.errors``: a plain dict on every path, with
``{"success": False, "code", "error", "hint"}`` for expected failures.  Input
files are never modified; reports are written through a same-directory
tempfile + ``os.replace``.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import html
import io
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from .errors import CONTENT_WARNING, PdfeError, error, ok
from .utils import check_input, ensure_output_dir

logger = logging.getLogger(__name__)

MODES = ("text", "visual", "both")
REPORT_FORMATS = {"html": ".html", "json": ".json"}

MAX_LINES_PER_PAGE = 200          # per-page line cap in ``differences``
VISUAL_CHANGE_RATIO = 0.01        # > 1% changed pixels == modified page
BINARIZE_THRESHOLD = 32           # grayscale delta needed to count as "changed"
DEFAULT_DPI = 96
DPI_MIN = 72
DPI_MAX = 200
MAX_INLINE_IMAGE_BYTES = 200 * 1024          # per thumbnail
MAX_REPORT_BYTES = 20 * 1024 * 1024          # whole HTML report
INLINE_BUDGET_BYTES = MAX_REPORT_BYTES - 2 * 1024 * 1024
THUMB_MAX_WIDTH = 420
THUMB_MAX_HEIGHT = 560

_MISSING_TEXT_WARNING = (
    "两个文档都没有可提取的文字层（可能是扫描件/图片 PDF）；"
    "无法做文本比较，不能据此断言无差异。"
)
_MISSING_TEXT_VISUAL_HINT = "已仅按视觉（像素）比较；如需文本级差异请先做 OCR。"


# ── path / file helpers ────────────────────────────────────


def _as_path(value: Any) -> Path:
    return value if isinstance(value, Path) else Path(str(value)).expanduser()


def _require_file(path: Path) -> None:
    try:
        check_input(path)
    except FileNotFoundError as exc:
        raise PdfeError(
            "not_found", str(exc), "请检查输入路径是否指向一个存在的 PDF 文件。"
        ) from None
    if not path.is_file():
        raise PdfeError(
            "not_found",
            f"不是文件: {path}",
            "请检查输入路径是否指向一个存在的 PDF 文件。",
        )


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _is_encrypted(path: Path) -> bool:
    try:
        import fitz

        doc = fitz.open(str(path))
        try:
            return bool(doc.needs_pass)
        finally:
            doc.close()
    except Exception:
        pass
    try:
        from pypdf import PdfReader

        return bool(PdfReader(str(path)).is_encrypted)
    except Exception:
        return False


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    parent = path.parent
    ensure_output_dir(parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _report_format_for(output_path: Path) -> str:
    """Validate the report extension, returning ``"html"`` or ``"json"``."""
    suffix = output_path.suffix.lower()
    if suffix == ".pdf":
        raise PdfeError(
            "unsupported_report_format",
            "M1 不支持 .pdf 对比报告：没有可用的宽松许可证矢量对比实现。",
            "请把 output 改为 .html（人读，可内联差异缩略图）或 .json（机读摘要 + 差异）。",
        )
    if suffix == ".html":
        return "html"
    if suffix == ".json":
        return "json"
    raise PdfeError(
        "unsupported_report_format",
        f"不支持的报告格式: {output_path.suffix or '（无扩展名）'}",
        "报告只支持 .html / .json；.pdf 报告在 M1 不提供。",
    )


# ── text extraction & text diff ────────────────────────────


def _page_texts(path: Path, max_pages: int) -> list:
    """Extract per-page text (sorted for stable reading order) with a page cap."""
    import fitz

    try:
        with fitz.open(str(path)) as doc:
            total = doc.page_count
            if total > max_pages:
                raise PdfeError(
                    "too_many_pages",
                    f"文档页数超过上限: {path.name} 有 {total} 页，max_pages={max_pages}。",
                    "调大 max_pages，或先把文档拆分成较小的文件再对比。",
                )
            return [page.get_text("text", sort=True) or "" for page in doc]
    except PdfeError:
        raise
    except Exception as exc:
        raise PdfeError(
            "invalid_pdf",
            f"无法读取 PDF: {path.name}: {exc}",
            "请确认输入是有效的 PDF 文件。",
        ) from None


def _has_text_layer(texts: list) -> bool:
    return any(text.strip() for text in texts)


def _whole_page_lines(text: str, op: str) -> tuple:
    lines = text.splitlines()
    rows = [{"op": op, "text": line} for line in lines[:MAX_LINES_PER_PAGE]]
    return rows, len(lines) > MAX_LINES_PER_PAGE


def _line_diff(text_a: str, text_b: str) -> tuple:
    """Line-level opcodes for one changed page.

    Returns ``(rows, words_added, words_removed, truncated)`` where each row is
    ``{"op": "-"|"+"|" ", "text": ...}``.  Word counts follow the task spec:
    ``len(line.split())`` of the changed lines only.
    """
    lines_a = text_a.splitlines()
    lines_b = text_b.splitlines()
    matcher = difflib.SequenceMatcher(None, lines_a, lines_b, autojunk=False)
    rows: list = []
    words_added = 0
    words_removed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for line in lines_a[i1:i2]:
                rows.append({"op": " ", "text": line})
        elif tag == "replace":
            for line in lines_a[i1:i2]:
                rows.append({"op": "-", "text": line})
                words_removed += len(line.split())
            for line in lines_b[j1:j2]:
                rows.append({"op": "+", "text": line})
                words_added += len(line.split())
        elif tag == "delete":
            for line in lines_a[i1:i2]:
                rows.append({"op": "-", "text": line})
                words_removed += len(line.split())
        else:  # insert
            for line in lines_b[j1:j2]:
                rows.append({"op": "+", "text": line})
                words_added += len(line.split())
    truncated = len(rows) > MAX_LINES_PER_PAGE
    if truncated:
        rows = rows[:MAX_LINES_PER_PAGE]
    return rows, words_added, words_removed, truncated


def _text_diff(texts_a: list, texts_b: list) -> dict:
    """Compare two page-text lists and build summary + ``differences``."""
    summary = {
        "pages_added": 0,
        "pages_removed": 0,
        "pages_modified": 0,
        "words_added": 0,
        "words_removed": 0,
    }
    differences: list = []
    changed_pages: set = set()

    def add_added_page(index: int) -> None:
        text = texts_b[index]
        summary["pages_added"] += 1
        summary["words_added"] += len(text.split())
        rows, truncated = _whole_page_lines(text, "+")
        differences.append(
            {"page": index + 1, "kind": "added", "lines": rows, "truncated": truncated}
        )

    def add_removed_page(index: int) -> None:
        text = texts_a[index]
        summary["pages_removed"] += 1
        summary["words_removed"] += len(text.split())
        rows, truncated = _whole_page_lines(text, "-")
        differences.append(
            {"page": index + 1, "kind": "removed", "lines": rows, "truncated": truncated}
        )

    matcher = difflib.SequenceMatcher(None, texts_a, texts_b, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "insert":
            for j in range(j1, j2):
                add_added_page(j)
            continue
        if tag == "delete":
            for i in range(i1, i2):
                add_removed_page(i)
            continue
        # "replace": pair pages by position, the leftovers are added/removed.
        paired = min(i2 - i1, j2 - j1)
        for offset in range(paired):
            i = i1 + offset
            j = j1 + offset
            if texts_a[i] == texts_b[j]:
                continue
            rows, words_added, words_removed, truncated = _line_diff(
                texts_a[i], texts_b[j]
            )
            summary["pages_modified"] += 1
            summary["words_added"] += words_added
            summary["words_removed"] += words_removed
            changed_pages.add(j + 1)
            differences.append(
                {
                    "page": j + 1,
                    "kind": "changed",
                    "lines": rows,
                    "truncated": truncated,
                }
            )
        for j in range(j1 + paired, j2):
            add_added_page(j)
        for i in range(i1 + paired, i2):
            add_removed_page(i)

    identical = (
        summary["pages_added"] == 0
        and summary["pages_removed"] == 0
        and summary["pages_modified"] == 0
    )
    return {
        "summary": summary,
        "changed_pages": sorted(changed_pages),
        "differences": differences,
        "identical": identical,
    }


# ── visual / pixel diff ────────────────────────────────────


def _gray_image(page, dpi: int):
    """Render one page to a Pillow ``L`` image."""
    import fitz
    from PIL import Image

    pixmap = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
    return Image.frombytes("L", (pixmap.width, pixmap.height), pixmap.samples)


def _changed_ratio(binary) -> float:
    width, height = binary.size
    total = width * height
    if total <= 0:
        return 0.0
    histogram = binary.histogram()
    nonzero = sum(histogram[1:])
    return nonzero / total


def _thumb_png(image, bbox) -> bytes:
    """Small RGB PNG of a rendered page, with the changed bbox outlined."""
    from PIL import Image, ImageDraw

    thumb = image.convert("RGB")
    scale = min(
        1.0, THUMB_MAX_WIDTH / max(1, thumb.width), THUMB_MAX_HEIGHT / max(1, thumb.height)
    )
    if scale < 1.0:
        thumb = thumb.resize(
            (max(1, int(thumb.width * scale)), max(1, int(thumb.height * scale))),
            Image.LANCZOS,
        )
    if bbox:
        try:
            x0, y0, x1, y1 = bbox
            sx = thumb.width / max(1, image.width)
            sy = thumb.height / max(1, image.height)
            box = [
                int(x0 * sx),
                int(y0 * sy),
                max(int(x1 * sx), int(x0 * sx) + 1),
                max(int(y1 * sy), int(y0 * sy) + 1),
            ]
            draw = ImageDraw.Draw(thumb)
            draw.rectangle(box, outline=(220, 0, 0), width=2)
        except Exception:  # pragma: no cover - drawing is cosmetic only
            pass
    buffer = io.BytesIO()
    thumb.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _visual_diff(source: Path, modified: Path, dpi: int, thumbs: dict | None) -> dict:
    """Pixel-diff two PDFs page by page, collecting summary + page entries.

    ``thumbs`` (when a dict is passed) is filled with PNG bytes for the report:
    ``thumbs[page_number] = {"original": bytes, "modified": bytes}``.
    """
    import fitz
    from PIL import Image, ImageChops

    pages: list = []
    changed_pages: list = []
    size_mismatch_pages: list = []

    doc_a = fitz.open(str(source))
    try:
        doc_b = fitz.open(str(modified))
    except Exception:
        doc_a.close()
        raise
    try:
        count_a = doc_a.page_count
        count_b = doc_b.page_count
        common = min(count_a, count_b)

        for index in range(common):
            image_a = _gray_image(doc_a[index], dpi)
            image_b = _gray_image(doc_b[index], dpi)
            if image_a.size != image_b.size:
                size_mismatch_pages.append(index + 1)
                changed_pages.append(index + 1)
                pages.append(
                    {
                        "page": index + 1,
                        "status": "size_mismatch",
                        "changed_ratio": None,
                        "bbox": None,
                        "original_size": list(image_a.size),
                        "modified_size": list(image_b.size),
                    }
                )
                if thumbs is not None:
                    thumbs[index + 1] = {
                        "original": _thumb_png(image_a, None),
                        "modified": _thumb_png(image_b, None),
                    }
                continue

            difference = ImageChops.difference(image_a, image_b)
            binary = difference.point(
                lambda value: 255 if value > BINARIZE_THRESHOLD else 0
            )
            bbox = binary.getbbox()
            ratio = _changed_ratio(binary)
            if ratio > VISUAL_CHANGE_RATIO:
                status = "changed"
                changed_pages.append(index + 1)
            else:
                status = "identical"
            pages.append(
                {
                    "page": index + 1,
                    "status": status,
                    "changed_ratio": round(ratio, 6),
                    "bbox": list(bbox) if bbox and status == "changed" else None,
                    "page_size": list(image_a.size),
                }
            )
            if status == "changed" and thumbs is not None:
                thumbs[index + 1] = {
                    "original": _thumb_png(image_a, bbox),
                    "modified": _thumb_png(image_b, bbox),
                }

        for index in range(common, count_b):
            image = _gray_image(doc_b[index], dpi)
            pages.append(
                {
                    "page": index + 1,
                    "status": "added",
                    "side": "modified",
                    "changed_ratio": None,
                    "bbox": None,
                    "page_size": list(image.size),
                }
            )
            if thumbs is not None:
                thumbs[index + 1] = {"modified": _thumb_png(image, None)}

        for index in range(common, count_a):
            image = _gray_image(doc_a[index], dpi)
            pages.append(
                {
                    "page": index + 1,
                    "status": "removed",
                    "side": "original",
                    "changed_ratio": None,
                    "bbox": None,
                    "page_size": list(image.size),
                }
            )
            if thumbs is not None:
                thumbs[index + 1] = {"original": _thumb_png(image, None)}
    finally:
        doc_a.close()
        doc_b.close()

    summary = {
        "pages_added": max(0, count_b - count_a),
        "pages_removed": max(0, count_a - count_b),
        "pages_modified": len(changed_pages),
        "words_added": 0,
        "words_removed": 0,
    }
    return {
        "dpi": dpi,
        "pages": pages,
        "changed_pages": sorted(set(changed_pages)),
        "size_mismatch_pages": size_mismatch_pages,
        "summary": summary,
        "identical": not changed_pages and count_a == count_b,
    }


# ── report rendering ───────────────────────────────────────


def _img_tag(png_bytes: bytes, report_path: Path, name: str, tracker: dict) -> str:
    """Inline a thumbnail as a data URI, or spill it to a sibling PNG file."""
    if (
        len(png_bytes) <= MAX_INLINE_IMAGE_BYTES
        and tracker["bytes"] + len(png_bytes) <= INLINE_BUDGET_BYTES
    ):
        tracker["bytes"] += len(png_bytes)
        encoded = base64.b64encode(png_bytes).decode("ascii")
        return f'<img alt="{html.escape(name)}" src="data:image/png;base64,{encoded}">'
    filename = f"{report_path.stem}_{name}.png"
    _atomic_write_bytes(report_path.parent / filename, png_bytes)
    return f'<img alt="{html.escape(name)}" src="{html.escape(filename)}">'


def _summary_table(summary: dict) -> str:
    return (
        '<table class="summary">'
        "<tr><th>页面新增</th><th>页面删除</th><th>页面修改</th>"
        "<th>词新增</th><th>词删除</th></tr>"
        f"<tr><td>{int(summary.get('pages_added', 0))}</td>"
        f"<td>{int(summary.get('pages_removed', 0))}</td>"
        f"<td>{int(summary.get('pages_modified', 0))}</td>"
        f"<td>{int(summary.get('words_added', 0))}</td>"
        f"<td>{int(summary.get('words_removed', 0))}</td></tr>"
        "</table>"
    )


_HTML_STYLE = """
body{font-family:-apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;
     margin:24px;color:#1f2328;background:#fff;line-height:1.5}
h1{font-size:22px;margin:0 0 8px}
h2{font-size:17px;margin:20px 0 6px}
h3{font-size:15px;margin:14px 0 4px}
.meta{color:#57606a;font-size:13px;word-break:break-all}
.badge{display:inline-block;padding:4px 12px;border-radius:999px;
       font-weight:600;font-size:14px;margin:8px 0}
.badge.ok{background:#dafbe1;color:#1a7f37}
.badge.diff{background:#ffebe9;color:#cf222e}
.badge.unknown{background:#fff8c5;color:#9a6700}
table.summary{border-collapse:collapse;margin:12px 0}
table.summary th,table.summary td{border:1px solid #d0d7de;padding:4px 12px;
       text-align:center;font-size:13px}
pre.diff{background:#f6f8fa;border:1px solid #d0d7de;border-radius:6px;
       padding:10px;overflow-x:auto;font-size:12px;line-height:1.45;
       white-space:pre-wrap;word-break:break-word;margin:6px 0}
del{background:#ffd7d5;color:#82071e}
ins{background:#dafbe1;color:#116329;text-decoration:none}
span.ctx{color:#57606a}
.warnings{background:#fff8c5;border:1px solid #d4a72c;border-radius:6px;
       padding:8px 18px;margin:12px 0;font-size:13px}
.truncated{color:#9a6700;font-size:12px}
figure{display:inline-block;vertical-align:top;max-width:46%;margin:6px 8px 6px 0}
figure img{max-width:100%;border:1px solid #d0d7de;border-radius:4px}
figcaption{font-size:12px;color:#57606a}
footer{margin-top:28px;color:#57606a;font-size:12px;
       border-top:1px solid #d0d7de;padding-top:8px}
"""


def _status_badge(ctx: dict) -> tuple:
    """(css_class, text) for the report headline."""
    if ctx["identical"]:
        if ctx.get("sha_identical"):
            return "ok", "两文档完全相同（SHA-256 一致）"
        return "ok", "未发现差异"
    if ctx.get("differences"):
        return "diff", "发现差异"
    visual = ctx.get("visual")
    if visual and visual.get("changed_pages"):
        return "diff", "发现视觉差异"
    if ctx.get("missing_text_layer"):
        return "unknown", "无法断言无差异（两个文档都没有文本层）"
    return "ok", "未发现差异"


def _difference_section(difference: dict) -> str:
    kind_label = {
        "added": "新增页",
        "removed": "删除页",
        "changed": "修改页",
    }.get(difference.get("kind"), "变化页")
    rows = []
    for row in difference.get("lines") or []:
        op = row.get("op")
        text = html.escape(str(row.get("text") or ""))
        if op == "-":
            rows.append(f"<del>{text}</del>")
        elif op == "+":
            rows.append(f"<ins>{text}</ins>")
        else:
            rows.append(f'<span class="ctx">{text}</span>')
    body = "\n".join(rows)
    truncated = (
        '<p class="truncated">该页差异超过 '
        f"{MAX_LINES_PER_PAGE} 行，仅显示前 {MAX_LINES_PER_PAGE} 行。</p>"
        if difference.get("truncated")
        else ""
    )
    return (
        "<section>"
        f"<h2>第 {int(difference.get('page', 0))} 页 — {kind_label}</h2>"
        f'<pre class="diff">{body}</pre>'
        f"{truncated}"
        "</section>"
    )


def _visual_section(ctx: dict) -> str:
    visual = ctx.get("visual")
    if not visual:
        return ""
    pages = [page for page in visual.get("pages", []) if page.get("status") != "identical"]
    if not pages:
        return ""
    report_path = ctx["report_path"]
    tracker = ctx["_inline_tracker"]
    parts = ['<h2>视觉差异</h2>']
    for page in pages:
        status = page.get("status")
        number = int(page.get("page", 0))
        if status == "changed":
            label = (
                "像素差异 "
                f"{float(page.get('changed_ratio') or 0.0) * 100:.2f}%"
            )
            bbox = page.get("bbox")
            if bbox:
                label += "，变化区域 bbox=" + html.escape(str(list(bbox)))
        elif status == "size_mismatch":
            label = (
                "页面尺寸不一致（原始 "
                f"{page.get('original_size')}，修改 {page.get('modified_size')}）"
            )
        elif status == "added":
            label = "修改文档新增页"
        else:
            label = "原始文档页面在修改文档中缺失"
        parts.append("<section>")
        parts.append(f"<h3>第 {number} 页 — {html.escape(label)}</h3>")
        images = ctx.get("thumbs", {}).get(number) or {}
        figures = []
        for side, caption in (("original", "原始文档"), ("modified", "修改文档")):
            png_bytes = images.get(side)
            if not png_bytes:
                continue
            img_tag = _img_tag(
                png_bytes, report_path, f"p{number}_{side}", tracker
            )
            figures.append(
                f"<figure>{img_tag}<figcaption>{html.escape(caption)}</figcaption></figure>"
            )
        if figures:
            parts.extend(figures)
        else:
            parts.append('<p class="meta">（缩略图未生成）</p>')
        parts.append("</section>")
    return "\n".join(parts)


def _html_payload(ctx: dict) -> str:
    badge_class, badge_text = _status_badge(ctx)
    parts = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN"><head><meta charset="utf-8">',
        "<title>PDF 对比报告</title>",
        f"<style>{_HTML_STYLE}</style>",
        "</head><body>",
        "<h1>PDF 对比报告</h1>",
        '<p class="meta">'
        f"原始文档：{html.escape(str(ctx['original']))}<br>"
        f"修改文档：{html.escape(str(ctx['modified']))}<br>"
        f"模式：{html.escape(str(ctx['mode']))}"
        + (f"<br>视觉 DPI：{int(ctx['dpi'])}" if ctx.get("visual") else "")
        + "</p>",
        f'<div class="badge {badge_class}">{html.escape(badge_text)}</div>',
        _summary_table(ctx["summary"]),
    ]
    if ctx.get("missing_text_layer"):
        parts.append(
            '<div class="warnings"><strong>缺少文本层：</strong>'
            + html.escape(_MISSING_TEXT_WARNING)
            + "</div>"
        )
    warnings = ctx.get("warnings") or []
    if warnings:
        parts.append('<div class="warnings"><ul>')
        for warning in warnings:
            parts.append(f"<li>{html.escape(str(warning))}</li>")
        parts.append("</ul></div>")
    differences = ctx.get("differences") or []
    if differences:
        parts.append("<h2>文本差异</h2>")
        for difference in differences:
            parts.append(_difference_section(difference))
    visual_html = _visual_section(ctx)
    if visual_html:
        parts.append(visual_html)
    if ctx["identical"]:
        parts.append('<p class="meta">两份 PDF 内容相同，无需人工核对。</p>')
    parts.append(
        "<footer>"
        + html.escape(CONTENT_WARNING)
        + "<br>由 PDFeverything v2.1.0 生成；报告自包含，不引用外部资源。"
        + "</footer>"
    )
    parts.append("</body></html>")
    return "\n".join(parts)


def _json_payload(ctx: dict) -> dict:
    payload = {
        "original": str(ctx["original"]),
        "modified": str(ctx["modified"]),
        "mode": ctx["mode"],
        "identical": bool(ctx["identical"]),
        "missing_text_layer": bool(ctx["missing_text_layer"]),
        "summary": {
            key: int(ctx["summary"].get(key, 0))
            for key in (
                "pages_added",
                "pages_removed",
                "pages_modified",
                "words_added",
                "words_removed",
            )
        },
        "changed_pages": list(ctx.get("changed_pages") or []),
        "differences": ctx.get("differences") or [],
        "warnings": list(ctx.get("warnings") or []),
        "content_warning": CONTENT_WARNING,
    }
    visual = ctx.get("visual")
    if visual:
        payload["visual"] = {
            "dpi": int(visual["dpi"]),
            "pages": visual["pages"],
        }
    return payload


def _write_report(ctx: dict) -> tuple:
    report_path: Path = ctx["report_path"]
    fmt = ctx["format"]
    if fmt == "json":
        data = json.dumps(
            _json_payload(ctx), ensure_ascii=False, indent=2
        ).encode("utf-8")
    else:
        data = _html_payload(ctx).encode("utf-8")
    if len(data) > MAX_REPORT_BYTES:
        # The inline-image budget should make this unreachable; if it ever does
        # happen, drop the inline images rather than emitting an unusable file.
        ctx["thumbs"] = {}
        ctx["_inline_tracker"] = {"bytes": 0}
        if fmt == "json":
            data = json.dumps(
                _json_payload(ctx), ensure_ascii=False, indent=2
            ).encode("utf-8")
        else:
            data = _html_payload(ctx).encode("utf-8")
    _atomic_write_bytes(report_path, data)
    return report_path, fmt


# ── result assembly ────────────────────────────────────────


def _empty_summary() -> dict:
    return {
        "pages_added": 0,
        "pages_removed": 0,
        "pages_modified": 0,
        "words_added": 0,
        "words_removed": 0,
    }


def _success_payload(
    *,
    identical: bool,
    mode: str,
    summary: dict,
    changed_pages: list,
    report_path: Any,
    report_format: Any,
    missing_text_layer: bool,
    warnings: list,
    differences: list,
    visual: Any,
) -> dict:
    payload = ok(
        identical=bool(identical),
        mode=mode,
        summary={
            key: int(summary.get(key, 0))
            for key in (
                "pages_added",
                "pages_removed",
                "pages_modified",
                "words_added",
                "words_removed",
            )
        },
        changed_pages=list(changed_pages),
        report=str(report_path) if report_path else None,
        report_format=report_format,
        missing_text_layer=bool(missing_text_layer),
        warnings=list(warnings),
        differences=list(differences),
    )
    if visual is not None:
        payload["visual"] = {
            "dpi": int(visual["dpi"]),
            "pages": visual["pages"],
        }
    return payload


def _emit_report(ctx: dict) -> tuple:
    if not ctx.get("report_path"):
        return None, None
    try:
        return _write_report(ctx)
    except PdfeError:
        raise
    except OSError as exc:
        raise PdfeError(
            "report_write_failed",
            f"无法写入报告: {exc}",
            "请检查输出目录是否存在，以及是否有写权限。",
        ) from None


def _report_context(
    original: Path,
    modified: Path,
    *,
    mode: str,
    dpi: int,
    identical: bool,
    summary: dict,
    changed_pages: list,
    missing_text_layer: bool,
    warnings: list,
    differences: list,
    visual: Any,
    thumbs: dict,
    report_path: Any,
    fmt: Any,
    sha_identical: bool = False,
) -> dict:
    return {
        "original": original,
        "modified": modified,
        "mode": mode,
        "dpi": dpi,
        "identical": identical,
        "sha_identical": sha_identical,
        "summary": summary,
        "changed_pages": changed_pages,
        "missing_text_layer": missing_text_layer,
        "warnings": warnings,
        "differences": differences,
        "visual": visual,
        "thumbs": thumbs,
        "report_path": report_path,
        "format": fmt,
        "_inline_tracker": {"bytes": 0},
    }


# ── public API ─────────────────────────────────────────────


def compare_pdfs(
    original_path,
    modified_path,
    output=None,
    mode="text",
    max_pages=300,
    dpi=96,
) -> dict:
    """Compare two PDFs and optionally write an HTML/JSON report.

    Args:
        original_path: baseline PDF (str or ``Path``).
        modified_path: PDF to compare against the baseline.
        output: optional report path; only ``.html`` and ``.json`` are
            supported.  ``".pdf"`` returns ``unsupported_report_format`` — M1
            has no permissively-licensed vector diff renderer.
        mode: ``"text"`` (default), ``"visual"`` or ``"both"``.
        max_pages: reject documents with more pages than this (default 300).
        dpi: visual-render resolution, clamped to 72–200 (default 96).

    Returns:
        On success::

            {"success": True, "identical": bool, "mode": str,
             "summary": {"pages_added", "pages_removed", "pages_modified",
                         "words_added", "words_removed"},
             "changed_pages": [...], "report": path | None,
             "report_format": "html" | "json" | None,
             "missing_text_layer": bool, "warnings": [...],
             "differences": [{"page", "kind", "lines", "truncated"}, ...],
             "visual": {"dpi", "pages"} | absent}

        ``differences`` is the text-diff detail (at most 200 lines per page,
        ``truncated`` marks the cut).  ``visual.pages`` reports per-page pixel
        status (``identical`` / ``changed`` / ``size_mismatch`` / ``added`` /
        ``removed``), ``changed_ratio`` and the changed-region ``bbox`` in
        rendered pixels.

        Byte-identical inputs short-circuit to ``identical=True`` with an
        all-zero summary.  When both documents lack a text layer the result is
        never reported as identical — the report carries a warning instead.
    """
    warnings: list = []
    try:
        source = _as_path(original_path)
        modified = _as_path(modified_path)
        _require_file(source)
        _require_file(modified)

        mode_name = str(mode or "text").strip().lower()
        if mode_name not in MODES:
            return error(
                "invalid_mode",
                f"未知对比模式: {mode!r}",
                "可选: text / visual / both。",
            )
        try:
            dpi_value = int(dpi)
        except (TypeError, ValueError):
            return error(
                "invalid_parameter",
                "dpi 必须是数字（72–200）。",
                "例如 dpi=96；超出范围会被自动收敛到 72–200。",
            )
        dpi_value = max(DPI_MIN, min(DPI_MAX, dpi_value))
        try:
            max_pages_value = int(max_pages)
        except (TypeError, ValueError):
            return error(
                "invalid_parameter",
                "max_pages 必须是正整数。",
                f"默认 {300}；调大后才能对比更大的文档。",
            )
        if max_pages_value < 1:
            return error(
                "invalid_parameter",
                "max_pages 必须大于 0。",
                "默认 300；调大后才能对比更大的文档。",
            )

        report_path = None
        fmt = None
        if output is not None and str(output).strip():
            report_path = _as_path(output)
            if _same_path(report_path, source) or _same_path(report_path, modified):
                return error(
                    "same_input_output",
                    "报告输出路径不能与输入 PDF 相同。",
                    "请换一个输出路径，避免覆盖原始文件。",
                )
            fmt = _report_format_for(report_path)

        if _is_encrypted(source) or _is_encrypted(modified):
            return error(
                "encrypted_pdf",
                "PDF 受密码保护，请先用 decrypt 移除密码再对比。",
                "加密文档无法读取页面内容。",
            )

        # 1) Byte-identical short-circuit — no diff work, no page-limit failure.
        if _sha256(source) == _sha256(modified):
            summary = _empty_summary()
            ctx = _report_context(
                source,
                modified,
                mode=mode_name,
                dpi=dpi_value,
                identical=True,
                summary=summary,
                changed_pages=[],
                missing_text_layer=False,
                warnings=warnings,
                differences=[],
                visual=None,
                thumbs={},
                report_path=report_path,
                fmt=fmt,
                sha_identical=True,
            )
            written_path, written_format = _emit_report(ctx)
            return _success_payload(
                identical=True,
                mode=mode_name,
                summary=summary,
                changed_pages=[],
                report_path=written_path,
                report_format=written_format,
                missing_text_layer=False,
                warnings=warnings,
                differences=[],
                visual=None,
            )

        # 2) Extract text once: page counts, text diff and missing-layer flag.
        texts_a = _page_texts(source, max_pages_value)
        texts_b = _page_texts(modified, max_pages_value)
        missing_text_layer = not _has_text_layer(texts_a) and not _has_text_layer(
            texts_b
        )

        visual_info = None
        thumbs: dict = {}
        want_visual = mode_name in ("visual", "both")
        if want_visual:
            try:
                visual_info = _visual_diff(
                    source,
                    modified,
                    dpi_value,
                    thumbs if fmt == "html" else None,
                )
            except Exception as exc:  # noqa: BLE001 - degrade, never fail a compare
                logger.exception("visual comparison failed")
                warnings.append(
                    f"视觉对比失败（{type(exc).__name__}: {exc}），已仅使用文本对比结果。"
                )
                visual_info = None

        text_info = None
        if mode_name in ("text", "both") or visual_info is None:
            # A broken page can make the pixel diff fail even though extraction
            # works; degrade to the text diff rather than returning nothing.
            text_info = _text_diff(texts_a, texts_b)

        if missing_text_layer:
            warnings.append(_MISSING_TEXT_WARNING)
            if visual_info is not None:
                warnings.append(_MISSING_TEXT_VISUAL_HINT)

        # 3) Compose summary / changed pages / differences from what ran.
        if text_info is not None and visual_info is not None:
            changed = sorted(
                set(text_info["changed_pages"]) | set(visual_info["changed_pages"])
            )
            summary = dict(text_info["summary"])
            summary["pages_added"] = max(
                summary["pages_added"], visual_info["summary"]["pages_added"]
            )
            summary["pages_removed"] = max(
                summary["pages_removed"], visual_info["summary"]["pages_removed"]
            )
            summary["pages_modified"] = len(changed)
            differences = text_info["differences"]
            identical = (
                text_info["identical"]
                and visual_info["identical"]
                and not missing_text_layer
            )
        elif text_info is not None:
            changed = text_info["changed_pages"]
            summary = text_info["summary"]
            differences = text_info["differences"]
            identical = text_info["identical"] and not missing_text_layer
        elif visual_info is not None:  # pragma: no cover - visual is best-effort
            changed = visual_info["changed_pages"]
            summary = visual_info["summary"]
            differences = []
            identical = visual_info["identical"] and not missing_text_layer
        else:  # pragma: no cover - only reachable if text extraction also failed
            return error(
                "internal_error",
                "对比未能执行：文本与视觉对比都不可用。",
                "请确认输入是有效的 PDF。",
            )

        ctx = _report_context(
            source,
            modified,
            mode=mode_name,
            dpi=dpi_value,
            identical=identical,
            summary=summary,
            changed_pages=changed,
            missing_text_layer=missing_text_layer,
            warnings=warnings,
            differences=differences,
            visual=visual_info,
            thumbs=thumbs,
            report_path=report_path,
            fmt=fmt,
        )
        written_path, written_format = _emit_report(ctx)
        return _success_payload(
            identical=identical,
            mode=mode_name,
            summary=summary,
            changed_pages=changed,
            report_path=written_path,
            report_format=written_format,
            missing_text_layer=missing_text_layer,
            warnings=warnings,
            differences=differences,
            visual=visual_info,
        )

    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:  # noqa: BLE001 - the channel contract is a dict
        logger.exception("compare_pdfs failed")
        return error(
            "internal_error",
            f"PDF 对比失败: {exc}",
            "请确认输入是有效的 PDF；若问题持续，请提供文件以便排查。",
        )
