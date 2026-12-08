"""Report files (CSV, JSON) written atomically, and the end-of-run summary."""

from __future__ import annotations

import csv
import json
import os
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import IO, Any

from google_photos_date_auditor.executor import ExecutionReport, Outcome
from google_photos_date_auditor.models import (
    MISMATCH_CATEGORIES,
    RESULT_COLUMNS,
    UNCHECKED_CATEGORIES,
    AuditResult,
    Category,
)
from google_photos_date_auditor.planner import ChangePlan

ALL_RESULTS = "all_results.csv"
MISMATCHES = "mismatches.csv"
UNCHECKED = "unchecked.csv"
PROPOSED_CHANGES = "proposed_changes.csv"
CHANGE_PLAN = "change_plan.json"
SUMMARY = "summary.json"
JOURNAL = "mutation_journal.jsonl"
METADATA_DB = "metadata.sqlite"
AUDIT_LOG = "audit.log"

PROPOSED_COLUMNS = [
    "media_key",
    "filename",
    "url",
    "original_time",
    "proposed_time",
    "difference_seconds",
    "category",
    "convention",
    "confidence",
    "eligible",
    "ineligible_reason",
    "is_whatsapp",
    "reason",
]


@contextmanager
def atomic_open(path: Path, newline: str | None = None) -> Iterator[IO[str]]:
    """Open a temporary file next to ``path``; on success fsync it and rename over ``path``.

    On error the temporary file is removed and ``path`` is left untouched.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as handle:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically."""
    with atomic_open(path) as handle:
        handle.write(text)


def write_results_csv(path: Path, results: Iterable[AuditResult]) -> int:
    """Stream results into a CSV atomically. Returns the number of rows."""
    rows = 0
    with atomic_open(path, newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=RESULT_COLUMNS)
        writer.writeheader()
        for result in results:
            writer.writerow(result.to_row())
            rows += 1
    return rows


def write_plan_files(directory: Path, plan: ChangePlan) -> None:
    """Write ``change_plan.json`` and ``proposed_changes.csv``."""
    atomic_write_text(directory / CHANGE_PLAN, plan.to_json())
    with atomic_open(directory / PROPOSED_CHANGES, newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=PROPOSED_COLUMNS)
        writer.writeheader()
        for entry in plan.entries:
            writer.writerow(
                {
                    "media_key": entry.media_key,
                    "filename": entry.filename,
                    "url": entry.url,
                    "original_time": entry.original.isoformat(),
                    "proposed_time": entry.proposed.isoformat(),
                    "difference_seconds": f"{entry.difference_seconds:.3f}",
                    "category": entry.category.value,
                    "convention": entry.convention,
                    "confidence": entry.confidence.value,
                    "eligible": entry.eligible,
                    "ineligible_reason": entry.ineligible_reason or "",
                    "is_whatsapp": entry.is_whatsapp,
                    "reason": entry.reason,
                }
            )


