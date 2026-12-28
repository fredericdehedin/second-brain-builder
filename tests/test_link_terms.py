"""Tests for the link-terms command.

Run: uv run pytest
All notes are created here; no course material is needed.
"""

import pytest

from second_brain import link_terms
from second_brain.link_terms import Entry

TACTIC = Entry(["tactic", "tactics"], "Target#Tactics")
ATAM = Entry(["ATAM", "Architecture Tradeoff Analysis Method"], "Target#ATAM")
TRADEOFF = Entry(["tradeoff"], "Target#Tradeoff")


def link(text, *entries, note="Deck"):
    return link_terms.add_links(text, note, list(entries or [TACTIC]))[0]


# --- Matching -------------------------------------------------------------


def test_links_only_first_occurrence_and_keeps_wording():
    assert link("Tactics and tactics.\ntactic\n") == (
        "[[Target#Tactics|Tactics]] and tactics.\ntactic\n"
    )


@pytest.mark.parametrize("text", ["tactical", "syntactic", "non-tactic", "tactic-based"])
def test_matches_whole_words_only(text):
    assert link(text) == text


def test_acronyms_are_case_sensitive():
    entry = Entry(["SMART", "ADs"], "Target")
    assert link("smart ads", entry) == "smart ads"
    assert link("ADs", entry) == "[[Target|ADs]]"


def test_longest_phrase_wins_and_shields_shorter_ones():
    text = "ATAM (Architecture Tradeoff Analysis Method) finds a tradeoff"
    assert link(text, TRADEOFF, ATAM) == (
        "[[Target#ATAM|ATAM]] (Architecture Tradeoff Analysis Method) "
        "finds a [[Target#Tradeoff|tradeoff]]"
    )


def test_no_links_within_the_target_note():
    assert link("tactic", note="Target") == "tactic"


# --- Skipped parts --------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "## Tactics",
        "*Text in figure:* tactic",
        "`tactic`",
        "[a tactic](https://example.com)",
        "[a [nested] tactic](https://example.com/a_(b))",
        "![tactic](assets/tactic.png)",
        "[[Other|tactic]]",
        "![[tactic]]",
        "<https://example.com/tactic>",
        "https://example.com/tactic",
        '<a title="tactic">',
        "```\ntactic\n```",
        "````\n```\ntactic\n````",
        "---\ntags: tactic\n---",
    ],
)
def test_skips_protected_text(text):
    assert link(text + "\n") == text + "\n"


def test_links_text_next_to_protected_parts():
    assert link("`tactic` tactic<br>x") == "`tactic` [[Target#Tactics|tactic]]<br>x"


def test_escapes_separator_in_tables():
    assert link("| a tactic | b |") == "| a [[Target#Tactics\\|tactic]] | b |"


# --- Running again --------------------------------------------------------


def test_second_run_changes_nothing():
    entries = [TACTIC, ATAM, Entry(["scope"], "Deck#Scope", ["Reading"])]
    text = "# Deck\n\n| tactic |\n| --- |\n\nATAM and tactics\n"
    once, changes, readings = link_terms.process(text, "Deck", entries)
    assert len(changes) == 2 and readings
    assert link_terms.process(once, "Deck", entries) == (once, [], False)


def test_entries_with_the_same_target_are_linked_separately():
    first, second = Entry(["alpha"], "Target"), Entry(["beta"], "Target")
    once = link("alpha", first, second)
    assert link(once + " beta alpha", first, second) == "[[Target|alpha]] [[Target|beta]] alpha"


# --- Related readings -----------------------------------------------------


def test_readings_are_replaced_and_text_below_is_kept():
    old = Entry(["scope"], "Deck#Scope", ["Reading A"])
    new = Entry(["scope"], "Deck#Scope", ["Reading B"])
    text = link_terms.process("Body\n", "Deck", [old])[0] + "\nMy note\n"
    result = link_terms.process(text, "Deck", [new])[0]
    assert "Reading A" not in result
    assert result.count(link_terms.BLOCK_START) == 1
    assert result.index("Body") < result.index("My note") < result.index("[[Reading B]]")
    assert link_terms.process(result, "Deck", [new])[0] == result


def test_readings_are_removed_with_their_last_entry():
    entry = Entry(["scope"], "Deck#Scope", ["Reading"])
    text = link_terms.process("Body\n", "Deck", [entry])[0]
    assert link_terms.process(text, "Deck", [])[0] == "Body\n"


