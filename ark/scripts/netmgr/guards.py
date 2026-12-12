from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import opslog

from ._util import run

# Gomplate-templated constants
ARK_DATA = "{{ .Env.ARK_DATA_PATH }}"
USERNAME = "{{ .Env.USERNAME }}"
DRAND_HOST = "{{ .Env.DRAND_HOST }}"
TLE_PRIMARY = "{{ .Env.TLE_PRIMARY_PATH }}"
TLE_FALLBACK = "{{ .Env.TLE_FALLBACK_PATH }}"


class NetworkError(Exception):
    """Raised when a network prerequisite fails."""


class PrereqError(Exception):
    """Raised when a non-network prerequisite fails."""


class UsageError(Exception):
    """Usage refusal (bad invocation) — maps to exit 2, not an operational failure."""


# ── Network checks ────────────────────────────────────────────────────────────


def _typed_prereq_findings() -> tuple[list[tuple[type[Exception], str]], str | None]:
    typed: list[tuple[type[Exception], str]] = []
    tle_path: str | None = None
    try:
        tle_path = find_tle()
    except (NetworkError, PrereqError) as exc:
        typed.append((type(exc), str(exc)))
    try:
        _check_dns_resolution(DRAND_HOST)
    except (NetworkError, PrereqError) as exc:
        typed.append((type(exc), str(exc)))
    try:
        _check_tcp_connectivity(DRAND_HOST)
    except (NetworkError, PrereqError) as exc:
        typed.append((type(exc), str(exc)))
    if tle_path is not None:
        try:
            _check_tle_metadata(tle_path)
        except (NetworkError, PrereqError) as exc:
            typed.append((type(exc), str(exc)))
    try:
        require_openssl()
    except (NetworkError, PrereqError) as exc:
        typed.append((type(exc), str(exc)))
    try:
        require_chpasswd()
    except (NetworkError, PrereqError) as exc:
        typed.append((type(exc), str(exc)))
    return typed, tle_path


def prereq_report() -> tuple[list[str], str | None]:
    """Collect every prerequisite finding instead of raising on the first.

    Runs the tle lookup, DNS, TCP, TLE-metadata, and openssl/chpasswd
    sub-checks in their original order; a missing tle skips only the
    metadata check. Returns (findings, tle_path), where tle_path is None
    only when the tle lookup itself failed (and is then among findings).
    """
    typed, tle_path = _typed_prereq_findings()
    return [message for _, message in typed], tle_path


def check_prereqs() -> str:
    """Verify DNS, TCP, TLE metadata, and the openssl/chpasswd tool gates.

    Returns the tle binary path on success. Raises NetworkError on failure.
    Absorbs the openssl/chpasswd binary gates so `ark enable` keeps its
    precondition set (audit H2).
    """
    typed, tle_path = _typed_prereq_findings()
    if typed:
        exc_type, message = typed[0]
        raise exc_type(message)
    return tle_path if tle_path is not None else find_tle()


def _check_dns_resolution(host: str, *, retries: int = 3, delay: int = 3) -> None:
    # check=False: failures are handled here (retry, then NetworkError) —
    # _util.run's ERROR log would misreport a transient stall as fatal.
    # The 10s argv budget gives the resolver (5s per nameserver) room for
    # one retry before `timeout` kills getent with exit 124.
    for attempt in range(retries):
        ok = False
        try:
            r = run(
                ["timeout", "10", "getent", "hosts", host],
                timeout=15,
                check=False,
            )
            ok = r.returncode == 0
        except (subprocess.SubprocessError, OSError):
            ok = False
        if ok:
            return
        if attempt < retries - 1:
            opslog.info(
                "DNS check failed (attempt %d/%d), retrying in %ds",
                attempt + 1,
                retries,
                delay,
            )
            time.sleep(delay)
    raise NetworkError(f"cannot resolve {host} (DNS failed)")


def _check_tcp_connectivity(host: str, port: int = 443) -> None:
    try:
        sock = socket.create_connection((host, port), timeout=5)
        sock.close()
    except (TimeoutError, OSError):
        raise NetworkError(f"cannot reach {host}:{port} (TCP failed)") from None


def _check_tle_metadata(tle_bin: str) -> None:
    # check=False: handled here like _check_dns_resolution — a drand
    # outage is a clean gate finding, not a subprocess ERROR.
    try:
        r = run([tle_bin, "--metadata"], timeout=30, check=False)
    except (subprocess.SubprocessError, OSError):
        raise NetworkError("tle --metadata failed — cannot reach drand") from None
    if r.returncode != 0:
        raise NetworkError("tle --metadata failed — cannot reach drand")
    if "chain_hash" not in r.stdout:
        raise NetworkError("tle cannot reach drand timelock network")


