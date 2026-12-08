"""Sign in through a real browser window and take the session cookies from it.

The person signs in to photos.google.com in an ordinary Chrome/Chromium window, started with a
fresh profile and no automation or debugging flags: nothing is typed or clicked for them, and
Google's own sign-in checks apply unchanged. After they close the window, the same profile is
reopened headless with ``--remote-debugging-pipe`` (a pipe to this process, not a network port)
only to read the cookies, and the profile is then deleted.

POSIX only (Linux, macOS): the DevTools pipe is passed as file descriptors 3 and 4.
"""

from __future__ import annotations

import json
import os
import select
import shutil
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


def find_browser(explicit: Path | None = None) -> Path:
    """Locate a Chromium-based browser.

    Args:
        explicit: Path given by the person; used as is when it exists.

    Raises:
        BrowserLoginError: If ``explicit`` does not exist, or no known browser is installed.
    """
    if explicit is not None:
        if not explicit.is_file():
            raise BrowserLoginError(f"no browser at {explicit}")
        return explicit
    for name in BROWSER_NAMES:
        found = shutil.which(name)
        if found:
            return Path(found)
    for path in APP_PATHS:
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
    else:
        flags.append("--password-store=basic")
    return flags


def sign_in_with_browser(
    browser: Path,
    profile: Path,
    *,
    on_open: Callable[[], None] = lambda: None,
    timeout: float = 60.0,
) -> str:
    """Let the person sign in in a browser window, then return the session as cookies.txt.

    Blocks until the browser exits (the person closes it; on macOS with Cmd+Q). The profile
    directory is created owner-only and always deleted afterwards, also on errors and Ctrl+C.

    Args:
        browser: Chromium-based browser executable.
        profile: Profile directory to create; an existing one is replaced.
        on_open: Called just before the window opens (e.g. to print instructions).
        timeout: Seconds to wait for the headless browser to hand over the cookies.

    Returns:
        Netscape cookies.txt content with the ``google.com`` cookies only.

    Raises:
        BrowserLoginError: If the browser cannot be started, does not answer within ``timeout``,
            or the profile holds no signed-in Google session.
    """
    if sys.platform == "win32":  # pragma: no cover - exercised on Windows only
        raise BrowserLoginError("--browser is not supported on Windows; paste the cookies instead")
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
        cookies = _read_cookies(browser, profile, timeout)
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


def _read_cookies(browser: Path, profile: Path, timeout: float) -> list[dict[str, Any]]:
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
        reply = _call(to_browser_w, from_browser_r, 1, "Storage.getCookies", deadline)
        cookies = reply.get("cookies")
        if not isinstance(cookies, list):
            raise BrowserLoginError("the browser returned no cookie list")
        try:
            _call(to_browser_w, from_browser_r, 2, "Browser.close", time.monotonic() + 5)
        except BrowserLoginError:
            pass  # the cookies are read; _stop below ends the browser anyway
        return [c for c in cookies if isinstance(c, dict)]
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
