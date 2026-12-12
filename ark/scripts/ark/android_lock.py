"""Host-side ADB lock (decision 9).

ADB reaches the phone through the packaged udev rule, not an `adb` group, and
`plugdev` is shared with the camera rules, so removing the user from the group
would not lock ADB. The lock is mask-plus-copy instead:

  * `/etc/udev/rules.d/52-ark-android.rules` is a mechanical transform of the
    packaged rule: GROUP root, MODE 0600, no uaccess tag.
  * `/etc/udev/rules.d/51-android.rules` becomes a /dev/null symlink, so the
    packaged rule no longer applies.
  * a `<nn>-ark-android-lock.rules` untag rule (slot discovered from the
    live rules layout) removes the `uaccess` tag that systemd's own
    `70-uaccess.rules` re-applies to Android devices after ark's copy —
    without it, `73-seat-late.rules` re-grants the seat user's ACL on
    every replayed or replugged event and the node never stays 600 root.
    The rule aims at MODE 0600; a node replayed from its packaged-rule
    state can settle at clean 660 root once extended ACLs are stripped,
    which the lock also accepts (see `_locked_node_failure`). Acceptance
    rests on account premises — single login user, clean root group, no
    other sudo-equivalent account — enforced by `account_findings()`.

This is runtime state, not deploy output: `ark enable` writes both files and
`ark disable` removes them. Nothing here is immutable. Phone-side debugging
from another host is out of scope (decision 21) — ark's boundary is the host.

`lock()`, `unlock()`, and `verify_locked()` are root-only (`verify_locked`
checks the target user's adb server processes). `state()` is a read-only
file probe an unprivileged `ark status` can call.
"""

from __future__ import annotations

import grp
import os
import pwd
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

import opslog

from ark import ArkError, _fsync_dir

# ── Paths ─────────────────────────────────────────────────────────────────────

PACKAGED = "/usr/lib/udev/rules.d/51-android.rules"
OURS = "/etc/udev/rules.d/52-ark-android.rules"
MASK = "/etc/udev/rules.d/51-android.rules"
RULES_DIR = "/etc/udev/rules.d"
LIB_RULES_DIR = "/usr/lib/udev/rules.d"
# Ark's uaccess-removal rule: `<nn>-ark-android-lock.rules` under
# RULES_DIR, nn discovered at runtime (see _untag_rule()).
UNTAG_SUFFIX = "-ark-android-lock.rules"
UNTAG_TEXT = (
    'ACTION!="remove", SUBSYSTEM=="usb", '
    'ENV{ID_DEBUG_APPLIANCE}=="android", TAG-="uaccess"\n'
    'ACTION!="remove", SUBSYSTEM=="usb", '
    'ENV{ID_USB_INTERFACES}=="*:ff4201:*", TAG-="uaccess"\n'
)
DEV_NULL = "/dev/null"
UNIT = "mdm-channel.service"

# Rule-shape check only: the packaged file dispatches with
# `ATTR{idVendor}!="..."` for most vendors and `=="..."` in a few matches.
# Node discovery uses the adb interface class instead, because vendor ids
# include non-phone hardware (e.g. Intel Bluetooth).
VENDOR_RE = re.compile(r'ATTR\{idVendor\}(?:==|!=)"([0-9a-fA-F]{4})"')
# The Android debug interface: class 0xff, subclass 0x42, protocol 0x01.
ADB_CLASS = ("ff", "42", "01")
# Named POSIX ACL entries (`user:mike:rw-`, `group:plugdev:rw-`); the
# `user::`/`group::` forms are the base owner/group entries, not named.
NAMED_ACL_RE = re.compile(r"^(user|group):([^:\s]+):", re.MULTILINE)
GROUP_ACL_RE = re.compile(r"^group::(\S+)", re.MULTILINE)
MASK_ACL_RE = re.compile(r"^mask::(\S+)", re.MULTILINE)
# Account-premise vocabulary for account_findings(): candidate
# root-equivalent group names (existence-filtered at runtime; Debian's
# operative one is sudo), non-login shell names, and the login.defs path
# whose UID_MIN is read at runtime (fallback: the Debian default).
ROOT_EQUIV_GROUPS = ("sudo", "admin", "wheel")
_NOLOGIN_SHELLS = {"nologin", "false"}
LOGIN_DEFS = "/etc/login.defs"
LOGIN_UID_FALLBACK = 1000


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


def _adds_android_uaccess(text: str) -> bool:
    """Whether a rules file re-tags Android devices with uaccess."""
    return 'TAG+="uaccess"' in text and any(
        tok in text for tok in ("ID_DEBUG_APPLIANCE", "ff4201", "ID_USB_INTERFACES")
    )


