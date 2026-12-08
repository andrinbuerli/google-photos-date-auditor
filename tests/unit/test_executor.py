import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from google_photos_date_auditor.executor import (
    ExecutionOptions,
    Mutation,
    Outcome,
    execute_mutations,
    validate_target,
)
from google_photos_date_auditor.journal import MutationJournal, read_journal
from google_photos_date_auditor.models import CaptureTime
from google_photos_date_auditor.providers import ProviderError, ReadOnlyProvider
from google_photos_date_auditor.providers.mock import MockItem, MockPhotosProvider
from tests.conftest import zurich

NOW = datetime(2026, 12, 8, tzinfo=UTC)


def library(n: int = 5) -> tuple[MockPhotosProvider, list[Mutation]]:
    items = [
        MockItem(f"k{i}", f"IMG_20261110_12{i % 60:02d}00.jpg", zurich(2026, 11, 1, 12, 0, 0))
        for i in range(n)
    ]
    mutations = [
        Mutation(
            media_key=item.media_key,
            dedup_key=item.effective_dedup_key,
            filename=item.filename or "",
            expected=zurich(2026, 11, 1, 12, 0, 0),
            target=zurich(2026, 11, 10, 12, i % 60, 0),
        )
        for i, item in enumerate(items)
    ]
    return MockPhotosProvider(items), mutations


def run(provider, mutations, tmp_path: Path, **options):
    opts = ExecutionOptions(**{"hot": True, **options})
    journal = MutationJournal(
        tmp_path / "journal.jsonl", operation="apply", account="mock@example.com"
    )
    try:
        return execute_mutations(mutations, provider, journal if opts.hot else None, opts, now=NOW)
    finally:
        journal.close()


# --- critical safety: dry run ---------------------------------------------------------------


def test_dry_run_never_mutates(tmp_path: Path) -> None:
    provider, mutations = library()
    report = run(provider, mutations, tmp_path, hot=False)
    assert provider.write_calls == []
    assert {r.outcome for r in report.results} == {Outcome.WOULD_APPLY}


def test_dry_run_through_read_only_guard(tmp_path: Path) -> None:
    provider, mutations = library()
    guard = ReadOnlyProvider(provider)
    report = execute_mutations(mutations, guard, None, ExecutionOptions(hot=False), now=NOW)
    assert provider.write_calls == []
    assert report.counts()[Outcome.WOULD_APPLY] == len(mutations)


def test_hot_requires_a_journal() -> None:
    provider, mutations = library()
    with pytest.raises(ValueError, match="journal"):
        execute_mutations(mutations, provider, None, ExecutionOptions(hot=True), now=NOW)


# --- applying ---------------------------------------------------------------------------------


def test_successful_application_and_verification(tmp_path: Path) -> None:
    provider, mutations = library()
    report = run(provider, mutations, tmp_path)
    assert report.counts()[Outcome.APPLIED] == len(mutations)
    for mutation in mutations:
        assert provider.item(mutation.media_key).capture == mutation.target
    events = [r["event"] for r in read_journal(tmp_path / "journal.jsonl") if "media_key" in r]
    assert events == ["intent", "applied"] * len(mutations)


@pytest.mark.parametrize("workers", [1, 4, 16])
def test_max_changes_never_exceeded(tmp_path: Path, workers: int) -> None:
    provider, mutations = library(40)
    in_flight = 0
    peak = 0
    lock = threading.Lock()

    def slow_write(key: str, target: CaptureTime) -> None:
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.002)
        with lock:
            in_flight -= 1

    provider.on_write = slow_write
    report = run(provider, mutations, tmp_path, max_changes=7, num_write_workers=workers)
    assert len(provider.write_calls) == 7
    assert report.counts()[Outcome.APPLIED] == 7
    assert report.counts()[Outcome.SKIPPED_LIMIT] == 33
    assert peak <= workers


def test_max_changes_zero_applies_nothing(tmp_path: Path) -> None:
    provider, mutations = library()
    run(provider, mutations, tmp_path, max_changes=0)
    assert provider.write_calls == []


def test_dry_run_preview_respects_max_changes(tmp_path: Path) -> None:
    provider, mutations = library()
    report = run(provider, mutations, tmp_path, hot=False, max_changes=2)
    assert report.counts()[Outcome.WOULD_APPLY] == 2
    assert report.counts()[Outcome.SKIPPED_LIMIT] == 3


def test_outdated_plan_cannot_overwrite_newer_metadata(tmp_path: Path) -> None:
    provider, mutations = library(2)
    newer = zurich(2026, 11, 5, 9, 0, 0)
    original = provider.item("k0")
    provider.set_item(MockItem("k0", original.filename, newer))
    report = run(provider, mutations, tmp_path)
    assert report.results[0].outcome is Outcome.CONFLICT
    assert report.results[0].observed == newer
    assert provider.item("k0").capture == newer
    assert all(call[0] != "k0" for call in provider.write_calls)
    assert report.results[1].outcome is Outcome.APPLIED  # conflicts do not stop the run


