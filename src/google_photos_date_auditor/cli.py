"""Command-line interface: ``google-photos-date-auditor auth|count|scan|apply|rollback|shell``.

Without a command, in a terminal, it starts the interactive shell (:mod:`.shell`). Every command
is DRY RUN unless ``--hot`` is passed, and says so prominently on stderr.
"""

from __future__ import annotations

import getpass
import logging
import os
import shutil
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import typer
from tqdm import tqdm

from google_photos_date_auditor import __version__
from google_photos_date_auditor.comparator import ComparisonSettings
from google_photos_date_auditor.config import AppConfig, ConfigError, load_config
from google_photos_date_auditor.executor import (
    ExecutionOptions,
    ExecutionReport,
    Mutation,
    Outcome,
    execute_mutations,
)
from google_photos_date_auditor.geozone import machine_zone
from google_photos_date_auditor.journal import (
    JournalError,
    MutationJournal,
    in_doubt,
    read_journal,
    secure_file,
)
from google_photos_date_auditor.models import Category, category_slug, parse_category
from google_photos_date_auditor.parsers import default_registry
from google_photos_date_auditor.planner import (
    ChangePlan,
    EligibilityPolicy,
    PlanError,
    build_plan,
)
from google_photos_date_auditor.progress import Progress
from google_photos_date_auditor.providers.base import (
    AuthenticationError,
    PhotosProvider,
    ProviderError,
    RateLimiter,
    ReadOnlyProvider,
    ResilientProvider,
    RetryPolicy,
)
from google_photos_date_auditor.providers.browser_login import (
    BrowserLoginError,
    find_browser,
    profile_dir_for,
    require_display,
    sign_in_with_browser,
)
from google_photos_date_auditor.providers.google_photos import AuthStore, GooglePhotosProvider
from google_photos_date_auditor.providers.mock import MockPhotosProvider
from google_photos_date_auditor.providers.remote_login import (
    find_remote_tools,
    sign_in_remotely,
    ssh_tunnel_command,
)
from google_photos_date_auditor.reporting import (
    ALL_RESULTS,
    AUDIT_LOG,
    CHANGE_PLAN,
    JOURNAL,
    METADATA_DB,
    MISMATCHES,
    UNCHECKED,
    Summary,
    write_plan_files,
    write_results_csv,
)
from google_photos_date_auditor.review import (
    ReviewError,
    format_review,
    format_stats,
    load_review,
    page_text,
    select,
)
from google_photos_date_auditor.rollback import default_rollback_journal, rollback_mutations
from google_photos_date_auditor.scanner import ScanError, Scanner, ScanOptions
from google_photos_date_auditor.shell import enable_line_editing, help_text, run_shell
from google_photos_date_auditor.storage import MetadataStore, ScanScope, StorageError

logger = logging.getLogger("google_photos_date_auditor")

#: Set by the SIGTERM/SIGHUP handler; tells the interactive shell to end after the current command.
_signal_received: int | None = None

EXIT_FAILURES = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_INTERRUPTED = 130

LIMITATIONS = [
    "Uses an unofficial, undocumented Google Photos web API (via gpwc); it may break or change.",
    "Trash and the Locked Folder are never listed or modified.",
    "Shared/partner items not owned by the account are audited but never modified.",
]


def default_provider_factory(config: AppConfig) -> PhotosProvider:
    """Build the configured backend (without retry/read-only wrappers).

    Raises:
        AuthenticationError: If the Google session is missing, invalid, or for another account.
        ConfigError: If the mock provider has no library file.
    """
    if config.provider == "mock":
        if config.mock_library is None:
            raise ConfigError("provider 'mock' needs mock_library")
        return MockPhotosProvider.from_json_file(config.mock_library, persist=True)
    stored = AuthStore(config.auth_dir).load()
    return GooglePhotosProvider(
        stored.cookies_path,
        expected_account=stored.account,
        account_index=stored.account_index,
        timeout=config.request_timeout_seconds,
        page_size=config.page_size,
    )


BROWSER_INSTRUCTIONS = """\
A browser window is opening. Sign in to Google Photos there and wait until your library shows.
Then close the browser (on macOS quit it with Cmd+Q). Nothing is typed or clicked for you."""


def _browser_login(browser_path: Path | None, auth_dir: Path) -> str:
    """Default :attr:`Runtime.browser_login`: sign in with a local Chromium-based browser.

    Raises:
        BrowserLoginError: On a machine without a desktop, or when no browser is found.
    """
    require_display()
    browser = find_browser(browser_path)
    return sign_in_with_browser(
        browser,
        profile_dir_for(browser, auth_dir),
        on_open=lambda: typer.echo(BROWSER_INSTRUCTIONS, err=True),
        on_wait=lambda: typer.echo(
            "Waiting for the sign-in browser to close (close all of its windows)...", err=True
        ),
    )


REMOTE_INTRO = """\
This machine has no desktop, so the sign-in browser runs here and you use it from your own
computer, through an SSH tunnel and a page in your browser. Nothing is typed or clicked for you.
"""

REMOTE_STEPS = """
  Step 1 of 3  On your own computer, open a second terminal (PowerShell is fine) and run:

      {ssh}

               It logs in like your usual ssh, then shows nothing: leave it running.
               If you normally connect another way (a host alias, a jump host with -J), use
               that instead of {target} and keep "-N -L {port}:localhost:{port}".{local_note}

  Step 2 of 3  On your computer, open this link in your browser (valid for this sign-in only):

      {url}

  Step 3 of 3  Sign in to Google Photos on that page and wait until your library shows.
               Then click "Done" at the top of the page.

Waiting for you (Ctrl+C cancels)..."""

LOCAL_NOTE = """
               (If you are sitting at this machine, skip this step.)"""


