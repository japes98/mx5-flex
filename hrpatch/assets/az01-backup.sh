#!/bin/sh
# az01-backup.sh — on-device, boot-time SAFE backup path for the MX5.
#
# The MX5's USB port is a peripheral (device) port — it cannot host a USB stick.
# So instead of writing to a stick, we expose the unit's internal eMMC to the Mac
# as a **READ-ONLY** USB mass-storage gadget. The Mac then images it (dd) and
# verifies it with its own tools. This is modelled on the stock
# /usr/Evil/Scripts/setup-mass-storage.sh (same configfs mechanism, UDC and IDs),
# but with ro=1 and the whole eMMC as the LUN.
#
# THE HARD SAFETY INVARIANT: the LUN is read-only (ro=1). We read ro back and
# REFUSE to enable the gadget unless it is 1, so the Mac physically cannot write
# the eMMC through this gadget. Nothing in this script ever writes the eMMC.
#
# Signal (no app UI in this mode):
#   • SUCCESS -> the MX5 appears on the Mac as a read-only disk. Image it there.
#   • FAILURE -> no disk appears on the Mac (and the gadget is torn down). Nothing
#                was exposed; nothing was harmed. Reflash stock and retry.
#
# POSIX /bin/sh (busybox ash). No bashisms.

set -u
TAG="az01-backup"
GNAME="az01backup"

# Overridable for testing.
CONFIGFS="${AZ01_CONFIGFS:-/sys/kernel/config}"
SYSBLOCK="${AZ01_SYSBLOCK:-/sys/block}"
DEVDIR="${AZ01_DEV:-/dev}"
UDC_DIR="${AZ01_UDC_DIR:-/sys/class/udc}"
AZ01_TEST="${AZ01_TEST:-0}"
DATA_MP="${AZ01_DATA_MP:-/media/az01-internal}"   # stock data-partition mountpoint
GDIR="$CONFIGFS/usb_gadget/$GNAME"

log()  { echo "[$TAG] $*"; [ -w /dev/kmsg ] && echo "[$TAG] $*" > /dev/kmsg 2>/dev/null; }

fail() {
    log "FAILURE: $*"
    teardown_gadget
    if [ "$AZ01_TEST" = "1" ]; then echo "RESULT=FAIL: $*"; return 1; fi
    while : ; do sleep 3600; done        # stay up (but nothing is exposed)
}

DATA_LIVE=0
LUN_DEVS=""        # space-separated device paths, LUN 0 first (the whole eMMC)

ready() {
    log "READY: MX5 eMMC is exposed READ-ONLY on $((LUN_COUNT)) LUN(s). Image each from the Mac, then reflash stock."
    [ "$DATA_LIVE" = "1" ] && log "NOTE: the data partition was LIVE — its region of the image may be inconsistent (rootfs + boot regions are not)."
    if [ "$AZ01_TEST" = "1" ]; then echo "RESULT=READY luns=$LUN_COUNT data_live=$DATA_LIVE"; return 0; fi
    # the gadget persists in configfs on its own; this service can simply exit.
    exit 0
}

# ---- find the internal eMMC (removable==0) --------------------------------
find_emmc() {
    EMMC=""
    for d in "$SYSBLOCK"/mmcblk*; do
        [ -e "$d" ] || continue
        name=$(basename "$d")
        case "$name" in *boot*|*rpmb*) continue ;; esac
        rem=$(cat "$d/removable" 2>/dev/null || echo 1)
        if [ "$rem" = "0" ]; then EMMC="$name"; break; fi
    done
    # Fallback: pick the first mmcblkN but STILL skip anything flagged removable,
    # so we never mistake an inserted SD card for the internal eMMC.
    [ -n "$EMMC" ] || for d in "$SYSBLOCK"/mmcblk[0-9]; do
        [ -e "$d" ] || continue
        name=$(basename "$d")
        case "$name" in *boot*|*rpmb*) continue ;; esac
        rem=$(cat "$d/removable" 2>/dev/null || echo 1)
        [ "$rem" = "1" ] && continue
        EMMC="$name"; break
    done
    log "internal eMMC: ${EMMC:-(none)}"
    [ -n "$EMMC" ]
}