def test_filename_change_is_a_conflict(tmp_path: Path) -> None:
    provider, mutations = library(1)
    item = provider.item("k0")
    provider.set_item(MockItem("k0", "renamed.jpg", item.capture))
    assert run(provider, mutations, tmp_path).results[0].outcome is Outcome.CONFLICT


def test_already_applied_is_idempotent(tmp_path: Path) -> None:
    provider, mutations = library(1)
    provider.set_item(MockItem("k0", mutations[0].filename, mutations[0].target))
    report = run(provider, mutations, tmp_path)
    assert report.results[0].outcome is Outcome.ALREADY_APPLIED
    assert provider.write_calls == []


def test_missing_remote_item_is_skipped(tmp_path: Path) -> None:
    provider, mutations = library(1)
    provider.set_item(MockItem("k0", "x", None, inaccessible=True))
    assert run(provider, mutations, tmp_path).results[0].outcome is Outcome.MISSING


def test_failed_verification_stops_subsequent_modifications(tmp_path: Path) -> None:
    provider, mutations = library(5)
    provider.ignore_writes = True
    report = run(provider, mutations, tmp_path)
    assert report.results[0].outcome is Outcome.VERIFICATION_FAILED
    assert {r.outcome for r in report.results[1:]} == {Outcome.SKIPPED_STOPPED}
    assert len(provider.write_calls) == 1
    assert report.stopped_reason is not None


def test_failed_verification_can_continue_when_asked(tmp_path: Path) -> None:
    provider, mutations = library(3)
    provider.ignore_writes = True
    report = run(provider, mutations, tmp_path, stop_on_failure=False)
    assert report.counts()[Outcome.VERIFICATION_FAILED] == 3


def test_mutation_error_stops_by_default(tmp_path: Path) -> None:
    provider, mutations = library(3)
    provider.write_failures.append(ProviderError("HTTP 500"))
    report = run(provider, mutations, tmp_path)
    assert report.results[0].outcome is Outcome.FAILED
    assert "HTTP 500" in report.results[0].message
    assert {r.outcome for r in report.results[1:]} == {Outcome.SKIPPED_STOPPED}
    events = [r["event"] for r in read_journal(tmp_path / "journal.jsonl") if "media_key" in r]
    assert events == ["intent", "mutation_error"]


def test_read_failure_is_reported(tmp_path: Path) -> None:
    provider, mutations = library(2)
    provider.read_failures.append(ProviderError("boom"))
    report = run(provider, mutations, tmp_path)
    assert report.results[0].outcome is Outcome.FAILED
    assert provider.write_calls == []


def test_journal_is_persisted_before_mutation(tmp_path: Path) -> None:
    provider, mutations = library(1)
    seen: list[list[str]] = []

    def check_journal(key: str, target: CaptureTime) -> None:
        # Read the file from disk at the moment the write happens.
        lines = (tmp_path / "journal.jsonl").read_text().splitlines()
        seen.append([json.loads(line)["event"] for line in lines])

    provider.on_write = check_journal
    run(provider, mutations, tmp_path)
    assert seen == [["run_start", "intent"]]


def test_journal_failure_prevents_mutation(tmp_path: Path) -> None:
    provider, mutations = library(2)

    class BrokenJournal(MutationJournal):
        def record(self, *args, **kwargs) -> None:
            raise OSError("disk full")

    journal = BrokenJournal(tmp_path / "j.jsonl", operation="apply", account="a")
    report = execute_mutations(mutations, provider, journal, ExecutionOptions(hot=True), now=NOW)
    assert provider.write_calls == []
    assert report.results[0].outcome is Outcome.FAILED
    assert report.stopped_reason is not None


@pytest.mark.parametrize(
    ("target", "problem"),
    [
        (CaptureTime(1_000, 0), "1990"),
        (CaptureTime(int(datetime(2030, 1, 1, tzinfo=UTC).timestamp() * 1000), 0), "future"),
        (CaptureTime(1_764_336_221_500, 3600), "whole second"),
        (CaptureTime(1_764_336_221_000, None), "offset"),
        (CaptureTime(1_764_336_221_000, 15 * 3600), "offset"),
    ],
)
def test_invalid_targets_are_rejected(target: CaptureTime, problem: str) -> None:
    message = validate_target(target, NOW)
    assert message is not None and problem in message


def test_invalid_target_is_never_written(tmp_path: Path) -> None:
    provider, mutations = library(1)
    bad = Mutation(
        "k0", "dedup-k0", mutations[0].filename, mutations[0].expected, CaptureTime(1, 0)
    )
    report = run(provider, [bad], tmp_path)
    assert report.results[0].outcome is Outcome.INVALID
    assert provider.write_calls == []
