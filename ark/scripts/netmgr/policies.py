from __future__ import annotations

import json
from pathlib import Path

import opslog

# Gomplate-templated constants
ARK_DATA = "{{ .Env.ARK_DATA_PATH }}"

# Bookmark-only: rendered into ManagedBookmarks in every mode, but absent
# from locked/ DNS lists on purpose — resolves only unrestricted (via
# /etc/hosts), dead in focused/locked. Never move into base.txt/session.txt,
# or dns._build_allowlist would open it in locked DNS.
HEADWIND_BOOKMARK: dict[str, str] = {
    "name": "Headwind MDM",
    "url": "https://{{ .Env.MDM_DOMAIN }}",
}

# Data-driven browser registry — adding/removing a browser = one dict entry.
# `source_template` is the staged template under ARK_DATA_PATH (deployed by
# lib/61-ark-policy.py). Brave/Chrome are Chromium-family: same profile layout,
# cleanup files, and bookmarks format — only the paths differ, so entries are
# built by `_chromium_browser`. `live_policy` is derived from `etc_dir`
# (Chromium convention: <etc_dir>/policies/managed/policy.json).
# `managed_bookmarks` controls whether bookmarks are generated for the browser.
# `bookmarks_format` is how they're written: "separate" (Chromium -> a
# bookmarks.json next to the policy).
# `profile_dir`/`cache_dir` are HOME-relative base dirs used by
# `cask.lib.wipe_user_traces`; `profile_glob` is the profile subdir pattern
# (Chromium uses a fixed "Default").
# `cleanup_files` are the per-profile data files `wipe_user_traces` removes
# (cache dir is wiped wholesale; only the history files are listed —
# cookies and login data are retained so sessions and saved
# passwords survive enable).


def _chromium_browser(
    *,
    template: str,
    etc_dir: str,
    config_dir: str,
    cache_dir: str,
) -> dict[str, object]:
    """Build a Chromium-family registry entry (Brave/Chrome/Edge share the
    profile layout, cleanup files, and bookmarks format)."""
    return {
        "live_policy": f"{etc_dir}/policies/managed/policy.json",
        "source_template": f"{ARK_DATA}/{template}",
        "fix_permissions_path": etc_dir,
        "managed_bookmarks": True,
        "bookmarks_format": "separate",
        "profile_dir": config_dir,
        "cache_dir": cache_dir,
        "profile_glob": "Default",
        "cleanup_files": [
            "History",
            "History-journal",
        ],
    }


BROWSERS: dict[str, dict[str, object]] = {
    "brave": _chromium_browser(
        template="brave-policy.json.template",
        etc_dir="/etc/brave",
        config_dir=".config/BraveSoftware/Brave-Browser",
        cache_dir=".cache/BraveSoftware/Brave-Browser",
    ),
    "chrome": _chromium_browser(
        template="chrome-policy.json.template",
        etc_dir="/etc/opt/chrome",
        config_dir=".config/google-chrome",
        cache_dir=".cache/google-chrome",
    ),
}


def deploy() -> None:
    """Deploy browser policy templates and managed bookmarks."""
    _deploy_templates()
    _fix_permissions()
    _generate_bookmarks()
    opslog.info("browser policies deployed")


# Policy targets for integrity verification — derived from the registry.
POLICY_TARGETS = [(name, str(b["live_policy"])) for name, b in BROWSERS.items()]


def verify() -> list[str]:
    """Return names of missing/corrupted policy files (empty = all valid)."""
    broken: list[str] = []
    for name, path in POLICY_TARGETS:
        try:
            json.loads(Path(path).read_text())
        except (OSError, json.JSONDecodeError):
            broken.append(name)
    return broken


def deploy_if_needed() -> None:
    """Verify policy presence; redeploy if missing/corrupted; fail-closed if
    the redeploy does not restore every target.

    Browser policies are static infra (not mode-dependent), so mode
    transitions should not redeploy them unconditionally. This gatekeeper
    redeploys only when a target is missing/corrupted, and raises if the
    redeploy leaves any target broken (deploy() silently skips missing source
    templates, so a second verify is required to avoid an infinite loop).
    """
    broken = verify()
    if not broken:
        return
    opslog.warn(
        "browser policies missing/corrupted: %s — redeploying",
        ", ".join(broken),
    )
    deploy()
    still_broken = verify()
    if still_broken:
        raise RuntimeError(
            "browser policies still broken after redeploy: " + ", ".join(still_broken)
        )


