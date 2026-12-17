#!/bin/bash
# keep-alive.sh — suppress swayidle's idle timeouts while ON
#
# Usage:
#   keep-alive.sh [toggle]   Flip state (default), notify on change
#   keep-alive.sh on|off     Force state, notify only on change
#   keep-alive.sh status     Print ON or OFF (power menu label)
#   keep-alive.sh gate CMD   Run shell-string CMD only while OFF (swayidle hook)
#
# State is the flag file $XDG_RUNTIME_DIR/keep-alive: it survives sway
# reload, and vanishes at logout/reboot (per-session tmpfs) with no
# cleanup. autostart.sh wraps every swayidle timeout command in `gate`
# and calls `off` from after-resume, so ANY resume (lid, sleep key,
# hibernate, direct or menu suspend) clears the flag; before-sleep
# stays ungated so lid/manual suspend still locks while ON. Manual
# suspend paths deliberately do NOT clear the flag themselves: a
# failed suspend then leaves state unchanged (callers notify).
# Known quirk: swayidle fires each timeout once per idle period, so
# toggling OFF mid-idle takes effect after the next activity->idle
# cycle. Keep-alive never blocks lid-close or manual suspend.

RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
FLAG="${RUNTIME_DIR}/keep-alive"

usage() {
	echo "Usage: keep-alive.sh [toggle|on|off|status|gate CMD]" >&2
}

export NLOG_TRIGGER_JSON='{"mode":"manual","invoker":"script-chain","unit":null}'
notify_log_send() {
	if command -v notify-log-send >/dev/null 2>&1; then
		notify-log-send "$@"
	else
		/usr/bin/notify-send "$@"
	fi
}

notify_failed() {
	notify_log_send -a keep-alive -t 5000 -u critical \
		"Keep Alive: failed" "$1" || true
}

# Mutators serialise on the flag lock; gate/status stay lock-free reads.
# The touch pre-check turns an unwritable runtime dir into a notified
# exit 1 (a failed exec redirection would kill the shell silently).
lock() {
	mkdir -p "${RUNTIME_DIR}" 2>/dev/null
	if ! touch "${FLAG}.lock" 2>/dev/null; then
		echo "keep-alive: cannot write ${FLAG}.lock" >&2
		notify_failed "Cannot write ${FLAG}.lock — state unchanged" || true
		exit 1
	fi
	exec 9>"${FLAG}.lock"
	flock -n 9 || {
		echo "keep-alive: another instance holds ${FLAG}.lock" >&2
		notify_failed "Another keep-alive change is in progress — state unchanged" || true
		exit 1
	}
}

turn_on() {
	if ! mkdir -p "${RUNTIME_DIR}" || ! touch "${FLAG}"; then
		echo "keep-alive: cannot create ${FLAG}" >&2
		return 1
	fi
	# Undo an already-engaged dim/blank; an active lock needs a normal unlock.
	"$HOME/.config/sway/scripts/brightness-dim.sh" restore 2>/dev/null || true
	swaymsg "output * dpms on" >/dev/null 2>&1 || true
}

turn_off() {
	rm -f "${FLAG}"
}

# set_state <on|off>: notify only when the state actually changes;
# a failed turn_on notifies and returns 1 with state unchanged.
set_state() {
	local want="$1" current
	if [ -f "${FLAG}" ]; then current="on"; else current="off"; fi
	[ "${want}" = "${current}" ] && return 0
	lock
	if [ -f "${FLAG}" ]; then current="on"; else current="off"; fi
	[ "${want}" = "${current}" ] && return 0
	if [ "${want}" = "on" ]; then
		if ! turn_on; then
			notify_failed "Cannot create ${FLAG} — state unchanged (OFF)" || true
			return 1
		fi
		notify_log_send -a keep-alive -t 3000 -u low \
			"Keep Alive: ON" \
			"Auto dim/lock/suspend disabled until toggled off, any suspend/resume, or reboot" || true
	else
		turn_off
		notify_log_send -a keep-alive -t 3000 -u low \
			"Keep Alive: OFF" \
			"Auto dim/lock/suspend resumed" || true
	fi
}

case "${1:-toggle}" in
	toggle)
		if [ -f "${FLAG}" ]; then
			set_state off || exit 1
		else
			set_state on || exit 1
		fi
		;;
	on) set_state on || exit 1 ;;
	off) set_state off || exit 1 ;;
	status)
		if [ -f "${FLAG}" ]; then echo "ON"; else echo "OFF"; fi
		;;
	gate)
		[ $# -eq 2 ] || { usage; exit 2; }
		[ -f "${FLAG}" ] && exit 0
		exec /bin/sh -c "$2"
		;;
	-h | --help)
		usage
		;;
	*)
		usage
		exit 2
		;;
esac
