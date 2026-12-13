"""netmgr — network management for ark.

Full typer CLI. ``main()`` lives here so both ``netmgr.py`` (standalone
shim) and ``__main__.py`` (``python -m netmgr``) can import it. Blocklist
commands are flattened to top-level — ``netmgr generate`` not
``netmgr blocklist generate``.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from typing import Annotated

import typer
from ark.lock import MutationLocked, held

from . import allowlist, firewall, guards, namespace, probe, system, wrappers
from . import health as health_mod
from .dns import configure as configure_dns
from .firewall import apply as apply_firewall
from .policies import deploy as deploy_policies
from .policies import deploy_if_needed

# NB: gomplate renders this file at deploy time — never write a literal
# double-brace template sequence here; it is parsed, not printed.
NETMGR_VERSION = "1.0.0"

# Privilege lives in per-command examples, never in summaries: root-only
# commands carry `Example: sudo netmgr ...` in their docstring. Do not add
# "(sudo)" to a summary — a marker on some rows implies its absence means
# "runs as you", which is false for the 26 other root-requiring commands.
app = typer.Typer(
    help="Network management for ark",
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    epilog=(
        "Settings are baked at deploy time from the ark config; "
        "netmgr has no per-command configuration flags. "
        "Commands that need root show a sudo example in their own --help."
    ),
)
ns_app = typer.Typer(help="Network namespace management")
sys_app = typer.Typer(help="System DNS configuration")
al_app = typer.Typer(help="Allowlist management (read any mode, edit unrestricted)")
eg_app = typer.Typer(help="Namespace exec-grant management (edit unrestricted)")
src_app = typer.Typer(help="Source management (unrestricted only)")
ex_app = typer.Typer(help="Wildcard exception management (edit unrestricted)")
app.add_typer(ns_app, name="namespace")
app.add_typer(sys_app, name="system")
app.add_typer(al_app, name="allowlist")
app.add_typer(eg_app, name="exec-grant")
app.add_typer(src_app, name="sources")
app.add_typer(ex_app, name="exempt")


@app.command()
def configure(
    mode: Annotated[str, typer.Argument()],
) -> None:
    """Configure DNS + firewall + policies.

    Example: sudo netmgr configure locked
    """
    guards.require_root()
    with held("configure"):
        guards.require_root()
        configure_dns(mode)
        apply_firewall(mode)
        deploy_if_needed()


@app.command()
def generate() -> None:
    """Generate blocklist from all sources.

    Example: sudo netmgr generate
    """
    guards.require_root()
    with held("generate"):
        guards.require_root()
        from .blocklist import generate as _generate

        _generate()


@app.command()
def download(
    urls: Annotated[list[str], typer.Argument()],
    name: Annotated[str | None, typer.Option("--name", "-n")] = None,
) -> None:
    """Download upstream blocklist(s).

    Example: sudo netmgr download https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts
    """
    guards.require_root()
    with held("download"):
        guards.require_root()
        from .blocklist import download as _download

        _download(urls=urls, name=name)


@app.command()
def add(
    domains: Annotated[
        list[str] | None, typer.Argument(help="Domain(s) to add (or use --file)")
    ] = None,
    group: Annotated[
        str | None,
        typer.Option("--group", "-g", help="Target group (existing or new)"),
    ] = None,
    file: Annotated[
        str | None, typer.Option("--file", help="Bulk import domains from a file")
    ] = None,
    yes: Annotated[bool, typer.Option("-y", "--yes")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Add domain(s) to custom blocklist (unrestricted only).

    Example: sudo netmgr add example.com
    """
    if not sys.stdin.isatty() and not yes and not dry_run:
        _require_tty("No terminal: pass --yes")
    guards.require_unrestricted()
    guards.require_root()
    from .blocklist import add as _add

    with held("blocklist add"):
        guards.require_unrestricted()
        guards.require_root()
        _add(domains=domains or [], group=group, file=file, yes=yes, dry_run=dry_run)


def _require_target(domain: str | None, group: str | None) -> None:
    """Validate a domain or --group was provided; gate edit to unrestricted."""
    if domain is None and group is None:
        raise guards.UsageError("Provide a domain or --group")
    guards.require_unrestricted()
    guards.require_root()


def _require_tty(message: str, *, hint: str = "--yes") -> None:
    """Usage refusal for a non-TTY caller; raises guards.UsageError (exit 2)."""
    raise guards.UsageError(f"{message} (re-run: {shlex.join(sys.argv)} {hint})")


