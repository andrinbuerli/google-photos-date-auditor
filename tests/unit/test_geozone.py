import math

import pytest

from google_photos_date_auditor.geozone import zone_for_coordinates


@pytest.mark.parametrize(
    ("coordinates", "zone"),
    [
        ([47.3769, 8.5417], "Europe/Zurich"),
        ((40.7128, -74.0060), "America/New_York"),
        ([-33.8688, 151.2093], "Australia/Sydney"),
    ],
)
def test_latitude_longitude_degrees_give_the_iana_zone(coordinates, zone) -> None:
    assert zone_for_coordinates(coordinates) == zone


@pytest.mark.parametrize(
    "coordinates",
    [
        None,
        [],
        [47.0],
        [47.0, 8.0, 1.0],
        "47,8",
        ["47", "8"],
        [True, 8.0],
        [91.0, 8.0],
        [47.0, 181.0],
        [math.nan, 8.0],
        [473769000, 85417000],  # scaled integers are not guessed at
    ],
)
def test_anything_else_has_no_zone(coordinates) -> None:
    assert zone_for_coordinates(coordinates) is None


def test_machine_zone_is_only_a_valid_suggestion(monkeypatch) -> None:
    import tzlocal

    from google_photos_date_auditor.geozone import machine_zone

    monkeypatch.setattr(tzlocal, "get_localzone_name", lambda: "Asia/Tokyo")
    assert machine_zone() == "Asia/Tokyo"
    monkeypatch.setattr(tzlocal, "get_localzone_name", lambda: "Bogus/Zone")
    assert machine_zone() is None

    def broken() -> str:
        raise tzlocal.utils.ZoneInfoNotFoundError("no zone")

    monkeypatch.setattr(tzlocal, "get_localzone_name", broken)
    assert machine_zone() is None
