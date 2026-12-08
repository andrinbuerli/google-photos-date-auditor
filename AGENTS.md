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
