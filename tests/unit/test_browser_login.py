import json
import os
import stat
import sys
from http.cookiejar import MozillaCookieJar
from pathlib import Path

import pytest

from google_photos_date_auditor.providers.browser_login import (
    BrowserLoginError,
    find_browser,
    profile_dir_for,
    require_display,
    sign_in_with_browser,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="DevTools pipe is POSIX only")

SECRET = "browser-secret"

FAKE_BROWSER = """#!{python}
# Stands in for Chrome: the interactive run exits at once (the person closed the window); the
# headless run answers DevTools requests on fds 3 (in) and 4 (out), NUL-terminated JSON.
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
profile = next(a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir="))
if "--headless" not in args:
    open(os.path.join(profile, "signed-in"), "w").close()
    sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
cookies = json.loads(os.environ.get("FAKE_COOKIES", "[]"))
if not os.path.exists(os.path.join(profile, "signed-in")):
    cookies = []
buffer = b""
while True:
    data = os.read(3, 65536)
    if not data:
        sys.exit(0)
    buffer += data
    while b"\\0" in buffer:
        raw, buffer = buffer.split(b"\\0", 1)
        message = json.loads(raw)
        if os.environ.get("FAKE_HANG"):
            continue
        if message["method"] == "Storage.getCookies":
            os.write(4, json.dumps({{"method": "Some.event", "params": {{}}}}).encode() + b"\\0")
            reply = {{"id": message["id"], "result": {{"cookies": cookies}}}}
        else:
            reply = {{"id": message["id"], "result": {{}}}}
        os.write(4, json.dumps(reply).encode() + b"\\0")
        if message["method"] == "Browser.close":
            sys.exit(0)
"""

GOOGLE_COOKIES = [
    {"name": "SID", "value": SECRET, "domain": ".google.com", "path": "/", "expires": -1,
     "secure": True, "httpOnly": True},
    {"name": "__Host-GAPS", "value": "g", "domain": "accounts.google.com", "path": "/",
     "expires": 1999999999.5, "secure": True, "httpOnly": True},
    {"name": "tracker", "value": "x", "domain": ".example.com", "path": "/", "expires": -1,
     "secure": False, "httpOnly": False},
]  # fmt: skip


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    browser = tmp_path / "fake-chrome"
    browser.write_text(FAKE_BROWSER.format(python=sys.executable))
    browser.chmod(browser.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log.jsonl"))
    monkeypatch.setenv("FAKE_COOKIES", json.dumps(GOOGLE_COOKIES))
    return browser


def calls(tmp_path: Path) -> list[list[str]]:
    return [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()]


def test_sign_in_returns_google_cookies_only(fake: Path, tmp_path: Path) -> None:
    profile = tmp_path / "auth" / "browser-profile"
    text = sign_in_with_browser(fake, profile)
    path = tmp_path / "c.txt"
    path.write_text(text)
    jar = MozillaCookieJar(str(path))
    jar.load(ignore_discard=True, ignore_expires=True)
    assert {c.name: c.value for c in jar} == {"SID": SECRET, "__Host-GAPS": "g"}
    assert not profile.exists()  # the profile (a full session) is deleted afterwards


def test_interactive_window_is_a_plain_browser_and_export_is_headless(
    fake: Path, tmp_path: Path
) -> None:
    sign_in_with_browser(fake, tmp_path / "profile")
    window, export = calls(tmp_path)
    assert "https://photos.google.com/" in window
    for flag in ("--headless", "--remote-debugging-pipe", "--enable-automation"):
        assert flag not in window  # nothing marks the sign-in window as automated
    assert "--headless" in export and "--remote-debugging-pipe" in export
    profiles = {a for a in window + export if a.startswith("--user-data-dir=")}
    assert len(profiles) == 1


def test_no_sign_in_raises_and_removes_profile(fake: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_COOKIES", json.dumps(GOOGLE_COOKIES[2:]))
    profile = tmp_path / "profile"
    with pytest.raises(BrowserLoginError, match="signed in"):
        sign_in_with_browser(fake, profile)
    assert not profile.exists()


def test_unresponsive_export_times_out(fake: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_HANG", "1")
    with pytest.raises(BrowserLoginError, match="did not answer"):
        sign_in_with_browser(fake, tmp_path / "profile", timeout=1)


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX permissions only")
def test_profile_is_private_while_in_use(fake: Path, tmp_path: Path) -> None:
    seen = []
    profile = tmp_path / "profile"
    sign_in_with_browser(fake, profile, on_open=lambda: seen.append(profile.stat().st_mode))
    assert seen and seen[0] & 0o777 == 0o700


def test_find_browser_prefers_explicit_path(fake: Path) -> None:
    assert find_browser(fake) == fake


def test_find_browser_explicit_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(BrowserLoginError, match="no browser at"):
        find_browser(tmp_path / "nope")


def test_find_browser_searches_path(fake: Path, tmp_path: Path, monkeypatch) -> None:
    named = tmp_path / "bin" / "chromium"
    named.parent.mkdir()
    named.symlink_to(fake)
    monkeypatch.setenv("PATH", str(named.parent))
    monkeypatch.setattr(
        "google_photos_date_auditor.providers.browser_login.APP_PATHS", ()
    )  # ignore browsers installed on the test machine
    assert find_browser() == named


def test_find_browser_none_found_explains(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr("google_photos_date_auditor.providers.browser_login.APP_PATHS", ())
    with pytest.raises(BrowserLoginError, match="--browser-path"):
        find_browser()


def test_profile_lives_in_auth_dir(fake: Path, tmp_path: Path) -> None:
    assert profile_dir_for(fake, tmp_path / "auth") == tmp_path / "auth" / "browser-profile"


def test_snap_browser_profile_goes_to_its_snap_folder(monkeypatch, tmp_path: Path) -> None:
    # Snap confinement hides dot-directories such as ~/.config from the browser.
    monkeypatch.setattr(Path, "resolve", lambda self: Path("/snap/chromium/3000/usr/lib/chromium"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    expected = tmp_path / "snap" / "chromium" / "common" / "gpda-browser-profile"
    assert profile_dir_for(Path("/snap/bin/chromium"), tmp_path / "auth") == expected


@pytest.mark.parametrize(
    ("platform", "env"),
    [
        ("linux", {"DISPLAY": ":0"}),
        ("linux", {"WAYLAND_DISPLAY": "wayland-0"}),
        ("linux", {"DISPLAY": "localhost:10.0", "SSH_CONNECTION": "1 2 3 4"}),  # ssh -X
        ("darwin", {}),
        ("darwin", {"SSH_CONNECTION": "1 2 3 4", "DISPLAY": ":0"}),
    ],
)
def test_require_display_accepts_desktops(platform: str, env: dict[str, str]) -> None:
    require_display(env, platform)


@pytest.mark.parametrize(
    ("platform", "env"),
    [
        ("linux", {}),
        ("linux", {"DISPLAY": "", "WAYLAND_DISPLAY": ""}),
        ("freebsd14", {"SSH_CONNECTION": "1 2 3 4"}),
        ("darwin", {"SSH_CONNECTION": "1 2 3 4"}),  # the window would open on the Mac's screen
    ],
)
def test_require_display_fails_on_headless_machines(platform: str, env: dict[str, str]) -> None:
    with pytest.raises(BrowserLoginError, match="no desktop"):
        require_display(env, platform)
