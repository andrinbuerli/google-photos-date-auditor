"""Guarded execution of capture-time changes (used by ``apply``, ``scan --hot`` and ``rollback``).

For every mutation the executor:

1. re-reads the remote item and skips it unless its capture time and filename still equal the
   values the change was planned against (a stale plan can never overwrite newer metadata);
2. validates the target capture time;
3. in DRY RUN mode stops here and reports ``would_apply``;
4. reserves one slot of the ``max_changes`` budget (atomic, so concurrency cannot exceed it);
5. durably journals an ``intent`` with the original value;
6. writes the new capture time;
7. re-reads the item and verifies the change, journaling the outcome.

Unexpected write errors and failed verifications stop all further writes by default.
"""

from __future__ import annotations

import logging
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from google_photos_date_auditor.journal import JournalEvent, MutationJournal
from google_photos_date_auditor.models import CaptureTime, ItemDetails
from google_photos_date_auditor.providers.base import PhotosProvider

logger = logging.getLogger(__name__)

EARLIEST_TARGET = datetime(1990, 1, 1, tzinfo=UTC)
MAX_OFFSET_SECONDS = 14 * 3600


@dataclass(frozen=True, slots=True)
class Mutation:
    """One capture-time change.

    Attributes:
        media_key: Item identifier.
        dedup_key: Identifier for the update endpoint.
        filename: Filename the change was planned for; a different remote filename is a conflict.
        expected: Capture time the remote item must currently have.
        target: Capture time to write.
        also_expected: Other current values that may be overwritten (rollback: a value observed
            after a failed verification).
        also_done: Other current values that count as already done (rollback: the exact
            original when ``target`` had to be rounded to whole seconds).
    """

    media_key: str
    dedup_key: str
    filename: str
    expected: CaptureTime
    target: CaptureTime
    also_expected: tuple[CaptureTime, ...] = ()
    also_done: tuple[CaptureTime, ...] = ()


class Outcome(StrEnum):
    """Result of one mutation attempt."""

    APPLIED = "applied"
    ALREADY_APPLIED = "already_applied"
    WOULD_APPLY = "would_apply"
    CONFLICT = "conflict"
    MISSING = "missing"
    INVALID = "invalid_target"
    FAILED = "failed"
    VERIFICATION_FAILED = "verification_failed"
    SKIPPED_LIMIT = "skipped_max_changes"
    SKIPPED_STOPPED = "skipped_after_stop"


