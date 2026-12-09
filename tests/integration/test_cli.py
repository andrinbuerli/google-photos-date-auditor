"""End-to-end CLI tests with an injected mock provider (no network, no real library)."""

import csv
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from google_photos_date_auditor.cli import Runtime, app
from google_photos_date_auditor.journal import read_journal
from google_photos_date_auditor.providers import AuthenticationError
from google_photos_date_auditor.providers.mock import MockPhotosProvider
from tests.conftest import sample_items

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
EXPECTED_FILES = [
    "metadata.sqlite",
    "all_results.csv",
    "mismatches.csv",
    "unchecked.csv",
    "proposed_changes.csv",
    "change_plan.json",
    "summary.json",
    "audit.log",
]


@pytest.fixture
def mock() -> MockPhotosProvider:
    return MockPhotosProvider(sample_items(), page_size=3)


@pytest.fixture
def runtime(mock: MockPhotosProvider) -> Runtime:
    # A person at the terminal who answers the default-zone question with Europe/Zurich.
    return Runtime(
        provider_factory=lambda config: mock,
        now=lambda: NOW,
        progress=False,
        interactive=lambda: True,
        ask_timezone=lambda question, suggestion: "Europe/Zurich",
    )


def invoke(runtime: Runtime, *args: str):
    result = CliRunner().invoke(app, list(args), obj=runtime, catch_exceptions=False)
    return result


def scan(runtime: Runtime, out: Path, *extra: str):
    return invoke(runtime, "scan", "--output-dir", str(out), *extra)


def plan_entries(out: Path) -> dict[str, dict]:
    data = json.loads((out / "change_plan.json").read_text())
    return {entry["media_key"]: entry for entry in data["entries"]}


# --- critical safety tests ----------------------------------------------------------------------


def test_scan_without_hot_never_mutates(runtime, mock, tmp_path: Path) -> None:
    result = scan(runtime, tmp_path)
    assert result.exit_code == 0, result.output
    assert mock.write_calls == []
    assert "DRY RUN" in result.output
    assert not (tmp_path / "mutation_journal.jsonl").exists()
    for name in EXPECTED_FILES:
        assert (tmp_path / name).exists(), name


def test_apply_defaults_to_dry_run(runtime, mock, tmp_path: Path) -> None:
    scan(runtime, tmp_path)
    result = invoke(
        runtime,
        "apply",
        "--plan",
        str(tmp_path / "change_plan.json"),
        "--output-dir",
        str(tmp_path),
    )
    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    assert mock.write_calls == []
    summary = json.loads((tmp_path / "apply_summary.json").read_text())
    assert summary["would_apply"] == summary["eligible_corrections"] > 0


def test_rollback_defaults_to_dry_run(runtime, mock, tmp_path: Path) -> None:
    scan(runtime, tmp_path, "--hot")
    writes = len(mock.write_calls)
    assert writes > 0
    result = invoke(
        runtime,
        "rollback",
        "--journal",
        str(tmp_path / "mutation_journal.jsonl"),
        "--output-dir",
        str(tmp_path),
    )
    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    assert len(mock.write_calls) == writes


def test_apply_and_rollback_default_to_files_in_output_dir(runtime, mock, tmp_path: Path) -> None:
    scan(runtime, tmp_path, "--hot", "--max-changes", "1")
    assert len(mock.write_calls) == 1
    applied = invoke(runtime, "apply", "--output-dir", str(tmp_path))
    assert applied.exit_code == 0, applied.output
    assert json.loads((tmp_path / "apply_summary.json").read_text())["would_apply"] > 0
    undone = invoke(runtime, "rollback", "--output-dir", str(tmp_path), "--hot")
    assert undone.exit_code == 0, undone.output
    assert len(mock.write_calls) == 2


@pytest.mark.parametrize(
    ("command", "missing"), [("apply", "change plan"), ("rollback", "journal")]
)
def test_apply_and_rollback_without_files_explain(
    runtime, tmp_path: Path, command, missing
) -> None:
    result = invoke(runtime, command, "--output-dir", str(tmp_path))
    assert result.exit_code == 2
    assert f"no {missing}" in result.output
    assert "scan" in result.output


