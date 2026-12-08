# google-photos-date-auditor

Find photos in Google Photos whose capture date disagrees with the date in their filename, and
fix them.

> **Dry run by default.** Nothing in your library changes unless you pass `--hot`.

Capture dates go wrong more often than you'd think:

- **WhatsApp strips the metadata** from every photo it sends. When those photos are backed up,
  or a chat backup is restored on a new phone, Google Photos often dates them by when the file
  was saved, so years of chat photos pile up on the day you restored the backup.
  `audit` then `fix` puts them back on the day in their filename.
- **Camera clocks drift** or are never set to the right time zone.
- **Apps and exports drop EXIF**, and Google falls back to the upload date.

The filename usually still knows the truth: `IMG-20240612-WA0015.jpg`,
`PXL_20261128_142341214.jpg`, `Screenshot_20261124_211500.png`. This tool compares the
filename's date with Google's across your whole library, shows you what disagrees, and can
restore the correct date in Google Photos, with a journal to undo every change.

## Quick start

```bash
uv tool install git+https://github.com/andrinbuerli/google-photos-date-auditor.git
google-photos-date-auditor
```

```text
gpda> audit                      # compare dates, write reports and a fix plan (read-only)
gpda> review                     # browse mismatches and proposed fixes, like git log
gpda> stats                      # histogram of how far off the dates are
gpda> fix --hot --max-changes 1  # fix one photo (asks you to type 'yes' first)
gpda> rollback --hot             # undo the fixes
gpda> help audit                 # all options of a command
```

The first start signs you in to Google Photos. No Google account handy? `just demo` and
`just demo-shell` run against a built-in mock library.

## What it looks like

`review` pages through every mismatch with the proposed fix, like `git log`:

```text
$ google-photos-date-auditor review
8 of 8 mismatches from the last audit, newest first

photo IMG-20261125-WA0001.jpg (DATE_MISMATCH)
Google:    2026-11-26 18:30:00 +01:00
Filename:  2026-11-25  (whatsapp, medium confidence)
Off by:    Google is 1d 0h 00m 00s later than the filename
Fix:       2026-11-25 18:30:00 +01:00  will be applied by 'fix'
Link:      https://photos.google.com/photo/AF1Qip-whatsapp

photo PXL_20261126_080000000.jpg (TIME_MISMATCH)
Google:    2026-11-26 12:00:00 +01:00
Filename:  2026-11-26 08:00:00 +00:00  (google_pixel, high confidence)
Read as:   UTC (Google Pixel camera convention)
Off by:    Google is 3h 00m 00s later than the filename
Fix:       2026-11-26 09:00:00 +01:00  will be applied by 'fix'
Link:      https://photos.google.com/photo/AF1Qip-time-off
```

`stats` shows how far off the dates are, and which camera or app is to blame:

```text
$ google-photos-date-auditor stats
Off by: Google time minus filename time, 7 of 8 mismatches (last audit)

     3
    ███
    ███
    ███                                           2
    ███                                          ▅▅▅
    ███                                          ███
 1  ███                                          ███      1
▃▃▃ ███                                          ███     ▃▃▃
███ ███                                          ███     ███
███ ███                                          ███     ███
███ ███                                          ███     ███
────────────────────────────────┼────────────────────────────
1-4w    12h-1d  1-3h    1-10m    <1m     10m-1h  3-12h   1-7d
    1-7d    3-12h   10m-1h  <1m      1-10m   1-3h    12h-1d
               ◀ Google earlier  Google later ▶

Min: 3h   Median: 1d   Max: 1w
Whole hours under a day: 1 of 7 (often a time zone or camera clock set wrong)

By filename prefix (see 'review --prefix NAME'):
Prefix      Mismatches  Earlier  Later  Not comparable      Min   Median      Max  Whole h
IMG                  5        3      1               1       1d       1d       1w        0
PXL                  1        0      1               0       3h       3h       3h        1
Screenshot           1        0      1               0  10h 45m  10h 45m  10h 45m        0
export               1        1      0               0       2d       2d       2d        0
```

<sup>Output from `just demo` (mock library), lightly trimmed.</sup>

## Install

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/). The package is not on PyPI.

```bash
uv tool install git+https://github.com/andrinbuerli/google-photos-date-auditor.git
# or from a checkout
uv tool install .
```

## Sign in

