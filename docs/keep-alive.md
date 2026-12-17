# Keep-alive and download-aware suspend — decisions

Status: manual Keep Alive shipped in `697b90c`; download-aware gating
implemented and deployed 2026-12-17 (qBittorrent's inhibitor lock is
confirmed at its next run with a downloading torrent).

## Decision

- Manual suppression is a flag file in `$XDG_RUNTIME_DIR`, checked by
  the swayidle timeout commands in `dotfiles/sway/scripts/autostart.sh`
  via `keep-alive.sh gate`. Any resume clears it (`after-resume`
  calls `keep-alive.sh off`), so auto-suspend returns after any wake.
- Automatic download detection uses the sibling `gate-dl` and gates
  **only** the 300s DPMS-off and 600s suspend timeouts. Dim (90s) and
  lock (180s) still happen on schedule during downloads.
- A download is any of: a `*.crdownload` under `~/Downloads`
  (Brave/Chrome), a running `curl`/`wget`/`yt-dlp` process, or
  qBittorrent holding its logind sleep lock. Detector errors fail
  open (treated as “no download”).
- qBittorrent counts only when *downloading*: its own
  `PreventFromSuspendWhenDownloading` (seeded `true`) with
  `PreventFromSuspendWhenSeeding=false`. Seeding alone never blocks.
- qBittorrent policy keys are carried by
  `dotfiles/qbittorrent/qBittorrent.conf` and merged into the live
  config by `make dotfiles` (merge-if-absent, correct capitalised
  path, skipped while qBittorrent runs). The app owns the file
  afterwards; present values are never overwritten.

## Why

- Ark's polkit rule denied user logind `Inhibit()` calls box-wide
  before this change, so
  inhibitor locks alone cannot implement this — and qBittorrent's
  built-in *sleep* lock does not stop swayidle's DPMS timeout anyway.
  Hence: gate at the swayidle command level, let qBittorrent's lock
  be one detector input, and exempt the
  `org.freedesktop.login1.inhibit-block-sleep` action in
  `etc/ark/polkit/99-ark-polkit.rules` so that lock can exist. The
  rule matches sleep only, but polkit's imply chain (sleep implies
  idle) also permits idle inhibitors; shutdown/reboot inhibitors
  remain denied.
- Rejected: WebUI API polling — reliable, but adds a listening
  server and one-time GUI setup for no better distinction.
  `ss` traffic rates — cannot separate downloading from seeding or
  stalled torrents, and miss UDP. Browser History DB — locked while
  the browser runs, racy to copy. Browser extension — accurate but
  heavy. Full `qBittorrent.conf` overwrite — clobbers runtime-owned
  keys. Force-overwrite merge — would undo later GUI choices.

## Suspend while downloading (any mode)

- qBittorrent holds its logind sleep lock while any torrent is
  unfinished and not paused (state-based, includes 0 B/s stalled
  torrents, rechecked ~60s). While held, manual Suspend is refused by
  logind (systemd 257 binds `block` locks for privileged callers too)
  and `gate-dl` suppresses DPMS/suspend. Escapes: pause or close
  qBittorrent, or close the lid (`LidSwitchIgnoreInhibited` defaults
  to `yes`, no local override). A stalled torrent can hold the lock
  indefinitely; the gate cannot release it.
- Ark focused mode does not break qBittorrent: it is a sanctioned
  netns app (`etc/ark/netns-exec-allowlist.txt`) and focused mode only
  freezes the allowlist. Tighter DNS/network filtering can make stalls
  more likely, but the lock behaviour is identical in every mode.
- The polkit sleep exemption is not mode-aware: in focused/locked mode
  own-user processes can still hold sleep inhibitors and, via the
  imply chain, idle inhibitors (which also suppress the 180s lock).
  Shutdown/reboot inhibitors remain denied. Ark's timelock uses
  CLOCK_BOOTTIME, so suspended time counts whether or not suspend is
  delayed.

## Accepted costs

- The polkit exemption lets any user process block sleep (and, via
  the imply chain, idle) via `systemd-inhibit --what=sleep`.
- A paused browser download's leftover `.crdownload` blocks
  DPMS/suspend until resumed or cancelled.
- Shell coverage is only the three named tools, by presence.
- qBittorrent lock state can lag torrent changes by ~60s; a swayidle
  timeout suppressed once per idle period does not re-fire when the
  download ends mid-idle.

## Operator deploy (done on this host 2026-12-17; kept for fresh machines)

```bash
./install.py --only 60,61   # deploy the polkit exemption
# fully close qBittorrent, then:
make dotfiles               # seed/merge qBittorrent policy keys
# reopen qBittorrent afterwards
```

## Revisit if

Polkit posture changes, qBittorrent drops the built-in inhibitor or
its localhost-free equivalents, `aria2c` becomes a regular tool, or
browser downloads move out of `~/Downloads` by default.
