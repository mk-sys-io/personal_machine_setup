"""Pure dry-run plan report model for ark.

A `Plan` collects check, will-apply, and unverified stages and renders
them as a dry-run report. `render()` performs no I/O given its color
and width arguments; `color_enabled()` is the one stream/env query.
"""

from __future__ import annotations

import os
import shutil
import sys
import textwrap
from dataclasses import dataclass, field
from typing import Literal

Fidelity = Literal["F1", "F2", "F3"]

_BOLD = "\x1b[1m"
_RESET = "\x1b[0m"
_TOKEN_COLORS: dict[str, str] = {
    "PASS": "\x1b[32m",
    "FAIL": "\x1b[31m",
    "SKIP": "\x1b[33m",
    "UNVERIFIED": "\x1b[33m",
    "WILL": "\x1b[33m",
}


def color_enabled(plain: bool = False) -> bool:
    """True when stdout may carry ANSI color: a TTY, not `--plain`, no
    non-empty `NO_COLOR`, and `TERM` is not `dumb`. Empty `NO_COLOR`
    allows color (non-empty disables)."""
    return (
        sys.stdout.isatty()
        and not plain
        and not os.environ.get("NO_COLOR")
        and os.environ.get("TERM") != "dumb"
    )


def _token(text: str, key: str, color: bool) -> str:
    """Wrap one status token in its basic-ANSI color when enabled."""
    code = _TOKEN_COLORS.get(key, "")
    return f"{code}{text}{_RESET}" if color and code else text


def _paint_first(lines: list[str], needle: str, painted: str) -> list[str]:
    """Replace the first `needle` in wrapped lines with `painted`.

    Painting after wrapping keeps ANSI codes out of the width math,
    so the colored render wraps exactly like the plain one.
    """
    text = "\n".join(lines)
    if needle in text:
        text = text.replace(needle, painted, 1)
    return text.split("\n")


def _wrap(line: str, width: int) -> list[str]:
    """Wrap one logical line (may contain detail newlines) at `width`.

    Continuation lines indent 2 spaces past the segment's existing
    indent; long words (paths, ids) are never truncated or split.
    """
    out: list[str] = []
    for segment in line.split("\n"):
        stripped = segment.lstrip(" ")
        indent = segment[: len(segment) - len(stripped)]
        out.extend(
            textwrap.wrap(
                stripped,
                width=width,
                initial_indent=indent,
                subsequent_indent=indent + "  ",
                break_long_words=False,
                break_on_hyphens=False,
            )
            or [indent.rstrip()]
        )
    return out


@dataclass
class Stage:
    """One report line: a check result, a planned action, or unverified."""

    name: str
    action: str
    fidelity: Fidelity
    status: Literal["PASS", "FAIL", "SKIP", "UNVERIFIED"]
    detail: str = ""


