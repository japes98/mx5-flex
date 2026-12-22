#!/bin/sh
# az01-stage1-probe.sh — the MX5 hardware test: a first-boot diagnostic (READ-ONLY output).
#
# The test image ships the full slim Flex userland, but its boot is a safe diagnostic boot: the
# HeadRush app's enable link is dropped, so evil.service does NOT auto-start and does NOT grab
# the USB gadget. The read-only eMMC backup gadget (az01-backup) therefore owns the UDC and
# exposes this probe's RAM file as an extra read-only LUN.
#
# THE REPORT DISK IS A TINY FAT VOLUME (label MX5REPORT) holding REPORT.TXT, so a Mac or a Windows
# PC mounts it read-only by itself and the report is an ordinary file: no administrator rights,
# no "format this disk?" pop-up. There is no mkfs here (stock BusyBox only), so the whole 1 MiB
# image is a TEMPLATE made at build time (hrpatch/fatimg.py) in which REPORT.TXT is pre-allocated
# as one contiguous, fixed-size run. This script copies the template and overwrites the file's
# data area in place (dd seek, conv=notrunc), never more than the file's fixed size. The FAT and
# the directory are never touched, so the volume is valid at every moment; the template itself
# already holds the "collecting" placeholder.
#
# WHAT IT COLLECTS, most important first (the report is capped at the file's size, so what comes
# last is what gets cut): a pass/fail line for each part; which main board this is (board_name
# from the U-Boot environment, az01 or the revised az01b, exactly as the boot script reads it),
# its board revision as HeadRush's own script reports it (AZ05<suffix> rev <rev>) and how the eMMC
# is running; the kernel command line (serials masked); failed systemd units; kernel errors and
# warnings; display/DRM connectors and the panel; GPU; ALSA cards and the sequencer; input
# devices; the eMMC's name and type (the CID's serial field masked); and last the whole kernel log.
#
# NOTHING PERSONAL leaves the MX5: every `...serial...=value` (androidboot.serialno and the like)
# and the eMMC CID's serial field are masked here, and the host sanitizes the report again.
#
# Runs as its OWN oneshot (az01-stage1-probe.service), bounded by systemd's TimeoutStartSec —
# there is NO `timeout` command (Flex BusyBox has no such applet, no /usr/bin/timeout). It
# loads NO hardware modules and writes only to tmpfs, so MODULE_SIG_FORCE / LoadPin are not
# implicated. Best-effort: every step guarded, always exits 0.
set -u

PROBE_DIR="${AZ01_PROBE_DIR:-/run/az01-probe}"
PROBE_IMG="${AZ01_EXTRA_LUN_FILE:-$PROBE_DIR/probe.img}"
PROBE_TXT="$PROBE_DIR/probe.txt"
PROBE_RAW="$PROBE_DIR/probe.raw"
TEMPLATE="${AZ01_REPORT_TEMPLATE:-/usr/lib/az01/report-template.img}"
REPORT_SEEK="${AZ01_REPORT_SEEK:-23}"     # REPORT.TXT's first 512-byte sector on the disk
REPORT_BYTES="${AZ01_REPORT_BYTES:-983040}"    # REPORT.TXT's fixed size

PROBE_WAIT_TRIES="${AZ01_PROBE_WAIT_TRIES:-24}"   # bounded wait for late devices
PROBE_WAIT_SLEEP="${AZ01_PROBE_WAIT_SLEEP:-5}"    # seconds between tries (24*5 = up to 120 s)
CARD_NAME="${AZ01_CARD_NAME:-HG04}"
SEQ_PORT="${AZ01_SEQ_PORT:-HG04 Control Surface MIDI 1}"

# Overridable roots, for the tests only.
PROC="${AZ01_PROC:-/proc}"
SYS="${AZ01_SYS:-/sys}"
DEV="${AZ01_DEV:-/dev}"
DT="$PROC/device-tree"
EMMC_NODE="${AZ01_EMMC_NODE:-dwmmc@ff0f0000}"

