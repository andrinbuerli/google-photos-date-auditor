# AGENTS.md

## Commands

- Environment: `uv sync` (use `uv add <pkg>` for dependencies; never `pip install`)
- Auto-fix formatting and lint: `just fix`
- All checks: `just check` (must pass before you report a change as done)

## Tech Stack

- We manage configuration using hydra, never write your own configuration management system. All the configs are under the `configs` directory.
- We use wandb for experiment tracking and logging.

## Rules

- Add new entrypoints as justfile recipes with comments above them explaining their purpose.
- Follow test driven development (TDD) principles: Write a failing test first, run it, then implement.
- You should make commits as you work, keeping them small and focused.
- Only make merge requests (MRs) when you are prompted to do so.
- CI must pass; nobody pushes directly to `main`. If you are prompted to work on main, push back on the developer.
- Public functions and classes need docstrings that state contracts, units and errors, not the name restated.
- Raise clear errors instead of silently falling back to defaults.
- Do not add `noqa` or `type: ignore` without a comment explaining why.

## Project notes

- Entry point: `google-photos-date-auditor` (`src/google_photos_date_auditor/cli.py`); try it offline with `just demo`.
- Without a command in a terminal it starts the interactive shell (`shell.py`, `just demo-shell`): it signs in first if needed, then dispatches each typed line to the normal commands, and asks for `yes` before any `--hot` command.
- `auth` signs in through a local browser window, or, without a desktop (or with `--remote`), through Chrome on an Xvfb display shown via the bundled noVNC page on 127.0.0.1 (`providers/remote_login.py`); `--cookies PATH` imports a file. Never fall back to pasting cookies. Keep remote sign-in's protections: loopback-only server with Host check, per-sign-in token for the VNC socket and Done, an X cookie for the display, `x11vnc -inetd` over a socket pair (no VNC port), and full cleanup. The sign-in link (it holds the token) is printed to the terminal only, never logged.
- `remote_viewer/novnc/` is vendored noVNC, kept byte-identical to upstream (see its README).
- Configuration: Hydra composes `src/google_photos_date_auditor/configs/config.yaml` (packaged so `uv tool install` works); CLI flags override it, `--set key=value` passes Hydra overrides. Never add a config key that enables HOT mode: only the `--hot` flag may.
- wandb is deliberately not used here: photo metadata must never leave the machine except to Google Photos itself.
- Safety invariants (each has explicit tests; keep them green):
  - no remote write without `--hot` (dry runs go through `ReadOnlyProvider`);
  - `--max-changes` is enforced atomically in `executor._Budget`;
  - remote value and filename are re-checked against the plan before every write;
  - the journal `intent` is fsynced before every write, and every write is verified by re-reading;
  - write errors and failed verifications stop further writes by default.
- Google Photos access goes only through `providers/` (gpwc pinned to a commit; see `docs/provider-evaluation.md`). Tests never touch the network; live tests are opt-in (`GPDA_LIVE_TESTS=1`) and read-only.
- Never log or print cookies, session tokens or HTTP URLs; keep `urllib3`/`requests`/`gpwc` loggers at WARNING.
