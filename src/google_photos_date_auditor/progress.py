"""Progress reporting on stderr, so stdout stays clean for summaries.

On a terminal, tqdm bars are redrawn in place. When stderr is not a terminal (``nohup``, cron,
systemd, a redirected log file) the same information is written as plain lines, at most once per
``log_interval`` seconds plus a final line, so long headless runs produce readable logs.
"""

from __future__ import annotations

import sys
from typing import TextIO

from tqdm import tqdm

#: Seconds between progress lines when not writing to a terminal.
DEFAULT_LOG_INTERVAL = 30.0


class _LineWriter:
    """File-like adapter turning tqdm's in-place redraws into separate, de-duplicated lines."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._last = ""

    def write(self, text: str) -> int:
        for part in text.replace("\n", "\r").split("\r"):
            line = part.strip()
            if line and line != self._last:
                self._stream.write(line + "\n")
                self._last = line
        return len(text)

    def flush(self) -> None:
        self._stream.flush()


class Progress:
    """Factory for progress bars.

    Args:
        enabled: Show progress; when false, bars are created disabled (all calls are no-ops).
        stream: Output stream, stderr by default.
        log_interval: Minimum seconds between lines when ``stream`` is not a terminal.
    """

    def __init__(
        self,
        enabled: bool = True,
        stream: TextIO | None = None,
        log_interval: float = DEFAULT_LOG_INTERVAL,
    ) -> None:
        self.enabled = enabled
        self._stream = stream or sys.stderr
        isatty = getattr(self._stream, "isatty", None)
        self._interactive = bool(isatty and isatty())
        self._log_interval = log_interval

    def _make(self, description: str, unit: str, total: int | None, initial: int) -> tqdm:
        if self._interactive:
            return tqdm(
                desc=description,
                unit=unit,
                total=total,
                initial=initial,
                file=self._stream,
                disable=not self.enabled,
                dynamic_ncols=True,
                mininterval=0.25,
            )
        return tqdm(
            desc=description,
            unit=unit,
            total=total,
            initial=initial,
            file=_LineWriter(self._stream),  # pyright: ignore[reportArgumentType]  # duck-typed file
            disable=not self.enabled,
            ncols=100,
            ascii=True,
            mininterval=self._log_interval,
            miniters=1,
        )

    def counter(self, description: str, unit: str = "img", initial: int = 0) -> tqdm:
        """Progress without a total: running count and rate (used during enumeration)."""
        return self._make(description, unit, None, initial)

    def bar(self, description: str, total: int, unit: str = "img") -> tqdm:
        """Progress with a known total: count/total, percentage, rate and remaining time."""
        return self._make(description, unit, total, 0)
