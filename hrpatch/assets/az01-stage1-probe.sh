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
# is running; the names of the U-Boot environment's variables and its seven boot variables;
# whether the data partition's hybrid folder was bound; the kernel command line (serials masked); failed systemd units; kernel errors and
# warnings; display/DRM connectors and the panel; GPU; ALSA cards and the sequencer; input
# devices; the eMMC's name and type (the CID's serial field masked); the data partition's space
# and its names one level deep (never contents); and last the whole kernel log.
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
PROBE_HEAD="$PROBE_DIR/probe.head"
PROBE_DATA="$PROBE_DIR/probe.data"
PROBE_PREV="$PROBE_DIR/probe.prev"
PROBE_TAIL="$PROBE_DIR/probe.tail"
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

# One Qt line the app repeats hundreds of times says nothing: left out wherever the journal is shown.
PREV_NOISE="QCoreApplication::postEvent: Unexpected null receiver"

mkdir -p "$PROBE_DIR" 2>/dev/null || true

# Materialise the report disk FIRST (the template, placeholder included), so even if collection
# hangs and systemd kills this unit at TimeoutStartSec, a readable report disk still exists for
# the gadget to expose, and it says "collecting".
cp "$TEMPLATE" "$PROBE_IMG" 2>/dev/null || true

# Every serial-like value is masked before anything is written to the disk.
mask() {
    sed -e 's/\([A-Za-z0-9_.]*[Ss][Ee][Rr][Ii][Aa][Ll][A-Za-z0-9_.]*=\)[^ ]*/\1<masked>/g' \
        -e 's/\([Ss]erial[A-Za-z]*: *\)[^ ]*/\1<masked>/' \
        -e 's/^\(U: Uniq=\).*/\1<masked>/' \
        -e 's/\([Ss]erial#=\)[^ ;]*/\1<masked>/g' \
        -e 's/\(setenv  *[A-Za-z0-9_.]*[Ss]erial[A-Za-z0-9_.#]*  *\)[^ ;]*/\1<masked>/g'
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
#   - `board` and `board_name` are cut to letters, digits and . _ - and to 32 characters
#   - besides those two, the report gets the NAMES of the variables (no values) and the values of
#     exactly: bootcmd bootargs boot_targets boot_scripts boot_prefixes fdtfile az01_bootcmd
#     (what decides how the MX5 boots; an earlier firmware mod may have changed them, and
#     HeadRush's updater does not rewrite the environment). No other value leaves this script:
#     the environment is held in a shell variable only, never in a file, and is dropped at once.
env_node=
for u in "$SYS"/block/mmcblk[0-9]*/mmcblk*p*/uevent; do
    [ -f "$u" ] || continue
    if grep -q '^PARTNAME=env$' "$u" 2>/dev/null; then
        n=$(grep '^DEVNAME=' "$u" 2>/dev/null | head -n 1 | sed -e 's/^DEVNAME=//')
        [ -n "$n" ] && [ -e "$DEV/$n" ] && { env_node="$DEV/$n"; break; }
    fi
done
[ -z "$env_node" ] && [ -e "$DEV/disk/by-partlabel/env" ] && env_node="$DEV/disk/by-partlabel/env"
env_partition=missing; env_board=unreadable; env_board_name=unreadable; env_keys=unreadable; env_boot=
if [ -n "$env_node" ]; then
    env_partition=found
    # skip the 4-byte CRC; NUL -> line end; drop every non-printable byte (a 5th header byte, the
    # "active" flag of a redundant environment, goes with them); stop at the environment's end
    # (an empty line = two NULs).
    env_all=$(dd if="$env_node" bs=4 skip=1 count=32768 2>/dev/null | tr '\000' '\n' | tr -cd '\n\040-\176' \
        | sed -n -e '1{/^$/d;}' -e '/^$/q' -e p)
    v=$(printf '%s\n' "$env_all" | grep '^board=' | head -n 1 | sed -e 's/^board=//' | tr -cd 'A-Za-z0-9._-' | head -c 32)
    [ -n "$v" ] && env_board="$v"
    v=$(printf '%s\n' "$env_all" | grep '^board_name=' | head -n 1 | sed -e 's/^board_name=//' | tr -cd 'A-Za-z0-9._-' | head -c 32)
    [ -n "$v" ] && env_board_name="$v"
    # the variables' NAMES only, sorted, on one line
    v=$(printf '%s\n' "$env_all" | sed -n -e 's/^\([A-Za-z0-9_.:#+-]\{1,64\}\)=.*/\1/p' | sort | head -n 400 | tr '\n' ' ' | sed -e 's/ $//')
    [ -n "$v" ] && env_keys="$v"
    # the values of the seven boot variables, each cut to 2000 characters
    env_boot=$(printf '%s\n' "$env_all" | grep -e '^bootcmd=' -e '^bootargs=' -e '^boot_targets=' -e '^boot_scripts=' \
        -e '^boot_prefixes=' -e '^fdtfile=' -e '^az01_bootcmd=' | sed -e 's/^\(.\{2000\}\).*/\1 [cut]/')
    env_all=
fi
board_name_words="$env_board_name (unknown board)"
[ "$env_board_name" = az01 ] && board_name_words="az01 (original)"
[ "$env_board_name" = az01b ] && board_name_words="az01b (revised)"
[ "$env_board_name" = unreadable ] && board_name_words="unreadable"

# Raw device-tree info only: it does NOT identify the board (the base tree has it on every MX5).
hs200=no; [ -e "$DT/$EMMC_NODE/mmc-hs200-1_8v" ] && hs200=yes
overlay_file=no; [ -f /boot/rk3288-az01b.dtbo ] && overlay_file=yes

# ---- board revision: device-tree properties, each of which may be absent. Two families exist:
#   inmusic,az01-pcb-rev    what the Flex Prime app and the MX5's own info screen show, as
#                           "BRev. <rev>": the one users know, so it leads
#   inmusic,az05-pcb-rev    (+ -pcb-suffix) what HeadRush's stock script reads, "AZ05<suffix> rev <rev>"
# Both are reported, never one in the other's place. Only letters, digits and . _ - are kept (a
# property ends in a NUL byte).
FDT="$SYS/firmware/devicetree/base"
brev=absent; brev_suffix=absent
[ -e "$FDT/inmusic,az01-pcb-rev" ] && brev=$(tr -cd 'A-Za-z0-9._-' < "$FDT/inmusic,az01-pcb-rev" 2>/dev/null)
[ -e "$FDT/inmusic,az01-pcb-suffix" ] && brev_suffix=$(tr -cd 'A-Za-z0-9._-' < "$FDT/inmusic,az01-pcb-suffix" 2>/dev/null)
[ -n "$brev" ] || brev=empty
[ -n "$brev_suffix" ] || brev_suffix=empty
brev_words="BRev. $brev"
[ "$brev" = absent ] && brev_words="BRev. not reported"
pcb_board=AZ05
pcb_key=az05
pcb_rev=absent; pcb_suffix=absent; rev_word=unknown; suffix_word=
if [ -e "$FDT/inmusic,$pcb_key-pcb-rev" ]; then
    pcb_rev=$(tr -cd 'A-Za-z0-9._-' < "$FDT/inmusic,$pcb_key-pcb-rev" 2>/dev/null)
    rev_word="$pcb_rev"
fi
if [ -e "$FDT/inmusic,$pcb_key-pcb-suffix" ]; then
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

# ---- the data partition, as the test system mounted it. HeadRush's updater rewrites only the
# system, so what an earlier firmware mod left on the data partition survives it. The paths are
# read from the bind script itself (hrpatch/hybrid.py writes them there).
BIND_SCRIPT="${AZ01_BIND_SCRIPT:-/usr/local/sbin/az01-hybrid-data.sh}"
DATA_STAGE=$(sed -n -e 's/^STAGE="\(.*\)"$/\1/p' "$BIND_SCRIPT" 2>/dev/null | head -n 1)
DATA_MP=$(sed -n -e 's/^MP="\(.*\)"$/\1/p' "$BIND_SCRIPT" 2>/dev/null | head -n 1)
DATA_NS=$(sed -n -e 's/^NS="\(.*\)"$/\1/p' "$BIND_SCRIPT" 2>/dev/null | head -n 1)
[ -n "$DATA_STAGE" ] || DATA_STAGE=/mnt/az01-data
[ -n "$DATA_MP" ] || DATA_MP=/data
[ -n "$DATA_NS" ] || DATA_NS=hybrid
DATA_STAGE="${AZ01_DATA_STAGE:-$DATA_STAGE}"
DATA_MP="${AZ01_DATA_MP:-$DATA_MP}"
data_staged=no; grep -q -- " $DATA_STAGE " "$PROC/mounts" 2>/dev/null && data_staged=yes
hybrid_bind=no; grep -q -- " $DATA_MP " "$PROC/mounts" 2>/dev/null && [ "$data_staged" = yes ] && [ -d "$DATA_STAGE/$DATA_NS" ] && hybrid_bind=yes
hybrid_service=$(systemctl show -p ActiveState -p Result az01-hybrid-data.service 2>/dev/null | tr '\n' ' ' | sed -e 's/ $//')
[ -n "$hybrid_service" ] || hybrid_service=unknown
# Free space is the main risk of leftovers: at its first start Flex makes its USB transfer image
# in the hybrid folder, and the firmware's own guard (az01-hybrid-usb-guard) holds the app back
# when there is not enough room. So: the partition's size, used and free space (1K blocks; one
# statfs, nothing is walked), and whether that image and its flag are already there.
data_total_kb=unknown; data_used_kb=unknown; data_free_kb=unknown
usb_img=no; usb_flag=no; usb_img_kb=0
if [ "$data_staged" = yes ]; then
    v=$(df -k -P "$DATA_STAGE" 2>/dev/null | tail -n 1 | awk '{ print $(NF-4) " " $(NF-3) " " $(NF-2) }' | tr -cd '0-9 ')
    set -- $v
    if [ "$#" -eq 3 ]; then data_total_kb="$1"; data_used_kb="$2"; data_free_kb="$3"; fi
    [ -e "$DATA_STAGE/$DATA_NS/Evil/new_usb_flag" ] && usb_flag=yes
    if [ -e "$DATA_STAGE/$DATA_NS/Evil/usb.img" ]; then
        usb_img=yes
        v=$(du -k -s "$DATA_STAGE/$DATA_NS/Evil/usb.img" 2>/dev/null | awk '{ print $1 }' | head -n 1 | tr -cd '0-9')
        [ -n "$v" ] && usb_img_kb="$v"
    fi
fi

# ---- room for Flex Prime's first start. The same sum the firmware's own guard does
# (az01-hybrid-usb-guard): what a non-root user may use (df -m -P, column 4), plus what an old
# hybrid usb.img without its flag would give back, against the floor. And what eats the space on
# most MX5s: the STOCK usb.img, which stock 2.1+ makes 2600 MiB and fully allocated. Its size as
# a file (ls) against what it really occupies (du) shows that. Nothing is changed, the stock
# image least of all: firmware 2.7 needs it after a Revert.
SPACE_FLOOR_MIB="${AZ01_FREE_FLOOR_MIB:-144}"
SPACE_MIN_MIB=48
SPACE_HEADROOM_MIB=128
SPACE_CAP_MIB=256
stock_usb_img=no; stock_usb_img_bytes=0; stock_usb_img_kb=0; usb_img_bytes=0
data_reserved_kb=unknown; space_free_mib=unknown; space_effective_mib=unknown; space_verdict=unknown; space_usb_mib=0
if [ "$data_staged" = yes ]; then
    if [ -e "$DATA_STAGE/Evil/usb.img" ]; then
        stock_usb_img=yes
        v=$(ls -l "$DATA_STAGE/Evil/usb.img" 2>/dev/null | awk '{ print $5 }' | head -n 1 | tr -cd '0-9')
        [ -n "$v" ] && stock_usb_img_bytes="$v"
        v=$(du -k -s "$DATA_STAGE/Evil/usb.img" 2>/dev/null | awk '{ print $1 }' | head -n 1 | tr -cd '0-9')
        [ -n "$v" ] && stock_usb_img_kb="$v"
    fi
    if [ "$usb_img" = yes ]; then
        v=$(ls -l "$DATA_STAGE/$DATA_NS/Evil/usb.img" 2>/dev/null | awk '{ print $5 }' | head -n 1 | tr -cd '0-9')
        [ -n "$v" ] && usb_img_bytes="$v"
    fi
    # what only root may use: total - used - available
    [ "$data_total_kb" != unknown ] && data_reserved_kb=$((data_total_kb - data_used_kb - data_free_kb))
    v=$(df -m -P "$DATA_STAGE" 2>/dev/null | awk '/\// { print $4 }' | head -n 1 | tr -cd '0-9')
    if [ -n "$v" ]; then
        space_free_mib="$v"
        space_effective_mib="$v"
        [ "$usb_img" = yes ] && [ "$usb_flag" != yes ] && space_effective_mib=$((v + usb_img_kb / 1024))
        if [ "$usb_img" = yes ] && [ "$usb_flag" = yes ]; then
            space_verdict=reuse
            space_usb_mib=$((usb_img_bytes / 1048576))
        elif [ "$space_effective_mib" -lt "$SPACE_FLOOR_MIB" ]; then
            space_verdict=blocked
        else
            space_verdict=ok
            space_usb_mib=$((space_effective_mib - SPACE_HEADROOM_MIB))
            [ "$space_usb_mib" -gt "$SPACE_CAP_MIB" ] && space_usb_mib="$SPACE_CAP_MIB"
            [ "$space_usb_mib" -lt "$SPACE_MIN_MIB" ] && space_usb_mib="$SPACE_MIN_MIB"
        fi
    fi
fi
space_words="unknown: the free space could not be read"
[ "$space_verdict" = ok ] && space_words="Flex would get a $space_usb_mib MiB USB drive"
[ "$space_verdict" = ok ] && [ "$space_usb_mib" -lt "$SPACE_CAP_MIB" ] && space_words="$space_words (smaller than $SPACE_CAP_MIB MiB: only $space_effective_mib MB free on the internal storage)"
[ "$space_verdict" = blocked ] && space_words="blocked: $space_effective_mib MiB < $SPACE_FLOOR_MIB"
[ "$space_verdict" = reuse ] && space_words="Flex already has its USB drive ($space_usb_mib MiB) and reuses it; no space check"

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
    echo "result env_keys=$env_keys"
    echo "result data_staged=$data_staged"
    echo "result hybrid_bind=$hybrid_bind"
    echo "result hybrid_service=$hybrid_service"
    echo "result data_total_kb=$data_total_kb"
    echo "result data_used_kb=$data_used_kb"
    echo "result data_free_kb=$data_free_kb"
    echo "result usb_img=$usb_img"
    echo "result usb_flag=$usb_flag"
    echo "result usb_img_kb=$usb_img_kb"
    echo "result usb_img_bytes=$usb_img_bytes"
    echo "result stock_usb_img=$stock_usb_img"
    echo "result stock_usb_img_bytes=$stock_usb_img_bytes"
    echo "result stock_usb_img_kb=$stock_usb_img_kb"
    echo "result data_reserved_kb=$data_reserved_kb"
    echo "result space_free_mib=$space_free_mib"
    echo "result space_effective_mib=$space_effective_mib"
    echo "result space_floor_mib=$SPACE_FLOOR_MIB"
    echo "result space_verdict=$space_verdict"
    echo "result space_usb_mib=$space_usb_mib"
    echo "result brev=$brev"
    echo "result brev_suffix=$brev_suffix"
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
    echo "board: $brev_words   (inmusic,az01-pcb-rev: $brev; inmusic,az01-pcb-suffix: $brev_suffix; this is what the MX5's info screen shows)"
    echo "board, as HeadRush's stock script reads it: $pcb_board$suffix_word rev $rev_word   (inmusic,$pcb_key-pcb-rev: $pcb_rev; inmusic,$pcb_key-pcb-suffix: $pcb_suffix)"
    echo "model: $(tr '\0' ' ' < "$DT/model" 2>/dev/null)"
    echo "compatible:"
    tr '\0' '\n' < "$DT/compatible" 2>&1
    echo "--- eMMC node $DT/$EMMC_NODE (raw info: mmc-hs200-1_8v present=$hs200; the base device tree has it on every MX5, so it does not identify the board) ---"
    ls "$DT/$EMMC_NODE" 2>&1
    echo "--- /boot (the overlay must be here for an az01b board) ---"
    ls -l /boot 2>&1
    echo
    echo "=== U-Boot environment: variable NAMES, and the values of the seven boot variables only ==="
    echo "names: $env_keys"
    if [ -n "$env_boot" ]; then printf '%s\n' "$env_boot"; else echo "(none of bootcmd bootargs boot_targets boot_scripts boot_prefixes fdtfile az01_bootcmd could be read)"; fi
    echo
    echo "=== DATA PARTITION: was the hybrid folder bound? (az01-hybrid-data.service) ==="
    echo "data partition mounted aside at $DATA_STAGE: $data_staged"
    echo "hybrid folder $DATA_STAGE/$DATA_NS bound onto $DATA_MP: $hybrid_bind"
    echo "az01-hybrid-data.service: $hybrid_service"
    echo "space on the data partition (1K blocks): total $data_total_kb, used $data_used_kb, free $data_free_kb"
    echo "Flex's USB transfer image in the hybrid folder: usb.img $usb_img (size as a file $usb_img_bytes bytes, $usb_img_kb KiB on disk), new_usb_flag $usb_flag"
    echo "the STOCK firmware's usb.img ($DATA_STAGE/Evil/usb.img; never touched): $stock_usb_img (size as a file $stock_usb_img_bytes bytes, $stock_usb_img_kb KiB really on disk)"
    echo "free for a non-root user (df -m, as the guard reads it): $space_free_mib MiB; kept for root only: $data_reserved_kb KiB"
    echo "first start of Flex Prime (the guard's sum; floor $SPACE_FLOOR_MIB MiB = $SPACE_MIN_MIB smallest USB drive + 96 for Flex itself; drive = free - $SPACE_HEADROOM_MIB, at least $SPACE_MIN_MIB, at most $SPACE_CAP_MIB): $space_words"
    systemctl status az01-hybrid-data.service --no-pager 2>&1 | head -n 20
    echo "--- az01-hybrid-data.service journal ---"
    journalctl -u az01-hybrid-data.service -b --no-pager 2>&1 | tail -n 40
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
    echo "fb0 format (what the low-space message on the screen is drawn with): bits_per_pixel=$(cat "$SYS/class/graphics/fb0/bits_per_pixel" 2>/dev/null) stride=$(cat "$SYS/class/graphics/fb0/stride" 2>/dev/null) rotate=$(cat "$SYS/class/graphics/fb0/rotate" 2>/dev/null) modes=$(tr '\n' ' ' < "$SYS/class/graphics/fb0/modes" 2>/dev/null)"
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
    journalctl -u evil.service --no-pager 2>&1 | grep -v -F "$PREV_NOISE" | tail -n 120
    echo
} > "$PROBE_HEAD" 2>&1 || true

