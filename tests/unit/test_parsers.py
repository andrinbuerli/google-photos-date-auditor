from datetime import datetime

import pytest

from google_photos_date_auditor.models import Confidence, Precision, TimeBasis
from google_photos_date_auditor.parsers import (
    FilenameParser,
    InvalidFilenameDate,
    ParsedTimestamp,
    ParserRegistry,
    default_registry,
)


@pytest.fixture
def registry() -> ParserRegistry:
    return default_registry()


def parsed(registry: ParserRegistry, name: str) -> ParsedTimestamp:
    outcome = registry.parse(name)
    assert isinstance(outcome, ParsedTimestamp), f"{name}: {outcome!r}"
    return outcome


@pytest.mark.parametrize(
    ("filename", "expected", "precision", "basis", "convention"),
    [
        (
            "IMG-20261129-WA0015.jpg",
            datetime(2026, 11, 29),
            Precision.DAY,
            TimeBasis.LOCAL,
            "whatsapp",
        ),
        (
            "PXL_20261128_142341214.jpg",
            datetime(2026, 11, 28, 14, 23, 41, 214000),
            Precision.MILLISECOND,
            TimeBasis.UTC,
            "google_pixel",
        ),
        (
            "IMG_20261128_142341.jpg",
            datetime(2026, 11, 28, 14, 23, 41),
            Precision.SECOND,
            TimeBasis.LOCAL,
            "camera_img",
        ),
        (
            "DSC_20261128_142341.jpg",
            datetime(2026, 11, 28, 14, 23, 41),
            Precision.SECOND,
            TimeBasis.LOCAL,
            "camera_dsc",
        ),
        (
            "Screenshot_20261128_142341.png",
            datetime(2026, 11, 28, 14, 23, 41),
            Precision.SECOND,
            TimeBasis.LOCAL,
            "screenshot",
        ),
        (
            "20261128_142341.jpg",
            datetime(2026, 11, 28, 14, 23, 41),
            Precision.SECOND,
            TimeBasis.LOCAL,
            "bare_datetime",
        ),
    ],
)
def test_required_conventions(registry, filename, expected, precision, basis, convention) -> None:
    result = parsed(registry, filename)
    assert result.wall_time == expected
    assert result.precision is precision
    assert result.basis is basis
    assert result.convention == convention
    assert result.explanation
    assert result.timezone_note


@pytest.mark.parametrize(
    "filename",
    [
        "IMG_20261128_142341",  # no extension
        "IMG_20261128_142341.JPG",
        "img_20261128_142341.jpeg",
        "IMG_20261128_142341(1).jpg",
        "IMG_20261128_142341 (2).jpg",
        "IMG_20261128_142341~2.jpg",
        "IMG_20261128_142341-edited.jpg",
        "IMG_20261128_142341_edited.jpg",
        "IMG_20261128_142341_1.jpg",
        "IMG_20261128_142341_HDR.jpg",
        "IMG_20261128_142341-EFFECTS.jpg",
        "photos/2026/IMG_20261128_142341.jpg",
        r"C:\photos\IMG_20261128_142341.jpg",
    ],
)
def test_suffix_and_extension_variants(registry, filename) -> None:
    assert parsed(registry, filename).wall_time == datetime(2026, 11, 28, 14, 23, 41)


@pytest.mark.parametrize(
    "filename",
    [
        "PXL_20261128_142341214.PORTRAIT.jpg",
        "PXL_20261128_142341214.MP.jpg",
        "PXL_20261128_142341214.NIGHT~2.jpg",
        "PXL_20261128_142341214.RAW-01.COVER.jpg",
        "PXL_20261128_142341214",
        "PXL_20261128_142341214(1).jpg",
    ],
)
def test_pixel_variants(registry, filename) -> None:
    result = parsed(registry, filename)
    assert result.convention == "google_pixel"
    assert result.wall_time == datetime(2026, 11, 28, 14, 23, 41, 214000)
    assert result.confidence is Confidence.HIGH


