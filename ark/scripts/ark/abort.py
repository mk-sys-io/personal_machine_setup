#!/usr/bin/env python3
"""Abort — roll back an incomplete `ark enable` via snapshot restore.

Library for the `ark abort` subcommand. Restores the
exact pre-enable timeshift snapshot recorded in `{{ .Env.ARK_DATA_PATH }}/state/enable.json`
— the sole abort oracle (no log reads). Its presence means the enable did
not cleanly finish. When it is absent the tombstone decides: a present
tombstone is CLOSED ("Nothing to abort", exit 0), no tombstone plus an ark
snapshot is UNKNOWN (refuse, exit 1), and neither is "never enabled".

Fail-closed: every gate (timeshift excludes, restore hook, ark-exclusivity,
snapshot presence) must pass before the restore is attempted, else abort
refuses with a recovery hint. A confirmation prompt is shown before proceeding.

An online restore never returns control: timeshift appends ``reboot -f`` and
the process dies; ``END abort: OK`` is written by the deployed restore-hook
(``/etc/timeshift/restore-hooks.d/99-ark-abort-log``), never by this module.
Control returning from the restore call is therefore a failure path.

Grounded in ark-abort-flow.md (plans/ark-rework/ark-abort-flow.md).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import immutable_lib
import opslog

from ark import (
    ArkError,
    _canonical,
    _snapshot_disk_name,
    _snapshots_with_prefix,
    fail_session,
    parse_list,
    postgres,
    read_state,
    read_tombstone,
)
from ark.plan import Plan, Stage, color_enabled
from ark.prompt import confirm

# ── Paths (gomplate-rendered at deploy; repo source keeps the markers) ───────

ARK_DATA_DIR: str = "{{ .Env.ARK_DATA_PATH }}"
STATE_FILE: str = f"{ARK_DATA_DIR}/state/enable.json"
ARK_LOG: str = f"{ARK_DATA_DIR}/logs/abort.log"
MODE_FILE: str = f"{ARK_DATA_DIR}/mode"
CASK_DIR: str = f"{ARK_DATA_DIR}/cask"
RESOLV_CONF: str = "/etc/resolv.conf"
TIMESHIFT_JSON: str = "/etc/timeshift/timeshift.json"
RESTORE_HOOK: str = "/etc/timeshift/restore-hooks.d/99-ark-abort-log"
TIMESHIFT_BIN: str = "timeshift"
_TIMESHIFT_LOG_DIR: Path = Path("/var/log/timeshift")

# ── Constants ─────────────────────────────────────────────────────────────────

_TS_EXCLUDES: tuple[str, str] = (
    f"{ARK_DATA_DIR}/logs/***",
    f"{ARK_DATA_DIR}/state/***",
)
# Restore-prep clear set. metadata.json is a no-op once the Phase 6 tier-down
# lands (already-clear files clear as no-ops).
_CLEAR_PATHS: tuple[str, ...] = (
    MODE_FILE,
    f"{CASK_DIR}/system.cask",
    f"{CASK_DIR}/metadata.json",
)
_SCHEDULE_KEYS: tuple[str, ...] = (
    "schedule_monthly",
    "schedule_weekly",
    "schedule_daily",
    "schedule_hourly",
    "schedule_boot",
)


class AbortError(ArkError):
    """Fatal abort-flow failure with a user-facing recovery hint."""


# ── Subprocess helper ─────────────────────────────────────────────────────────


def _run(
    cmd: list[str], *, timeout: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a timeshift call with LC_ALL=C for locale-stable parsing."""
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, env=env, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired as e:
        raise AbortError(
            f"{cmd[0]} timed out after {timeout}s — inspect the system manually"
        ) from e
    except OSError as e:
        raise AbortError(f"cannot run {cmd[0]}: {e}") from e


# ── timeshift --list parsing ──────────────────────────────────────────────────


def _backup_root(list_output: str) -> Path | None:
    """Backup path from the --list header (`Path : ...`), else common roots."""
    for line in list_output.splitlines():
        if line.lower().startswith("path"):
            _, _, value = line.partition(":")
            if value.strip():
                return Path(value.strip())
    for candidate in ("/run/timeshift/backup", "/timeshift", "/run/timeshift"):
        if Path(candidate).is_dir():
            return Path(candidate)
    return None


