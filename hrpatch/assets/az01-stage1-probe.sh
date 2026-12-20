#!/bin/sh
# az01-stage1-probe.sh — Stage 1 first-boot diagnostic (READ-ONLY output).
#
# Stage 1 ships the full slim Flex userland, but the FIRST boot is a safe diagnostic boot: the
# HeadRush app's enable link is dropped, so evil.service does NOT auto-start and does NOT grab
# the USB gadget. The read-only eMMC backup gadget (az01-backup) therefore owns the UDC and
# exposes this probe's RAM file as a SECOND read-only LUN (the same mechanism Stage 0b used).
#
# What this adds over the Stage 0b probe: the reads the Stage 1 groundwork (section 6, item 3)
# said are needed to decide whether the Flex app's Qt eglfs + Mali r14p0 fbdev path will come
# up before letting the app drive it live —
#   * /dev/mali0 and /dev/fb0 exist (the app needs both, no fallback);
#   * the Mali gpuinfo / power-model node under /sys (GPU bound, devfreq state);
#   * /proc/asound/seq/clients (the ALSA sequencer, where the app finds the control surface
#     by the port name "HG04 Control Surface MIDI 1");
#   * the evil.service journal (empty on this diagnostic boot since the app is held — it is
#     read anyway so the same probe serves the later live boot, and it shows any crash).
#
# Runs as its OWN oneshot (az01-stage1-probe.service), bounded by systemd's TimeoutStartSec —
# there is NO `timeout` command (Flex BusyBox has no such applet, no /usr/bin/timeout). It
# loads NO modules and writes only text to tmpfs, so MODULE_SIG_FORCE / LoadPin are not
# implicated. Best-effort: every step guarded, always exits 0.
set -u

PROBE_DIR="${AZ01_PROBE_DIR:-/run/az01-probe}"
PROBE_IMG="${AZ01_EXTRA_LUN_FILE:-$PROBE_DIR/probe.img}"
PROBE_TXT="$PROBE_DIR/probe.txt"
SIZE_KIB="${AZ01_PROBE_SIZE_KIB:-1024}"

PROBE_WAIT_TRIES="${AZ01_PROBE_WAIT_TRIES:-24}"   # bounded wait for late devices
PROBE_WAIT_SLEEP="${AZ01_PROBE_WAIT_SLEEP:-5}"    # seconds between tries (24*5 = up to 120 s)
CARD_NAME="${AZ01_CARD_NAME:-HG04}"
SEQ_PORT="${AZ01_SEQ_PORT:-HG04 Control Surface MIDI 1}"

mkdir -p "$PROBE_DIR" 2>/dev/null || true

# Materialise the LUN + a placeholder FIRST, so even if collection hangs and systemd kills this
# unit at TimeoutStartSec, a probe disk still exists for the gadget to expose.
dd if=/dev/zero of="$PROBE_IMG" bs=1024 count=0 seek="$SIZE_KIB" 2>/dev/null \
    || truncate -s "${SIZE_KIB}K" "$PROBE_IMG" 2>/dev/null || true
printf '=== az01 Stage 1 probe: collecting (if this persists, the collector timed out) ===\n' \
    | dd of="$PROBE_IMG" bs=1024 conv=notrunc 2>/dev/null || true

# The sound card and the USB control surface appear LATE (DT codec probe; USB enumeration), so a
# probe that reads once early can wrongly report them missing (independent v7.0 review item b). Load
# the ALSA sequencer (benign; no hardware driver) and BOUNDED-wait for the HG04 card AND the seq
# port before reading. No `timeout` command — a counted sleep loop; systemd TimeoutStartSec is
# generous enough (the service sets it). The result records how long we waited.
modprobe -q snd_seq 2>/dev/null || true
modprobe -q snd_seq_midi 2>/dev/null || true
waited=0; i=0
while [ "$i" -lt "$PROBE_WAIT_TRIES" ]; do
    have_card=no; have_seq=no
    cat /proc/asound/cards 2>/dev/null | grep -q -- "$CARD_NAME" && have_card=yes
    cat /proc/asound/seq/clients 2>/dev/null | grep -qF -- "$SEQ_PORT" && have_seq=yes
    [ "$have_card" = yes ] && [ "$have_seq" = yes ] && break
    i=$((i + 1)); waited=$((i * PROBE_WAIT_SLEEP))
    sleep "$PROBE_WAIT_SLEEP"
