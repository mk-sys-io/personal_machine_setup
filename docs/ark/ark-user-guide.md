# Ark — user guide

User-facing commands for the ark lockdown system. For policy and threat
model, see `../restriction-policy.md`. Known contradictions and open flaws:
see [observations](observations.md).

Mode model: `unrestricted` (everything open) ↔ `focused` (the daily working
state — distractions blocked, root password casked, sudo group removed). The
`locked` mode exists but has **no `ark lock` command** in the v1 surface.

`ark` is **root-required**: every subcommand checks `os.geteuid() == 0` after
argument parsing (`Error: ark requires root … Run: sudo ark <command>`).
Only `--help` / `--version` work unprivileged. There is no `ark lock`
command, and `ark abort` has no confirmation-skip flag.

---

## ark — mode transitions + rollback

Run via `sudo ark` (NOPASSWD — works even after the sudo group is removed).
On this machine `ark` is aliased to `sudo /usr/local/bin/ark`, so plain
`ark <cmd>` works in your shell.

### Rehearsal (dry run)

```bash
sudo ark enable --dry-run
sudo ark disable --dry-run
sudo ark abort --dry-run
```

Read-only; no prompts; TTY not required; root required; the ark mutation
lock is still taken. Exit `0` when all checks pass, `1` when a check
fails, `2` on usage error. `FAIL` blocks the real run; `NOT VERIFIED`
(`F3`) means the step cannot be proven without applying it. Temp
validator files may be created under `/tmp` and removed; no
system/config/state mutation, no log truncation.

### `ark enable`

Move from `unrestricted` → `focused`. Runs only from unrestricted mode
(`cannot enable from … mode`; enable-from-focused is an **error**, not a
no-op) and refuses to start while the abort gate is armed
(`/opt/ark/state/enable.json` present — roll back first: `ark abort`).

Ordered pipeline (`ark/scripts/ark/enable.py`):

1. **Preflight** (no state mutation) — `preflight.run(user)`, then
   `check_ark_data_dir`, `check_scripts`, `check_blocklist_dnsmasq`,
   package-manager / VPN / tunnel / package-drift audits, package baseline,
   battery-threshold gate, `check_prereqs`, `timeshift_exclusive`. Refuses
   non-`unrestricted`; refuses armed `enable.json`.
2. **Impact confirmation** — `Proceed? [y/N]` (decline → `CANCELLED`, exit
   1, nothing mutated).
3. **Final confirmation** (point of no return) — TLE duration prompt, then
   `1) Proceed` / `2) Change encryption time` / `3) Abort` (decline →
   `CANCELLED`, exit 1, nothing mutated — the package baseline write
   happens only after this confirmation).
4. **PostgreSQL quiesce** — stop `postgresql@17-main`, verify inactive.
5. **Snapshot** — Timeshift snapshot `ark-N`; write `enable.json`; journal
   `armed`.
6. **Restart PostgreSQL** + verify; prune `ark-*` snapshots beyond retention.
7. **Headwind admin + cask** — generate admin password,
   `headwind.set_admin_password` + verify; then
   `cask_credentials(..., admin_password=...)` (root password randomized +
   TLE-casked; `mdm_admin_password` recorded; see
   `### Headwind admin credential`). The cask ends at metadata;
   user-trace cleanup is deferred to step 10 and is best-effort.
8. **Network lockdown** — dnsmasq focused (`dns.configure("focused")`),
   nftables focused (`firewall.apply("focused")`), `wrappers.deploy()`.
9. **Browser policies** — policies + bookmarks:
   `netmgr.policies.deploy()` (policy templates + managed bookmarks).
10. **ADB host lock + user-trace cleanup** — `android_lock.lock(user)`;
    then `lib.wipe_user_traces()` (clipboard, shell history, browser
    cache + browsing history; cookies and saved logins retained) —
    warn-only, running after the ADB lock. Only the cache dirs and
    `History`/`History-journal` are deleted; `Cookies` and `Login Data`
    are retained so sessions and saved passwords survive enable.
11. **Mode write** — `mode.write("focused")` + readback verify.
12. **Sudo removal** — `deluser_sudo()`.
13. **Close gate** — `close_gate("enable-ok", snapshot_id)`
    (tombstone → unlink → journal).
14. **Reboot** — `reboot_with_countdown(force=True)`.

**If anything after the gate arms (step 5) fails, the gate stays armed** —
run `ark abort`. No keepalive. The 10 s reboot countdown (stderr) ignores
terminal signals (Ctrl-C, Ctrl-\, Ctrl-Z, closing the window); callers have
already completed mutations and closed the gate. Still possible: root
`SIGKILL`/`SIGSTOP`; shutdown/reboot from the power button or another
session — note a power-off begun in this window may instead reboot when the
countdown ends; Alt-SysRq-O/B; suspend (delays until wake); pulling the power.

