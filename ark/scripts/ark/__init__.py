from __future__ import annotations

import atexit
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import opslog

# ── Constants ─────────────────────────────────────────────────────────────────

ARK_DATA_DIR = "{{ .Env.ARK_DATA_PATH }}"
TLE_TIMEOUT = 300
STATE_FILE = f"{ARK_DATA_DIR}/state/enable.json"
# Abort-gate evidence. Neither file is immutable, appears in abort's
# _CLEAR_PATHS, or is created by deploy: both are live state, written by
# their first close. `enable.json` alone authorizes a restore; the tombstone
# only distinguishes closed from unknown and the journal is evidence only.
TOMBSTONE_FILE = f"{ARK_DATA_DIR}/state/last-enable.json"
JOURNAL_FILE = f"{ARK_DATA_DIR}/state/gate.journal"

# Gomplate markers — rendered from config.txt via gomplate-env at deploy.
# (config.txt is committed and holds no secrets; secrets stay in Bitwarden).
# DISABLE_ROOT_
# PASSWORD is consumed by `ark disable` (Phase 3), marked here now.
TIMESHIFT_SNAPSHOT_PREFIX = "{{ .Env.TIMESHIFT_SNAPSHOT_PREFIX }}"
BATTERY_THRESHOLD = int("{{ .Env.BATTERY_THRESHOLD }}")
ARK_SNAPSHOT_RETAIN = int("{{ .Env.ARK_SNAPSHOT_RETAIN }}")
DISABLE_ROOT_PASSWORD = "{{ .Env.DISABLE_ROOT_PASSWORD }}"


class ArkError(RuntimeError):
    """Fatal ark failure with a user-facing message.

    Shared by enable/disable/abort so a helper in this module (timeshift
    listing, tombstone write) surfaces as a clean `Error: ...` in every
    caller instead of a traceback.
    """


# ── Sudo keepalive ────────────────────────────────────────────────────────────

_stop_keepalive = threading.Event()


def _keepalive():
    while not _stop_keepalive.is_set():
        try:
            subprocess.run(["sudo", "-v"], capture_output=True, timeout=10, check=False)
        except (subprocess.SubprocessError, OSError):
            pass
        _stop_keepalive.wait(60)


_keepalive_thread = threading.Thread(target=_keepalive, daemon=True)
_keepalive_thread.start()
atexit.register(_stop_keepalive.set)


# ── Sudo gate helpers ─────────────────────────────────────────────────────────


def deluser_sudo() -> bool:
    user = os.getenv("SUDO_USER") or os.getenv("USER")
    if user is None:
        sys.exit("Error: cannot determine current user")
    result = subprocess.run(
        ["groups", user], capture_output=True, text=True, check=False
    )
    if "sudo" not in result.stdout:
        return True
    subprocess.run(["deluser", user, "sudo"], check=False)
    result = subprocess.run(
        ["groups", user], capture_output=True, text=True, check=False
    )
    return "sudo" not in result.stdout


def adduser_sudo() -> bool:
    user = os.getenv("SUDO_USER") or os.getenv("USER")
    if user is None:
        sys.exit("Error: cannot determine current user")
    result = subprocess.run(
        ["groups", user], capture_output=True, text=True, check=False
    )
    if "sudo" in result.stdout:
        return True
    subprocess.run(["adduser", user, "sudo"], check=False)
    result = subprocess.run(
        ["groups", user], capture_output=True, text=True, check=False
    )
    return "sudo" in result.stdout


# ── Shared helpers ────────────────────────────────────────────────────────────


