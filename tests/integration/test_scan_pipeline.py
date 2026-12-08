from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from google_photos_date_auditor.comparator import ComparisonSettings
from google_photos_date_auditor.models import CaptureTime, Category
from google_photos_date_auditor.parsers import default_registry
from google_photos_date_auditor.progress import Progress
from google_photos_date_auditor.providers import (
    PageCursor,
    RateLimiter,
    RateLimitError,
    ResilientProvider,
    RetryPolicy,
    TransientError,
)
from google_photos_date_auditor.providers.mock import MockItem, MockPhotosProvider
from google_photos_date_auditor.scanner import ScanError, Scanner, ScanOptions
from google_photos_date_auditor.storage import MetadataStore, ScanScope
from tests.conftest import sample_items, zurich

COMPARISON = ComparisonSettings(ZoneInfo("Europe/Zurich"), 2.0, datetime(2026, 12, 8, tzinfo=UTC))


def scanner(store, provider) -> Scanner:
    return Scanner(store, provider, default_registry(), COMPARISON, Progress(enabled=False))


def full_scan(store, provider, options: ScanOptions) -> dict[str, int]:
    s = scanner(store, provider)
    scan = s.prepare(options)
    s.enumerate(scan)
    s.fetch_details(scan, options)
    return s.process(scan, options)


