import json
import os
import stat
import sys
from http.cookiejar import MozillaCookieJar
from pathlib import Path

import pytest

from google_photos_date_auditor.providers.browser_login import (
    BrowserLoginError,
    default_transport,
    find_browser,
    profile_dir_for,
    require_display,
    sign_in_with_browser,
    windows_browser_paths,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the fake browser is a POSIX script"
)

SECRET = "browser-secret"

FAKE_BROWSER = """#!{python}
# Stands in for Chrome: the interactive run exits at once (the person closed the window); the
# headless run answers DevTools requests either on fds 3 (in) and 4 (out), NUL-terminated JSON,
# or with --remote-debugging-port=0 over a WebSocket announced in DevToolsActivePort.
import base64, hashlib, json, os, socket, struct, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
profile = next(a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir="))
if "--headless" not in args:
    open(os.path.join(profile, "signed-in"), "w").close()
    sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
cookies = json.loads(os.environ.get("FAKE_COOKIES", "[]"))
if os.environ.get("FAKE_COOKIES_FILE"):
    with open(os.environ["FAKE_COOKIES_FILE"]) as f:
        cookies = json.load(f)
if not os.path.exists(os.path.join(profile, "signed-in")):
    cookies = []

def answer(message):
    if os.environ.get("FAKE_HANG"):
        return []
    if message["method"] == "Storage.getCookies":
        return [{{"method": "Some.event", "params": {{}}}},
                {{"id": message["id"], "result": {{"cookies": cookies}}}}]
    return [{{"id": message["id"], "result": {{}}}}]

if "--remote-debugging-pipe" in args:
    buffer = b""
    while True:
        data = os.read(3, 65536)
        if not data:
            sys.exit(0)
        buffer += data
        while b"\\0" in buffer:
            raw, buffer = buffer.split(b"\\0", 1)
            message = json.loads(raw)
            for reply in answer(message):
                os.write(4, json.dumps(reply).encode() + b"\\0")
            if message["method"] == "Browser.close":
                sys.exit(0)

assert "--remote-debugging-port=0" in args
handoffs = int(os.environ.get("FAKE_HANDOFF", "0"))  # like Chrome passing on to a running instance
counter = os.path.join(os.path.dirname(os.environ["FAKE_LOG"]), "handoffs")
done = os.path.getsize(counter) if os.path.exists(counter) else 0
if done < handoffs:
    with open(counter, "a") as f:
        f.write("x")
    sys.exit(21)
server = socket.create_server(("127.0.0.1", 0))
with open(os.path.join(profile, "DevToolsActivePort"), "w") as f:
    f.write(f"{{server.getsockname()[1]}}\\n/devtools/browser/fake-id")
conn, _ = server.accept()
stream = conn.makefile("rb")
request = b""
while not request.endswith(b"\\r\\n\\r\\n"):
    request += stream.read(1)
assert request.startswith(b"GET /devtools/browser/fake-id ")
key = next(l.split(b":", 1)[1].strip() for l in request.split(b"\\r\\n")
           if l.lower().startswith(b"sec-websocket-key:"))
accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
conn.sendall(b"HTTP/1.1 101 Switching Protocols\\r\\nUpgrade: websocket\\r\\n"
             b"Connection: Upgrade\\r\\nSec-WebSocket-Accept: " + accept + b"\\r\\n\\r\\n")

def send(text):
    data = text.encode()
    if len(data) < 126:
        header = struct.pack("!BB", 0x81, len(data))
    elif len(data) < 65536:
        header = struct.pack("!BBH", 0x81, 126, len(data))
    else:
        header = struct.pack("!BBQ", 0x81, 127, len(data))
    conn.sendall(header + data)

while True:
    head = stream.read(2)
    if len(head) < 2:
        sys.exit(0)
    assert head[1] & 0x80, "client frames must be masked"
    size = head[1] & 0x7F
    if size == 126:
        size = struct.unpack("!H", stream.read(2))[0]
    elif size == 127:
        size = struct.unpack("!Q", stream.read(8))[0]
    mask = stream.read(4)
    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(stream.read(size)))
    message = json.loads(payload)
    for reply in answer(message):
        send(json.dumps(reply))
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


@pytest.mark.parametrize("transport", ["pipe", "port"])
def test_sign_in_returns_google_cookies_only(fake: Path, tmp_path: Path, transport: str) -> None:
    profile = tmp_path / "auth" / "browser-profile"
    text = sign_in_with_browser(fake, profile, transport=transport)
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


@pytest.mark.parametrize("transport", ["pipe", "port"])
def test_unresponsive_export_times_out(
    fake: Path, tmp_path: Path, monkeypatch, transport: str
) -> None:
    monkeypatch.setenv("FAKE_HANG", "1")
    with pytest.raises(BrowserLoginError, match="did not answer"):
        sign_in_with_browser(fake, tmp_path / "profile", timeout=1, transport=transport)


def test_port_export_uses_a_random_local_port_and_reads_large_replies(
    fake: Path, tmp_path: Path, monkeypatch
) -> None:
    many = [*GOOGLE_COOKIES, *({**GOOGLE_COOKIES[0], "name": f"C{i}"} for i in range(2000))]
    big = tmp_path / "cookies.json"
    big.write_text(json.dumps(many))  # > 64 KiB: 8-byte frame length
    monkeypatch.setenv("FAKE_COOKIES_FILE", str(big))
    text = sign_in_with_browser(fake, tmp_path / "profile", transport="port")
    assert f"SID\t{SECRET}" in text and "C1999" in text
    _, export = calls(tmp_path)
    assert "--remote-debugging-port=0" in export
    assert "--remote-debugging-pipe" not in export
    assert not any(a.startswith("--remote-debugging-address") for a in export)


def test_default_transport_is_port_on_windows_only() -> None:
    assert default_transport("win32") == "port"
    assert default_transport("linux") == "pipe"
    assert default_transport("darwin") == "pipe"


def test_find_browser_searches_windows_install_folders(tmp_path: Path, monkeypatch) -> None:
    edge = tmp_path / "x86" / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    edge.parent.mkdir(parents=True)
    edge.write_text("")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr("google_photos_date_auditor.providers.browser_login.APP_PATHS", ())
    env = {"PROGRAMFILES": str(tmp_path / "pf"), "PROGRAMFILES(X86)": str(tmp_path / "x86")}
    assert find_browser(platform="win32", environ=env) == edge
    assert windows_browser_paths({}) == []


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


@pytest.fixture
def fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("google_photos_date_auditor.providers.browser_login.POLL_SECONDS", 0.01)


def test_port_export_retries_when_the_browser_hands_off(
    fake: Path, tmp_path: Path, monkeypatch, fast_polls
) -> None:
    monkeypatch.setenv("FAKE_HANDOFF", "2")
    text = sign_in_with_browser(fake, tmp_path / "profile", transport="port")
    assert SECRET in text


def test_port_export_gives_up_with_the_exit_code(
    fake: Path, tmp_path: Path, monkeypatch, fast_polls
) -> None:
    monkeypatch.setenv("FAKE_HANDOFF", "99")
    with pytest.raises(BrowserLoginError, match=r"exited \(code 21\).*close every window"):
        sign_in_with_browser(fake, tmp_path / "profile", transport="port")


def test_waits_until_the_sign_in_browser_releases_the_profile(
    fake: Path, tmp_path: Path, monkeypatch, fast_polls
) -> None:
    answers = iter([True, True, True])
    checks, waits = [], []

    def locked(profile: Path) -> bool:
        checks.append(profile)
        return next(answers, False)

    monkeypatch.setattr(
        "google_photos_date_auditor.providers.browser_login._profile_in_use", locked
    )
    profile = tmp_path / "profile"
    text = sign_in_with_browser(fake, profile, transport="port", on_wait=lambda: waits.append(1))
    assert SECRET in text
    assert len(checks) == 4 and waits == [1]  # told once, then waited quietly


def test_profile_in_use_means_chrome_holds_its_lockfile(tmp_path: Path, monkeypatch) -> None:
    from google_photos_date_auditor.providers.browser_login import _profile_in_use

    lock = tmp_path / "lockfile"
    assert not _profile_in_use(tmp_path, platform="win32")
    lock.write_text("")
    assert not _profile_in_use(tmp_path, platform="win32")  # a lockfile left after exit
    assert not lock.exists()
    lock.write_text("")

    def held(self, missing_ok=False):
        raise PermissionError(32, "in use")

    monkeypatch.setattr(Path, "unlink", held)
    assert _profile_in_use(tmp_path, platform="win32")
    assert not _profile_in_use(tmp_path, platform="linux")  # POSIX needs no wait
