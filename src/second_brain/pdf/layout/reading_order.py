"""Bring the content of a page into the order in which it is read."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import TypeAlias

from second_brain.pdf.core.model import Item, Line

COLUMN_GAP = 0.012  # share of the page width
ROW_GAP = 0.008  # share of the page width
MIN_COLUMN_WIDTH = 0.12  # share of the page width
MIN_SINGLE_LINE_COLUMN_WIDTH = 0.2

Items: TypeAlias = Sequence[Item]
Group: TypeAlias = list[Item]


def reading_order(items: Items, width: float) -> list[Group]:
    """Split items into groups that are read one after the other."""
    if len(items) < 2:
        return [list(items)] if items else []
    cut = column_gap(items, width)
    if cut is not None:
        return read_columns(items, cut, width)
    bands = split_bands(items)
    if len(bands) == 1:
        return [by_rows(items)]
    return read_bands(bands, width)


def read_columns(items: Items, cut: float, width: float) -> list[Group]:
    first, second = split_at(items, cut)
    if has_no_text(first) or has_no_text(second):
        # A column of pictures only: text above or below it keeps its place.
        first, second = split_below(items, ROW_GAP * width) or (first, second)
    return reading_order(first, width) + reading_order(second, width)


def read_bands(bands: list[Group], width: float) -> list[Group]:
    """Read bands from top to bottom, but keep columns that span several bands."""
    groups: list[Group] = []
    plain: Group = []  # content that spans all columns
    start = 0
    while start < len(bands):
        end = last_band_of_columns(bands, start, width)
        if end is None:
            plain += by_rows(bands[start])
            start += 1
            continue
        # Leading full-width bands belong before the columns.
        while (
            start < end
            and len(bands[start]) == 1
            and column_gap(flatten(bands[start + 1 : end + 1]), width) is not None
        ):
            plain += bands[start]
            start += 1
        if plain:
            groups.append(plain)
            plain = []
        groups += reading_order(flatten(bands[start : end + 1]), width)
        start = end + 1
    if plain:
        groups.append(plain)
    return groups


def last_band_of_columns(bands: list[Group], start: int, width: float) -> int | None:
    """Return the last band up to which the content forms columns."""
    end = None
    merged: Group = []
    for index in range(start, len(bands)):
        merged = merged + bands[index]
        if len(merged) < 2:
            continue
        if next(gaps(merged, width), None) is None:
            break  # a wider line closes the gap for all that follows
        if column_gap(merged, width) is not None:
            end = index
    return end


def flatten(bands: list[Group]) -> Group:
    return [item for band in bands for item in band]


def gaps(items: Items, width: float) -> Iterator[float]:
    """Yield the x positions of blank vertical strips."""
    spans = sorted((item.rect.x0, item.rect.x1) for item in items)
    right = spans[0][1]
    for x0, x1 in spans[1:]:
        if x0 - right > COLUMN_GAP * width:
            yield (x0 + right) / 2
        right = max(right, x1)


def column_gap(items: Items, width: float) -> float | None:
    """Return the x position of a gap that separates two real columns."""
    for cut in gaps(items, width):
        sides = split_at(items, cut)
        if any(map(has_no_text, sides)) or all(is_column(side, width) for side in sides):
            return cut
    return None


def split_at(items: Items, cut: float) -> tuple[Group, Group]:
    return (
        [item for item in items if item.rect.x1 <= cut],
        [item for item in items if item.rect.x1 > cut],
    )


def has_no_text(items: Items) -> bool:
    return not any(isinstance(item, Line) for item in items)


def is_column(items: Items, width: float) -> bool:
    if any(not isinstance(item, Line) for item in items):
        return True
    widest = max(item.rect.width for item in items)
    min_width = MIN_COLUMN_WIDTH if len(items) > 1 else MIN_SINGLE_LINE_COLUMN_WIDTH
    return bool(widest > min_width * width)


def split_bands(items: Items) -> list[Group]:
    """Split items into horizontal bands that hardly overlap."""
    bands: list[Group] = []
    bottom = 0.0
    for item in sorted(items, key=lambda item: item.rect.y0):
        top = item.rect.y0 + min(4, item.rect.height * 0.25)
        if not bands or top >= bottom:
            bands.append([item])
            bottom = item.rect.y1
        else:
            bands[-1].append(item)
            bottom = max(bottom, item.rect.y1)
    return bands


def split_below(items: Items, gap: float) -> tuple[Group, Group] | None:
    """Split at the first blank horizontal strip that is at least `gap` high."""
    ordered = sorted(items, key=lambda item: item.rect.y0)
    bottom = ordered[0].rect.y1
    for index, item in enumerate(ordered[1:], 1):
        if item.rect.y0 - bottom >= gap:
            return ordered[:index], ordered[index:]
        bottom = max(bottom, item.rect.y1)
    return None


def by_rows(items: Items) -> Group:
    """Sort top to bottom, and left to right for items on the same row."""
    rows: list[Group] = []
    for item in sorted(items, key=lambda item: item.rect.y0 + item.rect.y1):
        last = rows[-1][0].rect if rows else None
        offset = (item.rect.y0 + item.rect.y1 - last.y0 - last.y1) / 2 if last else 0
        if last and abs(offset) < 0.35 * min(last.height, item.rect.height):
            rows[-1].append(item)
        else:
            rows.append([item])
    return [item for row in rows for item in sorted(row, key=lambda item: item.rect.x0)]
