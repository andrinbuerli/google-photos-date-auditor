from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from google_photos_date_auditor.comparator import ComparisonSettings, audit_record
from google_photos_date_auditor.models import (
    CaptureTime,
    Category,
    Confidence,
    MediaRecord,
)
from google_photos_date_auditor.parsers import FilenameParser, ParserRegistry, default_registry

ZURICH = ZoneInfo("Europe/Zurich")
REFERENCE = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def settings(tolerance: float = 2.0) -> ComparisonSettings:
    return ComparisonSettings(
        timezone=ZURICH, tolerance_seconds=tolerance, reference_time=REFERENCE
    )


def capture(value: str, offset_hours: float | None = 1) -> CaptureTime:
    """value is an ISO UTC instant; offset_hours is the stored display offset."""
    instant = datetime.fromisoformat(value).replace(tzinfo=UTC)
    offset = None if offset_hours is None else int(offset_hours * 3600)
    return CaptureTime(timestamp_ms=int(instant.timestamp() * 1000), offset_seconds=offset)


def audit(filename: str | None, cap: CaptureTime | None, tolerance: float = 2.0, **kw):
    record = MediaRecord(
        media_key="k1",
        dedup_key="d1",
        filename=filename,
        capture=cap,
        url="https://photos.google.com/photo/k1",
        **kw,
    )
    return audit_record(record, default_registry(), settings(tolerance))


def local(dt: datetime, tz=ZURICH) -> CaptureTime:
    return CaptureTime.from_datetime(dt.replace(tzinfo=tz))


# --- Pixel (UTC) -------------------------------------------------------------------------------


def test_pixel_exact_match_is_utc() -> None:
    result = audit("PXL_20261128_142341214.jpg", capture("2026-11-28T14:23:41.214"))
    assert result.category is Category.MATCH
    assert result.difference_seconds == pytest.approx(0)
    assert result.proposed is None


def test_pixel_date_mismatch_preserves_offset_and_truncates_to_seconds() -> None:
    result = audit(
        "PXL_20261128_142341214.jpg", capture("2026-11-27T14:23:41.214", offset_hours=-5)
    )
    assert result.category is Category.DATE_MISMATCH
    assert result.proposed is not None
    assert result.proposed.utc == datetime(2026, 11, 28, 14, 23, 41, tzinfo=UTC)
    assert result.proposed.offset_seconds == -5 * 3600
    assert result.difference_seconds == pytest.approx(-86400)


def test_pixel_without_offset_uses_configured_zone_offset() -> None:
    result = audit("PXL_20260715_100000000.jpg", capture("2026-07-15T08:00:00", offset_hours=None))
    assert result.category is Category.TIME_MISMATCH
    assert result.proposed is not None
    assert result.proposed.offset_seconds == 7200  # CEST


def test_pixel_utc_midnight_boundary_matches_next_local_day() -> None:
    # 23:30 UTC on the 27th is 00:30 on the 28th in Zurich; the filename is UTC.
    result = audit("PXL_20261127_233000000.jpg", capture("2026-11-27T23:30:00"))
    assert result.category is Category.MATCH


# --- local-time conventions -------------------------------------------------------------------


def test_local_match_in_configured_zone() -> None:
    result = audit("IMG_20261128_142341.jpg", capture("2026-11-28T13:23:41"))
    assert result.category is Category.MATCH


def test_local_match_in_items_own_foreign_offset() -> None:
    # Taken in New York: Google stores the right instant with -05:00.
    result = audit("IMG_20261128_142341.jpg", capture("2026-11-28T19:23:41", offset_hours=-5))
    assert result.category is Category.MATCH
    assert "stored offset" in result.explanation


def test_local_mismatch_with_foreign_offset_is_ambiguous() -> None:
    result = audit("IMG_20261128_142341.jpg", capture("2026-11-29T19:23:41", offset_hours=-5))
    assert result.category is Category.AMBIGUOUS_TIMEZONE
    assert result.proposed is None


def test_time_mismatch_proposes_local_instant() -> None:
    result = audit("IMG_20261128_142341.jpg", capture("2026-11-28T12:00:00"))
    assert result.category is Category.TIME_MISMATCH
    assert result.proposed == local(datetime(2026, 11, 28, 14, 23, 41))
    assert result.difference_seconds == pytest.approx(-(1 * 3600 + 23 * 60 + 41))


def test_date_mismatch_same_time_of_day() -> None:
    result = audit("IMG_20261128_142341.jpg", capture("2026-11-25T13:23:41"))
    assert result.category is Category.DATE_MISMATCH


