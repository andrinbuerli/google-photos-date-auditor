import csv
import json
import re
import stat
import sys
from pathlib import Path

import pytest

from google_photos_date_auditor.models import RESULT_COLUMNS
from google_photos_date_auditor.review import (
    ReviewError,
    format_review,
    human_difference,
    load_review,
    page_text,
    select,
)

ROWS = [
    {
        "media_key": "k-old",
        "filename": "IMG_20200101_120000.jpg",
        "url": "https://photos.google.com/photo/k-old",
        "category": "DATE_MISMATCH",
        "convention": "camera",
        "confidence": "high",
        "timezone_assumption": "Europe/Zurich",
        "google_time": "2020-01-08T12:00:00.000+01:00",
        "filename_time": "2020-01-01T12:00:00+01:00",
        "difference_seconds": "604800.000",
        "proposed_time": "2020-01-01T12:00:00.000+01:00",
        "explanation": "Google's date is 7 days after the filename's",
    },
    {
        "media_key": "k-new",
        "filename": "PXL_20260101_080000000.jpg",
        "url": "https://photos.google.com/photo/k-new",
        "category": "TIME_MISMATCH",
        "convention": "pixel",
        "confidence": "high",
        "timezone_assumption": "UTC",
        "google_time": "2026-01-01T12:00:00.000+01:00",
        "filename_time": "2026-01-01T08:00:00+00:00",
        "difference_seconds": "10800.000",
        "proposed_time": "2026-01-01T09:00:00.000+01:00",
        "explanation": "3 hours apart",
    },
    {
        "media_key": "k-wa",
        "filename": "IMG-20250505-WA0001.jpg",
        "url": "https://photos.google.com/photo/k-wa",
        "category": "LOW_CONFIDENCE",
        "convention": "whatsapp",
        "confidence": "medium",
        "timezone_assumption": "",
        "google_time": "2025-05-04T18:00:00.000+02:00",
        "filename_time": "2025-05-05",
        "difference_seconds": "-86400.000",
        "proposed_time": "",
        "explanation": "WhatsApp dates may be the day the image was received",
    },
]
PLAN_ENTRIES = {"k-old": (True, None), "k-new": (False, "needs --include-uncertain")}


def write_audit(directory: Path, plan: bool = True) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "mismatches.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=RESULT_COLUMNS)
        writer.writeheader()
        for row in ROWS:
            writer.writerow({column: row.get(column, "") for column in RESULT_COLUMNS})
    if plan:
        entries = [
            {"media_key": key, "eligible": eligible, "ineligible_reason": reason}
            for key, (eligible, reason) in PLAN_ENTRIES.items()
        ]
        (directory / "change_plan.json").write_text(json.dumps({"entries": entries}))
    return directory


def keys(items) -> list[str]:
    return [item.media_key for item in items]


def test_missing_audit_explains(tmp_path: Path) -> None:
    with pytest.raises(ReviewError, match="no audit .* run 'audit'"):
        load_review(tmp_path)


def test_items_join_the_plan(tmp_path: Path) -> None:
    items = {item.media_key: item for item in load_review(write_audit(tmp_path))}
    assert items["k-old"].eligible is True
    assert items["k-new"].eligible is False
    assert items["k-new"].ineligible_reason == "needs --include-uncertain"
    assert items["k-wa"].eligible is None and items["k-wa"].proposed_time == ""


def test_without_plan_fixes_are_unknown(tmp_path: Path) -> None:
    items = load_review(write_audit(tmp_path, plan=False))
    assert all(item.eligible is None for item in items)


def test_default_order_is_newest_first_like_git_log(tmp_path: Path) -> None:
    items = load_review(write_audit(tmp_path))
    assert keys(select(items)) == ["k-new", "k-wa", "k-old"]
    assert keys(select(items, sort="difference")) == ["k-old", "k-wa", "k-new"]  # 7d, 1d, 3h


@pytest.mark.parametrize(
    ("show", "expected"),
    [("fixes", ["k-new", "k-old"]), ("eligible", ["k-old"]), ("blocked", ["k-new", "k-wa"])],
)
def test_show_filters(tmp_path: Path, show: str, expected: list[str]) -> None:
    assert keys(select(load_review(write_audit(tmp_path)), show=show)) == expected


