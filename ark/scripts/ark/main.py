from __future__ import annotations

import argparse
import os
import signal
import sys

import opslog
from cask import lib
from cask.lib import CaskError

from ark import ARK_DATA_DIR, ARK_VERSION, LOG_COMMANDS
from ark.abort import run as cmd_abort_run
from ark.disable import cmd_disable
from ark.enable import cmd_enable
from ark.lock import MutationLocked, held
from ark.logs import cmd_logs
from ark.status import cmd_status

MUTATORS = frozenset({"enable", "disable", "abort"})

EPILOG = """examples:
  sudo ark status --json
  sudo ark enable --dry-run
  sudo ark abort --dry-run

mutators require an interactive terminal; there is no --yes/non-interactive mode.
state lives in /opt/ark/state (root-owned, baked at deploy); XDG_STATE_HOME is not used.
enable from focused exits 1 by design; disable from unrestricted re-converges and reboots."""


def _rerun_line() -> str:
    argv = " ".join(sys.argv[1:])
    return f"sudo ark {argv}" if argv else "sudo ark <command>"


def main() -> int:
    # A closed downstream pipe (e.g. `ark enable --dry-run | head -1`)
    # kills the process silently instead of tracebacking on flush.
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    parser = argparse.ArgumentParser(
        description="Ark — network-mode and credential CLI",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"ark {ARK_VERSION}")
    subs = parser.add_subparsers(dest="command")
    enable_parser = subs.add_parser(
        "enable", help="enable focused mode (sudo)", allow_abbrev=False
    )
    enable_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the read-only enable plan and exit (no changes)",
    )
    enable_parser.add_argument(
        "--plain", action="store_true", help="disable ANSI color (default: false)"
    )
    disable_parser = subs.add_parser(
        "disable", help="disable focused mode (sudo)", allow_abbrev=False
    )
    disable_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the read-only disable plan and exit (no changes)",
    )
    disable_parser.add_argument(
        "--plain", action="store_true", help="disable ANSI color (default: false)"
    )
    abort_parser = subs.add_parser(
        "abort",
        help="roll back an incomplete enable (snapshot restore) (sudo)",
        allow_abbrev=False,
    )
    abort_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the read-only abort plan and exit (no changes)",
    )
    abort_parser.add_argument(
        "--plain", action="store_true", help="disable ANSI color (default: false)"
    )
    logs_parser = subs.add_parser(
        "logs", help="show command logs (sudo)", allow_abbrev=False
    )
    logs_parser.add_argument(
        "log_cmd",
        nargs="?",
        choices=LOG_COMMANDS,
        help="command whose latest run to print (default: list all)",
    )
    status_parser = subs.add_parser(
        "status",
        help="show live system status report (mode, sudo, network, namespace, timelock) (sudo)",
        allow_abbrev=False,
    )
    status_parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="show per-check detail (rule counts, realpaths, raw metadata) (default: false)",
    )
    status_flags = status_parser.add_mutually_exclusive_group()
    status_flags.add_argument(
        "--plain", action="store_true", help="disable ANSI color (default: false)"
    )
    status_flags.add_argument(
        "--json",
        action="store_true",
        help="output structured JSON (default: false)",
    )

    args = parser.parse_args()
    if getattr(args, "json", False) and getattr(args, "verbose", False):
        parser.error("--json and --verbose are mutually exclusive")
    if not args.command:
        parser.print_help(sys.stderr)
        sys.exit(2)

    if os.geteuid() != 0:
        sys.exit(
            f"error: ark requires root: not running as uid 0\nRun: {_rerun_line()}"
        )

    # TTY gate (after parse so --help works headless): interactive commands
    # need a terminal; `logs` and `status` are read-only and are the headless
    # post-mortem / status tools, so they are exempt. `abort --dry-run`,
    # `enable --dry-run`, and `disable --dry-run` are read-only too, so they
    # are exempt; plain `abort`/`enable`/`disable` are not.
    dry_run = args.command in ("enable", "disable", "abort") and getattr(
        args, "dry_run", False
    )
    if (
        args.command not in ("logs", "status")
        and not dry_run
        and not sys.stdin.isatty()
    ):
        print(
            "error: ark requires an interactive terminal: stdin is not a TTY\n"
            f"Run: {_rerun_line()}",
            file=sys.stderr,
        )
        sys.exit(2)

    try:
        if args.command in MUTATORS:
            with held(args.command):
                _dispatch(args)
        else:  # logs, status: read-only, never take the lock
            _dispatch(args)
    except MutationLocked as e:
        sys.exit(
            f"error: mutation lock held: {e}\n"
            "Fix: wait for the running operation to finish, then re-run"
        )
    return 0


def _dispatch(args: argparse.Namespace) -> None:
    # abort, logs, and status bypass the generic opslog session below: abort
    # configures abort.log itself, logs is read-only (configuring opslog would
    # truncate the very log it reads — mode="w"), and status never writes a
    # log (read-only report; a session here would create a stray status.log).
    # `abort --dry-run` is read-only: configure the null sink instead, so no
    # log file is created or truncated and no session is opened (abort.run
    # also skips its own configure/session when dry_run).
    if args.command == "abort":
        if getattr(args, "dry_run", False):
            opslog.configure_null()
        sys.exit(cmd_abort_run(args))
    if args.command == "logs":
        cmd_logs(args)
        sys.exit(0)
    if args.command == "status":
        sys.exit(cmd_status(args))

    # `enable --dry-run`/`disable --dry-run` are read-only: configure the
    # null sink instead, so no log file is created or truncated and no
    # session is opened.
    dry_run = args.command in ("enable", "disable") and getattr(args, "dry_run", False)
    if dry_run:
        opslog.configure_null()
    else:
        opslog.configure(
            "ark", file=f"{ARK_DATA_DIR}/logs/{args.command}.log", mode="w"
        )
        # Label the cask SIGTERM/failure session path with the real command —
        # cask.lib defaults to "cask", which would write a mismatched
        # `END cask: FAILED` into disable.log (prompt_duration cancels,
        # import-time signal handler).
        lib.set_component(args.command)
        opslog.session(args.command)
    try:
        if args.command == "enable":
            cmd_enable(plan=dry_run, plain=args.plain)
        else:
            cmd_disable(plan=args.dry_run, plain=args.plain)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        opslog.end_session(args.command, "CANCELLED")
        sys.exit(130)  # 130 = 128 + SIGINT
    except CaskError as e:
        opslog.end_session(args.command, "FAILED")
        sys.exit(
            f"error: {args.command} failed: {e}\n"
            f"Fix: check {ARK_DATA_DIR}/logs/{args.command}.log"
        )
    # No subcommand may return — every path exits internally. Never write a
    # fabricated OK session; fail loud so a refactor that lets a command
    # return is caught instead of silently closing "OK".
    opslog.end_session(args.command, "FAILED")
    sys.exit(
        f"error: {args.command} returned without exiting: "
        "internal dispatch fell through\n"
        "Fix: check the log"
    )
