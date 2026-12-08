"""Durable, append-only JSONL journal of remote mutations.

Every record is flushed and ``fsync``-ed before :meth:`MutationJournal.record` returns, and an
``intent`` record (containing the original capture time) is always written before the remote
write is attempted. After a crash, intents without a terminal record identify items whose remote
state is unknown; re-running ``apply`` or ``rollback`` resolves them by re-reading the remote
value.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google_photos_date_auditor.models import CaptureTime

if TYPE_CHECKING:
    from google_photos_date_auditor.executor import Mutation

logger = logging.getLogger(__name__)


class JournalError(RuntimeError):
    """The journal file is corrupt or unreadable."""


class JournalEvent(StrEnum):
    """Kinds of per-item journal records."""

    INTENT = "intent"
    APPLIED = "applied"
    ALREADY_APPLIED = "already_applied"
    CONFLICT = "conflict"
    MISSING = "missing"
    MUTATION_ERROR = "mutation_error"
    VERIFICATION_FAILED = "verification_failed"


#: Events that close an intent.
TERMINAL_EVENTS = frozenset(
    {JournalEvent.APPLIED, JournalEvent.MUTATION_ERROR, JournalEvent.VERIFICATION_FAILED}
)


def secure_file(path: Path) -> None:
    """Restrict a file to its owner where the platform supports POSIX permissions."""
    try:
        path.chmod(0o600)
    except OSError as exc:  # e.g. some Windows/network filesystems
        logger.debug("could not restrict permissions of %s: %s", path, exc)


class MutationJournal:
    """Thread-safe writer for one run's journal records.

    Args:
        path: Journal file; appended to, created with owner-only permissions.
        operation: ``"apply"`` or ``"rollback"``.
        account: Account the run modifies.
        run_id: Run identifier; a random one is generated when omitted.

    Raises:
        OSError: If the file cannot be opened or the header cannot be persisted.
    """

    def __init__(self, path: Path, operation: str, account: str, run_id: str | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.operation = operation
        self.account = account
        self.run_id = run_id or uuid.uuid4().hex
        self._lock = threading.Lock()
        torn = path.exists() and path.stat().st_size > 0 and not path.read_bytes().endswith(b"\n")
        self._file = path.open("a", encoding="utf-8")
        secure_file(path)
        if torn:
            # A previous run crashed mid-record; terminate that line so ours stay parseable.
            self._file.write("\n")
        self._write(
            {
                "event": "run_start",
                "run_id": self.run_id,
                "operation": operation,
                "account": account,
                "time": _now(),
            }
        )

    def _write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._file.write(line + "\n")
            self._file.flush()
            os.fsync(self._file.fileno())

    def record(
        self,
        event: JournalEvent,
        mutation: Mutation,
        *,
        observed: CaptureTime | None = None,
        message: str | None = None,
    ) -> None:
        """Durably append one per-item record.

        Raises:
            OSError: If the record could not be persisted. Callers must not mutate in that case.
        """
        self._write(
            {
                "event": event.value,
                "run_id": self.run_id,
                "operation": self.operation,
                "time": _now(),
                "media_key": mutation.media_key,
                "dedup_key": mutation.dedup_key,
                "filename": mutation.filename,
                "expected": mutation.expected.to_dict(),
                "target": mutation.target.to_dict(),
                "observed": observed.to_dict() if observed else None,
                "message": message,
            }
        )

    def close(self) -> None:
        """Close the file."""
        with self._lock:
            if not self._file.closed:
                self._file.close()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def read_journal(path: Path) -> list[dict[str, Any]]:
    """Read all records.

    An incomplete record left by a crash (the last line of the file, or the last line before the
    next run's ``run_start``) is ignored with a warning; any other invalid line raises.

    Raises:
        JournalError: If the file is missing or a non-final line is not valid JSON.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise JournalError(f"cannot read journal {path}: {exc}") from exc
    records: list[dict[str, Any]] = []
    torn: int | None = None
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            if torn is not None:
                raise JournalError(f"{path}:{torn}: invalid journal record") from exc
            torn = number
            continue
        if not isinstance(record, dict):
            raise JournalError(f"{path}:{number}: journal record is not an object")
        if torn is not None:
            # A crash leaves at most one incomplete record, at the end of a run.
            if record.get("event") != "run_start":
                raise JournalError(f"{path}:{torn}: invalid journal record inside a run")
            logger.warning("ignoring incomplete record at %s:%d (interrupted run)", path, torn)
            torn = None
        records.append(record)
    if torn is not None:
        logger.warning("ignoring incomplete last record at %s:%d", path, torn)
    return records


def in_doubt(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Intent records with no terminal record in the same run: remote state unknown."""
    open_intents: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        key = (str(record.get("run_id")), str(record.get("media_key")))
        event = record.get("event")
        if event == JournalEvent.INTENT:
            open_intents[key] = record
        elif event in TERMINAL_EVENTS:
            open_intents.pop(key, None)
    return list(open_intents.values())
