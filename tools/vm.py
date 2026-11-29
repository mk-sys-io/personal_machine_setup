#!/usr/bin/env python3
"""vm — staging VM harness for the linux_setup repo.

Drives a disposable QEMU/KVM replica via virsh: build the golden base image,
boot overlays, tear down, check status, and manage snapshots. The golden image
is a trixie netinstall-equivalent built by lib/65-vm.py (sudo required for that
step). Run `vm --help` for commands and flags.

Provisioning is manual: `vm boot` then `ssh vm` and run `./install.py` inside
the VM (install.py is interactive — sudo and reboot prompts). The harness
never invokes the orchestrator.

Deployed to ~/.local/bin/vm via the make dev tools loop. REPO_ROOT is derived
at deploy time (appended to the deployed config.txt copy by make dotfiles,
never stored in the committed config.txt), so the script needs no
deploy-time templating.
"""

from __future__ import annotations

import argparse
import functools
import getpass
import grp
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_SIGINT = 130


class PrivilegeError(Exception):
    """Raised when sudo cannot escalate non-interactively."""


CONFIG_ENV = Path.home() / ".config" / "linux_setup" / "config.txt"


def load_config_env(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE config file (comments and blank lines ignored)."""
    cfg: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        cfg[key.strip()] = value.strip().strip('"').strip("'")
    return cfg


def _require_config_value(key: str) -> str:
    """Read a required key from the deployed config copy; exit 1 if missing/empty."""
    if not CONFIG_ENV.exists():
        print(
            "error: ~/.config/linux_setup/config.txt not found.\n"
            "  Run 'make dotfiles' (or 'make all') to deploy it.",
            file=sys.stderr,
        )
        sys.exit(EXIT_FAIL)
    value = load_config_env(CONFIG_ENV).get(key, "")
    if not value:
        print(
            f"error: {key} missing or empty in the deployed config copy.\n"
            f"  Set {key} in config.txt, then re-run 'make dotfiles'.",
            file=sys.stderr,
        )
        sys.exit(EXIT_FAIL)
    return value


def get_repo_root() -> Path:
    """Resolve the repo root from the deployed config.txt copy."""
    return Path(_require_config_value("REPO_ROOT"))


@dataclass(frozen=True)
class Paths:
    """Config-derived paths, resolved once on first need."""

    repo_root: Path
    template: Path
    vm_user: str
    vm_repo_path: str
    vm_clone_path: str


@functools.lru_cache(maxsize=1)
def _paths() -> Paths:
    """Resolve config-derived paths lazily, so `vm --help` needs no config."""
    root = get_repo_root()
    user = _require_config_value("USERNAME")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", user):
        print(f"error: USERNAME={user!r} is not a valid login name", file=sys.stderr)
        sys.exit(EXIT_FAIL)
    return Paths(
        repo_root=root,
        template=root / "vm" / "domain.xml.template",
        vm_user=user,
        vm_repo_path=f"/home/{user}/{root.name}",
        vm_clone_path=f"/home/{user}/{root.name}-git",
    )


VM_BASE = Path("/var/lib/libvirt/vm")
GOLDEN_DIR = VM_BASE / "golden"
OVERLAY_DIR = VM_BASE / "overlays"
SSH_CONFIG = Path.home() / ".ssh" / "config"

VM_NAME = "staging-vm"
VM_MEMORY = "5"
VM_VCPU = "5"
MOUNT_TAG = "hostrepo"

# Overlay chain model (single overlay at a time):
#   golden.qcow2 -> <base overlay> -> <snapshot>.qcow2 -> ... (active = top)
# `vm boot [NAME]` creates the base overlay (default staging-vm.qcow2).
# `vm snapshot NAME` makes <name>.qcow2 the new active disk. `vm rollback NAME`
# uses libvirt's native external-snapshot revert (>= 9.9.0): a fresh overlay is
# created on the snapshot's point-in-time backing file, the old delta is
# deleted, and the snapshot metadata survives — so snapshots are reusable
# restore points. `vm destroy` deletes the whole chain (all *.qcow2 in
# OVERLAY_DIR); `vm snapshot delete NAME` removes a leaf snapshot (VM must be
# shut off).
BOOT_TIMEOUT = 120
SHUTDOWN_TIMEOUT = 60


def run(
    cmd: list[str],
    *,
    check: bool = True,
    capture: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command, returning the CompletedProcess."""
    return subprocess.run(
        cmd,
        text=True,
        check=check,
        capture_output=capture,
        env=env,
    )


def sudo_run(
    cmd: list[str], *, check: bool = True, capture: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run a command via sudo (VM storage and libvirt are root-owned)."""
    argv = ["sudo", "-n", *cmd] if not sys.stdin.isatty() else ["sudo", *cmd]
    try:
        return run(argv, check=check, capture=capture)
    except subprocess.CalledProcessError as exc:
        if not sys.stdin.isatty():
            raise PrivilegeError from exc
        raise


def _exists(path: Path | str, *, directory: bool = False) -> bool | None:
    """True/False for exists/absent; None if the sudo check itself failed."""
    flag = "-d" if directory else "-f"
    result = sudo_run(["test", flag, str(path)], check=False, capture=True)
    if result.returncode == 0:
        return True
    if result.returncode == 1 and not result.stderr.strip():
        return False
    print(
        f"error: cannot check {path} (sudo exit {result.returncode}); "
        "run 'sudo -v' in a terminal, then re-run.",
        file=sys.stderr,
    )
    return None


def _stat_size(path: Path | str, divisor: int, unit: str) -> str | None:
    """Return a formatted file size, or None after printing an error."""
    stat = sudo_run(["stat", "-c", "%s", str(path)], check=False, capture=True)
    if stat.returncode != 0:
        print(f"error: cannot stat {path}", file=sys.stderr)
        return None
    try:
        size = int(stat.stdout.strip())
    except ValueError:
        print(
            f"error: invalid size from stat for {path}: {stat.stdout.strip()!r}",
            file=sys.stderr,
        )
        return None
    return f"{size / divisor:.1f} {unit}"


def virsh(*args: str, check: bool = True) -> subprocess.CompletedProcess[str] | None:
    """Run virsh against the system connection via sudo.

    Returns None if the virsh binary is not installed (so callers can degrade
    gracefully before libvirt packages are installed). Never raises on a
    non-zero exit — the CompletedProcess is returned with its returncode so
    callers can inspect the failure.
    """
    if not shutil.which("virsh"):
        return None
    try:
        return sudo_run(
            ["virsh", "-c", "qemu:///system", *args], check=check, capture=True
        )
    except subprocess.CalledProcessError as exc:
        return subprocess.CompletedProcess(
            exc.cmd, exc.returncode, exc.stdout, exc.stderr
        )


def virsh_fail(
    result: subprocess.CompletedProcess[str] | None,
    action: str,
    *,
    hint: str = "",
) -> bool:
    """Report a failed virsh call cleanly. Returns True if the call failed (caller returns 1)."""
    if result is None:
        print("error: virsh not installed (run 'make all')", file=sys.stderr)
        return True
    if result.returncode != 0:
        print(f"error: {action}", file=sys.stderr)
        if result.stderr:
            print(result.stderr.strip(), file=sys.stderr)
        if hint:
            print(f"  {hint}", file=sys.stderr)
        return True
    return False


def ssh_vm(cmd: str) -> subprocess.CompletedProcess[str]:
    """Run a command inside the VM via the ssh config entry."""
    return run(["ssh", "vm", cmd], check=False, capture=True)


def get_vm_ip() -> str:
    """Resolve the VM's IP address via virsh domifaddr."""
    result = virsh("domifaddr", VM_NAME, check=False)
    if result is None or result.returncode != 0:
        return ""
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[2].startswith("ipv4"):
            ip = parts[3].split("/")[0]
            if ip != "127.0.0.1":
                return ip
    return ""


def write_ssh_config(ip: str) -> None:
    """Write/update the Host vm entry in ~/.ssh/config."""
    SSH_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    marker_start = "# vm-managed-start"
    marker_end = "# vm-managed-end"
    entry = textwrap.dedent(f"""\
        {marker_start}
        Host vm
            HostName {ip}
            User {_paths().vm_user}
            StrictHostKeyChecking no
            UserKnownHostsFile /dev/null
        {marker_end}
    """)

    lines: list[str] = []
    if SSH_CONFIG.exists():
        in_block = False
        for line in SSH_CONFIG.read_text().splitlines(keepends=True):
            if marker_start in line:
                in_block = True
                continue
            if marker_end in line:
                in_block = False
                continue
            if not in_block:
                lines.append(line)

    lines.append(entry)
    try:
        SSH_CONFIG.write_text("".join(lines))
    except OSError as exc:
        print(f"warning: cannot write {SSH_CONFIG}: {exc}", file=sys.stderr)
        return
    print(f"ssh config updated: Host vm -> {ip}", file=sys.stderr)


def _get_active_disk() -> str:
    """Resolve the active disk path from the domain XML (or the canonical name)."""
    result = virsh("dumpxml", VM_NAME, check=False)
    if result is not None and result.returncode == 0:
        for line in result.stdout.splitlines():
            if "<source file=" in line:
                start = line.find("'")
                end = line.find("'", start + 1)
                if start != -1 and end != -1:
                    return line[start + 1 : end]
    return str(OVERLAY_DIR / f"{VM_NAME}.qcow2")


def _validate_name_arg(
    name_args: list[str],
    *,
    default: str | None = None,
    reserved: frozenset[str] = frozenset(),
    noun: str = "name",
) -> str | None:
    """Validate a single positional name argument; return it, or None on error (caller exits 2)."""
    if len(name_args) > 1:
        print(
            "error: multiple names are not supported (space-separated names are not allowed)",
            file=sys.stderr,
        )
        return None
    name = name_args[0] if name_args else default
    if name is None:
        return None
    if (
        not name
        or name in reserved
        or "/" in name
        or ".." in name
        or name.startswith("-")
    ):
        print(f"error: invalid {noun} '{name}'", file=sys.stderr)
        return None
    return name


def confirm(question: str) -> bool:
    """Prompt only at a TTY. Enter aborts. Accepts y and yes."""
    if not sys.stdin.isatty():
        return False
    print(f"{question} [y/N] ", end="", file=sys.stderr, flush=True)
    try:
        return input().strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _rerun_hint(args: argparse.Namespace, flag: str) -> str:
    """Build the exact re-run command for the current subcommand."""
    parts = ["vm", args.cmd]
    if getattr(args, "snapshot_cmd", None):
        parts.append(args.snapshot_cmd)
    if getattr(args, "name", None):
        parts.append(str(args.name))
    parts.append(flag)
    return " ".join(parts)


def require_consent(args: argparse.Namespace, question: str) -> int | None:
    """None means proceed; an int is the exit code to stop with."""
    if getattr(args, "yes", False):
        return None
    if not sys.stdin.isatty():
        print(
            f"error: no TTY; re-run: {_rerun_hint(args, '--yes')}",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if confirm(question):
        return None
    print("aborted", file=sys.stderr)
    return EXIT_FAIL


def _normalize_rc(rc: int) -> int:
    """Map child/process rc to 0 ok / 130 signal-SIGINT / 1 failure."""
    if rc == 0:
        return EXIT_OK
    if rc == -signal.SIGINT:
        return EXIT_SIGINT
    return EXIT_FAIL


def _namespace(**overrides: object) -> argparse.Namespace:
    """Build a Namespace for internal cmd_* calls."""
    base: dict[str, object] = {"cmd": "", "yes": False, "force": False, "name": None}
    base.update(overrides)
    return argparse.Namespace(**base)


def cmd_build(args: argparse.Namespace) -> int:
    """Build the golden base image via lib/65-vm.py (sudo required)."""
    build_script = _paths().repo_root / "lib" / "65-vm.py"
    if not build_script.exists():
        print(f"error: {build_script} not found", file=sys.stderr)
        return EXIT_FAIL

    force = args.force

    golden = GOLDEN_DIR / "golden.qcow2"
    exists = _exists(golden)
    if exists is None:
        return EXIT_FAIL
    if exists:
        print(f"Golden base already exists: {golden}", file=sys.stderr)
        stop = require_consent(
            args,
            "Rebuild the golden base image and drop all overlays/snapshots?",
        )
        if stop is not None:
            return stop
        force = True

    # The old golden stays in place (and overlays stay valid against it) until
    # the atomic swap in freeze_golden. Record its mtime so the swap can be
    # detected afterwards; only then are the now-invalid overlays dropped.
    before_mtime = ""
    if force:
        before = sudo_run(["stat", "-c", "%Y", str(golden)], check=False, capture=True)
        if before.returncode == 0:
            before_mtime = before.stdout.strip()

    sudo_run(["mkdir", "-p", str(GOLDEN_DIR)])
    build_cmd = ["python3", str(build_script)]
    if force:
        build_cmd.append("--force")
    result = sudo_run(build_cmd, check=False, capture=True)
    if result.stdout:
        print(result.stdout, end="", file=sys.stderr)
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)

    if force:
        after = sudo_run(["stat", "-c", "%Y", str(golden)], check=False, capture=True)
        after_mtime = after.stdout.strip() if after.returncode == 0 else ""
        if before_mtime and after_mtime and before_mtime != after_mtime:
            # Golden swapped: every old overlay/snapshot references it by path
            # and is now invalid. Tear the VM down and drop the overlay chain.
            print(
                "Golden replaced — removing overlays/snapshots that referenced the old golden.",
                file=sys.stderr,
            )
            rc = cmd_destroy(_namespace(cmd="destroy", yes=True))
            if rc != 0:
                return rc

    return _normalize_rc(result.returncode)


def _wait_and_configure_ssh() -> None:
    """Wait for the VM to boot and write ssh config."""
    ip = ""
    for _ in range(0, BOOT_TIMEOUT, 5):
        ip = get_vm_ip()
        if ip:
            break
        subprocess.run(["sleep", "5"], check=False)

    if ip:
        write_ssh_config(ip)
    else:
        print("warning: could not resolve VM IP (ssh may not work)", file=sys.stderr)

    print("Use 'ssh vm' or 'vm view' to see the desktop", file=sys.stderr)


def _define_and_start(disk_path: Path) -> int:
    """Render the domain XML for disk_path, define, start, and configure ssh."""
    template = _paths().template
    if not template.exists():
        print(f"error: domain template not found: {template}", file=sys.stderr)
        return EXIT_FAIL

    template_text = template.read_text()
    domain_xml = template_text.format(
        vm_name=VM_NAME,
        memory=VM_MEMORY,
        vcpu=VM_VCPU,
        disk_path=str(disk_path),
        virtiofs_dir=str(_paths().repo_root),
        mount_tag=MOUNT_TAG,
    )

    xml_path = OVERLAY_DIR / "domain.xml"
    with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False) as f:
        f.write(domain_xml)
        tmp_xml = f.name
    try:
        sudo_run(["cp", tmp_xml, str(xml_path)])
    finally:
        Path(tmp_xml).unlink(missing_ok=True)

    result = virsh("define", str(xml_path), check=False)
    if virsh_fail(result, "failed to define VM"):
        return EXIT_FAIL

    result = virsh("start", VM_NAME, check=False)
    if virsh_fail(result, f"failed to start VM '{VM_NAME}'"):
        return EXIT_FAIL
    print(f"VM '{VM_NAME}' started (overlay: {disk_path.stem})", file=sys.stderr)

    _wait_and_configure_ssh()
    return EXIT_OK


def _create_fresh_overlay(name: str) -> int:
    """Create overlay from golden, define, and start."""
    golden = GOLDEN_DIR / "golden.qcow2"
    golden_exists = _exists(golden)
    if golden_exists is None:
        return EXIT_FAIL
    if not golden_exists:
        print("error: golden base not found. Run 'vm build' first.", file=sys.stderr)
        return EXIT_FAIL

    sudo_run(["mkdir", "-p", str(OVERLAY_DIR)])
    overlay = OVERLAY_DIR / f"{name}.qcow2"

    sudo_run(
        [
            "qemu-img",
            "create",
            "-f",
            "qcow2",
            "-b",
            str(golden),
            "-F",
            "qcow2",
            str(overlay),
        ]
    )
    sudo_run(["chown", "libvirt-qemu:libvirt-qemu", str(overlay)])

    return _define_and_start(overlay)


def cmd_boot(args: argparse.Namespace) -> int:
    """Boot the single overlay — resume if defined, create fresh from golden if not."""
    requested = args.name is not None
    name = _validate_name_arg(
        [args.name] if requested else [],
        default=VM_NAME,
        reserved=frozenset({"golden"}),
        noun="overlay name",
    )
    if name is None:
        return EXIT_USAGE

    result = virsh("domstate", VM_NAME, check=False)
    if result is not None and result.returncode == 0:
        state = result.stdout.strip()
        if state == "running":
            active_name = Path(_get_active_disk()).stem
            if requested and name != active_name:
                print(
                    f"error: VM '{VM_NAME}' is running overlay '{active_name}', "
                    f"not '{name}'. Run 'vm shutdown' first.",
                    file=sys.stderr,
                )
                return EXIT_FAIL
            print(f"VM '{VM_NAME}' is already running", file=sys.stderr)
            return EXIT_OK
        active = _get_active_disk()
        active_exists = _exists(active)
        if active_exists is None:
            return EXIT_FAIL
        if active_exists:
            active_name = Path(active).stem
            if requested and name != active_name:
                print(
                    f"error: VM '{VM_NAME}' is defined with overlay "
                    f"'{active_name}', not '{name}'. Run 'vm shutdown' and "
                    "'vm destroy' first, or omit the name.",
                    file=sys.stderr,
                )
                return EXIT_FAIL
            result = virsh("start", VM_NAME, check=False)
            if virsh_fail(
                result,
                f"failed to start VM '{VM_NAME}'",
                hint="Try 'vm destroy' then 'vm boot' for a fresh overlay.",
            ):
                return EXIT_FAIL
            print(f"VM '{VM_NAME}' resumed", file=sys.stderr)
            _wait_and_configure_ssh()
            return EXIT_OK
        print(
            f"Stale domain: disk {active} is missing. Recreating from golden...",
            file=sys.stderr,
        )
        result = virsh(
            "undefine", VM_NAME, "--snapshots-metadata", "--nvram", check=False
        )
        if virsh_fail(
            result,
            f"failed to undefine stale VM '{VM_NAME}'",
            hint="Run 'vm destroy' to clean up.",
        ):
            return EXIT_FAIL

    overlay = OVERLAY_DIR / f"{name}.qcow2"
    overlay_exists = _exists(overlay)
    if overlay_exists is None:
        return EXIT_FAIL
    if overlay_exists:
        print(
            f"error: overlay '{name}.qcow2' already exists at {overlay}.\n"
            "  Refusing to delete it. Run 'vm destroy' to remove the whole chain,\n"
            "  or boot with a different name: vm boot OTHER_NAME.",
            file=sys.stderr,
        )
        return EXIT_FAIL

    return _normalize_rc(_create_fresh_overlay(name))


def cmd_shutdown(args: argparse.Namespace) -> int:
    """Gracefully power off the VM (ACPI), preserving the overlay chain."""
    force = args.force

    result = virsh("domstate", VM_NAME, check=False)
    if virsh_fail(result, "VM is not defined. Run 'vm boot' first."):
        return EXIT_FAIL
    assert result is not None
    state = result.stdout.strip()
    if state == "shut off":
        print(f"VM '{VM_NAME}' is already shut off", file=sys.stderr)
        return EXIT_OK

    result = virsh("shutdown", VM_NAME, check=False)
    if virsh_fail(result, f"failed to send ACPI shutdown to VM '{VM_NAME}'"):
        return EXIT_FAIL
    print(f"VM '{VM_NAME}' shutting down (ACPI)...", file=sys.stderr)

    for _ in range(0, SHUTDOWN_TIMEOUT, 5):
        state_result = virsh("domstate", VM_NAME, check=False)
        if state_result is not None and state_result.returncode == 0:
            if state_result.stdout.strip() == "shut off":
                print(
                    f"VM '{VM_NAME}' shut off (overlay preserved — 'vm boot' resumes it)",
                    file=sys.stderr,
                )
                return EXIT_OK
        subprocess.run(["sleep", "5"], check=False)

    if force:
        result = virsh("destroy", VM_NAME, check=False)
        if virsh_fail(result, f"failed to force power-off VM '{VM_NAME}'"):
            return EXIT_FAIL
        print(
            f"VM '{VM_NAME}' force-powered off (overlay preserved — 'vm boot' resumes it)",
            file=sys.stderr,
        )
        return EXIT_OK

    print(
        f"error: VM '{VM_NAME}' did not shut down within {SHUTDOWN_TIMEOUT}s",
        file=sys.stderr,
    )
    print("  Use 'vm shutdown --force' to force power-off.", file=sys.stderr)
    return EXIT_FAIL


def libvirt_access_hint() -> str:
    """State-aware hint for a failed qemu:///system connection."""
    try:
        entry = grp.getgrnam("libvirt")
    except KeyError:
        return "  Hint: the 'libvirt' group does not exist — install libvirt (run 'make all')."
    user = getpass.getuser()
    in_group = user in entry.gr_mem or os.getgid() == entry.gr_gid
    in_session = os.getgid() == entry.gr_gid or entry.gr_gid in os.getgroups()
    if not in_group:
        return (
            "  Hint: add yourself to the libvirt group for unprivileged access:\n"
            "    sudo usermod -aG libvirt $USER\n"
            "    Then log out and back in."
        )
    if not in_session:
        return (
            "  Hint: you're in the libvirt group, but this session predates the change.\n"
            "    Log out and back in (or run: newgrp libvirt) for it to take effect."
        )
    return "  Hint: the libvirt connection failed for another reason — see the error above."


def cmd_view(args: argparse.Namespace) -> int:
    """Open a virt-viewer window showing the VM's display (SPICE)."""
    if not shutil.which("virt-viewer"):
        print("error: virt-viewer not installed (run 'make all')", file=sys.stderr)
        return EXIT_FAIL

    # Guard: a second virt-viewer on the same SPICE port cannot stay open
    # (the SPICE server is single-client). Inform and exit — never kill the
    # existing window. --force forces the launch attempt anyway.
    existing = run(
        ["pgrep", "-f", f"virt-viewer.*{VM_NAME}"], check=False, capture=True
    )
    if existing.returncode == 0:
        pids = existing.stdout.strip().split()
        print(
            f"virt-viewer is already connected to '{VM_NAME}' (PID {', '.join(pids)})",
            file=sys.stderr,
        )
        print(
            "Only one SPICE window is supported per VM — the existing window is showing the display.",
            file=sys.stderr,
        )
        if not args.force:
            return EXIT_OK

    rc = cmd_boot(_namespace(cmd="boot"))
    if rc != 0:
        return _normalize_rc(rc)

    # Force the dark GTK theme: virt-viewer otherwise renders its window
    # chrome light (white text on white) despite the host's dark theme.
    # Launch detached (setsid) so the terminal that ran `vm view` can be
    # closed without killing the SPICE window; virt-viewer is single-client
    # and the pgrep guard above prevents a second instance.
    state_home = os.environ.get("XDG_STATE_HOME") or str(
        Path.home() / ".local" / "state"
    )
    log_path = Path(state_home).expanduser() / "linux_setup" / "vm-view.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GTK_THEME": "Adwaita:dark"}
    with open(log_path, "w") as log_file:
        proc = subprocess.Popen(
            ["virt-viewer", "--attach", "--connect", "qemu:///system", VM_NAME],
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    try:
        rc = proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        rc = None
    if rc is not None:
        print("error: virt-viewer failed to connect", file=sys.stderr)
        try:
            tail = log_path.read_text().strip().splitlines()[-20:]
            for line in tail:
                print(line, file=sys.stderr)
        except OSError:
            pass
        print(libvirt_access_hint(), file=sys.stderr)
        return _normalize_rc(rc) if rc else EXIT_FAIL
    print(
        f"virt-viewer opened (PID {proc.pid}) — close the window to disconnect; this terminal is free",
        file=sys.stderr,
    )
    return EXIT_OK


def cmd_destroy(args: argparse.Namespace) -> int:
    """Tear down the VM and delete all overlays (requires --yes to skip confirmation)."""
    print("This will destroy the VM and ALL overlays:", file=sys.stderr)
    result = virsh("snapshot-list", VM_NAME, "--name", check=False)
    if result is not None and result.returncode == 0 and result.stdout.split():
        print("  Snapshots:", file=sys.stderr)
        for snap in result.stdout.split():
            print(f"    - {snap}", file=sys.stderr)

    overlay_dir_exists = _exists(OVERLAY_DIR, directory=True)
    if overlay_dir_exists is None:
        return EXIT_FAIL
    if overlay_dir_exists:
        listing = sudo_run(
            [
                "find",
                str(OVERLAY_DIR),
                "-maxdepth",
                "1",
                "-name",
                "*.qcow2",
                "-printf",
                "%f\n",
            ],
            check=False,
            capture=True,
        )
        if listing.returncode != 0:
            print(f"error: cannot list {OVERLAY_DIR}", file=sys.stderr)
            return EXIT_FAIL
        if listing.stdout.strip():
            print("  Overlays:", file=sys.stderr)
            for line in listing.stdout.splitlines():
                print(f"    - {line}", file=sys.stderr)
        else:
            print("  Overlays: none", file=sys.stderr)
    else:
        print("  Overlays: none", file=sys.stderr)
    print("  Domain definition + NVRAM", file=sys.stderr)

    stop = require_consent(args, "Destroy the VM and all overlays?")
    if stop is not None:
        return stop

    result = virsh("domstate", VM_NAME, check=False)
    if result is None:
        print(
            "warning: virsh not installed — run 'make all' to install libvirt",
            file=sys.stderr,
        )
    elif result.returncode == 0:
        state = result.stdout.strip()
        if state != "shut off":
            result = virsh("destroy", VM_NAME, check=False)
            if virsh_fail(result, f"failed to force power-off VM '{VM_NAME}'"):
                return EXIT_FAIL
        result = virsh(
            "undefine", VM_NAME, "--snapshots-metadata", "--nvram", check=False
        )
        if virsh_fail(result, f"failed to undefine VM '{VM_NAME}'"):
            return EXIT_FAIL
        print(f"VM '{VM_NAME}' destroyed", file=sys.stderr)
    else:
        print(f"VM '{VM_NAME}' is not defined", file=sys.stderr)

    # Delete the whole chain (base overlay + all snapshot overlays). Custom
    # overlay names are covered by the *.qcow2 glob.
    if overlay_dir_exists:
        result = sudo_run(
            [
                "find",
                str(OVERLAY_DIR),
                "-maxdepth",
                "1",
                "-name",
                "*.qcow2",
                "-delete",
            ],
            check=False,
        )
        if result.returncode != 0:
            print(f"error: failed to remove overlays in {OVERLAY_DIR}", file=sys.stderr)
            return EXIT_FAIL
    print(f"Overlays removed: {OVERLAY_DIR}", file=sys.stderr)

    xml_path = OVERLAY_DIR / "domain.xml"
    xml_exists = _exists(xml_path)
    if xml_exists is None:
        return EXIT_FAIL
    if xml_exists:
        result = sudo_run(["rm", "-f", str(xml_path)], check=False)
        if result.returncode != 0:
            print(f"error: failed to remove {xml_path}", file=sys.stderr)
            return EXIT_FAIL

    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    """Show VM state, overlay, and snapshot info."""
    failed = False

    print("=== Golden Base ===")
    golden = GOLDEN_DIR / "golden.qcow2"
    golden_exists = _exists(golden)
    if golden_exists is None:
        failed = True
    elif golden_exists:
        size = _stat_size(golden, 1024**3, "GiB")
        if size is None:
            failed = True
        else:
            print(f"  {golden} ({size})")
    else:
        print("  (not built)")

    print("\n=== Overlay ===")
    active = _get_active_disk()
    active_exists = _exists(active)
    if active_exists is None:
        failed = True
    elif active_exists:
        size = _stat_size(active, 1024**2, "MiB")
        if size is None:
            failed = True
        else:
            print(f"  {active} ({size})")
    else:
        print("  (none)")

    print("\n=== Snapshots ===")
    result = virsh("snapshot-list", VM_NAME, check=False)
    if result is None:
        print("  error: virsh not installed (run 'make all')", file=sys.stderr)
        failed = True
    elif result.returncode == 0:
        print(result.stdout)
        current = virsh("snapshot-current", VM_NAME, "--name", check=False)
        if current is not None and current.returncode == 0 and current.stdout.strip():
            print(f"  current: {current.stdout.strip()}")
    else:
        print("  error: cannot list snapshots (libvirt unavailable)", file=sys.stderr)
        failed = True

    print("\n=== Libvirt ===")
    result = virsh("list", "--all", check=False)
    if result is None:
        print("  error: virsh not installed (run 'make all')", file=sys.stderr)
        failed = True
    elif result.returncode == 0:
        print(result.stdout)
    else:
        print(
            "  error: libvirt is not available (start libvirtd or run 'make all')",
            file=sys.stderr,
        )
        failed = True

    print("=== SSH Config ===")
    if SSH_CONFIG.exists():
        try:
            content = SSH_CONFIG.read_text()
        except OSError as exc:
            print(f"error: cannot read {SSH_CONFIG}: {exc}", file=sys.stderr)
            failed = True
        else:
            if "vm-managed-start" in content:
                print("  Host vm entry: present")
            else:
                print("  Host vm entry: not found (run 'vm boot')")
    else:
        print("  ~/.ssh/config: not found")

    return EXIT_FAIL if failed else EXIT_OK


def cmd_sync(args: argparse.Namespace) -> int:
    """Sync the Path B clone to a branch tip."""
    branch = args.branch
    clone = _paths().vm_clone_path
    repo = _paths().vm_repo_path

    stop = require_consent(
        args, f"Discard local changes in {clone} and reset to origin/{branch}?"
    )
    if stop is not None:
        return stop

    rc = cmd_boot(_namespace(cmd="boot"))
    if rc != 0:
        return _normalize_rc(rc)

    result = ssh_vm(f"test -d {clone}/.git || git clone {repo} {clone}")
    if result.returncode != 0:
        print(f"error: could not ensure clone at {clone}", file=sys.stderr)
        print(result.stdout, file=sys.stderr)
        print(result.stderr, file=sys.stderr)
        return EXIT_FAIL

    result = ssh_vm(
        f"cd {clone} && git fetch origin && git reset --hard origin/{branch}"
    )
    if result.returncode != 0:
        print(f"error: sync to origin/{branch} failed", file=sys.stderr)
        print(result.stdout, file=sys.stderr)
        print(result.stderr, file=sys.stderr)
        return EXIT_FAIL
    print(f"synced {clone} to origin/{branch}", file=sys.stderr)
    return EXIT_OK


def cmd_snapshot_create(args: argparse.Namespace) -> int:
    """Create an external disk snapshot."""
    name = _validate_name_arg(
        [args.name], reserved=frozenset({"staging-vm", "golden"}), noun="snapshot name"
    )
    if name is None:
        return EXIT_USAGE
    quiesce = not args.no_quiesce

    # A snapshot name must not collide with an existing overlay/snapshot disk
    # file (the base overlay can be custom-named via 'vm boot NAME').
    snapshot_path = OVERLAY_DIR / f"{name}.qcow2"
    snapshot_exists = _exists(snapshot_path)
    if snapshot_exists is None:
        return EXIT_FAIL
    if snapshot_exists:
        print(
            f"error: a disk file '{name}.qcow2' already exists (overlay or snapshot)",
            file=sys.stderr,
        )
        return EXIT_FAIL

    result = virsh("domstate", VM_NAME, check=False)
    if virsh_fail(result, "VM is not defined. Run 'vm boot' first."):
        return EXIT_FAIL

    # The snapshot overlay becomes the new active disk (top of the chain).
    # --quiesce freezes guest filesystems via qemu-guest-agent for a
    # filesystem-consistent checkpoint (requires the agent in the golden).
    cmd = [
        "snapshot-create-as",
        VM_NAME,
        name,
        "--disk-only",
        "--diskspec",
        f"vda,snapshot=external,file={OVERLAY_DIR}/{name}.qcow2",
        "--atomic",
    ]
    if quiesce:
        cmd.append("--quiesce")
    result = virsh(*cmd, check=False)
    if virsh_fail(result, f"snapshot '{name}' failed"):
        return EXIT_FAIL
    print(f"snapshot '{name}' created", file=sys.stderr)
    return EXIT_OK


def cmd_snapshot_list(args: argparse.Namespace) -> int:
    """List available snapshots (restore points)."""
    result = virsh("snapshot-list", VM_NAME, check=False)
    if virsh_fail(result, "VM is not defined. Run 'vm boot' first."):
        return EXIT_FAIL
    assert result is not None
    print(result.stdout, end="")
    current = virsh("snapshot-current", VM_NAME, "--name", check=False)
    if current is not None and current.returncode == 0 and current.stdout.strip():
        print(f"current: {current.stdout.strip()}")
    return EXIT_OK


def cmd_snapshot_delete(args: argparse.Namespace) -> int:
    """Delete a snapshot (leaf only; merges its data into the parent)."""
    name = _validate_name_arg(
        [args.name], reserved=frozenset({"staging-vm", "golden"}), noun="snapshot name"
    )
    if name is None:
        return EXIT_USAGE

    result = virsh("snapshot-list", VM_NAME, "--name", check=False)
    if virsh_fail(result, "VM is not defined. Run 'vm boot' first."):
        return EXIT_FAIL
    assert result is not None
    if name not in result.stdout.split():
        print(
            f"warning: snapshot '{name}' not found (already deleted?)",
            file=sys.stderr,
        )
        return EXIT_OK

    # External snapshot deletion requires an inactive domain (libvirt merges
    # the leaf's data into its parent while the VM is off).
    state_result = virsh("domstate", VM_NAME, check=False)
    if state_result is not None and state_result.returncode == 0:
        state = state_result.stdout.strip()
        if state != "shut off":
            print(
                f"error: VM is {state}; external snapshot deletion requires the VM to be shut off.\n"
                "  Run 'vm shutdown' first, then retry.",
                file=sys.stderr,
            )
            return EXIT_FAIL

    stop = require_consent(args, f"Delete snapshot '{name}'?")
    if stop is not None:
        return stop

    result = virsh("snapshot-delete", VM_NAME, name, check=False)
    if virsh_fail(result, f"failed to delete snapshot '{name}'"):
        return EXIT_FAIL
    print(f"snapshot '{name}' deleted", file=sys.stderr)
    return EXIT_OK


def cmd_rollback(args: argparse.Namespace) -> int:
    """Roll back to a named snapshot (point-in-time restore via snapshot-revert)."""
    name = _validate_name_arg(
        [args.name], reserved=frozenset({"staging-vm", "golden"}), noun="snapshot name"
    )
    if name is None:
        return EXIT_USAGE

    result = virsh("snapshot-list", VM_NAME, "--name", check=False)
    if virsh_fail(result, "VM is not defined. Run 'vm boot' first."):
        return EXIT_FAIL
    assert result is not None
    if name not in result.stdout.split():
        print(f"error: snapshot '{name}' not found", file=sys.stderr)
        return EXIT_FAIL

    # Native external-snapshot revert (libvirt >= 9.9.0): boots a fresh overlay
    # on the snapshot's point-in-time backing file, deletes the old delta, and
    # keeps the snapshot metadata — so the snapshot stays reusable.
    stop = require_consent(
        args, f"Roll back to snapshot '{name}' and discard the current overlay?"
    )
    if stop is not None:
        return stop

    result = virsh("snapshot-revert", VM_NAME, name, "--running", check=False)
    if virsh_fail(result, f"rollback to snapshot '{name}' failed"):
        return EXIT_FAIL
    print(f"rolled back to snapshot '{name}'", file=sys.stderr)
    _wait_and_configure_ssh()
    return EXIT_OK


def _branch_arg(value: str) -> str:
    """argparse type validator: git branch names, no leading dash."""
    if value.startswith("-") or not re.fullmatch(r"[A-Za-z0-9._/-]+", value):
        raise argparse.ArgumentTypeError(
            f"invalid branch name {value!r} "
            "(allowed: letters, digits, . _ / -; no leading -)"
        )
    return value


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="vm",
        description=(
            "Disposable QEMU/KVM staging VM harness for linux_setup. "
            "Commands that touch VM storage or libvirt escalate with sudo "
            "internally; run them without sudo."
        ),
        epilog="Example: vm boot staging-vm && ssh vm",
    )
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    p = sub.add_parser("build", help="build the golden base image")
    p.add_argument(
        "--force",
        action="store_true",
        help="force the build script to rebuild from scratch",
    )
    p.add_argument(
        "-y", "--yes", action="store_true", help="skip the destructive confirmation"
    )
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("boot", help="boot overlay (resume if off, else create fresh)")
    p.add_argument(
        "name",
        nargs="?",
        default=None,
        help="overlay name for a fresh boot (default: staging-vm)",
    )
    p.set_defaults(func=cmd_boot)

    p = sub.add_parser("view", help="open the VM desktop in virt-viewer (SPICE)")
    p.add_argument(
        "--force",
        action="store_true",
        help="launch even if another viewer is connected",
    )
    p.set_defaults(func=cmd_view)

    p = sub.add_parser(
        "shutdown", help="gracefully power off the VM; keep the overlay chain"
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="force power-off if ACPI shutdown times out",
    )
    p.set_defaults(func=cmd_shutdown)

    p = sub.add_parser("destroy", help="destroy VM and delete all overlays")
    p.add_argument(
        "-y", "--yes", action="store_true", help="skip the destructive confirmation"
    )
    p.set_defaults(func=cmd_destroy)

    p = sub.add_parser(
        "status", help="show golden, overlay, snapshot, libvirt, ssh state"
    )
    p.set_defaults(func=cmd_status)

    p = sub.add_parser(
        "sync",
        help="reset the Path B clone to a branch tip (discards local edits)",
    )
    p.add_argument(
        "--branch",
        required=True,
        metavar="BRANCH",
        type=_branch_arg,
        help="reset clone to origin/BRANCH",
    )
    p.add_argument(
        "-y", "--yes", action="store_true", help="skip the destructive confirmation"
    )
    p.set_defaults(func=cmd_sync)

    snap = sub.add_parser("snapshot", help="create, list, or delete snapshots")
    ssub = snap.add_subparsers(dest="snapshot_cmd", required=True, metavar="ACTION")

    c = ssub.add_parser("create", help="create an external disk snapshot")
    c.add_argument("name", help="snapshot name")
    c.add_argument(
        "--no-quiesce",
        action="store_true",
        help="skip guest filesystem quiesce (default: quiesce enabled)",
    )
    c.set_defaults(func=cmd_snapshot_create)

    listing = ssub.add_parser("list", help="list snapshots")
    listing.set_defaults(func=cmd_snapshot_list)

    d = ssub.add_parser("delete", help="delete a leaf snapshot (VM off required)")
    d.add_argument("name", help="snapshot name")
    d.add_argument(
        "-y", "--yes", action="store_true", help="skip the destructive confirmation"
    )
    d.set_defaults(func=cmd_snapshot_delete)

    p = sub.add_parser("rollback", help="roll back to a snapshot (point-in-time)")
    p.add_argument("name", help="snapshot name")
    p.add_argument(
        "-y", "--yes", action="store_true", help="skip the destructive confirmation"
    )
    p.set_defaults(func=cmd_rollback)

    return ap


def main(argv: Sequence[str] | None = None) -> int:
    try:
        raw = list(sys.argv[1:] if argv is None else argv)
        args = build_parser().parse_args(raw)
        _paths()  # first config read; --help/usage already exited above
        func: Callable[[argparse.Namespace], int] = args.func
        return func(args)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return EXIT_SIGINT
    except PrivilegeError:
        print(
            "error: sudo privilege required; run 'sudo -v' in a terminal, "
            "then re-run the same command.",
            file=sys.stderr,
        )
        return EXIT_FAIL
    except subprocess.CalledProcessError as exc:
        cmd = " ".join(str(part) for part in exc.cmd)
        print(
            f"error: command failed (exit {exc.returncode}): {cmd}\n"
            "  Fix the cause above, then re-run the same command.",
            file=sys.stderr,
        )
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