Google's official API can't read an existing library, so the tool uses a browser session through
[gpwc](https://github.com/xob0t/google_photos_web_client)
([why](docs/provider-evaluation.md)).

```bash
google-photos-date-auditor auth --expect-account you@gmail.com
```

A Chrome, Chromium, Edge or Brave window opens with a fresh, temporary profile. Sign in, wait for
your library, then close the browser. The tool keeps the session and deletes the profile. Nothing
is typed or clicked for you. Use `--browser-path PATH` if your browser isn't found.

The session is bound to that account; later runs refuse a different one. `auth --logout` deletes
it. Google may end a session seen from a new IP address: on exit code 3, run `auth` again.

<details>
<summary><b>Headless machine (server, NAS, SSH)</b></summary>

Without a desktop, and in any SSH session, `auth` runs Chrome on the server on a virtual screen,
and you use it from your own browser through an SSH tunnel. Install once:

```bash
# Debian/Ubuntu
wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
sudo apt install ./google-chrome-stable_current_amd64.deb xvfb x11vnc

# Fedora
sudo dnf install chromium xorg-x11-server-Xvfb x11vnc
```

Then run `google-photos-date-auditor auth` over SSH and follow the three printed steps:

1. On your computer, run the printed `ssh -N -L 3333:localhost:3333 you@server` and leave it open.
2. Open the printed `http://localhost:3333/?token=...` link.
3. Sign in to Google Photos, wait for your library, and click **Done**.

The page listens on 127.0.0.1 only and requires this sign-in's token. Everything (screen, viewer,
profile) is removed afterwards. `--port N` picks another port; `auth --remote` forces this mode on
a desktop machine.

For long scans, use `tmux`, `screen` or `nohup google-photos-date-auditor scan > scan.log 2>&1 &`.
Without a terminal, progress is one line every 30 seconds. SIGTERM and SIGHUP stop cleanly, like
Ctrl+C, and `scan --resume` continues.

</details>

You can also import a Netscape `cookies.txt` with `auth --cookies PATH`.

## Usage

Run without a command for the interactive shell shown above, or call commands directly for
scripts (in the shell, `audit` is `scan` and `fix` is `apply`):

| Command | What it does |
|---|---|
| `count` | Count images (read-only) |
| `scan` | Compare dates and write reports and a fix plan; with `--hot`, also fix |
| `review` | Page through the last audit's mismatches and fixes (offline) |
| `stats` | Terminal histogram of the differences, split by filename prefix (offline) |
| `apply --hot` | Apply `photo_audit/change_plan.json` |
| `rollback [--hot]` | Preview, or undo, this tool's writes |

```bash
google-photos-date-auditor scan --num-workers 16       # audit
google-photos-date-auditor review --sort difference    # largest discrepancies first
google-photos-date-auditor review --sample 20          # spot-check 20 random fixes
google-photos-date-auditor apply --hot --max-changes 1 # fix one, then check it in the web UI
```

Main `scan` options (`--help` on any command lists all):

| Option | Default | |
|---|---|---|
| `--hot` | off | Write corrections |
| `--max-changes N` | none | Write at most N corrections |
| `--timezone ZONE` | `Europe/Zurich` | Zone for local-time filenames |
| `--tolerance-seconds S` | 2 | Largest difference that still matches |
| `--from-date`, `--to-date` | | Limit to these local dates (`YYYY-MM-DD`) |
| `--include-uncertain` | off | Also apply low-confidence corrections |
| `--resume`, `--offline` | off | Continue a scan / reprocess the cache without network |

`review` and `stats` filter with `--show fixes|eligible|blocked`, `--category NAME` and
`--prefix NAME` (e.g. `PXL`, `IMG`, `Screenshot`).

Defaults live in [`config.yaml`](src/google_photos_date_auditor/configs/config.yaml); override
any of them with `--set key=value`, e.g. `--set requests_per_second=1`.

Exit codes: `0` OK, `1` failed or stopped corrections, `2` usage error, `3` authentication
error, `130` interrupted (progress is saved).

## Supported filenames

| Example | Read as | Confidence |
|---|---|---|
| `PXL_20261128_142341214.jpg` | UTC, to the millisecond | high |
| `IMG_20261128_142341.jpg`, `Screenshot_20261128_142341.png` | local time | high |
| `DSC_20261128_142341.jpg`, `20261128_142341.jpg`, `2026-11-28 14.23.41.jpg` | local time | medium |
| `IMG-20261129-WA0015.jpg` (WhatsApp) | date only | medium (see below) |
| `anything_20261128_142341.jpg` | local time | low, needs `--include-uncertain` |

