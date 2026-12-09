"""N-up / booklet imposition (v2.1.0).

Pure PyMuPDF: each output sheet is a fresh page, source pages are placed with
``show_pdf_page(..., keep_proportion=True)`` so wide/landscape pages shrink to
fit their cell instead of being cropped.

Two shapes:

* grid layouts (``2x1`` / ``2x2`` and the per-sheet variants) - portrait paper,
  reading order left-to-right/top-to-bottom, unused slots stay empty;
* ``booklet`` - landscape paper, two pages per face, page count padded to a
  multiple of four; printing the result double-sided (short-edge flip) and
  folding the stack yields a booklet.  Face ``i`` (0-based) is ``[n-i, i+1]``
  for even ``i`` and ``[i+1, n-i]`` for odd ``i`` (1-based original numbers,
  ``n`` = padded page count).

Public contract matches ``core.errors``: a plain dict on every path, with
``{"success": False, "code", "error", "hint"}`` for expected failures.  The
input PDF is never modified; output is written through a same-directory
tempfile and ``os.replace``.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from .errors import PdfeError, error, ok
from .utils import check_input, ensure_output_dir

logger = logging.getLogger(__name__)

#: Paper sizes in PDF points, portrait orientation (width, height).
PAPER_SIZES = {
    "a4": (595.28, 841.89),
    "a3": (841.89, 1190.55),
    "letter": (612.0, 792.0),
}

#: Grid layout name -> (columns, rows).  ``2x3`` is the layout implied by
#: ``per_sheet=6`` (2 columns, 3 rows) on portrait paper.
GRID_LAYOUTS = {
    "2x1": (2, 1),
    "2x2": (2, 2),
    "2x3": (2, 3),
    "2x4": (2, 4),
    "3x3": (3, 3),
    "4x4": (4, 4),
}

#: ``per_sheet`` -> layout name, used when ``layout=None``.
PER_SHEET_LAYOUT = {2: "2x1", 4: "2x2", 6: "2x3", 8: "2x4", 9: "3x3", 16: "4x4"}

_BOOKLET = "booklet"
_MIN_CELL_SIZE = 1.0  # pt; below this the margins/gap impossible to honour


# ── helpers ────────────────────────────────────────────────


def _as_path(value: Any) -> Path:
    return value if isinstance(value, Path) else Path(str(value)).expanduser()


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


def _normalize_layout(layout, per_sheet) -> str:
    """Resolve ``layout`` / ``per_sheet`` into a canonical layout name."""
    if layout is None or (isinstance(layout, str) and not layout.strip()):
        mapping = per_sheet
        if isinstance(mapping, str):
            try:
                mapping = int(mapping)
            except (TypeError, ValueError):
                mapping = None
        if isinstance(mapping, bool):
            mapping = None
        if isinstance(mapping, int) and mapping in PER_SHEET_LAYOUT:
            return PER_SHEET_LAYOUT[mapping]
        raise PdfeError(
            "invalid_layout",
            "layout=None 时必须提供 per_sheet（2/4/6/8/9/16）。",
            "或直接指定 layout: 2x1 / 2x2 / booklet。",
        )
    name = str(layout).strip().lower()
    if name == _BOOKLET:
        return _BOOKLET
    if name in GRID_LAYOUTS:
        return name
    raise PdfeError(
        "invalid_layout",
        f"不支持的拼版方式: {layout!r}",
        "可选: 2x1 / 2x2 / booklet；省略 layout 时 per_sheet 可用 2/4/6/8/9/16。",
    )


def _normalize_number(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise PdfeError(
            "invalid_parameter",
            f"{name} 必须是数字（单位 pt）。",
            "例如 margin=18、gap=8。",
        ) from None
    return max(0.0, number)


def _save_atomic(doc, output_path: Path) -> None:
    """Save a fitz document through a same-directory tempfile + ``os.replace``."""
    parent = output_path.parent
    ensure_output_dir(parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.", suffix=".pdf.tmp", dir=str(parent)
    )
    os.close(fd)
    try:
        doc.save(tmp_name, garbage=3, deflate=True)
        os.replace(tmp_name, output_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _open_source(source: Path):
    import fitz

    try:
        return fitz.open(str(source))
    except Exception as exc:
        raise PdfeError(
            "invalid_pdf",
            f"无法读取 PDF: {exc}",
            "请确认输入是有效的 PDF 文件。",
        ) from None


def _cell_rects(page_width: float, page_height: float, cols: int, rows: int,
                margin: float, gap: float) -> list:
    """Grid cell rectangles in reading order (left→right, top→bottom)."""
    import fitz

    cell_w = (page_width - 2.0 * margin - (cols - 1) * gap) / cols
    cell_h = (page_height - 2.0 * margin - (rows - 1) * gap) / rows
    if cell_w < _MIN_CELL_SIZE or cell_h < _MIN_CELL_SIZE:
        raise PdfeError(
            "invalid_parameter",
            "页边距/间距过大，单元格没有可用空间。",
            "请减小 margin / gap，或换用更大的纸张。",
        )
    rects = []
    for slot in range(cols * rows):
        row, col = divmod(slot, cols)
        x0 = margin + col * (cell_w + gap)
        y0 = margin + row * (cell_h + gap)
        rects.append(fitz.Rect(x0, y0, x0 + cell_w, y0 + cell_h))
    return rects


def _place_page(target, src_doc, pno: int, rect) -> None:
    """Place one source page into a cell; never crop, never abort the run."""
    try:
        target.show_pdf_page(rect, src_doc, pno, keep_proportion=True)
    except Exception as exc:  # damaged single page must not lose the others
        logger.warning("show_pdf_page failed for page %s: %s", pno + 1, exc)


# ── public API ─────────────────────────────────────────────


def impose_pdf(
    input_path,
    output_path,
    layout="2x2",
    margin=18.0,
    gap=8.0,
    paper="a4",
    per_sheet=None,
) -> dict:
    """Impose a PDF as a grid N-up or as a booklet.

    Args:
        input_path: source PDF (str or ``Path``); never modified.
        output_path: destination PDF; must differ from ``input_path``.
        layout: ``"2x1"`` / ``"2x2"`` / ``"booklet"``.  ``None`` falls back to
            ``per_sheet`` (2→2x1, 4→2x2, 6→2x3, 8→2x4, 9→3x3, 16→4x4).
        margin: page margin around the grid, in points (clamped to >= 0).
        gap: spacing between cells, in points (clamped to >= 0).
        paper: ``"a4"`` / ``"a3"`` / ``"letter"``.  Grids use portrait paper,
            booklets use landscape.
        per_sheet: pages per sheet when ``layout`` is omitted.

    Returns:
        ``{"success": True, "output", "layout", "sheets", "sides",
        "blank_pages"}``.

        * grid: ``sheets == sides ==`` number of output pages,
          ``blank_pages`` is 0 (unused slots are not pages);
        * booklet: ``sides`` == number of output pages, ``sheets`` ==
          ``sides // 2`` (front/back), ``blank_pages`` == pages added to pad
          the source page count to a multiple of 4.
    """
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

        layout_name = _normalize_layout(layout, per_sheet)

        paper_key = str(paper or "").strip().lower()
        if paper_key not in PAPER_SIZES:
            return error(
                "invalid_paper",
                f"未知纸张: {paper!r}",
                "支持 a4 / a3 / letter。",
            )
        margin_value = _normalize_number(margin, "margin")
        gap_value = _normalize_number(gap, "gap")

        if _is_encrypted(source):
            return error(
                "encrypted_pdf",
                "PDF 受密码保护，请先用 decrypt 移除密码再拼版。",
                "加密文档无法读取页面内容。",
            )

        if layout_name == _BOOKLET:
            stats = _impose_booklet(
                source, destination, paper_key, margin_value, gap_value
            )
        else:
            stats = _impose_grid(
                source, destination, layout_name, paper_key, margin_value, gap_value
            )
        return ok(output=str(destination), layout=layout_name, **stats)

    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:  # noqa: BLE001 - the channel contract is a dict
        logger.exception("impose_pdf failed")
        return error(
            "internal_error",
            f"拼版失败: {exc}",
            "请确认输入是有效的 PDF；若问题持续，请提供文件以便排查。",
        )


# ── layout implementations ─────────────────────────────────


def _impose_grid(source: Path, destination: Path, layout_name: str,
                 paper: str, margin: float, gap: float) -> dict:
    """Place pages in reading order, ``cols * rows`` per sheet."""
    import fitz

    sheet_w, sheet_h = PAPER_SIZES[paper]          # portrait paper for N-up
    cols, rows = GRID_LAYOUTS[layout_name]
    per_sheet = cols * rows
    rects = _cell_rects(sheet_w, sheet_h, cols, rows, margin, gap)

    src_doc = _open_source(source)
    try:
        total = src_doc.page_count
        if total < 1:
            raise PdfeError(
                "empty_pdf", "输入 PDF 没有页面，无法拼版。", "请确认文件内容完整。"
            )
        sheets = (total + per_sheet - 1) // per_sheet
        out_doc = fitz.open()
        try:
            for sheet_index in range(sheets):
                sheet = out_doc.new_page(width=sheet_w, height=sheet_h)
                for slot in range(per_sheet):
                    pno = sheet_index * per_sheet + slot
                    if pno >= total:
                        break
                    _place_page(sheet, src_doc, pno, rects[slot])
            _save_atomic(out_doc, destination)
        finally:
            out_doc.close()
    finally:
        src_doc.close()

    return {"sheets": sheets, "sides": sheets, "blank_pages": 0}


def _impose_booklet(source: Path, destination: Path, paper: str,
                    margin: float, gap: float) -> dict:
    """Landscape, two pages per face, padded to a multiple of four."""
    import fitz

    portrait_w, portrait_h = PAPER_SIZES[paper]
    sheet_w, sheet_h = portrait_h, portrait_w    # booklet paper is landscape
    cell_w = (sheet_w - 2.0 * margin - gap) / 2.0
    cell_h = sheet_h - 2.0 * margin
    if cell_w < _MIN_CELL_SIZE or cell_h < _MIN_CELL_SIZE:
        raise PdfeError(
            "invalid_parameter",
            "页边距/间距过大，booklet 单元格没有可用空间。",
            "请减小 margin / gap，或换用更大的纸张。",
        )
    left_rect = fitz.Rect(margin, margin, margin + cell_w, margin + cell_h)
    right_rect = fitz.Rect(
        margin + cell_w + gap, margin,
        margin + cell_w + gap + cell_w, margin + cell_h,
    )

    src_doc = _open_source(source)
    try:
        total = src_doc.page_count
        if total < 1:
            raise PdfeError(
                "empty_pdf", "输入 PDF 没有页面，无法拼版。", "请确认文件内容完整。"
            )
        remainder = total % 4
        padded = total if remainder == 0 else total + (4 - remainder)
        blank_pages = padded - total
        faces = padded // 2
        out_doc = fitz.open()
        try:
            for face_index in range(faces):
                sheet = out_doc.new_page(width=sheet_w, height=sheet_h)
                if face_index % 2 == 0:
                    pair = (padded - face_index, face_index + 1)
                else:
                    pair = (face_index + 1, padded - face_index)
                for cell_index, page_number in enumerate(pair):
                    if page_number > total:      # padding: leave the cell blank
                        continue
                    rect = left_rect if cell_index == 0 else right_rect
                    _place_page(sheet, src_doc, page_number - 1, rect)
            _save_atomic(out_doc, destination)
        finally:
            out_doc.close()
    finally:
        src_doc.close()

    return {"sheets": faces // 2, "sides": faces, "blank_pages": blank_pages}
