# Restriction Policy

## Overview

This document explains the technical rationale behind the restriction model
implemented by the Ark system. These restrictions are not arbitrary — they
are the foundation of the defense-in-depth strategy that makes distraction
blocking effective.

The core principle: **normal daily operations do not require sudo**. The
restrictions exist because possessing sudo powers allows the user to alter
system components, rendering the entire defense-in-depth strategy pointless.

---

## Sudo Removal

### Why Sudo Is Removed

After `ark enable`, the user loses sudo group membership. This is the primary
defense against circumvention of the distraction blocking system.

The core principle: **normal daily operations do not require sudo**. The
restrictions exist because possessing sudo powers allows the user to alter
system components, rendering the entire defense-in-depth strategy pointless.

### What Sudo Removal Prevents

- **VPN installation** — `sudo apt install wireguard` — cannot install
  system packages
- **Alternative browser** — cannot install a browser that ignores
  enterprise policies
- **Proxy tools** — `sudo apt install privoxy` — cannot install routing
  tools
- **System configuration** — `sudo vim /etc/dnsmasq.conf` — cannot modify
  DNS configuration
- **Blocklist modification** — `sudo blocklist add ...` — cannot run
  blocklist manager (no sudo group)
- **Service manipulation** — `sudo systemctl stop dnsmasq` — cannot stop
  filtering service

For the full VPN mitigation strategy across all 6 layers, see
[VPN Mitigation](vpn-mitigation.md).

### Why Sudo Removal Is the Keystone Layer

The Ark system uses 6 layers of defense (DNS blocklist, browser policy,
artifact gate, interface block, sudo removal, VPN sites in blocklist). No
single layer is complete — the strength is in the overlap. But sudo removal
is the layer that makes all others meaningful. Without it, every preceding
layer can be trivially circumvented:

| Layer | Without sudo removal, the user can... |
|-------|---------------------------------------|
| L0 DNS blocklist | `sudo vim /etc/dnsmasq.conf` — remove blocklist config |
| L1 browser policy | `sudo apt install <browser>` — install an unmanaged browser |
| L2 artifact gate | Artifacts are caught at *next* enable, not prevented in the moment |
| L3 interface block | `sudo modprobe wireguard` — load kernel module, create interface |
| L5 VPN blocklist | `sudo systemctl stop dnsmasq` — kill the DNS resolver entirely |

Sudo removal collapses all of these from "trivially bypassed" to "requires
deliberate premeditation." It is the only logical defense against VPN
bypass — the most obvious and effective circumvention method.

### The Threat Model

Without sudo removal, the user could:

1. Install a VPN that routes all traffic around DNS-level blocking
2. Install an alternative browser that ignores enterprise policies
3. Modify DNS configuration to bypass dnsmasq filtering
4. Stop the filtering service entirely
5. Modify the blocklist to remove distractions

Each of these bypasses would defeat the purpose of the distraction blocking
system. With sudo removal, these actions require root — which the user no
longer has.

### What Survives Sudo Removal

Certain NOPASSWD sudoers rules persist after group removal. These are
deliberately scoped to operations that cannot create bypass vectors:

- **Read-only diagnostics** — `systemctl status/is-active/is-enabled`,
  `journalctl`, `dmesg`, `nft list`
- **Service recovery** — `systemctl restart NetworkManager/dnsmasq/nftables`
- **System control** — `systemctl reboot/poweroff/suspend`
- **Interface recovery** — `ip link set`, `rfkill`
- **Immutable flag** — `immutable.sh` (whitelist wrapper, restricted to
  `/opt/ark/mode`, cask files, `resolv.conf`)
- **Clipboard** — `wl-copy`, `clipse` (run as self)
- **Internet namespace** — `netmgr namespace exec` (allowlist-gated,
  frozen in restricted modes)
- **The ark CLI itself** — `/usr/local/bin/ark`

