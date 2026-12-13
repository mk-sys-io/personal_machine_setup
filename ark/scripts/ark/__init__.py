from __future__ import annotations

import ctypes
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import NoReturn, TypedDict

import opslog

# ── Constants ─────────────────────────────────────────────────────────────────

ARK_DATA_DIR = "{{ .Env.ARK_DATA_PATH }}"
ARK_VERSION = "{{ .Env.ARK_VERSION }}"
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
    listing, tombstone write) surfaces as a clean `error: ...` in every
    caller instead of a traceback.
    """


def fail_session(label: str, message: str, *, hint: str | None = None) -> NoReturn:
    """Log one failure record, close the session, exit 1.

    ``sys.exit(str)`` makes CPython print the string again at interpreter
    shutdown, after the END marker; the message is already in opslog.
    """
    if hint:
        message = f"{message}\n  {hint}"
    opslog.error(message)
    opslog.end_session(label, "FAILED")
    sys.exit(1)


# ── Sudo gate helpers ─────────────────────────────────────────────────────────


def _in_group(user: str, group: str) -> bool:
    """True when `user` is a member of `group` (exact token, not substring)."""
    result = subprocess.run(
        ["groups", user], capture_output=True, text=True, check=False
    )
    return group in result.stdout.replace(":", " ").split()


def sudo_member(user: str) -> bool:
    """True when `user` is a member of the `sudo` group."""
    return _in_group(user, "sudo")


def deluser_sudo() -> bool:
    user = os.getenv("SUDO_USER") or os.getenv("USER")
    if user is None:
        sys.exit(
            "error: cannot determine current user: SUDO_USER and USER are unset\n"
            "Fix: set USER or run under sudo"
        )
    if not _in_group(user, "sudo"):
        return True
    subprocess.run(["deluser", user, "sudo"], check=False)
    return not _in_group(user, "sudo")


def adduser_sudo() -> bool:
    user = os.getenv("SUDO_USER") or os.getenv("USER")
    if user is None:
        sys.exit(
            "error: cannot determine current user: SUDO_USER and USER are unset\n"
            "Fix: set USER or run under sudo"
        )
    if _in_group(user, "sudo"):
        return True
    subprocess.run(["adduser", user, "sudo"], check=False)
    return _in_group(user, "sudo")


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
    except OSError as e:
        raise ArkError(f"failed to unlink {STATE_FILE}: {e}") from None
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


def read_tombstone(path: str = TOMBSTONE_FILE) -> dict[str, object] | None:
    """Last gate close, or None.

    Missing, corrupt, and unreadable all count as absent (D7): callers must
    read that as UNKNOWN, never as CLOSED.
    """
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("result"), str):
        return None
    return data


class EnableState(TypedDict):
    snapshot_id: str
    mode: str
    started_at: str


class StateCorruptError(ArkError):
    """enable.json present but unreadable/unparseable.

    Distinct from a parseable-but-malformed file (plain ArkError) so status
    can flag only unreadable/corrupt gates, exactly as before.
    """


def read_state(path: str = STATE_FILE, *, required: bool = True) -> EnableState | None:
    """Read enable.json. None when missing.

    required=True (abort): unreadable/corrupt raises StateCorruptError;
    non-object or missing snapshot_id raises ArkError — abort refuses.
    required=False (disable): any present-but-invalid file returns None.
    Missing returns None under both: callers branch on absence themselves.
    """
    p = Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        if required:
            raise StateCorruptError(f"state file corrupt: {path} ({e})") from e
        return None
    if not isinstance(data, dict):
        if required:
            raise ArkError(f"state file malformed: {path} — expected an object")
        return None
    snapshot_id = data.get("snapshot_id")
    if not isinstance(snapshot_id, str) or not snapshot_id:
        if required:
            raise ArkError(
                f"state file has no snapshot_id: {path} — abort refused "
                "(no pinned rollback target)"
            )
        return None
    return EnableState(
        # Ark-internal snapshot ids are canonical display form; normalize any
        # stored spelling on read so callers see one invariant.
        snapshot_id=_canonical(snapshot_id),
        mode=str(data.get("mode", "")),
        started_at=str(data.get("started_at", "")),
    )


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
    """Normalize a snapshot name to `YYYY-MM-DD HH:MM:SS` (locale-stable).

    This is the Ark-internal snapshot-id form used in state files, status,
    logs, and comparisons. Convert to the Timeshift on-disk/CLI form with
    `_snapshot_disk_name()` at the subprocess boundary.
    """
    m = _SNAPSHOT_RE.search(name)
    if not m:
        return name.strip()
    return f"{m.group(1)} {m.group(2)}:{m.group(3)}:{m.group(4)}"


def _snapshot_disk_name(name: str) -> str:
    """Timeshift on-disk/CLI snapshot name `YYYY-MM-DD_HH-MM-SS`.

    Accepts either the canonical display form or an already-disk-form name
    (idempotent); unparseable names pass through stripped.
    """
    m = _SNAPSHOT_RE.search(name)
    if not m:
        return name.strip()
    return f"{m.group(1)}_{m.group(2)}-{m.group(3)}-{m.group(4)}"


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


def _snapshots_with_prefix(timeout: float | None = None) -> set[str]:
    """Canonical ids of snapshots whose comment is the ark prefix.

    Filters the raw `timeshift --list` output by the prefix comment so a
    concurrent manual `timeshift --create` (no prefix) can never be pinned
    as the abort target; recency only breaks same-prefix ties.

    An empty but healthy device is not an error: timeshift exits 1 with
    `Status : No snapshots on this device` / `First snapshot requires: ...`
    when zero snapshots exist, which is exactly the first-enable state —
    return the empty set so `_snapshot_create` can create `ark-1`. Any
    other non-zero exit (no device selected, no space, …) still raises.
    """
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    try:
        result = subprocess.run(
            ["timeshift", "--list"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        raise ArkError(f"timeshift --list timed out after {timeout}s") from None
    except OSError as e:
        raise ArkError(f"cannot run timeshift --list: {e}") from None
    if result.returncode != 0:
        output = result.stdout + result.stderr
        if (
            "No snapshots on this device" in output
            and "First snapshot requires:" in output
        ):
            return set()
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

    Terminal signals are ignored for the countdown so Ctrl-C, Ctrl-\\,
    Ctrl-Z, or closing the terminal cannot cancel it: catchable terminating
    signals are set to SIG_IGN (overriding the cask SIGTERM handler and
    main's SIGPIPE default for this window), prints are guarded against a
    closed terminal (EIO), and the deadline runs on CLOCK_BOOTTIME so
    stopped/suspended time still counts.  This is not absolute: SIGKILL and
    SIGSTOP cannot be caught, and kernel/power actions (manual shutdown or
    reboot, SysRq, power loss) bypass user space entirely — see the ark
    user guide for the short residual list.  Every caller has already
    completed its mutations (state writes, credential ops, network lockdown)
    before reaching this point.
    """
    ignored = (
        signal.SIGINT,
        signal.SIGTERM,
        signal.SIGHUP,
        signal.SIGQUIT,
        signal.SIGTSTP,
        signal.SIGTTIN,
        signal.SIGTTOU,
        signal.SIGPIPE,
        signal.SIGUSR1,
        signal.SIGUSR2,
        signal.SIGALRM,
        signal.SIGVTALRM,
        signal.SIGPROF,
    )
    previous = {sig: signal.getsignal(sig) for sig in ignored}
    for sig in ignored:
        signal.signal(sig, signal.SIG_IGN)

    def say(text: str = "", *, end: str = "\n") -> None:
        # A closed terminal raises OSError (EIO) on write; the countdown
        # must survive it — the reboot syscall does not need the terminal.
        try:
            print(text, end=end, flush=True, file=sys.stderr)
        except (OSError, ValueError):
            pass

    try:
        # CLOCK_BOOTTIME counts suspended time (unlike CLOCK_MONOTONIC), so
        # SIGSTOP/suspend does not extend the delay beyond this deadline.
        clock = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
        deadline = time.clock_gettime(clock) + delay
        say()
        say(f"Rebooting in {delay} seconds — terminal signals ignored.")
        while True:
            remaining = deadline - time.clock_gettime(clock)
            if remaining <= 0:
                break
            say(f"  {math.ceil(remaining)}...", end="\r")
            time.sleep(min(1.0, remaining))
        say()

        # Persist brightness so systemd-backlight restores the correct level
        # on next boot.  Belt-and-suspenders: systemctl reboot also triggers
        # systemd-backlight save via ExecStop, but the raw syscall path
        # (force) bypasses it entirely — saving here covers both paths.
        # Second: sync flushes the page cache — raw reboot(2) bypasses
        # systemd's shutdown sync, so any unflushed write would be lost.
        # A missing binary must not abort the reboot: warn and continue.
        for argv, capture in (
            (["brightnessctl", "save"], True),
            (["sync"], False),
        ):
            try:
                subprocess.run(argv, check=False, capture_output=capture)
            except OSError as e:
                opslog.warn(f"could not run {argv[0]}: {e}")

        if force:
            # Raw reboot(2) syscall — no sudo required, works when systemd
            # is unresponsive or when the caller has dropped privileges.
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
    finally:
        for sig, handler in previous.items():
            if handler is not None:
                signal.signal(sig, handler)


LOG_COMMANDS: tuple[str, ...] = ("enable", "disable", "abort")