{
    echo "=== kernel log (FULL — early boot messages kept; cut here first if the report is full) ==="
    dmesg 2>&1
    echo
    echo "=== end of Stage 1 probe ==="
} > "$PROBE_TAIL" 2>&1 || true

# Write the collected text into REPORT.TXT's data area: exactly at its first sector, and never
# more than the file's fixed size. Overwrites the placeholder; the rest of the file keeps the
# template's padding (line feeds). If collection failed PROBE_TXT may be empty or absent, and the
# placeholder stays.
publish() {
    cat "$@" 2>/dev/null | mask > "$PROBE_TXT" 2>/dev/null || true
    if [ -s "$PROBE_TXT" ] && [ -f "$PROBE_IMG" ]; then
        head -c "$REPORT_BYTES" "$PROBE_TXT" 2>/dev/null \
            | dd of="$PROBE_IMG" bs=512 seek="$REPORT_SEEK" conv=notrunc 2>/dev/null || true
    fi
}

# FIRST the report as it stands: whatever the look at the data partition below does (a damaged
# filesystem can make it slow, and systemd ends this unit at TimeoutStartSec), a complete report
# is already on the disk.
publish "$PROBE_HEAD" "$PROBE_TAIL"

# ---- THEN the journal of the earlier Flex starts. The live image keeps its journal on the data
# partition, and az01-hybrid-overlay-fresh moved it to system/prev-journal before it wiped the
# overlays for this system. Read-only (journalctl -D reads, nothing is written there). At most
# the last three starts, each cut to PREV_BOOT_BYTES, the newest first and the whole section cut
# to PREV_BYTES: so when it is too long the OLDEST start is the one that loses lines. No host
# names (--no-hostname), and everything goes through mask() like the rest.
PREV_JOURNAL="${AZ01_PREV_JOURNAL:-$DATA_MP/system/prev-journal}"
PREV_BYTES="${AZ01_PREV_BYTES:-240000}"
PREV_BOOT_BYTES="${AZ01_PREV_BOOT_BYTES:-120000}"
prev_boots=0; prev_app=none; prev_loaded=no; prev_end=none; prev_reason=; prev_last=; prev_ids=; prev_newest=
prev_guard=not-run; prev_guard_free_mib=unknown
# The lines that tell what a start did, looked for in the WHOLE start (first occurrences first).
PREV_KEY="Got versions|DFU|FW ver|Finish App Load|Requested|reboot|loader|exitCode|Close app requested|usb-guard|refusing|Failed|error"
: > "$PROBE_PREV.boots" 2>/dev/null || true
if [ -d "$PREV_JOURNAL" ]; then
    journalctl -D "$PREV_JOURNAL" --list-boots --no-pager > "$PROBE_PREV.boots" 2>/dev/null || true
    # a start's line is: index, 32 hex digits of boot id, first and last time
    v=$(awk 'length($2) == 32 && $2 !~ /[^0-9a-f]/ { print $2 }' "$PROBE_PREV.boots" 2>/dev/null)
    prev_boots=$(printf '%s\n' "$v" | grep -c . 2>/dev/null)
    [ -n "$prev_boots" ] || prev_boots=0
    # the last three, the newest first
    prev_ids=$(printf '%s\n' "$v" | grep . 2>/dev/null | tail -n 3 | awk '{ a[NR] = $0 } END { for (i = NR; i > 0; i--) print a[i] }')
    prev_newest=$(printf '%s\n' "$prev_ids" | head -n 1)
