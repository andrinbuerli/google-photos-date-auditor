"""Interactive mode: ``google-photos-date-auditor`` with no arguments (no network, mock library)."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from google_photos_date_auditor.cli import EXIT_AUTH, EXIT_USAGE, Runtime, app
from google_photos_date_auditor.providers.browser_login import BrowserLoginError
from google_photos_date_auditor.providers.mock import MockPhotosProvider
from tests.conftest import sample_items

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
NETSCAPE = "# Netscape HTTP Cookie File\n.google.com\tTRUE\t/\tTRUE\t\tSID\tsecret\n"


@pytest.fixture
def mock() -> MockPhotosProvider:
    return MockPhotosProvider(sample_items(), page_size=3)


@pytest.fixture
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run in an empty folder whose per-user config directory (and so auth dir) is private."""
    home = tmp_path / "config"
    monkeypatch.setattr(
        "google_photos_date_auditor.config.platformdirs.user_config_dir", lambda name: str(home)
    )
    monkeypatch.chdir(tmp_path)
    return home


def store_session(auth_dir: Path, account: str = "me@example.com") -> None:
    auth_dir.mkdir(parents=True)
    (auth_dir / "cookies.txt").write_text(NETSCAPE)
    (auth_dir / "account.json").write_text(json.dumps({"account": account, "account_index": 0}))


def make_runtime(mock: MockPhotosProvider, **overrides) -> Runtime:
    def no_browser(browser_path, auth_dir):
        raise AssertionError("the browser must not be opened")

    values = {
        "provider_factory": lambda config: mock,
        "browser_login": no_browser,
        "auth_verifier": lambda *args: "me@example.com",
        "now": lambda: NOW,
        "progress": False,
        "interactive": lambda: True,
        "has_display": lambda: True,
        "ask_timezone": lambda question, suggestion: "Europe/Zurich",
    }
    values.update(overrides)
    return Runtime(**values)


def run(runtime: Runtime, lines: list[str], *args: str):
    text = "".join(line + "\n" for line in lines)
    return CliRunner().invoke(app, list(args), obj=runtime, input=text, catch_exceptions=False)


def test_no_arguments_without_a_terminal_shows_help(mock, config_home) -> None:
    result = run(make_runtime(mock, interactive=lambda: False), [])
    assert result.exit_code == EXIT_USAGE
    assert "count" in result.output and "scan" in result.output
    assert "gpda>" not in result.output


def test_first_start_signs_in_then_runs_commands(mock, config_home) -> None:
    logins = []

    def browser_login(browser_path, auth_dir):
        logins.append(auth_dir)
        return NETSCAPE

    result = run(make_runtime(mock, browser_login=browser_login), ["count", "quit"])
    assert result.exit_code == 0, result.output
    assert logins == [config_home / "auth"]
    assert "Authenticated as me@example.com" in result.output
    assert "gpda>" in result.output
    assert "Summary (count, DRY RUN)" in result.output
    assert (config_home / "auth" / "cookies.txt").exists()


def test_failed_sign_in_ends_before_the_prompt(mock, config_home) -> None:
    def browser_login(browser_path, auth_dir):
        raise BrowserLoginError("auth needs a desktop, and this session has no desktop")

    result = run(make_runtime(mock, browser_login=browser_login), ["count", "quit"])
    assert result.exit_code == EXIT_AUTH
    assert "no desktop" in result.output
    assert "gpda>" not in result.output


def test_stored_session_skips_sign_in(mock, config_home) -> None:
    store_session(config_home / "auth")
    result = run(make_runtime(mock), ["quit"])
    assert result.exit_code == 0, result.output
    assert "Signed in as me@example.com" in result.output


def test_audit_and_fix_are_dry_runs(mock, config_home, tmp_path: Path) -> None:
    store_session(config_home / "auth")
    result = run(make_runtime(mock), ["audit", "fix", "quit"])
    assert result.exit_code == 0, result.output
    assert mock.write_calls == []
    assert (tmp_path / "photo_audit" / "change_plan.json").exists()
    summary = json.loads((tmp_path / "photo_audit" / "apply_summary.json").read_text())
    assert summary["would_apply"] > 0


def test_hot_asks_for_confirmation(mock, config_home) -> None:
    store_session(config_home / "auth")
    runtime = make_runtime(mock)
    declined = run(runtime, ["audit", "fix --hot", "no", "quit"])
    assert declined.exit_code == 0, declined.output
    assert "Cancelled" in declined.output
    assert mock.write_calls == []
    accepted = run(runtime, ["fix --hot --max-changes 1", "yes", "quit"])
    assert accepted.exit_code == 0, accepted.output
    assert len(mock.write_calls) == 1


