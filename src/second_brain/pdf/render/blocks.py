"""Step 5: turn the page layouts into paragraphs, lists, headings and figures."""

from __future__ import annotations

import re
import statistics
from collections.abc import Iterable
from dataclasses import replace
from urllib.parse import quote

from second_brain.pdf.core.geometry import vertical_overlap
from second_brain.pdf.core.inline import (
    bare_link,
    collapse,
    escape,
    join_runs,
    line_runs,
    render_runs,
)
from second_brain.pdf.core.model import (
    Block,
    BlockKind,
    Draft,
    Figure,
    Item,
    Line,
    Link,
    PageLayout,
    Run,
    Table,
)
from second_brain.pdf.core.profile import Column, Join
from second_brain.pdf.extract.analysis import Context, OutlineKey, normalize

LINE_PITCH = 1.75  # a larger distance starts a new paragraph, relative to the font size
MAX_HEADING_LENGTH = 160
INDENT_TOLERANCE = 5


def build_blocks(layouts: Iterable[PageLayout], context: Context, assets: str) -> list[Block]:
    """Return the blocks of all pages. `assets` is the folder with the figures."""
    builder = BlockBuilder(context, assets)
    for layout in layouts:
        builder.add_page(layout)
    return builder.blocks


class BlockBuilder:
    def __init__(self, context: Context, assets: str) -> None:
        self.context = context
        self.assets = assets
        self.blocks: list[Block] = []
        self.page_number = 0
        self.page_width = 0.0
        self.indents: list[float] = []  # x positions of the open list levels

    def add_page(self, layout: PageLayout) -> None:
        self.page_number = layout.page.number
        self.page_width = layout.page.rect.width
        if self.context.profile.has_slide_titles:
            # The heading itself is bold, so only links are kept.
            runs = [Run(run.text, link=run.link) for run in line_runs(layout.title)]
            self.add("heading", self.render(runs) or f"Slide {self.page_number}", level=2)
            self.indents = []
        left = None
        for group in layout.groups:
            starts = [item.rect.x0 for item in group if isinstance(item, Line)]
            if starts:
                if left is not None and min(starts) > left + 0.25 * self.page_width:
                    self.indents = []  # a new column starts a new list
                left = min(starts)
            self.add_group(group)
        for link in layout.loose_links:
            self.add("para", bare_link(link, self.context.references))

    def add_group(self, group: list[Item]) -> None:
        text: list[Line] = []
        for item in group:
            if isinstance(item, Line):
                text.append(item)
                continue
            self.add_text(text)
            text = []
            if isinstance(item, Figure):
                self.add_figure(item)
            else:
                self.add_table(item)
        self.add_text(text)

    def add(self, kind: BlockKind, text: str, level: int = 0, marker: str = "") -> None:
        if text.strip():
            self.blocks.append(Block(kind, text.strip(), self.page_number, level, marker))

    def render(self, runs: Iterable[Run]) -> str:
        return render_runs(runs, self.context.references)

    # --- text -----------------------------------------------------------------

    def add_text(self, lines: list[Line]) -> None:
        """Turn consecutive lines of one column into paragraphs and lists."""
        if not lines:
            return
        column = Column(
            left=statistics.median_low([ln.rect.x0 for ln in lines if not ln.marker] or [0]),
            right=max(line.rect.x1 for line in lines),
            page_width=self.page_width,
        )
        draft = new_draft(lines[0])
        for line in lines[1:]:
            match self.join_mode(draft, line, column):
                case Join.NEW:
                    self.add_draft(draft)
                    draft = new_draft(line)
                    continue
                case Join.BREAK:
                    draft.breaks.append(draft.runs)
                    draft.runs = list(line.runs)
                case Join.SAME:
                    draft.runs = join_runs(draft.runs, line.runs, self.context.vocabulary)
            draft.lines.append(line)
        self.add_draft(draft)

    def join_mode(self, draft: Draft, line: Line, column: Column) -> Join:
        last = draft.lines[-1]
        if line.marker:
            return Join.NEW
        min_height = min(last.rect.height, line.rect.height)
        same_row = vertical_overlap(last.rect, line.rect) > 0.6 * min_height
        if same_row and line.rect.x0 >= last.rect.x1 - 2:
            return Join.SAME
        pitch = (line.rect.y0 + line.rect.y1 - last.rect.y0 - last.rect.y1) / 2
        is_outdented = line.rect.x0 < draft.lines[0].rect.x0 + 0.3 * line.size
        if (
            abs(line.size - last.size) > max(0.8, 0.08 * last.size)
            or not 0 <= pitch <= LINE_PITCH * line.size
            or (draft.marker and is_outdented)
        ):
            return Join.NEW
        return self.context.profile.join_line(draft, line, column)

    def add_draft(self, draft: Draft) -> None:
        level = self.heading_level(draft)
        if level:
            self.add_heading(draft, level)
            return
        parts = [self.render(runs) for runs in [*draft.breaks, draft.runs]]
        text = "<br>".join(part for part in parts if part)
        if draft.marker:
            self.add("item", text, self.list_level(draft.lines[0].rect.x0), draft.marker)
        else:
            self.indents = []
            self.add("para", re.sub(r"^([-+>]|#+|\d+[.)]) ", r"\\\1 ", text))

    def add_heading(self, draft: Draft, level: int) -> None:
        # Headings are bold anyway: bold italic text becomes plain.
        runs = [
            Run(run.text, False, run.italic and not run.bold, run.sup, run.link)
            for part in [*draft.breaks, draft.runs]
            for run in [*part, Run(" ")]
        ]
        prefix = f"{draft.marker} " if draft.marker and draft.marker != "-" else ""
        self.indents = []
        self.add("heading", prefix + self.render(runs), level)

    def list_level(self, x: float) -> int:
        while self.indents and x < self.indents[-1] - INDENT_TOLERANCE:
            self.indents.pop()
        if not self.indents or x > self.indents[-1] + INDENT_TOLERANCE:
            self.indents.append(x)
        return len(self.indents) - 1

    def heading_level(self, draft: Draft) -> int:
        """Return the level of a heading, or 0 for other text."""
        plain = collapse(" ".join(line.text for line in draft.lines)).strip()
        if (
            self.context.profile.has_slide_titles
            or draft.marker == "-"
            or len(plain) > MAX_HEADING_LENGTH
        ):
            return 0
        if level := self.outline_level(draft.marker, plain):
            return level
        if draft.marker or not re.search(r"[^\W\d_]{2}", plain):
            return 0
        first, sizes = draft.lines[0], self.context.heading_sizes
        if round(first.size) in sizes and len(draft.lines) <= 4:
            return sizes[round(first.size)]
        is_bold_line = first.bold and len(draft.lines) <= 2 and not plain.endswith((".", ":", ","))
        if is_bold_line and re.match(r"(\d+(\.\d+)*\.?|[A-Z]\.\d+)\s", plain):
            return min(6, max(sizes.values(), default=1) + 1)
        return 0

    def outline_level(self, marker: str | None, plain: str) -> int:
        """Look the text up in the bookmarks, which can be off by one page."""
        texts = [f"{marker} {plain}", plain] if marker else [plain]
        for number in (self.page_number, self.page_number - 1, self.page_number + 1):
            for text in texts:
                if level := self.context.outline.get(OutlineKey(number, normalize(text))):
                    return level
        return 0

    # --- figures and tables ---------------------------------------------------

    def add_figure(self, figure: Figure) -> None:
        if not self.context.profile.has_slide_titles:
            self.indents = []
        name = self.context.figure_name(self.page_number, figure.number)
        unit = self.context.profile.unit.capitalize()
        label = f"{unit} {self.page_number}, figure {figure.number}"
        parts = [f"![{label}]({quote(f'{self.assets}/{name}')})"]
        if words := [escape(collapse(text)) for text in figure_texts(figure.lines)]:
            parts.append(f"*Text in figure:* {' · '.join(words)}")
        texts: dict[Link, str] = {}  # first text of every link
        for line in figure.lines:
            for run in line.runs:
                if run.link:
                    texts.setdefault(run.link, run.text)
        parts += [self.render([Run(text, link=link)]) for link, text in texts.items()]
        parts += [
            bare_link(link, self.context.references) for link in figure.links if link not in texts
        ]
        self.add("figure", "\n\n".join(part for part in parts if part))

    def add_table(self, table: Table) -> None:
        self.indents = []
        header, *body = ["| " + " | ".join(row) + " |" for row in table.rows]
        separator = "|" + " --- |" * len(table.rows[0])
        self.add("table", "\n".join([header, separator, *body]))


