#!/bin/bash

export NLOG_TRIGGER_JSON='{"mode":"manual","invoker":"boot","unit":null}'
if command -v notify-log-send >/dev/null 2>&1; then
	notify_log_send() { notify-log-send "$@"; }
else
	notify_log_send() { /usr/bin/notify-send "$@"; }
fi

# Kill orphaned instances from prior sway reloads
for pid in $(pgrep -f "sway/scripts/autostart.sh"); do
    [ "$pid" != "$$" ] && kill "$pid" 2>/dev/null
done
pkill -x waybar
pkill -f "waybar/scripts/music-status.py"
pkill -x swaync
pkill -x swaync-client
pkill -x sys-alert
pkill -x swayidle
pkill -f wayland-pipewire-idle-inhibit

## systemd / D-Bus environment — must be ready before any D-Bus clients launch
systemctl --user import-environment DISPLAY WAYLAND_DISPLAY SWAYSOCK XDG_CURRENT_DESKTOP XDG_RUNTIME_DIR XDG_DATA_HOME XDG_CONFIG_HOME XDG_STATE_HOME XDG_CACHE_HOME
dbus-update-activation-environment --systemd DISPLAY WAYLAND_DISPLAY SWAYSOCK XDG_CURRENT_DESKTOP XDG_RUNTIME_DIR XDG_DATA_HOME XDG_CONFIG_HOME XDG_STATE_HOME XDG_CACHE_HOME
systemctl --user start xdg-desktop-portal xdg-desktop-portal-wlr xdg-desktop-portal-gtk

## GNOME Keyring secret service (org.freedesktop.secrets) — Option C policy
## Assumption: operator stores ZERO secrets here (browser managers disabled,
## Bitwarden external; no Zed login/AI). Silence comes from a
## blank-password Default keyring (set once AFTER single-daemon verified:
## backup + delete Default.keyring, next prompt -> leave empty), NOT from PAM
## auto-unlock — so no manual start and no PAM wiring by design. Single owner
## is the systemd socket units (gnome-keyring-daemon.service/.socket); the
## rival is systemd-xdg-autostart-generator (NOT ignored by Sway — masked via
## dotfiles/autostart/*.desktop Hidden=true, deployed by make dotfiles), and
## a manual `gnome-keyring-daemon --start` here races the socket unit
## (discover_other_daemon: 1 / already initialized, seen 2026-09-30) while
## its exports never reach the session (import-environment runs above, once).
## REVISIT TRIGGER: first saved browser password OR Zed sign-in ->
## abandon C (see lib/40-system_config.sh header for the `login` migration).

## GTK dark theme — re-applied on every sway start so all GTK apps (incl.
## Chromium/Brave native UI, which queries the portal color-scheme) inherit it
gsettings set org.gnome.desktop.interface color-scheme prefer-dark 2>/dev/null || true
gsettings set org.gnome.desktop.interface gtk-theme Adwaita-dark 2>/dev/null || true

# Autostart applications
## Notification daemon
swaync -c ~/.config/sway/swaync/config.json -s ~/.config/sway/swaync/style.css &

## Let swaync register on D-Bus before waybar queries it
sleep 1

## Status bar
waybar -c ~/.config/sway/waybar/config-glyphs -s ~/.config/sway/waybar/style-glyphs.css &

## System tray / polkit
lxpolkit &

## clipse listener daemon — records clipboard history for the TUI picker.
## `clipse -listen` exits after spawning two DETACHED `wl-paste --watch ...
## clipse --wl-store` listeners. Restarted unconditionally on every reload:
## -listen's internal KillExisting reaps stragglers so the count converges
## back to 2 (never stacks; also covers partial death). The restart
## re-delivers the current selection, but with allowDuplicates:false that
## adds no unseen ident, so the toast watcher (seen-set predicate) stays
## silent. Unconditional restart also picks up config.json changes
## (e.g. maxHistory) without manual intervention.
clipse -listen &
sleep 1