After the reboot, run `sudo ark status` to confirm the transition landed
(focused mode, sudo removed, DNS drop rules active).

### `ark disable`

Move from `focused` → `unrestricted`. **Converge-to-target**, not
unrestricted-only and not a no-op:

- refuses `locked` (`cannot disable from locked mode` — handled by
  lock-timer expiry, then re-run `ark disable`, or `ark abort`); no
  `ark lock` command; **no separate unrestricted no-op**.
- an `unrestricted` machine is re-converged, not skipped.
- **TLE-gated, unconditional**: `_tle_gate()` must *prove* the timelock has
  elapsed — proof-only `tle -d -o /dev/null`, drand / cask-metadata bound,
  fail-closed.
- renders `DISABLE_ROOT_PASSWORD` (`4587`).

Ordered pipeline (`ark/scripts/ark/disable.py`):

1. **Preflight** + mode read; refuse `locked`; notice stale `enable.json`.
2. **TLE gate**.
3. **Confirmation** — `Proceed? [y/N]` (restore sudo, unlock ADB, reset
   root password, reset Headwind admin, unrestricted network, reboot;
   default No; decline → `CANCELLED`, exit 1, nothing mutated). Cask
   decryption (`decrypt_credentials`) happens only after this confirmation.
4. **Cask verification** — `cask_system.decrypt_credentials(system.cask)`;
   require `mdm_admin_password`; verify `hash(plaintext) == users.password`
   (`headwind.verify_admin_password`); fail closed on mismatch.
5. **Sudo restore** — `adduser_sudo()` **before** root reset.
6. **ADB host unlock** — `android_lock.unlock(user)`.
7. **Root password reset** — `DISABLE_ROOT_PASSWORD`; verify `/etc/shadow`
   hash changed; `chpasswd -c YESCRYPT`, `usermod -p` fallback;
   `system.cask` kept.
8. **Headwind admin reset** — if already `DISABLE_ROOT_PASSWORD`, skip; else
   reset + verify; `authToken` rotated; no Tomcat restart.
9. **Network switch** — `policies.deploy_if_needed()`,
   `dns.configure("unrestricted")`, `firewall.apply("unrestricted")`;
   **no `wrappers.deploy`**.
10. **Converge probes** — Headwind verify, ADB `unlocked`, sudo membership.
11. **Mode write** — `mode.write("unrestricted")` **last** + readback; on
    write/readback failure roll network + mode back to `focused`.
12. `capture_package_baseline`.
13. **Close gate** — `close_gate("disable-ok", …)`.
14. **Reboot** — `reboot_with_countdown()` (terminal signals ignored;
    `systemctl reboot`).

After the reboot, run `sudo ark status` to confirm sudo is restored and the
machine is back in `unrestricted`.

### `ark abort`

Roll back an **incomplete** enable via Timeshift snapshot restore.
TTY-bound (no scheduled/headless abort); root-only; takes the mutation lock;
**no `--now`**; confirmation always required. `/opt/ark/state/enable.json`
is the **sole abort oracle**; logs are evidence only, never read.

Gate precedence:

1. `enable.json` present → restore the pinned snapshot (root password, sudo,
   configs, mode rolled back).
2. `enable.json` absent + tombstone `/opt/ark/state/last-enable.json`
   present → `Nothing to abort` (stdout) exit 0. Corrupt tombstone counts
   absent.
3. `enable.json` absent + no tombstone + `ark-*` snapshot(s) → refuse exit
   1 (state UNKNOWN).
4. none → `Nothing to abort` (stdout) exit 0.

Ordered restore (when armed): fail-closed `check_gates` (Timeshift
excludes, restore hook present/executable/content, ark-exclusivity) →
`verify_snapshot` (pinned id in `timeshift --list`, never "latest") →
`restore_prep` (clear `+i` on mode / `system.cask` / `metadata.json` /
`resolv.conf`; never write mode; warn on unexpected `+i`) → `Proceed? [y/N]`
(decline → `CANCELLED` exit 1; SIGINT → 130) → **`postgres.stop()` before
`timeshift --restore`** → `timeshift --restore --snapshot X --scripted
--yes`. Online restore never returns on success (forced reboot); any return
is a failure.

Restore hook `/etc/timeshift/restore-hooks.d/99-ark-abort-log`, order:

