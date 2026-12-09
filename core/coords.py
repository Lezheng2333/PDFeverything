"""Normalized (0–1) page coordinates ↔ unrotated PDF points.

The public v2.1.0 APIs (redaction, visual signatures, URL pages, …) accept
coordinates normalized to the **displayed** page: origin at the top-left of the
page as the reader sees it, x to the right, y down.  PyMuPDF's editing APIs
(``add_redact_annot``, ``insert_image``, …) work in the page's **unrotated**
coordinate system, so a ``/Rotate 90`` page needs ``derotation_matrix``.
Passing displayed coordinates straight to the editing API redacts the wrong
spot on 90/270 pages — hence this single conversion point with unit tests on
0/90/180/270.

The returned rects are in unrotated PDF points, i.e. the same space as
``page.search_for()`` results.
"""

from __future__ import annotations

from typing import Sequence

import fitz

_EPS = 1e-9
_TEXT = "归一化坐标必须在 0–1 内，且 width/height > 0"


def _validate(values: Sequence[float]) -> None:
    if len(values) != 4:
        raise ValueError("坐标必须是 4 个数字: x, y, width, height")
    try:
        nums = [float(v) for v in values]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"坐标必须是数字: {exc}") from exc
    for v in nums:
        if not (0.0 <= v <= 1.0):
            raise ValueError(_TEXT)
    if nums[2] <= 0 or nums[3] <= 0:
        raise ValueError(_TEXT)
    if nums[0] + nums[2] > 1.0 + _EPS or nums[1] + nums[3] > 1.0 + _EPS:
        raise ValueError("归一化矩形超出页面范围")


def normalized_rect(page: "fitz.Page", x: float, y: float,
                    width: float, height: float) -> fitz.Rect:
    """Convert a normalized display-page rect to unrotated PDF points.

    Raises ``ValueError`` when a value is outside 0–1, when width/height are
    not positive, or when the rectangle leaves the page.
    """
    _validate([x, y, width, height])
    x, y, width, height = float(x), float(y), float(width), float(height)
    r = page.rect  # display orientation — already includes /Rotate
    vis = fitz.Rect(
        r.x0 + x * r.width,
        r.y0 + y * r.height,
        r.x0 + (x + width) * r.width,
        r.y0 + (y + height) * r.height,
    )
    return (vis * page.derotation_matrix).normalize()


def normalized_bbox(page: "fitz.Page", bbox: Sequence[float]) -> fitz.Rect:
    """Convert a normalized ``[x0, y0, x1, y1]`` display rect to PDF points."""
    if bbox is None or len(bbox) != 4:
        raise ValueError("bbox 必须是 [x0, y0, x1, y1] 四个数字")
    x0, y0, x1, y1 = (float(v) for v in bbox)
    if x1 <= x0 or y1 <= y0:
        raise ValueError(_TEXT)
    return normalized_rect(page, x0, y0, x1 - x0, y1 - y0)


def rect_to_normalized(page: "fitz.Page", rect) -> list[float]:
    """Inverse mapping: unrotated PDF points → normalized display coordinates.

    Useful for verification and for tests that need to re-check a rect that was
    produced by :func:`normalized_rect`.
    """
    vis = fitz.Rect(rect) * page.rotation_matrix
    r = page.rect
    return [
        (vis.x0 - r.x0) / r.width,
        (vis.y0 - r.y0) / r.height,
        (vis.x1 - r.x0) / r.width,
        (vis.y1 - r.y0) / r.height,
    ]
