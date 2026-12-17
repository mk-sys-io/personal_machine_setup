#!/bin/bash

# system-menu.sh — Rofi system menu for waybar.
# Shows Screenshot, Power, and other entries.
# Launched via on-click on the waybar custom/menu module.

ROFI_THEME="$HOME/.config/sway/rofi/config.rasi"

# --- Power profile status ---
pp_icon="󰓅"
pp_profile="balanced"

if command -v powerprofilesctl >/dev/null 2>&1; then
    pp_profile=$(powerprofilesctl get 2>/dev/null || echo "balanced")
fi

case "$pp_profile" in
    performance) pp_icon="󰓅" ;;
    balanced)    pp_icon="󰾅" ;;
    power-saver) pp_icon="󰾆" ;;
esac

# --- Night light status ---
nl_icon="󰃟"

if pgrep -x wlsunset > /dev/null 2>&1; then
    nl_status="Enabled"
else
    nl_status="Disabled"
fi

# --- Keyboard layout status (external keyboard) ---
kb_label=$(~/.config/waybar/scripts/keyboard-layout.py label 2>/dev/null || echo "unknown")

# --- Build menu ---
entries=()
entries+=("${pp_icon} Power Profile: ${pp_profile}")
entries+=("${nl_icon} Night Light: ${nl_status}")
entries+=("󰌌 Keyboard: ${kb_label}")
entries+=("󰹑 Screenshot")
entries+=("⏻ Power")

chosen=$(printf '%s\n' "${entries[@]}" | \
    rofi -dmenu -i -p "System" -theme "$ROFI_THEME" -theme-str 'listview { columns: 1; }')

[ -z "$chosen" ] && exit 0

# --- Handle selection ---
case "$chosen" in
    *"Power Profile"*)
        subchosen=$(printf '%s\n' "  performance" "  balanced" "  power-saver" | \
            rofi -dmenu -i -p "Power Profile" -theme "$ROFI_THEME" -theme-str 'listview { columns: 1; }')
        [ -z "$subchosen" ] && exit 0
        case "$subchosen" in
            *"performance") sudo powerprofilesctl set performance ;;
            *"balanced")    sudo powerprofilesctl set balanced ;;
            *"power-saver") sudo powerprofilesctl set power-saver ;;
        esac
        ;;
    *"Night Light"*)
        pkill -USR2 -f wlsunset-notify.py 2>/dev/null || \
            ~/.config/sway/scripts/wlsunset-notify.py &
        ;;
    *"Keyboard"*)
        ~/.config/waybar/scripts/keyboard-layout.py menu
        ;;
    *"Screenshot"*)
        subchosen=$(printf '%s\n' "Region" "Fullscreen" "Clipboard" | \
            rofi -dmenu -i -p "Screenshot" -theme "$ROFI_THEME" -theme-str 'listview { columns: 1; }')
        [ -z "$subchosen" ] && exit 0
        case "$subchosen" in
            "Region") ~/.config/sway/scripts/screenshot region ;;
            "Fullscreen") ~/.config/sway/scripts/screenshot full ;;
            "Clipboard") ~/.config/sway/scripts/screenshot copy ;;
        esac
        ;;
    *"Power"*)
        ~/.config/sway/scripts/power
        ;;
esac
