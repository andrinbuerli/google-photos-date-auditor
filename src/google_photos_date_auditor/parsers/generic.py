"""Common camera, screenshot and export conventions that encode local wall-clock time."""

from __future__ import annotations

import re

from google_photos_date_auditor.models import Confidence, Precision, TimeBasis
from google_photos_date_auditor.parsers.base import (
    EXTENSION,
    SUFFIX,
    FilenameParser,
    InvalidFilenameDate,
    ParsedTimestamp,
    ParseOutcome,
    RegexParser,
    build_wall_time,
)

_DATE = r"(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})"
_TIME = r"(?P<hour>\d{2})(?P<minute>\d{2})(?P<second>\d{2})"
_LOCAL_NOTE = "local wall-clock time, interpreted in the configured timezone"


def camera_parser(
    name: str, prefixes: str, confidence: Confidence, description: str
) -> RegexParser:
    """``<PREFIX>_YYYYMMDD_HHMMSS`` names written by camera apps in local time.

    Args:
        name: Convention identifier.
        prefixes: Regex alternation of accepted prefixes, e.g. ``"IMG|MVIMG"``.
        confidence: Confidence assigned to matches.
        description: Human-readable convention description.
    """
    return RegexParser(
        name,
        rf"(?:{prefixes})_{_DATE}_{_TIME}{SUFFIX}{EXTENSION}",
        precision=Precision.SECOND,
        basis=TimeBasis.LOCAL,
        confidence=confidence,
        timezone_note=_LOCAL_NOTE,
        description=description,
    )


def screenshot_parser() -> RegexParser:
    """Android ``Screenshot_YYYYMMDD[-_]HHMMSS[_App]`` names in local time."""
    return RegexParser(
        "screenshot",
        rf"Screenshot_{_DATE}[-_]{_TIME}(?:_[A-Za-z][\w.]*?)?{SUFFIX}{EXTENSION}",
        precision=Precision.SECOND,
        basis=TimeBasis.LOCAL,
        confidence=Confidence.HIGH,
        timezone_note=_LOCAL_NOTE,
        description="Android screenshot filename (local time)",
    )


def bare_datetime_parser() -> RegexParser:
    """Bare ``YYYYMMDD_HHMMSS`` names (e.g. Samsung camera) in local time."""
    return RegexParser(
        "bare_datetime",
        rf"{_DATE}_{_TIME}{SUFFIX}{EXTENSION}",
        precision=Precision.SECOND,
        basis=TimeBasis.LOCAL,
        confidence=Confidence.MEDIUM,
        timezone_note=_LOCAL_NOTE,
        description="bare date_time filename (local time, e.g. Samsung camera)",
    )


def dropbox_parser() -> RegexParser:
    """Dropbox-style ``YYYY-MM-DD HH.MM.SS`` names in local time."""
    return RegexParser(
        "dropbox_datetime",
        r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2}) "
        rf"(?P<hour>\d{{2}})\.(?P<minute>\d{{2}})\.(?P<second>\d{{2}}){SUFFIX}{EXTENSION}",
        precision=Precision.SECOND,
        basis=TimeBasis.LOCAL,
        confidence=Confidence.MEDIUM,
        timezone_note=_LOCAL_NOTE,
        description="Dropbox camera-upload filename (local time)",
    )


class EmbeddedDateTimeParser(FilenameParser):
    """Fallback: exactly one ``YYYYMMDD[_-]HHMMSS`` group anywhere in the name.

    Matches are LOW confidence because an arbitrary prefix gives no evidence the digits are a
    capture time. Names containing more than one candidate group are ambiguous and rejected.
    """

    name = "embedded_datetime"
    _regex = re.compile(rf"(?<!\d){_DATE}[_-]{_TIME}(?!\d)")

    def parse(self, filename: str) -> ParseOutcome | None:
        """See :meth:`FilenameParser.parse`."""
        matches = list(self._regex.finditer(filename))
        if len(matches) != 1:
            return None
        groups = matches[0].groupdict()
        wall = build_wall_time(
            groups["year"],
            groups["month"],
            groups["day"],
            groups["hour"],
            groups["minute"],
            groups["second"],
        )
        if isinstance(wall, str):
            return InvalidFilenameDate(
                convention=self.name, explanation=f"embedded date-time: {wall}"
            )
        return ParsedTimestamp(
            convention=self.name,
            wall_time=wall,
            precision=Precision.SECOND,
            basis=TimeBasis.LOCAL,
            confidence=Confidence.LOW,
            timezone_note=_LOCAL_NOTE,
            explanation=(
                "date-time embedded in an unrecognised filename; it may not be the capture time; "
                f"encoded {wall.isoformat(sep=' ')}"
            ),
        )
