"""Sign in on a machine without a desktop, through a browser on the person's own computer.

A normal Chrome runs here on a virtual X display (Xvfb). The person sees and uses it in their
own browser: a small web page served on ``127.0.0.1`` (reached through an SSH tunnel) runs the
noVNC client, and each of its connections is bridged to a fresh ``x11vnc -inetd`` that speaks
VNC over a socket pair, so no VNC port is ever opened. Google sees an ordinary, non-automated
browser. After the person clicks *Done* (or closes Chrome), the cookies are read exactly as for
a local sign-in (:func:`.browser_login.sign_in_with_browser`).

Protection of the session while the page is open:

* the web server listens on 127.0.0.1 only, and only answers ``Host`` names of this machine's
  loopback interface (no DNS rebinding);
* the VNC connection and *Done* need a random one-time token from the printed link;
* the X display needs a random MIT-MAGIC-COOKIE, kept owner-only and deleted afterwards.

Linux (and other systems with Xvfb and x11vnc) only.
"""

from __future__ import annotations

import errno
import getpass
import hmac
import os
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs, unquote, urlsplit

from google_photos_date_auditor.providers import websocket
from google_photos_date_auditor.providers.browser_login import (
    BrowserLoginError,
    sign_in_with_browser,
)

#: Where X servers put their sockets; lock files live in its parent directory.
SOCKET_DIR = Path("/tmp/.X11-unix")
#: First display number tried; high numbers avoid real desktops.
FIRST_DISPLAY = 99
#: Virtual screen size (width, height) in pixels; the Chrome window fills it.
SCREEN_SIZE = (1280, 900)
#: The viewer page and the bundled noVNC client.
STATIC_DIR = Path(__file__).resolve().parents[1] / "remote_viewer"
_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; frame-ancestors 'none'"
    ),
}
_LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "[::1]"})
#: Largest WebSocket message accepted from the viewer (VNC input events are tiny).
_MAX_VIEWER_FRAME = 1 << 20


class RemoteTools(NamedTuple):
    """Programs remote sign-in needs besides the browser."""

    xvfb: Path
    x11vnc: Path


def find_remote_tools() -> RemoteTools:
    """Locate ``Xvfb`` and ``x11vnc`` on ``PATH``.

    Raises:
        BrowserLoginError: If either is missing; the message says how to install them.
    """
    found = {name: shutil.which(name) for name in ("Xvfb", "x11vnc")}
    missing = [name for name, path in found.items() if path is None]
    if missing:
        raise BrowserLoginError(
            f"signing in on a machine without a desktop needs {' and '.join(missing)} here; "
            "install with 'sudo apt install xvfb x11vnc' (Debian/Ubuntu) or 'sudo dnf install "
            "xorg-x11-server-Xvfb x11vnc' (Fedora), then run auth again"
        )
    return RemoteTools(Path(str(found["Xvfb"])), Path(str(found["x11vnc"])))


def write_xauthority(path: Path, display: int, cookie: bytes) -> None:
    """Write an owner-only Xauthority file with one MIT-MAGIC-COOKIE-1 for ``display``.

    The entry uses the wildcard address family, so it matches local connections to that
    display number whatever the host name.
    """

    def field(data: bytes) -> bytes:
        return struct.pack("!H", len(data)) + data

    entry = (
        struct.pack("!H", 0xFFFF)
        + field(b"")
        + field(str(display).encode())
        + field(b"MIT-MAGIC-COOKIE-1")
        + field(cookie)
    )
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(entry)