def _has_display() -> bool:
    """Default :attr:`Runtime.has_display`: whether a local sign-in window can be shown.

    Never inside an SSH session: a window there opens on this machine's screen or, with X11
    forwarding, slowly and only if the person's computer runs an X server, so remote sign-in
    is used instead.
    """
    if os.environ.get("SSH_CONNECTION"):
        return False
    try:
        require_display()
    except BrowserLoginError:
        return False
    return True


def remote_workdir_for(browser: Path, auth_dir: Path) -> Path:
    """Private directory for remote sign-in's X cookie, readable by ``browser``.

    ``auth_dir/remote`` normally; next to the browser profile for a snap-packaged browser,
    which cannot read hidden directories in the home folder.
    """
    profile = profile_dir_for(browser, auth_dir)
    return auth_dir / "remote" if profile.parent == auth_dir else profile.parent / "gpda-remote"


def _remote_login(browser_path: Path | None, auth_dir: Path, port: int) -> str:
    """Default :attr:`Runtime.remote_login`: guide the person through remote sign-in.

    Raises:
        BrowserLoginError: If no browser, Xvfb or x11vnc is installed, the port is busy, or no
            signed-in session could be read.
    """
    browser = find_browser(browser_path)
    tools = find_remote_tools()
    typer.echo(REMOTE_INTRO, err=True)
    ssh = ssh_tunnel_command(port, user=getpass.getuser())
    target = ssh.rsplit(" ", 1)[1]

    def ready(url: str) -> None:
        # The link holds a one-time token: shown on the terminal only, never logged.
        note = "" if os.environ.get("SSH_CONNECTION") else LOCAL_NOTE
        steps = REMOTE_STEPS.format(ssh=ssh, target=target, port=port, url=url, local_note=note)
        typer.echo(steps, err=True)

    return sign_in_remotely(
        browser,
        profile_dir_for(browser, auth_dir),
        remote_workdir_for(browser, auth_dir),
        port=port,
        on_ready=ready,
        on_connect=lambda: typer.echo(
            "Your browser is connected. Sign in there, then click Done.", err=True
        ),
        tools=tools,
    )


@dataclass
class Runtime:
    """Injected dependencies (tests replace these through ``CliRunner.invoke(obj=...)``).

    Attributes:
        provider_factory: Builds the backend from the configuration.
        auth_verifier: Validates a cookies file; returns the signed-in account.
        browser_login: Opens a browser for sign-in (browser path or None to search, auth
            directory) and returns the session as cookies.txt content.
        remote_login: Like ``browser_login``, but runs the browser on a virtual display shown
            in the person's own browser through an SSH tunnel (third argument: port).
        has_display: Whether a local sign-in window can be shown (else remote sign-in is used).
        now: Current time.
        progress: Whether to show progress bars.
        interactive: Whether a person is at a terminal (decides what no arguments do).
        read_line: Prompts for and returns one line of input (the shell's reader).
        ask_timezone: Asks the person for the default zone (question, suggested zone or
            ``None``) and returns a valid IANA name; only called when ``interactive()``.
            ``None`` asks through ``read_line``.
        machine_zone: This machine's IANA zone, suggested as the default, or ``None``.
        stop_requested: Whether SIGTERM/SIGHUP arrived (ends the shell).
    """

    provider_factory: Callable[[AppConfig], PhotosProvider] = default_provider_factory
    auth_verifier: Callable[[Path, int, str | None, AppConfig], str] = field(
        default=lambda cookies, index, expected, config: (
            GooglePhotosProvider(
                cookies,
                expected_account=expected,
                account_index=index,
                timeout=config.request_timeout_seconds,
            ).account
        )
    )
    browser_login: Callable[[Path | None, Path], str] = field(
        default=lambda browser_path, auth_dir: _browser_login(browser_path, auth_dir)
    )
    remote_login: Callable[[Path | None, Path, int], str] = field(
        default=lambda browser_path, auth_dir, port: _remote_login(browser_path, auth_dir, port)
    )
    has_display: Callable[[], bool] = field(default=lambda: _has_display())
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    progress: bool = True
    interactive: Callable[[], bool] = field(
        default=lambda: sys.stdin.isatty() and sys.stdout.isatty()
    )
    read_line: Callable[[str], str] = input
    ask_timezone: Callable[[str, str | None], str] | None = None
    machine_zone: Callable[[], str | None] = machine_zone
    stop_requested: Callable[[], bool] = field(default=lambda: _signal_received is not None)


PROG = "google-photos-date-auditor"

app = typer.Typer(
    name=PROG,
    help=(
        "Audit Google Photos capture dates against timestamps in filenames and, only with "
        "--hot, correct them. Every command is a DRY RUN unless --hot is given. Run without a "
        "command for the interactive shell."
    ),
    invoke_without_command=True,
    add_completion=False,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
)


def _version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def _main(
    ctx: typer.Context,
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version, is_eager=True, help="Show the version and exit."
        ),
    ] = False,
    browser_path: Annotated[
        Path | None,
        typer.Option(
            "--browser-path",
            help="Browser for signing in, in the interactive shell (no command given).",
        ),
    ] = None,
) -> None:
    if not isinstance(ctx.obj, Runtime):
        ctx.obj = Runtime()
    if ctx.invoked_subcommand is not None:
        if browser_path is not None:
            raise _fail(
                "--browser-path before a command only applies to the interactive shell; use "
                "'auth --browser-path PATH' instead",
                EXIT_USAGE,
            )
        return
    if not ctx.obj.interactive():
        typer.echo(ctx.get_help())
        typer.echo("\nNo command given (the interactive shell needs a terminal).", err=True)
        raise typer.Exit(EXIT_USAGE)
    shell(ctx, browser_path=browser_path)


# --- shared options -------------------------------------------------------------------------------