def test_whatsapp_is_flagged_and_medium_confidence(registry) -> None:
    result = parsed(registry, "IMG-20261129-WA0015 (1).jpg")
    assert result.is_whatsapp
    assert result.confidence is Confidence.MEDIUM
    assert "received" in result.explanation.lower() or "received" in result.timezone_note.lower()


def test_screenshot_variants(registry) -> None:
    assert parsed(registry, "Screenshot_20261128-142341.png").wall_time == datetime(
        2026, 11, 28, 14, 23, 41
    )
    assert parsed(registry, "Screenshot_20261128_142341_Chrome.jpg").convention == "screenshot"


def test_dropbox_style(registry) -> None:
    result = parsed(registry, "2026-11-28 14.23.41.jpg")
    assert result.wall_time == datetime(2026, 11, 28, 14, 23, 41)
    assert result.confidence is Confidence.MEDIUM


def test_embedded_timestamp_is_low_confidence(registry) -> None:
    result = parsed(registry, "holiday_export_20261128_142341.jpg")
    assert result.confidence is Confidence.LOW
    assert result.convention == "embedded_datetime"


@pytest.mark.parametrize(
    "filename",
    [
        "IMG_1234.JPG",
        "DSC_0042.jpg",
        "20261128.jpg",  # date-like but ambiguous
        "holiday.png",
        "",
        "IMG_2026112_142341.jpg",  # too few digits
        "IMG_20261128_1423411.jpg",  # 7 time digits
        "PXL_20261128_14234121.jpg",  # 8 time digits
        "IMG-20261129-WA.jpg",
        "1_20261128_142341_extra_20261129_101010.jpg",  # two candidates: ambiguous
    ],
)
def test_unrecognized(registry, filename) -> None:
    assert registry.parse(filename) is None


@pytest.mark.parametrize(
    "filename",
    [
        "IMG_20261332_142341.jpg",  # month 13
        "IMG_20260230_142341.jpg",  # Feb 30
        "IMG_20250229_120000.jpg",  # not a leap year
        "IMG_20261128_246000.jpg",  # hour 24
        "IMG_20261128_146000.jpg",  # minute 60
        "IMG_20261128_142360.jpg",  # second 60
        "IMG-20260431-WA0001.jpg",  # April 31
        "PXL_20261128_250000000.jpg",
        "IMG_18991231_120000.jpg",  # implausible year
    ],
)
def test_invalid_dates_are_reported_not_guessed(registry, filename) -> None:
    outcome = registry.parse(filename)
    assert isinstance(outcome, InvalidFilenameDate), outcome
    assert outcome.convention
    assert outcome.explanation


def test_leap_day_is_valid(registry) -> None:
    assert parsed(registry, "IMG_20280229_235959.jpg").wall_time == datetime(
        2028, 2, 29, 23, 59, 59
    )
    assert parsed(registry, "IMG-20240229-WA0001.jpg").wall_time == datetime(2024, 2, 29)


def test_registry_is_extensible() -> None:
    class VacationParser(FilenameParser):
        name = "vacation"

        def parse(self, filename: str) -> ParsedTimestamp | InvalidFilenameDate | None:
            if not filename.startswith("VAC"):
                return None
            return ParsedTimestamp(
                convention=self.name,
                wall_time=datetime(2020, 1, 1),
                precision=Precision.DAY,
                basis=TimeBasis.LOCAL,
                confidence=Confidence.LOW,
                timezone_note="local",
                explanation="test",
            )

    registry = default_registry()
    registry.register(VacationParser(), first=True)
    assert "vacation" in registry.names()
    outcome = registry.parse("VAC_IMG_20261128_142341.jpg")
    assert isinstance(outcome, ParsedTimestamp)
    assert outcome.convention == "vacation"


def test_registry_rejects_duplicate_names() -> None:
    registry = default_registry()
    parser = registry.parsers()[0]
    with pytest.raises(ValueError, match="already registered"):
        registry.register(parser)
