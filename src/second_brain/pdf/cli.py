"""Convert PDFs (slide decks and documents) to Markdown notes.

Usage:
    uv run pdf-to-md                     # convert everything new
    uv run pdf-to-md --only A13-Tactics  # only matching files
    uv run pdf-to-md --force             # overwrite existing notes

The subfolders of the source folder are recreated in the vault. Figures are
cropped out of the pages and stored in an "assets" folder next to each note.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path

import pymupdf

from second_brain.config import PARALLEL_JOBS, SOURCE_DIR, VAULT_DIR
from second_brain.pdf.core.model import Report
from second_brain.pdf.pipeline import convert_pdf


@dataclass(frozen=True)
class Job:
    pdf: Path
    note: Path


@dataclass(frozen=True)
class Result:
    pdf: Path
    outcome: Report | str  # an error message if the conversion failed


def find_pdfs(source: Path, only: str | None) -> list[Path]:
    pdfs = sorted(p for p in source.rglob("*") if p.is_file() and p.suffix.lower() == ".pdf")
    if only:
        pdfs = [p for p in pdfs if only.lower() in str(p.relative_to(source)).lower()]
    return pdfs


def convert_safely(job: Job) -> Result:
    """Convert one PDF; one bad file must not stop the others."""
    pymupdf.TOOLS.mupdf_display_errors(False)
    try:
        return Result(job.pdf, convert_pdf(job.pdf, job.note))
    except Exception as error:  # noqa: BLE001 - reported as a failed file
        return Result(job.pdf, f"{type(error).__name__}: {error}")


def convert_isolated(job: Job) -> Result:
    """Convert one PDF in its own process: a crash inside MuPDF ends only that one."""
    with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as process:
        try:
            return process.submit(convert_safely, job).result()
        except BrokenProcessPool:
            return Result(job.pdf, "the conversion process crashed")


def run_all(jobs: list[Job], workers: int) -> Iterator[Result]:
    """Convert several files at a time and yield each result when it is ready."""
    longest_first = sorted(jobs, key=lambda job: -job.pdf.stat().st_size)
    with ThreadPoolExecutor(max(1, workers)) as threads:  # each one waits for its process
        futures = [threads.submit(convert_isolated, job) for job in longest_first]
        for future in as_completed(futures):
            yield future.result()


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Convert PDFs to Markdown notes with figures.")
    parser.add_argument("--src", type=Path, default=SOURCE_DIR, help=f"default: {SOURCE_DIR}")
    parser.add_argument("--dst", type=Path, default=VAULT_DIR, help=f"default: {VAULT_DIR}")
    parser.add_argument("--only", metavar="TEXT", help="convert only PDFs whose path contains TEXT")
    parser.add_argument("--force", action="store_true", help="overwrite existing notes")
    parser.add_argument(
        "--jobs",
        type=int,
        default=PARALLEL_JOBS,
        help=f"number of PDFs converted at the same time (default: {PARALLEL_JOBS})",
    )
    return parser.parse_args(argv)


def plan_jobs(pdfs: list[Path], source: Path, target: Path, force: bool) -> list[Job]:
    """Return what has to be converted and print what is skipped."""
    jobs = []
    for pdf in pdfs:
        relative = pdf.relative_to(source)
        note = target / relative.with_name(pdf.stem + ".md")
        if note.exists() and not force:
            print(f"skip  {relative} (note exists, use --force to overwrite)")
        else:
            jobs.append(Job(pdf, note))
    return jobs


def print_result(name: Path, outcome: Report | str) -> None:
    if isinstance(outcome, str):
        print(f"FAIL  {name}: {outcome}", file=sys.stderr)
        return
    print(
        f"ok    {name}: {outcome.pages} pages, {outcome.figures} figures, "
        f"{outcome.tables} tables, {outcome.links} links",
        flush=True,
    )
    for warning in outcome.warnings:
        print(f"      ! {warning}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.src.is_dir():
        print(f"Error: source folder not found: {args.src}", file=sys.stderr)
        return 2
    if not args.dst.exists():
        args.dst.mkdir(parents=True)
        print(f"Created target folder: {args.dst}")
    pdfs = find_pdfs(args.src, args.only)
    if not pdfs:
        print("No matching PDFs found.")
        return 0

    jobs = plan_jobs(pdfs, args.src, args.dst, args.force)
    failed = 0
    for result in run_all(jobs, args.jobs):
        print_result(result.pdf.relative_to(args.src), result.outcome)
        failed += isinstance(result.outcome, str)
    skipped = len(pdfs) - len(jobs)
    print(f"\n{len(jobs) - failed} converted, {skipped} skipped, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
