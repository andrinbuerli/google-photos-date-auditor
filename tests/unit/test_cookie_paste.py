import json
import os
import sys
import threading
import time
from http.cookiejar import MozillaCookieJar
from pathlib import Path

import pytest

from google_photos_date_auditor.providers.cookies import (
    CookieFormatError,
    read_paste,
    to_netscape,
)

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


def test_read_paste_from_pipe_reads_everything(tmp_path: Path) -> None:
    path = tmp_path / "in.txt"
    path.write_text("a\n\nb\n")
    with path.open() as stream:
        assert read_paste(stream) == "a\n\nb\n"


posix_tty = pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX terminal")


def _pty_paste(chunks: list[bytes]) -> tuple[str, bytes, bool]:
    import termios

    master, slave = os.openpty()
    before = termios.tcgetattr(slave)
    result: dict[str, str] = {}
    with os.fdopen(slave, "r", closefd=False) as stream:
        reader = threading.Thread(
            target=lambda: result.setdefault("text", read_paste(stream)), daemon=True
        )
        reader.start()
        deadline = time.monotonic() + 5
        while termios.tcgetattr(slave)[3] & termios.ECHO:  # wait until input is hidden
            assert time.monotonic() < deadline, "read_paste did not switch the terminal"
            time.sleep(0.01)
        for chunk in chunks:
            os.write(master, chunk)
        reader.join(timeout=5)
        assert not reader.is_alive(), "read_paste did not finish"
        restored = termios.tcgetattr(slave) == before
    os.set_blocking(master, False)
    try:
        echoed = os.read(master, 65536)
    except BlockingIOError:
        echoed = b""
    os.close(master)
    os.close(slave)
    return result["text"], echoed, restored


@posix_tty
def test_read_paste_on_terminal_ends_at_blank_line_hides_input_and_restores() -> None:
    netscape = f"# Netscape HTTP Cookie File\n\n.google.com\tTRUE\t/\tTRUE\t0\tSID\t{SECRET}\n"
    text, echoed, restored = _pty_paste([netscape.encode(), b"\n"])
    assert SECRET in text
    assert SECRET.encode() not in echoed
    assert restored


@posix_tty
def test_read_paste_on_terminal_accepts_long_single_line() -> None:
    header = "; ".join(f"C{i}={'v' * 60}" for i in range(120)) + f"; SID={SECRET}"
    assert len(header) > 4096  # longer than a canonical-mode terminal line
    text, _, _ = _pty_paste([header.encode(), b"\r", b"\r"])
    assert text.strip().endswith(f"SID={SECRET}")


@posix_tty
def test_read_paste_on_terminal_ends_at_ctrl_d() -> None:
    text, _, _ = _pty_paste([b"SID=x", b"\x04"])
    assert text == "SID=x"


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