# Build the LUN device list: the whole eMMC first, then its hardware-boot areas
# (mmcblkNboot0/boot1) when present — they are separate from the main disk and
# hold the Rockchip loader, so a "full" backup must capture them too.
discover_luns() {
    LUN_DEVS="$DEVDIR/$EMMC"
    for suf in boot0 boot1; do
        if [ -e "$SYSBLOCK/${EMMC}$suf" ] || [ -b "$DEVDIR/${EMMC}$suf" ]; then
            LUN_DEVS="$LUN_DEVS $DEVDIR/${EMMC}$suf"
            log "including hardware-boot area ${EMMC}$suf as an extra read-only LUN"
        else
            log "hardware-boot area ${EMMC}$suf not present (nothing to expose for it)"
        fi
    done
    # Optional extra READ-ONLY LUN from a PLAIN FILE (e.g. the Stage 0b probe RAM image).
    # GUARDED: with AZ01_EXTRA_LUN_FILE unset this does nothing and the gadget is byte-for-
    # byte the same as before. It is never the eMMC (the eMMC is always LUN 0), so if it
    # can't be opened setup_gadget drops it non-fatally and the main backup disk still
    # appears. The file holds only diagnostics — never modules or firmware — so it does
    # not touch the module-signing / LOADPIN rules.
    if [ -n "${AZ01_EXTRA_LUN_FILE:-}" ] && [ -f "$AZ01_EXTRA_LUN_FILE" ]; then
        LUN_DEVS="$LUN_DEVS $AZ01_EXTRA_LUN_FILE"
        log "including extra read-only LUN $AZ01_EXTRA_LUN_FILE (diagnostics)"
    fi
}

