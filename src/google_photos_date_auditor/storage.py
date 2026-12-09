"""SQLite cache for library metadata, enumeration progress and audit results.

The cache makes scans resumable (each listing page and its continuation cursor are committed in
one transaction) and lets ``scan --offline`` reprocess everything without network access. It is
only ever used from the main thread; workers receive plain data.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

from google_photos_date_auditor.journal import secure_file
from google_photos_date_auditor.models import (
    AuditResult,
    CaptureTime,
    Category,
    ItemDetails,
    LibraryItem,
    MediaRecord,
)
from google_photos_date_auditor.providers.base import PageCursor

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scans (
    scan_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    account TEXT NOT NULL,
    provider TEXT NOT NULL,
    from_ms INTEGER,
    to_ms INTEGER,
    max_images INTEGER,
    cursor_page_id TEXT,
    cursor_before_ms INTEGER,
    cursor_set INTEGER NOT NULL DEFAULT 0,
    enumeration_complete INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS items (
    media_key TEXT PRIMARY KEY,
    dedup_key TEXT,
    timestamp_ms INTEGER,
    offset_s INTEGER,
    is_archived INTEGER NOT NULL,
    is_video INTEGER NOT NULL,
    is_owned INTEGER NOT NULL,
    filename TEXT,
    details_status TEXT NOT NULL,
    scan_id INTEGER NOT NULL,
    zone TEXT
);
CREATE INDEX IF NOT EXISTS items_scan ON items (scan_id, is_video, details_status, media_key);
CREATE TABLE IF NOT EXISTS results (
    scan_id INTEGER NOT NULL,
    media_key TEXT NOT NULL,
    category TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (scan_id, media_key)
);
CREATE INDEX IF NOT EXISTS results_category ON results (scan_id, category);
"""


class StorageError(RuntimeError):
    """The cache file is unusable (e.g. written by a newer version)."""


@dataclass(frozen=True, slots=True)
class ScanScope:
    """Which part of the library a scan covers.

    Attributes:
        from_ms: Inclusive lower bound on capture time (epoch ms), or ``None``.
        to_ms: Exclusive upper bound on capture time (epoch ms), or ``None``.
        max_images: Stop enumeration after this many images, or ``None``.
    """

    from_ms: int | None = None
    to_ms: int | None = None
    max_images: int | None = None

    def contains(self, capture: CaptureTime | None) -> bool:
        """Whether an item with this capture time is in scope (unknown times are in scope)."""
        if capture is None:
            return self.from_ms is None and self.to_ms is None
        if self.from_ms is not None and capture.timestamp_ms < self.from_ms:
            return False
        return not (self.to_ms is not None and capture.timestamp_ms >= self.to_ms)


@dataclass(frozen=True, slots=True)
class ScanState:
    """Persisted state of one scan.

    Attributes:
        scan_id: Identifier.
        started_at: ISO 8601 UTC start time.
        account: Account the scan ran against.
        provider: Provider name.
        scope: Scan scope.
        cursor: Where enumeration continues, ``None`` before the first page or when complete.
        enumeration_complete: Whether the listing reached its end.
    """

    scan_id: int
    started_at: str
    account: str
    provider: str
    scope: ScanScope
    cursor: PageCursor | None
    enumeration_complete: bool


