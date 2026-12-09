"""AcroForm filling — pypdf implementation for PDFeverything v2.1.0.

Public contract (see ``core.errors``): every function returns a plain dict;
expected failures are ``{"success": False, "code", "error", "hint"}``.  The
input PDF is never modified: the output is written to a same-directory
``tempfile.mkstemp`` file and moved into place with ``os.replace``.

XFA forms are refused explicitly (``unsupported_xfa``): pypdf cannot fill them,
and writing an AcroForm value next to an XFA payload produces a document that
still shows the old values in real viewers.

``pypdf`` / PyMuPDF are imported lazily inside the public entry point; this
module may be imported on the GUI startup path and must not slow it down.
"""

from __future__ import annotations

import inspect
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping

from .errors import PdfeError, error, ok
from .utils import check_input, ensure_output_dir

logger = logging.getLogger(__name__)

#: Message required by the task spec (§6.11) for XFA input.
XFA_MESSAGE = (
    "不支持 XFA 表单；请先用 AcroForm 工具扁平化，或让表单提供方导出 AcroForm 版本。"
)

_ON_VALUES = frozenset({"on", "yes", "true", "1"})
_OFF_VALUES = frozenset({"off", "no", "false", "0"})
_BUTTON_PUSHBUTTON_FLAG = 1 << 16          # /Ff bit 17: push button, no value


# ── small helpers ──────────────────────────────────────────


def _as_path(value: Any) -> Path:
    return value if isinstance(value, Path) else Path(str(value)).expanduser()


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _is_encrypted(path: Path) -> bool:
    """True when a password is required to read the PDF.

    PyMuPDF is asked first because it is what every other operation in this
    project uses; pypdf is the fallback for files MuPDF refuses to open.
    """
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


def _supports_flatten() -> bool:
    """Does this pypdf version expose ``flatten=`` on the form API?"""
    from pypdf import PdfWriter

    try:
        params = inspect.signature(PdfWriter.update_page_form_field_values).parameters
    except (TypeError, ValueError):  # pragma: no cover - exotic pypdf builds
        return False
    return "flatten" in params


