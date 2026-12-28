"""Step 4: arrange text, tables and figures of a page in reading order."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from itertools import count

import pymupdf

from second_brain.pdf.core.geometry import contains_center, overlaps
from second_brain.pdf.core.inline import link_target
from second_brain.pdf.core.model import (
    ExternalLink,
    Figure,
    Item,
    Line,
    Link,
    Page,
    PageLayout,
    Table,
)
from second_brain.pdf.extract.analysis import Context
from second_brain.pdf.layout.figures import find_figures
from second_brain.pdf.layout.reading_order import reading_order
from second_brain.pdf.layout.tables import TableDetectionError, find_tables


def layout_page(source: pymupdf.Page, page: Page, context: Context) -> PageLayout:
    title = context.title(page)
    warnings = list(page.warnings)
    drawings = [] if page.outlined else source.get_drawings()

    tables: list[Table] = []
    if not page.ocr:
        try:
            tables, lines = find_tables(source, page, drawings, context.references)
            images = [
                image
                for image in page.images
                if not any(contains_center(table.rect, image.rect) for table in tables)
            ]
            page = replace(page, lines=lines, images=images)
        except TableDetectionError as error:  # the figure step takes over
            warnings.append(f"{context.profile.unit} {page.number}: no table search ({error})")

    figures: list[Figure] = []
    if not page.outlined:
        figures, lines = find_figures(page, drawings, title, context.profile, context.body_size)
        figures = [figure for figure in figures if not is_covered(figure, tables)]
        page = replace(page, lines=lines)
    figures, loose_links = assign_links(page, figures, tables)

    text = [line for line in page.lines if line not in title and line.horizontal]
    groups = reading_order([*text, *figures, *tables], page.rect.width)
    return PageLayout(page, title, number_figures(groups), loose_links, warnings)


def is_covered(figure: Figure, tables: list[Table]) -> bool:
    """True if the figure is just the drawing of a table."""
    share = 0.6 if figure.lines else 0.3
    area = figure.rect.get_area()
    return any((figure.rect & table.rect).get_area() > share * area for table in tables)


def assign_links(
    page: Page, figures: list[Figure], tables: list[Table]
) -> tuple[list[Figure], list[Link]]:
    """Attach links without text to the figure below them; return the rest."""
    seen = text_link_targets([*page.lines, *(line for f in figures for line in f.lines)])
    cells = " ".join(cell for table in tables for row in table.rows for cell in row)
    attached: dict[Figure, list[Link]] = {figure: [] for figure in figures}
    rest: list[Link] = []
    for rect, link in page.links:
        is_external = isinstance(link, ExternalLink)
        if link in seen or (is_external and link_target(link, {}) in cells):
            continue
        seen.add(link)
        home = next((f for f in figures if overlaps(f.rect, rect)), None)
        if home:
            attached[home].append(link)
        elif is_external:
            rest.append(link)
    return [replace(figure, links=links) for figure, links in attached.items()], rest


def text_link_targets(lines: Iterable[Line]) -> set[Link]:
    return {run.link for line in lines for run in line.runs if run.link}


def number_figures(groups: list[list[Item]]) -> list[list[Item]]:
    numbers = count(1)
    return [
        [
            replace(item, number=next(numbers)) if isinstance(item, Figure) else item
            for item in group
        ]
        for group in groups
    ]
