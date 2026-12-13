"""Network namespace management — creates isolated network for bypass.

Replaces the legacy shell generator (namespace creation, veth, routing,
keepalive) and the old command gateway (absorbed as the `exec` subcommand).

Uses pyroute2 for netlink-based netns/veth/route management. sysctl and
`ip netns exec` remain as subprocess calls (pyroute2 cannot do those).
Fix #1: every netns-side operation goes through the NetNS handle — a bare
IPRoute() inside would open a host-namespace socket and silently act on the
host (e.g. the default-route del in _configure_routing could delete the HOST
default route). Fix #5: exec/run gate on the data-driven allowlist.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import opslog
from ark.lock import held
from pyroute2 import IPRoute, NetlinkError, NetNS, netns

from . import wrappers
from .guards import UsageError, require_root, require_unrestricted

# Gomplate-templated constants
NETNS_NAME = "{{ .Env.NETNS_NAME }}"
NETNS_HOST = "{{ .Env.NETNS_HOST }}"
NETNS_CLIENT = "{{ .Env.NETNS_CLIENT }}"
NETNS_VETH_HOST = "{{ .Env.NETNS_VETH_HOST }}"
NETNS_VETH_NS = "{{ .Env.NETNS_VETH_NS }}"
DNS_PRIMARY = "{{ .Env.DNS_PRIMARY }}"
DNS_TEST_DOMAIN = "{{ .Env.DNS_TEST_DOMAIN }}"
KEEPALIVE_TIME = int("{{ .Env.NETNS_KEEPALIVE_TIME }}")
KEEPALIVE_INTVL = int("{{ .Env.NETNS_KEEPALIVE_INTVL }}")
KEEPALIVE_PROBES = int("{{ .Env.NETNS_KEEPALIVE_PROBES }}")
NETNS_EXEC_ALLOWLIST = wrappers.NETNS_EXEC_ALLOWLIST
ENV_ALLOW = (
    "XDG_RUNTIME_DIR",
    "WAYLAND_DISPLAY",
    "DBUS_SESSION_BUS_ADDRESS",
    "SSH_AUTH_SOCK",
)


class NamespaceError(Exception):
    """Raised when namespace operations fail."""


def _current_mode() -> str:
    """Read the ark mode via mode.read() (single read path, fail-closed).

    User-space (no sudo) — mode.read() needs no root to read; a missing or
    corrupt state file raises ModeError, surfaced here as a deploy hint
    instead of an assumed mode.
    """
    from mode import ModeError
    from mode import read as read_mode

    try:
        return read_mode()
    except ModeError as e:
        raise NamespaceError(
            f"cannot determine lock mode: {e}\n"
            "  Run: sudo ./install.py (deploy bootstraps {{ .Env.ARK_DATA_PATH }}/mode)"
        ) from e


def start() -> None:
    """Create namespace, veth pair, routing, TCP keepalive.

    Idempotent: safe to run multiple times.
    """
    _cleanup_stale()
    _create_namespace()
    _create_veth_pair()
    _configure_routing()
    _verify_routing()
    _set_keepalive()
    opslog.info("namespace %s started", NETNS_NAME)


def stop() -> None:
    """Destroy namespace."""
    try:
        netns.remove(NETNS_NAME)
        opslog.info("namespace %s stopped", NETNS_NAME)
    except OSError as e:
        if NETNS_NAME not in netns.listnetns():
            opslog.info("namespace %s already stopped", NETNS_NAME)
            return
        raise NamespaceError(f"failed to stop namespace: {e}") from e


def status() -> dict:
    """Check namespace, veth, routing, and in-ns DNS. Returns status dict."""
    ns_exists = NETNS_NAME in netns.listnetns()
    veth_exists = _veth_exists()
    routing_ok = _verify_routing_silent() if ns_exists else False
    dns_ok = _probe_dns_silent() if ns_exists and routing_ok else False
    return {
        "namespace": ns_exists,
        "veth": veth_exists,
        "routing": routing_ok,
        "dns": dns_ok,
        "name": NETNS_NAME,
    }


def exec_cmd(cmd: list[str]) -> int:
    """Run a command inside the namespace as the invoking user.

    Identity is always $SUDO_USER; there is no root-in-namespace path.
    Returns the app's exit code verbatim (no translation, no fallback).
    """
    _validate_command(cmd)
    user = os.getenv("SUDO_USER")
    if not user:
        raise NamespaceError("exec requires sudo (SUDO_USER unset)")
    env = [f"{k}={v}" for k in ENV_ALLOW if (v := os.environ.get(k))]
    argv = ["ip", "netns", "exec", NETNS_NAME, "sudo", "-u", user, "env", *env, *cmd]
    return subprocess.run(argv, check=False).returncode


def run_cmd(
    cmd: list[str] | None = None,
    *,
    show_list: bool = False,
    show_status: bool = False,
) -> int:
    """Run a command in the correct network context for the current mode.

    User-space (no sudo) — absorbs the mode-aware logic that the per-app
    wrappers (tools/opencode.sh) used to duplicate. `/usr/local/bin/inet`
    is a short shim for this. The sudoers-gated `exec` stays the ONLY path
    that touches the namespace, so in non-locked modes nothing escalates.

    Empty argv or `--list` prints the grants table; `--status` prints
    mode · service · grants.
    """
    if show_status:
        _show_status()
        return 0
    if show_list or not cmd:
        list_grants()
        return 0

    # 1. Namespace service active → escalate to the sudoers-gated primitive
    if (
        subprocess.run(
            ["systemctl", "is-active", "--quiet", NETNS_NAME], check=False
        ).returncode
        == 0
    ):
        return subprocess.run(
            ["sudo", "netmgr", "namespace", "exec", *cmd], check=False
        ).returncode

    # 2. Namespace down + non-locked mode → run directly as the invoking user
    mode = _current_mode()
    if mode != "locked":
        sys.stderr.write(
            "warning: internet-netns service is not running — running "
            "without network namespace\n"
        )
        return subprocess.run(cmd, check=False).returncode

    # 3. Namespace down + locked → namespace is required (parity with the old
    #    wrapper: interactive prompt, non-interactive abort)
    if sys.stdin.isatty():
        sys.stderr.write(
            "warning: internet-netns service is not running (locked mode)\n"
        )
        sys.stderr.write(
            "opencode will run without network namespace (internet access blocked)\n"
        )
        sys.stderr.write("Continue without namespace? [y/N]: ")
        try:
            answer = input()
        except EOFError:
            answer = ""
        if answer.strip().lower() in ("y", "yes"):
            return subprocess.run(cmd, check=False).returncode
        raise NamespaceError("aborted — namespace required in locked mode")

    raise UsageError(
        "internet-netns service is not running (locked mode)\n"
        "Start the namespace: sudo systemctl start internet-netns"
    )


def list_grants() -> None:
    """Print the grants table (shim path for thin grants)."""
    grants = wrappers.read_grants()
    if not grants:
        opslog.data("No grants configured")
        return
    header = ("Grant", "Ergonomics", "Realpath", "Status")
    rows: list[tuple[str, str, str, str]] = []
    for g in grants:
        name = g.path
        ergo = f"{wrappers.SHIM_DIR}/{os.path.basename(g.realpath)}"
        status = "MISSING" if g.missing else ""
        rows.append((name, ergo, g.realpath, status))
    widths = [max(len(row[i]) for row in rows + [header]) for i in range(len(header))]
    opslog.data("  ".join(col.ljust(widths[i]) for i, col in enumerate(header)))
    for row in rows:
        opslog.data("  ".join(col.ljust(widths[i]) for i, col in enumerate(row)))


def _probe_user_bin(name: str, *, resolve: bool) -> str | None:
    """PATH probe run as USERNAME in a guarded interactive shell (report-only).

    `resolve=False` runs `type -a <name>` and returns the first real path
    (the winning executable); `resolve=True` runs `command -v <name>` and
    returns the resolved path — used when a bare NAME is missing from the
    canonical PATH. Side-effect guarded env; never edits rc files. Returns
    None when the probe finds nothing.
    """
    probe = "command -v" if resolve else "type -a"
    argv = [
        "sudo",
        "-u",
        wrappers.USERNAME,
        "env",
        "XDG_VTNR=0",
        "DISPLAY=:0",
        "WAYLAND_DISPLAY=wayland-0",
        "bash",
        "-i",
        "-c",
        f'{probe} "$1"',
        "_",
        name,
    ]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except OSError:
        return None
    if r.returncode != 0:
        return None
    if resolve:
        # `command -v` emits exactly one path; interactive shells also print
        # a banner to stdout, so take the LAST `/`-prefixed line.
        last: str | None = None
        for line in r.stdout.splitlines():
            line = line.strip()
            if line.startswith("/"):
                last = line
        return last
    for line in r.stdout.splitlines():
        line = line.strip()
        m = re.match(rf"^{re.escape(name)} is (/.*)$", line)
        if m:
            return m.group(1)
    return None


def _warn_path_shadow(name: str) -> None:
    """Report-only PATH check for a thin grant after `add`."""
    winner = _probe_user_bin(name, resolve=False)
    if winner is None or winner == f"{wrappers.SHIM_DIR}/{name}":
        opslog.info("PATH check: shim wins — no edit needed")
        return
    shadow_dir = os.path.dirname(winner)
    opslog.warn(
        f"⚠ PATH shadow: {name} resolves to {winner} before the /usr/local/bin shim.\n"
        f"  {winner} lives in {shadow_dir}, exported by an rcfile (e.g. ~/.bashrc,\n"
        f"  ~/.profile, ~/.cargo/env, ~/.local/bin/env). To route {name} through the\n"
        f"  internet-netns, comment that export line:  # export PATH={shadow_dir}:$PATH\n"
        f"  then verify:  type -a {name}   → /usr/local/bin/{name} listed first.\n"
        f"  (Ergonomics, not security — in focused/locked modes the raw binary fails\n"
        f"  closed: host has no DNS/egress.)"
    )


def add_grant(binary: str) -> None:
    """Grant a binary in the namespace allowlist (unrestricted + root only).

    Resolves the binary (see wrappers.resolve_binary), appends `path` to the
    deployed allowlist atomically (root:root 0644), regenerates shims, and
    prints the line to sync into etc/ark/netns-exec-allowlist.txt. Thin grants
    get a report-only PATH probe: if the bare NAME is missing from the
    canonical PATH (e.g. opencode lives only at ~/.opencode/bin), it falls back
    to the probe's `command -v` for the full path; if the winning executable
    shadows the /usr/local/bin shim, a warning is printed.
    """
    require_unrestricted()
    require_root()
    with held("exec-grant add"):
        require_unrestricted()
        require_root()
        try:
            realpath = wrappers.resolve_binary(binary)
        except wrappers.WrapperError:
            if "/" in binary:
                raise
            probed = _probe_user_bin(binary, resolve=True)
            if not probed:
                raise
            realpath = os.path.realpath(probed)
        for g in wrappers.read_grants():
            if g.realpath == realpath:
                opslog.info("Already granted: %s", _fmt_grant(realpath))
                return
        lines = _read_allowlist()
        lines.append(f"{_fmt_grant(realpath)}\n")
        _write_allowlist(lines)
        wrappers.deploy()
        opslog.info("Granted: %s", _fmt_grant(realpath))
        opslog.info("Sync to etc/ark/netns-exec-allowlist.txt: " + _fmt_grant(realpath))
        _warn_path_shadow(os.path.basename(realpath))


def remove_grant(binary: str) -> None:
    """Revoke a binary grant from the namespace allowlist (unrestricted + root).

    Matches on realpath; tolerates a binary that no longer resolves (falls back
    to the raw path) so stale entries stay removable.
    """
    require_unrestricted()
    require_root()
    with held("exec-grant remove"):
        require_unrestricted()
        require_root()
        try:
            realpath = wrappers.resolve_binary(binary)
        except wrappers.WrapperError:
            realpath = os.path.realpath(binary) if os.path.exists(binary) else binary
        kept: list[str] = []
        removed: list[str] = []
        for line in _read_allowlist():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                kept.append(line)
                continue
            parts = stripped.split()
            entry_path = (
                os.path.realpath(parts[0]) if os.path.exists(parts[0]) else parts[0]
            )
            if entry_path == realpath:
                removed.append(stripped)
            else:
                kept.append(line)
        if not removed:
            opslog.info("No matching grant to remove: %s", _fmt_grant(realpath))
            return
        _write_allowlist(kept)
        wrappers.deploy()
        for entry in removed:
            opslog.info("Revoked: %s", entry)


def _show_status() -> None:
    """Print mode · service · grants for `inet --status`."""
    mode = _current_mode()
    service_running = (
        subprocess.run(
            ["systemctl", "is-active", "--quiet", NETNS_NAME], check=False
        ).returncode
        == 0
    )
    grants = wrappers.read_grants()
    names = [os.path.basename(g.realpath) for g in grants]
    opslog.data(f"Mode: {mode}")
    opslog.data(
        f"Service: {NETNS_NAME} ({'running' if service_running else 'stopped'})"
    )
    summary = f"Grants: {len(grants)}"
    if names:
        summary += f" ({', '.join(names)})"
    opslog.data(summary)


def _fmt_grant(realpath: str) -> str:
    """Serialize a grant as its allowlist line (path only)."""
    return realpath


def _read_allowlist() -> list[str]:
    """Read deployed allowlist lines; empty list when absent (wrappers tier)."""
    return wrappers.read_allowlist_lines()


def _write_allowlist(lines: list[str]) -> None:
    """Atomic write preserving root:root 0644 (readable list/alias gen)."""
    target = Path(NETNS_EXEC_ALLOWLIST)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text("".join(lines))
    tmp.rename(target)
    os.chmod(target, 0o644)
    os.chown(target, 0, 0)


def _cleanup_stale() -> None:
    """Remove stale namespace/veth from unclean shutdown."""
    ns_list = netns.listnetns()
    ns_exists = NETNS_NAME in ns_list
    veth_exists = _veth_exists()

    if ns_exists and not veth_exists:
        opslog.warn("stale namespace %s (no veth) — removing", NETNS_NAME)
        netns.remove(NETNS_NAME)

    if veth_exists and not ns_exists:
        opslog.warn("stale veth %s (no namespace) — removing", NETNS_VETH_HOST)
        with IPRoute() as ipr:
            links = list(ipr.link("dump", ifname=NETNS_VETH_HOST))
            if links:
                ipr.link("del", index=links[0]["index"])


def _create_namespace() -> None:
    if NETNS_NAME not in netns.listnetns():
        netns.create(NETNS_NAME)
        opslog.info("created namespace %s", NETNS_NAME)


def _create_veth_pair() -> None:
    with IPRoute() as ipr:
        existing = list(ipr.link("dump", ifname=NETNS_VETH_HOST))
        if not existing:
            ipr.link(
                "add",
                ifname=NETNS_VETH_HOST,
                kind="veth",
                peer={"ifname": NETNS_VETH_NS},
            )
            opslog.info("created veth pair %s <-> %s", NETNS_VETH_HOST, NETNS_VETH_NS)

        # Move peer into namespace
        peer = list(ipr.link("dump", ifname=NETNS_VETH_NS))
        if peer:
            ipr.link("set", index=peer[0]["index"], net_ns_fd=NETNS_NAME)

        # Assign host IP (ignore EEXIST — idempotent across re-runs)
        host = list(ipr.link("dump", ifname=NETNS_VETH_HOST))
        if host:
            try:
                ipr.addr(
                    "add", index=host[0]["index"], address=NETNS_HOST, prefixlen=30
                )
            except NetlinkError as e:
                if e.code != 17:  # EEXIST
                    raise

        # Bring up host veth
        ipr.link("set", index=host[0]["index"], state="up")

    # Configure namespace side — use the NetNS handle directly; a bare
    # IPRoute() here would open a host-namespace socket (fix #1)
    with NetNS(NETNS_NAME) as ns:
        peer_ns = list(ns.link("dump", ifname=NETNS_VETH_NS))
        if peer_ns:
            try:
                ns.addr(
                    "add", index=peer_ns[0]["index"], address=NETNS_CLIENT, prefixlen=30
                )
            except NetlinkError as e:
                if e.code != 17:  # EEXIST
                    raise
            ns.link("set", index=peer_ns[0]["index"], state="up")

        # Bring up loopback
        lo = list(ns.link("dump", ifname="lo"))
        if lo:
            ns.link("set", index=lo[0]["index"], state="up")


def _configure_routing() -> None:
    with NetNS(NETNS_NAME) as ns:  # ns IS the namespace-bound handle (fix #1)
        # Delete default route by dst+table (idempotent; ESRCH = none present)
        try:
            ns.route("del", dst="0.0.0.0/0", table=254)
        except NetlinkError as e:
            if e.code != 3:  # ESRCH
                raise

        # Add default route via host, pinned to the veth's oif so the next-hop
        # is reachable (gateway alone is ambiguous if the link is not the
        # default-route carrier)
        host_if = list(ns.link("dump", ifname=NETNS_VETH_NS))
        ns.route(
            "add",
            dst="0.0.0.0/0",
            gateway=NETNS_HOST,
            oif=host_if[0]["index"],
        )


def _verify_routing() -> None:
    with NetNS(NETNS_NAME) as ns:  # ns IS the namespace-bound handle (fix #1)
        result = list(ns.route("get", dst=DNS_PRIMARY))

        if not result:
            raise NamespaceError("routing check failed — no route to upstream via veth")


def _verify_routing_silent() -> bool:
    try:
        _verify_routing()
        return True
    except (NamespaceError, OSError):
        return False


def _probe_dns_silent() -> bool:
    """Resolve DNS_TEST_DOMAIN from inside the namespace (getent via the
    per-netns resolv.conf). Route-exists (_verify_routing) cannot detect a
    dead upstream path, which is exactly the wrapped-app EAI_AGAIN failure.
    The 15s budget covers the resolv.conf options (timeout:2 attempts:3
    rotate over two nameservers) with margin."""
    try:
        r = subprocess.run(
            ["ip", "netns", "exec", NETNS_NAME, "getent", "hosts", DNS_TEST_DOMAIN],
            capture_output=True,
            timeout=15,
            check=False,
        )
        return r.returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


def _set_keepalive() -> None:
    """TCP keepalive — prevent CDN idle timeout for long-lived connections."""
    for key, val in [
        ("net.ipv4.tcp_keepalive_time", KEEPALIVE_TIME),
        ("net.ipv4.tcp_keepalive_intvl", KEEPALIVE_INTVL),
        ("net.ipv4.tcp_keepalive_probes", KEEPALIVE_PROBES),
    ]:
        subprocess.run(
            ["ip", "netns", "exec", NETNS_NAME, "sysctl", "-qw", f"{key}={val}"],
            check=True,
        )


def _veth_exists() -> bool:
    with IPRoute() as ipr:
        links = list(ipr.link("dump", ifname=NETNS_VETH_HOST))
        return len(links) > 0


def _validate_command(cmd: list[str]) -> None:
    """Validate command against the data-driven allowlist (fix #5).

    Reads `binary` lines from $ARK_DATA_PATH/netns-exec-allowlist.txt
    (gomplated + deployed by 60-ark-deploy.py; source etc/ark/netns-exec-allowlist.txt).
    A bare `binary` matches any args (e.g. opencode). Adding an approved binary
    = one-line edit to the source file.
    sudoers stays `netmgr namespace exec *` (audit C2) — netmgr enforces the
    allowlist internally.
    """
    if not cmd:
        raise NamespaceError("no command specified")

    # Strict tier lives in wrappers (single allowlist semantics); this
    # boundary only translates its errors to NamespaceError for main().
    try:
        permitted = wrappers.command_permitted(cmd[0])
    except wrappers.WrapperError as e:
        raise NamespaceError(str(e)) from None
    if permitted:
        return

    raise NamespaceError(
        f"command not permitted in namespace: {' '.join(cmd)}\n"
        "Allowed: see $ARK_DATA_PATH/netns-exec-allowlist.txt"
    )
