"""Step 1: read text, links and pictures from the pages of a PDF."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import replace
from typing import Any, TypeAlias

import pymupdf

from second_brain.pdf.core.geometry import in_margin, vertical_overlap
from second_brain.pdf.core.model import (
    ExternalLink,
    Line,
    Link,
    Page,
    PageLink,
    PlacedImage,
    PlacedLink,
    Rect,
    Run,
    Style,
)
from second_brain.pdf.extract.ocr import OcrError, ocr_lines

BULLETS = set("•◦▪▫■□◼◻●○‣⁃➢➤►▶✓✔❑❖·∙⇒→\uf0a7\uf0d8\uf0b7\uf0a8\uf0fc\uf076\uf071\uf06e\uf0e0")
DASHES = set("–-−")
NUMBER = re.compile(r"^\(?(\d{1,2})([.)])(?=\s|$)")
SECTION = re.compile(r"^(\d{1,2}(\.\d{1,2}){0,3}\.?|[A-Z](\.\d{1,2}){1,3})$")
# Some fonts map ligatures to unrelated letters.
WRONG_LIGATURES = {"\u0479": "fi", "\u047a": "fl", "\u01d6": "ft"}
SYMBOL_FONTS = ("wingdings", "symbol", "webdings", "zapfdingbats")
SOFT_HYPHEN = "\xad"

# Bits of a span's "flags"
SUPERSCRIPT, ITALIC, BOLD = 1, 2, 16

WORD_GAP = 1.6  # a wider gap splits a line, relative to the font size
MAX_INLINE_LINK_HEIGHT = 40  # higher link areas usually cover a picture

# When to use OCR
MIN_TEXT = 20  # characters; pages with less are scans or pictures
MIN_TEXT_FOR_LANGUAGE_CHECK = 600
MIN_OCR_WORDS = 60  # pages with fewer words are photos or covers
SCAN_COVERAGE = 0.5  # share of the page
OUTLINED_DRAWINGS = 500  # so many drawings are letters
COMMON_WORDS = set(
    "the of and to in is a for that with as are on be this it by or an "
    "der die das und ist von zu den mit ein eine für im auf nicht".split()
)

Char: TypeAlias = tuple[dict[str, Any], dict[str, Any]]  # character and its span


def read_pages(document: pymupdf.Document) -> list[Page]:
    return [read_page(source, len(document)) for source in document.pages()]


def read_page(source: pymupdf.Page, page_count: int) -> Page:
    if source.rotation:
        source.remove_rotation()
    rect = Rect(source.rect)
    links = page_links(source, page_count)
    images = [
        PlacedImage(Rect(image["bbox"]), image["digest"].hex())
        for image in source.get_image_info(hashes=True)
    ]
    lines = merge_markers(read_lines(source, text_links(links, images)), rect)
    page = Page(source.number + 1, rect, lines, images, links)
    return read_scan(source, page) if needs_ocr(source, page) else page


# --- links --------------------------------------------------------------------


def page_links(source: pymupdf.Page, page_count: int) -> list[PlacedLink]:
    result = []
    for raw in source.get_links():
        link: Link | None = None
        if raw["kind"] == pymupdf.LINK_URI and raw.get("uri"):
            link = ExternalLink(raw["uri"])
        elif raw["kind"] in (pymupdf.LINK_GOTO, pymupdf.LINK_NAMED):
            target = raw.get("page", -1)
            if isinstance(target, int) and 0 <= target < page_count:
                link = PageLink(target + 1)
        elif raw.get("file"):
            link = ExternalLink(raw["file"])
        if link:
            result.append(PlacedLink(Rect(raw["from"]), link))
    return result or script_links(source, page_count)


def script_links(source: pymupdf.Page, page_count: int) -> list[PlacedLink]:
    """Read internal jumps that are written as JavaScript (some book indexes)."""
    document, result = source.parent, []
    for xref, kind, *_ in source.annot_xrefs():
        if kind != pymupdf.PDF_ANNOT_LINK:
            continue
        script = document.xref_get_key(xref, "A/JS")[1]
        target = re.search(r"pageNum\s*=\s*(\d+)", script or "")
        numbers = re.findall(r"[-\d.]+", document.xref_get_key(xref, "Rect")[1])
        if target and len(numbers) == 4 and int(target[1]) < page_count:
            rect = Rect(*map(float, numbers)) * source.transformation_matrix
            result.append(PlacedLink(rect.normalize(), PageLink(int(target[1]) + 1)))
    return result


def text_links(links: list[PlacedLink], images: list[PlacedImage]) -> list[PlacedLink]:
    """Leave out links that lie on a picture rather than on words."""

    def on_picture(rect: Rect) -> bool:
        return any((rect & image.rect).get_area() > 0.7 * rect.get_area() for image in images)

    return [
        placed
        for placed in links
        if placed.rect.height < MAX_INLINE_LINK_HEIGHT or not on_picture(placed.rect)
    ]


# --- lines --------------------------------------------------------------------


def read_lines(source: pymupdf.Page, links: list[PlacedLink]) -> list[Line]:
    """Return the text lines of a page, split where there is a wide gap."""
    flags = (
        pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES & ~pymupdf.TEXT_PRESERVE_LIGATURES
    )
    lines = []
    for block in source.get_text("rawdict", flags=flags)["blocks"]:
        for raw in block.get("lines", []):
            horizontal = abs(raw["dir"][1]) < 0.05 and raw["dir"][0] > 0
            for chars in split_at_gaps(raw["spans"], horizontal):
                if line := make_line(chars, horizontal, links):
                    lines.append(line)
    return lines


def split_at_gaps(spans: list[dict[str, Any]], horizontal: bool) -> Iterator[list[Char]]:
    current: list[Char] = []
    last_x = None
    for span in spans:
        for char in span["chars"]:
            if not char["c"].isspace():
                gap = char["bbox"][0] - last_x if last_x is not None else 0
                if horizontal and gap > WORD_GAP * span["size"]:
                    yield current
                    current = []
                last_x = char["bbox"][2]
            current.append((char, span))
    yield current


def make_line(chars: list[Char], horizontal: bool, links: list[PlacedLink]) -> Line | None:
    visible = [index for index, (char, _) in enumerate(chars) if not char["c"].isspace()]
    if not visible:
        return None
    chars = chars[visible[0] : visible[-1] + 1]
    rect = Rect()
    for char, _ in chars:
        box = Rect(char["bbox"])
        rect = box if rect.is_empty else rect | box
    size = most_common(round(span["size"], 1) for _, span in chars)
    runs = make_runs(chars, size, links)
    if not "".join(run.text for run in runs).strip():
        return None
    first_font = chars[0][1]["font"].lower()
    return Line(
        rect,
        size,
        runs,
        color=most_common(span["color"] for _, span in chars),
        horizontal=horizontal,
        symbol_start=any(name in first_font for name in SYMBOL_FONTS),
        text_x=rect.x0,
    )


def most_common(values: Iterable[Any]) -> Any:  # noqa: ANN401
    return Counter(values).most_common(1)[0][0]


def make_runs(chars: list[Char], line_size: float, links: list[PlacedLink]) -> list[Run]:
    runs: list[Run] = []
    for char, span in chars:
        letter: str = char["c"]
        if letter == SOFT_HYPHEN:
            continue
        letter = " " if letter.isspace() else WRONG_LIGATURES.get(letter) or letter
        style = char_style(char, span, line_size, links)
        if runs and (letter == " " or runs[-1].style == style):  # blanks never start a new style
            runs[-1].text += letter
        else:
            runs.append(Run(letter, *style))
    return runs


def char_style(
    char: dict[str, Any], span: dict[str, Any], line_size: float, links: list[PlacedLink]
) -> Style:
    box = Rect(char["bbox"])
    center = pymupdf.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
    font, flags = span["font"].lower(), span["flags"]
    return Style(
        bold=bool(flags & BOLD) or "bold" in font or "black" in font,
        italic=bool(flags & ITALIC) or "italic" in font or "oblique" in font,
        sup=bool(flags & SUPERSCRIPT) and span["size"] < line_size,
        link=next((link for rect, link in links if center in rect + (-1, -1, 1, 1)), None),
    )


# --- bullets and numbers ------------------------------------------------------


def merge_markers(lines: list[Line], page: Rect) -> list[Line]:
    """Join a bullet or number that was split from its text, then tag it."""
    result: list[Line] = []
    used: set[Line] = set()
    ordered = sorted(lines, key=lambda line: (line.rect.y0, line.rect.x0))
    for line in ordered:
        if line in used:
            continue
        partner = None
        if is_lone_marker(line, page):
            partner = find_partner(line, [other for other in ordered if other not in used])
        if partner:
            used.add(partner)
            if partner in result:
                result.remove(partner)
            line = Line(
                line.rect | partner.rect,
                partner.size,
                [*line.runs, Run(" "), *partner.runs],
                partner.color,
                symbol_start=line.symbol_start,
                text_x=partner.rect.x0,
            )
        result.append(line)
    for line in result:
        tag_marker(line)
    return result


def is_lone_marker(line: Line, page: Rect) -> bool:
    if not line.horizontal or in_margin(line.rect, page):
        return False
    text = line.text.strip()
    is_bullet = len(text) == 1 and (text in BULLETS or text in DASHES or line.symbol_start)
    return bool(is_bullet or NUMBER.fullmatch(text) or SECTION.match(text))


def find_partner(marker: Line, lines: list[Line]) -> Line | None:
    """Return the closest text to the right of a bullet or number."""

    def gap(line: Line) -> float:
        return float(line.rect.x0 - marker.rect.x1)

    def fits(line: Line) -> bool:
        height = min(marker.rect.height, line.rect.height)
        return (
            line is not marker
            and line.horizontal
            and -2 <= gap(line) <= 4 * line.size
            and vertical_overlap(marker.rect, line.rect) > 0.5 * height
        )

    return min(filter(fits, lines), key=gap, default=None)


def tag_marker(line: Line) -> None:
    """Move a leading bullet or number from the text to `line.marker`."""
    text = line.text.lstrip()
    if not text or not line.horizontal:
        return
    first = text[0]
    if number := NUMBER.match(text):
        marker, length = number[1] + number[2], number.end()
    elif (
        first in BULLETS
        or (line.symbol_start and not first.isalnum())
        or ((first in DASHES or (first == "o" and line.symbol_start)) and text[1:2] == " ")
    ):
        marker, length = "-", 1
    else:
        return
    if not text[length:].strip():
        return
    line.marker = marker
    if line.text_x <= line.rect.x0:
        line.text_x = line.rect.x0 + line.size * 0.6 * (length + 1)
    strip_start(line.runs, length)


def strip_start(runs: list[Run], count: int) -> None:
    """Remove `count` visible characters and surrounding blanks in place."""
    while runs:
        stripped = runs[0].text.lstrip()
        if count and stripped:
            take = min(count, len(stripped))
            runs[0].text = stripped[take:]
            count -= take
        else:
            runs[0].text = stripped
            if stripped:
                return
        if not runs[0].text.strip():
            runs.pop(0)


# --- scanned pages ------------------------------------------------------------


def is_outlined(source: pymupdf.Page, page: Page) -> bool:
    """True if a scan or letters drawn as shapes fill the page."""
    covered = sum((image.rect & page.rect).get_area() for image in page.images)
    return bool(
        covered > SCAN_COVERAGE * page.rect.get_area()
        or len(source.get_drawings()) > OUTLINED_DRAWINGS
    )


def needs_ocr(source: pymupdf.Page, page: Page) -> bool:
    """True for scans, outlined text and text layers with a broken encoding."""
    text = " ".join(line.text for line in page.lines)
    if len(text) < MIN_TEXT:
        return is_outlined(source, page)
    if len(text) < MIN_TEXT_FOR_LANGUAGE_CHECK:
        return False
    is_known_language = any(word in COMMON_WORDS for word in text.lower().split())
    broken = sum(char == "\ufffd" or ord(char) < 32 for char in text)
    return not is_known_language or broken > 0.1 * len(text)


def read_scan(source: pymupdf.Page, page: Page) -> Page:
    try:
        lines = ocr_lines(source)
    except OcrError as error:
        warning = f"page {page.number}: no text layer, OCR failed ({error})"
        return replace(page, warnings=[*page.warnings, warning])
    if sum(len(line.text.split()) for line in lines) < MIN_OCR_WORDS:
        return page  # photo or cover: keep it as a picture
    # Pictures that are the scan itself are not figures.
    return replace(
        page,
        lines=merge_markers(lines, page.rect),
        ocr=True,
        outlined=is_outlined(source, page),
    )
