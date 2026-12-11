"""Host-side ADB lock (decision 9).

ADB reaches the phone through the packaged udev rule, not an `adb` group, and
`plugdev` is shared with the camera rules, so removing the user from the group
would not lock ADB. The lock is mask-plus-copy instead:

  * `/etc/udev/rules.d/52-ark-android.rules` is a mechanical transform of the
    packaged rule: GROUP root, MODE 0600, no uaccess tag.
  * `/etc/udev/rules.d/51-android.rules` becomes a /dev/null symlink, so the
    packaged rule no longer applies.

This is runtime state, not deploy output: `ark enable` writes both files and
`ark disable` removes them. Nothing here is immutable. Phone-side debugging
from another host is out of scope (decision 21) — ark's boundary is the host.

`lock()`, `unlock()`, and `verify_locked()` are root-only (the last runs adb
as the target user). `state()` is a read-only file probe an unprivileged
`ark status` can call.
"""

from __future__ import annotations

import os
import pwd
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import opslog

from ark import ArkError, _fsync_dir

# ── Paths ─────────────────────────────────────────────────────────────────────

PACKAGED = "/usr/lib/udev/rules.d/51-android.rules"
OURS = "/etc/udev/rules.d/52-ark-android.rules"
MASK = "/etc/udev/rules.d/51-android.rules"
RULES_DIR = "/etc/udev/rules.d"
DEV_NULL = "/dev/null"
UNIT = "mdm-channel.service"

# Rule-shape check only: the packaged file dispatches with
# `ATTR{idVendor}!="..."` for most vendors and `=="..."` in a few matches.
# Node discovery uses the adb interface class instead, because vendor ids
# include non-phone hardware (e.g. Intel Bluetooth).
VENDOR_RE = re.compile(r'ATTR\{idVendor\}(?:==|!=)"([0-9a-fA-F]{4})"')
# The Android debug interface: class 0xff, subclass 0x42, protocol 0x01.
ADB_CLASS = ("ff", "42", "01")
# A named POSIX ACL entry (`user:mike:rw-`); `user::rw-` is the owner entry.
NAMED_ACL_RE = re.compile(r"^user:([^:\s]+):", re.MULTILINE)


class AndroidLockError(ArkError):
    """Fatal ADB host-lock failure with a user-facing message."""


# ── Process helpers ───────────────────────────────────────────────────────────