@app.command()
def block(
    domain: Annotated[str | None, typer.Argument(help="Domain to block")] = None,
    group: Annotated[
        str | None, typer.Option("--group", "-g", help="Group name")
    ] = None,
    yes: Annotated[bool, typer.Option("-y", "--yes")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Uncomment a domain/group + remove from exclude -> blocked.

    Example: sudo netmgr block example.com
    """
    _require_target(domain, group)
    if not sys.stdin.isatty() and not yes and not dry_run:
        _require_tty("No terminal: pass --yes")
    from .blocklist import block as _block

    with held("blocklist block"):
        guards.require_unrestricted()
        guards.require_root()
        _block(domain=domain, group=group, yes=yes, dry_run=dry_run)


@app.command()
def unblock(
    domain: Annotated[str | None, typer.Argument(help="Domain to unblock")] = None,
    group: Annotated[
        str | None, typer.Option("--group", "-g", help="Group name")
    ] = None,
    yes: Annotated[bool, typer.Option("-y", "--yes")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Comment out a domain/group + add to exclude -> allowed.

    Example: sudo netmgr unblock example.com
    """
    _require_target(domain, group)
    if not sys.stdin.isatty() and not yes and not dry_run:
        _require_tty("No terminal: pass --yes")
    from .blocklist import unblock as _unblock

    with held("blocklist unblock"):
        guards.require_unrestricted()
        guards.require_root()
        _unblock(domain=domain, group=group, yes=yes, dry_run=dry_run)


@app.command()
def remove(
    domain: Annotated[str | None, typer.Argument(help="Domain to remove")] = None,
    group: Annotated[
        str | None, typer.Option("--group", "-g", help="Group name")
    ] = None,
    yes: Annotated[bool, typer.Option("-y", "--yes")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Delete a domain/group from custom + add to exclude.

    Example: sudo netmgr remove example.com
    """
    _require_target(domain, group)
    if not sys.stdin.isatty() and not yes and not dry_run:
        _require_tty("No terminal: pass --yes")
    from .blocklist import remove as _remove

    with held("blocklist remove"):
        guards.require_unrestricted()
        guards.require_root()
        _remove(domain=domain, group=group, yes=yes, dry_run=dry_run)


@app.command()
def lookup(
    domain: Annotated[str, typer.Argument(help="Domain to look up")],
) -> None:
    """Show blocked/exempt status for a domain (exemption wins).

    Example: netmgr lookup example.com
    """
    from .blocklist import lookup as _lookup

    _lookup(domain=domain)


@app.command()
def search(
    pattern: Annotated[str, typer.Argument()],
) -> None:
    """Search all blocklists by regex.

    Example: netmgr search tracker
    """
    from .blocklist import search as _search

    _search(pattern=pattern)


@app.command()
def purge(
    targets: Annotated[
        list[str] | None,
        typer.Argument(help="Source ID prefix(es) or printed position(s) to purge"),
    ] = None,
    all_domains: Annotated[bool, typer.Option("--all")] = False,
    yes: Annotated[bool, typer.Option("-y", "--yes")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Remove downloaded blocklist(s).

    Example: sudo netmgr purge --all --yes
    """
    if not sys.stdin.isatty():
        if not (targets or all_domains):
            need_yes = not dry_run and not yes
            message = "No terminal: pass targets or --all"
            hint = "--all"
            if need_yes:
                message += " and --yes"
                hint += " --yes"
            _require_tty(message, hint=hint)

        if not dry_run and not yes:
            _require_tty("No terminal: pass --yes")

    guards.require_unrestricted()
    guards.require_root()
    from .blocklist import purge as _purge

    with held("blocklist purge"):
        guards.require_unrestricted()
        guards.require_root()
        _purge(all_domains=all_domains, targets=targets, yes=yes, dry_run=dry_run)


@app.command()
def stats() -> None:
    """Show domain counts per file.

    Example: sudo netmgr stats
    """
    guards.require_root()

    from .blocklist import stats as _stats

    _stats()


@app.command()
def verify() -> None:
    """Verify blocklist file integrity.

    Example: netmgr verify
    """
    from .blocklist import verify as _verify

    _verify()


# -- sources subcommands (edit unrestricted only) -----------------------------


@src_app.command("list")
def src_list() -> None:
    """List all sources from sources.json.

    Example: netmgr sources list
    """
    import opslog

    from .blocklist.manage import load_sources

    sources = load_sources()
    if not sources:
        opslog.data("No sources configured.")
        return

    opslog.data(
        "  {:<6} {:<40} {:<30} {:>10}".format("TYPE", "ID", "CATEGORIES", "STATUS")
    )
    opslog.data("  " + "-" * 90)
    for src in sources:
        stype = str(src.get("type", "user"))
        sid = str(src.get("id", ""))
        cats_raw = src.get("categories", [])
        cats = ", ".join(cats_raw) if isinstance(cats_raw, list) and cats_raw else "-"
        enabled = "ENABLED" if src.get("enabled") else "DISABLED"
        opslog.data(f"  [{stype:<4}] {sid:<40} {cats:<30} {enabled:>10}")


@src_app.command("add")
def src_add(
    url: Annotated[str, typer.Argument(help="URL of the upstream blocklist")],
    categories: Annotated[
        str | None,
        typer.Option(
            "--categories", help="Comma-separated categories (skips the prompt)"
        ),
    ] = None,
) -> None:
    """Add a new source URL (interactive category prompt).

    Example: sudo netmgr sources add https://blocklistproject.github.io/Lists/porn.txt --categories porn
    """
    import opslog

    from .blocklist.download import _extract_source_id
    from .blocklist.manage import load_sources, save_sources

    if not sys.stdin.isatty() and categories is None:
        _require_tty("No terminal: pass --categories", hint="--categories=NAMES")

    guards.require_unrestricted()
    guards.require_root()

    with held("sources add"):
        guards.require_unrestricted()
        guards.require_root()
        sources = load_sources()

        # Check for duplicate URL
        normalized = url.strip().rstrip("/")
        for src in sources:
            if str(src.get("url", "")).rstrip("/") == normalized:
                opslog.info("Source already exists: %s", src.get("id"))
                return

        # Extract ID from URL
        source_id = _extract_source_id(url)

        if categories is None:
            # Prompt for categories
            opslog.info("Enter categories (comma-separated, e.g. ads,malware,porn):")
            print("  > ", end="", file=sys.stderr)
            try:
                cats_input = input().strip()
            except EOFError:
                raise guards.UsageError(
                    "No categories given (pass --categories)"
                ) from None
        else:
            cats_input = categories.strip()
        cats = [c.strip().lower() for c in cats_input.split(",") if c.strip()]

        new_source = {
            "id": source_id,
            "url": url,
            "categories": cats,
            "type": "user",
            "enabled": True,
        }

        sources.append(new_source)
        save_sources(sources)
        opslog.info("Added source: %s (%s)", source_id, url)
        opslog.info("  Run 'netmgr sources update' to download.")


def _set_source(source_id: str, *, enabled: bool) -> None:
    """Set a source's enabled flag; no write when already in that state."""
    import opslog

    from .blocklist.manage import load_sources, save_sources
    from .errors import BlocklistError

    sources = load_sources()
    for src in sources:
        if src.get("id") == source_id:
            if bool(src.get("enabled", False)) == enabled:
                opslog.info(
                    "Source already %s: %s",
                    "enabled" if enabled else "disabled",
                    source_id,
                )
                return
            src["enabled"] = enabled
            save_sources(sources)
            opslog.info(
                "Source %s: %s", "enabled" if enabled else "disabled", source_id
            )
            return
    raise BlocklistError(f"Source not found: {source_id}")


@src_app.command("enable")
def src_enable(
    source_id: Annotated[str, typer.Argument(help="Source ID")],
) -> None:
    """Enable a source.

    Example: sudo netmgr sources enable stevenblack-base
    """
    guards.require_unrestricted()
    guards.require_root()

    with held("sources enable"):
        guards.require_unrestricted()
        guards.require_root()
        _set_source(source_id, enabled=True)


@src_app.command("disable")
def src_disable(
    source_id: Annotated[str, typer.Argument(help="Source ID")],
) -> None:
    """Disable a source.

    Example: sudo netmgr sources disable stevenblack-base
    """
    guards.require_unrestricted()
    guards.require_root()

    with held("sources disable"):
        guards.require_unrestricted()
        guards.require_root()
        _set_source(source_id, enabled=False)


@src_app.command("update")
def src_update() -> None:
    """Re-download all enabled sources and regenerate blocklist.

    Example: sudo netmgr sources update
    """
    from .blocklist import download as _download
    from .blocklist import generate as _generate

    guards.require_unrestricted()
    guards.require_root()

    with held("sources update"):
        guards.require_unrestricted()
        guards.require_root()
        _download()
        _generate()


@src_app.command("download")
def src_download() -> None:
    """Download all enabled sources without regenerating the blocklist.

    Example: sudo netmgr sources download
    """
    from .blocklist import download as _download

    guards.require_unrestricted()
    guards.require_root()

    with held("sources download"):
        guards.require_unrestricted()
        guards.require_root()
        _download()


# -- exempt subcommands (edit unrestricted; list any mode) --------------------


@ex_app.command("add")
def ex_add(
    domain: Annotated[str, typer.Argument(help="Domain to exempt")],
    yes: Annotated[bool, typer.Option("-y", "--yes")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Add a wildcard exception (server=/domain/#).

    Example: sudo netmgr exempt add example.com
    """
    if not sys.stdin.isatty() and not yes and not dry_run:
        _require_tty("No terminal: pass --yes")
    guards.require_unrestricted()
    guards.require_root()
    from .blocklist import exempt_add as _exempt_add

    with held("exempt add"):
        guards.require_unrestricted()
        guards.require_root()
        _exempt_add(domain=domain, yes=yes, dry_run=dry_run)


@ex_app.command("remove")
def ex_remove(
    domain: Annotated[str, typer.Argument(help="Domain to un-exempt")],
    yes: Annotated[bool, typer.Option("-y", "--yes")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Remove a wildcard exception.

    Example: sudo netmgr exempt remove example.com
    """
    if not sys.stdin.isatty() and not yes and not dry_run:
        _require_tty("No terminal: pass --yes")
    guards.require_unrestricted()
    guards.require_root()
    from .blocklist import exempt_remove as _exempt_remove

    with held("exempt remove"):
        guards.require_unrestricted()
        guards.require_root()
        _exempt_remove(domain=domain, yes=yes, dry_run=dry_run)


@ex_app.command("list")
def ex_list() -> None:
    """Show each exemption + the parent wildcard it overrides.

    Example: netmgr exempt list
    """
    from .blocklist import exempt_list as _exempt_list

    _exempt_list()


def _version_callback(value: bool | None) -> None:
    """Eager ``--version``: print + exit before any other callback work."""
    if value:
        typer.echo(f"netmgr {NETMGR_VERSION}")
        raise typer.Exit()


def _log_path() -> str:
    """Root runs log under the data dir; unprivileged runs under XDG state.

    Root must never open a log in a directory the user can rewrite. The repo
    copy of the data dir still holds the deploy placeholder, so a dev run
    falls back to the user path instead of a literal placeholder tree.
    """
    if os.geteuid() == 0 and os.path.isdir(guards.ARK_DATA):
        return os.path.join(guards.ARK_DATA, "logs", "netmgr.log")
    state_home = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state"
    )
    return os.path.join(state_home, "logs", "netmgr.log")


@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = None,
) -> None:
    """Network management for ark."""
    import opslog

    level = "DEBUG" if verbose else "INFO"
    if ctx.invoked_subcommand in (None, "logs"):
        if ctx.invoked_subcommand is None:
            typer.echo(ctx.get_help())
        return
    opslog.configure(
        "netmgr",
        file=_log_path(),
        terminal_level=level,
    )


# ── namespace subcommands ──────────────────────────────────────────────────────


@ns_app.command("start")
def ns_start() -> None:
    """Create namespace + veth + routing.

    Example: sudo netmgr namespace start
    """
    guards.require_root()
    with held("namespace start"):
        guards.require_root()
        namespace.start()


@ns_app.command("stop")
def ns_stop() -> None:
    """Destroy namespace.

    Example: sudo netmgr namespace stop
    """
    guards.require_root()
    with held("namespace stop"):
        guards.require_root()
        namespace.stop()


@ns_app.command("status")
def ns_status() -> None:
    """Show namespace status.

    Example: netmgr namespace status
    """
    typer.echo(json.dumps(namespace.status(), indent=2))


@ns_app.command("probe")
def ns_probe(
    reason: Annotated[
        str,
        typer.Option(
            "--reason",
            help="Trigger label recorded in the bundle header (timer/manual)",
        ),
    ] = "manual",
    force_bundle: Annotated[
        bool,
        typer.Option(
            "--force-bundle",
            help="Write an incident bundle regardless of the probe verdict",
        ),
    ] = False,
) -> None:
    """Probe in-ns DNS; capture an evidence bundle on confirmed failure.

    Temporary instrumentation — review by 2027-06-13 (backlog 021).
    Exit 0 when the probe ran (incident or not); 1 only on malfunction.

    Example: sudo netmgr namespace probe --force-bundle
    """
    guards.require_root()
    raise typer.Exit(probe.main(reason=reason, force_bundle=force_bundle))


@ns_app.command(
    "exec",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "allow_interspersed_args": False,
    },
)
def ns_exec(ctx: typer.Context) -> None:
    """Run command in namespace.

    Example: sudo netmgr namespace exec opencode

    Options after COMMAND go to it unchanged; `-h/--help` before COMMAND shows
    this help.
    """
    raise typer.Exit(namespace.exec_cmd(list(ctx.args)))


@ns_app.command(
    "run",
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "allow_interspersed_args": False,
    },
)
def ns_run(
    ctx: typer.Context,
    list_grants: Annotated[
        bool, typer.Option("--list", help="Show grants table")
    ] = False,
    status: Annotated[bool, typer.Option("--status")] = False,
) -> None:
    """Run a command in the correct network context for the current mode.

    Example: netmgr namespace run opencode
    """
    raise typer.Exit(
        namespace.run_cmd(list(ctx.args), show_list=list_grants, show_status=status)
    )


# ── exec-grant subcommands (edit unrestricted; deploy/list any mode) ─────────


@eg_app.command("add")
def eg_add(
    binary: Annotated[str, typer.Argument(help="Binary name or path to grant")],
) -> None:
    """Grant a binary in the namespace allowlist.

    Example: sudo netmgr exec-grant add opencode
    """
    namespace.add_grant(binary)


@eg_app.command("remove")
def eg_remove(
    binary: Annotated[str, typer.Argument(help="Binary name or path to revoke")],
) -> None:
    """Revoke a binary grant from the namespace allowlist.

    Example: sudo netmgr exec-grant remove opencode
    """
    namespace.remove_grant(binary)


@eg_app.command("deploy")
def eg_deploy() -> None:
    """Rebuild thin shims + inet.

    Example: sudo netmgr exec-grant deploy
    """
    guards.require_root()
    with held("exec-grant deploy"):
        guards.require_root()
        wrappers.deploy()


@eg_app.command("list")
def eg_list() -> None:
    """Show the grants table.

    Example: netmgr exec-grant list
    """
    namespace.list_grants()


# ── system subcommands ─────────────────────────────────────────────────────────


@sys_app.command("setup-dns")
def sys_setup_dns() -> None:
    """Configure NM dns=none + resolv.conf.

    Example: sudo netmgr system setup-dns
    """
    guards.require_root()
    with held("system setup-dns"):
        guards.require_root()
        system.setup_dns()


@sys_app.command("setup-podman-dns")
def sys_setup_podman_dns() -> None:
    """Configure container DNS.

    Example: sudo netmgr system setup-podman-dns
    """
    guards.require_root()
    with held("system setup-podman-dns"):
        guards.require_root()
        system.setup_podman_dns()


# ── allowlist subcommands (read any mode; edit gated to unrestricted) ─────────


@al_app.command("list")
def al_list(
    section: Annotated[str | None, typer.Option("--section", "-s")] = None,
) -> None:
    """List allowlist domains with per-section headers.

    Example: sudo netmgr allowlist list
    """
    guards.require_root()
    allowlist.list_sections(section)


@al_app.command("search")
def al_search(
    pattern: Annotated[str, typer.Argument()],
) -> None:
    """Search allowlist domains.

    Example: sudo netmgr allowlist search example.com
    """
    guards.require_root()
    allowlist.search(pattern)


@al_app.command("add")
def al_add(
    section: Annotated[str, typer.Argument(help="Section (infra/base/session)")],
    domains: Annotated[list[str], typer.Argument(help="Domain(s) to add")],
) -> None:
    """Add domain(s) to an allowlist section.

    Example: sudo netmgr allowlist add session example.com
    """
    guards.require_unrestricted()
    guards.require_root()

    with held("allowlist add"):
        guards.require_unrestricted()
        guards.require_root()
        allowlist.add(section, domains)


@al_app.command("remove")
def al_remove(
    section: Annotated[str, typer.Argument(help="Section (infra/base/session)")],
    domains: Annotated[list[str], typer.Argument(help="Domain(s) to remove")],
) -> None:
    """Remove domain(s) from an allowlist section.

    Example: sudo netmgr allowlist remove session example.com
    """
    guards.require_unrestricted()
    guards.require_root()

    with held("allowlist remove"):
        guards.require_unrestricted()
        guards.require_root()
        allowlist.remove(section, domains)


@al_app.command("clear-session")
def al_clear_session(
    yes: Annotated[bool, typer.Option("-y", "--yes")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Clear the session allowlist.

    Example: sudo netmgr allowlist clear-session
    """
    if not sys.stdin.isatty() and not yes and not dry_run:
        _require_tty("No terminal: pass --yes")
    guards.require_unrestricted()
    guards.require_root()
    with held("allowlist clear-session"):
        guards.require_unrestricted()
        guards.require_root()
        allowlist.clear_session(yes=yes, dry_run=dry_run)


# ── standalone commands ────────────────────────────────────────────────────────


@app.command()
def check() -> None:
    """Verify network prerequisites.

    Example: netmgr check
    """
    try:
        guards.check_prereqs()
        guards.check_ark_data_dir()
        guards.check_scripts()
        guards.check_blocklist_dnsmasq()
        typer.echo("All prerequisites met")
    except (guards.NetworkError, guards.PrereqError) as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(code=1) from None


@app.command("health")
def health_cmd(
    mode: Annotated[str | None, typer.Argument()] = None,
) -> None:
    """Run post-apply health checks.

    Example: sudo netmgr health
    """
    guards.require_root()

    results = health_mod.check_all(mode)
    health_mod.report(results)
    failed = [k for k, v in results.items() if not v]
    if failed:
        raise typer.Exit(code=1)


@app.command("status")
def status() -> None:
    """Show current network state.

    Example: sudo netmgr status
    """
    import opslog
    from mode import read

    guards.require_root()

    opslog.data(f"Mode: {read()}")
    opslog.data(
        "dnsmasq: {{ .Env.DNSMASQ_LISTEN_ADDR }}:{{ .Env.DNSMASQ_LISTEN_PORT }}"
    )
    c = allowlist.counts()
    opslog.data("Allowlist:")
    for name in ("infra", "base", "session"):
        opslog.data(f"  {name}: {c[name]}")
    opslog.data(f"  total: {sum(c.values())}")

    from .blocklist import blocklist_counts as _counts

    b = _counts()
    opslog.data("Blocklist:")
    opslog.data(f"  custom: {b['custom']:,} domains")
    opslog.data(f"  upstream: {b['upstream']:,} domains ({b['sources']} sources)")
    opslog.data(f"  exemptions: {b['exemptions']:,} domains (server=/domain/#)")
    opslog.data(f"  generated: {b['generated']:,} domains")


@app.command()
def logs() -> None:
    """Print this privilege level's netmgr log.

    Example: netmgr logs        (user log)
             sudo netmgr logs   (root log)
    """
    path = _log_path()
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        typer.echo(f"error: no netmgr log at {path}", err=True)
        raise typer.Exit(1) from None
    except PermissionError:
        typer.echo(
            f"error: cannot read {path}; re-run: sudo {shlex.join(sys.argv)}",
            err=True,
        )
        raise typer.Exit(1) from None
    typer.echo(f"# {path}", err=True)
    typer.echo(text, nl=False)


@app.command("validate")
def validate(
    mode: Annotated[str, typer.Argument()],
) -> None:
    """Validate rendered config files without applying.

    Runs nft -c -f + dnsmasq --test on a rendered copy + allowlist check.

    Example: netmgr validate unrestricted
    """
    errors = firewall.validate(mode)
    if errors:
        for err in errors:
            typer.echo(f"error: {err}", err=True)
        raise typer.Exit(code=1)
    typer.echo("Config valid")


@app.command("deploy-policies")
def deploy_policies_cmd() -> None:
    """Deploy browser policies (61-ark-policy.py deploy_browser_policies target).

    Example: sudo netmgr deploy-policies
    """
    guards.require_root()
    with held("deploy-policies"):
        guards.require_root()
        deploy_policies()


def main() -> None:
    """CLI entry point — runs the typer app."""
    from .errors import BlocklistError

    try:
        app()
    except MutationLocked as e:
        typer.echo(f"error: {e}", err=True)
        raise SystemExit(1) from None
    except guards.UsageError as e:
        typer.echo(f"error: {e}", err=True)
        raise SystemExit(2) from None
    except (
        guards.PrereqError,
        guards.NetworkError,
        allowlist.AllowlistError,
        namespace.NamespaceError,
        wrappers.WrapperError,
        BlocklistError,
    ) as e:
        typer.echo(f"error: {e}", err=True)
        raise SystemExit(1) from None