# --- Glossary and command line --------------------------------------------


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    (root / "Readings").mkdir(parents=True)
    (root / "Deck.md").write_text("# Deck\n\nA tactic.\n")
    (root / "Target.md").write_text("# Target\n\n## Step 1: Tactics ^page-3\n\nA tactic is…\n")
    (root / "Readings" / "Book.md").write_text("# Book\n\nA tactic.\n\n^page-7\n")
    return root


def run(vault, glossary, *options):
    path = vault.parent / "glossary.toml"
    path.write_text(glossary)
    return link_terms.main(["--vault", str(vault), "--glossary", str(path), *options])


def contents(vault):
    return {path.name: path.read_bytes() for path in vault.rglob("*.md")}


GLOSSARY = """
sources = ["Deck", "Target"]
[[link]]
phrases = ["tactic"]
target = "Target#Step 1 Tactics"
see_also = ["Book#^page-7"]
"""


def test_preview_changes_nothing(vault, capsys):
    before = contents(vault)
    assert run(vault, GLOSSARY) == 0
    assert contents(vault) == before
    assert "line 3: tactic" in capsys.readouterr().out


def test_write_changes_only_the_sources(vault):
    before = contents(vault)
    assert run(vault, GLOSSARY, "--write") == 0
    after = contents(vault)
    assert b"[[Target#Step 1 Tactics|tactic]]" in after["Deck.md"]
    assert b"[[Book#^page-7]]" in after["Target.md"]
    assert after["Book.md"] == before["Book.md"]
    run(vault, GLOSSARY, "--write")
    assert contents(vault) == after


def test_only_limits_the_decks(vault):
    before = contents(vault)
    assert run(vault, GLOSSARY, "--write", "--only", "deck") == 0
    assert contents(vault)["Target.md"] == before["Target.md"]
    assert run(vault, GLOSSARY, "--only", "unknown") == 1


def test_windows_line_endings_are_kept(vault):
    (vault / "Deck.md").write_bytes(b"# Deck\r\n\r\nA tactic.\r\n")
    run(vault, GLOSSARY, "--write")
    assert contents(vault)["Deck.md"] == (b"# Deck\r\n\r\nA [[Target#Step 1 Tactics|tactic]].\r\n")


def test_all_glossary_errors_are_reported_and_nothing_is_written(vault, capsys):
    glossary = """
    sources = ["Deck", "Missing deck"]
    [[link]]
    phrases = ["tactic"]
    target = "Target#Missing heading"
    [[link]]
    phrases = ["Tactic"]
    target = "Target#^page-99"
    see_also = ["Missing book"]
    """
    before = contents(vault)
    assert run(vault, glossary, "--write") == 1
    errors = capsys.readouterr().err
    for text in ["Missing deck", "Missing heading", "defined twice", "page-99", "Missing book"]:
        assert text in errors
    assert contents(vault) == before


def test_duplicate_note_names_are_an_error(vault, capsys):
    (vault / "Readings" / "Target.md").write_text("# Copy\n")
    assert run(vault, GLOSSARY) == 1
    assert "several notes" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("glossary", "message"),
    [
        ('sources = ["Deck"]\n[link]\nphrases = ["tactic"]\ntarget = "Target"', "[[link]]"),
        ('sources = ["Deck"]\n[[links]]\nphrases = ["tactic"]', "unknown setting: links"),
        ('sources = ["Deck"]', "link: add at least one"),
        ('sources = ["Deck"]\nlink = []', "link: add at least one"),
        ('sources = ["Deck"]\nlink = ["tactic"]', "link 1: must be"),
        ('sources = ["Deck"]\n[[link]]\nphrases = "tactic"', "link 1: phrases"),
        ('sources = "Deck"', "sources: must be a list"),
        ('sources = ["Deck"', "not valid TOML"),
    ],
)
def test_malformed_glossary_is_explained(vault, capsys, glossary, message):
    assert run(vault, glossary, "--write") == 1
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    "glossary",
    [GLOSSARY.replace("[[link]]", "[[links]]"), 'sources = ["Deck", "Target"]\nlink = []'],
    ids=["misspelled", "empty"],
)
def test_glossary_without_entries_keeps_the_readings(vault, glossary):
    run(vault, GLOSSARY, "--write")
    before = contents(vault)
    assert b"[[Book#^page-7]]" in before["Target.md"]
    assert run(vault, glossary, "--write") == 1
    assert contents(vault) == before


def test_glossary_in_another_encoding_is_explained(vault, capsys):
    path = vault.parent / "glossary.toml"
    path.write_bytes('sources = ["Übung"]'.encode("latin-1"))
    assert link_terms.main(["--vault", str(vault), "--glossary", str(path)]) == 1
    assert "not saved as UTF-8" in capsys.readouterr().err
