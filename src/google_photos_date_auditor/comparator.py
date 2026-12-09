"""Compare Google Photos capture times with filename timestamps and classify the result.

This module only detects and describes disagreements and proposes a corrected capture time where
one is well defined. Whether a proposal is *safe to apply* is decided separately by
:mod:`google_photos_date_auditor.planner`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from google_photos_date_auditor.models import (
    AuditResult,
    CaptureTime,
    Category,
    Confidence,
    MediaRecord,
    Precision,
    TimeBasis,
)
from google_photos_date_auditor.parsers import InvalidFilenameDate, ParsedTimestamp, ParserRegistry

logger = logging.getLogger(__name__)

#: Filename timestamps further than this beyond the reference time are rejected as invalid.
FUTURE_SKEW = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class ComparisonSettings:
    """Inputs that control comparison.

    Attributes:
        timezone: Default zone for local wall-clock filenames, used for photos without a zone
            of their own (:attr:`.MediaRecord.zone`, from the photo's location). ``None``
            when no default was chosen: such photos then become ``PROCESSING_ERROR``.
        tolerance_seconds: Maximum absolute difference, in seconds, still counted as a match for
            second- and millisecond-precision filenames. Must be >= 0.
        reference_time: Aware "now" used to reject filename timestamps in the future.
    """

    timezone: ZoneInfo | None
    tolerance_seconds: float
    reference_time: datetime

    def __post_init__(self) -> None:
        if self.tolerance_seconds < 0:
            raise ValueError("tolerance_seconds must be >= 0")
        if self.reference_time.utcoffset() is None:
            raise ValueError("reference_time must be timezone-aware")


@dataclass(frozen=True, slots=True)
class _Resolution:
    """Result of mapping a naive local wall time to instants in a zone."""

    instants: tuple[datetime, ...]
    problem: str | None  # "nonexistent", "ambiguous" or None


def resolve_local(wall: datetime, zone: ZoneInfo) -> _Resolution:
    """Map a naive wall time to the instants it denotes in ``zone``.

    Returns:
        One instant normally; none (problem ``"nonexistent"``) inside a DST gap; two
        (problem ``"ambiguous"``) inside a DST overlap, earlier instant first.
    """
    first = wall.replace(tzinfo=zone, fold=0)
    second = wall.replace(tzinfo=zone, fold=1)
    round_trip = first.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
    if round_trip != wall:
        return _Resolution((), "nonexistent")
    if first.utcoffset() != second.utcoffset():
        instants = sorted({first.astimezone(UTC), second.astimezone(UTC)})
        return _Resolution(tuple(instants), "ambiguous")
    return _Resolution((first,), None)


def audit_record(
    record: MediaRecord, registry: ParserRegistry, settings: ComparisonSettings
) -> AuditResult:
    """Classify one record; never raises.

    Unexpected exceptions are logged and returned as ``PROCESSING_ERROR`` so one bad item cannot
    abort a scan of a large library.
    """
    try:
        return _audit(record, registry, settings)
    except Exception as exc:  # noqa: BLE001 - one item's failure must not stop the scan
        logger.exception("processing failed for %s", record.media_key)
        return _base(record, Category.PROCESSING_ERROR, f"{type(exc).__name__}: {exc}")


def _base(record: MediaRecord, category: Category, explanation: str) -> AuditResult:
    return AuditResult(
        media_key=record.media_key,
        dedup_key=record.dedup_key,
        filename=record.filename,
        url=record.url,
        category=category,
        explanation=explanation,
        google_time=record.capture,
        is_archived=record.is_archived,
        is_owned=record.is_owned,
    )


def _audit(
    record: MediaRecord, registry: ParserRegistry, settings: ComparisonSettings
) -> AuditResult:
    if not record.filename:
        return _base(record, Category.MISSING_METADATA, "Google Photos returned no filename")
    if record.capture is None:
        return _base(record, Category.MISSING_METADATA, "Google Photos returned no capture time")

    outcome = registry.parse(record.filename)
    if outcome is None:
        return _base(
            record, Category.UNRECOGNIZED_FILENAME, "filename matches no known date convention"
        )
    if isinstance(outcome, InvalidFilenameDate):
        result = _base(record, Category.INVALID_FILENAME_DATE, outcome.explanation)
        return replace(result, convention=outcome.convention)

    if record.zone is not None:
        # An unknown name raises ZoneInfoNotFoundError: a PROCESSING_ERROR, never a guess.
        zone = ZoneInfo(record.zone)
        zone_source = "from the photo's location"
    elif settings.timezone is not None:
        zone = settings.timezone
        zone_source = "default"
    else:
        raise ValueError("the photo has no location and no default timezone was chosen")
    result = replace(
        _base(record, Category.MATCH, outcome.explanation),
        convention=outcome.convention,
        confidence=outcome.confidence,
        precision=outcome.precision,
        timezone_assumption=_assumption(outcome, zone, zone_source),
        filename_time=_filename_iso(outcome),
        is_whatsapp=outcome.is_whatsapp,
    )
    future = _future_problem(outcome, settings, zone)
    if future:
        return replace(result, category=Category.INVALID_FILENAME_DATE, explanation=future)

    if outcome.precision is Precision.DAY:
        return _compare_date(result, outcome, record.capture, settings, zone)
    if outcome.basis is TimeBasis.UTC:
        return _compare_utc(result, outcome, record.capture, settings, zone)
    return _compare_local(result, outcome, record.capture, settings, zone)


def _assumption(parsed: ParsedTimestamp, zone: ZoneInfo, source: str) -> str:
    if parsed.basis is TimeBasis.UTC:
        return parsed.timezone_note
    return f"{parsed.timezone_note} ({zone.key}, {source})"


def _filename_iso(parsed: ParsedTimestamp) -> str:
    if parsed.precision is Precision.DAY:
        return parsed.wall_time.date().isoformat()
    spec = "milliseconds" if parsed.precision is Precision.MILLISECOND else "seconds"
    if parsed.basis is TimeBasis.UTC:
        return parsed.wall_time.replace(tzinfo=UTC).isoformat(timespec=spec)
    return parsed.wall_time.isoformat(timespec=spec)


def _future_problem(
    parsed: ParsedTimestamp, settings: ComparisonSettings, zone: ZoneInfo
) -> str | None:
    limit = settings.reference_time + FUTURE_SKEW
    if parsed.basis is TimeBasis.UTC:
        future = parsed.wall_time.replace(tzinfo=UTC) > limit
    else:
        local_limit = limit.astimezone(zone).replace(tzinfo=None)
        if parsed.precision is Precision.DAY:
            future = parsed.wall_time.date() > local_limit.date()
        else:
            future = parsed.wall_time > local_limit
    if future:
        return f"filename timestamp {_filename_iso(parsed)} lies in the future; refusing to use it"
    return None


def _display_zone(capture: CaptureTime, zone: ZoneInfo) -> tzinfo:
    """Zone Google Photos displays the item in: its stored offset, else the configured zone."""
    if capture.offset_seconds is None:
        return zone
    return timezone(timedelta(seconds=capture.offset_seconds))


def _stored_offset_is_configured_zone(capture: CaptureTime, zone: ZoneInfo) -> bool:
    if capture.offset_seconds is None:
        return True
    expected = capture.utc.astimezone(zone).utcoffset()
    return expected is not None and int(expected.total_seconds()) == capture.offset_seconds


def _truncate_to_second(value: datetime) -> datetime:
    return value.replace(microsecond=0)


def _classify(google_wall: datetime, filename_wall: datetime, tolerance: float) -> Category:
    """Pick the mismatch category from two naive wall times in the same zone."""
    date_differs = google_wall.date() != filename_wall.date()
    tod_google = google_wall - datetime.combine(google_wall.date(), time())
    tod_file = filename_wall - datetime.combine(filename_wall.date(), time())
    time_differs = abs((tod_google - tod_file).total_seconds()) > tolerance
    if date_differs and time_differs:
        return Category.DATE_AND_TIME_MISMATCH
    if date_differs:
        return Category.DATE_MISMATCH
    return Category.TIME_MISMATCH


def _mismatch(
    result: AuditResult,
    category: Category,
    explanation: str,
    difference: float | None,
    proposed: CaptureTime | None,
) -> AuditResult:
    if result.confidence is Confidence.LOW and category is not Category.AMBIGUOUS_TIMEZONE:
        explanation = f"{explanation}; low-confidence convention ({category.value})"
        category = Category.LOW_CONFIDENCE
    return replace(
        result,
        category=category,
        explanation=explanation,
        difference_seconds=difference,
        proposed=proposed,
    )


def _compare_utc(
    result: AuditResult,
    parsed: ParsedTimestamp,
    capture: CaptureTime,
    settings: ComparisonSettings,
    zone: ZoneInfo,
) -> AuditResult:
    file_instant = parsed.wall_time.replace(tzinfo=UTC)
    difference = (capture.utc - file_instant).total_seconds()
    if abs(difference) <= settings.tolerance_seconds:
        return replace(
            result,
            difference_seconds=difference,
            explanation=f"{parsed.explanation}; matches Google Photos within tolerance",
        )
    display = _display_zone(capture, zone)
    google_wall = capture.utc.astimezone(display).replace(tzinfo=None)
    file_wall = file_instant.astimezone(display).replace(tzinfo=None)
    category = _classify(google_wall, file_wall, settings.tolerance_seconds)
    target = _truncate_to_second(file_instant)
    if capture.offset_seconds is not None:
        offset = capture.offset_seconds
        offset_note = "keeping the stored offset"
    else:
        utcoffset = target.astimezone(zone).utcoffset()
        assert utcoffset is not None  # ZoneInfo always yields an offset for aware datetimes
        offset = int(utcoffset.total_seconds())
        offset_note = f"using the {zone.key} offset"
    proposed = CaptureTime.from_datetime(target.astimezone(timezone(timedelta(seconds=offset))))
    explanation = (
        f"{parsed.explanation}; Google Photos differs by {difference:+.0f}s; "
        f"proposing the filename's UTC instant, {offset_note}"
    )
    return _mismatch(result, category, explanation, difference, proposed)


def _compare_local(
    result: AuditResult,
    parsed: ParsedTimestamp,
    capture: CaptureTime,
    settings: ComparisonSettings,
    zone: ZoneInfo,
) -> AuditResult:
    tolerance = settings.tolerance_seconds
    wall = parsed.wall_time
    stored = capture.local
    if stored is not None:
        stored_difference = (stored.replace(tzinfo=None) - wall).total_seconds()
        if abs(stored_difference) <= tolerance:
            return replace(
                result,
                difference_seconds=stored_difference,
                explanation=f"{parsed.explanation}; matches the item's stored offset wall clock",
            )

    zone_key = zone.key
    resolution = resolve_local(wall, zone)
    for instant in resolution.instants:
        difference = (capture.utc - instant).total_seconds()
        if abs(difference) <= tolerance:
            return replace(
                result,
                difference_seconds=difference,
                explanation=f"{parsed.explanation}; matches Google Photos in {zone_key}",
            )

    if resolution.problem == "nonexistent":
        return _mismatch(
            result,
            Category.AMBIGUOUS_TIMEZONE,
            f"{parsed.explanation}; {wall.isoformat(sep=' ')} does not exist in {zone_key} "
            "(DST gap); not proposing a correction",
            None,
            None,
        )
    if resolution.problem == "ambiguous":
        difference = (capture.utc - resolution.instants[0]).total_seconds()
        return _mismatch(
            result,
            Category.AMBIGUOUS_TIMEZONE,
            f"{parsed.explanation}; {wall.isoformat(sep=' ')} is ambiguous in {zone_key} "
            "(DST overlap); not proposing a correction",
            difference,
            None,
        )
    instant = resolution.instants[0]
    difference = (capture.utc - instant).total_seconds()
    if not _stored_offset_is_configured_zone(capture, zone):
        return _mismatch(
            result,
            Category.AMBIGUOUS_TIMEZONE,
            f"{parsed.explanation}; item's stored offset {capture.isoformat()[-6:]} is not "
            f"{zone_key}, so the filename's zone is unknown; not proposing a correction",
            difference,
            None,
        )
    google_wall = capture.utc.astimezone(zone).replace(tzinfo=None)
    category = _classify(google_wall, wall, tolerance)
    explanation = (
        f"{parsed.explanation}; Google Photos differs by {difference:+.0f}s; "
        f"proposing the filename time in {zone_key}"
    )
    return _mismatch(result, category, explanation, difference, CaptureTime.from_datetime(instant))


def _compare_date(
    result: AuditResult,
    parsed: ParsedTimestamp,
    capture: CaptureTime,
    settings: ComparisonSettings,
    zone: ZoneInfo,
) -> AuditResult:
    display = _display_zone(capture, zone)
    google_local = capture.utc.astimezone(display)
    file_date: date = parsed.wall_time.date()
    if google_local.date() == file_date:
        return replace(
            result,
            difference_seconds=0.0,
            explanation=f"{parsed.explanation}; calendar date matches Google Photos",
        )
    new_wall = datetime.combine(file_date, google_local.time().replace(tzinfo=None, microsecond=0))
    day_difference = (google_local.date() - file_date).days
    difference = float(day_difference * 86400)
    note = f"date differs by {day_difference:+d} day(s); keeping the existing time of day"

    if _stored_offset_is_configured_zone(capture, zone):
        resolution = resolve_local(new_wall, zone)
        if resolution.problem is not None:
            return _mismatch(
                result,
                Category.AMBIGUOUS_TIMEZONE,
                f"{parsed.explanation}; {note}, but {new_wall.isoformat(sep=' ')} is "
                f"{'nonexistent' if resolution.problem == 'nonexistent' else 'ambiguous'} in "
                f"{zone.key}; not proposing a correction",
                difference,
                None,
            )
        target = resolution.instants[0]
    else:
        target = new_wall.replace(tzinfo=display)
        note += ", keeping the item's stored offset"
    proposed = CaptureTime.from_datetime(target)
    difference = (capture.utc - target).total_seconds()

    explanation = f"{parsed.explanation}; {note}"
    if parsed.is_whatsapp and google_local.date() < file_date:
        explanation += (
            "; Google Photos' date is earlier than the WhatsApp date, so it may be the genuine "
            "capture date (WhatsApp names files by receive/save date)"
        )
        result = replace(result, confidence=Confidence.LOW)
    return _mismatch(result, Category.DATE_MISMATCH, explanation, difference, proposed)
