"""Google Pixel camera filenames such as ``PXL_20261128_142341214.jpg``.

The Pixel camera app writes ``PXL_YYYYMMDD_HHMMSSmmm`` in UTC (unlike most Android camera apps,
which use local time), optionally followed by mode tags such as ``.PORTRAIT``, ``.MP``,
``.NIGHT`` or ``.RAW-01.COVER``.
"""

from google_photos_date_auditor.models import Confidence, Precision, TimeBasis
from google_photos_date_auditor.parsers.base import EXTENSION, SUFFIX, RegexParser

_MODE_TAGS = r"(?:\.[A-Z][A-Z0-9]*(?:-\d+)?)*"


def pixel_parser() -> RegexParser:
    """Pixel ``PXL_YYYYMMDD_HHMMSSmmm`` names: UTC, millisecond precision, high confidence."""
    return RegexParser(
        "google_pixel",
        rf"PXL_(?P<year>\d{{4}})(?P<month>\d{{2}})(?P<day>\d{{2}})_"
        rf"(?P<hour>\d{{2}})(?P<minute>\d{{2}})(?P<second>\d{{2}})(?P<ms>\d{{3}})"
        rf"{_MODE_TAGS}{SUFFIX}{EXTENSION}",
        precision=Precision.MILLISECOND,
        basis=TimeBasis.UTC,
        confidence=Confidence.HIGH,
        timezone_note="UTC (Google Pixel camera convention)",
        description="Google Pixel camera filename (UTC)",
    )