def render_templates(mode: str | None = None) -> dict[Path, str]:
    """Return {live_policy_path: template_content} for existing templates.

    Pure render: reads source templates, writes nothing, chmods nothing.
    `mode` is accepted for dry-run interface parity; browser policies are
    static (not mode-dependent), so it does not affect the output.
    Missing source templates are skipped with a warning, preserving the
    prior `_deploy_templates` behavior.
    """
    rendered: dict[Path, str] = {}
    for name, browser in BROWSERS.items():
        src = Path(str(browser["source_template"]))
        if not src.is_file():
            opslog.warn("policy template not found for %s: %s; skipping", name, src)
            continue
        rendered[Path(str(browser["live_policy"]))] = src.read_text()
    return rendered


def write_templates(rendered: dict[Path, str]) -> None:
    """Write rendered templates atomically (0644), in render order."""
    for dst, content in rendered.items():
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(".tmp")
        tmp.write_text(content)
        tmp.rename(dst)
        dst.chmod(0o644)
        opslog.debug("deployed %s -> %s", dst.name, dst)


def _deploy_templates() -> None:
    write_templates(render_templates())


def render_chromium_bookmarks() -> dict[Path, str]:
    """Return {bookmarks.json_path: content} for Chromium-family browsers.

    Pure render: reads locked/base.txt + locked/session.txt, plus the
    static HEADWIND_BOOKMARK (deduped by URL), writes nothing, chmods
    nothing. Content is exactly what the prior `_write_chromium_bookmarks`
    wrote (`json.dumps(..., indent=4) + "\\n"`). Browsers without
    `managed_bookmarks` are skipped; missing source files contribute no
    bookmarks.
    """
    locked_dir = Path(ARK_DATA) / "domains" / "locked"
    bookmarks: list[dict[str, str]] = []
    for src_name in ("base.txt", "session.txt"):
        src = locked_dir / src_name
        if not src.is_file():
            continue
        for line in src.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            domain = line.lstrip("*.")
            if not domain:
                continue
            name = domain.split(".")[0].capitalize()
            bookmarks.append({"name": name, "url": f"https://{domain}"})

    if all(entry["url"] != HEADWIND_BOOKMARK["url"] for entry in bookmarks):
        bookmarks.append(dict(HEADWIND_BOOKMARK))

    rendered: dict[Path, str] = {}
    for _name, browser in BROWSERS.items():
        if not browser.get("managed_bookmarks"):
            continue
        dest = Path(str(browser["live_policy"])).parent / "bookmarks.json"
        rendered[dest] = json.dumps({"ManagedBookmarks": bookmarks}, indent=4) + "\n"
    return rendered


def write_chromium_bookmarks(rendered: dict[Path, str]) -> None:
    """Write rendered Chromium bookmarks atomically (0644), in render order."""
    for dest, content in rendered.items():
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(content)
        tmp.rename(dest)
        dest.chmod(0o644)
        opslog.debug("bookmarks deployed to %s", dest)


def _generate_bookmarks() -> None:
    """Generate managed bookmarks from locked/base.txt + locked/session.txt.

    Cross-mode dependency: bookmarks are generated from locked-mode files
    in ALL modes (focused + locked). These files are the productive site
    lists that define what the user CAN access. HEADWIND_BOOKMARK is the
    one exception: bookmark-only, intentionally unresolvable outside
    unrestricted.
    """
    write_chromium_bookmarks(render_chromium_bookmarks())


def _fix_permissions() -> None:
    """Normalize modes on the /etc policy trees (recursive 755/644)."""
    for _name, browser in BROWSERS.items():
        base = Path(str(browser["fix_permissions_path"]))
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            p.chmod(0o755 if p.is_dir() else 0o644)
