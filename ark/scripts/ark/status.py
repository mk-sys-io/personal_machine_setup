from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict

import mode
import netmgr
import netmgr.health
import netmgr.namespace
import netmgr.wrappers
from cask import lib

from ark import (
    ARK_DATA_DIR,
    LOG_COMMANDS,
    STATE_FILE,
    TOMBSTONE_FILE,
    ArkError,
    StateCorruptError,
    _format_remaining,
    _get_user,
    _snapshots_with_prefix,
    android_lock,
    headwind,
    read_state,
    read_tombstone,
)

_STATUS_SECTIONS = (
    ("mode_and_access", "Mode and access"),
    ("lockdown", "Lockdown state"),
    ("network", "Network enforcement"),
    ("namespace", "Internet namespace"),
    ("timelock", "Timelock"),
    ("browser_policies", "Browser policies"),
)

_GLYPH = {"pass": "\u2713", "fail": "\u2717", "warn": "\u26a0", "info": "\u2139"}
_ANSI = {"pass": "\033[32m", "fail": "\033[31m", "warn": "\033[33m", "info": "\033[36m"}
_RESET = "\033[0m"
_TIMELOCK_GLYPH = "\u23f3"


class StatusRow(TypedDict):
    state: str
    label: str
    value: str
    hint: str | None
    detail: list[str] | None


def _status_row(
    state: str,
    label: str,
    value: str,
    hint: str | None = None,
    detail: list[str] | None = None,
) -> StatusRow:
    return {
        "state": state,
        "label": label,
        "value": value,
        "hint": hint,
        "detail": detail,
    }


def _user_in_sudo(user: str) -> bool | None:
    """True when `user` is in the sudo group; None when unprobeable."""
    try:
        r = subprocess.run(
            ["groups", user], capture_output=True, text=True, check=False, timeout=10
        )
    except (subprocess.SubprocessError, OSError):
        return None
    return "sudo" in r.stdout.split()


