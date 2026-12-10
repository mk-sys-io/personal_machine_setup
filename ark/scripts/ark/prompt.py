"""Shared y/N confirmation prompt for ark mutators."""

from __future__ import annotations

import sys


def confirm(question: str) -> bool:
    """y/N prompt to stderr. KeyboardInterrupt propagates; EOF/empty/other → False."""
    print(question, end="", file=sys.stderr)
    try:
        answer = input().strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")
