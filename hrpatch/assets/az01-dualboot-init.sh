#!/bin/sh
# az01-dualboot-init.sh : /init of the DUAL BOOT TRIAL's ramdisk (stage 1a).
#
# Runs under HeadRush's own MX5 2.7 kernel, right after the hand-over from the hardware test
# (az01-dualboot-trial.sh), with HeadRush's own BusyBox from the MX5 2.7 system. Its job: put
# HeadRush's MX5 2.7 system, byte for byte, where that kernel can start it, and start it.
#
#   1. find the MX5's data partition by its fixed id and check that the hardware test's marker
#      for this hand-over is there; write every step, with the time, to the log next to it
#   2. unpack HeadRush's MX5 2.7 system (/stock/rootfs.xz, HeadRush's own file) into memory and
#      check its SHA-256 against HeadRush's 2.7 system
#   3. mount it read-only (stock also runs read-only) through /dev/loop7; stock's own scripts
#      use /dev/loop1 by name for the stock drive, so that one stays free
#   4. make a controller update impossible, in three independent ways (see CONTROLLER below)
#   5. hand over to stock's own start-up (switch_root to /sbin/init)
#
# Nothing is written anywhere except the log on the data partition. The system partition, the
# MX5's start-up program and its settings are not opened.
#
# ANY step that fails: the reason goes to the log and the MX5 restarts (reboot -f). The
# controller then answers "nothing held", so the hardware test starts as usual and reports it.
PATH=/bin; export PATH
LC_ALL=C; export LC_ALL

DATA_PARTUUID="931ad49d-ad59-0849-833a-9bf00af5b60e"    # the id in stock's own mount unit
ROOT_BYTES=314572800
MIN_AVAIL_KB="${AZ01_DB_MIN_AVAIL_KB:-655360}"           # 640 MiB free before 300 MiB are used
QML=/usr/Evil/Assignments/HG04_Control_Surface_MIDI_1_Device.qml
FW=/usr/Evil/Firmware
UPDATER=/usr/sbin/midifirmup
APP_WAIT_STEPS="${AZ01_DB_APP_WAIT_STEPS:-60}"           # x 5 s: how long to look for the stock app

DD=""; ID=0; PENDING=""
up() { cut -d' ' -f1 /proc/uptime 2>/dev/null; }
log() {         # log STAGE "key=value ..."
    line="id=$ID who=ramdisk stage=$1 up=$(up)${2:+ $2}"
    echo "az01-dualboot: $line" > /dev/console 2>/dev/null
    if [ -n "$DD" ]; then echo "$line" >> "$DD/log"; sync
    else PENDING="$PENDING$line
"; fi
}
fail() {
    log failed "reason=$1"
    [ -n "$DD" ] && { sync; umount /data 2>/dev/null; }
    sync; sleep 2
    reboot -f
    sleep 60
    exit 1
}
avail_kb() { awk '/^MemAvailable:/ { print $2; exit }' /proc/meminfo 2>/dev/null; }

mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev 2>/dev/null
echo "az01-dualboot: ramdisk started on $(uname -r)" > /dev/console 2>/dev/null

# ---- 1. the data partition, by the id in its partition table entry (GPT: 128-byte entries from
#         sector 2; the entry's own id is its bytes 16-31, the first three groups byte-swapped)
find_data() {
    for b in /sys/block/*; do
        disk=${b##*/}
        case "$disk" in loop*|ram*|*boot*|*rpmb*) continue ;; esac
        [ -b "/dev/$disk" ] || continue
        i=0
        while [ "$i" -lt 32 ]; do
            g=$(dd if="/dev/$disk" bs=1 skip=$((1024 + i * 128 + 16)) count=16 2>/dev/null | od -An -v -tx1 | tr -d ' \n')
            u=$(echo "$g" | awk '{ print substr($0,7,2) substr($0,5,2) substr($0,3,2) substr($0,1,2) "-" substr($0,11,2) substr($0,9,2) "-" substr($0,15,2) substr($0,13,2) "-" substr($0,17,4) "-" substr($0,21,12) }')
            if [ "$u" = "$DATA_PARTUUID" ]; then
                n=$((i + 1))
                for dev in "/dev/${disk}p$n" "/dev/$disk$n"; do
                    [ -b "$dev" ] && { echo "$dev"; return 0; }
                done
            fi
            i=$((i + 1))
        done
    done
    return 1
}
t=0; dev=""
while [ "$t" -lt 20 ]; do
    dev=$(find_data) && break
    dev=""; t=$((t + 1)); sleep 1
done
[ -n "$dev" ] || fail no-data-partition
mount -t ext4 "$dev" /data || fail data-partition-does-not-mount
[ -f /data/hybrid/dualboot/attempt ] || { umount /data; fail no-marker; }
DD=/data/hybrid/dualboot
ID=$(sed -n 's/^id=//p' "$DD/attempt" | head -n 1 | tr -cd '0-9'); [ -n "$ID" ] || ID=0
printf '%s' "$PENDING" | sed "s/^id=0 /id=$ID /" >> "$DD/log"; PENDING=""
log ramdisk-started "kernel=$(uname -r) data=${dev##*/} waited_s=$t avail_kb=$(avail_kb)"

