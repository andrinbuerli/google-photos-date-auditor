import http.client
import json
import os
import socket
import stat
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

from google_photos_date_auditor.providers import websocket
from google_photos_date_auditor.providers.browser_login import BrowserLoginError
from google_photos_date_auditor.providers.remote_login import (
    RemoteTools,
    ViewerServer,
    VirtualDisplay,
    find_remote_tools,
    sign_in_remotely,
    ssh_tunnel_command,
    write_xauthority,
)
from tests.fake_browser import SECRET, calls, make_fake_browser

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="remote sign-in is Linux-only")

FAKE_XVFB = """#!{python}
import json, os, signal, sys, time
args = sys.argv[1:]
number = args[0].lstrip(":")
with open(os.environ["FAKE_XVFB_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if number in os.environ.get("FAKE_XVFB_FAIL", "").split(","):
    sys.exit(1)
sock = os.path.join(os.environ["FAKE_X11_DIR"], "X" + number)
open(sock, "w").close()
def stop(*_):
    os.unlink(sock)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
while True:
    time.sleep(0.05)
"""

# Like `x11vnc -inetd`: speaks RFB on the socket passed as stdin/stdout; here it greets, then
# echoes everything upper-cased.
FAKE_X11VNC = """#!{python}
import json, os, sys
with open(os.environ["FAKE_VNC_LOG"], "a") as log:
    log.write(json.dumps({{"args": sys.argv[1:], "display": os.environ.get("DISPLAY")}}) + "\\n")
os.write(1, b"RFB 003.008\\n")
while True:
    data = os.read(0, 65536)
    if not data:
        break
    os.write(1, data.upper())
"""


