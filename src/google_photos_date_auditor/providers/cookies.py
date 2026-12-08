"""Turn cookies pasted into the terminal into a Netscape ``cookies.txt``.

This lets ``auth`` run on a machine without a browser and without copying files to it: the
person copies the cookies of a signed-in photos.google.com tab on any computer and pastes them
over SSH. Three formats are accepted:

* a ``Cookie`` request header (``SID=...; HSID=...``), as shown by the browser's developer tools;
* a Netscape ``cookies.txt`` (e.g. from *Get cookies.txt LOCALLY*);
* a JSON array of cookie objects (e.g. from *Cookie-Editor*'s export).

Cookie values are secrets: no error message or log line produced here contains one.
"""

from __future__ import annotations

import json
import os
from typing import Any, TextIO

NETSCAPE_MAGIC = "# Netscape HTTP Cookie File"
#: At least one of these must be present for the session to be signed in.
SIGN_IN_COOKIES = frozenset({"SID", "__Secure-1PSID", "__Secure-3PSID"})
_DEFAULT_DOMAIN = ".google.com"
_FORBIDDEN = frozenset("\t\r\n")


class CookieFormatError(ValueError):
    """The text is not a recognised cookie format or holds no Google sign-in cookie."""


def to_netscape(text: str) -> str:
    """Convert pasted cookies to the content of a Netscape ``cookies.txt``.

    Args:
        text: A ``Cookie`` header, a Netscape cookies file or a JSON cookie export.

    Returns:
        File content that :class:`http.cookiejar.MozillaCookieJar` loads, starting with the
        Netscape magic line. A Netscape file that already has it is returned unchanged.

    Raises:
        CookieFormatError: If the format is not recognised, a value contains a tab or line break,
            or no Google sign-in cookie (``SID``, ``__Secure-1PSID``, ``__Secure-3PSID``) is
            present. The message never contains cookie values.
    """
    stripped = text.strip()
    if not stripped:
        raise CookieFormatError("nothing was pasted")
    if stripped.startswith("["):
        lines = _from_json(stripped)
    elif "\t" in stripped:
        return _check_netscape(text)
    else:
        lines = _from_header(stripped)
    return "\n".join([NETSCAPE_MAGIC, *lines]) + "\n"


def _line(domain: str, name: str, value: str, path: str = "/", secure: bool = True,
          expires: int | None = None) -> str:  # fmt: skip
    if not name or any(char in _FORBIDDEN for char in name + value + domain + path):
        raise CookieFormatError("a cookie name or value contains a tab or line break")
    subdomains = "TRUE" if domain.startswith(".") else "FALSE"
    flag = "TRUE" if secure else "FALSE"
    # An empty expiry makes a session cookie; "0" would load as long expired and never be sent.
    expiry = "" if expires is None else str(expires)
    return "\t".join([domain, subdomains, path, flag, expiry, name, value])


def _require_sign_in(names: set[str]) -> None:
    if not names & SIGN_IN_COOKIES:
        raise CookieFormatError(
            "the pasted cookies contain no Google sign-in cookie (SID or __Secure-1PSID); copy "
            "them from a photos.google.com tab where you are signed in"
        )


def _from_header(text: str) -> list[str]:
    if text.lower().startswith("cookie:"):
        text = text[len("cookie:") :]
    pairs = [part.strip() for part in text.replace("\n", " ").split(";") if part.strip()]
    if not pairs or any("=" not in pair for pair in pairs):
        raise CookieFormatError(
            "not a recognised cookie format: expected a Cookie header (name=value; ...), a "
            "Netscape cookies.txt or a JSON cookie export"
        )
    lines, names = [], set()
    for pair in pairs:
        name, _, value = pair.partition("=")
        names.add(name.strip())
        lines.append(_line(_DEFAULT_DOMAIN, name.strip(), value.strip()))
    _require_sign_in(names)
    return lines


def _from_json(text: str) -> list[str]:
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CookieFormatError(f"the pasted JSON is invalid (line {exc.lineno})") from None
    if not isinstance(data, list) or not data:
        raise CookieFormatError("a JSON cookie export must be a non-empty array")
    lines, names = [], set()
    for entry in data:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise CookieFormatError("every JSON cookie needs at least a name and a value")
        if not isinstance(entry.get("value"), str):
            raise CookieFormatError("every JSON cookie needs at least a name and a value")
        domain = str(entry.get("domain") or _DEFAULT_DOMAIN)
        if entry.get("hostOnly") is False and not domain.startswith("."):
            domain = "." + domain
        expires = entry.get("expirationDate")
        names.add(entry["name"])
        lines.append(
            _line(
                domain,
                entry["name"],
                entry["value"],
                str(entry.get("path") or "/"),
                bool(entry.get("secure", True)),
                int(expires) if isinstance(expires, int | float) else None,
            )
        )
    _require_sign_in(names)
    return lines


def _check_netscape(text: str) -> str:
    names = set()
    for raw in text.splitlines():
        line = raw.removeprefix("#HttpOnly_")
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            raise CookieFormatError("a cookies.txt line does not have 7 tab-separated fields")
        names.add(fields[5])
    _require_sign_in(names)
    body = text.lstrip("\n")
    if body.startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File")):
        return text
    return f"{NETSCAPE_MAGIC}\n{body}"


def read_paste(stream: TextIO) -> str:
    """Read pasted text from ``stream``.

    On a POSIX terminal the input is hidden (not echoed) and read without the terminal's line
    length limit; reading ends at an empty line after some cookie content, or at Ctrl+D. The
    terminal settings are always restored, also on Ctrl+C. Anything else (a pipe, a file, a
    Windows console) is read to end of input.

    Returns:
        The text as received, carriage returns turned into newlines, a final Ctrl+D removed.
    """
    try:
        import termios  # POSIX only
    except ImportError:  # pragma: no cover - Windows
        return stream.read()
    if not stream.isatty():
        return stream.read()
    fd = stream.fileno()
    saved = termios.tcgetattr(fd)
    raw = termios.tcgetattr(fd)
    raw[3] &= ~(termios.ECHO | termios.ICANON)  # hide input; no 4096-byte line limit
    raw[6][termios.VMIN] = 1
    raw[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, raw)
    received = bytearray()
    try:
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            received += chunk
            if b"\x04" in chunk:
                del received[received.index(b"\x04") :]
                break
            text = received.decode("utf-8", errors="replace").replace("\r", "\n")
            if text.endswith("\n\n") and _has_content(text):
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    return received.decode("utf-8", errors="replace").replace("\r", "\n")


def _has_content(text: str) -> bool:
    """Whether a line other than a blank line or a ``#`` comment has been received."""
    return any(
        line.strip() and (not line.startswith("#") or line.startswith("#HttpOnly_"))
        for line in text.splitlines()
    )
