# CLI checks

Verifiable from source or `--help`. `(run)` and `(handoff)` rows execute only
for a tool created in this session or when the user authorizes it. One question
sets the tier (see `SKILL.md`): I = internal, S = shared, P = published. A rule
outside the tool's tier is not a finding.

## Interface matrix

| Check | Tier | Expected |
| --- | --- | --- |
| `-h`, `--help`; each subcommand `-h` | I S P | exit 0, usage on stdout; one-line `help=` in parent, same string as `description=` when both are set; imperative, lowercase, no period |
| unknown flag, abbreviated flag, or unknown subcommand (run) | I S P | exit 2, usage on stderr; abbreviations rejected |
| `--version` | S P | string, exit 0. `I`: optional, and only if derived (`git describe`) — never hand-maintained |
| help length | I S P | one screen, one runnable example; no usage block in module docstring |
| every flag has a long form; `-f`, `--flag`, `--flag=value`, `--` | I S P | yes; a flag with a default states it as `(default: X)`, with units |
| subcommand naming; hidden commands | I S P | one scheme, kebab-case; none hidden; one noun per concept across help, errors, docs |
| required args | I S P | visible in help; none on the common path |
| config precedence | S P | flags > env > project > user > defaults, documented. `I`: flags + one env var |
| rename or repurpose a flag | P | alias + deprecation, never two meanings. `I`: rename, grep the callers |
| success / failure / usage (run) | I S P | 0 / 1 / 2 only |
| SIGINT (handoff) | I S P | 130, cleanup done, no traceback except `--debug`, terminal restored, second press force-quits |
| error path returning 0 | I S P | none |
| data vs messaging | I S P | data stdout only; logs, progress, prompts, errors stderr |
| `--json` | S P | present when a program consumes output, one document on stdout. `I`: only if consumed |
| JSON errors | S P | JSON on stderr plus nonzero exit |
| colour | I S P (if it emits colour) | per emitting stream: off when piped, `NO_COLOR` present non-empty, `TERM=dumb`, `--plain`, `--json`; never in file logs; words/glyphs carry meaning, colour only reinforces the status token (green/yellow/red) and bold headings; basic ANSI on user palette, no fixed hex, no dim essential text; piped stdout (run): no ANSI, spinner, or truncation surprises, no traceback on closed reader (`tool list \| head -1`) |
| spacing / blocks | I S P | 1 blank line between blocks, none between rows or after a heading; detail indented 2 spaces; align columns with spaces, no tabs; wrap at terminal width (80 fallback); never truncate ids, paths, or commands; file logs plain and structured (timestamp/level), terminal is the curated view |
| prompt text / accepted answers | I S P | `[y/N]`, Enter aborts, `y` and `yes`; a value prompt shows its default (`Name [alice]:`) and Enter takes it, no prose in the prompt; the prompt default equals the `--help` default |
| stdin not a TTY (run) | I S P | no prompt; exit 2 with the re-run line; EOF handled |
| delegated child that may prompt | I S P | documented non-interactive mode, or TTY-inherited stdio while wrapper waits/reaps; PTY relay only via maintained tool when capture/logging required; auto-answer (`expect`) last resort with per-prompt timeout and fail/handoff on surprise; never inherited prompts contaminating `--json`; no TTY timeout unless per-operation policy |
| non-interactive override | I S P | `--yes` is the documented path; an env var is a CI convenience only |
| `--no-input` | S P | fails instead of prompting |
| error shape, prefix, concrete paths | I S P | what failed, why, how to fix; `error:`/`warning:` |
| stack traces | S P | only behind `--debug` |
| mutating verb; destructive confirmation; `--dry-run` | I S P | explicit verb; the confirmation names the target and what is lost; confirm or `--yes`, refuse without TTY; real code path, zero writes |
| rerun / concurrent run | I S P | sequential second run is a no-op, not an error; a concurrent run of a mutator exits 1 naming the holder; read-only subcommands never block |
| secrets | I S P | never in argv; never prompted with a default, never echoed; see the repo’s secrets policy, if one exists |
| state paths | I S P | `$XDG_STATE_HOME` honoured when set |
| completion, man page, feedback URL, license | P | present |
| telemetry | P | consent required |

## Privilege

| Check | Tier | Expected |
| --- | --- | --- |
| `--help`/`--version` on a root-only tool (run) | I S P | exit 0, stdout; the privilege check runs after parsing, in the handler |
| declares elevation | I S P | purely informational commands reading no protected state require no elevation; read-only does not imply unprivileged; `(sudo)` in the subcommand's one-line help, or one top-level line when it applies to all but a named exception; never in the synopsis; examples show what the user types (no `sudo` prefix if the tool escalates itself) |
| missing privilege (run) | I S P | exit 1, stderr, exact re-run line with `sudo`; not 2 |
| password / no tty (self-escalating) | I S P | the tool never reads it: plain `sudo` (tty) or `sudo -n` (fails fast, prints the re-run line); never `-S`, argv, or env |
| root-written artifacts | I S P | `chown SUDO_UID:SUDO_GID`; resolve user paths before escalating |
| escalation choice | S P | group, capability, or polkit before root; document which |

## Severity by tier

- Report the tier first; a rule outside it is not a finding.
- `P`-only omissions on a `published` tool are MEDIUM; at `I` they are absent.
- CRITICAL keeps its bar at every tier, as defined in `SKILL.md`.

## Hand-off probes (operator runs; read-only probes may share one scratch script + `.txt`)

```text
tool --help; tool <sub> -h; tool --version; tool nope
tool list | head -1
tool list > /dev/null
tool mutate < /dev/null
echo $?
```
