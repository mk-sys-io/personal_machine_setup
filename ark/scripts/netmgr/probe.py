"""Temporary in-ns DNS incident logger (log-only; no auto-repair).

Wrapped apps intermittently fail with `getaddrinfo EAI_AGAIN` after long
idle/suspend. The cause was not yet captured live because preserving the
network-stack state required manual commands at the exact moment of the
episode. This probe runs unattended (systemd timer, every 1 min) and, on a
confirmed in-ns DNS failure, preserves a timestamped evidence bundle plus a
journal summary — the probe equivalent of iwlwifi-probe-guard. Each tick
samples the incident domain five times across ~25s plus one control lookup:
failures are intermittent bursts lasting seconds, and the 2026-12-14
episodes showed a single lookup per tick lands in the gaps.

TEMPORARY INSTRUMENTATION: review by 2027-06-13 (backlog entry 021). If no
incident is captured by then, retirement is the default candidate; if an
incident is captured and its cause fixed, retire after one confirmation
cycle. Retirement procedure: docs/recovery/netns-dns-eai-again.md.

Exit contract: 0 when the probe ran (incident detected or not — detection
is data, not command failure); 1 only when the probe itself malfunctions.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TextIO

import opslog

from . import namespace

# Gomplate-templated constants
NETNS_DNS_SECONDARY = "{{ .Env.NETNS_DNS_SECONDARY }}"
ARK_DATA = "{{ .Env.ARK_DATA_PATH }}"

NETNS_NAME = namespace.NETNS_NAME
NETNS_VETH_HOST = namespace.NETNS_VETH_HOST
NETNS_CLIENT = namespace.NETNS_CLIENT
DNS_PRIMARY = namespace.DNS_PRIMARY
DNS_TEST_DOMAIN = namespace.DNS_TEST_DOMAIN

REVIEW_BY = "2027-06-13"
INCIDENT_DOMAIN = "opencode.ai"
RUN_DIR = Path("/run/ark-netns-probe")
STATE_FILE = RUN_DIR / "state"
LOCK_FILE = RUN_DIR / "probe.lock"
INCIDENTS_DIR = Path(ARK_DATA) / "logs" / "incidents"
KEEP_INCIDENTS = 10
PROBE_TIMEOUT_SEC = 15
CONFIRM_DELAY_SEC = 3
# Burst-aware tick (detector v2): failures are intermittent bursts, so one
# lookup per tick is not enough — sample repeatedly across the tick window.
TICK_LOOKUPS = 5
TICK_SPACING_SEC = 5


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "unknown"


def _read_state() -> dict[str, str]:
    state: dict[str, str] = {}
    try:
        for line in STATE_FILE.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep:
                state[key.strip()] = value.strip()
    except OSError:
        pass
    return state


def _write_state(state: dict[str, str]) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text("".join(f"{k}={v}\n" for k, v in sorted(state.items())))
    tmp.rename(STATE_FILE)


def _run(cmd: list[str], timeout: int = 15) -> tuple[int, str, float]:
    start = time.monotonic()
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
        out = (r.stdout + r.stderr).strip()
        return r.returncode, out, time.monotonic() - start
    except subprocess.TimeoutExpired:
        return 124, f"<timeout after {timeout}s>", time.monotonic() - start
    except OSError as e:
        return 127, f"<spawn failed: {e}>", time.monotonic() - start


def _getent_in_ns(domain: str) -> tuple[int, float]:
    rc, _out, elapsed = _run(
        ["ip", "netns", "exec", NETNS_NAME, "getent", "hosts", domain],
        timeout=PROBE_TIMEOUT_SEC,
    )
    return rc, elapsed


def _tick_lookups() -> list[tuple[str, int, float]]:
    """One probe tick: sample the incident domain repeatedly (failures are
    intermittent bursts), then one control lookup of the test domain."""
    results: list[tuple[str, int, float]] = []
    for i in range(TICK_LOOKUPS):
        if i:
            time.sleep(TICK_SPACING_SEC)
        rc, elapsed = _getent_in_ns(INCIDENT_DOMAIN)
        results.append((INCIDENT_DOMAIN, rc, elapsed))
    rc, elapsed = _getent_in_ns(DNS_TEST_DOMAIN)
    results.append((DNS_TEST_DOMAIN, rc, elapsed))
    return results


def _failure_summary(lookups: list[tuple[str, int, float]]) -> str:
    parts: list[str] = []
    for domain in dict.fromkeys(d for d, _rc, _e in lookups):
        mine = [(rc, e) for d, rc, e in lookups if d == domain]
        failed = [f"rc={rc} {e:.1f}s" for rc, e in mine if rc != 0]
        part = f"{domain} {len(failed)}/{len(mine)} failed"
        if failed:
            part += f" ({', '.join(failed)})"
        parts.append(part)
    return ", ".join(parts)


def _ns_exists() -> bool:
    return NETNS_NAME in namespace.netns.listnetns()


def _wifi_device() -> str | None:
    net_dir = Path("/sys/class/net")
    try:
        for dev in sorted(net_dir.iterdir()):
            if (dev / "wireless").is_dir():
                return dev.name
    except OSError:
        pass
    return None


def _section(fh: TextIO, title: str, body: str) -> None:
    fh.write(f"\n== {title}\n{body}\n")


def _cmd_section(
    fh: TextIO,
    title: str,
    cmd: list[str],
    timeout: int = 15,
    keywords: list[str] | None = None,
    tail_lines: int | None = None,
) -> None:
    rc, out, elapsed = _run(cmd, timeout=timeout)
    if keywords:
        wanted = [k.lower() for k in keywords]
        out = "\n".join(
            line for line in out.splitlines() if any(k in line.lower() for k in wanted)
        )
    if tail_lines is not None:
        out = "\n".join(out.splitlines()[-tail_lines:])
    _section(fh, f"{title} (rc={rc}, {elapsed:.2f}s)", out or "<empty>")


def _capture_bundle(
    fh: TextIO,
    reason: str,
    prev_verdict: str,
    *,
    full: bool,
    tick_summary: str = "",
) -> None:
    fh.write(
        f"in-ns DNS incident bundle — reason={reason} prev_verdict={prev_verdict}\n"
    )
    fh.write(f"tick_lookups: {tick_summary or 'n/a'}\n")
    fh.write(f"captured: {datetime.now(timezone.utc).isoformat()}\n")
    fh.write(f"boot_id: {_boot_id()}\n")
    try:
        fh.write(
            f"uptime_sec: {float(Path('/proc/uptime').read_text().split()[0]):.0f}\n"
        )
    except (OSError, ValueError, IndexError):
        fh.write("uptime_sec: unknown\n")

    # DNS triad: in-ns (per-netns resolv.conf) vs host (dnsmasq path).
    for domain in (INCIDENT_DOMAIN, DNS_TEST_DOMAIN):
        _cmd_section(
            fh,
            f"in-ns getent hosts {domain}",
            ["ip", "netns", "exec", NETNS_NAME, "getent", "hosts", domain],
            timeout=PROBE_TIMEOUT_SEC,
        )
    for server in (DNS_PRIMARY, NETNS_DNS_SECONDARY):
        _cmd_section(
            fh,
            f"in-ns dig @{server} {INCIDENT_DOMAIN}",
            [
                "ip",
                "netns",
                "exec",
                NETNS_NAME,
                "dig",
                f"@{server}",
                INCIDENT_DOMAIN,
                "+tries=1",
                "+timeout=2",
                "+noall",
                "+answer",
                "+comments",
            ],
            timeout=10,
        )
    _cmd_section(
        fh, f"host getent hosts {INCIDENT_DOMAIN}", ["getent", "hosts", INCIDENT_DOMAIN]
    )
    _cmd_section(
        fh,
        f"host dig @127.0.0.1 {INCIDENT_DOMAIN}",
        [
            "dig",
            "@127.0.0.1",
            INCIDENT_DOMAIN,
            "+tries=1",
            "+timeout=2",
            "+noall",
            "+answer",
        ],
        timeout=10,
    )

    if not full:
        return

    # Namespace-internal state (this is what goes stale, if anything does).
    for title, args in (
        ("in-ns ip -d addr", ["ip", "-d", "addr"]),
        ("in-ns ip route", ["ip", "route"]),
        ("in-ns ip neigh", ["ip", "neigh", "show"]),
    ):
        _cmd_section(fh, title, ["ip", "netns", "exec", NETNS_NAME, *args])
    _cmd_section(
        fh,
        "in-ns /etc/resolv.conf",
        ["ip", "netns", "exec", NETNS_NAME, "cat", "/etc/resolv.conf"],
    )
    _cmd_section(
        fh,
        "in-ns resolv bind mount",
        ["ip", "netns", "exec", NETNS_NAME, "grep", "resolv", "/proc/self/mountinfo"],
    )

    # Host-side forwarding path.
    _cmd_section(
        fh,
        f"host ip -d link {NETNS_VETH_HOST}",
        ["ip", "-d", "link", "show", NETNS_VETH_HOST],
    )
    _cmd_section(
        fh, f"host ip route get {DNS_PRIMARY}", ["ip", "route", "get", DNS_PRIMARY]
    )
    _cmd_section(
        fh, f"host ip route get {NETNS_CLIENT}", ["ip", "route", "get", NETNS_CLIENT]
    )
    _cmd_section(fh, "host nft list ruleset", ["nft", "list", "ruleset"], timeout=10)
    try:
        ip_forward = Path("/proc/sys/net/ipv4/ip_forward").read_text().strip()
    except OSError:
        ip_forward = "unknown"
    _section(fh, "net.ipv4.ip_forward", ip_forward)
    for name in ("nf_conntrack_count", "nf_conntrack_max"):
        try:
            value = Path(f"/proc/sys/net/netfilter/{name}").read_text().strip()
        except OSError:
            value = "unknown"
        _section(fh, name, value)

    # WiFi / NM state (idle & suspend episodes implicate power management).
    wifi = _wifi_device()
    if wifi:
        _cmd_section(fh, f"iw dev {wifi} link", ["iw", "dev", wifi, "link"])
        _cmd_section(
            fh, f"iw dev {wifi} station dump", ["iw", "dev", wifi, "station", "dump"]
        )
        _cmd_section(
            fh,
            f"iw dev {wifi} get power_save",
            ["iw", "dev", wifi, "get", "power_save"],
        )
    _cmd_section(
        fh,
        "nmcli device status",
        ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"],
    )
    try:
        dev_lines = [
            line
            for line in Path("/proc/net/dev").read_text().splitlines()
            if any(k in line for k in (NETNS_VETH_HOST, wifi or "", "lo:"))
        ]
        _section(fh, "/proc/net/dev (veth/wifi/lo)", "\n".join(dev_lines) or "<empty>")
    except OSError:
        _section(fh, "/proc/net/dev (veth/wifi/lo)", "<unreadable>")

    # Journal context around the episode.
    _cmd_section(
        fh,
        "journal suspend/resume (6h)",
        ["journalctl", "--since", "-6 hours", "--no-pager"],
        timeout=20,
        keywords=["suspend", "resume", "PM:"],
        tail_lines=40,
    )
    for unit in ("NetworkManager", "dnsmasq", "internet-netns", "nftables"):
        _cmd_section(
            fh,
            f"journal -u {unit} (30 min)",
            ["journalctl", "-u", unit, "--since", "-30 min", "--no-pager", "-n", "120"],
            timeout=20,
        )
    _cmd_section(
        fh,
        "journal kernel wifi/pm (boot)",
        ["journalctl", "-b", "-k", "--no-pager", "-n", "300"],
        timeout=20,
        keywords=["suspend", "resume", "wlp", "iwlwifi", "veth", "PM:"],
        tail_lines=60,
    )


def _prune_incidents() -> None:
    try:
        files = sorted(
            INCIDENTS_DIR.glob("ns-*.log"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for stale in files[KEEP_INCIDENTS:]:
        try:
            stale.unlink()
        except OSError:
            pass


def _open_incident(
    reason: str, prev_verdict: str, *, full: bool = True, tick_summary: str = ""
) -> Path:
    INCIDENTS_DIR.mkdir(parents=True, exist_ok=True, mode=0o750)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = INCIDENTS_DIR / f"ns-{stamp}-{os.getpid()}.log"
    with path.open("w") as fh:
        _capture_bundle(fh, reason, prev_verdict, full=full, tick_summary=tick_summary)
    os.chmod(path, 0o640)
    return path


def _append_snapshot(
    incident: Path, reason: str, prev_verdict: str, *, tick_summary: str = ""
) -> None:
    with incident.open("a") as fh:
        fh.write("\n\n--- snapshot ---\n")
        _capture_bundle(fh, reason, prev_verdict, full=True, tick_summary=tick_summary)


def _maybe_warn_review(state: dict[str, str]) -> bool:
    """One journal warning per boot once REVIEW_BY has passed. Returns True
    if the state was mutated (caller persists it)."""
    boot = _boot_id()
    if date.today().isoformat() > REVIEW_BY and state.get("review_warned_boot") != boot:
        opslog.warn(
            f"netns DNS probe is past its review-by date {REVIEW_BY} — "
            "decide extend/retire per docs/backlog/backlog.md entry 021"
        )
        state["review_warned_boot"] = boot
        return True
    return False


def _run_locked(reason: str, force_bundle: bool) -> int:
    state = _read_state()
    dirty = _maybe_warn_review(state)
    prev = state.get("verdict", "unknown")

    if force_bundle:
        path = _open_incident("manual-force", prev)
        _prune_incidents()
        opslog.warn(f"forced in-ns DNS bundle written: {path}")
        if dirty:
            _write_state(state)
        return 0

    if not _ns_exists():
        opslog.info(f"{NETNS_NAME} absent — probe skipped")
        state["verdict"] = "absent"
        _write_state(state)
        return 0

    lookups = _tick_lookups()
    tick_summary = _failure_summary(lookups)
    failed_domains = list(dict.fromkeys(d for d, rc, _e in lookups if rc != 0))
    ok = not failed_domains
    if failed_domains:
        opslog.info(
            f"in-ns DNS suspect burst: {tick_summary} "
            f"— confirming in {CONFIRM_DELAY_SEC}s"
        )
        time.sleep(CONFIRM_DELAY_SEC)
        still_failed = [d for d in failed_domains if _getent_in_ns(d)[0] != 0]
        ok = not still_failed
        if ok:
            opslog.warn(f"in-ns DNS suspect burst cleared on confirm: {tick_summary}")

    if ok:
        if prev == "fail":
            opslog.warn("in-ns DNS probe recovered")
            incident = state.get("incident", "")
            if incident and Path(incident).is_file():
                with Path(incident).open("a") as fh:
                    fh.write("\n\n--- recovery ---\n")
                    _capture_bundle(
                        fh, reason, prev, full=False, tick_summary=tick_summary
                    )
        state["verdict"] = "ok"
        state["incident"] = ""
        _write_state(state)
        return 0

    # Confirmed failure.
    if prev == "fail" and state.get("incident") and Path(state["incident"]).is_file():
        _append_snapshot(
            Path(state["incident"]), reason, prev, tick_summary=tick_summary
        )
        opslog.warn(
            f"in-ns DNS still failing — snapshot appended to {state['incident']}"
        )
    else:
        path = _open_incident(reason, prev, tick_summary=tick_summary)
        _prune_incidents()
        opslog.error(
            f"in-ns DNS incident captured: {path} "
            "(see docs/recovery/netns-dns-eai-again.md)"
        )
        state["incident"] = str(path)
    state["verdict"] = "fail"
    _write_state(state)
    return 0


def main(reason: str = "timer", force_bundle: bool = False) -> int:
    """Run one probe cycle. See module docstring for the exit contract."""
    try:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                opslog.info("probe skipped: another instance holds the lock")
                return 0
            return _run_locked(reason, force_bundle)
        finally:
            os.close(lock_fd)
    except Exception as e:  # noqa: BLE001 — systemd unit must log, not crash-loop
        opslog.error(f"in-ns DNS probe malfunctioned: {e!r}")
        return 1