def verify_snapshot(snapshot_id: str) -> None:
    """Pin the recorded snapshot in `timeshift --list` — never 'latest'."""
    result = _run([TIMESHIFT_BIN, "--list"])
    if result.returncode != 0:
        raise AbortError(
            f"timeshift --list failed: {result.stderr.strip() or result.stdout.strip()}"
        )
    listed = parse_list(result.stdout)
    target = _canonical(snapshot_id)
    if target in listed:
        opslog.ok(f"Snapshot {snapshot_id} present in timeshift list")
        return

    backup_root = _backup_root(result.stdout)
    disk_name = _snapshot_disk_name(snapshot_id)
    if backup_root is None or not (backup_root / disk_name).is_dir():
        message = (
            f"recorded snapshot {snapshot_id} was already deleted — abort "
            "refused (no rollback target)"
        )
    else:
        message = (
            f"snapshot {snapshot_id} found on disk but not in `timeshift --list` "
            "— abort refused; inspect timeshift manually"
        )
    # Verdict first, then the raw list as evidence.
    opslog.error(message)
    opslog.warn(f"Snapshot {snapshot_id} not listed by timeshift — raw list follows")
    for line in result.stdout.splitlines():
        opslog.raw(line)
    raise AbortError(message)


# ── Fail-closed gates ─────────────────────────────────────────────────────────


def timeshift_exclusive() -> None:
    """timeshift must be ark-exclusive: no schedules, no cron/boot scripts.

    A re-enabled schedule makes the "latest snapshot" ambiguous and could
    silently overwrite the pinned abort target. Shared by enable preflight.
    """
    try:
        cfg = json.loads(Path(TIMESHIFT_JSON).read_text())
    except (OSError, ValueError) as e:
        raise AbortError(f"cannot read {TIMESHIFT_JSON}: {e}") from e
    if not isinstance(cfg, dict):
        raise AbortError(f"malformed {TIMESHIFT_JSON} — expected an object")
    for key in _SCHEDULE_KEYS:
        value = cfg.get(key, False)
        if value not in (False, "false"):
            raise AbortError(
                f"timeshift is not ark-exclusive: {key}={value!r} — "
                "disable all schedules"
            )
    for unit in Path("/etc/systemd/system").glob("timeshift*.timer"):
        raise AbortError(f"timeshift automation present: {unit} — remove it")
    for unit in Path("/etc/systemd/system").glob("timeshift*.service"):
        raise AbortError(f"timeshift automation present: {unit} — remove it")
    for cron in Path("/etc/cron.d").glob("timeshift*"):
        raise AbortError(f"timeshift cron present: {cron} — remove it")


def validate_restore_hook() -> None:
    """Restore hook must be present, executable, and match the spec content."""
    hook = Path(RESTORE_HOOK)
    if not hook.is_file():
        raise AbortError(
            f"restore hook missing: {RESTORE_HOOK} — run: sudo ./install.py"
        )
    if not os.access(hook, os.X_OK):
        raise AbortError(f"restore hook not executable: {RESTORE_HOOK}")
    try:
        content = hook.read_text(errors="replace")
    except OSError as e:
        raise AbortError(f"cannot read restore hook: {e}") from e
    for needle in (
        "ENABLE_STATE={{ .Env.ARK_DATA_PATH }}/state/enable.json",
        "=== END abort: OK ===",
        "chattr +i",
    ):
        if needle not in content:
            raise AbortError(
                f"restore hook content mismatch (missing {needle!r}) — "
                "re-run: sudo ./install.py"
            )


def check_gates() -> None:
    """Fail-closed gate bundle. Any failure aborts before any mutation."""
    try:
        cfg = json.loads(Path(TIMESHIFT_JSON).read_text())
    except (OSError, ValueError) as e:
        raise AbortError(f"cannot read {TIMESHIFT_JSON}: {e}") from e
    if not isinstance(cfg, dict):
        raise AbortError(f"malformed {TIMESHIFT_JSON} — expected an object")
    excludes = set(cfg.get("exclude") or [])
    for want in _TS_EXCLUDES:
        if want not in excludes:
            raise AbortError(
                f"timeshift exclude entry missing: {want} — run: sudo ./install.py"
            )
    validate_restore_hook()
    timeshift_exclusive()


# ── Restore prep (no state mutation) ──────────────────────────────────────────