1. `rm -f …/state/enable.json` first (gate; only step that must succeed)
2. write tombstone result `restore` (`snapshot_id` null)
3. append journal `closed` result `restore`
4. append `=== END abort: OK ===` to `abort.log`
5. re-apply `chattr +i` to mode + `system.cask` (not `metadata.json`)

Never takes `ark.lock`. `END abort: OK` is written by the hook, not the CLI.

### `ark logs [cmd]`

Per-command evidence for the latest run of `enable`, `disable`, or `abort`:
`ark logs` lists available files; `ark logs enable` prints the latest
`enable` run. Each log is `mode="w"` (latest run only). Read-only;
**no opslog session** (would truncate); logs are evidence only — **never
read by the abort gate**. TTY-exempt.

### `ark status`

Live-state report of the whole system — **not** a log replay. **Root-only**
(`sudo ark status`); only `--help`/`--version` work unprivileged. Read-only;
**never takes the mutation lock**; no `status.log`. Reads current mode +
live probes ("is the lockdown actually enforced right now?"). Distinct from
`ark logs`.

Sections (`sections`, `_STATUS_SECTIONS`):

- `mode_and_access` — mode state; sudo-group membership (absent in
  `focused`/`locked`, present in `unrestricted`)
- `lockdown` — **`Abort gate`**, **`ADB host lock`**, **`Headwind admin`**,
  **`Last restore`**
- `network` — dnsmasq allowlist endpoint; direct-DNS drop; DNS resolution
  as your user; `resolv.conf` → dnsmasq; root DNS
- `namespace` — `internet-netns` service; netns / veth / routing; granted
  apps (`inet` allowlist)
- `timelock` — cask metadata + remaining lock time
- `browser_policies` — Brave / Chrome policy files

Flags: `-v`/`--verbose` adds per-check detail (rule counts, realpaths, raw
cask metadata); `--plain` disables ANSI; `--json` emits a structured report.
`--plain` and `--json` are **mutually exclusive**; `--json` + `--verbose`
(`-v`) is **rejected**.

JSON payload: `checked_at`, `mode`, `sections`, `summary`, `ok`,
`last_transition`, per-row `ok`. `summary` = `pass`/`warn`/`fail`/`info`.
`ok` is **tri-state**: `true`, `false`, or `null`. `last_transition` = most
recent `enable`/`disable`/`abort` `END` marker `(command, status)`, or
`null`. `mode` is the current mode. `checked_at` is a UTC timestamp.

**Exit code:** `0` when no `fail`, `1` when any `fail`; informational rows
never affect it; `1` on mode read failure (`ModeError`). With `--json`,
**one JSON document on every status path**, including `ModeError` as
`{"ok": false, "error": …}`. TTY-exempt.

> `ark status` is the whole-system summary. `netmgr status` is the
> netmgr-only view (mode + dnsmasq endpoint + allowlist/blocklist counts) —
> separate entry points, no conflict.

### Abort gate states

Gate files under `/opt/ark/state/` (root-owned):

- `enable.json` — presence is the abort gate; **only this authorizes
  restore**. Written atomically (tmp → fsync → rename, `0600`); never
  immutable; not in `_CLEAR_PATHS`. Holds `snapshot_id`, `mode`
  (`unrestricted`), `started_at`.
- `last-enable.json` — tombstone, written on gate close (`0600`); exactly
  `snapshot_id`, `closed_at`, `result`. Results: `enable-ok`, `disable-ok`,
  `restore`. **Corrupt tombstone counts absent.**
- `gate.journal` — append-only JSON-lines evidence; never rewrites;
  **evidence only**.

`ark status` `Abort gate` verdicts:

| State | Meaning |
|-------|---------|
| `ARMED` | `enable.json` present (corrupt `enable.json` → still `ARMED` + detail) |
| `CLOSED` | gate absent + valid tombstone (`enable-ok` / `disable-ok` / `restore`) |
| `UNKNOWN` | gate + tombstone absent + `ark-*` snapshot exists |
| `NEVER` | gate + tombstone absent + no `ark-*` snapshot |
| `UNREADABLE` | gate or tombstone exists but cannot be read — **never "disarmed"** |
| `UNPROBEABLE` | cannot list timeshift snapshots |

**Close order:** tombstone → unlink `enable.json` (commit point) → journal.
A tombstone failure leaves the gate armed; a journal failure after unlink
is an evidence gap, not an open rollback. `close_gate(result, snapshot_id)`.
**Restore-hook inverse:** `rm -f enable.json` first. `ark abort` precedence
matches `UNKNOWN`/`CLOSED`/`NEVER`. See `### Mutation lock` — the restore
hook never takes `ark.lock`; `ark abort` holds it. **`ark abort` has no `--now`.**