def _stop(process: Any) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class VirtualDisplay:
    """An Xvfb display that only holders of its cookie can use (a context manager).

    Args:
        xvfb: The Xvfb executable.
        workdir: Private directory for the Xauthority file; created owner-only.
        socket_dir: Directory of X sockets, used to find a free display number.
        size: Screen width and height in pixels.
        timeout: Seconds to wait for each start attempt.
        attempts: Display numbers tried, from :data:`FIRST_DISPLAY` on.

    Attributes:
        number: The display number, once entered.
        env: ``DISPLAY`` and ``XAUTHORITY`` for clients of this display.
    """

    def __init__(
        self,
        xvfb: Path,
        workdir: Path,
        *,
        socket_dir: Path = SOCKET_DIR,
        size: tuple[int, int] = SCREEN_SIZE,
        timeout: float = 10.0,
        attempts: int = 100,
    ) -> None:
        self._xvfb = xvfb
        self._attempts = attempts
        self._workdir = workdir
        self._socket_dir = socket_dir
        self._size = size
        self._timeout = timeout
        self._process: Any = None
        self._auth: Path | None = None
        self.number = -1
        self.env: dict[str, str] = {}

    def __enter__(self) -> VirtualDisplay:
        self._workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._workdir.chmod(0o700)
        width, height = self._size
        last = FIRST_DISPLAY + self._attempts - 1
        for number in range(FIRST_DISPLAY, last + 1):
            socket_path = self._socket_dir / f"X{number}"
            if socket_path.exists() or (self._socket_dir.parent / f".X{number}-lock").exists():
                continue
            auth = self._workdir / f"Xauthority-{number}"
            write_xauthority(auth, number, secrets.token_bytes(16))
            try:
                process = subprocess.Popen(  # noqa: S603 - the system's own Xvfb
                    [str(self._xvfb), f":{number}", "-screen", "0", f"{width}x{height}x24"]
                    + ["-auth", str(auth), "-nolisten", "tcp"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                auth.unlink(missing_ok=True)
                raise BrowserLoginError(f"cannot start Xvfb: {exc.strerror}") from None
            if self._ready(process, socket_path):
                self._process, self._auth, self.number = process, auth, number
                self.env = {"DISPLAY": f":{number}", "XAUTHORITY": str(auth)}
                return self
            _stop(process)
            auth.unlink(missing_ok=True)
        raise BrowserLoginError(
            f"Xvfb did not start a virtual display (tried :{FIRST_DISPLAY} to :{last})"
        )

    def _ready(self, process: Any, socket_path: Path) -> bool:
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            if socket_path.exists():
                return True
            if process.poll() is not None:
                return False
            time.sleep(0.05)
        return False

    def __exit__(self, *exc: object) -> None:
        if self._process is not None:
            _stop(self._process)
        if self._auth is not None:
            self._auth.unlink(missing_ok=True)

    def vnc_command(self, x11vnc: Path) -> list[str]:
        """``x11vnc`` arguments that serve this display over stdin/stdout (inetd mode)."""
        if self._auth is None:
            raise RuntimeError("the display is not running")
        return [
            str(x11vnc),
            "-inetd",
            "-display",
            f":{self.number}",
            "-auth",
            str(self._auth),
            "-nopw",
            "-norc",
            "-quiet",
            "-xkb",
        ]


class ViewerServer:
    """The page on 127.0.0.1 that shows the virtual display (a context manager).

    Args:
        port: TCP port on 127.0.0.1; 0 picks a free one.
        token: Secret needed for the VNC connection and for *Done*.
        vnc_command: Command started per viewer connection; it must speak VNC on its
            stdin/stdout (``x11vnc -inetd``).
        vnc_env: Extra environment for that command.
        static_dir: Directory with ``index.html``, ``viewer.js``, ``viewer.css`` and ``novnc/``.
        on_connect: Called (from a server thread) for every accepted viewer connection.
        on_done: Called (from a server thread) when the person clicks *Done*.
    """

    def __init__(
        self,
        port: int,
        token: str,
        *,
        vnc_command: Sequence[str],
        vnc_env: Mapping[str, str],
        static_dir: Path = STATIC_DIR,
        on_connect: Callable[[], None] = lambda: None,
        on_done: Callable[[], None] = lambda: None,
    ) -> None:
        self._requested_port = port
        self._token = token
        self._vnc_command = list(vnc_command)
        self._vnc_env = dict(vnc_env)
        self._static_dir = static_dir.resolve()
        self._on_connect = on_connect
        self._on_done = on_done
        self._httpd: ThreadingHTTPServer | None = None
        self._bridges: set[Any] = set()
        self._lock = threading.Lock()

    @property
    def port(self) -> int:
        """The port actually listened on."""
        if self._httpd is None:
            raise RuntimeError("the viewer is not running")
        return int(self._httpd.server_address[1])

    @property
    def url(self) -> str:
        """The link to open (through the tunnel) in the person's browser; holds the token."""
        return f"http://localhost:{self.port}/?token={self._token}"

    def __enter__(self) -> ViewerServer:
        viewer = self

        class Handler(_ViewerHandler):
            server_state = viewer

        try:
            self._httpd = ThreadingHTTPServer(("127.0.0.1", self._requested_port), Handler)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                raise BrowserLoginError(
                    f"port {self._requested_port} is already in use on this machine; run auth "
                    f"again with another one, e.g. --port {self._requested_port + 1}"
                ) from None
            raise BrowserLoginError(f"cannot listen on 127.0.0.1: {exc.strerror}") from None
        self._httpd.daemon_threads = True
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        with self._lock:
            bridges = list(self._bridges)
        for process in bridges:
            _stop(process)

    # Used by the request handler ---------------------------------------------------------------

    def token_matches(self, query: str) -> bool:
        """Whether a query string carries the token (compared in constant time)."""
        given = parse_qs(query).get("token", [""])[0]
        return hmac.compare_digest(given.encode(), self._token.encode())

    def static_file(self, path: str) -> tuple[bytes, str] | None:
        """Content and type of a viewer file, or None if it is not one."""
        relative = unquote(path).lstrip("/") or "index.html"
        candidate = (self._static_dir / relative).resolve()
        content_type = _CONTENT_TYPES.get(candidate.suffix)
        if (
            content_type is None
            or not candidate.is_relative_to(self._static_dir)
            or not candidate.is_file()
        ):
            return None
        return candidate.read_bytes(), content_type

    def start_vnc(self, stdio: socket.socket) -> Any:
        """Start one VNC server process talking over ``stdio``."""
        process = subprocess.Popen(  # noqa: S603 - the system's own x11vnc
            self._vnc_command,
            stdin=stdio.fileno(),
            stdout=stdio.fileno(),
            stderr=subprocess.DEVNULL,
            env={**os.environ, **self._vnc_env},
        )
        with self._lock:
            self._bridges.add(process)
        return process

    def end_vnc(self, process: Any) -> None:
        """Stop a VNC server process started by :meth:`start_vnc`."""
        _stop(process)
        with self._lock:
            self._bridges.discard(process)

    def connected(self) -> None:
        """Report an accepted viewer connection."""
        self._on_connect()

    def done(self) -> None:
        """Report that the person clicked *Done*."""
        self._on_done()


class _ViewerHandler(BaseHTTPRequestHandler):
    server_state: ViewerServer
    protocol_version = "HTTP/1.1"
    server_version = "gpda-viewer"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - base class name
        """Log nothing: request lines contain the token."""

    def _host_allowed(self) -> bool:
        host = self.headers.get("Host", "").strip().lower()
        name = host[: host.index("]") + 1] if host.startswith("[") else host.split(":")[0]
        return name in _LOOPBACK_NAMES

    def _reply(self, status: int, body: bytes = b"", content_type: str = "text/plain") -> None:
        self.send_response(status)
        for name, value in _SECURITY_HEADERS.items():
            self.send_header(name, value)
        if body:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self) -> None:
        """Serve the viewer files and the VNC WebSocket."""
        url = urlsplit(self.path)
        if not self._host_allowed():
            self._reply(403)
        elif url.path == "/websockify":
            self._websocket(url.query)
        elif url.path.startswith("/novnc/") or url.path in ("/", "/viewer.js", "/viewer.css"):
            found = self.server_state.static_file(url.path)
            if found is None:
                self._reply(404)
            else:
                self._reply(200, *found)
        else:
            self._reply(404)

    def do_POST(self) -> None:
        """``/done``: the person has signed in."""
        url = urlsplit(self.path)
        if not self._host_allowed() or url.path != "/done":
            self._reply(403 if url.path == "/done" else 404)
        elif not self.server_state.token_matches(url.query):
            self._reply(403)
        else:
            self._reply(204)
            self.server_state.done()

    def _read_exact(self, size: int) -> bytes:
        data = self.rfile.read(size)
        if len(data) < size:
            raise EOFError
        return data

    def _websocket(self, query: str) -> None:
        if not self.server_state.token_matches(query):
            self._reply(403)
            return
        key = self.headers.get("Sec-WebSocket-Key")
        if "websocket" not in self.headers.get("Upgrade", "").lower() or not key:
            self._reply(400)
            return
        self.close_connection = True
        ours, theirs = socket.socketpair()
        try:
            process = self.server_state.start_vnc(theirs)
        except OSError:
            ours.close()
            theirs.close()
            self._reply(500)
            return
        theirs.close()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", websocket.accept_key(key))
        self.end_headers()
        self.wfile.flush()
        self.server_state.connected()
        send_lock = threading.Lock()

        def send(opcode: int, payload: bytes) -> None:
            with send_lock:
                self.connection.sendall(websocket.encode_frame(payload, opcode, mask=False))

        def vnc_to_viewer() -> None:
            try:
                while data := ours.recv(65536):
                    send(websocket.OP_BINARY, data)
                send(websocket.OP_CLOSE, b"")
            except OSError:
                pass

        pump = threading.Thread(target=vnc_to_viewer, daemon=True)
        pump.start()
        try:
            while True:
                _, opcode, payload = websocket.read_frame(self._read_exact, _MAX_VIEWER_FRAME)
                if opcode == websocket.OP_CLOSE:
                    break
                if opcode == websocket.OP_PING:
                    send(websocket.OP_PONG, payload)
                elif opcode != websocket.OP_PONG:
                    ours.sendall(payload)
        except (EOFError, OSError, websocket.FrameError):
            pass
        finally:
            try:
                ours.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            ours.close()
            self.server_state.end_vnc(process)
            pump.join(timeout=5)


def ssh_tunnel_command(
    port: int,
    environ: Mapping[str, str] | None = None,
    *,
    user: str | None = None,
    hostname: str | None = None,
) -> str:
    """The ``ssh`` command the person runs on their own computer to reach the viewer.

    Uses the address and port this SSH session came in on (``SSH_CONNECTION``), else this
    machine's host name.
    """
    env = os.environ if environ is None else environ
    parts = env.get("SSH_CONNECTION", "").split()
    if len(parts) == 4:
        host, ssh_port = parts[2], parts[3]
    else:
        host, ssh_port = hostname or socket.getfqdn(), "22"
    command = ["ssh", "-N", "-L", f"{port}:localhost:{port}"]
    if ssh_port != "22":
        command += ["-p", ssh_port]
    command.append(f"{user or getpass.getuser()}@{host}")
    return " ".join(command)


def sign_in_remotely(
    browser: Path,
    profile: Path,
    workdir: Path,
    *,
    port: int,
    on_ready: Callable[[str], None],
    on_connect: Callable[[], None] = lambda: None,
    tools: RemoteTools | None = None,
    socket_dir: Path = SOCKET_DIR,
    static_dir: Path = STATIC_DIR,
) -> str:
    """Run the sign-in browser on a virtual display shown in the person's own browser.

    Blocks until the person clicks *Done* in the viewer or closes Chrome there. Everything
    started is stopped and the X cookie and browser profile are deleted afterwards, also on
    errors and Ctrl+C.

    Args:
        browser: Chromium-based browser executable.
        profile: Temporary browser profile directory (see :func:`.sign_in_with_browser`).
        workdir: Private directory for the X cookie.
        port: Port on 127.0.0.1 for the viewer; 0 picks a free one.
        on_ready: Receives the viewer link (it holds the one-time token) once the browser runs.
        on_connect: Called once, when the person's browser first connects.
        tools: Xvfb and x11vnc (default: :func:`find_remote_tools`).
        socket_dir: Directory of X sockets.
        static_dir: Viewer files.

    Returns:
        Netscape cookies.txt content with the ``google.com`` cookies only.

    Raises:
        BrowserLoginError: If a tool is missing, the port is busy, the display does not start,
            or no signed-in session could be read.
    """
    tools = tools or find_remote_tools()
    token = secrets.token_urlsafe(32)
    finished = threading.Event()
    connected = threading.Event()
    windows: list[Any] = []

    def finish() -> None:
        finished.set()
        for window in windows:
            if window.poll() is None:
                window.terminate()  # Chrome shuts down cleanly and saves its cookies

    def first_connect() -> None:
        if not connected.is_set():
            connected.set()
            on_connect()

    width, height = SCREEN_SIZE
    with VirtualDisplay(tools.xvfb, workdir, socket_dir=socket_dir) as display:
        viewer = ViewerServer(
            port,
            token,
            vnc_command=display.vnc_command(tools.x11vnc),
            vnc_env=display.env,
            static_dir=static_dir,
            on_connect=first_connect,
            on_done=finish,
        )
        with viewer:

            def started(window: Any) -> None:
                windows.append(window)
                if finished.is_set():
                    finish()
                on_ready(viewer.url)

            return sign_in_with_browser(
                browser,
                profile,
                transport="pipe",
                window_env=display.env,
                window_flags=[f"--window-size={width},{height}", "--window-position=0,0"],
                on_start=started,
            )
