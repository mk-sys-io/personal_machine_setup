"""Upstream blocklist download for the blocklist subpackage.

Downloads from sources.json into focused/upstream/{source_id}.txt.
Supports hosts, plain-domain, and ABP input formats.
"""

from __future__ import annotations

import glob
import gzip
import hashlib
import io
import json
import os
import re
import time
import zipfile
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import opslog

from ..errors import BlocklistError
from ._config import (
    DOWNLOAD_TIMEOUT,
    FETCH_TOTAL_TIMEOUT,
    SOURCES_FILE,
    UPSTREAM_DIR,
    USER_AGENT,
    _valid_domain,
    ensure_upstream_dir,
)


def normalize_url(url: str) -> str:
    """Normalize a URL for deduplication comparison."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    if netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]
    elif netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    return f"{scheme}://{netloc}{path}"


def extract_zip(raw_bytes: bytes) -> str:
    """Extract hosts/domain file content from a ZIP archive."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        for name in zf.namelist():
            lower = name.lower()
            if (
                lower.endswith((".txt", ".hosts", ".conf"))
                or "host" in lower
                or "domain" in lower
            ):
                return zf.read(name).decode("utf-8", errors="replace")
        return zf.read(zf.namelist()[0]).decode("utf-8", errors="replace")


def _extract_source_id(url: str) -> str:
    """Extract a human-readable ID from a URL, fallback to sha256 hash.

    Examples:
        https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts
        -> stevenblack-hosts

        https://blocklistproject.github.io/Lists/porn.txt
        -> blocklistproject-porn
    """
    parsed = urlparse(url)
    path_parts = [p for p in parsed.path.strip("/").split("/") if p]

    if not path_parts:
        return hashlib.sha256(url.encode()).hexdigest()[:12]

    # Drop trailing common filenames
    if path_parts[-1] in (
        "hosts",
        "domains.txt",
        "domains",
        "blocklist.txt",
        "blocklist",
    ):
        path_parts = path_parts[:-1]

    if path_parts:
        # Use last two meaningful parts: owner/repo
        slug = "-".join(path_parts[-2:]).lower()
        # Sanitize: keep only alphanumeric and hyphens
        slug = re.sub(r"[^a-z0-9\-]", "", slug)
        if slug:
            return slug

    return hashlib.sha256(url.encode()).hexdigest()[:12]


_ABP_RE = re.compile(r"^\|\|([a-zA-Z0-9._\-]+)\^?$")
_HOSTS_RE = re.compile(r"^0\.0\.0\.0\s+([a-zA-Z0-9._\-]+)$")


