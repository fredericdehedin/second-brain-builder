---
name: link-terms
description: Link terms in the slide decks of the Obsidian vault to the notes that explain them, using the glossary private/link_terms.toml. Use when new slides or readings were added, when the user wants to add, change or refresh links between notes, or after pdf_to_md.py --force removed the links.
---

# Link terms between course notes

`scripts/link_terms.py` inserts the links. `private/link_terms.toml` decides which terms link where. The script only reads the glossary, so new slides need new entries first.

Run all commands from the project root. The notes, PDFs and glossary are in `private/`, a separate private Git repository. Never add its content to the public repository in the project root.

## Rules

- Change notes only through the script, and only after the user has approved the preview.
- Only slide decks belong in `sources`. Readings in `Deepen Your Understanding ...` are link targets only and are never changed. Answers, Instructions and exercises are left out too, unless the user asks for them.
- Never run `pdf_to_md.py --force` unless the user asks for it. It overwrites notes, including their links and the user's edits.

## Steps

1. **Convert new PDFs**, if there are any in `private/checkin/`. Existing notes are skipped:

   ```shell
   uv run scripts/pdf_to_md.py
   ```

2. **Find what is new.** Compare the notes in `private/Software Architecture/` with `sources` and the targets in the glossary. If nothing is new and the user only wants to refresh the links, go to step 5.

3. **Extend the glossary.** Read the new notes, then:
   - add each new slide deck to `sources`
   - add terms that a new note explains and that occur in at least one other deck
   - add new readings to `see_also` of existing entries where they fit

   Choosing entries:
   - Prefer a slide section as `target`. Use a reading only if no slide explains the term.
   - Read the target section first. It should explain the term, not just mention it.
   - Prefer block IDs such as `#^page-13` in readings. Leave out `:` in headings.
   - If a heading occurs several times, Obsidian opens the first one.
   - List singular and plural. Capitals (`ATAM`, `ADRs`) match case-sensitively.
   - Skip terms that are too general ("risk") or mean different things in different decks ("AD", "Definition of Done").
   - Keep existing entries unless the user agrees to change them. Links already inserted are not updated or removed when an entry changes.

4. **Let the user review** the new entries and wait for the answer.

5. **Preview.** This changes nothing. If errors are reported, fix the glossary:

   ```shell
   uv run scripts/link_terms.py
   ```

   Look at the lines it lists. Point out links where the word has a different meaning, then ask the user to approve.

6. **Make it reversible.** Run `git -C private status`. If decks have uncommitted changes, ask the user whether to commit them first.

7. **Write and check.** The second command must report `0 new links`:

   ```shell
   uv run scripts/link_terms.py --write
   uv run scripts/link_terms.py
   ```

8. **Report** the number of links, the changed decks and anything left out.
