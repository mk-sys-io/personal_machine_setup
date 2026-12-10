from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import immutable_lib
import mode
import netmgr
import netmgr.wrappers
import opslog
from cask import CaskError, lib
from cask import system as cask_system

from ark import (
    ARK_DATA_DIR,
    DISABLE_ROOT_PASSWORD,
    STATE_FILE,
    TLE_TIMEOUT,
    ArkError,
    _format_remaining,
    _get_user,
    adduser_sudo,
    android_lock,
    close_gate,
    fail_session,
    headwind,
    reboot_with_countdown,
)
from ark.prompt import confirm

# ── Disable helpers ───────────────────────────────────────────────────────────


class _DisableError(ArkError):
    """Fatal disable failure with a user-facing message."""


def _shadow_root_hash() -> str | None:
    """Current root password hash from /etc/shadow (None when absent/locked)."""
    try:
        with open("/etc/shadow") as f:
            for line in f:
                if line.startswith("root:"):
                    hash_ = line.strip().split(":")[1]
                    if hash_ in ("", "!", "*", "!*"):
                        return None
                    return hash_
    except OSError:
        return None
    return None


def _usermod_password_fallback() -> None:
    """usermod -p <openssl -6 hash> fallback when chpasswd -c fails."""
    try:
        h = subprocess.run(
            ["openssl", "passwd", "-6", "-stdin"],
            input=f"{DISABLE_ROOT_PASSWORD}\n",
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
    except (subprocess.SubprocessError, OSError) as e:
        raise _DisableError(
            f"root password reset failed: openssl hash generation failed ({e})\n"
            "  Recovery: sudo passwd root, then re-run: ark disable"
        ) from None
    hash_ = h.stdout.strip()
    if not hash_:
        raise _DisableError(
            "root password reset failed: openssl produced an empty hash\n"
            "  Recovery: sudo passwd root, then re-run: ark disable"
        )
    try:
        r = subprocess.run(
            ["usermod", "-p", hash_, "root"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as e:
        raise _DisableError(
            f"root password reset failed: usermod -p raised ({e})\n"
            "  Recovery: sudo passwd root, then re-run: ark disable"
        ) from None
    if r.returncode != 0:
        raise _DisableError(
            f"root password reset failed: usermod -p failed "
            f"({r.stderr.strip() or '(no stderr)'})\n"
            "  Recovery: sudo passwd root, then re-run: ark disable"
        )


def _reset_root_password() -> None:
    """Reset root to DISABLE_ROOT_PASSWORD; verify the shadow hash changed.

    chpasswd -c YESCRYPT bypasses pam_unix obscure (a trivial password would
    be rejected otherwise); on failure fall back to usermod -p with an openssl
    -6 hash. system.cask is kept — the old random password goes stale
    (harmless; a re-enable overwrites it).
    """
    before = _shadow_root_hash()
    try:
        r = subprocess.run(
            ["chpasswd", "-c", "YESCRYPT"],
            input=f"root:{DISABLE_ROOT_PASSWORD}\n",
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as e:
        opslog.warn(f"chpasswd -c YESCRYPT raised: {e} — trying usermod fallback")
        _usermod_password_fallback()
    else:
        if r.returncode != 0:
            opslog.warn(
                f"chpasswd -c YESCRYPT failed: {r.stderr.strip() or '(no stderr)'}"
                " — trying usermod fallback"
            )
            _usermod_password_fallback()

    after = _shadow_root_hash()
    if after is None or after == before:
        raise _DisableError(
            "root password reset did not verify in /etc/shadow (hash "
            "unchanged or locked)\n"
            "  Recovery: sudo passwd root, then re-run: ark disable"
        )
    opslog.ok("root password reset — /etc/shadow hash changed")


def _tle_not_expired(unlock_ts: int) -> _DisableError:
    now = int(time.time())
    remaining = max(unlock_ts - now, 0)
    return _DisableError(
        "Timelock has NOT expired yet — cannot disable\n"
        f"  Will be available at: "
        f"{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(unlock_ts))} "
        f"({_format_remaining(remaining)} from now)\n"
        "  Wait for the timelock to expire, then re-run: ark disable"
    )


def _tle_gate() -> None:
    """Strict fail-closed TLE gate (ark-disable-flow §1 step 6).

    Proof-only: tle -d to /dev/null — success means the timer elapsed, and no
    plaintext root password ever touches disk. A failed decrypt must be
    bounded by drand (round N) or cask metadata; if neither can bound the
    timer the gate refuses — the gate is never silently skipped.

    NOTE (clock-spoofing): the fallback paths below compare ``time.time()``
    against a drand-derived ``unlock_ts`` — setting the clock forward could
    fool the elapsed-time estimate. Actual decryption stays beacon-bound, and
    in focused mode the user has no sudo to change the clock, so this is not
    exploitable today. When ``ark lock`` is re-added, the locked→focused
    transition timer must NOT trust systemd ``OnActiveSec`` alone — validate
    drand round progression instead of the local wall clock.
    """
    cask_path = os.path.join(lib.CASK_DIR, "system.cask")
    if not os.path.isfile(cask_path):
        raise netmgr.guards.PrereqError(
            f"system.cask not found: {cask_path}\n"
            "  Run 'ark enable' to cask system credentials"
        )
    try:
        tle_bin = netmgr.guards.find_tle()
    except netmgr.guards.PrereqError as e:
        raise _DisableError(str(e)) from None

    try:
        r = subprocess.run(
            [tle_bin, "-d", "-o", "/dev/null", cask_path],
            capture_output=True,
            text=True,
            timeout=TLE_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise _DisableError(
            f"tle -d timed out after {TLE_TIMEOUT}s ({e}) — timelock state "
            "unknown, refusing to disable\n"
            "  Run: ark abort to roll back, or inspect "
            "{{ .Env.ARK_DATA_PATH }}/cask/metadata.json"
        ) from None
    except OSError as e:
        raise _DisableError(
            f"tle -d could not run ({e}) — timelock state unknown, refusing "
            "to disable\n"
            "  Run: ark abort to roll back, or inspect "
            "{{ .Env.ARK_DATA_PATH }}/cask/metadata.json"
        ) from None
    if r.returncode == 0:
        opslog.ok("system.cask decrypts — TLE timer elapsed")
        return

    now = int(time.time())
    unlock_ts: int | None = None

    match = re.search(r"round (\d+)", r.stderr)
    if match and lib._load_drand_cache():
        round_num = int(match.group(1))
        unlock_ts = (
            lib.DRAND_CACHE["genesis"] + (round_num - 1) * lib.DRAND_CACHE["period"]
        )

    if unlock_ts is None:
        meta = lib._load_cask_metadata()
        if meta is not None:
            unlock_ts = meta["cask_timestamp"] + lib.parse_duration(
                meta["tle_duration"]
            )

    if unlock_ts is None:
        raise netmgr.guards.PrereqError(
            "cannot determine timelock state — tle failed and neither drand "
            "nor cask metadata can bound the timer\n"
            "  Run: ark abort to roll back, or inspect "
            "{{ .Env.ARK_DATA_PATH }}/cask/metadata.json"
        )

    if unlock_ts > now:
        raise _tle_not_expired(unlock_ts)
    opslog.ok("TLE timer elapsed")


def _rollback_to_focused() -> None:
    """Best effort after a failed mode write: network and mode back to focused."""
    try:
        netmgr.dns.configure("focused")
        netmgr.firewall.apply("focused")
        mode.write("focused")
    except (
        OSError,
        ValueError,
        immutable_lib.ImmutableError,
        mode.ModeError,
        subprocess.SubprocessError,
        RuntimeError,
    ) as e:
        opslog.error(f"rollback to focused failed ({e})")


def cmd_disable() -> None:
    """Focused → unrestricted (ark-disable-flow.md)."""
    try:
        _run_disable()
    except ArkError as e:
        fail_session("disable", str(e))
    except mode.ModeError as e:
        fail_session("disable", str(e))
    except (netmgr.guards.PrereqError, netmgr.guards.NetworkError) as e:
        fail_session("disable", str(e))
    except immutable_lib.ImmutableError as e:
        fail_session(
            "disable",
            str(e),
            hint="Re-run: ark disable (repair re-applies the flag)",
        )
    except (OSError, subprocess.SubprocessError) as e:
        fail_session("disable", str(e))
    except KeyboardInterrupt:
        opslog.end_session("disable", "CANCELLED")
        print("\nCancelled.", file=sys.stderr)
        sys.exit(130)


def _run_disable() -> None:
    user = _get_user()

    # ── Phase 1 — Preflight (no state mutation) ───────────────────────────────
    opslog.set_step("Preflight")
    netmgr.guards.check_ark_data_dir()
    opslog.ok("ark data dir present")
    netmgr.guards.check_scripts()
    opslog.ok("scripts executable")
    current = mode.read()

    if current == "locked":
        raise _DisableError(
            "cannot disable from locked mode\n"
            "  Handled by the lock-timer expiry (locked → focused, then "
            "re-run ark disable) or: ark abort"
        )

    gate_snapshot_id: str | None = None
    if Path(STATE_FILE).is_file():
        opslog.warn(
            "stale enable.json present — an interrupted enable left the abort "
            "gate armed; it will be cleared on a successful disable"
        )
        # Best effort: record which snapshot the cleared gate pinned. A
        # corrupt/unreadable gate is stale state that disable clears anyway
        # — record null, never fabricate an id.
        try:
            gate = json.loads(Path(STATE_FILE).read_text())
        except (OSError, ValueError):
            gate = None
        if isinstance(gate, dict):
            candidate = gate.get("snapshot_id")
            if isinstance(candidate, str) and candidate:
                gate_snapshot_id = candidate
        if gate_snapshot_id is None:
            opslog.warn(
                "enable.json has no readable snapshot_id — tombstone will record null"
            )

    opslog.set_step("TLE gate")
    _tle_gate()

    if not confirm(
        "Disable will restore sudo, unlock ADB, reset root password, "
        "reset Headwind admin, switch network to unrestricted, and reboot. "
        "Proceed? [y/N] "
    ):
        print("Cancelled.", file=sys.stderr)
        opslog.end_session("disable", "CANCELLED")
        sys.exit(1)

    opslog.set_step("Cask verification")
    cask_path = os.path.join(lib.CASK_DIR, "system.cask")
    try:
        creds = cask_system.decrypt_credentials(cask_path)
    except (CaskError, OSError) as e:
        raise _DisableError(
            f"cannot decrypt {cask_path}: {e}\n"
            "  Run: ark enable to recreate system.cask"
        ) from None
    admin_pw = creds.get("mdm_admin_password")
    if not admin_pw:
        raise _DisableError(
            f"{cask_path} has no mdm_admin_password — re-run: ark enable"
        )
    opslog.register_secret(admin_pw)
    try:
        headwind.verify_admin_password(admin_pw)
    except headwind.HeadwindError as e:
        raise _DisableError(
            f"Headwind admin credential does not match the cask ({e})\n"
            "  Refusing to reset a credential that cannot be verified"
        ) from None
    opslog.ok("cask admin credential matches users.password")

    # ── Phase 2 — Credential recovery + root reset (first mutations) ─────────
    opslog.set_step("Sudo restore")
    try:
        restored = adduser_sudo()
    except OSError as e:
        raise _DisableError(
            f"failed to restore sudo group: {e}\n"
            "  Recovery: sudo adduser $USER sudo, then re-run: ark disable"
        ) from None
    if not restored:
        raise _DisableError(
            "failed to restore sudo group\n"
            "  Recovery: sudo adduser $USER sudo, then re-run: ark disable"
        )
    opslog.ok(f"sudo restored for {user}")

    opslog.set_step("ADB host unlock")
    try:
        android_lock.unlock(user)
    except (android_lock.AndroidLockError, OSError) as e:
        raise _DisableError(
            f"{e}\n  Re-run: ark disable (sudo is already restored)"
        ) from None
    opslog.ok("ADB host unlock verified")

    opslog.set_step("Root password reset")
    _reset_root_password()

    opslog.set_step("Headwind admin reset")
    try:
        already = headwind.is_admin_password(DISABLE_ROOT_PASSWORD)
        if already:
            opslog.ok("Headwind admin already at the recovery value")
        else:
            headwind.reset_admin_password(DISABLE_ROOT_PASSWORD)
            headwind.verify_admin_password(DISABLE_ROOT_PASSWORD)
            opslog.ok("Headwind admin reset to the recovery value")
    except headwind.HeadwindError as e:
        raise _DisableError(
            f"Headwind admin reset failed: {e}\n"
            "  Recovery: sudo -u postgres psql -p 5433 -d hmdm (inspect users)"
        ) from None

    # ── Phase 3 — Transition (rollback to focused on mode mismatch) ──────────
    opslog.set_step("Network switch")
    try:
        netmgr.policies.deploy_if_needed()
        netmgr.dns.configure("unrestricted")
        netmgr.firewall.apply("unrestricted")
    except (
        subprocess.SubprocessError,
        RuntimeError,
        OSError,
        netmgr.wrappers.WrapperError,
    ) as e:
        raise _DisableError(
            f"network configuration failed ({e})\n"
            "  Re-run: ark disable (root password and sudo are already "
            "restored)"
        ) from None

    opslog.set_step("Converge probes")
    try:
        headwind.verify_admin_password(DISABLE_ROOT_PASSWORD)
        if android_lock.state() != "unlocked":
            raise _DisableError(
                "ADB is not unlocked — udev mask or replacement rule still present"
            )
        if not adduser_sudo():
            raise _DisableError("sudo group membership did not converge")
    except headwind.HeadwindError as e:
        raise _DisableError(f"Headwind admin password did not converge: {e}") from None
    except OSError as e:
        raise _DisableError(f"converge probe failed: {e}") from None
    opslog.ok("converge probes green")

    opslog.set_step("Mode write")
    try:
        mode.write("unrestricted")
        verified = mode.read() == "unrestricted"
    except (
        OSError,
        ValueError,
        immutable_lib.ImmutableError,
        mode.ModeError,
    ) as e:
        _rollback_to_focused()
        raise _DisableError(
            f"failed to write mode: {e}\n  Re-run: ark disable"
        ) from None
    if not verified:
        _rollback_to_focused()
        raise _DisableError(
            f"failed to verify mode write — check {ARK_DATA_DIR}/mode\n"
            "  Re-run: ark disable"
        )
    opslog.ok("mode = unrestricted")

    try:
        netmgr.guards.capture_package_baseline()
    except OSError as e:
        raise _DisableError(
            f"failed to capture the package baseline: {e}\n  Re-run: ark disable"
        ) from None
    opslog.ok("package baseline captured")

    close_gate("disable-ok", gate_snapshot_id)
    opslog.ok("enable.json cleared — abort gate disarmed")
    opslog.end_session("disable", "OK")

    reboot_with_countdown()
