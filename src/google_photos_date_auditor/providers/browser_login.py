"""Sign in through a real browser window and take the session cookies from it.

The person signs in to photos.google.com in an ordinary Chrome/Chromium window, started with a
fresh profile and no automation or debugging flags: nothing is typed or clicked for them, and
Google's own sign-in checks apply unchanged. After they close the window, the same profile is
reopened headless only to read the cookies over the DevTools protocol, and the profile is then
deleted. Two transports carry that protocol:

* ``pipe`` (Linux, macOS): ``--remote-debugging-pipe`` on file descriptors 3 and 4, a pipe to
  this process and no network port.
* ``port`` (Windows, where a child process cannot be given extra file descriptors):
  ``--remote-debugging-port=0``, a random port on 127.0.0.1 announced in the profile's
  ``DevToolsActivePort`` file, spoken to over a WebSocket. It is open only for the few seconds
  of the headless run, which holds nothing but the fresh sign-in.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from google_photos_date_auditor.providers.cookies import CookieFormatError, to_netscape

SIGN_IN_URL = "https://photos.google.com/"
#: Executable names searched on ``PATH``, in order of preference.
BROWSER_NAMES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "microsoft-edge-stable",
    "brave-browser",
)
#: Application bundles checked when nothing is found on ``PATH`` (macOS).
APP_PATHS = (
    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
    Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
    Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
)


#: Windows install folders below these environment variables, in order of preference.
WINDOWS_APP_PATHS = (
    ("PROGRAMFILES", r"Google\Chrome\Application\chrome.exe"),
    ("PROGRAMFILES(X86)", r"Google\Chrome\Application\chrome.exe"),
    ("LOCALAPPDATA", r"Google\Chrome\Application\chrome.exe"),
    ("LOCALAPPDATA", r"Chromium\Application\chrome.exe"),
    ("PROGRAMFILES(X86)", r"Microsoft\Edge\Application\msedge.exe"),
    ("PROGRAMFILES", r"Microsoft\Edge\Application\msedge.exe"),
    ("PROGRAMFILES", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ("LOCALAPPDATA", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
)
#: Executable names searched on ``PATH`` on Windows (``shutil.which`` adds ``.exe``).
WINDOWS_NAMES = ("chrome", "msedge", "brave")


#: Seconds between checks while waiting for the browser (profile lock, DevToolsActivePort).
POLL_SECONDS = 0.5
#: Headless starts tried when the browser exits at once (e.g. it handed off to a running one).
PORT_ATTEMPTS = 3


class BrowserLoginError(RuntimeError):
    """No usable browser, or no signed-in Google session could be read from it."""


def require_display(environ: Mapping[str, str] | None = None, platform: str | None = None) -> None:
    """Check that a browser window opened here would appear in front of the person.

    On Linux and other Unix systems that needs an X11 or Wayland display (``DISPLAY`` or
    ``WAYLAND_DISPLAY``; ``ssh -X`` sets ``DISPLAY``). On macOS the window would open on the Mac's
    own screen, so an SSH session without a forwarded display does not count.

    Args:
        environ: Environment to inspect (default: :data:`os.environ`).
        platform: ``sys.platform`` value (default: the current one).

    Raises:
        BrowserLoginError: If there is no desktop to show the sign-in window on.
    """
    env = os.environ if environ is None else environ
    system = sys.platform if platform is None else platform
    if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return
    if system == "darwin" and not env.get("SSH_CONNECTION") and not env.get("SSH_TTY"):
        return
    if system == "win32":  # pragma: no cover - sign-in itself reports Windows as unsupported
        return
    raise BrowserLoginError(
        "auth needs a desktop to open the Google sign-in window, and this session has no desktop "
        "(no DISPLAY or WAYLAND_DISPLAY); run auth on a computer with a desktop, or over "
        "'ssh -X', or import a session file with --cookies PATH"
    )


def windows_browser_paths(environ: Mapping[str, str]) -> list[Path]:
    """Usual Windows install locations of Chrome, Chromium, Edge and Brave.

    Args:
        environ: Environment holding ``PROGRAMFILES``, ``PROGRAMFILES(X86)`` and
            ``LOCALAPPDATA``; locations whose variable is unset are left out.
    """
    folded = {key.upper(): value for key, value in environ.items()}
    return [
        Path(folded[var], *relative.split("\\"))
        for var, relative in WINDOWS_APP_PATHS
        if folded.get(var)
    ]


def find_browser(
    explicit: Path | None = None,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Locate a Chromium-based browser.

    Searches ``PATH``, then the usual install folders (macOS applications; on Windows the
    Program Files and per-user AppData folders).

    Args:
        explicit: Path given by the person; used as is when it exists.
        platform: ``sys.platform`` value (default: the current one).
        environ: Environment for the Windows folders (default: :data:`os.environ`).

    Raises:
        BrowserLoginError: If ``explicit`` does not exist, or no known browser is installed.
    """
    if explicit is not None:
        if not explicit.is_file():
            raise BrowserLoginError(f"no browser at {explicit}")
        return explicit
    windows = (sys.platform if platform is None else platform) == "win32"
    for name in (*BROWSER_NAMES, *(WINDOWS_NAMES if windows else ())):
        found = shutil.which(name)
        if found:
            return Path(found)
    candidates = list(APP_PATHS)
    if windows:
        candidates = windows_browser_paths(os.environ if environ is None else environ)
    for path in candidates:
        if path.is_file():
            return path
    raise BrowserLoginError(
        "no Chrome, Chromium, Edge or Brave found; install one or pass --browser-path PATH"
    )


