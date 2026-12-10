from __future__ import annotations

import argparse
import os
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ark — network-mode and credential CLI"
    )
    parser.add_argument("--version", action="version", version=f"ark {ARK_VERSION}")
    subs = parser.add_subparsers(dest="command")
    enable_parser = subs.add_parser("enable", help="Enable focused mode")
    enable_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the read-only enable plan and exit (no changes)",
    )
    disable_parser = subs.add_parser("disable", help="Disable focused mode")
    disable_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the read-only disable plan and exit (no changes)",
    )
    abort_parser = subs.add_parser(
        "abort", help="Roll back an incomplete enable (snapshot restore)"
    )
    abort_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the read-only abort plan and exit (no changes)",
    )
    logs_parser = subs.add_parser("logs", help="Show command logs")
    logs_parser.add_argument(
        "log_cmd",
        nargs="?",
        choices=LOG_COMMANDS,
        help="Command whose latest run to print (default: list all)",
    )
    status_parser = subs.add_parser(
        "status",
        help="Live system status report (mode, sudo, network, namespace, timelock)",
    )
    status_parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Per-check detail (rule counts, realpaths, raw metadata)",
    )
    status_flags = status_parser.add_mutually_exclusive_group()
    status_flags.add_argument("--plain", action="store_true", help="No ANSI color")
    status_flags.add_argument(
        "--json", action="store_true", help="Structured JSON output"
    )

    args = parser.parse_args()
    if getattr(args, "json", False) and getattr(args, "verbose", False):
        parser.error("--json and --verbose are mutually exclusive")
    if not args.command:
        parser.print_help(sys.stderr)
        sys.exit(2)

    if os.geteuid() != 0:
        sys.exit("Error: ark requires root\n  Run: sudo ark <command>")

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
        print("Error: ark requires an interactive terminal", file=sys.stderr)
        sys.exit(2)

    try:
        if args.command in MUTATORS:
            with held(args.command):
                _dispatch(args)
        else:  # logs, status: read-only, never take the lock
            _dispatch(args)
    except MutationLocked as e:
        sys.exit(f"Error: {e}")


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
            cmd_enable(plan=dry_run)
        else:
            cmd_disable(plan=args.dry_run)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        opslog.end_session(args.command, "CANCELLED")
        sys.exit(130)  # 130 = 128 + SIGINT
    except CaskError as e:
        opslog.end_session(args.command, "FAILED")
        sys.exit(f"Error: {e}")
    # No subcommand may return — every path exits internally. Never write a
    # fabricated OK session; fail loud so a refactor that lets a command
    # return is caught instead of silently closing "OK".
    opslog.end_session(args.command, "FAILED")
    sys.exit(f"Error: {args.command} returned without exiting — check the log")