def test_max_changes_one(runtime, mock, tmp_path: Path) -> None:
    result = scan(
        runtime,
        tmp_path,
        "--hot",
        "--max-changes",
        "1",
        "--include-uncertain",
        "--num-write-workers",
        "4",
    )
    assert result.exit_code == 0, result.output
    assert "HOT MODE" in result.output
    assert len(mock.write_calls) == 1


def test_low_confidence_not_applied_automatically(runtime, mock, tmp_path: Path) -> None:
    scan(runtime, tmp_path, "--hot")
    entries = plan_entries(tmp_path)
    assert entries["low"]["confidence"] == "low"
    assert not entries["low"]["eligible"]
    assert "low" not in {key for key, _, _ in mock.write_calls}


def test_whatsapp_fixed_without_extra_flag(runtime, mock, tmp_path: Path) -> None:
    # The mock's WhatsApp photo is dated by Google after its filename date (e.g. a restored backup).
    scan(runtime, tmp_path, "--hot")
    assert plan_entries(tmp_path)["whatsapp"]["eligible"]
    assert "whatsapp" in {key for key, _, _ in mock.write_calls}


def test_include_whatsapp_flag_is_gone(runtime, mock, tmp_path: Path) -> None:
    result = scan(runtime, tmp_path, "--include-whatsapp")
    assert result.exit_code == 2
    assert not mock.write_calls


def test_outdated_plan_cannot_overwrite(runtime, mock, tmp_path: Path) -> None:
    from google_photos_date_auditor.providers.mock import MockItem
    from tests.conftest import zurich

    scan(runtime, tmp_path)
    item = mock.item("date-off")
    newer = zurich(2026, 11, 26, 9, 0, 0)
    mock.set_item(MockItem(item.media_key, item.filename, newer))
    result = invoke(
        runtime,
        "apply",
        "--plan",
        str(tmp_path / "change_plan.json"),
        "--hot",
        "--output-dir",
        str(tmp_path),
    )
    assert result.exit_code == 0, result.output
    assert mock.item("date-off").capture == newer
    summary = json.loads((tmp_path / "apply_summary.json").read_text())
    assert summary["skipped_breakdown"]["conflict"] == 1


def test_failed_verification_stops_and_exits_nonzero(runtime, mock, tmp_path: Path) -> None:
    scan(runtime, tmp_path)
    mock.ignore_writes = True
    result = invoke(
        runtime,
        "apply",
        "--plan",
        str(tmp_path / "change_plan.json"),
        "--hot",
        "--output-dir",
        str(tmp_path),
    )
    assert result.exit_code == 1
    assert "STOPPED" in result.output
    assert len(mock.write_calls) == 1


# --- workflows ------------------------------------------------------------------------------------


def test_scan_hot_then_rollback_hot_restores(runtime, mock, tmp_path: Path) -> None:
    before = {i.media_key: mock.item(i.media_key).capture for i in sample_items()}
    result = scan(runtime, tmp_path, "--hot")
    assert result.exit_code == 0, result.output
    changed = {key for key, _, _ in mock.write_calls}
    assert changed == {"date-off", "time-off", "archived", "whatsapp"}
    events = [r["event"] for r in read_journal(tmp_path / "mutation_journal.jsonl")]
    assert events.count("applied") == 4
    rescan = scan(runtime, tmp_path / "again")
    assert (
        json.loads((tmp_path / "again" / "summary.json").read_text())["eligible_corrections"] == 0
    )
    assert rescan.exit_code == 0

    result = invoke(
        runtime,
        "rollback",
        "--journal",
        str(tmp_path / "mutation_journal.jsonl"),
        "--hot",
        "--output-dir",
        str(tmp_path),
    )
    assert result.exit_code == 0, result.output
    after = {i.media_key: mock.item(i.media_key).capture for i in sample_items()}
    assert after == before
    assert (tmp_path / "mutation_journal.rollback.jsonl").exists()


