# Second Brain Builder

Turn your course PDFs into a second brain: one searchable Obsidian vault with linked notes. Terms such as *quality attribute* or *ATAM* link straight to the slide that explains them.

It works for any course. No course material is included, so bring your own PDFs.

![Obsidian graph view: slide decks form a dense network of links, surrounded by readings](docs/graph-view.png)

*A finished vault in the Obsidian graph view: each dot is a note, each line a link.*

| I want to... | Go to |
| --- | --- |
| Read and search the notes | [Use the notes](#use-the-notes) |
| Add new slides or readings | [Add new material](#add-new-material) |
| Understand what is stored where | [Repository structure](#repository-structure) |
| Change the tools or glossary | [Reference](#reference) |

## Repository structure

The tools are public. The course material and everything derived from it stay in a separate private repository, which sits in the `private/` folder. Git ignores that folder here.

```mermaid
flowchart LR
    subgraph private["Private repository: content"]
        pdfs["private/checkin/<br/>course PDFs"]
        glossary["private/link_terms.toml<br/>glossary"]
        vault["private/my-second-brain/<br/>Obsidian vault"]
    end
    subgraph public["Public repository: tools"]
        convert["pdf-to-md"]
        link["link-terms"]
        skill["/link-terms skill"]
    end
    pdfs --> convert -->|writes notes| vault
    glossary --> link -->|adds links| vault
    skill -.->|runs| convert
    skill -.->|runs| link
```

If you only have the public repository, create `private/checkin/` and `private/link_terms.toml` yourself. The vault is created by the first conversion. The glossary format is described in [Add material by hand](#add-material-by-hand).

Commit changes to the tools in the project root, and changes to the notes or the glossary in `private/`.

## Use the notes

1. In [Obsidian](https://obsidian.md), choose **Open folder as vault** and select `private/my-second-brain/`.
2. Search for a term, or start with a slide deck such as `A13-Tactics`.
3. Follow the links to the explanation. **Related Readings** at the end of a deck takes you deeper.

## Add new material

Install the tools once (macOS):

```shell
brew install uv tesseract
```

1. Put the PDFs into a subfolder of `private/checkin/`, for example `private/checkin/M4-A18 Topic/`. Papers and book chapters go into its subfolder `Deepen Your Understanding ...`, so that they are treated as readings.
2. Start Claude Code in the project root and type:

   ```text
   /link-terms
   ```

   It converts the new PDFs and suggests new terms for the glossary.

3. Review the suggested terms.
4. Review the preview of the links and approve it. Only then are links added to the notes.
5. Check the links in Obsidian and commit the changes in `private/`.

You can add a request, for example `/link-terms only refresh the links, no new terms`.

No Claude Code? See [Add material by hand](#add-material-by-hand).

## Get the best results

- **Commit first**, so that you can undo any change to the notes.
- **Check the preview** for words that mean something else in that context.
- **Scanned German PDFs:** set `OCR_LANGUAGE` to `deu` in `src/second_brain/config.py` and run `brew install tesseract-lang`. The default is English.
- **Avoid `--force`:** it overwrites notes, including your own edits and links. If you need it, limit it with `--only <text>` and run `/link-terms` afterwards.
- **Compare complex slides with the PDF:** text placed side by side can end up in a different order.

## Reference

### Add material by hand

Run all commands from the project root.

1. Put the PDFs into `private/checkin/` as described [above](#add-new-material), then convert them. Existing notes are skipped:

   ```shell
   uv run pdf-to-md
   ```

2. In `private/link_terms.toml`, add the name of each new slide deck to `sources`, without `.md`. Do not add readings.
3. Add an entry for each new term:

   ```toml
   sources = ["Name of a slide deck"]  # once, at the top of the file

   [[link]]
   phrases = ["sensitivity point", "sensitivity points"]
   target = "A17-Architecture Review using ATAM#Sensitivity Point"
   see_also = ["Name of a reading"]  # optional
   ```

   The target is `note`, `note#heading` or `note#^block-id`. Leave out `:` in headings.

4. Preview the links. This changes nothing:

   ```shell
   uv run link-terms
   ```

5. Write the links into the notes:

   ```shell
   uv run link-terms --write
   ```

### Convert PDFs: `pdf-to-md`

Converts the PDFs in `private/checkin/` to Markdown notes in `private/my-second-brain/`. Subfolders stay the same, and headings, lists, tables, links and images are carried over.

[uv](https://docs.astral.sh/uv/) runs the command and downloads the only Python library it needs, PyMuPDF. [Tesseract](https://github.com/tesseract-ocr/tesseract) reads scanned pages (OCR).

#### Options

| Option | Effect |
| --- | --- |
| `--only A13-Tactics` | Convert only PDFs whose path contains this text |
| `--force` | Convert again. **Overwrites existing notes, including your own edits and links** |
| `--src`, `--dst` | Use other folders for a single run |
| `--jobs 8` | Convert this many PDFs at the same time |
| `--help` | Show all options |

Settings in `src/second_brain/config.py`, which explains each value:

| Constant | Meaning | Default |
| --- | --- | --- |
| `SOURCE_DIR` | Folder with the PDFs | `private/checkin` |
| `VAULT_DIR` | Folder for the notes, created if missing | `private/my-second-brain` |
| `FIGURE_SCALE` | Image resolution (2.0 = 144 dpi) | `2.0` |
| `OCR_LANGUAGE` | Tesseract language | `eng` |
| `PARALLEL_JOBS` | Number of PDFs converted at the same time | `4` |

#### Output

```text
private/checkin/<folder>/<name>.pdf
private/my-second-brain/<folder>/<name>.md
private/my-second-brain/<folder>/assets/<name>/slide-07-1.png
```

- **Slides:** each slide becomes a section with its title as heading. Slides without a title are called `Slide N`.
- **Figures:** pictures and diagrams are cropped out as PNG files. Labels inside diagrams are also listed as text, so that search finds them.
- **Footers, page numbers and repeated logos** are left out.

#### Known limits

- Text placed side by side on a slide can end up in a different order.
- OCR text can contain recognition errors, and figures on fully scanned pages are not extracted.

### Link terms: `link-terms`

Links terms in the slide decks to the slide or reading that explains them. The glossary `private/link_terms.toml` lists the terms, their targets and the decks to change. You edit this file; the command only reads it.

- Only the first occurrence of a term in each deck is linked. Running the command again adds only what is missing.
- Readings are never changed. They are listed under "Related Readings" at the end of the deck that explains the term.
- Removing or changing a glossary entry does not remove links that are already in the notes.
- If the glossary contains a mistake, such as a heading that does not exist, the command lists it and changes nothing.

### The `/link-terms` skill

The skill is stored in `.agents/skills/link-terms/SKILL.md`. `.claude/skills/link-terms` is a link to that folder, because Claude Code looks for skills there. Edit the file in `.agents`, and keep the link.

### Code structure

`link-terms` is one module, `src/second_brain/link_terms.py`. `pdf-to-md` is a pipeline in `src/second_brain/pdf/`: each step takes the result of the one before.

```mermaid
flowchart LR
    reader["reader<br/>+ ocr"] --> cleanup["cleanup<br/>headers, footers"] --> analysis["analysis<br/>titles, headings"] --> layout["layout<br/>figures, tables,<br/>reading order"] --> blocks["blocks<br/>paragraphs, lists"] --> markdown
```

| Package | Content |
| --- | --- |
| `pdf/` | `cli.py` is the command, `pipeline.py` connects the steps |
| `pdf/extract/` | Steps 1 to 3: `reader` (with `ocr`), `cleanup`, `analysis` |
| `pdf/layout/` | Step 4: `page_layout`, which uses `figures`, `tables` and `reading_order` |
| `pdf/render/` | Steps 5 and 6: `blocks`, `markdown` |
| `pdf/core/` | Shared by all steps: `model` (the data they exchange), `profile` (rules that differ between slide decks and documents), `geometry`, `inline` |

Imports point in one direction only: `core` knows no other package, and no step imports a later one.

### Tests and checks

```shell
uv run pytest
uv run ruff check
uv run ruff format --check
uv run mypy
```

GitHub Actions runs the same checks on every push to `main` and on pull requests.