### Mutation lock

`/opt/ark/state/ark.lock`, root-owned.

- **non-blocking** `flock(LOCK_EX | LOCK_NB)`; **never waits**.
- holder line `pid op`.
- shared by `ark enable`, `ark disable`, `ark abort`, and **netmgr
  mutators** (`held(op)`, re-checked inside).
- **`ark status`, `ark logs`, and the Timeshift restore hook never take
  it**; `status`/`logs` are read-only.
- **re-acquiring inside a holder fails** (a second `flock` on the same file
  fails even in one process); the restore hook is a child of `ark abort`
  (which holds it) and would deadlock.
- `MutationLocked` → **exit 1**, message names the holder
  (`… is already running; <op> refuses to start`).

---

## Lockdown mechanics

### ADB host lock

**Host-side only** (`ark/scripts/ark/android_lock.py`); no phone-side
`no_debugging_features`; ark's boundary is this host. Residual other-host /
`adbkey` acceptance is out of scope.

Direction: stat `600` alone is not proof of locked. The lock untags
`uaccess` after systemd's adder, strips extended ACLs, and accepts clean
`660 root` when the user is outside the `root` group (ADR 020). Enable
preflight enforces that premise (`android_lock.account_findings`): it
refuses, before any snapshot, if another login-capable user exists, any
non-root account is in the `root` group, another account is in
`sudo`/`admin`/`wheel`, or a uid-0 alias exists. Not screened:
setgid-root and file-capability binaries — accepted residual (ADR 020);
revisit if one appears or a replug/reboot re-grants.

`ark enable` (`android_lock.lock(user)`, root-only):

- create `/etc/udev/rules.d/52-ark-android.rules` — mechanical transform of
  packaged `/usr/lib/udev/rules.d/51-android.rules`; `GROUP="root"`,
  `MODE="0600"`, drop `TAG+="uaccess"`, `plugdev`→`root`; fail-closed on
  unknown packaged layout.
- mask `/etc/udev/rules.d/51-android.rules` → `/dev/null` symlink (refuse
  foreign rule); packaged rule no longer applies.
- create `<nn>-ark-android-lock.rules` (nn slotted live between the last
  android uaccess adder and the seat-late grantor; fail-closed if no slot):
  strips the `uaccess` tag systemd's `70-uaccess.rules` re-applies after
  ark's copy, which would otherwise re-grant the seat user's ACL on every
  replay/replug.
- `udevadm control --reload-rules` + targeted
  `udevadm trigger --action=add <phone syspath>` + `udevadm settle`
  (the packaged rules skip `change` events outright; settle so the ACL
  strip below cannot race the event still being processed).
- `mdm-channel.service` (user unit) **stop + disable**; kill adb server;
  strip any stale extended ACLs the old uaccess grant left on the node.
- verify locked: mask + files + current transform + untag rule; adb nodes
  root-only (aiming at `600 root`; clean `660 root` also accepted when the
  user is not in the `root` group) with no extended ACL entries and no
  `uaccess` in their current udev event tags; no `adb` server process for
  the user; no foreign rule.
- not immutable; runtime state.

`ark disable` (`android_lock.unlock(user)`, root-only): remove **only** our
mask + `52-ark-android.rules` + untag rule (refuse foreign); reload; restart
`mdm-channel.service` (`enable --now`); kill + restart adb server; verify
packaged `51-android.rules`, unit active, node `660 plugdev` restored; fail
closed. `android_lock.state()` → `locked` / `unlocked` / **`unknown`**
(never `locked` on error). `ark status` `ADB host lock`.

### PostgreSQL quiescing

`postgresql@17-main` (native Headwind cluster inside Timeshift scope).

- `ark enable`: `postgres.stop()`, verify inactive, snapshot, then
  `postgres.start()` + verify; on snapshot/gate failure restart best-effort.
- `ark abort`: `postgres.stop()` before `timeshift --restore`.
- boot restarts it; **not a gate** — callers decide fail-closed.

---

## cask — timelock credentials

Credentials are encrypted with a timelock (`tle`) when casked; decryption
is possible only after the timer expires. `system.cask` is the only system
cask; `metadata.json` sits beside it but is **not** a credential.

**No user-facing decrypt**; system credentials are never printed; recovery
goes through `ark disable`. The nuance: "never decrypted" is not literally
"never decrypted anywhere":