def test_category_filter_ignores_case(tmp_path: Path) -> None:
    items = load_review(write_audit(tmp_path))
    assert keys(select(items, categories={"low_confidence", "date_mismatch"})) == ["k-wa", "k-old"]


def test_category_filter_accepts_kebab_case(tmp_path: Path) -> None:
    items = load_review(write_audit(tmp_path))
    assert keys(select(items, categories={"date-mismatch"})) == ["k-old"]
    assert keys(select(items, categories={"Time-Mismatch"})) == ["k-new"]


def test_unknown_filters_are_errors(tmp_path: Path) -> None:
    items = load_review(write_audit(tmp_path))
    with pytest.raises(ReviewError, match="unknown category 'BOGUS'"):
        select(items, categories={"bogus"})
    with pytest.raises(ReviewError, match="--show"):
        select(items, show="some")
    with pytest.raises(ReviewError, match="--sort"):
        select(items, sort="size")


def test_sample_is_random_but_repeatable_with_a_seed(tmp_path: Path) -> None:
    items = load_review(write_audit(tmp_path)) * 20  # 60 entries
    first = select(items, sample=5, seed=7)
    assert len(first) == 5
    assert keys(first) == keys(select(items, sample=5, seed=7))
    assert len(select(items, sample=500)) == 60
    dated = [item.google_time for item in first]
    assert dated == sorted(dated, reverse=True)  # a sample is still shown newest first


def test_human_difference() -> None:
    assert human_difference(604800) == "Google is 7d 0h 00m 00s later than the filename"
    assert human_difference(-3723.5) == "Google is 1h 02m 03.5s earlier than the filename"
    assert human_difference(0.25) == "Google is 0.25s later than the filename"
    assert human_difference(None) == "not comparable"


def test_entries_read_like_git_log(tmp_path: Path) -> None:
    items = load_review(write_audit(tmp_path))
    text = format_review(select(items), total=len(items), color=False)
    assert text.splitlines()[0] == "3 of 3 mismatches from the last audit, newest first"
    first = text.index("photo IMG-20250505")
    second = text.index("photo IMG_20200101")
    assert first < second
    old = text[second:]
    assert "Google:    2020-01-08 12:00:00 +01:00" in old
    assert (
        "Filename:  2020-01-01 12:00:00 +01:00  (camera, high confidence)\nRead as:   Europe/Zurich"
        in old
    )
    assert "Fix:       2020-01-01 12:00:00 +01:00  will be applied by 'fix'" in old
    assert "Link:      https://photos.google.com/photo/k-old" in old
    assert "    Google's date is 7 days after the filename's" in old
    assert "not applied: needs --include-uncertain" in text
    assert "no fix proposed" in text
    assert "\x1b[" not in text
    assert "\x1b[" in format_review(select(items), total=3, color=True)


def test_empty_selection_says_so(tmp_path: Path) -> None:
    text = format_review([], total=3, color=False)
    assert "0 of 3" in text


# --- pager ----------------------------------------------------------------------------------------


def fake_pager(tmp_path: Path) -> Path:
    script = tmp_path / "pager"
    script.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        f"open({str(tmp_path / 'paged.txt')!r}, 'w').write(os.environ.get('LESS', '') + '|' + "
        "sys.stdin.read())\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