HotOpt = Annotated[
    bool,
    typer.Option(
        "--hot",
        help="Actually modify Google Photos. Without it, nothing is ever written (DRY RUN).",
    ),
]
SetOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--set",
        metavar="KEY=VALUE",
        help="Hydra override of any configs/config.yaml setting, e.g. --set requests_per_second=1."
        " Repeatable.",
    ),
]
VerboseOpt = Annotated[
    bool, typer.Option("--verbose", "-v", help="Show INFO-level log messages on the console.")
]
OutputOpt = Annotated[
    Path | None,
    typer.Option(
        "--output-dir",
        help="Directory for the cache, reports, journal and audit.log (default: photo_audit).",
    ),
]
TimezoneOpt = Annotated[
    str | None,
    typer.Option(
        "--timezone",
        help="IANA zone for local-time filenames (default: Europe/Zurich).",
    ),
]
CategoriesArg = Annotated[
    list[str] | None,
    typer.Argument(
        metavar="CATEGORY",
        help="Only these categories: date-mismatch, time-mismatch, date-and-time-mismatch, "
        "low-confidence or ambiguous-timezone (any case; DATE_MISMATCH works too). "
        "Default: all.",
        show_default=False,
    ),
]
NoProgressOpt = Annotated[
    bool, typer.Option("--no-progress", help="Hide progress bars (e.g. for logs/CI).")
]
MaxChangesOpt = Annotated[
    int | None,
    typer.Option(
        "--max-changes", min=0, help="Write at most this many corrections (never exceeded)."
    ),
]
WriteWorkersOpt = Annotated[
    int | None,
    typer.Option(
        "--num-write-workers",
        min=1,
        help="Concurrent capture-time updates (default: 1, i.e. sequential).",
    ),
]


class _TqdmHandler(logging.Handler):
    """Console log handler that does not break progress bars.

    Records logged with ``extra={"file_only": True}`` are skipped (already shown to the user).
    """

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "file_only", False):
            return
        try:
            tqdm.write(self.format(record), file=sys.stderr)
        except Exception:  # noqa: BLE001 - logging must never raise
            self.handleError(record)


