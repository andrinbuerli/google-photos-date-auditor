"""Browse the last audit's mismatches and proposed fixes, one entry per photo, like ``git log``.

Reads ``mismatches.csv`` and, when present, ``change_plan.json`` from the output directory. It
never contacts Google Photos.
"""

from __future__ import annotations

import csv
import json
import os
import random
import re
import shlex
import shutil
import statistics
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import typer

from google_photos_date_auditor.models import category_slug, parse_category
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


_PREFIX = re.compile(r"[A-Za-z]+")
NO_PREFIX = "(no prefix)"


def filename_prefix(filename: str) -> str:
    """Leading letters of a filename: ``IMG_1.jpg`` and ``IMG-1.jpg`` both give ``IMG``.

    The separator after the letters is ignored so one camera's or app's files stay together;
    case is kept as written. Names that do not start with a letter get :data:`NO_PREFIX`.
    """
    match = _PREFIX.match(filename)
    return match.group(0) if match else NO_PREFIX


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
    prefixes: Iterable[str] = (),
) -> list[ReviewItem]:
    """Filter, optionally sample, and order mismatches.

    Args:
        items: All mismatches.
        show: ``all``; ``fixes`` (a fix is proposed); ``eligible`` (``fix`` would apply it);
            ``blocked`` (no fix would be applied).
        categories: Keep only these categories, as :func:`parse_category` reads them (case
            ignored, ``date-mismatch`` equals ``DATE_MISMATCH``); empty keeps all.
        prefixes: Keep only these filename prefixes (see :func:`filename_prefix`; case and a
            trailing ``_`` or ``-`` ignored, so ``IMG_`` matches ``IMG-`` too); empty keeps all.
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
    try:
        wanted = {parse_category(name).value for name in categories}
    except ValueError as exc:
        raise ReviewError(str(exc)) from None
    wanted_prefixes = {prefix.rstrip("_-").casefold() for prefix in prefixes}
    chosen = [
        item
        for item in items
        if (not wanted or item.category in wanted)
        and (not wanted_prefixes or filename_prefix(item.filename).casefold() in wanted_prefixes)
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
    return f"Google is {span(seconds)} {direction} than the filename"


def span(seconds: float) -> str:
    """A duration without sign, e.g. ``7d 0h 00m 00s``, ``1h 02m 03.5s`` or ``0.25s``."""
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
    return text


#: Units for :func:`short_span`; months and years are fixed lengths, as in :data:`BUCKETS`.
_UNITS = (
    ("y", 365 * 86400),
    ("mo", 30 * 86400),
    ("w", 7 * 86400),
    ("d", 86400),
    ("h", 3600),
    ("m", 60),
    ("s", 1),
)


def short_span(seconds: float, *, units: int = 2) -> str:
    """A duration without sign in its ``units`` largest units, e.g. ``1y 2mo``, ``10h 45m``.

    Units run from years down to seconds, with a week of 7 days, a month of 30 days and a
    year of 365 days (the histogram's buckets), so ``396d`` gives ``1y 1mo``. The ``units``
    units are consecutive from the largest non-zero one; zeros among them are left out and
    finer units dropped, not rounded (``1d 3h 59s`` gives ``1d 3h``). Under a minute it is
    plain seconds, e.g. ``12s`` or ``0.25s``.

    Raises:
        ValueError: If ``units`` is less than 1.
    """
    if units < 1:
        raise ValueError(f"units must be at least 1, not {units}")
    rest = abs(seconds)
    if rest < 60:
        return f"{rest:g}s"
    parts: list[str] = []
    started = 0
    for unit, size in _UNITS:
        amount, rest = divmod(rest, size)
        if amount or started:
            started += 1
            if amount:
                parts.append(f"{int(amount)}{unit}")
            if started == units:
                break
    return " ".join(parts)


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


# One palette for review and stats: Google earlier than the filename is cyan, later is magenta.
EARLIER_COLOUR = typer.colors.CYAN
LATER_COLOUR = typer.colors.MAGENTA


def _styler(color: bool) -> Callable[..., str]:
    """``typer.style`` when ``color`` is true, else the text unchanged (same visible width)."""

    def style(text: str, **kwargs: object) -> str:
        return typer.style(text, **kwargs) if color else text  # type: ignore[arg-type]  # typer's own keywords

    return style


def format_item(item: ReviewItem, *, color: bool) -> str:
    """One entry: a header line, labelled fields and the indented explanation."""
    style = _styler(color)

    def field(label: str, value: str) -> str:
        return style(f"{label + ':':<{_LABEL_WIDTH}}", dim=True) + value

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
    difference = item.difference_seconds
    if difference is None:
        off_by = style(human_difference(difference), dim=True)
    else:
        off_by = style(
            human_difference(difference),
            fg=EARLIER_COLOUR if difference < 0 else LATER_COLOUR,
        )
    lines = [
        style(f"photo {item.filename}", fg=typer.colors.YELLOW, bold=True)
        + " ("
        + style(item.category, bold=True)
        + ")",
        field("Google", _when(item.google_time)),
        field("Filename", _when(item.filename_time) + (f"  ({details})" if details else "")),
        *([field("Read as", item.timezone_assumption)] if item.timezone_assumption else []),
        field("Off by", off_by),
        field("Fix", fix),
    ]
    if item.url:
        lines.append(field("Link", style(item.url, fg=typer.colors.BLUE, underline=True)))
    if item.explanation:
        lines += ["", style(f"    {item.explanation}", dim=True)]
    return "\n".join(lines)


def scope_note(categories: Iterable[str]) -> str:
    """Header suffix naming a category filter, e.g. `` (date-mismatch only)``; empty without one.

    Raises:
        ReviewError: On an unknown category.
    """
    try:
        slugs = sorted({category_slug(parse_category(name)) for name in categories})
    except ValueError as exc:
        raise ReviewError(str(exc)) from None
    return f" ({', '.join(slugs)} only)" if slugs else ""


def format_review(
    items: Sequence[ReviewItem],
    *,
    total: int,
    color: bool,
    sort: str = "time",
    categories: Iterable[str] = (),
) -> str:
    """The whole listing: a count line, then one entry per item separated by blank lines.

    ``categories`` only labels the header (see :func:`scope_note`); filter with :func:`select`.
    """
    header = (
        f"{len(items)} of {total} mismatches from the last audit{scope_note(categories)}, "
        f"{_ORDER_TEXT[sort]}"
    )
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


#: Histogram buckets by size of the difference: (upper bound in seconds, label).
BUCKETS = (
    (60, "< 1 min"),
    (600, "1–10 min"),
    (3600, "10 min–1 h"),
    (3 * 3600, "1–3 h"),
    (12 * 3600, "3–12 h"),
    (86400, "12 h–1 d"),
    (7 * 86400, "1–7 d"),
    (30 * 86400, "1–4 wk"),
    (365 * 86400, "1–12 mo"),
    (float("inf"), "> 1 yr"),
)
#: Short bucket names for the x axis.
_SHORT = {
    "< 1 min": "<1m",
    "1–10 min": "1-10m",
    "10 min–1 h": "10m-1h",
    "1–3 h": "1-3h",
    "3–12 h": "3-12h",
    "12 h–1 d": "12h-1d",
    "1–7 d": "1-7d",
    "1–4 wk": "1-4w",
    "1–12 mo": "1-12mo",
    "> 1 yr": ">1y",
}
_UP_EIGHTHS = " ▁▂▃▄▅▆▇"
_ASCII = str.maketrans({"–": "-", "│": "|", "─": "-", "┼": "+", "◀": "<", "▶": ">"})
#: Rows of the chart's plot area.
CHART_HEIGHT = 10


def bucket_counts(items: Iterable[ReviewItem]) -> list[tuple[tuple[str, str], int]]:
    """Counts per (side, bucket) along one axis, from "earlier, largest" to "later, largest".

    Side is ``earlier`` when Google's time is before the filename's. Items without a
    comparable difference are left out; rows outside the outermost non-empty ones are dropped.
    """
    counts: dict[tuple[str, str], int] = {}
    for item in items:
        if item.difference_seconds is None:
            continue
        side = "earlier" if item.difference_seconds < 0 else "later"
        size = abs(item.difference_seconds)
        label = next(label for bound, label in BUCKETS if size < bound)
        counts[(side, label)] = counts.get((side, label), 0) + 1
    axis = [("earlier", label) for _, label in reversed(BUCKETS)]
    axis += [("later", label) for _, label in BUCKETS]
    used = [index for index, key in enumerate(axis) if counts.get(key)]
    if not used:
        return []
    return [(key, counts.get(key, 0)) for key in axis[used[0] : used[-1] + 1]]


def _compact(count: int) -> str:
    if count < 1000:
        return str(count)
    return f"{count / 1000:.1f}k" if count < 10_000 else f"{count // 1000}k"


Cell = str | tuple[str, str]


def _column_chart(
    rows: list[tuple[tuple[str, str], int]],
    *,
    width: int,
    color: bool,
    unicode: bool,
    height: int = CHART_HEIGHT,
) -> list[str]:
    """Vertical bars over a horizontal axis: Google earlier on the left, later on the right."""
    labels = [_SHORT[label] for (_, label), _ in rows]
    counts = [count for _, count in rows]
    sides = [side for (side, _), _ in rows]
    columns = len(rows)
    split = sides.count("earlier")  # earlier buckets come first
    divider = 1 if 0 < split < columns else 0
    label_width = max(len(label) for label in labels)
    col_width = min(label_width + 1, max(3, (width - divider) // columns))
    label_rows = -(-(label_width + 1) // col_width)  # staggered when columns are narrow
    bar_width = col_width - 1
    plot_width = columns * col_width + divider
    divider_x = split * col_width

    def x_of(index: int) -> int:
        return index * col_width + (divider if index >= split else 0)

    grid: list[list[Cell]] = [[" "] * plot_width for _ in range(height + 1)]
    peak = max(counts)
    for index, count in enumerate(counts):
        if not count:
            continue
        colour = EARLIER_COLOUR if sides[index] == "earlier" else LATER_COLOUR
        if unicode:
            eighths = max(1, round(count / peak * height * 8))
            full, part = divmod(eighths, 8)
        else:
            full, part = max(1, round(count / peak * height)), 0
        x = x_of(index)
        for level in range(full):
            for dx in range(bar_width):
                grid[level][x + dx] = ("█" if unicode else "#", colour)
        if part:
            for dx in range(bar_width):
                grid[full][x + dx] = (_UP_EIGHTHS[part], colour)
        top = full + (1 if part else 0)
        text = _compact(count)
        start = x + max(0, (bar_width - len(text)) // 2)
        for offset, char in enumerate(text):
            if start + offset < plot_width and grid[top][start + offset] == " ":
                grid[top][start + offset] = char

    def render(cells: list[Cell]) -> str:
        out = []
        for cell in cells:
            if isinstance(cell, tuple):
                out.append(typer.style(cell[0], fg=cell[1]) if color else cell[0])
            else:
                out.append(cell)
        return "".join(out).rstrip()

    plot = [render(grid[level]) for level in range(height, -1, -1)]
    axis = ["─"] * plot_width
    if divider:
        axis[divider_x] = "┼"
    label_lines = [[" "] * plot_width for _ in range(label_rows)]
    for index, label in enumerate(labels):
        line = label_lines[index % label_rows]
        x = x_of(index)
        for offset, char in enumerate(label):
            if x + offset < plot_width:
                line[x + offset] = char
    style = _styler(color)
    left, right = "◀ Google earlier", "Google later ▶"
    if divider:
        pad = max(0, len(left) + 1 - divider_x)
        legend = (
            " " * (divider_x + pad - len(left) - 1)
            + style(left, fg=EARLIER_COLOUR)
            + "  "
            + style(right, fg=LATER_COLOUR)
        )
    else:
        pad = 0
        legend = (
            style(left + " than the filename", fg=EARLIER_COLOUR)
            if split
            else style(right.replace(" ▶", " than the filename ▶"), fg=LATER_COLOUR)
        )
    shift = " " * pad
    lines = [shift + line for line in plot]
    lines.append(shift + "".join(axis))
    lines += [(shift + "".join(line)).rstrip() for line in label_lines]
    lines.append(legend)
    return lines


def _by_prefix(items: Iterable[ReviewItem]) -> list[tuple[str, list[ReviewItem]]]:
    """Items grouped by filename prefix, most items first (ties by name)."""
    groups: dict[str, list[ReviewItem]] = {}
    for item in items:
        groups.setdefault(filename_prefix(item.filename), []).append(item)
    return sorted(groups.items(), key=lambda group: (-len(group[1]), group[0]))


def _prefix_table(groups: list[tuple[str, list[ReviewItem]]], *, color: bool) -> list[str]:
    header = (
        "Prefix",
        "Mismatches",
        "Earlier",
        "Later",
        "Not comparable",
        "Min",
        "Median",
        "Max",
        "Whole h",
    )
    table: list[tuple[str, ...]] = [header]
    for name, members in groups:
        values = [m.difference_seconds for m in members if m.difference_seconds is not None]
        magnitudes = [abs(v) for v in values]
        table.append(
            (
                name,
                str(len(members)),
                str(sum(1 for v in values if v < 0)),
                str(sum(1 for v in values if v >= 0)),
                str(len(members) - len(values)),
                short_span(min(magnitudes)) if magnitudes else "-",
                short_span(statistics.median(magnitudes)) if magnitudes else "-",
                short_span(max(magnitudes)) if magnitudes else "-",
                str(sum(1 for d in magnitudes if 3600 <= d < 86400 and d % 3600 < 1)),
            )
        )
    widths = [max(len(row[i]) for row in table) for i in range(len(header))]
    style = _styler(color)
    lines = [style("By filename prefix", bold=True) + " (see 'review --prefix NAME'):"]
    for number, row in enumerate(table):
        cells = [
            cell.ljust(widths[i]) if i == 0 else cell.rjust(widths[i]) for i, cell in enumerate(row)
        ]
        line = "  ".join(cells).rstrip()
        if number == 0:
            lines.append(style(line, bold=True))
            continue
        cells[-1] = cells[-1].rstrip()
        cells[0] = style(cells[0], fg=typer.colors.YELLOW)
        for column, colour in ((2, EARLIER_COLOUR), (3, LATER_COLOUR)):
            if row[column] != "0":
                cells[column] = style(cells[column], fg=colour)
        lines.append("  ".join(cells))
    return lines


def format_stats(
    items: Sequence[ReviewItem],
    *,
    total: int,
    width: int,
    color: bool,
    unicode: bool,
    by_prefix: bool = False,
    top_prefixes: int = 6,
    categories: Iterable[str] = (),
) -> str:
    """A text histogram of Google time minus filename time, a summary and a table by prefix.

    Args:
        items: Mismatches to plot.
        total: Number of mismatches in the audit (for the header).
        width: Line width to fit, in characters.
        color: Whether to add ANSI colours (earlier cyan, later magenta); the layout is the same.
        unicode: Whether block and box characters may be used; else plain ASCII.
        by_prefix: Also draw a smaller chart for each filename prefix.
        top_prefixes: Prefixes charted separately with ``by_prefix``, most mismatches first;
            the rest share one chart named ``other``.
        categories: Category filter already applied to ``items``, named in the header.
    """
    differences = [i.difference_seconds for i in items if i.difference_seconds is not None]
    header = (
        f"Off by: Google time minus filename time, {len(differences)} of {total} mismatches "
        f"(last audit){scope_note(categories)}"
    )
    style = _styler(color)
    lines = [style(header, bold=True), ""]
    rows = bucket_counts(items)
    if not rows:
        lines.append("No comparable differences: nothing to plot.")
    else:
        lines += _column_chart(rows, width=width, color=color, unicode=unicode)
        lines.append("")
        lines.append(
            style("earlier", fg=EARLIER_COLOUR)
            + ": Google's date is before the filename's; "
            + style("later", fg=LATER_COLOUR)
            + ": after it."
        )
        magnitudes = [abs(d) for d in differences]
        whole_hours = sum(1 for d in magnitudes if 3600 <= d < 86400 and d % 3600 < 1)
        lines.append(
            f"Min: {style(short_span(min(magnitudes), units=3), bold=True)}"
            f"   Median: {style(short_span(statistics.median(magnitudes), units=3), bold=True)}"
            f"   Max: {style(short_span(max(magnitudes), units=3), bold=True)}"
        )
        if whole_hours:
            lines.append(
                f"Whole hours under a day: {whole_hours} of {len(differences)} (often a time "
                "zone or camera clock set wrong)"
            )
    not_comparable = len(items) - len(differences)
    if not_comparable:
        lines.append(f"Not comparable: {not_comparable} (e.g. a time-zone gap; see 'review')")
    groups = _by_prefix(items)
    if groups:
        lines += ["", *_prefix_table(groups, color=color)]
    if by_prefix and groups:
        charted = groups[:top_prefixes]
        rest = [item for _, members in groups[top_prefixes:] for item in members]
        if rest:
            charted.append(("other", rest))
        for name, members in charted:
            lines += [
                "",
                style(
                    f"── {name} ({len(members)} mismatch{'' if len(members) == 1 else 'es'}) ──",
                    bold=True,
                ),
            ]
            rows = bucket_counts(members)
            if rows:
                lines += _column_chart(rows, width=width, color=color, unicode=unicode, height=6)
            else:
                lines.append("No comparable differences.")
    text = "\n".join(lines) + "\n"
    return text if unicode else text.translate(_ASCII)