@pytest.mark.skipif(sys.platform == "win32", reason="the fake pager is a POSIX script")
def test_terminal_output_goes_through_the_pager(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("PAGER", str(fake_pager(tmp_path)))
    monkeypatch.delenv("LESS", raising=False)
    page_text("hello\n", terminal=True)
    assert (tmp_path / "paged.txt").read_text() == "FRX|hello\n"  # like git: quit if one screen
    assert capsys.readouterr().out == ""


def test_pipes_and_missing_pagers_get_plain_output(tmp_path: Path, monkeypatch, capsys) -> None:
    page_text("plain\n", terminal=False)
    monkeypatch.setenv("PAGER", str(tmp_path / "no-such-pager"))
    page_text("still plain\n", terminal=True)
    assert capsys.readouterr().out == "plain\nstill plain\n"


# --- stats ----------------------------------------------------------------------------------------

from google_photos_date_auditor.review import (  # noqa: E402 - stats tests start here
    ReviewItem,
    bucket_counts,
    format_stats,
    short_span,
)


def item(difference: float | None, category: str = "DATE_MISMATCH") -> ReviewItem:
    return ReviewItem(
        media_key=str(difference),
        filename="f.jpg",
        url="",
        category=category,
        convention="",
        confidence="",
        timezone_assumption="",
        google_time="2026-01-01T00:00:00+00:00",
        filename_time="",
        difference_seconds=difference,
        proposed_time="",
        explanation="",
        eligible=None,
        ineligible_reason=None,
    )


def test_buckets_split_by_side_and_magnitude() -> None:
    hour, day = 3600, 86400
    items = [item(d) for d in (-30, 2 * hour, 2 * hour, -3 * day, 400 * day, None)]
    counts = dict(bucket_counts(items))
    assert counts[("earlier", "< 1 min")] == 1
    assert counts[("later", "1–3 h")] == 2
    assert counts[("earlier", "1–7 d")] == 1
    assert counts[("later", "> 1 yr")] == 1
    assert sum(counts.values()) == 5  # the not comparable one is counted separately
    rows = [key for key, _ in bucket_counts(items)]
    assert rows[0] == ("earlier", "1–7 d") and rows[-1] == ("later", "> 1 yr")  # outside in
    assert ("later", "< 1 min") in rows  # empty buckets inside the range keep the shape


def column_height(lines: list[str], label: str, occurrence: int = 0) -> int:
    """Bar cells above the x axis in the column whose axis label is ``label``."""
    axis = next(
        i for i, line in enumerate(lines) if line.strip() and set(line.strip()) <= set("─┼-+")
    )
    label_rows = lines[axis + 1 : axis + 4]
    starts = [
        (row, m.start())
        for row, line in enumerate(label_rows)
        for m in re.finditer(re.escape(label) + r"(?=\s|$)", line)
    ]
    starts.sort(key=lambda found: found[1])
    x = starts[occurrence][1]
    return sum(1 for line in lines[:axis] if len(line) > x and line[x] in "█▁▂▃▄▅▆▇#")


def test_stats_chart_is_a_column_histogram() -> None:
    hour = 3600
    items = [item(d) for d in [-hour] * 6 + [2 * hour] * 3 + [90.0, None]]
    text = format_stats(items, total=11, width=80, color=False, unicode=True)
    lines = text.splitlines()
    assert lines[0].startswith("Off by: Google time minus filename time, 10 of 11 mismatches")
    earlier, later = column_height(lines, "1-3h", 0), column_height(lines, "1-3h", 1)
    assert earlier == 10 and 0 < later < earlier  # the tallest bar fills the chart height
    assert column_height(lines, "1-10m", 0) == 0 and column_height(lines, "1-10m", 1) >= 1
    axis = next(line for line in lines if "┼" in line)
    assert set(axis.strip()) == {"─", "┼"}
    legend = next(line for line in lines if "◀" in line)
    assert legend.index("◀ Google earlier") < axis.index("┼") < legend.index("Google later ▶")
    assert any(re.fullmatch(r"\s*6\s*", line[: axis.index("┼")]) for line in lines)  # count on top
    assert "Not comparable: 1" in text
    assert "Whole hours under a day: 9 of 10" in text and "time zone" in text
    assert "Min: 1m 30s   Median: 1h   Max: 2h" in text  # absolute values
    assert all(len(line) <= 80 for line in lines)


def test_stats_chart_fits_narrow_terminals_and_ascii() -> None:
    day = 86400
    spread = [-400 * day, -40 * day, -3 * day, -0.5 * day, -2 * 3600, -1200, -120, -5]
    items = [item(d) for d in spread + [-d for d in spread]]  # all 20 buckets
    text = format_stats(items, total=16, width=80, color=False, unicode=False)
    lines = text.splitlines()
    assert all(len(line) <= 80 for line in lines)
    assert "█" not in text and "#" in text and "+" in text
    for label in (">1y", "1-12mo", "<1m"):
        assert column_height(lines, label, 0) == column_height(lines, label, 1) > 0


def test_stats_without_comparable_differences() -> None:
    text = format_stats([item(None)], total=1, width=60, color=False, unicode=True)
    assert "nothing to plot" in text


# --- prefixes -------------------------------------------------------------------------------------

from google_photos_date_auditor.review import filename_prefix  # noqa: E402


@pytest.mark.parametrize(
    ("name", "prefix"),
    [
        ("IMG_20261128_142341.jpg", "IMG"),
        ("IMG-20261129-WA0015.jpg", "IMG"),  # the separator does not matter
        ("PXL_20261128_142341214.jpg", "PXL"),
        ("Screenshot_20261128-142341.png", "Screenshot"),
        ("DSC00042.JPG", "DSC"),
        ("20261128_142341.jpg", "(no prefix)"),
        ("2026-11-28 14.23.41.jpg", "(no prefix)"),
        ("(no filename)", "(no prefix)"),
    ],
)
def test_filename_prefix(name: str, prefix: str) -> None:
    assert filename_prefix(name) == prefix


def named(name: str, difference: float | None) -> ReviewItem:
    from dataclasses import replace

    return replace(item(difference), filename=name, media_key=f"{name}{difference}")


def test_prefix_filter_ignores_case(tmp_path: Path) -> None:
    items = load_review(write_audit(tmp_path))
    assert keys(select(items, prefixes={"pxl_"})) == ["k-new"]
    assert keys(select(items, prefixes={"img"})) == ["k-wa", "k-old"]
    assert keys(select(items, prefixes={"IMG-"})) == ["k-wa", "k-old"]  # IMG_ and IMG- alike


def test_stats_table_splits_by_prefix() -> None:
    hour = 3600
    items = (
        [named("IMG_1.jpg", -hour)] * 2
        + [named("IMG_2.jpg", -3 * 86400.0)]
        + [named("PXL_1.jpg", 2 * hour)] * 4
        + [named("PXL_2.jpg", 1800.0)]
        + [named("IMG-1-WA1.jpg", None)]
    )
    text = format_stats(items, total=9, width=80, color=False, unicode=True)
    table = text[text.index("By filename prefix") :]
    rows = {line.split()[0]: line.split() for line in table.splitlines()[2:] if line.strip()}
    assert list(rows) == ["PXL", "IMG"]  # most mismatches first; IMG_ and IMG- together
    assert rows["PXL"][1:4] == ["5", "0", "5"]  # mismatches, earlier, later
    assert rows["IMG"][1:5] == ["4", "3", "0", "1"]  # 1 not comparable
    header = table.splitlines()[1].split()
    assert header[6:10] == ["Min", "Median", "Max", "Whole"]  # after "Not comparable"
    assert rows["PXL"][5:8] == ["30m", "2h", "2h"]  # min, median, max of |difference|
    assert rows["IMG"][5:8] == ["1h", "1h", "3d"]
    assert all(len(line) <= 100 for line in table.splitlines())
    assert "── PXL" not in text  # per-prefix charts only on request


def test_stats_by_prefix_draws_a_chart_per_prefix_and_groups_the_rest() -> None:
    names = [chr(ord("A") + i) * 2 for i in range(8)]  # AA, BB, ...
    items = [named(f"{names[i]}_x.jpg", -60.0 * (i + 1)) for i in range(8) for _ in range(8 - i)]
    text = format_stats(
        items, total=len(items), width=80, color=False, unicode=True, by_prefix=True
    )
    charts = re.findall(r"^── (\S+(?: \S+)?) \((\d+) mismatch(?:es)?\)", text, re.M)
    assert [name for name, _ in charts] == [*names[:6], "other"]
    assert dict(charts)["other"] == "3"  # GG_ (2) and HH_ (1)
    assert sum(int(count) for _, count in charts) == len(items)


def test_stats_by_prefix_heading_counts_one_mismatch_in_the_singular() -> None:
    text = format_stats(
        [named("PXL_1.jpg", 60.0)], total=1, width=80, color=False, unicode=True, by_prefix=True
    )
    assert "── PXL (1 mismatch) ──" in text


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0.25, "0.25s"),
        (12.0, "12s"),
        (125.0, "2m 5s"),
        (3600.0, "1h"),
        (38700.0, "10h 45m"),
        (86400.0 + 3 * 3600 + 59, "1d 3h"),  # two largest units only
        (-6 * 86400.0, "6d"),  # no sign
        (7 * 86400.0, "1w"),
        (10 * 86400.0 + 3600, "1w 3d"),
        (30 * 86400.0, "1mo"),  # a month is 30 days, as in the histogram
        (45 * 86400.0, "1mo 2w"),
        (365 * 86400.0, "1y"),  # a year is 365 days
        (366 * 86400.0, "1y"),  # 0mo is the second unit; days are finer
        (800 * 86400.0, "2y 2mo"),
    ],
)
def test_short_span(seconds: float, text: str) -> None:
    assert short_span(seconds) == text


