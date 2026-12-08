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
    because an interrupted write may have succeeded. For an item changed several times, the
    restore target is the original value of its first intent and the expected current value is the
    target of its last intent.

    Returns:
        Mutations in order of first appearance in the journal.

    Raises:
        JournalError: If an intent record lacks required fields.
    """
    first: dict[str, dict[str, Any]] = {}
    last: dict[str, dict[str, Any]] = {}
    for record in records:
        if record.get("event") != JournalEvent.INTENT:
            continue
        key = record.get("media_key")
        if not isinstance(key, str):
            raise JournalError(f"intent record without media_key: {record}")
        first.setdefault(key, record)
        last[key] = record
    mutations = []
    for key, original in first.items():
        latest = last[key]
        try:
            mutations.append(
                Mutation(
                    media_key=key,
                    dedup_key=str(latest["dedup_key"]),
                    filename=str(latest["filename"]),
                    expected=CaptureTime.from_dict(latest["target"]),
                    target=CaptureTime.from_dict(original["expected"]),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise JournalError(f"malformed intent record for {key}: {exc}") from exc
    return mutations


def default_rollback_journal(journal: Path) -> Path:
    """Where rollback journals its own writes: next to the journal being rolled back."""
    return journal.with_name(f"{journal.stem}.rollback.jsonl")
