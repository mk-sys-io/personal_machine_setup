# Keep-alive and download-aware suspend — decisions

Status: manual Keep Alive shipped in `697b90c`; download-aware gating
implemented and deployed 2026-12-17 (qBittorrent's inhibitor lock is
confirmed at its next run with a downloading torrent). Dim (90s) and
lock (180s) were ungated from Keep Alive on 2026-12-17: they always
fire on schedule.

## Decision

- Manual suppression is a flag file in `$XDG_RUNTIME_DIR`, checked by
  the swayidle DPMS (300s) and suspend (600s) commands in
  `dotfiles/sway/scripts/autostart.sh` via `keep-alive.sh gate-dl`.
  Dim (90s) and lock (180s) are never gated. Any resume clears it
  (`after-resume` calls `keep-alive.sh off`), so auto-suspend returns
  after any wake.
- Automatic download detection uses the same `gate-dl` and gates
  **only** the 300s DPMS-off and 600s suspend timeouts. Dim (90s) and
  lock (180s) always happen on schedule, downloads or not.
- Keep Alive means "keep the machine available", not "keep the screen
  unlocked": the screen still dims and locks while it is ON. DPMS-off
  stays suppressed after the lock, so the lock screen remains lit until
  activity or unlock.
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

## Idle inhibitors (not bypassed)

Dim and lock can still be paused by app-level idle inhibitors. This is
deliberate and separate from Keep Alive:

- Sway honours Wayland idle-inhibit requests and calls
  `wlr_idle_notifier_v1_set_inhibited`
  (`sway/desktop/idle_inhibit_v1.c` in sway 1.10.1), so all swayidle
  timeouts stop while one is held.
- swayidle 1.8.0 disables all timeouts while logind reports an idle
  inhibitor (`main.c`: `get_logind_idle_inhibit`, `disable_timeouts`).
  A `sleep` inhibitor (qBittorrent) does not match.
- `wayland-pipewire-idle-inhibit` (Wayland backend,
  `dotfiles/wayland-pipewire-idle-inhibit/config.toml`) holds one
  whenever any audio plays through PipeWire.

Bypassing these would need input-idle notifications (`ext-idle-notify-v1`
v2 `get_input_idle_notification` ignores inhibitors), removing the
inhibitor apps, or patching sway. All have the same cost: video
playback would dim and lock the screen.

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

- Keep Alive ON no longer prevents dim/lock: a long media-free task
  still locks at 180s, and the lock screen stays lit because DPMS-off
  remains suppressed.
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
its localhost-free equivalents, `aria2c` becomes a regular tool,
browser downloads move out of `~/Downloads` by default, or the
idle-inhibitor policy changes (for example, video playback should no
longer protect the screen).