def profile_dir_for(browser: Path, auth_dir: Path) -> Path:
    """Where the temporary browser profile goes.

    Normally inside the private auth directory. A snap-packaged browser cannot write to hidden
    directories in the home folder, so for one its own ``~/snap/<name>/common`` is used.
    """
    parts = browser.resolve().parts
    if len(parts) > 2 and parts[1] == "snap":
        return Path.home() / "snap" / parts[2] / "common" / "gpda-browser-profile"
    return auth_dir / "browser-profile"


def _profile_flags(profile: Path) -> list[str]:
    flags = [f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check"]
    # The same cookie encryption key must be used in both runs, independent of desktop keyrings.
    if sys.platform == "darwin":
        flags.append("--use-mock-keychain")
    elif sys.platform != "win32":  # Windows encrypts with the user's DPAPI key in both runs
        flags.append("--password-store=basic")
    return flags


def default_transport(platform: str | None = None) -> str:
    """DevTools transport for the cookie export: ``"port"`` on Windows, else ``"pipe"``."""
    return "port" if (sys.platform if platform is None else platform) == "win32" else "pipe"


def sign_in_with_browser(
    browser: Path,
    profile: Path,
    *,
    on_open: Callable[[], None] = lambda: None,
    timeout: float = 60.0,
    transport: str | None = None,
    on_wait: Callable[[], None] = lambda: None,
) -> str:
    """Let the person sign in in a browser window, then return the session as cookies.txt.

    Blocks until the browser exits (the person closes it; on macOS with Cmd+Q). The profile
    directory is created owner-only and always deleted afterwards, also on errors and Ctrl+C.

    Args:
        browser: Chromium-based browser executable.
        profile: Profile directory to create; an existing one is replaced.
        on_open: Called just before the window opens (e.g. to print instructions).
        timeout: Seconds to wait for the headless browser to hand over the cookies.
        transport: ``"pipe"`` or ``"port"`` (see the module docstring); default
            :func:`default_transport`.
        on_wait: Called once if the browser still holds the profile after the started
            process ended (on Windows Chrome may hand the window to another process); the
            function then waits, without a time limit, until the profile is released.

    Returns:
        Netscape cookies.txt content with the ``google.com`` cookies only.

    Raises:
        BrowserLoginError: If the browser cannot be started, does not answer within ``timeout``,
            or the profile holds no signed-in Google session.
    """
    transport = transport or default_transport()
    if transport not in ("pipe", "port"):
        raise ValueError(f"unknown transport {transport!r}")
    shutil.rmtree(profile, ignore_errors=True)
    profile.mkdir(parents=True, mode=0o700)
    profile.chmod(0o700)
    try:
        on_open()
        window = _start(browser, [*_profile_flags(profile), SIGN_IN_URL])
        try:
            window.wait()
        finally:
            _stop(window)
        _wait_for_release(profile, on_wait)
        read = _read_cookies_over_pipe if transport == "pipe" else _read_cookies_over_port
        cookies = read(browser, profile, timeout)
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    google = [_as_export(c) for c in cookies if _is_google(c)]
    try:
        return to_netscape(json.dumps(google)) if google else to_netscape("")
    except CookieFormatError:
        raise BrowserLoginError(
            "the browser was closed before you signed in; run auth again and close the "
            "window only once Google Photos shows your library"
        ) from None


def _start(browser: Path, args: list[str], pipe: tuple[int, int] | None = None) -> Any:
    command = [str(browser), *args]
    pass_fds: tuple[int, ...] = ()
    if pipe is not None:
        # Exec the browser through Python so the DevTools pipe ends land on fds 3 and 4.
        pass_fds = pipe
        command = [sys.executable, "-c", _EXEC_WITH_PIPE, *map(str, pipe), *command]
    try:
        return subprocess.Popen(  # noqa: S603 - the executable is the person's own browser
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=pass_fds,
        )
    except OSError as exc:
        raise BrowserLoginError(f"cannot start {browser}: {exc.strerror}") from None


_EXEC_WITH_PIPE = (
    "import os, sys; os.dup2(int(sys.argv[1]), 3); os.dup2(int(sys.argv[2]), 4); "
    "os.execv(sys.argv[3], sys.argv[3:])"
)


def _stop(process: Any) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


Call = Callable[[int, str, float], dict[str, Any]]


def _export(call: Call, deadline: float) -> list[dict[str, Any]]:
    """Ask for all cookies, then ask the browser to close."""
    reply = call(1, "Storage.getCookies", deadline)
    cookies = reply.get("cookies")
    if not isinstance(cookies, list):
        raise BrowserLoginError("the browser returned no cookie list")
    try:
        call(2, "Browser.close", time.monotonic() + 5)
    except BrowserLoginError:
        pass  # the cookies are read; the caller ends the browser anyway
    return [c for c in cookies if isinstance(c, dict)]


def _read_cookies_over_pipe(browser: Path, profile: Path, timeout: float) -> list[dict[str, Any]]:
    to_browser_r, to_browser_w = os.pipe()
    from_browser_r, from_browser_w = os.pipe()
    args = [*_profile_flags(profile), "--headless", "--remote-debugging-pipe", "about:blank"]
    try:
        process = _start(browser, args, (to_browser_r, from_browser_w))
    finally:
        os.close(to_browser_r)
        os.close(from_browser_w)
    deadline = time.monotonic() + timeout
    try:
        return _export(
            lambda call_id, method, until: _call(
                to_browser_w, from_browser_r, call_id, method, until
            ),
            deadline,
        )
    finally:
        os.close(to_browser_w)
        os.close(from_browser_r)
        _stop(process)


def _call(out_fd: int, in_fd: int, call_id: int, method: str, deadline: float) -> dict[str, Any]:
    os.write(out_fd, json.dumps({"id": call_id, "method": method}).encode() + b"\0")
    buffer = b""
    while True:
        while b"\0" in buffer:
            raw, buffer = buffer.split(b"\0", 1)
            message = json.loads(raw)
            if message.get("id") == call_id:
                if "error" in message:
                    raise BrowserLoginError(f"the browser refused {method}")
                return message.get("result") or {}
        remaining = deadline - time.monotonic()
        ready, _, _ = select.select([in_fd], [], [], max(remaining, 0))
        if not ready:
            raise BrowserLoginError(f"the browser did not answer {method} in time")
        chunk = os.read(in_fd, 65536)
        if not chunk:
            raise BrowserLoginError(f"the browser exited before answering {method}")
        buffer += chunk


_WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _profile_in_use(profile: Path, platform: str | None = None) -> bool:
    """Whether a browser still runs with ``profile`` (checked on Windows only).

    Chrome on Windows keeps ``<profile>/lockfile`` open while it runs, so it cannot be deleted
    then; a file left behind after exit is deleted here. On Linux and macOS the started process
    is the browser itself, so its exit already means the profile is free.
    """
    if (sys.platform if platform is None else platform) != "win32":
        return False
    try:
        (profile / "lockfile").unlink(missing_ok=True)
    except PermissionError:
        return True
    return False


def _wait_for_release(profile: Path, on_wait: Callable[[], None]) -> None:
    told = False
    while _profile_in_use(profile):
        if not told:
            on_wait()
            told = True
        time.sleep(POLL_SECONDS)


def _read_cookies_over_port(browser: Path, profile: Path, timeout: float) -> list[dict[str, Any]]:
    announce = profile / "DevToolsActivePort"
    args = [*_profile_flags(profile), "--headless", "--remote-debugging-port=0", "about:blank"]
    deadline = time.monotonic() + timeout
    for attempt in range(1, PORT_ATTEMPTS + 1):
        announce.unlink(missing_ok=True)
        process = _start(browser, args)
        try:
            found = _wait_for_port(announce, process, deadline)
            if found is None:  # exited at once; the profile may not have been free yet
                if attempt == PORT_ATTEMPTS:
                    raise BrowserLoginError(
                        f"the browser exited (code {process.returncode}) before answering "
                        "Storage.getCookies; close every window of the sign-in browser and run "
                        "auth again"
                    )
                time.sleep(POLL_SECONDS)
                continue
            with _WebSocket(*found, deadline) as ws:
                return _export(ws.call, deadline)
        finally:
            _stop(process)
    raise AssertionError("unreachable")  # pragma: no cover


def _wait_for_port(announce: Path, process: Any, deadline: float) -> tuple[int, str] | None:
    """Port and endpoint path from ``DevToolsActivePort``, or None if the browser exited.

    Raises:
        BrowserLoginError: If neither happens before ``deadline``.
    """
    while True:
        try:
            lines = announce.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        if len(lines) >= 2 and lines[0].strip().isdigit() and lines[1].startswith("/"):
            return int(lines[0]), lines[1].strip()
        if process.poll() is not None:
            return None
        if time.monotonic() >= deadline:
            raise BrowserLoginError("the browser did not answer Storage.getCookies in time")
        time.sleep(0.05)


class _WebSocket:
    """Minimal RFC 6455 client for one local DevTools connection (text frames only)."""

    def __init__(self, port: int, path: str, deadline: float) -> None:
        self._deadline = deadline
        self._method = "Storage.getCookies"
        try:
            self._sock = socket.create_connection(("127.0.0.1", port), timeout=self._remaining())
        except OSError:
            raise BrowserLoginError("cannot connect to the browser's DevTools port") from None
        key = base64.b64encode(os.urandom(16))
        self._sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key.decode()}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        response = b""
        while b"\r\n\r\n" not in response:
            response += self._recv(1)
        expected = base64.b64encode(hashlib.sha1(key + _WS_GUID).digest())  # noqa: S324 - fixed by RFC 6455
        status, *headers = response.split(b"\r\n")
        accepted = any(
            h.lower().startswith(b"sec-websocket-accept:")
            and h.split(b":", 1)[1].strip() == expected
            for h in headers
        )
        if b" 101 " not in status + b" " or not accepted:
            self.close()
            raise BrowserLoginError("the browser refused the DevTools connection")

    def __enter__(self) -> _WebSocket:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._sock.close()

    def _remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise BrowserLoginError(f"the browser did not answer {self._method} in time")
        return remaining

    def _recv(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            self._sock.settimeout(self._remaining())
            try:
                chunk = self._sock.recv(size - len(data))
            except TimeoutError:
                raise BrowserLoginError(
                    f"the browser did not answer {self._method} in time"
                ) from None
            except OSError:
                chunk = b""
            if not chunk:
                raise BrowserLoginError(f"the browser exited before answering {self._method}")
            data += chunk
        return data

    def _send(self, text: str) -> None:
        payload = text.encode()
        size = len(payload)
        if size < 126:
            header = struct.pack("!BB", 0x81, 0x80 | size)
        elif size < 1 << 16:
            header = struct.pack("!BBH", 0x81, 0x80 | 126, size)
        else:
            header = struct.pack("!BBQ", 0x81, 0x80 | 127, size)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(header + mask + masked)

    def _message(self) -> bytes:
        """Next complete text message; control frames other than close are skipped."""
        parts: list[bytes] = []
        while True:
            first, second = self._recv(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack("!H", self._recv(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._recv(8))[0]
            mask = self._recv(4) if second & 0x80 else b""
            payload = self._recv(size) if size else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            opcode = first & 0x0F
            if opcode == 0x8:
                raise BrowserLoginError(f"the browser exited before answering {self._method}")
            if opcode in (0x0, 0x1, 0x2):
                parts.append(payload)
                if first & 0x80:
                    return b"".join(parts)

    def call(self, call_id: int, method: str, deadline: float) -> dict[str, Any]:
        """Send one DevTools command and return its result (events are skipped)."""
        self._deadline, self._method = deadline, method
        self._send(json.dumps({"id": call_id, "method": method}))
        while True:
            message = json.loads(self._message())
            if message.get("id") == call_id:
                if "error" in message:
                    raise BrowserLoginError(f"the browser refused {method}")
                return message.get("result") or {}


def _is_google(cookie: dict[str, Any]) -> bool:
    domain = str(cookie.get("domain", "")).lstrip(".")
    return domain == "google.com" or domain.endswith(".google.com")


def _as_export(cookie: dict[str, Any]) -> dict[str, Any]:
    """DevTools cookie -> the JSON export shape :func:`to_netscape` accepts."""
    domain = str(cookie["domain"])
    expires = cookie.get("expires")
    return {
        "domain": domain,
        "name": cookie["name"],
        "value": cookie["value"],
        "path": cookie.get("path") or "/",
        "secure": bool(cookie.get("secure", True)),
        "hostOnly": not domain.startswith("."),
        **({"expirationDate": expires} if isinstance(expires, int | float) and expires > 0 else {}),
    }
