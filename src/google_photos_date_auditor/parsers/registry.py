"""Ordered registry of filename parsers."""

from __future__ import annotations

from collections.abc import Iterable

from google_photos_date_auditor.models import Confidence
from google_photos_date_auditor.parsers.base import FilenameParser, ParseOutcome, basename
from google_photos_date_auditor.parsers.generic import (
    EmbeddedDateTimeParser,
    bare_datetime_parser,
    camera_parser,
    dropbox_parser,
    screenshot_parser,
)
from google_photos_date_auditor.parsers.pixel import pixel_parser
from google_photos_date_auditor.parsers.whatsapp import whatsapp_parser


class ParserRegistry:
    """Tries parsers in order; the first that recognises a filename wins.

    Specific conventions must come before generic fallbacks. Names are unique.

    Args:
        parsers: Initial parsers, in priority order.
    """

    def __init__(self, parsers: Iterable[FilenameParser] = ()) -> None:
        self._parsers: list[FilenameParser] = []
        for parser in parsers:
            self.register(parser)

    def register(self, parser: FilenameParser, *, first: bool = False) -> None:
        """Add a parser at the end (lowest priority) or, with ``first``, at the front.

        Raises:
            ValueError: If a parser with the same name is already registered.
        """
        if parser.name in self.names():
            raise ValueError(f"parser {parser.name!r} is already registered")
        if first:
            self._parsers.insert(0, parser)
        else:
            self._parsers.append(parser)

    def names(self) -> list[str]:
        """Registered parser names in priority order."""
        return [parser.name for parser in self._parsers]

    def parsers(self) -> list[FilenameParser]:
        """A copy of the registered parsers in priority order."""
        return list(self._parsers)

    def parse(self, filename: str) -> ParseOutcome | None:
        """Parse a filename or path with the first matching parser.

        Returns:
            The first non-``None`` outcome, or ``None`` if no convention applies.
        """
        name = basename(filename)
        if not name:
            return None
        for parser in self._parsers:
            outcome = parser.parse(name)
            if outcome is not None:
                return outcome
        return None


def default_registry() -> ParserRegistry:
    """A new registry with all built-in conventions, most specific first."""
    return ParserRegistry(
        [
            whatsapp_parser(),
            pixel_parser(),
            camera_parser(
                "camera_img",
                "IMG|MVIMG|PANO",
                Confidence.HIGH,
                "Android camera filename (local time)",
            ),
            camera_parser(
                "camera_dsc",
                "DSC",
                Confidence.MEDIUM,
                "DSC_ date-time camera filename (local time; camera clock zone unknown)",
            ),
            screenshot_parser(),
            bare_datetime_parser(),
            dropbox_parser(),
            EmbeddedDateTimeParser(),
        ]
    )