mkdir -p "$PROBE_DIR" 2>/dev/null || true

# Materialise the report disk FIRST (the template, placeholder included), so even if collection
# hangs and systemd kills this unit at TimeoutStartSec, a readable report disk still exists for
# the gadget to expose, and it says "collecting".
cp "$TEMPLATE" "$PROBE_IMG" 2>/dev/null || true

# Every serial-like value is masked before anything is written to the disk.
mask() {
    sed -e 's/\([A-Za-z0-9_.]*[Ss][Ee][Rr][Ii][Aa][Ll][A-Za-z0-9_.]*=\)[^ ]*/\1<masked>/g' \
        -e 's/\([Ss]erial[A-Za-z]*: *\)[^ ]*/\1<masked>/' \
        -e 's/^\(U: Uniq=\).*/\1<masked>/'
}

# The sound card and the USB control surface appear LATE (DT codec probe; USB enumeration), so a
# probe that reads once early can wrongly report them missing. Load the ALSA sequencer (benign; no
# hardware driver) and BOUNDED-wait for the HG04 card AND the seq port before reading. No `timeout`
# command — a counted sleep loop; systemd TimeoutStartSec is generous enough (the service sets
# it). The result records how long we waited.
modprobe -q snd_seq 2>/dev/null || true
modprobe -q snd_seq_midi 2>/dev/null || true
waited=0; i=0
have_card=no; have_seq=no
while [ "$i" -lt "$PROBE_WAIT_TRIES" ]; do
    have_card=no; have_seq=no
    cat "$PROC/asound/cards" 2>/dev/null | grep -q -- "$CARD_NAME" && have_card=yes
    cat "$PROC/asound/seq/clients" 2>/dev/null | grep -qF -- "$SEQ_PORT" && have_seq=yes
    [ "$have_card" = yes ] && [ "$have_seq" = yes ] && break
    i=$((i + 1)); waited=$((i * PROBE_WAIT_SLEEP))
    sleep "$PROBE_WAIT_SLEEP"
done

# ---- pass/fail for each part
r_screen=fail;   [ -e "$DEV/fb0" ] && r_screen=pass
r_graphics=fail; [ -e "$DEV/mali0" ] && r_graphics=pass
r_sound=fail;    [ "$have_card" = yes ] && r_sound=pass
r_controls=fail; [ "$have_seq" = yes ] && r_controls=pass

# ---- which main board: read the board name EXACTLY as the MX5 boot script sees it. U-Boot keeps
# its environment in the eMMC's GPT partition named "env", as NUL-separated key=value pairs behind
# a CRC header; the boot script applies rk3288-az01b.dtbo only when board_name is az01b. (The
# device tree cannot tell the boards apart: the BASE hg04 tree already has mmc-hs200-1_8v on the
# eMMC node, on every MX5.)
#   - the partition is found by its GPT NAME (sysfs; by-partlabel as a second way), never by offset
#   - it is opened READ-ONLY (dd if=...), at most 128 KiB of it
#   - ONLY the values of `board` and `board_name` are taken; no other variable leaves this pipe
#   - a value is cut to letters, digits and . _ - and to 32 characters
env_node=
for u in "$SYS"/block/mmcblk[0-9]*/mmcblk*p*/uevent; do
    [ -f "$u" ] || continue
    if grep -q '^PARTNAME=env$' "$u" 2>/dev/null; then
        n=$(grep '^DEVNAME=' "$u" 2>/dev/null | head -n 1 | sed -e 's/^DEVNAME=//')
        [ -n "$n" ] && [ -e "$DEV/$n" ] && { env_node="$DEV/$n"; break; }
    fi
