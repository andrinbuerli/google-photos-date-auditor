"""Time zone of a photo from its location, looked up offline.

Google Photos lists a photo's location (from the file's GPS metadata) without any image bytes
being downloaded; the provider converts it to degrees. The zone boundaries ship with
``timezonefinder``, so no location ever leaves the machine.
"""

from __future__ import annotations

import math
import threading
from typing import Any
from zoneinfo import ZoneInfo

import tzlocal
from timezonefinder import TimezoneFinder

_finder: TimezoneFinder | None = None
_lock = threading.Lock()


def zone_for_coordinates(coordinates: Any) -> str | None:
    """IANA zone name (e.g. ``Europe/Zurich``) at a location, or ``None``.

    Args:
        coordinates: ``[latitude, longitude]`` in decimal degrees (providers convert their
            own format first). Anything else (missing, malformed or out of range) gives
            ``None``: a zone is never guessed. Thread-safe.

    Returns:
        The zone name, or ``None`` without a usable location or zone there.
    """
    if not isinstance(coordinates, list | tuple) or len(coordinates) != 2:
        return None
    if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in coordinates):
        return None
    latitude, longitude = (float(v) for v in coordinates)
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    global _finder
    with _lock:
        if _finder is None:
            _finder = TimezoneFinder()
        return _finder.timezone_at(lat=latitude, lng=longitude)


def machine_zone() -> str | None:
    """IANA name of this machine's zone (from ``TZ`` or the system setting), or ``None``.

    Only a suggestion for the person to confirm; never used without asking. ``None`` when the
    zone cannot be determined or is not a known IANA name.
    """
    try:
        name = tzlocal.get_localzone_name()
        if not name:
            return None
        ZoneInfo(name)
    except Exception:  # noqa: BLE001 - any failure only means there is no suggestion
        return None
    return name
