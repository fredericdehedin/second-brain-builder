"""Step 3: find out what only the whole document shows, such as heading sizes."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import NamedTuple
from urllib.parse import quote

from second_brain.pdf.inline import collapse
from second_brain.pdf.model import Line, Page, PageLink
from second_brain.pdf.profile import Profile

DEFAULT_BODY_SIZE = 10
MIN_HEADING_RATIO = 1.15  # relative to the body text
MIN_OUTLINE_ENTRIES = 5  # with fewer entries, font sizes decide too
MIN_TITLE_SIZE = 0.03  # share of the page height


class TextStyle(NamedTuple):
    size: int
    color: int
    bold: bool


class OutlineKey(NamedTuple):
    page: int
    text: str


@dataclass(frozen=True)
class Context:
    """Facts about the document that the following steps need."""

    profile: Profile
    page_count: int
    body_size: float
    vocabulary: set[str]
    references: dict[int, str]  # page number -> link target in the note
    anchors: set[int]  # pages that need a block ID, because links point to it
    titles: dict[int, list[Line]] = field(default_factory=dict)  # by page number
    outline: dict[OutlineKey, int] = field(default_factory=dict)  # heading levels
    heading_sizes: dict[int, int] = field(default_factory=dict)  # font size -> level

    def title(self, page: Page) -> list[Line]:
        return self.titles.get(page.number, [])

    def figure_name(self, page: int, figure: int) -> str:
        digits = max(2, len(str(self.page_count)))
        return f"{self.profile.unit}-{page:0{digits}d}-{figure}.png"


def analyse(pages: list[Page], toc: list[list], profile: Profile) -> Context:  # type: ignore[type-arg]
    linked = {
        placed.link.page
        for page in pages
        for placed in page.links
        if isinstance(placed.link, PageLink)
    }
    body_size = body_font_size(pages)
    vocabulary = build_vocabulary(pages)
    if profile.has_slide_titles:
        style = title_style(pages)
        titles = {page.number: slide_title(page, style) for page in pages}
        headings = {page.number: slide_heading(page, titles[page.number]) for page in pages}
        references, anchors = slide_references(headings, linked)
        return Context(
            profile, len(pages), body_size, vocabulary, references, anchors, titles=titles
        )
    entries = [entry for entry in toc if entry[1].strip()]
    has_outline = len(entries) >= MIN_OUTLINE_ENTRIES
    return Context(
        profile,
        len(pages),
        body_size,
        vocabulary,
        references={number: f"#^{profile.unit}-{number}" for number in linked},
        anchors=linked,
        outline={
            OutlineKey(page, normalize(text)): min(level + 1, 6)
            for level, text, page, *_ in entries
        },
        heading_sizes={} if has_outline else heading_levels(pages, body_size),
    )


def normalize(text: str) -> str:
    return re.sub(r"\W+", "", text).lower()


def build_vocabulary(pages: list[Page]) -> set[str]:
    return {
        word.lower()
        for page in pages
        for line in page.lines
        for word in re.findall(r"[^\W\d_]+(?:-[^\W\d_]+)*", line.text)
    }


def body_font_size(pages: list[Page]) -> float:
    sizes: Counter[int] = Counter()
    for page in pages:
        for line in page.lines:
            sizes[round(line.size)] += len(line.text)
    return sizes.most_common(1)[0][0] if sizes else DEFAULT_BODY_SIZE


def heading_levels(pages: list[Page], body_size: float) -> dict[int, int]:
    """Map font sizes that are clearly larger than the body to heading levels."""
    sizes = {
        round(line.size)
        for page in pages
        for line in page.lines
        if round(line.size) >= body_size * MIN_HEADING_RATIO and len(line.text.strip()) > 2
    }
    return {size: min(level, 5) for level, size in enumerate(sorted(sizes, reverse=True), 2)}


# --- slide titles -------------------------------------------------------------


def text_style(line: Line) -> TextStyle:
    return TextStyle(round(line.size), line.color, line.bold)


def title_candidates(page: Page) -> list[Line]:
    min_size = MIN_TITLE_SIZE * page.rect.height
    return [
        line for line in page.lines if not line.marker and line.horizontal and line.size >= min_size
    ]


def highest(lines: Iterable[Line]) -> Line:
    return min(lines, key=lambda line: line.rect.y0)


def title_style(pages: list[Page]) -> TextStyle | None:
    """Find the usual style of slide titles."""
    styles: Counter[TextStyle] = Counter()
    for page in pages:
        limit = 0.2 * page.rect.height
        if top := [line for line in title_candidates(page) if line.rect.y0 < limit]:
            styles[text_style(highest(top))] += 1
    return styles.most_common(1)[0][0] if styles else None


def slide_title(page: Page, usual_style: TextStyle | None) -> list[Line]:
    """Return the lines of the slide title, or [] if there is none."""
    candidates = title_candidates(page)
    first = first_title_line(page, candidates, usual_style)
    if first is None:
        return []
    title = [first]
    for line in sorted(candidates, key=lambda line: (line.rect.y0, line.rect.x0)):
        if line in title or text_style(line)[:2] != text_style(first)[:2]:
            continue
        last = title[-1]
        offset = line.rect.y0 - last.rect.y0
        same_row = abs(offset) < 3 and line.rect.x0 > last.rect.x0
        wrapped = (
            0 < offset < 1.5 * line.size
            and abs(line.rect.x0 - first.rect.x0) < 4
            and line.bold == first.bold
        )
        if same_row or wrapped:
            title.append(line)
    return title


def first_title_line(
    page: Page, candidates: list[Line], usual_style: TextStyle | None
) -> Line | None:
    if not candidates:
        return None
    width, height = page.rect.width, page.rect.height
    usual = [
        line
        for line in candidates
        if text_style(line) == usual_style and line.rect.y0 < 0.25 * height
    ]
    top = [
        line for line in candidates if line.rect.y0 < 0.14 * height and line.rect.x0 < 0.3 * width
    ]
    if usual or top:
        return highest(usual or top)
    is_cover = page.number == 1
    if not is_cover and any(line.marker for line in page.lines):
        return None
    largest = max(round(line.size) for line in candidates)
    first = min(
        (line for line in candidates if round(line.size) == largest),
        key=lambda line: (not line.bold, line.rect.y0),
    )
    return first if is_cover or text_style(first) == usual_style else None


def slide_heading(page: Page, title: list[Line]) -> str:
    text = collapse(" ".join(line.text.strip() for line in title)).strip()
    return text or f"Slide {page.number}"


def slide_references(headings: dict[int, str], linked: set[int]) -> tuple[dict[int, str], set[int]]:
    """Return the link target of each slide and the slides that need a block ID.

    Headings that occur more than once cannot be linked by name.
    """
    references = {number: heading_reference(heading) for number, heading in headings.items()}
    counts = Counter(reference.lower() for reference in references.values())
    anchors = {number for number in linked if counts[references[number].lower()] > 1}
    return references | {number: f"#^slide-{number}" for number in anchors}, anchors


def heading_reference(heading: str) -> str:
    """Link target of a heading the way Obsidian expects it."""
    return "#" + quote(collapse(re.sub(r"[#|^:\[\]\\%]", " ", heading)).strip())
