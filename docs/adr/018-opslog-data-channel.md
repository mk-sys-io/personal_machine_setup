# opslog owns stdout for data rows

- Status: Accepted (2026-12-07) · Supersedes: none · Source: netmgr output-routing review

## Decision

`lib/helpers/opslog.py` gains `data(msg, *args)`: print the line to stdout, write the same record to the file handler, and drop it from the terminal handler via a `_DataFilter`. `summary()` uses it instead of `print()+info()`. Tools route answers (tables, listings, per-item results, dry-run previews) through `data()`, narration through the `info()` family, and machine payloads (`--json`, `RESULT {json}`) through `print`/`typer.echo` at the CLI boundary.

## Why

netmgr sent report rows through `info()`, whose terminal sink is stderr with a `·` prefix, so `stats | sort` and `$(lookup ...)` returned nothing. Bare `print()` fixed the pipe but lost the file record and the sink scrubber, and contradicted the "never `print()`" rule.

Rejected: stderr-only data — breaks pipes; a `data` log level — formatter and floor still apply; doc-only rule — loses the audit trail, leaves per-call judgement; hand-rolled `print()+info()` — double-prints at INFO floors.

Revisit only if: a tool needs data on stderr, or opslog grows a second data mode.

## Consequences

Good: pipes work; answers stay in the log; one idiom; `summary()` stops double-printing under `--verbose`; a bare `print()` is greppable again.

Bad (accepted cost): opslog now has two mental models, not one; `--quiet` does not suppress `data()`; the stdout half is scrubbed by `data()` itself rather than the handler filter.
