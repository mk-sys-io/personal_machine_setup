"""PostgreSQL cluster quiesce for snapshot/restore (D15).

The native `hmdm` cluster is inside the Timeshift rsync scope, so enable
stops it before the snapshot and abort stops it before the restore. Boot
restarts it. Nothing here is a gate: callers decide fail-closed.
"""

from __future__ import annotations

import subprocess

from ark import ArkError

UNIT = "postgresql@17-main"
TIMEOUT = 60


class PostgresError(ArkError):
    """Fatal PostgreSQL service-control failure."""


def _systemctl(action: str) -> subprocess.CompletedProcess[str]:
    argv = ["systemctl", action, UNIT]
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, check=False, timeout=TIMEOUT
        )
    except OSError as e:
        raise PostgresError(f"cannot run systemctl: {e}") from None
    except subprocess.TimeoutExpired:
        raise PostgresError(f"{' '.join(argv)} timed out after {TIMEOUT}s") from None


def _require_ok(action: str) -> None:
    p = _systemctl(action)
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip() or f"rc={p.returncode}"
        raise PostgresError(f"systemctl {action} {UNIT} failed: {detail}")


def stop() -> None:
    _require_ok("stop")


def start() -> None:
    _require_ok("start")


def is_active() -> bool:
    p = _systemctl("is-active")
    return p.returncode == 0 and p.stdout.strip() == "active"
