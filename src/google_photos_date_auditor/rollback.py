"""Turn a mutation journal back into mutations that restore original capture times.

Rollback goes through the same guarded executor as ``apply``: a restore is only written when the
remote value still equals the value this tool wrote, so later manual edits are never overwritten.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from google_photos_date_auditor.executor import Mutation
from google_photos_date_auditor.journal import JournalError, JournalEvent
from google_photos_date_auditor.models import CaptureTime


def rollback_mutations(records: Iterable[dict[str, Any]]) -> list[Mutation]:
    """Build restore mutations from journal records.

    Every item with at least one ``intent`` is included, whether or not the write was confirmed,
    because an interrupted write may have succeeded. Per item, consecutive intents are chained
    while each one's original equals the previous one's target; the restore goes back to the
    original of the *last* unbroken chain, so a manual edit made between two runs is kept.

    The update endpoint only takes whole seconds and needs an offset, so a target with
    milliseconds is rounded down (the exact original still counts as restored) and a missing
    offset is replaced by the offset this tool wrote. Values observed after a failed
    verification may also be overwritten by the restore.

    Returns:
        Mutations in order of first appearance in the journal.

    Raises:
        JournalError: If an intent record lacks required fields.
    """
    chains: dict[str, list[dict[str, Any]]] = {}
    observed: dict[str, list[CaptureTime]] = {}
    try:
        for record in records:
            event = record.get("event")
            key = record.get("media_key")
            if event == JournalEvent.VERIFICATION_FAILED and isinstance(key, str):
                if record.get("observed"):
                    observed.setdefault(key, []).append(CaptureTime.from_dict(record["observed"]))
                continue
            if event != JournalEvent.INTENT:
                continue
            if not isinstance(key, str):
                raise JournalError(f"intent record without media_key: {record}")
            chain = chains.setdefault(key, [])
            if chain and _capture(chain[-1], "target") != _capture(record, "expected"):
                chain.clear()  # the remote was changed outside this tool in between
            chain.append(record)
        mutations = []
        for key, chain in chains.items():
            original = _capture(chain[0], "expected")
            written = _capture(chain[-1], "target")
            offset = original.offset_seconds
            if offset is None:
                offset = written.offset_seconds
            target = CaptureTime(original.timestamp_ms - original.timestamp_ms % 1000, offset)
            mutations.append(
                Mutation(
                    media_key=key,
                    dedup_key=str(chain[-1]["dedup_key"]),
                    filename=str(chain[-1]["filename"]),
                    expected=written,
                    target=target,
                    also_expected=tuple(observed.get(key, ())),
                    also_done=(original,) if original != target else (),
                )
            )
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, JournalError):
            raise
        raise JournalError(f"malformed journal record: {exc}") from exc
    return mutations


def _capture(record: dict[str, Any], field: str) -> CaptureTime:
    value = record[field]
    if not isinstance(value, dict):
        raise JournalError(f"journal field {field!r} must be an object")
    return CaptureTime.from_dict(value)


def default_rollback_journal(journal: Path) -> Path:
    """Where rollback journals its own writes: next to the journal being rolled back."""
    return journal.with_name(f"{journal.stem}.rollback.jsonl")
