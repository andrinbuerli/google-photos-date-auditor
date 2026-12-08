# google-photos-date-auditor

Finds photos in Google Photos whose capture date disagrees with the date in their filename, and
can fix them.

**Nothing is changed unless you pass `--hot`.** Every command runs as a dry run by default.

## Why

Capture dates go wrong when EXIF data is lost, when a phone's clock was wrong, or when an app
strips metadata. Many cameras also write the time into the filename, and that survives. This tool
compares the two across your library.

## Install

You need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/). The package is not on PyPI.

```bash
uv tool install .
# or, once the repository is hosted:
uv tool install git+https://github.com/USERNAME/google-photos-date-auditor.git
```

## Authenticate

Google's official API can't read an existing library, so the tool uses the cookies of a browser
session through [gpwc](https://github.com/xob0t/google_photos_web_client). The reasons for this
choice are in [docs/provider-evaluation.md](docs/provider-evaluation.md).

On a computer with a desktop and Chrome, Chromium, Edge or Brave installed:

```bash
google-photos-date-auditor auth --browser --expect-account you@gmail.com
```

A browser window opens with a fresh, private profile. Sign in to Google Photos yourself, wait
for your library, then close the browser (on macOS: Cmd+Q). The tool reads the session from that
profile and deletes the profile afterwards. Nothing is typed or clicked for you, and the window is
an ordinary browser, not an automated one. Use `--browser-path PATH` if your browser isn't found.

Without `--browser`, run `auth` and paste the cookies when asked. Nothing has to be copied to the machine as a file,
so this also works over SSH on a server or NAS:

```bash
google-photos-date-auditor auth --expect-account you@gmail.com
```

To get the cookies, on any computer with a browser:

1. In a private window, sign in to [photos.google.com](https://photos.google.com/).
2. Press F12, open the **Network** tab and reload the page.
3. Click the first request (`photos.google.com`) and copy the value of the `cookie` request
   header. (`document.cookie` in the console is not enough: it hides the sign-in cookies.)
4. Paste it into the `auth` prompt and press Enter on an empty line. The input is hidden.
5. Close the private window without signing out. Signing out ends the session.

You can also paste a `cookies.txt` or a JSON export from a cookie extension. If a `cookies.txt`
is already in the current folder, `auth` uses it instead of asking; `--cookies PATH` reads one
from elsewhere. You only do this once: later commands use the stored copy.

The session is bound to that account. Later runs refuse to continue if the session belongs to a
different account. `auth --logout` deletes the stored cookies.

### On a headless machine (server, NAS, SSH-only)

`auth` works over SSH by pasting, as shown above; nothing else needs a browser or a display. If
the machine has a browser installed and you connect with `ssh -X`, `auth --browser` shows the
sign-in window on your own screen instead.

Google may sign out a session it sees from a new IP address. If `auth` or a later run fails with
exit code 3, copy fresh cookies and run `auth` again.

Long scans keep running after you log out if you start them in `tmux` or `screen`, or like this:

```bash
nohup google-photos-date-auditor scan > scan.log 2>&1 &
tail -f scan.log
```

When output is not a terminal, progress is written as one plain line every 30 seconds instead of
animated bars. `kill`, systemd stops and dropped SSH sessions (SIGTERM, SIGHUP) stop the tool
cleanly, like Ctrl+C: writes in progress finish and are journaled, and `scan --resume` continues.

## Usage

```bash
google-photos-date-auditor count                        # count images (read-only)
google-photos-date-auditor scan --num-workers 16        # audit (dry run)
google-photos-date-auditor scan --hot --max-changes 1   # fix one photo, then check it in the web UI
google-photos-date-auditor apply --plan photo_audit/change_plan.json --hot
google-photos-date-auditor rollback --journal photo_audit/mutation_journal.jsonl        # preview undo
google-photos-date-auditor rollback --journal photo_audit/mutation_journal.jsonl --hot  # undo
```

To try it without a Google account, run `just demo`. It uses a built-in mock library.

Main `scan` options (run `--help` on any command for the full list):

| Option | Default | |
|---|---|---|
| `--hot` | off | Write corrections |
| `--max-changes N` | none | Write at most N corrections, even with parallel writers |
| `--timezone ZONE` | `Europe/Zurich` | Zone used for local-time filenames |
| `--tolerance-seconds S` | 2 | Largest difference that still counts as a match |
| `--from-date` / `--to-date` | none | Limit the scan to these local dates (`YYYY-MM-DD`) |
| `--num-workers` / `--num-download-workers` / `--num-write-workers` | 8 / 4 / 1 | Parallelism for comparing, metadata lookups and writes |
| `--include-uncertain` | off | Also apply low-confidence corrections |
| `--include-whatsapp` | off | Also apply WhatsApp corrections |
| `--resume` / `--offline` | off | Continue an interrupted scan / reprocess the cache without network |
| `--max-images N`, `--output-dir DIR`, `--verbose` | | |

Defaults come from [`configs/config.yaml`](src/google_photos_date_auditor/configs/config.yaml).
You can override any setting with `--set key=value`, for example
`--set requests_per_second=1`.

Exit codes:

| Code | Meaning |
|---|---|
| 0 | OK |
| 1 | Failed or stopped corrections |
| 2 | Usage error |
| 3 | Authentication error |
| 130 | Interrupted (progress is saved) |

## Supported filenames

| Example | Read as | Confidence |
|---|---|---|
| `PXL_20261128_142341214.jpg` | 2026-11-28 14:23:41.214, **UTC** | high |
| `IMG_20261128_142341.jpg`, `Screenshot_20261128_142341.png` | local time | high |
| `DSC_20261128_142341.jpg`, `20261128_142341.jpg`, `2026-11-28 14.23.41.jpg` | local time | medium |
| `IMG-20261129-WA0015.jpg` (WhatsApp) | date only | medium (needs `--include-whatsapp`) |
| `anything_20261128_142341.jpg` | local time | low (needs `--include-uncertain`) |

The parser also handles:

- missing or any extension;
- duplicate suffixes like `(1)` and `_1`;
- edit suffixes like `~2` and `-edited`;
- Pixel mode tags like `.PORTRAIT` and `.MP`.

Ambiguous names such as `IMG_1234.jpg` are never guessed. Impossible dates (February 30, hour 24,
dates in the future) are reported, not used. To add a convention, register a `RegexParser` or a
`FilenameParser` subclass in `parsers/registry.py`.

## How dates are compared

- **Pixel names** are UTC and are compared as exact instants.
- **Local-time names** match if they agree with the photo's stored offset or with `--timezone`.
  A correction is only proposed when the photo's offset is that zone's offset. Otherwise the
  result is `AMBIGUOUS_TIMEZONE`.
- **Daylight saving time:** times that don't exist or exist twice because of a DST change are
  flagged, never guessed.
- **WhatsApp names** compare the calendar date only. A correction keeps the existing time of day.
  WhatsApp dates may be the date the image was received rather than taken. If Google's date is
  earlier, the result is marked low confidence.

Each image gets one of these categories:

| Category | Meaning |
|---|---|
| `MATCH` | Filename and Google Photos agree |
| `DATE_MISMATCH` | Different day, same time |
| `TIME_MISMATCH` | Same day, different time |
| `DATE_AND_TIME_MISMATCH` | Both differ |
| `UNRECOGNIZED_FILENAME` | No known convention, or an ambiguous name |
| `INVALID_FILENAME_DATE` | Impossible or future date in the name |
| `MISSING_METADATA` | Google returned no filename or capture time |
| `AMBIGUOUS_TIMEZONE` | DST problem or unknown zone; nothing proposed |
| `LOW_CONFIDENCE` | Mismatch based on weak evidence |
| `PROCESSING_ERROR` | Unexpected error for this image |

Detecting a mismatch and deciding whether it is safe to fix are separate steps. Shared items are
never modified.

## Output

```text
photo_audit/
├── metadata.sqlite         cache for --resume and --offline
├── all_results.csv         one row per image
├── mismatches.csv          images whose filename date disagrees
├── unchecked.csv           images that could not be compared
├── proposed_changes.csv    every proposed fix and whether it is eligible
├── change_plan.json        reviewable input for `apply`; edit "eligible" to skip entries
├── mutation_journal.jsonl  record of every write (only with --hot)
├── summary.json
└── audit.log
```

## Safety: what `--hot` does

For each eligible photo the tool:

1. Re-reads the photo. If its date or filename changed since the scan, it skips the photo.
2. Checks that the new date is valid.
3. Writes the original date to the journal and syncs it to disk.
4. Changes the capture date. Nothing else is modified: image, EXIF, filename, albums,
   description, sharing and archive state stay as they are. Nothing is ever deleted.
5. Reads the photo again and checks the change.

An unexpected error or a failed check stops all further writes.

## Recovery and rollback

- **Interrupted scan:** run `scan --resume`.
- **Interrupted apply:** run `apply` again. Each photo is re-checked first, so finished writes
  are not repeated.
- **Rollback:** restores the original dates from the journal. A photo is only restored if it
  still has the date this tool wrote, so later manual edits are kept. Dates are restored to whole
  seconds.

## Limitations

- gpwc uses Google's unofficial web API. It may break without notice, and automated use may
  conflict with Google's terms of service. Use the tool only with your own account. Every write
  is verified, so a broken API stops the run instead of writing wrong values.
- Trash, the Locked Folder and videos are not audited.
- The units of the date-change request (seconds) are taken from Google Photos Toolkit. They have
  not been verified against a live account. Start with `--max-changes 1`.
- Cookies expire. When you get exit code 3, run `auth` again.

## Privacy and security

- The cookies give **full access to your Google account**. They are stored readable only by you
  and are never logged or sent anywhere but photos.google.com.
- All output files are readable only by you. Photo metadata never leaves your machine except to
  Google Photos itself. There is no telemetry.
- Requests are limited to 2 per second, and the tool respects Google's `Retry-After` header.

## Troubleshooting

| Problem | Fix |
|---|---|
| Exit code 3 | Copy fresh cookies and run `auth` again |
| Many HTTP 429 warnings | Add `--set requests_per_second=1` |
| Empty page in the middle of the listing | Run `scan --resume` |
| `--offline` says the cache is incomplete | Run `scan --resume` online first |
| Unexpected `AMBIGUOUS_TIMEZONE` | Photos taken abroad: run `scan --offline --timezone <zone>` |
| Run stopped with `verification_failed` | Check the photo in the web UI, then `rollback` if needed |

## Development

```bash
just setup       # install
just check       # lint, type check, tests (must pass)
just cov         # tests with coverage (minimum 90%)
just live-test   # opt-in, read-only tests against your real library
```

All tests run offline with a mock provider. To add a backend, implement `PhotosProvider` in
`providers/` and pass it in through `cli.Runtime`. Work on a branch: CI must pass and nobody
pushes to `main`.

Licence: MIT. All dependencies (gpwc, requests, lxml, typer, tqdm, hydra-core, platformdirs,
tzdata) use compatible licences.
