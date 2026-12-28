"""Read scanned pages with tesseract."""

from __future__ import annotations

import os
import shutil
import statistics
import subprocess
import tempfile
from pathlib import Path

import pymupdf

from second_brain.config import OCR_DPI, OCR_LANGUAGE
from second_brain.pdf.core.model import Line, Rect, Run

POINTS_PER_INCH = 72
MIN_CONFIDENCE = 30  # percent
WORD_LEVEL = "5"  # tesseract also reports pages, blocks, paragraphs and lines


class OcrError(Exception):
    """The page could not be read."""


def ocr_lines(source: pymupdf.Page) -> list[Line]:
    """Read a page without text layer through the tesseract command."""
    if not shutil.which("tesseract"):
        raise OcrError("tesseract is not installed")
    with tempfile.TemporaryDirectory() as tmp:
        image = Path(tmp) / "page.png"
        source.get_pixmap(dpi=OCR_DPI).save(image)
        try:
            tsv = subprocess.run(
                ["tesseract", str(image), "stdout", "-l", OCR_LANGUAGE, "tsv"],
                capture_output=True,
                text=True,
                check=True,
                env={**os.environ, "OMP_THREAD_LIMIT": "1"},
            ).stdout
        except subprocess.CalledProcessError as error:
            message = " ".join(error.stderr.split())
            raise OcrError(message or str(error)) from error
    return parse_tesseract_tsv(tsv, POINTS_PER_INCH / OCR_DPI)


def parse_tesseract_tsv(tsv: str, scale: float) -> list[Line]:
    groups: dict[tuple[str, ...], list[tuple[Rect, str]]] = {}
    for row in tsv.splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) < 12 or cells[0] != WORD_LEVEL or not cells[11].strip():
            continue
        if float(cells[10]) < MIN_CONFIDENCE:
            continue
        x, y, w, h = (int(cell) * scale for cell in cells[6:10])
        groups.setdefault(tuple(cells[2:5]), []).append((Rect(x, y, x + w, y + h), cells[11]))
    return snap_sizes([line_from_words(words) for words in groups.values()])


def line_from_words(words: list[tuple[Rect, str]]) -> Line:
    rect = Rect(words[0][0])
    for box, _ in words:
        rect |= box
    text = " ".join(word for _, word in words)
    return Line(rect, rect.height * 0.85, [Run(text)], text_x=rect.x0)


def snap_sizes(lines: list[Line]) -> list[Line]:
    """Letter shapes make heights noisy: snap them to the usual size."""
    if lines:
        usual = statistics.median(line.size for line in lines)
        for line in lines:
            if 0.6 * usual < line.size < 1.35 * usual:
                line.size = usual
    return lines
