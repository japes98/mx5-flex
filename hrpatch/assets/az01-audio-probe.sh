#!/bin/sh
# az01-audio-probe.sh — Stage 0b: load the HG04 audio modules LATE and in ISOLATION.
#
# Triggered by az01-audio-probe.timer ~3 min after boot — i.e. long AFTER the backup disk
# is up (the service also has After=az01-backup.service) — and NOTHING waits on it. The REAL
# guarantee that audio can't stop the disk is ORDERING, not a timeout: no audio module loads
# before the disk is up (udev autoload is blocked by the /usr/lib/modprobe.d install rules,
# the collector loads nothing, and this runs only after the gadget). There is NO `timeout`
# command here — stock BusyBox 1.33.2 has no `timeout` applet and there is no /usr/bin/timeout
# (v6.1 review item 1). systemd bounds this unit with TimeoutStartSec=60 / TimeoutStopSec=5,
# but that only bounds a USERSPACE hang; a modprobe stuck in the kernel can't be killed, and a
# driver oops reboots the unit (PANIC_ON_OOPS=y, PANIC_TIMEOUT=1) — which is why this runs only
# after the disk, and why the 3-min delay gives the Mac a reliable window to read the non-audio
# probe first (v6.0 independent review a/c).
#
# The probe image lives in RAM (/run/tmpfs), so an oops-reboot ERASES it — the "ABOUT TO LOAD"
# line does NOT survive a reboot. To catch which module was in flight, the Mac must read this
# disk REPEATEDLY around the 3-min mark; the before/after flush (with a short settle sleep
# before each load) only helps a reader that catches the image while it is still live.
# Text only; best-effort; always exits 0 (v6.1 review item 3).
set -u

PROBE_DIR="${AZ01_PROBE_DIR:-/run/az01-probe}"
PROBE_IMG="${AZ01_EXTRA_LUN_FILE:-$PROBE_DIR/probe.img}"
AUDIO_OFFSET_KIB="${AZ01_PROBE_AUDIO_OFFSET_KIB:-768}"
RESERVED_KIB="${AZ01_PROBE_AUDIO_RESERVED_KIB:-256}"
MODS="${AZ01_AUDIO_MODS:-snd-soc-rockchip-i2s snd-soc-inmusic-jp07 snd-soc-rockchip-inmusic-jp07}"
out="$PROBE_DIR/audio.txt"

# flush $out into the reserved region of the probe LUN image (capped), so a reader that
# catches the live image mid-load sees the last line ("ABOUT TO LOAD x"). RAM-backed, so a
# reboot erases it — this is for a live read, not for surviving a reboot (v6.1 review item 3).
flush() {
    [ -f "$PROBE_IMG" ] || return 0
    head -c "$((RESERVED_KIB * 1024))" "$out" 2>/dev/null \
        | dd of="$PROBE_IMG" bs=1024 seek="$AUDIO_OFFSET_KIB" conv=notrunc 2>/dev/null || true
}

{
    echo "=== audio probe (ran $(date 2>/dev/null)) ==="
    echo "--- snd/soc modules before ---"; lsmod 2>&1 | grep -iE "snd|soc" || echo "(none)"
} > "$out" 2>&1 || true
flush

for m in $MODS; do
    echo "ABOUT TO LOAD: $m" >> "$out"; flush        # on disk BEFORE the risky load
    sleep 5                                           # settle: give a live reader time to catch it
    if modprobe --ignore-install "$m" 2>/tmp/az01-ap.err; then
        echo "modprobe $m: OK" >> "$out"
    else
        echo "modprobe $m: FAILED ($(cat /tmp/az01-ap.err 2>/dev/null))" >> "$out"
    fi
    flush                                             # result on disk AFTER
done

{
    echo "--- snd/soc modules after ---"; lsmod 2>&1 | grep -iE "snd|soc" || echo "(none)"
    echo "--- sound cards after ---"; cat /proc/asound/cards 2>&1
    echo "--- dmesg audio lines ---"; dmesg 2>&1 | grep -iE "asoc|i2s|snd|codec|jp07" | tail -n 80
    echo "=== end audio probe ==="
} >> "$out" 2>&1 || true
flush

exit 0