- `ark disable` `_tle_gate()` first **proof-decrypts** `system.cask` to
  `/dev/null` (no plaintext to disk) to prove the timer elapsed, then
  `cask_system.decrypt_credentials(...)` decrypts into a `0700` root-only
  temp dir, reads `mdm_admin_password`, and **shreds** plaintext before
  returning.
- `ark status` reads `metadata.json` only; it never decrypts `system.cask`.

Credentials casked at enable: `root_password` (randomized root password)
and `mdm_admin_password`, TLE-locked. User-trace cleanup is a separate
deferred step (step 10), not part of the cask. Recovery = `ark disable`
(root password reset + sudo restore + network transition).

### Headwind admin credential

Headwind MDM (`hmdm` database, `users`, admin login `admin`):

- `ark enable` randomizes the admin password (32-char `[A-Za-z0-9_-]`),
  applies it, verifies, casks plaintext as `mdm_admin_password` under the
  same TLE as root; `passwordReset`/`passwordResetToken` cleared;
  `authToken` rotated; **no Tomcat restart**.
- stored `users.password` = `hash(plaintext)`; hash =
  `SHA1(uppercase(MD5(password)) + salt)`, 40 uppercase hex; salt
  `5YdSYHyg2U`; a seed row may hold raw 32-char uppercase MD5 of `admin`.
- `ark disable`: require `mdm_admin_password`; verify
  `hash(plaintext) == users.password` first; reset admin to rendered
  `DISABLE_ROOT_PASSWORD` (`4587`); **if already `4587`, skip**; else reset
  and verify; `authToken` rotated; no Tomcat restart. Casked plaintext is a
  verification oracle.
- `ark status` `Headwind admin`: seed default `admin`, randomized (locked),
  cask-managed, or unprobeable.

---

## netmgr — networking ergonomics

`inet` granted apps are executed with your user identity. There is no
`netmgr` shell alias: run `netmgr <cmd>` directly, and prefix the privileged
verbs with `sudo` (e.g. `sudo netmgr status`). Privilege is **not** blanket
NOPASSWD for every verb; sudoers grants only read-only verbs (`namespace
exec`, `namespace status`, `exec-grant list`, `allowlist list/search`,
`lookup`, `search`, `status`, `stats`, `health`, `verify`, `check`, `sources
list`, `exempt list`, `logs`) and netmgr enforces mode + the command
allowlist internally. See `etc/ark/sudoers.d/`. Sudoers `env_keep` preserves
`XDG_RUNTIME_DIR`, `WAYLAND_DISPLAY`, `DBUS_SESSION_BUS_ADDRESS`,
`SSH_AUTH_SOCK`.

Logs are chosen by privilege: root-run commands write
`$ARK_DATA_PATH/logs/netmgr.log` (root:root `0640`); unprivileged runs write
`$XDG_STATE_HOME/logs/netmgr.log` (default `~/.local/state/logs/`). Root
never writes into a user-writable directory.

### The internet namespace — the sanctioned bypass

Focused/locked modes restrict the *host* at the DNS layer: dnsmasq serves
only allowlisted domains and direct DNS from user processes is dropped by
the firewall. The internet namespace (`internet-netns`) is the sanctioned
exception — an isolated network stack with real DNS and full egress, so
approved tools (e.g. `opencode`) keep
working during a focus session.

- The command allowlist (`/opt/ark/netns-exec-allowlist.txt`, root-owned
  `0644`, seed `etc/ark/netns-exec-allowlist.txt`) is the gate: only granted
  binaries run inside the namespace — everything else is refused.
- **single token per non-comment line** (a path); **trailing tokens are a
  hard error**; `#` comments + blanks ignored.
- Grant edits (`exec-grant add/remove`) are gated to `unrestricted` mode,
  so from focused/locked the allowlist is frozen: netmgr cannot be widened
  into a general internet bypass.
- Approved grants keep full egress by design — the gate controls *which*
  tools get the namespace, not *what* those tools do.
- Not run as root inside the namespace; identity is `$SUDO_USER`. No
  `--as-root`.
- Inbound connections are opt-in per port: `NETNS_INBOUND_PORT`
  (`config.txt`) is DNATed (TCP+UDP) to the namespace client in both nft
  templates. The app's listen port must match exactly (fixed port, no
  random-on-start, UPnP off); port drift fails closed. A router
  WAN→PC forward is also required for internet peers (operator step).
  Fresh installs get port/random/UPnP/seeding defaults (seeding stops at
  ratio 0) from the seed-if-absent `dotfiles/qbittorrent/qBittorrent.conf`;
  existing installs set them once in the GUI.
- For the full threat model and design constraints, see
  `restriction-policy.md`.

### `inet` — run a command in the right network context

