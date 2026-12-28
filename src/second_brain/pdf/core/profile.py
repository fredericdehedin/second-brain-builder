"""The rules that differ between slide decks and documents."""

from __future__ import annotations

import math
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum, auto
from typing import NamedTuple

import pymupdf

from second_brain.pdf.core.model import Draft, Line

AVERAGE_CHAR_WIDTH = 0.55  # share of the font size


class Join(Enum):
    """How a line continues the text above it."""

    NEW = auto()  # starts a new paragraph
    BREAK = auto()  # same paragraph after a hard line break
    SAME = auto()  # the text just wrapped


class Column(NamedTuple):
    left: float
    right: float
    page_width: float


@dataclass(frozen=True)
class Profile(ABC):
    unit: str  # used in file names, anchors and messages
    has_slide_titles: bool  # every page starts with its own heading

    # Repeated headers and footers
    repeat_share: float  # text on this share of the pages counts as repeated
    footer_by_style: bool  # drop everything that looks like the usual footer
    has_running_titles: bool  # drop changing titles next to the page number

    # Figures
    cluster_gap: float  # shapes closer than this belong together
    label_reach: float  # text this close to a drawing is a label
    max_label_size: float  # relative to the body text
    joins_loose_shapes: bool  # rebuild diagrams that are connected by arrows
    has_picture_captions: bool  # short text centered below a picture belongs to it

    # Text
    short_line: float  # room left at the end of a short line, share of the page width

    @abstractmethod
    def join_line(self, draft: Draft, line: Line, column: Column) -> Join:
        """Decide how to continue once size and distance of the lines match."""

    def ends_short(self, last: Line, line: Line, column: Column) -> bool:
        """True if the first word of `line` would still have fitted above."""
        word = line.text.split(" ")[0]
        room = column.right - last.rect.x1 - len(word) * AVERAGE_CHAR_WIDTH * line.size
        return bool(room > self.short_line * column.page_width)


class DeckProfile(Profile):
    def join_line(self, draft: Draft, line: Line, column: Column) -> Join:
        return Join.BREAK if self.ends_short(draft.lines[-1], line, column) else Join.SAME


class DocumentProfile(Profile):
    def join_line(self, draft: Draft, line: Line, column: Column) -> Join:
        if draft.marker:
            return Join.SAME
        last = draft.lines[-1]
        is_run_in_heading = len(draft.lines) == 1 and last.bold != line.bold
        if is_run_in_heading and last.rect.x1 < column.right - 0.15 * column.page_width:
            return Join.NEW
        short = self.ends_short(last, line, column)
        ended = re.search(r"[.:!?\"”)]$", last.text.strip()) is not None
        indented = (
            line.rect.x0 > column.left + 0.8 * line.size
            and last.rect.x0 < column.left + 0.5 * line.size
        )
        if (short and ended) or (indented and (ended or short)):
            return Join.NEW
        return Join.SAME


DECK = DeckProfile(
    unit="slide",
    has_slide_titles=True,
    repeat_share=0.25,
    footer_by_style=True,
    has_running_titles=False,
    cluster_gap=12,
    label_reach=9,
    max_label_size=0.95,
    joins_loose_shapes=True,
    has_picture_captions=True,
    short_line=0.05,
)

DOCUMENT = DocumentProfile(
    unit="page",
    has_slide_titles=False,
    repeat_share=0,
    footer_by_style=False,
    has_running_titles=True,
    cluster_gap=8,
    label_reach=3,
    max_label_size=math.inf,
    joins_loose_shapes=False,
    has_picture_captions=False,
    short_line=0.1,
)


def detect_profile(document: pymupdf.Document) -> Profile:
    """Slide decks are landscape and have more than two pages."""
    rect = document[0].rect
    is_deck = 1.3 <= rect.width / rect.height <= 1.8 and len(document) > 2
    return DECK if is_deck else DOCUMENT
