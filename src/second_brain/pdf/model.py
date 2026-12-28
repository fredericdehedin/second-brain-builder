"""The data that is passed from one conversion step to the next.

Lines, figures and tables are compared by identity (`eq=False`): a slide can
contain the same text twice, and each occurrence has to be placed once.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple, TypeAlias

import pymupdf

Rect = pymupdf.Rect
Drawing: TypeAlias = dict[str, Any]  # as returned by pymupdf's get_drawings()


@dataclass(frozen=True)
class PageLink:
    """A jump to another page of the same PDF."""

    page: int  # 1-based


@dataclass(frozen=True)
class ExternalLink:
    """A web address or a file."""

    uri: str


BlockKind: TypeAlias = Literal["heading", "para", "item", "figure", "table"]
Link: TypeAlias = PageLink | ExternalLink


class Style(NamedTuple):
    bold: bool = False
    italic: bool = False
    sup: bool = False
    link: Link | None = None


@dataclass
class Run:
    """A piece of text with one style and at most one link target."""

    text: str
    bold: bool = False
    italic: bool = False
    sup: bool = False
    link: Link | None = None

    @property
    def style(self) -> Style:
        return Style(self.bold, self.italic, self.sup, self.link)


@dataclass(eq=False)
class Line:
    rect: Rect
    size: float
    runs: list[Run]
    color: int = 0
    horizontal: bool = True
    symbol_start: bool = False  # first glyph comes from a symbol font
    marker: str | None = None  # "-" for bullets, "3." / "3)" for numbers
    text_x: float = 0.0

    @property
    def text(self) -> str:
        return "".join(run.text for run in self.runs)

    @property
    def bold(self) -> bool:
        return all(run.bold for run in self.runs if run.text.strip())


@dataclass(eq=False)
class Figure:
    rect: Rect
    lines: list[Line] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    number: int = 0  # position on the page, 1-based


@dataclass(eq=False)
class Table:
    rect: Rect
    rows: list[list[str]]


Item: TypeAlias = Line | Figure | Table


class PlacedImage(NamedTuple):
    rect: Rect
    digest: str


class PlacedLink(NamedTuple):
    rect: Rect
    link: Link


@dataclass
class Page:
    number: int  # 1-based
    rect: Rect
    lines: list[Line] = field(default_factory=list)
    images: list[PlacedImage] = field(default_factory=list)
    links: list[PlacedLink] = field(default_factory=list)
    footer_top: float | None = None
    ocr: bool = False
    outlined: bool = False  # the whole page is a picture or drawn letters
    warnings: list[str] = field(default_factory=list)


@dataclass
class PageLayout:
    """The content of a page, in reading order."""

    page: Page
    title: list[Line]
    groups: list[list[Item]]
    loose_links: list[Link]  # links that belong to no text and no figure
    warnings: list[str]

    @property
    def figures(self) -> list[Figure]:
        return [item for group in self.groups for item in group if isinstance(item, Figure)]

    @property
    def tables(self) -> list[Table]:
        return [item for group in self.groups for item in group if isinstance(item, Table)]


@dataclass
class Draft:
    """A paragraph or list item while its lines are being collected."""

    lines: list[Line]
    runs: list[Run]
    marker: str | None
    breaks: list[list[Run]] = field(default_factory=list)  # finished hard-broken parts


@dataclass(frozen=True)
class Block:
    """A finished Markdown block."""

    kind: BlockKind
    text: str
    page: int
    level: int = 0
    marker: str = ""


@dataclass
class Report:
    pages: int = 0
    figures: int = 0
    tables: int = 0
    links: int = 0
    warnings: list[str] = field(default_factory=list)
