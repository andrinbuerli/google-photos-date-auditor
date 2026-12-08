"""Browse the last audit's mismatches and proposed fixes, one entry per photo, like ``git log``.

Reads ``mismatches.csv`` and, when present, ``change_plan.json`` from the output directory. It
never contacts Google Photos.
"""

from __future__ import annotations

import csv
import json
import os
import random
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import typer

from google_photos_date_auditor.models import Category
from google_photos_date_auditor.reporting import CHANGE_PLAN, MISMATCHES

SHOW_CHOICES = ("all", "fixes", "eligible", "blocked")
SORT_CHOICES = ("time", "difference")
_ORDER_TEXT = {"time": "newest first", "difference": "largest difference first"}
_LABEL_WIDTH = 11


class ReviewError(ValueError):
    """There is no audit to review, it cannot be read, or a filter is invalid."""


@dataclass(frozen=True, slots=True)
class ReviewItem:
    """One mismatch of the last audit, with its proposed fix if any.

    Attributes:
        media_key: Item identifier.
        filename: Item filename.
        url: Link to the item in the Google Photos web UI.
        category: Mismatch category (a :class:`.Category` value).
        convention: Filename convention that was recognised.
        confidence: Confidence of that convention.
        timezone_assumption: How the filename's wall clock was interpreted.
        google_time: Capture time in Google Photos (ISO 8601).
        filename_time: Time in the filename (ISO 8601, or a date only).
        difference_seconds: Google time minus filename time, in seconds, if comparable.
        proposed_time: Proposed new capture time (ISO 8601), or ``""`` if none.
        explanation: Why the audit classified it so.
        eligible: Whether ``fix`` would apply the proposal; ``None`` without a plan entry.
        ineligible_reason: Why not, when ``eligible`` is false.
    """

    media_key: str
    filename: str
    url: str
    category: str
    convention: str
    confidence: str
    timezone_assumption: str
    google_time: str
    filename_time: str
    difference_seconds: float | None
    proposed_time: str
    explanation: str
    eligible: bool | None
    ineligible_reason: str | None


def load_review(directory: Path) -> list[ReviewItem]:
    """Read the last audit in ``directory``.

    Raises:
        ReviewError: If there is no ``mismatches.csv`` or a file cannot be parsed.
    """
    mismatches = directory / MISMATCHES
    if not mismatches.is_file():
        raise ReviewError(f"no audit in {directory}; run 'audit' (or 'scan') first")
    plan = _plan_entries(directory / CHANGE_PLAN)
    items = []
    try:
        with mismatches.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                eligible, reason = plan.get(row["media_key"], (None, None))
                difference = row.get("difference_seconds") or ""
                items.append(
                    ReviewItem(
                        media_key=row["media_key"],
                        filename=row.get("filename") or "(no filename)",
                        url=row.get("url") or "",
                        category=row.get("category") or "",
                        convention=row.get("convention") or "",
                        confidence=row.get("confidence") or "",
                        timezone_assumption=row.get("timezone_assumption") or "",
                        google_time=row.get("google_time") or "",
                        filename_time=row.get("filename_time") or "",
                        difference_seconds=float(difference) if difference else None,
                        proposed_time=row.get("proposed_time") or "",
                        explanation=row.get("explanation") or "",
                        eligible=eligible,
                        ineligible_reason=reason,
                    )
                )
    except (KeyError, ValueError, csv.Error) as exc:
        raise ReviewError(f"{mismatches} cannot be read: {exc}") from exc
    return items


def _plan_entries(path: Path) -> dict[str, tuple[bool, str | None]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            str(entry["media_key"]): (bool(entry["eligible"]), entry.get("ineligible_reason"))
            for entry in data["entries"]
        }
    except (ValueError, KeyError, TypeError) as exc:
        raise ReviewError(f"{path} cannot be read: {exc}") from exc


def _instant(item: ReviewItem) -> float:
    try:
        return datetime.fromisoformat(item.google_time).timestamp()
    except ValueError:
        return float("-inf")


def select(
    items: Sequence[ReviewItem],
    *,
    show: str = "all",
    categories: Iterable[str] = (),
    sort: str = "time",
    sample: int | None = None,
    seed: int | None = None,
) -> list[ReviewItem]:
    """Filter, optionally sample, and order mismatches.

    Args:
        items: All mismatches.
        show: ``all``; ``fixes`` (a fix is proposed); ``eligible`` (``fix`` would apply it);
            ``blocked`` (no fix would be applied).
        categories: Keep only these categories (case-insensitive); empty keeps all.
        sort: ``time`` (Google capture time, newest first) or ``difference`` (largest first).
        sample: Keep this many, chosen at random (all if there are fewer).
        seed: Seed for ``sample``, to get the same sample again.

    Raises:
        ReviewError: On an unknown ``show``, ``sort`` or category.
    """
    if show not in SHOW_CHOICES:
        raise ReviewError(f"--show must be one of {', '.join(SHOW_CHOICES)}")
    if sort not in SORT_CHOICES:
        raise ReviewError(f"--sort must be one of {', '.join(SORT_CHOICES)}")
    wanted = {name.upper() for name in categories}
    known = {category.value for category in Category}
    for name in sorted(wanted - known):
        raise ReviewError(f"unknown category {name!r}; use one of {', '.join(sorted(known))}")
    chosen = [
        item
        for item in items
        if (not wanted or item.category in wanted)
        and (
            show == "all"
            or (show == "fixes" and item.proposed_time)
            or (show == "eligible" and item.eligible is True)
            or (show == "blocked" and item.eligible is not True)
        )
    ]
    if sample is not None:
        chosen = random.Random(seed).sample(chosen, min(sample, len(chosen)))  # noqa: S311 - not security relevant
    if sort == "difference":
        return sorted(chosen, key=lambda item: -abs(item.difference_seconds or 0.0))
    return sorted(chosen, key=_instant, reverse=True)


