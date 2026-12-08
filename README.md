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

You need a computer with a desktop and Chrome, Chromium, Edge or Brave installed:

```bash
google-photos-date-auditor auth --expect-account you@gmail.com
```

A browser window opens with a fresh, private profile. Sign in to Google Photos yourself, wait
for your library, then close the browser (on macOS: Cmd+Q). The tool reads the session from that
profile and deletes the profile afterwards. Nothing is typed or clicked for you, and the window is
an ordinary browser, not an automated one. Use `--browser-path PATH` if your browser isn't found (also before any command, for the
interactive shell's sign-in).
On Windows the tool looks in the usual Program Files and AppData folders. There, it reads the
session through a random port on 127.0.0.1 that is open for a few seconds, because Windows can't
pass the private pipe used on Linux and macOS.
You only do this once: later commands use the stored session.

The session is bound to that account. Later runs refuse to continue if the session belongs to a
different account. `auth --logout` deletes the stored cookies.

### On a headless machine (server, NAS, SSH-only)

Without a desktop, and in every SSH session (even with X11 forwarding), `auth` runs the sign-in
browser on the server itself, on an invisible virtual screen, and you use it from your own
computer's browser through an SSH tunnel. The server needs Chrome or Chromium plus two small
programs, installed once:

```bash
# Debian/Ubuntu: Google Chrome (Ubuntu's own chromium-browser is a snap, which also works)
wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
sudo apt install ./google-chrome-stable_current_amd64.deb xvfb x11vnc

# Fedora
sudo dnf install chromium xorg-x11-server-Xvfb x11vnc
```

Then run `google-photos-date-auditor` (or `auth`) over SSH. It prints three steps with the exact
commands for your connection:

1. On your own computer, run the printed `ssh -N -L 3333:localhost:3333 you@server` in a second
   terminal (PowerShell works) and leave it running.
2. Open the printed `http://localhost:3333/?token=...` link in your browser.
3. Sign in to Google Photos there, wait for your library, and click **Done**.

The browser on the server is an ordinary Chrome; nothing is typed or clicked for you. To paste a
password from your password manager, use the "Type into the browser" field above the page.
The page is reachable only through the tunnel (it listens on 127.0.0.1), and only with the
link printed for this sign-in. The virtual screen accepts only this tool's own programs, and everything (screen,
viewer, browser profile) is removed when you're done. `--port N` or `--set remote_port=N`
picks another port, and `auth --remote` uses this mode on a machine with a desktop too.

You can also import a session file made elsewhere with `auth --cookies PATH` (a Netscape
`cookies.txt`).

Google may sign out a session it sees from a new IP address. If `auth` or a later run fails with
exit code 3, run `auth` again.

Long scans keep running after you log out if you start them in `tmux` or `screen`, or like this:

```bash
nohup google-photos-date-auditor scan > scan.log 2>&1 &
tail -f scan.log
```

When output is not a terminal, progress is written as one plain line every 30 seconds instead of
animated bars. `kill`, systemd stops and dropped SSH sessions (SIGTERM, SIGHUP) stop the tool
cleanly, like Ctrl+C: writes in progress finish and are journaled, and `scan --resume` continues.

## Usage

Run the tool without a command to use it interactively:

```text
$ google-photos-date-auditor
google-photos-date-auditor 0.1.0: interactive mode
You are not signed in yet; signing in to Google Photos first.
...
Signed in as you@gmail.com.
gpda> count                      # count images (read-only)
gpda> audit                      # compare dates, write reports and a fix plan (read-only)
gpda> review                     # scroll the mismatches and proposed fixes, like git log
gpda> review --sample 20         # 20 random ones, to spot-check before fixing
gpda> stats                      # histogram of how far off the dates are
gpda> fix --hot --max-changes 1  # fix one photo; asks you to type 'yes' first
gpda> rollback --hot             # undo the fixes
gpda> help audit                 # all options of a command
gpda> quit
```

On first start it opens the browser sign-in described above; on a machine without a desktop it
stops there. `audit` is `scan` and `fix` is `apply`; every option below works in the shell too.
`just demo-shell` tries it offline against the mock library.

The same commands run directly, for scripts and `nohup`:

```bash
google-photos-date-auditor count                        # count images (read-only)
google-photos-date-auditor scan --num-workers 16        # audit (dry run)
google-photos-date-auditor scan --hot --max-changes 1   # fix one photo, then check it in the web UI
google-photos-date-auditor review --show eligible       # browse the fixes 'apply' would make
google-photos-date-auditor apply --hot                  # apply photo_audit/change_plan.json
google-photos-date-auditor rollback                     # preview undoing photo_audit's writes
google-photos-date-auditor rollback --hot               # undo them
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

`review` reads the last audit's reports and never contacts Google. Each photo is one entry
(capture time in Google Photos, time in the filename, the difference, the proposed fix and
whether `fix` would apply it, and a link to the photo), newest first, in your pager (`$PAGER`,
or `less`: space to scroll, `q` to quit). `--show fixes|eligible|blocked` and `--category NAME`
filter, `--sort difference` puts the largest discrepancies first, and `--sample N [--seed S]`
picks N at random.

`stats` plots a histogram of the same data in the terminal: how many photos Google dates
earlier or later than their filename, in buckets from under a minute to over a year, with the
median and the number of whole-hour differences (usually a time zone or a camera clock set
wrong), alongside the smallest and largest difference. Below the chart a table splits the mismatches by filename prefix (`IMG`, `PXL`,
`Screenshot`, ...; `IMG_` and `IMG-` count as one), since each camera or app tends to be off in its own way; `--by-prefix`
draws a chart per prefix too. Both `review` and `stats` take `--prefix NAME` (repeatable, case
ignored) to look at one prefix, along with the same `--show` and `--category` filters.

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
| Exit code 3 | Run `auth` again |
| Windows: `(uv internal error) Failed to assign child process to the job` | uv's launcher is blocked by the terminal it runs in; start the tool's Python directly: ``& "$(uv tool dir)\google-photos-date-auditor\Scripts\python.exe" -m google_photos_date_auditor`` |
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

Licence: MIT. The bundled noVNC viewer (`remote_viewer/novnc/`) is MPL-2.0, with pako (MIT).
All dependencies (gpwc, requests, lxml, typer, tqdm, hydra-core, platformdirs,
tzdata) use compatible licences.
