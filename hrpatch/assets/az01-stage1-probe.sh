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

# ---- DUAL BOOT GROUNDWORK, question 1 of 3: which footswitches were held at power-on?
# READ-ONLY, and asked as early as this test can: before the long wait below.
#
# The footswitches belong to the control surface, a separate microcontroller that shows up as a USB
# MIDI device ("HG04 Control Surface"). Both HeadRush apps ask it this same question at every
# start, every 100 ms until it answers (requestPowerOnButtonState in
# /usr/Evil/Assignments/HG04_Control_Surface_MIDI_1_Device.qml):
#       F0 00 01 05 00 1A 41 00 00 F7
# and it answers with one byte, one bit per control held when it got power:
#       F0 00 01 05 00 1A 41 00 01 xx F7     FS1=01 FS2=02 FS3=04 encoder=10 pedal toe switch=20
# What follows an answer (a factory reset on 06, the production test on 11) is done BY THE APP,
# in that same script, and the app does not run in the test system. Nothing here acts on the
# answer: it is written to the report and that is all.
#
# The ten bytes below are a constant and are sent ONCE. Nothing else is ever written to the
# controller from this script. (Its update mode is a DIFFERENT message, ... 1A 72 ..., which the
# build strips from the app's script and which must never appear here: a test holds that.)
# The controller gives the real answer only to the first question after it got power and "nothing
# held" (00) after that, until it loses power. So this question uses the answer up for THIS start
# of the test system, where nobody else wants it. Every way out of the test system goes through
# update mode, which means turning the MX5 off and on, so the next normal start is not affected.
FS_WAIT_S="${AZ01_FS_WAIT_S:-20}"          # how long to wait for the controller to appear (1 s steps)
FS_REPLY_S="${AZ01_FS_REPLY_S:-3}"         # how long to wait for its answer
FS_CARD="${AZ01_FS_CARD:-Control Surface}"
FS_RAW="$PROBE_DIR/fs.raw"
FS_KV="$PROBE_DIR/fs.kv"
up_s() { awk '{ print $1; exit }' "$PROC/uptime" 2>/dev/null; }
fs_dev=""; fs_dev_up=""; fs_waited=0
while :; do
    c=$(awk -v w="$FS_CARD" 'index($0, w) && $1 ~ /^[0-9]+$/ { print $1; exit }' "$PROC/asound/cards" 2>/dev/null)
    if [ -n "$c" ] && [ -e "$DEV/snd/midiC${c}D0" ]; then fs_dev="$DEV/snd/midiC${c}D0"; fs_dev_up=$(up_s); break; fi
    [ "$fs_waited" -ge "$FS_WAIT_S" ] && break
    fs_waited=$((fs_waited + 1)); sleep 1
done
: > "$FS_KV" 2>/dev/null || true
if [ -n "$fs_dev" ]; then
    (
        # In a subshell: a device that cannot be opened ends the subshell, not the test.
        exec 3<>"$fs_dev" || exit 0
        : > "$FS_RAW"
        dd bs=1 count=64 <&3 >> "$FS_RAW" 2>/dev/null &        # listen first, so the answer cannot be missed
        rd=$!
        sent=$(up_s)
        printf '\360\000\001\005\000\032\101\000\000\367' >&3    # F0 00 01 05 00 1A 41 00 00 F7, once
        echo "asked=yes"; echo "sent=$sent"
        msg=""; reply=""; t=0
        while [ "$t" -lt "$((FS_REPLY_S * 10))" ]; do
            msg=$(od -An -v -tx1 "$FS_RAW" 2>/dev/null | tr -s ' \n' '  ' | awk '{
                for (i = 1; i + 10 <= NF; i++)
                    if ($i == "f0" && $(i+1) == "00" && $(i+2) == "01" && $(i+3) == "05" && $(i+4) == "00" && $(i+6) == "41")
                        for (j = i + 7; j <= NF; j++)
                            if ($j == "f7") {
                                if (j < i + 10) break            # too short to carry the answer
                                out = $i; for (k = i + 1; k <= j; k++) out = out " " $k
                                print out; exit
                            }
            }')
            if [ -n "$msg" ]; then reply=$(up_s); break; fi
            t=$((t + 1)); sleep 0.1 2>/dev/null || { sleep 1; t=$((t + 9)); }
        done
        kill "$rd" 2>/dev/null; wait "$rd" 2>/dev/null
        exec 3>&- 2>/dev/null
        echo "bytes=$(wc -c < "$FS_RAW" 2>/dev/null | tr -cd '0-9')"
        if [ -n "$msg" ]; then
            echo "reply=$reply"; echo "hex=$msg"
            echo "value=$(echo "$msg" | awk '{ print $10 }')"
        else
            echo "raw=$(od -An -v -tx1 "$FS_RAW" 2>/dev/null | tr -s ' \n' '  ' | cut -c1-96)"
        fi
    ) > "$FS_KV" 2>/dev/null &
    ask=$!
    # Bounded: if opening the controller's device ever blocked (someone else holding it), the
    # question is given up and the rest of the test goes on.
    n=0
    while kill -0 "$ask" 2>/dev/null && [ "$n" -lt "$((FS_REPLY_S + 5))" ]; do n=$((n + 1)); sleep 1; done
    kill "$ask" 2>/dev/null; wait "$ask" 2>/dev/null
fi
fs_get() { sed -n "s/^$1=//p" "$FS_KV" 2>/dev/null | head -n 1; }
fs_sent_up=$(fs_get sent | tr -cd '0-9.'); fs_reply_up=$(fs_get reply | tr -cd '0-9.')
fs_reply_hex=$(fs_get hex | tr -cd '0-9a-f '); fs_value=$(fs_get value | tr -cd '0-9a-f'); fs_bytes=$(fs_get bytes | tr -cd '0-9')
fs_raw=$(fs_get raw | tr -cd '0-9a-f ')
fs_was_asked=$(fs_get asked); rm -f "$FS_RAW" "$FS_KV" 2>/dev/null || true
fs_asked=no; fs_why=no-controller; fs_held=""; fs_reply_ms=""
if [ -n "$fs_dev" ]; then
    fs_why=open-failed
    if [ "$fs_was_asked" = yes ]; then
        fs_asked=yes; fs_why=no-reply
        if [ -n "$fs_value" ] && [ "${#fs_value}" = 2 ]; then
            fs_why=ok
            [ -n "$fs_sent_up" ] && [ -n "$fs_reply_up" ] && fs_reply_ms=$(awk -v a="$fs_sent_up" -v b="$fs_reply_up" 'BEGIN { printf "%d", (b - a) * 1000 + 0.5 }' 2>/dev/null)
            v=$((0x$fs_value))
            [ "$((v & 1))" -ne 0 ] && fs_held="$fs_held 1"
            [ "$((v & 2))" -ne 0 ] && fs_held="$fs_held 2"
            [ "$((v & 4))" -ne 0 ] && fs_held="$fs_held 3"
            [ "$((v & 16))" -ne 0 ] && fs_held="$fs_held encoder"
            [ "$((v & 32))" -ne 0 ] && fs_held="$fs_held toe"
            fs_held=$(echo $fs_held | tr ' ' '+'); [ -n "$fs_held" ] || fs_held=none
        fi
    fi
