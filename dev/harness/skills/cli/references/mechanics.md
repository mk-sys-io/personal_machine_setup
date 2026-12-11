# Language mechanics

The interface rules are in `conventions.md`; only the mechanisms differ.

| Concern | Python | bash |
| --- | --- | --- |
| non-TTY guard | `sys.stdin.isatty()` | `[ -t 0 ]` |
| parser | `argparse` (default); Click/Typer per `SKILL.md`; `parents=[common]`; `metavar=` on subparsers; `allow_abbrev=False` on the main parser and every `add_parser` (it does not inherit) | `while [ $# -gt 0 ]; do case $1 in …` (long flags); `getopts` short-only |
| exit | `return int` from `main`, `sys.exit(main())`; `typer.Exit(code=N)` / `ctx.exit(N)` | explicit `exit N`; `local rc=$?` after a call you must inspect |
| SIGINT / SIGPIPE | `KeyboardInterrupt` (`BaseException`); Click→1 + `Aborted!`, Typer→silent 130: set 130; SIGPIPE: `signal.signal(signal.SIGPIPE, signal.SIG_DFL)` at startup | `trap 'exit 130' INT TERM`, `trap cleanup EXIT`; SIGPIPE already dies 141 silently |
| prompt | `input()` + `EOFError`; `typer.confirm`/`click.confirm` still need the `isatty` guard; write the prompt to stderr yourself — `input()`'s prompt goes to stdout; delegated child: unredirected `subprocess.run` inherits; `capture_output`/PIPE hides prompts, `timeout=` kills; PTY relay only via maintained tool, never log input | `read -r` + `\|\| rc=$?`; never `read -p` under `sh`; unredirected child inherits; pipe/`$(...)` loses TTY |
| JSON | `json.dumps` | `jq -n` if present, else a pre-serialized `printf` |
| colour | per emitting stream: `sys.stdout.isatty()` / `sys.stderr.isatty()` separately; `os.environ.get("NO_COLOR")` non-empty disables (empty allows), plus `TERM=dumb`, `--plain` | test emitting fd: `[ -t 1 ]` stdout, `[ -t 2 ]` stderr; `${NO_COLOR:-}` non-empty disables, plus `TERM=dumb` |
| secrets | `getpass`, guarded — unguarded with no TTY it warns, prints a traceback, then `EOFError` | `read -rs` |
| sudo | `subprocess.run(["sudo", *cmd])`, `-n` when no tty; `SUDO_UID`/`SUDO_GID` | `sudo -- "$@"`, `sudo -n` when no tty; `${SUDO_UID:-}` |
| lint | repo’s Python lint command, if available | `shellcheck` |
| probes | `grep -n 'add_parser\|allow_abbrev\|BrokenPipeError\|input(\|json.dumps\|return [0-9]\|XDG_STATE_HOME\|NO_COLOR\|\\x1b\[\|geteuid\|SUDO_UID\|subprocess\|Popen\|capture_output\|timeout=' <cli-entrypoint-dirs>/*.py` | `grep -n '\[ -t 0 \]\|trap\|read -r\|printf\|id -u\|SUDO_UID\|tput' <cli-entrypoint-dirs>/*.sh` |

## Gotchas

- `set -e` stops being applied inside a function used as a conditional (BashFAQ/105); capture the status and handle it explicitly.
- Under `set -u`, an empty `"$@"` is an error on bash < 4.4; the skeleton guards the arg loop with `[ $# -gt 0 ]`.
- `printf '%s\n'` for data; `echo` is for humans.
- `sudo` exit 1 means auth failure, not permitted, or cannot execute — one code, three causes; never branch on it alone.

Source: <https://mywiki.wooledge.org/BashFAQ/105>
