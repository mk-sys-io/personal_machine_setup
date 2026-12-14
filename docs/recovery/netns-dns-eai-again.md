# Wrapped-app DNS failure (`EAI_AGAIN`) — runbook

> **Resolved 2026-12-14.** The recurring cause was installs (see
> "Cause and fix" below), fixed in the deploy path. The temporary
> `ark-netns-probe` incident logger added 2026-12-13 to capture the fault
> live was retired the same day — it never captured a bundle, and as a
> fresh-process prober it was structurally blind to this fault class.
> The manual fallback below remains the procedure if it ever recurs.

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

## Cause and fix

Step 60's `deploy_file` copied files with `cp`, truncating destinations
in place. For templated files the raw source always differs from the
rendered deployment, so every install overwrote live rendered files
with raw `{{ .Env... }}` text. For the per-netns `resolv.conf` that
meant the inode bind-mounted by already-running wrapped apps was
rewritten with garbage nameserver lines; step 61's later atomic
re-render replaced only the path, leaving those processes pinned to
the garbage inode until restarted. Fresh processes were healthy
throughout, which is why relaunching only the front-end (its `serve`
daemon survives, still pinned) did not help and rebooting did.

Fixed by atomic staging in `deploy_file` (changed bytes install via a
temp in the destination directory + rename; live inodes are never
truncated) and rendering staged templates inside 60 before
`daemon-reload`. Confirmed live 2026-12-14: `--only 60` with a session
running left background fetches clean. Full evidence trail: backlog
entry 021 in `docs/backlog/backlog.md`.

## Decision shortcuts

Read the manual evidence against these:

- In-ns `getent` fails but in-ns `dig` works → resolver/glibc-side, not path.
- In-ns everything fails, host `dig @127.0.0.1` works → path beyond the
  host resolver: compare in-ns link/route/neigh and host veth/NAT state.
- Host `getent` also fails → host egress/WiFi/DNS, not namespace-specific;
  check the `iw station dump` retry/signal lines and NM journal section.
- In-ns resolv.conf shows `nameserver 127.0.0.1` → the per-netns resolv
  bind mount did not apply; expected content is the two nameservers from
  `etc/ark/resolv/internet-netns.resolv.conf`. Literal `{{ .Env... }}`
  nameserver lines → a pre-fix install poisoned the pinned inode;
  restart the whole app (front-end + daemon).

## Manual fallback

From a host terminal, during an episode:

```sh
sudo ip netns exec internet-netns getent hosts opencode.ai
sudo ip netns exec internet-netns dig @1.1.1.1 opencode.ai +short
dig @127.0.0.1 opencode.ai +short
sudo ip netns exec internet-netns ip -d addr
sudo ip netns exec internet-netns ip route
sudo ip netns exec internet-netns cat /etc/resolv.conf
ip -d link show veth-inet-host
sudo nft list ruleset
sudo journalctl --since "-30 min" -u NetworkManager -u dnsmasq -u internet-netns --no-pager
```

Bisect without rebooting: exit the app, then
`sudo systemctl restart internet-netns`, relaunch. If that fixes it, the
stale state was service-owned (veth/route/resolv bind); if not, try
`sudo systemctl restart nftables` (NAT state).

## Retirement (done 2026-12-14, backlog 021)

Completed ahead of the 2027-06-13 review date once the cause was fixed
and live-confirmed: timer disabled and units removed from the live
system, deploy block / `namespace probe` command / `probe.py` deleted
from the repo, backlog 021 resolved. No incident bundles were ever
captured (the incidents directory was never created), so nothing
remained to clean up there. On a fresh machine nothing deploys the
logger anymore; on this one, re-running the removal steps is a no-op.

Note: the `dns=` field in `netmgr namespace status` / `ark status` is
ordinary health reporting and is **not** part of this retirement — it may
stay permanently.