def test_short_span_shows_more_units_on_request() -> None:
    assert short_span(410 * 86400.0 + 3 * 3600, units=3) == "1y 1mo 2w"
    assert short_span(400 * 86400.0, units=3) == "1y 1mo"  # 0w dropped, 5d too fine
    assert short_span(3723.0, units=3) == "1h 2m 3s"


def test_short_span_rejects_fewer_than_one_unit() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        short_span(60.0, units=0)


# --- colour -----------------------------------------------------------------------------------

ANSI = re.compile(r"\x1b\[[0-9;]*m")
CYAN, MAGENTA = "\x1b[36m", "\x1b[35m"


def test_review_colour_never_changes_the_layout(tmp_path: Path) -> None:
    items = select(load_review(write_audit(tmp_path)))
    plain = format_review(items, total=3, color=False)
    assert ANSI.sub("", format_review(items, total=3, color=True)) == plain


def test_review_colours_off_by_like_stats_and_dims_the_explanation(tmp_path: Path) -> None:
    text = format_review(select(load_review(write_audit(tmp_path))), total=3, color=True)
    assert f"{MAGENTA}Google is 7d 0h 00m 00s later than the filename" in text
    assert f"{CYAN}Google is 1d 0h 00m 00s earlier than the filename" in text
    assert "\x1b[2m    Google's date is 7 days after the filename's" in text
    assert "\x1b[4mhttps://photos.google.com/photo/k-old" in text  # links underlined