done

{
    echo "=== az01 Stage 1 first-boot probe (collected $(date 2>/dev/null)) ==="
    echo
    echo "=== uname -a ==="; uname -a 2>&1
    echo
    echo "=== /proc/device-tree/compatible ==="
    tr '\0' '\n' < /proc/device-tree/compatible 2>&1
    echo
    echo "=== /proc/mounts (/etc,/var overlays; the data bind onto the hybrid subfolder) ==="
    cat /proc/mounts 2>&1
    echo
    echo "=== GPU: /dev/mali0 + /dev/fb0 (the app needs BOTH; no fallback) ==="
    ls -l /dev/mali0 /dev/fb0 2>&1
    echo "--- /sys/class/graphics/fb0 ---"
    cat /sys/class/graphics/fb0/name /sys/class/graphics/fb0/virtual_size 2>&1
    echo "--- Mali gpuinfo / power model (devfreq state; 'IPA init failed' = lost devfreq, not fatal) ---"
    for n in /sys/devices/platform/*gpu*/gpuinfo /sys/devices/platform/*gpu*/gpu_busy_percentage /sys/class/misc/mali0/device/gpuinfo /sys/devices/platform/ffa30000.gpu/gpuinfo /sys/kernel/debug/mali0/gpuinfo; do
        if [ -e "$n" ]; then echo "$n:"; cat "$n" 2>&1; fi
    done
    echo "--- dmesg: mali / gpu / lima / panfrost / devfreq lines ---"
    dmesg 2>&1 | grep -iE "mali|gpu|lima|panfrost|devfreq|ipa" | tail -n 60
    echo
    echo "=== DISPLAY: dmesg drm / panel / vop / dsi / backlight ==="
    dmesg 2>&1 | grep -iE "drm|panel|vop|dsi|mipi|backlight|winstar" | tail -n 60
    echo
    echo "=== card/seq bounded wait: card=$have_card seq=$have_seq after ${waited}s (${i}/${PROBE_WAIT_TRIES} tries) ==="
    echo "=== sound cards (/proc/asound/cards) ==="
    cat /proc/asound/cards 2>&1
    echo "=== ALSA sequencer clients (the app finds the control surface here by port name) ==="
    cat /proc/asound/seq/clients 2>&1
    echo
    echo "=== lsmod ==="
    lsmod 2>&1
    echo
    echo "=== failed systemd units ==="
    systemctl --failed --no-legend --no-pager 2>&1
    echo
    echo "=== evil.service status (held on this diagnostic boot: enable link dropped) ==="
    systemctl status evil.service --no-pager 2>&1 | head -n 20
    echo "=== evil.service journal (empty unless the app ran; read for the later live boot) ==="
    journalctl -u evil.service --no-pager 2>&1 | tail -n 120
    echo
    echo "=== dmesg (FULL — early boot messages kept) ==="
    dmesg 2>&1
    echo
    echo "=== end of Stage 1 probe ==="
} > "$PROBE_TXT" 2>&1 || true

# Write the collected text into the LUN (capped to the LUN size). Overwrites the placeholder;
# if collection failed PROBE_TXT may be absent, and the placeholder stays.
if [ -f "$PROBE_TXT" ]; then
    head -c "$((SIZE_KIB * 1024))" "$PROBE_TXT" 2>/dev/null \
        | dd of="$PROBE_IMG" bs=1024 conv=notrunc 2>/dev/null || true
fi

exit 0
