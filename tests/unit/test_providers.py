import threading

import pytest

from google_photos_date_auditor.models import CaptureTime
from google_photos_date_auditor.providers import (
    MutationRejectedError,
    PageCursor,
    ProviderError,
    RateLimiter,
    RateLimitError,
    ReadOnlyProvider,
    ReadOnlyViolationError,
    ResilientProvider,
    RetryPolicy,
    TransientError,
    call_with_retry,
)
from google_photos_date_auditor.providers.mock import MockItem, MockPhotosProvider
from tests.conftest import sample_items, zurich


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_retry_succeeds_after_transient_failures() -> None:
    clock = FakeClock()
    attempts = iter([TransientError("a"), TransientError("b"), "ok"])

    def fn() -> str:
        value = next(attempts)
        if isinstance(value, Exception):
            raise value
        return value

    policy = RetryPolicy(max_attempts=5, base_delay=1.0, max_delay=30.0)
    assert call_with_retry(fn, policy, description="t", sleep=clock.sleep, rng=lambda: 0.0) == "ok"
    # Equal jitter with rng=0 -> half of the exponential cap: 0.5s, then 1.0s.
    assert clock.sleeps == [0.5, 1.0]


def test_backoff_is_exponential_jittered_and_capped() -> None:
    policy = RetryPolicy(max_attempts=10, base_delay=1.0, max_delay=8.0)
    assert policy.delay(1, None, lambda: 1.0) == pytest.approx(1.0)
    assert policy.delay(3, None, lambda: 0.0) == pytest.approx(2.0)
    assert policy.delay(3, None, lambda: 1.0) == pytest.approx(4.0)
    assert policy.delay(10, None, lambda: 1.0) == pytest.approx(8.0)


def test_retry_after_is_respected() -> None:
    clock = FakeClock()
    errors = [RateLimitError("slow down", retry_after=7.0)]

    def fn() -> int:
        if errors:
            raise errors.pop()
        return 1

    call_with_retry(
        fn, RetryPolicy(base_delay=1.0), description="t", sleep=clock.sleep, rng=lambda: 0.0
    )
    assert clock.sleeps == [7.0]


def test_retry_gives_up_and_reraises() -> None:
    def fn() -> None:
        raise TransientError("down")

    with pytest.raises(TransientError):
        call_with_retry(fn, RetryPolicy(max_attempts=3), description="t", sleep=lambda s: None)


def test_non_transient_errors_are_not_retried() -> None:
    calls = []

    def fn() -> None:
        calls.append(1)
        raise ProviderError("fatal")

    with pytest.raises(ProviderError):
        call_with_retry(fn, RetryPolicy(max_attempts=5), description="t", sleep=lambda s: None)
    assert len(calls) == 1


