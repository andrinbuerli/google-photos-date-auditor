"""WhatsApp media filenames such as ``IMG-20261129-WA0015.jpg``."""

from google_photos_date_auditor.models import Confidence, Precision, TimeBasis
from google_photos_date_auditor.parsers.base import EXTENSION, SUFFIX, RegexParser


def whatsapp_parser() -> RegexParser:
    """WhatsApp ``IMG-YYYYMMDD-WAnnnn`` names: date only, medium confidence.

    WhatsApp names files by the date the image was received or saved, not when it was taken,
    so results carry ``is_whatsapp`` and corrections need explicit opt-in.
    """
    return RegexParser(
        "whatsapp",
        rf"IMG-(?P<year>\d{{4}})(?P<month>\d{{2}})(?P<day>\d{{2}})-WA\d{{4,}}{SUFFIX}{EXTENSION}",
        precision=Precision.DAY,
        basis=TimeBasis.LOCAL,
        confidence=Confidence.MEDIUM,
        timezone_note=(
            "calendar date in the configured local timezone; the date may be when the image "
            "was received or saved in WhatsApp, not when it was taken"
        ),
        description="WhatsApp filename (date only; may be the received/saved date)",
        is_whatsapp=True,
    )