#: Outcomes that stop further writes when ``stop_on_failure`` is set.
STOPPING_OUTCOMES = frozenset({Outcome.FAILED, Outcome.VERIFICATION_FAILED})


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Outcome for one mutation.

    Attributes:
        mutation: The mutation.
        outcome: What happened.
        message: Human-readable detail.
        observed: Remote capture time observed before (conflicts) or after (verification) writing.
    """

    mutation: Mutation
    outcome: Outcome
    message: str = ""
    observed: CaptureTime | None = None


@dataclass(slots=True)
class ExecutionReport:
    """All results of one execution, in input order.

    Attributes:
        results: One entry per mutation.
        stopped_reason: Why writing stopped early, if it did.
    """

    results: list[ExecutionResult] = field(default_factory=list)
    stopped_reason: str | None = None

    def counts(self) -> Counter[Outcome]:
        """Number of results per outcome (missing outcomes count 0)."""
        return Counter(result.outcome for result in self.results)


@dataclass(frozen=True, slots=True)
class ExecutionOptions:
    """Execution switches.

    Attributes:
        hot: Actually write. ``False`` (DRY RUN) never calls the write endpoint.
        max_changes: Maximum write attempts, or ``None`` for no limit.
        num_write_workers: Concurrent writers (>= 1); 1 keeps writes sequential.
        stop_on_failure: Stop all further writes after a write error or failed verification.
    """

    hot: bool = False
    max_changes: int | None = None
    num_write_workers: int = 1
    stop_on_failure: bool = True

    def __post_init__(self) -> None:
        if self.num_write_workers < 1:
            raise ValueError("num_write_workers must be >= 1")
        if self.max_changes is not None and self.max_changes < 0:
            raise ValueError("max_changes must be >= 0")


class _Budget:
    """Thread-safe counter of remaining write attempts."""

    def __init__(self, limit: int | None) -> None:
        self._remaining = limit
        self._lock = threading.Lock()

    def try_acquire(self) -> bool:
        with self._lock:
            if self._remaining is None:
                return True
            if self._remaining <= 0:
                return False
            self._remaining -= 1
            return True


def validate_target(target: CaptureTime, now: datetime) -> str | None:
    """Check a capture time is safe to write.

    Returns:
        ``None`` if valid, else a reason: before 1990, more than a day in the future, not a whole
        second, missing offset, or offset beyond ±14 hours.
    """
    if target.offset_seconds is None:
        return "target has no UTC offset"
    if abs(target.offset_seconds) > MAX_OFFSET_SECONDS:
        return f"target offset {target.offset_seconds}s is beyond ±14 hours"
    if target.timestamp_ms % 1000:
        return "target is not a whole second (the update endpoint takes seconds)"
    if target.utc < EARLIEST_TARGET:
        return f"target {target.isoformat()} is before 1990"
    if target.utc > now + timedelta(days=1):
        return f"target {target.isoformat()} is in the future"
    return None


def execute_mutations(
    mutations: Sequence[Mutation],
    provider: PhotosProvider,
    journal: MutationJournal | None,
    options: ExecutionOptions,
    *,
    now: datetime | None = None,
    on_result: Callable[[ExecutionResult], object] | None = None,
) -> ExecutionReport:
    """Execute mutations with the safeguards described in the module docstring.

    Args:
        mutations: Changes to make, in order.
        provider: Backend; wrap in :class:`~.providers.ReadOnlyProvider` for dry runs.
        journal: Journal for HOT mode; ignored in DRY RUN.
        options: Execution switches.
        now: Reference "now" for target validation (defaults to the current time).
        on_result: Called once per finished mutation (e.g. to advance a progress bar).

    Returns:
        A report with one result per mutation in input order.

    Raises:
        ValueError: If HOT mode is requested without a journal.
        KeyboardInterrupt: Re-raised after in-flight writes finish and are journaled.
    """
    if options.hot and journal is None:
        raise ValueError("HOT mode requires a mutation journal")
    reference = now or datetime.now(UTC)
    budget = _Budget(options.max_changes)
    stop = threading.Event()
    report = ExecutionReport()
    reason_lock = threading.Lock()

    def request_stop(reason: str) -> None:
        with reason_lock:
            if report.stopped_reason is None:
                report.stopped_reason = reason
        stop.set()

    def task(mutation: Mutation) -> ExecutionResult:
        result = _execute_one(mutation, provider, journal, options, budget, stop, reference)
        if options.stop_on_failure and result.outcome in STOPPING_OUTCOMES:
            request_stop(f"{result.outcome.value} for {mutation.media_key}: {result.message}")
        if on_result is not None:
            on_result(result)
        return result

    with ThreadPoolExecutor(max_workers=options.num_write_workers) as pool:
        futures: list[Future[ExecutionResult]] = [pool.submit(task, m) for m in mutations]
        try:
            report.results = [future.result() for future in futures]
        except KeyboardInterrupt:
            request_stop("interrupted by user")
            pool.shutdown(wait=True, cancel_futures=True)
            raise
    return report


def _execute_one(
    mutation: Mutation,
    provider: PhotosProvider,
    journal: MutationJournal | None,
    options: ExecutionOptions,
    budget: _Budget,
    stop: threading.Event,
    now: datetime,
) -> ExecutionResult:
    if stop.is_set():
        return ExecutionResult(
            mutation, Outcome.SKIPPED_STOPPED, "an earlier failure stopped writes"
        )

    problem = validate_target(mutation.target, now)
    if problem:
        return ExecutionResult(mutation, Outcome.INVALID, problem)

    try:
        current = _read(provider, mutation.media_key)
    except Exception as exc:  # noqa: BLE001 - any read failure must be reported, not crash the run
        return ExecutionResult(mutation, Outcome.FAILED, f"could not read current metadata: {exc}")

    hot_journal = journal if options.hot else None
    if current is None or current.capture is None:
        result = ExecutionResult(mutation, Outcome.MISSING, "item no longer accessible")
        _note(hot_journal, JournalEvent.MISSING, result)
        return result
    if current.filename != mutation.filename:
        result = ExecutionResult(
            mutation,
            Outcome.CONFLICT,
            f"filename changed to {current.filename!r} since the audit",
            current.capture,
        )
        _note(hot_journal, JournalEvent.CONFLICT, result)
        return result
    if current.capture == mutation.target or current.capture in mutation.also_done:
        result = ExecutionResult(
            mutation,
            Outcome.ALREADY_APPLIED,
            "remote already has the target value",
            current.capture,
        )
        _note(hot_journal, JournalEvent.ALREADY_APPLIED, result)
        return result
    if current.capture != mutation.expected and current.capture not in mutation.also_expected:
        result = ExecutionResult(
            mutation,
            Outcome.CONFLICT,
            f"remote capture time is {current.capture.isoformat()}, expected "
            f"{mutation.expected.isoformat()}; it changed since the audit",
            current.capture,
        )
        _note(hot_journal, JournalEvent.CONFLICT, result)
        return result

    if not budget.try_acquire():
        return ExecutionResult(mutation, Outcome.SKIPPED_LIMIT, "--max-changes reached")
    if not options.hot:
        return ExecutionResult(mutation, Outcome.WOULD_APPLY, "DRY RUN: would write")
    assert journal is not None  # guaranteed by execute_mutations

    if stop.is_set():
        return ExecutionResult(
            mutation, Outcome.SKIPPED_STOPPED, "an earlier failure stopped writes"
        )
    try:
        journal.record(JournalEvent.INTENT, mutation, observed=current.capture)
    except OSError as exc:
        return ExecutionResult(
            mutation, Outcome.FAILED, f"could not persist recovery journal; not writing: {exc}"
        )

    try:
        provider.set_capture_time(mutation.media_key, mutation.dedup_key, mutation.target)
    except Exception as exc:  # noqa: BLE001 - every write failure is journaled and stops the run
        message = f"{type(exc).__name__}: {exc}"
        _record(journal, JournalEvent.MUTATION_ERROR, mutation, None, message)
        return ExecutionResult(mutation, Outcome.FAILED, message)

    try:
        after = _read(provider, mutation.media_key)
    except Exception as exc:  # noqa: BLE001 - verification read failures count as failed checks
        message = f"could not re-read metadata to verify: {exc}"
        _record(journal, JournalEvent.VERIFICATION_FAILED, mutation, None, message)
        return ExecutionResult(mutation, Outcome.VERIFICATION_FAILED, message)

    observed = after.capture if after else None
    if after is None or observed != mutation.target or after.filename != mutation.filename:
        shown = observed.isoformat() if observed else "nothing"
        message = f"after writing, remote shows {shown}, expected {mutation.target.isoformat()}"
        _record(journal, JournalEvent.VERIFICATION_FAILED, mutation, observed, message)
        return ExecutionResult(mutation, Outcome.VERIFICATION_FAILED, message, observed)

    _record(journal, JournalEvent.APPLIED, mutation, observed, None)
    return ExecutionResult(mutation, Outcome.APPLIED, "written and verified", observed)


def _read(provider: PhotosProvider, media_key: str) -> ItemDetails | None:
    return provider.get_details([media_key]).get(media_key)


def _record(
    journal: MutationJournal,
    event: JournalEvent,
    mutation: Mutation,
    observed: CaptureTime | None,
    message: str | None,
) -> None:
    try:
        journal.record(event, mutation, observed=observed, message=message)
    except OSError:
        logger.exception("could not journal %s for %s", event.value, mutation.media_key)


def _note(journal: MutationJournal | None, event: JournalEvent, result: ExecutionResult) -> None:
    if journal is not None:
        _record(journal, event, result.mutation, result.observed, result.message)
