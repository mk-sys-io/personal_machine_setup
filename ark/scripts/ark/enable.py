from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import immutable_lib
import mode
import netmgr
import netmgr.blocklist.manage
import opslog
from cask import lib
from cask import system as cask_system
from cask.lib import CaskError, parse_duration

from ark import (
    ARK_DATA_DIR,
    ARK_SNAPSHOT_RETAIN,
    BATTERY_THRESHOLD,
    STATE_FILE,
    TIMESHIFT_SNAPSHOT_PREFIX,
    ArkError,
    _get_user,
    _snapshot_disk_name,
    _snapshots_with_prefix,
    abort,
    android_lock,
    append_journal,
    close_gate,
    fail_session,
    headwind,
    postgres,
    preflight,
    read_state,
    reboot_with_countdown,
    sudo_member,
)
from ark.plan import Plan, Stage, color_enabled
from ark.prompt import confirm

# ── Enable helpers ────────────────────────────────────────────────────────────


class _EnableError(ArkError):
    """Fatal enable failure with a user-facing message."""


_ABORT_HINT = "Run: ark abort to roll back (gate still armed)"


# Errors a shared check may raise and plan_enable records as FAIL instead
# of propagating. Beyond ArkError/OSError/SubprocessError/ValueError this
# includes the failures the guard wrappers actually raise in the live path
# (NetworkError/PrereqError from guards, AbortError from
# abort.timeshift_exclusive, ModeError from require_unrestricted) and the
# artifact/credential checks (cask, wrapper, immutable), which are not
# ArkError subclasses. KeyboardInterrupt (BaseException) is never caught.
_PLAN_CHECK_ERRORS: tuple[type[Exception], ...] = (
    ArkError,
    abort.AbortError,
    OSError,
    subprocess.SubprocessError,
    ValueError,
    RuntimeError,
    netmgr.guards.NetworkError,
    netmgr.guards.PrereqError,
    netmgr.guards.UsageError,
    mode.ModeError,
    CaskError,
    netmgr.wrappers.WrapperError,
    immutable_lib.ImmutableError,
)

# Gate names emitted by preflight.report() (excluding its "preflight"
# pseudo-result, whose detail is the whole message, as preflight.run()
# raised it verbatim).
_PREFLIGHT_GATE_NAMES = frozenset(
    {
        "config",
        "device-row",
        "payload",
        "restrictions",
        "app-links",
        "adb-serial",
        "device-owner",
        "user-restrictions",
        "home-launcher",
        "last-update",
        "channel",
        "vendor-enforcement",
    }
)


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


def battery_report() -> tuple[int | None, bool]:
    """Pure battery gate result: (capacity, ok) with no logging/raising.

    ok mirrors _gate_battery: no battery present counts as ok (skipped),
    otherwise capacity must meet BATTERY_THRESHOLD.
    """
    capacity = _battery_capacity()
    return capacity, capacity is None or capacity >= BATTERY_THRESHOLD


def _gate_battery() -> None:
    """BATTERY_THRESHOLD gate: hard stop below threshold, skip if no battery."""
    capacity, ok = battery_report()
    if capacity is None:
        opslog.info("no battery present — battery gate skipped")
        return
    if not ok:
        raise netmgr.guards.PrereqError(
            f"battery at {capacity}% — below BATTERY_THRESHOLD "
            f"({BATTERY_THRESHOLD}%)\n"
            "  Plug in power or wait until charged, then re-run: ark enable"
        )
    opslog.ok(f"battery {capacity}% ≥ threshold {BATTERY_THRESHOLD}%")


def next_snapshot_number(existing: set[str]) -> int:
    """Next ark-N sequence number: count of existing ark snapshots + 1."""
    return len(existing) + 1


