"""Step 2: remove headers, footers, page numbers and logos that repeat."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, replace
from typing import NamedTuple

from second_brain.pdf.core.geometry import in_footer, in_margin
from second_brain.pdf.core.model import Line, Page, PlacedImage
from second_brain.pdf.core.profile import Profile

MIN_REPEATS = 3
IMAGE_REPEAT_SHARE = 0.25  # share of the pages
PAGE_NUMBER = "#"


class LineKey(NamedTuple):
    text: str  # numbers are replaced, so that "Page 1" equals "Page 2"
    row: int


class ImageKey(NamedTuple):
    digest: str
    column: int
    row: int


@dataclass(frozen=True)
class Repeats:
    texts: set[LineKey]
    images: set[ImageKey]
    footers: set[tuple[int, int]]  # row and font size


def line_key(line: Line) -> LineKey:
    text = re.sub(r"\d+|\b[ivxl]+\b", PAGE_NUMBER, line.text.strip())
    return LineKey(text, round(line.rect.y0 / 6))


def image_key(image: PlacedImage) -> ImageKey:
    return ImageKey(image.digest, round(image.rect.x0 / 8), round(image.rect.y0 / 8))


def nearby_rows(row: int) -> tuple[int, int, int]:
    return row - 1, row, row + 1


def remove_repeated(pages: list[Page], profile: Profile) -> list[Page]:
    repeats = find_repeats(pages, profile)
    return [clean_page(page, repeats, profile) for page in pages]


def find_repeats(pages: list[Page], profile: Profile) -> Repeats:
    texts: Counter[LineKey] = Counter()
    images: Counter[ImageKey] = Counter()
    for page in pages:
        texts.update({line_key(line) for line in page.lines if in_margin(line.rect, page.rect)})
        images.update({image_key(image) for image in page.images})
    text_need = max(MIN_REPEATS, len(pages) * profile.repeat_share)
    image_need = max(MIN_REPEATS, len(pages) * IMAGE_REPEAT_SHARE)
    repeated = {key for key, count in texts.items() if count >= text_need}
    footers = {
        (line_key(line).row, round(line.size))
        for page in pages
        for line in page.lines
        if in_footer(line.rect, page.rect) and line_key(line) in repeated
    }
    return Repeats(
        repeated,
        {key for key, count in images.items() if count >= image_need},
        footers if profile.footer_by_style else set(),
    )


def clean_page(page: Page, repeats: Repeats, profile: Profile) -> Page:
    margin = [line for line in page.lines if in_margin(line.rect, page.rect)]
    number_bottoms = [line.rect.y1 for line in margin if line_key(line).text == PAGE_NUMBER]

    def is_repeated(line: Line) -> bool:
        text, row = line_key(line)
        if text == PAGE_NUMBER:
            return True
        if profile.has_running_titles and any(
            abs(line.rect.y1 - bottom) < 3 for bottom in number_bottoms
        ):
            return True
        if any((near, round(line.size)) in repeats.footers for near in nearby_rows(row)):
            return True
        return any(LineKey(text, near) in repeats.texts for near in nearby_rows(row))

    removed = {line for line in margin if is_repeated(line)}
    footer = [line.rect.y0 for line in removed if in_footer(line.rect, page.rect)]
    return replace(
        page,
        lines=[line for line in page.lines if line not in removed],
        images=[image for image in page.images if image_key(image) not in repeats.images],
        footer_top=min(footer, default=None),
    )