done
[ -z "$env_node" ] && [ -e "$DEV/disk/by-partlabel/env" ] && env_node="$DEV/disk/by-partlabel/env"
env_partition=missing; env_board=unreadable; env_board_name=unreadable
if [ -n "$env_node" ]; then
    env_partition=found
    # skip the 4-byte CRC; NUL -> line end; drop every non-printable byte (a 5th header byte, the
    # "active" flag of a redundant environment, goes with them); stop at the environment's end
    # (an empty line = two NULs); keep the two wanted lines only.
    env_pairs=$(dd if="$env_node" bs=4 skip=1 count=32768 2>/dev/null | tr '\000' '\n' | tr -cd '\n\040-\176' \
        | sed -n -e '1{/^$/d;}' -e '/^$/q' -e p | grep -e '^board=' -e '^board_name=')
    v=$(echo "$env_pairs" | grep '^board=' | head -n 1 | sed -e 's/^board=//' | tr -cd 'A-Za-z0-9._-' | head -c 32)
    [ -n "$v" ] && env_board="$v"
    v=$(echo "$env_pairs" | grep '^board_name=' | head -n 1 | sed -e 's/^board_name=//' | tr -cd 'A-Za-z0-9._-' | head -c 32)
    [ -n "$v" ] && env_board_name="$v"
    env_pairs=
fi
board_name_words="$env_board_name (unknown board)"
[ "$env_board_name" = az01 ] && board_name_words="az01 (original)"
[ "$env_board_name" = az01b ] && board_name_words="az01b (revised)"
[ "$env_board_name" = unreadable ] && board_name_words="unreadable"

# Raw device-tree info only: it does NOT identify the board (the base tree has it on every MX5).
hs200=no; [ -e "$DT/$EMMC_NODE/mmc-hs200-1_8v" ] && hs200=yes
overlay_file=no; [ -f /boot/rk3288-az01b.dtbo ] && overlay_file=yes

# ---- board revision, read the way HeadRush's own stock script reads it: two device-tree
# properties, each of which may be absent. Shown as "AZ05<suffix> rev <rev>". Only letters, digits
# and . _ - are kept (a property ends in a NUL byte).
FDT="$SYS/firmware/devicetree/base"
pcb_board=AZ05; [ -f "$FDT/inmusic,az01-pcb-rev" ] && pcb_board=AZ01
pcb_key=az05;   [ "$pcb_board" = AZ01 ] && pcb_key=az01
pcb_rev=absent; pcb_suffix=absent; rev_word=unknown; suffix_word=
if [ -f "$FDT/inmusic,$pcb_key-pcb-rev" ]; then
    pcb_rev=$(tr -cd 'A-Za-z0-9._-' < "$FDT/inmusic,$pcb_key-pcb-rev" 2>/dev/null)
    rev_word="$pcb_rev"
fi
if [ -f "$FDT/inmusic,$pcb_key-pcb-suffix" ]; then
    pcb_suffix=$(tr -cd 'A-Za-z0-9._-' < "$FDT/inmusic,$pcb_key-pcb-suffix" 2>/dev/null)
    suffix_word="$pcb_suffix"
fi

# eMMC timing as the kernel set it (debugfs; mounted here if it is not, which changes nothing)
if [ "$SYS" = /sys ]; then
    mountpoint -q /sys/kernel/debug 2>/dev/null || mount -t debugfs none /sys/kernel/debug 2>/dev/null || true
fi
emmc_timing=unknown
for f in "$SYS"/kernel/debug/mmc*/ios; do
    [ -f "$f" ] || continue
    t=$(grep -i "timing spec" "$f" 2>/dev/null | head -n 1 | sed -e 's/^[^:]*:[ 	]*//')
    [ -n "$t" ] && { emmc_timing="$t"; break; }
done

failed_units=$(systemctl --failed --no-legend --no-pager 2>/dev/null | grep -c . 2>/dev/null)
[ -n "$failed_units" ] || failed_units=unknown

