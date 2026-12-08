"""Shared fixtures: a small mock library spanning all categories."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from google_photos_date_auditor.models import CaptureTime
from google_photos_date_auditor.providers.mock import MockItem, MockPhotosProvider

ZURICH = ZoneInfo("Europe/Zurich")


def zurich(year: int, month: int, day: int, hour: int, minute: int, second: int) -> CaptureTime:
    """Capture time for a Zurich wall-clock time, with Zurich's offset."""
    return CaptureTime.from_datetime(
        datetime(year, month, day, hour, minute, second, tzinfo=ZURICH)
    )


def sample_items() -> list[MockItem]:
    return [
        MockItem("match", "IMG_20261128_142341.jpg", zurich(2026, 11, 28, 14, 23, 41)),
        MockItem("date-off", "IMG_20261127_101500.jpg", zurich(2026, 11, 20, 10, 15, 0)),
        MockItem("time-off", "PXL_20261126_080000000.jpg", zurich(2026, 11, 26, 12, 0, 0)),
        MockItem("whatsapp", "IMG-20261125-WA0001.jpg", zurich(2026, 11, 26, 18, 30, 0)),
        MockItem("low", "export_20261124_090000.jpg", zurich(2026, 11, 22, 9, 0, 0)),
        MockItem("unrecognized", "IMG_1234.JPG", zurich(2026, 11, 23, 9, 0, 0)),
        MockItem("invalid", "IMG_20261332_090000.jpg", zurich(2026, 11, 21, 9, 0, 0)),
        MockItem(
            "archived", "IMG_20261119_070000.jpg", zurich(2026, 11, 18, 7, 0, 0), is_archived=True
        ),
        MockItem(
            "shared", "IMG_20261117_070000.jpg", zurich(2026, 11, 16, 7, 0, 0), is_owned=False
        ),
        MockItem(
            "hidden", "IMG_20261115_070000.jpg", zurich(2026, 11, 15, 7, 0, 0), inaccessible=True
        ),
        MockItem("video", "VID_20261114_070000.mp4", zurich(2026, 11, 14, 7, 0, 0), is_video=True),
    ]


@pytest.fixture
def provider() -> MockPhotosProvider:
    return MockPhotosProvider(sample_items(), page_size=3)