`inet` picks the correct network context automatically. `inet --help` lists
options. `/usr/local/bin/inet` shim → `netmgr namespace run "$@"`; app argv
is passed through verbatim (no reserved argv); app **exit codes verbatim**;
**no raw re-run**. **3 branches** (`namespace.run_cmd`):

- **`inet` (bare)** or **`inet --list`** — show the grants table.
- **`inet --status`** — show `Mode · Service · Grants`:

  ```text
  Mode: focused
  Service: internet-netns (running)
  Grants: 1 (opencode)
  ```

- **`inet <cmd>`** — run in the right context (`"$@"`):

  | Namespace service | Mode | Behavior |
  |-------------------|------|----------|
  | running | any | run inside the namespace via `netmgr namespace exec` (allowlist-gated); app exit verbatim; not run as root inside the namespace |
  | stopped | unrestricted / focused | run directly, with a stderr warning |
  | stopped | locked | TTY `y/N` to continue without namespace (non-interactive aborts; namespace required) |

### Namespace service

- `systemctl status internet-netns` — check the service
- `sudo systemctl start internet-netns` / `stop` — bring it up or down
- `netmgr namespace status` — JSON: namespace · veth · routing
- `netmgr namespace exec <cmd>` / `netmgr namespace run` — see below
- namespace service started on `ark enable`; `internet-netns`

### Background services in the namespace (service-hosted)

Always-on daemons (none yet) join the existing namespace via a
root-owned system unit instead of an allowlist grant — see
`restriction-policy.md` "Background daemons: the systemd service path"
for when to use which path. Skeleton when needed:

```ini
[Unit]
Description=<daemon> in internet-netns
After=internet-netns.service
BindsTo=internet-netns.service

[Service]
User={{ .Env.USERNAME }}
ExecStart=/usr/bin/<daemon>
WorkingDirectory=/home/{{ .Env.USERNAME }}
NetworkNamespacePath=/run/netns/{{ .Env.NETNS_NAME }}
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Deploy as `etc/ark/systemd/<app>.service` via `lib/60`
(`deploy_systemd()`) + enable in `lib/61` (`reload_services()`), in
unrestricted mode. Never also allowlist-grant a service-hosted binary.

### Grants — thin only

The allowlist supports **bare binary paths only** — a granted binary runs
with any of its subcommands (`"$@"` passes through); realpath resolved.
Grant lines sync to `etc/ark/netns-exec-allowlist.txt` (repo source);
`netmgr exec-grant add` prints the sync line. **Thin shims are non-privileged
ergonomics — never the gate**; `_validate_command` enforces the allowlist.

### `netmgr namespace exec <cmd>`

Low-level primitive behind `inet`: run an allowlisted command with
unrestricted internet inside the namespace. **app argv `list(ctx.args)`; no
reserved argv; `"$@"`; app exit codes verbatim; no raw re-run; launch
failure → traceback + 1.** No `--force`. No grant argument. **identity `$SUDO_USER`;
not run as root inside the namespace** (`SUDO_USER` unset → error).
`ENV_ALLOW=
XDG_RUNTIME_DIR,WAYLAND_DISPLAY,DBUS_SESSION_BUS_ADDRESS,SSH_AUTH_SOCK`
(+ sudoers `env_keep`). Prefer `inet <cmd>` — it adds mode-aware fallback.

### Blocklist — editing (`unrestricted` only)

Blocklist mutations (`block`/`unblock`/`remove`/`add`, `exempt` edits,
`sources` edits) are gated to unrestricted mode (`require_unrestricted` +
root). Edits go to repo copies under `etc/ark/domains/focused/`, sync to
live, regenerate `blocklist.dnsmasq.conf`. **Not every mutation supports
`-y/--yes`, `--dry-run`, or `.bak`:**

- `block` / `unblock` / `remove` / `add` / `purge`: `-y/--yes`, `--dry-run`.
- `exempt add` / `exempt remove`: `-y/--yes`, `--dry-run`.
- `sources add`: `--categories`; `sources update` / `download` / `enable` /
  `disable`: no such flags.
- affected repo files snapshot to `<name>.bak` before writing (not on
  `--dry-run`; not for `sources`).
- non-TTY callers need `-y/--yes` (or `--categories`, etc.) or are refused.
- `purge` on non-TTY needs targets or `--all`; actual removal also needs
  `-y/--yes`. `--dry-run` waives only confirmation, not target selection.
- no blanket `-y/--dry-run` + `.bak` on every mutation.

- `netmgr block <domain>` or `--group "<name>"` — block a domain or a
  whole group (uncomment + drop from exclude). Blocking a domain that is
  exactly exempted prompts to drop that exemption; subdomain exemptions are
  kept (intended granularity).
- `netmgr unblock <domain>` or `--group "<name>"` — allow a domain or a
  group (comment out + add to exclude). If the domain isn't in the custom
  list but is covered by a parent wildcard, it routes to an exemption.
- `netmgr remove <domain>` or `--group "<name>"` — delete a domain or a
  whole group from the custom list + add to exclude.
- `netmgr add <domain>... [--group "<name>"] [--file <path>]` — add domains
  to the custom list (prompts for group banner; `--file` bulk imports).
- `netmgr purge [<targets...> | --all] [--dry-run] [-y/--yes]` — remove
  downloaded upstream source(s); without targets or `--all`, interactive
  selection requires a TTY.
- `netmgr exempt add <domain>` / `exempt remove <domain>` / `exempt list` —
  manage `server=/domain/#` overrides unblocking subdomains from a parent
  wildcard.
