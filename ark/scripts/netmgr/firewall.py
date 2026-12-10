from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

import opslog

from ._util import run

# Gomplate-templated constants
ARK_DATA = "{{ .Env.ARK_DATA_PATH }}"
NFTABLES_CONF = "{{ .Env.NFTABLES_CONF_PATH }}"
NFTABLES_SERVICE = "{{ .Env.NFTABLES_SERVICE }}"
DNSMASQ_SERVICE = "{{ .Env.DNSMASQ_SERVICE }}"
DNS_HEALTH_DELAY = int("{{ .Env.DNS_HEALTH_DELAY }}")


def apply(mode: str) -> None:
    """Deploy nftables template for mode, restart, health-check dnsmasq."""
    validate_source(_template_source(mode))
    _deploy_template(mode)
    _restart()
    _check_dns_health()
    opslog.info("nftables applied for %s mode", mode)


def _template_source(mode: str) -> Path:
    if mode == "unrestricted":
        return Path(ARK_DATA) / "nftables.conf.base"
    return Path(ARK_DATA) / "nftables.conf.restricted"


def validate_source(src: Path) -> None:
    """Pre-deploy check: `nft -c -f` on the template source for a mode.

    Validates the source _deploy_template would deploy (not the deployed
    conf). The templates contain no nft `include` statements, so the source
    can be checked in place without a rendered copy. Raises
    CalledProcessError (via run) on failure; apply() then aborts before
    writing anything.
    """
    run(["nft", "-c", "-f", str(src)], check=True)


def validate_mode(mode: str) -> None:
    """Pre-deploy check: `nft -c -f` on the template source for a mode."""
    validate_source(_template_source(mode))


def _deploy_template(mode: str) -> None:
    src = _template_source(mode)
    dest = Path(NFTABLES_CONF)
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(src.read_text())
    tmp.rename(dest)
    dest.chmod(0o644)
    opslog.debug("deployed %s -> %s", src.name, dest)


def _restart() -> None:
    run(["systemctl", "restart", NFTABLES_SERVICE])


def _check_dns_health() -> None:
    """Post-deploy: verify dnsmasq is reachable on 127.0.0.1:53."""
    # Function-level import to avoid circular dependency: dns → health → dns
    from .health import check_dnsmasq_alive

    time.sleep(DNS_HEALTH_DELAY)
    if check_dnsmasq_alive():
        return

    opslog.warn("dnsmasq unreachable after nftables apply, restarting")
    run(["systemctl", "restart", DNSMASQ_SERVICE])
    time.sleep(DNS_HEALTH_DELAY)

    if not check_dnsmasq_alive():
        raise RuntimeError("DNS resolver (dnsmasq) is not responding")


def validate(mode: str) -> list[str]:
    """Real pre-deploy validation: nft -c -f on the deployed config
    + dnsmasq --test on the generated DNS config. Returns error strings (empty
    on success). Consumed by the CLI `validate` command."""
    errors: list[str] = []
    try:
        run(["nft", "-c", "-f", NFTABLES_CONF], check=True)
    except Exception as e:  # noqa: BLE001 — surface all failure modes
        errors.append(f"nftables validation failed: {e}")
    from .dns import _build_config
    from .guards import PrereqError, check_allowlist_nonempty

    rendered = _build_config(mode)
    # Write a test copy so we don't clobber the live config with an invalid one
    fd, test_conf_name = tempfile.mkstemp(suffix=".conf")
    test_conf = Path(test_conf_name)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(rendered)
        try:
            run(["dnsmasq", "--test", "--conf-file=" + str(test_conf)], check=True)
        except Exception as e:  # noqa: BLE001
            errors.append(f"dnsmasq --test failed: {e}")
    finally:
        test_conf.unlink(missing_ok=True)
    try:
        check_allowlist_nonempty()
    except PrereqError:
        errors.append("allowlist is empty — locked mode would block everything")
    return errors
