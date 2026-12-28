#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pymupdf>=1.24"]
# ///
"""Convert PDFs (slide decks and documents) to Markdown notes.

Usage:
    uv run scripts/pdf_to_md.py                     # convert everything new
    uv run scripts/pdf_to_md.py --only A13-Tactics  # only matching files
    uv run scripts/pdf_to_md.py --force             # overwrite existing notes

The subfolders of SOURCE_DIR are recreated in TARGET_DIR. Figures are cropped
out of the pages and stored in an "assets" folder next to each note.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from urllib.parse import quote

import pymupdf

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONTENT_DIR = PROJECT_ROOT / "private"  # separate repository, ignored by Git here
SOURCE_DIR = CONTENT_DIR / "checkin"
TARGET_DIR = CONTENT_DIR / "Software Architecture"

ASSETS_DIR_NAME = "assets"
FIGURE_SCALE = 2.0  # 2.0 = 144 dpi
OCR_LANGUAGE = "eng"
OCR_DPI = 300
PARALLEL_JOBS = max(1, min(8, (os.cpu_count() or 2) // 2))

# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

Rect = pymupdf.Rect


@dataclass
class Run:
    """A piece of text with one style and at most one link target."""

    text: str
    bold: bool = False
    italic: bool = False
    sup: bool = False
    link: str | None = None

    @property
    def style(self):
        return (self.bold, self.italic, self.sup, self.link)


@dataclass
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
        return "".join(r.text for r in self.runs)

    @property
    def bold(self) -> bool:
        return all(r.bold for r in self.runs if r.text.strip())


@dataclass
class Figure:
    rect: Rect
    lines: list[Line] = field(default_factory=list)
    links: list[str] = field(default_factory=list)


@dataclass
class Table:
    rect: Rect
    rows: list[list[str]]


@dataclass
class Page:
    number: int  # 1-based
    rect: Rect
    lines: list[Line] = field(default_factory=list)
    images: list[tuple[Rect, str]] = field(default_factory=list)
    links: list[tuple[Rect, str]] = field(default_factory=list)
    footer_top: float | None = None
    ocr: bool = False
    outlined: bool = False  # the whole page is a picture or drawn letters


@dataclass
class Block:
    """A finished Markdown block."""

    kind: str  # heading, para, item, figure, table
    text: str
    level: int = 0
    page: int = 0
    marker: str = ""


@dataclass
class Report:
    pages: int = 0
    figures: int = 0
    tables: int = 0
    links: int = 0
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Reading a page
# --------------------------------------------------------------------------

BULLETS = set("•◦▪▫■□◼◻●○‣⁃➢➤►▶✓✔❑❖·∙⇒→\uf0a7\uf0d8\uf0b7\uf0a8\uf0fc\uf076\uf071\uf06e\uf0e0")
DASHES = set("–-−")
NUMBER_RE = re.compile(r"^\(?(\d{1,2})([.)])(?=\s|$)")
SECTION_RE = re.compile(r"^(\d{1,2}(\.\d{1,2}){0,3}\.?|[A-Z](\.\d{1,2}){1,3})$")
PRIVATE_USE = {
    "\uf0e0": "→", "\uf0e8": "⇨", "\uf0df": "←", "\uf04a": "☺", "\uf04c": "☹",
    "\uf0de": "⇒", "\uf0f0": "⇨", "\uf0a7": "▪", "\uf0d8": "➢", "\uf0b7": "•",
    "\uf0fc": "✓", "\uf0fb": "✗",
}
# Some fonts map ligatures to unrelated letters.
WRONG_LIGATURES = {"\u0479": "fi", "\u047a": "fl", "\u01d6": "ft"}
SYMBOL_FONTS = ("wingdings", "symbol", "webdings", "zapfdingbats")


def page_links(page, page_count: int) -> list[tuple[Rect, str]]:
    result = []
    for link in page.get_links():
        uri = link.get("uri")
        if link["kind"] == pymupdf.LINK_URI and uri:
            result.append((Rect(link["from"]), uri))
        elif link["kind"] in (pymupdf.LINK_GOTO, pymupdf.LINK_NAMED):
            target = link.get("page", -1)
            if isinstance(target, int) and 0 <= target < page_count:
                result.append((Rect(link["from"]), f"page:{target + 1}"))
        elif link.get("file"):
            result.append((Rect(link["from"]), link["file"]))
    return result or script_links(page, page_count)


def script_links(page, page_count: int) -> list[tuple[Rect, str]]:
    """Read internal jumps that are written as JavaScript (some book indexes)."""
    document, result = page.parent, []
    for xref, kind, *_ in page.annot_xrefs():
        if kind != pymupdf.PDF_ANNOT_LINK:
            continue
        script = document.xref_get_key(xref, "A/JS")[1]
        target = re.search(r"pageNum\s*=\s*(\d+)", script or "")
        numbers = re.findall(r"[-\d.]+", document.xref_get_key(xref, "Rect")[1])
        if target and len(numbers) == 4 and int(target.group(1)) < page_count:
            rect = Rect(*map(float, numbers)) * page.transformation_matrix
            result.append((rect.normalize(), f"page:{int(target.group(1)) + 1}"))
    return result


def append_char(runs: list[Run], char: str, style: tuple) -> None:
    if runs and runs[-1].style == style:
        runs[-1].text += char
    else:
        runs.append(Run(char, *style))


def text_links(links, images) -> list[tuple[Rect, str]]:
    """Leave out links that lie on a picture rather than on words."""
    return [(r, u) for r, u in links if r.height < 40 or not any(
        (r & i).get_area() > 0.7 * r.get_area() for i, _ in images)]


def read_lines(page, links) -> list[Line]:
    """Return the text lines of a page, split where there is a wide gap."""
    flags = pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES & ~pymupdf.TEXT_PRESERVE_LIGATURES
    lines = []
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        for raw in block.get("lines", []):
            horizontal = abs(raw["dir"][1]) < 0.05 and raw["dir"][0] > 0
            current: list[tuple[dict, dict]] = []
            last_x = None
            for span in raw["spans"]:
                for ch in span["chars"]:
                    if ch["c"].isspace():
                        current.append((ch, span))
                        continue
                    gap = ch["bbox"][0] - last_x if last_x is not None else 0
                    if horizontal and gap > 1.6 * span["size"]:
                        lines.append(make_line(current, horizontal, links))
                        current = []
                    current.append((ch, span))
                    last_x = ch["bbox"][2]
            lines.append(make_line(current, horizontal, links))
    return [l for l in lines if l is not None]


def make_line(chars, horizontal, links) -> Line | None:
    while chars and chars[0][0]["c"].isspace():
        chars = chars[1:]
    while chars and chars[-1][0]["c"].isspace():
        chars = chars[:-1]
    if not chars:
        return None
    rect = Rect()
    runs: list[Run] = []
    sizes = Counter()
    for ch, span in chars:
        box = Rect(ch["bbox"])
        rect = box if rect.is_empty else rect | box
        sizes[round(span["size"], 1)] += 1
    main_size = sizes.most_common(1)[0][0]
    for ch, span in chars:
        box = Rect(ch["bbox"])
        center = pymupdf.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
        link = next((uri for r, uri in links if center in r + (-1, -1, 1, 1)), None)
        font = span["font"].lower()
        bold = bool(span["flags"] & 16) or "bold" in font or "black" in font
        italic = bool(span["flags"] & 2) or "italic" in font or "oblique" in font
        sup = bool(span["flags"] & 1) and span["size"] < main_size
        char = ch["c"]
        if char == "\xad":
            continue
        char = " " if char.isspace() else WRONG_LIGATURES.get(char, char)
        if char == " " and runs:  # blanks never start a new style
            runs[-1].text += char
        else:
            append_char(runs, char, (bold, italic, sup, link))
    if not "".join(r.text for r in runs).strip():
        return None
    first_char, first_span = chars[0]
    symbol = any(f in first_span["font"].lower() for f in SYMBOL_FONTS)
    color = Counter(s["color"] for _, s in chars).most_common(1)[0][0]
    line = Line(rect, main_size, runs, color, horizontal, symbol)
    line.text_x = rect.x0
    return line


def merge_markers(lines: list[Line], page: Rect) -> list[Line]:
    """Join a bullet or number that was split from its text, then tag it."""
    result: list[Line] = []
    used = set()
    ordered = sorted(lines, key=lambda l: (l.rect.y0, l.rect.x0))
    for i, line in enumerate(ordered):
        if i in used:
            continue
        text = line.text.strip()
        lone = line.horizontal and not in_margin(line.rect, page) and (
            (len(text) == 1 and (text in BULLETS or text in DASHES or line.symbol_start))
            or NUMBER_RE.fullmatch(text)
            or SECTION_RE.match(text)
        )
        if lone:
            best = None
            for j, other in enumerate(ordered):
                if j == i or j in used or not other.horizontal:
                    continue
                gap = other.rect.x0 - line.rect.x1
                overlap = min(line.rect.y1, other.rect.y1) - max(line.rect.y0, other.rect.y0)
                height = min(line.rect.height, other.rect.height)
                if -2 <= gap <= 4 * other.size and overlap > 0.5 * height:
                    if best is None or gap < ordered[best].rect.x0 - line.rect.x1:
                        best = j
            if best is not None:
                other = ordered[best]
                used.add(best)
                if other in result:
                    result.remove(other)
                line = Line(line.rect | other.rect, other.size,
                            [*line.runs, Run(" ")] + other.runs, other.color,
                            True, line.symbol_start, None, other.rect.x0)
        result.append(line)
    for line in result:
        tag_marker(line)
    return result


def tag_marker(line: Line) -> None:
    text = line.text.lstrip()
    if not text or not line.horizontal:
        return
    number = NUMBER_RE.match(text)
    first = text[0]
    if number:
        marker, length = number.group(1) + number.group(2), number.end()
    elif first in BULLETS or (line.symbol_start and not first.isalnum()):
        marker, length = "-", 1
    elif (first in DASHES or first == "o" and line.symbol_start) and text[1:2] == " ":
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


# --------------------------------------------------------------------------
# OCR for scanned pages
# --------------------------------------------------------------------------


def ocr_lines(page) -> list[Line]:
    """Read a page without text layer through the tesseract command."""
    if not shutil.which("tesseract"):
        raise RuntimeError("tesseract is not installed")
    with tempfile.TemporaryDirectory() as tmp:
        image = Path(tmp) / "page.png"
        page.get_pixmap(dpi=OCR_DPI).save(image)
        tsv = subprocess.run(
            ["tesseract", str(image), "stdout", "-l", OCR_LANGUAGE, "tsv"],
            capture_output=True, text=True, check=True, env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        ).stdout
    return parse_tesseract_tsv(tsv, 72 / OCR_DPI)


def parse_tesseract_tsv(tsv: str, scale: float) -> list[Line]:
    groups: dict[tuple, list] = {}
    for row in tsv.splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) < 12 or cells[0] != "5" or not cells[11].strip():
            continue
        if float(cells[10]) < 30:
            continue
        x, y, w, h = (int(c) * scale for c in cells[6:10])
        groups.setdefault(tuple(cells[2:5]), []).append((Rect(x, y, x + w, y + h), cells[11]))
    lines = []
    for words in groups.values():
        rect = Rect(words[0][0])
        for box, _ in words:
            rect |= box
        line = Line(rect, rect.height * 0.85, [Run(" ".join(t for _, t in words))])
        line.text_x = rect.x0
        lines.append(line)
    if lines:  # letter shapes make heights noisy: snap to the usual size
        usual = statistics.median(l.size for l in lines)
        for line in lines:
            if 0.6 * usual < line.size < 1.35 * usual:
                line.size = usual
    return lines


# --------------------------------------------------------------------------
# Repeated headers, footers and logos
# --------------------------------------------------------------------------


def in_margin(rect: Rect, page: Rect) -> bool:
    return rect.y1 < page.height * 0.09 or rect.y0 > page.height * 0.91


def line_key(line: Line) -> tuple:
    return re.sub(r"\d+|\b[ivxl]+\b", "#", line.text.strip()), round(line.rect.y0 / 6)


def remove_repeated(pages: list[Page], deck: bool) -> None:
    need = max(3, len(pages) * 0.25) if deck else 3
    texts = Counter()
    images = Counter()
    for page in pages:
        texts.update({line_key(l) for l in page.lines if in_margin(l.rect, page.rect)})
        images.update({image_key(r, d) for r, d in page.images})
    image_need = max(3, len(pages) * 0.25)
    footers = {(y, round(l.size)) for page in pages for l in page.lines
               for text, y in [line_key(l)]
               if deck and l.rect.y0 > page.rect.height * 0.91 and texts[(text, y)] >= need}
    for page in pages:
        numbers = [l.rect.y1 for l in page.lines
                   if in_margin(l.rect, page.rect) and line_key(l)[0] == "#"]

        def keep(line: Line) -> bool:
            if not in_margin(line.rect, page.rect):
                return True
            if not deck and any(abs(line.rect.y1 - y) < 3 for y in numbers):
                return False  # running title next to the page number
            text, y = line_key(line)
            if text == "#":
                return False
            if any((y + d, round(line.size)) in footers for d in (-1, 0, 1)):
                return False  # same place and size as the usual footer
            return max(texts[(text, y + d)] for d in (-1, 0, 1)) < need
        kept = [l for l in page.lines if keep(l)]
        ids = {id(l) for l in kept}
        footer = [l.rect.y0 for l in page.lines
                  if id(l) not in ids and l.rect.y0 > page.rect.height * 0.91]
        page.footer_top = min(footer, default=None)
        page.lines = kept
        page.images = [(r, d) for r, d in page.images if images[image_key(r, d)] < image_need]


def image_key(rect: Rect, digest: str) -> tuple:
    return digest, round(rect.x0 / 8), round(rect.y0 / 8)


# --------------------------------------------------------------------------
# Figures and tables
# --------------------------------------------------------------------------


@dataclass
class Shape:
    rect: Rect
    image: bool = False
    simple: bool = False  # plain box or straight line
    solid: bool = False  # box or picture that can hold text


def overlaps(a: Rect, b: Rect, gap: float = 0) -> bool:
    return (a.x0 - gap < b.x1 and b.x0 - gap < a.x1
            and a.y0 - gap < b.y1 and b.y0 - gap < a.y1)


def contains_center(rect: Rect, inner: Rect) -> bool:
    cx, cy = (inner.x0 + inner.x1) / 2, (inner.y0 + inner.y1) / 2
    return rect.x0 <= cx <= rect.x1 and rect.y0 <= cy <= rect.y1


def is_white(color) -> bool:
    return color is None or min(color) > 0.97


def read_shapes(page, info: Page) -> list[Shape]:
    shapes = []
    page_area = info.rect.get_area()
    for rect, _ in info.images:
        clipped = rect & info.rect
        if clipped.is_empty or min(clipped.width, clipped.height) < 12:
            continue
        if clipped.get_area() > 0.85 * page_area and len(info.lines) > 5:
            continue  # background picture
        shapes.append(Shape(clipped, image=True, solid=True))
    for drawing in page.get_drawings():
        rect = Rect(drawing["rect"])
        stroked = drawing.get("color") is not None and "s" in drawing["type"]
        if not stroked and is_white(drawing.get("fill")):
            continue
        if stroked and is_white(drawing["color"]) and is_white(drawing.get("fill")):
            continue
        rect = Rect(max(rect.x0, 0), max(rect.y0, 0),
                    min(rect.x1, info.rect.width), min(rect.y1, info.rect.height))
        if rect.x1 < rect.x0 or rect.y1 < rect.y0:
            continue
        if rect.get_area() > 0.85 * page_area:
            continue
        flat = rect.height < 3
        if flat and rect.width > 0.8 * info.rect.width:
            continue  # ruler across the page
        if flat and any(l.rect.x0 - 3 <= rect.x0 and rect.x1 <= l.rect.x1 + 3
                        and l.rect.y0 + l.rect.height / 2 < rect.y0 < l.rect.y1 + 3
                        for l in info.lines):
            continue  # underlined text
        kinds = [item[0] for item in drawing["items"]]
        box = kinds in (["re"], ["qu"]) or (set(kinds) == {"l"} and len(kinds) <= 5)
        closed = box and kinds != ["l"] and rect.width > 8 and rect.height > 8
        filled = drawing.get("fill") is not None
        shapes.append(Shape(rect, simple=box, solid=closed or filled and not flat))
    return shapes


def cluster(shapes: list[Shape], gap: float) -> list[list[Shape]]:
    groups: list[tuple[Rect, list[Shape]]] = []
    for shape in shapes:
        rect, members = Rect(shape.rect), [shape]
        merged = True
        while merged:
            merged = False
            rest = []
            for other_rect, other in groups:
                if overlaps(rect, other_rect, gap):
                    rect = union(rect, other_rect)
                    members += other
                    merged = True
                else:
                    rest.append((other_rect, other))
            groups = rest
        groups.append((rect, members))
    return [members for _, members in groups]


def union(a: Rect, b: Rect) -> Rect:
    return Rect(min(a.x0, b.x0), min(a.y0, b.y0), max(a.x1, b.x1), max(a.y1, b.y1))


def bounds(rects) -> Rect:
    result = None
    for rect in rects:
        result = Rect(rect) if result is None else union(result, rect)
    return result


def join_loose(figures, loose, info: Page) -> set[int]:
    """Rebuild diagrams whose parts are only connected by arrows or labels.

    Changes `figures` in place and returns the ids of the rebuilt groups.
    """
    whole: set[int] = set()
    texts = [l for l in info.lines if l.marker]
    loose = [(r, g) for r, g in loose if not any(contains_center(r, l.rect) for l in texts)]
    changed = True
    while changed:
        changed = False
        for piece in loose:
            near = [f for f in figures if overlaps(f[0], piece[0], 30)
                    and any(not s.image for s in f[1])]
            if not near:
                continue
            members = [s for f in near for s in f[1]] + piece[1]
            for used in near:
                figures.remove(used)
            figures.append((bounds(s.rect for s in members), members))
            whole.add(id(members))
            loose.remove(piece)
            changed = True
            break
    return whole


def join_neighbours(figures, info: Page, title: list[Line]) -> None:
    """Merge drawings that stand close together with no body text between."""
    merged = True
    while merged:
        merged = False
        for a, b in ((a, b) for i, a in enumerate(figures) for b in figures[i + 1:]):
            if not overlaps(a[0], b[0], 30) or all(s.image for s in a[1] + b[1]):
                continue
            both = union(a[0], b[0])
            between = [l for l in info.lines if overlaps(both, l.rect)
                       and not contains_center(a[0], l.rect) and not contains_center(b[0], l.rect)]
            if any(l.rect.width > 0.3 * info.rect.width or l.marker or l in title
                   or re.match(r"(Fig|Abb|Tab)", l.text) for l in between):
                continue
            figures.remove(a)
            figures.remove(b)
            figures.append((both, a[1] + b[1]))
            merged = True
            break


def find_figures(page, info: Page, title: list[Line], deck: bool, body_size: float) -> list[Figure]:
    """Group pictures and drawings; move the text inside them to the figure."""
    figures: list[tuple[Rect, list[Shape]]] = []
    loose: list[tuple[Rect, list[Shape]]] = []  # single arrows and boxes
    for group in cluster(read_shapes(page, info), 12 if deck else 8):
        rect = bounds(s.rect for s in group)
        pictures = [s for s in group if s.image]
        if not pictures:
            distinct = {tuple(round(v / 3) for v in s.rect) for s in group}
            if all(s.simple for s in group) and len(distinct) <= 3:
                loose.append((rect, group))
                continue  # text box, rule or highlighted passage
            if rect.width < 30 or rect.height < 20:
                loose.append((rect, group))
                continue
        elif rect.width < 16 or rect.height < 16:
            continue
        figures.append((rect, group))

    whole = join_loose(figures, loose, info) if deck else set()
    join_neighbours(figures, info, title)

    title_ids = {id(l) for l in title}
    free = [l for l in info.lines if id(l) not in title_ids]
    result: list[Figure] = []
    for rect, group in figures:
        figure = Figure(rect)
        drawn = any(not s.image for s in group)
        solids = [s.rect for s in group if s.solid]
        reach = (9 if deck else 3) if drawn else 0
        for _ in range(3):
            absorbed = []
            for line in free:
                inside = contains_center(figure.rect, line.rect)
                in_solid = any(contains_center(s, line.rect) for s in solids)
                near = (drawn and overlaps(figure.rect, line.rect, reach)
                        and line.rect.width < info.rect.width * 0.25
                        and (line.size < body_size * 0.95 or not deck)
                        and not re.match(r"(Fig|Abb|Table|Tab)", line.text))
                label = (deck and not drawn and not line.marker
                         and line.rect.width < 0.2 * info.rect.width
                         and abs(line.rect.x0 + line.rect.x1 - rect.x0 - rect.x1) < 40
                         and -8 < line.rect.y0 - figure.rect.y1 < 20)
                if label or in_solid or (inside and id(group) in whole) or ((inside or near) and (not line.marker or not line.horizontal)):
                    absorbed.append(line)
            if not absorbed:
                break
            ids = {id(l) for l in absorbed}
            free = [l for l in free if id(l) not in ids]
            figure.lines += absorbed
            figure.rect = bounds([figure.rect] + [l.rect for l in absorbed])
        result.append(figure)

    merged = True
    while merged:  # labels may have made figures grow into each other
        merged = False
        for i, a in enumerate(result):
            for b in result[i + 1:]:
                if overlaps(a.rect, b.rect):
                    a.rect = union(a.rect, b.rect)
                    a.lines += b.lines
                    result.remove(b)
                    merged = True
                    break
            if merged:
                break
    info.lines = [l for l in info.lines if id(l) in title_ids or any(l is f for f in free)]
    if title:  # never show the slide title twice
        bottom = max(l.rect.y1 for l in title)
        for figure in result:
            if figure.rect.y0 < bottom < figure.rect.y1 - 20 and any(
                    overlaps(figure.rect, l.rect) for l in title) and not any(
                    l.rect.y0 < bottom for l in figure.lines):
                figure.rect.y0 = bottom
    for figure in result:
        if info.footer_top and figure.rect.y0 < info.footer_top - 20 < figure.rect.y1 - 20:
            figure.rect.y1 = info.footer_top - 3
    return result


def filled_grids(drawings, page_rect: Rect) -> list[tuple[Rect, list[list]]]:
    """Find tables drawn as adjoining filled cells without ruling lines."""
    boxes = [Shape(Rect(d["rect"])) for d in drawings
             if d.get("fill") is not None and [i[0] for i in d["items"]] == ["re"]
             and d["rect"].width > 15 and d["rect"].height > 8
             and d["rect"].get_area() < 0.6 * page_rect.get_area()]
    grids = []
    for group in cluster(boxes, 1.5):
        rects = [s.rect for s in group]
        xs, ys = edges(v for r in rects for v in (r.x0, r.x1)), edges(v for r in rects for v in (r.y0, r.y1))
        if len(xs) < 3 or len(ys) < 3 or len(rects) < 4:
            continue
        rows = []
        for y0, y1 in zip(ys, ys[1:]):
            row = []
            for x0, x1 in zip(xs, xs[1:]):
                cell = next((r for r in rects if abs(r.x0 - x0) < 3 and abs(r.y0 - y0) < 3), None)
                row.append(tuple(cell) if cell else None)
            rows.append(row)
        grids.append((bounds(rects), rows))
    return grids


def edges(values) -> list[float]:
    result: list[float] = []
    for value in sorted(values):
        if not result or value - result[-1] > 3:
            result.append(value)
    return result


def may_have_table(drawings, info: Page) -> bool:
    """Cheap test that avoids the slow table search on most pages.

    A table needs two horizontal rules and two rows with several texts.
    """
    if sum(len(rule_heights(d)) for d in drawings if not in_margin(d["rect"], info.rect)) < 2:
        return False
    rows = 0
    lines = sorted((l for l in info.lines if l.horizontal), key=lambda l: l.rect.y0)
    for above, line in zip(lines, lines[1:]):
        shared = min(above.rect.y1, line.rect.y1) - max(above.rect.y0, line.rect.y0)
        rows += shared > 0.5 * min(above.rect.height, line.rect.height)
    return rows >= 2


def rule_heights(drawing) -> list[float]:
    """Return the y positions of horizontal lines and box edges."""
    heights = []
    for item in drawing["items"]:
        if item[0] == "re" and item[1].width > 15:
            heights += [item[1].y0] if item[1].height < 3 else [item[1].y0, item[1].y1]
        elif item[0] == "l" and abs(item[1].x - item[2].x) > 15 and abs(item[1].y - item[2].y) < 1:
            heights.append(item[1].y)
    return heights


def merge_wrapped_rows(rows: list[list[list[Line]]], rules: list[float]) -> list[list[list[Line]]]:
    """Join table rows that are only the second line of wrapped cells."""
    result: list[list[list[Line]]] = []
    for row in rows:
        lines = [l for cell in row for l in cell]
        if result and lines:
            above = max((l.rect.y1 for cell in result[-1] for l in cell), default=None)
            top = min(l.rect.y0 for l in lines)
            if above is not None and top - above < 0.3 * lines[0].size and not any(
                    above - 3 <= y <= top + 3 for y in rules):
                for cell, more in zip(result[-1], row):
                    cell += more
                continue
        result.append([list(cell) for cell in row])
    return result


def find_tables(page, info: Page, pages_ref) -> list[Table]:
    """Detect ruled tables; unreliable grids are left to the figure step."""
    drawings = page.get_drawings()
    if not may_have_table(drawings, info):
        return []
    try:
        found = page.find_tables().tables
    except Exception:  # detection is optional, the figure step takes over
        return []
    grids = [(Rect(t.bbox), [r.cells for r in t.rows]) for t in found]
    grids += [g for g in filled_grids(drawings, info.rect)
              if not any(overlaps(g[0], other[0]) for other in grids)]
    tables = []
    for rect, grid in grids:
        if len(grid) < 2 or len(grid[0]) < 2:
            continue
        if any(overlaps(rect, r, -3) and r.get_area() > 400 for r, _ in info.images):
            continue
        curves = sum(1 for d in drawings if rect.intersects(d["rect"])
                     and any(i[0] == "c" for i in d["items"]))
        if curves > 2:
            continue
        inside = [l for l in info.lines if contains_center(rect, l.rect)]
        rows, placed = [], set()
        cells_total = cells_filled = cells_missing = 0
        for row in grid:
            cells = []
            for cell in row:
                cells_total += 1
                if cell is None:
                    cells_missing += 1
                    cells.append([])
                    continue
                box = Rect(cell)
                members = [l for l in inside if id(l) not in placed and contains_center(box, l.rect)]
                placed.update(id(l) for l in members)
                cells_filled += bool(members)
                cells.append(members)
            rows.append(cells)
        header_full = all(rows[0])
        if cells_missing > 0.35 * cells_total:
            continue
        if cells_filled < (0.3 if header_full else 0.5) * cells_total:
            continue
        if len(placed) < 0.9 * len(inside) or not inside:
            continue
        rules = [y for d in drawings if rect.intersects(d["rect"] + (-1, -1, 1, 1)) for y in rule_heights(d)]
        rows = [[cell_text(cell, pages_ref) for cell in row] for row in merge_wrapped_rows(rows, rules)]
        rows = [r for r in rows if any(r)]
        used = [c for c in range(len(rows[0])) if any(r[c] for r in rows)]
        rows = [[r[c] for c in used] for r in rows]
        if len(rows) < 2 or len(used) < 2:
            continue
        info.lines = [l for l in info.lines if id(l) not in placed]
        tables.append(Table(rect, rows))
    return tables


def cell_text(lines: list[Line], pages_ref) -> str:
    parts: list[list[Run]] = []
    last = None
    for line in sorted(lines, key=lambda l: (round(l.rect.y0 / 4), l.rect.x0)):
        gap = line.rect.y0 - last.rect.y1 if last else 0
        last = line
        if line.marker or not parts or gap > 0.25 * line.size:
            prefix = {"-": "• ", None: ""}.get(line.marker, f"{line.marker} ")
            parts.append(([Run(prefix)] if prefix else []) + list(line.runs))
        else:
            parts[-1] = join_runs(parts[-1], line.runs, None)
    return "<br>".join(render_runs(p, pages_ref) for p in parts).replace("|", "\\|")


# --------------------------------------------------------------------------
# Reading order
# --------------------------------------------------------------------------


def column_gap(items: list, width: float) -> float | None:
    """Return the x position of a gap that separates two real columns."""
    spans = sorted((i.rect.x0, i.rect.x1) for i in items)
    right = spans[0][1]
    for x0, x1 in spans[1:]:
        if x0 - right > 0.012 * width:
            cut = (x0 + right) / 2
            sides = split_at(items, cut)
            pictures = any(all(not isinstance(i, Line) for i in side) for side in sides)
            if pictures or all(is_column(side, width) for side in sides):
                return cut
        right = max(right, x1)
    return None


def has_gap(items: list, width: float) -> bool:
    spans = sorted((i.rect.x0, i.rect.x1) for i in items)
    right = spans[0][1]
    for x0, x1 in spans[1:]:
        if x0 - right > 0.012 * width:
            return True
        right = max(right, x1)
    return False


def split_at(items: list, cut: float) -> tuple[list, list]:
    return [i for i in items if i.rect.x1 <= cut], [i for i in items if i.rect.x1 > cut]


def is_column(items: list, width: float) -> bool:
    if any(not isinstance(i, Line) for i in items):
        return True
    widest = max(i.rect.width for i in items)
    return widest > 0.12 * width and (len(items) > 1 or widest > 0.2 * width)


def by_rows(items: list) -> list:
    """Sort top to bottom, and left to right for items on the same row."""
    rows: list[list] = []
    for item in sorted(items, key=lambda i: i.rect.y0 + i.rect.y1):
        middle = (item.rect.y0 + item.rect.y1) / 2
        last = rows[-1][0].rect if rows else None
        if last and abs(middle - (last.y0 + last.y1) / 2) < 0.35 * min(last.height, item.rect.height):
            rows[-1].append(item)
        else:
            rows.append([item])
    return [i for row in rows for i in sorted(row, key=lambda i: i.rect.x0)]


def split_below(items: list, gap: float) -> tuple[list, list] | None:
    """Split at the first blank horizontal strip that is at least `gap` high."""
    ordered = sorted(items, key=lambda i: i.rect.y0)
    bottom = ordered[0].rect.y1
    for index, item in enumerate(ordered[1:], 1):
        if item.rect.y0 - bottom >= gap:
            return ordered[:index], ordered[index:]
        bottom = max(bottom, item.rect.y1)
    return None


def reading_order(items: list, width: float) -> list[list]:
    """Split items into groups that are read one after the other."""
    if len(items) < 2:
        return [items] if items else []
    cut = column_gap(items, width)
    if cut is not None:
        left, right = split_at(items, cut)
        if any(all(not isinstance(i, Line) for i in side) for side in (left, right)):
            # A column of pictures only: text above or below it keeps its place.
            parts = split_below(items, 0.008 * width)
            if parts:
                return reading_order(parts[0], width) + reading_order(parts[1], width)
        return reading_order(left, width) + reading_order(right, width)
    bands: list[list] = []
    bottom = None
    for item in sorted(items, key=lambda i: i.rect.y0):
        middle = item.rect.y0 + min(4, item.rect.height * 0.25)
        if bottom is None or middle >= bottom:
            bands.append([item])
            bottom = item.rect.y1
        else:
            bands[-1].append(item)
            bottom = max(bottom, item.rect.y1)
    if len(bands) == 1:
        return [by_rows(items)]
    groups: list[list] = []
    plain: list = []
    start = 0
    while start < len(bands):
        end = None
        merged: list = []
        for stop in range(start, len(bands)):
            merged = merged + bands[stop]
            if len(merged) > 1 and not has_gap(merged, width):
                break  # a wider line closes the gap for all that follows
            if len(merged) > 1 and column_gap(merged, width) is not None:
                end = stop
        if end is None:  # this band spans all columns
            plain += by_rows(bands[start])
            start += 1
            continue
        # Leading full-width bands belong before the columns.
        first = start
        while first < end and column_gap([i for b in bands[first + 1:end + 1] for i in b], width) is not None \
                and len(bands[first]) == 1:
            plain += bands[first]
            first += 1
        if plain:
            groups.append(plain)
            plain = []
        groups += reading_order([i for b in bands[first:end + 1] for i in b], width)
        start = end + 1
    if plain:
        groups.append(plain)
    return groups


# --------------------------------------------------------------------------
# Inline Markdown
# --------------------------------------------------------------------------

URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"“”]+[^\s<>\"“”.,;:!?)\]'’]")


def escape(text: str) -> str:
    text = "".join(PRIVATE_USE.get(c, "" if "\ue000" <= c <= "\uf8ff" else c) for c in text)
    text = re.sub(r"([\\`*\[\]<$])", r"\\\1", text)
    text = re.sub(r"(?<!\w)_|_(?!\w)", r"\\_", text)
    text = re.sub(r"#(?=\w)", r"\\#", text)
    return re.sub(r"(~~|==|%%)", r"\\\1", text)


def escape_plain(text: str) -> str:
    """Escape text, but turn visible URLs into autolinks."""
    result, position = [], 0
    for match in URL_RE.finditer(text):
        result.append(escape(text[position:match.start()]))
        url = match.group()
        result.append(f"<{url}>" if url.startswith("http") else f"[{escape(url)}](https://{url})")
        position = match.end()
    result.append(escape(text[position:]))
    return "".join(result)


def link_target(link: str, pages_ref: dict[int, str]) -> str:
    if link.startswith("page:"):
        return pages_ref.get(int(link[5:]), "")
    return quote(link, safe="/:?#[]@!$&'*+,;=%~-._")


def render_runs(runs: list[Run], pages_ref: dict[int, str]) -> str:
    runs = [Run(r.text, *r.style) for r in runs if r.text]
    for before, hole, after in zip(runs, runs[1:], runs[2:]):
        if before.link and before.link == after.link and not hole.link and len(hole.text.strip()) <= 2:
            hole.link = before.link  # link areas often leave out a hyphen
    merged: list[Run] = []
    for run in runs:
        if not run.text:
            continue
        if merged and (merged[-1].style == run.style or not run.text.strip()):
            merged[-1].text += run.text
        else:
            merged.append(Run(run.text, *run.style))
    parts: list[str] = []
    for emphasis, group in groupby(merged, key=lambda r: (r.bold, r.italic)):
        text = "".join(render_run(r, pages_ref) for r in group)
        core = text.strip()
        if re.search(r"\w", core):
            mark = "**" * emphasis[0] + "*" * emphasis[1]
            core = f"{mark}{core}{mark}"
        parts.append(" " * text.startswith(" ") + core + " " * (text.endswith(" ") and bool(core)))
    return re.sub(r" {2,}", " ", "".join(parts)).strip()


def render_run(run: Run, pages_ref: dict[int, str]) -> str:
    body = re.sub(r"\s+", " ", run.text)
    core = body.strip()
    if not core:
        return body
    target = link_target(run.link, pages_ref) if run.link else ""
    if target and core in (run.link, target) and core.startswith("http"):
        text = f"<{target}>"
    elif target:
        text = f"[{escape(core)}]({target})"
    else:
        text = escape_plain(core)
        if run.sup:
            text = f"<sup>{text}</sup>"
    return " " * body.startswith(" ") + text + " " * body.endswith(" ")


def join_runs(left: list[Run], right: list[Run], vocabulary: set[str] | None) -> list[Run]:
    """Join two wrapped lines, removing end-of-line hyphens where needed."""
    left = [Run(r.text, *r.style) for r in left]
    right = [Run(r.text, *r.style) for r in right]
    if not left or not right:
        return left or right
    left[-1].text = left[-1].text.rstrip()
    before, after = "".join(r.text for r in left), "".join(r.text for r in right).lstrip()
    tail = re.search(r"([^\W\d_]+)-$", before)
    head = re.match(r"[^\W\d_]+", after)
    same_link = left[-1].link and left[-1].link == right[0].link
    if same_link and re.match(r"https?://|www\.", left[-1].text) and left[-1].text.strip() != left[-1].link:
        right[0].text = right[0].text.lstrip()
    elif re.search(r"https?://\S*[/\-_=?&]$", before) and re.match(r"[\w%]", after):
        right[0].text = right[0].text.lstrip()
    elif tail and head and head.group()[0].islower():
        hyphenated = f"{tail.group(1)}-{head.group()}".lower()
        joined = f"{tail.group(1)}{head.group()}".lower()
        if vocabulary is not None and (joined in vocabulary or hyphenated not in vocabulary):
            left[-1].text = left[-1].text[:-1]
        right[0].text = right[0].text.lstrip()
    else:
        left[-1].text += " "
    return left + right


def build_vocabulary(pages: list[Page]) -> set[str]:
    words: set[str] = set()
    for page in pages:
        for line in page.lines:
            words.update(w.lower() for w in re.findall(r"[^\W\d_]+(?:-[^\W\d_]+)*", line.text))
    return words


# --------------------------------------------------------------------------
# Paragraphs, lists and headings
# --------------------------------------------------------------------------


@dataclass
class Draft:
    """A paragraph or list item while its lines are being collected."""

    lines: list[Line]
    runs: list[Run]
    marker: str | None
    breaks: list[list[Run]] = field(default_factory=list)  # finished hard-broken parts


class Writer:
    def __init__(self, deck: bool, body_size: float, levels: dict[float, int],
                 outline: dict[tuple[int, str], int], vocabulary: set[str],
                 pages_ref: dict[int, str]):
        self.deck = deck
        self.body_size = body_size
        self.levels = levels
        self.outline = outline
        self.vocabulary = vocabulary
        self.pages_ref = pages_ref
        self.blocks: list[Block] = []
        self.indents: list[float] = []

    def add(self, kind: str, text: str, page: int, level: int = 0, marker: str = "") -> None:
        if text.strip():
            self.blocks.append(Block(kind, text.strip(), level, page, marker))

    def text_group(self, lines: list[Line], page: Page) -> None:
        """Turn consecutive lines of one column into paragraphs and lists."""
        right = max(l.rect.x1 for l in lines)
        left = statistics.median_low([l.rect.x0 for l in lines if not l.marker] or [0])
        draft: Draft | None = None
        for line in lines:
            mode = self.continuation(draft, line, right, left, page) if draft else "new"
            if mode == "new":
                self.flush(draft, page)
                draft = Draft([line], list(line.runs), line.marker)
            elif mode == "break":
                draft.breaks.append(draft.runs)
                draft.runs = list(line.runs)
                draft.lines.append(line)
            else:
                draft.runs = join_runs(draft.runs, line.runs, self.vocabulary)
                draft.lines.append(line)
        self.flush(draft, page)

    def continuation(self, draft: Draft, line: Line, right: float, left: float, page: Page) -> str:
        last = draft.lines[-1]
        if line.marker:
            return "new"
        same_row = min(last.rect.y1, line.rect.y1) - max(last.rect.y0, line.rect.y0) \
            > 0.6 * min(last.rect.height, line.rect.height)
        if same_row and line.rect.x0 >= last.rect.x1 - 2:
            return "join"
        if abs(line.size - last.size) > max(0.8, 0.08 * last.size):
            return "new"
        pitch = (line.rect.y0 + line.rect.y1 - last.rect.y0 - last.rect.y1) / 2
        if pitch > 1.75 * line.size or pitch < 0:
            return "new"
        if draft.marker:
            if line.rect.x0 < draft.lines[0].rect.x0 + 0.3 * line.size:
                return "new"
        elif last.bold != line.bold and (last.bold or line.bold) and not self.deck:
            if len(draft.lines) == 1 and last.rect.x1 < right - 0.15 * page.rect.width:
                return "new"
        word = line.text.split(" ")[0]
        room = right - last.rect.x1 - len(word) * 0.55 * line.size
        short = room > (0.05 if self.deck else 0.1) * page.rect.width
        if self.deck:
            return "break" if short else "join"
        if draft.marker:
            return "join"
        ended = re.search(r"[.:!?\"”)]$", last.text.strip())
        indented = line.rect.x0 > left + 0.8 * line.size and last.rect.x0 < left + 0.5 * line.size
        if (short and ended) or (indented and (ended or short)):
            return "new"
        return "join"

    def flush(self, draft: Draft | None, page: Page) -> None:
        if draft is None:
            return
        first = draft.lines[0]
        plain = re.sub(r"\s+", " ", " ".join(l.text for l in draft.lines)).strip()
        marker = draft.marker
        level = self.heading_level(draft, plain, page)
        if level:
            runs = [Run(r.text, False, r.italic and not r.bold, r.sup, r.link)
                    for part in [*draft.breaks, draft.runs] for r in [*part, Run(" ")]]
            prefix = f"{marker} " if marker and marker != "-" else ""
            self.indents = []
            self.add("heading", prefix + render_runs(runs, self.pages_ref), page.number, level)
            return
        parts = [render_runs(r, self.pages_ref) for r in [*draft.breaks, draft.runs]]
        text = "<br>".join(p for p in parts if p)
        if marker:
            x = first.rect.x0
            while self.indents and x < self.indents[-1] - 5:
                self.indents.pop()
            if not self.indents or x > self.indents[-1] + 5:
                self.indents.append(x)
            self.add("item", text, page.number, len(self.indents) - 1, marker)
        else:
            self.indents = []
            self.add("para", re.sub(r"^([-+>]|#+|\d+[.)]) ", r"\\\1 ", text), page.number)

    def heading_level(self, draft: Draft, plain: str, page: Page) -> int:
        if self.deck or draft.marker == "-" or len(plain) > 160:
            return 0
        full = f"{draft.marker} {plain}" if draft.marker else plain
        for number in (page.number, page.number - 1, page.number + 1):
            for text in (full, plain):
                if (number, normalize(text)) in self.outline:
                    return self.outline[(number, normalize(text))]
        if draft.marker or not re.search(r"[^\W\d_]{2}", plain):
            return 0
        size = round(draft.lines[0].size)
        if size in self.levels and len(draft.lines) <= 4:
            return self.levels[size]
        if draft.lines[0].bold and len(draft.lines) <= 2 and not plain.endswith((".", ":", ",")):
            if re.match(r"(\d+(\.\d+)*\.?|[A-Z]\.\d+)\s", plain):
                return min(6, max(self.levels.values(), default=1) + 1)
        return 0

    def figure(self, figure: Figure, path: str, label: str, page: Page) -> None:
        if not self.deck:
            self.indents = []
        parts = [f"![{label}]({path})"]
        words = [escape(re.sub(r"\s+", " ", t)) for t in figure_texts(figure.lines)]
        if words:
            parts.append(f"*Text in figure:* {' · '.join(words)}")
        seen = set()
        for line in figure.lines:
            for run in line.runs:
                if run.link and run.link not in seen:
                    seen.add(run.link)
                    parts.append(render_runs([Run(run.text, link=run.link)], self.pages_ref))
        for uri in figure.links:
            if uri not in seen:
                seen.add(uri)
                parts.append(self.bare_link(uri))
        self.add("figure", "\n\n".join(p for p in parts if p), page.number)

    def bare_link(self, uri: str) -> str:
        target = link_target(uri, self.pages_ref)
        if not target:
            return ""
        if uri.startswith("page:"):
            return f"[Go to page {uri[5:]}]({target})"
        return f"Link: <{target}>" if target.startswith("http") else f"[{escape(uri)}]({target})"

    def table(self, table: Table, page: Page) -> None:
        self.indents = []
        header, *body = table.rows
        rows = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
        rows += ["| " + " | ".join(r) + " |" for r in body]
        self.add("table", "\n".join(rows), page.number)

    def render(self, title: str, anchors: set[int]) -> str:
        """Join all blocks; mark the first block of pages that are linked to."""
        self.join_page_breaks()
        self.keep_lists_together()
        output = [f"# {title}"]
        previous = None
        anchored: set[int] = set()
        for block in self.blocks:
            if block.kind == "heading":
                text = f"{'#' * block.level} {block.text}"
            elif block.kind == "item":
                body = block.text
                text = f"{' ' * 4 * block.level}{block.marker} {body}"
            else:
                text = block.text
            if (block.page in anchors and block.page not in anchored
                    and not (self.deck and block.kind == "heading")):
                anchored.add(block.page)
                separator = "\n\n" if block.kind in ("table", "figure") else " "
                text += f"{separator}^{'slide' if self.deck else 'page'}-{block.page}"
            tight = block.kind == "item" and previous == "item"
            output.append(("\n" if tight else "\n\n") + text)
            previous = block.kind
        return "".join(output).rstrip() + "\n"

    def keep_lists_together(self) -> None:
        """Move a figure out of a nested list, to the end of the sub-list."""
        result: list[Block] = []
        waiting: list[Block] = []
        for index, block in enumerate(self.blocks):
            if block.kind == "figure":
                following = next((b for b in self.blocks[index:] if b.kind != "figure"), None)
                if following and following.kind == "item" and following.level > 0:
                    waiting.append(block)
                    continue
            elif waiting and not (block.kind == "item" and block.level > 0):
                result += waiting
                waiting = []
            result.append(block)
        self.blocks = result + waiting

    def join_page_breaks(self) -> None:
        """Continue paragraphs that were cut by a page break."""
        if self.deck:
            return
        result: list[Block] = []
        for block in self.blocks:
            last = next((b for b in reversed(result) if b.kind not in ("figure", "table")), None)
            if (last and block.kind == "para" and last.kind in ("para", "item")
                    and block.page in (last.page, last.page + 1) and re.match(r"[a-zäöü]", block.text)
                    and re.search(r"[\w,;-]$", last.text)
                    and (block.page == last.page
                         or not any(b.page == block.page and b.kind != "figure" for b in result))):
                if re.search(r"[a-zäöü]-$", last.text):
                    last.text = last.text[:-1] + block.text
                else:
                    last.text += " " + block.text
                continue
            result.append(block)
        self.blocks = result


def figure_texts(lines: list[Line]) -> list[str]:
    """Join label lines that sit directly below each other."""
    result: list[tuple[Line, str]] = []
    for line in sorted(lines, key=lambda l: (round(l.rect.y0 / 3), l.rect.x0)):
        text = line.text.strip()
        for index, (above, joined) in enumerate(result):
            gap = line.rect.y0 - above.rect.y1
            centered = abs((line.rect.x0 + line.rect.x1) - (above.rect.x0 + above.rect.x1)) < 8
            aligned = min(abs(line.rect.x0 - above.rect.x0), abs(line.rect.x0 - above.text_x)) < 3
            if (line.horizontal and above.horizontal and (centered or aligned) and not line.marker
                    and abs(line.size - above.size) < 0.5 and -0.5 * line.size < gap < 0.25 * line.size):
                result[index] = (line, f"{joined} {text}")
                break
        else:
            result.append((line, text))
    return [t for _, t in result if re.search(r"\w", t)]


def normalize(text: str) -> str:
    return re.sub(r"\W+", "", text).lower()


# --------------------------------------------------------------------------
# Document structure
# --------------------------------------------------------------------------


def is_deck(document) -> bool:
    rect = document[0].rect
    return 1.3 <= rect.width / rect.height <= 1.8 and len(document) > 2


def body_font_size(pages: list[Page]) -> float:
    sizes = Counter()
    for page in pages:
        for line in page.lines:
            sizes[round(line.size)] += len(line.text)
    return sizes.most_common(1)[0][0] if sizes else 10


def heading_levels(pages: list[Page], body: float, first: int) -> dict[float, int]:
    """Map font sizes that are clearly larger than the body to heading levels."""
    sizes = Counter()
    for page in pages:
        for line in page.lines:
            if round(line.size) >= body * 1.15 and len(line.text.strip()) > 2:
                sizes[round(line.size)] += 1
    ranked = sorted(sizes, reverse=True)
    return {size: min(first + index, 5) for index, size in enumerate(ranked)}


def title_style(pages: list[Page]) -> tuple | None:
    """Find the usual position and style of slide titles."""
    styles = Counter()
    for page in pages:
        top = [l for l in page.lines if l.rect.y0 < 0.2 * page.rect.height
               and not l.marker and l.horizontal and l.size >= 0.03 * page.rect.height]
        if top:
            line = min(top, key=lambda l: l.rect.y0)
            styles[(round(line.size), line.color, line.bold)] += 1
    return styles.most_common(1)[0][0] if styles else None


def slide_title(page: Page, style: tuple | None) -> list[Line]:
    candidates = [l for l in page.lines if not l.marker and l.horizontal
                  and l.size >= 0.03 * page.rect.height]
    if not candidates:
        return []
    usual = [l for l in candidates if (round(l.size), l.color, l.bold) == style
             and l.rect.y0 < 0.25 * page.rect.height]
    top = [l for l in candidates if l.rect.y0 < 0.14 * page.rect.height
           and l.rect.x0 < 0.3 * page.rect.width]
    if usual or top:
        first = min(usual or top, key=lambda l: l.rect.y0)
    elif page.number == 1 or not any(l.marker for l in page.lines):
        largest = max(round(l.size) for l in candidates)
        first = min((l for l in candidates if round(l.size) == largest),
                    key=lambda l: (not l.bold, l.rect.y0))
        if page.number > 1 and (round(first.size), first.color, first.bold) != style:
            return []
    else:
        return []
    title = [first]
    for line in sorted(candidates, key=lambda l: (l.rect.y0, l.rect.x0)):
        last = title[-1]
        if line in title or (round(line.size), line.color) != (round(first.size), first.color):
            continue
        row = abs(line.rect.y0 - last.rect.y0) < 3 and line.rect.x0 > last.rect.x0
        below = (0 < line.rect.y0 - last.rect.y0 < 1.5 * line.size
                 and abs(line.rect.x0 - first.rect.x0) < 4 and line.bold == first.bold)
        if row or below:
            title.append(line)
    return title


def slide_heading(page: Page, title: list[Line]) -> str:
    text = re.sub(r"\s+", " ", " ".join(l.text.strip() for l in title)).strip()
    return text or f"Slide {page.number}"


def heading_reference(heading: str) -> str:
    """Link target of a heading the way Obsidian expects it."""
    cleaned = re.sub(r"\s+", " ", re.sub(r"[#|^:\[\]\\%]", " ", heading)).strip()
    return "#" + quote(cleaned)


# --------------------------------------------------------------------------
# Converting one PDF
# --------------------------------------------------------------------------


def read_document(document, report: Report) -> list[Page]:
    pages = []
    for index, page in enumerate(document):
        if page.rotation:
            page.remove_rotation()
        info = Page(index + 1, Rect(page.rect))
        info.links = page_links(page, len(document))
        info.images = [(Rect(i["bbox"]), i["digest"].hex()) for i in page.get_image_info(hashes=True)]
        info.lines = merge_markers(read_lines(page, text_links(info.links, info.images)), info.rect)
        if needs_ocr(page, info):
            read_scan(page, info, report)
        pages.append(info)
    return pages


COMMON_WORDS = set("the of and to in is a for that with as are on be this it by or an "
                   "der die das und ist von zu den mit ein eine für im auf nicht".split())


def needs_ocr(page, info: Page) -> bool:
    """True for scans, outlined text and text layers with a broken encoding."""
    text = " ".join(l.text for l in info.lines)
    if len(text) < 20:
        covered = sum((r & info.rect).get_area() for r, _ in info.images)
        return covered > 0.5 * info.rect.get_area() or len(page.get_drawings()) > 500
    words = text.lower().split()
    if len(text) < 600:
        return False
    known = sum(w in COMMON_WORDS for w in words)
    broken = sum(c == "\ufffd" or ord(c) < 32 for c in text)
    return known == 0 or broken > 0.1 * len(text)


def read_scan(page, info: Page, report: Report) -> None:
    try:
        lines = ocr_lines(page)
    except (RuntimeError, subprocess.CalledProcessError) as error:
        report.warnings.append(f"page {info.number}: no text layer, OCR failed ({error})")
        return
    if sum(len(l.text.split()) for l in lines) < 60:
        return  # photo or cover: keep it as a picture
    info.lines = merge_markers(lines, info.rect)
    info.ocr = True
    # Pictures that are the scan itself are not figures.
    covered = sum((r & info.rect).get_area() for r, _ in info.images)
    info.outlined = covered > 0.5 * info.rect.get_area() or len(page.get_drawings()) > 500


def convert_pdf(pdf: Path, note: Path) -> Report:
    """Convert one PDF and write the note with its figures."""
    report = Report()
    assets = note.parent / ASSETS_DIR_NAME / note.stem
    with pymupdf.open(pdf) as document, tempfile.TemporaryDirectory() as tmp:
        if document.needs_pass:
            raise ValueError("PDF is password protected")
        deck = is_deck(document)
        pages = read_document(document, report)
        remove_repeated(pages, deck)
        report.pages = len(pages)

        unit = "slide" if deck else "page"
        digits = max(2, len(str(len(pages))))
        body = body_font_size(pages)
        targets = {int(u[5:]) for p in pages for _, u in p.links if u.startswith("page:")}
        style = title_style(pages) if deck else None
        titles = {p.number: slide_title(p, style) if deck else [] for p in pages}
        if deck:
            references = {p.number: heading_reference(slide_heading(p, titles[p.number])) for p in pages}
            # Headings that occur more than once cannot be linked by name.
            counts = Counter(r.lower() for r in references.values())
            targets = {n for n in targets if counts[references[n].lower()] > 1}
            references |= {n: f"#^slide-{n}" for n in targets}
        else:
            references = {n: f"#^page-{n}" for n in targets}
        toc = [] if deck else [e for e in document.get_toc() if e[1].strip()]
        outline = {(e[2], normalize(e[1])): min(e[0] + 1, 6) for e in toc}
        levels = {} if len(toc) > 4 else heading_levels(pages, body, 2)
        writer = Writer(deck, body, levels, outline, build_vocabulary(pages), references)

        scanned = []
        for page, info in zip(document, pages):
            title = titles[info.number]
            if deck:
                runs = [Run(r.text, link=r.link) for l in title for r in [*l.runs, Run(" ")]]
                heading = render_runs(runs, references) or f"Slide {info.number}"
                writer.add("heading", heading, info.number, 2)
                writer.indents = []
            if info.ocr:
                scanned.append(info.number)
            tables = [] if info.ocr else find_tables(page, info, references)
            if tables:
                info.images = [(r, d) for r, d in info.images
                               if not any(contains_center(t.rect, r) for t in tables)]
            figures = [] if info.outlined else find_figures(page, info, title, deck, body)
            figures = [f for f in figures if not any(
                (f.rect & t.rect).get_area() > (0.6 if f.lines else 0.3) * f.rect.get_area()
                for t in tables)]
            unplaced = assign_links(info, figures, title, tables)

            used = {id(l) for l in title}
            items = [l for l in info.lines if id(l) not in used and l.horizontal] + figures + tables
            count = 0
            left = None
            for group in reading_order(items, info.rect.width):
                starts = [i.rect.x0 for i in group if isinstance(i, Line)]
                if starts:
                    if left is not None and min(starts) > left + 0.25 * info.rect.width:
                        writer.indents = []  # a new column starts a new list
                    left = min(starts)
                text: list[Line] = []
                for item in group + [None]:
                    if isinstance(item, Line):
                        text.append(item)
                        continue
                    if text:
                        writer.text_group(text, info)
                        text = []
                    if isinstance(item, Table):
                        writer.table(item, info)
                        report.tables += 1
                    elif isinstance(item, Figure):
                        count += 1
                        name = f"{unit}-{info.number:0{digits}d}-{count}.png"
                        clip = (item.rect + (-2, -2, 2, 2)) & page.rect
                        page.get_pixmap(matrix=pymupdf.Matrix(FIGURE_SCALE, FIGURE_SCALE),
                                        clip=clip).save(Path(tmp) / name)
                        path = quote(f"{ASSETS_DIR_NAME}/{note.stem}/{name}")
                        writer.figure(item, path, f"{unit.capitalize()} {info.number}, figure {count}", info)
                        report.figures += 1
            for uri in unplaced:
                writer.add("para", writer.bare_link(uri), info.number)
            report.links += len(info.links)
            if not any(b.page == info.number and (b.kind != "heading" or title) for b in writer.blocks):
                report.warnings.append(f"{unit} {info.number}: no content found")
        if scanned:
            report.warnings.append(f"{len(scanned)} scanned pages read by OCR: {compact(scanned)}")

        markdown = writer.render(note.stem, targets)
        note.parent.mkdir(parents=True, exist_ok=True)
        replace_assets(Path(tmp), assets)
        note.write_text(markdown, encoding="utf-8")
    return report


def assign_links(info: Page, figures: list[Figure], title: list[Line], tables: list[Table]) -> list[str]:
    """Attach links without text to the figure below them; return the rest."""
    texts = [r.link for l in info.lines for r in l.runs if r.link]
    texts += [r.link for f in figures for l in f.lines for r in l.runs if r.link]
    seen = set(texts)
    cells = " ".join(c for t in tables for row in t.rows for c in row)
    rest = []
    for rect, uri in info.links:
        if uri in seen or (not uri.startswith("page:") and link_target(uri, {}) in cells):
            continue
        seen.add(uri)
        home = next((f for f in figures if contains_center(f.rect, rect) or overlaps(f.rect, rect)), None)
        if home:
            home.links.append(uri)
        elif not uri.startswith("page:"):
            rest.append(uri)
    return rest


def replace_assets(source: Path, assets: Path) -> None:
    """Swap the generated pictures; files added by the user are kept."""
    if assets.is_dir():
        for old in assets.iterdir():
            if re.fullmatch(r"(slide|page)-\d+-\d+\.png", old.name):
                old.unlink()
    new = sorted(source.glob("*.png"))
    if new:
        assets.mkdir(parents=True, exist_ok=True)
        for file in new:
            shutil.move(str(file), assets / file.name)
    elif assets.is_dir() and not any(assets.iterdir()):
        assets.rmdir()


def compact(numbers: list[int]) -> str:
    """Format 1,2,3,7 as '1-3, 7'."""
    ranges: list[list[int]] = []
    for n in numbers:
        if ranges and n == ranges[-1][1] + 1:
            ranges[-1][1] = n
        else:
            ranges.append([n, n])
    return ", ".join(f"{a}-{b}" if a != b else str(a) for a, b in ranges)


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def find_pdfs(source: Path, only: str | None) -> list[Path]:
    pdfs = sorted(p for p in source.rglob("*") if p.is_file() and p.suffix.lower() == ".pdf")
    if only:
        pdfs = [p for p in pdfs if only.lower() in str(p.relative_to(source)).lower()]
    return pdfs


def convert_safely(pdf: Path, note: Path) -> tuple[Path, Report | None, str]:
    """Convert one PDF; one bad file must not stop the others."""
    pymupdf.TOOLS.mupdf_display_errors(False)
    try:
        return pdf, convert_pdf(pdf, note), ""
    except Exception as error:
        return pdf, None, f"{type(error).__name__}: {error}"


def run_all(todo: list[tuple[Path, Path]], jobs: int):
    """Yield (pdf, report, error) for each file, several at a time."""
    if jobs <= 1 or len(todo) <= 1:
        for pdf, note in todo:
            yield convert_safely(pdf, note)
        return
    todo = sorted(todo, key=lambda t: -t[0].stat().st_size)  # longest first
    with ProcessPoolExecutor(min(jobs, len(todo))) as pool:
        futures = [pool.submit(convert_safely, pdf, note) for pdf, note in todo]
        for future in as_completed(futures):
            yield future.result()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert PDFs to Markdown notes with figures.")
    parser.add_argument("--src", type=Path, default=SOURCE_DIR, help=f"default: {SOURCE_DIR}")
    parser.add_argument("--dst", type=Path, default=TARGET_DIR, help=f"default: {TARGET_DIR}")
    parser.add_argument("--only", metavar="TEXT", help="convert only PDFs whose path contains TEXT")
    parser.add_argument("--force", action="store_true", help="overwrite existing notes")
    parser.add_argument("--jobs", type=int, default=PARALLEL_JOBS,
                        help=f"number of PDFs converted at the same time (default: {PARALLEL_JOBS})")
    args = parser.parse_args(argv)

    if not args.src.is_dir():
        print(f"Error: source folder not found: {args.src}", file=sys.stderr)
        return 2
    if not args.dst.exists():
        args.dst.mkdir(parents=True)
        print(f"Created target folder: {args.dst}")
    pdfs = find_pdfs(args.src, args.only)
    if not pdfs:
        print("No matching PDFs found.")
        return 0

    converted = skipped = 0
    failed = []
    todo: list[tuple[Path, Path]] = []
    for pdf in pdfs:
        relative = pdf.relative_to(args.src)
        note = args.dst / relative.with_name(pdf.stem + ".md")
        if note.exists() and not args.force:
            print(f"skip  {relative} (note exists, use --force to overwrite)")
            skipped += 1
        else:
            todo.append((pdf, note))
    for pdf, report, error in run_all(todo, args.jobs):
        relative = pdf.relative_to(args.src)
        if report is None:
            print(f"FAIL  {relative}: {error}", file=sys.stderr)
            failed.append(relative)
            continue
        converted += 1
        print(f"ok    {relative}: {report.pages} pages, {report.figures} figures, "
              f"{report.tables} tables, {report.links} links", flush=True)
        for warning in report.warnings:
            print(f"      ! {warning}")
    print(f"\n{converted} converted, {skipped} skipped, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
