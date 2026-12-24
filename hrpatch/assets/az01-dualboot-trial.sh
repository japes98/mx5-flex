#!/bin/sh
# az01-dualboot-trial.sh : DUAL BOOT TRIAL, stage 1a. Only in the trial variant of the hardware test.
#
#     az01-dualboot-trial.sh handover "<the controller's answer, as hex bytes>"
#
# The hardware test asks the controller once which footswitches were held at power-on (see
# az01-stage1-probe.sh) and calls this with the answer. This script sends NOTHING to the
# controller and never opens its device.
#
# Only when the answer is exactly "footswitches 1 and 3" (05) AND every check below passes, the
# MX5 is handed over to HeadRush's own MX5 2.7 kernel with kexec: the running system shuts down
# cleanly and the other kernel starts, without going through the MX5's start-up program. That
# program, its settings and its boot script are not read, not written and not involved.
#
# In EVERY other case this script returns and the hardware test goes on exactly as always. The
# reason is written to $RUN/this-start, which the test puts into its report.
#
# What is loaded:
#   kernel       HeadRush's MX5 2.7 kernel, byte for byte (checked by SHA-256 before every use)
#   ramdisk      a small start-up system holding HeadRush's own MX5 2.7 system, byte for byte
#                (checked by SHA-256 before every use). Its /init is az01-dualboot-init.sh.
#   device tree  the one this kernel was started with (/sys/firmware/fdt). The test system
#                already starts with HeadRush's MX5 2.7 device tree file, so this is the stock
#                tree exactly as the MX5's start-up program prepared it at this power-on.
#   command line the one this kernel was started with (/proc/cmdline), unchanged.
#
# NEVER A LOOP. A hand-over needs the controller to say 05, which it only does for the first
# question after it got power with both footswitches held. And one that was not seen to reach
# the stock app is never followed by another at the very next start: that start refuses.
set -u
LC_ALL=C; export LC_ALL

SHARE="${AZ01_DB_SHARE:-/usr/local/share/az01-dualboot}"
ZIMAGE="$SHARE/zImage"
INITRD="$SHARE/initrd"
PINS="$SHARE/pins"
DATA="${AZ01_DB_DATA:-/mnt/az01-data}"
D="$DATA/hybrid/dualboot"
RUN="${AZ01_DB_RUN:-/run/az01-dualboot}"
SYS="${AZ01_DB_SYS:-/sys}"
PROC="${AZ01_DB_PROC:-/proc}"
KEXEC="${AZ01_DB_KEXEC:-/usr/sbin/kexec}"
SYSTEMCTL="${AZ01_DB_SYSTEMCTL:-systemctl}"
SCREEN="${AZ01_DB_SCREEN:-/usr/local/sbin/az01-hybrid-screen.sh}"
DATA_WAIT_S="${AZ01_DB_DATA_WAIT_S:-15}"
GONE_WAIT_S="${AZ01_DB_GONE_WAIT_S:-120}"
MIN_MEM_KB="${AZ01_DB_MIN_MEM_KB:-786432}"       # 768 MiB: the ramdisk keeps 300 MiB of it
WANT="f0 00 01 05 00 1a 41 00 01 05 f7"           # footswitches 1 and 3, nothing else

up_s() { awk '{ print $1; exit }' "$PROC/uptime" 2>/dev/null; }
get() { sed -n "s/^$2=//p" "$1" 2>/dev/null | head -n 1; }

decided=no
decide() {      # decide handover|normal <reason> : what this start did, for the report
    [ "$decided" = yes ] && return 0
    decided=yes
    mkdir -p "$RUN" 2>/dev/null || true
    { echo "decision=$1"; echo "reason=$2"; echo "up=$(up_s)"; } > "$RUN/this-start" 2>/dev/null || true
}

# A hand-over that was started at an earlier start is settled first, whatever was held now:
# was the stock app seen running after it?  ($D/attempt is written just before a hand-over and
# moved to $D/last here, so it is looked at exactly once.)
prev_unconfirmed=no
settle_previous() {
    [ -f "$D/attempt" ] || return 0
    pid=$(get "$D/attempt" id | tr -cd '0-9')
    confirmed=no
    if [ -n "$pid" ] && grep -q "^id=$pid who=stock stage=app-seen " "$D/log" 2>/dev/null; then confirmed=yes; fi
    { cat "$D/attempt"; echo "confirmed=$confirmed"; } > "$D/last.new" 2>/dev/null && mv -f "$D/last.new" "$D/last" 2>/dev/null
    rm -f "$D/attempt" 2>/dev/null
    sync
    [ "$confirmed" = yes ] || prev_unconfirmed=yes
}

sha_of() { sha256sum "$1" 2>/dev/null | awk '{ print $1; exit }'; }

