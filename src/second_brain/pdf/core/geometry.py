"""Small helpers for rectangles."""

from __future__ import annotations

from collections.abc import Iterable

from second_brain.pdf.core.model import Rect

# Repeated headers and footers are only searched outside of these limits.
HEADER_BOTTOM = 0.09  # share of the page height
FOOTER_TOP = 0.91


def in_footer(rect: Rect, page: Rect) -> bool:
    return bool(rect.y0 > page.height * FOOTER_TOP)


def in_margin(rect: Rect, page: Rect) -> bool:
    return bool(rect.y1 < page.height * HEADER_BOTTOM) or in_footer(rect, page)


def overlaps(a: Rect, b: Rect, gap: float = 0) -> bool:
    """True if the rectangles touch or are less than `gap` apart."""
    return bool(a.x0 - gap < b.x1 and b.x0 - gap < a.x1 and a.y0 - gap < b.y1 and b.y0 - gap < a.y1)


def contains_center(rect: Rect, inner: Rect) -> bool:
    cx, cy = (inner.x0 + inner.x1) / 2, (inner.y0 + inner.y1) / 2
    return bool(rect.x0 <= cx <= rect.x1 and rect.y0 <= cy <= rect.y1)


def vertical_overlap(a: Rect, b: Rect) -> float:
    """Return the shared height; negative if one lies below the other."""
    return float(min(a.y1, b.y1) - max(a.y0, b.y0))


def bounds(rects: Iterable[Rect]) -> Rect:
    """Return the smallest rectangle around all rectangles (at least one).

    Unlike `Rect.__or__`, this also counts lines without width or height.
    """
    boxes = list(rects)
    return Rect(
        min(box.x0 for box in boxes),
        min(box.y0 for box in boxes),
        max(box.x1 for box in boxes),
        max(box.y1 for box in boxes),
    )