def _untag_rule() -> tuple[str, str]:
    """(filename, text) for the uaccess-removal rule; slot discovered live.

    The untag rule must sort lexically after every rules file that adds
    the uaccess tag to Android devices and before the seat-late grantor
    that acts on it. Rules filenames are distro conventions (this host:
    `70-uaccess.rules` adds, `73-seat-late.rules` grants), so derive the
    slot from the live merged listing instead of assuming a number:
    pick the first free `<nn>-ark-android-lock.rules` inside that
    window. An installed ark untag file with the wanted text is reused
    (idempotent re-lock); a foreign file with our suffix, or no fitting
    slot, is a hard error (fail closed — `lock()` and the enable plan
    both surface it before anything is written). A basename present in
    either rules dir counts as taken: an /etc file masks a same-named
    lib file, so reusing a name would shadow a distro rule.
    """
    etc_dir = Path(RULES_DIR)
    lib_dir = Path(LIB_RULES_DIR)
    try:
        installed = sorted(etc_dir.glob(f"*{UNTAG_SUFFIX}"))
    except OSError as e:
        raise AndroidLockError(f"cannot list {RULES_DIR}: {e}") from None
    for existing in installed:
        try:
            text = existing.read_text()
        except OSError as e:
            raise AndroidLockError(f"cannot read {existing}: {e}") from None
        if text == UNTAG_TEXT:
            return existing.name, UNTAG_TEXT
        raise AndroidLockError(
            f"{existing} exists with foreign content — refusing to "
            "replace it; remove it and retry"
        )
    taken: set[str] = set()
    effective: dict[str, Path] = {}
    for directory in (lib_dir, etc_dir):  # etc last: masks same-named lib
        try:
            entries = list(directory.glob("*.rules"))
        except OSError as e:
            raise AndroidLockError(f"cannot list {directory}: {e}") from None
        for entry in entries:
            taken.add(entry.name)
            effective[entry.name] = entry
    adders: list[str] = []
    triggers: list[str] = []
    for name, path in effective.items():
        try:
            text = path.read_text()
        except OSError as e:
            raise AndroidLockError(f"cannot read {path}: {e}") from None
        if _adds_android_uaccess(text):
            adders.append(name)
        if 'RUN{builtin}+="uaccess"' in text or "systemd-uaccess" in text:
            triggers.append(name)
    lower = max(adders) if adders else None
    upper = min(triggers) if triggers else None
    for prefix in range(100):
        candidate = f"{prefix:02d}{UNTAG_SUFFIX}"
        if candidate in taken:
            continue
        if lower is not None and candidate <= lower:
            continue
        if upper is not None and candidate >= upper:
            continue
        return candidate, UNTAG_TEXT
    raise AndroidLockError(
        "no free udev rules slot for the ark uaccess-removal rule"
        f" (after {lower or '—'}, before {upper or '—'}) — "
        "refusing to lock with an unsupported rules layout"
    )


def _untag_installed_paths() -> list[Path]:
    """Installed ark untag rule files under RULES_DIR (usually zero or one)."""
    return sorted(Path(RULES_DIR).glob(f"*{UNTAG_SUFFIX}"))


def _files_applied(wanted: str) -> bool:
    # Discovery first: an unsupported layout must fail the enable plan
    # even when nothing is applied yet (the mask check would shortcut).
    untag_name, _ = _untag_rule()
    if not _mask_is_ours():
        return False
    try:
        if Path(OURS).read_text() != wanted:
            return False
        return Path(RULES_DIR, untag_name).read_text() == UNTAG_TEXT
    except OSError:
        return False


def _atomic_write(path: str, text: str) -> None:
    """Write a rules file atomically, 0644 root:root."""
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".ark-{Path(path).name}.", dir=RULES_DIR)
    except OSError as e:
        raise AndroidLockError(f"cannot stage {path}: {e}") from None
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
            os.fchmod(fh.fileno(), 0o644)
        os.replace(tmp, path)
        _fsync_dir(RULES_DIR)
    except OSError as e:
        raise AndroidLockError(f"cannot write {path}: {e}") from None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _write_ours(text: str) -> None:
    """Write 52-ark-android.rules atomically, 0644 root:root."""
    _atomic_write(OURS, text)


