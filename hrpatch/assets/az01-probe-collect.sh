#!/bin/sh
# az01-probe-collect.sh — Stage 0b board-identity + overlay probe (READ-ONLY output).
#
# Runs on the unit as its OWN oneshot unit (az01-probe-collect.service), ordered BEFORE the
# backup gadget (the gadget's drop-in has Wants=/After= on it, NOT Requires=). systemd bounds
# it with TimeoutStartSec=20 / TimeoutStopSec=5 — there is NO `timeout` command, because stock
# BusyBox 1.33.2 has no `timeout` applet and there is no /usr/bin/timeout (v6.1 review item 1).
# If this unit fails or times out, the gadget still starts (Wants=, not Requires=), so the
# read-only eMMC disk still appears.
#
# It gathers the diagnostics that the main read-only eMMC disk cannot show — above all whether
# the tmpfs /etc,/var overlays mounted — and writes them to a RAM file that az01-backup.sh then
# exposes as a SECOND read-only LUN.
#
# IT DOES NOT TOUCH AUDIO. Loading the HG04 audio modules here could hang or oops (the 6.1
# kernel has PANIC_ON_OOPS=y / PANIC_TIMEOUT=1 → reboot → boot loop). So audio is loaded LATER
# and in isolation by az01-audio-probe, which writes its results into the RESERVED region of
# this same file (AUDIO_OFFSET).
#
# SAFETY:
#   * Output lives on tmpfs (/run), text only — never a module/firmware file — so it does
#     not touch MODULE_SIG_FORCE / LoadPin.
#   * Best-effort: every step is guarded and it always exits 0. If it writes nothing, the
#     guarded hook in az01-backup.sh simply skips the probe LUN and the eMMC disk still appears.
set -u

PROBE_DIR="${AZ01_PROBE_DIR:-/run/az01-probe}"
PROBE_IMG="${AZ01_EXTRA_LUN_FILE:-$PROBE_DIR/probe.img}"
PROBE_TXT="$PROBE_DIR/probe.txt"
SIZE_KIB="${AZ01_PROBE_SIZE_KIB:-1024}"             # tidy 1 MiB LUN
AUDIO_OFFSET_KIB="${AZ01_PROBE_AUDIO_OFFSET_KIB:-768}"   # az01-audio-probe writes here

mkdir -p "$PROBE_DIR" 2>/dev/null || true

# Materialise the LUN and its PENDING markers FIRST, so even if collection below hangs and
# systemd kills this unit at TimeoutStartSec, a probe disk still exists for the gadget to expose
# (v6.1 independent-review addition 3). The main region gets a "collecting" placeholder; the reserved region
# gets the audio PENDING marker.
dd if=/dev/zero of="$PROBE_IMG" bs=1024 count=0 seek="$SIZE_KIB" 2>/dev/null \
    || truncate -s "${SIZE_KIB}K" "$PROBE_IMG" 2>/dev/null || true
printf '=== az01 Stage 0b probe: collecting (if this persists, the collector timed out) ===\n' \
    | dd of="$PROBE_IMG" bs=1024 conv=notrunc 2>/dev/null || true
printf '=== audio probe: PENDING (az01-audio-probe runs ~3 min after boot; re-read this disk around then) ===\n' \
    | dd of="$PROBE_IMG" bs=1024 seek="$AUDIO_OFFSET_KIB" conv=notrunc 2>/dev/null || true

{
    echo "=== az01 Stage 0b probe (collected $(date 2>/dev/null)) ==="
    echo
    echo "=== uname -a ==="; uname -a 2>&1
    echo
    echo "=== /proc/device-tree/compatible ==="
    tr '\0' '\n' < /proc/device-tree/compatible 2>&1
    echo
    echo "=== /proc/mounts (overlay proof: /etc,/var should be type overlay on /run/az01-ovl; data must NOT appear) ==="
    cat /proc/mounts 2>&1
    echo
    echo "=== sound cards (/proc/asound/cards) ==="
    cat /proc/asound/cards 2>&1
    echo
    echo "=== lsmod ==="
    lsmod 2>&1
    echo
    echo "=== failed systemd units ==="
    systemctl --failed --no-legend --no-pager 2>&1
    echo
    echo "=== dmesg (FULL — early boot messages kept) ==="
    dmesg 2>&1
    echo
    echo "=== end of main section; audio results are in the reserved region at ${AUDIO_OFFSET_KIB} KiB ==="
} > "$PROBE_TXT" 2>&1 || true

# Write the collected main text into the LUN (capped so it can't run into the reserved audio
# region, which keeps its PENDING marker from above). This overwrites the "collecting"
# placeholder; if collection failed PROBE_TXT may be absent, and the placeholder stays.
if [ -f "$PROBE_TXT" ]; then
    head -c "$((AUDIO_OFFSET_KIB * 1024))" "$PROBE_TXT" 2>/dev/null \
        | dd of="$PROBE_IMG" bs=1024 conv=notrunc 2>/dev/null || true
fi

exit 0
