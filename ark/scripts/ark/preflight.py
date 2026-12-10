"""Lockdown preflight gate bundle for `ark enable` (decisions 6/13).

Read-only gates over Headwind config/device/policy readback plus phone
ADB serial, device owner, user restrictions, launcher, sync and channel.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ark import ArkError
from ark.android_lock import adb_as_user
from ark.headwind import psql_rows

DEVICE_ID = "{{ .Env.MDM_DEVICE_ID }}"
CONFIG_NAME = "{{ .Env.MDM_DEVICE_CONFIG }}"
POLICY_PATH = Path("{{ .Env.ARK_REPO_ETC_PATH }}").parent / "mdm" / "policy" / "policy.json"  # fmt: skip
BASE_URL = "http://127.0.0.1:8080"
AGENT_PKG = "com.hmdm.launcher"
GATE_OWNER = "com.hmdm.launcher/.AdminReceiver"
LASTUPDATE_MAX_AGE_MS = 3_600_000
_ENSURE_CHANNEL_HINT = "run: python3 lib/67-mdm-provision.py --ensure-channel"


class PreflightError(ArkError): ...


@dataclass(frozen=True)
class GateResult:
    name: str
    status: str  # OK|FAIL|SKIP|UNVERIFIED
    detail: str = ""


def _normalize_component(value: str) -> str:
    """Expand the `.Class` shorthand so ComponentInfo spellings compare equal."""
    value = value.strip()
    pkg, sep, cls = value.partition("/")
    if not sep:
        return value
    if cls.startswith("."):
        cls = pkg + cls
    return f"{pkg}/{cls}"


def _owner_restrictions(out: str) -> set[str]:
    """Names in the Device Owner `userRestrictions:` block of dumpsys output.

    `dumpsys device_policy` prints a bare list (one name per line), not
    `name: true` pairs, and the list ends at the next `key=` line.
    """
    owner = out.find("Device Owner:")
    if owner < 0:
        return set()
    names: set[str] = set()
    in_block = False
    block_indent = 0
    for line in out[owner:].splitlines():
        stripped = line.strip()
        if not in_block:
            if stripped.startswith("userRestrictions:"):
                in_block = True
                block_indent = len(line) - len(line.lstrip())
            continue
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= block_indent or "=" in stripped:
            break
        if not re.fullmatch(r"[a-z_]+", stripped):
            break
        names.add(stripped)
    return names


def _extra_detail(label: str, pkgs: list[str]) -> str:
    shown = ",".join(pkgs[:10])
    more = f" (+{len(pkgs) - 10} more)" if len(pkgs) > 10 else ""
    return f"{label} ({len(pkgs)}): {shown}{more}"


def _sql_quote(value: str) -> str:
    return value.replace("'", "''")


def _phone_serial(user: str) -> str:
    cp = adb_as_user(user, "devices", timeout=60)
    lines = [ln for ln in (cp.stdout or "").splitlines() if ln.strip()]
    rows = lines[1:]  # skip the "List of devices attached" header
    serials = [row.split("\t")[0].strip() for row in rows]
    if not serials:
        raise RuntimeError(
            "no device attached — attach the phone over USB, unlock it, "
            "accept the debugging prompt"
        )
    if len(serials) > 1:
        raise RuntimeError("multiple devices attached — attach exactly one")
    serial = serials[0]
    parts = rows[0].split("\t")
    state = parts[1].strip() if len(parts) > 1 else ""
    if state == "unauthorized":
        raise RuntimeError(
            "device unauthorized — unlock the phone and accept the RSA debugging prompt"
        )
    if state != "device":
        raise RuntimeError(f"device {serial} is in state {state!r}, not 'device'")
    return serial


def _gate_line(result: GateResult) -> None:
    # The preflight pseudo-result is re-raised by run(), never a GATE line.
    if result.name == "preflight":
        return
    if result.name == "remaining":
        print(f"GATE remaining SKIP — {result.detail}", file=sys.stderr)
        return
    print(
        f"GATE {result.name:<20} {result.status:<10} {result.detail}",
        file=sys.stderr,
    )


def report(
    user: str, on_result: Callable[[GateResult], None] | None = None
) -> list[GateResult]:
    results: list[GateResult] = []

    def emit(result: GateResult) -> None:
        results.append(result)
        if on_result is not None:
            on_result(result)

    try:
        if os.geteuid() != 0:
            raise PreflightError("preflight must run as root (sudo ark enable)")
        if not DEVICE_ID or not CONFIG_NAME:
            raise PreflightError(
                "MDM_DEVICE_ID / MDM_DEVICE_CONFIG empty in rendered config"
            )
        if user == "root":
            raise PreflightError(
                "preflight needs the desktop user, not root — run ark enable via sudo"
            )
    except PreflightError as e:
        emit(GateResult("preflight", "FAIL", str(e)))
        return results

    ok = True
    failed = ""

    device_id = ""
    config_name = ""
    config_id = ""
    info = {}
    payload = {}
    policy = {}
    policy_restrictions: set[str] = set()
    policy_apps: set[str] = set()

    def run_gate(name: str, fn) -> bool:
        nonlocal ok, failed
        try:
            passed, detail = fn()
        except Exception as exc:
            passed, detail = False, str(exc)
        emit(GateResult(name, "OK" if passed else "FAIL", detail))
        if not passed:
            ok = False
            if not failed:
                failed = name
        return passed

    def gate_config() -> tuple[bool, str]:
        nonlocal device_id, config_name, config_id
        device_id, config_name = DEVICE_ID, CONFIG_NAME
        rows = psql_rows(
            "SELECT id, name FROM configurations WHERE name = '"
            + _sql_quote(config_name)
            + "'"
        )
        if not rows:
            return (
                False,
                f"no configuration named '{config_name}' — create it in the panel",
            )
        if len(rows) > 1:
            return (
                False,
                f"{len(rows)} configurations named '{config_name}' — names must be unique",
            )
        config_id = rows[0].split("|")[0].strip()
        return True, f"configuration '{config_name}' id {config_id}"

    def gate_device_row() -> tuple[bool, str]:
        nonlocal info
        rows = psql_rows(
            "SELECT configurationid, lastupdate, info FROM devices WHERE number = '"
            + _sql_quote(device_id)
            + "'"
        )
        if not rows:
            return False, (
                f"no devices row for '{device_id}' — run: "
                "python3 lib/67-mdm-provision.py --ensure-device"
            )
        cols = rows[0].split("|", 2)
        cfg_id = cols[0].strip() if cols else ""
        info_raw = cols[2].strip() if len(cols) > 2 else ""
        if cfg_id != config_id:
            return False, f"device is on configuration {cfg_id}, expected {config_id}"
        if not info_raw:
            return False, (
                "device has never synced (empty info) — open Headwind MDM on the phone and sync"
            )
        try:
            info = json.loads(info_raw)
        except json.JSONDecodeError as exc:
            return False, f"devices.info is not valid JSON: {exc}"
        if not isinstance(info, dict) or not info.get("serial"):
            return False, "devices.info has no serial"
        return True, f"device {device_id} on configuration {config_id}, synced"

    def gate_payload() -> tuple[bool, str]:
        nonlocal payload
        payload = _fetch_payload(device_id)
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("restrictions"), str)
            or not isinstance(payload.get("applications"), list)
        ):
            return False, "payload has no restrictions/applications"
        return True, f"payload read ({len(payload.get('applications') or [])} apps)"

    def gate_restrictions() -> tuple[bool, str]:
        nonlocal policy, policy_restrictions
        policy = _policy() or {}
        policy_restrictions = {
            r.strip()
            for r in str(policy.get("restrictions") or "").split(",")
            if r.strip()
        }
        if not policy_restrictions:
            # An empty expected set would make every comparison below vacuously
            # true; a policy that failed to load must never read as "in order".
            return (
                False,
                "policy.json has no restrictions — cannot verify the configuration",
            )
        payload_restrictions = {
            r.strip()
            for r in str(payload.get("restrictions") or "").split(",")
            if r.strip()
        }
        missing = sorted(policy_restrictions - payload_restrictions)
        extra = sorted(payload_restrictions - policy_restrictions)
        parts = []
        if missing:
            parts.append("missing: " + ",".join(missing))
        if extra:
            parts.append("extra: " + ",".join(extra))
        if parts:
            return False, (
                "; ".join(parts)
                + " — apply policy.json via --enroll or fix the configuration in the panel"
            )
        return True, f"{len(policy_restrictions)} restrictions match"

    def gate_app_links() -> tuple[bool, str]:
        nonlocal policy_apps
        policy_apps = {
            str(a.get("pkg"))
            for a in (policy.get("apps") or [])
            if isinstance(a, dict) and a.get("pkg")
        }
        if not policy_apps:
            return False, "policy.json has no apps — cannot verify the configuration"
        policy_critical = {
            str(c.get("pkg"))
            for c in (policy.get("critical") or [])
            if isinstance(c, dict) and c.get("pkg")
        }
        expected_pkgs = policy_apps | policy_critical
        payload_apps = {
            a["pkg"]
            for a in (payload.get("applications") or [])
            if isinstance(a, dict) and a.get("pkg")
        }
        allowed = set(expected_pkgs)
        if AGENT_PKG not in allowed:
            allowed.add(AGENT_PKG)
        missing = sorted(expected_pkgs - payload_apps)
        if missing:
            return False, "missing from the applied payload: " + ",".join(missing)
        sql_rows = psql_rows(
            "SELECT a.pkg, ca.action FROM configurationapplications ca "
            "JOIN applications a ON a.id = ca.applicationid "
            "WHERE ca.configurationid = '" + _sql_quote(config_id) + "'"
        )
        sql_map = {}
        for line in sql_rows:
            cols = line.split("|")
            if len(cols) >= 2:
                sql_map[cols[0].strip()] = cols[1].strip()
        for a in policy.get("apps") or []:
            if not isinstance(a, dict):
                continue
            pkg = str(a.get("pkg") or "")
            if not pkg:
                continue
            policy_action = int(a.get("action", 1))
            if pkg not in sql_map:
                return (
                    False,
                    f"action mismatch for {pkg}: policy {policy_action} server <not linked>",
                )
            server_action = int(sql_map[pkg])
            if server_action != policy_action:
                return (
                    False,
                    f"action mismatch for {pkg}: policy {policy_action} server {server_action}",
                )
        for entry in policy.get("critical") or []:
            if not isinstance(entry, dict):
                continue
            pkg = str(entry.get("pkg") or "")
            if not pkg:
                continue
            if pkg not in sql_map:
                return (
                    False,
                    f"action mismatch for {pkg}: policy 1 server <not linked>",
                )
            server_action = int(sql_map[pkg])
            if server_action != 1:
                return (
                    False,
                    f"action mismatch for {pkg}: policy 1 server {server_action}",
                )
        extra_sql = sorted(pkg for pkg in sql_map if pkg not in allowed)
        if extra_sql:
            return False, _extra_detail("unexpected linked apps", extra_sql)
        extra_payload = sorted(pkg for pkg in payload_apps if pkg not in allowed)
        if extra_payload:
            return False, _extra_detail("unexpected apps in payload", extra_payload)
        return True, f"{len(expected_pkgs)} apps linked"

    def gate_adb_serial() -> tuple[bool, str]:
        serial = _phone_serial(user)
        adb_serial = adb_as_user(
            user, "shell", "getprop", "ro.serialno", timeout=60
        ).stdout.strip()
        server_serial = str(info.get("serial") or "")
        if server_serial and (server_serial == serial or server_serial == adb_serial):
            return True, f"serial {serial}"
        return False, f"serial mismatch: server '{server_serial}' phone '{serial}'"

    def gate_device_owner() -> tuple[bool, str]:
        out = adb_as_user(user, "shell", "dumpsys", "device_policy", timeout=60).stdout
        m = re.search(r"Device Owner:\s*\n\s*admin=ComponentInfo\{([^}]+)\}", out)
        if m:
            found = m.group(1)
            if _normalize_component(found) == _normalize_component(GATE_OWNER):
                return True, f"device owner {GATE_OWNER}"
            return False, f"device owner is '{found}', expected {GATE_OWNER}"
        return False, "no device owner reported"

    def gate_user_restrictions() -> tuple[bool, str]:
        if not policy_restrictions:
            return False, "policy.json has no restrictions — cannot verify the device"
        out = adb_as_user(user, "shell", "dumpsys", "device_policy", timeout=60).stdout
        if not out.strip():
            return False, "cannot parse user restrictions from dumpsys device_policy"
        applied = _owner_restrictions(out)
        if not applied:
            return False, "cannot parse user restrictions from dumpsys device_policy"
        missing = sorted(policy_restrictions - applied)
        if missing:
            return False, "missing on device: " + ",".join(missing)
        return True, f"{len(policy_restrictions)} user restrictions applied"

    def gate_home_launcher() -> tuple[bool, str]:
        out = adb_as_user(
            user,
            "shell",
            "cmd",
            "package",
            "resolve-activity",
            "--brief",
            "-a",
            "android.intent.action.MAIN",
            "-c",
            "android.intent.category.HOME",
            timeout=60,
        ).stdout
        lines = [ln for ln in out.splitlines() if ln.strip()]
        if not lines:
            return (
                False,
                "cannot resolve HOME (empty output) — unlock the phone and retry",
            )
        if "com.hmdm.launcher/" in out:
            return True, "HOME resolves to com.hmdm.launcher/"
        return (
            False,
            f"HOME resolves to '{lines[0].strip()}', expected com.hmdm.launcher",
        )

    def gate_last_update() -> tuple[bool, str]:
        """Freshness gate (DB-only, never queries the phone, never waits):
        the agent's 15-min sync must have written devices.lastupdate within
        LASTUPDATE_MAX_AGE_MS."""
        rows = psql_rows(
            "SELECT lastupdate, CAST(EXTRACT(EPOCH FROM NOW()) * 1000 AS BIGINT) "
            "FROM devices WHERE number = '" + _sql_quote(device_id) + "'"
        )
        if not rows:
            return False, f"no devices row for '{device_id}'"
        parts = rows[0].split("|")
        if len(parts) != 2:
            return False, f"unexpected row shape: {rows[0]!r}"
        raw_lastupdate, raw_now = parts[0].strip(), parts[1].strip()
        if not re.fullmatch(r"[+-]?[0-9]+", raw_lastupdate):
            return False, f"lastupdate is not an integer: {raw_lastupdate!r}"
        if not re.fullmatch(r"[+-]?[0-9]+", raw_now):
            return False, f"now is not an integer: {raw_now!r}"
        lastupdate = int(raw_lastupdate)
        now_ms = int(raw_now)
        if lastupdate <= 0:
            return False, f"lastupdate <= 0: {lastupdate}"
        age_ms = now_ms - lastupdate
        minutes = max(0, age_ms // 60_000)
        if age_ms > LASTUPDATE_MAX_AGE_MS:
            return (
                False,
                f"last report {minutes} min ago (> 60 min) — "
                "run --ensure-channel and check the agent",
            )
        return True, f"last report {minutes} min ago"

    def gate_channel() -> tuple[bool, str]:
        """Read-only liveness of the canonical reverse channel; never mutates
        the phone, applies no forwards, sends no admin request."""
        pid = adb_as_user(user, "shell", "pidof", AGENT_PKG, timeout=10)
        if not (pid.stdout or "").strip():
            return False, f"agent running: pidof {AGENT_PKG} returned no pid"

        panel_cmd = (
            '(printf "GET / HTTP/1.1\\r\\nHost: 127.0.0.1\\r\\n'
            'Connection: close\\r\\n\\r\\n"; sleep 2) | nc -W 5 127.0.0.1 8080'
        )
        probe = adb_as_user(user, "shell", panel_cmd, timeout=15)
        raw = probe.stdout or ""
        err = (probe.stderr or "").strip()
        norm = re.sub(r"\r\n?", "\n", raw)
        if not raw.strip():
            return False, f"phone→panel: no output ({err or 'no output'})"
        first = norm.split("\n", 1)[0]
        body = norm.split("\n\n", 1)[1] if "\n\n" in norm else ""
        if not first.startswith("HTTP/1.1 200"):
            return (
                False,
                f"phone→panel: first line {first.strip()!r}, expected HTTP/1.1 200",
            )
        if "MDM web panel" not in body:
            return False, "phone→panel: body missing 'MDM web panel'"

        broker = adb_as_user(
            user, "shell", "nc -W 2 127.0.0.1 31000 </dev/null; echo rc=$?", timeout=10
        )
        if "rc=0" not in (broker.stdout or ""):
            detail = ((broker.stdout or "") + (broker.stderr or "")).strip()
            return False, f"phone→broker: rc!=0 ({detail or 'no output'})"

        return True, "agent running; phone→panel 200; phone→broker reachable"

    # gates 1-3 always run
    run_gate("config", gate_config)
    run_gate("device-row", gate_device_row)
    run_gate("payload", gate_payload)
    base_ok = ok

    # gates 4-11 run only if 1-3 all passed
    for name, fn in (
        ("restrictions", gate_restrictions),
        ("app-links", gate_app_links),
        ("adb-serial", gate_adb_serial),
        ("device-owner", gate_device_owner),
        ("user-restrictions", gate_user_restrictions),
        ("home-launcher", gate_home_launcher),
        ("last-update", gate_last_update),
        ("channel", gate_channel),
    ):
        if base_ok:
            run_gate(name, fn)
    if not base_ok:
        emit(GateResult("remaining", "SKIP", f"blocked by {failed}"))

    emit(
        GateResult(
            "vendor-enforcement",
            "UNVERIFIED",
            "OEM/vendor enforcement is not checkable (D13)",
        )
    )
    return results


def run(user: str) -> tuple[bool, str]:
    results = report(user, on_result=_gate_line)
    if results and results[0].name == "preflight" and results[0].status == "FAIL":
        raise PreflightError(results[0].detail)
    failed = next((r.name for r in results if r.status == "FAIL"), "")
    return failed == "", failed


def _policy() -> dict:
    """Load and validate the rendered policy.json; one line per failed check.

    Duplicated from lib/helpers/mdm_policy_data.py; keep in lockstep.
    """
    try:
        text = POLICY_PATH.read_text(encoding="utf-8")
    except OSError as e:
        raise PreflightError(f"cannot read policy at {POLICY_PATH}: {e}") from None
    try:
        policy = json.loads(text)
    except json.JSONDecodeError as e:
        raise PreflightError(
            f"policy at {POLICY_PATH} is not valid JSON: {e}"
        ) from None
    if not isinstance(policy, dict):
        raise PreflightError(f"policy at {POLICY_PATH}: top level must be an object")
    if "comment" not in policy:
        raise PreflightError(f"policy at {POLICY_PATH}: missing required 'comment' key")
    if policy.get("schema") != 3:
        raise PreflightError(f"policy at {POLICY_PATH}: schema must be 3")
    restrictions = policy.get("restrictions")
    if not isinstance(restrictions, str) or not re.fullmatch(
        r"no_[a-z_,]*", restrictions
    ):
        raise PreflightError(
            f"policy at {POLICY_PATH}: restrictions must match no_[a-z_,]*"
        )
    apps = policy.get("apps")
    if not isinstance(apps, list) or not apps:
        raise PreflightError(f"policy at {POLICY_PATH}: apps must be a non-empty list")
    seen: set[str] = set()
    for i, a in enumerate(apps):
        if not isinstance(a, dict):
            raise PreflightError(
                f"policy at {POLICY_PATH}: apps[{i}] must be an object"
            )
        pkg = a.get("pkg")
        if not isinstance(pkg, str) or not pkg:
            raise PreflightError(
                f"policy at {POLICY_PATH}: apps[{i}].pkg must be a non-empty string"
            )
        action = a.get("action")
        if type(action) is not int or action not in (0, 1, 2):
            raise PreflightError(
                f"policy at {POLICY_PATH}: apps[{i}].action must be int 0, 1 or 2"
            )
        if pkg in seen:
            raise PreflightError(f"policy at {POLICY_PATH}: duplicate pkg {pkg!r}")
        seen.add(pkg)
    critical = policy.get("critical")
    if not isinstance(critical, list) or not critical:
        raise PreflightError(
            f"policy at {POLICY_PATH}: critical must be a non-empty list"
        )
    seen_critical: set[str] = set()
    for i, entry in enumerate(critical):
        if not isinstance(entry, dict):
            raise PreflightError(
                f"policy at {POLICY_PATH}: critical[{i}] must be an object"
            )
        unknown = set(entry) - {"pkg", "name", "show_icon", "note"}
        if unknown:
            raise PreflightError(
                f"policy at {POLICY_PATH}: critical[{i}] has unknown keys "
                f"{sorted(unknown)!r}"
            )
        pkg = entry.get("pkg")
        if not isinstance(pkg, str) or not pkg:
            raise PreflightError(
                f"policy at {POLICY_PATH}: critical[{i}].pkg must be a non-empty string"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise PreflightError(
                f"policy at {POLICY_PATH}: critical[{i}].name must be a "
                "non-empty string"
            )
        if type(entry.get("show_icon")) is not bool:
            raise PreflightError(
                f"policy at {POLICY_PATH}: critical[{i}].show_icon must be "
                "a strict bool"
            )
        if "note" in entry and not isinstance(entry["note"], str):
            raise PreflightError(
                f"policy at {POLICY_PATH}: critical[{i}].note must be a string"
            )
        if pkg in seen_critical:
            raise PreflightError(f"policy at {POLICY_PATH}: duplicate pkg {pkg!r}")
        seen_critical.add(pkg)
    seen_blocked: set[str] = set()
    if "blocked" in policy:
        blocked = policy.get("blocked")
        if not isinstance(blocked, list):
            raise PreflightError(f"policy at {POLICY_PATH}: blocked must be a list")
        for i, blocked_app in enumerate(blocked):
            if not isinstance(blocked_app, dict):
                raise PreflightError(
                    f"policy at {POLICY_PATH}: blocked[{i}] must be an object"
                )
            pkg = blocked_app.get("pkg")
            if not isinstance(pkg, str) or not pkg:
                raise PreflightError(
                    f"policy at {POLICY_PATH}: blocked[{i}].pkg must be a "
                    "non-empty string"
                )
            if pkg in seen_blocked:
                raise PreflightError(f"policy at {POLICY_PATH}: duplicate pkg {pkg!r}")
            seen_blocked.add(pkg)
    overlap = sorted(seen & seen_critical)
    if overlap:
        raise PreflightError(
            f"policy at {POLICY_PATH}: apps and critical overlap: {', '.join(overlap)}"
        )
    overlap = sorted((seen | seen_critical) & seen_blocked)
    if overlap:
        raise PreflightError(
            f"policy at {POLICY_PATH}: apps/critical and blocked overlap: "
            f"{', '.join(overlap)}"
        )
    return policy


def _fetch_payload(device_id: str) -> dict:
    """Fetch and unwrap the Headwind sync payload for one device."""
    url = f"{BASE_URL}/rest/public/sync/configuration/{device_id}"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            code = resp.getcode()
            raw = resp.read(1_048_576).decode("utf-8", "replace")
        if code != 200:
            raise PreflightError(
                f"cannot read the sync payload (HTTP {code}) — {_ENSURE_CHANNEL_HINT}"
            )
    except PreflightError:
        raise
    except Exception as e:
        raise PreflightError(
            f"cannot read the sync payload ({e}) — {_ENSURE_CHANNEL_HINT}"
        ) from None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise PreflightError(
            f"cannot read the sync payload ({e}) — {_ENSURE_CHANNEL_HINT}"
        ) from None
    if isinstance(parsed, dict) and parsed.get("status") == "ERROR":
        raise PreflightError(f"Headwind API error: {parsed.get('message')}")
    payload = parsed
    if (
        isinstance(parsed, dict)
        and "data" in parsed
        and parsed.get("status") in ("OK", "WARNING")
    ):
        payload = parsed["data"]
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("restrictions"), str)
        or not isinstance(payload.get("applications"), list)
    ):
        raise PreflightError("payload has no restrictions/applications")
    return payload
