"""Core data models shared by scanning, comparison, planning and mutation.

All instants are stored as integer epoch milliseconds in UTC plus an optional display offset in
seconds east of UTC, which is how Google Photos itself stores capture times. Helpers convert to
timezone-aware :class:`datetime.datetime` objects; naive datetimes never leave a parser.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from enum import StrEnum
from typing import Any


class Category(StrEnum):
    """Classification of one audited image."""

    MATCH = "MATCH"
    DATE_MISMATCH = "DATE_MISMATCH"
    TIME_MISMATCH = "TIME_MISMATCH"
    DATE_AND_TIME_MISMATCH = "DATE_AND_TIME_MISMATCH"
    UNRECOGNIZED_FILENAME = "UNRECOGNIZED_FILENAME"
    INVALID_FILENAME_DATE = "INVALID_FILENAME_DATE"
    MISSING_METADATA = "MISSING_METADATA"
    AMBIGUOUS_TIMEZONE = "AMBIGUOUS_TIMEZONE"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    PROCESSING_ERROR = "PROCESSING_ERROR"


def category_slug(category: Category) -> str:
    """The command-line spelling of ``category``, e.g. ``date-mismatch``."""
    return category.value.lower().replace("_", "-")


def parse_category(name: str) -> Category:
    """Read a category as typed on the command line.

    Case is ignored and ``-`` equals ``_``, so ``date-mismatch`` and ``DATE_MISMATCH`` both
    name :attr:`Category.DATE_MISMATCH`.

    Raises:
        ValueError: If ``name`` is no category; the message lists the valid spellings.
    """
    key = name.strip().upper().replace("-", "_")
    try:
        return Category(key)
    except ValueError:
        choices = ", ".join(category_slug(c) for c in Category)
        raise ValueError(f"unknown category {key!r}; use one of {choices}") from None


#: Categories where the filename timestamp disagrees with Google Photos.
MISMATCH_CATEGORIES = frozenset(
    {
        Category.DATE_MISMATCH,
        Category.TIME_MISMATCH,
        Category.DATE_AND_TIME_MISMATCH,
        Category.LOW_CONFIDENCE,
        Category.AMBIGUOUS_TIMEZONE,
    }
)

#: Categories where no comparison could be made at all.
UNCHECKED_CATEGORIES = frozenset(
    {
        Category.UNRECOGNIZED_FILENAME,
        Category.INVALID_FILENAME_DATE,
        Category.MISSING_METADATA,
        Category.PROCESSING_ERROR,
    }
)


class Confidence(StrEnum):
    """How much a filename convention can be trusted to encode the capture time."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Precision(StrEnum):
    """Resolution of the timestamp encoded in a filename."""

    DAY = "day"
    SECOND = "second"
    MILLISECOND = "millisecond"


class TimeBasis(StrEnum):
    """How the wall-clock time in a filename maps to an instant."""

    UTC = "utc"
    LOCAL = "local"


