"""Opt-in, READ-ONLY checks against a real Google Photos library.

Skipped unless ``GPDA_LIVE_TESTS=1``. They use the session stored by
``google-photos-date-auditor auth`` and wrap the provider in :class:`ReadOnlyProvider`, so even a
bug cannot modify the library. Run with ``just live-test``.
"""

import os

import pytest

from google_photos_date_auditor.config import load_config
from google_photos_date_auditor.providers import (
    PageCursor,
    ReadOnlyProvider,
    ReadOnlyViolationError,
)
from google_photos_date_auditor.providers.google_photos import AuthStore, GooglePhotosProvider

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("GPDA_LIVE_TESTS") != "1",
        reason="live tests need GPDA_LIVE_TESTS=1 and a stored session",
    ),
]


@pytest.fixture(scope="module")
def provider() -> ReadOnlyProvider:
    config = load_config()
    stored = AuthStore(config.auth_dir).load()
    inner = GooglePhotosProvider(
        stored.cookies_path, expected_account=stored.account, account_index=stored.account_index
    )
    return ReadOnlyProvider(inner)


def test_first_page_and_details(provider: ReadOnlyProvider) -> None:
    page = provider.list_library_page(PageCursor())
    assert page.items, "library appears empty"
    images = [item for item in page.items if not item.is_video][:20]
    assert all(item.dedup_key for item in images)
    details = provider.get_details([item.media_key for item in images])
    assert details, "no metadata returned"
    for key, info in details.items():
        assert info.capture is not None, key
        assert info.capture.offset_seconds is not None, key


def test_second_page_continues_listing(provider: ReadOnlyProvider) -> None:
    first = provider.list_library_page(PageCursor())
    if first.next_cursor is None:
        pytest.skip("library fits on one page")
    second = provider.list_library_page(first.next_cursor)
    assert second.items
    first_newest = min(i.capture.timestamp_ms for i in first.items if i.capture)
    assert all(i.capture is None or i.capture.timestamp_ms <= first_newest for i in second.items)


def test_writes_are_impossible(provider: ReadOnlyProvider) -> None:
    item = provider.list_library_page(PageCursor()).items[0]
    assert item.capture is not None and item.dedup_key is not None
    with pytest.raises(ReadOnlyViolationError):
        provider.set_capture_time(item.media_key, item.dedup_key, item.capture)