fi
if [ -n "$prev_newest" ]; then
    # The one-line answer, from the newest start, taken from the WHOLE of that start's lines for
    # the app's unit (never a tail: the app logs tens of thousands of lines, and "Starting" is
    # the first of them). The same test as the per-start line below: systemd's own "Starting" /
    # "Started" for evil.service. Then how the start ended, in runevil's own words, and whether
    # the app said it had finished loading. The usb guard says why it refused.
    journalctl -D "$PREV_JOURNAL" -b "$prev_newest" -u evil.service -o cat --no-pager 2>/dev/null | grep -v -F "$PREV_NOISE" > "$PROBE_PREV.evil" || true
    journalctl -D "$PREV_JOURNAL" -b "$prev_newest" -u az01-hybrid-usb-guard.service -o cat --no-pager 2>/dev/null | tail -n 50 > "$PROBE_PREV.guard" || true
    # the usb guard's own verdict in that start: its last line says allowed or refusing, and how
    # many MiB it counted as free
    v=$(grep "az01-hybrid-usb-guard:" "$PROBE_PREV.guard" 2>/dev/null | tail -n 1)
    [ -n "$v" ] && prev_guard=allowed
    printf '%s\n' "$v" | grep -q "refusing" 2>/dev/null && prev_guard=refused
    v=$(printf '%s\n' "$v" | sed -n -e 's/.*[^0-9]\([0-9][0-9]*\) MiB effective free.*/\1/p' | head -n 1)
    [ -n "$v" ] && prev_guard_free_mib="$v"
    prev_app=never
    n=$(grep -c -E "^(Starting|Started) " "$PROBE_PREV.evil" 2>/dev/null)
    [ "${n:-0}" -gt 0 ] 2>/dev/null && prev_app=started
    grep -q -F "Finish App Load" "$PROBE_PREV.evil" 2>/dev/null && prev_loaded=yes
    v=$(grep -o -E "Requested reboot to loader|Requested Power Off|Requested reboot" "$PROBE_PREV.evil" 2>/dev/null | tail -n 1)
    [ -n "$v" ] && prev_end="$v"
    prev_last=$(grep . "$PROBE_PREV.evil" 2>/dev/null | tail -n 2 | cut -c 1-160 | tr '\n' '|' | sed -e 's/|$//' -e 's/|/ | /g')
    if [ "$prev_app" = never ]; then
        v=$(sed -n -e 's/.*only \([0-9][0-9]*\) MiB effective free.*refusing.*/\1/p' "$PROBE_PREV.guard" 2>/dev/null | tail -n 1)
        [ -n "$v" ] && prev_reason="usb guard refused ($v MiB free)"
        [ -z "$prev_reason" ] && grep -q "refusing" "$PROBE_PREV.guard" 2>/dev/null && prev_reason="usb guard refused (could not read the free space)"
        [ -z "$prev_reason" ] && grep -q "Dependency failed" "$PROBE_PREV.evil" 2>/dev/null && prev_reason="something it needs failed first"
        [ -z "$prev_reason" ] && [ -s "$PROBE_PREV.evil" ] && prev_reason="no start was logged"
        [ -z "$prev_reason" ] && prev_reason="the start never got as far as the app"
    fi