def _write_untag(name: str, text: str) -> None:
    """Write the uaccess-removal rule atomically under RULES_DIR."""
    _atomic_write(str(Path(RULES_DIR, name)), text)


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

    With syspaths given, `udevadm settle` then waits (bounded) for the
    queued events to finish processing, so callers strip ACLs and
    verify against the settled state — trigger alone only queues, and
    stripping immediately races the uaccess builtin that the replayed
    event is about to run.
    """
    _run(["udevadm", "control", "--reload-rules"])
    for syspath in syspaths:
        _run(["udevadm", "trigger", "--action=add", syspath])
    if syspaths:
        _run(["udevadm", "settle", "--timeout=10"], timeout=15)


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


def _adb_server_running(user: str) -> bool:
    """Whether an adb server process runs for `user` (pgrep uid + comm).

    The lock used to probe with `adb devices` instead, but that starts a
    fresh server just to ask it about the phone, and a live transport is
    only possible from a server that survived `kill-server` — checking
    the process directly proves the same thing without resurrecting the
    daemon being locked away. Fail-closed: no pgrep, or an unexpected
    pgrep rc, raises rather than reading as "stopped".
    """
    if shutil.which("pgrep") is None:
        raise AndroidLockError("pgrep not found — cannot confirm adb server stopped")
    p = _run(["pgrep", "-u", user, "-x", "adb"], check=False)
    if p.returncode == 0:
        return True
    if p.returncode == 1:
        return False
    detail = (p.stderr or p.stdout).strip() or f"rc={p.returncode}"
    raise AndroidLockError(f"pgrep -u {user} -x adb failed: {detail}")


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


def _current_tags_have_uaccess(syspath: str) -> bool:
    """Whether the device's CURRENT_TAGS (latest event) include uaccess.

    CURRENT_TAGS, not the sticky DB TAGS: synthetic replays accumulate
    old tags in the DB entry while the event tag set is rebuilt per
    event — the grantor acts on the event set, so that is what the
    lock must prove clean. Fail-closed: a missing field raises.
    """
    p = _run(["udevadm", "info", syspath])
    for line in (p.stdout or "").splitlines():
        s = line.strip()
        if s.startswith("E: "):
            s = s[3:]
        if s.startswith("CURRENT_TAGS="):
            return "uaccess" in s.split("=", 1)[1].split(":")
    raise AndroidLockError(
        f"udevadm info for {syspath} has no CURRENT_TAGS — cannot "
        "confirm the uaccess tag is gone"
    )


def _acl_summary(node: str) -> tuple[list[str], str, str | None]:
    """(extended ACL entries, base group perms, mask perms) for a node.

    Entries are formatted `user:mike` / `group:plugdev`; the base group
    entry is the `group::` permissions and mask the `mask::` permissions
    (`None` when no mask entry exists). A getfacl failure is fatal: an
    unreadable ACL must never read as 'no ACL'.
    """
    p = _run(["getfacl", "-cp", node])
    out = p.stdout or ""
    entries = [f"{m.group(1)}:{m.group(2)}" for m in NAMED_ACL_RE.finditer(out)]
    group_m = GROUP_ACL_RE.search(out)
    mask_m = MASK_ACL_RE.search(out)
    return (
        entries,
        group_m.group(1) if group_m else "?",
        mask_m.group(1) if mask_m else None,
    )


def _extended_acl_entries(node: str) -> list[str]:
    """Named user/group ACL entries on a node (see `_acl_summary`)."""
    return _acl_summary(node)[0]


def _user_in_root_group(user: str) -> bool:
    """Whether `user` can open a group-root node via group permission."""
    try:
        pw = pwd.getpwnam(user)
        root_group = grp.getgrnam("root")
    except KeyError:
        raise AndroidLockError(
            f"cannot resolve user {user!r} or the root group — cannot prove"
            " the user is outside the root group"
        ) from None
    return pw.pw_gid == 0 or user in root_group.gr_mem


def _parse_login_uid_min(lines: Sequence[str]) -> int:
    """Last valid UID_MIN in login.defs lines, else the Debian fallback.

    UID_MIN is the machine's own policy for which uids count as login
    users, so it is read from /etc/login.defs at runtime rather than
    embedded here as a copy that can drift from useradd's behaviour.
    """
    value = LOGIN_UID_FALLBACK
    for line in lines:
        m = re.match(r"\s*UID_MIN\s+(\d+)", line)
        if m:
            candidate = int(m.group(1))
            if 0 < candidate < 65536:
                value = candidate
    return value


def _login_uid_min() -> int:
    try:
        lines = Path(LOGIN_DEFS).read_text().splitlines()
    except OSError:
        return LOGIN_UID_FALLBACK
    return _parse_login_uid_min(lines)


def account_findings(
    user: str,
    passwd_entries: Sequence[pwd.struct_passwd] | None = None,
    group_entries: Sequence[grp.struct_group] | None = None,
    login_uid_min: int | None = None,
) -> list[str]:
    """Account premises the clean-660 acceptance rests on (ADR 020).

    Findings (empty list = premise holds):

    * a non-root account in the root group — it opens a clean 660 node
      through group permission, which `_locked_node_failure` cannot see
      because it only judges the target user;
    * a uid-0 alias account, or another account in a sudo-equivalent
      group (sudo/admin/wheel when present) — root-equivalent for both
      600 and 660, and enable removes sudo only from the target user;
    * a second login-capable user — a single-operator policy premise
      (ADR 020 revisit trigger), even though node permissions alone
      deny them.

    The login threshold is the machine's UID_MIN from /etc/login.defs
    (see `_login_uid_min`); the special `nobody` account is excluded by
    name. Setgid-root and file-capability binaries are deliberately
    not screened — accepted residual risk (ADR 020).
    """
    entries = list(pwd.getpwall()) if passwd_entries is None else list(passwd_entries)
    groups = list(grp.getgrall()) if group_entries is None else list(group_entries)
    if login_uid_min is None:
        login_uid_min = _login_uid_min()
    findings: list[str] = []
    if user not in {e.pw_name for e in entries}:
        findings.append(f"cannot resolve user {user!r} — cannot prove account premise")
    root_group = next((g for g in groups if g.gr_name == "root"), None)
    if root_group is None:
        findings.append("root group missing — cannot prove account premise")
        root_members: set[str] = set()
    else:
        root_members = set(root_group.gr_mem)
    for entry in entries:
        name = entry.pw_name
        if name != "root" and entry.pw_uid == 0:
            findings.append(f"uid0 alias '{name}'")
        if name != "root" and (entry.pw_gid == 0 or name in root_members):
            findings.append(f"'{name}' in root group")
        if name not in (user, "root"):
            for group_name in ROOT_EQUIV_GROUPS:
                group = next((g for g in groups if g.gr_name == group_name), None)
                if group is not None and (
                    entry.pw_gid == group.gr_gid or name in group.gr_mem
                ):
                    findings.append(f"'{name}' in {group_name} group")
        if (
            name != user
            and name != "nobody"
            and entry.pw_uid >= login_uid_min
            and Path(entry.pw_shell).name not in _NOLOGIN_SHELLS
        ):
            findings.append(f"second login user '{name}'")
    return findings


def _locked_node_failure(node: str, syspath: str, allow_group: bool) -> str:
    """Failure detail for one node, or "" when the node is locked.

    Locked means: owner root, group root, mode 600 — or 660 when
    `allow_group` (the target user is outside the root group) — with no
    extended ACL entries and no uaccess tag in the current event. The
    installed rule aims at 600, but a node replayed from its
    packaged-rule state keeps the packaged rule's `group::rw-` base
    entry; `setfacl -b` removes the mask that hid it, so the node
    settles at clean 660 root. Both spellings deny the target user.
    """
    want = "600 root or 660 root" if allow_group else "600 root"
    p = _run(["stat", "-c", "%a %U %G", node], check=False)
    got = (p.stdout or "").strip()
    if p.returncode != 0:
        return f"{node} is {got or 'missing'}, want {want}"
    entries, group_perm, mask_perm = _acl_summary(node)
    allowed = {"600 root root"}
    if allow_group:
        allowed.add("660 root root")
    if got not in allowed:
        acl = ", ".join(entries) if entries else "none"
        mask = f" mask::{mask_perm}" if mask_perm else ""
        return (
            f"{node} is {got}, want {want}"
            f" (extended ACL: {acl}; group::{group_perm}{mask})"
        )
    if entries:
        return f"{node} still grants extended ACL access to {', '.join(entries)}"
    if _current_tags_have_uaccess(syspath):
        return f"{node} still tagged uaccess in current udev event"
    return ""


def _strip_node_acls(nodes: list[str]) -> None:
    """Remove extended ACLs left on nodes by the old uaccess grant.

    Convergence, not a second source of truth: the replayed udev event
    already applied the root-only rule, but extended ACLs logind granted
    at plug-in under the packaged rule have no uaccess tag in the new
    rule to revoke them, and udev leaves existing ACLs alone — the node
    keeps granting the user access. Stripping them aligns the live node
    with the installed rule; future plug-ins get no ACL because neither
    ark's copy nor the untag rule (see `_untag_rule`) leaves a uaccess
    tag for the seat-late grantor to act on. Note `setfacl -b` retains
    the base group entry, so a stripped node can settle at 660 root
    (the packaged rule's `group::rw-`, unmasked) instead of the aimed-
    for 600 root; `_locked_node_failure` accepts both clean states.
    Fail-closed via `_run` check. A node that vanished mid-probe is
    skipped.
    """
    for node in nodes:
        if not os.path.exists(node) or not _extended_acl_entries(node):
            continue
        _run(["setfacl", "-b", node])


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
    """Wait for the root-only rule to apply, then prove no adb server lives.

    `udevadm trigger` only queues the replayed event, so poll the node
    itself first via `_locked_node_failure` (aiming at mode 600 root,
    clean 660 root accepted when `user` is outside the root group, with
    extended-ACL entries and base group/mask perms reported in the
    failure detail — stat's group digit alone can mislead either way),
    and no uaccess tag in the device's current udev event (a clean ACL
    today means nothing if the next event re-grants — see
    `_current_tags_have_uaccess`).
    Only once nodes are clean must no adb server process for `user`
    remain — a surviving server keeps its USB fd regardless of node
    permissions — re-killing and retrying. Fail closed on timeout with
    the last detail, in verify_locked()'s message shapes.
    """
    try:
        allow_group = not _user_in_root_group(user)
    except AndroidLockError as e:
        return False, str(e)
    last = "not probed"
    for attempt in range(20):
        detail = ""
        for node, syspath in _android_devices():
            try:
                detail = _locked_node_failure(node, syspath, allow_group)
            except AndroidLockError as e:
                detail = str(e)
            if detail:
                break
        if detail:
            last = detail
        else:
            try:
                running = _adb_server_running(user)
            except AndroidLockError as e:
                return False, str(e)
            if not running:
                return True, ""
            last = f"adb server still running for {user}"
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
    findings = account_findings(user)
    if findings:
        raise AndroidLockError(
            "ADB host lock refused — accounts break the lock premise: "
            + "; ".join(findings)
        )
    wanted = render(_packaged_text())
    validate_rules(wanted)
    untag_name, untag_text = _untag_rule()
    validate_rules(untag_text)
    changed = not _files_applied(wanted)
    _stop_channel(user)
    if changed:
        _write_ours(wanted)
        _write_untag(untag_name, untag_text)
        _install_mask()
        _reload_udev([syspath for _node, syspath in _android_devices()])
    # Converge live nodes: drop stale uaccess ACLs (see _strip_node_acls).
    _strip_node_acls(_android_nodes())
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
    untag_paths: list[str] = []
    for match in _untag_installed_paths():
        try:
            text = match.read_text()
        except OSError as e:
            raise AndroidLockError(f"cannot read {match}: {e}") from None
        if text != UNTAG_TEXT:
            raise AndroidLockError(
                f"{match} exists and is not the ark untag rule — refusing "
                "to remove a foreign rule"
            )
        untag_paths.append(str(match))
    changed = False
    if _mask_is_ours():
        changed |= _unlink(MASK)
    if os.path.lexists(OURS):
        changed |= _unlink(OURS)
    for untag_path in untag_paths:
        changed |= _unlink(untag_path)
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
        untag_name, _ = _untag_rule()
    except AndroidLockError as e:
        return False, str(e)
    untag_path = Path(RULES_DIR, untag_name)
    try:
        untag = untag_path.read_text()
    except OSError as e:
        return False, f"{untag_path} unreadable: {e}"
    if untag != UNTAG_TEXT:
        return False, f"{untag_path} does not match the ark untag rule"

    devices = _android_devices()
    nodes = [node for node, _syspath in devices]
    try:
        allow_group = not _user_in_root_group(user)
        for node, syspath in devices:
            if not os.path.exists(node):  # unplugged mid-probe
                continue
            detail = _locked_node_failure(node, syspath, allow_group)
            if detail:
                return False, detail
    except AndroidLockError as e:
        return False, str(e)

    try:
        running = _adb_server_running(user)
    except AndroidLockError as e:
        return False, str(e)
    if running:
        return False, f"adb server still running for {user}"
    if nodes:
        return True, f"{len(nodes)} android node(s) root-only, adb server stopped"
    return True, "masked and root-only (no phone attached), adb server stopped"


def _verify_unlocked(user: str) -> tuple[bool, str]:
    if os.path.lexists(MASK):
        return False, f"{MASK} is still present"
    if os.path.lexists(OURS):
        return False, f"{OURS} is still present"
    for untag_path in _untag_installed_paths():
        return False, f"{untag_path} is still present"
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
        untag_paths = _untag_installed_paths()
        untag_ours = any(p.read_text() == UNTAG_TEXT for p in untag_paths)
    except OSError:
        return "unknown"
    if mask_ours and ours_present and untag_ours:
        return "locked"
    if not mask_present and not ours_present and not untag_paths:
        return "unlocked"
    return "unknown"
