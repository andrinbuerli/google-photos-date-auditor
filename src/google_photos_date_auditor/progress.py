"""tqdm progress bars, written to stderr so stdout stays clean for summaries."""

from __future__ import annotations

import sys
from typing import TextIO

from tqdm import tqdm


class Progress:
    """Factory for progress bars.

    Args:
        enabled: Show bars; when false, bars are created disabled (all calls are no-ops).
        stream: Output stream, stderr by default.
    """

    def __init__(self, enabled: bool = True, stream: TextIO | None = None) -> None:
        self.enabled = enabled
        self._stream = stream or sys.stderr

    def counter(self, description: str, unit: str = "img", initial: int = 0) -> tqdm:
        """Bar without a total: shows a running count and rate (used during enumeration)."""
        return tqdm(
            desc=description,
            unit=unit,
            initial=initial,
            total=None,
            file=self._stream,
            disable=not self.enabled,
            dynamic_ncols=True,
            mininterval=0.25,
        )

    def bar(self, description: str, total: int, unit: str = "img") -> tqdm:
        """Bar with a known total: shows count/total, percentage, rate and remaining time."""
        return tqdm(
            desc=description,
            unit=unit,
            total=total,
            file=self._stream,
            disable=not self.enabled,
            dynamic_ncols=True,
            mininterval=0.25,
        )
