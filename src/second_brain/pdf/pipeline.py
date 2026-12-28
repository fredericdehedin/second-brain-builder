"""Convert one PDF: every step takes the result of the one before.

read -> remove repeated -> analyse -> layout -> blocks -> Markdown -> files
"""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

import pymupdf

from second_brain.config import ASSETS_DIR_NAME, FIGURE_SCALE
from second_brain.pdf.core.model import Block, PageLayout, Report
from second_brain.pdf.core.profile import detect_profile
from second_brain.pdf.extract.analysis import Context, analyse
from second_brain.pdf.extract.cleanup import remove_repeated
from second_brain.pdf.extract.reader import read_pages
from second_brain.pdf.layout.page_layout import layout_page
from second_brain.pdf.render.blocks import build_blocks
from second_brain.pdf.render.markdown import render_markdown


def convert_pdf(pdf: Path, note: Path) -> Report:
    """Convert one PDF and write the note with its figures."""
    with pymupdf.open(pdf) as document, tempfile.TemporaryDirectory() as tmp:
        if document.needs_pass:
            raise ValueError("PDF is password protected")
        profile = detect_profile(document)
        pages = remove_repeated(read_pages(document), profile)
        context = analyse(pages, document.get_toc(), profile)
        layouts = [
            layout_page(source, page, context)
            for source, page in zip(document.pages(), pages, strict=True)
        ]
        blocks = build_blocks(layouts, context, f"{ASSETS_DIR_NAME}/{note.stem}")
        markdown = render_markdown(blocks, note.stem, profile, context.anchors)
        render_figures(document, layouts, context, Path(tmp))
        write_note(note, markdown, Path(tmp))
    return build_report(layouts, blocks, context)


def render_figures(
    document: pymupdf.Document, layouts: list[PageLayout], context: Context, folder: Path
) -> None:
    """Crop the figures out of the pages and save them as PNG files."""
    matrix = pymupdf.Matrix(FIGURE_SCALE, FIGURE_SCALE)
    for source, layout in zip(document.pages(), layouts, strict=True):
        for figure in layout.figures:
            clip = (figure.rect + (-2, -2, 2, 2)) & source.rect
            name = context.figure_name(layout.page.number, figure.number)
            source.get_pixmap(matrix=matrix, clip=clip).save(folder / name)


def write_note(note: Path, markdown: str, figures: Path) -> None:
    note.parent.mkdir(parents=True, exist_ok=True)
    replace_assets(figures, note.parent / ASSETS_DIR_NAME / note.stem)
    note.write_text(markdown, encoding="utf-8")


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
            shutil.move(file, assets / file.name)
    elif assets.is_dir() and not any(assets.iterdir()):
        assets.rmdir()


def build_report(layouts: list[PageLayout], blocks: list[Block], context: Context) -> Report:
    unit = context.profile.unit
    warnings = [warning for layout in layouts for warning in layout.warnings]
    # A heading alone is no content, unless it is a real slide title.
    filled = {block.page for block in blocks if block.kind != "heading"}
    warnings += [
        f"{unit} {layout.page.number}: no content found"
        for layout in layouts
        if layout.page.number not in filled and not layout.title
    ]
    if scanned := [layout.page.number for layout in layouts if layout.page.ocr]:
        warnings.append(f"{len(scanned)} scanned pages read by OCR: {format_ranges(scanned)}")
    return Report(
        pages=len(layouts),
        figures=sum(len(layout.figures) for layout in layouts),
        tables=sum(len(layout.tables) for layout in layouts),
        links=sum(len(layout.page.links) for layout in layouts),
        warnings=warnings,
    )


def format_ranges(numbers: list[int]) -> str:
    """Format 1,2,3,7 as '1-3, 7'."""
    ranges: list[tuple[int, int]] = []
    for number in numbers:
        if ranges and number == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], number)
        else:
            ranges.append((number, number))
    return ", ".join(f"{a}-{b}" if a != b else str(a) for a, b in ranges)
