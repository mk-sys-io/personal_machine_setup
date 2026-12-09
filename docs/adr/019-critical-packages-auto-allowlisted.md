# Critical packages are auto-allowlisted, not hand-linked

- Status: Accepted (2026-12-09) · Supersedes: none · Source: policy schema 3 migration

## Decision

`etc/mdm/policy/policy.json` schema 3 splits the allowlist: `apps` (24 entries) holds non-critical user apps; `critical` (23 entries) is a required non-empty list of `{pkg, name, show_icon[, note]}` infrastructure packages. `lib/67-mdm-provision.py` `_desired_apps` unions both sets, synthesizing each `critical` entry as `kind: keep_system`, `action: 1`. Invariants: `apps ∩ critical = ∅`, `(apps ∪ critical) ∩ blocked = ∅`; `com.hmdm.launcher` ∈ `critical` and `BASELINE_LINKS`. Desired allowlist: 47.

## Why

Critical packages (SystemUI, telephony, the agent itself) must stay linked or the agent default-denies them; hand-maintaining them inside `apps` invited omission.

Rejected: per-app `critical: true` bool — two lifecycles in one list; top-level string array beside `apps` — loses name/icon metadata; home in `debloat.json` — that file owns removal, not allowlisting; separate `critical.json` — splits atomicity, second loader; unified registry — over-engineering.

Revisit only if: a critical package needs an `action` other than 1, or `critical` grows per-package policy beyond name/icon.

## Consequences

Good: one union builds the 47-entry allowlist; validators in `66`, `67`, `ark/preflight.py`, and `tools/debloat.py` fail closed on schema skew, empty/duplicate `critical`, disjointness violations.

Bad (accepted cost): name/icon errors are cosmetic-only; policy `critical` vs debloat's refusal list needs disambiguation. Worst failure: old `67` + new `policy.json` unlinks 19 critical links — never deploy the JSON without `lib/67`.

## Addendum (2026-12-09): Google Files allowlisted; Google PermissionController blocked

`com.google.android.apps.nbu.files` (Google Files, user-installed via Play Store) joined `apps` as `kind: whitelist` (24 → 25 entries), and its `etc/mdm/policy/debloat.json` entry flipped from tier 1/batch 1 `uninstall-user0` to tier 3 `keep`. `com.google.android.permissioncontroller` (Google) moved from `critical` to `blocked` (23 → 22 entries): it hosts the permission/role/default-apps UI, and with role defaults already set and verified (`dumpsys role`), the agent default-deny now locks that UI on-device. The package stays installed (only unlinked/denied); `adb cmd role` via system_server (package `android`) is unaffected. Its AOSP twin `com.android.permissioncontroller` stays in `critical` (not separately installed on this device). Desired allowlist stays 47 by coincidence (+1/−1) — verify by package, not by count.

Revisit if: a build resolves role intents to the AOSP twin instead of the Google variant, or on-device permission prompts are needed again. Recovery: restore the Google entry to `critical` and re-run `python3 lib/67-mdm-provision.py --enroll`.

## Addendum (2026-12-09, TEST): XOS Launcher moved from `apps` to `blocked`

`com.transsion.XOSLauncher` (OEM stock launcher; HOME role holder/vendor default per `profile/manifest.json:51`, but resolved HOME is the agent's persistent HOME `com.hmdm.launcher/.ui.MainActivity`) moved from `apps` (`keep_system`, `action` 1, `show_icon: false`) to `blocked` (`apps` 25 → 24 entries; `blocked` 4 → 5; desired allowlist 47 → 46). No `etc/mdm/policy/debloat.json` change: it stays tier 3 `keep` — blocked means unlinked/agent-denied only, package stays installed at `/system_ext/app/XLauncher/XLauncher.apk`. The `blocked` entry carries no `reason` (by operator choice); agent default-deny after `python3 lib/67-mdm-provision.py --enroll` is expected to intercept any return to the OEM launcher (HOME fallback/race).

TEST — revisit after manual on-phone test. Keep only if: device never lands usable on the XOS desktop, no no-launcher dead end/loop if the agent exits, and adb channel/calls/SMS unaffected. If the agent process itself is dead, enforcement is unknown — treat a clean device-side result as the evidence. Recovery: restore the original `apps` entry (`keep_system`, `action` 1, `show_icon: false`) and re-run `python3 lib/67-mdm-provision.py --enroll` + `--verify`.
