# google-photos-date-auditor

Audit dates on google photos

Uses [uv](https://docs.astral.sh/uv/) for the environment and [just](https://just.systems/) as the
command runner.

## Prerequisites

Install once on your machine:

1. uv: see the [installation guide](https://docs.astral.sh/uv/getting-started/installation/).
2. just: `uv tool install rust-just` (or `brew install just`, or your package manager).

## Quick start

Run from the repository root:

1. `cp .env.example .env` and fill in the secrets. Create the GitLab token with only the
   `read_api` scope, so agents can read issues through the GitLab REST API but not change them.
   Set `GITLAB_HOST` to a GitLab hostname without `https://` (for example, `gitlab.com`),
   or to an HTTPS group URL (for example, `https://gitlab.csem.ch/div-r/ferag`). A group URL
   scopes issue discovery to that group and its subgroups by default; its origin supplies the API
   host. A hostname alone does not set a default group.
2. `just setup` creates `.venv/` with Python and all dev tools, and writes `uv.lock` (commit it).
3. `just check` runs formatting, lint, type and test checks. Success ends with a line like `2 passed`.

Run `just` alone to list all commands.

## Layout

- `src/google_photos_date_auditor/`: package code
- `tests/`: pytest tests
- `justfile`: all project commands
- `AGENTS.md`: instructions for coding agents (`CLAUDE.md` imports it)
- `.copier-answers.yml`: template version and answers; do not edit by hand

## Template updates

This project was generated from a Copier template. To pull in template changes, commit your work,
then run `just update-template` and review the resulting diff. Resolve any conflicts like a merge.
