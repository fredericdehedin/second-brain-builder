#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Link glossary terms in the slide decks to the notes that explain them.

Usage:
    uv run scripts/link_terms.py                     # preview, changes nothing
    uv run scripts/link_terms.py --only A13-Tactics  # only matching decks
    uv run scripts/link_terms.py --write             # change the notes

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

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONTENT_DIR = PROJECT_ROOT / "private"  # separate repository, ignored by Git here
VAULT_DIR = CONTENT_DIR / "Software Architecture"
GLOSSARY_FILE = CONTENT_DIR / "link_terms.toml"

READINGS_HEADING = "Related Readings"
BLOCK_START = "%% link_terms:start %%"
BLOCK_END = "%% link_terms:end %%"

# --------------------------------------------------------------------------
# Patterns
# --------------------------------------------------------------------------

BLOCK = re.compile(
    r"\n*" + re.escape(BLOCK_START) + r".*?" + re.escape(BLOCK_END) + r"\n*", re.S
)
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
    entries: list[Entry]


@dataclass
class Change:
    line: int  # 1-based
    phrase: str
    target: str


# --------------------------------------------------------------------------
# Glossary
# --------------------------------------------------------------------------


def find_notes(vault: Path) -> dict[str, list[Path]]:
    notes: dict[str, list[Path]] = {}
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


def find_anchors(text: str) -> tuple[set[str], set[str]]:
    """Return the headings and block IDs of a note."""
    headings, blocks = set(), set()
    lines = text.splitlines()
    for line, is_code in zip(lines, code_lines(lines)):
        if is_code:
            continue
        if match := HEADING.match(line):
            headings.add(normalize_heading(match[1]))
        if match := BLOCK_ID.search(line):
            blocks.add(match[1])
    return headings, blocks


def load_glossary(path: Path, notes: dict[str, list[Path]]) -> Glossary:
    """Read the glossary and check it completely before anything is changed."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise GlossaryError(f"Glossary not found: {path}") from None
    except tomllib.TOMLDecodeError as error:
        raise GlossaryError(f"{path.name} is not valid TOML: {error}") from None

    errors: list[str] = []
    anchors: dict[str, tuple[set[str], set[str]]] = {}

    def check(link: str, label: str) -> None:
        name, _, anchor = link.partition("#")
        found = notes.get(name, [])
        if len(found) != 1:
            problem = "note not found" if not found else "several notes have this name"
            errors.append(f"{label}: {problem}: {name}")
            return
        if "|" in link or "]" in link:
            errors.append(f"{label}: '|' and ']' are not allowed: {link}")
            return
        if not anchor:
            return
        if name not in anchors:
            anchors[name] = find_anchors(read_note(found[0]))
        headings, blocks = anchors[name]
        if anchor.startswith("^"):
            if anchor[1:] not in blocks:
                errors.append(f"{label}: block ID not found: {link}")
        elif normalize_heading(anchor) not in headings:
            errors.append(f"{label}: heading not found: {link}")

    def is_text_list(value: object) -> bool:
        return isinstance(value, list) and all(
            isinstance(item, str) and item.strip() for item in value
        )

    sources = data.get("sources", [])
    if not is_text_list(sources) or not sources:
        errors.append("sources: must be a list of note names")
        sources = []
    for source in sources:
        check(source, "sources")

    entries: list[Entry] = []
    seen: set[str] = set()
    for number, item in enumerate(data.get("link", []), 1):
        phrases = item.get("phrases")
        target = item.get("target")
        see_also = item.get("see_also", [])
        if not is_text_list(phrases) or not phrases:
            errors.append(f"link {number}: phrases must be a list of texts")
            continue
        label = f"link {number} ({phrases[0]})"
        if unknown := sorted(set(item) - {"phrases", "target", "see_also"}):
            errors.append(f"{label}: unknown setting: {', '.join(unknown)}")
        if not isinstance(target, str) or not is_text_list(see_also):
            errors.append(f"{label}: target must be a text, see_also a list of texts")
            continue
        for phrase in phrases:
            if phrase.casefold() in seen:
                errors.append(f"{label}: phrase is defined twice: {phrase}")
            seen.add(phrase.casefold())
        check(target, label)
        for link in see_also:
            check(link, label)
        entries.append(Entry(phrases, target, see_also))

    if errors:
        raise GlossaryError("\n".join(errors))
    return Glossary(sources, entries)


# --------------------------------------------------------------------------
# Linking
# --------------------------------------------------------------------------


def code_lines(lines: list[str]) -> list[bool]:
    """Mark the lines that belong to fenced code blocks."""
    result, fence = [], None
    for line in lines:
        match = FENCE.match(line)
        if fence is None:
            if match:
                fence = match[1]
            result.append(match is not None)
        else:
            result.append(True)
            closes = match and match[1][0] == fence[0] and len(match[1]) >= len(fence)
            if closes and not match[2].strip():
                fence = None
    return result


def is_acronym(phrase: str) -> bool:
    """True for ATAM and for plurals such as ADRs."""
    return phrase.isupper() or (len(phrase) > 2 and phrase[:-1].isupper() and phrase[-1] == "s")


def build_matcher(entries: list[Entry]) -> tuple[re.Pattern | None, dict[str, int]]:
    """Return one pattern for all phrases and the entry of each phrase."""
    owner = {p.casefold(): i for i, entry in enumerate(entries) for p in entry.phrases}
    phrases = sorted((p for entry in entries for p in entry.phrases), key=len, reverse=True)
    if not phrases:
        return None, owner
    options = "|".join(
        re.escape(p) if is_acronym(p) else f"(?i:{re.escape(p)})" for p in phrases
    )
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
        elif (index := owner.get(alias.casefold())) in candidates:
            # Several entries share this target, so the link text decides.
            done.add(index)
    return done


def add_links(text: str, note: str, entries: list[Entry]) -> tuple[str, list[Change]]:
    """Link the first occurrence of every entry. Expects text without the block."""
    pattern, owner = build_matcher(entries)
    if pattern is None:
        return text, []
    done = existing_links(text, entries, owner)
    done |= {i for i, entry in enumerate(entries) if entry.note == note}
    changes: list[Change] = []

    frontmatter = FRONTMATTER.match(text.replace("\r\n", "\n"))
    first_line = frontmatter[0].count("\n") if frontmatter else 0
    lines = text.splitlines(keepends=True)
    is_code = code_lines(lines)

    for number, line in enumerate(lines):
        if (
            number < first_line
            or is_code[number]
            or HEADING.match(line)
            or line.lstrip(" >-").startswith(FIGURE_TEXT)
        ):
            continue
        separator = "\\|" if line.lstrip(" >").startswith("|") else "|"

        def link(match: re.Match) -> str:
            # A longer phrase that is already done still shields the shorter
            # ones inside it, because the pattern has consumed all of it.
            index = owner[match[0].casefold()]
            if index in done:
                return match[0]
            done.add(index)
            target = entries[index].target
            changes.append(Change(number + 1, match[0], target))
            return f"[[{target}{separator}{match[0]}]]"

        parts, position = [], 0
        for protected in PROTECTED.finditer(line):
            parts.append(pattern.sub(link, line[position : protected.start()]))
            parts.append(protected[0])
            position = protected.end()
        parts.append(pattern.sub(link, line[position:]))
        lines[number] = "".join(parts)

    return "".join(lines), changes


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

    print(f"\n{links} new links, {changed} of {len(sources)} notes {'changed' if args.write else 'to change'}.")
    if changed and not args.write:
        print("This was a preview. Run again with --write to change the notes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
