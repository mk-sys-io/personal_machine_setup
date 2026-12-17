#!/bin/bash
# keep-alive-status.sh — Waybar JSON for the Keep Alive indicator.
#
# Visible only while Keep Alive is ON (empty text when OFF). The state
# is owned by ~/.config/sway/scripts/keep-alive.sh; this script only
# renders it. The coffee glyph is Nerd Font U+F0F4.

state=$("$HOME/.config/sway/scripts/keep-alive.sh" status 2>/dev/null) || state=OFF

if [ "$state" = "ON" ]; then
	printf '%s\n' '{"text":"\uf0f4","tooltip":"Keep Alive: ON\nDPMS-off and suspend paused\nScreen still dims and locks\nClick to turn off","class":"on"}'
else
	printf '%s\n' '{"text":"","class":"off"}'
fi