- `netmgr sources list` / `add <url>` / `enable <id>` / `disable <id>` /
  `download` / `update` — manage upstream sources in `sources.json`
  (`enable`/`disable` are idempotent; `update` re-downloads enabled +
  regenerates).

### `netmgr lookup <domain>`

Blocked/exempt status for one domain (exemption wins) — works in any mode:

```text
$ netmgr lookup facebook.com
BLOCKED  blocklist-custom.txt (your list)

$ netmgr lookup studio.youtube.com
EXEMPT  blocklist-exceptions.txt (unblocked from youtube.com wildcard)

$ netmgr lookup example.com
NOT FOUND
```

### `netmgr search <pattern>`

Regex search across all blocklists (root-owned files; the sudoers NOPASSWD
`netmgr search *` keeps it usable in focused/locked).

### `netmgr allowlist`

- `netmgr allowlist list [--section <infra|base|session>]` — list allowlist
  domains (any mode; root required)
- `netmgr allowlist search <pattern>` — search allowlist domains (root
  required)

### `netmgr exec-grant add|remove|deploy|list`

Manage the namespace allowlist (`add`/`remove` are `unrestricted` + root;
`deploy` unrestricted + root; `list` any mode):

- `netmgr exec-grant add <binary>` — grant a binary. Resolves realpath
  (canonical PATH or full path), appends one line, `wrappers.deploy()`,
  prints sync line for `etc/ark/netns-exec-allowlist.txt`, warns on PATH
  shadow. **No grant argument.** shims ergonomics; allowlist gate.
- `netmgr exec-grant remove <binary>` — revoke a grant; `wrappers.deploy()`.
  No grant argument.
- `netmgr exec-grant list` — show the grants table.
- `netmgr exec-grant deploy` — **rewrites `inet` + thin shims only**
  (drops stale shims; cannot change the allowlist; root + unrestricted;
  **no separate bashrc path**, **no `--force`**, no separate alias block).
  `wrappers.deploy()`. Runs **at deploy** (`netmgr exec-grant deploy`),
  **`ark enable`** (`netmgr.wrappers.deploy()`), and **after
  `exec-grant add`/`remove`** — **NOT on every mode transition**;
  `ark disable` does not deploy; only needed manually after hand-editing
  the allowlist seed.

- `ark enable` gates the allowlist (`wrapper-grants` check, shared
  `wrappers.grant_findings()`): deployed file missing/unreadable, seed
  file missing/unreadable, or a seed grant not yet deployed FAILs with the
  fix (`./install.py --only 60,61`). Both files existing with zero grants
  is legitimate: enable proceeds with a warning that no app will have
  namespace internet in focused mode. Editing the allowlist after enable
  requires `ark disable` first (timelock expiry), so grant errors must be
  fixed before enabling.

### `netmgr stats`

Per-file domain counts. Requires root.

### `netmgr status`

Current mode, dnsmasq endpoint, allowlist counts (`infra`/`base`/`session`)
and blocklist counts (custom / upstream / exemptions / generated). Requires
root.

### `netmgr health`

One PASS/FAIL line per check on **stdout**; exit 1 if any check fails.
Requires root. A check that cannot run reports `FAIL` with a warning; it never
reports `PASS` for an unknown result.

### `netmgr logs`

Print the log for the current privilege level: `netmgr logs` prints the
unprivileged log; `sudo netmgr logs` prints the root-run log under
`$ARK_DATA_PATH/logs/`. Read-only: takes no lock, never writes, and starts
no opslog session (configuring opslog there would truncate the file being
read). The path goes to stderr and the contents to stdout, so it pipes.

---

## CLI contract

### Exit codes

