import io
import os
import signal
import sys
import time

import pytest

from google_photos_date_auditor.cli import install_signal_handlers
from google_photos_date_auditor.progress import Progress


def test_non_terminal_progress_is_line_based() -> None:
    stream = io.StringIO()
    progress = Progress(stream=stream, log_interval=0)
    with progress.bar("Comparing timestamps", total=3) as bar:
        for _ in range(3):
            bar.update(1)
    text = stream.getvalue()
    assert "\r" not in text
    lines = [line for line in text.splitlines() if line]
    assert lines, text
    assert all(line.startswith("Comparing timestamps") for line in lines)
    assert "3/3" in lines[-1]


def test_non_terminal_progress_is_throttled() -> None:
    stream = io.StringIO()
    progress = Progress(stream=stream, log_interval=3600)
    with progress.counter("Enumerating library") as bar:
        for _ in range(1000):
            bar.update(1)
    lines = [line for line in stream.getvalue().splitlines() if line]
    assert len(lines) <= 3  # first, (maybe) one interim, final


def test_terminal_progress_uses_bars() -> None:
    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    stream = Tty()
    with Progress(stream=stream).bar("x", total=1) as bar:
        bar.update(1)
    assert "\r" in stream.getvalue()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_termination_signals_stop_gracefully(name: str) -> None:
    # Looked up by name: Windows has no SIGHUP, and this module must still import there.
    signum, hangup = signal.Signals[name], signal.Signals["SIGHUP"]
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, hangup)}
    try:
        install_signal_handlers()
        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), signum)
            time.sleep(5)  # the handler interrupts this sleep
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)