def script(path: Path, text: str) -> Path:
    path.write_text(text.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RemoteTools:
    x11 = tmp_path / ".X11-unix"
    x11.mkdir()
    monkeypatch.setenv("FAKE_X11_DIR", str(x11))
    monkeypatch.setenv("FAKE_XVFB_LOG", str(tmp_path / "xvfb.jsonl"))
    monkeypatch.setenv("FAKE_VNC_LOG", str(tmp_path / "vnc.jsonl"))
    return RemoteTools(
        xvfb=script(tmp_path / "Xvfb", FAKE_XVFB), x11vnc=script(tmp_path / "x11vnc", FAKE_X11VNC)
    )


def log(path: Path) -> list:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# --- tools and display ----------------------------------------------------------------------------


def test_missing_tools_explain_how_to_install(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(BrowserLoginError, match="apt install xvfb x11vnc"):
        find_remote_tools()


def test_tools_are_found_on_path(tools: RemoteTools, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    assert find_remote_tools() == tools


def test_xauthority_file_is_private_and_well_formed(tmp_path: Path) -> None:
    path = tmp_path / "Xauthority"
    write_xauthority(path, 99, b"\x01" * 16)
    expected = (
        struct.pack("!H", 0xFFFF)
        + struct.pack("!H", 0)
        + struct.pack("!H", 2)
        + b"99"
        + struct.pack("!H", 18)
        + b"MIT-MAGIC-COOKIE-1"
        + struct.pack("!H", 16)
        + b"\x01" * 16
    )
    assert path.read_bytes() == expected
    assert path.stat().st_mode & 0o777 == 0o600


def test_virtual_display_takes_the_first_free_number(tools, tmp_path: Path, monkeypatch) -> None:
    x11 = tmp_path / ".X11-unix"
    (x11 / "X99").write_text("")  # display :99 is taken
    (tmp_path / ".X100-lock").write_text("")  # :100 is starting up elsewhere
    monkeypatch.setenv("FAKE_XVFB_FAIL", "101")  # :101 fails to start
    work = tmp_path / "work"
    with VirtualDisplay(tools.xvfb, work, socket_dir=x11, size=(800, 600)) as display:
        assert display.number == 102
        assert display.env["DISPLAY"] == ":102"
        auth = Path(display.env["XAUTHORITY"])
        assert auth.is_file() and auth.parent == work
        assert (x11 / "X102").exists()
        args = log(tmp_path / "xvfb.jsonl")[-1]
        assert args[:3] == [":102", "-screen", "0"] and args[3] == "800x600x24"
        assert "-auth" in args and "tcp" in args
    assert not auth.exists()
    deadline = time.monotonic() + 5
    while (x11 / "X102").exists():  # the server was stopped
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_virtual_display_that_never_starts_fails_clearly(tools, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FAKE_XVFB_FAIL", "99,100,101")
    x11 = tmp_path / ".X11-unix"
    with pytest.raises(BrowserLoginError, match=r"Xvfb .*:99 to :101"):
        with VirtualDisplay(tools.xvfb, tmp_path / "w", socket_dir=x11, attempts=3):
            pass
    assert not list((tmp_path / "w").iterdir())  # no X cookies left behind


# --- viewer server --------------------------------------------------------------------------------

TOKEN = "t0ken-for-tests"


@pytest.fixture
def server(tools, tmp_path: Path):
    events: list[str] = []
    viewer = ViewerServer(
        0,
        TOKEN,
        vnc_command=[str(tools.x11vnc), "-inetd"],
        vnc_env={"DISPLAY": ":42"},
        on_connect=lambda: events.append("connect"),
        on_done=lambda: events.append("done"),
    )
    with viewer:
        viewer.events = events  # type: ignore[attr-defined]  # test-only attribute
        yield viewer


def request(server, method: str, path: str, host: str | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    headers = {"Host": host or f"localhost:{server.port}"}
    conn.request(method, path, headers=headers)
    response = conn.getresponse()
    body = response.read()
    conn.close()
    return response, body


def test_page_and_viewer_files_are_served_privately(server) -> None:
    response, body = request(server, "GET", f"/?token={TOKEN}")
    assert response.status == 200 and b"viewer.js" in body
    assert response.getheader("Cache-Control") == "no-store"
    assert response.getheader("Referrer-Policy") == "no-referrer"
    assert "default-src 'self'" in str(response.getheader("Content-Security-Policy"))
    script_response, _ = request(server, "GET", "/novnc/core/rfb.js")
    assert script_response.status == 200
    assert str(script_response.getheader("Content-Type")).startswith("text/javascript")


@pytest.mark.parametrize(
    "path", ["/novnc/../../cli.py", "/novnc/%2e%2e/%2e%2e/cli.py", "/nothing", "/novnc/"]
)
def test_nothing_outside_the_viewer_is_served(server, path: str) -> None:
    response, _ = request(server, "GET", path)
    assert response.status == 404


def test_foreign_host_names_are_refused(server) -> None:
    # A web page that rebinds its own domain to 127.0.0.1 still sends its own Host header.
    response, _ = request(server, "GET", f"/?token={TOKEN}", host="evil.example:3333")
    assert response.status == 403


def test_done_needs_the_token(server) -> None:
    assert request(server, "POST", "/done?token=wrong")[0].status == 403
    assert server.events == []
    assert request(server, "POST", f"/done?token={TOKEN}")[0].status == 204
    assert server.events == ["done"]


def ws_connect(port: int, token: str) -> tuple[socket.socket, bytes]:
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = websocket.new_key()
    sock.sendall(
        f"GET /websockify?token={token} HTTP/1.1\r\nHost: localhost:{port}\r\n"
        f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n".encode()
    )
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(1)
        if not chunk:
            break
        head += chunk
    if b" 101 " in head:
        assert websocket.accept_key(key).encode() in head
    return sock, head


def recv_exact(sock: socket.socket):
    def read(size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    return read


def test_websocket_needs_the_token(server) -> None:
    sock, head = ws_connect(server.port, "wrong")
    sock.close()
    assert b" 403 " in head
    assert server.events == []


def test_websocket_is_bridged_to_a_fresh_inetd_vnc_server(server, tmp_path: Path) -> None:
    sock, head = ws_connect(server.port, TOKEN)
    assert b" 101 " in head
    read = recv_exact(sock)
    assert websocket.read_frame(read) == (True, websocket.OP_BINARY, b"RFB 003.008\n")
    sock.sendall(websocket.encode_frame(b"hello vnc", websocket.OP_BINARY, mask=True))
    assert websocket.read_frame(read)[2] == b"HELLO VNC"
    sock.sendall(websocket.encode_frame(b"", websocket.OP_CLOSE, mask=True))
    sock.close()
    assert server.events == ["connect"]
    started = log(tmp_path / "vnc.jsonl")
    assert started == [{"args": ["-inetd"], "display": ":42"}]


def test_busy_port_is_explained(tools) -> None:
    with socket.create_server(("127.0.0.1", 0)) as busy:
        port = busy.getsockname()[1]
        viewer = ViewerServer(port, TOKEN, vnc_command=["true"], vnc_env={})
        with pytest.raises(BrowserLoginError, match="--port"):
            viewer.__enter__()


# --- whole flow -----------------------------------------------------------------------------------


def test_ssh_tunnel_command_uses_the_address_this_session_came_in_on() -> None:
    env = {"SSH_CONNECTION": "10.1.2.3 51000 10.0.0.5 2222"}
    command = ssh_tunnel_command(3333, env, user="abl")
    assert command == "ssh -N -L 3333:localhost:3333 -p 2222 abl@10.0.0.5"
    assert ssh_tunnel_command(4444, {"SSH_CONNECTION": "a 1 b 22"}, user="u") == (
        "ssh -N -L 4444:localhost:4444 u@b"
    )
    assert ssh_tunnel_command(3333, {}, user="u", hostname="node.lan") == (
        "ssh -N -L 3333:localhost:3333 u@node.lan"
    )


def test_sign_in_remotely_end_to_end(tools, tmp_path: Path, monkeypatch) -> None:
    browser = make_fake_browser(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_WINDOW_WAITS", "1")
    monkeypatch.setenv("FAKE_ENV_LOG", str(tmp_path / "env.jsonl"))
    x11 = tmp_path / ".X11-unix"
    seen: dict[str, object] = {}

    def person(url: str) -> None:  # what the person does in their own browser
        seen["url"] = url
        ready = tmp_path / "auth" / "browser-profile" / "window-ready"
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:  # the window is up
            time.sleep(0.02)
        port = int(url.split(":")[2].split("/")[0])
        token = url.split("token=")[1]
        sock, head = ws_connect(port, token)
        assert b" 101 " in head
        sock.close()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", f"/done?token={token}", headers={"Host": f"localhost:{port}"})
        seen["done"] = conn.getresponse().status

    connected = []
    work = tmp_path / "auth" / "remote"
    text = sign_in_remotely(
        browser,
        tmp_path / "auth" / "browser-profile",
        work,
        port=0,
        tools=tools,
        socket_dir=x11,
        on_ready=lambda url: threading.Thread(target=person, args=(url,), daemon=True).start(),
        on_connect=lambda: connected.append(1),
    )
    assert f"SID\t{SECRET}" in text
    assert str(seen["url"]).startswith("http://localhost:")
    assert seen["done"] == 204 and connected == [1]
    window = calls(tmp_path)[0]
    assert "--headless" not in window and "--window-size=1280,900" in window
    env = log(tmp_path / "env.jsonl")[0]
    assert env["DISPLAY"] == ":99" and env["XAUTHORITY"].startswith(str(work))
    assert not any(work.iterdir()) if work.exists() else True  # X cookie removed
    assert not (tmp_path / "auth" / "browser-profile").exists()


def test_two_tokens_are_never_the_same(tools, tmp_path: Path, monkeypatch) -> None:
    browser = make_fake_browser(tmp_path, monkeypatch)
    urls: list[str] = []
    for _ in range(2):
        sign_in_remotely(
            browser,
            tmp_path / "profile",
            tmp_path / "work",
            port=0,
            tools=tools,
            socket_dir=tmp_path / ".X11-unix",
            on_ready=urls.append,
        )
    tokens = {url.split("token=")[1] for url in urls}
    assert len(tokens) == 2 and all(len(t) >= 32 for t in tokens)
    assert os.environ.get("DISPLAY") != ":99"  # the virtual display never leaks into this process