def _snapshot_create() -> str:
    """Create a snapshot with a sequence-numbered comment; return canonical id.

    Comments follow the pattern ``ark-N`` (e.g. ark-1, ark-2, ark-3) so
    each snapshot is distinguishable in ``timeshift --list`` output. The
    sequence number is derived from the count of existing ark snapshots.
    """
    existing = _snapshots_with_prefix()
    seq = next_snapshot_number(existing)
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
            ["timeshift", "--delete", "--snapshot", _snapshot_disk_name(snapshot_id)],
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


def snapshots_to_prune(existing: set[str]) -> list[str]:
    """Oldest ark snapshots beyond ARK_SNAPSHOT_RETAIN, oldest first."""
    if len(existing) <= ARK_SNAPSHOT_RETAIN:
        return []
    return sorted(existing)[:-ARK_SNAPSHOT_RETAIN]


def _prune_old_snapshots() -> None:
    """Delete ark snapshots beyond the retention limit.

    Only snapshots with the ark prefix comment are counted and pruned.
    Manual snapshots (different prefix) are never touched.
    """
    for snap_id in snapshots_to_prune(_snapshots_with_prefix()):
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


@dataclass
class EnablePlan:
    """Dry-run enable data collected by plan_enable alongside its Plan."""

    report: Plan
    baseline_lines: list[str]
    snapshot_seq: int
    prune_list: list[str]
    duration: int | None
    tle_path: str | None
    wrapper_names: tuple[str, ...]
    wrapper_warning: str