def test_scan_reports_content(runtime, tmp_path: Path) -> None:
    scan(runtime, tmp_path)
    with (tmp_path / "all_results.csv").open() as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 10
    assert {r["category"] for r in rows} >= {"MATCH", "DATE_MISMATCH", "UNRECOGNIZED_FILENAME"}
    with (tmp_path / "unchecked.csv").open() as handle:
        unchecked = {r["media_key"] for r in csv.DictReader(handle)}
    assert unchecked == {"unrecognized", "invalid", "hidden"}
    with (tmp_path / "proposed_changes.csv").open() as handle:
        proposed = list(csv.DictReader(handle))
    assert {"original_time", "proposed_time", "eligible", "url"} <= set(proposed[0])
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["total_accessible_images"] == 10
    assert summary["inaccessible_images"] == 1
    assert summary["videos_skipped"] == 1
    assert summary["categories"]["MATCH"] == 1


def test_scan_plan_is_deterministic(runtime, tmp_path: Path) -> None:
    scan(runtime, tmp_path / "1")
    scan(runtime, tmp_path / "2")
    assert (tmp_path / "1" / "change_plan.json").read_bytes() == (
        tmp_path / "2" / "change_plan.json"
    ).read_bytes()


def test_offline_rescan(runtime, mock, tmp_path: Path) -> None:
    scan(runtime, tmp_path)
    reads = mock.read_calls
    result = scan(runtime, tmp_path, "--offline", "--timezone", "UTC")
    assert result.exit_code == 0, result.output
    assert mock.read_calls == reads


def test_offline_hot_is_rejected(runtime, tmp_path: Path) -> None:
    result = scan(runtime, tmp_path, "--offline", "--hot")
    assert result.exit_code == 2
    assert "--offline" in result.output


def test_count(runtime, tmp_path: Path) -> None:
    result = invoke(runtime, "count", "--output-dir", str(tmp_path))
    assert result.exit_code == 0, result.output
    assert "Total accessible images" in result.output
    assert "10" in result.output
    offline = invoke(runtime, "count", "--output-dir", str(tmp_path), "--offline")
    assert offline.exit_code == 0


def test_date_range_and_validation(runtime, tmp_path: Path) -> None:
    result = scan(runtime, tmp_path, "--from-date", "2026-11-20", "--to-date", "2026-11-26")
    assert result.exit_code == 0, result.output
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["total_accessible_images"] == 6
    bad = scan(runtime, tmp_path / "x", "--from-date", "2026-12-01", "--to-date", "2026-11-01")
    assert bad.exit_code == 2


def test_invalid_timezone(runtime, tmp_path: Path) -> None:
    assert scan(runtime, tmp_path, "--timezone", "Nowhere/City").exit_code == 2


def test_apply_rejects_plan_for_other_account(runtime, tmp_path: Path) -> None:
    scan(runtime, tmp_path)
    path = tmp_path / "change_plan.json"
    data = json.loads(path.read_text())
    data["account"] = "someone-else@example.com"
    path.write_text(json.dumps(data))
    result = invoke(runtime, "apply", "--plan", str(path), "--output-dir", str(tmp_path))
    assert result.exit_code == 3


def test_apply_rejects_corrupt_plan(runtime, tmp_path: Path) -> None:
    path = tmp_path / "plan.json"
    path.write_text("{}")
    result = invoke(runtime, "apply", "--plan", str(path), "--output-dir", str(tmp_path))
    assert result.exit_code == 2


def test_authentication_errors_exit_3(tmp_path: Path) -> None:
    def factory(config):
        raise AuthenticationError("not authenticated")

    runtime = Runtime(provider_factory=factory, now=lambda: NOW, progress=False)
    result = scan(runtime, tmp_path)
    assert result.exit_code == 3
    assert "not authenticated" in result.output


