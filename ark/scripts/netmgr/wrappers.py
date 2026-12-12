"""Namespace exec ergonomics — the only place the shim pattern code lives.

Owns everything between the data-driven allowlist and the user's PATH: reading,
parsing, and validating grants (the single allowlist semantics — namespace.py
delegates to `command_permitted` and keeps only grant editing/exec dispatch),
resolving binary names deterministically, rendering thin shims, and deploying
shims to /usr/local/bin. Thin shims are non-privileged ergonomics — the
allowlist is the gate.

Gomplate-templated: the constants are quoted so the raw source stays valid
Python (parity with the netmgr module pattern).
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .guards import require_unrestricted

# Gomplate-templated constants
NETNS_EXEC_ALLOWLIST = "{{ .Env.ARK_DATA_PATH }}/netns-exec-allowlist.txt"
USERNAME = "{{ .Env.USERNAME }}"

SHIM_DIR = "/usr/local/bin"
INET_NAME = "inet"
INET_SHIM = '#!/usr/bin/env bash\nexec /usr/local/bin/netmgr namespace run "$@"\n'
THIN_SHIM_SHEBANG = "#!/usr/bin/env bash"
THIN_SHIM_MARKER = "# netmgr thin shim"
CANONICAL_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


class WrapperError(Exception):
    """Raised when shim generation fails."""


@dataclass(frozen=True)
class Grant:
    """A single allowlist entry.

    `path` is the raw token as stored; `realpath` is it resolved;
    `missing` is True when the resolved binary no longer exists on disk.
    """

    path: str
    realpath: str
    missing: bool


@dataclass(frozen=True)
class DeployPlan:
    """Pure projection of `deploy()` (no writes, no privilege gate).

    `shims_to_write` maps shim name -> rendered body, grants in allowlist
    order then `inet` last (the `deploy()` write order). `stale_shims`
    are on-disk thin-shim names no grant backs, sorted. `missing_targets`
    are realpaths of grants whose target binary no longer exists, in
    allowlist order; like the prior `deploy()`, they are still rendered.
    """

    shims_to_write: dict[str, str]
    stale_shims: tuple[str, ...]
    missing_targets: tuple[str, ...]


# ── Grant reading ─────────────────────────────────────────────────────────────
#
# Single allowlist semantics for every consumer. Read tiers are deliberate:
# tolerant readers (list/status/edit) treat a missing file as empty, while the
# strict tier (command validation, enable gate) fails closed naming the fix.
# Parsing rules (skip blanks/comments, exactly one path token, unconditional
# realpath) live only in parse_allowlist() so sites cannot drift.


def parse_allowlist(text: str, source: str) -> list[Grant]:
    """Parse allowlist `text` from `source` into Grant objects (strict)."""
    grants: list[Grant] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 1:
            raise WrapperError(
                f"invalid allowlist line in {source}: {line!r} (expected a single path)"
            )
        path = parts[0]
        realpath = os.path.realpath(path)
        grants.append(
            Grant(
                path=path,
                realpath=realpath,
                missing=not os.path.exists(realpath),
            )
        )
    return grants


def load_grants(path: str | None = None, *, missing_ok: bool = True) -> list[Grant]:
    """Load grants from `path` (default: the deployed allowlist).

    Missing/unreadable file: empty list when `missing_ok`, else WrapperError
    naming the redeploy fix. Invalid lines raise via `parse_allowlist`.
    """
    if path is None:
        path = NETNS_EXEC_ALLOWLIST
    try:
        text = Path(path).read_text()
    except OSError:
        if missing_ok:
            return []
        raise WrapperError(
            f"allowlist missing or unreadable: {path} — fix: ./install.py --only 60,61"
        ) from None
    return parse_allowlist(text, path)


def read_grants() -> list[Grant]:
    """Parse the deployed allowlist (`path` lines) into Grant objects.

    Tolerant tier: a missing deployed file reads as no grants.
    """
    return load_grants()


def read_allowlist_lines(path: str | None = None) -> list[str]:
    """Raw deployed allowlist lines for editing; empty list when absent."""
    if path is None:
        path = NETNS_EXEC_ALLOWLIST
    try:
        with open(path) as f:
            return f.readlines()
    except OSError:
        return []


def command_permitted(argv0: str, path: str | None = None) -> bool:
    """Whether `argv0` matches a grant in the strict-tier allowlist at `path`.

    Both sides are realpath-normalized unconditionally. Missing/unreadable or
    invalid allowlist raises WrapperError (fail closed, never a match).
    """
    resolved = os.path.realpath(argv0)
    return any(g.realpath == resolved for g in load_grants(path, missing_ok=False))


# ── Binary resolution ─────────────────────────────────────────────────────────


def resolve_binary(name_or_path: str) -> str:
    """Resolve a binary NAME or full path to its realpath.

    NAME is resolved via `shutil.which` against a fixed canonical PATH — the
    first match is the binary that actually runs. Full paths are validated and
    realpath'd. Rejects unresolvable or non-executable results.
    """
    if "/" in name_or_path:
        real = os.path.realpath(name_or_path)
    else:
        found = shutil.which(name_or_path, path=CANONICAL_PATH)
        if not found:
            raise WrapperError(
                f"binary not found on canonical PATH: {name_or_path}\n"
                f"  PATH: {CANONICAL_PATH}"
            )
        real = os.path.realpath(found)
    if not os.path.isfile(real):
        raise WrapperError(f"not a file: {real}")
    if not os.access(real, os.X_OK):
        raise WrapperError(f"not executable: {real}")
    return real


# ── Rendering ─────────────────────────────────────────────────────────────────


def render_thin(realpath: str) -> str:
    """Thin shim: route the app through inet into the namespace.

    Exit codes pass through verbatim; there is no raw re-run fallback.
    """
    return (
        "#!/usr/bin/env bash\n"
        "# netmgr thin shim\n"
        f'exec /usr/local/bin/inet {shlex.quote(realpath)} "$@"\n'
    )


def validate_shim(text: str) -> None:
    """Pre-write check: `bash -n` on a temp copy of a rendered shim.

    Raises CalledProcessError on syntax failure; the temp file is always
    unlinked (never relies on stdin).
    """
    fd, tmp_name = tempfile.mkstemp(prefix="netmgr-shim-", suffix=".sh")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        subprocess.run(
            ["bash", "-n", str(tmp)], check=True, capture_output=True, text=True
        )
    finally:
        tmp.unlink(missing_ok=True)


# ── Deploy ────────────────────────────────────────────────────────────────────


def plan_deploy() -> DeployPlan:
    """Pure projection of `deploy()`: grants vs on-disk shims.

    Reads grants and scans SHIM_DIR only — writes nothing, chmods
    nothing, and does not call `require_unrestricted()`. Reports the
    shims that would be written (grants in allowlist order, then inet),
    the stale shims that would be removed, and missing target binaries.
    """
    grants = read_grants()
    shims_to_write: dict[str, str] = {}
    current: set[str] = set()
    missing_targets: list[str] = []
    for g in grants:
        name = os.path.basename(g.realpath)
        current.add(name)
        shims_to_write[name] = render_thin(g.realpath)
        if g.missing:
            missing_targets.append(g.realpath)
    shims_to_write[INET_NAME] = INET_SHIM
    return DeployPlan(
        shims_to_write=shims_to_write,
        stale_shims=tuple(sorted(_stale_shim_names(current))),
        missing_targets=tuple(missing_targets),
    )


def deploy() -> None:
    """Rebuild thin shims + inet, drop stale shims.

    Gated on unrestricted mode (blocked in focused/locked) and root-only:
    writes into /usr/local/bin. Writes nothing privileged — add/remove
    remain gated in namespace.py.
    """
    require_unrestricted()
    if os.geteuid() != 0:
        raise WrapperError("deploy requires root")
    plan = plan_deploy()
    for body in plan.shims_to_write.values():
        validate_shim(body)
    for name, body in plan.shims_to_write.items():
        _write_shim(name, body)
    _remove_stale_shims(set(plan.shims_to_write))


def _write_shim(name: str, body: str) -> None:
    path = Path(SHIM_DIR) / name
    path.write_text(body)
    os.chmod(path, 0o755)
    os.chown(path, 0, 0)


def _stale_shim_names(current: set[str]) -> set[str]:
    """Names of on-disk thin shims no longer backed by a thin grant."""
    shim_dir = Path(SHIM_DIR)
    try:
        entries = list(shim_dir.iterdir())
    except OSError:
        return set()
    stale: set[str] = set()
    for entry in entries:
        if not entry.is_file():
            continue
        if entry.name == INET_NAME or entry.name in current:
            continue
        if _is_our_thin_shim(entry):
            stale.add(entry.name)
    return stale


def _remove_stale_shims(current: set[str]) -> None:
    """Remove generated shims no longer backed by a thin grant."""
    shim_dir = Path(SHIM_DIR)
    for name in _stale_shim_names(current):
        (shim_dir / name).unlink()


def _is_our_thin_shim(path: Path) -> bool:
    """True when the file's head matches our generated thin-shim shape.

    Matches the current marker (line 2 = `# netmgr thin shim`).
    """
    try:
        with path.open() as f:
            first = f.readline().rstrip("\n")
            second = f.readline().rstrip("\n")
    except (OSError, UnicodeDecodeError):
        return False
    return first == THIN_SHIM_SHEBANG and (second.startswith(THIN_SHIM_MARKER))
