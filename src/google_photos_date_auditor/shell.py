"""Interactive mode: a prompt at which the person runs ``count``, ``audit``, ``fix`` and so on.

The shell only reads lines and hands each one to the ordinary CLI commands, so every safety
check of those commands applies unchanged. It adds one more: a command with ``--hot`` runs only
after the person types ``yes``.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

import typer

PROMPT = "gpda> "
EXIT_INTERRUPTED = 130
EXIT_AUTH = 3


@dataclass(frozen=True)
class ShellCommand:
    """A shell command and the CLI arguments it runs.

    Attributes:
        name: What the person types.
        args: CLI arguments it expands to (before any typed options).
        summary: One line for ``help``.
    """

    name: str
    args: tuple[str, ...]
    summary: str


COMMANDS = (
    ShellCommand("count", ("count",), "Count the images in your library (read-only)"),
    ShellCommand(
        "audit", ("scan",), "Compare capture dates with filenames; write reports and a fix plan"
    ),
    ShellCommand(
        "review",
        ("review",),
        "Scroll the last audit's mismatches and fixes; e.g. 'review date-mismatch'",
    ),
    ShellCommand(
        "stats", ("stats",), "Histogram of how far off the dates are; e.g. 'stats time-mismatch'"
    ),
    ShellCommand("fix", ("apply",), "Apply the fix plan; 'fix date-mismatch' fixes only dates"),
    ShellCommand("rollback", ("rollback",), "Undo the changes recorded by earlier fixes"),
    ShellCommand("auth", ("auth",), "Sign in again in a browser window"),
    ShellCommand("logout", ("auth", "--logout"), "Delete the stored session"),
)
#: CLI names accepted for the friendlier shell names.
ALIASES = {"scan": "audit", "apply": "fix"}
QUIT = frozenset({"quit", "exit"})


def help_text() -> str:
    """The command list shown by ``help`` and at start-up."""
    width = max(len(c.name) for c in COMMANDS) + 2
    lines = ["Commands (add --help to one for its options, e.g. 'audit --help'):"]
    lines += [f"  {c.name:<{width}}{c.summary}" for c in COMMANDS]
    lines += [f"  {'help':<{width}}Show this list", f"  {'quit':<{width}}Leave (or Ctrl+D)"]
    lines.append(
        "Commands only read unless you add --hot, and you confirm before anything is written."
    )
    return "\n".join(lines)


def run_shell(
    dispatch: Callable[[list[str]], int],
    read_line: Callable[[str], str],
    *,
    session_args: Sequence[str] = (),
    command_args: Mapping[str, Sequence[str]] | None = None,
    stop_requested: Callable[[], bool] = lambda: False,
) -> int:
    """Read commands until the person quits.

    Args:
        dispatch: Runs CLI arguments (e.g. ``["scan", "--hot"]``) and returns their exit code;
            must not raise for ordinary command failures.
        read_line: Shows a prompt and returns the typed line; raises :class:`EOFError` at end
            of input and :class:`KeyboardInterrupt` on Ctrl+C.
        session_args: Options added to every command, before the typed ones (so typed options
            win), e.g. ``["--set", "output_dir=x"]``.
        command_args: Options added to one shell command only, keyed by its shell name, after
            ``session_args`` and before the typed ones, e.g. ``{"auth": ["--browser-path", p]}``.
        stop_requested: Whether a termination signal arrived; checked after every command.

    Returns:
        0 when the person quits or input ends, 130 when stopped by a signal.
    """
    by_name = {command.name: command for command in COMMANDS}
    while True:
        try:
            line = read_line(PROMPT)
        except EOFError:
            typer.echo()
            return 0
        except KeyboardInterrupt:
            if stop_requested():
                return EXIT_INTERRUPTED
            typer.echo()  # Ctrl+C at the prompt only clears the line, like other shells
            continue
        try:
            words = shlex.split(line)
        except ValueError as exc:
            typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
            continue
        if not words:
            continue
        name, options = ALIASES.get(words[0], words[0]), words[1:]
        if name in QUIT:
            return 0
        if name == "help":
            if options and options[0] in (ALIASES | {c: c for c in by_name}):
                topic = by_name[ALIASES.get(options[0], options[0])]
                dispatch([*topic.args, "--help"])
            else:
                typer.echo(help_text())
            continue
        command = by_name.get(name)
        if command is None:
            typer.secho(
                f"Unknown command '{words[0]}'. Type 'help' for the list.",
                fg=typer.colors.RED,
                err=True,
            )
            continue
        if "--hot" in options and not _confirm_hot(read_line):
            typer.echo("Cancelled; nothing was written.")
            continue
        extra = (command_args or {}).get(command.name, ())
        code = dispatch([*command.args, *session_args, *extra, *options])
        if stop_requested():
            return EXIT_INTERRUPTED
        if code == EXIT_AUTH and command.name not in ("auth", "logout"):
            typer.echo("Type 'auth' to sign in again.", err=True)


def _confirm_hot(read_line: Callable[[str], str]) -> bool:
    typer.secho(
        "--hot changes capture dates in Google Photos (journaled; 'rollback' undoes them).",
        fg=typer.colors.RED,
        bold=True,
        err=True,
    )
    try:
        return read_line("Type 'yes' to continue: ").strip().lower() == "yes"
    except (EOFError, KeyboardInterrupt):
        typer.echo()
        return False


def enable_line_editing() -> None:
    """Give :func:`input` arrow-key editing and history where the platform has ``readline``."""
    try:
        import readline  # noqa: F401 - importing it is what enables editing in input()
    except ImportError:  # pragma: no cover - Windows has no readline module
        pass