def test_auth_stores_and_binds_session(tmp_path: Path) -> None:
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\nsecret-cookie-value\n")
    calls = []

    def verifier(path, index, expected, config):
        calls.append((path, index, expected))
        return "me@example.com"

    runtime = Runtime(auth_verifier=verifier, now=lambda: NOW, progress=False)
    auth_dir = tmp_path / "auth"
    result = invoke(
        runtime,
        "auth",
        "--cookies",
        str(cookies),
        "--auth-dir",
        str(auth_dir),
        "--account-index",
        "1",
        "--expect-account",
        "me@example.com",
    )
    assert result.exit_code == 0, result.output
    assert "me@example.com" in result.output
    assert "secret-cookie-value" not in result.output
    assert calls == [(cookies, 1, "me@example.com")]
    assert (auth_dir / "cookies.txt").read_text() == cookies.read_text()
    assert json.loads((auth_dir / "account.json").read_text())["account_index"] == 1
    logout = invoke(runtime, "auth", "--logout", "--auth-dir", str(auth_dir))
    assert "deleted" in logout.output
    assert not (auth_dir / "cookies.txt").exists()


def test_auth_with_explicit_missing_cookies_file_does_not_read_stdin(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app,
        ["auth", "--cookies", str(tmp_path / "nope.txt"), "--auth-dir", str(tmp_path / "a")],
        obj=Runtime(progress=False),
        input="SID=x\n",
    )
    assert result.exit_code == 2
    assert "no cookies file" in result.output


NETSCAPE = "# Netscape HTTP Cookie File\n.google.com\tTRUE\t/\tTRUE\t\tSID\tremote-secret\n"


def no_local_browser(browser_path, auth_dir):
    raise AssertionError("no local browser window without a desktop")


