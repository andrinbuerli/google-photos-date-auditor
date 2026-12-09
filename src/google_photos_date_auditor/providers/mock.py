"""In-memory provider for tests and offline demos. Never touches the network."""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from google_photos_date_auditor.geozone import zone_for_coordinates
from google_photos_date_auditor.models import CaptureTime, ItemDetails, LibraryItem
from google_photos_date_auditor.providers.base import (
    LibraryPage,
    MutationRejectedError,
    PageCursor,
    PhotosProvider,
    ProviderError,
)


@dataclass(frozen=True, slots=True)
class MockItem:
    """One simulated library item.

    Attributes:
        media_key: Unique identifier.
        filename: Filename returned by detail lookups (``None`` simulates a missing name).
        capture: Current capture time (``None`` simulates missing metadata).
        is_archived: Archived flag.
        is_video: Video flag.
        is_owned: Ownership flag.
        inaccessible: If true, detail lookups omit this item.
        dedup_key: Mutation identifier; defaults to ``"dedup-" + media_key``.
        coordinates: ``[latitude, longitude]`` of the photo, listed as its zone, or ``None``.
    """

    media_key: str
    filename: str | None
    capture: CaptureTime | None
    is_archived: bool = False
    is_video: bool = False
    is_owned: bool = True
    inaccessible: bool = False
    dedup_key: str | None = None
    coordinates: tuple[float, float] | None = None

    @property
    def effective_dedup_key(self) -> str:
        """The dedup key, defaulted from the media key."""
        return self.dedup_key or f"dedup-{self.media_key}"


