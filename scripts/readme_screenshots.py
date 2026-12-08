"""Render the README's terminal screenshots from the offline demo.

Runs ``scan`` against ``examples/mock_library.json`` plus a few hundred generated photos (never
touches Google), then ``review`` and ``stats`` in a pseudo-terminal so they print their real
colours, and saves each as an SVG terminal window with rich. Usage: ``just readme-screenshots``.
"""

from __future__ import annotations

import fcntl
import io
import json
import os
import pty
import random
import re
import struct
import subprocess
import sys
import tempfile
import termios
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from rich.console import Console
from rich.text import Text

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "images"
PROG = "google-photos-date-auditor"
MOCK = ["--set", "provider=mock", "--set", "mock_library=library.json"]
ANSI = re.compile(r"\x1b\[[0-9;]*m")
ZURICH = ZoneInfo("Europe/Zurich")
UTC = ZoneInfo("UTC")
HOUR, DAY = 3600.0, 86400.0
# Days a phone was replaced and its chat backup restored: older WhatsApp photos land on them.
RESTORE_DAYS = [datetime(2021, 9, 14, 19, tzinfo=ZURICH), datetime(2024, 3, 2, 16, tzinfo=ZURICH)]


def _offset(rng: random.Random, taken: datetime, whatsapp: bool) -> float:
    """Google time minus filename time, in seconds, for one generated photo (0: dates agree).

    The mix mimics a real library: most dates agree; WhatsApp photos from before a restored chat
    backup sit on the restore day; trips abroad (whole hours); drifting camera clocks; exports
    and screenshots dated by upload. Google's date never passes the last generated day.
    """
    restore = next((day for day in RESTORE_DAYS if day > taken), None)
    if whatsapp and restore is not None and rng.random() < 0.7:
        return (restore - taken).total_seconds() + rng.uniform(0, 3 * HOUR)
    kind = rng.choices(
        ["match", "trip", "drift", "upload", "wrong_day"], weights=[40, 22, 16, 14, 8]
    )[0]
    if kind == "match" or whatsapp:  # WhatsApp names carry no time: only the restore shows
        return 0.0
    if kind == "trip":  # time zone left at home, or a camera set to UTC
        return rng.choice([-1, 1]) * HOUR * rng.choice([1, 1, 1, 2, 2, 6, 7, 9])
    if kind == "drift":  # camera clock off by seconds to an hour
        return rng.choice([-1, 1]) * rng.choice([rng.uniform(5, 60), rng.uniform(60, 3000)])
    if kind == "upload":  # export or edit dated by when it was saved
        return rng.uniform(3 * HOUR, 6 * DAY)
    return rng.choice([-1, 1]) * DAY * rng.randint(1, 20)  # date typed wrong


def demo_library(count: int = 520, seed: int = 7) -> dict:
    """The example library plus ``count`` generated photos, reproducible from ``seed``.

    Generated photos are dated 2019-2026-10, before the example photos, so ``review`` (newest
    first) still opens on the hand-written examples.
    """
    library = json.loads((ROOT / "examples" / "mock_library.json").read_text())
    rng = random.Random(seed)
    start = datetime(2019, 1, 1, tzinfo=ZURICH)
    span = (datetime(2026, 10, 31, tzinfo=ZURICH) - start).total_seconds()
    for number in range(count):
        taken = start + timedelta(seconds=rng.uniform(0, span))
        taken = taken.replace(hour=rng.randint(8, 21), microsecond=0)  # no DST-gap times
        kind = rng.choices(["IMG", "PXL", "WA", "Screenshot", "DSC"], weights=[40, 25, 20, 9, 6])[0]
        if kind == "PXL":
            name = f"PXL_{taken.astimezone(UTC):%Y%m%d_%H%M%S}{rng.randint(0, 999):03d}.jpg"
        elif kind == "WA":
            taken = taken.replace(hour=12)  # WhatsApp names carry the date only
            name = f"IMG-{taken:%Y%m%d}-WA{number:04d}.jpg"
        elif kind == "Screenshot":
            name = f"Screenshot_{taken:%Y%m%d_%H%M%S}.png"
        else:
            name = f"{kind}_{taken:%Y%m%d_%H%M%S}.jpg"
        offset = _offset(rng, taken, whatsapp=kind == "WA")
        captured = (taken + timedelta(seconds=round(offset))).astimezone(ZURICH)
        library["items"].append(
            {
                "media_key": f"AF1Qip-gen{number:04d}",
                "filename": name,
                "captured": captured.isoformat(),
            }
        )
    library["page_size"] = 100
    return library


def run_in_terminal(args: list[str], cwd: Path, columns: int) -> str:
    """Run the CLI with a pseudo-terminal as stdout and return what it printed, colours included.

    Raises:
        RuntimeError: if the command exits with a non-zero status.
    """
    env = {k: v for k, v in os.environ.items() if k != "NO_COLOR"}
    env.update(PAGER="cat", COLUMNS=str(columns), LINES="200", TERM="xterm-256color")
    leader, follower = pty.openpty()
    fcntl.ioctl(follower, termios.TIOCSWINSZ, struct.pack("HHHH", 200, columns, 0, 0))
    command = ["uv", "run", "-q", "--project", str(ROOT), PROG, *args, *MOCK]
    process = subprocess.Popen(
        command, cwd=cwd, env=env, stdin=follower, stdout=follower, stderr=follower
    )
    os.close(follower)
    chunks = []
    while True:
        try:
            data = os.read(leader, 65536)
        except OSError:  # EIO: the child closed the terminal
            break
        if not data:
            break
        chunks.append(data)
    os.close(leader)
    if process.wait() != 0:
        raise RuntimeError(f"{' '.join(args)} failed:\n{b''.join(chunks).decode(errors='replace')}")
    return b"".join(chunks).decode().replace("\r\n", "\n")


def first_entries(text: str, count: int) -> str:
    """The review listing cut before its entry number ``count + 1``."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if ANSI.sub("", line).startswith("photo ")]
    end = starts[count] if len(starts) > count else len(lines)
    return "\n".join(lines[:end]).rstrip() + "\n"


def save_svg(command: str, output: str, path: Path, width: int) -> None:
    """Save ``$ command`` and its ANSI ``output`` as an SVG terminal window at ``path``."""
    console = Console(record=True, width=width, file=io.StringIO(), force_terminal=True)
    console.print(Text("$ ", style="bold green") + Text(command, style="bold"))
    console.print(Text.from_ansi(output.rstrip("\n")))
    console.save_svg(str(path), title=command)


def main() -> None:
    """Write docs/images/review.svg and stats.svg; raises if any demo command fails."""
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as scratch:
        cwd = Path(scratch)
        (cwd / "library.json").write_text(json.dumps(demo_library()))
        subprocess.run(
            ["uv", "run", "-q", "--project", str(ROOT), PROG, "scan", *MOCK],
            cwd=cwd,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        review = first_entries(run_in_terminal(["review"], cwd, columns=100), count=2)
        save_svg(f"{PROG} review", review, OUT / "review.svg", width=100)
        stats = run_in_terminal(["stats"], cwd, columns=92)
        save_svg(f"{PROG} stats", stats, OUT / "stats.svg", width=92)
    print(f"Wrote {OUT / 'review.svg'} and {OUT / 'stats.svg'}", file=sys.stderr)


if __name__ == "__main__":
    main()