fi
# ---- DUAL BOOT TRIAL (stage 1a). Only the TRIAL variant of this test carries the script below;
# the normal hardware test does not, and then this is one failed file test and nothing more.
# The script gets the controller's answer from above. It sends nothing to the controller. Only
# when the answer is exactly "footswitches 1 and 3" and all its own checks pass does it hand the
# MX5 over to HeadRush's MX5 2.7 kernel; this test then ends with the system's shutdown. In
# every other case it returns at once and says why in $DB_RUN/this-start.
DB_TRIAL="${AZ01_DB_TRIAL:-/usr/local/sbin/az01-dualboot-trial.sh}"
DB_SHARE="${AZ01_DB_SHARE:-/usr/local/share/az01-dualboot}"
DB_RUN="${AZ01_DB_RUN:-/run/az01-dualboot}"
DB_STATE="${AZ01_DB_STATE:-/mnt/az01-data/hybrid/dualboot}"
db_installed=no
if [ -f "$DB_TRIAL" ] && [ -x "$DB_TRIAL" ]; then
    db_installed=yes
    "$DB_TRIAL" handover "$fs_reply_hex" >/dev/null 2>&1
fi
# the wait above comes out of the wait below, so the test takes no longer when a part is missing
[ "$PROBE_WAIT_SLEEP" -gt 0 ] 2>/dev/null && PROBE_WAIT_TRIES=$((PROBE_WAIT_TRIES - fs_waited / PROBE_WAIT_SLEEP))
[ "$PROBE_WAIT_TRIES" -ge 1 ] || PROBE_WAIT_TRIES=1

# ---- DUAL BOOT GROUNDWORK, question 2 of 3: could this kernel hand over to another system (kexec)?
# ONLY LOOKS: reads two files in /sys, the kernel's configuration if the kernel carries it, and
# whether a kexec program exists. Nothing is loaded and the program is NOT run, not even for its
# version; no kexec_load, no reboot call of any kind.
KEXEC_PATHS="${AZ01_KEXEC_PATHS:-/usr/sbin/kexec /sbin/kexec /usr/bin/kexec /bin/kexec}"
kx_loaded=absent; [ -e "$SYS/kernel/kexec_loaded" ] && kx_loaded=$(head -c 8 "$SYS/kernel/kexec_loaded" 2>/dev/null | tr -cd '0-9')
kx_crash=absent; [ -e "$SYS/kernel/kexec_crash_loaded" ] && kx_crash=$(head -c 8 "$SYS/kernel/kexec_crash_loaded" 2>/dev/null | tr -cd '0-9')
kx_tool=none
for p in $KEXEC_PATHS; do
    if [ -f "$p" ] && [ -x "$p" ]; then kx_tool=$p; break; fi
done
kx_cpu1=no; [ -e "$SYS/devices/system/cpu/cpu1/online" ] && kx_cpu1=yes      # a core can be taken offline
kx_fdt=no; [ -e "$SYS/firmware/fdt" ] && kx_fdt=yes                          # the device tree as the bootloader passed it
kx_config=absent; kx_config_lines=""
if [ -e "$PROC/config.gz" ]; then
    kx_config=unreadable
    cfg=$( { zcat "$PROC/config.gz" 2>/dev/null || gunzip -c "$PROC/config.gz" 2>/dev/null; } | grep -E "^(# )?CONFIG_(KEXEC|KEXEC_CORE|KEXEC_FILE|ATAGS|ARM_ATAG_DTB_COMPAT|HOTPLUG_CPU|SMP|PM_SLEEP_SMP)[= ]")
    if [ -n "$cfg" ]; then
        kx_config=present
        for k in KEXEC KEXEC_CORE KEXEC_FILE ATAGS ARM_ATAG_DTB_COMPAT HOTPLUG_CPU SMP PM_SLEEP_SMP; do
            v=$(echo "$cfg" | sed -n "s/^CONFIG_$k=\([ymn0-9]*\).*/\1/p" | head -n 1)
            kx_config_lines="$kx_config_lines
result dualboot_config_$(echo "$k" | tr 'A-Z' 'a-z')=${v:-not-set}"
        done
    fi
fi

# ---- DUAL BOOT TRIAL: what is installed, what this start did, and how the last hand-over went.
# All read from files; the log is written by the hand-over script (who=flex), by the ramdisk
# under the stock kernel (who=ramdisk) and by one watcher inside the stock system (who=stock).
# Times of who=ramdisk and who=stock are seconds since the STOCK kernel started.
db_files=not-installed; db_this=""; db_said=""
db_mem=$(awk '/^MemTotal:/ { print $2; exit }' "$PROC/meminfo" 2>/dev/null | tr -cd '0-9')
if [ "$db_installed" = yes ]; then
    db_files=ok
    for f in zImage initrd pins; do [ -f "$DB_SHARE/$f" ] || db_files=missing; done
    if [ "$db_files" = ok ]; then
        [ "$(sha256sum "$DB_SHARE/zImage" 2>/dev/null | awk '{ print $1; exit }')" = "$(sed -n 's/^zimage_sha256=//p' "$DB_SHARE/pins" | head -n 1)" ] || db_files=kernel-hash-wrong
        [ "$(sha256sum "$DB_SHARE/initrd" 2>/dev/null | awk '{ print $1; exit }')" = "$(sed -n 's/^initrd_sha256=//p' "$DB_SHARE/pins" | head -n 1)" ] || db_files=ramdisk-hash-wrong
    fi
    db_this="$(sed -n 's/^decision=//p' "$DB_RUN/this-start" 2>/dev/null | head -n 1 | tr -cd 'a-z0-9-'):$(sed -n 's/^reason=//p' "$DB_RUN/this-start" 2>/dev/null | head -n 1 | tr -cd 'a-z0-9-')"
    db_said=$(head -n 1 "$DB_RUN/kexec-said" 2>/dev/null | tr -cd 'A-Za-z0-9 ._:=/()-' | cut -c1-120)