Critically, `timeshift` is **not** whitelisted — a NOPASSWD timeshift rule
would let the user restore a pre-enrollment snapshot, undoing the lockdown.
See [Timeshift snapshot management](#timeshift-snapshot-management).

### The Polkit Closure

Sudo removal alone leaves a gap: polkit/pkexec escalation. The polkit
rules (`etc/ark/polkit/99-ark-polkit.rules`) block all polkit
escalation for the user, except NetworkManager actions (needed for WiFi
in focused/locked modes). This closes the `pkexec` path that would otherwise bypass
sudo removal.

### Known Residual (What Sudo Removal Doesn't Catch)

These attack paths bypass all 6 layers, including sudo removal. They are
accepted as out of scope for the self-control threat model because they
require deliberate premeditation:

1. **Userspace proxies** — `ssh -D <port> <raw_ip>`, `tor+torsocks`,
   `shadowsocks-local`, `sing-box` in system-proxy mode. These run as the
   unprivileged user (no root needed), use plain TCP sockets (no tun
   interface to block), and connect to raw IPs (no DNS to filter). The
   restricted nftables config accepts all TCP egress except tunnel
   interfaces and direct DNS. Closing this requires egress allowlisting,
   which is disproportionate for a personal system.

2. **`curl | sh` via raw IP** — If the user hardcodes a CDN IP address,
   the install script bypasses DNS. Most VPN `curl | sh` scripts require
   sudo to install to `/usr/bin/`, so sudo removal catches this in
   practice. A script installing only to `~/.local/bin` would work, but
   the binary is caught by the artifact gate at next enable.

3. **Renamed binaries** — A VPN binary renamed to a non-matching name
   (e.g., `work` instead of `wg`) evades the filename-based artifact
   gate. Detection by ELF-header scanning is disproportionate for the
   threat model.

The system is "friction, not a wall": it prevents impulsive bypass;
deliberate circumvention requires leaving evidence in the user's own
review ritual (`ark status`).

---

## Package Management

### Package Management Requires Elevation

No apt or dpkg grant exists in the sudoers set. The seven files in
`etc/ark/sudoers.d/` cover diagnostics, power, network recovery, netmgr,
Ark core, tools deployment, and clipboard. `apt` is not among them.

`ark enable` writes mode `focused` *and* removes the user from the sudo
group (`ark/scripts/ark/enable.py:440,457`), so no sudo path to apt
exists at all. `ark disable` is the only route back (`disable.py`,
mode `unrestricted`).

Package management is therefore a deliberate friction event, not routine
maintenance. In `focused`/`locked` it requires timelock cask credentials;
in `unrestricted` it runs through ordinary sudo membership. Both are
recoverable and both leave evidence in the user's own review ritual — and
the added-package case is caught mechanically: `ark enable` refuses to arm
if the package manifest grew since the last baseline (a versioned-kernel
rollover of a family already in the baseline is exempted and logged; see
`docs/vpn-mitigation.md`, Package Drift Detection)
(`ark/scripts/netmgr/guards.py:306-393`).

### Why Flatpak, Snap, and Nix Are Blocked

These package managers can install user-space applications without root
privileges, creating bypass vectors:

- **Flatpak** — user-space app installation — can install alternative browsers, VPN clients
- **Snap** — user-space app installation — can install alternative browsers, VPN clients
- **Nix** — user-space package manager — can install any software without sudo

If these are present on the system, they could be used to:

- Install a VPN client that bypasses DNS-level blocking
- Install an alternative browser that ignores enterprise policies
- Install proxy tools that route around the blocklist

### Ark Check

Ark should verify that flatpak, snap, and nix are not installed before
enabling focused or locked mode. If present, warn the user that these tools
can be used to circumvent the distraction blocking system.

No flatpak/snap/nix pre-flight check is implemented. The only
package-aware gate is the manifest drift check above.

---

## Development Workflow

### Podman as the Approved Path

Development needs are answered by podman, not docker. The reasons are
technical and deliberate:

1. **Docker requires sudo or polkit authorization** — the Docker daemon
   runs as root, and connecting to it requires elevated privileges. This
   creates a bypass vector if the user can manipulate Docker.

2. **Podman runs rootless by default** — the daemon (if any) runs as the
   user, and containers run without root privileges. This is safe because
   container operations don't require system-level access.

3. **Existing alias** — `docker` is aliased to `podman` in the shell
   configuration, providing compatibility without the security risks.

### Container Isolation

Development inside containers is intentionally safe because:

1. **Package installation is isolated** — `pip install`, `npm install`,
   `cargo install`, and `go install` all install to user-space directories
   inside the container. These do not affect the host system.

2. **GUI apps are notoriously hard to run inside containers** — running
   graphical applications requires X11/Wayland socket forwarding, Xauthority
   configuration, GPU passthrough, and complex display server integration.
   This is not mainstream and requires significant setup.

3. **A VPN inside a container does not affect the live system** — containers
   have their own network namespace. Traffic routing inside the container
   is isolated from the host network stack. A VPN running inside a podman
   container cannot route host traffic through the VPN.

4. **Container images are reproducible** — development environments can be
   declared in Containerfiles, ensuring consistency across sessions.

### Why This Is Safe

The combination of these factors means:

- Developers can install any packages they need (pip, npm, cargo, go)
- These packages are isolated to the container environment
- No system-level changes are possible from within the container
- The host system remains uncompromised

---

## Browser Extension Blocking

### Why Extensions Are Blocked

Browser extensions are blocked via enterprise policies to prevent:

1. **VPN extensions** — extensions like NordVPN, ExpressVPN, or ProtonVPN
   can route browser traffic through VPN tunnels, bypassing DNS-level
   blocking entirely.

2. **Proxy extensions** — extensions like Proxy SwitchyOmega or FoxyProxy
   can route traffic through proxy servers, circumventing the blocklist.

3. **Ad blocker bypasses** — some extensions can modify DNS behavior or
   intercept requests before they reach the system resolver.

### Enterprise Policy Implementation

The browser policy (`policy.json.template`) enforces:

- `"installation_mode": "blocked"` — blocks all extension installation
- `"blocked_install_message": "Only administrator-approved extensions are permitted."` — clear error message
- Only administrator-approved extensions can be installed (via `ExtensionInstallForcelist`)

This prevents the user from installing any extension that could be used to
circumvent the distraction blocking system.

---

## Daily Use Cases

These restrictions do not impact normal daily operations:

- **Coding** — editors, compilers, interpreters, git, SSH — no sudo required
- **Documents** — LibreOffice, markdown editors, PDF viewers — no sudo required
- **Video editing** — Kdenlive, DaVinci Resolve, OBS — no sudo required
- **Building software** — make, cmake, cargo, npm, pip — no sudo required
- **Web browsing** — Chrome, Brave — no sudo required
- **Email** — Thunderbird, webmail — no sudo required
- **Media playback** — mpv, music players — no sudo required

The restrictions only prevent:

- Installing new system packages (use Flatpak/AppImage/Nix instead)
- Modifying system configuration (rarely needed for daily use)
- Running `sudo blocklist` to modify the blocklist (by design)

In `locked` mode, the user is limited to pre-configured tools and user-space
applications. This is the intended behavior — the system enforces commitments
the user deliberately chose.

---

## Available in Locked Mode

Even after sudo group removal, certain diagnosis and troubleshooting tools
remain whitelisted via sudoers NOPASSWD rules. These are read-only or
recovery-focused operations that do not create bypass vectors:

- **System status** — `systemctl status`, `systemctl is-active`, `systemctl is-enabled`, `systemctl list-units`
- **Logs** — `journalctl`, `dmesg`
- **Firewall inspection** — `nft list` (read-only)
- **Network diagnostics** — `ip link set` (interface recovery)
- **WiFi radio** — `rfkill` (unblock after soft-block)
- **Service recovery** — `systemctl restart NetworkManager`, `systemctl restart dnsmasq`, `systemctl restart nftables`
- **System control** — `systemctl reboot`, `systemctl poweroff`, `systemctl suspend`
- **Immutable flag** — `chattr`/`lsattr` (managed via `immutable_lib.py`, gated by the whitelist wrapper `immutable.sh`; protected files: `/etc/resolv.conf`, `/opt/ark/mode`, cask files)
- **Clipboard** — `wl-copy`, `clipse` (run as self)
- **Internet namespace** — `inet` / `netmgr namespace` (approved allowlist only — see "netmgr — the sanctioned internet path" below)
- **Power profiles** — `powerprofilesctl set`

These tools are safe because they:

1. Cannot install new packages
2. Cannot modify system configuration
3. Cannot stop or start filtering services
4. Are either read-only or limited to specific recovery operations

---

## netmgr — the sanctioned internet path

The internet namespace (`internet-netns`) is the deliberate exception to
DNS-level restriction. Approved tools run inside an isolated network stack
with real DNS and full egress (masqueraded, bypassing the dnsmasq
allowlist), so they keep working during a focus session. Access is governed
by a root-owned command allowlist (`netns-exec-allowlist.txt`), enforced on
every namespace exec. The shell shims and aliases (`inet`, `/usr/local/bin`
shims, `podman-pull`) are non-privileged ergonomics — never the gate.

### Not a general bypass

In focused/locked modes the allowlist is frozen and cannot be widened:

- Every `netmgr namespace exec` is validated against the allowlist — a
  non-granted binary is refused regardless of how it is invoked.
- The only ways to add or remove grants (`exec-grant add/remove`) are gated
  to unrestricted mode via `require_unrestricted()`; `exec-grant deploy`
  only regenerates shims/aliases and cannot change the allowlist.
- The allowlist file is root:root 0644, and no general-root path exists in
  restricted modes (sudo group removed; sudoers grants only specific netmgr
  verbs).

This is a controlled bypass: the grant list controls *which* tools reach the
internet, not *what* those tools do.

### Network isolation only

`internet-netns` is a network namespace, nothing more. The network stack
(interfaces, routing, nftables, DNS) is isolated; the filesystem, process
tree, `/run/user/*` sockets, and environment are fully shared with the host.
There is no sandboxing beyond the allowlist and no trust boundary between
"inside" and "outside" the namespace.

**Escalation policy acceptance:** a granted tool's child processes inherit
the namespace's unrestricted network. Granting a tool with a shell,
integrated terminal, or plugin system (e.g. `opencode`'s command runner)
means accepting that everything it spawns also has unfiltered internet. The
allowlist validates the entry point only and cannot control what it spawns.

### Namespace is IPv4 only — deliberate (2026-12-16)

Do not treat missing IPv6 as an oversight or improvement opportunity
without rechecking the host first. The room has no IPv6 addresses,
routes, or NAT66 because usable IPv6 depends on router/ISP Router
Advertisements (prefix/SLAAC or DHCPv6) — outside Ark's control and
variable per router/ISP. Verified 2026-12-16: the TP-Link gateway's RA
offered a default route only, no prefix, so the host had no global IPv6
source address for NAT66 to borrow. Revisit only when the host has
native global IPv6 by default, or a required service is IPv6-only.

### Grant evaluation checklist

Before granting a new binary, assess:

1. Does it provide a shell or command-execution feature (integrated
   terminal, `:!` escapes, plugin system)? If so, subprocesses inherit
   unrestricted internet.
2. Does it need display/Wayland/D-Bus? Environment variables
   (`WAYLAND_DISPLAY`, `XDG_RUNTIME_DIR`, `DBUS_SESSION_BUS_ADDRESS`) must
   be explicitly preserved for GUI apps.
3. Does it manage containers or namespaces? Nested namespace operations can
   fail inside an existing netns and should be blocked.
4. Does the functionality justify the policy risk? There must be a concrete
   need the DNS allowlist cannot meet — the namespace is an escape hatch,
   not a default path.

### Background daemons: the systemd service path (service-hosted)

A wrapper-launched grant (allowlist, `inet` shim) is for foreground apps
you launch and quit yourself (e.g. `opencode`, qBittorrent GUI). An
always-on headless daemon belongs on the service-hosted path instead: a
root-owned systemd system unit with
`NetworkNamespacePath=/run/netns/internet-netns` (+ `After=`/`BindsTo=`)
joins the existing namespace — it creates nothing itself and bypasses
the exec allowlist, so its gate is the deployed unit file, frozen like
the allowlist while locked. One app, one path: never also grant a
service-hosted binary in the allowlist (two entry points, single-instance
conflicts). Service-hosted requires a system unit (user units imply
`PrivateUsers=` caveats), has no TTY/session environment, and is a
singleton per unit. Skeleton + deploy steps:
`docs/ark/ark-user-guide.md` "Background services in the namespace". No
app uses this path yet (2026-12-16) — parked in backlog 022.

### Why `podman` is not granted

The namespace grants full egress (real DNS + masquerade). Granting `podman`
unrestricted would be a rootless container shell with unrestricted internet,
plus a trivial proxy hop (`podman run -p` + host browser); `podman pull`-only
keeps the surface to image fetching. Raw `podman pull` fails closed in
restricted modes (no host DNS); the namespace is the sanctioned path.

### PATH contract

Shims win when `/usr/local/bin` precedes user bin dirs on PATH (the
`dotfiles/bashrc` guard). Third-party `export PATH` lines appended later can
shadow a shim with the raw binary; this is ergonomics-only, because the raw
binary fails closed in restricted modes. `exec-grant add` probes the user's
PATH and prints a warning when a new thin shim would be shadowed.

---

### Immutable flags: what they do and don't do

`chattr +i` makes a file undeletable and unwritable even by root — protecting
the ark mode state, cask credentials, and `/etc/resolv.conf` from accidental
or impulsive modification. It is **friction, not a wall**: anyone with root
(or the `CAP_LINUX_IMMUTABLE` capability) can run `chattr -i` and clear it.

- All flag operations are routed through `/opt/ark/scripts/immutable_lib.py`
  (root-only). `chattr +i` is verified with `lsattr` afterwards; a failed
  clear aborts the write before anything is mutated; a crash mid-write is
  self-healed on the next run via `*.old` promotion (triggered by deploy or
  the next cask/ark operation).
- Operator access to the flags is narrowed to the whitelist wrapper
  `/opt/ark/scripts/immutable.sh` (ops `set|clear|repair|is`), which replaces
  the blanket `NOPASSWD: /usr/bin/chattr` sudoers rule. Only the whitelisted
  paths may be touched (`/opt/ark/mode`, `/opt/ark/cask/system.cask`,
  `/opt/ark/cask/metadata.json`, `/etc/resolv.conf`); anything else is refused
  before any `chattr` call runs. All flag handling still lives in `immutable_lib.py`.
- The blocklist registry (`.blocklist-registry.json`) is **not** immutable:
  it is regenerable from public sources and written frequently, so toggling
  the flag on every write created a corruption window without real
  protection. It relies on root:root 644 + atomic rename + backup/restore.
  `cask/metadata.json` follows the same tiered-down model — write-hot
  fallback metadata with atomic replace, no `+i` at rest.

---

## Emergency Recovery

### Recovery via Ark

If the user needs to revert the system while `locked`:

1. **`ark abort` subcommand** — restores the pinned timeshift snapshot from `enable.json`
2. **No cooldown required** — the system trusts the user's intent when running `ark abort`

The abort process is designed to be fast and reliable: the snapshot is
pinned at enable time, and the restore is a single timeshift operation.

---

## Timeshift snapshot management

### Why timeshift is not whitelisted

Timeshift was originally whitelisted via sudoers NOPASSWD rules, allowing
manual snapshot/restore even after sudo group removal. This created a
bypass vector: in focused/locked mode, the user could restore a
pre-enrollment snapshot, undoing the security lockdown.

**The fix:** Remove the timeshift NOPASSWD rule from sudoers. Ark scripts
(`ark enable`, `ark disable`, `ark abort`) retain timeshift access through
their own sudoers rules, which persist after sudo group removal.

### Snapshot lifecycle

1. **Creation** — `ark enable` creates a timeshift snapshot before mutations
2. **Comment** — Each snapshot gets a descriptive comment with sequence number:

   ```text
   ark-1    (first enable)
   ark-2    (second enable)
   ark-3    (third enable)
   ```

3. **Retention** — Only the last `ARK_SNAPSHOT_RETAIN` (default: 2) ark
   snapshots are kept. Older snapshots are pruned automatically on each
   `ark enable`.
4. **Restore** — `ark abort` restores the pinned snapshot from `enable.json`

### Why not manual snapshots?

In unrestricted mode, the user has full sudo and can still run timeshift
manually. In focused/locked mode, the NOPASSWD rule is removed, making
manual timeshift operations impossible. This is by design: snapshot
management is ark-managed, not user-managed.

### Edge cases

- **Concurrent manual snapshots** — A manual snapshot taken in unrestricted
  mode before lockdown cannot be distinguished from ark snapshots by name.
  However, `ark abort` only restores the snapshot pinned in `enable.json`,
  so manual snapshots are harmless.
- **Snapshot accumulation** — The retention policy (default: 2) prevents
  unbounded snapshot growth. Old ark snapshots are pruned automatically.
