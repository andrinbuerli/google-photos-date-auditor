import json
from http.cookiejar import MozillaCookieJar
from pathlib import Path

import pytest

from google_photos_date_auditor.providers.cookies import CookieFormatError, to_netscape

SECRET = "s3cr3t-value"


def load(text: str, tmp_path: Path) -> dict[str, str]:
    path = tmp_path / "cookies.txt"
    path.write_text(text)
    jar = MozillaCookieJar(str(path))
    jar.load(ignore_discard=True, ignore_expires=True)
    return {cookie.name: cookie.value or "" for cookie in jar}


def test_cookie_header_is_converted(tmp_path: Path) -> None:
    text = to_netscape(f"SID={SECRET}; HSID=abc; __Secure-1PSID=x=y==\n")
    assert load(text, tmp_path) == {"SID": SECRET, "HSID": "abc", "__Secure-1PSID": "x=y=="}


def test_cookie_header_with_name_prefix(tmp_path: Path) -> None:
    text = to_netscape(f"cookie: SID={SECRET}; NID=1")
    assert load(text, tmp_path)["SID"] == SECRET


def test_netscape_file_passes_through_and_gets_magic_line(tmp_path: Path) -> None:
    line = f"#HttpOnly_.google.com\tTRUE\t/\tTRUE\t1999999999\tSID\t{SECRET}"
    text = to_netscape(f"\n{line}\n")
    assert text.startswith("# Netscape HTTP Cookie File\n")
    assert load(text, tmp_path) == {"SID": SECRET}


def test_netscape_file_with_header_is_unchanged(tmp_path: Path) -> None:
    original = f"# Netscape HTTP Cookie File\n\n.google.com\tTRUE\t/\tTRUE\t0\tSID\t{SECRET}\n"
    assert to_netscape(original) == original


def test_json_export_is_converted(tmp_path: Path) -> None:
    exported = [
        {"domain": ".google.com", "name": "SID", "value": SECRET, "path": "/", "secure": True,
         "expirationDate": 1999999999.5, "hostOnly": False},
        {"domain": "photos.google.com", "name": "OTZ", "value": "o", "hostOnly": True},
    ]  # fmt: skip
    text = to_netscape(json.dumps(exported, indent=2))
    assert load(text, tmp_path) == {"SID": SECRET, "OTZ": "o"}


@pytest.mark.parametrize(
    "text",
    ["", "   \n", "hello world", "NID=1; OTZ=2", "[]", '[{"name": "SID"}]', "{not json"],
)
def test_unusable_input_raises(text: str) -> None:
    with pytest.raises(CookieFormatError):
        to_netscape(text)


def test_error_never_contains_cookie_values() -> None:
    with pytest.raises(CookieFormatError) as info:
        to_netscape(f"NID={SECRET}")
    assert SECRET not in str(info.value)


def test_values_with_control_characters_are_rejected() -> None:
    with pytest.raises(CookieFormatError):
        to_netscape('[{"domain": ".google.com", "name": "SID", "value": "a\\tb"}]')


@pytest.mark.parametrize(
    "pasted",
    [
        f"SID={SECRET}; __Host-GAPS=g",
        json.dumps(
            [
                {"domain": ".google.com", "name": "SID", "value": SECRET},
                {
                    "domain": "photos.google.com",
                    "name": "__Host-GAPS",
                    "value": "g",
                    "hostOnly": True,
                },
            ]  # fmt: skip
        ),
    ],
)
def test_converted_cookies_are_sent_to_photos_google_com(pasted: str, tmp_path: Path) -> None:
    import requests

    path = tmp_path / "cookies.txt"
    path.write_text(to_netscape(pasted))
    jar = MozillaCookieJar(str(path))
    jar.load(ignore_discard=True, ignore_expires=True)  # as gpwc loads it
    session = requests.Session()
    session.cookies.update(jar)
    url = "https://photos.google.com/_/PhotosUi/data/batchexecute"
    request = session.prepare_request(requests.Request("POST", url))  # never sent
    sent = dict(pair.split("=", 1) for pair in request.headers["Cookie"].split("; "))
    assert sent == {"SID": SECRET, "__Host-GAPS": "g"}