def _scan_immutable(root: str) -> list[str]:
    """Paths under root with the immutable flag (recursive lsattr).

    Fail-closed: a non-zero lsattr exit is an error, never "no immutables" —
    an unexpected +i file under scope must surface as a pre-restore WARN,
    not be silently ignored.
    """
    result = subprocess.run(
        ["lsattr", "-R", root], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise AbortError(
            f"lsattr -R {root} failed (rc={result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()} — cannot "
            "verify immutables before restore"
        )
    found: list[str] = []
    for line in result.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        flags, path = parts
        if len(flags) > 4 and flags[4] == "i":
            found.append(path)
    return found


def restore_prep() -> None:
    """Clear +i before restore; never write mode (a failed restore must not
    claim unrestricted). WARN on any unexpected +i file in scope."""
    for path in _CLEAR_PATHS:
        if os.path.lexists(path):
            immutable_lib.clear_immutable(path)
    if os.path.isfile(RESOLV_CONF) and immutable_lib.is_immutable(RESOLV_CONF):
        immutable_lib.clear_immutable(RESOLV_CONF)
    for path in _scan_immutable(ARK_DATA_DIR):
        if path not in _CLEAR_PATHS:
            opslog.warn(
                f"unexpected immutable file in scope: {path} — restore may fail"
            )


def _describe_clear_target(path: str) -> str:
    """One would-clear target with existence/immutable markers (dry-run only)."""
    if not os.path.lexists(path):
        return f"{path} [missing]"
    status = "immutable" if immutable_lib.is_immutable(path) else "not immutable"
    return f"{path} [{status}]"


# ── Restore ───────────────────────────────────────────────────────────────────


def _restore_log_snapshot() -> dict[Path, tuple[int, int]]:
    """``*_restore.log`` paths under _TIMESHIFT_LOG_DIR mapped to (mtime_ns, size).

    Size rides along because mtime granularity can be coarse: an append
    within the same tick still grows the file.
    """
    try:
        candidates = list(_TIMESHIFT_LOG_DIR.glob("*_restore.log"))
    except OSError:
        return {}
    snapshot: dict[Path, tuple[int, int]] = {}
    for candidate in candidates:
        try:
            st = candidate.stat()
            snapshot[candidate] = (st.st_mtime_ns, st.st_size)
        except OSError:
            continue
    return snapshot


def _restore_failure_detail(prior: dict[Path, tuple[int, int]]) -> str:
    """Tail of a restore log created/changed since the pre-launch snapshot.

    Only logs new or changed since launch qualify — a previous run's tail
    must never pass as this run's failure detail.
    """
    pointer = f"see {_TIMESHIFT_LOG_DIR}/ for the timeshift restore log"
    current = _restore_log_snapshot()
    fresh = {p: m for p, m in current.items() if prior.get(p) != m}
    if not fresh:
        return pointer
    chosen = max(fresh.items(), key=lambda entry: entry[1])[0]
    try:
        lines = chosen.read_text(errors="replace").splitlines()
    except OSError:
        return pointer
    return "\n".join(lines[-30:]).strip() or pointer


def restore(snapshot_id: str) -> None:
    """Online restore on the human terminal. Never returns on success
    (timeshift forces a reboot); any return is a failure path — no log
    after the call. Stdio is inherited (no pipe): timeshift prompts on
    stdin ("Press ENTER...") and a captured pipe would hang silently.
    """
    prior_logs = _restore_log_snapshot()
    sys.stdout.flush()
    sys.stderr.flush()
    print(
        "Timeshift restore runs on this terminal — press ENTER to accept "
        "defaults; do not interrupt once copying starts.",
        file=sys.stderr,
    )
    sys.stderr.flush()
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    argv = [
        TIMESHIFT_BIN,
        "--restore",
        "--snapshot",
        _snapshot_disk_name(snapshot_id),
        "--scripted",
        "--yes",
    ]
    try:
        proc = subprocess.Popen(argv, env=env)
    except OSError as e:
        raise AbortError(f"cannot run {TIMESHIFT_BIN}: {e}") from e
    try:
        rc = proc.wait()
    except KeyboardInterrupt:
        # Reap before propagating; SIGINT also hit the child via the pgrp.
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        raise
    detail = _restore_failure_detail(prior_logs)
    raise AbortError(
        f"timeshift --restore returned without rebooting (rc={rc}): {detail}"
    )


# ── Entry point ───────────────────────────────────────────────────────────────


def run(args: argparse.Namespace) -> int:
    """Execute the abort flow. 0 = clean exit, 1 = failure (logged FAILED).

    With ``args.dry_run`` the read-only plan is printed instead: no opslog
    configure/session here (main configured the null sink), no prompt, and
    none of restore_prep/postgres.stop/restore/reboot run.
    """
    dry_run = getattr(args, "dry_run", False)
    color = color_enabled(getattr(args, "plain", False))
    if not dry_run:
        opslog.configure("ark", file=ARK_LOG, mode="w", base_dir=ARK_DATA_DIR)
        opslog.session("abort")
    try:
        opslog.set_step("Gate")
        state = read_state()
        if state is None:
            # Precedence (context.md, Abort-gate contract): gate absent +
            # tombstone present = CLOSED; tombstone absent + an ark snapshot
            # = UNKNOWN (refuse); neither = never enabled.
            tombstone = read_tombstone()
            if tombstone is not None:
                if dry_run:
                    report = Plan()
                    report.add_check(
                        "abort-gate",
                        True,
                        f"closed: {tombstone.get('result')}"
                        f" at {tombstone.get('closed_at')}",
                    )
                    print(report.render(color=color))
                    return report.exit_code
                print("Nothing to abort")
                opslog.ok(
                    "Nothing to abort — gate closed "
                    f"({tombstone.get('result')} at {tombstone.get('closed_at')})"
                )
                opslog.end_session("abort", "OK")
                return 0
            snapshots = sorted(_snapshots_with_prefix())
            if snapshots:
                raise AbortError(
                    "no abort gate and no tombstone, but ark snapshot(s) exist: "
                    f"{', '.join(snapshots)}\n"
                    "  The gate state is UNKNOWN — inspect with: timeshift --list\n"
                    "  Run: sudo ark status"
                )
            if dry_run:
                report = Plan()
                report.add_check(
                    "abort-gate",
                    True,
                    "no gate, no tombstone, no ark snapshot",
                )
                print(report.render(color=color))
                return report.exit_code
            print("Nothing to abort")
            opslog.ok("Nothing to abort — no gate, no tombstone, no ark snapshot")
            opslog.end_session("abort", "OK")
            return 0

        opslog.ok(f"Armed — enable.json present (snapshot {state['snapshot_id']})")
        try:
            check_gates()
        except ArkError as e:
            if not dry_run:
                raise
            report = Plan()
            report.add_check(
                "abort-gate", True, f"armed: snapshot {state['snapshot_id']}"
            )
            report.add_check("abort-gates", False, str(e))
            print(report.render(color=color))
            return report.exit_code

        opslog.set_step("Snapshot contract")
        try:
            verify_snapshot(state["snapshot_id"])
        except ArkError as e:
            if not dry_run:
                raise
            report = Plan()
            report.add_check(
                "abort-gate", True, f"armed: snapshot {state['snapshot_id']}"
            )
            report.add_check("abort-gates", True)
            report.add_check("snapshot", False, str(e))
            print(report.render(color=color))
            return report.exit_code

        if dry_run:
            report = Plan()
            report.add_check(
                "abort-gate", True, f"armed: snapshot {state['snapshot_id']}"
            )
            report.add_check("abort-gates", True)
            report.add_check("snapshot", True, state["snapshot_id"])
            # Informational: live abort stops PostgreSQL either way (stopping
            # an inactive unit is a no-op), so record its state as SKIP
            # (never PASS, never fail on inactive alone).
            try:
                active = postgres.is_active()
            except ArkError as e:
                report.add_check("postgresql-active", False, str(e))
            else:
                report.stages.append(
                    Stage(
                        name="postgresql-active",
                        action="",
                        fidelity="F1",
                        status="SKIP",
                        detail="active" if active else "inactive",
                    )
                )
            # Would-clear list: exactly restore_prep()'s clear targets
            # (_CLEAR_PATHS + RESOLV_CONF), not a recursive immutable scan
            # (which can include unrelated +i files under ARK_DATA_DIR).
            would_clear = ", ".join(
                _describe_clear_target(path) for path in (*_CLEAR_PATHS, RESOLV_CONF)
            )
            report.add_will(f"clear immutable flags on {would_clear}")
            report.add_will("stop postgresql@17-main")
            report.add_will(
                f"timeshift --restore {_snapshot_disk_name(state['snapshot_id'])}"
            )
            report.add_will("reboot")
            report.add_unverified("rsync restore")
            report.add_unverified("restore hooks")
            report.add_unverified("postgres stop outcome")
            report.add_unverified("reboot outcome")
            print(report.render(color=color))
            return report.exit_code

        print(f"Abort will restore snapshot: {state['snapshot_id']}", file=sys.stderr)
        print(
            "This will roll back root password, sudo, configs, and mode.",
            file=sys.stderr,
        )
        if not confirm("Proceed? [y/N] "):
            print("Cancelled.", file=sys.stderr)
            opslog.end_session("abort", "CANCELLED")
            return 1

        opslog.set_step("Restore prep")
        restore_prep()

        opslog.set_step("PostgreSQL quiesce")
        try:
            postgres.stop()
        except postgres.PostgresError as e:
            raise AbortError(f"cannot quiesce PostgreSQL before restore: {e}") from None

        opslog.set_step("Restore")
        restore(state["snapshot_id"])
    except ArkError as e:
        if dry_run:
            # Null opslog would discard fail_session's message; render
            # the failure as a one-check plan instead.
            report = Plan()
            report.add_check("abort", False, str(e))
            print(report.render(color=color))
            return report.exit_code
        fail_session("abort", str(e))
    except immutable_lib.ImmutableError as e:
        if dry_run:
            report = Plan()
            report.add_check("restore-prep", False, f"restore prep failed: {e}")
            print(report.render(color=color))
            return report.exit_code
        fail_session("abort", f"restore prep failed: {e}")
    except KeyboardInterrupt:
        opslog.end_session("abort", "CANCELLED")
        print("\nCancelled.", file=sys.stderr)
        return 130
    return 1  # unreachable — restore() raises on any return