def plan_enable(
    user: str, duration: str | None = None, stream: bool = False
) -> EnablePlan:
    """Build the read-only enable plan: checks only, never mutates.

    Runs the preflight gates and the shared guard wrappers _run_enable
    uses (one check per guard; FAIL details are the exact str(e) the live
    path raises), then records the WILL stages in _run_enable mutation
    order. With stream, preflight GATE lines print exactly as
    preflight.run() prints them. No opslog session is opened and no
    mutating helper is called; a shared check may still log.
    """
    report = Plan()
    baseline_lines: list[str] = []
    tle_path: str | None = None
    parsed_duration: int | None = None
    snapshot_seq = 0
    prune_list: list[str] = []
    snapshot_listed = False

    # Headwind preflight gates (one stage per GateResult). When streaming,
    # GATE lines print exactly as in the live preflight.run() path.
    try:
        if stream:
            gate_results = preflight.report(user, on_result=preflight._gate_line)
        else:
            gate_results = preflight.report(user)
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("preflight", False, str(e))
    else:
        for result in gate_results:
            status = result.status
            if status in ("OK", "PASS"):
                report.add_check(result.name, True, result.detail)
            elif status == "FAIL":
                report.add_check(result.name, False, result.detail)
            elif status in ("SKIP", "UNVERIFIED"):
                report.stages.append(
                    Stage(
                        name=result.name,
                        action="",
                        fidelity="F1",
                        status=status,
                        detail=result.detail,
                    )
                )
            else:
                detail = (
                    f"unknown status {status!r}: {result.detail}"
                    if result.detail
                    else f"unknown status {status!r}"
                )
                report.add_check(result.name, False, detail)

    # Shared guard checks, in the order enable reports them.
    try:
        netmgr.guards.check_ark_data_dir()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("ark-data-dir", False, str(e))
    else:
        report.add_check("ark-data-dir", True)

    try:
        netmgr.guards.check_scripts()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("scripts", False, str(e))
    else:
        report.add_check("scripts", True)

    try:
        netmgr.guards.check_blocklist_dnsmasq()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("blocklist-dnsmasq", False, str(e))
    else:
        report.add_check("blocklist-dnsmasq", True)

    try:
        tle_path = netmgr.guards.check_prereqs()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("prerequisites", False, str(e))
    else:
        report.add_check(
            "prerequisites",
            True,
            f"tle: {tle_path}" if tle_path else "",
        )

    try:
        netmgr.guards.audit_package_managers()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("package-managers", False, str(e))
    else:
        report.add_check("package-managers", True)

    try:
        netmgr.guards.audit_vpn_evidence()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("vpn-artifacts", False, str(e))
    else:
        report.add_check("vpn-artifacts", True)

    try:
        netmgr.guards.audit_active_tunnels()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("active-tunnels", False, str(e))
    else:
        report.add_check("active-tunnels", True)

    try:
        netmgr.guards.check_allowlist_nonempty()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("allowlist", False, str(e))
    else:
        report.add_check("allowlist", True)

    try:
        exempted, current_lines = netmgr.guards.drift_report()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("package-drift", False, str(e))
    else:
        baseline_lines = current_lines
        report.add_check(
            "package-drift",
            True,
            f"kernel rollover exempted: {', '.join(exempted)}" if exempted else "",
        )

    try:
        netmgr.guards.require_unrestricted()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("unrestricted-mode", False, str(e))
    else:
        report.add_check("unrestricted-mode", True)

    try:
        _gate_battery()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("battery", False, str(e))
    else:
        report.add_check("battery", True)

    try:
        abort.timeshift_exclusive()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("timeshift-exclusive", False, str(e))
    else:
        report.add_check("timeshift-exclusive", True)

    try:
        state = read_state(required=False)
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("abort-gate", False, str(e))
    else:
        report.add_check(
            "abort-gate",
            state is None,
            ""
            if state is None
            else f"armed: snapshot {state['snapshot_id']} ({STATE_FILE})",
        )

    try:
        current_mode = mode.read()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("mode", False, str(e))
    else:
        report.add_check("mode", current_mode == "unrestricted", current_mode)

    try:
        existing = _snapshots_with_prefix()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("timeshift-snapshots", False, str(e))
    else:
        snapshot_seq = next_snapshot_number(existing)
        prune_list = snapshots_to_prune(existing)
        snapshot_listed = True
        report.add_check(
            "timeshift-snapshots",
            True,
            f"{len(existing)} existing; next "
            f"{TIMESHIFT_SNAPSHOT_PREFIX}-{snapshot_seq}",
        )

    if duration is None:
        report.add_unverified("TLE duration not selected")
    else:
        try:
            parsed_duration = parse_duration(duration)
        except ValueError as e:
            report.add_check("tle-duration", False, str(e))
        else:
            report.add_check("tle-duration", True, f"{duration} ({parsed_duration}s)")

    try:
        member = sudo_member(user)
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("sudo-membership", False, str(e))
    else:
        report.add_check(
            "sudo-membership",
            member,
            f"{user} in sudo group" if member else f"{user} not in sudo group",
        )

    # Artifact/credential checks: validate the exact focused artifacts
    # enable would deploy, before the WILL block. Read-only validators
    # only — no mutating helper runs here, and a failure is recorded and
    # the remaining checks still run.

    try:
        netmgr.firewall.validate_mode("focused")
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("nftables-focused", False, str(e))
    else:
        report.add_check("nftables-focused", True)

    try:
        netmgr.dns.validate_config("focused")
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("dnsmasq-focused", False, str(e))
    else:
        report.add_check("dnsmasq-focused", True)

    # Policies are deployed later in enable, so only the rendered sources
    # are parsed here; policies.verify() on the pre-state is not called.
    try:
        rendered_policies = netmgr.policies.render_templates()
        for policy_path, content in rendered_policies.items():
            try:
                json.loads(content)
            except ValueError as e:
                raise ValueError(f"{policy_path}: {e}") from e
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("policy-templates", False, str(e))
    else:
        report.add_check("policy-templates", True, f"{len(rendered_policies)} rendered")

    try:
        rendered_bookmarks = netmgr.policies.render_chromium_bookmarks()
        for bookmarks_path, content in rendered_bookmarks.items():
            try:
                json.loads(content)
            except ValueError as e:
                raise ValueError(f"{bookmarks_path}: {e}") from e
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("chromium-bookmarks", False, str(e))
    else:
        report.add_check(
            "chromium-bookmarks", True, f"{len(rendered_bookmarks)} rendered"
        )

    wrapper_names: tuple[str, ...] = ()
    wrapper_warning = ""
    try:
        deploy_plan = netmgr.wrappers.plan_deploy()
        for body in deploy_plan.shims_to_write.values():
            netmgr.wrappers.validate_shim(body)
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("wrapper-shims", False, str(e))
    else:
        app_shims = len(deploy_plan.shims_to_write) - 1  # grants; inet is last
        detail = f"{app_shims} app shim(s) + inet valid"
        if deploy_plan.missing_shims:
            detail += (
                f"; not yet deployed: {', '.join(deploy_plan.missing_shims)}"
                " (will deploy on enable)"
            )
        if deploy_plan.drifted_shims:
            detail += (
                f"; drifted: {', '.join(deploy_plan.drifted_shims)}"
                " (will rewrite on enable)"
            )
        if deploy_plan.stale_shims:
            detail += f"; stale: {', '.join(deploy_plan.stale_shims)}"
        report.add_check("wrapper-shims", True, detail)
        # Missing targets are still rendered and written on deploy, so
        # they are reported SKIP, never FAIL.
        if deploy_plan.missing_targets:
            report.stages.append(
                Stage(
                    name="wrapper-missing-targets",
                    action="",
                    fidelity="F1",
                    status="SKIP",
                    detail=(
                        "missing targets (still written on deploy): "
                        + ", ".join(deploy_plan.missing_targets)
                    ),
                )
            )

    # Grant presence/parity is a hard gate: a forgotten grant is locked in
    # for the whole timelock (add/deploy require unrestricted). Zero grants
    # in both files is legitimate, so it warns (SKIP) instead of failing.
    try:
        grant_status = netmgr.wrappers.grant_findings()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("wrapper-grants", False, str(e))
    else:
        wrapper_names = tuple(os.path.basename(g.realpath) for g in grant_status.grants)
        if grant_status.failures:
            report.add_check("wrapper-grants", False, "; ".join(grant_status.failures))
        elif grant_status.warnings:
            wrapper_warning = "; ".join(grant_status.warnings)
            report.stages.append(
                Stage(
                    name="wrapper-grants",
                    action="",
                    fidelity="F1",
                    status="SKIP",
                    detail=f"warning: {wrapper_warning}",
                )
            )
        else:
            report.add_check(
                "wrapper-grants",
                True,
                f"{len(grant_status.grants)} grant(s): " + ", ".join(wrapper_names),
            )

    android_rendered: str | None = None
    try:
        android_rendered = android_lock.render(android_lock._packaged_text())
        android_lock.validate_rules(android_rendered)
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("android-udev-rules", False, str(e))
    else:
        report.add_check("android-udev-rules", True)

    try:
        android_state = android_lock.state()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("android-lock-state", False, str(e))
    else:
        if android_state == "unknown":
            report.add_check(
                "android-lock-state",
                False,
                "unknown (foreign or partial mask)",
            )
        else:
            report.add_check("android-lock-state", True, android_state)

    # Pre-state either way: not-yet-applied (or stale) files are what
    # enable's lock step writes; a foreign mask already FAILs above.
    try:
        applied = (
            android_lock._files_applied(android_rendered)
            if android_rendered is not None
            else None
        )
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("android-lock-files", False, str(e))
    else:
        if applied is None:
            report.add_check(
                "android-lock-files",
                False,
                "not checked: android-udev-rules render failed",
            )
        else:
            report.add_check(
                "android-lock-files",
                True,
                "already applied"
                if applied
                else "not yet applied (will apply on enable)",
            )

    try:
        acct_findings = android_lock.account_findings(user)
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("android-lock-accounts", False, str(e))
    else:
        report.add_check(
            "android-lock-accounts",
            not acct_findings,
            "; ".join(acct_findings)
            if acct_findings
            else f"single login user '{user}'",
        )

    try:
        traces = lib.trace_inventory()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("user-trace-inventory", False, str(e))
    else:
        report.add_check("user-trace-inventory", True, f"{len(traces)} paths")

    try:
        schema_findings = headwind.admin_schema_findings()
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("headwind-schema", False, str(e))
    else:
        report.add_check(
            "headwind-schema",
            not schema_findings,
            "password, authToken present"
            if not schema_findings
            else f"missing users columns: {', '.join(schema_findings)}",
        )

    cask_path = os.path.join(lib.CASK_DIR, "system.cask")
    if not Path(cask_path).is_file():
        report.stages.append(
            Stage(
                name="cask-file",
                action="",
                fidelity="F1",
                status="SKIP",
                detail="cask will be created on apply",
            )
        )
    else:
        try:
            lib.gate_cred_file(cask_path)
        except _PLAN_CHECK_ERRORS as e:
            report.add_check("cask-file", False, str(e))
        else:
            report.add_check("cask-file", True, cask_path)

    try:
        immutable_lib.check_available()
        mode_flag = immutable_lib.flag_status(mode.MODE_FILE)
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("immutable-mode-file", False, str(e))
    else:
        report.add_check(
            "immutable-mode-file",
            mode_flag in ("immutable", "clear"),
            f"{mode.MODE_FILE}: {mode_flag}",
        )

    try:
        state_dir = Path(ARK_DATA_DIR) / "state"
        writable = state_dir.is_dir() and os.access(state_dir, os.W_OK)
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("state-dir", False, str(e))
    else:
        report.add_check(
            "state-dir",
            writable,
            str(state_dir) if writable else f"{state_dir} missing or not writable",
        )

    try:
        deluser_path = shutil.which("deluser")
    except _PLAN_CHECK_ERRORS as e:
        report.add_check("deluser-available", False, str(e))
    else:
        report.add_check(
            "deluser-available",
            deluser_path is not None,
            deluser_path or "deluser not found on PATH",
        )

    # Planned mutations in _run_enable order. The PostgreSQL stop/start
    # pair is split around the snapshot + state write, exactly as
    # _run_enable runs them.
    report.add_will("stop PostgreSQL for the snapshot")
    if snapshot_listed:
        report.add_will(f"create snapshot {TIMESHIFT_SNAPSHOT_PREFIX}-{snapshot_seq}")
    else:
        report.add_will("create rollback snapshot")
    report.add_will(f"write {STATE_FILE} and append armed journal entry")
    report.add_will("start PostgreSQL")
    if snapshot_listed and prune_list:
        report.add_will(f"prune old snapshots: {', '.join(prune_list)}")
    elif snapshot_listed:
        report.add_will("prune old snapshots (none beyond retention)")
    else:
        report.add_will("prune old snapshots")
    report.add_will("rotate Headwind admin password")
    report.add_will("cask credentials and randomize root password")
    report.add_will("configure focused DNS")
    report.add_will("apply focused firewall")
    report.add_will("deploy network wrappers")
    report.add_will("deploy browser policies")
    report.add_will("lock host ADB access")
    report.add_will("wipe user traces")
    report.add_will("write focused mode")
    report.add_will(f"remove {user} from sudo group")
    report.add_will("close abort gate")
    report.add_will("reboot")

    return EnablePlan(
        report=report,
        baseline_lines=baseline_lines,
        snapshot_seq=snapshot_seq,
        prune_list=prune_list,
        duration=parsed_duration,
        tle_path=tle_path,
        wrapper_names=wrapper_names,
        wrapper_warning=wrapper_warning,
    )