def new_draft(line: Line) -> Draft:
    return Draft([line], list(line.runs), line.marker)


def figure_texts(lines: list[Line]) -> list[str]:
    """Join label lines that sit directly below each other."""
    result: list[tuple[Line, str]] = []  # last line and text of each label
    for line in sorted(lines, key=lambda line: (round(line.rect.y0 / 3), line.rect.x0)):
        text = line.text.strip()
        for index, (above, joined) in enumerate(result):
            if continues_label(above, line):
                result[index] = (line, f"{joined} {text}")
                break
        else:
            result.append((line, text))
    return [text for _, text in result if re.search(r"\w", text)]


def continues_label(above: Line, line: Line) -> bool:
    if not line.horizontal or not above.horizontal or line.marker:
        return False
    gap = line.rect.y0 - above.rect.y1
    is_centered = abs(line.rect.x0 + line.rect.x1 - above.rect.x0 - above.rect.x1) < 8
    is_aligned = min(abs(line.rect.x0 - above.rect.x0), abs(line.rect.x0 - above.text_x)) < 3
    return bool(
        (is_centered or is_aligned)
        and abs(line.size - above.size) < 0.5
        and -0.5 * line.size < gap < 0.25 * line.size
    )


# --- tidy up across blocks ----------------------------------------------------


