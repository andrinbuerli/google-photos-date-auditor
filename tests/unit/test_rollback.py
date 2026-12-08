from datetime import UTC, datetime
from pathlib import Path

import pytest

from google_photos_date_auditor.executor import (
    ExecutionOptions,
    Mutation,
    Outcome,
    execute_mutations,
)
from google_photos_date_auditor.journal import (
    JournalError,
    JournalEvent,
    MutationJournal,
    in_doubt,
    read_journal,
)
from google_photos_date_auditor.providers.mock import MockItem, MockPhotosProvider
from google_photos_date_auditor.rollback import default_rollback_journal, rollback_mutations
from tests.conftest import zurich

NOW = datetime(2026, 12, 8, tzinfo=UTC)
ORIGINAL = zurich(2026, 11, 1, 12, 0, 0)
WRITTEN = zurich(2026, 11, 10, 12, 0, 0)


def setup(tmp_path: Path) -> tuple[MockPhotosProvider, Path]:
    provider = MockPhotosProvider([MockItem("a", "IMG_20261110_120000.jpg", ORIGINAL)])
    journal_path = tmp_path / "mutation_journal.jsonl"
    mutation = Mutation("a", "dedup-a", "IMG_20261110_120000.jpg", ORIGINAL, WRITTEN)
    journal = MutationJournal(journal_path, "apply", provider.account)
    execute_mutations([mutation], provider, journal, ExecutionOptions(hot=True), now=NOW)
    journal.close()
    assert provider.item("a").capture == WRITTEN
    return provider, journal_path


def test_rollback_restores_original(tmp_path: Path) -> None:
    provider, journal_path = setup(tmp_path)
    mutations = rollback_mutations(read_journal(journal_path))
    assert mutations == [Mutation("a", "dedup-a", "IMG_20261110_120000.jpg", WRITTEN, ORIGINAL)]
    rb = MutationJournal(default_rollback_journal(journal_path), "rollback", provider.account)
    report = execute_mutations(mutations, provider, rb, ExecutionOptions(hot=True), now=NOW)
    rb.close()
    assert report.results[0].outcome is Outcome.APPLIED
    assert provider.item("a").capture == ORIGINAL


def test_rollback_dry_run_by_default_does_not_write(tmp_path: Path) -> None:
    provider, journal_path = setup(tmp_path)
    writes_before = len(provider.write_calls)
    mutations = rollback_mutations(read_journal(journal_path))
    report = execute_mutations(mutations, provider, None, ExecutionOptions(), now=NOW)
    assert report.results[0].outcome is Outcome.WOULD_APPLY
    assert len(provider.write_calls) == writes_before
    assert provider.item("a").capture == WRITTEN


def test_rollback_refuses_when_remote_changed_after_tool_wrote(tmp_path: Path) -> None:
    provider, journal_path = setup(tmp_path)
    manual = zurich(2026, 11, 15, 8, 0, 0)
    provider.set_item(MockItem("a", "IMG_20261110_120000.jpg", manual))
    mutations = rollback_mutations(read_journal(journal_path))
    rb = MutationJournal(tmp_path / "rb.jsonl", "rollback", provider.account)
    report = execute_mutations(mutations, provider, rb, ExecutionOptions(hot=True), now=NOW)
    rb.close()
    assert report.results[0].outcome is Outcome.CONFLICT
    assert provider.item("a").capture == manual


def test_rollback_of_already_restored_item_is_noop(tmp_path: Path) -> None:
    provider, journal_path = setup(tmp_path)
    provider.set_item(MockItem("a", "IMG_20261110_120000.jpg", ORIGINAL))
    mutations = rollback_mutations(read_journal(journal_path))
    report = execute_mutations(mutations, provider, None, ExecutionOptions(), now=NOW)
    assert report.results[0].outcome is Outcome.ALREADY_APPLIED


def test_rollback_chains_multiple_runs_to_first_original(tmp_path: Path) -> None:
    path = tmp_path / "j.jsonl"
    later = zurich(2026, 11, 20, 12, 0, 0)
    journal = MutationJournal(path, "apply", "acct")
    journal.record(JournalEvent.INTENT, Mutation("a", "d", "f", ORIGINAL, WRITTEN))
    journal.record(JournalEvent.APPLIED, Mutation("a", "d", "f", ORIGINAL, WRITTEN))
    journal.record(JournalEvent.INTENT, Mutation("a", "d", "f", WRITTEN, later))
    journal.close()
    (mutation,) = rollback_mutations(read_journal(path))
    assert mutation.expected == later
    assert mutation.target == ORIGINAL


def test_in_doubt_detects_interrupted_writes(tmp_path: Path) -> None:
    path = tmp_path / "j.jsonl"
    journal = MutationJournal(path, "apply", "acct")
    done = Mutation("a", "d", "f", ORIGINAL, WRITTEN)
    pending = Mutation("b", "d", "f", ORIGINAL, WRITTEN)
    journal.record(JournalEvent.INTENT, done)
    journal.record(JournalEvent.APPLIED, done)
    journal.record(JournalEvent.INTENT, pending)
    journal.close()
    records = read_journal(path)
    assert [r["media_key"] for r in in_doubt(records)] == ["b"]
    # Interrupted items are still rolled back (the write may have landed).
    assert {m.media_key for m in rollback_mutations(records)} == {"a", "b"}


def test_reapply_resolves_in_doubt_item(tmp_path: Path) -> None:
    # Simulate a crash after the remote write but before the "applied" record.
    provider = MockPhotosProvider([MockItem("a", "IMG.jpg", WRITTEN)])
    mutation = Mutation("a", "dedup-a", "IMG.jpg", ORIGINAL, WRITTEN)
    journal = MutationJournal(tmp_path / "j.jsonl", "apply", "acct")
    report = execute_mutations([mutation], provider, journal, ExecutionOptions(hot=True), now=NOW)
    journal.close()
    assert report.results[0].outcome is Outcome.ALREADY_APPLIED
    assert provider.write_calls == []


def test_torn_last_line_is_tolerated(tmp_path: Path) -> None:
    path = tmp_path / "j.jsonl"
    journal = MutationJournal(path, "apply", "acct")
    journal.record(JournalEvent.INTENT, Mutation("a", "d", "f", ORIGINAL, WRITTEN))
    journal.close()
    with path.open("a") as handle:
        handle.write('{"event": "appl')
    assert len(read_journal(path)) == 2


def test_corrupt_middle_line_raises(tmp_path: Path) -> None:
    path = tmp_path / "j.jsonl"
    path.write_text('{"event": "run_start"}\nnot json\n{"event": "x"}\n')
    with pytest.raises(JournalError):
        read_journal(path)


def test_missing_journal_raises(tmp_path: Path) -> None:
    with pytest.raises(JournalError):
        read_journal(tmp_path / "nope.jsonl")


def test_malformed_intent_raises() -> None:
    with pytest.raises(JournalError):
        rollback_mutations([{"event": "intent", "media_key": "a"}])


@pytest.mark.skipif(not hasattr(__import__("os"), "geteuid"), reason="POSIX permissions only")
def test_journal_is_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "j.jsonl"
    MutationJournal(path, "apply", "acct").close()
    assert path.stat().st_mode & 0o777 == 0o600