def cmd_enable(*, plan: bool = False, plain: bool = False) -> None:
    """Transactional focused-mode entry (ark-enable-flow.md)."""
    if plan:
        p = plan_enable(_get_user())
        print(p.report.render(color=color_enabled(plain)))
        sys.exit(p.report.exit_code)
    try:
        p = plan_enable(_get_user(), stream=True)
        if p.report.failed:
            first_fail = next(
                stage for stage in p.report.stages if stage.status == "FAIL"
            )
            if first_fail.name in _PREFLIGHT_GATE_NAMES:
                fail_session(
                    "enable",
                    f"Headwind preflight failed at gate '{first_fail.name}'\n"
                    "  Fix the failing gate above, then re-run: sudo ark enable",
                )
            fail_session("enable", first_fail.detail)
        else:
            _run_enable(p)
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
            hint=_ABORT_HINT,
        )
    except KeyboardInterrupt:
        opslog.end_session("enable", "CANCELLED")
        print("\nCancelled.", file=sys.stderr)
        sys.exit(130)


def _run_enable(plan: EnablePlan) -> None:
    user = _get_user()
    tle_bin = plan.tle_path or ""

    # Phase-1 success lines (pre-plan live order/wording): plan_enable
    # already ran these checks, so emit the lines without re-running any.
    # Battery is omitted — _gate_battery() already logged during planning.
    opslog.set_step("Preflight")
    counts = netmgr.blocklist.manage.blocklist_counts()
    opslog.ok("ark data dir present")
    opslog.ok("scripts executable")
    opslog.ok("blocklist.dnsmasq.conf present")
    opslog.ok(
        f"blocklist ready: custom {counts['custom']}, "
        f"upstream {counts['upstream']} ({counts['sources']} sources), "
        f"exemptions {counts['exemptions']}, generated {counts['generated']} domains"
    )
    opslog.ok("no conflicting package managers")
    opslog.ok("no VPN artifacts detected")
    opslog.ok("no active tunnel interfaces")
    drift_stage = next(
        (stage for stage in plan.report.stages if stage.name == "package-drift"),
        None,
    )
    if drift_stage is not None and drift_stage.detail.startswith(
        "kernel rollover exempted: "
    ):
        exempted = drift_stage.detail.removeprefix("kernel rollover exempted: ")
        opslog.warn(f"kernel rollover exempted from drift gate: {exempted}")
    else:
        opslog.ok("no package drift since last baseline")
    opslog.ok("network + credential prerequisites pass")
    opslog.ok("timeshift ark-exclusive")
    if plan.wrapper_warning:
        opslog.warn(f"wrapper grants: {plan.wrapper_warning}")

    # ── Phase 2 — Confirmations + snapshot + state file ───────────────────────
    opslog.set_step("Impact confirmation")
    print("\n  Enable Focus Mode\n", file=sys.stderr)
    print("  State: unrestricted -> focused\n", file=sys.stderr)
    print("  This will:", file=sys.stderr)
    print("    - Quiesce PostgreSQL and create the rollback snapshot", file=sys.stderr)
    print("    - [irreversible] Randomize the Headwind admin password", file=sys.stderr)
    print(
        "    - [irreversible] Randomize the root password and cask both "
        "credentials with TLE",
        file=sys.stderr,
    )
    print("    - Configure dnsmasq allowlist (focused)", file=sys.stderr)
    print("    - Apply nftables firewall rules (focused)", file=sys.stderr)
    print(
        "    - Deploy network wrappers ("
        + (
            ", ".join([*plan.wrapper_names, "inet"])
            if plan.wrapper_names
            else "inet only — no utilities configured"
        )
        + ")",
        file=sys.stderr,
    )
    print("    - Deploy browser policies (Chrome)", file=sys.stderr)
    print("    - Deploy bookmarks", file=sys.stderr)
    print("    - Lock host-side ADB access", file=sys.stderr)
    print(
        "    - [irreversible] Wipe clipboard, shell history, browser cache and browsing history",
        file=sys.stderr,
    )
    print("    - Write focused mode", file=sys.stderr)
    print(f"    - [irreversible] Remove sudo access for {user}", file=sys.stderr)
    print("    - [irreversible] Reboot\n", file=sys.stderr)
    opslog.warn(
        "After enabling, blocklist sources are frozen until timelock "
        "expiry — netmgr edits are unrestricted-only"
    )
    if not confirm("  Proceed? [y/N] "):
        opslog.end_session("enable", "CANCELLED")
        sys.exit(1)

    # ── Phase 3 — Final confirmation (point of no return) ─────────────────────
    opslog.set_step("Final confirmation")
    duration = lib.prompt_duration()
    print("\n============================================", file=sys.stderr)
    print(
        "  Root password will be randomized and encrypted with TLE.",
        file=sys.stderr,
    )
    print(f"  Encryption time: {duration}", file=sys.stderr)
    print("  1) Proceed", file=sys.stderr)
    print("  2) Change encryption time", file=sys.stderr)
    print("  3) Abort", file=sys.stderr)
    print("  Enter = 3) Abort", file=sys.stderr)
    while True:
        print("  Choice: ", end="", file=sys.stderr)
        try:
            choice = input().strip()
        except EOFError:
            choice = "3"
        if not choice:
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

    netmgr.guards.write_package_baseline(plan.baseline_lines)
    opslog.ok("package baseline captured")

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
    try:
        headwind.set_admin_password(admin_pw)
        headwind.verify_admin_password(admin_pw)
    except headwind.HeadwindError as e:
        raise _EnableError(
            f"Headwind admin credential failed ({e})\n  {_ABORT_HINT}"
        ) from None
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
        raise _EnableError(f"cask failed ({e})\n  {_ABORT_HINT}") from None

    # ── Phase 6 — Network lockdown ────────────────────────────────────────────
    opslog.set_step("Network lockdown")
    try:
        netmgr.dns.configure("focused")
        netmgr.firewall.apply("focused")
        # Rebuild shims + inet while mode is still unrestricted (deploy requires it)
        netmgr.wrappers.deploy()
        # Read back: wanted shims must now match the rendered bodies exactly.
        after = netmgr.wrappers.plan_deploy()
        if after.missing_shims or after.drifted_shims:
            raise netmgr.wrappers.WrapperError(
                "wrapper deploy verification failed:"
                f" missing {', '.join(after.missing_shims) or 'none'};"
                f" drifted {', '.join(after.drifted_shims) or 'none'}"
            )
    except (
        subprocess.SubprocessError,
        RuntimeError,
        OSError,
        netmgr.wrappers.WrapperError,
    ) as e:
        raise _EnableError(
            f"network configuration failed ({e})\n  {_ABORT_HINT}"
        ) from None
    opslog.ok("network wrappers deployed: " + ", ".join([*plan.wrapper_names, "inet"]))

    opslog.set_step("Browser policies")
    try:
        netmgr.policies.deploy()
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        raise _EnableError(
            f"browser policy deployment failed ({e})\n  {_ABORT_HINT}"
        ) from None

    # ── Phase 7 — ADB host lock + user trace cleanup ──────────────────────────
    opslog.set_step("ADB host lock")
    try:
        android_lock.lock(user)
    except android_lock.AndroidLockError as e:
        raise _EnableError(f"{e}\n  {_ABORT_HINT}") from None
    opslog.ok("ADB host lock verified")

    opslog.set_step("User trace cleanup")
    lib.wipe_user_traces()

    opslog.set_step("Mode write")
    try:
        mode.write("focused")
    except (OSError, ValueError, immutable_lib.ImmutableError) as e:
        raise _EnableError(f"failed to write mode: {e}\n  {_ABORT_HINT}") from None
    if mode.read() != "focused":
        raise _EnableError(
            f"failed to verify mode write — check {ARK_DATA_DIR}/mode\n  {_ABORT_HINT}"
        )
    opslog.ok("mode = focused")

    opslog.set_step("Sudo removal")
    from ark import deluser_sudo

    try:
        removed = deluser_sudo()
    except OSError as e:
        raise _EnableError(
            f"failed to remove user from sudo group: {e}\n  {_ABORT_HINT}"
        ) from None
    if not removed:
        raise _EnableError(f"failed to remove user from sudo group\n  {_ABORT_HINT}")
    opslog.ok("user removed from sudo group")

    close_gate("enable-ok", snapshot_id)
    opslog.end_session("enable", "OK")
    reboot_with_countdown(force=True)