# ── File/prerequisite checks ──────────────────────────────────────────────────


def check_ark_data_dir() -> None:
    data = Path(ARK_DATA)
    if not data.is_dir():
        raise PrereqError(f"ark data directory not found: {data}")
    for name in ["scripts", "nftables.conf.base", "nftables.conf.restricted"]:
        if not (data / name).exists():
            raise PrereqError(f"missing required file: {data / name}")


def check_scripts() -> None:
    """Fail-closed preflight: the executed entrypoint + the scripts tree exist.

    The scripts dir is an import tree (invoked via python3/import, 0644) — the
    sudoers-gated entrypoint /usr/local/bin/netmgr is what must be executable;
    scripts/netmgr.py only needs to be present.
    """
    netmgr_bin = Path("{{ .Env.ARK_BIN_PATH }}/netmgr")
    if not os.access(netmgr_bin, os.X_OK):
        raise PrereqError(f"netmgr bin not executable: {netmgr_bin}")
    netmgr = Path(ARK_DATA) / "scripts" / "netmgr.py"
    if not netmgr.is_file():
        raise PrereqError(f"netmgr.py not deployed: {netmgr}")


def check_blocklist_dnsmasq() -> None:
    """Fail-closed: blocklist.dnsmasq.conf must exist before enable.

    Never auto-generates at the point of no return — it is a prep artifact,
    not system state (ark-enable-flow §1 step 4).
    """
    path = Path(ARK_DATA) / "domains" / "focused" / "blocklist.dnsmasq.conf"
    if not path.is_file():
        raise PrereqError(
            f"blocklist.dnsmasq.conf not found: {path}\n  Run: netmgr generate"
        )


def package_manager_findings() -> list[str]:
    """Return conflicting package managers/paths found, in check order."""
    blockers = ["flatpak", "snap", "nix"]
    found = [name for name in blockers if shutil.which(name)]
    extra_paths = [
        "/snap/bin/flatpak",
        "/snap/bin/snap",
        "/nix/var/nix/profiles/default/bin/nix",
    ]
    found += [p for p in extra_paths if os.path.isfile(p)]
    return found


def audit_package_managers() -> None:
    found = package_manager_findings()
    if found:
        raise PrereqError(f"conflicting package managers detected: {', '.join(found)}")


# ── VPN Artifact Gate ─────────────────────────────────────────────────────────

VPN_PACKAGES: set[str] = {
    "wireguard-tools",
    "openvpn",
    "network-manager-openvpn",
    "strongswan",
    "openconnect",
    "vpnc",
    "pptp-linux",
    "xl2tpd",
    "tailscale",
    "nordvpn",
    "mullvad-vpn",
    "protonvpn",
    "expressvpn",
    "windscribe",
    "surfshark",
    "cyberghost",
    "ipvanish",
    "privateinternetaccess",
    "proton-vpn",
    "tunnelbear",
}

VPN_BINARIES: set[str] = {
    "wg",
    "wg-quick",
    "openvpn",
    "openconnect",
    "tailscale",
    "tailscaled",
    "ss-local",
    "sing-box",
    "xray",
    "v2ray",
    "v2raya",
    "hysteria",
    "gost",
    "trojan",
    "trojan-go",
    "naive",
    "tor",
    "torsocks",
}

VPN_UNITS_RE = re.compile(
    r"^(wg-quick@|openvpn@|tailscaled|shadowsocks|v2ray|xray|sing-box|hysteria|tor)\S*\.service$"
)

VPN_FILE_RE = re.compile(r"(vpn|wireguard|openvpn)", re.IGNORECASE)

USER_BIN_DIRS = [Path.home() / d for d in (".local/bin", "go/bin", ".cargo/bin", "bin")]

_DPKG_QUERY = ["dpkg-query", "-W", "-f", chr(36) + "{Package}\n"]


