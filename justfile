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

# Run all checks; must pass before a change is done
check: lint types test

# Merge the latest Copier template changes into this project (needs a clean git tree)
update-template:
    uvx copier update