def big_library(n: int) -> list[MockItem]:
    return [
        MockItem(
            f"k{i:05d}",
            f"IMG_20261101_{i // 3600:02d}{i // 60 % 60:02d}{i % 60:02d}.jpg",
            zurich(2026, 11, 1 if i % 7 else 2, i // 3600, i // 60 % 60, i % 60),
        )
        for i in range(n)
    ]


def test_end_to_end_categories(tmp_path: Path) -> None:
    provider = MockPhotosProvider(sample_items(), page_size=3)
    with MetadataStore(tmp_path / "m.sqlite") as store:
        counts = full_scan(store, provider, ScanOptions(ScanScope(), details_batch_size=2))
        scan = store.latest_scan()
        assert scan is not None
        assert store.counts(scan.scan_id) == {
            "images": 10,
            "videos": 1,
            "archived": 1,
            "not_owned": 1,
        }
        results = {r.media_key: r for r in store.iter_results(scan.scan_id)}
    assert counts["MATCH"] == 1
    assert results["match"].category is Category.MATCH
    assert results["date-off"].category is Category.DATE_MISMATCH
    assert results["time-off"].category is Category.TIME_MISMATCH
    assert results["whatsapp"].category is Category.DATE_MISMATCH
    assert results["low"].category is Category.LOW_CONFIDENCE
    assert results["unrecognized"].category is Category.UNRECOGNIZED_FILENAME
    assert results["invalid"].category is Category.INVALID_FILENAME_DATE
    assert (
        results["archived"].is_archived and results["archived"].category is Category.DATE_MISMATCH
    )
    assert not results["shared"].is_owned
    assert results["hidden"].category is Category.MISSING_METADATA
    assert "video" not in results


def test_duplicates_across_pages_counted_once(tmp_path: Path) -> None:
    provider = MockPhotosProvider(sample_items(), page_size=2, duplicate_page_boundary=True)
    with MetadataStore(tmp_path / "m.sqlite") as store:
        s = scanner(store, provider)
        scan = s.prepare(ScanOptions(ScanScope()))
        assert s.enumerate(scan) == 10


def test_large_library_pagination_and_concurrency_are_deterministic(tmp_path: Path) -> None:
    items = big_library(2500)
    outputs = []
    for workers in (1, 8):
        provider = MockPhotosProvider(items, page_size=97)
        with MetadataStore(tmp_path / f"m{workers}.sqlite") as store:
            options = ScanOptions(
                ScanScope(),
                num_workers=workers,
                num_download_workers=workers,
                details_batch_size=113,
                chunk_size=50,
            )
            counts = full_scan(store, provider, options)
            scan = store.latest_scan()
            assert scan is not None
            outputs.append((counts, [r.to_dict() for r in store.iter_results(scan.scan_id)]))
    assert outputs[0] == outputs[1]
    counts = outputs[0][0]
    assert sum(counts.values()) == 2500
    assert counts["DATE_MISMATCH"] == len([i for i in range(2500) if i % 7 == 0])


def test_interrupted_enumeration_resumes_without_rework(tmp_path: Path) -> None:
    provider = MockPhotosProvider(big_library(50), page_size=10)
    calls = 0
    original = provider.list_library_page

    def flaky(cursor: PageCursor):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise KeyboardInterrupt
        return original(cursor)

    provider.list_library_page = flaky  # type: ignore[method-assign]  # simulate Ctrl+C mid-scan
    with MetadataStore(tmp_path / "m.sqlite") as store:
        s = scanner(store, provider)
        scan = s.prepare(ScanOptions(ScanScope()))
        with pytest.raises(KeyboardInterrupt):
            s.enumerate(scan)
        assert store.count_images(scan.scan_id) == 20
        resumed = s.prepare(ScanOptions(ScanScope(), resume=True))
        assert resumed.scan_id == scan.scan_id
        assert resumed.cursor is not None
        assert s.enumerate(resumed) == 50
    assert calls == 6  # 2 pages, interrupted 3rd, then pages 3-5


def test_interrupted_detail_fetch_resumes(tmp_path: Path) -> None:
    provider = MockPhotosProvider(big_library(30), page_size=100)
    with MetadataStore(tmp_path / "m.sqlite") as store:
        s = scanner(store, provider)
        options = ScanOptions(ScanScope(), details_batch_size=10, num_download_workers=1)
        scan = s.prepare(options)
        s.enumerate(scan)
        provider.read_failures.extend([TransientError("x")])
        with pytest.raises(TransientError):
            s.fetch_details(scan, options)
        provider.read_calls = 0
        resumed = s.prepare(ScanOptions(ScanScope(), resume=True, details_batch_size=10))
        s.fetch_details(resumed, options)
        assert store.detail_counts(scan.scan_id) == {"ok": 30, "missing": 0, "pending": 0}


def test_resume_requires_same_scope_and_existing_scan(tmp_path: Path) -> None:
    provider = MockPhotosProvider(sample_items())
    with MetadataStore(tmp_path / "m.sqlite") as store:
        s = scanner(store, provider)
        with pytest.raises(ScanError, match="no previous scan"):
            s.prepare(ScanOptions(ScanScope(), resume=True))
        s.prepare(ScanOptions(ScanScope()))
        with pytest.raises(ScanError, match="same"):
            s.prepare(ScanOptions(ScanScope(max_images=3), resume=True))


def test_offline_processing_uses_cache_only(tmp_path: Path) -> None:
    provider = MockPhotosProvider(sample_items())
    with MetadataStore(tmp_path / "m.sqlite") as store:
        online = full_scan(store, provider, ScanOptions(ScanScope()))
    reads = provider.read_calls
    with MetadataStore(tmp_path / "m.sqlite") as store:
        offline = full_scan(store, None, ScanOptions(ScanScope(), offline=True))
    assert offline == online
    assert provider.read_calls == reads


def test_offline_refuses_incomplete_cache(tmp_path: Path) -> None:
    provider = MockPhotosProvider(sample_items())
    with MetadataStore(tmp_path / "m.sqlite") as store:
        s = scanner(store, provider)
        with pytest.raises(ScanError, match="no cached scan"):
            scanner(store, None).prepare(ScanOptions(ScanScope(), offline=True))
        scan = s.prepare(ScanOptions(ScanScope()))
        s.enumerate(scan)
        with pytest.raises(ScanError, match="incomplete"):
            scanner(store, None).prepare(ScanOptions(ScanScope(), offline=True))


def test_date_range_scope(tmp_path: Path) -> None:
    provider = MockPhotosProvider(sample_items(), page_size=2)
    scope = ScanScope(
        from_ms=zurich(2026, 11, 20, 0, 0, 0).timestamp_ms,
        to_ms=zurich(2026, 11, 27, 0, 0, 0).timestamp_ms,
    )
    with MetadataStore(tmp_path / "m.sqlite") as store:
        full_scan(store, provider, ScanOptions(scope))
        scan = store.latest_scan()
        assert scan is not None
        keys = {r.media_key for r in store.iter_results(scan.scan_id)}
    assert keys == {"date-off", "time-off", "whatsapp", "low", "unrecognized", "invalid"}


def test_max_images(tmp_path: Path) -> None:
    provider = MockPhotosProvider(big_library(100), page_size=30)
    with MetadataStore(tmp_path / "m.sqlite") as store:
        counts = full_scan(store, provider, ScanOptions(ScanScope(max_images=45)))
    assert sum(counts.values()) == 45


def test_rate_limited_enumeration_retries(tmp_path: Path) -> None:
    mock = MockPhotosProvider(sample_items(), page_size=3)
    mock.read_failures.extend([RateLimitError("429", retry_after=1.5), TransientError("503")])
    sleeps: list[float] = []
    provider = ResilientProvider(
        mock,
        RetryPolicy(max_attempts=5, base_delay=0.1),
        RateLimiter(0),
        sleep=sleeps.append,
        rng=lambda: 0.0,
    )
    with MetadataStore(tmp_path / "m.sqlite") as store:
        counts = full_scan(store, provider, ScanOptions(ScanScope()))
    assert sum(counts.values()) == 10
    assert sleeps[0] == 1.5


def test_missing_capture_time_in_listing(tmp_path: Path) -> None:
    items = [MockItem("nocap", "IMG_20261128_142341.jpg", None)]
    with MetadataStore(tmp_path / "m.sqlite") as store:
        counts = full_scan(store, MockPhotosProvider(items), ScanOptions(ScanScope()))
    assert counts == {"MISSING_METADATA": 1}


def test_rescan_after_correction_detects_match(tmp_path: Path) -> None:
    provider = MockPhotosProvider(sample_items())
    with MetadataStore(tmp_path / "m.sqlite") as store:
        full_scan(store, provider, ScanOptions(ScanScope()))
        item = provider.item("date-off")
        provider.set_item(MockItem(item.media_key, item.filename, zurich(2026, 11, 27, 10, 15, 0)))
        full_scan(store, provider, ScanOptions(ScanScope()))
        scan = store.latest_scan()
        assert scan is not None
        results = {r.media_key: r for r in store.iter_results(scan.scan_id)}
    assert results["date-off"].category is Category.MATCH
    assert isinstance(results["date-off"].google_time, CaptureTime)


def test_resume_with_expired_page_token_falls_back_to_timestamp(tmp_path: Path) -> None:
    from google_photos_date_auditor.providers import ProviderError

    provider = MockPhotosProvider(big_library(50), page_size=10)
    original = provider.list_library_page
    calls = 0

    def interrupt_then_expire(cursor: PageCursor):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise KeyboardInterrupt
        if calls == 4:
            assert cursor.page_id is not None
            raise ProviderError("page token expired")
        return original(cursor)

    provider.list_library_page = interrupt_then_expire  # type: ignore[method-assign]  # inject failures
    with MetadataStore(tmp_path / "m.sqlite") as store:
        s = scanner(store, provider)
        scan = s.prepare(ScanOptions(ScanScope()))
        with pytest.raises(KeyboardInterrupt):
            s.enumerate(scan)
        resumed = s.prepare(ScanOptions(ScanScope(), resume=True))
        assert s.enumerate(resumed) == 50


def test_expired_token_outside_resume_is_an_error(tmp_path: Path) -> None:
    from google_photos_date_auditor.providers import ProviderError

    provider = MockPhotosProvider(big_library(30), page_size=10)
    original = provider.list_library_page

    def fail_second(cursor: PageCursor):
        if cursor.page_id:
            raise ProviderError("empty page mid-listing")
        return original(cursor)

    provider.list_library_page = fail_second  # type: ignore[method-assign]  # inject failures
    with MetadataStore(tmp_path / "m.sqlite") as store:
        s = scanner(store, provider)
        scan = s.prepare(ScanOptions(ScanScope()))
        with pytest.raises(ProviderError):
            s.enumerate(scan)
        latest = store.latest_scan()
        assert latest is not None and not latest.enumeration_complete