Suffixes like `(1)`, `_1`, `~2`, `-edited`, `.PORTRAIT` and `.MP` are handled. Ambiguous names
(`IMG_1234.jpg`) are never guessed, and impossible or future dates are reported, not used. To add
a convention, register a parser in `parsers/registry.py`.

## How dates are compared

- **UTC names** (Pixel) are compared as exact instants.
- **Local-time names** match if they agree with the photo's stored offset or with `--timezone`.
  A fix is only proposed when those offsets agree; otherwise the photo is `AMBIGUOUS_TIMEZONE`.
  Times that are skipped or repeated by a DST change are flagged, never guessed.
- **WhatsApp names** carry the date the photo was received, not taken, so only the date is
  compared and the existing time of day is kept. A photo can't be received before it was taken:
  - Google's date is **later** than the name (a restored backup): Google is certainly wrong,
    and the fix is applied by default.
  - Google's date is **earlier**: it may be the real capture date, so the fix is low confidence
    and only applied with `--include-uncertain`.

Every image gets a category: `MATCH`, `DATE_MISMATCH`, `TIME_MISMATCH`,
`DATE_AND_TIME_MISMATCH`, `UNRECOGNIZED_FILENAME`, `INVALID_FILENAME_DATE`, `MISSING_METADATA`,
`AMBIGUOUS_TIMEZONE`, `LOW_CONFIDENCE` or `PROCESSING_ERROR`. Finding a mismatch and deciding
it is safe to fix are separate steps; shared items are never modified.

## Output

```text
photo_audit/
├── all_results.csv         one row per image
├── mismatches.csv          images whose filename date disagrees
├── unchecked.csv           images that could not be compared
├── proposed_changes.csv    every proposed fix and whether it is eligible
├── change_plan.json        input for `apply`; set "eligible" to false to skip an entry
├── mutation_journal.jsonl  every write, for rollback (only with --hot)
├── metadata.sqlite         cache for --resume and --offline
├── summary.json
└── audit.log
```

## Safety

For each eligible photo, `--hot`:

1. re-reads the photo and skips it if its date or filename changed since the scan;
2. writes the original date to the journal and syncs it to disk;
3. changes only the capture date (image, EXIF, filename, albums, description and sharing are
   untouched; nothing is ever deleted);
4. re-reads the photo to verify the change.

Any unexpected error or failed verification stops all further writes. `--max-changes` is a hard
cap, even with parallel writers.

**Recovery:** re-run `scan --resume` or `apply` after an interruption; finished writes are not
repeated. `rollback --hot` restores original dates (to whole seconds) from the journal, but only
for photos that still carry the date this tool wrote, so later manual edits are kept.

## Privacy

- The stored cookies give **full access to your Google account**. They are readable only by you,
  never logged, and sent only to photos.google.com.
- Reports are readable only by you. Photo metadata never leaves your machine except to Google
  Photos itself. No telemetry.
- Requests are limited to 2 per second and honour `Retry-After`.

## Limitations

- gpwc uses Google's unofficial web API. It can break without notice, and automated use may
  conflict with Google's terms of service. Use it only on your own account. Because every write
  is verified, a broken API stops the run rather than writing wrong values.
- The date-change request's units are taken from Google Photos Toolkit and not yet confirmed on a
  live account. **Start with `--max-changes 1`** and check the result in the web UI.
- Trash, the Locked Folder and videos are not audited.

## Troubleshooting

| Problem | Fix |
|---|---|
| Exit code 3 | Run `auth` again |
| Many HTTP 429 warnings | `--set requests_per_second=1` |
| Empty page mid-listing | `scan --resume` |
| `--offline` says the cache is incomplete | Run `scan --resume` online first |
| Unexpected `AMBIGUOUS_TIMEZONE` | Photos taken abroad: `scan --offline --timezone <zone>` |
| Stopped with `verification_failed` | Check the photo in the web UI, then `rollback` if needed |
| Windows: `Failed to assign child process to the job` | Run the tool's Python directly: ``& "$(uv tool dir)\google-photos-date-auditor\Scripts\python.exe" -m google_photos_date_auditor`` |

## Development

```bash
just setup       # install dependencies
just check       # lint, type check, tests
just cov         # tests with coverage (min. 90%)
just live-test   # opt-in, read-only tests against your real library
```

Tests run offline against a mock provider. To add a backend, implement `PhotosProvider` in
`providers/`. Contributions go through pull requests; CI must pass.

## License

[MIT](LICENSE). The bundled noVNC viewer (`remote_viewer/novnc/`) is MPL-2.0, with pako (MIT).