def _svc_active(unit: str) -> bool:
    try:
        r = subprocess.run(
            ["systemctl", "is-active", "--quiet", unit],
            capture_output=True,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return r.returncode == 0


def _enable_end_status() -> str | None:
    """enable.log's gate-protocol END marker: "OK"/"FAILED", None if absent.

    Reads the `=== END enable: <status> ===` marker, not incidental log
    content — the same markers that form the abort-gate protocol. Only ever
    used to classify an ARMED gate (enable.json present); never as the gate
    verdict itself. Unreadable/missing log → None (caller falls back to the
    mode-based classification).
    """
    path = Path(f"{ARK_DATA_DIR}/logs/enable.log")
    if not path.is_file():
        return None
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None
    marker = re.compile(r"^=== END enable: (\w+) ===$")
    for line in lines:
        match = marker.match(line)
        if match:
            return match.group(1)
    return None


def _probe(path: str) -> str:
    """present | missing | unreadable (PermissionError and other OSError)."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    return "present"


def _gate_report(
    gate: str = STATE_FILE,
    tombstone: str = TOMBSTONE_FILE,
    list_snapshots: Callable[[], set[str]] | None = None,
) -> tuple[str, dict[str, object] | None, str | None, str | None]:
    """Abort-gate verdict: (verdict, tombstone, snapshot_id, detail).

    Verdicts: "ARMED" | "CLOSED" | "UNKNOWN" | "NEVER" | "UNREADABLE" |
    "UNPROBEABLE". Branch order is exact; never uses Path.is_file().
    """
    # 1. Gate present → ARMED. Parse failure keeps the verdict, flagged in detail.
    if _probe(gate) == "present":
        snapshot_id: str | None = None
        detail: str | None = None
        try:
            state = read_state(gate)
        except StateCorruptError:
            detail = "enable.json unreadable/corrupt"
            state = None
        except ArkError:
            state = None
        if state is not None:
            snapshot_id = state["snapshot_id"]
        return ("ARMED", None, snapshot_id, detail)
    # 2. Gate exists but cannot be read → UNREADABLE, not ARMED, not disarmed.
    if _probe(gate) == "unreadable":
        return ("UNREADABLE", None, None, f"cannot read {gate}")
    # 3. Tombstone exists but cannot be read → UNREADABLE.
    if _probe(tombstone) == "unreadable":
        return ("UNREADABLE", None, None, f"cannot read {tombstone}")
    # 4. Tombstone present: CLOSED; corrupt/partial counts as absent (D7).
    if _probe(tombstone) == "present":
        data = read_tombstone(path=tombstone)
        if isinstance(data, dict):
            return ("CLOSED", data, None, None)
    # 5. Both absent: distinguish UNKNOWN (snapshot exists) from NEVER.
    lister = list_snapshots or (lambda: _snapshots_with_prefix(timeout=10))
    try:
        names = lister()
    except ArkError as e:
        return ("UNPROBEABLE", None, None, str(e))
    if names:
        return ("UNKNOWN", None, None, ", ".join(sorted(names)))
    return ("NEVER", None, None, None)


def _abort_end_status() -> str | None:
    """abort.log's END marker: LAST `=== END abort: <status> ===`.

    "unreadable" when the log cannot be read, None when missing or no marker.
    """
    path = f"{ARK_DATA_DIR}/logs/abort.log"
    probe = _probe(path)
    if probe == "unreadable":
        return "unreadable"
    if probe == "missing":
        return None
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return "unreadable"
    marker = re.compile(r"^=== END abort: (\w+) ===$")
    result: str | None = None
    for line in lines:
        match = marker.match(line)
        if match:
            result = match.group(1)
    return result


def _last_transition() -> tuple[str, str] | None:
    """Most recent enable/disable/abort END marker: (command, status).

    Presentation-only — never affects the verdict or exit code. No END
    marker in the newest log means the transition was interrupted.
    """
    logs_dir = Path(f"{ARK_DATA_DIR}/logs")
    newest: Path | None = None
    newest_mtime = -1.0
    for name in LOG_COMMANDS:
        path = logs_dir / f"{name}.log"
        if not path.is_file():
            continue
        mtime = path.stat().st_mtime
        if mtime > newest_mtime:
            newest = path
            newest_mtime = mtime
    if newest is None:
        return None
    try:
        lines = newest.read_text().splitlines()
    except OSError:
        return None
    marker = re.compile(r"^=== END (\w+): (\w+) ===$")
    for line in lines:
        match = marker.match(line)
        if match:
            return (match.group(1), match.group(2))
    return (newest.stem, "interrupted")


def cmd_status(args: argparse.Namespace) -> int:
    """One-shot live status report. Read-only: never configures opslog (a
    session here would create a stray status.log). Exit 0 when no enforced
    check fails."""
    now = int(time.time())
    checked_at = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(now))
    user = _get_user()
    use_color = (
        sys.stdout.isatty()
        and not args.plain
        and "NO_COLOR" not in os.environ
        and os.environ.get("TERM") != "dumb"
    )

    try:
        current_mode = mode.read()
    except mode.ModeError as e:
        if args.json:
            print(json.dumps({"ok": False, "error": str(e)}, indent=2))
            return 1
        _render_status_text(
            {k: [] for k, _ in _STATUS_SECTIONS}
            | {
                "mode_and_access": [
                    _status_row("fail", "Mode", "unreadable", hint=str(e))
                ]
            },
            [],
            None,
            {"pass": 0, "warn": 0, "fail": 1, "info": 0},
            checked_at=checked_at,
            color=use_color,
        )
        return 1

    restricted = current_mode != "unrestricted"
    summary: dict[str, int] = {"pass": 0, "warn": 0, "fail": 0, "info": 0}
    sections: dict[str, list[StatusRow]] = {k: [] for k, _ in _STATUS_SECTIONS}

    def add(
        section: str,
        state: str,
        label: str,
        value: str,
        hint: str | None = None,
        detail: list[str] | None = None,
    ) -> None:
        sections[section].append(_status_row(state, label, value, hint, detail))
        summary[state] += 1

    # ── Mode and access ──
    if restricted:
        add("mode_and_access", "pass", "Mode", f"{current_mode} lockdown active")
    else:
        add("mode_and_access", "pass", "Mode", "Unrestricted — lockdown open")
    in_sudo = _user_in_sudo(user)
    if in_sudo is None:
        add(
            "mode_and_access",
            "warn",
            "Sudo",
            "unprobeable",
            hint=f"could not query groups for {user}",
        )
    elif in_sudo and restricted:
        add(
            "mode_and_access",
            "fail",
            "Sudo",
            "member of sudo — should be removed",
            hint="run: ark disable",
        )
    elif in_sudo:
        add("mode_and_access", "pass", "Sudo", "member of sudo (expected)")
    elif restricted:
        add("mode_and_access", "pass", "Sudo", "removed — admin commands stay locked")
    else:
        add(
            "mode_and_access",
            "warn",
            "Sudo",
            "not in sudo group — expected in unrestricted",
            hint="run: ark disable to restore sudo",
        )

    # ── Lockdown state ──
    # Abort gate: the gate file is the oracle; the tombstone distinguishes
    # closed from unknown, and enable.log only classifies an ARMED gate.
    verdict, tomb, snapshot_id, gate_detail = _gate_report()
    if verdict == "ARMED":
        end = _enable_end_status()
        if end == "OK":
            state = "fail"
            value = "ARMED — gate survived a completed enable"
            hint = (
                "enable.json exists despite 'END enable: OK' — the final "
                "state delete was lost (reboot durability). "
                "'ark abort' would roll back a working lockdown."
            )
            gate_rows = [
                "END enable: OK logged, but enable.json still present",
                "run: sudo ark abort to clear (restores snapshot)",
            ]
        elif end == "FAILED" or restricted:
            state = "warn"
            value = "ARMED — rollback protection live"
            hint = (
                "a snapshot exists; 'ark abort' restores it. Gate "
                "clears when the enable completes or on disable."
            )
            gate_rows = ["enable interrupted or mid-flight — abort to roll back"]
        else:
            state = "fail"
            value = "ARMED — unexpected in unrestricted mode"
            hint = (
                "a successful disable clears this. 'ark abort' restores the snapshot."
            )
            gate_rows = []
        if snapshot_id is not None:
            gate_rows.append(f"pinned snapshot: {snapshot_id}")
        if gate_detail == "enable.json unreadable/corrupt":
            gate_rows.append(gate_detail)
        add("lockdown", state, "Abort gate", value, hint=hint, detail=gate_rows or None)
    elif verdict == "CLOSED":
        closed = tomb or {}
        add(
            "lockdown",
            "pass",
            "Abort gate",
            f"CLOSED — {closed.get('result')} at {closed.get('closed_at')}",
        )
    elif verdict == "UNKNOWN":
        add(
            "lockdown",
            "fail",
            "Abort gate",
            f"UNKNOWN — ark snapshot(s): {gate_detail}",
            hint="no gate and no tombstone, but an ark snapshot exists — "
            "inspect: timeshift --list; run: sudo ark abort",
        )
    elif verdict == "NEVER":
        add(
            "lockdown",
            "info",
            "Abort gate",
            "NEVER — no gate, no tombstone, no ark snapshot",
        )
    elif verdict == "UNREADABLE":
        add(
            "lockdown",
            "warn",
            "Abort gate",
            "unreadable — run: sudo ark status",
            hint=gate_detail,
        )
    elif verdict == "UNPROBEABLE":
        add(
            "lockdown",
            "warn",
            "Abort gate",
            "UNKNOWN — cannot list timeshift",
            hint=gate_detail,
        )

    # ADB host lock (host-side, decision 9); state() maps errors to "unknown".
    try:
        adb_state = android_lock.state()
    except OSError:
        adb_state = "unknown"
    udev_hint = "inspect /etc/udev/rules.d/51-android.rules and 52-ark-android.rules"
    if restricted:
        if adb_state == "locked":
            add(
                "lockdown",
                "pass",
                "ADB host lock",
                "locked (udev root-only, channel stopped)",
            )
        elif adb_state == "unlocked":
            add(
                "lockdown",
                "fail",
                "ADB host lock",
                "unlocked while focused",
                hint="run: ark enable",
            )
        else:
            add(
                "lockdown",
                "warn",
                "ADB host lock",
                "inconsistent udev state",
                hint=udev_hint,
            )
    else:
        if adb_state == "unlocked":
            add("lockdown", "pass", "ADB host lock", "unlocked (expected)")
        elif adb_state == "locked":
            add(
                "lockdown",
                "warn",
                "ADB host lock",
                "still locked",
                hint="run: ark disable (or ark abort)",
            )
        else:
            add(
                "lockdown",
                "warn",
                "ADB host lock",
                "inconsistent udev state",
                hint=udev_hint,
            )

    # Headwind admin credential: the seed default means enable never ran.
    try:
        default = headwind.admin_is_default()
    except headwind.HeadwindError as e:
        add("lockdown", "warn", "Headwind admin", "unprobeable", hint=str(e))
    else:
        if restricted:
            if default:
                add(
                    "lockdown",
                    "fail",
                    "Headwind admin",
                    "seed default 'admin' (unlocked)",
                    hint="run: ark enable",
                )
            else:
                add("lockdown", "pass", "Headwind admin", "randomized (locked)")
        else:
            if default:
                add("lockdown", "pass", "Headwind admin", "seed default (expected)")
            else:
                add("lockdown", "info", "Headwind admin", "cask-managed (locked)")

    # Post-restore sanity: the hook's END marker plus the current baseline.
    end = _abort_end_status()
    if end == "unreadable":
        add("lockdown", "warn", "Last restore", "unreadable — run: sudo ark status")
    elif end is None:
        add("lockdown", "info", "Last restore", "no restore recorded")
    elif end == "FAILED":
        add("lockdown", "info", "Last restore", "last abort failed — see abort.log")
    elif end == "OK":
        if in_sudo is True:
            sudo_word = "present"
        elif in_sudo is False:
            sudo_word = "absent"
        else:
            sudo_word = "unprobeable"
        restore_value = f"END abort: OK · mode {current_mode} · sudo {sudo_word}"
        if current_mode == "unrestricted" and in_sudo is True:
            add("lockdown", "pass", "Last restore", restore_value)
        else:
            add(
                "lockdown",
                "warn",
                "Last restore",
                restore_value,
                hint="restored state differs from the pre-enable baseline",
            )

    # ── Network enforcement ──
    health = netmgr.health.check_all(current_mode)
    if restricted:
        add(
            "network",
            "pass" if health["dnsmasq_alive"] else "fail",
            "DNS through dnsmasq allowlist",
            "dnsmasq listening on 127.0.0.1:53"
            if health["dnsmasq_alive"]
            else "dnsmasq not reachable",
            hint=None if health["dnsmasq_alive"] else "run: systemctl restart dnsmasq",
        )
    else:
        add(
            "network",
            "info",
            "DNS through dnsmasq allowlist",
            "dnsmasq listening on 127.0.0.1:53"
            if health["dnsmasq_alive"]
            else "dnsmasq not reachable",
        )

    rule_count = netmgr.health.nft_rule_count()
    count_desc = f"({rule_count} rules)" if rule_count >= 0 else "(count unknown)"
    if restricted:
        add(
            "network",
            "pass" if health["nftables_rules"] else "fail",
            "Direct DNS blocked",
            count_desc,
            hint=None if health["nftables_rules"] else "run: ark enable",
        )
    else:
        add(
            "network",
            "pass" if health["nftables_rules"] else "fail",
            "No DNS drop rules",
            count_desc,
        )

    if current_mode == "locked":
        add(
            "network",
            "pass" if health["dns_leak"] else "fail",
            "DNS blocked as user",
            "blocked (expected)" if health["dns_leak"] else "RESOLVES — leak",
            hint=None if health["dns_leak"] else "user DNS escaping allowlist",
        )
    else:
        add(
            "network",
            "pass" if health["dns_leak"] else "fail",
            "Approved domains resolve",
            f"{netmgr.health.DNS_TEST_DOMAIN} OK"
            if health["dns_leak"]
            else f"{netmgr.health.DNS_TEST_DOMAIN} does not resolve",
            hint=None if health["dns_leak"] else "user DNS broken",
            detail=[f"probe: getent hosts {netmgr.health.DNS_TEST_DOMAIN} as {user}"],
        )

    if restricted:
        add(
            "network",
            "pass" if health["resolv_conf"] else "fail",
            "resolv.conf → dnsmasq",
            "nameserver 127.0.0.1" if health["resolv_conf"] else "mismatch",
            hint=None if health["resolv_conf"] else "/etc/resolv.conf not on dnsmasq",
        )
    else:
        add(
            "network",
            "info",
            "resolv.conf → dnsmasq",
            "nameserver 127.0.0.1" if health["resolv_conf"] else "mismatch",
        )

    if restricted:
        add(
            "network",
            "pass" if health["root_dns"] else "fail",
            "Root DNS check",
            "root can resolve" if health["root_dns"] else "fails",
            hint=None
            if health["root_dns"]
            else f"getent hosts {netmgr.health.DNS_TEST_DOMAIN} as root failed",
        )
    else:
        add(
            "network",
            "info",
            "Root DNS check",
            "root can resolve" if health["root_dns"] else "fails",
        )

    # ── Internet namespace ──
    ns_name = netmgr.namespace.NETNS_NAME
    svc_up = _svc_active(ns_name)
    if restricted:
        add(
            "namespace",
            "pass" if svc_up else "fail",
            "Internet namespace service",
            f"{ns_name} running" if svc_up else f"{ns_name} stopped",
            hint=None if svc_up else f"run: systemctl start {ns_name}",
        )
    else:
        add(
            "namespace",
            "info",
            "Internet namespace service",
            f"{ns_name} running" if svc_up else f"{ns_name} stopped",
        )

    try:
        ns = netmgr.namespace.status()
    except Exception as e:  # noqa: BLE001 - NetlinkError etc, report, don't crash
        ns_ok = False
        ns_detail = None
        ns_hint = str(e)
    else:
        ns_ok = ns["namespace"] and ns["veth"] and ns["routing"]
        ns_detail = [
            f"namespace={ns['namespace']} veth={ns['veth']} routing={ns['routing']}"
        ]
        ns_hint = None
    if restricted:
        add(
            "namespace",
            "pass" if ns_ok else "fail",
            "Netns / veth / routing",
            "OK" if ns_ok else "degraded",
            hint=ns_hint,
            detail=ns_detail,
        )
    else:
        add(
            "namespace",
            "info",
            "Netns / veth / routing",
            "OK" if ns_ok else "degraded",
            hint=ns_hint,
            detail=ns_detail,
        )

    grants = netmgr.wrappers.read_grants()
    if restricted:
        grant_lines = [
            f"{g.path} → {g.realpath}" + ("  [MISSING]" if g.missing else "")
            for g in grants
        ]
        add(
            "namespace",
            "info",
            "Apps available",
            f"{len(grants)} apps" if grants else "none",
            detail=grant_lines,
        )
    else:
        add(
            "namespace",
            "info",
            "Apps granted",
            f"{len(grants)} apps granted: {', '.join(g.path for g in grants)}"
            if grants
            else "no apps granted",
        )

    # ── Timelock ──
    timelock_json: dict[str, object] = {}
    timelock_rows: list[StatusRow] = []

    def timelock_row(
        state: str, label: str, hint: str | None, detail: list[str] | None
    ) -> None:
        timelock_rows.append(_status_row(state, label, "", hint=hint, detail=detail))
        summary[state] += 1

    # A cask the caller cannot read is not "no cask": surface it instead of
    # folding into the restricted→fail / unrestricted→info branches.
    probe = _probe(os.path.join(lib.CASK_DIR, "metadata.json"))
    meta = lib._load_cask_metadata()
    if meta is None:
        if probe == "unreadable":
            timelock_row(
                "warn", "Timelock — unreadable — run: sudo ark status", None, None
            )
            timelock_json = {
                "active": False,
                "duration": None,
                "expires_utc": None,
                "remaining_secs": None,
                "state": "warn",
                "hint": "unreadable — run: sudo ark status",
            }
        elif restricted:
            timelock_row("fail", "Timelock — no cask metadata", "run: ark enable", None)
        else:
            timelock_row("info", "Timelock — no active timelock", None, None)
        if probe != "unreadable":
            timelock_json = {
                "active": False,
                "duration": None,
                "expires_utc": None,
                "remaining_secs": None,
                "state": "fail" if restricted else "info",
            }
    else:
        try:
            duration_secs = lib.parse_duration(meta["tle_duration"])
        except ValueError:
            timelock_row(
                "fail",
                "Timelock — corrupt cask metadata",
                f"invalid tle_duration {meta['tle_duration']!r}",
                None,
            )
            timelock_json = {
                "active": False,
                "duration": meta["tle_duration"],
                "expires_utc": None,
                "remaining_secs": None,
                "state": "fail",
                "hint": "corrupt cask metadata",
            }
        else:
            unlock_ts = meta["cask_timestamp"] + duration_secs
            remaining = unlock_ts - now
            active = remaining > 0
            duration_str = lib.format_duration(duration_secs)
            raw_detail = (
                [
                    f"cask_timestamp={meta['cask_timestamp']} "
                    f"tle_duration={meta['tle_duration']}"
                ]
                if args.verbose
                else None
            )
            if restricted:
                state = "pass" if active else "warn"
                hint = (
                    None
                    if active
                    else (
                        "timelock expired but mode still restricted — run: ark disable"
                    )
                )
                timelock_row(
                    state, f"{duration_str} selected at enable", hint, raw_detail
                )
                if active:
                    timelock_row(
                        state,
                        f"Unlocks in {_format_remaining(remaining)} — "
                        f"{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(unlock_ts))}",
                        hint,
                        raw_detail,
                    )
                else:
                    timelock_row(state, "Timelock expired", hint, raw_detail)
                timelock_json = {
                    "duration": meta["tle_duration"],
                    "expires_utc": time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(unlock_ts)
                    ),
                    "remaining_secs": max(remaining, 0),
                    "active": active,
                    "state": state,
                    "hint": hint,
                }
            else:
                timelock_row(
                    "info",
                    "Timelock — no active timelock (stale metadata "
                    "from the last enable)",
                    None,
                    raw_detail,
                )
                timelock_json = {
                    "active": False,
                    "duration": meta["tle_duration"],
                    "expires_utc": None,
                    "remaining_secs": None,
                    "state": "info",
                }

    # ── Browser policies ──
    policies = [
        (name, str(b["live_policy"])) for name, b in netmgr.policies.BROWSERS.items()
    ]
    valid, broken = [], []
    for name, path in policies:
        try:
            json.loads(Path(path).read_text())
            valid.append(name)
        except (OSError, json.JSONDecodeError):
            broken.append(name)
    if restricted:
        add(
            "browser_policies",
            "pass" if not broken else "fail",
            "Browser policies",
            "Chrome valid"
            if not broken
            else f"{len(valid)}/{len(policies)} valid — missing: {', '.join(broken)}",
            hint=None if not broken else "run: ark enable",
        )
    else:
        add(
            "browser_policies",
            "info",
            "Browser policies",
            "valid" if valid else "none deployed",
        )

    transition = _last_transition()
    if args.json:
        _render_status_json(
            sections,
            timelock_json,
            transition,
            summary,
            checked_at=checked_at,
            mode=current_mode,
        )
    else:
        _render_status_text(
            sections,
            timelock_rows,
            transition,
            summary,
            checked_at=checked_at,
            color=use_color,
        )
    return 1 if summary["fail"] else 0


def _render_status_text(
    sections: dict[str, list[StatusRow]],
    timelock_rows: list[StatusRow],
    transition: tuple[str, str] | None,
    summary: dict[str, int],
    *,
    checked_at: str,
    color: bool,
) -> None:
    total = sum(summary.values())
    need = summary["fail"] + summary["warn"]
    print(f"Ark Status · checked {checked_at}")
    print()
    for key, title in _STATUS_SECTIONS:
        if key == "timelock":
            rows = timelock_rows
        else:
            rows = sections[key]
        if not rows:
            continue
        print(title)
        for row in rows:
            state = row["state"]
            glyph = _TIMELOCK_GLYPH if key == "timelock" else _GLYPH[state]
            line = f"  {glyph} {row['label']}"
            if row["value"]:
                line += f" — {row['value']}"
            if color:
                print(f"{_ANSI[state]}{line}{_RESET}")
            else:
                print(line)
            details = row.get("detail")
            if details:
                for detail in details:
                    print(f"      {detail}")
            hint = row.get("hint")
            if hint:
                print(f"      → {hint}")
        print()
    if transition is not None:
        print(f"Last transition: {transition[0]} → {transition[1]}")
        print()
    if total == 0:
        print("No checks.")
    elif need == 0:
        print(f"All systems nominal — {total} checks, 0 need attention.")
    else:
        print(f"{total} checks, {need} need attention.")


def _render_status_json(
    sections: dict[str, list[StatusRow]],
    timelock_json: dict[str, object],
    transition: tuple[str, str] | None,
    summary: dict[str, int],
    *,
    checked_at: str,
    mode: str,
) -> None:
    def rows(name: str) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        for row in sections[name]:
            entry: dict[str, object] = {
                "label": row["label"],
                "value": row["value"],
                "ok": {"pass": True, "warn": None, "fail": False, "info": None}[
                    row["state"]
                ],
                "hint": row.get("hint"),
            }
            if row.get("detail"):
                entry["detail"] = row["detail"]
            out.append(entry)
        return out

    ok = None if summary["warn"] or summary["info"] else summary["fail"] == 0
    if summary["fail"]:
        ok = False
    payload: dict[str, object] = {
        "checked_at": checked_at,
        "mode": mode,
        "sections": {
            "mode_and_access": rows("mode_and_access"),
            "lockdown": rows("lockdown"),
            "network": rows("network"),
            "namespace": rows("namespace"),
            "timelock": timelock_json,
            "browser_policies": rows("browser_policies"),
        },
        "last_transition": {"command": transition[0], "status": transition[1]}
        if transition
        else None,
        "summary": summary,
        "ok": ok,
    }
    print(json.dumps(payload, indent=2))
