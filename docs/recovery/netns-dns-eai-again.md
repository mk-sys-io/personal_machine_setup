# Wrapped-app DNS failure (`EAI_AGAIN`) — incident logger runbook

> **Temporary instrumentation.** `ark-netns-probe` was added 2026-12-13 solely to
> capture the network-stack state during rare in-ns DNS failures. It is
> scheduled for review by **2027-06-13** (backlog entry 021 in
> `docs/backlog/backlog.md`): if no incident is ever captured, retirement is
> the default decision. Retirement procedure is at the end of this file.

Read this when an app launched through its netmgr shim (currently only
`opencode`, via `/usr/local/bin/opencode` → `inet`) reports:

```text
Can't reach opencode.ai. Check the network connection. (getaddrinfo EAI_AGAIN opencode.ai)
```

Exiting and relaunching only the app's front-end does not help if a
background daemon survives holding the poisoned `resolv.conf` inode;
restart the whole app (front-end + daemon) or reboot. The recurring
cause was installs before the atomic-staging fix: step 60 copied raw
templates in place over the bind-mounted `resolv.conf`, wedging every
wrapped process started before the install (see backlog 021).
Episodes also correlated with long idle / suspend, but not every time.

## What the logger does

`ark-netns-probe.timer` fires `ark-netns-probe.service` every 1 minute
(`Persistent=true`: a run missed during suspend fires immediately on
resume). Each run executes `netmgr namespace probe`, which samples
`opencode.ai` five times across ~25 s from inside `internet-netns` (via the
per-netns `/etc/resolv.conf`) plus one `github.com` control lookup —
failures arrive as intermittent bursts lasting seconds, so a single lookup
per run lands in the gaps (the 2026-12-14 cluster was missed that way).
Any failed lookup is only "suspect": if the failed domain(s) pass a confirm
lookup 3 s later, the tick logs one journal warning and opens nothing; a
failed confirm opens an incident. On the ok→fail transition the probe
writes a timestamped bundle and mirrors a bounded summary to the journal;
while failing, each run appends a snapshot section to the open bundle; on
recovery it appends a recovery section and logs one journal line.

Bundles live in `/opt/ark/logs/incidents/ns-<UTC timestamp>-<pid>.log`
(newest 10 kept; the directory is root-only — list and read it with `sudo`).
Journal: `sudo journalctl -u ark-netns-probe --no-pager`.

## Reading a bundle

Sections, in order: header (trigger, previous verdict, tick lookups,
boot-id, uptime) →
DNS triad (in-ns `getent` for `opencode.ai` and `github.com`, in-ns
`dig @1.1.1.1` / `@8.8.8.8`, host `getent`, host `dig @127.0.0.1`) →
in-ns link/route/neigh + resolv.conf + its bind mount → host veth link,
host routes, `nft list ruleset`, `net.ipv4.ip_forward`, conntrack
count/max → WiFi (`iw link`, `station dump`, `power_save`), `nmcli`,
`/proc/net/dev` counters → journal slices (suspend/resume, NetworkManager,
dnsmasq, internet-netns, nftables, kernel WiFi/PM).

Decision shortcuts:

- Header `tick_lookups` shows the burst shape at capture time: all samples
  failed = sustained outage; a minority failed = intermittent bursts (the
  2026-12-14 pattern). `github.com` failing alongside `opencode.ai` points
  at the path; only `opencode.ai` failing points at that resolver/name.
- In-ns `getent` fails but in-ns `dig` works → resolver/glbc-side, not path.
- In-ns everything fails, host `dig @127.0.0.1` works → path beyond the
  host resolver: compare in-ns link/route/neigh and host veth/NAT sections.
- Host `getent` also fails → host egress/WiFi/DNS, not namespace-specific;
  check the `iw station dump` retry/signal lines and NM journal section.
- In-ns resolv.conf shows `nameserver 127.0.0.1` → the per-netns resolv
  bind mount did not apply; expected content is the two nameservers from
  `etc/ark/resolv/internet-netns.resolv.conf`.

## Manual fallback (also the post-retirement procedure)

From a host terminal, during an episode:

```sh
sudo ip netns exec internet-netns getent hosts opencode.ai
sudo ip netns exec internet-netns ip -d addr
sudo ip netns exec internet-netns ip route
sudo ip netns exec internet-netns cat /etc/resolv.conf
ip -d link show veth-inet-host
sudo nft list ruleset
sudo journalctl --since "-30 min" -u NetworkManager -u dnsmasq -u internet-netns --no-pager
sudo ls -lat /opt/ark/logs/incidents/
sudo journalctl -u ark-netns-probe --since "-2 hours" --no-pager
```

Bisect without rebooting: exit the app, then
`sudo systemctl restart internet-netns`, relaunch. If that fixes it, the
stale state was service-owned (veth/route/resolv bind); if not, try
`sudo systemctl restart nftables` (NAT state).

Manual capture on demand (same bundle the timer would write):

```sh
sudo netmgr namespace probe --force-bundle
```

## Retirement (review by 2027-06-13, backlog 021)

Retire when the review decides the fault is understood/fixed, or when a
full cycle passes with zero confirmed incidents. Procedure:

1. `sudo systemctl disable --now ark-netns-probe.timer`
2. Remove `/etc/systemd/system/ark-netns-probe.{service,timer}`, the
   `ark-netns-probe` deploy block in `lib/60-ark-deploy.py`, the
   `namespace probe` command, and `ark/scripts/netmgr/probe.py`.
3. Keep or delete `/opt/ark/logs/incidents/` at operator discretion.
4. Mark backlog 021 resolved with the date and reason; update this
   runbook's banner to point at the resolution. The manual fallback
   section above remains valid after retirement.

Note: the `dns=` field in `netmgr namespace status` / `ark status` is
ordinary health reporting and is **not** part of this retirement — it may
stay permanently.
