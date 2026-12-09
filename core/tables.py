"""Page-level table and figure-region extraction (v2.1.0 deep read).

This module wraps PyMuPDF's table finder with the same drawing budget used by
``core.pdf_ops``: a page whose vector-graphics count exceeds
``TABLE_MAX_DRAWINGS`` is skipped instead of spending seconds to tens of
seconds in layout analysis (measured: 600 lines ≈ 77 s).  The caller gets
``"skipped_reason": "too_many_drawings"`` and can still use the page text.

"Figures" only promises **regions**: the bbox of embedded images and detected
tables.  It does not extract data out of charts.

MuPDF prints a one-time "consider pymupdf_layout" notice to *stdout* the first
time table detection runs; on the MCP stdio channel that plain-text line breaks
the JSON-RPC stream.  Silencing it here (same technique as ``core/pdf_ops``) is
therefore mandatory, not cosmetic.
"""

from __future__ import annotations

import logging
import os

os.environ.setdefault("PYMUPDF_SUGGEST_LAYOUT_ANALYZER", "0")

import fitz  # noqa: E402  (PyMuPDF is a required dependency)

from .errors import ok  # noqa: E402

logger = logging.getLogger(__name__)

TABLE_MAX_DRAWINGS = 200
MAX_TABLES_PER_PAGE = 50


def _silence_mupdf_notices() -> None:
    for module_name in ("pymupdf", "fitz"):
        try:
            module = __import__(module_name)
            module.no_recommend_layout()
            return
        except Exception:
            continue


_silence_mupdf_notices()


def _count_drawings(page) -> int:
    """Number of vector drawings on the page — the cost signal for find_tables."""
    try:
        return len(page.get_cdrawings())
    except Exception:
        try:
            return len(page.get_drawings())
        except Exception:
            return 0


def _clean_rows(raw) -> list:
    """Normalize ``Table.extract()`` output into a list of string rows."""
    rows: list = []
    for row in raw or []:
        if not isinstance(row, (list, tuple)):
            continue
        rows.append(["" if cell is None else str(cell).strip() for cell in row])
    # Drop table-finder padding rows at the bottom.
    while rows and not any(rows[-1]):
        rows.pop()
    return rows


def _trim_empty_columns(rows: list) -> list:
    """Remove all-empty leading/trailing columns (common on ruled forms)."""
    if not rows:
        return rows
    width = max(len(row) for row in rows)
    padded = [row + [""] * (width - len(row)) for row in rows]
    while width and not any(row[0] for row in padded):
        padded = [row[1:] for row in padded]
        width -= 1
    while width and not any(row[-1] for row in padded):
        padded = [row[:-1] for row in padded]
        width -= 1
    return padded


def page_tables(page, max_drawings=200) -> dict:
    """Detect tables on one page: bbox + header + rows.

    Returns ``{"success": True, "tables": [...], "skipped_reason": None}``.
    Each table is ``{"bbox": [x0, y0, x1, y1], "header": [...], "rows": [[...]],
    "row_count": int, "col_count": int}`` with coordinates in unrotated PDF
    points.  When the page has more than ``max_drawings`` vector drawings the
    detector is skipped and ``skipped_reason`` is ``"too_many_drawings"``.
    """
    try:
        try:
            budget = int(max_drawings)
        except (TypeError, ValueError):
            budget = TABLE_MAX_DRAWINGS
        budget = max(0, budget)

        if _count_drawings(page) > budget:
            return ok(tables=[], skipped_reason="too_many_drawings")

        try:
            finder = page.find_tables()
            raw_tables = list(getattr(finder, "tables", None) or [])
        except Exception as exc:
            # Table detection is best-effort: a page that the analyzer cannot
            # handle still yields text.
            logger.warning("find_tables failed: %s", type(exc).__name__)
            return ok(tables=[], skipped_reason=None)

        tables: list = []
        for table in raw_tables[:MAX_TABLES_PER_PAGE]:
            try:
                bbox = [round(float(value), 2) for value in table.bbox]
                extracted = table.extract()
            except Exception:
                continue
            rows = _clean_rows(extracted)
            if not rows or not any(cell for row in rows for cell in row):
                continue  # ruled box with no text: not a table for our purposes
            rows = _trim_empty_columns(rows)
            if not rows or not any(cell for row in rows for cell in row):
                continue
            header = rows[0]
            data_rows = rows[1:]
            tables.append({
                "bbox": bbox,
                "header": header,
                "rows": data_rows,
                "row_count": len(data_rows),
                "col_count": len(header),
            })
        return ok(tables=tables, skipped_reason=None)
    except Exception as exc:  # never let table detection break a read
        logger.warning("page_tables failed: %s", type(exc).__name__, exc_info=True)
        return ok(tables=[], skipped_reason=None)


def page_figures(page, include_images=True) -> list[dict]:
    """List figure regions on one page (images and tables), by bbox only.

    Each entry is ``{"type": "image"|"table", "bbox": [x0, y0, x1, y1], ...}``
    in unrotated PDF points.  Image entries also carry ``image_index`` /
    ``width`` / ``height``; table entries carry ``row_count`` / ``col_count``.
    No pixel data and no chart semantics are promised here.
    """
    figures: list = []
    try:
        if include_images:
            try:
                infos = page.get_image_info(xrefs=True) or []
            except Exception:
                infos = []
            for index, info in enumerate(infos):
                try:
                    bbox = [round(float(value), 2) for value in info.get("bbox", ())]
                except (TypeError, ValueError):
                    continue
                if len(bbox) != 4:
                    continue
                figures.append({
                    "type": "image",
                    "bbox": bbox,
                    "image_index": index,
                    "width": int(info.get("width") or 0),
                    "height": int(info.get("height") or 0),
                })
    except Exception:
        logger.debug("image figure detection failed", exc_info=True)

    try:
        table_result = page_tables(page)
        for table in table_result.get("tables") or []:
            figures.append({
                "type": "table",
                "bbox": table["bbox"],
                "row_count": table["row_count"],
                "col_count": table["col_count"],
            })
    except Exception:
        logger.debug("table figure detection failed", exc_info=True)

    return figures