fi
db_last=never; db_id=""; db_confirmed=""; db_lines=""
db_t_flex=""; db_t_ramdisk=""; db_t_unpacked=""; db_t_ready=""; db_t_switch=""; db_t_app=""; db_t_app2=""
db_f=""; [ -f "$DB_STATE/last" ] && db_f="$DB_STATE/last"; [ -f "$DB_STATE/attempt" ] && db_f="$DB_STATE/attempt"
if [ -n "$db_f" ]; then
    db_id=$(sed -n 's/^id=//p' "$db_f" | head -n 1 | tr -cd '0-9')
    db_t_flex=$(sed -n 's/^flex_up=//p' "$db_f" | head -n 1 | tr -cd '0-9.')
    db_lines=$(grep "^id=$db_id " "$DB_STATE/log" 2>/dev/null | tr -cd 'A-Za-z0-9 ._:=/\n-' | tail -n 20)
    db_up() { printf '%s\n' "$db_lines" | sed -n "s/^id=$db_id who=$1 stage=$2 up=\([0-9.]*\).*/\1/p" | tail -n 1; }
    db_t_ramdisk=$(db_up ramdisk ramdisk-started); db_t_unpacked=$(db_up ramdisk system-unpacked)
    db_t_ready=$(db_up ramdisk system-ready); db_t_switch=$(db_up ramdisk switch-root)
    db_t_app=$(db_up stock app-seen); db_t_app2=$(db_up stock app-still-running)
    db_why=$(printf '%s\n' "$db_lines" | sed -n -e 's/.* stage=failed .*reason=\([a-z0-9-]*\).*/\1/p' -e 's/.* stage=not-started .*why=\([a-z0-9-]*\).*/\1/p' | tail -n 1)
    db_confirmed=no
    if [ -n "$db_t_app" ]; then db_last=stock-app-seen; db_confirmed=yes
    elif printf '%s\n' "$db_lines" | grep -q " who=ramdisk stage=failed "; then db_last="ramdisk-stopped:$db_why"
    elif [ -n "$db_t_switch" ]; then db_last=stock-started-app-not-seen
    elif [ -n "$db_t_ramdisk" ]; then db_last=stopped-in-ramdisk
    elif printf '%s\n' "$db_lines" | grep -q " who=flex stage=not-started "; then db_last="not-started:$db_why"
    else db_last=no-sign-of-the-stock-kernel
    fi
fi

dualboot_kexec=no; [ "$kx_loaded" != absent ] && dualboot_kexec=yes

# ---- DUAL BOOT GROUNDWORK, question 3 of 3: how much room is left in the system slot? Read-only:
# the size of the partition this system runs from, and df of its filesystem.
ROOT_MP="${AZ01_ROOT_MP:-/}"
rootfs_slot_kb=""; rootfs_fs_kb=""; rootfs_used_kb=""; rootfs_free_kb=""
mm=$(awk -v m="$ROOT_MP" '$5 == m { print $3; exit }' "$PROC/self/mountinfo" 2>/dev/null | tr -cd '0-9:')
if [ -n "$mm" ] && [ -r "$SYS/dev/block/$mm/size" ]; then
    v=$(head -c 20 "$SYS/dev/block/$mm/size" 2>/dev/null | tr -cd '0-9'); [ -n "$v" ] && rootfs_slot_kb=$((v / 2))
fi
v=$(df -k -P "$ROOT_MP" 2>/dev/null | tail -n 1 | awk '{ print $(NF-4) " " $(NF-3) " " $(NF-2) }' | tr -cd '0-9 ')
if [ -n "$v" ]; then
    set -- $v
    rootfs_fs_kb="${1:-}"; rootfs_used_kb="${2:-}"; rootfs_free_kb="${3:-}"
