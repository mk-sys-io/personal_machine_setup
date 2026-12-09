# Headwind MDM architecture

High-level architecture for a human operator and an agent. The laptop runs the
Headwind MDM server locally; the phone runs the official Headwind agent as
device owner and reaches the server over USB. Citations name a file and a
symbol or section, not line numbers. Secret values, passwords, tokens, and
hash values are never reproduced here — only the key names and custody paths
that hold them. Claims the tracked sources do not prove are marked
`UNVERIFIED`.

## Contents

- [1. Scope and edition](#1-scope-and-edition)
- [2. Topology](#2-topology)
- [3. Components](#3-components)
- [4. Install and lifecycle](#4-install-and-lifecycle)
- [5. Enrollment and channel](#5-enrollment-and-channel)
- [6. Policy model](#6-policy-model)
- [7. Credentials and boundaries](#7-credentials-and-boundaries)
- [8. Known limits](#8-known-limits)
- [9. Source map](#9-source-map)

## 1. Scope and edition

- In scope: the free Community, self-hosted on-premise deployment on the
  laptop, using the pinned server WAR `hmdm-7.04.1-os.war`
  (`lib/63-mdm-server.py`, constants `WAR_NAME` and `BUNDLE_URL`).
- Out of scope for this architecture: Headwind Enterprise, Headwind Cloud or
  any hosted edition, and paid plugins. This is a scope decision for this
  deployment, not a vendor capability claim.
- `UNVERIFIED`: the licensing terms behind the `-os` WAR name and any vendor
  edition matrix. The tracked module sources pin the WAR filename but do not
  themselves prove Community licensing. Treat an edition matrix as licensing
  guidance only, not as proof of what this WAR can do; capability claims must
  come from the server and module behaviour cited below.

## 2. Topology

```text
Phone                                    Laptop server
+--------------------------------+       +--------------------------------+
| Agent: com.hmdm.launcher       |       | Tomcat 10: MDM web panel       |
| phone loopback HTTP :8080 ---- |       |   http://127.0.0.1:8080        |
| phone loopback MQTT :31000 --- |  USB  |   MQTT broker :31000           |
+--------------------------------+       |   https :443 (TLS panel)       |
         adb reverse tcp:8080            | PostgreSQL: role/db hmdm       |
         adb reverse tcp:31000           +--------------------------------+
Agent path: no LAN, no DNS, no HTTPS.
```

- The agent talks to `http://127.0.0.1:8080` on the phone; two `adb reverse`
  forwards carry HTTP `tcp:8080` and MQTT `tcp:31000` over USB
  (`lib/67-mdm-provision.py`, constants `SERVER_PORT`, `MQTT_PORT`,
  `REVERSE_PORTS`, and function `agent_url`).
- There is no tether, no LAN, and no DNS in the agent path, and the base URL
  is a protocol constant, not a configured address
  (`lib/67-mdm-provision.py`, module docstring and `agent_url`).
- The laptop panel is also served over TLS on port 443, while the loopback
  HTTP connector on 8080 is preserved unchanged
  (`lib/64-mdm-tls.py`, functions `insert_tls_connector`,
  `verify_8080_untouched`, and `verify_http_8080`).

## 3. Components

One line per component; details follow in later sections.

- `lib/63-mdm-server.py` — verifies prerequisites, stages the pinned installer
  bundle, provisions the `hmdm` PostgreSQL role/database, and hardens
  `ROOT.xml`; the web-panel install itself stays a documented manual
  `hmdm_install.sh` step (`verify_prereqs`, `ensure_bundle`,
  `print_answer_sheet`).
- `lib/64-mdm-tls.py` — obtains DuckDNS DNS-01 certificates with `lego`,
  places the PEM files for Tomcat, and pins a JSSE TLS connector on 443
  (`RENEWAL_WRAPPER`, `insert_tls_connector`).
- `lib/66-mdm-baseline.py` — ensures the kiosk secret, scrubs the public seed
  kiosk password from server configurations, and validates the committed
  policy data (`ensure_kiosk_password`, `scrub_seed_kiosk_password`,
  `converged`).
- `lib/67-mdm-provision.py` — stages the pinned agent APK, applies the
  reverse channel, applies policy on `--enroll`, performs ADB device-owner
  enrollment, and maintains the channel watcher (`stage_apk`, `run_enroll`,
  `run_ensure_channel`, `run_watch_channel`).
- Ark lockdown (`docs/ark/ark-user-guide.md`, sections `ark enable` and
  `ADB host lock`) — laptop-side preflight, PostgreSQL quiesce, Headwind
  admin credential custody, and the host-side ADB lock boundary.

## 4. Install and lifecycle

- Steps 63, 64, 66, and 67 are trunk modules dispatched by `install.py`
  (`lib/README.md`, module table; each module docstring records its
  `install.py` wiring). They also run standalone as
  `python3 lib/NN-*.py`.
- Module 63 prints the manual installer answer sheet and returns partial
  until the operator runs the bundle installer and re-runs 63
  (`lib/63-mdm-server.py`, `print_answer_sheet` and `main`).
- The server model is on-demand: module 66 asserts that `tomcat10` and
  `postgresql` are enabled at boot but never starts them itself
  (`lib/66-mdm-baseline.py`, module docstring and `ensure_units_enabled`).
- There are no MDM timers: module 66 scans system and user timers plus cron
  and fails convergence if an MDM timer appears (`mdm_timers`, `converged`).
- TLS renewal is on-demand only — a manual run plus a boot-time oneshot
  service, not a timer (`lib/64-mdm-tls.py`, module docstring,
  `RENEWAL_WRAPPER`, `RENEWAL_UNIT`, and `run_renewal`).
- MDM packages are declared in `packages/apt.txt`: `tomcat10`,
  `postgresql`, and `aapt` for the server; `lego` for TLS; and
  `android-sdk-platform-tools` for USB enrollment.

## 5. Enrollment and channel

- Agent APK: the official `hmdm-6.40-os.apk` is staged with size and SHA-256
  pin checks and is never recompiled (`lib/67-mdm-provision.py`, constants
  `APK_URL`, `APK_SIZE`, `APK_SHA256`, and function `stage_apk`).
- Device owner: enrollment installs the APK and grants device owner to the
  receiver `com.hmdm.launcher/.AdminReceiver` over ADB, then confirms the
  owner before pushing the payload (`RECEIVER`, `AGENT_PKG`,
  `device_owner_state`, and `run_enroll`).
- Provisioning payload: `init.json` carries
  `BASE_URL` = `http://127.0.0.1:8080`; the value is overridden to the
  canonical loopback URL, never taken from the server-served domain value
  (`agent_url`, `_build_init_json`, and `acquire_init_payload`).
- Channel watcher: the user unit
  `etc/mdm/systemd/user/mdm-channel.service` runs
  `lib/67-mdm-provision.py --watch-channel` to keep both reverse forwards
  applied (`ExecStart`; `install_channel_unit` and `run_watch_channel` in
  module 67).
- QR fallback: used only when `dpm set-device-owner` is refused; the refusal
  branch reports the QR path and stops instead of forcing enrollment
  (`run_enroll`, device-owner refusal branch).
- ADB stays permanent: there is no `adb_enabled=0` step anywhere
  (`lib/67-mdm-provision.py`, module docstring, `DG-13` note).

## 6. Policy model

- Data file: `etc/mdm/policy/policy.json`, field `schema` = 3, with fields
  `restrictions`, `apps`, `critical`, and `blocked` (ADR 019).
- The `restrictions` string is:
  `no_install_unknown_sources,no_factory_reset,no_safe_boot,no_add_user,no_remove_user,no_control_apps,no_user_switch,no_network_reset,no_config_date_time`
  (`etc/mdm/policy/policy.json`, field `restrictions`).
- The model is allowlist with default-deny: linked apps are permitted;
  anything not in the desired allowlist is denied by the agent
  (`etc/mdm/policy/policy.json`, fields `apps`, `critical`, and `comment`;
  `docs/android-debloat-runbook.md`, section `Invariants`).
- `apps` (24 entries) is the non-critical allowlist: user apps carried
  verbatim with `pkg`, `name`, `kind`, `action`, and `show_icon`.
- `critical` (22 entries) is a required non-empty list of
  `{pkg, name, show_icon[, note]}` infrastructure packages — one record per
  package, protected from debloat and auto-allowlisted as `kind:
  keep_system`, `action: 1` (ADR 019). Disjointness invariants:
  `apps ∩ critical = ∅` and `(apps ∪ critical) ∩ blocked = ∅`;
  `com.hmdm.launcher` is in `critical` and in `BASELINE_LINKS`
  (`lib/67-mdm-provision.py`, `_desired_apps` and `BASELINE_LINKS`).
- `blocked` is a repo-side deny list, not a server blacklist. It currently
  names YouTube (`com.google.android.youtube`), YouTube Music
  (`com.google.android.apps.youtube.music`), Chrome
  (`com.android.chrome`), Permission Controller (Google)
  (`com.google.android.permissioncontroller`, moved from `critical`
  2026-12-09 to lock the permission/role/default-apps UI; ADR 019
  addendum), and XOS Launcher (`com.transsion.XOSLauncher`, moved from
  `apps` 2026-12-09 as a test to agent-deny any return to the OEM
  launcher; ADR 019 test addendum), which must never be allowlisted
  (`etc/mdm/policy/policy.json`, field `blocked`).
- Application: `lib/67-mdm-provision.py --enroll` unions `apps` and
  `critical` via `_desired_apps` (deduped by `pkg`; `BASELINE_LINKS`
  stubs added only for packages not already present) and applies the
  result to the server configuration behind a confirmation prompt and the
  admin password (`sync_policy`, `_apply_links`, `_apply_restrictions`,
  and `run_enroll`). Desired allowlist: 46 (+Google Files in `apps`,
  −Google PermissionController from `critical`, −XOS Launcher from
  `apps` to `blocked` as a test — verify by package, not by count).
- Validation: `lib/66-mdm-baseline.py` re-checks the committed policy data —
  valid JSON, required keys, `critical` shape/disjointness, and the
  anti-coupling scan — without applying it (`converged`, via the shared
  `load_policy` and `anti_coupling_violations` imports).
  `ark/scripts/ark/preflight.py` duplicates the validator and the link
  check (`_policy`, `gate_app_links`) and fails closed on mismatch.

## 7. Credentials and boundaries

- Database password: the single persistent store is the `JDBC.password`
  value in `/etc/tomcat10/Catalina/localhost/ROOT.xml`, hardened to mode 640
  owned by `root:tomcat` (`lib/63-mdm-server.py`, constants `ROOT_XML`,
  functions `db_password`, `root_xml_password`, and `harden_root_xml`). A
  root-only first-generation staging file exists only until `ROOT.xml`
  answers (`DB_STAGING`, `remove_db_staging`).
- PostgreSQL identity: role and database are both `hmdm`, created and probed
  by module 63 (`ensure_db`, `_pg_probe`); the native cluster port comes from
  `PG_NATIVE_PORT` in `config.txt` (`load_pg_port`, `ensure_cluster_port`).
  Storage is `/var/lib/tomcat10/work` (`STORAGE`, `ensure_storage`).
- Admin password: custody sits with Ark — `ark enable` generates the
  Headwind admin password, applies and verifies it, and casks it for later
  recovery (`docs/ark/ark-user-guide.md`, section `Headwind admin
  credential`, and `ark enable` pipeline step 7). Module 67 only prompts for
  it interactively and never stores it (`_read_admin_password`); it is never
  written to `config.txt` (`config.txt`, MDM device comment block).
- Laptop-side secrets file: `~/.config/mdm/secrets.env` (mode 600) holds
  `MDM_KIOSK_PASSWORD` (`lib/66-mdm-baseline.py`, `KIOSK_SECRET_KEY` and
  `ensure_kiosk_password`) and `DUCKDNS_TOKEN` (`lib/64-mdm-tls.py`,
  `load_duckdns_token`). Module 63 creates the file (`ensure_secrets_file`).
- Custody boundary: secrets stay on the laptop. Ark locking is host-side
  only, with no phone-side debugging-features toggle; the Ark boundary is
  this host (`docs/ark/ark-user-guide.md`, section `ADB host lock`).
- Consequently there is no phone-side ADB-off step: ADB remains enabled on
  the device (`lib/67-mdm-provision.py`, module docstring).

## 8. Known limits

- Vendor enforcement: `UNVERIFIED` — whether the vendor XOS build honours
  every device-owner restriction is not proven by the tracked sources; module
  67 itself labels the device-owner grant the unverified XOS prerequisite
  (`lib/67-mdm-provision.py`, `run_enroll`, Stage 3 comment).
- IMEI is not a policy key: policy data must carry no serial or IMEI keys or
  values, enforced by the anti-coupling scan in module 66 (`converged`, and
  `lib/66-mdm-baseline.py` module docstring duty 2).
- No reinstall-proof blocking: `blocked` stops launch through default-deny
  but does not prevent reinstall from the Play Store; removal is the debloat
  runbook's job (`docs/android-debloat-runbook.md`, section `Invariants`:
  "Blocking does not prevent Play Store reinstall").
- No Headwind blacklist: `blocked` is a repo-side deny list only — blocked
  packages are omitted from the server allowlist and default-denied by the
  agent (`docs/android-debloat-runbook.md`, section `Invariants`;
  `etc/mdm/policy/policy.json`, field `comment`).

## 9. Source map

Authoritative files and symbols. Update this doc whenever modules 63, 64,
66, or 67 change.

- `lib/63-mdm-server.py` — `WAR_NAME`, `BUNDLE_URL`, `REQUIRED_PKGS`,
  `ROOT_XML`, `STORAGE`, `load_pg_port`, `db_password`, `ensure_db`,
  `ensure_storage`, `harden_root_xml`, `converged`, `print_answer_sheet`.
- `lib/64-mdm-tls.py` — `REQUIRED_PKGS`, `RENEWAL_WRAPPER`, `RENEWAL_UNIT`,
  `load_duckdns_token`, `insert_tls_connector`, `verify_8080_untouched`,
  `verify_http_8080`, `verify_https`, `converged`.
- `lib/66-mdm-baseline.py` — `KIOSK_SECRET_KEY`, `ensure_kiosk_password`,
  `scrub_seed_kiosk_password`, `ensure_units_enabled`, `mdm_timers`,
  `converged`; imports `load_policy` and `anti_coupling_violations` from
  `mdm_policy_data`.
- `lib/67-mdm-provision.py` — `APK_URL`, `AGENT_PKG`, `RECEIVER`,
  `REVERSE_PORTS`, `BASELINE_LINKS`, `agent_url`, `stage_apk`,
  `ensure_forwards`, `channel_chain`, `acquire_init_payload`,
  `_build_init_json`, `_desired_apps`, `sync_policy`, `run_enroll`,
  `run_ensure_device`, `run_ensure_channel`, `run_watch_channel`,
  `install_channel_unit`.
- `lib/helpers/mdm_policy_data.py` — shared policy validator imported by
  modules 66 and 67: `load_policy`, `anti_coupling_violations`,
  `REQUIRED_POLICY_KEYS`.
- `ark/scripts/ark/preflight.py` — duplicated policy validator and link
  gate: `_policy`, `gate_app_links`.
- `etc/mdm/policy/policy.json` — `schema`, `restrictions`, `apps`,
  `critical`, `blocked`.
- `etc/mdm/systemd/user/mdm-channel.service` — `ExecStart` watcher unit.
- `lib/README.md` — trunk dispatch table and REST envelope contract.
- `packages/apt.txt` — MDM server, TLS, and enrollment package sections.
- `config.txt` — key names only: `MDM_DOMAIN`, `MDM_DEVICE_ID`,
  `MDM_DEVICE_CONFIG`, `PG_NATIVE_PORT`.
- `docs/android-debloat-runbook.md` — section `Invariants` (repo-side
  `blocked`, no Headwind blacklist, reinstall limit) and section
  `Final enrollment (after D0)`.
- `docs/ark/ark-user-guide.md` — section `ark enable` (preflight and admin
  credential steps), section `ADB host lock`, and section
  `Headwind admin credential`.