def _fsync_dir(path: str) -> None:
    """fsync a directory so a rename/unlink is durable. Best effort."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        opslog.warn(f"could not fsync {path}: {e}")


def _delete_state() -> None:
    """Unlink the abort gate. Internal to close_gate()."""
    try:
        Path(STATE_FILE).unlink()
    except FileNotFoundError:
        return
    # fsync the parent dir so the gate-close is durable even if the reboot
    # path never flushes (mirror of _write_state's fsync). Best effort — the
    # final sync in reboot_with_countdown is the primary guarantee.
    _fsync_dir(os.path.dirname(STATE_FILE))


def write_tombstone(snapshot_id: str | None, result: str) -> None:
    """Record the last gate close atomically: tmp → fsync → rename.

    0600 root. Exactly three fields (D7): phase and failure detail belong in
    the journal and the per-command logs. Never immutable, never deploy-owned.
    """
    payload = {
        "snapshot_id": snapshot_id,
        "closed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "result": result,
    }
    tmp = Path(f"{TOMBSTONE_FILE}.tmp")
    try:
        with tmp.open("w") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chown(tmp, 0, 0)
        os.chmod(tmp, 0o600)
        os.replace(tmp, TOMBSTONE_FILE)
    except OSError as e:
        raise ArkError(f"failed to write {TOMBSTONE_FILE}: {e}") from None
    _fsync_dir(os.path.dirname(TOMBSTONE_FILE))


def read_tombstone() -> dict[str, object] | None:
    """Last gate close, or None.

    Missing, corrupt, and unreadable all count as absent (D7): callers must
    read that as UNKNOWN, never as CLOSED.
    """
    try:
        data = json.loads(Path(TOMBSTONE_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("result"), str):
        return None
    return data


def append_journal(event: str, **fields: object) -> None:
    """Append one JSON object per line. Never rewrites; O_APPEND + fsync."""
    record = {
        "event": event,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **fields,
    }
    line = json.dumps(record, sort_keys=True) + "\n"
    try:
        fd = os.open(JOURNAL_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        raise ArkError(f"failed to append {JOURNAL_FILE}: {e}") from None


def close_gate(result: str, snapshot_id: str | None = None) -> None:
    """Close the abort gate: tombstone → unlink (commit point) → journal.

    A tombstone failure leaves the gate armed — still owed, the safe
    direction. A journal failure after the unlink is an evidence gap, not an
    open rollback, so it warns instead of failing the transition.
    """
    write_tombstone(snapshot_id, result)
    _delete_state()
    try:
        append_journal("closed", result=result, snapshot_id=snapshot_id)
    except ArkError as e:
        opslog.warn(f"gate closed, journal not updated: {e}")


# ── timeshift --list parsing (shared with enable and abort) ──────────────────

# Matches timeshift snapshot names in both display and on-disk forms:
#   2024-06-07 14:28:16   (display, date_format)
#   2024-06-07_14-28-16   (on-disk directory name)
_SNAPSHOT_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ _](\d{2})[-:](\d{2})[-:](\d{2})")
# A timeshift --list snapshot row begins with an index number (optionally a
# `>` marker for the marked snapshot) before the name. Anchoring on the row
# start keeps header/summary lines with embedded dates out of the parse.
_ROW_RE = re.compile(
    r"^\s*\d+\s+(?:>\s+)?(\d{4}-\d{2}-\d{2})[ _]\d{2}[-:]\d{2}[-:]\d{2}"
)


def _canonical(name: str) -> str:
    """Normalize a snapshot name to `YYYY-MM-DD HH:MM:SS` (locale-stable)."""
    m = _SNAPSHOT_RE.search(name)
    if not m:
        return name.strip()
    return f"{m.group(1)} {m.group(2)}:{m.group(3)}:{m.group(4)}"


def parse_list(output: str) -> set[str]:
    """Extract the set of snapshot names from `timeshift --list` output.

    Only anchored snapshot rows (leading index number) are considered —
    header/summary lines with embedded dates are ignored.
    """
    names: set[str] = set()
    for line in output.splitlines():
        if not _ROW_RE.match(line):
            continue
        m = _SNAPSHOT_RE.search(line)
        if m:
            names.add(_canonical(m.group(0)))
    return names


def _snapshots_with_prefix() -> set[str]:
    """Canonical ids of snapshots whose comment is the ark prefix.

    Filters the raw `timeshift --list` output by the prefix comment so a
    concurrent manual `timeshift --create` (no prefix) can never be pinned
    as the abort target; recency only breaks same-prefix ties.
    """
    try:
        result = subprocess.run(
            ["timeshift", "--list"], capture_output=True, text=True, check=False
        )
    except OSError as e:
        raise ArkError(f"cannot run timeshift --list: {e}") from None
    if result.returncode != 0:
        raise ArkError(
            f"timeshift --list failed: {result.stderr.strip() or result.stdout.strip()}"
        )
    rows = [
        line for line in result.stdout.splitlines() if TIMESHIFT_SNAPSHOT_PREFIX in line
    ]
    return parse_list("\n".join(rows))


def _get_user() -> str:
    return os.getenv("SUDO_USER") or os.getenv("USER") or "user"


def _format_remaining(seconds: int) -> str:
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days > 0:
        return f"{days} days, {hours} hours, {minutes} minutes"
    if hours > 0:
        return f"{hours} hours, {minutes} minutes"
    return f"{minutes} minutes"


# ── Reboot ────────────────────────────────────────────────────────────────────


def reboot_with_countdown(delay: int = 10, *, force: bool = False) -> None:
    """Unified reboot with countdown, brightness persistence, and sync.

    Why two reboot mechanisms in one function:
      - force=False (default): ``systemctl reboot`` — goes through systemd's
        normal shutdown, which runs ``systemd-backlight save`` (ExecStop) so
        the current brightness persists across reboots.
      - force=True: raw ``reboot(2)`` syscall via ctypes — bypasses systemd
        entirely.  Required when the caller has dropped sudo privileges
        (``ark enable`` removes the user from the sudo group before rebooting,
        making ``systemctl reboot`` fail on polkit authorization).

    The countdown is never cancellable.  Every caller has already completed
    its mutations (state writes, credential ops, network lockdown) before
    reaching this point — cancelling the reboot would leave the system in a
    half-applied state that is worse than rebooting.
    """
    print()
    print("============================================")
    print(f"  Rebooting in {delay} seconds...")
    print("============================================")
    for remaining in range(delay, 0, -1):
        print(f"  {remaining}...", end="\r", flush=True)
        time.sleep(1)
    print()

    # Persist brightness so systemd-backlight restores the correct level on
    # next boot.  Belt-and-suspenders: systemctl reboot also triggers
    # systemd-backlight save via ExecStop, but the raw syscall path (force)
    # bypasses it entirely — saving here covers both paths.
    subprocess.run(["brightnessctl", "save"], check=False, capture_output=True)

    # Flush page cache — raw reboot(2) bypasses systemd's shutdown sync, so
    # any unflushed write is lost on reboot.
    subprocess.run(["sync"], check=False)

    if force:
        # Raw reboot(2) syscall — no sudo required, works when systemd is
        # unresponsive or when the caller has dropped privileges.
        try:
            ctypes.CDLL(None).reboot(0x01234567)  # RB_AUTOBOOT
        except OSError as e:
            opslog.error(f"reboot syscall failed ({e})")
            opslog.error("Please reboot manually")
            sys.exit(1)
    else:
        # Normal systemd shutdown — runs ExecStop hooks (including
        # systemd-backlight save) and waits for services to stop cleanly.
        try:
            subprocess.run(["systemctl", "reboot"], check=True)
        except (subprocess.SubprocessError, OSError) as e:
            opslog.error(f"systemctl reboot failed ({e})")
            opslog.error("Please reboot manually")
            sys.exit(1)


LOG_COMMANDS: tuple[str, ...] = ("enable", "disable", "abort")
