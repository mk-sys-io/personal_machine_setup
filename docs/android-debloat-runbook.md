# Android D0 debloat runbook (Phase D0)

Operator procedure. Run it by hand with the phone attached; an agent must not execute `apply`, `promote`, or `set-default-sms`.

## Contents

- [Invariants](#invariants)
- [Command semantics (read this before trusting `check`/`verify`)](#command-semantics-read-this-before-trusting-checkverify)
- [Preconditions](#preconditions)
- [Batch table](#batch-table)
- [Per-batch procedure](#per-batch-procedure)
- [Feature checkpoints](#feature-checkpoints)
- [Tier-2 promotion](#tier-2-promotion)
- [Final enrollment (after D0)](#final-enrollment-after-d0)
- [Recovery](#recovery)
- [Troubleshooting](#troubleshooting)
- [Risk notes](#risk-notes)

Self-contained. Does not depend on the gitignored planning tree. Applies only to fingerprint `Infinix/X689-GL/Infinix-X689:11/RP1A.200720.011/230416V653:user/release-keys`.

## Invariants

- Allowlist only: nothing removed unless listed in `etc/mdm/policy/debloat.json`.
- `etc/mdm/policy/policy.json` `blocked` lists packages that must never be allowlisted. It is a repo-side deny list, not a Headwind blacklist. `python3 lib/67-mdm-provision.py --enroll`, when policy sync is approved, unlinks those packages. Blocking does not prevent Play Store reinstall; `etc/mdm/policy/debloat.json` handles removal.
- The agent default-denies every app not in the desired allowlist — `apps ∪ critical` (46 entries at schema 3): omitted apps are denied, not merely unlisted.
- Policy `critical` (schema 3, 22 entries) is protected **and** allowlisted: each entry is infrastructure that must stay linked (`keep_system`, `action` 1) so the agent never denies it, and debloat refuses it. Disambiguation: debloat's own "critical" refusal list is a different concept from the policy `critical` field — `tools/debloat.py` now derives its refusal set from `policy.json` `critical[].pkg` through the shared loader and fails closed if that field is missing or invalid; role holders and device admins are refused independently. (`debloat.json` itself has no `critical` field.) Deliberate exception: `com.google.android.permissioncontroller` (Google) is in `blocked`, not `critical` — it hosts the permission/role/default-apps UI, now locked down (see its `blocked` reason in `policy.json`); its AOSP twin `com.android.permissioncontroller` stays critical.
- Critical denylist refused unconditionally (SystemUI, Settings, PackageInstaller, `com.android.permissioncontroller` (AOSP), telephony/IMS/RIL, Bluetooth, NFC, keychain, shell, external storage, MTP, managed provisioning, current home/IME/dialer/SMS handler, any device admin). The Google permission controller is deliberately absent from this refusal list: it stays installed and is only blocked agent-side via `blocked`.
- Tier 3 never acted on. Tier 2 disable-first, promote only after a clean reboot.
- `no_safe_boot` is set → no safe mode; a boot wedge costs a factory reset + re-enroll. May be cleared by a factory reset — re-check after OOBE.
- Do not touch `no_safe_boot`, OTA (`com.transsion.systemupdate`), Play (`com.android.vending`), LocalSend (`org.localsend.localsend_app`), Denet (`pro.denet.storage`), `com.google.android.ims`, `com.scorpio.securitycom`.
- **Pre-enrollment mode:** debloat runs before HMDM enrollment. The HMDM agent/console is absent, so Tier 3 keeps (HMDM seed apps, LocalSend, Denet) may be missing; `debloat check` ignores Tier-3 presence. Post-enrollment batches require agent green.

## Command semantics (read this before trusting `check`/`verify`)

- `debloat check` — **pre-flight safety gate**: fingerprint match, manifest schema, critical/denylist intersection, runtime device-admin intersection, role refusals, batch structure, single IME. Package presence: Tier 1 absence is advisory (WARN) — already removed or absent from this ROM variant. Tier 2 absence is a hard error — disable-first requires the package to exist (debloat.py validate).
- `debloat verify` — **post-state gate**: Tier 1 absent, Tier 2 present+disabled, refused roles held, single IME. This is the command that confirms apps from a batch were actually removed. `verify --batch N` scopes to one batch; `verify` (no arg) covers all.
- `debloat apply` is **idempotent**: entries already in the target state are skipped (`skip`) and logged in `applied.tsv` (nothing to undo; there is no restore script). Re-running a batch converges state.
- `verify`'s Tier 2 rule accepts disabled **or** already uninstalled (absent). This cycle defers `promote`, so Tier 2 stays present+disabled. `promote` does not break `verify`.

## Preconditions

1. `adb devices -l` shows one device. If empty but USB enumerates, run `adb kill-server && adb start-server`, re-seat cable, unlock phone.
2. Phone unlocked, battery adequate.
3. Pre-enrollment mode accepted: agent may be absent; verify ADB device + fingerprint instead. (Post-enrollment batches require agent green.)
4. `debloat set-default-sms com.truecaller --user 0 --yes` exits 0; `adb shell dumpsys role` shows `SMS` holder `com.truecaller`, not Google Messages.
5. `debloat check` exits 0 (fingerprint + role + manifest validation).
6. `debloat plan` exits 0 and prints one line per Tier 1 + Tier 2 entry, each tagged `[batch N]`.

## Batch table

| batch | focus |
|---|---|
| 0 | canary (YouTube) |
| 1 | all Tier 1 except canary and Chrome (66) |
| 2 | all Tier 2, disable-first (29) |
| 3 | Chrome (alone, last) |

Per-batch package lists: `debloat plan --batch N`.

## Per-batch procedure

1. `debloat plan --batch N` — review the list.
2. `debloat apply --batch N --yes` (or interactive) — executes one batch, logs to `applied.tsv`.
3. `debloat verify --batch N` — tier 1 absent, tier 2 disabled, roles unchanged.
4. Manual checks: calls, SMS, fingerprint unlock, screenshot, Settings, camera as applicable. (Post-enrollment batches also require agent green in console.)
5. Only then proceed to the next batch.

No mandatory reboot between batches — reboot and re-check calls/SMS after batch 1 if anything looks off.

On failure: `debloat apply` stops at the first failing package and prints the manual restore command for it.

## Feature checkpoints

- After `com.fpsensor.fpSensorExtensionSvc2` (batch 2): verify fingerprint unlock.
- After `com.transsion.screencapture` (batch 2): verify hardware screenshot.
- After `com.transsion.ossettingsext` (batch 2): verify Settings opens.
- After gallery removal (batch 1): verify camera still works.
- Throughout: calls + SMS.

## Tier-2 promotion

Deferred during this end-to-end reorder test. Tier 2 stays disabled (accepted D0 end state). If ever run, only after a clean reboot following batch 2:

```text
debloat promote --batch 2 --confirm-clean-reboot --yes
```

Promotes disabled Tier-2 entries to `pm uninstall --user <N>` (default 0).

## Final enrollment (after D0)

1. `python3 lib/66-mdm-baseline.py --verify` (exit 0) — baseline gate before any device step.
2. `python3 lib/67-mdm-provision.py --enroll` (owner confirms prompts; poll gate green ≤120s). Prerequisites as needed: `--ensure-channel` (exit 0; both forwards green) and `--ensure-device` (exit 0; admin password only if prompted). This syncs `policy.json` to the server configuration before the later device-owner gates / device-owner handoff (earlier phone-side steps — APK staging, channel setup/apply, and init-payload acquisition — precede the sync).
3. Ark deploy: `./install.py --only 60,61`.
4. `ark enable`.
5. `python3 lib/67-mdm-provision.py --verify` (exit 0) + `debloat check`/`verify` (exit 0).
6. Console proof: device last-sync fresh; managed launcher pinned; removed whitelisted apps stay absent.

If a policy-sync step fails, establish whether it stopped before or after writes (`_apply_links` / restrictions PUT) before deciding on rollback — a failure at the read-only `_catalog` GET needs none. Once the fix passes acceptance verification, re-run step 1 (expect 0), then step 2 as `python3 lib/67-mdm-provision.py --enroll` (prompts for admin login and password). If the device row or cached QR key has since been removed, run `--ensure-device` first. A failure after writes must not be assumed read-only.

**Never deploy `policy.json` alone.** An old `lib/67` reads only `apps` (schema 2) and will unlink the 19 critical links that entered `critical` at schema 3. Deploy `policy.json` and `lib/67-mdm-provision.py` together, in the order above.

## Recovery

The runner keeps no restore script and has no `rollback` subcommand. Revert by hand:

1. Tier 1: `adb shell cmd package install-existing --user 0 <pkg>` (restores from the system partition).
2. Tier 2: `adb shell pm enable --user 0 <pkg>`.
3. `applied.tsv` records what changed.
4. Last resort: factory reset → re-enroll (Path A, rehearsed 2026-11-16). ADB stays on (D13).

Policy-critical recovery:

- **Schema skew** (old `67` + new `policy.json`, or a validator rejecting `critical`): stop. Do not re-run enrollment with mismatched code. Deploy matching `lib/67-mdm-provision.py` + `policy.json` together, re-run `python3 lib/66-mdm-baseline.py --verify`, then `python3 lib/67-mdm-provision.py --enroll` (fix-forward) to relink.
- **Critical package unlinked** (agent denies a `critical` package, e.g. after a partial sync): re-link it in the Headwind console, or fix-forward with `python3 lib/67-mdm-provision.py --enroll` to restore the full 46-entry desired allowlist; then confirm console proof (step 6 above). A partial sync leaves some links missing — do not assume the sync was atomic.

## Troubleshooting

- `DELETE_FAILED_OWNER_BLOCKED` / `DELETE_FAILED_DEVICE_POLICY_MANAGER`: DO is blocking; stop and reassess.
- adb flapping (USB enumerated, `adb devices` empty): `adb kill-server && adb start-server`, re-seat cable, unlock phone.
- `pm uninstall --help` returns `Error: Unknown option: --help` on this build; use `pm help`.
- `cmd package install-existing` is present (AOSP 8.0+); manual restore viable (the runner has no rollback subcommand).
- YouTube restore restores the `/product` base, not the `/data` update.
- `com.google.android.ims` is Carrier Services/RCS, already disabled; never touch.

## Risk notes

- Launcher Settings-block / 3-minute permissive-window interaction unverified.
- Vendor internals (`hamal`, `nephilim`, `tabe`, `permissionprotect`, `overlaysuw`, `ossettingsext`, `antitheft`) have no public docs; behaviour after removal unknown.