def test_date_and_time_mismatch() -> None:
    result = audit("IMG_20261128_142341.jpg", capture("2026-11-25T08:00:00"))
    assert result.category is Category.DATE_AND_TIME_MISMATCH


def test_local_midnight_boundary() -> None:
    # 00:00:01 local on the 28th is 23:00:01 UTC on the 27th.
    result = audit("IMG_20261128_000001.jpg", capture("2026-11-27T23:00:01"))
    assert result.category is Category.MATCH


@pytest.mark.parametrize(
    ("google", "tolerance", "category"),
    [
        ("2026-11-28T13:23:43", 2.0, Category.MATCH),
        ("2026-11-28T13:23:39", 2.0, Category.MATCH),
        ("2026-11-28T13:23:44", 2.0, Category.TIME_MISMATCH),
        ("2026-11-28T13:23:46", 5.0, Category.MATCH),
        ("2026-11-28T13:23:42", 0.0, Category.TIME_MISMATCH),
    ],
)
def test_tolerance(google, tolerance, category) -> None:
    assert audit("IMG_20261128_142341.jpg", capture(google), tolerance).category is category


def test_offsetless_item_compared_in_configured_zone_with_dst() -> None:
    # July: Zurich is UTC+2.
    result = audit("IMG_20260715_120000.jpg", capture("2026-07-15T10:00:00", offset_hours=None))
    assert result.category is Category.MATCH


def test_nonexistent_local_time_in_spring_gap_is_flagged() -> None:
    # 2026-03-29 02:30 does not exist in Zurich (clocks jump 02:00 -> 03:00).
    result = audit("IMG_20260329_023000.jpg", capture("2026-03-29T05:00:00", offset_hours=None))
    assert result.category is Category.AMBIGUOUS_TIMEZONE
    assert result.proposed is None
    assert "does not exist" in result.explanation


def test_ambiguous_local_time_in_autumn_overlap() -> None:
    # 2026-10-25 02:30 happens twice in Zurich: 00:30Z (CEST) and 01:30Z (CET).
    first = audit("IMG_20261025_023000.jpg", capture("2026-10-25T00:30:00", offset_hours=None))
    second = audit("IMG_20261025_023000.jpg", capture("2026-10-25T01:30:00", offset_hours=None))
    assert first.category is Category.MATCH
    assert second.category is Category.MATCH
    other = audit("IMG_20261025_023000.jpg", capture("2026-10-25T05:00:00", offset_hours=None))
    assert other.category is Category.AMBIGUOUS_TIMEZONE
    assert other.proposed is None
    assert "ambiguous" in other.explanation


def test_leap_day_mismatch() -> None:
    result = audit("IMG_20240229_120000.jpg", capture("2024-03-01T11:00:00"))
    assert result.category is Category.DATE_MISMATCH
    assert result.proposed == local(datetime(2024, 2, 29, 12, 0, 0))


# --- WhatsApp (date only) -----------------------------------------------------------------------


def test_whatsapp_same_local_date_matches() -> None:
    result = audit("IMG-20261129-WA0015.jpg", capture("2026-11-29T22:30:00"))  # 23:30 local
    assert result.category is Category.MATCH
    assert result.is_whatsapp


def test_whatsapp_utc_date_differs_but_local_date_matches() -> None:
    # 2026-11-28T23:30Z is 00:30 on the 29th in Zurich.
    assert (
        audit("IMG-20261129-WA0015.jpg", capture("2026-11-28T23:30:00")).category is Category.MATCH
    )


def test_whatsapp_mismatch_preserves_time_of_day() -> None:
    result = audit("IMG-20261129-WA0015.jpg", capture("2026-11-30T09:15:00"))  # 10:15 local
    assert result.category is Category.DATE_MISMATCH
    assert result.confidence is Confidence.MEDIUM
    assert result.proposed == local(datetime(2026, 11, 29, 10, 15))
    assert result.is_whatsapp


def test_whatsapp_proposal_across_dst_uses_new_dates_offset() -> None:
    # Google: 2026-03-30 10:00 CEST (+2); filename date 2026-03-28 is still CET (+1).
    result = audit("IMG-20260328-WA0001.jpg", capture("2026-03-30T08:00:00", offset_hours=2))
    assert result.proposed == local(datetime(2026, 3, 28, 10, 0))
    assert result.proposed is not None and result.proposed.offset_seconds == 3600


def test_whatsapp_preserved_time_in_dst_gap_is_flagged() -> None:
    result = audit("IMG-20260329-WA0001.jpg", capture("2026-03-30T00:30:00", offset_hours=2))
    assert result.category is Category.AMBIGUOUS_TIMEZONE
    assert result.proposed is None