pick_udc() {
    UDC="${AZ01_UDC:-}"
    [ -n "$UDC" ] && return 0
    for u in "$UDC_DIR"/*; do [ -e "$u" ] && { UDC=$(basename "$u"); return 0; }; done
    return 1
}

teardown_gadget() {
    [ -e "$GDIR" ] || return 0
    ( cd "$GDIR" 2>/dev/null || return 0
      echo "" > UDC 2>/dev/null
      rm -f configs/c.1/mass_storage.0 2>/dev/null
      for l in functions/mass_storage.0/lun.*; do rmdir "$l" 2>/dev/null; done
      rmdir functions/mass_storage.0 2>/dev/null
      rmdir configs/c.1/strings/0x409 2>/dev/null
      rmdir configs/c.1 2>/dev/null
      rmdir strings/0x409 2>/dev/null )
    rmdir "$GDIR" 2>/dev/null
    return 0
}

# Try to quiesce the data partition so its image is consistent.
#
# FIRST decide the TRUE state: if the data partition is NOT mounted at all (e.g. a
# Stage 0 image that deliberately never mounts it), then nothing is writing that
# region and the image is consistent — DATA_LIVE stays 0. Reporting DATA-LIVE here
# would be a false alarm (the old code hit the `else` branch because `umount` of an
# unmounted path fails). Only if it IS mounted do we try to pause it: unmount, else
# remount read-only, and only if BOTH fail is it genuinely live (DATA_LIVE=1).
quiesce_data() {
    # Stage 1 forces this on: the data partition is deliberately LEFT MOUNTED (the app runs
    # against its bind), so nothing may be unmounted and the data region is genuinely live.
    # Reporting DATA-LIVE here is CORRECT, not a false alarm — on Flex $DATA_MP defaults to a
    # bind of /data, so an unmount would "succeed" while /mnt/az01-data, /data and the /etc,/var
    # overlays stay live and DATA_LIVE would wrongly read 0 (v7.0 review item 3).
    if [ "${AZ01_FORCE_DATA_LIVE:-0}" = "1" ]; then
        DATA_LIVE=1
        log "data partition is intentionally LIVE (Stage 1 runs the app against it) — not unmounting anything; the data region of the image is NOT consistent (rootfs + boot regions are)"
        return 0
    fi
    if ! mountpoint -q "$DATA_MP" 2>/dev/null; then
        DATA_LIVE=0
        log "data partition is not mounted at $DATA_MP — its image region is consistent (nothing is writing it)"
        return 0
    fi
    # It is mounted. In test mode we never touch real mounts; report consistent.
    [ "$AZ01_TEST" = "1" ] && { DATA_LIVE=0; return 0; }
    if umount "$DATA_MP" 2>/dev/null; then
        log "data partition unmounted"
    elif mount -o remount,ro "$DATA_MP" 2>/dev/null; then
        log "data partition remounted read-only"
    else
        DATA_LIVE=1
        log "WARNING: could not unmount or remount-ro $DATA_MP (overlays in use) — data region may be inconsistent"
    fi
}

# A boot area that the gadget can't open must be DROPPED, not fatal. This hook
# lets the tests exercise that drop path (AZ01_TEST=1 + a space-separated list of
# device basenames to treat as unopenable). It has NO effect in production.
lun_unopenable() {
    [ "$AZ01_TEST" = "1" ] || return 1
    bn=$(basename "$1")
    for x in ${AZ01_TEST_UNOPENABLE:-}; do [ "$x" = "$bn" ] && return 0; done
    return 1
}

setup_gadget() {
    # The whole eMMC (first device) is MANDATORY and must be a real block device.
    # The hardware-boot areas (boot0/boot1) are BEST-EFFORT: if one isn't a block
    # device, drop it here with a message — the main eMMC backup still proceeds.
    EMMC_DEV=""
    for dev in $LUN_DEVS; do EMMC_DEV="$dev"; break; done
    if [ "$AZ01_TEST" != "1" ] && [ ! -b "$EMMC_DEV" ]; then
        log "internal eMMC $EMMC_DEV is not a block device"; return 1
    fi
    kept="$EMMC_DEV"
    for dev in $LUN_DEVS; do
        [ "$dev" = "$EMMC_DEV" ] && continue
        # a block device (boot areas) OR a plain file (the optional diagnostics LUN)
        if [ "$AZ01_TEST" = "1" ] || [ -b "$dev" ] || [ -f "$dev" ]; then
            kept="$kept $dev"
        else
            log "extra LUN $dev is neither a block device nor a file — dropping it (main eMMC still backed up)"
        fi
    done
    LUN_DEVS="$kept"
    teardown_gadget
    mkdir -p "$GDIR" || return 1
    serial=$(cat /tmp/evil-serial-number 2>/dev/null || echo AZ01BACKUP)
    # Surface DATA_LIVE in the product string so the Mac can SEE it (the on-unit log
    # isn't visible to the user). If the data partition couldn't be paused, its
    # region of the image may be inconsistent — the name says so on the host.
    # Two places carry this so the Mac can see it: the USB product string (shown by
    # `system_profiler SPUSBDataType`) and the per-LUN SCSI inquiry string (shown as
    # the disk's media name by `diskutil`/Finder).
    #
    # The SCSI INQUIRY field is positional: 28 bytes = vendor[8] + product[16] + rev[4].
    # macOS `diskutil`/Finder show ONLY the product[16] part. So INQ is built as an
    # 8-char vendor prefix ("HeadRush") followed by a <=16-char product message, chosen
    # so the part the Mac shows is self-explanatory and not cut mid-word:
    #   backup   -> product16 = "MX5 RO backup"     (diskutil shows "MX5 RO backup")
    #   DATA-LIVE-> product16 = "MX5 RO DATA-LIVE"  (exactly 16 chars; shows in full)
    if [ "$DATA_LIVE" = "1" ]; then
        PRODUCT='HeadRush MX5 (read-only backup, DATA LIVE - data region may be inconsistent)'
        INQ='HeadRushMX5 RO DATA-LIVE'    # vendor[8]="HeadRush", product[16]="MX5 RO DATA-LIVE"
    else
        PRODUCT='HeadRush MX5 (read-only backup, data quiesced)'
        INQ='HeadRushMX5 RO backup'       # vendor[8]="HeadRush", product[16]="MX5 RO backup"
    fi
    # The names above are for someone making a backup. Another use of this gadget (the
    # hardware test) shows them to a user who never asked for a backup: macOS puts the USB
    # product string in its "Allow accessory to connect?" prompt, and the inquiry strings are
    # the disks' names in Disk Utility. GUARDED: unset, nothing changes.
    #   AZ01_GADGET_PRODUCT   the USB product string
    #   AZ01_GADGET_CONFIG    the USB configuration's name
    #   AZ01_GADGET_INQ       the internal storage's SCSI inquiry string (vendor[8]product[16])
    #   AZ01_EXTRA_LUN_INQ    the same for the extra LUN (without it: the kernel's own name)
    [ -n "${AZ01_GADGET_PRODUCT:-}" ] && PRODUCT="$AZ01_GADGET_PRODUCT"
    [ -n "${AZ01_GADGET_INQ:-}" ] && INQ="$AZ01_GADGET_INQ"
    CONFIG_NAME="${AZ01_GADGET_CONFIG:-ro-backup}"
    ( cd "$GDIR" || exit 1
      echo 0x0763 > idVendor 2>/dev/null
      echo 0x5017 > idProduct 2>/dev/null            # 0x5017: distinct from the stock 0x5016
      mkdir -p strings/0x409
      echo "$serial" > strings/0x409/serialnumber 2>/dev/null
      echo 'HeadRush' > strings/0x409/manufacturer 2>/dev/null
      echo "$PRODUCT" > strings/0x409/product 2>/dev/null
      mkdir -p configs/c.1/strings/0x409
      echo "$CONFIG_NAME" > configs/c.1/strings/0x409/configuration 2>/dev/null
      echo 100 > configs/c.1/MaxPower 2>/dev/null
      mkdir -p functions/mass_storage.0
      echo 1 > functions/mass_storage.0/stall 2>/dev/null
      i=0
      for dev in $LUN_DEVS; do
        lun="functions/mass_storage.0/lun.$i"
        mkdir -p "$lun"
        echo 0 > "$lun/removable" 2>/dev/null
        ok=1
        echo 1 > "$lun/ro" 2>/dev/null || ok=0       # READ-ONLY — hard requirement
        if [ "$ok" = "1" ]; then
          if lun_unopenable "$dev"; then ok=0
          elif ! echo "$dev" > "$lun/file" 2>/dev/null; then ok=0
          fi
        fi
        # surface DATA_LIVE in the SCSI inquiry name of the main eMMC LUN (best-effort)
        [ "$ok" = "1" ] && [ "$dev" = "$EMMC_DEV" ] && echo "$INQ" > "$lun/inquiry_string" 2>/dev/null
        [ "$ok" = "1" ] && [ -n "${AZ01_EXTRA_LUN_INQ:-}" ] && [ "$dev" = "${AZ01_EXTRA_LUN_FILE:-}" ] && echo "$AZ01_EXTRA_LUN_INQ" > "$lun/inquiry_string" 2>/dev/null
        if [ "$ok" != "1" ]; then
          if [ "$dev" = "$EMMC_DEV" ]; then
            log "FATAL: could not expose the internal eMMC $dev read-only"; exit 1
          fi
          log "could not open boot area $dev (force_ro / busy) — dropping it; main eMMC still exposed"
          rm -f "$lun/file" 2>/dev/null; rmdir "$lun" 2>/dev/null
          continue
        fi
        i=$((i+1))
      done
      ln -s functions/mass_storage.0 configs/c.1/ 2>/dev/null ) || return 1
    return 0
}

# the safety gate: EVERY LUN must be read-only and point at one of our devices,
# or we abort and expose nothing.
assert_readonly() {
    LUN_COUNT=0
    for lun in "$GDIR"/functions/mass_storage.0/lun.*; do
        [ -e "$lun" ] || continue
        ro=$(cat "$lun/ro" 2>/dev/null)
        fl=$(cat "$lun/file" 2>/dev/null)
        if [ "$ro" != "1" ]; then log "ABORT: $lun ro=$ro (expected 1) — refusing to expose writable storage"; return 1; fi
        match=0
        for dev in $LUN_DEVS; do [ "$fl" = "$dev" ] && match=1; done
        if [ "$match" != "1" ]; then log "ABORT: $lun file='$fl' is not one of the eMMC devices"; return 1; fi
        LUN_COUNT=$((LUN_COUNT+1))
        log "$lun is read-only -> $fl"
    done
    [ "$LUN_COUNT" -ge 1 ] || { log "ABORT: no LUNs configured"; return 1; }
    return 0
}

enable_gadget() {
    pick_udc || { log "no UDC (USB device controller) found"; return 1; }
    log "binding gadget to UDC $UDC"
    [ "$AZ01_TEST" = "1" ] && return 0
    echo "$UDC" > "$GDIR/UDC" 2>/dev/null
}

main() {
    [ "$AZ01_TEST" = "1" ] || mountpoint -q "$CONFIGFS" 2>/dev/null || mount -t configfs none "$CONFIGFS" 2>/dev/null || true
    find_emmc        || { fail "no internal eMMC found"; return; }
    discover_luns
    quiesce_data
    setup_gadget     || { fail "could not configure the read-only gadget"; return; }
    assert_readonly  || { fail "read-only safety check failed"; return; }
    enable_gadget    || { fail "could not bind the USB device controller"; return; }
    ready
}

[ "${AZ01_SOURCE_ONLY:-0}" = "1" ] || main