def stats_items() -> list:
    hour = 3600
    return (
        [named("IMG_1.jpg", -hour)] * 2
        + [named("PXL_1.jpg", 2 * hour)] * 4
        + [named("IMG-1-WA1.jpg", None)]
    )


@pytest.mark.parametrize("by_prefix", [False, True])
def test_stats_colour_never_changes_the_layout(by_prefix: bool) -> None:
    items = stats_items()
    kwargs = {"total": len(items), "width": 80, "unicode": True, "by_prefix": by_prefix}
    plain = format_stats(items, color=False, **kwargs)
    assert ANSI.sub("", format_stats(items, color=True, **kwargs)) == plain


def test_stats_colours_earlier_and_later_everywhere() -> None:
    text = format_stats(stats_items(), total=7, width=80, color=True, unicode=True)
    assert f"{CYAN}◀ Google earlier" in text and f"{MAGENTA}Google later ▶" in text
    assert text.startswith("\x1b[1mOff by:")  # bold title
    table = text[text.index("By filename prefix") :].splitlines()
    assert table[1].startswith("\x1b[1m")  # bold header row
    pxl = next(line for line in table if "PXL" in line)  # earlier 0, later 4
    img = next(line for line in table if "IMG" in line)  # earlier 2, later 0
    assert MAGENTA in pxl and CYAN not in pxl  # only non-zero counts are coloured
    assert CYAN in img and MAGENTA not in img