{
    echo "=== az01 Stage 1 first-boot probe v2 (collected $(date 2>/dev/null)) ==="
    echo
    echo "=== RESULT: pass/fail for each part (the app reads these lines) ==="
    echo "result screen=$r_screen"
    echo "result graphics=$r_graphics"
    echo "result sound=$r_sound"
    echo "result controls=$r_controls"
    echo "result board_name=$env_board_name"
    echo "result board=$env_board"
    echo "result env_partition=$env_partition"
    echo "result pcb=$pcb_board$suffix_word rev $rev_word"
    echo "result pcb_rev=$pcb_rev"
    echo "result pcb_suffix=$pcb_suffix"
    echo "result emmc_hs200_1_8v=$hs200"
    echo "result emmc_timing=$emmc_timing"
    echo "result board_overlay_file=$overlay_file"
    echo "result failed_units=$failed_units"
    echo "result waited=${waited}s"
    echo
    echo "=== BOARD: device-tree model + compatible ==="
    echo "board_name: $board_name_words   (from the U-Boot environment, as the boot script sees it; board=$env_board)"
    echo "board: $pcb_board$suffix_word rev $rev_word   (inmusic,$pcb_key-pcb-rev: $pcb_rev; inmusic,$pcb_key-pcb-suffix: $pcb_suffix)"
    echo "model: $(tr '\0' ' ' < "$DT/model" 2>/dev/null)"
    echo "compatible:"
    tr '\0' '\n' < "$DT/compatible" 2>&1
    echo "--- eMMC node $DT/$EMMC_NODE (raw info: mmc-hs200-1_8v present=$hs200; the base device tree has it on every MX5, so it does not identify the board) ---"
    ls "$DT/$EMMC_NODE" 2>&1
    echo "--- /boot (the overlay must be here for an az01b board) ---"
    ls -l /boot 2>&1
    echo
    echo "=== eMMC: name / type / timing (the CID's serial field is masked) ==="
    for d in "$SYS"/block/mmcblk[0-9]; do
        [ -e "$d" ] || continue
        echo "--- $d ---"
        for a in name type manfid oemid date fwrev hwrev prv rev; do
            [ -f "$d/device/$a" ] && echo "$a: $(cat "$d/device/$a" 2>/dev/null)"
        done
        # CID = 32 hex digits; digits 21-28 are the product serial number: masked
        [ -f "$d/device/cid" ] && echo "cid: $(sed -e 's/^\(.\{20\}\).\{8\}/\1XXXXXXXX/' "$d/device/cid" 2>/dev/null)"
        echo "size (512-byte sectors): $(cat "$d/size" 2>/dev/null)"
    done
    for f in "$SYS"/kernel/debug/mmc*/ios; do
        [ -f "$f" ] || continue
        echo "--- $f ---"; cat "$f" 2>&1
    done
    echo
    echo "=== kernel command line (serials masked) ==="
    cat "$PROC/cmdline" 2>&1
    echo
    echo "=== uname -a ==="; uname -a 2>&1
    echo
    echo "=== failed systemd units ==="
    systemctl --failed --no-legend --no-pager 2>&1
    echo
    echo "=== kernel log: errors and warnings only (the whole log is at the end) ==="
    dmesg 2>&1 | grep -iE "error|fail|warn|timeout|timed out|unable|cannot|can't|invalid|oops|panic|BUG|deferred|-110|-22|mmc|dwmmc" | tail -n 250
    echo
    echo "=== SCREEN + GRAPHICS: /dev/fb0 + /dev/mali0 (the app needs BOTH; no fallback) ==="
    ls -l "$DEV/mali0" "$DEV/fb0" 2>&1
    echo "--- $SYS/class/graphics/fb0 ---"
    cat "$SYS/class/graphics/fb0/name" "$SYS/class/graphics/fb0/virtual_size" 2>&1
    echo "--- DRM connectors (status / enabled / modes) ---"
    for c in "$SYS"/class/drm/card*-*; do
        [ -e "$c" ] || continue
        echo "$c: status=$(cat "$c/status" 2>/dev/null) enabled=$(cat "$c/enabled" 2>/dev/null) modes=$(tr '\n' ' ' < "$c/modes" 2>/dev/null)"
    done
    echo "--- backlight ---"
    for b in "$SYS"/class/backlight/*; do
        [ -e "$b" ] || continue
        echo "$b: brightness=$(cat "$b/brightness" 2>/dev/null) max=$(cat "$b/max_brightness" 2>/dev/null) power=$(cat "$b/bl_power" 2>/dev/null)"
    done
    echo "--- kernel log: drm / panel / vop / dsi / backlight ---"
    dmesg 2>&1 | grep -iE "drm|panel|vop|dsi|mipi|backlight|winstar|lvds|hdmi" | tail -n 80
    echo "--- Mali gpuinfo / power model (devfreq state; 'IPA init failed' = lost devfreq, not fatal) ---"
    for n in "$SYS"/devices/platform/*gpu*/gpuinfo "$SYS"/devices/platform/*gpu*/gpu_busy_percentage "$SYS"/class/misc/mali0/device/gpuinfo "$SYS"/devices/platform/ffa30000.gpu/gpuinfo "$SYS"/kernel/debug/mali0/gpuinfo; do
        if [ -e "$n" ]; then echo "$n:"; cat "$n" 2>&1; fi
    done
    echo "--- kernel log: mali / gpu / lima / panfrost / devfreq ---"
    dmesg 2>&1 | grep -iE "mali|gpu|lima|panfrost|devfreq|ipa" | tail -n 60
    echo
    echo "=== SOUND + CONTROLS ==="
    echo "=== card/seq bounded wait: card=$have_card seq=$have_seq after ${waited}s (${i}/${PROBE_WAIT_TRIES} tries) ==="
    echo "--- sound cards ($PROC/asound/cards) ---"
    cat "$PROC/asound/cards" 2>&1
    echo "--- PCM devices ---"
    cat "$PROC/asound/pcm" 2>&1
    echo "--- ALSA sequencer clients (the app finds the control surface here by port name) ---"
    cat "$PROC/asound/seq/clients" 2>&1
    echo
    echo "=== input devices ==="
    cat "$PROC/bus/input/devices" 2>&1
    echo
    echo "=== $PROC/mounts (/etc,/var overlays; the data bind onto the hybrid subfolder) ==="
    cat "$PROC/mounts" 2>&1
    echo
    echo "=== lsmod ==="
    lsmod 2>&1
    echo
    echo "=== evil.service status (held on this diagnostic boot: enable link dropped) ==="
    systemctl status evil.service --no-pager 2>&1 | head -n 20
    echo "=== evil.service journal (empty unless the app ran) ==="
    journalctl -u evil.service --no-pager 2>&1 | tail -n 120
    echo
    echo "=== kernel log (FULL — early boot messages kept; cut here first if the report is full) ==="
    dmesg 2>&1
    echo
    echo "=== end of Stage 1 probe ==="
} > "$PROBE_RAW" 2>&1 || true

mask < "$PROBE_RAW" > "$PROBE_TXT" 2>/dev/null || true
rm -f "$PROBE_RAW" 2>/dev/null || true

# Write the collected text into REPORT.TXT's data area: exactly at its first sector, and never
# more than the file's fixed size. Overwrites the placeholder; the rest of the file keeps the
# template's padding (line feeds). If collection failed PROBE_TXT may be empty or absent, and the
# placeholder stays.
if [ -s "$PROBE_TXT" ] && [ -f "$PROBE_IMG" ]; then
    head -c "$REPORT_BYTES" "$PROBE_TXT" 2>/dev/null \
        | dd of="$PROBE_IMG" bs=512 seek="$REPORT_SEEK" conv=notrunc 2>/dev/null || true
fi

exit 0
