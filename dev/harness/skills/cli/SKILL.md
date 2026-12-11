---
name: cli
description: Load before creating, changing, or auditing a command-line tool's interface — Python or bash — including subcommands, flags, prompts, help text, exit codes, output streams, color, spacing. Not for modules driven by an installer/harness, internal changes that leave the interface untouched, one-time/throwaway/scratch scripts whose interface need not survive one run, scratch diagnostics, or ad-hoc commands not reused and not consumed by another program.
---

# cli

## Build

- Write the `--help` text first: subcommands, every flag, one runnable example. Hard to write ⇒ wrong grammar.
- ≥2 actions on one noun ⇒ subcommands. Otherwise flags. One grammar only, kebab-case.
- Defaults cover the common path; no required flag for it.
- Mutating verbs are explicit (`apply`, `destroy`); default is read-only, or `--dry-run` that runs the real path. A mutator takes one exclusive `flock` on shared state before its first read-modify-write, after any self-elevation, and holds it until exit; a concurrent run exits 1 naming the holder. Read-only subcommands never lock.
- Delegating to a prompting child: prefer its documented non-interactive mode; otherwise at a TTY inherit stdio — never capture/pipe — with no timeout by default. A timeout kills the child, so any bound is per-operation policy.
- Terminal presentation reinforces words, never replaces them: color only the status token (green/yellow/red, basic ANSI on the user palette — no fixed hex, no dim essential text), bold headings; off per emitting stream when piped, `NO_COLOR` non-empty, `TERM=dumb`, `--plain`, or `--json`, and never in file logs; 1 blank line between blocks, none between rows, 2-space indent, wrap at terminal width (80 fallback).
- Start from `references/cli.py` (stdlib argparse) or `references/cli.sh`; do not hand-roll a parser. Lint: the repo’s Python lint tooling / `shellcheck`.
- Click/Typer only where the codebase already uses it or the tool is packaged with the dependency declared; never in installers, bootstrap, or recovery paths.

## Audience

- One question sets the tier — does anything you don't control run it? `internal` (default; run by hand, by you) → `shared` (cron, systemd, a script or another person consumes it) → `published` (someone else installs it, or its output is a contract). Promote at the first uncontrolled consumer.
- Modules driven by an installer/harness are not CLIs: their exit-code contract is the harness’s own — follow its documentation.

## Audit

- Read source and `--help` only. Run a command only if it is a tool created in this session, or the user authorized it. Otherwise report it unassessed and print the command or prepare a read-only one-time scratch script.
- State the tier, then check only the rules that apply at it. Never skip an applicable check — the absence may be the finding. On a legacy tool the report is the remediation backlog: fix order, tier-correct.
- Report before changing anything. Interface only: no internal refactors; no flag rename without an alias plus a deprecation line (published only).
- One finding per root cause, ordered by severity:
  `[CRITICAL|HIGH|MEDIUM|LOW] title` · `Where: file:line` · `Evidence:` · `Fix:`
- CRITICAL: destroys data without confirmation · exits 0 after an error · hangs on closed stdin · `--json` emits non-JSON on stdout.
- Hand-off: keep `unassessed (operator-only | needs tty | needs sudo | needs device)`. Prefer a one-time read-only scratch script in `mktemp` under `${TMPDIR:-/tmp}` (or harness scratch; not project tree): no CLI flags, no embedded `sudo`, `umask 077`, no secrets, operator reviews then runs once, writes sibling `.txt` with commands, stdout/stderr, exit codes, output path; raw `<cmd>` fallback; `unassessed` until output is read; no mutation; `/tmp` cleanup isn't portable. A prompt cannot be verified here (`isatty` is false); check the guard in code, hand the interactive test off.

## Non-negotiables

Universal at every CLI tier:

- `[y/N]`, Enter aborts, accept `y|yes`; never require typing `yes`.
- `--yes` skips confirmation; `--force` overrides a safety refusal. Never aliases.
- No prompt when stdin is not a TTY or when `--json`; exit 2 and print the exact re-run line.
- stdout = data only; stderr = logs, progress, prompts, errors. `--json` ⇒ one document on stdout.
- 0 ok · 1 operational failure · 2 usage · 130 SIGINT. Never 0 after an error.
- Every flag has a long form; `-h`/`--help` always; `--version`, if present, is parse-only: exit 0 unprivileged, even for a root-only tool; `--version`/`--json` are not universal.

Tiered rules: `references/conventions.md` · language mechanics: `references/mechanics.md`.
