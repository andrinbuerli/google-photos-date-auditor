from pathlib import Path

import pytest

from google_photos_date_auditor.models import (
    AuditResult,
    CaptureTime,
    Category,
    Confidence,
    ItemDetails,
    LibraryItem,
    Precision,
)
from google_photos_date_auditor.providers import PageCursor
from google_photos_date_auditor.storage import MetadataStore, ScanScope, StorageError

CAP = CaptureTime(1_764_336_221_000, 3600)


def item(key: str, ts: int = CAP.timestamp_ms, **kw) -> LibraryItem:
    return LibraryItem(key, f"d-{key}", CaptureTime(ts, 3600), **kw)


@pytest.fixture
def store(tmp_path: Path):
    with MetadataStore(tmp_path / "metadata.sqlite") as s:
        yield s


def test_scan_lifecycle_and_cursor(store: MetadataStore) -> None:
    assert store.latest_scan() is None
    scan = store.start_scan(ScanScope(), account="a@example.com", provider="mock")
    store.record_page(scan.scan_id, [item("a"), item("b")], PageCursor("p2", 5), complete=False)
    latest = store.latest_scan()
    assert latest is not None
    assert latest.cursor == PageCursor("p2", 5)
    assert not latest.enumeration_complete
    store.record_page(scan.scan_id, [item("c")], None, complete=True)
    latest = store.latest_scan()
    assert latest is not None and latest.enumeration_complete and latest.cursor is None
    assert store.count_images(scan.scan_id) == 3


def test_duplicates_are_deduplicated(store: MetadataStore) -> None:
    scan = store.start_scan(ScanScope(), "a", "mock")
    store.record_page(scan.scan_id, [item("a"), item("b")], PageCursor("x"), complete=False)
    store.record_page(scan.scan_id, [item("b"), item("b"), item("c")], None, complete=True)
    assert store.count_images(scan.scan_id) == 3


def test_counts_separate_videos_archived_and_shared(store: MetadataStore) -> None:
    scan = store.start_scan(ScanScope(), "a", "mock")
    store.record_page(
        scan.scan_id,
        [
            item("a"),
            item("v", is_video=True),
            item("ar", is_archived=True),
            item("s", is_owned=False),
        ],
        None,
        complete=True,
    )
    counts = store.counts(scan.scan_id)
    assert counts == {"images": 3, "videos": 1, "archived": 1, "not_owned": 1}


def test_details_flow_and_missing(store: MetadataStore) -> None:
    scan = store.start_scan(ScanScope(), "a", "mock")
    store.record_page(scan.scan_id, [item("a"), item("b"), item("v", is_video=True)], None, True)
    keys = store.pending_detail_keys(scan.scan_id, after=None, limit=10)
    assert keys == ["a", "b"]  # videos are not audited
    store.save_details(["a", "b"], {"a": ItemDetails("a", "IMG_1.jpg", CaptureTime(5000, 0))})
    assert store.pending_detail_keys(scan.scan_id, after=None, limit=10) == []
    assert store.detail_counts(scan.scan_id) == {"ok": 1, "missing": 1, "pending": 0}
    records = [
        r for chunk in store.iter_records(scan.scan_id, lambda k: f"u/{k}", 1) for r in chunk
    ]
    by_key = {r.media_key: r for r in records}
    assert by_key["a"].filename == "IMG_1.jpg"
    assert by_key["a"].capture == CaptureTime(5000, 0)
    assert by_key["a"].url == "u/a"
    assert by_key["b"].filename is None


def test_rescan_keeps_cached_details_when_timestamp_unchanged(store: MetadataStore) -> None:
    first = store.start_scan(ScanScope(), "a", "mock")
    store.record_page(first.scan_id, [item("a"), item("b")], None, True)
    store.save_details(
        ["a", "b"],
        {"a": ItemDetails("a", "x.jpg", CAP), "b": ItemDetails("b", "y.jpg", CAP)},
    )
    second = store.start_scan(ScanScope(), "a", "mock")
    store.record_page(second.scan_id, [item("a"), item("b", ts=CAP.timestamp_ms + 1)], None, True)
    assert store.pending_detail_keys(second.scan_id, None, 10) == ["b"]