fi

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
# ---- how full the STOCK firmware's USB drive is, read from its FAT. STRICTLY READ-ONLY: the
# image file is only ever opened by dd for reading (if=), never mounted, never checked by fsck,
# never written. No file or folder NAME is read into the report: counts and sizes only.
# Everything is one awk program that reads sectors through `dd | od` (decimal bytes, a fixed
# number per line: od -A n -v -t u1 -w N, which the MX5's BusyBox od and GNU od both have).
# The definitions, as the result lines use them (all sizes from the FAT itself):
#   layout          mbr (a partition table; the first partition is used) | bare (the FAT starts
#                   at byte 0) | none (neither was found)
#   part_type       the partition's type byte in hex (0c = FAT32 LBA), part_start_kib its start
#   type            FAT12 | FAT16 | FAT32 by the cluster count (the FAT specification's rule),
#                   exFAT (recognised, not parsed), unknown
#   cluster_bytes, clusters      the size of a cluster and how many data clusters there are
#   total_kib       clusters x cluster size (what the filesystem can hold)
#   used_kib        clusters whose FAT entry is not 0 (free) and not the bad-cluster mark
#   free_kib        clusters whose FAT entry is 0
#   meta_kib        everything before the first data cluster, from the start of the DRIVE (the
#                   image file): partition offset, reserved sectors, the FATs, a FAT16 root folder
#   high_mib        where the highest used cluster ENDS, as an offset from the start of the drive,
#                   rounded up to a MiB: a shrink to that size moves nothing. 0 when nothing is used
#   move_N_mib      used clusters that end beyond N MiB from the start of the drive (N = 512,
#                   1024, 1536): what a shrink of the drive to N MiB would have to move
#   move_N_files    files that have at least one cluster there (folders are not counted here;
#                   their clusters are in move_N_mib)
#   files, folders  directory entries that are files / folders ("." and ".." , deleted entries,
#                   long-name entries and the volume label are not counted)
#   walk            complete | partial (a limit was reached or a chain was broken: the counts are
#                   a lower bound) | none (the folders could not be read)
#   punch_kib       allocated on disk (du) - used_kib - meta_kib, not below 0: the most that
#                   punching holes into every free cluster could give back
#   dirty           yes when either dirty mark is set, else no. dirty_boot: bit 0 of the state
#                   byte in the boot sector (offset 37 on FAT12/16, 65 on FAT32), which Linux sets
#                   while the drive is mounted for writing and fsck.vfat reports as "dirty bit".
#                   dirty_fat: the "clean shutdown" bit of FAT entry 1 is cleared (FAT16 bit 15,
#                   FAT32 bit 27; FAT12 has none: no). fat_hard_error: the "no disk error" bit
#                   next to it is cleared (FAT16 bit 14, FAT32 bit 26)
#   fats            how many copies of the FAT there are (1 or 2)
#   fats_match      yes | no: the second FAT is byte for byte the first, over every sector that
#                   holds an entry of a cluster of this drive. single when there is one FAT only
#   flex_img        yes | no | no-folder: is there a file FLEX/flex.img (a folder FLEX in the top
#                   folder, a file flex.img in it; the names are compared in their 8.3 form,
#                   upper or lower case, and never printed). These two fixed names are the only
#                   ones the scan compares. With yes:
#   flex_img_bytes  its size from its directory entry
#   flex_img_clusters  how many clusters its chain in the FAT has
#   flex_img_pieces how many unbroken runs of clusters that chain is made of (1 = in one piece)
#   flex_img_chain  ok (the chain has exactly the clusters the size needs and ends with an
#                   end mark) | broken
stock_drive_scan() {
    AZ01_FATIMG="$1" LC_ALL=C awk -v alloc_kib="$2" '
    function fl(x) { return x - (x % 1) }
    function ceil(x) { return (x % 1) ? fl(x) + 1 : x }
    function rd(sec, cnt, per) {
        return "dd if=\"$AZ01_FATIMG\" bs=512 skip=" sprintf("%.0f", sec) " count=" sprintf("%.0f", cnt) " 2>/dev/null | od -A n -v -t u1 -w" per
    }
    function sector(sec, b,    cmd, n, i, k, a) {
        cmd = rd(sec, 1, 16); n = 0
        while ((cmd | getline line) > 0) { k = split(line, a, " "); for (i = 1; i <= k; i++) b[n++] = a[i] + 0 }
        close(cmd)
        return n
    }
    function le16(b, o) { return b[o] + 256 * b[o + 1] }
    function le32(b, o) { return b[o] + 256 * b[o + 1] + 65536 * b[o + 2] + 16777216 * b[o + 3] }
    function pow2(x) { return x == 1 || x == 2 || x == 4 || x == 8 || x == 16 || x == 32 || x == 64 || x == 128 }
    function isexfat(b) { return b[3] == 69 && b[4] == 88 && b[5] == 70 && b[6] == 65 && b[7] == 84 && b[8] == 32 }
    function isfat(b,    bps) {
        bps = le16(b, 11)
        return b[510] == 85 && b[511] == 170 && (b[0] == 235 || b[0] == 233) && (bps == 512 || bps == 1024 || bps == 2048 || bps == 4096) \
            && pow2(b[13]) && le16(b, 14) >= 1 && (b[16] == 1 || b[16] == 2)
    }
    function out(k, v) { print k "=" v }
    function num(k, v) { printf "%s=%.0f\n", k, v }
    function endsec(c) { return data512 + (c - 1) * spc512 }        # where cluster c ends, in 512-byte sectors from the start of the drive
    function stop(why) { out("status", why); exit }
    BEGIN {
        ncut = split("512 1024 1536", cut, " ")
        if (sector(0, s0) < 512) stop("unreadable")
        start = 0; layout = "none"
        if (isexfat(s0)) { out("layout", "bare"); out("type", "exFAT"); stop("not-parsed") }
        if (isfat(s0)) { layout = "bare"; for (i = 0; i < 512; i++) bs[i] = s0[i] }
        else if (s0[510] == 85 && s0[511] == 170 && s0[450] != 0 && le32(s0, 454) > 0) {
            layout = "mbr"; start = le32(s0, 454)
            out("layout", layout); printf "part_type=%02x\n", s0[450]; num("part_start_kib", start / 2)
            if (sector(start, bs) < 512) stop("unreadable")
            if (isexfat(bs)) { out("type", "exFAT"); stop("not-parsed") }
            if (!isfat(bs)) { out("type", "unknown"); stop("no-fat") }
        }
        if (layout == "none") { out("layout", "none"); out("type", "unknown"); stop("no-fat") }
        if (layout == "bare") out("layout", layout)
        bps = le16(bs, 11); spc = bs[13]; rsvd = le16(bs, 14); nfats = bs[16]; rootent = le16(bs, 17)
        totsec = le16(bs, 19); if (totsec == 0) totsec = le32(bs, 32)
        fatsz = le16(bs, 22); if (fatsz == 0) fatsz = le32(bs, 36)
        rootsec = fl((rootent * 32 + bps - 1) / bps)
        firstdata = rsvd + nfats * fatsz + rootsec
        if (fatsz < 1 || totsec <= firstdata) { out("type", "unknown"); stop("no-fat") }
        nclus = fl((totsec - firstdata) / spc)
        type = nclus < 4085 ? "FAT12" : (nclus < 65525 ? "FAT16" : "FAT32")
        per = type == "FAT32" ? 4 : (type == "FAT16" ? 2 : 3)
        bad = type == "FAT32" ? 268435447 : (type == "FAT16" ? 65527 : 4087)
        eoc = type == "FAT32" ? 268435448 : (type == "FAT16" ? 65528 : 4088)
        sp = bps / 512; spc512 = spc * sp; clus = bps * spc
        data512 = start + firstdata * sp
        out("type", type); num("cluster_bytes", clus); num("clusters", nclus)
        # ---- the first FAT, whole (FAT12: two entries in three bytes)
        want = nclus + 2
        bytes = type == "FAT12" ? ceil(want * 1.5) : want * per
        cnt = ceil(bytes / 512); if (cnt > fatsz * sp) cnt = fatsz * sp
        cmd = rd(start + rsvd * sp, cnt, 1536); c = 0; used = 0; free = 0; nbad = 0; high = 0      # 1536 bytes a line: whole entries of every FAT type
        fmatch = 1; fat1 = -1
        if (nfats == 2) cmd2 = rd(start + (rsvd + fatsz) * sp, cnt, 1536)                             # the second FAT, the same sectors, line against line
        while (c < want && (cmd | getline line) > 0) {
            if (nfats == 2 && fmatch && ((cmd2 | getline line2) <= 0 || line2 != line)) fmatch = 0
            k = split(line, a, " ")
            if (line !~ /[1-9]/) { c += type == "FAT12" ? fl(k / 3) * 2 : fl(k / per); continue }     # a line of free entries only
            for (o = 1; o + per - 1 <= k && c < want; o += per) {
                if (type == "FAT12") { nv = 2; v[1] = a[o] + 256 * (a[o + 1] % 16); v[2] = fl(a[o + 1] / 16) + 16 * a[o + 2] }
                else if (type == "FAT16") { nv = 1; v[1] = a[o] + 256 * a[o + 1] }
                else { nv = 1; v[1] = a[o] + 256 * a[o + 1] + 65536 * a[o + 2] + 16777216 * (a[o + 3] % 16) }
                for (j = 1; j <= nv && c < want; j++) {
                    x = v[j]
                    if (c == 1) fat1 = x
                    if (c >= 2 && x != 0) {
                        if (x == bad) nbad++
                        else {
                            used++; nxt[c] = x; if (c > high) high = c
                            e = endsec(c)
                            for (i = 1; i <= ncut; i++) if (e > cut[i] * 2048) beyond[i]++
                        }
                    }
                    c++
                }
            }
        }
        free = nclus - used - nbad                           # every entry that is neither in use nor marked bad is 0
        close(cmd)
        if (nfats == 2) close(cmd2)
        if (c < want) stop("fat-unreadable")
        num("total_kib", nclus * clus / 1024); num("used_kib", used * clus / 1024); num("free_kib", free * clus / 1024)
        num("bad_clusters", nbad); num("meta_kib", data512 / 2)
        num("high_mib", high ? ceil(endsec(high) / 2048) : 0)
        for (i = 1; i <= ncut; i++) num("move_" cut[i] "_mib", ceil(beyond[i] * clus / 1048576))
        p = alloc_kib - used * clus / 1024 - data512 / 2; if (alloc_kib == "" || p < 0) p = 0
        num("punch_kib", p)
        db = (bs[type == "FAT32" ? 65 : 37] % 2 == 1) ? "yes" : "no"
        df = "no"; he = "no"
        if (type == "FAT32") { if (fl(fat1 / 134217728) % 2 == 0) df = "yes"; if (fl(fat1 / 67108864) % 2 == 0) he = "yes" }
        if (type == "FAT16") { if (fl(fat1 / 32768) % 2 == 0) df = "yes"; if (fl(fat1 / 16384) % 2 == 0) he = "yes" }
        out("dirty", (db == "yes" || df == "yes") ? "yes" : "no"); out("dirty_boot", db); out("dirty_fat", df); out("fat_hard_error", he)
        num("fats", nfats); out("fats_match", nfats == 2 ? (fmatch ? "yes" : "no") : "single")
        # ---- the folders: counts only. A queue of folders; each is read cluster run by cluster run
        walk = "complete"; files = 0; folders = 0; qn = 0; qi = 0; ndirs = 0; nent = 0
        flexdir = -1; fx = "no-folder"
        if (type == "FAT32") { rc = le32(bs, 44); if (rc >= 2 && rc < want) { queue[qn++] = rc; seen[rc] = 1 } else walk = "none" }
        else queue[qn++] = 0                                 # the fixed root folder of FAT12 / FAT16
        while (qi < qn && walk != "none") {
            d = queue[qi++]
            if (++ndirs > 20000) { walk = "partial"; break }
            nrun = 0
            if (d == 0) { nrun = 1; rs[1] = start + (rsvd + nfats * fatsz) * sp; rl[1] = rootsec * sp }
            else {
                steps = 0; cc = d
                while (cc >= 2 && cc < want) {
                    if (++steps > 65536 || stamp[cc] == ndirs) { walk = "partial"; break }      # too long, or a chain that loops
                    stamp[cc] = ndirs
                    so = data512 + (cc - 2) * spc512
                    if (nrun && rs[nrun] + rl[nrun] == so && rl[nrun] < 2048) rl[nrun] += spc512
                    else { nrun++; rs[nrun] = so; rl[nrun] = spc512 }
                    if (!(cc in nxt)) { walk = "partial"; break }
                    cc = nxt[cc]
                }
                if (cc < eoc && !(cc >= 2 && cc < want)) walk = "partial"      # a chain that ends in nothing
            }
            done = 0
            for (r = 1; r <= nrun && !done; r++) {
                cmd = rd(rs[r], rl[r], 32)
                while ((cmd | getline line) > 0) {
                    if (split(line, f, " ") < 32) continue
                    if (f[1] == 0) { done = 1; break }               # the end of this folder
                    if (f[1] == 229) continue                        # a deleted entry
                    at = f[12]
                    if (at % 64 == 15) continue                      # a long-name entry
                    if (fl(at / 8) % 2 == 1) continue                # the volume label
                    if (++nent > 500000) { walk = "partial"; done = 1; break }
                    first = f[27] + 256 * f[28]; if (type == "FAT32") first += 65536 * (f[21] + 256 * f[22])
                    if (fl(at / 16) % 2 == 1) {                      # a folder
                        if (f[1] == 46) continue                     # "." and ".."
                        folders++
                        # the folder FLEX in the top folder: "FLEX" and seven spaces, compared, never printed
                        if (qi == 1 && flexdir < 0 && f[1] == 70 && f[2] == 76 && f[3] == 69 && f[4] == 88 && f[5] == 32 && f[6] == 32 && f[7] == 32 && f[8] == 32 && f[9] == 32 && f[10] == 32 && f[11] == 32) { flexdir = first; fx = "no" }
                        if (first >= 2 && first < want && !(first in seen)) { seen[first] = 1; queue[qn++] = first }
                        else if (first != 0) walk = "partial"
                        continue
                    }
                    files++
                    size = f[29] + 256 * f[30] + 65536 * f[31] + 16777216 * f[32]
                    # the file flex.img in that folder: "FLEX    IMG"
                    if (d == flexdir && d >= 2 && fx == "no" && f[1] == 70 && f[2] == 76 && f[3] == 69 && f[4] == 88 && f[5] == 32 && f[6] == 32 && f[7] == 32 && f[8] == 32 && f[9] == 73 && f[10] == 77 && f[11] == 71) {
                        fx = "yes"; fxsize = size; fxn = 0; fxp = 0; fxok = 0
                        need = ceil(size / clus); cc = first; prev = -2
                        while (cc >= 2 && cc < want && fxn <= need) {
                            fxn++; if (cc != prev + 1) fxp++
                            prev = cc
                            if (!(cc in nxt)) { cc = 0; break }
                            cc = nxt[cc]
                        }
                        if (fxn == need && cc >= eoc) fxok = 1
                    }
                    if (size == 0 || first < 2 || first >= want) continue
                    lim = ceil(size / clus) + 1; steps = 0; cc = first; top = 0
                    while (cc >= 2 && cc < want && steps++ < lim) { if (cc > top) top = cc; if (!(cc in nxt)) { walk = "partial"; break }; cc = nxt[cc] }
                    e = endsec(top)
                    for (i = 1; i <= ncut; i++) if (e > cut[i] * 2048) mf[i]++
                }
                close(cmd)
            }
        }
        if (qi < qn && walk == "complete") walk = "partial"
        num("files", files); num("folders", folders); out("walk", walk)
        for (i = 1; i <= ncut; i++) num("move_" cut[i] "_files", mf[i])
        out("flex_img", fx)
        if (fx == "yes") { num("flex_img_bytes", fxsize); num("flex_img_clusters", fxn); num("flex_img_pieces", fxp); out("flex_img_chain", fxok ? "ok" : "broken") }
        out("status", "ok")
    }' 2>/dev/null
}
SPACE_FLOOR_MIB="${AZ01_FREE_FLOOR_MIB:-144}"
SPACE_MIN_MIB=48
SPACE_HEADROOM_MIB=128
SPACE_CAP_MIB=256
SPACE_OWN_CAP_MIB=48                # as the guard: what Flex's own files under system/ already take counts as free, up to this
stock_usb_img=no; stock_usb_img_bytes=0; stock_usb_img_kb=0; usb_img_bytes=0
data_reserved_kb=unknown; space_free_mib=unknown; space_effective_mib=unknown; space_verdict=unknown; space_usb_mib=0; space_own_mib=0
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
        own=$(du -k -s "$DATA_STAGE/$DATA_NS/system" 2>/dev/null | awk '{ print $1 }' | head -n 1 | tr -cd '0-9')
        [ -n "$own" ] && space_own_mib=$((own / 1024))
        [ "$space_own_mib" -gt "$SPACE_OWN_CAP_MIB" ] && space_own_mib="$SPACE_OWN_CAP_MIB"
        space_effective_mib=$((v + space_own_mib))
        [ "$usb_img" = yes ] && [ "$usb_flag" != yes ] && space_effective_mib=$((v + space_own_mib + usb_img_kb / 1024))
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
    # is the stock drive's file fully allocated (within 4 MiB), or only partly (a sparse file: what a computer writes into the drive's empty space then takes real space on this partition)
    stock_usb_img_reserved=none
    if [ "$stock_usb_img" = yes ]; then
        if [ "$((stock_usb_img_kb + 4096))" -ge "$((stock_usb_img_bytes / 1024))" ]; then stock_usb_img_reserved=full; else stock_usb_img_reserved=partial; fi
    fi
    echo "result stock_usb_img_reserved=$stock_usb_img_reserved"
    echo "result data_reserved_kb=$data_reserved_kb"
    echo "result space_free_mib=$space_free_mib"
    echo "result space_effective_mib=$space_effective_mib"
    echo "result space_own_mib=$space_own_mib"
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
    echo "result dualboot_kexec=$dualboot_kexec"
    echo "result dualboot_kexec_loaded=$kx_loaded"
    echo "result dualboot_kexec_crash_loaded=$kx_crash"
    echo "result dualboot_kexec_tool=$kx_tool"
    echo "result dualboot_cpu1_can_go_offline=$kx_cpu1"
    echo "result dualboot_fdt=$kx_fdt"
    echo "result dualboot_config=$kx_config"
    [ -n "$kx_config_lines" ] && echo "$kx_config_lines" | grep "^result "
    echo "result dualboot_fs_asked=$fs_asked"
    echo "result dualboot_fs_why=$fs_why"
    echo "result dualboot_fs_waited_s=$fs_waited"
    echo "result dualboot_fs_controller_up_s=$fs_dev_up"
    echo "result dualboot_fs_sent_up_s=$fs_sent_up"
    echo "result dualboot_fs_reply_up_s=$fs_reply_up"
    echo "result dualboot_fs_reply_ms=$fs_reply_ms"
    echo "result dualboot_fs_reply_hex=$fs_reply_hex"
    echo "result dualboot_fs_value=$fs_value"
    echo "result dualboot_fs_held=$fs_held"
    echo "result dualboot_fs_no_reply_s=$( [ "$fs_why" = no-reply ] && echo "$FS_REPLY_S" )"
    echo "result dualboot_fs_bytes_received=$fs_bytes"
    echo "result dualboot_fs_raw=$fs_raw"
    echo "result dualboot_trial_installed=$db_installed"
    echo "result dualboot_trial_files=$db_files"
    echo "result dualboot_trial_this_start=$db_this"
    echo "result dualboot_trial_loader_said=$db_said"
    echo "result dualboot_trial_mem_total_kb=$db_mem"
    echo "result dualboot_trial_last=$db_last"
    echo "result dualboot_trial_last_id=$db_id"
    echo "result dualboot_trial_last_stock_app_seen=$db_confirmed"
    echo "result dualboot_trial_last_flex_up_s=$db_t_flex"
    echo "result dualboot_trial_last_ramdisk_up_s=$db_t_ramdisk"
    echo "result dualboot_trial_last_unpacked_up_s=$db_t_unpacked"
    echo "result dualboot_trial_last_ready_up_s=$db_t_ready"
    echo "result dualboot_trial_last_switch_up_s=$db_t_switch"
    echo "result dualboot_trial_last_app_seen_up_s=$db_t_app"
    echo "result dualboot_trial_last_app_still_running_up_s=$db_t_app2"
    printf '%s\n' "$db_lines" | sed -n -e '/./s/^/result dualboot_trial_log=/p'
    echo "result rootfs_slot_kb=$rootfs_slot_kb"
    echo "result rootfs_fs_kb=$rootfs_fs_kb"
    echo "result rootfs_used_kb=$rootfs_used_kb"
    echo "result rootfs_free_kb=$rootfs_free_kb"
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
    echo "free for a non-root user (df -m, as the guard reads it): $space_free_mib MiB; kept for root only: $data_reserved_kb KiB; Flex's own files under system/ (journals, overlays), counted as free up to $SPACE_OWN_CAP_MIB MiB: $space_own_mib MiB"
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
prev_guard=not-run; prev_guard_free_mib=unknown; prev_reset=no; prev_journal_wiped=no
# The lines that tell what a start did, looked for in the WHOLE start (first occurrences first).
PREV_KEY="Got versions|DFU|FW ver|Finish App Load|Requested|reboot|loader|exitCode|Close app requested|usb-guard|refusing|Failed|error"
# The app's OWN lines, and how a start ends in the words of its start script (/usr/Evil/Scripts/evil).
# They are looked for in the whole start, not only under evil.service: the end reasons are written
# by a short-lived `logger`, which the journal does not always file under the unit; and after a
# Flex reset (footswitches 2+3) the journal files of the running start are deleted, so systemd's
# own "Starting" / "Started" entries for the app are gone while the app's later lines are there.
PREV_APP="Finish App Load|Evil start done|Got versions: from json|Close app requested"
PREV_END="Requested reboot to loader|Requested Power Off|Requested Factory Reset|Requested reboot"
# prev_scan BOOT: what one start did. Sets pf_entry (systemd logged the app's start), pf_started
# (that, or the app's own lines are there), pf_wiped (the app's lines without the start entry: the
# first part of this start's journal is gone), pf_loaded, pf_reset and pf_end (the LAST end reason).
prev_scan() {
    pf_entry=no; pf_started=no; pf_wiped=no; pf_loaded=no; pf_reset=no; pf_end=none
    journalctl -D "$PREV_JOURNAL" -b "$1" -u evil.service -o cat --no-pager 2>/dev/null | grep -v -F "$PREV_NOISE" > "$PROBE_PREV.evil" || true
    journalctl -D "$PREV_JOURNAL" -b "$1" -o cat --no-pager 2>/dev/null | grep -v -F "$PREV_NOISE" | grep -E "$PREV_APP|$PREV_END" > "$PROBE_PREV.app" || true
    pf_n=$(grep -c -E "^(Starting|Started) " "$PROBE_PREV.evil" 2>/dev/null)
    [ "${pf_n:-0}" -gt 0 ] 2>/dev/null && pf_entry=yes
    [ "$pf_entry" = yes ] && pf_started=yes
    [ -s "$PROBE_PREV.app" ] && pf_started=yes
    [ "$pf_started" = yes ] && [ "$pf_entry" = no ] && pf_wiped=yes
    grep -q -F "Finish App Load" "$PROBE_PREV.app" 2>/dev/null && pf_loaded=yes
    grep -q -F "Requested Factory Reset" "$PROBE_PREV.app" 2>/dev/null && pf_reset=yes
    pf_v=$(grep -o -E "$PREV_END" "$PROBE_PREV.app" 2>/dev/null | tail -n 1)
    [ -n "$pf_v" ] && pf_end="$pf_v"
    return 0
}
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
    # The one-line answer, from the newest start, taken from the WHOLE of that start's lines
    # (never a tail: the app logs tens of thousands of lines, and "Starting" is the first of
    # them). The same test as the per-start lines below (prev_scan): systemd's own "Starting" /
    # "Started" for evil.service, or the app's own lines. Then how the start ended, in the words
    # of the app's start script, and whether the app said it had finished loading. The usb guard
    # says why it refused.
    prev_scan "$prev_newest"
    journalctl -D "$PREV_JOURNAL" -b "$prev_newest" -u az01-hybrid-usb-guard.service -o cat --no-pager 2>/dev/null | tail -n 50 > "$PROBE_PREV.guard" || true
    # the usb guard's own verdict in that start: its last line says allowed or refusing, and how
    # many MiB it counted as free
    v=$(grep "az01-hybrid-usb-guard:" "$PROBE_PREV.guard" 2>/dev/null | tail -n 1)
    [ -n "$v" ] && prev_guard=allowed
    printf '%s\n' "$v" | grep -q "refusing" 2>/dev/null && prev_guard=refused
    v=$(printf '%s\n' "$v" | sed -n -e 's/.*[^0-9]\([0-9][0-9]*\) MiB effective free.*/\1/p' | head -n 1)
    [ -n "$v" ] && prev_guard_free_mib="$v"
    prev_app=never
    [ "$pf_started" = yes ] && prev_app=started
    prev_loaded="$pf_loaded"; prev_end="$pf_end"; prev_reset="$pf_reset"; prev_journal_wiped="$pf_wiped"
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
    echo "result prev_reset=$prev_reset"
    echo "result prev_journal_wiped=$prev_journal_wiped"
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
            prev_scan "$b"
            echo "reached the start of evil.service (the app): $pf_started"
            echo "the app said it finished loading: $pf_loaded; end reason (the last one): $pf_end; factory reset asked for in this start: $pf_reset"
            [ "$pf_wiped" = yes ] && echo "NOTE: the journal was wiped while this start ran: systemd's start entry for the app is gone, but the app's own later lines are there. A Flex reset (footswitches 2+3) does that; the lines from before it are lost."
            echo "--- key lines: the usb guard in this start (allowed or refused, and the free space it counted) ---"
            v=$(journalctl -D "$PREV_JOURNAL" -b "$b" -u az01-hybrid-usb-guard.service --no-pager --no-hostname 2>/dev/null | grep "az01-hybrid-usb-guard" | tail -n 6)
            if [ -n "$v" ]; then printf '%s\n' "$v"; else echo "(the usb guard logged nothing in this start: it did not run)"; fi
            echo "--- key lines: the drive inside the MX5 drive in this start (used or not and why, how long the map took, memory before the app and at shutdown) ---"
            v=$(journalctl -D "$PREV_JOURNAL" -b "$b" -u az01-hybrid-inside.service -o cat --no-pager 2>/dev/null | grep "^az01-hybrid-inside: " | tail -n 12)
            if [ -n "$v" ]; then printf '%s\n' "$v"; else echo "(nothing logged: a firmware from before this step, or the step did not run)"; fi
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
rm -f "$PROBE_PREV.boots" "$PROBE_PREV.evil" "$PROBE_PREV.guard" "$PROBE_PREV.app" 2>/dev/null || true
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