def _parse_line(line: str) -> str | None:
    """Parse a single line from hosts, plain-domain, or ABP format.

    Returns the domain string or None if the line is not a valid domain entry.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith("!") or stripped.startswith("#"):
        return None

    # ABP format: ||domain.com^
    m = _ABP_RE.match(stripped)
    if m:
        candidate = m.group(1).lower()
        if _valid_domain(candidate):
            return candidate
        return None

    # Hosts format: 0.0.0.0 domain.com
    m = _HOSTS_RE.match(stripped)
    if m:
        candidate = m.group(1).lower()
        if _valid_domain(candidate):
            return candidate
        return None

    # Plain domain: domain.com
    candidate = stripped.split()[0].lower().strip(".")
    if _valid_domain(candidate):
        return candidate

    return None


def _parse_content(content: str) -> list[str]:
    """Parse full file content, returning list of unique domains."""
    domains: list[str] = []
    seen: set[str] = set()
    for line in content.splitlines():
        domain = _parse_line(line)
        if domain and domain not in seen:
            seen.add(domain)
            domains.append(domain)
    return domains


def _has_usable_cache(filepath: str) -> bool:
    """True when a previous upstream file can stand in for a failed fetch.

    Exists, is a regular file, is non-empty, and contains at least one
    valid domain line (the _save_domains format). Checked at failure
    time: a failed fetch never writes the file, so what is checked is
    exactly the copy that would be kept.
    """
    try:
        if not os.path.isfile(filepath) or os.path.getsize(filepath) == 0:
            return False
        with open(filepath) as f:
            return any(_parse_line(line) is not None for line in f)
    except OSError:
        return False


def _load_sources() -> list[dict[str, object]]:
    """Load sources.json."""
    if not os.path.isfile(SOURCES_FILE):
        raise BlocklistError(
            f"{SOURCES_FILE} not found\n"
            "  Create etc/ark/domains/focused/sources.json with default sources"
        )
    with open(SOURCES_FILE) as f:
        data = json.load(f)
    return data.get("sources", [])


def download(urls: list[str] | None = None, *, name: str | None = None) -> None:
    """Download upstream blocklist(s).

    If urls is provided, downloads those specific URLs (legacy mode).
    Otherwise reads from sources.json and downloads all enabled sources.

    Downloads always refresh existing files (upstream lists change daily);
    a failed fetch keeps the previous file. A source whose fetch fails (or
    yields no domains) is a failure only when no usable previous file
    exists (_has_usable_cache); with one, the old copy is kept and the
    source is reported as a warning when the run ends. This is a
    deliberate exception
    to the repo's idempotent deploy model: install.py runs infrequently, so
    every run re-pulls the latest data (see deploy_blocklist in
    lib/61-ark-policy.py). Upstream files for sources no longer enabled in
    sources.json are pruned so they stop being merged.
    """
    ensure_upstream_dir()

    if urls:
        # Legacy single-URL mode (used by netmgr download <url>)
        for url in urls:
            _download_single_url(url, name=name)
        return

    # sources.json mode
    sources = _load_sources()
    changed = False
    # (source_id, reason, had_usable_cache_at_failure_time)
    failed: list[tuple[str, str, bool]] = []

    for src in sources:
        if not src.get("enabled", False):
            continue
        url = str(src.get("url", ""))
        if not url:
            continue
        source_id = str(src.get("id", _extract_source_id(url)))
        filepath = os.path.join(UPSTREAM_DIR, f"{source_id}.txt")

        opslog.info("Downloading: %s (%s)", source_id, url)
        content = _fetch_url(url)
        if content is None:
            failed.append((source_id, "fetch failed", _has_usable_cache(filepath)))
            continue

        domains = _parse_content(content)
        if not domains:
            opslog.error("No domains found in %s -- not a valid blocklist", url)
            failed.append((source_id, "no domains", _has_usable_cache(filepath)))
            continue

        _save_domains(filepath, domains)
        changed = True
        opslog.info("  Saved: %s.txt (%d domains)", source_id, len(domains))

    # Prune upstream files no longer referenced by enabled sources so
    # generate() (which globs upstream/*.txt) never merges delisted sources.
    # Skipped when any source failed: a transient failure must not delete a
    # previously downloaded file.
    if not failed:
        enabled_ids = {
            str(src.get("id", _extract_source_id(str(src.get("url", "")))))
            for src in sources
            if src.get("enabled", False) and str(src.get("url", ""))
        }
        for stale in glob.glob(os.path.join(UPSTREAM_DIR, "*.txt")):
            if os.path.splitext(os.path.basename(stale))[0] not in enabled_ids:
                os.remove(stale)
                opslog.info("Pruned stale source: %s", os.path.basename(stale))

    cached_ids = [sid for sid, _reason, cached in failed if cached]
    uncached_ids = [sid for sid, _reason, cached in failed if not cached]
    if cached_ids:
        opslog.warn(
            "Keeping previous cached copies for %d source(s): %s",
            len(cached_ids),
            ", ".join(cached_ids),
        )
    if uncached_ids:
        raise BlocklistError(
            f"{len(uncached_ids)} source(s) failed with no cached copy: "
            + ", ".join(uncached_ids)
        )

    if changed:
        opslog.info("Download complete. Run 'netmgr generate' to rebuild blocklist.")


def _download_single_url(url: str, *, name: str | None = None) -> None:
    """Download a single URL and save to upstream/.

    Always refreshes the file; a failed fetch keeps the previous one.
    """
    ensure_upstream_dir()

    source_id = name if name else _extract_source_id(url)
    filepath = os.path.join(UPSTREAM_DIR, f"{source_id}.txt")

    opslog.info("Downloading: %s (%s)", source_id, url)
    content = _fetch_url(url)
    if content is None:
        raise BlocklistError(f"download failed: {url}")

    domains = _parse_content(content)
    if not domains:
        opslog.error("No domains found in %s -- not a valid blocklist", url)
        raise BlocklistError(f"no domains found in {url}")

    _save_domains(filepath, domains)
    opslog.info("  Saved: %s.txt (%d domains)", source_id, len(domains))


def _fetch_url(url: str) -> str | None:
    """Fetch URL content, handling gzip/ZIP. Returns None on failure.

    urlopen's timeout is per-socket-operation, not per-transfer: a
    slow-drip server that sends a byte within every timeout window can
    stream for unbounded wall time (2026-10-21: one source held
    `sources download` for 12+ minutes). FETCH_TOTAL_TIMEOUT is a hard
    wall-clock budget checked between read1() calls (each read1 is at
    most one recv, itself bounded by DOWNLOAD_TIMEOUT). On breach or
    any failure: keep the previous upstream file (caller fail-soft).
    """
    try:
        req: Request = Request(url, headers={"User-Agent": USER_AGENT})
        deadline = time.monotonic() + FETCH_TOTAL_TIMEOUT
        with urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp:
            if resp.status != 200:
                opslog.error("Failed to download %s: HTTP %s", url, resp.status)
                return None
            chunks: list[bytes] = []
            while True:
                if time.monotonic() >= deadline:
                    opslog.error(
                        "Failed to download %s: exceeded total budget of %ds",
                        url,
                        FETCH_TOTAL_TIMEOUT,
                    )
                    return None
                chunk: bytes = resp.read1(65536)
                if not chunk:
                    break
                chunks.append(chunk)
            raw_content: bytes = b"".join(chunks)
    except Exception as e:
        opslog.error("Failed to download %s: %s", url, e)
        return None

    if raw_content[:2] == b"PK":
        opslog.info("  ZIP detected, extracting...")
        try:
            return extract_zip(raw_content)
        except zipfile.BadZipFile:
            opslog.error("Failed to extract %s: corrupt ZIP archive", url)
            return None
    elif raw_content[:2] == b"\x1f\x8b":
        opslog.info("  Gzip detected, decompressing...")
        try:
            return gzip.decompress(raw_content).decode("utf-8", errors="replace")
        except Exception as e:
            opslog.error("Failed to decompress %s: %s", url, e)
            return None

    return raw_content.decode("utf-8", errors="replace")


def _save_domains(filepath: str, domains: list[str]) -> None:
    """Write domain list to file atomically (tmp file + rename)."""
    tmp = filepath + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(domains) + "\n")
    os.replace(tmp, filepath)
    checksum = hashlib.sha256(filepath.encode()).hexdigest()
    opslog.debug("  sha256:%s", checksum[:16])