def _run(
    argv: list[str], *, check: bool = True, timeout: int | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        p = subprocess.run(
            argv, capture_output=True, text=True, check=False, timeout=timeout
        )
    except OSError as e:
        raise AndroidLockError(f"cannot run {argv[0]}: {e}") from None
    except subprocess.TimeoutExpired:
        raise AndroidLockError(f"{' '.join(argv)} timed out after {timeout}s") from None
    if check and p.returncode != 0:
        detail = (p.stderr or p.stdout).strip() or f"rc={p.returncode}"
        raise AndroidLockError(f"{' '.join(argv)} failed: {detail}")
    return p


def _require_root() -> None:
    if os.geteuid() != 0:
        raise AndroidLockError(
            f"ADB host lock must run as root (sudo) — got euid {os.geteuid()}"
        )


def _user_env(user: str) -> list[str]:
    """Environment assignments for running a command as `user`."""
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        raise AndroidLockError(f"unknown user {user!r}") from None
    runtime = f"/run/user/{pw.pw_uid}"
    return [
        f"HOME={pw.pw_dir}",
        f"XDG_RUNTIME_DIR={runtime}",
        f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
    ]


def _user_systemctl(user: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run `systemctl --user` against `user`'s manager (a system manager
    cannot see mdm-channel.service: it is a user unit)."""
    return _run(
        ["sudo", "-u", user, "env", *_user_env(user), "systemctl", "--user", *args],
        check=False,
    )


def _channel_absent(detail: str) -> bool:
    """True when the user manager or the unit is simply not there."""
    markers = (
        "Failed to connect to bus",
        "No medium found",
        "not loaded",
        "not found",
    )
    return any(m in detail for m in markers)


def adb_as_user(
    user: str, *args: str, timeout: int | None = None
) -> subprocess.CompletedProcess[str]:
    return _run(
        ["sudo", "-n", "-u", user, "env", *_user_env(user), "adb", *args],
        check=False,
        timeout=timeout,
    )


# ── Rule transform ────────────────────────────────────────────────────────────


def render(text: str) -> str:
    """Transform the packaged rule into the restrictive copy (pure).

    Mechanical, never per-vendor: the packaged file changes with udev
    updates, so an attribute spelling or ordering we do not recognise is a
    hard error (fail closed) instead of a half-applied lock.
    """
    lines_before = len(text.splitlines())
    vendors_before = VENDOR_RE.findall(text)

    out = text.replace('GROUP="plugdev"', 'GROUP="root"')
    out = out.replace('MODE="0660"', 'MODE="0600"')
    # The tag may sit mid-rule (packaged 51-android.rules:1101) or first.
    out = re.sub(r',\s*TAG\+="uaccess"', "", out)
    out = re.sub(r'TAG\+="uaccess",\s*', "", out)

    if re.search(r"plugdev|0660|uaccess", out):
        raise AndroidLockError(
            f"{PACKAGED} still carries plugdev/0660/uaccess after the "
            "transform (packaged rule layout changed)"
        )
    if (
        len(out.splitlines()) != lines_before
        or VENDOR_RE.findall(out) != vendors_before
    ):
        raise AndroidLockError(
            f"{PACKAGED} changed shape under the transform — refusing to lock"
        )
    return out


def validate_rules(text: str) -> None:
    """Pre-write check: `udevadm verify` on a temp copy of the rendered rule.

    Writes the exact text to a mkstemp file in /tmp (never under RULES_DIR),
    runs `udevadm verify <file>` with check=True, and always unlinks the
    temp file; never reloads udev. Raises
    AndroidLockError on verify failure, so `lock()` fails before any
    change. When udevadm is absent, logs a warning and returns unverified
    instead of blocking.
    """
    if shutil.which("udevadm") is None:
        opslog.warn("udevadm not found — udev rules unverified")
        return
    fd, tmp_name = tempfile.mkstemp(dir="/tmp", prefix="ark-android-", suffix=".rules")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        try:
            subprocess.run(
                ["udevadm", "verify", tmp_name],
                check=True,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError:
            opslog.warn("udevadm not found — udev rules unverified")
        except subprocess.CalledProcessError as e:
            detail = ((e.stderr or "") + (e.stdout or "")).strip() or (
                f"rc={e.returncode}"
            )
            raise AndroidLockError(f"udevadm verify failed: {detail}") from None
        except OSError as e:
            raise AndroidLockError(f"cannot run udevadm verify: {e}") from None
    finally:
        tmp.unlink(missing_ok=True)


def _packaged_text() -> str:
    try:
        return Path(PACKAGED).read_text()
    except OSError as e:
        raise AndroidLockError(
            f"packaged udev rule missing ({PACKAGED}): {e} — install the "
            "android-udev-rules package"
        ) from None


# ── Rule files ────────────────────────────────────────────────────────────────


def _mask_is_ours() -> bool:
    return os.path.islink(MASK) and os.readlink(MASK) == DEV_NULL


def _files_applied(wanted: str) -> bool:
    if not _mask_is_ours():
        return False
    try:
        return Path(OURS).read_text() == wanted
    except OSError:
        return False


def _write_ours(text: str) -> None:
    """Write 52-ark-android.rules atomically, 0644 root:root."""
    try:
        fd, tmp = tempfile.mkstemp(prefix=".52-ark-android.", dir=RULES_DIR)
    except OSError as e:
        raise AndroidLockError(f"cannot stage {OURS}: {e}") from None
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
            os.fchmod(fh.fileno(), 0o644)
        os.replace(tmp, OURS)
        _fsync_dir(RULES_DIR)
    except OSError as e:
        raise AndroidLockError(f"cannot write {OURS}: {e}") from None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _unlink(path: str) -> bool:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    except OSError as e:
        raise AndroidLockError(f"cannot remove {path}: {e}") from None
    return True


def _install_mask() -> None:
    if _mask_is_ours():
        return
    if os.path.lexists(MASK):
        target = os.readlink(MASK) if os.path.islink(MASK) else "a regular file"
        raise AndroidLockError(
            f"{MASK} already exists as {target} — refusing to replace a "
            "foreign rule; remove it and retry"
        )
    try:
        os.symlink(DEV_NULL, MASK)
    except OSError as e:
        raise AndroidLockError(f"cannot mask {MASK}: {e}") from None


def _reload_udev(syspaths: list[str]) -> None:
    """Reload rules, then replay `add` for each given device syspath.

    The packaged android rules (and ark's copy of them) skip `change`
    events outright (`ACTION!="add", ACTION!="bind", GOTO=...`), so the
    usual `trigger --action=change` never re-applies permissions to an
    already-connected phone. Replaying `add` — the coldplug event — for
    just the android device syspaths makes udev re-run the installed
    rules without a physical replug; whichever file set is in place
    (ark's 52 on lock, the packaged rule on unlock) then applies.
    An empty list (no phone attached) reloads only: the rules still
    govern the phone's next real plug-in.
    """
    _run(["udevadm", "control", "--reload-rules"])
    for syspath in syspaths:
        _run(["udevadm", "trigger", "--action=add", syspath])


# ── Channel + adb ─────────────────────────────────────────────────────────────


def _stop_channel(user: str) -> None:
    """Stop and disable the watcher so it cannot re-arm reverse forwards."""
    for verb in ("stop", "disable"):
        p = _user_systemctl(user, verb, UNIT)
        if p.returncode == 0:
            continue
        detail = (p.stderr or p.stdout).strip() or f"rc={p.returncode}"
        if _channel_absent(detail):
            continue
        raise AndroidLockError(f"systemctl --user {verb} {UNIT} failed: {detail}")


def _start_channel(user: str) -> None:
    p = _user_systemctl(user, "enable", "--now", UNIT)
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip() or f"rc={p.returncode}"
        raise AndroidLockError(
            f"systemctl --user enable --now {UNIT} failed: {detail} — the "
            "reverse channel must be back before disable closes the gate"
        )


def _kill_adb(user: str) -> bool:
    """Drop the user's adb server: a live server keeps the USB fd open, so
    the udev change alone would not stop it until the next reboot. Returns
    whether kill-server confirmed; callers that ignore the result keep the
    old fire-and-forget behaviour (unlock), lock() retries on False."""
    return adb_as_user(user, "kill-server").returncode == 0


def _adb_rows(user: str) -> list[tuple[str, str]]:
    p = adb_as_user(user, "devices")
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip() or f"rc={p.returncode}"
        raise AndroidLockError(f"adb devices failed as {user}: {detail}")
    rows: list[tuple[str, str]] = []
    for line in (p.stdout or "").splitlines():
        if not line.strip() or line.startswith("List of devices"):
            continue
        if line.startswith("*"):  # daemon startup chatter
            continue
        serial, _, state = line.partition("\t")
        rows.append((serial.strip(), state.strip()))
    return rows


# ── Device nodes ──────────────────────────────────────────────────────────────


def _android_devices() -> list[tuple[str, str]]:
    """(device node, syspath) pairs exposing the adb interface (ff/42/01).

    Interface class, not vendor id: the packaged vendor list also covers
    non-phone hardware, so a vendor match would inspect the wrong node.
    Empty when no phone is in debug mode — callers treat that as
    "not attached", never as a failure. The syspath is the device's
    `/sys/bus/usb/devices/<port>` entry, for targeted udev re-triggers.
    """
    base = Path("/sys/bus/usb/devices")
    try:
        entries = os.listdir(base)
    except OSError:
        return []
    devices: dict[str, str] = {}
    for entry in entries:
        if ":" not in entry:  # interfaces are named `<device>:<cfg>.<if>`
            continue
        intf = base / entry
        try:
            iface = (
                (intf / "bInterfaceClass").read_text().strip().lower(),
                (intf / "bInterfaceSubClass").read_text().strip().lower(),
                (intf / "bInterfaceProtocol").read_text().strip().lower(),
            )
        except OSError:
            continue
        if iface != ADB_CLASS:
            continue
        dev = base / entry.split(":", 1)[0]
        try:
            bus = int((dev / "busnum").read_text().strip())
            num = int((dev / "devnum").read_text().strip())
        except (OSError, ValueError):
            continue
        node = f"/dev/bus/usb/{bus:03d}/{num:03d}"
        if os.path.exists(node):
            devices.setdefault(node, str(dev))
    return sorted(devices.items())


def _android_nodes() -> list[str]:
    """Device nodes exposing the adb interface (see `_android_devices`)."""
    return [node for node, _syspath in _android_devices()]


def _named_acl(node: str) -> list[str]:
    """Named POSIX ACL entries on a node. A getfacl failure is fatal: an
    unreadable ACL must never read as 'no ACL'."""
    p = _run(["getfacl", "-cp", node])
    return [m.group(1) for m in NAMED_ACL_RE.finditer(p.stdout or "")]


def _wait_nodes_restored(nodes: list[str]) -> tuple[bool, str]:
    """Wait for the packaged rule to re-apply MODE 0660 GROUP plugdev."""
    last = "not probed"
    for _ in range(10):
        last = ""
        for node in nodes:
            p = _run(["stat", "-c", "%a %G", node], check=False)
            got = (p.stdout or "").strip()
            if p.returncode != 0 or got != "660 plugdev":
                last = f"{node} is {got or 'missing'}, want 660 plugdev"
                break
        if not last:
            return True, ""
        time.sleep(0.5)
    return False, last


def _wait_locked(user: str) -> tuple[bool, str]:
    """Wait for udev to apply the root-only rule, then prove adb is blind.

    `udevadm trigger` only queues the replayed event, so an
    instant verify can race its processing: a fresh adb server
    started by the probe still opens the not-yet-changed node and
    lists the phone. Poll the node itself first (mode 600 root,
    no named ACL); only once it is
    root-only must adb see no device, re-killing a surviving old server
    (which keeps its USB fd) and retrying. Fail closed on timeout with
    the last detail, in verify_locked()'s message shapes.
    """
    last = "not probed"
    for attempt in range(20):
        detail = ""
        for node in _android_nodes():
            p = _run(["stat", "-c", "%a %G", node], check=False)
            got = (p.stdout or "").strip()
            if p.returncode != 0 or got != "600 root":
                detail = f"{node} is {got or 'missing'}, want 600 root"
                break
            try:
                users = _named_acl(node)
            except AndroidLockError as e:
                detail = str(e)
                break
            if users:
                detail = f"{node} still grants ACL access to {', '.join(users)}"
                break
        if detail:
            last = detail
        else:
            try:
                rows = _adb_rows(user)
            except AndroidLockError as e:
                return False, str(e)
            live = [serial for serial, state in rows if state == "device"]
            if not live:
                return True, ""
            last = "adb still reaches device(s): " + ", ".join(live)
            if not _kill_adb(user):
                last += "; adb kill-server failed"
        if attempt == 19:
            break
        time.sleep(0.5)
    return False, last


# ── Public flow ───────────────────────────────────────────────────────────────


def lock(user: str) -> bool:
    """Lock ADB on the host. True when the rule files changed; False when
    they were already in place (the channel and adb are re-converged)."""
    _require_root()
    wanted = render(_packaged_text())
    validate_rules(wanted)
    changed = not _files_applied(wanted)
    _stop_channel(user)
    if changed:
        _write_ours(wanted)
        _install_mask()
        _reload_udev([syspath for _node, syspath in _android_devices()])
    _kill_adb(user)
    ok, detail = _wait_locked(user)
    if not ok:
        raise AndroidLockError(f"ADB host lock incomplete: {detail}")
    ok, detail = verify_locked(user)
    if not ok:
        raise AndroidLockError(f"ADB host lock incomplete: {detail}")
    return changed


def unlock(user: str) -> bool:
    """Undo the host lock and bring the reverse channel back. True when the
    rule files changed. Fails closed: the channel being active is part of the
    unlock, so a partial unlock raises instead of closing the gate."""
    _require_root()
    if os.path.lexists(MASK) and not _mask_is_ours():
        raise AndroidLockError(
            f"{MASK} exists and is not the ark {DEV_NULL} mask — refusing to "
            "remove a foreign rule"
        )
    changed = False
    if _mask_is_ours():
        changed |= _unlink(MASK)
    if os.path.lexists(OURS):
        changed |= _unlink(OURS)
    if changed:
        _reload_udev([syspath for _node, syspath in _android_devices()])
    # A server started while the node was root-only cannot see the device;
    # drop it so the channel's `adb reverse` starts a server that can.
    _kill_adb(user)
    _start_channel(user)
    ok, detail = _verify_unlocked(user)
    if not ok:
        raise AndroidLockError(f"ADB host unlock incomplete: {detail}")
    return changed


def verify_locked(user: str) -> tuple[bool, str]:
    """(ok, detail). Root-only: it runs adb as `user`."""
    try:
        wanted = render(_packaged_text())
    except AndroidLockError as e:
        return False, str(e)
    if not _mask_is_ours():
        return False, f"{MASK} is not a symlink to {DEV_NULL}"
    try:
        ours = Path(OURS).read_text()
    except OSError as e:
        return False, f"{OURS} unreadable: {e}"
    if ours != wanted:
        return False, f"{OURS} does not match the current packaged rule"

    try:
        rows = _adb_rows(user)
    except AndroidLockError as e:
        return False, str(e)
    live = [serial for serial, state in rows if state == "device"]
    if live:
        return False, "adb still reaches device(s): " + ", ".join(live)

    nodes = _android_nodes()
    try:
        for node in nodes:
            if not os.path.exists(node):  # unplugged mid-probe
                continue
            users = _named_acl(node)
            if users:
                return False, f"{node} still grants ACL access to {', '.join(users)}"
    except AndroidLockError as e:
        return False, str(e)
    if nodes:
        return True, f"{len(nodes)} android node(s) root-only, adb sees no device"
    return True, "masked and root-only (no phone attached)"


def _verify_unlocked(user: str) -> tuple[bool, str]:
    if os.path.lexists(MASK):
        return False, f"{MASK} is still present"
    if os.path.lexists(OURS):
        return False, f"{OURS} is still present"
    try:
        _packaged_text()
    except AndroidLockError as e:
        return False, str(e)
    p = _user_systemctl(user, "is-active", UNIT)
    active = (p.stdout or "").strip()
    if p.returncode != 0 or active != "active":
        return False, f"{UNIT} is {active or 'inactive'}"
    nodes = _android_nodes()
    if nodes:
        ok, detail = _wait_nodes_restored(nodes)
        if not ok:
            return False, detail
    return True, f"{UNIT} active" + (", packaged rule restored" if nodes else "")


def state() -> str:
    """locked | unlocked | unknown. Read-only; safe unprivileged."""
    try:
        mask_ours = _mask_is_ours()
        mask_present = os.path.lexists(MASK)
        ours_present = os.path.lexists(OURS)
    except OSError:
        return "unknown"
    if mask_ours and ours_present:
        return "locked"
    if not mask_present and not ours_present:
        return "unlocked"
    return "unknown"