def test_options_given_to_the_shell_apply_to_every_command(mock, tmp_path: Path) -> None:
    auth_dir = tmp_path / "auth"
    store_session(auth_dir)
    out = tmp_path / "elsewhere"
    lines = ["audit", "quit"]
    args = ("shell", "--set", f"auth_dir={auth_dir}", "--set", f"output_dir={out}")
    result = run(make_runtime(mock), lines, *args)
    assert result.exit_code == 0, result.output
    assert (out / "change_plan.json").exists()


def test_errors_and_unknown_input_keep_the_shell_open(mock, config_home) -> None:
    store_session(config_home / "auth")
    lines = ["frobnicate", 'audit "unclosed', "fix", "", "help", "help audit", "count", "exit"]
    result = run(make_runtime(mock), lines)
    assert result.exit_code == 0, result.output
    assert "Unknown command 'frobnicate'" in result.output
    assert "no change plan" in result.output
    assert "--include-uncertain" in result.output  # help audit shows the scan options
    for name in ("count", "audit", "fix", "rollback", "auth", "logout", "quit"):
        assert f"  {name}" in result.output
    assert result.output.count("gpda>") == len(lines)


def test_auth_failure_suggests_signing_in_again(mock, config_home) -> None:
    from google_photos_date_auditor.providers import AuthenticationError

    store_session(config_home / "auth")

    def expired(config):
        raise AuthenticationError("the session has expired")

    result = run(make_runtime(mock, provider_factory=expired), ["count", "quit"])
    assert result.exit_code == 0, result.output
    assert "session has expired" in result.output
    assert "Type 'auth'" in result.output


def test_logout_then_auth_in_the_shell(mock, config_home) -> None:
    store_session(config_home / "auth")
    runtime = make_runtime(mock, browser_login=lambda browser_path, auth_dir: NETSCAPE)
    result = run(runtime, ["logout", "auth", "quit"])
    assert result.exit_code == 0, result.output
    assert "Stored session deleted" in result.output
    assert "Authenticated as me@example.com" in result.output


def test_end_of_input_leaves_cleanly(mock, config_home) -> None:
    store_session(config_home / "auth")
    result = run(make_runtime(mock), [])
    assert result.exit_code == 0, result.output


def test_termination_signal_ends_the_shell(mock, config_home) -> None:
    store_session(config_home / "auth")
    result = run(make_runtime(mock, stop_requested=lambda: True), ["count", "count", "quit"])
    assert result.exit_code == 130
    assert result.output.count("gpda>") == 1


def test_browser_path_reaches_every_sign_in_of_the_shell(mock, config_home) -> None:
    logins = []

    def browser_login(browser_path, auth_dir):
        logins.append(browser_path)
        return NETSCAPE

    runtime = make_runtime(mock, browser_login=browser_login)
    result = run(runtime, ["auth", "quit"], "--browser-path", "/opt/chrome")
    assert result.exit_code == 0, result.output
    assert logins == [Path("/opt/chrome"), Path("/opt/chrome")]


def test_browser_path_before_a_command_points_to_auth(mock, config_home) -> None:
    result = run(make_runtime(mock), [], "--browser-path", "/opt/chrome", "count")
    assert result.exit_code == EXIT_USAGE
    assert "auth --browser-path" in result.output


def test_headless_shell_walks_through_remote_sign_in(mock, config_home) -> None:
    remote = []

    def remote_login(browser_path, auth_dir, port):
        remote.append((browser_path, port))
        return NETSCAPE

    runtime = make_runtime(mock, has_display=lambda: False, remote_login=remote_login)
    result = run(runtime, ["auth", "quit"], "--browser-path", "/opt/chrome")
    assert result.exit_code == 0, result.output
    assert remote == [(Path("/opt/chrome"), 3333)] * 2
    assert "Signed in as me@example.com" in result.output


def test_review_in_the_shell(mock, config_home) -> None:
    store_session(config_home / "auth")
    result = run(make_runtime(mock), ["help", "audit", "review --show fixes", "stats", "quit"])
    assert result.exit_code == 0, result.output
    assert "  review" in result.output and "  stats" in result.output
    assert "Off by: Google time minus filename time" in result.output
    assert "mismatches from the last audit" in result.output


def test_audit_asks_for_the_default_zone_and_enter_takes_this_machines(mock, config_home) -> None:
    store_session(config_home / "auth")
    runtime = make_runtime(mock, ask_timezone=None, machine_zone=lambda: "Europe/Zurich")
    result = run(runtime, ["audit", "Nowhere/City", "", "quit"])
    assert result.exit_code == 0, result.output
    assert "have no location" in result.output and "[Europe/Zurich]" in result.output
    assert "'Nowhere/City' is not a known time zone" in result.output
    assert "Using Europe/Zurich as the default time zone." in result.output
