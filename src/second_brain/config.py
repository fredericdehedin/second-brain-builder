"""Folders and settings that you may want to change."""

from pathlib import Path

# --- Folders ------------------------------------------------------------------

# Root of this repository. `uv run` installs the package in place, so the path
# is found from the location of this file: src/second_brain/config.py.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Your course material: a separate private repository, ignored by Git here.
CONTENT_DIR = PROJECT_ROOT / "private"

# PDFs to convert, including subfolders. Change it for a single run with --src.
SOURCE_DIR = CONTENT_DIR / "checkin"

# Obsidian vault for the notes. For a single run: pdf-to-md --dst, link-terms --vault.
VAULT_DIR = CONTENT_DIR / "my-second-brain"

# Terms to link and their targets. Change it for a single run with --glossary.
GLOSSARY_FILE = CONTENT_DIR / "link_terms.toml"

# Folder for the cropped figures, created next to the notes. After a change,
# convert again with --force; the old folders have to be deleted by hand.
ASSETS_DIR_NAME = "assets"

# --- Conversion ---------------------------------------------------------------

# Resolution of the figures: 1.0 = 72 dpi, 2.0 = 144 dpi. Higher values give
# sharper pictures but larger files.
FIGURE_SCALE = 2.0

# Language of scanned pages as a tesseract code, for example "deu" or "eng+deu".
# Languages other than English need: brew install tesseract-lang
OCR_LANGUAGE = "eng"

# Resolution at which scanned pages are read. 300 is the usual value for OCR:
# lower is faster but less accurate, higher is slower and rarely better.
OCR_DPI = 300

# Number of PDFs converted at the same time. More is faster, but needs more
# processor cores and memory. Change it for a single run with --jobs.
PARALLEL_JOBS = 4
