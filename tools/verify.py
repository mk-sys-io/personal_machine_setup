#!/usr/bin/env python3
"""verify — post-install health verifier for linux_setup.

Read-only acceptance check to run after reboot, before 40-restore
(pre-restore gate; re-runnable): proves the state pre-reboot modules cannot
(nvidia.ko binds at boot, ifupdown->NetworkManager migration persists, ark
runtime vs files, mdm panel vs manual-pending state). Answers "is this
system verified stable?" with one screen of sentences and a single exit
code. Never converges, never trunk-wired.

Exit codes:
    0  all checks OK, SKIP or WARN
    1  at least one FAIL
    2  usage error (bad flag / unknown --only key / run as root)

Stdlib only. Deployed to ~/.local/bin/verify via `make tools`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------------------
# Output grammar (ported from lib/helpers/common.sh:209-291 — no lib import)
# ---------------------------------------------------------------------------

OK = "OK"
WARN = "WARN"
FAIL = "FAIL"
SKIP = "SKIP"

RESET = "\033[0m"
COLORS = {OK: "\033[32m", WARN: "\033[33m", FAIL: "\033[31m", SKIP: "\033[36m"}

_COLOR = False


@dataclass
class Result:
    """One check outcome: status word + human sentence + optional detail."""

    status: str
    message: str
    detail: str = ""


def sanitize(text: str) -> str:
    """Strip control chars and collapse whitespace so detail stays on one line."""
    cleaned = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
    return re.sub(r"\s+", " ", cleaned).strip()


def format_line(res: Result) -> str:
    # Wrap plain text first, then paint the status token, so colour never
    # counts toward terminal width and colour-stripped output is identical.
    width = max(20, shutil.get_terminal_size(fallback=(80, 24)).columns)
    indent = " " * 7
    wrapped = textwrap.wrap(
        res.message,
        width=width,
        initial_indent=indent,
        subsequent_indent=indent,
        break_long_words=False,
    ) or [indent]
    if _COLOR:
        color = COLORS.get(res.status, "")
        head = f"  {color}{res.status:<5}{RESET}"
    else:
        head = f"  {res.status:<5}"
    lines = [head + wrapped[0][len(indent) :], *wrapped[1:]]
    if res.detail:
        lines.extend(
            textwrap.wrap(
                res.detail,
                width=width,
                initial_indent=indent,
                subsequent_indent=indent,
                break_long_words=False,
            )
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Probe plumbing
# ---------------------------------------------------------------------------


def run(cmd: list[str], timeout: int = 10) -> subprocess.CompletedProcess[str]:
    """Run a read-only command, capturing output. Never raises on rc != 0."""
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, check=False
    )


def is_vm() -> bool:
    """True inside a VM (systemd-detect-virt -q); False if unavailable."""
    if not shutil.which("systemd-detect-virt"):
        return False
    try:
        return run(["systemd-detect-virt", "-q"], timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

UDEV_UINPUT = Path("/etc/udev/rules.d/10-uinput.rules")
UDEV_NOCLAMP = Path("/etc/udev/rules.d/91-backlight-noclamp.rules")
MODPARAMS = (
    (Path("/sys/module/iwlwifi/parameters/power_save"), "N"),
    (Path("/sys/module/btusb/parameters/enable_autosuspend"), "N"),
)
IWL_PCI = Path("/sys/bus/pci/devices/0000:00:14.3")
IWL_GUARD_STATUS = Path("/run/iwlwifi-guard/status")
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
REBOOT_REQUIRED_PATH = Path("/run/reboot-required")
MDM_UNITS = ("tomcat10", "postgresql")
# Default scripts dir from lib/63's answer sheet; its presence means the
# manual Headwind installer has run at least once on this machine.
MDM_MANUAL_MARKER = Path("/opt/hmdm")
MDM_PANEL_URL = "http://127.0.0.1:8080/"
MDM_PANEL_MARKER = "MDM web panel"


def check_latch() -> Result:
    """No pending reboot — every other check is void until reboot clears it.

    The install marker carries the boot_id of the boot that wrote it
    (lib/helpers/common.sh needs_reboot); a marker from a previous boot
    means the reboot already happened and must not block forever.
    Unreadable/empty content fails closed: never guess "already rebooted".
    Stale markers are reported, never deleted (verify never converges).
    """
    marker = Path.home() / ".config" / "install" / ".install-need-reboot"
    if REBOOT_REQUIRED_PATH.is_file():
        return Result(FAIL, "Latch: reboot pending (reboot-required) — fix: reboot")
    if not marker.is_file():
        return Result(OK, "Latch: no reboot pending")
    try:
        saved = marker.read_text(errors="replace").strip()
        current = BOOT_ID_PATH.read_text(errors="replace").strip()
    except OSError:
        saved, current = "", ""
    if saved and current and saved != current:
        return Result(
            OK,
            "Latch: no reboot pending",
            f"stale marker from a previous boot ignored: {marker}",
        )
    if not saved or not current:
        return Result(
            FAIL,
            f"Latch: cannot read reboot marker — fix: check {marker}",
        )
    return Result(FAIL, "Latch: reboot pending (.install-need-reboot) — fix: reboot")


def check_net() -> Result:
    """DNS + TCP 443 reachability (post-reboot; ark DNS/nft can break it)."""
    # 20s subprocess budget: glibc's worst case is 2x5s per nameserver, so a
    # 10s budget guarantees a timeout FAIL on one dropped-packet retry (same
    # zero-slack class root-caused in ark guards). Name the DNS failure here
    # instead of letting main()'s generic probe-error sentence mask it.
    if shutil.which("getent"):
        try:
            dns_rc = run(["getent", "hosts", "deb.debian.org"], timeout=20).returncode
        except subprocess.TimeoutExpired:
            return Result(
                FAIL, "Net: DNS resolution failed — fix: check network / ark DNS"
            )
        if dns_rc != 0:
            return Result(
                FAIL, "Net: DNS resolution failed — fix: check network / ark DNS"
            )
    try:
        with socket.create_connection(("deb.debian.org", 443), timeout=5):
            pass
    except OSError:
        return Result(
            FAIL, "Net: TCP 443 to deb.debian.org failed — fix: check connectivity"
        )
    return Result(OK, "Net: DNS + TCP443 reachable")


def check_wifi() -> Result:
    """22 migration persisted: a wifi device is connected under NetworkManager."""
    nmcli = shutil.which("nmcli")
    if not nmcli:
        return Result(SKIP, "Wifi: nmcli absent — cannot probe")
    devices = run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device"], timeout=10)
    wifi = [
        ln.split(":")
        for ln in devices.stdout.splitlines()
        if ln.count(":") >= 2 and ln.split(":")[1] == "wifi"
    ]
    if not wifi:
        if IWL_PCI.exists():
            return Result(
                FAIL,
                "Wifi: CNVi present but no netdev — iwlwifi probe failed "
                "(see /run/iwlwifi-guard/status)",
            )
        return Result(SKIP, "Wifi: no wireless device present")
    if any(parts[2] == "connected" for parts in wifi):
        return Result(OK, "Wifi: connected under NetworkManager")
    states = ", ".join(sorted({parts[2] for parts in wifi}))
    return Result(
        FAIL,
        f"Wifi: not connected under NM (state: {states}) — fix: nmcli connection up",
    )


def check_nvidia() -> Result:
    """Driver bound at boot (the check no pre-reboot log can satisfy)."""
    if is_vm():
        return Result(SKIP, "Nvidia: in VM — not applicable")
    lspci = shutil.which("lspci")
    if lspci:
        try:
            out = run(["lspci", "-nn"], timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        if out and "10de" not in out:
            return Result(SKIP, "Nvidia: no NVIDIA GPU present")
    smi = shutil.which("nvidia-smi")
    if not smi:
        return Result(
            FAIL, "Nvidia: nvidia-smi missing — fix: reboot, then ./install.py"
        )
    if run(["nvidia-smi", "-q"], timeout=10).returncode != 0:
        return Result(
            FAIL, "Nvidia: nvidia-smi failed (driver not bound) — fix: reboot"
        )
    lsmod = shutil.which("lsmod")
    if lsmod and "nvidia" not in run(["lsmod"], timeout=10).stdout:
        return Result(FAIL, "Nvidia: nvidia module not loaded — fix: reboot")
    return Result(OK, "Nvidia: smi + module bound")


def check_ark() -> Result:
    """Ark runtime truth via its own CLI (files correct != runtime correct).

    `ark status` requires root. The NOPASSWD grant is command-scoped, so
    probe `ark status` itself via sudo -n, never `sudo -n true`. No
    passwordless sudo -> WARN (a strong check could not run), not SKIP.
    """
    ark = shutil.which("ark")
    if not ark:
        return Result(SKIP, "Ark: ark CLI absent")
    sudo = shutil.which("sudo")
    if not sudo:
        return Result(
            WARN, "Ark: cannot run strong check (no sudo) — run: sudo ark status"
        )
    try:
        probe = run([sudo, "-n", ark, "status", "--json"], timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return Result(
            FAIL, "Ark: status probe error — fix: sudo ark status", sanitize(str(exc))
        )
    if not probe.stdout.strip():
        return Result(
            WARN,
            "Ark: could not run strong check (passwordless sudo unavailable) — run: sudo ark status",
            sanitize(probe.stderr),
        )
    try:
        data = json.loads(probe.stdout)
    except json.JSONDecodeError:
        return Result(
            FAIL,
            "Ark: status --json unparseable — fix: sudo ark status",
            sanitize(probe.stdout[:200]),
        )
    if not isinstance(data, dict):
        return Result(
            FAIL,
            "Ark: status --json schema unexpected — fix: sudo ark status",
            sanitize(probe.stdout[:200]),
        )
    summary = data.get("summary")
    fail_count = summary.get("fail") if isinstance(summary, dict) else None
    if not isinstance(fail_count, int) or isinstance(fail_count, bool):
        return Result(
            FAIL,
            "Ark: status --json schema unexpected — fix: sudo ark status",
            sanitize(probe.stdout[:200]),
        )
    warn_raw = summary.get("warn", 0) if isinstance(summary, dict) else 0
    warns = (
        warn_raw if isinstance(warn_raw, int) and not isinstance(warn_raw, bool) else 0
    )
    if fail_count or data.get("ok") is False:
        return Result(
            FAIL, f"Ark: status reports {fail_count} fail — fix: sudo ark status"
        )
    if warns:
        return Result(
            WARN,
            f"Ark: status reports {warns} warn, {fail_count} fail — fix: sudo ark status",
        )
    return Result(OK, "Ark: status ok")


def check_mdm() -> Result:
    """MDM runtime vs manual-pending state, capped at WARN.

    lib/63 stages prerequisites automatically, but the Headwind panel
    install itself is a documented manual step (hmdm_install.sh per the
    answer sheet; 63 returns PARTIAL until the operator runs it and
    re-runs 63). A reboot can fall between those phases, so this check
    must never FAIL on "manual step not done yet" — crashed units
    already FAIL via check_units --failed. DB/admin state, HTTPS/cert
    state, and phone-channel state are deliberately not probed here
    (63/64/67 --verify territory; each is a false-FAIL source at this
    gate). Every ambiguity degrades to WARN/SKIP, never FAIL.
    """
    if is_vm():
        return Result(SKIP, "MDM: in VM — not applicable")
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return Result(SKIP, "MDM: systemctl absent — cannot probe")

    def probe(cmd: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return run(cmd, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None

    def unit_loaded(unit: str) -> bool:
        res = probe([systemctl, "show", "-p", "LoadState", "--value", unit])
        return res is not None and res.stdout.strip() == "loaded"

    absent_units = [u for u in MDM_UNITS if not unit_loaded(u)]
    if absent_units:
        return Result(
            SKIP,
            f"MDM: unit(s) absent ({', '.join(absent_units)}) — not attempted",
        )

    def unit_state(unit: str) -> str:
        res = probe([systemctl, "is-active", unit])
        return res.stdout.strip() if res is not None else ""

    def panel_serves() -> bool:
        try:
            with urllib.request.urlopen(MDM_PANEL_URL, timeout=5) as resp:
                if resp.getcode() not in (200, 302):
                    return False
                body = resp.read(65536).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 — any probe failure means "not serving"
            return False
        return MDM_PANEL_MARKER in body

    home = Path.home()
    attempted = (home / ".config" / "mdm" / "secrets.env").is_file() or (
        home / ".cache" / "mdm" / "hmdm-install" / "hmdm_install.sh"
    ).is_file()
    manual_done = MDM_MANUAL_MARKER.is_dir()
    if not attempted and not manual_done:
        return Result(SKIP, "MDM: not attempted (no lib/63 markers)")

    serves = panel_serves()
    states = [unit_state(u) for u in MDM_UNITS]
    if serves and all(s == "active" for s in states):
        return Result(OK, "MDM: panel serving, tomcat10 + postgresql active")
    if not manual_done:
        return Result(
            WARN,
            "MDM: manual install pending — fix: python3 lib/63-mdm-server.py "
            "--answers, then run hmdm_install.sh per the answer sheet",
        )
    # Manual installer ran at some point. Give a still-starting service a
    # bounded chance to come up (tomcat is slow to start at early boot)
    # before reporting the install incomplete/stopped.
    for _ in range(30):
        if not any(s in ("activating", "deactivating") for s in states):
            break
        time.sleep(1)
        states = [unit_state(u) for u in MDM_UNITS]
    serves = panel_serves()
    if serves and all(s == "active" for s in states):
        return Result(OK, "MDM: panel serving, tomcat10 + postgresql active")
    if serves:
        inactive = [u for u, s in zip(MDM_UNITS, states, strict=True) if s != "active"]
        return Result(
            WARN,
            "MDM: panel serving but unit(s) not active: " + ", ".join(inactive),
            "fix: check systemctl status tomcat10 postgresql",
        )
    return Result(
        WARN,
        "MDM: panel not serving — fix: check systemctl status tomcat10 "
        "postgresql; if the manual install is incomplete, re-run "
        "python3 lib/63-mdm-server.py --answers",
        "unit states: "
        + ", ".join(
            f"{u}={s or 'unknown'}" for u, s in zip(MDM_UNITS, states, strict=True)
        ),
    )


def check_deploys() -> Result:
    """make dotfiles/dev/tools outputs (the deploy loops skip silently)."""
    home = Path.home()
    config = home / ".config" / "linux_setup" / "config.txt"
    missing = []
    if not (home / ".config" / "sway" / "config").is_file():
        missing.append("~/.config/sway/config (make dotfiles)")
    if not (home / ".local" / "bin" / "init").is_file():
        missing.append("~/.local/bin/init (make tools)")
    if not config.is_file():
        missing.append("~/.config/linux_setup/config.txt (make dotfiles)")
    elif "REPO_ROOT=" not in config.read_text(errors="replace"):
        missing.append("config.txt REPO_ROOT= (make dotfiles)")
    if missing:
        return Result(FAIL, "Deploys: missing " + " ; ".join(missing))
    return Result(OK, "Deploys: sway/config, init, config.txt all present")


def check_units() -> Result:
    """Failed system/user units after boot (catches daemons that died at boot)."""
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return Result(SKIP, "Units: systemctl absent — cannot probe")
    failed: list[str] = []
    for scope, label in (([], ""), (["--user"], " (user)")):
        try:
            probe = run(
                [systemctl, *scope, "--failed", "--no-legend", "--plain"], timeout=10
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return Result(
                FAIL,
                f"Units: systemctl{label} probe failed — fix: systemctl status",
                sanitize(str(exc)),
            )
        if probe.returncode != 0 and not probe.stdout.strip():
            return Result(
                FAIL,
                f"Units: systemctl{label} probe failed — fix: systemctl status",
                sanitize(probe.stderr),
            )
        for line in probe.stdout.splitlines():
            parts = line.split()
            if parts:
                failed.append(f"{parts[0]}{label}")
    if failed:
        return Result(FAIL, f"Units: {len(failed)} failed — " + ", ".join(failed))
    return Result(OK, "Units: no failed systemd units")


def check_security() -> Result:
    """auditd + fail2ban active post-boot; audit rules loaded (post-boot only)."""
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return Result(SKIP, "Security: systemctl absent — cannot probe")
    inactive = [
        u
        for u in ("auditd", "fail2ban")
        if run([systemctl, "is-active", u], timeout=10).stdout.strip() != "active"
    ]
    if inactive:
        return Result(
            FAIL,
            "Security: inactive "
            + ", ".join(inactive)
            + " — fix: sudo systemctl start "
            + " ".join(inactive),
        )
    auditctl = shutil.which("auditctl")
    sudo = shutil.which("sudo")
    if auditctl and sudo:
        probe = run([sudo, "-n", auditctl, "-l"], timeout=10)
        if probe.returncode != 0:
            return Result(
                WARN,
                "Security: auditd+fail2ban active; audit rules unverified (need passwordless sudo)",
                "run: sudo auditctl -l",
            )
    return Result(OK, "Security: auditd + fail2ban active")


def check_hardware() -> Result:
    """30-hardware post-boot state: udev rules present, module params applied."""
    if is_vm():
        return Result(SKIP, "Hardware: in VM — not applicable")
    missing = [p.name for p in (UDEV_UINPUT, UDEV_NOCLAMP) if not p.is_file()]
    if missing:
        return Result(
            FAIL,
            "Hardware: udev rule(s) missing: "
            + ", ".join(missing)
            + " — fix: ./install.py (30-hardware)",
        )
    bad = []
    for path, want in MODPARAMS:
        # Absent/unreadable means the module did not load — never silently
        # pass a check whose whole point is post-boot module state.
        if not path.is_file():
            bad.append(f"{path.parent.parent.name}.{path.name}=absent")
            continue
        try:
            val = path.read_text(errors="replace").strip()
        except OSError:
            bad.append(f"{path.parent.parent.name}.{path.name}=unreadable")
            continue
        if val != want:
            bad.append(f"{path.parent.parent.name}.{path.name}={val}")
    if bad:
        return Result(
            FAIL,
            "Hardware: module param(s) not applied: "
            + ", ".join(bad)
            + " — fix: reboot",
        )
    # CNVi present means the guard unit should have written a verdict this
    # boot. No file = the unit was stopped or never ran; a stopped unit must
    # not report clean.
    if IWL_PCI.exists():
        text = ""
        if IWL_GUARD_STATUS.is_file():
            text = IWL_GUARD_STATUS.read_text(errors="replace").strip()
        if not text:
            return Result(
                WARN,
                "Hardware: iwlwifi guard wrote no verdict — "
                "fix: sudo systemctl start iwlwifi-probe-guard",
            )
        if not text.startswith("healthy"):
            return Result(WARN, f"Hardware: iwlwifi guard reported {text}")
    return Result(OK, "Hardware: udev rules + module params applied")


# Selection criterion (UCC): a check is warranted only if its failure
# state is NOT already caught by the chain (bootstrap.sh -> install.py ->
# reboot -> 40-restore.py) AND it observes post-reboot-only state (module
# bind, unit active, runtime != files, migration persistence). Even then,
# drop it if its cost exceeds its signal (interactivity, timeout,
# false-FAIL).
CHECKS = [
    ("latch", check_latch),
    ("net", check_net),
    ("wifi", check_wifi),
    ("nvidia", check_nvidia),
    ("ark", check_ark),
    ("mdm", check_mdm),
    ("deploys", check_deploys),
    ("units", check_units),
    ("security", check_security),
    ("hardware", check_hardware),
]
CHECK_KEYS = [name for name, _ in CHECKS]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="verify",
        description="Post-install health verifier (read-only).",
        epilog=(
            "examples:\n"
            "  verify --only latch,net,ark\n"
            "  verify --json\n"
            "Never run as root (ADR-011); ark and audit probes use sudo -n\n"
            "when available. --json takes precedence over --quiet/--verbose."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument(
        "--only",
        metavar="a,b",
        help="run only these checks (default: all checks)",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--quiet", action="store_true", help="no output; exit code only"
    )
    parser.add_argument(
        "--verbose", action="store_true", help="show probe detail and scope"
    )
    parser.add_argument("--plain", action="store_true", help="disable color")
    args = parser.parse_args(argv[1:])
    if args.only:
        wanted = [k.strip() for k in args.only.split(",") if k.strip()]
        unknown = [k for k in wanted if k not in CHECK_KEYS]
        if unknown:
            parser.error(
                f"unknown check(s): {', '.join(unknown)} "
                f"(valid: {', '.join(CHECK_KEYS)})"
            )
    return args


def main(argv: list[str]) -> int:
    global _COLOR
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    args = parse_args(argv)

    if os.geteuid() == 0:
        print(
            "  error: do not run verify as root (ADR-011) — it inspects the "
            "user environment. Run as your normal user.",
            file=sys.stderr,
        )
        return 2

    selected = CHECK_KEYS
    if args.only:
        selected = [k.strip() for k in args.only.split(",") if k.strip()]

    _COLOR = (
        sys.stdout.isatty()
        and not args.plain
        and not os.environ.get("NO_COLOR")
        and os.environ.get("TERM") != "dumb"
    )

    results: list[tuple[str, Result]] = []
    try:
        for name, fn in CHECKS:
            if name not in selected:
                continue
            try:
                res = fn()
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                res = Result(
                    FAIL, f"{name.capitalize()}: probe error — {sanitize(str(exc))}"
                )
            results.append((name, res))
    except KeyboardInterrupt:
        return 130

    passed = sum(1 for _, r in results if r.status == OK)
    warned = sum(1 for _, r in results if r.status == WARN)
    failed = sum(1 for _, r in results if r.status == FAIL)
    skipped = sum(1 for _, r in results if r.status == SKIP)

    if args.json:
        payload = {
            "checks": [
                {
                    "name": name,
                    "status": r.status,
                    "message": r.message,
                    **({"detail": r.detail} if r.detail else {}),
                }
                for name, r in results
            ],
            "summary": {
                "pass": passed,
                "fail": failed,
                "skip": skipped,
                "warn": warned,
            },
            "ok": failed == 0,
        }
        print(json.dumps(payload, indent=2))
    elif not args.quiet:
        if args.verbose:
            print(f"verify: {len(selected)} check(s): {', '.join(selected)}")
        for _, res in results:
            print(format_line(res))
        summary_text = (
            f"Summary: {passed} passed, {failed} failed, "
            f"{skipped} skipped, {warned} warned"
        )
        print(f"\033[1m{summary_text}{RESET}" if _COLOR else summary_text)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
