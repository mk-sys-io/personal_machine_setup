"""Pure dry-run plan report model for ark.

A `Plan` collects check, will-apply, and unverified stages and renders
them as a plain-text dry-run report. This module performs no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Fidelity = Literal["F1", "F2", "F3"]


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

    def render(self) -> str:
        """Render the dry-run report, one line per stage, no color."""
        lines = ["DRY RUN — no changes"]
        for stage in self.stages:
            if stage.status == "UNVERIFIED" and stage.action:
                lines.append(f"WILL: {stage.action}  [{stage.fidelity}]")
            elif stage.status == "UNVERIFIED":
                line = f"NOT VERIFIED: {stage.name}"
                if stage.detail:
                    line += f" — {stage.detail}"
                lines.append(line)
            else:
                line = f"CHECK {stage.name}: {stage.status}"
                if stage.detail:
                    line += f"  {stage.detail}"
                lines.append(line)
        passed = sum(stage.status == "PASS" for stage in self.stages)
        failed = sum(stage.status == "FAIL" for stage in self.stages)
        not_verified = sum(stage.status == "UNVERIFIED" for stage in self.stages)
        lines.append(
            f"Summary: {passed} passed, {failed} failed, {not_verified} not verified"
        )
        lines.append(
            "F1 = exact artifact/path validated; F2 = precondition "
            "checked; F3 = not verifiable without applying."
        )
        return "\n".join(lines)