# ---- LAST, how full the stock USB drive is (stock_drive_scan, above: read-only, from its FAT).
# It comes last because a full 2600 MiB drive takes this awk a while, and the report as it stood
# is already on the disk if systemd ends the unit first. The scan prints key=value lines; only
# keys with plain numbers or words are let through.
PROBE_FS="$PROBE_DIR/probe.fs"
INSIDE_SCRIPT="${AZ01_INSIDE_SCRIPT:-/usr/local/sbin/az01-hybrid-inside.sh}"
{
    stock_fs=missing
    : > "$PROBE_FS.kv" 2>/dev/null || true
    if [ "$stock_usb_img" = yes ]; then
        stock_fs=unreadable
        stock_drive_scan "$DATA_STAGE/Evil/usb.img" "$stock_usb_img_kb" | grep -E "^[a-z_0-9]+=[A-Za-z0-9-]+$" | head -n 40 > "$PROBE_FS.kv" 2>/dev/null || true
        v=$(sed -n -e 's/^status=//p' "$PROBE_FS.kv" 2>/dev/null | tail -n 1)
        [ -n "$v" ] && stock_fs="$v"
    fi
    echo "=== STOCK USB DRIVE: how full it is, read from its FAT (read-only; counts and sizes, never a name) ==="
    echo "the file: $DATA_STAGE/Evil/usb.img (the original firmware's own USB drive; never changed): $stock_usb_img, size as a file $stock_usb_img_bytes bytes, $stock_usb_img_kb KiB really on disk"
    echo "result stock_fs=$stock_fs"
    [ "$stock_fs" = missing ] && echo "(there is no stock usb.img on this MX5)"
    [ "$stock_fs" = unreadable ] && echo "(the image could not be read)"
    [ "$stock_fs" = no-fat ] && echo "(no FAT filesystem was found in it: neither at its start nor in its first partition)"
    [ "$stock_fs" = not-parsed ] && echo "(it is exFAT, which this test does not parse)"
    [ "$stock_fs" = fat-unreadable ] && echo "(the FAT table could not be read whole)"
    grep -v "^status=" "$PROBE_FS.kv" 2>/dev/null | sed -e 's/^/result stock_fs_/'
    echo "--- what the lines mean ---"
    echo "layout: mbr = a partition table (the first partition is read), bare = the FAT starts at byte 0. part_type: the partition's type byte (0c = FAT32)."
    echo "total_kib / used_kib / free_kib: data clusters x cluster size / clusters in use / free clusters, from the FAT itself. meta_kib: everything before the first data cluster."
    echo "files, folders: counts of directory entries. walk: complete, or partial (a limit or a broken chain: the counts are a lower bound)."
    echo "high_mib: where the highest used cluster ends, in MiB from the start of the drive: a shrink to that size moves nothing."
    echo "move_N_mib / move_N_files: used clusters that end beyond N MiB from the start of the drive, and the files that have one there: what a shrink to N MiB would move."
    echo "punch_kib: KiB really on disk - used_kib - meta_kib: the most that punching holes into every free cluster could free."
    echo "dirty: yes when the boot sector's dirty bit is set (dirty_boot) or FAT entry 1 lacks its clean-shutdown bit (dirty_fat). fat_hard_error: FAT entry 1 lacks its no-disk-error bit."
    echo "fats / fats_match: how many copies of the FAT there are, and whether the second is byte for byte the first (single = there is only one)."
    echo "flex_img: is there a file flex.img in a folder FLEX at the top of the drive (yes, no, no-folder). With yes: its size (flex_img_bytes), the clusters of its chain, in how many unbroken pieces they lie (flex_img_pieces), and whether the chain fits the size (flex_img_chain)."
    echo
    echo "=== INSIDE THE MX5 DRIVE: would Flex Prime use FLEX/flex.img as its USB drive (read-only: nothing is written, mounted or checked) ==="
    if [ -x "$INSIDE_SCRIPT" ] && [ "$stock_usb_img" = yes ]; then
        AZ01_STAGE_MP="$DATA_STAGE" AZ01_STOCK_IMG="$DATA_STAGE/Evil/usb.img" AZ01_DATA_MP="$DATA_STAGE/$DATA_NS" AZ01_INSIDE_RUN="$PROBE_DIR/inside" \
            "$INSIDE_SCRIPT" check 2>/dev/null < /dev/null | grep -E "^[a-z_]+=[A-Za-z0-9-]+$" | head -n 20 | sed -e 's/^/result inside_/'
    else
        echo "result inside_map=not-run"
    fi
    echo "--- what the lines mean ---"
    echo "inside_flex_img: yes, no (a folder FLEX without the file), no-folder, unknown (the drive failed a check before its folders were read)."
    echo "inside_map: yes = every check held and a READ-ONLY map of the file was built on a read-only loop and removed again; no = not built, and inside_reason says why (ok when built)."
    echo "inside_scan_ms / inside_map_ms: how long reading the FAT and the folders took, and how long making and removing the map took. inside_mib, inside_pieces: the file's size and in how many unbroken runs it lies."
    echo "inside_cache: the map saved by the last good Flex Prime start. valid = every byte it was read from is unchanged AND it is line for line what this test's full read found; stale = something changed since (the next start reads everything again and saves a new one); none = no saved map; WRONG = unchanged bytes but different lines, which must never happen: please share this report. inside_cache_ms: how long that check took, which is what a Flex Prime start now spends instead of inside_scan_ms. inside_last_cache: hit when the last start used the saved map, miss when it read everything, off."
    echo "inside_dio: 1 when the kernel took direct I/O for the loop under the map, 0 when not, unknown when no map was built."
    echo "inside_verified: yes when this exact map already passed the whole-file comparison in a Flex Prime start (that comparison reads the file twice and is not run in this test)."
    echo "inside_last_mode / inside_last_reason / inside_last_total_ms / inside_last_scan_ms: what the last Flex Prime start used (inside, alongside, none = no such start yet), why, and how long its map step took."
    echo
} > "$PROBE_FS" 2>&1 || true
publish "$PROBE_HEAD" "$PROBE_PREV" "$PROBE_FS" "$PROBE_DATA" "$PROBE_TAIL"
rm -f "$PROBE_HEAD" "$PROBE_PREV" "$PROBE_DATA" "$PROBE_TAIL" "$PROBE_FS" "$PROBE_FS.kv" 2>/dev/null || true

exit 0
