"""Find tables that are drawn with rules or filled cells."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from itertools import pairwise
from typing import TypeAlias

import pymupdf

from second_brain.pdf.core.geometry import (
    bounds,
    contains_center,
    in_margin,
    overlaps,
    vertical_overlap,
)
from second_brain.pdf.core.inline import References, join_runs, render_runs
from second_brain.pdf.core.model import Drawing, Line, Page, Rect, Run, Table
from second_brain.pdf.layout.figures import Shape, cluster

MIN_RULE_LENGTH = 15
MIN_CELL_WIDTH, MIN_CELL_HEIGHT = 15, 8
EDGE_TOLERANCE = 3
MIN_IMAGE_AREA = 400  # smaller pictures are icons, which a table may contain
MAX_CURVES = 2  # drawings with more curves are diagrams

# Grids beyond these shares are diagrams that only look like a table.
MAX_MISSING_CELLS = 0.35
MIN_FILLED_CELLS = 0.5
MIN_FILLED_CELLS_WITH_HEADER = 0.3
MIN_PLACED_LINES = 0.9

Cell: TypeAlias = list[Line]


class TableDetectionError(Exception):
    """PyMuPDF could not analyse the page."""


@dataclass
class Grid:
    rect: Rect
    rows: list[list[Rect | None]]  # None: merged with a neighbour


def find_tables(
    source: pymupdf.Page, page: Page, drawings: list[Drawing], references: References
) -> tuple[list[Table], list[Line]]:
    """Return the tables and the lines of the page that are not part of them.

    Unreliable grids are left to the figure step.
    """
    tables, lines = [], page.lines
    for grid in find_grids(source, page, drawings):
        if not is_plausible(grid, page, drawings):
            continue
        inside = [line for line in lines if contains_center(grid.rect, line.rect)]
        cells = fill_cells(grid, inside)
        if not is_well_filled(grid, cells, len(inside)):
            continue
        rules = [y for d in drawings if touches(grid.rect, d["rect"]) for y in rule_heights(d)]
        rows = drop_empty(
            [
                [cell_text(cell, references) for cell in row]
                for row in merge_wrapped_rows(cells, rules)
            ]
        )
        if len(rows) < 2 or len(rows[0]) < 2:
            continue
        placed = {line for row in cells for cell in row for line in cell}
        lines = [line for line in lines if line not in placed]
        tables.append(Table(grid.rect, rows))
    return tables, lines


# --- grids --------------------------------------------------------------------


def find_grids(source: pymupdf.Page, page: Page, drawings: list[Drawing]) -> list[Grid]:
    if not may_have_table(drawings, page):
        return []
    try:
        found = source.find_tables().tables
    except Exception as error:  # noqa: BLE001 - PyMuPDF raises many different types
        raise TableDetectionError(f"{type(error).__name__}: {error}") from error
    ruled = [
        Grid(
            Rect(table.bbox),
            [[Rect(cell) if cell else None for cell in row.cells] for row in table.rows],
        )
        for table in found
    ]
    filled = [
        grid
        for grid in filled_grids(drawings, page.rect)
        if not any(overlaps(grid.rect, other.rect) for other in ruled)
    ]
    return ruled + filled


def may_have_table(drawings: list[Drawing], page: Page) -> bool:
    """Cheap test that avoids the slow table search on most pages.

    A table needs two horizontal rules and two rows with several texts.
    """
    rules = sum(len(rule_heights(d)) for d in drawings if not in_margin(d["rect"], page.rect))
    if rules < 2:
        return False
    lines = sorted((line for line in page.lines if line.horizontal), key=lambda line: line.rect.y0)
    side_by_side = sum(
        vertical_overlap(a.rect, b.rect) > 0.5 * min(a.rect.height, b.rect.height)
        for a, b in pairwise(lines)
    )
    return side_by_side >= 2


def rule_heights(drawing: Drawing) -> list[float]:
    """Return the y positions of horizontal lines and box edges."""
    heights = []
    for kind, *points in drawing["items"]:
        if kind == "re" and points[0].width > MIN_RULE_LENGTH:
            box = points[0]
            heights += [box.y0] if box.height < EDGE_TOLERANCE else [box.y0, box.y1]
        elif kind == "l":
            start, end = points[:2]
            if abs(start.x - end.x) > MIN_RULE_LENGTH and abs(start.y - end.y) < 1:
                heights.append(start.y)
    return heights


def touches(area: Rect, drawing: Rect) -> bool:
    """`Rect.intersects` ignores lines without height, so they are widened first."""
    return bool(area.intersects(drawing + (-1, -1, 1, 1)))


def filled_grids(drawings: list[Drawing], page: Rect) -> list[Grid]:
    """Find tables drawn as adjoining filled cells without ruling lines."""
    boxes = [Shape(Rect(d["rect"])) for d in drawings if is_filled_cell(d, page)]
    grids = []
    for group in cluster(boxes, 1.5):
        rects = [shape.rect for shape in group]
        xs = edges(x for rect in rects for x in (rect.x0, rect.x1))
        ys = edges(y for rect in rects for y in (rect.y0, rect.y1))
        if len(xs) >= 3 and len(ys) >= 3 and len(rects) >= 4:
            rows = [[cell_at(rects, x, y) for x in xs[:-1]] for y in ys[:-1]]
            grids.append(Grid(bounds(rects), rows))
    return grids


def is_filled_cell(drawing: Drawing, page: Rect) -> bool:
    rect = drawing["rect"]
    return bool(
        drawing.get("fill") is not None
        and [item[0] for item in drawing["items"]] == ["re"]
        and rect.width > MIN_CELL_WIDTH
        and rect.height > MIN_CELL_HEIGHT
        and rect.get_area() < 0.6 * page.get_area()
    )


def edges(values: Iterable[float]) -> list[float]:
    """Return the sorted values without those that are almost the same."""
    result: list[float] = []
    for value in sorted(values):
        if not result or value - result[-1] > EDGE_TOLERANCE:
            result.append(value)
    return result


def cell_at(rects: list[Rect], x: float, y: float) -> Rect | None:
    for rect in rects:
        if abs(rect.x0 - x) < EDGE_TOLERANCE and abs(rect.y0 - y) < EDGE_TOLERANCE:
            return rect
    return None


def is_plausible(grid: Grid, page: Page, drawings: list[Drawing]) -> bool:
    if len(grid.rows) < 2 or len(grid.rows[0]) < 2:
        return False
    if any(
        overlaps(grid.rect, image.rect, -3) and image.rect.get_area() > MIN_IMAGE_AREA
        for image in page.images
    ):
        return False
    curves = sum(
        1
        for drawing in drawings
        if grid.rect.intersects(drawing["rect"]) and any(i[0] == "c" for i in drawing["items"])
    )
    return curves <= MAX_CURVES


# --- cells --------------------------------------------------------------------


def fill_cells(grid: Grid, lines: list[Line]) -> list[list[Cell]]:
    """Put every line into the first cell that contains it."""
    free = list(lines)
    rows = []
    for row in grid.rows:
        cells = []
        for box in row:
            members = [line for line in free if contains_center(box, line.rect)] if box else []
            free = [line for line in free if line not in members]
            cells.append(members)
        rows.append(cells)
    return rows


def is_well_filled(grid: Grid, cells: list[list[Cell]], line_count: int) -> bool:
    boxes = [box for row in grid.rows for box in row]
    contents = [cell for row in cells for cell in row]
    placed = sum(len(cell) for cell in contents)
    has_header = all(cells[0])
    min_filled = MIN_FILLED_CELLS_WITH_HEADER if has_header else MIN_FILLED_CELLS
    return (
        line_count > 0
        and boxes.count(None) <= MAX_MISSING_CELLS * len(boxes)
        and sum(1 for cell in contents if cell) >= min_filled * len(boxes)
        and placed >= MIN_PLACED_LINES * line_count
    )


def merge_wrapped_rows(rows: list[list[Cell]], rules: list[float]) -> list[list[Cell]]:
    """Join table rows that are only the second line of wrapped cells."""
    result: list[list[Cell]] = []
    for row in rows:
        if result and is_wrapped_row(result[-1], row, rules):
            result[-1] = [a + b for a, b in zip(result[-1], row, strict=False)]
        else:
            result.append(row)
    return result


def is_wrapped_row(above: list[Cell], row: list[Cell], rules: list[float]) -> bool:
    upper = [line for cell in above for line in cell]
    lower = [line for cell in row for line in cell]
    if not upper or not lower:
        return False
    bottom = max(line.rect.y1 for line in upper)
    top = min(line.rect.y0 for line in lower)
    has_rule = any(bottom - 3 <= y <= top + 3 for y in rules)
    return top - bottom < 0.3 * lower[0].size and not has_rule


def drop_empty(rows: list[list[str]]) -> list[list[str]]:
    """Remove empty rows and columns."""
    rows = [row for row in rows if any(row)]
    used = [any(column) for column in zip(*rows, strict=False)]
    return [[text for text, keep in zip(row, used, strict=False) if keep] for row in rows]


def cell_text(lines: Cell, references: References) -> str:
    parts: list[list[Run]] = []
    last: Line | None = None
    for line in sorted(lines, key=lambda line: (round(line.rect.y0 / 4), line.rect.x0)):
        gap = line.rect.y0 - last.rect.y1 if last else 0
        last = line
        if line.marker or not parts or gap > 0.25 * line.size:
            bullet = "•" if line.marker == "-" else line.marker
            parts.append([*([Run(f"{bullet} ")] if bullet else []), *line.runs])
        else:
            parts[-1] = join_runs(parts[-1], line.runs, None)
    return "<br>".join(render_runs(part, references) for part in parts).replace("|", "\\|")
