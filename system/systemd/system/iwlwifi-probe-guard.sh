#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# iwlwifi-probe-guard — detect an iwlwifi probe timeout (-110) at boot,
# attempt the documented userspace recovery, and preserve the evidence
#
# Symptom-based self-heal: does NOT prevent the fault. It only checks whether
# a netdev appeared under the CNVi PCI function. When none did, the driver's
# probe timed out before firmware load (CSR_RESET = 0x10, no firmware line)
# and the only userspace remedy is to reprobe the PCI function.
#
# Runs as a systemd oneshot at every boot (root context — no sudo inside).
# Never fails: every error path logs and exits 0 (a failed boot unit would
# pile errors into the journal and paint `systemctl --failed` red).
# Deployed to /usr/local/sbin/ by lib/30-hardware.sh (30-hardware step).
# Runbook: docs/recovery/iwlwifi-probe-110.md
# ---------------------------------------------------------------------------

set -uo pipefail

DEV="0000:00:14.3"
PCI="/sys/bus/pci/devices/$DEV"
# systemd sets $RUNTIME_DIRECTORY (RuntimeDirectory= in the unit); the literal
# is the fallback for a manual run when the unit is not involved.
RUN_DIR="${RUNTIME_DIRECTORY:-/run/iwlwifi-guard}"
STATUS="$RUN_DIR/status"
CAP_DIR="$RUN_DIR"

log() { logger -t iwlwifi-guard "$*" 2>/dev/null || true; }

has_netdev() {
    [[ -d "$PCI/net" ]] && [[ -n "$(ls -A "$PCI/net" 2>/dev/null)" ]]
}

# wait_netdev POLLS — 0.5 s per poll; true as soon as a netdev exists.
wait_netdev() {
    local limit=$1 i=0
    while (( i < limit )); do
        has_netdev && return 0
        sleep 0.5
        i=$((i + 1))
    done
    has_netdev
}

finish() {          # finish STATE — record the outcome, never fail the boot
    local tmp="$STATUS.$$"
    if printf '%s %s\n' "$1" "$(date -Is)" >"$tmp" 2>/dev/null; then
        mv -f "$tmp" "$STATUS" 2>/dev/null || rm -f "$tmp" 2>/dev/null
    fi
    log "$1"
    exit 0
}

# Single instance: the boot unit and a manual `systemctl start` can overlap.
# Non-blocking; the holder does the work (refindplus-assert-bootorder idiom).
exec 9>/run/lock/iwlwifi-probe-guard.lock 2>/dev/null || exit 0
if ! flock -n 9; then
    log "skipped: another instance holds the lock (ppid=$PPID)"
    exit 0
fi

[[ -e "$PCI" ]] || exit 0

# udev may not have loaded the module yet; loading it is the gentlest fix.
if ! lsmod 2>/dev/null | awk '{print $1}' | grep -qx iwlwifi; then
    log "iwlwifi not loaded — modprobe iwlwifi"
    modprobe iwlwifi 2>/dev/null || true
fi

# 40 polls = 20 s. On a healthy boot the netdev already exists and this
# returns before the first sleep, so the unit costs nothing.
if wait_netdev 40; then
    finish "healthy"
fi

# ---- failure state: preserve evidence before touching anything ------------
log "no netdev under $DEV after 20 s — capturing state, then reprobing"
# Present only when systemd did not create it (manual run); harmless otherwise.
mkdir -p "$CAP_DIR" 2>/dev/null || true
dmesg 2>/dev/null | tail -200 > "$CAP_DIR/dmesg.txt"
lspci -vv -s "$DEV" > "$CAP_DIR/lspci.txt" 2>/dev/null || true
{
    printf '== iwlwifi params\n'
    for f in /sys/module/iwlwifi/parameters/*; do
        [[ -e "$f" ]] && printf '%s=%s\n' "${f##*/}" "$(cat "$f" 2>/dev/null)"
    done
    printf '== iwlwifi driver symlink\n'
    readlink -f "$PCI/driver" 2>/dev/null || true
    printf '== mei\n'
    for m in /sys/class/mei/mei*; do
        [[ -d "$m" ]] || continue
        printf '%s kind=%s\n' "${m##*/}" "$(cat "$m/kind" 2>/dev/null)"
    done
    printf '== acpi wakeup\n'
    grep -i '^CNVW' /proc/acpi/wakeup 2>/dev/null || true
    printf '== nmcli\n'
    nmcli device status 2>/dev/null || true
} > "$CAP_DIR/state.txt" 2>/dev/null || true
log "capture written: $CAP_DIR (dmesg.txt lspci.txt state.txt)"
# /run is wiped at reboot and the capture files go with it. The journal on
# this host is persistent (/var/log/journal), so the lines that identify the
# fault are copied there too. Both strings are bounded.
log "dmesg: $(dmesg 2>/dev/null | grep -i iwlwifi | tail -12 | tr '\n' '|')"
log "state: $(tr '\n' '|' <"$CAP_DIR/state.txt" 2>/dev/null)"

# ---- stage 1: PCI remove + rescan (documented recovery on these IDs) ------
if [[ -e "$PCI" ]]; then
    log "stage 1: remove + rescan"
    echo 1 > "$PCI/remove" 2>/dev/null || log "stage 1: remove failed"
    echo 1 > /sys/bus/pci/rescan 2>/dev/null || log "stage 1: rescan failed"
    wait_netdev 10 && finish "recovered:remove-rescan"
fi

# ---- stage 2: explicit driver bind ---------------------------------------
if [[ -e "$PCI" ]] && ! has_netdev; then
    log "stage 2: bind to iwlwifi"
    if [[ -w /sys/bus/pci/drivers/iwlwifi/bind ]]; then
        echo "$DEV" > /sys/bus/pci/drivers/iwlwifi/bind 2>/dev/null \
            || log "stage 2: bind failed"
    else
        log "stage 2: no writable bind node (module not loaded?)"
    fi
    wait_netdev 10 && finish "recovered:bind"
fi

# ---- stage 3: reload the module (last resort, often ineffective) ---------
log "stage 3: modprobe -r iwlmvm iwlwifi; modprobe iwlwifi"
modprobe -r iwlmvm 2>/dev/null || true
modprobe -r iwlwifi 2>/dev/null || true
modprobe iwlwifi 2>/dev/null || log "stage 3: modprobe iwlwifi failed"
wait_netdev 20 && finish "recovered:modprobe"

finish "failed"
