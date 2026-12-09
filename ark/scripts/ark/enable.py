from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import immutable_lib
import mode
import netmgr
import netmgr.blocklist.manage
import opslog
from cask import lib
from cask import system as cask_system
from cask.lib import CaskError

from ark import (
    ARK_DATA_DIR,
    ARK_SNAPSHOT_RETAIN,
    BATTERY_THRESHOLD,
    STATE_FILE,
    TIMESHIFT_SNAPSHOT_PREFIX,
    ArkError,
    _get_user,
    _snapshots_with_prefix,
    abort,
    android_lock,
    append_journal,
    close_gate,
    fail_session,
    headwind,
    postgres,
    preflight,
    reboot_with_countdown,
)

# ── Enable helpers ────────────────────────────────────────────────────────────


class _EnableError(ArkError):
    """Fatal enable failure with a user-facing message."""


def _confirm(prompt: str, *, default: bool = False) -> bool:
    """y/N prompt. KeyboardInterrupt propagates; EOF falls back to default."""
    print(prompt, end="", file=sys.stderr)
    try:
        answer = input().strip().lower()
    except EOFError:
        return default
    if answer in ("y", "yes"):
        return True
    if answer in ("n", "no"):
        return False
    return default


def _battery_capacity() -> int | None:
    """Percent (0-100) of the first battery found; None when none present."""
    power_dir = Path("/sys/class/power_supply")
    if not power_dir.is_dir():
        return None
    for entry in sorted(power_dir.iterdir()):
        if not entry.name.startswith("BAT"):
            continue
        cap = entry / "capacity"
        if cap.is_file():
            try:
                return int(cap.read_text().strip())
            except (OSError, ValueError):
                continue
    return None


def _gate_battery() -> None:
    """BATTERY_THRESHOLD gate: hard stop below threshold, skip if no battery."""
    capacity = _battery_capacity()
    if capacity is None:
        opslog.info("no battery present — battery gate skipped")
        return
    if capacity < BATTERY_THRESHOLD:
        raise netmgr.guards.PrereqError(
            f"battery at {capacity}% — below BATTERY_THRESHOLD "
            f"({BATTERY_THRESHOLD}%)\n"
            "  Plug in power or wait until charged, then re-run: ark enable"
        )
    opslog.ok(f"battery {capacity}% ≥ threshold {BATTERY_THRESHOLD}%")


