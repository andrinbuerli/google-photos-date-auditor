"""Parser interface, result types and shared regex fragments for filename conventions."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

from google_photos_date_auditor.models import Confidence, Precision, TimeBasis

#: Earliest year a digital-camera filename is believed; older years are reported as invalid.
MIN_PLAUSIBLE_YEAR = 1990
#: Latest year accepted by parsers; the comparator also rejects timestamps in the future.
MAX_PLAUSIBLE_YEAR = 2100

#: Suffixes that do not change the encoded timestamp: duplicate counters ("(1)", " (2)", "_1"),
#: Google Photos edit copies ("~2"), and common editor markers ("-edited", "-EFFECTS", ...).
SUFFIX = (
    r"(?:"
    r"~\d{1,3}"
    r"|\s?\(\d{1,3}\)"
    r"|[-_](?:edited|edit|bearbeitet|effects|collage|animation|hdr|\d{1,3})"
    r")*"
)
#: Optional file extension.
EXTENSION = r"(?:\.[A-Za-z0-9]{1,5})?"


@dataclass(frozen=True, slots=True)
class ParsedTimestamp:
    """A timestamp successfully extracted from a filename.

    Attributes:
        convention: Stable identifier of the naming convention, e.g. ``"google_pixel"``.
        wall_time: Naive wall-clock time encoded in the filename. For ``Precision.DAY`` the
            time part is midnight and carries no meaning. Interpret it via ``basis``.
        precision: Resolution of the encoded timestamp.
        basis: Whether ``wall_time`` is UTC or a local wall clock of unknown zone.
        confidence: How reliably this convention reflects the capture time.
        timezone_note: Human-readable timezone assumption.
        explanation: Human-readable account of how the filename was parsed.
        is_whatsapp: True for WhatsApp names, whose dates may be receive/save dates.
    """

    convention: str
    wall_time: datetime
    precision: Precision
    basis: TimeBasis
    confidence: Confidence
    timezone_note: str
    explanation: str
    is_whatsapp: bool = False


@dataclass(frozen=True, slots=True)
class InvalidFilenameDate:
    """A filename follows a known convention but encodes an impossible date or time.

    Attributes:
        convention: Identifier of the matched convention.
        explanation: Why the encoded value was rejected.
    """

    convention: str
    explanation: str


ParseOutcome = ParsedTimestamp | InvalidFilenameDate


def basename(filename: str) -> str:
    """Strip POSIX and Windows directory components and surrounding whitespace."""
    return re.split(r"[\\/]", filename.strip())[-1]


def build_wall_time(
    year: str,
    month: str,
    day: str,
    hour: str = "0",
    minute: str = "0",
    second: str = "0",
    millisecond: str = "0",
) -> datetime | str:
    """Validate digit groups and build a naive datetime.

    Returns:
        The datetime, or a string explaining why the components are invalid. Leap seconds
        (second 60) and years outside ``MIN_PLAUSIBLE_YEAR``..``MAX_PLAUSIBLE_YEAR`` are invalid.
    """
    y = int(year)
    if not MIN_PLAUSIBLE_YEAR <= y <= MAX_PLAUSIBLE_YEAR:
        return f"year {y} is outside the plausible range {MIN_PLAUSIBLE_YEAR}-{MAX_PLAUSIBLE_YEAR}"
    try:
        return datetime(
            y, int(month), int(day), int(hour), int(minute), int(second), int(millisecond) * 1000
        )
    except ValueError as exc:
        return f"{year}-{month}-{day} {hour}:{minute}:{second} is not a valid date/time ({exc})"


class FilenameParser(ABC):
    """A recogniser for one filename convention.

    Subclasses set ``name`` (unique in a registry) and implement :meth:`parse`.
    """

    name: str

    @abstractmethod
    def parse(self, filename: str) -> ParseOutcome | None:
        """Parse a bare filename (no directories).

        Returns:
            ``None`` if the convention does not apply, :class:`InvalidFilenameDate` if it applies
            but the encoded date is impossible, otherwise :class:`ParsedTimestamp`. Must not raise
            for any input string.
        """


class RegexParser(FilenameParser):
    """Parser driven by one regular expression with named groups.

    The pattern must define groups ``year``, ``month``, ``day`` and may define ``hour``,
    ``minute``, ``second`` and ``ms``. It is matched against the whole basename, case-insensitively.

    Args:
        name: Convention identifier.
        pattern: Regular expression (full match).
        precision: Precision of the encoded timestamp.
        basis: Interpretation of the wall clock.
        confidence: Confidence assigned to matches.
        timezone_note: Text describing the timezone assumption.
        description: Text describing the convention, used in explanations.
        is_whatsapp: Whether matches are WhatsApp filenames.
    """

    def __init__(
        self,
        name: str,
        pattern: str,
        *,
        precision: Precision,
        basis: TimeBasis,
        confidence: Confidence,
        timezone_note: str,
        description: str,
        is_whatsapp: bool = False,
    ) -> None:
        self.name = name
        self._regex = re.compile(pattern, re.IGNORECASE)
        self._precision = precision
        self._basis = basis
        self._confidence = confidence
        self._timezone_note = timezone_note
        self._description = description
        self._is_whatsapp = is_whatsapp

    def parse(self, filename: str) -> ParseOutcome | None:
        """See :meth:`FilenameParser.parse`."""
        match = self._regex.fullmatch(filename)
        if match is None:
            return None
        groups = match.groupdict()
        wall = build_wall_time(
            groups["year"],
            groups["month"],
            groups["day"],
            groups.get("hour") or "0",
            groups.get("minute") or "0",
            groups.get("second") or "0",
            groups.get("ms") or "0",
        )
        if isinstance(wall, str):
            return InvalidFilenameDate(
                convention=self.name, explanation=f"{self._description}: {wall}"
            )
        return ParsedTimestamp(
            convention=self.name,
            wall_time=wall,
            precision=self._precision,
            basis=self._basis,
            confidence=self._confidence,
            timezone_note=self._timezone_note,
            explanation=f"{self._description}; encoded {_format(wall, self._precision)}",
            is_whatsapp=self._is_whatsapp,
        )


def _format(value: datetime, precision: Precision) -> str:
    if precision is Precision.DAY:
        return value.date().isoformat()
    if precision is Precision.MILLISECOND:
        return value.isoformat(sep=" ", timespec="milliseconds")
    return value.isoformat(sep=" ", timespec="seconds")