def human_difference(seconds: float | None) -> str:
    """Describe Google time minus filename time, e.g. ``Google is 1h 02m 03s earlier ...``."""
    if seconds is None:
        return "not comparable"
    direction = "later" if seconds >= 0 else "earlier"
    rest = abs(seconds)
    days, rest = divmod(rest, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    two_digit = f"{int(secs):02d}" if secs == int(secs) else f"{secs:06.3f}".rstrip("0")
    if days:
        text = f"{int(days)}d {int(hours)}h {int(minutes):02d}m {two_digit}s"
    elif hours:
        text = f"{int(hours)}h {int(minutes):02d}m {two_digit}s"
    elif minutes:
        text = f"{int(minutes)}m {two_digit}s"
    else:
        text = f"{secs:g}s"
    return f"Google is {text} {direction} than the filename"


def _when(value: str) -> str:
    """``2020-01-08T12:00:00.000+01:00`` -> ``2020-01-08 12:00:00 +01:00``; dates unchanged."""
    if "T" not in value:
        return value or "-"
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return value
    text = moment.strftime("%Y-%m-%d %H:%M:%S")
    if moment.microsecond:
        text += f".{moment.microsecond // 1000:03d}"
    offset = moment.strftime("%z")
    return f"{text} {offset[:3]}:{offset[3:]}" if offset else text


def format_item(item: ReviewItem, *, color: bool) -> str:
    """One entry: a header line, labelled fields and the indented explanation."""

    def style(text: str, **kwargs: object) -> str:
        return typer.style(text, **kwargs) if color else text  # type: ignore[arg-type]  # typer's own keywords

    def field(label: str, value: str) -> str:
        return f"{label + ':':<{_LABEL_WIDTH}}{value}"

    details = ", ".join(
        part
        for part in (item.convention, f"{item.confidence} confidence" if item.confidence else "")
        if part
    )
    if not item.proposed_time:
        fix = style("no fix proposed", dim=True)
    else:
        proposed = _when(item.proposed_time)
        if item.eligible is True:
            fix = f"{proposed}  " + style("will be applied by 'fix'", fg=typer.colors.GREEN)
        elif item.eligible is False:
            reason = item.ineligible_reason or "not eligible"
            fix = f"{proposed}  " + style(f"not applied: {reason}", fg=typer.colors.RED)
        else:
            fix = f"{proposed}  " + style("(not in the change plan)", dim=True)
    lines = [
        style(f"photo {item.filename}", fg=typer.colors.YELLOW) + f" ({item.category})",
        field("Google", _when(item.google_time)),
        field("Filename", _when(item.filename_time) + (f"  ({details})" if details else "")),
        *([field("Read as", item.timezone_assumption)] if item.timezone_assumption else []),
        field("Off by", human_difference(item.difference_seconds)),
        field("Fix", fix),
    ]
    if item.url:
        lines.append(field("Link", item.url))
    if item.explanation:
        lines += ["", f"    {item.explanation}"]
    return "\n".join(lines)


def format_review(
    items: Sequence[ReviewItem], *, total: int, color: bool, sort: str = "time"
) -> str:
    """The whole listing: a count line, then one entry per item separated by blank lines."""
    header = f"{len(items)} of {total} mismatches from the last audit, {_ORDER_TEXT[sort]}"
    blocks = [header, *(format_item(item, color=color) for item in items)]
    return "\n\n".join(blocks) + "\n"


def page_text(text: str, *, terminal: bool | None = None) -> None:
    """Show ``text`` through a pager on a terminal (``$PAGER``, else ``less``), like ``git log``.

    ``less`` gets ``LESS=FRX`` unless set: it exits at once when the text fits on one screen
    and keeps colours. Output that is not a terminal, or a missing pager, gets plain text.
    """
    if terminal is None:
        terminal = sys.stdout.isatty()
    default = "more" if sys.platform == "win32" else "less"
    command = shlex.split(os.environ.get("PAGER") or default, posix=sys.platform != "win32")
    if not terminal or not command or shutil.which(command[0]) is None:
        typer.echo(text, nl=False)
        return
    env = {**os.environ, "LESS": os.environ.get("LESS", "FRX")}
    try:
        subprocess.run(command, input=text.encode("utf-8"), env=env, check=False)  # noqa: S603 - the person's own pager
    except OSError:
        typer.echo(text, nl=False)