def test_auth_without_desktop_signs_in_remotely(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cookies.txt").write_text("# Netscape HTTP Cookie File\n")  # never used implicitly
    remote_calls = []

    def remote_login(browser_path, auth_dir, port):
        remote_calls.append((browser_path, auth_dir, port))
        return NETSCAPE

    runtime = Runtime(
        auth_verifier=lambda *args: "me@example.com",
        browser_login=no_local_browser,
        remote_login=remote_login,
        has_display=lambda: False,
        progress=False,
    )
    auth_dir = tmp_path / "auth"
    result = CliRunner().invoke(
        app, ["auth", "--auth-dir", str(auth_dir)], obj=runtime, input="SID=pasted\n"
    )
    assert result.exit_code == 0, result.output
    assert remote_calls == [(None, auth_dir, 3333)]
    assert (auth_dir / "cookies.txt").read_text() == NETSCAPE
    assert "remote-secret" not in result.output
    invoke(runtime, "auth", "--auth-dir", str(auth_dir), "--port", "4444")
    invoke(runtime, "auth", "--auth-dir", str(auth_dir), "--set", "remote_port=5555")
    assert [port for *_, port in remote_calls] == [3333, 4444, 5555]


def test_auth_remote_flag_works_on_a_desktop_too(tmp_path: Path) -> None:
    ports = []
    runtime = Runtime(
        auth_verifier=lambda *args: "me@example.com",
        browser_login=no_local_browser,
        remote_login=lambda browser_path, auth_dir, port: ports.append(port) or NETSCAPE,
        has_display=lambda: True,
        progress=False,
    )
    result = invoke(runtime, "auth", "--remote", "--auth-dir", str(tmp_path / "a"))
    assert result.exit_code == 0, result.output
    assert ports == [3333]


def test_auth_remote_failure_is_an_auth_error_and_stores_nothing(tmp_path: Path) -> None:
    from google_photos_date_auditor.providers.browser_login import BrowserLoginError

    def remote_login(browser_path, auth_dir, port):
        raise BrowserLoginError("needs Xvfb and x11vnc here; install with 'sudo apt install'")

    verified = []
    runtime = Runtime(
        auth_verifier=lambda *a: verified.append(a) or "x",
        remote_login=remote_login,
        has_display=lambda: False,
        progress=False,
    )
    result = invoke(runtime, "auth", "--auth-dir", str(tmp_path / "auth"))
    assert result.exit_code == 3
    assert "sudo apt install" in result.output
    assert verified == []
    assert not (tmp_path / "auth" / "cookies.txt").exists()


def test_auth_remote_and_cookies_are_exclusive(tmp_path: Path) -> None:
    cookies = tmp_path / "c.txt"
    cookies.write_text(NETSCAPE)
    result = invoke(Runtime(progress=False), "auth", "--remote", "--cookies", str(cookies))
    assert result.exit_code == 2
    assert "--remote" in result.output


def test_remote_sign_in_walks_the_person_through_every_step(tmp_path: Path, monkeypatch) -> None:
    import google_photos_date_auditor.cli as cli

    monkeypatch.setenv("SSH_CONNECTION", "10.1.2.3 51000 10.0.0.5 2222")
    monkeypatch.setattr(cli, "find_browser", lambda path: Path("/usr/bin/chromium"))
    monkeypatch.setattr(cli, "find_remote_tools", lambda: "tools")
    monkeypatch.setattr(cli.getpass, "getuser", lambda: "abl")
    seen = {}

    def sign_in_remotely(browser, profile, workdir, *, port, on_ready, on_connect, tools):
        seen.update(port=port, tools=tools, workdir=workdir)
        on_ready(f"http://localhost:{port}/?token=one-time-token")
        on_connect()
        return NETSCAPE

    monkeypatch.setattr(cli, "sign_in_remotely", sign_in_remotely)
    runtime = Runtime(
        auth_verifier=lambda *args: "me@example.com", has_display=lambda: False, progress=False
    )
    auth_dir = tmp_path / "auth"
    result = invoke(runtime, "auth", "--auth-dir", str(auth_dir), "--port", "3456")
    assert result.exit_code == 0, result.output
    out = result.output
    steps = [out.index(f"Step {n} of 3") for n in (1, 2, 3)]
    assert steps == sorted(steps)
    assert "ssh -N -L 3456:localhost:3456 -p 2222 abl@10.0.0.5" in out
    assert "http://localhost:3456/?token=one-time-token" in out
    assert "Done" in out and "connected" in out
    assert out.index("connected") > steps[2]
    assert "Authenticated as me@example.com" in out
    assert seen == {"port": 3456, "tools": "tools", "workdir": auth_dir / "remote"}


def test_mock_provider_from_config(tmp_path: Path) -> None:
    library = Path(__file__).parents[2] / "examples" / "mock_library.json"
    copy = tmp_path / "library.json"
    copy.write_text(library.read_text())
    runtime = Runtime(now=lambda: NOW, progress=False)
    out = tmp_path / "out"
    args = ["--set", "provider=mock", "--set", f"mock_library={copy}", "--output-dir", str(out)]
    result = invoke(
        runtime, "scan", "--hot", "--max-changes", "1", "--timezone", "Europe/Zurich", *args
    )
    assert result.exit_code == 0, result.output
    assert json.loads((out / "summary.json").read_text())["applied_corrections"] == 1
    rollback = invoke(
        runtime, "rollback", "--journal", str(out / "mutation_journal.jsonl"), "--hot", *args
    )
    assert rollback.exit_code == 0, rollback.output
    assert json.loads(copy.read_text()) == json.loads(library.read_text())


def test_help_for_every_command() -> None:
    runner = CliRunner()
    for command in ("auth", "count", "scan", "apply", "rollback"):
        result = runner.invoke(app, [command, "--help"])
        assert result.exit_code == 0
        assert "--" in result.output
    assert "--hot" in runner.invoke(app, ["scan", "--help"]).output


def test_version() -> None:
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip()


@pytest.mark.skipif(not hasattr(__import__("os"), "geteuid"), reason="POSIX permissions only")
def test_private_outputs_are_owner_only(runtime, tmp_path: Path) -> None:
    scan(runtime, tmp_path, "--hot")
    for name in [*EXPECTED_FILES, "mutation_journal.jsonl"]:
        assert (tmp_path / name).stat().st_mode & 0o077 == 0, name


def test_auth_signs_in_with_browser_by_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cookies.txt").write_text("# Netscape HTTP Cookie File\n")  # ignored
    netscape = "# Netscape HTTP Cookie File\n.google.com\tTRUE\t/\tTRUE\t\tSID\tbrowser-secret\n"
    logins, seen = [], []

    def browser_login(browser_path, auth_dir):
        logins.append((browser_path, auth_dir))
        return netscape

    def verifier(path, index, expected, config):
        seen.append(path.read_text())
        return "me@example.com"

    auth_dir = tmp_path / "auth"
    runtime = Runtime(
        auth_verifier=verifier,
        browser_login=browser_login,
        has_display=lambda: True,
        progress=False,
    )
    result = invoke(runtime, "auth", "--browser-path", "/opt/chrome", "--auth-dir", str(auth_dir))
    assert result.exit_code == 0, result.output
    assert logins == [(Path("/opt/chrome"), auth_dir)]
    assert seen == [netscape]
    assert (auth_dir / "cookies.txt").read_text() == netscape
    assert "browser-secret" not in result.output
    assert sorted(p.name for p in auth_dir.iterdir()) == ["account.json", "cookies.txt"]


def test_auth_browser_failure_is_an_auth_error(tmp_path: Path) -> None:
    from google_photos_date_auditor.providers.browser_login import BrowserLoginError

    def browser_login(browser_path, auth_dir):
        raise BrowserLoginError("the browser was closed before you signed in")

    result = invoke(
        Runtime(browser_login=browser_login, has_display=lambda: True, progress=False),
        "auth",
        "--auth-dir",
        str(tmp_path / "auth"),
    )
    assert result.exit_code == 3
    assert "closed before you signed in" in result.output


def test_ssh_sessions_use_remote_sign_in_even_with_x_forwarding(monkeypatch) -> None:
    from google_photos_date_auditor.cli import _has_display

    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("DISPLAY", "localhost:10.0")  # ssh -X / -Y
    monkeypatch.setenv("SSH_CONNECTION", "10.1.2.3 51000 10.0.0.5 22")
    assert not _has_display()
    monkeypatch.delenv("SSH_CONNECTION")
    assert _has_display()
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert not _has_display()


def test_remote_sign_in_keeps_its_files_where_a_snap_browser_can_read_them(
    tmp_path: Path, monkeypatch
) -> None:
    import google_photos_date_auditor.cli as cli

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    snap = Path("/snap/bin/chromium")
    monkeypatch.setattr(Path, "resolve", lambda self: Path("/snap/chromium/3000/usr/lib/chromium"))
    common = tmp_path / "snap" / "chromium" / "common"
    assert cli.remote_workdir_for(snap, tmp_path / "auth") == common / "gpda-remote"
    monkeypatch.undo()
    assert cli.remote_workdir_for(Path("/usr/bin/google-chrome"), tmp_path / "auth") == (
        tmp_path / "auth" / "remote"
    )


def test_review_pages_through_the_last_audit_offline(runtime, mock, tmp_path: Path) -> None:
    scan(runtime, tmp_path)
    offline = Runtime(provider_factory=no_network, now=lambda: NOW, progress=False)
    result = invoke(offline, "review", "--output-dir", str(tmp_path))
    assert result.exit_code == 0, result.output
    assert "mismatches from the last audit, newest first" in result.output
    assert "photo IMG_20261127_101500.jpg (DATE_MISMATCH)" in result.output
    assert "will be applied by 'fix'" in result.output
    assert "\x1b[" not in result.output  # no colours when not on a terminal
    eligible = invoke(offline, "review", "--output-dir", str(tmp_path), "--show", "eligible")
    assert "not applied" not in eligible.output and "no fix proposed" not in eligible.output
    sample = invoke(
        offline, "review", "--output-dir", str(tmp_path), "--sample", "2", "--seed", "1"
    )
    assert sample.output.count("\nphoto ") == 2
    assert (
        sample.output
        == invoke(
            offline, "review", "--output-dir", str(tmp_path), "--sample", "2", "--seed", "1"
        ).output
    )
    largest = invoke(offline, "review", "--output-dir", str(tmp_path), "--sort", "difference")
    assert "largest difference first" in largest.output
    assert mock.write_calls == []


def no_network(config):
    raise AssertionError("review must not contact Google Photos")


def test_review_errors(runtime, tmp_path: Path) -> None:
    missing = invoke(runtime, "review", "--output-dir", str(tmp_path))
    assert missing.exit_code == 2 and "run 'audit'" in missing.output
    scan(runtime, tmp_path)
    bogus = invoke(runtime, "review", "--output-dir", str(tmp_path), "--category", "bogus")
    assert bogus.exit_code == 2 and "unknown category 'BOGUS'" in bogus.output


def test_stats_plots_the_last_audit_offline(runtime, mock, tmp_path: Path) -> None:
    scan(runtime, tmp_path)
    offline = Runtime(provider_factory=no_network, now=lambda: NOW, progress=False)
    result = invoke(offline, "stats", "--output-dir", str(tmp_path))
    assert result.exit_code == 0, result.output
    assert "Off by: Google time minus filename time" in result.output
    assert ("─" in result.output and "█" in result.output) or "#" in result.output
    eligible = invoke(offline, "stats", "--output-dir", str(tmp_path), "--show", "eligible")
    assert eligible.exit_code == 0, eligible.output
    assert invoke(offline, "stats", "--output-dir", str(tmp_path / "none")).exit_code == 2
    assert mock.write_calls == []


def test_stats_and_review_by_prefix(runtime, tmp_path: Path) -> None:
    scan(runtime, tmp_path)
    out = str(tmp_path)
    stats = invoke(runtime, "stats", "--output-dir", out)
    assert "By filename prefix" in stats.output and "── IMG" not in stats.output
    split = invoke(runtime, "stats", "--output-dir", out, "--by-prefix")
    assert split.exit_code == 0, split.output
    assert "── IMG (" in split.output
    only = invoke(runtime, "review", "--output-dir", out, "--prefix", "pxl_", "--no-pager")
    assert only.exit_code == 0, only.output
    photos = [line for line in only.output.splitlines() if line.startswith("photo ")]
    assert photos and all(line.startswith("photo PXL_") for line in photos)
    pxl = invoke(runtime, "stats", "--output-dir", out, "--prefix", "PXL")
    assert "By filename prefix" in pxl.output and "IMG_" not in pxl.output


def test_stats_review_and_apply_take_a_category_argument(runtime, mock, tmp_path: Path) -> None:
    scan(runtime, tmp_path)
    out = str(tmp_path)
    review = invoke(runtime, "review", "date-mismatch", "--output-dir", out, "--no-pager")
    assert review.exit_code == 0, review.output
    photos = [line for line in review.output.splitlines() if line.startswith("photo ")]
    assert photos and all(line.endswith("(DATE_MISMATCH)") for line in photos)
    assert "mismatches from the last audit (date-mismatch only)" in review.output
    stats = invoke(runtime, "stats", "time-mismatch", "--output-dir", out)
    assert stats.exit_code == 0, stats.output
    assert "(time-mismatch only)" in stats.output
    assert "PXL" in stats.output and "IMG" not in stats.output
    both = invoke(runtime, "stats", "date-and-time-mismatch", "--output-dir", out)
    assert both.exit_code == 0, both.output
    assert "No comparable differences" in both.output
    bogus = invoke(runtime, "stats", "dates", "--output-dir", out)
    assert bogus.exit_code == 2 and "date-mismatch" in bogus.output


def test_apply_with_a_category_writes_only_that_category(runtime, mock, tmp_path: Path) -> None:
    scan(runtime, tmp_path)
    entries = plan_entries(tmp_path).values()
    dates = {e["media_key"] for e in entries if e["eligible"] and e["category"] == "DATE_MISMATCH"}
    others = {e["media_key"] for e in entries if e["eligible"]} - dates
    assert dates and others
    dry = invoke(runtime, "apply", "date-mismatch", "--output-dir", str(tmp_path))
    assert dry.exit_code == 0, dry.output
    summary = json.loads((tmp_path / "apply_summary.json").read_text())
    assert summary["eligible_corrections"] == summary["would_apply"] == len(dates)
    assert f"{len(dates)} of {len(dates) + len(others)} eligible fixes" in dry.output
    hot = invoke(runtime, "apply", "date-mismatch", "--hot", "--output-dir", str(tmp_path))
    assert hot.exit_code == 0, hot.output
    assert {call[0] for call in mock.write_calls} == dates


# --- default zone for photos without a location ------------------------------------------------


class Asker:
    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.questions: list[tuple[str, str | None]] = []

    def __call__(self, question: str, suggestion: str | None) -> str:
        self.questions.append((question, suggestion))
        return self.answer


def zone_runtime(mock, asker=None, interactive=True) -> Runtime:
    return Runtime(
        provider_factory=lambda config: mock,
        now=lambda: NOW,
        progress=False,
        interactive=lambda: interactive,
        ask_timezone=asker or Asker("Europe/Zurich"),
        machine_zone=lambda: "Asia/Tokyo",
    )


def test_scan_asks_once_for_the_zone_of_photos_without_a_location(mock, tmp_path: Path) -> None:
    asker = Asker("America/New_York")
    result = scan(zone_runtime(mock, asker), tmp_path)
    assert result.exit_code == 0, result.output
    assert len(asker.questions) == 1
    question, suggestion = asker.questions[0]
    assert suggestion == "Asia/Tokyo"  # this machine's zone
    assert "have no location" in question
    assert json.loads((tmp_path / "summary.json").read_text())["timezone"] == "America/New_York"
    plan = json.loads((tmp_path / "change_plan.json").read_text())
    assert plan["settings"]["timezone"] == "America/New_York"
    rows = list(csv.DictReader((tmp_path / "all_results.csv").open()))
    local = [r for r in rows if r["filename"] == "IMG_20261127_101500.jpg"][0]
    assert "America/New_York, default" in local["timezone_assumption"]


def test_scan_with_timezone_flag_does_not_ask(mock, tmp_path: Path) -> None:
    asker = Asker("America/New_York")
    result = scan(zone_runtime(mock, asker), tmp_path, "--timezone", "Europe/Zurich")
    assert result.exit_code == 0, result.output
    assert asker.questions == []


def test_scan_does_not_ask_when_every_photo_has_a_location(tmp_path: Path) -> None:
    from dataclasses import replace

    located = [replace(i, coordinates=(47.37, 8.54)) for i in sample_items()]
    asker = Asker("America/New_York")
    runtime = zone_runtime(MockPhotosProvider(located, page_size=3), asker)
    result = scan(runtime, tmp_path)
    assert result.exit_code == 0, result.output
    assert asker.questions == []
    rows = list(csv.DictReader((tmp_path / "all_results.csv").open()))
    local = [r for r in rows if r["filename"] == "IMG_20261128_142341.jpg"][0]
    assert local["category"] == "MATCH"
    assert "Europe/Zurich, from the photo's location" in local["timezone_assumption"]


def test_scan_without_a_terminal_stops_instead_of_guessing(mock, tmp_path: Path) -> None:
    asker = Asker("America/New_York")
    result = scan(zone_runtime(mock, asker, interactive=False), tmp_path)
    assert result.exit_code == 2
    assert asker.questions == []
    assert "--timezone" in result.output and "Asia/Tokyo" in result.output
    assert not (tmp_path / "change_plan.json").exists()


def test_scan_date_range_asks_up_front_and_reuses_the_answer(mock, tmp_path: Path) -> None:
    asker = Asker("Europe/Zurich")
    result = scan(zone_runtime(mock, asker), tmp_path, "--from-date", "2026-11-20")
    assert result.exit_code == 0, result.output
    assert len(asker.questions) == 1
    assert "--from-date" in asker.questions[0][0]
