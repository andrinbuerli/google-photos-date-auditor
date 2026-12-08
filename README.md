# google-photos-date-auditor

Find, and optionally fix, photos in Google Photos whose capture date disagrees with the date in
their filename.

```
PXL_20261128_142341214.jpg   filename says 2026-11-28 14:23:41 UTC
                             Google Photos says 2026-11-27 …       → DATE_MISMATCH
```

The tool is **read-only by default.** Every command is a DRY RUN unless you pass `--hot`.

## Contents

- [Why](#why)
- [How it works](#how-it-works)
- [Supported filename conventions](#supported-filename-conventions)
- [Installation](#installation)
- [Authentication](#authentication)
- [Quick start](#quick-start)
- [CLI reference](#cli-reference)
- [Example output](#example-output)
- [Reports](#reports)
- [Dry run and hot mode](#dry-run-and-hot-mode)
- [Timezone handling](#timezone-handling)
- [Classification and confidence](#classification-and-confidence)
- [Recovery and rollback](#recovery-and-rollback)
- [Known limitations](#known-limitations)
- [Privacy and security](#privacy-and-security)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## Why

Capture dates in Google Photos go wrong more often than you would expect: images that lost their
EXIF data when copied between devices, phones with a wrong clock, messaging apps that strip
metadata, bulk uploads that used the upload time. Many cameras and phones also write the capture
time into the **filename**, which survives all of this. This tool compares the two across your
whole library and tells you where they disagree. Only when you ask explicitly does it correct
Google Photos, with a journal you can roll back.

## How it works

1. **Enumerate.** List every item in the library *and* the archive, using metadata only. Items
   are de-duplicated by media key and cached in SQLite. The listing is resumable and shows a
   running count.
2. **Fetch filenames.** Look up filenames and current capture times in batches. No image bytes
   are downloaded.
3. **Compare.** Parse each filename with a registry of conventions and compare it with the
   capture time, offline, with exact progress (processed, total, %, rate, ETA, mismatches,
   errors).
4. **Plan.** Write a deterministic `change_plan.json`. Detecting a mismatch and deciding whether
   a correction is safe to apply are separate steps.
5. **Apply** (only with `--hot`). For each eligible item: re-read the remote value, check it
   still equals the planned original, validate the target, fsync a journal record, write,
   re-read and verify.

Access to Google Photos goes through [gpwc](https://github.com/xob0t/google_photos_web_client),
an unofficial client for the private web API. The official Library API cannot see existing
libraries since March 2025. [docs/provider-evaluation.md](docs/provider-evaluation.md) explains
the choice and compares the alternatives.

## Supported filename conventions

| Example | Encoded timestamp | Convention | Interpreted as | Confidence |
|---|---|---|---|---|
| `IMG-20261129-WA0015.jpg` | 2026-11-29 (date only) | `whatsapp` | local date; may be the receive/save date | medium, needs `--include-whatsapp` |
| `PXL_20261128_142341214.jpg` | 2026-11-28 14:23:41.214 | `google_pixel` | **UTC** | high |
| `IMG_20261128_142341.jpg` (also `MVIMG_`, `PANO_`) | 2026-11-28 14:23:41 | `camera_img` | local time | high |
| `DSC_20261128_142341.jpg` | 2026-11-28 14:23:41 | `camera_dsc` | local time | medium |
| `Screenshot_20261128_142341.png`, `Screenshot_20261128-142341_Chrome.jpg` | 2026-11-28 14:23:41 | `screenshot` | local time | high |
| `20261128_142341.jpg` | 2026-11-28 14:23:41 | `bare_datetime` | local time | medium |
| `2026-11-28 14.23.41.jpg` | 2026-11-28 14:23:41 | `dropbox_datetime` | local time | medium |
| `holiday_20261128_142341.jpg` | 2026-11-28 14:23:41 | `embedded_datetime` | local time | **low**, needs `--include-uncertain` |

Every convention accepts:

- a missing or any short extension (`.jpg`, `.JPG`, `.heic`, none);
- duplicate suffixes: `(1)`, ` (2)`, `_1`;
- edit suffixes: `~2` (Google Photos edit), `-edited`, `_edited`, `-bearbeitet`, `-EFFECTS`,
  `-COLLAGE`, `-ANIMATION`, `_HDR`;
- Pixel mode tags such as `.PORTRAIT`, `.MP`, `.NIGHT`, `.RAW-01.COVER`.

Directory prefixes (`/` or `\`) are stripped. Matching is case-insensitive.

Ambiguous names are never guessed: `IMG_1234.jpg`, `20261128.jpg` (no time), and names with two
date-time groups are reported as `UNRECOGNIZED_FILENAME`. Impossible values (month 13, February
30, 29 February in a non-leap year, hour 24, second 60, years before 1990, dates in the future)
are reported as `INVALID_FILENAME_DATE`.

**Adding a convention.** Subclass `FilenameParser`, or create a `RegexParser` with named groups
`year month day [hour minute second ms]`, and register it:

```python
from google_photos_date_auditor.parsers import RegexParser, default_registry
from google_photos_date_auditor.models import Confidence, Precision, TimeBasis

registry = default_registry()
registry.register(
    RegexParser(
        "gopro",
        r"GOPR_(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})_(?P<hour>\d{2})(?P<minute>\d{2})(?P<second>\d{2})(?:\.\w+)?",
        precision=Precision.SECOND,
        basis=TimeBasis.LOCAL,
        confidence=Confidence.MEDIUM,
        timezone_note="local camera clock",
        description="GoPro filename",
    ),
    first=True,
)
```

Each parse result carries the timestamp, its precision, the timezone assumption, the convention
name, a confidence level and an explanation. All of these show up in the reports.

## Installation

You need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/). The package is **not
published on PyPI**.

```bash
# From a clone of this repository
uv tool install .

# Or straight from the Git repository, once it is hosted
uv tool install git+https://github.com/USERNAME/google-photos-date-auditor.git

google-photos-date-auditor --help
```

The tool runs on Linux, macOS and Windows. On Windows, the owner-only file permissions described
below are not enforced. Keep the auth and output directories in your user profile.

## Authentication

Google offers no official API that can read an existing library, so the tool uses the session
cookies of a browser where you are signed in to photos.google.com. This procedure is the one gpwc
recommends:

1. Install a cookies.txt exporter such as
   [Get cookies.txt LOCALLY](https://chromewebstore.google.com/detail/cclelndahbckbenkjhflpdbgdldlbecc)
   and allow it to run in private windows.
2. Open a **private/incognito** window, sign in to Google and open
   [photos.google.com](https://photos.google.com/).
3. Open a new empty tab, close the Photos tab, and use **Export All Cookies** to save
   `cookies.txt`.
4. Close the private window. Don't use that browser session again, so the cookies stay valid
   for longer.
5. Store and verify the session:

   ```bash
   google-photos-date-auditor auth --cookies ~/Downloads/cookies.txt --expect-account you@gmail.com
   rm ~/Downloads/cookies.txt   # the tool keeps its own private copy
   ```

`auth` checks that the cookies open a signed-in session and, with `--expect-account`, that it
belongs to the account you name. It then copies the cookies into a private directory (mode 0700,
file mode 0600) together with the account e-mail. Every later run checks that the session still
belongs to that account and refuses to continue if it does not.

| Option | Meaning |
|---|---|
| `--cookies PATH` | Netscape `cookies.txt` to verify and store |
| `--account-index N` | Use `photos.google.com/u/N/` when the browser was signed in to several accounts |
| `--expect-account EMAIL` | Refuse a session for any other account |
| `--auth-dir DIR` | Credential directory (default: the per-user config directory, for example `~/.config/google-photos-date-auditor/auth`) |
| `--logout` | Delete the stored credentials |

## Quick start

```bash
google-photos-date-auditor auth --cookies cookies.txt   # once
google-photos-date-auditor count                       # how many images? (read-only)
google-photos-date-auditor scan --num-workers 16       # full audit, DRY RUN
#   → review photo_audit/mismatches.csv and photo_audit/proposed_changes.csv

google-photos-date-auditor scan --hot --max-changes 1  # apply ONE correction, check it in the web UI
google-photos-date-auditor apply --plan photo_audit/change_plan.json --hot   # apply the rest

google-photos-date-auditor rollback --journal photo_audit/mutation_journal.jsonl        # preview the undo
google-photos-date-auditor rollback --journal photo_audit/mutation_journal.jsonl --hot  # undo
```

To try the tool without a Google account, run `just demo`. It scans `examples/mock_library.json`
with the built-in mock provider.

## CLI reference

Every command prints a banner at the start that says whether it runs as **DRY RUN** (green) or
**HOT** (red).

### `scan`

Audit the library, write the reports and the change plan, and with `--hot` apply the eligible
corrections.

| Option | Default | Meaning |
|---|---|---|
| `--hot` | off | Actually write corrections. Without it, nothing is written. |
| `--num-workers N` | 8 | Threads that compare timestamps |
| `--num-download-workers N` | 4 | Concurrent metadata lookups (filenames and times only, never image bytes) |
| `--num-write-workers N` | 1 | Concurrent capture-time updates. 1 means sequential, which is recommended. |
| `--timezone ZONE` | `Europe/Zurich` | IANA zone used to interpret local-time filenames |
| `--tolerance-seconds S` | 2 | Largest difference that still counts as a match |
| `--from-date YYYY-MM-DD` / `--to-date YYYY-MM-DD` | none | Only images captured in this range of local calendar days (both ends inclusive) |
| `--max-images N` | none | Stop enumerating after N images, for trial runs |
| `--max-changes N` | none | Write at most N corrections. Never exceeded, even with concurrent writers. |
| `--output-dir DIR` | `photo_audit` | Where the cache, reports, journal and log are written |
| `--include-uncertain` | off | Make low-confidence corrections eligible |
| `--include-whatsapp` | off | Make WhatsApp corrections eligible |
| `--resume` | off | Continue an interrupted scan. Needs the same range and `--max-images`. |
| `--offline` | off | Re-process the cached metadata without network access, for example with another `--timezone` or `--tolerance-seconds` |
| `--set KEY=VALUE` | | Hydra override of any setting in [`configs/config.yaml`](src/google_photos_date_auditor/configs/config.yaml), such as `--set requests_per_second=1`. Repeatable. |
| `--verbose`, `-v` | off | Show INFO messages on the console |
| `--no-progress` | off | Hide the progress bars |

### `count`

Count the accessible images, archived images, videos and items you don't own, without fetching
filenames. Read-only. `--offline` reports from the cache. `--resume` continues an interrupted
count. A later `scan --resume` reuses the count's enumeration.

### `apply`

`apply --plan photo_audit/change_plan.json [--hot] [--max-changes N] [--num-write-workers N] [--journal PATH]`

Applies the entries marked `"eligible": true` in a reviewed plan. You can edit the plan
beforehand, for example to set `eligible` to `false` for entries you want to skip. Each item is
read again first and skipped as a *conflict* if it changed since the audit. The plan is bound to
the account it was created for. Without `--hot`, `apply` only reads the items and reports what it
would write.

### `rollback`

`rollback --journal photo_audit/mutation_journal.jsonl [--hot] [--max-changes N]`

Restores the original capture times recorded in a journal. An item is only restored if Google
Photos still shows the value this tool wrote, so later manual edits are kept. Restore writes are
journaled to `mutation_journal.rollback.jsonl`.

### `auth`

See [Authentication](#authentication).

**Exit codes:** `0` success · `1` failed or stopped corrections, or a request failure · `2`
invalid usage or configuration (also: incomplete cache, corrupt plan or journal) · `3`
authentication problem · `130` interrupted with Ctrl+C (progress is saved).

**Configuration.** Defaults come from the packaged Hydra config
[`configs/config.yaml`](src/google_photos_date_auditor/configs/config.yaml). It also holds
network tuning that has no dedicated flag: `requests_per_second` (2), `max_attempts` (6),
`backoff_base_seconds` (1), `backoff_max_seconds` (120), `request_timeout_seconds` (60),
`page_size` (500), `details_batch_size` (250) and `stop_on_failure` (true). Change any of them
with `--set`. HOT mode cannot be set in the config: only `--hot` enables it.

## Example output

```text
$ google-photos-date-auditor scan --num-workers 16
========================================================================
DRY RUN (scan): nothing will be modified in Google Photos.
Pass --hot to actually write changes.
========================================================================
Enumerating library: 46980img [02:41, 291.8img/s]
Fetching metadata: 100%|██████████| 46980/46980 [06:33<00:00, 119.4img/s]
Comparing timestamps: 100%|██████████| 46980/46980 [00:04<00:00, 11032.5img/s, errors=0, mismatches=1874]
Reports written to photo_audit/ (change plan: photo_audit/change_plan.json)
Summary (scan, DRY RUN)
----------------------------------------
Account                           you@gmail.com
Total accessible images           46980
Archived images                   1203
Videos skipped                    1231
Successfully processed            46978
Matching timestamps               31877
Mismatches                        1874
  DATE_MISMATCH                   902
  TIME_MISMATCH                   611
  DATE_AND_TIME_MISMATCH          301
  AMBIGUOUS_TIMEZONE              16
Unrecognized filenames            13224
Invalid filename dates            3
Low-confidence results            44
Missing metadata                  2
Processing errors                 0
Proposed corrections              1858
Eligible corrections              1350
Would apply                       1350
Applied corrections               0
Skipped corrections               0
Failed corrections                0
Total runtime                     673.2s
Output directory                  photo_audit
```

The numbers above are illustrative. Running `just demo` produces real output for the bundled
example library.

`scan --hot --max-changes 1` prints a red banner and adds a fourth progress bar,
`Applying corrections: 100%|██████████| 1350/1350`. Its summary then shows `Applied corrections
1` and `skipped_max_changes 1349`.

## Reports

All reports are written to `--output-dir` (default `photo_audit/`). They are written atomically
(temporary file, fsync, rename) and readable by your user only.

```text
photo_audit/
├── metadata.sqlite          # cache: items, scan cursor, results (enables --resume/--offline)
├── all_results.csv          # one row per image
├── mismatches.csv           # DATE/TIME/DATE_AND_TIME_MISMATCH, LOW_CONFIDENCE, AMBIGUOUS_TIMEZONE
├── unchecked.csv            # UNRECOGNIZED_FILENAME, INVALID_FILENAME_DATE, MISSING_METADATA, PROCESSING_ERROR
├── proposed_changes.csv     # every proposed correction, with eligibility and reason
├── change_plan.json         # deterministic, reviewable input for `apply`
├── mutation_journal.jsonl   # durable record of every write (only after --hot)
├── summary.json             # the summary above, plus limitations (apply/rollback write *_summary.json)
└── audit.log                # detailed log (no credentials, no HTTP URLs)
```

`proposed_changes.csv` (abridged):

```csv
media_key,filename,url,original_time,proposed_time,difference_seconds,category,convention,confidence,eligible,ineligible_reason,is_whatsapp,reason
AF1Qip-date-off,IMG_20261127_101500.jpg,https://photos.google.com/photo/AF1Qip-date-off,2026-11-20T10:15:00.000+01:00,2026-11-27T10:15:00.000+01:00,-604800.000,DATE_MISMATCH,camera_img,high,True,,False,Android camera filename (local time); encoded 2026-11-27 10:15:00; Google Photos differs by -604800s; proposing the filename time in Europe/Zurich
AF1Qip-whatsapp,IMG-20261125-WA0001.jpg,https://photos.google.com/photo/AF1Qip-whatsapp,2026-11-26T18:30:00.000+01:00,2026-11-25T18:30:00.000+01:00,86400.000,DATE_MISMATCH,whatsapp,medium,False,WhatsApp filename dates may be receive/save dates; pass --include-whatsapp to allow,True,…
```

A `change_plan.json` entry:

```json
{
  "category": "DATE_MISMATCH",
  "confidence": "high",
  "convention": "camera_img",
  "dedup_key": "…",
  "difference_seconds": -604800.0,
  "eligible": true,
  "filename": "IMG_20261127_101500.jpg",
  "ineligible_reason": null,
  "is_whatsapp": false,
  "media_key": "AF1Qip-date-off",
  "original": {"iso": "2026-11-20T10:15:00.000+01:00", "offset_seconds": 3600, "timestamp_ms": 1795166100000},
  "proposed": {"iso": "2026-11-27T10:15:00.000+01:00", "offset_seconds": 3600, "timestamp_ms": 1795770900000},
  "reason": "Android camera filename (local time); encoded 2026-11-27 10:15:00; …",
  "url": "https://photos.google.com/photo/AF1Qip-date-off"
}
```

## Dry run and hot mode

- **DRY RUN (default)** for `scan`, `apply` and `rollback`. The provider is wrapped in a
  read-only guard that raises on any write call, so a bug in the planning code cannot reach the
  write endpoint. `apply` and `rollback` still read each item, so they can report conflicts and
  what they would write.
- **HOT (`--hot`).** For each eligible item the tool:
  1. re-reads the item and skips it as a *conflict* unless its capture time **and filename**
     still equal the values in the plan;
  2. validates the target: whole seconds, an offset within ±14 h, between 1990 and tomorrow;
  3. reserves one `--max-changes` slot (atomically, so concurrent writers cannot exceed it);
  4. writes an `intent` record with the original value to the journal and **fsyncs** it;
  5. writes the new capture time (only the date, time and offset);
  6. re-reads the item and checks the change, then journals `applied` or
     `verification_failed`.

  An unexpected write error or a failed verification **stops all further writes** (unless you
  pass `--set stop_on_failure=false`). The exit code is then 1. With `--num-write-workers` above 1, writes
  that other workers had already started when the failure happened still finish (and are
  verified and journaled). No new writes begin after that.

The tool never changes image contents, embedded EXIF, filenames, albums, descriptions, sharing or
archive status, and it never deletes anything. The only write it uses is Google Photos' "edit
date & time" operation.

**Recommended first run:** `scan --hot --max-changes 1`. Then open the item's URL from
`proposed_changes.csv` and check the date in the Google Photos web UI.

## Timezone handling

All internal times are timezone-aware. Google Photos stores each item as a UTC instant plus a
display offset.

- **Pixel (`PXL_…`)** names are UTC by convention. The tool compares instants directly. A
  correction keeps the item's stored offset, or uses the configured zone's offset when the item
  has none.
- **Local-time names** (`IMG_`, `DSC_`, `Screenshot_`, …) are compared in two ways, and match if
  either agrees within the tolerance:
  1. with the wall clock in the item's own stored offset, so a photo taken in New York with
     -05:00 matches;
  2. with the name interpreted in `--timezone` (default `Europe/Zurich`), with correct DST.

  The tool proposes a correction only when the item's offset is the configured zone's offset. If
  the item has a different offset, the filename's zone is unknown, so the result is
  `AMBIGUOUS_TIMEZONE` and nothing is proposed.
- **DST.** A local time inside the spring-forward gap (for example 02:30 on 2026-03-29 in
  Zurich) does not exist. A time inside the autumn overlap (02:30 on 2026-10-25) exists twice.
  A gap time is always flagged `AMBIGUOUS_TIMEZONE`. An overlap time matches if either of its
  two instants agrees with Google Photos, and is flagged otherwise. Neither is ever resolved
  silently.
- **Date-only names (WhatsApp)** compare the calendar date as Google Photos displays it. A
  correction keeps the **existing local time of day** on the filename's date, with the DST offset
  valid on that date (for example 10:00 +02:00 in summer becomes 10:00 +01:00 in winter).
- **Midnight, leap years and the UTC/local date boundary** are handled because dates are
  compared in local time, never in UTC: `PXL_20261127_233000000` matches a photo shown on the
  28th at 00:30 in Zurich.
- `--tolerance-seconds` applies to second- and millisecond-precision names. Corrections are
  written with whole seconds, because the update endpoint takes seconds.

## Classification and confidence

| Category | Meaning |
|---|---|
| `MATCH` | Filename and Google Photos agree (within tolerance, or same date for date-only names) |
| `DATE_MISMATCH` | Different day, same time of day |
| `TIME_MISMATCH` | Same day, different time |
| `DATE_AND_TIME_MISMATCH` | Both differ |
| `UNRECOGNIZED_FILENAME` | No known convention, or an ambiguous name |
| `INVALID_FILENAME_DATE` | Known convention, but an impossible or future date |
| `MISSING_METADATA` | Google Photos returned no filename or capture time, for example for an inaccessible item |
| `AMBIGUOUS_TIMEZONE` | DST gap or overlap, or a foreign stored offset. Never proposed. |
| `LOW_CONFIDENCE` | Mismatch based on a low-confidence convention or doubtful evidence |
| `PROCESSING_ERROR` | Unexpected error for this item (logged; the scan continues) |

Whether a correction is **eligible** for automatic application is decided separately from the
category:

- `high` and `medium` confidence: eligible.
- `low` confidence: only with `--include-uncertain`. This covers names with an unknown prefix,
  and WhatsApp names where Google's date is *earlier* than the filename date. In that case
  Google's date may be the true capture date, because WhatsApp names files by the date it
  received or saved them.
- WhatsApp: only with `--include-whatsapp`.
- Items you don't own (shared or partner media) are never eligible.

## Recovery and rollback

- **Interrupted scan (Ctrl+C, network loss).** Every listing page is committed together with its
  continuation cursor, and filename batches are committed as they arrive. Continue with
  `scan --resume`. If Google rejects the saved page token, the listing restarts from the saved
  timestamp; duplicates are de-duplicated.
- **Interrupted apply.** The journal shows which writes were *in doubt*: an `intent` without a
  matching `applied`. Re-running `apply` with the same plan resolves them, because each item is
  read again (already written → `already_applied`; still original → written normally).
  `rollback` also includes in-doubt items.
- **Rollback.** `rollback --journal photo_audit/mutation_journal.jsonl` shows what would be
  restored. Add `--hot` to restore. For an item changed several times, it goes back to the value
  before the first change of the latest unbroken chain. If you edited an item manually between
  two runs, rollback goes back to your manual value, not past it. Items whose current value is
  not the value this tool wrote (or the value observed after a failed verification) are skipped
  as conflicts. The update endpoint only accepts whole seconds, so a sub-second original is
  restored to the whole second.
- The journal is append-only JSONL, flushed and fsynced after every record. A torn last line
  from a crash is ignored, including when a later run appended after it; any other
  corruption is an error.

## Known limitations

- **Unofficial API.** gpwc uses Google's private web RPCs, which can change without notice. The
  tool fails closed (errors, never guessed values), and every write is verified. Automated
  access may conflict with Google's terms of service. Use it with your own account only.
- **Not visible:** Trash and the Locked Folder are not listed, so they are never audited or
  modified. Items that return no metadata are reported as `inaccessible_images` and
  `MISSING_METADATA`.
- **Shared and partner items** are audited but never modified.
- **Videos** are counted but not audited.
- Session cookies expire. Run `auth` again when you see exit code 3.
- A dry-run `apply` or `rollback` reads every item once, at the rate limit (2 requests/s by
  default), so a large plan takes a while.
- The write endpoint's units (seconds) are taken from Google Photos Toolkit, the most widely used
  client. gpwc's docstring says milliseconds. Post-write verification would catch a wrong unit
  after a single item. See [docs/provider-evaluation.md](docs/provider-evaluation.md).
- Live write behaviour against Google cannot be tested automatically. The automated tests use a
  mock provider and gpwc's real response parser. Use `--max-changes 1` for your first real write.

## Privacy and security

- **The cookies give full access to your Google account**, not just Photos. They are stored with
  owner-only permissions in your user config directory and never logged or printed. They are
  sent only to photos.google.com.
- Run `auth --logout` to delete them. To revoke the session itself, sign out of that browser
  session in your [Google account settings](https://myaccount.google.com/device-activity).
- Photo metadata (filenames, times) stays local. It goes only to Google Photos itself and to
  files in `--output-dir`, which are owner-only. There is no telemetry and no experiment
  tracking.
- `audit.log` holds no credentials and no HTTP request URLs. HTTP library logging is kept at
  WARNING.
- `.gitignore` excludes cookies, sessions, the cache, reports and journals. A pre-commit hook
  refuses them as well.
- The client-side rate limit (2 requests/s, shared by all threads) and `Retry-After` handling
  are deliberate. Do not raise them aggressively, and do not try to get around Google's limits
  or authentication.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `not authenticated` / exit code 3 | Run `auth --cookies …` again with freshly exported cookies |
| `different Google account` | The cookies belong to another account. Export them from the right one, or use `--account-index` for `/u/N/`. |
| Many `throttled (HTTP 429)` warnings | Lower `--set requests_per_second=1` and `--num-download-workers` |
| `a library page came back empty in the middle of the listing` | A temporary Google problem. Re-run with `--resume`. |
| `the cached scan is incomplete` with `--offline` | Finish it online with `scan --resume` |
| `--resume needs the same …` | Pass the same `--from-date`, `--to-date` and `--max-images` as the interrupted scan |
| Many `UNRECOGNIZED_FILENAME` | Expected for `IMG_1234.jpg`-style names. Add a parser for other conventions. |
| Unexpected `AMBIGUOUS_TIMEZONE` | Photos taken abroad. Re-run `scan --offline --timezone <zone>` for that period. |
| `verification_failed`, run stopped | Nothing further was written. Check the item in the web UI, then `rollback` if needed and report the issue. |

## Development

```bash
just setup     # uv sync
just check     # ruff format --check, ruff check, pyright, pytest (must pass)
just fix       # auto-format and safe lint fixes
just cov       # tests with coverage, fails below 90%
just demo      # offline demo with the mock provider
just live-test # opt-in READ-ONLY tests against your real library (after `auth`)
just run scan --help
```

- The code lives in `src/google_photos_date_auditor/`: `parsers/` (filename conventions),
  `comparator.py` (classification), `planner.py` (eligibility and plan), `executor.py` (guarded
  writes), `journal.py` and `rollback.py` (recovery), `scanner.py` and `storage.py` (pipeline and
  SQLite cache), and `providers/` (`base.py` interface and resilience, `google_photos.py` gpwc
  backend, `mock.py` offline backend).
- The tests in `tests/` run fully offline with the mock provider. `tests/integration/test_cli.py`
  contains the explicit safety tests (no writes without `--hot`, the `--max-changes` limit,
  stale plans, journal before write, and more). Live tests are skipped unless
  `GPDA_LIVE_TESTS=1`, and they are read-only by construction.
- To add a backend, implement `PhotosProvider` (four methods) and inject it through
  `cli.Runtime.provider_factory`.
- To contribute, branch off `main`, follow TDD (write a failing test first), keep commits small,
  make sure `just check` passes, and open a merge request. CI must pass. Nobody pushes to `main`
  directly.
- Dependencies are locked in `uv.lock`. Add new ones with `uv add` (never `pip install`).
  Runtime dependency licences: gpwc (MIT), requests (Apache-2.0), lxml (BSD-3), typer (MIT),
  rich (MIT), tqdm (MPL-2.0/MIT), hydra-core and omegaconf (MIT/BSD-3), platformdirs (MIT),
  tzdata (Apache-2.0). All are compatible with this project's MIT licence.

## Licence

MIT. See [LICENSE](LICENSE).
