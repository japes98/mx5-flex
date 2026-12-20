#!/bin/sh
# az01-hybrid-usb-guard.sh — Stage 1 free-space floor for the Flex app's usb.img.
#
# Flex's create_usb_img / mount_usb_img compute the image size as (non-root free - 500 MiB)
# and, if that is zero or negative (free under ~500 MiB), losetup fails and BOTH scripts retry
# once a second with no exit — runevil then never reaches the app and evil.service sits until its
# 300 s start timeout, then restarts into the same loop (Stage 1 groundwork, flag 4). The 256 MiB
# cap does not fix that floor.
#
# This guard runs BEFORE evil.service (which Requires= + After= it). It decides whether
# create_usb_img will (re)create the image this boot, and if so, whether there is room:
#   * usb.img AND new_usb_flag BOTH exist -> create_usb_img reuses the image; no check, exit 0.
#   * otherwise create_usb_img will (re)create it. runevil DELETES an existing usb.img first when
#     new_usb_flag is missing (v7.0 review item 4), releasing that image's space — so require
#     (non-root free + the space the old image would release) >= 756 MiB (256 cap + the script's
#     500 reserve). Below that, fail, so evil.service is not started and never enters the loop.
# Fail-closed if df can't be read. Never writes anything.
#
# There is NO `timeout` command here (Flex BusyBox has no such applet, no /usr/bin/timeout);
# systemd bounds the unit with TimeoutStartSec.
set -u

DATA_MP="${AZ01_DATA_MP:-/data}"
USB_IMG="${AZ01_USB_IMG:-$DATA_MP/Evil/usb.img}"
USB_FLAG="${AZ01_USB_FLAG:-$DATA_MP/Evil/new_usb_flag}"
FLOOR_MIB="${AZ01_FREE_FLOOR_MIB:-756}"   # 256 MiB cap + create_usb_img's 500 MiB reserve

# Both the image and its flag present -> create_usb_img reuses the image, the loop can't be
# entered and nothing is deleted. Nothing to gate.
if [ -e "$USB_IMG" ] && [ -e "$USB_FLAG" ]; then
    echo "az01-hybrid-usb-guard: $USB_IMG and new_usb_flag both exist; image is reused, no space check."
    exit 0
fi

# create_usb_img WILL (re)create the image this boot. Non-root free MiB on the data mountpoint —
# the same column create_usb_img reads (df -m -P, awk column 4).
free_mib=$(df -m -P "$DATA_MP" 2>/dev/null | awk '/\// { print $4 }' | head -n 1)
case "$free_mib" in
    ''|*[!0-9]*)
        echo "az01-hybrid-usb-guard: could not read free space on $DATA_MP (got '${free_mib}') — refusing to start the app." >&2
        exit 1
        ;;
esac

# If an old usb.img exists (but the flag is missing), runevil deletes it first, releasing its
# on-disk space. Count that toward the floor.
release_mib=0
if [ -e "$USB_IMG" ]; then
    release_kib=$(du -k -s "$USB_IMG" 2>/dev/null | awk '{ print $1 }' | head -n 1)
    case "$release_kib" in
        ''|*[!0-9]*) release_kib=0 ;;
    esac
    release_mib=$((release_kib / 1024))
fi
effective_mib=$((free_mib + release_mib))

if [ "$effective_mib" -lt "$FLOOR_MIB" ]; then
    echo "az01-hybrid-usb-guard: only ${effective_mib} MiB effective free on $DATA_MP (${free_mib} free + ${release_mib} released by the old image) and create_usb_img will (re)create usb.img (floor ${FLOOR_MIB} MiB) — refusing to start the app so create_usb_img does not spin in the losetup retry loop." >&2
    exit 1
fi

echo "az01-hybrid-usb-guard: ${effective_mib} MiB effective free on $DATA_MP (>= ${FLOOR_MIB}); the app may (re)create usb.img."
exit 0