def test_stale_items_from_previous_scan_excluded(store: MetadataStore) -> None:
    first = store.start_scan(ScanScope(), "a", "mock")
    store.record_page(first.scan_id, [item("a"), item("gone")], None, True)
    second = store.start_scan(ScanScope(), "a", "mock")
    store.record_page(second.scan_id, [item("a")], None, True)
    assert store.count_images(second.scan_id) == 1


def test_pending_keys_keyset_pagination(store: MetadataStore) -> None:
    scan = store.start_scan(ScanScope(), "a", "mock")
    store.record_page(scan.scan_id, [item(k) for k in "edcba"], None, True)
    assert store.pending_detail_keys(scan.scan_id, None, 2) == ["a", "b"]
    assert store.pending_detail_keys(scan.scan_id, "b", 2) == ["c", "d"]


def test_results_round_trip(store: MetadataStore) -> None:
    scan = store.start_scan(ScanScope(), "a", "mock")
    result = AuditResult(
        media_key="a",
        dedup_key="d",
        filename="IMG.jpg",
        url="u",
        category=Category.TIME_MISMATCH,
        explanation="e",
        convention="camera_img",
        confidence=Confidence.HIGH,
        precision=Precision.SECOND,
        timezone_assumption="tz",
        google_time=CAP,
        filename_time="2026-01-01T00:00:00",
        difference_seconds=3.5,
        proposed=CaptureTime(0, 0),
        is_whatsapp=True,
    )
    store.replace_results(scan.scan_id, [])
    store.save_results(scan.scan_id, [result])
    assert list(store.iter_results(scan.scan_id)) == [result]
    assert list(store.iter_results(scan.scan_id, categories={Category.MATCH})) == []
    assert store.category_counts(scan.scan_id) == {"TIME_MISMATCH": 1}


def test_scope_round_trip(store: MetadataStore) -> None:
    scope = ScanScope(from_ms=1, to_ms=2, max_images=3)
    store.start_scan(scope, "a", "mock")
    latest = store.latest_scan()
    assert latest is not None and latest.scope == scope


def test_meta_values(store: MetadataStore) -> None:
    store.set_meta("account", "a@example.com")
    assert store.get_meta("account") == "a@example.com"
    assert store.get_meta("missing") is None


def test_newer_schema_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "m.sqlite"
    with MetadataStore(path) as s:
        s.set_meta("schema_version", "999")
    with pytest.raises(StorageError, match="schema"):
        MetadataStore(path)


def test_zone_is_cached_and_counted(store: MetadataStore) -> None:
    scan = store.start_scan(ScanScope(), account="a@example.com", provider="mock")
    store.record_page(
        scan.scan_id,
        [item("a", zone="America/New_York"), item("b"), item("v", is_video=True)],
        None,
        complete=True,
    )
    records = {r.media_key: r for chunk in store.iter_records(scan.scan_id, str, 10) for r in chunk}
    assert records["a"].zone == "America/New_York" and records["b"].zone is None
    assert store.count_without_zone(scan.scan_id) == 1  # videos are not audited


def test_version_1_cache_gains_a_zone_column(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "m.sqlite"
    with MetadataStore(path) as s:
        scan = s.start_scan(ScanScope(), account="a@example.com", provider="mock")
        s.record_page(scan.scan_id, [item("a")], None, complete=True)
    db = sqlite3.connect(path)
    with db:
        db.execute("ALTER TABLE items DROP COLUMN zone")
        db.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    db.close()
    with MetadataStore(path) as s:
        assert s.get_meta("schema_version") == "2"
        records = [r for chunk in s.iter_records(scan.scan_id, str, 10) for r in chunk]
        assert [r.zone for r in records] == [None]
        s.record_page(scan.scan_id, [item("a", zone="Europe/Paris")], None, complete=True)
        assert s.count_without_zone(scan.scan_id) == 0