def test_rate_limiter_spaces_calls() -> None:
    clock = FakeClock()
    limiter = RateLimiter(2.0, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        limiter.acquire()
    assert clock.sleeps == [pytest.approx(0.5), pytest.approx(0.5)]


def test_rate_limiter_disabled() -> None:
    limiter = RateLimiter(0, sleep=lambda s: pytest.fail("should not sleep"))
    limiter.acquire()


def test_rate_limiter_is_thread_safe() -> None:
    slots: list[float] = []
    lock = threading.Lock()
    clock = FakeClock()

    def sleep(seconds: float) -> None:
        with lock:
            slots.append(seconds)

    limiter = RateLimiter(10.0, clock=clock, sleep=sleep)
    threads = [threading.Thread(target=limiter.acquire) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Clock never advances, so waits are 0.1, 0.2, ... 1.9: every caller got a distinct slot.
    assert sorted(round(s, 6) for s in slots) == [round(0.1 * i, 6) for i in range(1, 20)]


def test_resilient_provider_retries_reads_with_rate_limit() -> None:
    mock = MockPhotosProvider(sample_items(), page_size=50)
    mock.read_failures.extend([RateLimitError("429", retry_after=3), TransientError("503")])
    sleeps: list[float] = []
    resilient = ResilientProvider(
        mock,
        RetryPolicy(max_attempts=4, base_delay=1),
        RateLimiter(0),
        sleep=sleeps.append,
        rng=lambda: 0.0,
    )
    page = resilient.list_library_page(PageCursor())
    assert len(page.items) == len(sample_items())
    assert sleeps == [3.0, 1.0]


def test_resilient_provider_does_not_retry_ambiguous_write_failures() -> None:
    mock = MockPhotosProvider(sample_items())
    mock.write_failures.append(TransientError("connection reset"))
    resilient = ResilientProvider(
        mock, RetryPolicy(max_attempts=4), RateLimiter(0), sleep=lambda s: None
    )
    with pytest.raises(TransientError):
        resilient.set_capture_time("match", "dedup-match", zurich(2026, 1, 1, 0, 0, 0))
    assert len(mock.write_calls) == 1


def test_resilient_provider_retries_throttled_writes() -> None:
    mock = MockPhotosProvider(sample_items())
    mock.write_failures.append(RateLimitError("429"))
    resilient = ResilientProvider(
        mock, RetryPolicy(max_attempts=4), RateLimiter(0), sleep=lambda s: None
    )
    target = zurich(2026, 1, 1, 0, 0, 0)
    resilient.set_capture_time("match", "dedup-match", target)
    assert len(mock.write_calls) == 2
    assert mock.item("match").capture == target


def test_read_only_provider_refuses_writes_but_reads() -> None:
    mock = MockPhotosProvider(sample_items())
    guard = ReadOnlyProvider(mock)
    assert guard.get_details(["match"])["match"].filename == "IMG_20261128_142341.jpg"
    with pytest.raises(ReadOnlyViolationError):
        guard.set_capture_time("match", "dedup-match", zurich(2026, 1, 1, 0, 0, 0))
    assert mock.write_calls == []


def test_mock_pagination_and_ordering() -> None:
    mock = MockPhotosProvider(sample_items(), page_size=4)
    seen = []
    cursor: PageCursor | None = PageCursor()
    pages = 0
    while cursor is not None:
        page = mock.list_library_page(cursor)
        seen.extend(item.media_key for item in page.items)
        cursor = page.next_cursor
        pages += 1
    assert pages == 3
    assert len(seen) == len(set(seen)) == len(sample_items())
    assert seen[0] == "match"  # newest first


def test_mock_duplicate_boundary_repeats_items() -> None:
    mock = MockPhotosProvider(sample_items(), page_size=4, duplicate_page_boundary=True)
    seen = []
    cursor: PageCursor | None = PageCursor()
    while cursor is not None:
        page = mock.list_library_page(cursor)
        seen.extend(item.media_key for item in page.items)
        cursor = page.next_cursor
    assert len(seen) > len(set(seen)) == len(sample_items())


def test_mock_before_ms_bounds_first_page() -> None:
    mock = MockPhotosProvider(sample_items(), page_size=50)
    bound = zurich(2026, 11, 20, 0, 0, 0).timestamp_ms
    page = mock.list_library_page(PageCursor(before_ms=bound))
    assert page.items
    assert all(i.capture is not None and i.capture.timestamp_ms <= bound for i in page.items)


def test_mock_rejects_writes_for_shared_or_unknown_items() -> None:
    mock = MockPhotosProvider(sample_items())
    with pytest.raises(MutationRejectedError):
        mock.set_capture_time("shared", "dedup-shared", CaptureTime(0, 0))
    with pytest.raises(MutationRejectedError):
        mock.set_capture_time("match", "wrong", CaptureTime(0, 0))


def test_mock_rejects_duplicate_keys() -> None:
    item = MockItem("a", "x.jpg", None)
    with pytest.raises(ValueError):
        MockPhotosProvider([item, item])


def test_mock_items_with_coordinates_list_their_zone(tmp_path) -> None:
    import json

    path = tmp_path / "library.json"
    path.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "media_key": "ny",
                        "filename": "IMG_20260704_090000.jpg",
                        "captured": "2026-07-04T09:00:00-04:00",
                        "coordinates": [40.71, -74.0],
                    },
                    {
                        "media_key": "plain",
                        "filename": "IMG_20260704_090000.jpg",
                        "captured": "2026-07-04T09:00:00+02:00",
                    },
                ]
            }
        )
    )
    provider = MockPhotosProvider.from_json_file(path, persist=True)
    zones = {i.media_key: i.zone for i in provider.list_library_page(PageCursor()).items}
    assert zones == {"ny": "America/New_York", "plain": None}
    provider._save(path)  # round-trips the location
    assert json.loads(path.read_text())["items"][0]["coordinates"] == [40.71, -74.0]