def test_whatsapp_google_date_earlier_than_filename_is_low_confidence() -> None:
    result = audit("IMG-20261129-WA0015.jpg", capture("2026-11-20T09:00:00"))
    assert result.category is Category.LOW_CONFIDENCE
    assert result.confidence is Confidence.LOW
    assert result.proposed is not None


def test_whatsapp_with_foreign_offset_keeps_offset() -> None:
    result = audit("IMG-20261129-WA0015.jpg", capture("2026-11-30T15:00:00", offset_hours=-5))
    assert result.category is Category.DATE_MISMATCH
    expected = datetime(2026, 11, 29, 10, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert result.proposed == CaptureTime.from_datetime(expected)


# --- non-comparable cases ----------------------------------------------------------------------


def test_missing_filename() -> None:
    assert audit(None, capture("2026-11-28T13:23:41")).category is Category.MISSING_METADATA


def test_missing_capture_time() -> None:
    assert audit("IMG_20261128_142341.jpg", None).category is Category.MISSING_METADATA


def test_unrecognized() -> None:
    result = audit("IMG_1234.JPG", capture("2026-11-28T13:23:41"))
    assert result.category is Category.UNRECOGNIZED_FILENAME
    assert result.proposed is None


def test_invalid_date() -> None:
    result = audit("IMG_20261332_142341.jpg", capture("2026-11-28T13:23:41"))
    assert result.category is Category.INVALID_FILENAME_DATE


def test_future_date_is_invalid() -> None:
    result = audit("IMG_20271128_142341.jpg", capture("2026-11-28T13:23:41"))
    assert result.category is Category.INVALID_FILENAME_DATE
    assert "future" in result.explanation


def test_low_confidence_mismatch_is_its_own_category() -> None:
    result = audit("export_20261128_142341.jpg", capture("2026-11-20T13:23:41"))
    assert result.category is Category.LOW_CONFIDENCE
    assert result.proposed is not None
    low_match = audit("export_20261128_142341.jpg", capture("2026-11-28T13:23:41"))
    assert low_match.category is Category.MATCH


def test_parser_exception_becomes_processing_error() -> None:
    class Broken(FilenameParser):
        name = "broken"

        def parse(self, filename: str):
            raise RuntimeError("boom")

    record = MediaRecord("k", "d", "x.jpg", capture("2026-11-28T13:23:41"), "u")
    result = audit_record(record, ParserRegistry([Broken()]), settings())
    assert result.category is Category.PROCESSING_ERROR
    assert "boom" in result.explanation


def test_result_carries_archive_and_owner_flags() -> None:
    result = audit(
        "IMG_20261128_142341.jpg", capture("2026-11-28T12:00:00"), is_archived=True, is_owned=False
    )
    assert result.is_archived and not result.is_owned


def test_whatsapp_proposal_is_whole_second() -> None:
    cap = CaptureTime(capture("2026-11-30T09:15:00").timestamp_ms + 123, 3600)
    result = audit("IMG-20261129-WA0015.jpg", cap)
    assert result.proposed == local(datetime(2026, 11, 29, 10, 15))


# --- per-photo zone (from the photo's location) -----------------------------------------------

NEW_YORK = ZoneInfo("America/New_York")


def test_local_filename_is_read_in_the_photos_own_zone() -> None:
    taken = local(datetime(2026, 7, 4, 9, 0), NEW_YORK)
    result = audit("IMG_20260704_090000.jpg", taken, zone="America/New_York")
    assert result.category is Category.MATCH
    assert result.timezone_assumption is not None
    assert "America/New_York, from the photo's location" in result.timezone_assumption


def test_photo_zone_drives_the_proposal() -> None:
    stored = local(datetime(2026, 7, 1, 9, 0), NEW_YORK)  # Google has the wrong day
    result = audit("IMG_20260704_090000.jpg", stored, zone="America/New_York")
    assert result.category is Category.DATE_MISMATCH
    assert result.proposed == local(datetime(2026, 7, 4, 9, 0), NEW_YORK)
    assert "America/New_York" in result.explanation


def test_photo_without_location_uses_the_default_zone() -> None:
    taken = local(datetime(2026, 7, 4, 9, 0))
    result = audit("IMG_20260704_090000.jpg", taken)
    assert result.category is Category.MATCH
    assert result.timezone_assumption is not None
    assert "Europe/Zurich, default" in result.timezone_assumption


def test_unknown_photo_zone_is_a_processing_error_not_a_guess() -> None:
    result = audit("IMG_20260704_090000.jpg", local(datetime(2026, 7, 4, 9, 0)), zone="Mars/Base")
    assert result.category is Category.PROCESSING_ERROR