def vpn_findings() -> list[str]:
    """Return every VPN-evidence finding, in the order the checks run."""
    found: list[str] = []

    # 1. dpkg packages
    try:
        result = subprocess.run(
            _DPKG_QUERY,
            capture_output=True,
            text=True,
            timeout=10,
        )
        installed = set(result.stdout.splitlines())
        hits = installed & VPN_PACKAGES
        found += [f"package: {p}" for p in sorted(hits)]
    except (subprocess.SubprocessError, FileNotFoundError):
        pass

    # 2. binaries (PATH + user dirs)
    for name in VPN_BINARIES:
        if shutil.which(name):
            found.append(f"binary: {name} (PATH)")
    for d in USER_BIN_DIRS:
        if d.is_dir():
            for name in VPN_BINARIES:
                if (d / name).exists():
                    found.append(f"binary: {d / name}")

    # 3. systemd units
    try:
        result = subprocess.run(
            ["systemctl", "list-unit-files", "--type=service", "--no-legend"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        for line in result.stdout.splitlines():
            unit = line.split()[0]
            if VPN_UNITS_RE.match(unit):
                found.append(f"service: {unit}")
    except (subprocess.SubprocessError, FileNotFoundError):
        pass

    # 4. stray files in ~/Downloads, ~/bin, /opt
    scan_dirs = [Path.home() / "Downloads", Path.home() / "bin", Path("/opt")]
    for d in scan_dirs:
        if not d.is_dir():
            continue
        try:
            for entry in d.iterdir():
                if entry.is_file() and VPN_FILE_RE.search(entry.name):
                    found.append(f"file: {entry}")
        except PermissionError:
            pass

    return found


def audit_vpn_evidence() -> None:
    """Gate: refuse ark enable if VPN artifacts are present on the system."""
    found = vpn_findings()
    if found:
        remediation = "\n".join(f"  {item}" for item in found)
        raise PrereqError(
            f"VPN artifacts detected — remove before enabling:\n{remediation}"
        )


# ── Active Tunnel Gate ───────────────────────────────────────────────────────


def tunnel_findings() -> list[str]:
    """Return every active-tunnel finding, in the order the checks run."""
    found: list[str] = []

    # 1. tun/tap — detect by tun_flags file presence (type-based, not name)
    net_dir = Path("/sys/class/net")
    if net_dir.is_dir():
        for iface in net_dir.iterdir():
            if (iface / "tun_flags").exists():
                found.append(f"interface: {iface.name} (tun/tap)")

    # 2. wireguard — detect by interface type
    try:
        result = subprocess.run(
            ["ip", "-d", "-j", "link", "show", "type", "wireguard"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip() not in ("", "[]"):
            for link in json.loads(result.stdout):
                # iproute2 emits one empty object per dumped link when a
                # `type` filter matches nothing and the kind is not
                # registered (e.g. wireguard module not loaded).
                name = link.get("ifname")
                if not name:
                    continue
                found.append(f"interface: {name} (wireguard)")
    except (subprocess.SubprocessError, FileNotFoundError, ValueError):
        pass

    return found


def audit_active_tunnels() -> None:
    """Gate: refuse ark enable if tun/tap/wg interfaces are active."""
    found = tunnel_findings()
    if found:
        remediation = "\n".join(f"  {item}" for item in found)
        raise PrereqError(
            f"active tunnel interfaces detected — bring down before enabling:\n"
            f"{remediation}\n"
            "  Use: ip link delete <interface> or stop the VPN service"
        )


# ── Package Drift Gate ──────────────────────────────────────────────────────

_BASELINE_DIR = Path(ARK_DATA) / "baselines"
_BASELINE_PKG_FILE = _BASELINE_DIR / "installed-packages.txt"


def write_package_baseline(lines: list[str]) -> None:
    """Atomically write sorted package lines as the drift baseline.

    Empty lines (the dpkg-query failure case) write nothing, preserving
    the old capture behaviour of leaving any existing baseline intact.
    """
    if not lines:
        return
    _BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _BASELINE_PKG_FILE.with_suffix(".tmp")
    try:
        tmp.write_text("\n".join(sorted(lines)) + "\n")
        os.replace(tmp, _BASELINE_PKG_FILE)
    except OSError:
        pass


# Versioned kernel packages change name on every metapackage upgrade
# (linux-image-<ver>-<arch>), so a name-only diff cannot distinguish a
# rollover from a smuggled install. A rollover is exempted only when the
# same family already exists in the baseline; the caller logs the
# exempted list as evidence.
_KERNEL_ROLLOVER_RE = re.compile(
    r"^(linux-(?:image|headers|kbuild|modules(?:-extra)?)(?:-unsigned)?)"
    r"-[0-9]+\.[0-9]+\.[0-9]+(?=[-+~]|$)"
)


def _kernel_family(name: str) -> str | None:
    match = _KERNEL_ROLLOVER_RE.match(name)
    return match.group(1) if match else None


def _drift_data() -> tuple[list[str], list[str], list[str]]:
    """One dpkg-query run → (exempted, remaining, current sorted lines).

    Silent-pass semantics: a missing/unreadable baseline or a failed
    dpkg-query yields no findings, but current lines are still returned
    whenever the query succeeds.
    """
    try:
        result = subprocess.run(
            _DPKG_QUERY,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return [], [], []
    current = sorted(result.stdout.splitlines())
    if not _BASELINE_PKG_FILE.is_file():
        return [], [], current
    try:
        baseline = set(_BASELINE_PKG_FILE.read_text().splitlines())
    except OSError:
        return [], [], current
    added = sorted(set(current) - baseline)
    baseline_families = {
        family for pkg in baseline if (family := _kernel_family(pkg)) is not None
    }
    exempted = [
        pkg
        for pkg in added
        if (family := _kernel_family(pkg)) is not None and family in baseline_families
    ]
    exempted_set = set(exempted)
    remaining = [pkg for pkg in added if pkg not in exempted_set]
    return exempted, remaining, current


def drift_report() -> tuple[list[str], list[str]]:
    """Return (exempted kernel rollovers, current package lines).

    Any non-exempted addition raises PrereqError, exactly as the drift
    gate always has; the current lines let callers defer writing the
    new baseline without a second dpkg-query run.
    """
    exempted, remaining, current = _drift_data()
    if remaining:
        remediation = "\n".join(f"  {pkg}" for pkg in remaining)
        message = (
            f"package drift detected — packages installed since last baseline:\n"
            f"{remediation}\n"
            f"  Review each addition in /var/log/apt/history.log; remove it, "
            f"or recapture the baseline if legitimate.\n"
            f"  Do not purge the running kernel (see: uname -r)"
        )
        if exempted:
            rollover = "\n".join(f"  {pkg}" for pkg in exempted)
            message += f"\nkernel rollover exempted:\n{rollover}"
        raise PrereqError(message)
    return exempted, current


def audit_package_manifest_drift() -> list[str]:
    """Gate: refuse ark enable if any non-kernel package was added.

    Returns the versioned-kernel rollover packages exempted from the
    gate (same kernel family already present in the baseline) so the
    caller can log them; any other addition raises PrereqError.
    """
    return drift_report()[0]


def capture_package_baseline() -> None:
    """Snapshot current dpkg state as the drift baseline.

    Unconditional (the disable path recaptures whatever is installed):
    unlike drift_report it must not raise on drift, so it reads the
    current lines straight from the shared single-query helper.
    """
    write_package_baseline(_drift_data()[2])


def current_package_lines() -> list[str]:
    """Return the current sorted package lines without raising on drift.

    Reads ``_drift_data()[2]`` directly (one dpkg-query, no baseline
    write), so callers can preview the lines a later
    ``capture_package_baseline`` would write — unlike ``drift_report``
    this never raises ``PrereqError`` for drift.
    """
    return _drift_data()[2]


def _count_domains(path: Path) -> int:
    if not path.is_file():
        return 0
    count = 0
    with path.open() as f:
        for line in f:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                count += 1
    return count


def allowlist_findings() -> list[str]:
    """Return the empty-allowlist finding, or [] when a locked file is non-empty."""
    locked_dir = Path(ARK_DATA) / "domains" / "locked"
    for name in ["infra.txt", "base.txt", "session.txt"]:
        path = locked_dir / name
        if path.exists() and _count_domains(path) > 0:
            return []
    return ["allowlist is empty — add domains to infra.txt/base.txt/session.txt"]


def check_allowlist_nonempty() -> None:
    findings = allowlist_findings()
    if findings:
        raise PrereqError(findings[0])


def find_tle() -> str:
    for path in [TLE_PRIMARY, TLE_FALLBACK]:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise PrereqError(
        "tle binary not found\n"
        "  Install: go install github.com/drand/tle/cmd/tle@latest"
    )


# ── Tool checks ───────────────────────────────────────────────────────────────


def require_root() -> None:
    if os.geteuid() != 0:
        raise PrereqError(f"must run as root; re-run: sudo {shlex.join(sys.argv)}")


def require_openssl() -> None:
    if not shutil.which("openssl"):
        raise PrereqError("openssl not found")


def require_chpasswd() -> None:
    if not shutil.which("chpasswd"):
        raise PrereqError("chpasswd not found")


def require_unrestricted() -> None:
    """Gate allowlist edits to unrestricted mode exclusively.

    Mode file is 644/world-readable, so the gate is robust and works before
    sudo. Focused is blocked even with password sudo; locked has no sudo at
    all. Mode transitions are ark-only (`ark enable` / `lock` / `disable`) —
    `mode.write()` is the only correct write path.
    """
    from mode import read

    if read() != "unrestricted":
        raise PrereqError(
            "allowlist edits require unrestricted mode — run 'ark disable' first"
        )
