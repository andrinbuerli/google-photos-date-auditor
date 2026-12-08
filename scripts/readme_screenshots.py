"""Render the README's terminal screenshots from the offline demo.

Runs ``scan`` against a copy of ``examples/mock_library.json`` (never touches Google), then
``review`` and ``stats`` in a pseudo-terminal so they print their real colours, and saves each
as an SVG terminal window with rich. Usage: ``just readme-screenshots``.
"""

from __future__ import annotations

import fcntl
import io
import os
import pty
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
from pathlib import Path

from rich.console import Console
from rich.text import Text

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "images"
PROG = "google-photos-date-auditor"
MOCK = ["--set", "provider=mock", "--set", "mock_library=library.json"]
ANSI = re.compile(r"\x1b\[[0-9;]*m")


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
        shutil.copy(ROOT / "examples" / "mock_library.json", cwd / "library.json")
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
