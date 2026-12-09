# Load secrets (GITLAB_TOKEN, WANDB_API_KEY, ...) from .env into every recipe
set dotenv-load

# Show available recipes when running plain `just`
default:
    @just --list

# Install or update the environment from uv.lock
setup:
    uv sync

# Auto-format and apply safe lint fixes
fix:
    uv run ruff format .
    uv run ruff check --fix .

# Check formatting and lint without changing files
lint:
    uv run ruff format --check .
    uv run ruff check .

# Type check
types:
    uv run pyright

# Run tests; extra arguments go to pytest, e.g. `just test -k greet`
test *args:
    uv run pytest -q {{args}}

# Run tests with coverage; fails below 90% (parsing, comparison, planning, mutation safety)
cov:
    uv run pytest -q --cov --cov-report=term --cov-fail-under=90

# Run all checks; must pass before a change is done
check: lint types test

# Run the CLI from the checkout, e.g. `just run scan --num-workers 16` (DRY RUN unless --hot)
run *args:
    uv run google-photos-date-auditor {{args}}

# Offline demo against examples/mock_library.json (copied to /tmp-like scratch; never touches Google)
demo:
    #!/usr/bin/env bash
    set -euo pipefail
    dir="$(mktemp -d)"
    cp examples/mock_library.json "$dir/library.json"
    cd "$dir"
    uv run --project "{{justfile_directory()}}" google-photos-date-auditor scan \
        --timezone Europe/Zurich --set provider=mock --set mock_library=library.json
    echo "Demo output in $dir/photo_audit"

# Offline interactive shell against a copy of examples/mock_library.json (never touches Google)
demo-shell:
    #!/usr/bin/env bash
    set -euo pipefail
    dir="$(mktemp -d)"
    cp examples/mock_library.json "$dir/library.json"
    cd "$dir"
    uv run --project "{{justfile_directory()}}" google-photos-date-auditor shell \
        --set provider=mock --set mock_library=library.json
    echo "Demo output in $dir/photo_audit"

# Read-only checks against your real library (needs `auth` first); never modifies anything
live-test:
    GPDA_LIVE_TESTS=1 uv run pytest -q -m live tests/integration/test_live_google_photos.py

# Install the CLI as a uv tool from this checkout
install:
    uv tool install --reinstall .

# Merge the latest Copier template changes into this project (needs a clean git tree)
update-template:
    uvx copier update

# Regenerate the README's terminal screenshots (docs/images/*.svg) from the offline demo
readme-screenshots:
    uv run python scripts/readme_screenshots.py
