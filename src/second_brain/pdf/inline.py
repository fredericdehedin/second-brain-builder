"""Turn styled text into inline Markdown."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from itertools import groupby
from typing import TypeAlias
from urllib.parse import quote

from second_brain.pdf.model import ExternalLink, Line, Link, PageLink, Run

URL = re.compile(r"(?:https?://|www\.)[^\s<>\"“”]+[^\s<>\"“”.,;:!?)\]'’]")
PRIVATE_USE = {
    "\uf0e0": "→", "\uf0e8": "⇨", "\uf0df": "←", "\uf04a": "☺", "\uf04c": "☹",
    "\uf0de": "⇒", "\uf0f0": "⇨", "\uf0a7": "▪", "\uf0d8": "➢", "\uf0b7": "•",
    "\uf0fc": "✓", "\uf0fb": "✗",
}  # fmt: skip

References: TypeAlias = Mapping[int, str]  # page number -> link target in the note


def collapse(text: str) -> str:
    """Replace every run of whitespace with one blank."""
    return re.sub(r"\s+", " ", text)


def escape(text: str) -> str:
    text = "".join(PRIVATE_USE.get(c, "" if "\ue000" <= c <= "\uf8ff" else c) for c in text)
    text = re.sub(r"([\\`*\[\]<$])", r"\\\1", text)
    text = re.sub(r"(?<!\w)_|_(?!\w)", r"\\_", text)
    text = re.sub(r"#(?=\w)", r"\\#", text)
    return re.sub(r"(~~|==|%%)", r"\\\1", text)


def escape_plain(text: str) -> str:
    """Escape text, but turn visible URLs into autolinks."""
    result, position = [], 0
    for match in URL.finditer(text):
        result.append(escape(text[position : match.start()]))
        url = match[0]
        result.append(f"<{url}>" if url.startswith("http") else f"[{escape(url)}](https://{url})")
        position = match.end()
    result.append(escape(text[position:]))
    return "".join(result)


def link_target(link: Link, references: References) -> str:
    """Return the Markdown target, or "" for a page that has no anchor."""
    if isinstance(link, PageLink):
        return references.get(link.page, "")
    return quote(link.uri, safe="/:?#[]@!$&'*+,;=%~-._")


def bare_link(link: Link, references: References) -> str:
    """Render a link that has no text of its own."""
    target = link_target(link, references)
    if not target:
        return ""
    if isinstance(link, PageLink):
        return f"[Go to page {link.page}]({target})"
    return f"Link: <{target}>" if target.startswith("http") else f"[{escape(link.uri)}]({target})"


def copy_runs(runs: Iterable[Run]) -> list[Run]:
    return [Run(run.text, *run.style) for run in runs]


def line_runs(lines: Iterable[Line]) -> list[Run]:
    """Return the text of all lines, each followed by a blank."""
    return [run for line in lines for run in [*line.runs, Run(" ")]]


def render_runs(runs: Iterable[Run], references: References) -> str:
    parts: list[str] = []
    merged = merge_runs(close_link_gaps(runs))
    for (bold, italic), group in groupby(merged, key=lambda run: (run.bold, run.italic)):
        text = "".join(render_run(run, references) for run in group)
        core = text.strip()
        if re.search(r"\w", core):
            mark = "**" * bold + "*" * italic
            core = f"{mark}{core}{mark}"
        parts.append(" " * text.startswith(" ") + core + " " * (text.endswith(" ") and bool(core)))
    return re.sub(r" {2,}", " ", "".join(parts)).strip()


def close_link_gaps(runs: Iterable[Run]) -> list[Run]:
    """Link areas often leave out a hyphen: add it to the link around it."""
    result = copy_runs(run for run in runs if run.text)
    for before, hole, after in zip(result, result[1:], result[2:], strict=False):
        is_gap = before.link and before.link == after.link and not hole.link
        if is_gap and len(hole.text.strip()) <= 2:
            hole.link = before.link
    return result


def merge_runs(runs: list[Run]) -> list[Run]:
    """Join neighbours with the same style."""
    merged: list[Run] = []
    for run in runs:
        if merged and (merged[-1].style == run.style or not run.text.strip()):
            merged[-1].text += run.text
        else:
            merged.append(Run(run.text, *run.style))
    return merged


def render_run(run: Run, references: References) -> str:
    body = collapse(run.text)
    core = body.strip()
    if not core:
        return body
    target = link_target(run.link, references) if run.link else ""
    shows_url = core == target or (isinstance(run.link, ExternalLink) and core == run.link.uri)
    if target and shows_url and core.startswith("http"):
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
    left, right = copy_runs(left), copy_runs(right)
    if not left or not right:
        return left or right
    left[-1].text = left[-1].text.rstrip()
    before = "".join(run.text for run in left)
    after = "".join(run.text for run in right).lstrip()
    tail = re.search(r"([^\W\d_]+)-$", before)
    head = re.match(r"[^\W\d_]+", after)
    url_continues = re.search(r"https?://\S*[/\-_=?&]$", before) and re.match(r"[\w%]", after)
    if is_wrapped_url(left[-1], right[0]) or url_continues:
        right[0].text = right[0].text.lstrip()
    elif tail and head and head[0][0].islower():
        hyphenated = f"{tail[1]}-{head[0]}".lower()
        joined = f"{tail[1]}{head[0]}".lower()
        if vocabulary is not None and (joined in vocabulary or hyphenated not in vocabulary):
            left[-1].text = left[-1].text[:-1]
        right[0].text = right[0].text.lstrip()
    else:
        left[-1].text += " "
    return left + right


def is_wrapped_url(left: Run, right: Run) -> bool:
    """True if a visible URL is linked as a whole and continues on the next line."""
    if not left.link or left.link != right.link:
        return False
    is_complete = isinstance(left.link, ExternalLink) and left.text.strip() == left.link.uri
    return re.match(r"https?://|www\.", left.text) is not None and not is_complete