fi
{
    echo "=== previous Flex starts (the journal the live system kept; newest first, at most 3) ==="
    echo "result prev_boots=$prev_boots"
    echo "result prev_app=$prev_app"
    echo "result prev_loaded=$prev_loaded"
    echo "result prev_end=$prev_end"
    echo "result prev_reason=$prev_reason"
    echo "result prev_guard=$prev_guard"
    echo "result prev_guard_free_mib=$prev_guard_free_mib"
    echo "result prev_last=$prev_last"
    if [ ! -d "$PREV_JOURNAL" ]; then
        echo "(no journal of earlier starts at $PREV_JOURNAL: Flex has not started on this MX5 since it was installed, or its journal was not kept)"
    else
        echo "--- the starts in the journal (journalctl --list-boots) ---"
        tail -n 40 "$PROBE_PREV.boots" 2>&1
        [ "$prev_boots" = 0 ] && echo "(the journal holds no start)"
    fi
    for b in $prev_ids; do
        {
            echo
            echo "=== previous Flex start, boot $b ==="
            grep -- "$b" "$PROBE_PREV.boots" 2>/dev/null | head -n 1
            n=$(journalctl -D "$PREV_JOURNAL" -b "$b" -u evil.service -o cat --no-pager 2>/dev/null | grep -c -E "^(Starting|Started) " 2>/dev/null)
            if [ "${n:-0}" -gt 0 ] 2>/dev/null; then echo "reached the start of evil.service (the app): yes"; else echo "reached the start of evil.service (the app): no"; fi
            echo "--- key lines: the usb guard in this start (allowed or refused, and the free space it counted) ---"
            v=$(journalctl -D "$PREV_JOURNAL" -b "$b" -u az01-hybrid-usb-guard.service --no-pager --no-hostname 2>/dev/null | grep "az01-hybrid-usb-guard" | tail -n 6)
            if [ -n "$v" ]; then printf '%s\n' "$v"; else echo "(the usb guard logged nothing in this start: it did not run)"; fi
            echo "--- key lines of the whole start (at most 120, the first ones first) ---"
            journalctl -D "$PREV_JOURNAL" -b "$b" --no-pager --no-hostname 2>&1 | grep -v -F "$PREV_NOISE" | grep -E "$PREV_KEY" | head -n 120
            echo "--- evil.service and az01-hybrid-usb-guard.service (the last lines) ---"
            journalctl -D "$PREV_JOURNAL" -b "$b" -u evil.service -u az01-hybrid-usb-guard.service --no-pager --no-hostname 2>&1 | grep -v -F "$PREV_NOISE" | tail -n 150
            echo "--- az01-hybrid-data.service and az01-hybrid-overlay-fresh.service ---"
            journalctl -D "$PREV_JOURNAL" -b "$b" -u az01-hybrid-data.service -u az01-hybrid-overlay-fresh.service --no-pager --no-hostname 2>&1 | grep -v -F "$PREV_NOISE" | tail -n 60
            echo "--- failed units (systemd's own warnings and errors that say so) ---"
            journalctl -D "$PREV_JOURNAL" -b "$b" -p 4 _PID=1 --no-pager --no-hostname 2>&1 | grep -v -F "$PREV_NOISE" | grep -i "fail" | tail -n 40
            echo "--- kernel warnings and errors (priority 4 and worse) ---"
            journalctl -D "$PREV_JOURNAL" -b "$b" -p 4 _TRANSPORT=kernel --no-pager --no-hostname 2>&1 | grep -v -F "$PREV_NOISE" | tail -n 200
        } 2>&1 | head -c "$PREV_BOOT_BYTES"
    done
    echo
} 2>&1 | head -c "$PREV_BYTES" > "$PROBE_PREV" 2>/dev/null || true
echo >> "$PROBE_PREV" 2>/dev/null || true
rm -f "$PROBE_PREV.boots" "$PROBE_PREV.evil" "$PROBE_PREV.guard" 2>/dev/null || true
publish "$PROBE_HEAD" "$PROBE_PREV" "$PROBE_TAIL"