class MockPhotosProvider(PhotosProvider):
    """Thread-safe in-memory library with failure injection.

    Listing is newest-first, ``page_size`` items per page, with page ids that are offsets.

    Args:
        items: Initial library content.
        page_size: Items per listing page.
        account: Account identity to report.
        duplicate_page_boundary: Repeat the last item of each page at the start of the next,
            to exercise de-duplication.

    Attributes:
        read_failures: Exceptions raised, in order, by the next read calls.
        write_failures: Exceptions raised, in order, by the next write calls.
        ignore_writes: If true, writes are acknowledged but not stored (verification fails).
        on_write: Callback invoked before each write is stored.
        write_calls: ``(media_key, dedup_key, target)`` for every write attempt.
        read_calls: Count of read calls.
    """

    def __init__(
        self,
        items: Sequence[MockItem] = (),
        *,
        page_size: int = 100,
        account: str = "mock@example.com",
        duplicate_page_boundary: bool = False,
    ) -> None:
        if page_size < 1:
            raise ValueError("page_size must be >= 1")
        self._lock = threading.Lock()
        self._items: dict[str, MockItem] = {}
        for item in items:
            if item.media_key in self._items:
                raise ValueError(f"duplicate media key {item.media_key!r}")
            self._items[item.media_key] = item
        self._page_size = page_size
        self._account = account
        self._duplicate_page_boundary = duplicate_page_boundary
        self.read_failures: deque[Exception] = deque()
        self.write_failures: deque[Exception] = deque()
        self.ignore_writes = False
        self.on_write: Callable[[str, CaptureTime], None] | None = None
        self.write_calls: list[tuple[str, str, CaptureTime]] = []
        self.read_calls = 0
        self.persist_path: Path | None = None

    @property
    def name(self) -> str:
        """See :meth:`PhotosProvider.name`."""
        return "mock"

    @property
    def account(self) -> str:
        """See :meth:`PhotosProvider.account`."""
        return self._account

    def item(self, media_key: str) -> MockItem:
        """Current state of one item (test helper)."""
        with self._lock:
            return self._items[media_key]

    def set_item(self, item: MockItem) -> None:
        """Replace or add an item (test helper, e.g. to simulate concurrent edits)."""
        with self._lock:
            self._items[item.media_key] = item

    def _read(self) -> None:
        with self._lock:
            self.read_calls += 1
            if self.read_failures:
                raise self.read_failures.popleft()

    def _sorted(self) -> list[MockItem]:
        def key(item: MockItem) -> tuple[int, str]:
            ts = item.capture.timestamp_ms if item.capture else -(2**62)
            return (-ts, item.media_key)

        return sorted(self._items.values(), key=key)

    def list_library_page(self, cursor: PageCursor) -> LibraryPage:
        """See :meth:`PhotosProvider.list_library_page`."""
        self._read()
        with self._lock:
            ordered = self._sorted()
        if cursor.before_ms is not None and cursor.page_id is None:
            ordered = [
                i for i in ordered if i.capture and i.capture.timestamp_ms <= cursor.before_ms
            ]
        start = int(cursor.page_id) if cursor.page_id else 0
        if start > len(ordered):
            raise ProviderError(f"invalid page id {cursor.page_id!r}")
        chunk_start = start - 1 if self._duplicate_page_boundary and start > 0 else start
        end = start + self._page_size
        chunk = ordered[chunk_start:end]
        items = tuple(
            LibraryItem(
                media_key=i.media_key,
                dedup_key=i.effective_dedup_key,
                capture=i.capture,
                is_archived=i.is_archived,
                is_video=i.is_video,
                is_owned=i.is_owned,
                zone=zone_for_coordinates(i.coordinates),
            )
            for i in chunk
        )
        next_cursor = None
        if end < len(ordered):
            last = chunk[-1].capture
            next_cursor = PageCursor(
                page_id=str(end), before_ms=last.timestamp_ms - 1 if last else None
            )
        return LibraryPage(items=items, next_cursor=next_cursor)

    def get_details(self, media_keys: Sequence[str]) -> dict[str, ItemDetails]:
        """See :meth:`PhotosProvider.get_details`."""
        self._read()
        with self._lock:
            found = [self._items.get(key) for key in media_keys]
        return {
            item.media_key: ItemDetails(item.media_key, item.filename, item.capture)
            for item in found
            if item is not None and not item.inaccessible
        }

    def set_capture_time(self, media_key: str, dedup_key: str, target: CaptureTime) -> None:
        """See :meth:`PhotosProvider.set_capture_time`."""
        with self._lock:
            self.write_calls.append((media_key, dedup_key, target))
            if self.write_failures:
                raise self.write_failures.popleft()
            item = self._items.get(media_key)
            if item is None or item.effective_dedup_key != dedup_key:
                raise MutationRejectedError(f"unknown item {media_key}/{dedup_key}")
            if not item.is_owned:
                raise MutationRejectedError(f"{media_key} is not owned by {self._account}")
        if self.on_write is not None:
            self.on_write(media_key, target)
        with self._lock:
            if not self.ignore_writes:
                self._items[media_key] = replace(self._items[media_key], capture=target)
            if self.persist_path is not None:
                self._save(self.persist_path)

    def _save(self, path: Path) -> None:
        items = []
        for item in self._items.values():
            local = item.capture.local if item.capture else None
            captured = item.capture.utc.isoformat() if item.capture else None
            raw: dict[str, Any] = {
                "media_key": item.media_key,
                "filename": item.filename,
                "captured": local.isoformat() if local else captured,
            }
            for name, value, default in (
                ("archived", item.is_archived, False),
                ("video", item.is_video, False),
                ("owned", item.is_owned, True),
                ("inaccessible", item.inaccessible, False),
            ):
                if value != default:
                    raw[name] = value
            if item.coordinates is not None:
                raw["coordinates"] = list(item.coordinates)
            items.append(raw)
        data = {"account": self._account, "page_size": self._page_size, "items": items}
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)

    def item_url(self, media_key: str) -> str:
        """See :meth:`PhotosProvider.item_url`."""
        return f"https://photos.google.com/photo/{media_key}"

    @classmethod
    def from_json_file(cls, path: Path, *, persist: bool = False) -> MockPhotosProvider:
        """Load a demo library from JSON; with ``persist``, writes are saved back to the file.

        The file holds ``{"account": str, "page_size": int, "items": [...]}`` where each item has
        ``media_key``, ``filename`` and ``captured`` (ISO 8601 with offset, or null) and optional
        ``archived``, ``video``, ``owned`` and ``inaccessible`` flags and ``coordinates``
        (``[latitude, longitude]``).

        Raises:
            ValueError: If the file is malformed.
        """
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        items = []
        for raw in data.get("items", []):
            captured = raw.get("captured")
            capture = None
            if captured is not None:
                value = datetime.fromisoformat(captured)
                if value.utcoffset() is None:
                    raise ValueError(f"{raw.get('media_key')}: 'captured' needs a UTC offset")
                capture = CaptureTime.from_datetime(value)
            items.append(
                MockItem(
                    media_key=raw["media_key"],
                    filename=raw.get("filename"),
                    capture=capture,
                    is_archived=bool(raw.get("archived", False)),
                    is_video=bool(raw.get("video", False)),
                    is_owned=bool(raw.get("owned", True)),
                    inaccessible=bool(raw.get("inaccessible", False)),
                    coordinates=_coordinates(raw),
                )
            )
        provider = cls(
            items,
            page_size=int(data.get("page_size", 100)),
            account=str(data.get("account", "mock@example.com")),
        )
        if persist:
            provider.persist_path = path
        return provider


def _coordinates(raw: dict[str, Any]) -> tuple[float, float] | None:
    value = raw.get("coordinates")
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError(f"{raw.get('media_key')}: 'coordinates' must be [latitude, longitude]")
    return float(value[0]), float(value[1])