**ark** (`ark/scripts/ark/main.py`, `enable.py`, `disable.py`, `abort.py`):

| Code | Meaning |
|------|---------|
| `0` | ok; `Nothing to abort`; `ark status` no `fail` |
| `1` | failure / declined / not-root / `ark status` any `fail` or mode-read failure / `MutationLocked` |
| `2` | usage error / no subcommand / non-TTY refusal / `--json`+`--verbose` / `--plain`+`--json` |
| `130` | `SIGINT` (`CANCELLED`, not `FAILED`) |

- Mutators require an interactive terminal (without `--dry-run`); there
  is no `--yes`/non-interactive mode.
- `enable` from `focused` exits `1` by design; `disable` from
  `unrestricted` re-converges and reboots.
- Ark state is `/opt/ark/state` (root-owned, baked at deploy);
  `XDG_STATE_HOME` is not used.
- `ark --version` is derived at deploy from `git describe`.

**netmgr**: `0` ok (bare `netmgr` prints help); `1` failure (incl.
`MutationLocked`, `PrereqError`, namespace errors, `netmgr health` any
check fails); `2` typer usage + `_require_tty` / `_require_target`
non-TTY / missing-target refusal; app exit codes **verbatim** for
`netmgr namespace exec` / `inet`; launch failure → traceback + `1`;
`netmgr health` one line per check on stdout. `netmgr` requires root for
mutators (`require_root`); `stats`, `allowlist list` / `allowlist search`,
`status`, and `health` require root; other reads vary.

### Streams

- **stdout = data only.** Prompts, banners, menu, TLE choices, reboot
  countdown, warnings, and errors go to **stderr**.
- `Nothing to abort` is a **stdout** result.
- `netmgr health` prints one PASS/FAIL line per check to **stdout**.
- `ark status` `--json` → **one JSON document on stdout**; human report
  stdout; `-v`/`--plain` affect human output.
- `ark logs` prints log contents to stdout; diagnostics stderr.
- `netmgr namespace exec` / `inet` app output passthrough; app stderr
  passthrough; netmgr's own diagnostics stderr.
- countdown (`Rebooting in N seconds…`, `N…`) stderr; terminal signals
  ignored (see residual list under `ark enable`).

### JSON output

- `ark status --json`: one document on **every** status path; `checked_at`,
  `mode`, `sections` (`mode_and_access`, `lockdown`, `network`, `namespace`,
  `timelock`, `browser_policies`), `summary`, `ok`, `last_transition`.
  `mode_and_access`/`lockdown`/`network`/`namespace`/`browser_policies`
  rows `{label, value, ok, hint, detail?}`; `summary`
  `pass`/`warn`/`fail`/`info`. `timelock`
  `{active, duration, expires_utc, remaining_secs, state, hint?}`.
- `ModeError` (mode read failure): `{"ok": false, "error": …}`, exit `1`.
- `--json` + `--verbose` rejected; `--json` + `--plain` rejected.
- `netmgr namespace status` JSON `{namespace, veth, routing, name}`.
- no `--json` for ark `enable`/`disable`/`abort`/`logs`.

---

## Command matrix

| From | Command | Result |
|------|---------|--------|
| unrestricted | `ark enable` | → focused (ordered pipeline; snapshot + cask + sudo removal + reboot; gate stays armed on post-arm failure) |
| unrestricted | `ark disable` | converge-to-target — **not** a no-op; no separate unrestricted no-op; TLE-gated; re-applies unrestricted |
| focused | `ark enable` | Error (`cannot enable from focused mode`; run `ark disable` first) |
| focused | `ark disable` | → unrestricted (TLE-gated; root pw `4587` + sudo restore + reboot) |
| locked | `ark disable` | refuse `locked` (lock-timer expiry, then re-run; or `ark abort`) |
| locked | `ark enable` | Error (`cannot enable from locked mode`) |
| gate armed (`enable.json`) | `ark abort` | Timeshift restore of pinned snapshot; no `--now` |
| gate absent + tombstone | `ark abort` | `Nothing to abort` (stdout) `0` |
| gate absent + no tombstone + `ark-*` snapshot | `ark abort` | refuse `1` (UNKNOWN) |
| no gate + no tombstone + no snapshot | `ark abort` | `Nothing to abort` (stdout) `0` |
| any | `ark logs [cmd]` | evidence from latest run (`enable`/`disable`/`abort`); not read by abort |
| any | `ark status [-v] [--plain\|--json]` | live system report; `sudo ark status`; root-only; no lock; `--json`+`-v` rejected; `--plain`+`--json` rejected; exit `0`/`1` |
