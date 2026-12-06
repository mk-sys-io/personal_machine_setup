#!/usr/bin/env python3
"""Skeleton. Copy, rename, delete unused parts. Cite --help, not this docstring."""

from __future__ import annotations

import argparse
import json
import shlex
import signal
import sys
from collections.abc import Callable, Sequence

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2


def confirm(question: str) -> bool:
    """Prompt only at a TTY. Enter aborts. Accepts y and yes."""
    if not sys.stdin.isatty():
        return False
    print(f"{question} [y/N] ", end="", file=sys.stderr, flush=True)
    try:
        return input().strip().lower() in ("y", "yes")
    except EOFError:
        return False


def ask_value(question: str, default: str, flag: str) -> tuple[str, int | None]:
    """Value prompt: default in brackets, Enter accepts. None means proceed."""
    if not sys.stdin.isatty():
        print(
            f"error: no TTY; re-run with {flag} {shlex.quote(default)}",
            file=sys.stderr,
        )
        return default, EXIT_USAGE
    print(f"{question} [{default}]: ", end="", file=sys.stderr, flush=True)
    try:
        answer = input().strip()
    except EOFError:
        return default, EXIT_USAGE
    return (answer or default), None


def require_consent(args: argparse.Namespace, question: str) -> int | None:
    """None means proceed; an exit code means stop."""
    if args.yes:
        return None
    if not sys.stdin.isatty():
        print("error: no TTY; re-run with --yes", file=sys.stderr)
        return EXIT_USAGE
    if confirm(question):
        return None
    print("aborted", file=sys.stderr)
    return EXIT_FAIL


def emit_json(payload: object) -> None:
    """The only stdout write on a --json path."""
    print(json.dumps(payload, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    common.add_argument("-y", "--yes", action="store_true", help="skip confirmation")

    ap = argparse.ArgumentParser(
        prog="tool", description="one line", allow_abbrev=False
    )
    # --version: only if derived (git describe); never hand-maintained.
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("show", parents=[common], allow_abbrev=False, help="read state")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser(
        "apply", parents=[common], allow_abbrev=False, help="change state (mutating)"
    )
    p.add_argument(
        "--dry-run", action="store_true", help="print the plan, write nothing"
    )
    p.set_defaults(func=cmd_apply)
    return ap


def cmd_show(args: argparse.Namespace) -> int:
    data = {"ok": True}
    if args.json:
        emit_json(data)
    else:
        print("ok")
    return EXIT_OK


def cmd_apply(args: argparse.Namespace) -> int:
    if args.dry_run:
        print("would apply")
        return EXIT_OK
    stop = require_consent(args, "Apply?")
    if stop is not None:
        return stop
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    args = build_parser().parse_args(argv)
    func: Callable[[argparse.Namespace], int] = args.func
    return func(args)


if __name__ == "__main__":
    sys.exit(main())