# Stock deletes its drive and makes a new one when either of these is missing (the hardware
# test checked the same before the hand-over).
[ -f /data/Evil/usb.img ] && [ -e /data/Evil/new_usb_flag ] || fail stock-drive-not-there

# ---- 2. HeadRush's MX5 2.7 system, into memory
a=$(avail_kb | tr -cd '0-9')
[ -n "$a" ] && [ "$a" -ge "$MIN_AVAIL_KB" ] || fail too-little-memory
mount -t tmpfs -o size=330m,mode=0755 tmpfs /sr || fail no-tmpfs
xz -dc /stock/rootfs.xz > /sr/rootfs.img || fail unpack
[ "$(wc -c < /sr/rootfs.img)" = "$ROOT_BYTES" ] || fail unpacked-size
want=$(sed -n 's/^rootfs_sha256=//p' /stock/pins | head -n 1)
got=$(sha256sum /sr/rootfs.img | cut -d' ' -f1)
[ "${#want}" = 64 ] && [ "$got" = "$want" ] || fail system-hash-wrong
rm -f /stock/rootfs.xz
log system-unpacked "avail_kb=$(avail_kb)"

# ---- 3. mount it
losetup -r /dev/loop7 /sr/rootfs.img || fail loop
mount -t ext4 -o ro /dev/loop7 /newroot || fail system-does-not-mount
[ -x /newroot/usr/lib/systemd/systemd ] || fail no-start-up-program

# ---- 4. CONTROLLER. Stock's app updates the controller's firmware when its version differs
#         from firmware.json AND a *.rbin file is in $FW; it then sends the controller its
#         update-mode message and runs $UPDATER. Under this ramdisk none of that can happen:
#           a. $FW is covered by an empty, read-only folder that holds firmware.json only:
#              no *.rbin, which is how the Flex hybrid has always been kept safe;
#           b. the controller script is covered by a copy without the update-mode message;
#           c. $UPDATER is covered by a script that does nothing.
#         Each is checked below. One that is not in place: no hand-over.
cp "/newroot$FW/firmware.json" /sr/firmware.json 2>/dev/null || true
mount -t tmpfs -o size=64k,mode=0755 tmpfs "/newroot$FW" || fail controller-a
[ -f /sr/firmware.json ] && cp /sr/firmware.json "/newroot$FW/firmware.json"
mount -o remount,ro "/newroot$FW" || fail controller-a
cp /stock/qml /sr/qml && cp /stock/stub /sr/stub && chmod 644 /sr/qml && chmod 755 /sr/stub || fail controller-copy
mount -o bind /sr/qml "/newroot$QML" || fail controller-b
mount -o bind /sr/stub "/newroot$UPDATER" || fail controller-c
[ -z "$(ls -A "/newroot$FW" | grep -v '^firmware\.json$')" ] || fail controller-a-check
ls "/newroot$FW" | grep -qi '\.rbin$' && fail controller-a-check
grep -q '1A 72' "/newroot$QML" && fail controller-b-check
grep -q 'F0 00 01 05 00 1A 41 00 00 F7' "/newroot$QML" || fail controller-b-check
cmp -s /stock/stub "/newroot$UPDATER" || fail controller-c-check
log system-ready "avail_kb=$(avail_kb)"

# ---- 5. hand over to stock's own start-up
# One small watcher stays behind, running stock's own shell inside stock's system: when the
# stock app is running it adds one line to the log, and one more 30 s later. That is all it does.
chroot /newroot /bin/sh -c '
    i=0; L=/media/az01-internal/hybrid/dualboot/log
    while [ $i -lt '"$APP_WAIT_STEPS"' ]; do
        sleep 5; i=$((i + 1))
        if pidof Evil >/dev/null 2>&1 && [ -f $L ]; then
            echo "id='"$ID"' who=stock stage=app-seen up=$(cut -d" " -f1 /proc/uptime)" >> $L; sync
            sleep 30
            pidof Evil >/dev/null 2>&1 && echo "id='"$ID"' who=stock stage=app-still-running up=$(cut -d" " -f1 /proc/uptime)" >> $L
            sync; exit 0
        fi
    done' < /dev/null > /dev/null 2>&1 &
log switch-root
sync
umount /data || fail data-partition-busy
DD=""
mount -o move /sys /newroot/sys 2>/dev/null
mount -o move /proc /newroot/proc 2>/dev/null
mount -o move /dev /newroot/dev 2>/dev/null
exec switch_root /newroot /sbin/init
echo "az01-dualboot: switch_root failed" > /dev/console 2>/dev/null
sleep 2
reboot -f
