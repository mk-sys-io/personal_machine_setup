---
name: python-lint
description: Load before editing or reviewing .py, .pyi, or .ipynb files, and whenever a Python lint, type, or format error appears.
---

# Python lint / format / typecheck ladder

House ladder — if the repo standardizes on other Python tooling, follow the repo’s instead.

Mutating (apply fixes):

1. `ruff check --fix <paths>`
2. `ruff format <paths>`
3. `basedpyright <paths>` (no autofix)

Check-only:

1. `ruff check <paths>`
2. `ruff format --check <paths>`
3. `basedpyright <paths>`
On demand (repo-wide dead code): `uvx --quiet vulture --min-confidence 100 .` (exit 3 = findings)

## How to read diagnostics

- ruff: errors block; `--fix` applies safe fixes only; unsafe fixes need `--fix --unsafe-fixes` + review.
- basedpyright: errors block; warnings advisory (fix or note the trade-off). If a `pyrightconfig.json` exists, check its mode (e.g. `standard`; this repo uses `standard`) — with no config it falls back to `recommended`; run from the config’s directory so it applies.
- Import sorting comes from the `I` rules in step 1.

## Gotchas

- If the repo has a commit hook, check what it runs on staged files and when (config/deps conditions may make it skip); editor-on-save behaviour varies likewise — do not assume either runs this ladder, so this skill remains the manual/agent gate.
- On this machine, Ruff config is machine-wide (`~/.config/ruff/pyproject.toml`, deployed from this repo’s `dev/ruff/`); a repo-local config overrides it. Elsewhere, follow the repo’s config if present.

## Non-negotiables

- No `Any`/`cast` laundering; no bare `# type: ignore`; no broad `# ruff: noqa` without a code + reason.
- House rule: never edit ruff/pyright config or lower thresholds to pass.
- Never delete or skip tests.
- If a fix changes runtime behaviour, stop and explain.