class MetadataStore:
    """Connection to the metadata cache. Use as a context manager.

    Args:
        path: Database file; parent directories are created.

    Raises:
        StorageError: If the file was created by a newer schema version.
    """

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = sqlite3.connect(path)
        secure_file(path)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        version = self.get_meta("schema_version")
        if version is None:
            self.set_meta("schema_version", str(SCHEMA_VERSION))
        elif int(version) == 1:
            # Version 2 adds each item's zone; old rows get it when the library is listed again.
            with self._db:
                self._db.execute("ALTER TABLE items ADD COLUMN zone TEXT")
            self.set_meta("schema_version", str(SCHEMA_VERSION))
        elif int(version) > SCHEMA_VERSION:
            self._db.close()
            raise StorageError(
                f"{path} uses schema version {version}, newer than supported {SCHEMA_VERSION}; "
                "upgrade google-photos-date-auditor or use another --output-dir"
            )

    def __enter__(self) -> MetadataStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the connection; uncommitted work is rolled back."""
        self._db.close()

    def get_meta(self, key: str) -> str | None:
        """Read a metadata value."""
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def set_meta(self, key: str, value: str) -> None:
        """Write a metadata value (committed)."""
        with self._db:
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def start_scan(self, scope: ScanScope, account: str, provider: str) -> ScanState:
        """Begin a new scan; earlier scans' items stay cached but are no longer current."""
        started = datetime.now(UTC).isoformat(timespec="seconds")
        with self._db:
            cursor = self._db.execute(
                "INSERT INTO scans (started_at, account, provider, from_ms, to_ms, max_images) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (started, account, provider, scope.from_ms, scope.to_ms, scope.max_images),
            )
        scan_id = cursor.lastrowid
        assert scan_id is not None  # INSERT into an AUTOINCREMENT table always yields a rowid
        return ScanState(scan_id, started, account, provider, scope, None, False)

    def latest_scan(self) -> ScanState | None:
        """The most recently started scan, or ``None``."""
        row = self._db.execute(
            "SELECT scan_id, started_at, account, provider, from_ms, to_ms, max_images, "
            "cursor_page_id, cursor_before_ms, cursor_set, enumeration_complete "
            "FROM scans ORDER BY scan_id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        cursor = PageCursor(row[7], row[8]) if row[9] else None
        return ScanState(
            scan_id=row[0],
            started_at=row[1],
            account=row[2],
            provider=row[3],
            scope=ScanScope(row[4], row[5], row[6]),
            cursor=cursor,
            enumeration_complete=bool(row[10]),
        )

    def record_page(
        self,
        scan_id: int,
        items: Iterable[LibraryItem],
        next_cursor: PageCursor | None,
        complete: bool,
    ) -> None:
        """Store one listing page and the cursor after it, atomically.

        Items already cached keep their fetched filename unless their capture time changed.
        """
        rows = [
            (
                i.media_key,
                i.dedup_key,
                i.capture.timestamp_ms if i.capture else None,
                i.capture.offset_seconds if i.capture else None,
                int(i.is_archived),
                int(i.is_video),
                int(i.is_owned),
                scan_id,
                i.zone,
            )
            for i in items
        ]
        with self._db:
            self._db.executemany(
                "INSERT INTO items (media_key, dedup_key, timestamp_ms, offset_s, is_archived, "
                "is_video, is_owned, scan_id, zone, details_status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending') "
                "ON CONFLICT(media_key) DO UPDATE SET "
                "details_status = CASE WHEN items.details_status = 'ok' "
                "  AND items.timestamp_ms IS excluded.timestamp_ms "
                "  AND items.offset_s IS excluded.offset_s THEN 'ok' ELSE 'pending' END, "
                "dedup_key = excluded.dedup_key, timestamp_ms = excluded.timestamp_ms, "
                "offset_s = excluded.offset_s, is_archived = excluded.is_archived, "
                "is_video = excluded.is_video, is_owned = excluded.is_owned, "
                "scan_id = excluded.scan_id, zone = excluded.zone",
                rows,
            )
            self._db.execute(
                "UPDATE scans SET cursor_page_id = ?, cursor_before_ms = ?, cursor_set = ?, "
                "enumeration_complete = ? WHERE scan_id = ?",
                (
                    next_cursor.page_id if next_cursor else None,
                    next_cursor.before_ms if next_cursor else None,
                    int(next_cursor is not None),
                    int(complete),
                    scan_id,
                ),
            )

    def count_images(self, scan_id: int) -> int:
        """Distinct images (not videos) seen by this scan."""
        row = self._db.execute(
            "SELECT COUNT(*) FROM items WHERE scan_id = ? AND is_video = 0", (scan_id,)
        ).fetchone()
        return int(row[0])

    def counts(self, scan_id: int) -> dict[str, int]:
        """Image, video, archived-image and not-owned-image counts for this scan."""
        row = self._db.execute(
            "SELECT SUM(is_video = 0), SUM(is_video = 1), SUM(is_video = 0 AND is_archived = 1), "
            "SUM(is_video = 0 AND is_owned = 0) FROM items WHERE scan_id = ?",
            (scan_id,),
        ).fetchone()
        keys = ("images", "videos", "archived", "not_owned")
        return {key: int(value or 0) for key, value in zip(keys, row, strict=True)}

    def count_without_zone(self, scan_id: int) -> int:
        """Images (not videos) of this scan with no zone of their own (no usable location)."""
        row = self._db.execute(
            "SELECT COUNT(*) FROM items WHERE scan_id = ? AND is_video = 0 AND zone IS NULL",
            (scan_id,),
        ).fetchone()
        return int(row[0])

    def pending_detail_keys(self, scan_id: int, after: str | None, limit: int) -> list[str]:
        """Up to ``limit`` image keys needing details, ordered, strictly after ``after``."""
        rows = self._db.execute(
            "SELECT media_key FROM items WHERE scan_id = ? AND is_video = 0 "
            "AND details_status = 'pending' AND media_key > ? ORDER BY media_key LIMIT ?",
            (scan_id, after or "", limit),
        ).fetchall()
        return [str(row[0]) for row in rows]

    def save_details(self, requested: Sequence[str], details: dict[str, ItemDetails]) -> None:
        """Store fetched details; requested keys absent from ``details`` are marked missing."""
        ok_rows = []
        missing_rows = []
        for key in requested:
            found = details.get(key)
            if found is None:
                missing_rows.append((key,))
                continue
            capture = found.capture
            ok_rows.append(
                (
                    found.filename,
                    capture.timestamp_ms if capture else None,
                    capture.offset_seconds if capture else None,
                    key,
                )
            )
        with self._db:
            self._db.executemany(
                "UPDATE items SET filename = ?, timestamp_ms = ?, offset_s = ?, "
                "details_status = 'ok' WHERE media_key = ?",
                ok_rows,
            )
            self._db.executemany(
                "UPDATE items SET filename = NULL, details_status = 'missing' WHERE media_key = ?",
                missing_rows,
            )

    def detail_counts(self, scan_id: int) -> dict[str, int]:
        """Images by detail status: ``ok``, ``missing`` and ``pending``."""
        counts = {"ok": 0, "missing": 0, "pending": 0}
        for status, count in self._db.execute(
            "SELECT details_status, COUNT(*) FROM items WHERE scan_id = ? AND is_video = 0 "
            "GROUP BY details_status",
            (scan_id,),
        ):
            counts[str(status)] = int(count)
        return counts

    def iter_records(
        self, scan_id: int, url_for: Callable[[str], str], chunk_size: int
    ) -> Iterator[list[MediaRecord]]:
        """Yield the scan's images as records, ``chunk_size`` at a time, ordered by key."""
        after = ""
        while True:
            rows = self._db.execute(
                "SELECT media_key, dedup_key, filename, timestamp_ms, offset_s, is_archived, "
                "is_owned, zone FROM items WHERE scan_id = ? AND is_video = 0 AND media_key > ? "
                "ORDER BY media_key LIMIT ?",
                (scan_id, after, chunk_size),
            ).fetchall()
            if not rows:
                return
            yield [
                MediaRecord(
                    media_key=row[0],
                    dedup_key=row[1],
                    filename=row[2],
                    capture=None if row[3] is None else CaptureTime(row[3], row[4]),
                    url=url_for(row[0]),
                    is_archived=bool(row[5]),
                    is_owned=bool(row[6]),
                    zone=row[7],
                )
                for row in rows
            ]
            after = rows[-1][0]

    def replace_results(self, scan_id: int, results: Iterable[AuditResult]) -> None:
        """Delete this scan's stored results, then store ``results``."""
        with self._db:
            self._db.execute("DELETE FROM results WHERE scan_id = ?", (scan_id,))
        self.save_results(scan_id, results)

    def save_results(self, scan_id: int, results: Iterable[AuditResult]) -> None:
        """Insert or replace results for this scan (committed)."""
        rows = [
            (scan_id, r.media_key, r.category.value, json.dumps(r.to_dict(), sort_keys=True))
            for r in results
        ]
        with self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO results (scan_id, media_key, category, data) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )

    def iter_results(
        self, scan_id: int, categories: Collection[Category] | None = None, chunk_size: int = 2000
    ) -> Iterator[AuditResult]:
        """Stream stored results ordered by media key, optionally filtered by category."""
        wanted = None if categories is None else {c.value for c in categories}
        after = ""
        while True:
            rows = self._db.execute(
                "SELECT media_key, category, data FROM results WHERE scan_id = ? "
                "AND media_key > ? ORDER BY media_key LIMIT ?",
                (scan_id, after, chunk_size),
            ).fetchall()
            if not rows:
                return
            for _key, category, data in rows:
                if wanted is None or category in wanted:
                    yield AuditResult.from_dict(json.loads(data))
            after = rows[-1][0]

    def category_counts(self, scan_id: int) -> dict[str, int]:
        """Number of stored results per category value."""
        return {
            str(category): int(count)
            for category, count in self._db.execute(
                "SELECT category, COUNT(*) FROM results WHERE scan_id = ? GROUP BY category",
                (scan_id,),
            )
        }