def join_page_breaks(blocks: list[Block]) -> list[Block]:
    """Continue paragraphs that were cut by a page break."""
    result: list[Block] = []
    for block in blocks:
        index = next(
            (i for i in reversed(range(len(result))) if result[i].kind not in ("figure", "table")),
            None,
        )
        if index is not None and continues_paragraph(result, result[index], block):
            last = result[index]
            is_hyphenated = re.search(r"[a-zäöü]-$", last.text)
            start = last.text[:-1] if is_hyphenated else f"{last.text} "
            result[index] = replace(last, text=start + block.text)
        else:
            result.append(block)
    return result


def continues_paragraph(before: list[Block], last: Block, block: Block) -> bool:
    if block.kind != "para" or last.kind not in ("para", "item"):
        return False
    if not re.match(r"[a-zäöü]", block.text) or not re.search(r"[\w,;-]$", last.text):
        return False
    is_first_on_page = not any(b.page == block.page and b.kind != "figure" for b in before)
    return block.page == last.page or (block.page == last.page + 1 and is_first_on_page)


def keep_lists_together(blocks: list[Block]) -> list[Block]:
    """Move a figure out of a nested list, to the end of the sub-list."""
    result: list[Block] = []
    waiting: list[Block] = []
    for index, block in enumerate(blocks):
        if block.kind == "figure":
            following = next((b for b in blocks[index:] if b.kind != "figure"), None)
            if following and is_nested_item(following):
                waiting.append(block)
                continue
        elif waiting and not is_nested_item(block):
            result += waiting
            waiting = []
        result.append(block)
    return result + waiting


def is_nested_item(block: Block) -> bool:
    return block.kind == "item" and block.level > 0