@dataclass
class Plan:
    """Ordered stages for a dry run; render() is the report.

    `WILL` stages are stored with status UNVERIFIED and a non-empty
    `action`; this distinguishes them from `NOT VERIFIED` stages
    (UNVERIFIED, no action). Summary counts PASS/FAIL/UNVERIFIED by
    status, so a WILL stage counts as not verified, never as passed.
    """

    stages: list[Stage] = field(default_factory=list)

    def add_check(
        self, name: str, ok: bool, detail: str = "", fidelity: Fidelity = "F1"
    ) -> None:
        """Append a PASS (ok) or FAIL check stage."""
        self.stages.append(
            Stage(
                name=name,
                action="",
                fidelity=fidelity,
                status="PASS" if ok else "FAIL",
                detail=detail,
            )
        )

    def add_will(self, name: str, fidelity: Fidelity = "F3") -> None:
        """Append a planned-action stage, rendered as `WILL: <name>  [<F>]`."""
        self.stages.append(
            Stage(
                name=name,
                action=name,
                fidelity=fidelity,
                status="UNVERIFIED",
            )
        )

    def add_unverified(self, name: str, detail: str = "") -> None:
        """Append a stage that cannot be verified before applying."""
        self.stages.append(
            Stage(
                name=name,
                action="",
                fidelity="F3",
                status="UNVERIFIED",
                detail=detail,
            )
        )

    @property
    def failed(self) -> bool:
        """True when any stage has status FAIL."""
        return any(stage.status == "FAIL" for stage in self.stages)

    @property
    def exit_code(self) -> int:
        """1 when any stage failed, otherwise 0."""
        return 1 if self.failed else 0

    def render(self, color: bool = False, width: int | None = None) -> str:
        """Render the dry-run report: heading, then CHECK / WILL /
        NOT VERIFIED blocks (insertion order within each), then the
        summary block, separated by one blank line. Color, when
        enabled, touches only the status token and the heading; the
        words carry the meaning either way.

        Multi-line details keep their line breaks with continuations
        indented 2 spaces. Lines wrap at `width` (terminal width, 80
        fallback) and are never truncated.
        """
        if width is None:
            width = shutil.get_terminal_size(fallback=(80, 24)).columns
        width = max(20, width)

        def detail_tail(detail: str) -> str:
            # Subsequent detail lines indent 2 spaces unless the
            # producer already indented them (str(e) hints do).
            parts = detail.split("\n")
            parts[1:] = [
                part if part.startswith("  ") else f"  {part}" for part in parts[1:]
            ]
            return "\n".join(parts)

        blocks: list[list[str]] = []
        heading_lines = _wrap("DRY RUN — no changes", width)
        if color:
            heading_lines[0] = f"{_BOLD}{heading_lines[0]}"
            heading_lines[-1] = f"{heading_lines[-1]}{_RESET}"
        blocks.append(heading_lines)

        groups: list[list[Stage]] = [
            [s for s in self.stages if s.status != "UNVERIFIED"],
            [s for s in self.stages if s.status == "UNVERIFIED" and s.action],
            [s for s in self.stages if s.status == "UNVERIFIED" and not s.action],
        ]
        for stages in groups:
            block: list[str] = []
            for stage in stages:
                # Build the plain line, wrap it, then paint the token:
                # ANSI codes never enter the width math.
                if stage.status == "UNVERIFIED" and stage.action:
                    line = f"WILL: {stage.action}  [{stage.fidelity}]"
                    needle = "WILL:"
                    painted = f"{_token('WILL', 'WILL', color)}:"
                elif stage.status == "UNVERIFIED":
                    line = f"NOT VERIFIED: {stage.name}"
                    if stage.detail:
                        line += f" — {detail_tail(stage.detail)}"
                    needle = "NOT VERIFIED:"
                    painted = f"{_token('NOT VERIFIED', 'UNVERIFIED', color)}:"
                else:
                    line = f"CHECK {stage.name}: {stage.status}"
                    if stage.detail:
                        line += f"  {detail_tail(stage.detail)}"
                    needle = f": {stage.status}"
                    painted = f": {_token(stage.status, stage.status, color)}"
                wrapped = _wrap(line, width)
                if color:
                    wrapped = _paint_first(wrapped, needle, painted)
                block.extend(wrapped)
            if block:
                blocks.append(block)

        passed = sum(stage.status == "PASS" for stage in self.stages)
        failed = sum(stage.status == "FAIL" for stage in self.stages)
        not_verified = sum(stage.status == "UNVERIFIED" for stage in self.stages)
        summary: list[str] = []
        summary.extend(
            _wrap(
                f"Summary: {passed} passed, {failed} failed, "
                f"{not_verified} not verified",
                width,
            )
        )
        summary.extend(
            _wrap(
                "F1 = exact artifact/path validated; F2 = precondition "
                "checked; F3 = not verifiable without applying.",
                width,
            )
        )
        blocks.append(summary)
        # No blank line after the heading; one blank line between
        # every later pair of blocks.
        out = "\n".join(blocks[0])
        for index, block in enumerate(blocks[1:], start=1):
            out += ("\n" if index == 1 else "\n\n") + "\n".join(block)
        return out
