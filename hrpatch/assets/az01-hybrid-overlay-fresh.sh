#!/bin/sh
# az01-hybrid-overlay-fresh.sh — wipe stale /etc,/var overlay upper/work dirs on an image change.
#
# The hybrid's /etc and /var overlays keep their writable upper/work dirs on the data partition,
# under the per-hybrid bind subfolder (AZ01_DATA_MP, default /data, = the hybrid subfolder). The
# diagnostic image and the live image — and any later build — share that subfolder, so without
# this the diagnostic boot's /etc,/var changes would carry into the live boot and into later
# builds (v7.0 review item 6).
#
# Each image carries a BUILD-ID (/usr/lib/az01/hybrid-build-id, written at build time). This runs
# AFTER the data bind and BEFORE the overlay mounts; if the image's build-id differs from the
# marker stored on the data folder (or the marker is absent), it REMOVES the overlay upper/work
# dirs so the overlays mount fresh from the rootfs lowerdir, then records the new build-id. Same
# image reflashed -> same id -> overlays are kept. No `timeout` command; best-effort; exits 0.
set -u

DATA_MP="${AZ01_DATA_MP:-/data}"
BUILD_ID_FILE="${AZ01_BUILD_ID_FILE:-/usr/lib/az01/hybrid-build-id}"
MARKER="$DATA_MP/system/.az01-hybrid-build-id"
# the overlay upper/work dirs, as /etc/az01/overlayfs.conf lays them out on the data mountpoint
OVL_DIRS="$DATA_MP/system/etc/overlay $DATA_MP/system/etc/.work $DATA_MP/system/var/overlay $DATA_MP/system/var/.work"

id_now=$(cat "$BUILD_ID_FILE" 2>/dev/null || echo "unknown")
id_old=$(cat "$MARKER" 2>/dev/null || echo "none")

if [ "$id_now" = "$id_old" ] && [ "$id_now" != "unknown" ]; then
    echo "az01-hybrid-overlay-fresh: build-id unchanged ($id_now) — keeping existing /etc,/var overlays."
    exit 0
fi

echo "az01-hybrid-overlay-fresh: build-id changed (was '$id_old', now '$id_now') — wiping stale /etc,/var overlay dirs so they mount fresh from the rootfs."
for d in $OVL_DIRS; do
    rm -rf "$d" 2>/dev/null || true
done
mkdir -p "$DATA_MP/system" 2>/dev/null || true
printf '%s\n' "$id_now" > "$MARKER" 2>/dev/null || true
sync 2>/dev/null || true
exit 0
