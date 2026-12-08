"""A stand-in for Chrome used by the browser and remote sign-in tests (POSIX only)."""

import json
import stat
import sys
from pathlib import Path

import pytest

SECRET = "browser-secret"

FAKE_BROWSER = """#!{python}
# Stands in for Chrome: the interactive run exits at once (the person closed the window); the
# headless run answers DevTools requests either on fds 3 (in) and 4 (out), NUL-terminated JSON,
# or with --remote-debugging-port=0 over a WebSocket announced in DevToolsActivePort.
import base64, hashlib, json, os, socket, struct, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if os.environ.get("FAKE_ENV_LOG"):
    with open(os.environ["FAKE_ENV_LOG"], "a") as log:
        log.write(json.dumps({{k: os.environ.get(k) for k in ("DISPLAY", "XAUTHORITY")}}) + "\\n")
profile = next(a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir="))
if "--headless" not in args:
    if os.environ.get("FAKE_WINDOW_WAITS"):  # stay open until terminated, like a real window
        import signal, time
        def finish(*_):
            open(os.path.join(profile, "signed-in"), "w").close()
            sys.exit(0)
        signal.signal(signal.SIGTERM, finish)
        open(os.path.join(profile, "window-ready"), "w").close()
        while True:
            time.sleep(0.05)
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


def make_fake_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    browser = tmp_path / "fake-chrome"
    browser.write_text(FAKE_BROWSER.format(python=sys.executable))
    browser.chmod(browser.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log.jsonl"))
    monkeypatch.setenv("FAKE_COOKIES", json.dumps(GOOGLE_COOKIES))
    return browser


def calls(tmp_path: Path) -> list[list[str]]:
    """Arguments of every start of the fake browser, in order."""
    return [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()]