handover() {
    reply=$(printf '%s' "${1:-}" | tr -cd '0-9a-f ' | sed -e 's/  */ /g' -e 's/^ //' -e 's/ $//')

    # the data partition (where the marker and the log live) is mounted by now, or within seconds
    n=0
    while [ ! -d "$DATA/hybrid" ] && [ "$n" -lt "$DATA_WAIT_S" ]; do n=$((n + 1)); sleep 1; done
    have_data=no
    if [ -d "$DATA/hybrid" ] && mkdir -p "$D" 2>/dev/null && [ -w "$D" ]; then have_data=yes; settle_previous; fi

    # 1. the footswitches: exactly 1 and 3. Anything else, or no answer: the normal test.
    if [ -z "$reply" ]; then decide normal no-answer; return 0; fi
    if [ "$reply" != "$WANT" ]; then decide normal not-1-and-3; return 0; fi

    # 2. everything that could make a hand-over go wrong is checked BEFORE anything is loaded
    if [ "$have_data" != yes ]; then decide normal no-data-folder; return 0; fi
    if [ "$prev_unconfirmed" = yes ]; then decide normal previous-hand-over-not-confirmed; return 0; fi
    for f in "$ZIMAGE" "$INITRD" "$PINS"; do
        if [ ! -f "$f" ]; then decide normal missing-file; return 0; fi
    done
    want_z=$(get "$PINS" zimage_sha256); want_i=$(get "$PINS" initrd_sha256)
    if [ "${#want_z}" != 64 ] || [ "${#want_i}" != 64 ]; then decide normal bad-pins; return 0; fi
    if [ "$(sha_of "$ZIMAGE")" != "$want_z" ]; then decide normal kernel-hash-wrong; return 0; fi
    if [ "$(sha_of "$INITRD")" != "$want_i" ]; then decide normal ramdisk-hash-wrong; return 0; fi
    if [ ! -x "$KEXEC" ]; then decide normal no-kexec-program; return 0; fi
    if [ "$(head -c 8 "$SYS/kernel/kexec_loaded" 2>/dev/null | tr -cd '0-9')" != 0 ]; then decide normal kexec-not-available; return 0; fi
    if [ ! -r "$SYS/firmware/fdt" ]; then decide normal no-device-tree; return 0; fi
    cmdline=$(head -n 1 "$PROC/cmdline" 2>/dev/null)
    if [ -z "$cmdline" ]; then decide normal no-command-line; return 0; fi
    mem=$(awk '/^MemTotal:/ { print $2; exit }' "$PROC/meminfo" 2>/dev/null | tr -cd '0-9')
    if [ -z "$mem" ] || [ "$mem" -lt "$MIN_MEM_KB" ]; then decide normal too-little-memory; return 0; fi
    # Stock deletes its drive and makes a new one when either of these is missing. Then: no hand-over.
    if [ ! -f "$DATA/Evil/usb.img" ] || [ ! -e "$DATA/Evil/new_usb_flag" ]; then decide normal stock-drive-not-there; return 0; fi

    # 3. load. Nothing has changed anywhere up to here.
    err=$("$KEXEC" -l "$ZIMAGE" --initrd="$INITRD" --dtb="$SYS/firmware/fdt" --command-line="$cmdline" 2>&1)
    rc=$?
    if [ "$rc" != 0 ]; then
        "$KEXEC" -u >/dev/null 2>&1
        mkdir -p "$RUN" 2>/dev/null; printf '%s\n' "$err" | head -n 3 | tr -cd 'A-Za-z0-9 ._:=/()\n-' > "$RUN/kexec-said" 2>/dev/null
        decide normal kexec-load-refused; return 0
    fi
    if [ "$(head -c 8 "$SYS/kernel/kexec_loaded" 2>/dev/null | tr -cd '0-9')" != 1 ]; then
        "$KEXEC" -u >/dev/null 2>&1; decide normal kexec-did-not-load; return 0
    fi

    # 4. the marker, on the disk before anything starts
    id=$(( $(head -n 1 "$D/count" 2>/dev/null | tr -cd '0-9' | sed 's/^$/0/') + 1 ))
    echo "$id" > "$D/count"
    { echo "id=$id"; echo "flex_up=$(up_s)"; echo "kernel=$(uname -r 2>/dev/null)"; } > "$D/attempt"
    echo "id=$id who=flex stage=loaded up=$(up_s) kexec_loaded=1" >> "$D/log"
    sync

    # 5. go: a clean shutdown of this system (everything unmounted), then the other kernel
    [ -x "$SCREEN" ] && "$SCREEN" "DUAL BOOT TRIAL" "" "STARTING HEADRUSH MX5 2.7." "THIS TAKES ABOUT 1 MINUTE." "" \
        "IF NOTHING HAS CHANGED AFTER" "3 MINUTES, TURN THE MX5 OFF" "AND ON. THE HARDWARE TEST" "THEN STARTS AS USUAL." >/dev/null 2>&1
    echo "id=$id who=flex stage=starting up=$(up_s)" >> "$D/log"
    sync
    decide handover started
    if ! "$SYSTEMCTL" --no-block kexec >/dev/null 2>&1; then
        "$KEXEC" -u >/dev/null 2>&1
        echo "id=$id who=flex stage=not-started up=$(up_s) why=shutdown-refused" >> "$D/log"
        rm -f "$D/attempt"; sync
        decided=no; decide normal kexec-start-refused; return 0
    fi
    # The shutdown stops this script. Still here after two minutes: it did not happen.
    n=0
    while [ "$n" -lt "$GONE_WAIT_S" ]; do n=$((n + 1)); sleep 1; done
    "$KEXEC" -u >/dev/null 2>&1
    echo "id=$id who=flex stage=not-started up=$(up_s) why=still-running" >> "$D/log" 2>/dev/null
    rm -f "$D/attempt" 2>/dev/null; sync
    decided=no; decide normal kexec-did-not-start
    return 0
}

case "${1:-}" in
    handover) handover "${2:-}" ;;
    *) echo "usage: az01-dualboot-trial.sh handover \"<answer hex>\"" >&2; exit 2 ;;
esac
exit 0