def _atomic_write(output_path: Path, write_fn: Callable[[Any], None]) -> None:
    """Write via a same-directory tempfile, then ``os.replace``."""
    parent = output_path.parent
    ensure_output_dir(parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.", suffix=".pdf.tmp", dir=str(parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            write_fn(handle)
        os.replace(tmp_name, output_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve(value: Any) -> Any:
    """Dereference an indirect PDF object (pypdf exposes ``get_object``)."""
    getter = getattr(value, "get_object", None)
    if callable(getter):
        try:
            return getter()
        except Exception:
            return value
    return value


def _int_flag(value: Any) -> int:
    value = _resolve(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _field_states(field: Mapping) -> list:
    """Available appearance states of a checkbox/radio field (``/AS`` names)."""
    try:
        raw = field.get("/_States_")
    except Exception:
        raw = None
    if not raw:
        return []
    try:
        return [str(state) for state in raw]
    except TypeError:
        return []


def _on_state(field: Mapping) -> str:
    """The /AS name that counts as "checked" for this button field."""
    states = _field_states(field)
    if "/Yes" in states:
        return "/Yes"
    for state in states:
        if state != "/Off":
            return state
    return "/Yes"


def _map_button_value(name: str, raw: Any, field: Mapping) -> str:
    """Translate a user value into the checkbox's /AS name.

    ``"on"/"yes"/"true"/"1"`` → checked state (``/Yes`` for PyMuPDF widgets),
    ``"off"/"no"/"false"/"0"`` → ``/Off``; everything else is an error so a
    typo cannot silently un-check a box.
    """
    if isinstance(raw, bool):
        return _on_state(field) if raw else "/Off"
    token = str(raw).strip().lower()
    if token in _ON_VALUES:
        return _on_state(field)
    if token in _OFF_VALUES:
        return "/Off"
    states = _field_states(field)
    raise PdfeError(
        "invalid_field_value",
        f"字段 {name!r} 是复选框，值 {raw!r} 无效。",
        "复选框只接受 on/yes/true/1（选中）或 off/no/false/0（取消选中）"
        + (f"；该字段的可用状态: {', '.join(states)}" if states else ""),
    )


def _normalize_value(name: str, raw: Any, field: Mapping) -> tuple[Any, Any, bool]:
    """Validate one field value.

    Returns ``(value_to_write, user_facing_value, is_checkbox)``.  Raises
    ``PdfeError`` for values pypdf cannot apply.
    """
    field_type = _resolve(field.get("/FT"))
    if field_type == "/Btn":
        state = _map_button_value(name, raw, field)
        return state, state.lstrip("/"), True
    if field_type in ("/Tx", "/Ch", None):
        if isinstance(raw, Mapping) or raw is None:
            raise PdfeError(
                "invalid_field_value",
                f"字段 {name!r} 是文本字段，值 {raw!r} 无效。",
                "文本字段需要字符串（或数字/布尔），不能是对象。",
            )
        if isinstance(raw, (list, tuple)):
            if field_type != "/Ch":
                raise PdfeError(
                    "invalid_field_value",
                    f"字段 {name!r} 是文本字段，值 {raw!r} 无效。",
                    "只有列表选择字段（/Ch）才接受列表值。",
                )
            text_values = [str(item) for item in raw]
            joined = "、".join(text_values)
            return text_values, joined, False
        text = str(raw)
        return text, text, False
    # Signature fields (/Sig) and unknown field types cannot be filled: skip
    # them explicitly instead of dropping the value silently.
    raise PdfeError(
        "unsupported_field_type",
        f"字段 {name!r} 的类型 {field_type} 暂不支持填写。",
        "本工具只支持文本字段、列表字段与复选框/单选按钮。",
    )


def _squash(value: str) -> str:
    """Whitespace-insensitive form used for the "is the text visible?" check."""
    return re.sub(r"\s+", "", value or "")


def _read_back_fields(output_path: Path, names: list) -> dict:
    """Re-open the output and read each field's ``/V`` back through pypdf."""
    result: dict = {}
    try:
        from pypdf import PdfReader

        fields = PdfReader(str(output_path)).get_fields() or {}
    except Exception as exc:  # verification must never mask a successful write
        logger.warning("form read-back failed: %s", exc)
        return result
    for name in names:
        field = fields.get(name)
        if field is None:
            continue
        try:
            value = _resolve(field.get("/V"))
        except Exception:
            continue
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            result[name] = [str(item) for item in value]
        else:
            text = str(value)
            if text.startswith("/"):
                text = text[1:]
            result[name] = text
    return result


def _text_visible(output_path: Path, text_values: list) -> bool:
    """Is every filled text value actually rendered on some output page?

    pypdf writes the value into ``/V`` *and* builds an appearance stream; the
    second part can silently fail for damaged /DA fonts.  Eyeballing the
    rendered page through MuPDF is the only honest verification, so the check
    squashes all whitespace (appearance streams may wrap lines).
    """
    values = [_squash(str(value)) for value in text_values if str(value)]
    if not values:
        return True
    try:
        import fitz

        doc = fitz.open(str(output_path))
        try:
            haystack = _squash(
                "\n".join(page.get_text("text") or "" for page in doc)
            )
        finally:
            doc.close()
    except Exception as exc:
        logger.warning("text visibility check failed: %s", exc)
        return False
    return all(value in haystack for value in values)


# ── public API ─────────────────────────────────────────────


def fill_pdf_form(
    input_path,
    output_path,
    field_values,
    flatten=False,
) -> dict:
    """Fill an AcroForm PDF and verify the result.

    Args:
        input_path: source PDF (str or ``Path``); never modified.
        output_path: destination PDF; must differ from ``input_path``.
        field_values: ``{field_name: value}``.  Text fields take strings;
            checkboxes take ``"on"/"yes"/"true"/"1"`` or
            ``"off"/"no"/"false"/"0"``.
        flatten: also bake a static copy of each field appearance into the page
            content stream (pypdf >= 6.14 supports this natively).

    Returns:
        On success::

            {"success": True, "output": str, "filled": {...},
             "skipped": [...], "field_count": int,
             "verification": {"fields_read_back": {...},
                              "text_visible": True}}

        ``field_count`` is the number of AcroForm fields in the document.
        Read-only and unsupported fields are listed in ``skipped``; unknown
        field names are an error (never silently dropped).

        On an expected failure the standard ``code`` / ``error`` / ``hint``
        payload is returned.  If the value was written but cannot be found in
        the rendered page text, ``success`` is False with
        ``code="appearance_not_rendered"`` while still returning ``output``
        and ``verification``.
    """
    warnings: list = []
    try:
        source = _as_path(input_path)
        destination = _as_path(output_path)

        try:
            check_input(source)
        except FileNotFoundError as exc:
            return error("not_found", str(exc), "请检查输入路径是否指向一个存在的 PDF 文件。")
        if not source.is_file():
            return error("not_found", f"不是文件: {source}", "请检查输入路径是否指向一个存在的 PDF 文件。")
        if _same_path(source, destination):
            return error(
                "same_input_output",
                "输出路径不能与输入文件相同。",
                "请换一个输出文件名；本工具不会修改原始 PDF。",
            )
        if field_values is None or not isinstance(field_values, Mapping):
            return error(
                "invalid_field_values",
                "field_values 必须是「字段名 → 值」的对象（dict）。",
                '示例: {"name": "张三", "agree": "on"}',
            )
        if not field_values:
            return error(
                "no_field_values",
                "field_values 不能为空。",
                "请至少提供一个字段名与值。",
            )
        if _is_encrypted(source):
            return error(
                "encrypted_pdf",
                "PDF 受密码保护，请先用 decrypt 移除密码再填写表单。",
                "加密文档无法读取 AcroForm 字段。",
            )

        from pypdf import PdfReader, PdfWriter

        try:
            reader = PdfReader(str(source))
        except Exception as exc:
            return error("invalid_pdf", f"无法读取 PDF: {exc}", "请确认输入是有效的 PDF 文件。")
        if getattr(reader, "is_encrypted", False):
            return error(
                "encrypted_pdf",
                "PDF 受密码保护，请先用 decrypt 移除密码再填写表单。",
                "加密文档无法读取 AcroForm 字段。",
            )

        try:
            root = reader.trailer["/Root"]
        except Exception as exc:
            return error("invalid_pdf", f"PDF 结构缺少 /Root: {exc}", "请确认输入是有效的 PDF 文件。")
        acro_form = _resolve(root.get("/AcroForm"))
        if acro_form is None:
            return error(
                "no_acroform",
                "该 PDF 没有可填写的 AcroForm 表单字段。",
                "扫描件请先做表单识别；XFA 表单请让提供方导出 AcroForm 版本。",
            )
        if _resolve(acro_form.get("/XFA")) is not None:
            return error(
                "unsupported_xfa",
                XFA_MESSAGE,
                "pypdf 无法填写 XFA；请使用 Acrobat 等工具先扁平化或导出 AcroForm。",
            )

        try:
            fields = reader.get_fields() or {}
        except Exception as exc:
            return error("invalid_pdf", f"无法读取表单字段: {exc}", "表单结构可能损坏。")
        if not fields:
            return error(
                "no_acroform",
                "该 PDF 的 AcroForm 中没有任何字段。",
                "请确认表单确实包含可填写的字段。",
            )

        # ── validate everything before touching the writer ───────────────
        available = sorted(str(name) for name in fields)
        unknown = [name for name in field_values if name not in fields]
        if unknown:
            payload = error(
                "unknown_fields",
                "表单中不存在这些字段: " + ", ".join(str(n) for n in unknown),
                "可用字段: " + (", ".join(available) or "（无）"),
            )
            payload["available_fields"] = available
            return payload

        normalized: dict = {}
        display: dict = {}
        skipped: list = []
        checkbox_names: list = []
        for name, raw in field_values.items():
            field = fields[name]
            try:
                flags = _int_flag(field.get("/Ff"))
            except Exception:
                flags = 0
            if flags & 1:                                  # ReadOnly
                skipped.append(name)
                continue
            if _resolve(field.get("/FT")) == "/Btn" and flags & _BUTTON_PUSHBUTTON_FLAG:
                skipped.append(name)
                continue
            try:
                value, user_value, is_checkbox = _normalize_value(name, raw, field)
            except PdfeError as exc:
                if exc.code == "unsupported_field_type":
                    skipped.append(name)
                    continue
                raise
            normalized[name] = value
            display[name] = user_value
            if is_checkbox:
                checkbox_names.append(name)

        # ── write ────────────────────────────────────────────────────────
        writer = PdfWriter()
        writer.append(reader)
        writer.set_need_appearances_writer(True)
        # pypdf's page collection is a `_VirtualList`, not a `list`; passing it
        # directly hits the single-page branch and logs "No fields to update".
        pages = list(writer.pages)
        if flatten and not _supports_flatten():
            warnings.append(
                "当前 pypdf 版本不支持原生扁平化，已保留可编辑的表单字段；"
                "请升级 pypdf 或事后手动扁平化。"
            )
        if flatten and _supports_flatten():
            writer.update_page_form_field_values(
                pages, normalized, auto_regenerate=True, flatten=True
            )
        else:
            writer.update_page_form_field_values(
                pages, normalized, auto_regenerate=True
            )

        _atomic_write(destination, writer.write)

        # ── verify ───────────────────────────────────────────────────────
        field_count = len(fields)
        read_back = _read_back_fields(destination, list(display))
        text_values = [
            normalized[name]
            for name in display
            if name not in checkbox_names and isinstance(normalized[name], str)
        ]
        visible = _text_visible(destination, text_values)
        verification = {"fields_read_back": read_back, "text_visible": visible}

        if not visible:
            payload = error(
                "appearance_not_rendered",
                "字段值已写入，但输出页面没有显示这些文字，多数查看器会看不到填写结果。",
                "该表单的字段外观（/DA 字体或 /AP 流）可能损坏；可尝试 flatten=True，"
                "或换用其它 PDF 工具确认。",
            )
            payload.update(
                {
                    "output": str(destination),
                    "filled": display,
                    "skipped": skipped,
                    "field_count": field_count,
                    "verification": verification,
                }
            )
            if warnings:
                payload["warnings"] = warnings
            return payload

        payload = ok(
            output=str(destination),
            filled=display,
            skipped=skipped,
            field_count=field_count,
            verification=verification,
        )
        if warnings:
            payload["warnings"] = warnings
        return payload

    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:  # noqa: BLE001 - the channel contract is a dict
        logger.exception("fill_pdf_form failed")
        return error(
            "internal_error",
            f"填写表单失败: {exc}",
            "请确认输入是有效的 AcroForm PDF；若问题持续，请提供文件以便排查。",
        )
