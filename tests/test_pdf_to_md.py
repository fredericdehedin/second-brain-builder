"""Tests for the pdf-to-md command.

Run: uv run pytest
All PDFs are created here; no course material is needed.
"""

import os
import re
import shutil
from urllib.parse import unquote

import pymupdf
import pytest

from second_brain.pdf import cli
from second_brain.pdf.cli import convert_safely
from second_brain.pdf.core.inline import join_runs, render_runs
from second_brain.pdf.core.model import ExternalLink, Line, Page, Run
from second_brain.pdf.extract import ocr
from second_brain.pdf.extract.reader import needs_ocr
from second_brain.pdf.layout import page_layout
from second_brain.pdf.layout.tables import TableDetectionError, merge_wrapped_rows
from second_brain.pdf.pipeline import convert_pdf

SLIDE = (960, 540)
PAPER = (595, 842)
BULLET = "\u2022"


class Pdf:
    """Small helper to draw test pages."""

    def __init__(self, size):
        self.document = pymupdf.open()
        self.size = size
        self.page = None

    def add_page(self, title=None):
        self.page = self.document.new_page(width=self.size[0], height=self.size[1])
        if title:
            self.text(16, 80, title, 24, "hebo")
        return self

    def text(self, x, y, text, size=18, font="helv"):
        self.page.insert_text((x, y), text, fontsize=size, fontname=font)
        return self

    def bullet(self, x, y, text, size=18):
        return self.text(x, y, BULLET, size).text(x + 20, y, text, size)

    def picture(self, rect, color=(200, 30, 30)):
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40))
        pixmap.set_rect(pixmap.irect, color)
        self.page.insert_image(pymupdf.Rect(rect), pixmap=pixmap, keep_proportion=False)
        return self

    def link(self, rect, uri=None, page=None):
        link = {"from": pymupdf.Rect(rect)}
        if uri:
            link |= {"kind": pymupdf.LINK_URI, "uri": uri}
        else:
            link |= {"kind": pymupdf.LINK_GOTO, "page": page, "to": pymupdf.Point(0, 0)}
        self.page.insert_link(link)
        return self

    def save(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.document.save(path)
        return path


@pytest.fixture
def convert(tmp_path):
    """Convert a Pdf and return (markdown, folder of the note)."""

    def run(pdf, name="Test Deck"):
        source = pdf.save(tmp_path / "src" / f"{name}.pdf")
        note = tmp_path / "dst" / f"{name}.md"
        run.report = convert_pdf(source, note)
        return note.read_text(encoding="utf-8"), note.parent

    return run


def deck(pages=3):
    """A deck whose last page is ready for content."""
    pdf = Pdf(SLIDE)
    for number in range(1, pages):
        pdf.add_page(f"Intro {number}").bullet(30, 130, f"Filler text number {number}")
    return pdf.add_page("Main Topic")


def image_paths(markdown, folder):
    return [folder / unquote(p) for p in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", markdown)]


# --- text -------------------------------------------------------------------


def test_every_slide_gets_a_titled_section(convert):
    markdown, _ = convert(deck())
    assert re.findall(r"^#+ .*$", markdown, re.M) == [
        "# Test Deck",
        "## Intro 1",
        "## Intro 2",
        "## Main Topic",
    ]


def test_nested_bullets_and_wrapped_lines(convert):
    pdf = deck()
    pdf.bullet(30, 130, "A first point that is long enough to continue on the")
    pdf.text(50, 152, "following line")
    pdf.bullet(70, 182, "Nested point")
    pdf.bullet(30, 212, "Second point")
    markdown, _ = convert(pdf)
    assert (
        "- A first point that is long enough to continue on the following line\n"
        "    - Nested point\n"
        "- Second point"
    ) in markdown


def test_picture_beside_nested_list_does_not_break_it(convert):
    pdf = deck()
    pdf.bullet(30, 130, "Parent").bullet(70, 170, "Child one").bullet(70, 200, "Child two")
    pdf.picture((700, 140, 800, 190))
    markdown, _ = convert(pdf)
    assert "- Parent\n    - Child one\n    - Child two\n\n![" in markdown


def test_ordered_list(convert):
    pdf = (
        deck()
        .text(30, 130, "1.")
        .text(60, 130, "Do this")
        .text(30, 160, "2.")
        .text(60, 160, "Then that")
    )
    markdown, _ = convert(pdf)
    assert "1. Do this\n2. Then that" in markdown


def test_bold_and_italic(convert):
    pdf = (
        deck()
        .text(30, 130, "Strong words", font="hebo")
        .text(30, 200, "Slanted words", font="heit")
    )
    markdown, _ = convert(pdf)
    assert "**Strong words**" in markdown
    assert "*Slanted words*" in markdown


def test_special_characters_are_escaped(convert):
    markdown, _ = convert(deck().text(30, 130, "a <tag> and *stars* cost $5"))
    assert r"a \<tag> and \*stars\* cost \$5" in markdown


def test_hash_at_line_start_is_not_a_heading(convert):
    markdown, _ = convert(deck().text(30, 130, "# not a heading"))
    assert "\n\\# not a heading" in markdown


def paragraph(pdf, x, y, lines, size=10):
    for index, line in enumerate(lines):
        pdf.text(x, y + index * 12, line, size)


def test_document_headings_and_hyphenation(convert):
    pdf = Pdf(PAPER).add_page()
    pdf.text(70, 80, "Big Heading", 18, "hebo")
    paragraph(
        pdf,
        70,
        120,
        [
            "This paragraph explains the important architec-",
            "ture of a system and it runs over several lines",
            "so that the body size is clear to everybody.",
        ],
    )
    markdown, _ = convert(pdf, "Doc")
    assert "## Big Heading" in markdown
    assert "important architecture of a system" in markdown


def test_hyphen_is_kept_for_words_known_with_hyphen():
    left, right = [Run("a trade-")], [Run("off here")]
    joined = join_runs(left, right, {"trade-off"})
    assert "".join(r.text for r in joined) == "a trade-off here"


def test_two_columns_below_a_full_width_title(convert):
    pdf = Pdf(PAPER).add_page()
    pdf.text(70, 70, "A very wide title that spans over both of the columns", 16, "hebo")
    paragraph(pdf, 50, 120, [f"left column text with some words {i}" for i in range(8)])
    paragraph(pdf, 320, 120, [f"right column text with some words {i}" for i in range(8)])
    markdown, _ = convert(pdf, "Paper")
    assert markdown.index("spans over both") < markdown.index("words 0")
    assert markdown.rindex("left column") < markdown.index("right column")


def test_paragraph_continues_on_next_page(convert):
    pdf = Pdf(PAPER)
    pdf.add_page().text(70, 120, "This sentence starts on the first page and then it", 10)
    pdf.add_page().text(70, 120, "continues on the second page.", 10)
    markdown, _ = convert(pdf, "Doc")
    assert "and then it continues on the second page." in markdown


# --- repeated elements ------------------------------------------------------


def test_footer_page_number_and_logo_are_removed(convert):
    pdf = Pdf(SLIDE)
    for number in range(1, 6):
        pdf.add_page(f"Topic {number}").bullet(30, 130, f"Content {number}")
        pdf.text(400, 530, "My Course Footer", 8).text(20, 530, str(number), 8)
        pdf.picture((800, 10, 930, 40))
    markdown, folder = convert(pdf)
    assert "Footer" not in markdown
    assert "![" not in markdown and not (folder / "assets").exists()
    assert all(f"- Content {n}" in markdown for n in range(1, 6))


def test_running_title_next_to_page_number_is_removed(convert):
    pdf = Pdf(PAPER)
    for number in (1, 2):
        pdf.add_page().text(70, 40, f"Chapter title {'AB'[number - 1]}", 9).text(
            500, 40, str(number), 9
        )
        pdf.text(70, 120, f"Body of page {number}.", 10)
    markdown, _ = convert(pdf, "Book")
    assert "Chapter title" not in markdown
    assert "Body of page 1." in markdown and "Body of page 2." in markdown


# --- links ------------------------------------------------------------------


def test_external_link_covers_the_right_words(convert):
    pdf = deck().text(30, 130, "See").text(66, 130, "the handbook").text(182, 130, "today")
    pdf.link((64, 112, 174, 136), uri="https://example.org/a_(b)")
    markdown, _ = convert(pdf)
    assert "See [the handbook](https://example.org/a_%28b%29) today" in markdown


def test_wrapped_rows_of_a_light_table_are_joined():
    def line(y, text):
        return Line(pymupdf.Rect(0, y, 50, y + 12), 10, [Run(text)])

    rows = [
        [[line(0, "Response")], [line(0, "first half")]],
        [[line(13, "measure")], [line(13, "second half")]],
        [[line(32, "Next")], [line(32, "row")]],
    ]
    merged = merge_wrapped_rows(rows, rules=[])
    assert [[[line.text for line in cell] for cell in row] for row in merged] == [
        [["Response", "measure"], ["first half", "second half"]],
        [["Next"], ["row"]],
    ]


def test_link_wrapped_at_a_hyphen_stays_one_link():
    url = "https://example.org/a-b"
    link = ExternalLink(url)
    runs = join_runs(
        [Run("https://example.org/a", link=link), Run("-")],
        [Run("b", link=link)],
        set(),
    )
    assert render_runs(runs, {}) == f"<{url}>"


def test_bold_text_around_a_link(convert):
    pdf = deck().text(30, 130, "See", font="hebo").text(68, 130, "handbook", font="hebo")
    pdf.link((66, 112, 152, 136), uri="https://example.org/")
    markdown, _ = convert(pdf)
    assert "**See [handbook](https://example.org/)**" in markdown


def test_internal_link_points_to_slide_heading(convert):
    pdf = deck().text(30, 130, "Back to start").link((28, 112, 150, 136), page=0)
    markdown, _ = convert(pdf)
    target = re.search(r"\[Back to start\]\(#([^)]+)\)", markdown).group(1)
    assert f"## {unquote(target)}\n" in markdown


def test_internal_link_to_a_repeated_title_uses_an_anchor(convert):
    pdf = Pdf(SLIDE)
    for number in (1, 2, 3):
        pdf.add_page("Same Title").bullet(30, 130, f"Content {number}")
    pdf.text(30, 200, "Go back").link((28, 182, 100, 206), page=1)
    markdown, _ = convert(pdf)
    assert "[Go back](#^slide-2)" in markdown
    assert "- Content 2 ^slide-2" in markdown


def test_internal_link_in_document_has_an_anchor(convert):
    pdf = Pdf(PAPER)
    pdf.add_page().text(70, 120, "See the appendix", 10)
    pdf.add_page().text(70, 120, "Appendix text.", 10)
    pdf.page = pdf.document[0]
    pdf.link((68, 108, 160, 124), page=1)
    markdown, _ = convert(pdf, "Doc")
    assert "[See the appendix](#^page-2)" in markdown
    assert "Appendix text. ^page-2" in markdown


def test_link_on_picture_is_listed_below_it(convert):
    pdf = (
        deck()
        .picture((300, 200, 500, 400))
        .link((300, 200, 500, 400), uri="https://example.org/pic")
    )
    markdown, _ = convert(pdf)
    assert re.search(r"!\[.*\]\(.*\)\n\nLink: <https://example.org/pic>", markdown)


def test_plain_url_becomes_a_link(convert):
    markdown, _ = convert(deck().text(30, 130, "Visit https://example.org/page."))
    assert "Visit <https://example.org/page>." in markdown


# --- figures and tables -----------------------------------------------------


def test_picture_is_cropped_and_referenced(convert):
    markdown, folder = convert(deck().picture((300, 200, 500, 300)))
    (path,) = image_paths(markdown, folder)
    assert path.is_file()
    pixmap = pymupdf.Pixmap(str(path))
    assert abs(pixmap.width - 408) <= 4 and abs(pixmap.height - 208) <= 4


def test_diagram_is_one_figure_with_searchable_labels(convert):
    pdf = deck()
    for x, label in ((100, "Client"), (300, "Server"), (500, "Store")):
        pdf.page.draw_rect((x, 200, x + 120, 260), color=(0, 0, 1), fill=(0.8, 0.9, 1))
        pdf.text(x + 30, 235, label, 14)
    pdf.page.draw_line((220, 230), (300, 230))
    pdf.page.draw_line((420, 230), (500, 230))
    markdown, folder = convert(pdf)
    assert len(image_paths(markdown, folder)) == 1
    assert "*Text in figure:* Client · Server · Store" in markdown


def test_background_is_not_a_figure(convert):
    pdf = deck()
    pdf.page.draw_rect((0, 0, *SLIDE), color=None, fill=(0.9, 0.9, 0.9), overlay=False)
    markdown, _ = convert(pdf.bullet(30, 130, "Only text"))
    assert "![" not in markdown
    assert "- Only text" in markdown


def test_ruled_table(convert):
    pdf = Pdf(PAPER).add_page()
    cells = [["Name", "Role"], ["Ann", "Architect"], ["Bob", "Tester"]]
    for r, row in enumerate(cells):
        for c, value in enumerate(row):
            x, y = 70 + c * 150, 100 + r * 30
            pdf.page.draw_rect((x, y, x + 150, y + 30), color=(0, 0, 0))
            pdf.text(x + 8, y + 19, value, 11)
    markdown, _ = convert(pdf, "Doc")
    assert "| Name | Role |\n| --- | --- |\n| Ann | Architect |\n| Bob | Tester |" in markdown
    assert "![" not in markdown


def test_rules_without_height_separate_table_rows(convert):
    pdf = Pdf(PAPER).add_page()
    for row, (name, role) in enumerate([("Name", "Role"), ("Ann", "Boss"), ("Bob", "Tester")]):
        y = 100 + row * 16
        pdf.text(78, y + 12, name, 11).text(228, y + 12, role, 11)
        pdf.page.draw_line((70, y), (370, y))
    pdf.page.draw_line((70, 148), (370, 148))
    for x in (70, 220, 370):
        pdf.page.draw_line((x, 100), (x, 148))
    markdown, _ = convert(pdf, "Doc")
    assert "| Name | Role |\n| --- | --- |\n| Ann | Boss |\n| Bob | Tester |" in markdown


def test_failed_table_search_is_reported(convert, monkeypatch):
    def fail(*_):
        raise TableDetectionError("broken page")

    monkeypatch.setattr(page_layout, "find_tables", fail)
    markdown, _ = convert(deck().bullet(30, 130, "Still here"))
    assert "- Still here" in markdown
    assert "slide 3: no table search (broken page)" in convert.report.warnings


# --- OCR --------------------------------------------------------------------


@pytest.mark.skipif(not shutil.which("tesseract"), reason="tesseract is not installed")
def test_scanned_page_is_read_by_ocr(convert):
    original = Pdf(PAPER).add_page()
    paragraph(original, 70, 120, ["The quality of the software architecture is reviewed"] * 12, 12)
    pixmap = original.page.get_pixmap(dpi=200)
    scan = Pdf(PAPER).add_page()
    scan.page.insert_image(scan.page.rect, pixmap=pixmap)
    markdown, _ = convert(scan, "Scan")
    assert "quality of the software architecture" in markdown
    assert "![" not in markdown


@pytest.mark.skipif(not shutil.which("tesseract"), reason="tesseract is not installed")
def test_ocr_error_names_the_cause(monkeypatch):
    monkeypatch.setattr(ocr, "OCR_LANGUAGE", "missing_language")
    with pytest.raises(ocr.OcrError, match="Failed loading language"):
        ocr.ocr_lines(Pdf(PAPER).add_page().page)


def test_broken_encoding_is_detected():
    page = pymupdf.open().new_page()
    info = Page(1, page.rect)

    def with_text(text):
        info.lines = [Line(page.rect, 10, [Run(text)])]
        return needs_ocr(page, info)

    assert with_text("wkh txdolwb ri wkh vbvwhp " * 40)
    assert not with_text("the quality of the system " * 40)


# --- files and command line -------------------------------------------------


@pytest.fixture
def folders(tmp_path):
    return tmp_path / "source", tmp_path / "new" / "nested" / "vault"


def run(folders, *options):
    return cli.main(["--src", str(folders[0]), "--dst", str(folders[1]), "--jobs", "1", *options])


def test_subfolders_are_kept_and_target_is_created(folders, capsys):
    names = ["A  Two Spaces/one.pdf", "A  Two Spaces/Deepen Your Understanding .../two.pdf"]
    for name in names:
        deck().save(folders[0] / name)
    assert run(folders) == 0
    assert "Created target folder" in capsys.readouterr().out
    notes = sorted(str(p.relative_to(folders[1])) for p in folders[1].rglob("*.md"))
    assert notes == sorted(n.replace(".pdf", ".md") for n in names)


def test_parallel_conversion(folders):
    for index in range(3):
        deck().save(folders[0] / f"{index}.pdf")
    assert run(folders, "--jobs", "2") == 0
    assert len(list(folders[1].glob("*.md"))) == 3


def test_missing_source_is_an_error(folders, capsys):
    assert run(folders) == 2
    assert "source folder not found" in capsys.readouterr().err
    assert not folders[1].exists()


def test_existing_notes_are_only_replaced_with_force(folders):
    deck().save(folders[0] / "one.pdf")
    note = folders[1] / "one.md"
    note.parent.mkdir(parents=True)
    note.write_text("my edits")
    assert run(folders) == 0
    assert note.read_text() == "my edits"
    assert run(folders, "--force") == 0
    assert "Main Topic" in note.read_text()


def test_force_keeps_files_added_by_the_user(folders):
    deck().picture((300, 200, 500, 300)).save(folders[0] / "one.pdf")
    run(folders)
    own = folders[1] / "assets" / "one" / "my drawing.png"
    own.write_bytes(b"mine")
    run(folders, "--force")
    assert own.read_bytes() == b"mine"
    assert (own.parent / "slide-03-1.png").is_file()


def test_only_filter(folders):
    deck().save(folders[0] / "one.pdf")
    deck().save(folders[0] / "two.pdf")
    run(folders, "--only", "TWO")
    assert [p.name for p in folders[1].glob("*.md")] == ["two.md"]


def test_broken_pdf_does_not_stop_the_others(folders, capsys):
    deck().save(folders[0] / "good.pdf")
    (folders[0] / "bad.pdf").write_bytes(b"not a pdf")
    assert run(folders) == 1
    assert (folders[1] / "good.md").is_file()
    assert not (folders[1] / "bad.md").exists()
    assert "bad.pdf" in capsys.readouterr().err


def crash_on_bad_pdf(job):
    """Runs in a worker process and ends it like a crash inside MuPDF."""
    if job.pdf.stem == "bad":
        os._exit(1)
    return convert_safely(job)


@pytest.mark.parametrize("workers", ["1", "2"])
def test_crash_affects_only_the_pdf_that_caused_it(folders, capsys, monkeypatch, workers):
    monkeypatch.setattr(cli, "convert_safely", crash_on_bad_pdf)
    for name in ("bad", "good 1", "good 2", "good 3"):
        deck().save(folders[0] / f"{name}.pdf")
    assert run(folders, "--jobs", workers) == 1
    output = capsys.readouterr()
    assert output.err == "FAIL  bad.pdf: the conversion process crashed\n"
    assert "3 converted, 0 skipped, 1 failed" in output.out
    assert len(list(folders[1].glob("*.md"))) == 3