@dataclass(slots=True)
class Summary:
    """End-of-run statistics; serialised to ``summary.json`` and printed."""

    mode: str
    command: str
    account: str | None = None
    provider: str | None = None
    timezone: str | None = None
    output_dir: str | None = None
    started_at: str | None = None
    enumeration_complete: bool | None = None
    total_accessible_images: int | None = None
    videos_skipped: int | None = None
    archived_images: int | None = None
    not_owned_images: int | None = None
    inaccessible_images: int | None = None
    successfully_processed: int | None = None
    categories: dict[str, int] = field(default_factory=dict)
    proposed_corrections: int | None = None
    eligible_corrections: int | None = None
    applied_corrections: int = 0
    already_applied: int = 0
    would_apply: int = 0
    skipped_corrections: int = 0
    failed_corrections: int = 0
    skipped_breakdown: dict[str, int] = field(default_factory=dict)
    stopped_reason: str | None = None
    in_doubt_from_previous_runs: int = 0
    runtime_seconds: float = 0.0
    limitations: list[str] = field(default_factory=list)

    def add_categories(self, counts: dict[str, int]) -> None:
        """Record category counts and derive processed/mismatch totals."""
        self.categories = {c.value: counts.get(c.value, 0) for c in Category}
        processed = sum(self.categories.values())
        self.successfully_processed = (
            processed
            - self.categories[Category.PROCESSING_ERROR.value]
            - self.categories[Category.MISSING_METADATA.value]
        )

    def add_execution(self, report: ExecutionReport) -> None:
        """Record outcomes of an apply/rollback execution."""
        counts = report.counts()
        self.applied_corrections = counts[Outcome.APPLIED]
        self.already_applied = counts[Outcome.ALREADY_APPLIED]
        self.would_apply = counts[Outcome.WOULD_APPLY]
        skipped = (
            Outcome.CONFLICT,
            Outcome.MISSING,
            Outcome.INVALID,
            Outcome.SKIPPED_LIMIT,
            Outcome.SKIPPED_STOPPED,
        )
        self.skipped_breakdown = {o.value: counts[o] for o in skipped if counts[o]}
        self.skipped_corrections = sum(counts[o] for o in skipped)
        self.failed_corrections = counts[Outcome.FAILED] + counts[Outcome.VERIFICATION_FAILED]
        self.stopped_reason = report.stopped_reason

    @property
    def mismatches(self) -> int:
        """Images whose filename disagrees with Google Photos."""
        return sum(self.categories.get(c.value, 0) for c in MISMATCH_CATEGORIES)

    @property
    def unchecked(self) -> int:
        """Images that could not be compared."""
        return sum(self.categories.get(c.value, 0) for c in UNCHECKED_CATEGORIES)

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable form including derived totals."""
        data = asdict(self)
        if self.categories:
            data["mismatches"] = self.mismatches
            data["unchecked"] = self.unchecked
        return data

    def write(self, directory: Path, name: str = SUMMARY) -> None:
        """Write the summary as JSON (``summary.json`` by default) atomically."""
        atomic_write_text(
            directory / name, json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        )

    def format_text(self) -> str:
        """Human-readable summary for the console."""
        lines = [f"Summary ({self.command}, {self.mode})", "-" * 40]

        def add(label: str, value: object) -> None:
            if value is not None:
                lines.append(f"{label:<34}{value}")

        add("Account", self.account)
        add("Total accessible images", self.total_accessible_images)
        if self.enumeration_complete is False:
            lines.append("  WARNING: enumeration incomplete; totals are partial")
        add("Inaccessible images (no metadata)", self.inaccessible_images or None)
        add("Archived images", self.archived_images)
        add("Videos skipped", self.videos_skipped)
        add("Successfully processed", self.successfully_processed)
        if self.categories:
            c = self.categories
            add("Matching timestamps", c[Category.MATCH.value])
            add("Mismatches", self.mismatches)
            for category in (
                Category.DATE_MISMATCH,
                Category.TIME_MISMATCH,
                Category.DATE_AND_TIME_MISMATCH,
                Category.AMBIGUOUS_TIMEZONE,
            ):
                add(f"  {category.value}", c[category.value])
            add("Unrecognized filenames", c[Category.UNRECOGNIZED_FILENAME.value])
            add("Invalid filename dates", c[Category.INVALID_FILENAME_DATE.value])
            add("Low-confidence results", c[Category.LOW_CONFIDENCE.value])
            add("Missing metadata", c[Category.MISSING_METADATA.value])
            add("Processing errors", c[Category.PROCESSING_ERROR.value])
        add("Proposed corrections", self.proposed_corrections)
        add("Eligible corrections", self.eligible_corrections)
        if self.mode == "DRY RUN":
            add("Would apply", self.would_apply)
        add("Applied corrections", self.applied_corrections)
        if self.already_applied:
            add("Already applied", self.already_applied)
        add("Skipped corrections", self.skipped_corrections)
        for name, count in self.skipped_breakdown.items():
            add(f"  {name}", count)
        add("Failed corrections", self.failed_corrections)
        if self.in_doubt_from_previous_runs:
            add("In-doubt writes (earlier runs)", self.in_doubt_from_previous_runs)
        if self.stopped_reason:
            lines.append(f"STOPPED: {self.stopped_reason}")
        add("Total runtime", f"{self.runtime_seconds:.1f}s")
        add("Output directory", self.output_dir)
        return "\n".join(lines)