## "Copied" toast watcher — reacts to clipse's OWN history via inotifywait
## (exe = inotifywait, invisible to clipse -listen's KillExisting() → survives).
## Unconditional kill-then-start on every reload: a fresh watcher seeds its
## seen-set from live history with no toast, so restarts are silent by
## construction (only genuinely new arrivals toast). Scoped pkill patterns
## keep exactly one instance: the script plus its persistent inotifywait -m
## child (which would otherwise linger and double-toast on the next copy).
## Ordered after the clipse restart so the seed reflects post-restart history.
pkill -f "sway/scripts/clipboard-toast.py" 2>/dev/null || true
pkill -f "sway/scripts/clipboard-toast.sh" 2>/dev/null || true  # legacy bash predecessor — drop once deployed everywhere
pkill -f "inotifywait.*clipse" 2>/dev/null || true
setsid ~/.config/sway/scripts/clipboard-toast.py &>/dev/null &

## System alert monitor (temp, VRAM)
~/.config/sway/scripts/sys-alert &
notify_log_send -a "system-monitors" -t 3000 -u low "System Monitors" "Active: GPU temp, VRAM usage, CPU temperature"

## Audio-based idle inhibition — prevents swayidle from firing while any
## PipeWire stream is active (replaces the old idle-guard.sh audio checks)
XDG_RUNTIME_DIR=/run/user/$(id -u)
export XDG_RUNTIME_DIR
export WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-wayland-1}
SWAYSOCK=${SWAYSOCK:-$(ls /tmp/sway-ipc."$(id -u)".*.sock 2>/dev/null | head -1)}
export SWAYSOCK
"$HOME/.cargo/bin/wayland-pipewire-idle-inhibit" &

## Idle management (dim, lock, DPMS, suspend) — timeouts gated by
## keep-alive.sh (flag in $XDG_RUNTIME_DIR); before-sleep stays ungated
## so lid/manual suspend still locks while keep-alive is ON, and
## after-resume clears the flag on ANY resume (lid/key/direct/menu).
## DPMS/suspend use gate-dl: additionally suppressed while downloading
## (browser .crdownload, curl/wget/yt-dlp, qBittorrent downloading lock)
swayidle -w \
    timeout 90   "$HOME/.config/sway/scripts/keep-alive.sh gate '$HOME/.config/sway/scripts/brightness-dim.sh dim'" \
                   resume "$HOME/.config/sway/scripts/brightness-dim.sh restore" \
    timeout 180  "$HOME/.config/sway/scripts/keep-alive.sh gate 'pidof gtklock || gtklock -d'" \
    timeout 300  "$HOME/.config/sway/scripts/keep-alive.sh gate-dl 'swaymsg \"output * dpms off\"'" \
                   resume 'swaymsg "output * dpms on"' \
    timeout 600  "$HOME/.config/sway/scripts/keep-alive.sh gate-dl 'sudo systemctl suspend'" \
    before-sleep 'pidof gtklock || gtklock -d' \
    after-resume "$HOME/.config/sway/scripts/keep-alive.sh off; swaymsg \"output * enable\"" &

## Bluetooth
## Note: BT starts off at every boot — the radio stays soft-blocked
## (Debian default). Blueman won't auto-power it on.
## Use the Blueman tray icon to turn it on when needed.
gsettings set org.blueman.plugins.powermanager auto-power-on false 2>/dev/null || true
blueman-applet &
## Bluetooth idle monitor — powers off after 3 min with no connected devices
systemctl --user enable --now bluetooth-idle-monitor.timer 2>/dev/null || true
## MPRIS mutual-exclusivity watcher — pause other players when one starts
systemctl --user enable --now mpris-exclusive.service 2>/dev/null || true
## notification-logging — temporary debug system (see docs/notification-debugging.md §9)
## Re-run on every sway reload (autostart is exec_always) so units follow repo state.
## notify-health.service is the sole permanent component; the other three are temporary.
mkdir -p "$HOME/.local/state"
systemctl --user daemon-reload >/dev/null 2>&1 || true
for _nu in notify-observe.service notify-swaync-sub.service notify-health.service notify-reconcile.timer; do
    systemctl --user enable --now "$_nu" 2>>"$HOME/.local/state/notify-startup.log" || true
done
