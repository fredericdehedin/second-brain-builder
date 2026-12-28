"""Link glossary terms in the slide decks to the notes that explain them.

Usage:
    uv run link-terms                     # preview, changes nothing
    uv run link-terms --only A13-Tactics  # only matching decks
    uv run link-terms --write             # change the notes

The terms, their targets and the decks to change are listed in GLOSSARY_FILE.
Only the first occurrence of a term in a deck is linked. Running the script
again adds only what is missing.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, TypeAlias, TypeGuard

from second_brain.config import GLOSSARY_FILE, VAULT_DIR

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

READINGS_HEADING = "Related Readings"
BLOCK_START = "%% link_terms:start %%"
BLOCK_END = "%% link_terms:end %%"

# --------------------------------------------------------------------------
# Patterns
# --------------------------------------------------------------------------

BLOCK = re.compile(r"\n*" + re.escape(BLOCK_START) + r".*?" + re.escape(BLOCK_END) + r"\n*", re.S)
FRONTMATTER = re.compile(r"\A---\n.*?\n---(?:\n|\Z)", re.S)
FENCE = re.compile(r"^\s*(?:>\s*)*(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*$")
BLOCK_ID = re.compile(r"(?:^|\s)\^([\w-]+)\s*$")
WIKILINK = re.compile(r"!?\[\[([^\]]+)\]\]")
FIGURE_TEXT = "*Text in figure"

# Parts of a line that must not be changed.
PROTECTED = re.compile(
    r"""
    (?P<tick>`+).+?(?P=tick)                                 # inline code
    | !?\[\[[^\]]*\]\]                                       # wikilink, embed
    | !?\[(?:\\.|[^\[\]\\]|\[(?:\\.|[^\[\]\\])*\])*\]        # [text] or [a [b] c]
      (?:\((?:\\.|[^()\\]|\([^()]*\))*\)|\[[^\]]*\])         #   (url) or [reference]
    | \$\$.+?\$\$ | %%.*?%%                                  # formula, comment
    | <[^<>\s][^<>]*>                                        # HTML tag, <url>
    | https?://\S+ | www\.\S+                                # bare URL
    """,
    re.X,
)

# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


class GlossaryError(Exception):
    """The glossary has mistakes. The message lists all of them."""


@dataclass
class Entry:
    phrases: list[str]
    target: str
    see_also: list[str] = field(default_factory=list)

    @property
    def note(self) -> str:
        return self.target.partition("#")[0]


@dataclass
class Glossary:
    sources: list[str]
    labelled: dict[str, Entry]  # the label names the entry in error messages

    @property
    def entries(self) -> list[Entry]:
        return list(self.labelled.values())


class Anchors(NamedTuple):
    headings: set[str]
    blocks: set[str]


Notes: TypeAlias = dict[str, list[Path]]  # name -> files with this name


@dataclass
class Change:
    line: int  # 1-based
    phrase: str
    target: str


# --------------------------------------------------------------------------
# Glossary
# --------------------------------------------------------------------------


def find_notes(vault: Path) -> Notes:
    notes: Notes = {}
    for path in sorted(vault.rglob("*.md")):
        if not any(part.startswith(".") for part in path.relative_to(vault).parts[:-1]):
            notes.setdefault(path.stem, []).append(path)
    return notes


def read_note(path: Path) -> str:
    """Read without converting line endings, so that they survive a rewrite."""
    return path.read_bytes().decode("utf-8")


def normalize_heading(text: str) -> str:
    """Compare headings the way Obsidian does, ignoring link syntax characters."""
    text = BLOCK_ID.sub("", text)
    return " ".join(re.sub(r"[#|^:\\\[\]]", " ", text).split()).casefold()


def find_anchors(text: str) -> Anchors:
    """Return the headings and block IDs of a note."""
    anchors = Anchors(set(), set())
    lines = text.splitlines()
    for line, is_code in zip(lines, code_lines(lines), strict=True):
        if is_code:
            continue
        if match := HEADING.match(line):
            anchors.headings.add(normalize_heading(match[1]))
        if match := BLOCK_ID.search(line):
            anchors.blocks.add(match[1])
    return anchors


def load_glossary(path: Path, notes: Notes) -> Glossary:
    """Read the glossary and check it completely before anything is changed."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise GlossaryError(f"Glossary not found: {path}") from None
    except UnicodeDecodeError as error:
        raise GlossaryError(f"{path.name} is not saved as UTF-8: {error}") from None
    except tomllib.TOMLDecodeError as error:
        raise GlossaryError(f"{path.name} is not valid TOML: {error}") from None
    glossary, errors = parse_glossary(data)
    errors += find_duplicate_phrases(glossary) + find_broken_links(glossary, notes)
    if errors:
        raise GlossaryError("\n".join(errors))
    return glossary


def parse_glossary(data: dict[str, Any]) -> tuple[Glossary, list[str]]:
    """Return the usable part of the glossary and the mistakes in its format."""
    errors: list[str] = []
    if unknown := sorted(set(data) - {"sources", "link"}):
        errors.append(f"unknown setting: {', '.join(unknown)}")
    if not data.get("link"):  # going on would remove all Related Readings
        errors.append("link: add at least one [[link]] entry")
    sources = data.get("sources")
    if not is_text_list(sources):
        errors.append("sources: must be a list of note names")
        sources = []
    items = data.get("link", [])
    if not isinstance(items, list):
        errors.append("link: write [[link]] with double brackets above each entry")
        items = []
    labelled: dict[str, Entry] = {}
    for number, item in enumerate(items, 1):
        try:
            label, entry = parse_entry(number, item)
        except GlossaryError as error:
            errors.append(str(error))
        else:
            labelled[label] = entry
    return Glossary(sources, labelled), errors


def parse_entry(number: int, item: object) -> tuple[str, Entry]:
    label = f"link {number}"
    if not isinstance(item, dict):
        raise GlossaryError(f"{label}: must be a [[link]] section")
    phrases, target, see_also = item.get("phrases"), item.get("target"), item.get("see_also", [])
    if not is_text_list(phrases):
        raise GlossaryError(f"{label}: phrases must be a list of texts")
    label += f" ({phrases[0]})"
    if unknown := sorted(set(item) - {"phrases", "target", "see_also"}):
        raise GlossaryError(f"{label}: unknown setting: {', '.join(unknown)}")
    if not isinstance(target, str) or not (see_also == [] or is_text_list(see_also)):
        raise GlossaryError(f"{label}: target must be a text, see_also a list of texts")
    return label, Entry(phrases, target, see_also)


def is_text_list(value: object) -> TypeGuard[list[str]]:
    """True for a list with at least one text and nothing else."""
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and item.strip() for item in value)
    )


def find_duplicate_phrases(glossary: Glossary) -> list[str]:
    errors = []
    seen: set[str] = set()
    for label, entry in glossary.labelled.items():
        for phrase in entry.phrases:
            if phrase.casefold() in seen:
                errors.append(f"{label}: phrase is defined twice: {phrase}")
            seen.add(phrase.casefold())
    return errors


def find_broken_links(glossary: Glossary, notes: Notes) -> list[str]:
    links = [("sources", source) for source in glossary.sources]
    for label, entry in glossary.labelled.items():
        links += [(label, link) for link in [entry.target, *entry.see_also]]
    anchors: dict[str, Anchors] = {}  # every note is read only once
    problems = [(label, find_link_problem(link, notes, anchors)) for label, link in links]
    return [f"{label}: {problem}" for label, problem in problems if problem]


def find_link_problem(link: str, notes: Notes, anchors: dict[str, Anchors]) -> str | None:
    name, _, anchor = link.partition("#")
    found = notes.get(name, [])
    if not found:
        return f"note not found: {name}"
    if len(found) > 1:
        return f"several notes have this name: {name}"
    if "|" in link or "]" in link:
        return f"'|' and ']' are not allowed: {link}"
    if not anchor:
        return None
    if name not in anchors:
        anchors[name] = find_anchors(read_note(found[0]))
    if anchor.startswith("^"):
        return None if anchor[1:] in anchors[name].blocks else f"block ID not found: {link}"
    if normalize_heading(anchor) not in anchors[name].headings:
        return f"heading not found: {link}"
    return None


# --------------------------------------------------------------------------
# Linking
# --------------------------------------------------------------------------


def code_lines(lines: list[str]) -> list[bool]:
    """Mark the lines that belong to fenced code blocks."""
    result: list[bool] = []
    fence = ""  # the characters that opened the current block
    for line in lines:
        match = FENCE.match(line)
        result.append(bool(fence or match))
        if match and not fence:
            fence = match[1]
        elif match and match[1].startswith(fence) and not match[2].strip():
            fence = ""
    return result


def is_acronym(phrase: str) -> bool:
    """True for ATAM and for plurals such as ADRs."""
    return phrase.isupper() or (len(phrase) > 2 and phrase[:-1].isupper() and phrase[-1] == "s")


def build_matcher(entries: list[Entry]) -> tuple[re.Pattern[str] | None, dict[str, int]]:
    """Return one pattern for all phrases and the entry of each phrase."""
    owner = {p.casefold(): i for i, entry in enumerate(entries) for p in entry.phrases}
    phrases = sorted((p for entry in entries for p in entry.phrases), key=len, reverse=True)
    if not phrases:
        return None, owner
    options = "|".join(re.escape(p) if is_acronym(p) else f"(?i:{re.escape(p)})" for p in phrases)
    # A hyphen also counts as part of a word: no link in "non-functional".
    return re.compile(rf"(?<![\w-])(?:{options})(?![\w-])"), owner


def existing_links(text: str, entries: list[Entry], owner: dict[str, int]) -> set[int]:
    """Return the entries that are already linked in the text."""
    by_target: dict[str, list[int]] = {}
    for index, entry in enumerate(entries):
        by_target.setdefault(entry.target, []).append(index)
    done = set()
    for match in WIKILINK.finditer(text):
        target, _, alias = match[1].replace("\\|", "|").partition("|")
        candidates = by_target.get(target, [])
        if len(candidates) == 1:
            done.add(candidates[0])
        else:  # several entries may share this target, then the link text decides
            done |= {owner.get(alias.casefold(), -1)} & set(candidates)
    return done


class Linker:
    """Links the first occurrence of every entry in one note."""

    def __init__(self, text: str, note: str, entries: list[Entry]) -> None:
        self.entries = entries
        self.pattern, self.owner = build_matcher(entries)
        self.done = existing_links(text, entries, self.owner)
        self.done |= {i for i, entry in enumerate(entries) if entry.note == note}
        self.changes: list[Change] = []

    def link_line(self, line: str, number: int) -> str:
        """Link the terms in a line, but leave its protected parts as they are."""
        parts, position = [], 0
        for protected in PROTECTED.finditer(line):
            parts.append(self.link_text(line, position, protected.start(), number))
            parts.append(protected[0])
            position = protected.end()
        parts.append(self.link_text(line, position, len(line), number))
        return "".join(parts)

    def link_text(self, line: str, start: int, end: int, number: int) -> str:
        separator = "\\|" if line.lstrip(" >").startswith("|") else "|"

        def link(match: re.Match[str]) -> str:
            # A longer phrase that is already done still shields the shorter
            # ones inside it, because the pattern has consumed all of it.
            phrase = match[0]
            index = self.owner[phrase.casefold()]
            if index in self.done:
                return phrase
            self.done.add(index)
            target = self.entries[index].target
            self.changes.append(Change(number, phrase, target))
            return f"[[{target}{separator}{phrase}]]"

        text = line[start:end]
        return self.pattern.sub(link, text) if self.pattern else text


def add_links(text: str, note: str, entries: list[Entry]) -> tuple[str, list[Change]]:
    """Link the first occurrence of every entry. Expects text without the block."""
    linker = Linker(text, note, entries)
    frontmatter = FRONTMATTER.match(text.replace("\r\n", "\n"))
    first_line = frontmatter[0].count("\n") if frontmatter else 0
    lines = text.splitlines(keepends=True)
    is_code = code_lines(lines)
    for index, line in enumerate(lines):
        if index >= first_line and not is_code[index] and not is_skipped(line):
            lines[index] = linker.link_line(line, index + 1)
    return "".join(lines), linker.changes


def is_skipped(line: str) -> bool:
    return HEADING.match(line) is not None or line.lstrip(" >-").startswith(FIGURE_TEXT)


def readings_block(note: str, entries: list[Entry]) -> str:
    """Build the list of readings for the terms explained in this note."""
    items = [
        f"- {entry.phrases[0]}: " + " · ".join(f"[[{link}]]" for link in entry.see_also)
        for entry in entries
        if entry.note == note and entry.see_also
    ]
    if not items:
        return ""
    return "\n".join([BLOCK_START, "", f"## {READINGS_HEADING}", "", *items, "", BLOCK_END])


def process(text: str, note: str, entries: list[Entry]) -> tuple[str, list[Change], bool]:
    """Return the new text, the added links and whether the readings changed."""
    newline = "\r\n" if "\r\n" in text else "\n"
    old = BLOCK.search(text)
    body = text
    if old:
        # Text that someone added below the block moves above it.
        after = text[old.end() :]
        body = text[: old.start()] + newline + (newline + after if after else "")
    body, changes = add_links(body, note, entries)
    block = readings_block(note, entries).replace("\n", newline)
    if block:
        body = body.rstrip("\r\n") + newline * 2 + block + newline
    readings_changed = (old[0].strip() if old else "") != block
    return body, changes, readings_changed


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Link glossary terms in the slide decks to the notes that explain them."
    )
    parser.add_argument("--write", action="store_true", help="change the notes (default: preview)")
    parser.add_argument("--only", metavar="TEXT", help="only decks whose name contains TEXT")
    parser.add_argument("--vault", type=Path, default=VAULT_DIR, help="folder with the notes")
    parser.add_argument("--glossary", type=Path, default=GLOSSARY_FILE, help="glossary file")
    args = parser.parse_args(argv)

    notes = find_notes(args.vault)
    try:
        glossary = load_glossary(args.glossary, notes)
    except GlossaryError as error:
        print(f"Nothing was changed. Please fix the glossary:\n{error}", file=sys.stderr)
        return 1

    sources = [s for s in glossary.sources if not args.only or args.only.lower() in s.lower()]
    if not sources:
        print(f"No deck in the glossary matches '{args.only}'.", file=sys.stderr)
        return 1

    links = changed = 0
    for source in sources:
        path = notes[source][0]
        text = read_note(path)
        new_text, changes, readings_changed = process(text, source, glossary.entries)
        if new_text == text:
            continue
        changed += 1
        links += len(changes)
        print(f"\n{source}")
        for change in changes:
            print(f"  line {change.line}: {change.phrase} -> {change.target}")
        if readings_changed:
            print(f"  section '{READINGS_HEADING}' updated")
        if args.write:
            path.write_bytes(new_text.encode("utf-8"))

    status = "changed" if args.write else "to change"
    print(f"\n{links} new links, {changed} of {len(sources)} notes {status}.")
    if changed and not args.write:
        print("This was a preview. Run again with --write to change the notes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