def _snapshot_create() -> str:
    """Create a snapshot with a sequence-numbered comment; return canonical id.

    Comments follow the pattern ``ark-N`` (e.g. ark-1, ark-2, ark-3) so
    each snapshot is distinguishable in ``timeshift --list`` output. The
    sequence number is derived from the count of existing ark snapshots.
    """
    existing = _snapshots_with_prefix()
    seq = len(existing) + 1
    comment = f"{TIMESHIFT_SNAPSHOT_PREFIX}-{seq}"
    try:
        result = subprocess.run(
            ["timeshift", "--create", "--comments", comment],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as e:
        raise _EnableError(f"cannot run timeshift --create: {e}") from None
    if result.returncode != 0:
        raise _EnableError(
            f"timeshift --create failed (rc={result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    candidates = _snapshots_with_prefix()
    if not candidates:
        raise _EnableError(
            "timeshift --create succeeded but no snapshot with the ark "
            f"comment ({comment}) is listed — abort "
            "refused; inspect timeshift manually"
        )
    return max(candidates)


def _timeshift_delete(snapshot_id: str) -> None:
    try:
        result = subprocess.run(
            ["timeshift", "--delete", "--snapshot", snapshot_id],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as e:
        raise _EnableError(f"cannot run timeshift --delete: {e}") from None
    if result.returncode != 0:
        raise _EnableError(
            f"timeshift --delete {snapshot_id} failed (rc={result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )


def _prune_old_snapshots() -> None:
    """Delete ark snapshots beyond the retention limit.

    Only snapshots with the ark prefix comment are counted and pruned.
    Manual snapshots (different prefix) are never touched.
    """
    snaps = _snapshots_with_prefix()
    if len(snaps) <= ARK_SNAPSHOT_RETAIN:
        return
    to_delete = sorted(snaps)[:-ARK_SNAPSHOT_RETAIN]
    for snap_id in to_delete:
        _timeshift_delete(snap_id)
        opslog.info(f"pruned old snapshot {snap_id}")


def _write_state(snapshot_id: str) -> None:
    """Write enable.json atomically (tmp → fsync → rename), 0600, no +i.

    The abort restore-hook must be able to delete it — never immutable.
    On failure the freshly created snapshot is deleted best-effort so a
    failed enable never leaves an orphaned (unreferenced) snapshot behind.
    """
    payload = {
        "snapshot_id": snapshot_id,
        "mode": "unrestricted",
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    tmp = Path(f"{STATE_FILE}.tmp")
    try:
        with tmp.open("w") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chown(tmp, 0, 0)
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        try:
            _timeshift_delete(snapshot_id)
            cleanup = f"snapshot {snapshot_id} deleted — nothing to abort"
        except _EnableError:
            cleanup = (
                f"snapshot {snapshot_id} could not be deleted — "
                "run: ark abort to roll back"
            )
        raise _EnableError(f"failed to write {STATE_FILE}: {e}\n  {cleanup}") from None


def cmd_enable() -> None:
    """Transactional focused-mode entry (ark-enable-flow.md)."""
    try:
        _run_enable()
    except ArkError as e:
        fail_session("enable", str(e))
    except mode.ModeError as e:
        fail_session("enable", str(e))
    except (
        netmgr.guards.PrereqError,
        netmgr.guards.NetworkError,
        abort.AbortError,
    ) as e:
        fail_session("enable", str(e))
    except immutable_lib.ImmutableError as e:
        fail_session(
            "enable",
            str(e),
            hint="Run: ark abort to roll back (gate still armed)",
        )
    except KeyboardInterrupt:
        opslog.end_session("enable", "CANCELLED")
        print("\nCancelled.", file=sys.stderr)
        sys.exit(130)


def _run_enable() -> None:
    user = _get_user()

    # ── Phase 1 — Preflight (no state mutation) ───────────────────────────────
    opslog.set_step("Headwind preflight")
    ok, failed = preflight.run(user)
    if not ok:
        raise _EnableError(
            f"Headwind preflight failed at gate '{failed or 'unknown'}'\n"
            "  Fix the failing gate above, then re-run: sudo ark enable"
        )

    opslog.set_step("Preflight")
    netmgr.guards.check_ark_data_dir()
    opslog.ok("ark data dir present")
    netmgr.guards.check_scripts()
    opslog.ok("scripts executable")
    netmgr.guards.check_blocklist_dnsmasq()
    opslog.ok("blocklist.dnsmasq.conf present")
    counts = netmgr.blocklist.manage.blocklist_counts()
    opslog.ok(
        f"blocklist ready: custom {counts['custom']}, "
        f"upstream {counts['upstream']} ({counts['sources']} sources), "
        f"exemptions {counts['exemptions']}, generated {counts['generated']} domains"
    )
    netmgr.guards.audit_package_managers()
    opslog.ok("no conflicting package managers")
    netmgr.guards.audit_vpn_evidence()
    opslog.ok("no VPN artifacts detected")
    netmgr.guards.audit_active_tunnels()
    opslog.ok("no active tunnel interfaces")
    exempted_rollover = netmgr.guards.audit_package_manifest_drift()
    if exempted_rollover:
        opslog.warn(
            "kernel rollover exempted from drift gate: " + ", ".join(exempted_rollover)
        )
    else:
        opslog.ok("no package drift since last baseline")
    netmgr.guards.capture_package_baseline()
    opslog.ok("package baseline captured")
    _gate_battery()
    tle_bin = netmgr.guards.check_prereqs()
    opslog.ok("network + credential prerequisites pass")
    abort.timeshift_exclusive()
    opslog.ok("timeshift ark-exclusive")

    current = mode.read()
    if current != "unrestricted":
        raise _EnableError(f"cannot enable from {current} mode")
    if Path(STATE_FILE).exists():
        raise _EnableError(
            f"abort gate already armed: {STATE_FILE}\n"
            "  Roll back the interrupted enable first: sudo ark abort"
        )

    # ── Phase 2 — Confirmations + snapshot + state file ───────────────────────
    opslog.set_step("Impact confirmation")
    print("\n  Enable Focus Mode\n", file=sys.stderr)
    print("  State: unrestricted -> focused\n", file=sys.stderr)
    print("  This will:", file=sys.stderr)
    print("    - Quiesce PostgreSQL and create the rollback snapshot", file=sys.stderr)
    print("    - Randomize the Headwind admin password", file=sys.stderr)
    print(
        "    - Randomize the root password and cask both credentials with TLE",
        file=sys.stderr,
    )
    print("    - Configure dnsmasq allowlist (focused)", file=sys.stderr)
    print("    - Apply nftables firewall rules (focused)", file=sys.stderr)
    print(
        f"    - Blocklist: {counts['custom']} custom, "
        f"{counts['upstream']} upstream ({counts['sources']} sources), "
        f"{counts['exemptions']} exemptions",
        file=sys.stderr,
    )
    print("    - Deploy browser policies (Chrome)", file=sys.stderr)
    print("    - Deploy bookmarks", file=sys.stderr)
    print("    - Lock host-side ADB access", file=sys.stderr)
    print("    - Wipe clipboard, shell history, and browser data", file=sys.stderr)
    print("    - Write focused mode", file=sys.stderr)
    print(f"    - Remove sudo access for {user}", file=sys.stderr)
    print("    - Reboot\n", file=sys.stderr)
    opslog.warn(
        "After enabling, blocklist sources cannot be modified "
        "until the timelock expires (netmgr sources/blocklist edits "
        "are unrestricted-only)"
    )
    if not _confirm("  Proceed? [y/N] ", default=False):
        opslog.end_session("enable", "CANCELLED")
        sys.exit(1)

    # ── Phase 3 — Final confirmation (point of no return) ─────────────────────
    opslog.set_step("Final confirmation")
    duration = lib.prompt_duration()
    while True:
        print("\n============================================", file=sys.stderr)
        print(
            "  Root password will be randomized and encrypted with TLE.",
            file=sys.stderr,
        )
        print(f"  Encryption time: {duration}", file=sys.stderr)
        print("  1) Proceed", file=sys.stderr)
        print("  2) Change encryption time", file=sys.stderr)
        print("  3) Abort", file=sys.stderr)
        print("  Choice: ", end="", file=sys.stderr)
        try:
            choice = input().strip()
        except EOFError:
            choice = "3"
        if choice == "1":
            break
        if choice == "2":
            duration = lib.prompt_duration()
            continue
        if choice == "3":
            opslog.end_session("enable", "CANCELLED")
            sys.exit(1)
        print("  Invalid choice", file=sys.stderr)

    # ── Phase 4 — Quiesce PostgreSQL, snapshot, arm the gate ──────────────────
    opslog.set_step("PostgreSQL quiesce")
    try:
        postgres.stop()
        if postgres.is_active():
            raise postgres.PostgresError("PostgreSQL is still active after stop")
    except postgres.PostgresError as e:
        try:
            postgres.start()
        except postgres.PostgresError as restart_error:
            opslog.warn(f"could not restart PostgreSQL: {restart_error}")
        raise _EnableError(
            f"{e}\n  PostgreSQL was not quiesced; no snapshot was taken"
        ) from None
    opslog.ok("postgresql@17-main stopped for the snapshot")

    opslog.set_step("Snapshot")
    try:
        snapshot_id = _snapshot_create()
        opslog.ok(f"snapshot {snapshot_id} created ({TIMESHIFT_SNAPSHOT_PREFIX})")
        _write_state(snapshot_id)
        opslog.ok("enable.json written — abort gate armed")
        append_journal("armed", snapshot_id=snapshot_id)
    except BaseException:
        try:
            postgres.start()
        except postgres.PostgresError as e:
            opslog.warn(f"could not restart PostgreSQL after a failed snapshot: {e}")
        raise

    try:
        postgres.start()
        if not postgres.is_active():
            raise postgres.PostgresError("PostgreSQL is not active after start")
    except postgres.PostgresError as e:
        raise _EnableError(
            f"{e}\n  The abort gate is armed — run: sudo ark abort"
        ) from None
    opslog.ok("postgresql@17-main restarted")
    _prune_old_snapshots()

    # ── Phase 5 — Credentials ─────────────────────────────────────────────────
    opslog.set_step("Headwind admin credential")
    admin_pw = cask_system.generate_admin_password()
    opslog.register_secret(admin_pw)
    headwind.set_admin_password(admin_pw)
    headwind.verify_admin_password(admin_pw)
    opslog.ok("Headwind admin credential rotated and verified")

    opslog.set_step("Cask system credentials")
    try:
        cask_system.cask_credentials(tle_bin, duration, admin_password=admin_pw)
    except (
        CaskError,
        OSError,
        subprocess.SubprocessError,
        immutable_lib.ImmutableError,
    ) as e:
        raise _EnableError(
            f"cask failed ({e})\n  Run: ark abort to roll back (gate still armed)"
        ) from None

    # ── Phase 6 — Network lockdown ────────────────────────────────────────────
    opslog.set_step("Network lockdown")
    try:
        netmgr.dns.configure("focused")
        netmgr.firewall.apply("focused")
        # Rebuild shims + inet while mode is still unrestricted (deploy requires it)
        netmgr.wrappers.deploy()
    except (
        subprocess.SubprocessError,
        RuntimeError,
        OSError,
        netmgr.wrappers.WrapperError,
    ) as e:
        raise _EnableError(
            f"network configuration failed ({e})\n"
            "  Run: ark abort to roll back (gate still armed)"
        ) from None

    opslog.set_step("Browser policies")
    try:
        netmgr.policies.deploy()
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        raise _EnableError(
            f"browser policy deployment failed ({e})\n"
            "  Run: ark abort to roll back (gate still armed)"
        ) from None

    # ── Phase 7 — ADB host lock + user trace cleanup ──────────────────────────
    opslog.set_step("ADB host lock")
    try:
        android_lock.lock(user)
    except android_lock.AndroidLockError as e:
        raise _EnableError(
            f"{e}\n  Run: ark abort to roll back (gate still armed)"
        ) from None
    opslog.ok("ADB host lock verified")

    opslog.set_step("User trace cleanup")
    lib.wipe_user_traces()

    opslog.set_step("Mode write")
    try:
        mode.write("focused")
    except (OSError, ValueError, immutable_lib.ImmutableError) as e:
        raise _EnableError(
            f"failed to write mode: {e}\n"
            "  Run: ark abort to roll back (gate still armed)"
        ) from None
    if mode.read() != "focused":
        raise _EnableError(
            f"failed to verify mode write — check {ARK_DATA_DIR}/mode\n"
            "  Run: ark abort to roll back (gate still armed)"
        )
    opslog.ok("mode = focused")

    opslog.set_step("Sudo removal")
    from ark import deluser_sudo

    try:
        removed = deluser_sudo()
    except OSError as e:
        raise _EnableError(
            f"failed to remove user from sudo group: {e}\n"
            "  Run: ark abort to roll back (gate still armed)"
        ) from None
    if not removed:
        raise _EnableError(
            "failed to remove user from sudo group\n"
            "  Run: ark abort to roll back (gate still armed)"
        )
    opslog.ok("user removed from sudo group")

    close_gate("enable-ok", snapshot_id)
    opslog.end_session("enable", "OK")
    reboot_with_countdown(force=True)
