#!/usr/bin/env python3
"""Ark system deploy: static files + state (offline half of the ark deploy;
successor of lib/60-ark.sh).

Ports check_retired_paths → deploy_adapters →
deploy_ark_scripts → deploy_ark_domains → deploy_nftables → deploy_polkit
→ deploy_resolv → deploy_systemd → deploy_sysctl → deploy_ark → deploy_ark_perms → deploy_timeshift
(relative order). Rendered-policy + live-actuation steps (deploy_sudoers,
subst_templates, deploy_system_dns, deploy_blocklist, deploy_browser_
policies, validate_configs, reload_services) live in 61-ark-policy.py.

Runs as your normal user and escalates internally via sudo (never run
this module itself as root). No network calls anywhere in this module.

Run standalone: python3 lib/60-ark-deploy.py
Rollback: redeploy from the desired git commit; no pre-deploy copy is kept.
Wired into install.py as 60-ark-deploy

Exit codes:
    0  deployed
    1  failure (fail-closed; False/empty never means failure)
Stdlib only.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "lib" / "helpers"))  # for preconditions (ADR-011)

import ark_common  # noqa: E402
from ark_common import (  # noqa: E402
    deploy_file,
    log,
    log_error,
    log_ok,
    log_step,
    log_warn,
    priv_exists,
    run_priv,
)
from preconditions import require_user  # noqa: E402  (refuse-root guard)


def _run_fatal(*args: str) -> str:
    """run_priv that raises on nonzero (bash set -e parity). Returns output."""
    rc, out = run_priv(*args)
    if rc != 0:
        raise RuntimeError(f"sudo -n {' '.join(args)} failed (rc={rc}): {out.strip()}")
    return out


def _mkdir_p(*dirs: str) -> None:
    _run_fatal("mkdir", "-p", *dirs)


def check_retired_paths(data_path: str) -> None:
    """Fail closed if retired v1 paths linger (deploy never removes files)."""
    log_step("Checking for retired v1 paths")
    # Bare tests correct: /etc/systemd/system and scripts/ are 755 (user-readable).
    found = False
    for p in (
        "/etc/systemd/system/ark-transition.timer",
        "/etc/systemd/system/ark-transition.service",
        f"{data_path}/scripts/ark-transition.sh",
    ):
        if os.path.exists(p) or os.path.islink(p):
            log_error(f"Retired path still present: {p}")
            found = True
    if found:
        log_error("Manual pre-install cleanup required: stop + disable the")
        log_error("ark-transition timer/service and delete the transition")
        log_error("script, then re-run install.py (deploy never removes files).")
        raise RuntimeError("retired paths present")
    log_ok("No retired ark-transition paths present")


def deploy_adapters(lib_path: str) -> bool:
    """Deploy ark helper scripts. Returns True if anything changed."""
    log_step("Deploying adapters")
    changed = False
    _mkdir_p(lib_path)
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/adapters/discover-session.py",
        f"{lib_path}/discover-session.py",
    )
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/adapters/clipboard-clear.sh",
        f"{lib_path}/clipboard-clear.sh",
        "755",
    )
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/adapters/terminal", f"{lib_path}/terminal", "755"
    )
    log_ok(f"Adapters deployed to {lib_path}")
    return changed


def deploy_ark_scripts(data_path: str) -> bool:
    """Deploy ark scripts + sub-packages + immutable wrapper. True if changed."""
    log_step("Deploying ark scripts")
    changed = False
    scripts = f"{data_path}/scripts"
    _mkdir_p(scripts)
    # Top-level scripts: ark.py shim, immutable_lib.py, mode.py, netmgr.py.
    # Open glob, sorted (1:1 with "$REPO_ROOT"/ark/scripts/*.py).
    for f in sorted((REPO_ROOT / "ark" / "scripts").glob("*.py")):
        if f.is_file():
            changed |= deploy_file(f, f"{scripts}/{f.name}", "644")
    # opslog (from lib/helpers/)
    changed |= deploy_file(REPO_ROOT / "lib/helpers/opslog.py", f"{scripts}/opslog.py")
    # Sub-packages: ark/, cask/, netmgr/
    for pkg in ("ark", "cask", "netmgr"):
        for f in sorted((REPO_ROOT / "ark" / "scripts" / pkg).rglob("*.py")):
            if not f.is_file():
                continue
            rel = f.relative_to(REPO_ROOT / "ark" / "scripts")
            _mkdir_p(f"{scripts}/{rel.parent}")
            changed |= deploy_file(f, f"{scripts}/{rel}")
    # immutable.sh wrapper + netns allowlist
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/immutable/immutable.sh", f"{scripts}/immutable.sh", "755"
    )
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/netns-exec-allowlist.txt",
        f"{data_path}/netns-exec-allowlist.txt",
        "644",
    )
    log_ok("Ark scripts deployed")
    return changed


def deploy_ark_domains(data_path: str) -> bool:
    """Deploy locked domain lists (640). Returns True if anything changed."""
    log_step("Deploying domain lists")
    changed = False
    _mkdir_p(f"{data_path}/domains/locked", f"{data_path}/domains/focused")
    for name in ("infra.txt", "base.txt", "session.txt", "deny.txt"):
        changed |= deploy_file(
            REPO_ROOT / "etc/ark/domains/locked" / name,
            f"{data_path}/domains/locked/{name}",
            "640",
        )
    log_ok("Domain lists deployed")
    return changed


def _validate_nftables() -> None:
    """Render both nftables templates + `nft -c` the output; fail closed.

    Validates rendered temp files only — never the deployed
    /etc/nftables.conf, which still contains gomplate markers.
    """
    gomplate = shutil.which("gomplate")
    if gomplate is None:
        raise RuntimeError("gomplate not found — cannot validate nftables templates")
    env = ark_common.render_env()
    for name in ("nftables.conf.base", "nftables.conf.restricted"):
        src = REPO_ROOT / "etc/ark/nftables" / name
        proc = subprocess.run(
            ["gomplate", "--missing-key", "error", "-f", str(src)],
            capture_output=True,
            text=True,
            env=env,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"gomplate failed for {name}: {proc.stderr.strip()}")
        tmp = ""
        try:
            fd, tmp = tempfile.mkstemp(prefix=f".{name}.", suffix=".nft")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(proc.stdout)
            _run_fatal("nft", "-c", "-f", tmp)
        finally:
            if tmp:
                os.unlink(tmp)


def deploy_nftables(data_path: str) -> bool:
    """Deploy nftables base + staged copies. Returns True if changed."""
    log_step("Deploying nftables")
    _validate_nftables()
    changed = False
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/nftables/nftables.conf.base", "/etc/nftables.conf"
    )
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/nftables/nftables.conf.base",
        f"{data_path}/nftables.conf.base",
        "640",
    )
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/nftables/nftables.conf.restricted",
        f"{data_path}/nftables.conf.restricted",
        "640",
    )
    log_ok("nftables deployed")
    return changed


def deploy_polkit() -> bool:
    """Deploy polkit rules. Returns True if changed."""
    log_step("Deploying polkit rules")
    _mkdir_p("/etc/polkit-1/rules.d")
    changed = deploy_file(
        REPO_ROOT / "etc/ark/polkit/99-ark-polkit.rules",
        "/etc/polkit-1/rules.d/99-ark-polkit.rules",
    )
    log_ok("Polkit rules deployed")
    return changed


def deploy_resolv() -> bool:
    """Deploy netns resolv.conf. Returns True if changed."""
    log_step("Deploying netns resolv")
    _mkdir_p("/etc/netns/internet-netns")
    changed = deploy_file(
        REPO_ROOT / "etc/ark/resolv/internet-netns.resolv.conf",
        "/etc/netns/internet-netns/resolv.conf",
    )
    log_ok("Netns resolv.conf deployed")
    return changed


def deploy_systemd() -> bool:
    """Deploy systemd service + nftables override. Returns True if changed."""
    log_step("Deploying systemd service")
    changed = False
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/systemd/internet-netns.service",
        "/etc/systemd/system/internet-netns.service",
    )
    _mkdir_p("/etc/systemd/system/nftables.service.d")
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/systemd/nftables.service.d/override.conf",
        "/etc/systemd/system/nftables.service.d/override.conf",
    )
    # Temporary in-ns DNS incident logger (backlog 021, review by 2027-06-13):
    # log-only instrumentation, no auto-repair. Enable is idempotent and
    # warn-only so a timer hiccup never fails the deploy.
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/systemd/ark-netns-probe.service",
        "/etc/systemd/system/ark-netns-probe.service",
    )
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/systemd/ark-netns-probe.timer",
        "/etc/systemd/system/ark-netns-probe.timer",
    )
    # daemon-reload + probe-timer enable deliberately live in main,
    # after _render_staged_templates(): systemd must never load a raw
    # template unit (broken ExecStart tokens).
    log_ok("internet-netns.service + nftables override + netns probe deployed")
    return changed


def _render_staged_templates() -> None:
    """Render gomplate templates staged by the deploy_file steps above.

    Runs the same render_templates.py pass 61's substitution uses
    (atomic in-place render), here in 60 so a --only 60 run never
    leaves raw templates live: the per-netns resolv.conf must never
    sit unrendered on its deployed path, and the daemon-reload in
    main must never see an unrendered unit. Fail-closed: any render
    failure raises before the reload.
    """
    render_paths = ark_common.env_paths()["ARK_RENDER_PATHS"].split()
    renv = ark_common.render_env()
    rc, out = run_priv(
        "env",
        *(f"{k}={v}" for k, v in renv.items()),
        "python3",
        str(REPO_ROOT / "lib/helpers/render_templates.py"),
        *render_paths,
    )
    if rc != 0:
        log_error(f"Template rendering failed (rc={rc}):")
        log_error(out.strip())
        raise RuntimeError("template rendering failed")
    log_ok(out.strip())


def deploy_sysctl() -> bool:
    """Deploy sysctl drop-in + apply live (warn-only). True if the file changed."""
    log_step("Deploying sysctl")
    _mkdir_p("/etc/sysctl.d")
    changed = deploy_file(
        REPO_ROOT / "etc/ark/sysctl.d/99-internet-netns.conf",
        "/etc/sysctl.d/99-internet-netns.conf",
    )
    # log_run mirror: each output line goes through log() (stdout is the
    # transcript install.py captures); the refresh itself never fails the run.
    rc, out = run_priv("sysctl", "--system")
    for line in out.splitlines():
        log(line)
    if rc != 0:
        log_warn("sysctl --system failed — forwarding may not be live")
    else:
        log_ok("ip_forward=1 enabled")
    return changed


def deploy_ark(bin_path: str) -> bool:
    """Deploy ark CLI + netmgr entry points. Returns True if changed."""
    log_step("Deploying ark tools")
    changed = False
    changed |= deploy_file(
        REPO_ROOT / "etc/ark/netmgr-bin.py", f"{bin_path}/netmgr", "755"
    )
    changed |= deploy_file(REPO_ROOT / "ark/scripts/ark.py", f"{bin_path}/ark", "755")
    log_ok(f"Ark tools deployed to {bin_path}")
    return changed


def deploy_ark_perms(data_path: str) -> bool:
    """Harden ark data dirs + immutable flags (fail-closed).

    Returns True only for one-time transitions (mode bootstrap) — routine
    enforcement is noise, not change.
    """
    log_step("Setting ark permissions")
    changed = False
    # Raw chattr calls below are the deploy-time clear/set pattern. Exempt
    # from immutable_lib routing: repair_immutable (below) runs immediately
    # after and verifies + self-heals every flag, so raw calls are the fast
    # path with the module as the safety net.
    run_priv("chattr", "-i", f"{data_path}/mode")
    # Bootstrap /opt/ark/mode — create iff absent (root:root 0644; +i applied
    # below). An existing file is live state and is never touched or clobbered.
    # Bare test (no sudo): the parent dir is user-traversable here.
    if not os.path.isfile(f"{data_path}/mode"):
        _run_fatal(
            "sh",
            "-c",
            f"printf 'unrestricted\\n' | tee {shlex.quote(data_path + '/mode')} >/dev/null",
        )
        changed = True
    run_priv("chattr", "-i", f"{data_path}/cask/system.cask")
    _run_fatal("chown", "-R", "root:root", data_path)
    _run_fatal("chmod", "755", data_path)
    _mkdir_p(f"{data_path}/cask")
    rc, _ = run_priv("chown", "root:root", f"{data_path}/cask")
    if rc != 0:
        log_warn("cask chown failed")
    rc, _ = run_priv("chmod", "750", f"{data_path}/cask")
    if rc != 0:
        log_warn("cask chmod failed")
    _mkdir_p(f"{data_path}/logs")
    _run_fatal("chown", "root:root", f"{data_path}/logs")
    _run_fatal("chmod", "750", f"{data_path}/logs")
    # Raw chattr: deploy-time set (repair_immutable below self-heals).
    run_priv("chattr", "+i", f"{data_path}/mode")
    run_priv("chattr", "+i", f"{data_path}/cask/system.cask")

    # Self-heal any crash-interrupted cask/mode writes, then verify flags.
    # metadata.json is write-hot fallback metadata — atomic replace, no +i.
    immutable_lib = f"{data_path}/scripts/immutable_lib.py"
    rc, out = run_priv(
        "python3",
        immutable_lib,
        "repair",
        f"{data_path}/mode",
        f"{data_path}/cask/system.cask",
    )
    for line in out.splitlines():
        log(line)
    if rc != 0:
        log_error("immutable_lib repair reported failures — verifying below")

    imm_fail = False
    for f in (
        f"{data_path}/mode",
        f"{data_path}/cask/system.cask",
    ):
        if priv_exists("-e", f):
            # Exact match: immutable_lib prints NOT-IMMUTABLE when the flag is
            # clear, and a substring test would match that too. Fixed here —
            # the .sh stays frozen.
            _, status = run_priv("python3", immutable_lib, "is", f)
            if status.strip() != "IMMUTABLE":
                log_error(f"Immutable flag missing on {f}")
                imm_fail = True
    if imm_fail:
        log_error(
            "Immutable-flag verification failed — fix the flags, then re-run deploy"
        )
        raise RuntimeError("immutable-flag verification failed")
    log_ok("Ark permissions set")
    return changed


def _bootstrap_timeshift_config(tsjson: str) -> bool:
    """Seed timeshift.json from the package default when absent.

    Returns True when the exclude injector may run on tsjson (config
    present or seeded). Never raises — every failure path warns and
    returns False so a missing/uninitialized timeshift degrades to a
    skipped injection instead of failing the whole deploy.

    Seeding sets backup_device_uuid from the root filesystem UUID
    (findmnt) so `timeshift --create` works: snapshots on the root
    partition under /timeshift are the upstream default (Debian
    timeshift README) and no spare partition exists on this class of
    machine. Schedules stay all-false — required by
    abort.timeshift_exclusive (timeshift is ark-exclusive; snapshots
    are created on demand by `ark enable` only).
    """
    # which() is a PATH lookup, never executes the binary — timeshift
    # demands root for operational subcommands, so an exec-based probe
    # would need sudo just to answer "is it installed".
    if shutil.which("timeshift") is None:
        log_warn("timeshift not installed — skipping config bootstrap")
        return False
    if os.path.isfile(tsjson):
        return True
    # Bare test correct: /etc/timeshift/ is 755 and default.json is 644
    # (user-readable); default.json is the package-shipped seed.
    seed = Path("/etc/timeshift/default.json")
    if not seed.is_file():
        log_warn(f"{tsjson} missing and no seed at {seed} — skipping bootstrap")
        return False
    rc, uuid = run_priv("findmnt", "-no", "UUID", "/")
    uuid = uuid.strip()
    if rc != 0 or not uuid:
        log_warn("cannot detect root filesystem UUID — skipping bootstrap")
        return False
    try:
        cfg = json.loads(seed.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log_warn(f"cannot parse {seed}: {exc} — skipping bootstrap")
        return False
    if not isinstance(cfg, dict):
        log_warn(f"{seed} top-level JSON is not an object — skipping bootstrap")
        return False
    cfg["backup_device_uuid"] = uuid
    cfg["do_first_run"] = "false"
    # cp to a staging name + rename so a mid-copy failure can never leave
    # a truncated timeshift.json behind (partial JSON would poison the
    # injector and fail the deploy on the next run).
    staging = f"{tsjson}.new"
    tmp = ""
    try:
        fd, tmp = tempfile.mkstemp(prefix=".timeshift.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        rc, _ = run_priv("cp", tmp, staging)
        if rc != 0:
            raise OSError(f"cp to {staging} failed (rc={rc})")
        rc, _ = run_priv("mv", staging, tsjson)
        if rc != 0:
            raise OSError(f"mv to {tsjson} failed (rc={rc})")
    except OSError as exc:
        log_warn(f"timeshift config bootstrap failed: {exc} — skipping")
        run_priv("rm", "-f", staging)
        return False
    finally:
        if tmp:
            run_priv("rm", "-f", tmp)
    log_ok(f"Bootstrapped {tsjson} from {seed} (backup device UUID {uuid})")
    return True


def deploy_timeshift(data_path: str, helpers_dir: Path) -> bool:
    """Configure timeshift abort hook + excludes + state dir.

    True if the hook changed or timeshift.json content changed (hash diff —
    the injector exits 0 for both injected and noop); enforcement is noise.
    A missing timeshift app/config degrades to a warned skip (see
    _bootstrap_timeshift_config), never a deploy failure.
    """
    log_step("Configuring timeshift for ark abort")

    # Abort state dir — the abort oracle (/opt/ark/state/enable.json) lives
    # here. 0750 root; NOT chattr +i'd (the restore-hook must be able to
    # delete enable.json, and the state dir is timeshift-excluded).
    _mkdir_p(f"{data_path}/state")
    _run_fatal("chown", "root:root", f"{data_path}/state")
    _run_fatal("chmod", "0750", f"{data_path}/state")

    # Restore-hook: run-parts requires a dotless name + exec bit. Written by
    # timeshift right before the forced reboot on an online restore; deletes
    # enable.json (breaks the re-abort reboot loop) + appends END abort: OK.
    _mkdir_p("/etc/timeshift/restore-hooks.d")
    changed = deploy_file(
        REPO_ROOT / "etc/ark/timeshift/99-ark-abort-log",
        "/etc/timeshift/restore-hooks.d/99-ark-abort-log",
        "755",
    )

    # Idempotently inject the ark excludes. /opt/ark/logs must survive a
    # restore (the hook writes its marker there); /opt/ark/state must survive
    # so the abort gate semantics stay deterministic post-restore.
    # Stdlib helper (no jq dependency — jq is not in the stage-0 set).
    # Bootstrap first: seed a missing timeshift.json from the package
    # default (root device auto-detected); skip gracefully when timeshift
    # is absent or uninitialized rather than failing the deploy.
    tsjson = "/etc/timeshift/timeshift.json"
    if not _bootstrap_timeshift_config(tsjson):
        log_warn("timeshift exclude injection skipped (60 continues)")
        return changed
    rc_before, hash_before = run_priv("sha256sum", tsjson)
    rc, out = run_priv(
        "python3",
        str(helpers_dir / "timeshift_excludes.py"),
        tsjson,
        f"{data_path}/logs/***",
        f"{data_path}/state/***",
    )
    for line in out.splitlines():
        log(line)
    if rc != 0:
        log_error(f"timeshift exclude injection failed: {tsjson}")
        raise RuntimeError("timeshift exclude injection failed")
    _, hash_after = run_priv("sha256sum", tsjson)
    if rc_before != 0 or hash_before != hash_after:
        changed = True
    _run_fatal("chown", "root:root", tsjson)
    _run_fatal("chmod", "644", tsjson)
    log_ok(f"Timeshift excludes: {data_path}/logs/*** + {data_path}/state/***")
    return changed


def _result(status: str, changed: bool, message: str) -> None:
    print(
        f'RESULT {{"status": "{status}", "changed": {str(changed).lower()}, '
        f'"message": {json.dumps(message)}}}'
    )


def main(argv: list[str]) -> int:
    if {"-h", "--help"} & set(argv[1:]):
        print("Deploy ark system state: files + perms (offline, no network).")
        print("usage: python3 lib/60-ark-deploy.py")
        return 0
    if not require_user("lib/60-ark-deploy.py", "python3 lib/60-ark-deploy.py"):
        return 1
    if run_priv("true")[0] != 0:
        log_error(
            "no cached sudo ticket — run `sudo -v` (or ./install.py --only 60,61), then retry"
        )
        _result("FAIL", False, "sudo unavailable")
        return 1
    try:
        paths = ark_common.env_paths()
        data_path = paths["ARK_DATA_PATH"]
        bin_path = paths["ARK_BIN_PATH"]
        lib_path = paths["ARK_LIB_PATH"]
        helpers_dir = REPO_ROOT / "lib" / "helpers"

        changed = False
        log_step("Ark deploy")
        check_retired_paths(data_path)
        changed |= deploy_adapters(lib_path)
        changed |= deploy_ark_scripts(data_path)
        changed |= deploy_ark_domains(data_path)
        changed |= deploy_nftables(data_path)
        changed |= deploy_polkit()
        changed |= deploy_resolv()
        changed |= deploy_systemd()
        changed |= deploy_sysctl()
        changed |= deploy_ark(bin_path)
        changed |= deploy_ark_perms(data_path)
        changed |= deploy_timeshift(data_path, helpers_dir)
        _render_staged_templates()
        # Warn-only reload (as before): render failures already raised
        # above, so systemd only ever loads rendered units here.
        rc, _ = run_priv("systemctl", "daemon-reload")
        if rc != 0:
            log_warn("systemctl daemon-reload failed — probe timer may be stale")
        rc, _ = run_priv("systemctl", "enable", "--now", "ark-netns-probe.timer")
        if rc != 0:
            log_warn("could not enable ark-netns-probe.timer")
    except Exception as exc:
        log_error(f"60-ark-deploy: {exc}")
        _result("FAIL", False, str(exc))
        return 1

    log_step("Ark deploy complete")
    _result("OK", changed, "ark deploy complete")
    print("60-ark-deploy: deployed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
