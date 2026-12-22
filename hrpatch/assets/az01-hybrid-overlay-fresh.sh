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
#
# ONE thing survives the wipe: the journal of the starts so far. The live image keeps a
# persistent journal in /var/log/journal, i.e. in the /var overlay's upper dir, and the hardware
# test is installed exactly when those starts failed — so wiping it would delete the evidence
# just before the test's probe could report it. Before the wipe the journal folder is MOVED (a
# rename on the same filesystem, nothing is copied) to $DATA_MP/system/prev-journal, replacing an
# older one, and trimmed to the journal's own cap. Only the hardware test reads it
# (journalctl -D, read-only). The hardware test's OWN journal is not kept (old id "diag-*"): it
# would push out the journal of the Flex starts, which is the one worth reading.
set -u

DATA_MP="${AZ01_DATA_MP:-/data}"
BUILD_ID_FILE="${AZ01_BUILD_ID_FILE:-/usr/lib/az01/hybrid-build-id}"
MARKER="$DATA_MP/system/.az01-hybrid-build-id"
# the overlay upper/work dirs, as /etc/az01/overlayfs.conf lays them out on the data mountpoint
JOURNAL="$DATA_MP/system/var/overlay/log/journal"
PREV_JOURNAL="$DATA_MP/system/prev-journal"
PREV_MAX_KIB="${AZ01_PREV_JOURNAL_MAX_KIB:-16384}"   # = the live journal's SystemMaxUse (16 MiB)

id_now=$(cat "$BUILD_ID_FILE" 2>/dev/null || echo "unknown")
id_old=$(cat "$MARKER" 2>/dev/null || echo "none")

if [ "$id_now" = "$id_old" ] && [ "$id_now" != "unknown" ]; then
    echo "az01-hybrid-overlay-fresh: build-id unchanged ($id_now) — keeping existing /etc,/var overlays."
    exit 0
fi

echo "az01-hybrid-overlay-fresh: build-id changed (was '$id_old', now '$id_now') — wiping stale /etc,/var overlay dirs so they mount fresh from the rootfs."
if [ -d "$JOURNAL" ] && [ "${id_old#diag-}" = "$id_old" ]; then
    rm -rf "$PREV_JOURNAL" 2>/dev/null || true
    if mv "$JOURNAL" "$PREV_JOURNAL" 2>/dev/null; then
        echo "az01-hybrid-overlay-fresh: kept the journal of the starts so far in $PREV_JOURNAL."
        # journald already holds it at the cap; this only matters for a journal written without
        # one. Oldest files go first, and the count is bounded.
        n=0
        while [ "$n" -lt 64 ]; do
            n=$((n + 1))
            kib=$(du -k -s "$PREV_JOURNAL" 2>/dev/null | awk '{ print $1 }' | head -n 1 | tr -cd '0-9')
            [ -n "$kib" ] || break
            [ "$kib" -gt "$PREV_MAX_KIB" ] || break
            oldest=$(ls -tr "$PREV_JOURNAL"/*/*.journal* "$PREV_JOURNAL"/*.journal* 2>/dev/null | head -n 1)
            [ -n "$oldest" ] || break
            rm -f "$oldest" 2>/dev/null || break
        done
    else
        echo "az01-hybrid-overlay-fresh: could not keep the journal of the starts so far (it is wiped with the rest)."
    fi
fi
for d in "$DATA_MP/system/etc/overlay" "$DATA_MP/system/etc/.work" "$DATA_MP/system/var/overlay" "$DATA_MP/system/var/.work"; do
    rm -rf "$d" 2>/dev/null || true
done
mkdir -p "$DATA_MP/system" 2>/dev/null || true
printf '%s\n' "$id_now" > "$MARKER" 2>/dev/null || true
sync 2>/dev/null || true
exit 0