def _setup_logging(output_dir: Path | None, verbose: bool) -> None:
    """Log to audit.log (DEBUG) and the console (WARNING, or INFO with --verbose).

    Only this package's logger gets handlers; HTTP libraries stay at WARNING so request URLs and
    session parameters never reach the log.
    """
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    console = _TqdmHandler()
    console.setLevel(logging.INFO if verbose else logging.WARNING)
    console.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logger.addHandler(console)
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(output_dir / AUDIT_LOG, encoding="utf-8")
        secure_file(output_dir / AUDIT_LOG)
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s")
        )
        logger.addHandler(handler)
    for name in ("urllib3", "requests", "gpwc"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _banner(hot: bool, command: str, read_only: bool = False) -> str:
    if read_only:
        text = f"DRY RUN ({command}): read-only command; Google Photos is never modified."
        color = typer.colors.GREEN
    elif hot:
        text = (
            f"HOT MODE ({command}): eligible corrections WILL be written to Google Photos.\n"
            "Every write is journaled and verified; see --max-changes to limit them."
        )
        color = typer.colors.RED
    else:
        text = (
            f"DRY RUN ({command}): nothing will be modified in Google Photos.\n"
            "Pass --hot to actually write changes."
        )
        color = typer.colors.GREEN
    rule = "=" * 72
    typer.secho(f"{rule}\n{text}\n{rule}", fg=color, bold=True, err=True)
    return "HOT" if hot else "DRY RUN"


def _config(set_: list[str] | None, **flags: Any) -> AppConfig:
    try:
        return load_config(set_ or ()).with_overrides(**flags)
    except ConfigError as exc:
        raise typer.BadParameter(str(exc)) from exc


def _provider(runtime: Runtime, config: AppConfig, hot: bool) -> PhotosProvider:
    """Backend wrapped with retries/rate limiting, and read-only unless ``hot``."""
    inner = runtime.provider_factory(config)
    # The client-side rate limit protects Google; the offline mock needs none.
    rate = 0.0 if inner.name == "mock" else config.requests_per_second
    resilient = ResilientProvider(
        inner,
        RetryPolicy(
            max_attempts=config.max_attempts,
            base_delay=config.backoff_base_seconds,
            max_delay=config.backoff_max_seconds,
        ),
        RateLimiter(rate),
    )
    return resilient if hot else ReadOnlyProvider(resilient)


def _fail(message: str, code: int) -> typer.Exit:
    logger.error(message, extra={"file_only": True})
    typer.secho(f"Error: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _guard(fn: Callable[[], int]) -> None:
    """Run a command body, mapping known errors to messages and exit codes."""
    try:
        code = fn()
    except KeyboardInterrupt:
        typer.secho(
            "\nInterrupted. Progress is saved; continue with 'scan --resume' (or re-run "
            "'apply'/'rollback', which re-check every item).",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(EXIT_INTERRUPTED) from None
    except AuthenticationError as exc:
        raise _fail(str(exc), EXIT_AUTH) from exc
    except (ConfigError, ScanError, PlanError, JournalError, StorageError, ReviewError) as exc:
        raise _fail(str(exc), EXIT_USAGE) from exc
    except ProviderError as exc:
        raise _fail(f"Google Photos request failed: {exc}", EXIT_FAILURES) from exc
    raise typer.Exit(code)


def _execute(
    mutations: list[Mutation],
    provider: PhotosProvider,
    journal_path: Path | None,
    operation: str,
    options: ExecutionOptions,
    runtime: Runtime,
    summary: Summary,
) -> ExecutionReport:
    """Run mutations with a progress bar and a journal (HOT only)."""
    if journal_path is not None and journal_path.exists():
        doubtful = in_doubt(read_journal(journal_path))
        summary.in_doubt_from_previous_runs = len(doubtful)
        if doubtful:
            logger.warning(
                "%d write(s) in %s were interrupted before verification. Items in this run are "
                "re-read before writing; for others, 'rollback --journal %s' re-checks and "
                "restores them",
                len(doubtful),
                journal_path,
                journal_path,
            )
    progress = Progress(runtime.progress)
    journal = (
        MutationJournal(journal_path, operation, provider.account)
        if options.hot and journal_path is not None
        else None
    )
    label = "Applying corrections" if options.hot else "Checking corrections (dry run)"
    try:
        with progress.bar(label, len(mutations), unit="item") as bar:
            report = execute_mutations(
                mutations,
                provider,
                journal,
                options,
                now=runtime.now(),
                on_result=lambda _result: bar.update(1),
            )
    finally:
        if journal is not None:
            journal.close()
    for result in report.results:
        level = logging.INFO
        if result.outcome in (Outcome.FAILED, Outcome.VERIFICATION_FAILED):
            level = logging.ERROR
        elif result.outcome in (Outcome.CONFLICT, Outcome.MISSING, Outcome.INVALID):
            level = logging.WARNING
        logger.log(
            level,
            "%s %s (%s): %s",
            result.outcome.value,
            result.mutation.media_key,
            result.mutation.filename,
            result.message,
        )
    summary.add_execution(report)
    return report


def _finish(summary: Summary, started: float, directory: Path | None, name: str) -> int:
    summary.runtime_seconds = round(time.monotonic() - started, 3)
    if directory is not None:
        summary.write(directory, name)
    typer.echo(summary.format_text())
    return EXIT_FAILURES if summary.failed_corrections or summary.stopped_reason else 0


def _local_midnight(day: date, config: AppConfig) -> int:
    value = datetime(day.year, day.month, day.day, tzinfo=config.zone())
    return int(value.timestamp() * 1000)


# --- commands -------------------------------------------------------------------------------------


@app.command()
def auth(
    ctx: typer.Context,
    cookies: Annotated[
        Path | None,
        typer.Option(
            "--cookies",
            help=(
                "Import a Netscape cookies.txt of a signed-in photos.google.com session instead "
                "of signing in through a browser window."
            ),
        ),
    ] = None,
    account_index: Annotated[
        int,
        typer.Option(
            "--account-index", min=0, help="The N in photos.google.com/u/N/ for multi-login."
        ),
    ] = 0,
    expect_account: Annotated[
        str | None,
        typer.Option(
            "--expect-account",
            help="Refuse the session unless it belongs to this e-mail address.",
        ),
    ] = None,
    browser_path: Annotated[
        Path | None,
        typer.Option(
            "--browser-path", help="Chrome/Chromium/Edge/Brave executable (default: search)."
        ),
    ] = None,
    remote: Annotated[
        bool,
        typer.Option(
            "--remote",
            help=(
                "Run the sign-in browser here and use it from your own computer's browser "
                "through an SSH tunnel (the default without a desktop; needs Xvfb and x11vnc)."
            ),
        ),
    ] = False,
    port: Annotated[
        int | None,
        typer.Option(
            "--port",
            min=1,
            max=65535,
            help="Port on 127.0.0.1 for remote sign-in (default: 3333).",
        ),
    ] = None,
    logout: Annotated[
        bool, typer.Option("--logout", help="Delete the stored session cookies and exit.")
    ] = False,
    auth_dir: Annotated[
        Path | None,
        typer.Option(
            "--auth-dir", help="Where to keep credentials (default: per-user config directory)."
        ),
    ] = None,
    set_: SetOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Sign in to Google Photos in a browser window and store the session locally.

    Opens Chrome/Chromium/Edge/Brave with a fresh profile; you sign in there and close it. On a
    machine without a desktop (or with --remote) that browser runs on a virtual display instead,
    and the steps to use it from your own computer through an SSH tunnel are printed. Never
    modifies your library. The cookies grant full access to
    the Google account: they are kept with owner-only permissions and never logged or sent
    anywhere but photos.google.com.
    """
    runtime: Runtime = ctx.obj
    _banner(False, "auth", read_only=True)
    _setup_logging(None, verbose)

    def body() -> int:
        config = _config(set_, auth_dir=auth_dir, remote_port=port)
        store = AuthStore(config.auth_dir)
        if logout:
            removed = store.clear()
            typer.echo("Stored session deleted." if removed else "No stored session found.")
            return 0
        if cookies is not None:
            if browser_path is not None or remote:
                raise ConfigError("--browser-path and --remote have no effect with --cookies")
            if not cookies.is_file():
                raise ConfigError(f"no cookies file at {cookies}")
            source, staged = cookies, None
        else:
            try:
                if remote or not runtime.has_display():
                    content = runtime.remote_login(
                        browser_path, store.directory, config.remote_port
                    )
                else:
                    content = runtime.browser_login(browser_path, store.directory)
            except BrowserLoginError as exc:
                raise AuthenticationError(str(exc)) from None
            staged = store.stage_cookies(content)
            source = staged
        try:
            account = runtime.auth_verifier(source, account_index, expect_account, config)
            store.save_cookies(source)
            store.bind_account(account, account_index)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
        typer.echo(f"Authenticated as {account}. Session stored in {store.directory}.")
        if staged is None:
            typer.echo(
                "You may now delete the exported cookies file; the stored copy is private to you."
            )
        return 0

    _guard(body)


@app.command()
def count(
    ctx: typer.Context,
    offline: Annotated[
        bool,
        typer.Option("--offline", help="Report counts from the local cache without network."),
    ] = False,
    resume: Annotated[
        bool, typer.Option("--resume", help="Continue an interrupted enumeration.")
    ] = False,
    output_dir: OutputOpt = None,
    set_: SetOpt = None,
    verbose: VerboseOpt = False,
    no_progress: NoProgressOpt = False,
) -> None:
    """Count accessible images (library + archive) without downloading anything."""
    runtime: Runtime = ctx.obj
    started = time.monotonic()
    mode = _banner(False, "count", read_only=True)

    def body() -> int:
        config = _config(set_, output_dir=output_dir)
        _setup_logging(config.output_dir, verbose)
        progress = Progress(runtime.progress and not no_progress)
        provider = None if offline else _provider(runtime, config, hot=False)
        with MetadataStore(config.output_dir / METADATA_DB) as store:
            scanner = Scanner(store, provider, default_registry(), progress)
            if offline:
                scan = store.latest_scan()
                if scan is None:
                    raise ScanError("no cached scan; run 'count' or 'scan' online first")
            else:
                scan = scanner.prepare(ScanOptions(ScanScope(), resume=resume))
                scanner.enumerate(scan)
                scan = store.latest_scan()
                assert scan is not None  # prepare() created or selected one
            counts = store.counts(scan.scan_id)
            summary = Summary(
                mode=mode,
                command="count",
                account=scan.account,
                provider=scan.provider,
                output_dir=str(config.output_dir),
                started_at=scan.started_at,
                enumeration_complete=scan.enumeration_complete,
                total_accessible_images=counts["images"],
                videos_skipped=counts["videos"],
                archived_images=counts["archived"],
                not_owned_images=counts["not_owned"],
                limitations=LIMITATIONS,
            )
        return _finish(summary, started, None, "")

    _guard(body)


def _prompt_timezone(read_line: Callable[[str], str], question: str, suggestion: str | None) -> str:
    """Ask until the answer is a known IANA zone name; Enter takes ``suggestion``.

    Raises:
        ConfigError: If input ends (EOF) before a valid answer.
    """
    prompt = f"{question} [{suggestion}]: " if suggestion else f"{question}: "
    while True:
        try:
            name = read_line(prompt).strip() or (suggestion or "")
        except EOFError:
            raise ConfigError("no time zone was given; pass --timezone ZONE") from None
        try:
            if name:
                ZoneInfo(name)
                return name
        except (ZoneInfoNotFoundError, ValueError):
            pass
        typer.secho(
            f"{name!r} is not a known time zone; use an IANA name such as Europe/Zurich",
            fg=typer.colors.RED,
            err=True,
        )


def _choose_default_zone(runtime: Runtime, config: AppConfig, reason: str) -> AppConfig:
    """Ask for the default zone and return the config with it set.

    Raises:
        ConfigError: Without a terminal to ask at; the message says how to pass --timezone.
    """
    suggestion = runtime.machine_zone()
    if not runtime.interactive():
        hint = f" (this machine is in {suggestion})" if suggestion else ""
        raise ConfigError(f"{reason}, and no default timezone is set; pass --timezone ZONE{hint}")
    question = f"{reason}. Time zone to read their filename times in (IANA name)"
    if runtime.ask_timezone is not None:
        answer = runtime.ask_timezone(question, suggestion)
    else:
        answer = _prompt_timezone(runtime.read_line, question, suggestion)
    config = config.with_overrides(timezone=answer)
    typer.echo(f"Using {config.timezone} as the default time zone.")
    return config


def _comparison(config: AppConfig, runtime: Runtime) -> ComparisonSettings:
    return ComparisonSettings(
        timezone=config.zone() if config.timezone is not None else None,
        tolerance_seconds=config.tolerance_seconds,
        reference_time=runtime.now(),
    )


@app.command()
def scan(
    ctx: typer.Context,
    hot: HotOpt = False,
    num_workers: Annotated[
        int | None,
        typer.Option("--num-workers", min=1, help="Threads comparing timestamps (default: 8)."),
    ] = None,
    num_download_workers: Annotated[
        int | None,
        typer.Option(
            "--num-download-workers",
            min=1,
            help="Concurrent metadata lookups (filenames, times; never image bytes) (default: 4).",
        ),
    ] = None,
    num_write_workers: WriteWorkersOpt = None,
    timezone: TimezoneOpt = None,
    tolerance_seconds: Annotated[
        float | None,
        typer.Option(
            "--tolerance-seconds", min=0, help="Max difference counted as a match (default: 2)."
        ),
    ] = None,
    from_date: Annotated[
        datetime | None,
        typer.Option(
            "--from-date",
            formats=["%Y-%m-%d"],
            help="Only images captured on/after this local date (YYYY-MM-DD).",
        ),
    ] = None,
    to_date: Annotated[
        datetime | None,
        typer.Option(
            "--to-date",
            formats=["%Y-%m-%d"],
            help="Only images captured on/before this local date (YYYY-MM-DD).",
        ),
    ] = None,
    max_images: Annotated[
        int | None,
        typer.Option("--max-images", min=1, help="Stop after enumerating this many images."),
    ] = None,
    max_changes: MaxChangesOpt = None,
    output_dir: OutputOpt = None,
    include_uncertain: Annotated[
        bool,
        typer.Option(
            "--include-uncertain", help="Also allow low-confidence corrections to be applied."
        ),
    ] = False,
    resume: Annotated[
        bool,
        typer.Option("--resume", help="Continue the interrupted scan with the same options."),
    ] = False,
    offline: Annotated[
        bool,
        typer.Option("--offline", help="Reprocess the cached metadata without network access."),
    ] = False,
    set_: SetOpt = None,
    verbose: VerboseOpt = False,
    no_progress: NoProgressOpt = False,
) -> None:
    """Audit the library: enumerate, compare, write reports and a change plan.

    With --hot, eligible corrections from the new plan are applied immediately (journaled,
    verified, limited by --max-changes).
    """
    runtime: Runtime = ctx.obj
    started = time.monotonic()
    mode = _banner(hot, "scan")

    def body() -> int:
        if hot and offline:
            raise ConfigError("--hot needs network access and cannot be combined with --offline")
        if resume and offline:
            raise ConfigError("--resume and --offline are mutually exclusive")
        config = _config(
            set_,
            num_workers=num_workers,
            num_download_workers=num_download_workers,
            num_write_workers=num_write_workers,
            timezone=timezone,
            tolerance_seconds=tolerance_seconds,
            output_dir=output_dir,
            include_uncertain=include_uncertain or None,
        )
        out = config.output_dir
        _setup_logging(out, verbose)
        logger.info("scan started in %s mode (version %s)", mode, __version__)
        if config.timezone is None and (from_date or to_date):
            config = _choose_default_zone(
                runtime, config, "--from-date/--to-date and photos without a location need a zone"
            )
        scope = ScanScope(
            from_ms=_local_midnight(from_date.date(), config) if from_date else None,
            to_ms=(
                _local_midnight(to_date.date() + timedelta(days=1), config) if to_date else None
            ),
            max_images=max_images,
        )
        if scope.from_ms is not None and scope.to_ms is not None and scope.from_ms >= scope.to_ms:
            raise ConfigError("--from-date must not be after --to-date")
        options = ScanOptions(
            scope=scope,
            resume=resume,
            offline=offline,
            num_workers=config.num_workers,
            num_download_workers=config.num_download_workers,
            details_batch_size=config.details_batch_size,
        )
        provider = None if offline else _provider(runtime, config, hot)
        progress = Progress(runtime.progress and not no_progress)
        policy = EligibilityPolicy(config.include_uncertain)
        with MetadataStore(out / METADATA_DB) as store:
            scanner = Scanner(store, provider, default_registry(), progress)
            state = scanner.prepare(options)
            scanner.enumerate(state)
            scanner.fetch_details(state, options)
            without_zone = store.count_without_zone(state.scan_id)
            if config.timezone is None and without_zone:
                config = _choose_default_zone(
                    runtime, config, f"{without_zone} photos have no location"
                )
            categories = scanner.process(state, options, _comparison(config, runtime))
            state = store.latest_scan() or state
            counts = store.counts(state.scan_id)
            detail_counts = store.detail_counts(state.scan_id)
            sid = state.scan_id
            write_results_csv(out / ALL_RESULTS, store.iter_results(sid))
            write_results_csv(
                out / MISMATCHES,
                (r for r in store.iter_results(sid) if r.category in _MISMATCH_REPORT),
            )
            write_results_csv(
                out / UNCHECKED,
                (r for r in store.iter_results(sid) if r.category in _UNCHECKED_REPORT),
            )
            plan = build_plan(
                (r for r in store.iter_results(sid) if r.proposed is not None),
                policy,
                account=state.account,
                settings={
                    "timezone": config.timezone,
                    "tolerance_seconds": config.tolerance_seconds,
                    "include_uncertain": config.include_uncertain,
                    "from_date": from_date.date().isoformat() if from_date else None,
                    "to_date": to_date.date().isoformat() if to_date else None,
                },
            )
        write_plan_files(out, plan)
        summary = Summary(
            mode=mode,
            command="scan",
            account=state.account,
            provider=state.provider,
            timezone=config.timezone,
            output_dir=str(out),
            started_at=state.started_at,
            enumeration_complete=state.enumeration_complete,
            total_accessible_images=counts["images"],
            videos_skipped=counts["videos"],
            archived_images=counts["archived"],
            not_owned_images=counts["not_owned"],
            inaccessible_images=detail_counts["missing"],
            proposed_corrections=len(plan.entries),
            eligible_corrections=len(plan.eligible_entries()),
            limitations=LIMITATIONS,
        )
        summary.add_categories(categories)
        eligible = [_mutation(entry) for entry in plan.eligible_entries()]
        if hot:
            assert provider is not None  # --hot with --offline is rejected above
            options_exec = ExecutionOptions(
                hot=True,
                max_changes=max_changes,
                num_write_workers=config.num_write_workers,
                stop_on_failure=config.stop_on_failure,
            )
            _execute(eligible, provider, out / JOURNAL, "apply", options_exec, runtime, summary)
        else:
            summary.would_apply = (
                len(eligible) if max_changes is None else min(len(eligible), max_changes)
            )
        typer.echo(f"Reports written to {out}/ (change plan: {out / 'change_plan.json'})")
        return _finish(summary, started, out, "summary.json")

    _guard(body)


_MISMATCH_REPORT = frozenset(
    {
        Category.DATE_MISMATCH,
        Category.TIME_MISMATCH,
        Category.DATE_AND_TIME_MISMATCH,
        Category.LOW_CONFIDENCE,
        Category.AMBIGUOUS_TIMEZONE,
    }
)
_UNCHECKED_REPORT = frozenset(
    {
        Category.UNRECOGNIZED_FILENAME,
        Category.INVALID_FILENAME_DATE,
        Category.MISSING_METADATA,
        Category.PROCESSING_ERROR,
    }
)


def _mutation(entry: Any) -> Mutation:
    return Mutation(
        media_key=entry.media_key,
        dedup_key=entry.dedup_key,
        filename=entry.filename,
        expected=entry.original,
        target=entry.proposed,
    )


@app.command()
def review(
    categories: CategoriesArg = None,
    show: Annotated[
        str,
        typer.Option(
            "--show",
            help="all; fixes (a fix is proposed); eligible ('fix' would apply it); blocked "
            "(nothing would be applied).",
        ),
    ] = "all",
    category: Annotated[
        list[str] | None,
        typer.Option("--category", help="Same as a CATEGORY argument. Repeatable."),
    ] = None,
    prefix: Annotated[
        list[str] | None,
        typer.Option(
            "--prefix",
            help="Only filenames with this prefix, e.g. PXL or IMG (also IMG_, IMG-). Repeatable.",
        ),
    ] = None,
    by_prefix: Annotated[
        bool,
        typer.Option("--by-prefix", help="Also draw a chart for each filename prefix."),
    ] = False,
    sort: Annotated[
        str,
        typer.Option("--sort", help="time (Google capture time, newest first) or difference."),
    ] = "time",
    sample: Annotated[
        int | None,
        typer.Option("--sample", min=1, help="Show N mismatches chosen at random."),
    ] = None,
    seed: Annotated[
        int | None, typer.Option("--seed", help="Seed for --sample, to get the same sample.")
    ] = None,
    no_pager: Annotated[
        bool, typer.Option("--no-pager", help="Print everything instead of using a pager.")
    ] = False,
    output_dir: OutputOpt = None,
    set_: SetOpt = None,
) -> None:
    """Browse the last audit's mismatches and proposed fixes, like git log.

    Reads the reports in the output directory and never contacts Google Photos. On a terminal
    it scrolls in your pager ($PAGER, or less: space/arrows to scroll, q to quit).
    """

    def body() -> int:
        config = _config(set_, output_dir=output_dir)
        items = load_review(config.output_dir)
        wanted = [*(categories or ()), *(category or ())]
        chosen = select(
            items,
            show=show,
            categories=wanted,
            prefixes=prefix or (),
            sort=sort,
            sample=sample,
            seed=seed,
        )
        terminal = sys.stdout.isatty() and not no_pager
        color = terminal and not os.environ.get("NO_COLOR")
        page_text(
            format_review(chosen, total=len(items), color=color, sort=sort, categories=wanted),
            terminal=terminal,
        )
        return 0

    _guard(body)


@app.command()
def stats(
    categories: CategoriesArg = None,
    show: Annotated[
        str,
        typer.Option("--show", help="all, fixes, eligible or blocked (as for review)."),
    ] = "all",
    category: Annotated[
        list[str] | None,
        typer.Option("--category", help="Same as a CATEGORY argument. Repeatable."),
    ] = None,
    prefix: Annotated[
        list[str] | None,
        typer.Option(
            "--prefix",
            help="Only filenames with this prefix, e.g. PXL or IMG (also IMG_, IMG-). Repeatable.",
        ),
    ] = None,
    by_prefix: Annotated[
        bool,
        typer.Option("--by-prefix", help="Also draw a chart for each filename prefix."),
    ] = False,
    output_dir: OutputOpt = None,
    set_: SetOpt = None,
) -> None:
    """Plot a histogram of how far off the last audit's capture dates are.

    Buckets of Google time minus filename time, from "Google earlier by over a year" to "Google
    later by over a year", with the median, the number of whole-hour differences and a table
    by filename prefix (IMG_, PXL_, ...); --by-prefix also charts each prefix. Reads the
    reports in the output directory and never contacts Google Photos.
    """

    def body() -> int:
        config = _config(set_, output_dir=output_dir)
        items = load_review(config.output_dir)
        wanted = [*(categories or ()), *(category or ())]
        chosen = select(items, show=show, categories=wanted, prefixes=prefix or ())
        terminal = sys.stdout.isatty()
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        try:
            "█▏│–".encode(encoding)
            unicode = True
        except (UnicodeEncodeError, LookupError):
            unicode = False
        width = min(shutil.get_terminal_size((80, 24)).columns, 100)
        color = terminal and not os.environ.get("NO_COLOR")
        text = format_stats(
            chosen,
            total=len(items),
            width=width,
            color=color,
            unicode=unicode,
            by_prefix=by_prefix,
            categories=wanted,
        )
        typer.echo(text, nl=False)
        return 0

    _guard(body)


@app.command()
def apply(
    ctx: typer.Context,
    categories: CategoriesArg = None,
    plan: Annotated[
        Path | None,
        typer.Option(
            "--plan",
            dir_okay=False,
            help=(
                "change_plan.json produced by 'scan' (review/edit 'eligible' before applying; "
                f"default: OUTPUT_DIR/{CHANGE_PLAN})."
            ),
        ),
    ] = None,
    hot: HotOpt = False,
    max_changes: MaxChangesOpt = None,
    num_write_workers: WriteWorkersOpt = None,
    journal: Annotated[
        Path | None,
        typer.Option(
            "--journal", help="Mutation journal to append to (default: OUTPUT_DIR/" + JOURNAL + ")."
        ),
    ] = None,
    output_dir: OutputOpt = None,
    set_: SetOpt = None,
    verbose: VerboseOpt = False,
    no_progress: NoProgressOpt = False,
) -> None:
    """Apply the eligible entries of a reviewed change plan.

    With CATEGORY arguments only eligible entries of those categories are applied, e.g.
    'apply date-mismatch' fixes dates only. Each item is re-read first and skipped if Google
    Photos changed since the audit. DRY RUN unless --hot: then it only reports what would be
    written.
    """
    runtime: Runtime = ctx.obj
    started = time.monotonic()
    mode = _banner(hot, "apply")

    def body() -> int:
        config = _config(set_, output_dir=output_dir, num_write_workers=num_write_workers)
        out = config.output_dir
        _setup_logging(out, verbose)
        plan_path = plan or out / CHANGE_PLAN
        if not plan_path.is_file():
            raise ConfigError(f"no change plan at {plan_path}; run 'scan' first or pass --plan")
        change_plan = ChangePlan.from_json(plan_path.read_text(encoding="utf-8"))
        provider = _provider(runtime, config, hot)
        if change_plan.account.casefold() != provider.account.casefold():
            raise AuthenticationError(
                "the change plan was made for a different Google account than the current session"
            )
        eligible = change_plan.eligible_entries()
        try:
            wanted = {parse_category(name) for name in categories or ()}
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if wanted:
            chosen = [entry for entry in eligible if entry.category in wanted]
            names = ", ".join(sorted(category_slug(c) for c in wanted))
            typer.echo(f"Only {names}: {len(chosen)} of {len(eligible)} eligible fixes.")
            eligible = tuple(chosen)
        mutations = [_mutation(entry) for entry in eligible]
        summary = Summary(
            mode=mode,
            command="apply",
            account=provider.account,
            provider=provider.name,
            output_dir=str(out),
            proposed_corrections=len(change_plan.entries),
            eligible_corrections=len(mutations),
            limitations=LIMITATIONS,
        )
        runtime.progress = runtime.progress and not no_progress
        _execute(
            mutations,
            provider,
            journal or out / JOURNAL,
            "apply",
            ExecutionOptions(
                hot=hot,
                max_changes=max_changes,
                num_write_workers=config.num_write_workers,
                stop_on_failure=config.stop_on_failure,
            ),
            runtime,
            summary,
        )
        return _finish(summary, started, out, "apply_summary.json")

    _guard(body)


@app.command()
def rollback(
    ctx: typer.Context,
    journal: Annotated[
        Path | None,
        typer.Option(
            "--journal",
            dir_okay=False,
            help=f"Journal whose changes should be undone (default: OUTPUT_DIR/{JOURNAL}).",
        ),
    ] = None,
    hot: HotOpt = False,
    max_changes: MaxChangesOpt = None,
    num_write_workers: WriteWorkersOpt = None,
    rollback_journal: Annotated[
        Path | None,
        typer.Option(
            "--rollback-journal",
            help="Journal for the restore writes (default: JOURNAL.rollback.jsonl).",
        ),
    ] = None,
    output_dir: OutputOpt = None,
    set_: SetOpt = None,
    verbose: VerboseOpt = False,
    no_progress: NoProgressOpt = False,
) -> None:
    """Restore the original capture times recorded in a mutation journal.

    An item is only restored if Google Photos still shows the value this tool wrote, so later
    manual edits are preserved. DRY RUN unless --hot.
    """
    runtime: Runtime = ctx.obj
    started = time.monotonic()
    mode = _banner(hot, "rollback")

    def body() -> int:
        config = _config(set_, output_dir=output_dir, num_write_workers=num_write_workers)
        out = config.output_dir
        _setup_logging(out, verbose)
        journal_path = journal or out / JOURNAL
        if not journal_path.is_file():
            raise ConfigError(
                f"no journal at {journal_path}; nothing was written by 'scan --hot' or 'apply "
                "--hot' there, or pass --journal"
            )
        records = read_journal(journal_path)
        accounts = {r.get("account") for r in records if r.get("event") == "run_start"}
        provider = _provider(runtime, config, hot)
        if any(str(a).casefold() != provider.account.casefold() for a in accounts):
            raise AuthenticationError(
                "the journal records changes for a different Google account than the session"
            )
        mutations = rollback_mutations(records)
        summary = Summary(
            mode=mode,
            command="rollback",
            account=provider.account,
            provider=provider.name,
            output_dir=str(out),
            proposed_corrections=len(mutations),
            eligible_corrections=len(mutations),
            limitations=LIMITATIONS,
        )
        runtime.progress = runtime.progress and not no_progress
        _execute(
            mutations,
            provider,
            rollback_journal or default_rollback_journal(journal_path),
            "rollback",
            ExecutionOptions(
                hot=hot,
                max_changes=max_changes,
                num_write_workers=config.num_write_workers,
                stop_on_failure=config.stop_on_failure,
            ),
            runtime,
            summary,
        )
        return _finish(summary, started, out, "rollback_summary.json")

    _guard(body)


def _dispatch(runtime: Runtime, args: list[str]) -> int:
    """Run one command line inside the shell and return its exit code instead of exiting."""
    command = typer.main.get_command(app)
    try:
        result = command.main(args=args, prog_name=PROG, obj=runtime, standalone_mode=False)
    except typer.Abort:
        return EXIT_INTERRUPTED
    except typer.TyperException as exc:  # usage errors such as an unknown option
        show = getattr(exc, "show", None)
        if callable(show):
            show()
        else:  # pragma: no cover - every TyperException raised by parsing has show()
            typer.secho(f"Error: {exc.format_message()}", fg=typer.colors.RED, err=True)
        return exc.exit_code
    return result if isinstance(result, int) else 0


@app.command()
def shell(
    ctx: typer.Context,
    set_: SetOpt = None,
    browser_path: Annotated[
        Path | None,
        typer.Option(
            "--browser-path",
            help="Browser for every sign-in in the shell (default: search).",
        ),
    ] = None,
) -> None:
    """Interactive mode, also started by running the tool without a command in a terminal.

    Signs you in through a browser window first if no session is stored (and stops if that
    fails, e.g. on a machine without a desktop), then runs count, audit, fix, rollback, auth and
    logout at a prompt. --set options apply to every command run in the shell, --browser-path
    to every sign-in.
    """
    runtime: Runtime = ctx.obj
    session = [arg for item in set_ or [] for arg in ("--set", item)]
    auth_args = ["--browser-path", str(browser_path)] if browser_path is not None else []
    try:
        config = load_config(set_ or ())
    except ConfigError as exc:
        raise _fail(str(exc), EXIT_USAGE) from exc
    typer.secho(f"{PROG} {__version__}: interactive mode", bold=True)
    if config.provider == "google":
        store = AuthStore(config.auth_dir)
        try:
            account = store.load().account
        except AuthenticationError:
            typer.echo("You are not signed in yet; signing in to Google Photos first.")
            code = _dispatch(runtime, ["auth", *session, *auth_args])
            if code != 0:
                raise typer.Exit(code) from None
            account = store.load().account
        typer.echo(f"Signed in as {account}.")
    typer.echo(help_text())
    if runtime.read_line is input:
        enable_line_editing()
    code = run_shell(
        lambda args: _dispatch(runtime, args),
        runtime.read_line,
        session_args=session,
        command_args={"auth": auth_args},
        stop_requested=runtime.stop_requested,
    )
    raise typer.Exit(code)


def install_signal_handlers() -> None:
    """Treat SIGTERM and SIGHUP like Ctrl+C.

    On headless machines runs usually end by ``kill``, systemd or a dropped SSH session rather than
    Ctrl+C. Raising :class:`KeyboardInterrupt` reuses the graceful path: in-flight writes finish
    and are journaled, progress is saved, and the exit code is 130.
    """

    def interrupt(signum: int, frame: object) -> None:
        global _signal_received
        _signal_received = signum
        raise KeyboardInterrupt(f"received signal {signum}")

    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)  # SIGHUP does not exist on Windows
        if signum is not None:
            signal.signal(signum, interrupt)


def main() -> None:
    """Console-script entry point."""
    install_signal_handlers()
    app()