@dataclass(frozen=True, slots=True)
class CaptureTime:
    """A capture instant as Google Photos stores it.

    Attributes:
        timestamp_ms: Instant in integer milliseconds since the Unix epoch (UTC).
        offset_seconds: Display offset east of UTC in seconds, or ``None`` when Google Photos
            has no offset for the item.
    """

    timestamp_ms: int
    offset_seconds: int | None

    @classmethod
    def from_datetime(cls, value: datetime) -> CaptureTime:
        """Build a capture time from an aware datetime, keeping its UTC offset.

        Raises:
            ValueError: If ``value`` is naive.
        """
        offset = value.utcoffset()
        if offset is None:
            raise ValueError("CaptureTime.from_datetime needs a timezone-aware datetime")
        delta = value.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
        timestamp_ms = delta // timedelta(milliseconds=1)
        return cls(timestamp_ms=timestamp_ms, offset_seconds=int(offset.total_seconds()))

    @property
    def utc(self) -> datetime:
        """The instant as an aware UTC datetime."""
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=self.timestamp_ms)

    @property
    def local(self) -> datetime | None:
        """The instant in its stored display offset, or ``None`` without an offset."""
        if self.offset_seconds is None:
            return None
        return self.utc.astimezone(timezone(timedelta(seconds=self.offset_seconds)))

    def isoformat(self) -> str:
        """ISO 8601 text in the stored offset, or in UTC when there is no offset."""
        value = self.local or self.utc
        return value.isoformat(timespec="milliseconds")

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable form; inverse of :meth:`from_dict`."""
        return {
            "timestamp_ms": self.timestamp_ms,
            "offset_seconds": self.offset_seconds,
            "iso": self.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CaptureTime:
        """Parse the output of :meth:`to_dict`.

        Raises:
            ValueError: If fields are missing or have the wrong type.
        """
        timestamp_ms = data.get("timestamp_ms")
        offset = data.get("offset_seconds")
        if not isinstance(timestamp_ms, int) or isinstance(timestamp_ms, bool):
            raise ValueError(f"timestamp_ms must be an integer, got {timestamp_ms!r}")
        if offset is not None and (not isinstance(offset, int) or isinstance(offset, bool)):
            raise ValueError(f"offset_seconds must be an integer or null, got {offset!r}")
        return cls(timestamp_ms=timestamp_ms, offset_seconds=offset)


@dataclass(frozen=True, slots=True)
class LibraryItem:
    """One entry from library enumeration (no filename yet).

    Attributes:
        media_key: Google Photos' unique, stable media identifier.
        dedup_key: Identifier the mutation endpoint expects for this item.
        capture: Capture time as listed, or ``None`` if the listing lacked it.
        is_archived: Whether the item is archived.
        is_video: Whether the item is a video (videos are not audited).
        is_owned: Whether the signed-in account owns the item (shared items are read-only).
        zone: IANA zone at the photo's location (from its GPS metadata), or ``None``.
    """

    media_key: str
    dedup_key: str | None
    capture: CaptureTime | None
    is_archived: bool = False
    is_video: bool = False
    is_owned: bool = True
    zone: str | None = None


@dataclass(frozen=True, slots=True)
class ItemDetails:
    """Per-item metadata from a detail lookup.

    Attributes:
        media_key: Item identifier.
        filename: Original filename as uploaded, or ``None`` if Google Photos returned none.
        capture: Current capture time, or ``None`` if not returned.
    """

    media_key: str
    filename: str | None
    capture: CaptureTime | None


@dataclass(frozen=True, slots=True)
class MediaRecord:
    """Everything known locally about one image, as fed to the comparator.

    ``zone`` is the IANA zone at the photo's location, or ``None`` when it has no location;
    the comparator then uses the default zone.
    """

    media_key: str
    dedup_key: str | None
    filename: str | None
    capture: CaptureTime | None
    url: str
    is_archived: bool = False
    is_owned: bool = True
    zone: str | None = None


@dataclass(frozen=True, slots=True)
class AuditResult:
    """Outcome of comparing one image's filename against its Google Photos capture time.

    Attributes:
        media_key: Item identifier.
        dedup_key: Mutation identifier, needed to apply a correction.
        filename: Filename that was parsed, if any.
        url: Link to the item in the Google Photos web UI.
        category: Classification.
        explanation: Human-readable reasoning for the classification.
        convention: Name of the matching filename convention, if any.
        confidence: Confidence of the convention, if any.
        precision: Precision of the filename timestamp, if any.
        timezone_assumption: How the filename's wall clock was interpreted.
        google_time: Capture time currently stored in Google Photos.
        filename_time: Timestamp encoded in the filename, as ISO 8601 text.
        difference_seconds: Google time minus filename time in seconds, if comparable.
        proposed: Proposed new capture time, or ``None`` if no safe proposal exists.
        is_whatsapp: Whether the filename follows WhatsApp's convention.
        is_archived: Whether the item is archived.
        is_owned: Whether the signed-in account owns the item.
    """

    media_key: str
    dedup_key: str | None
    filename: str | None
    url: str
    category: Category
    explanation: str
    convention: str | None = None
    confidence: Confidence | None = None
    precision: Precision | None = None
    timezone_assumption: str | None = None
    google_time: CaptureTime | None = None
    filename_time: str | None = None
    difference_seconds: float | None = None
    proposed: CaptureTime | None = None
    is_whatsapp: bool = False
    is_archived: bool = False
    is_owned: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Lossless JSON-serialisable form; inverse of :meth:`from_dict`."""
        return {
            "media_key": self.media_key,
            "dedup_key": self.dedup_key,
            "filename": self.filename,
            "url": self.url,
            "category": self.category.value,
            "explanation": self.explanation,
            "convention": self.convention,
            "confidence": self.confidence.value if self.confidence else None,
            "precision": self.precision.value if self.precision else None,
            "timezone_assumption": self.timezone_assumption,
            "google_time": self.google_time.to_dict() if self.google_time else None,
            "filename_time": self.filename_time,
            "difference_seconds": self.difference_seconds,
            "proposed": self.proposed.to_dict() if self.proposed else None,
            "is_whatsapp": self.is_whatsapp,
            "is_archived": self.is_archived,
            "is_owned": self.is_owned,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuditResult:
        """Rebuild a result from :meth:`to_dict` output.

        Raises:
            KeyError: If a required field is missing.
            ValueError: If an enum or capture time field is invalid.
        """
        google = data.get("google_time")
        proposed = data.get("proposed")
        confidence = data.get("confidence")
        precision = data.get("precision")
        return cls(
            media_key=data["media_key"],
            dedup_key=data.get("dedup_key"),
            filename=data.get("filename"),
            url=data["url"],
            category=Category(data["category"]),
            explanation=data["explanation"],
            convention=data.get("convention"),
            confidence=Confidence(confidence) if confidence else None,
            precision=Precision(precision) if precision else None,
            timezone_assumption=data.get("timezone_assumption"),
            google_time=CaptureTime.from_dict(google) if google else None,
            filename_time=data.get("filename_time"),
            difference_seconds=data.get("difference_seconds"),
            proposed=CaptureTime.from_dict(proposed) if proposed else None,
            is_whatsapp=bool(data.get("is_whatsapp", False)),
            is_archived=bool(data.get("is_archived", False)),
            is_owned=bool(data.get("is_owned", True)),
        )

    def to_row(self) -> dict[str, Any]:
        """Flat dictionary for CSV export; keys match :data:`RESULT_COLUMNS`."""
        return {
            "media_key": self.media_key,
            "filename": self.filename or "",
            "url": self.url,
            "category": self.category.value,
            "convention": self.convention or "",
            "confidence": self.confidence.value if self.confidence else "",
            "precision": self.precision.value if self.precision else "",
            "timezone_assumption": self.timezone_assumption or "",
            "google_time": self.google_time.isoformat() if self.google_time else "",
            "filename_time": self.filename_time or "",
            "difference_seconds": (
                "" if self.difference_seconds is None else f"{self.difference_seconds:.3f}"
            ),
            "proposed_time": self.proposed.isoformat() if self.proposed else "",
            "is_whatsapp": self.is_whatsapp,
            "is_archived": self.is_archived,
            "is_owned": self.is_owned,
            "explanation": self.explanation,
        }


RESULT_COLUMNS = [
    "media_key",
    "filename",
    "url",
    "category",
    "convention",
    "confidence",
    "precision",
    "timezone_assumption",
    "google_time",
    "filename_time",
    "difference_seconds",
    "proposed_time",
    "is_whatsapp",
    "is_archived",
    "is_owned",
    "explanation",
]