# ---- THEN the data partition: space, and NAMES ONE LEVEL DEEP of four folders. Read-only: df
# and ls only. Never a file's contents, never a second level (rig, preset and IR names stay on
# the MX5), and a link's target is cut off. The section goes in before the full kernel log.
{
    echo "=== DATA PARTITION: space (df, 1K blocks) ==="
    echo "--- the data partition, mounted aside at $DATA_STAGE ---"
    df -k "$DATA_STAGE" 2>&1
    echo "--- the hybrid folder $DATA_STAGE/$DATA_NS ---"
    df -k "$DATA_STAGE/$DATA_NS" 2>&1
    # $DATA_STAGE/Evil is the stock firmware's own Evil folder (/media/az01-internal/Evil there):
    # where earlier mods keep their leftovers. $DATA_MP/Evil is the one this system sees.
    for d in "$DATA_STAGE" "$DATA_STAGE/Evil" "$DATA_MP/Evil" "$DATA_STAGE/$DATA_NS"; do
        echo
        echo "=== DATA PARTITION: $d, one level (names, types, sizes; no contents) ==="
        ls -lA "$d" 2>&1 | sed -e 's/ -> .*//' | head -n 200
    done
    echo
} > "$PROBE_DATA" 2>&1 || true
publish "$PROBE_HEAD" "$PROBE_PREV" "$PROBE_DATA" "$PROBE_TAIL"
rm -f "$PROBE_HEAD" "$PROBE_PREV" "$PROBE_DATA" "$PROBE_TAIL" 2>/dev/null || true

exit 0
