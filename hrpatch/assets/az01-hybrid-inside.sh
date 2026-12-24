#!/bin/sh
# az01-hybrid-inside.sh : "Inside the MX5 drive". Flex's USB drive as one file, FLEX/flex.img, in
# the free space of the ORIGINAL firmware's own USB drive (the stock drive, Evil/usb.img on the
# data partition), instead of the small image next to it ("Alongside").
#
# The file is made by the desktop app through the original firmware's own USB Transfer. Nothing
# here creates, grows, moves or deletes it. At every start this script reads the stock drive's
# FAT, read-only, finds the clusters of FLEX/flex.img and builds a device-mapper "linear" map over
# exactly those clusters. Flex then uses the map as its usb.img. THE STOCK DRIVE IS NEVER MOUNTED
# FOR WRITING, and the only blocks ever written are blocks of flex.img.
#
# A wrong map would overwrite the user's stock files. So the map is refused, and Flex uses its
# Alongside drive and SAYS SO ON THE SCREEN, unless all of this holds:
#   * the stock drive is FAT32 as the original firmware makes it, inside the image file
#   * it is clean: the dirty bit in the boot sector is clear, and the "clean shutdown" and
#     "no disk error" bits of FAT entry 1 are set
#   * both FATs are byte for byte the same
#   * there is exactly one folder FLEX in the top folder and exactly one file flex.img in it
#   * its size is at least 64 MiB and a whole number of MiB
#   * its chain in the FAT is complete: no loop, no free or bad cluster in it, an end mark at the
#     end, and exactly as many clusters as the size needs
#   * every cluster of it lies in the data area (never the reserved area or a FAT)
#   * no other chain in the FAT leads into it, and no other file or folder starts in it; the walk
#     through every folder that proves this must be complete
#   * read as a whole through a READ-ONLY map, it has the same sha256 as the file read through a
#     READ-ONLY mount of the stock drive. This reads the file twice, so it is done when the map
#     is new: the first time, and whenever the FAT, the file's first cluster or its size differ
#     from the map that was last verified (AZ01_INSIDE_VERIFY=always does it at every start).
#     The map is a function of exactly those, so an unchanged map needs no second proof.
#
# THE SAVED MAP. Reading the FAT with awk takes about 30 s on an MX5 for a drive with 664000
# clusters. The result is a function of exactly the bytes the reader read: sector 0, the boot
# sector, the first FAT, and every folder cluster on its way. So after a start in which everything
# held, the result is saved next to a SHA-256 over those bytes (and over this script and the
# image's size). At the next start the same bytes are read again, as dd inputs, and hashed, which
# takes about a second; when the hash is the same, the reader would do exactly the same reads and
# print exactly the same lines, so the saved lines are used. Nothing is relaxed by this: any change
# to a dirty bit, to either FAT (they are still compared with each other at every start), to the
# boot sector or to any folder makes the hash differ, and then the whole reader runs as before
# and the map is saved again. Flex's own writes go to flex.img's data only and change none of those
# bytes; the original firmware's writes and its fsck change them. The saved file carries its own
# checksum; a damaged or missing one is simply not used. AZ01_INSIDE_CACHE=no turns it off.
#
#   start        at every start, before the app (az01-hybrid-inside.service). Never fails.
#   stop         at shutdown: unmount Flex's drive, remove the map and its loop
#   create-hook  called by create_usb_img. Flex's own factory reset deletes "usb.img" and makes a
#                new one; while the map is in use that becomes: format the inner drive again.
#   check        for the hardware test: everything read-only, the map made --readonly on a
#                read-only loop and removed again; prints key=value lines. No whole-file hash.
#   scan IMAGE   only the FAT reader: prints its findings and the map (for the tests)
#
# Only what the Flex system has: BusyBox sh, dd, od, awk, losetup, sha256sum; dmsetup, mkfs.exfat,
# fdisk. No file or folder names are printed, only the two fixed names FLEX and flex.img.
export LC_ALL=C
set -u

STAGE="${AZ01_STAGE_MP:-/mnt/az01-data}"
STOCK_IMG="${AZ01_STOCK_IMG:-$STAGE/Evil/usb.img}"
DATA_MP="${AZ01_DATA_MP:-/data}"
EVIL="$DATA_MP/Evil"
USB_IMG="$EVIL/usb.img"
USB_FLAG="$EVIL/new_usb_flag"
USB_MNT="$EVIL/usb_mnt"
STATE="$EVIL/az01-inside.state"            # what the last start did (the hardware test reads it)
SETASIDE="$EVIL/az01-inside.setaside"      # exists while the Alongside drive's files are set aside (see use_inside)
VERIFIED="$EVIL/az01-inside.verified"      # the fingerprint of the map that passed the whole-file comparison
CACHE="$EVIL/az01-inside.map"              # the reader's last good result and the hash of what it had read (see THE SAVED MAP)
USE_CACHE="${AZ01_INSIDE_CACHE:-yes}"
RUN="${AZ01_INSIDE_RUN:-/run/az01-inside}"
MAP="${AZ01_INSIDE_MAP:-az01-flex}"
MAPDEV="/dev/mapper/$MAP"
LMAP="${AZ01_INSIDE_LOOP_MAP:-/dev/loop7}" # the whole stock image, under the map
LRO="${AZ01_INSIDE_LOOP_RO:-/dev/loop6}"   # the stock drive, read-only, for the comparison
LFMT="${AZ01_INSIDE_LOOP_FMT:-/dev/loop1}" # Flex's own loop, free before the app starts: to format the inner drive
VERIFY="${AZ01_INSIDE_VERIFY:-changed}"
TELL_S="${AZ01_INSIDE_TELL_S:-20}"
DIO="${AZ01_INSIDE_DIO:-/usr/local/sbin/az01-loop-dio}"
SCREEN="${AZ01_SCREEN:-/usr/local/sbin/az01-hybrid-screen.sh}"
MIN_BYTES=67108864
INNER_START=1048576

say() { echo "az01-hybrid-inside: $*"; }
# Memory, for comparing a start with the drive Inside against one with it Alongside (the hardware
# test shows these lines from the journal of the previous Flex start). Numbers only, in kB.
mem_say() { say "memory $1 (kB): $(awk '/^(MemTotal|MemFree|MemAvailable|Buffers|Cached|Dirty|Writeback|Shmem):/ { printf "%s%s ", $1, $2 }' /proc/meminfo 2>/dev/null)"; }
# The data partition's free space, logged next to the memory lines. A Flex drive inside a stock
# drive whose image file is only partly allocated (older MX5s) takes real blocks here as it fills.
# Only ever logged: nothing is refused because of it.
data_say() { say "data partition $1 (kB): $(df -k -P "$STAGE" 2>/dev/null | awk 'NR == 2 { printf "total:%s used:%s free:%s", $2, $3, $4 }')"; }
now_ms() { awk '{ printf "%.0f", $1 * 1000 }' /proc/uptime 2>/dev/null || echo 0; }

# ---- the FAT reader. The image is only ever a dd input. Prints key=value lines, then
# "map <first sector of the piece in the file> <sectors> <first sector in the image>" lines, then
# status=ok. On the first thing that does not hold: status=<why>, and no map.
inside_scan() {
    AZ01_FATIMG="$1" AZ01_DIRS="${3:-}" LC_ALL=C awk -v imgbytes="$2" -v minbytes="$MIN_BYTES" '
    function fl(x) { return x - (x % 1) }
    function ceil(x) { return (x % 1) ? fl(x) + 1 : x }
    function rd(sec, cnt, per, type) {
        return "dd if=\"$AZ01_FATIMG\" bs=512 skip=" sprintf("%.0f", sec) " count=" sprintf("%.0f", cnt) " 2>/dev/null | od -A n -v -t " (type ? type : "u1") " -w" per
    }
    function sector(sec, b,    cmd, n, i, k, a, line) {
        cmd = rd(sec, 1, 16); n = 0
        while ((cmd | getline line) > 0) { k = split(line, a, " "); for (i = 1; i <= k; i++) b[n++] = a[i] + 0 }
        close(cmd)
        return n
    }
    function le16(b, o) { return b[o] + 256 * b[o + 1] }
    function le32(b, o) { return b[o] + 256 * b[o + 1] + 65536 * b[o + 2] + 16777216 * b[o + 3] }
    function pow2(x) { return x == 1 || x == 2 || x == 4 || x == 8 || x == 16 || x == 32 || x == 64 || x == 128 }
    function out(k, v) { print k "=" v }
    function num(k, v) { printf "%s=%.0f\n", k, v }
    function stop(why) { out("status", why); done_all = 1; exit }
    function is83(f, want,    i, w) { split(want, w, " "); for (i = 1; i <= 11; i++) if (f[i] != w[i]) return 0; return 1 }
    BEGIN {
        eoc = 268435448; dirsf = ENVIRON["AZ01_DIRS"]
        if (sector(0, s0) < 512) stop("unreadable")
        if (s0[510] != 85 || s0[511] != 170) stop("no-fat32")
        start = le32(s0, 454); ptype = s0[450]
        if (start < 1 || (ptype != 11 && ptype != 12)) stop("no-fat32")              # FAT32, CHS or LBA
        if (sector(start, bs) < 512) stop("unreadable")
        bps = le16(bs, 11); spc = bs[13]; rsvd = le16(bs, 14); nfats = bs[16]
        totsec = le32(bs, 32); fatsz = le32(bs, 36); ext = le16(bs, 40); root = le32(bs, 44)
        if (bs[510] != 85 || bs[511] != 170 || bps != 512 || !pow2(spc) || rsvd < 1 || nfats != 2 || le16(bs, 17) != 0 \
            || le16(bs, 19) != 0 || le16(bs, 22) != 0 || fatsz < 1 || fl(ext / 128) % 2 == 1) stop("no-fat32")
        firstdata = rsvd + 2 * fatsz
        if (totsec <= firstdata) stop("no-fat32")
        nclus = fl((totsec - firstdata) / spc); want = nclus + 2
        if (nclus < 65525 || want * 4 > fatsz * 512) stop("no-fat32")
        if ((start + totsec) * 512 > imgbytes + 0) stop("no-fat32")                  # the drive must lie inside the image file
        data512 = start + firstdata; clus = spc * 512
        num("vol_start", start); num("fat_start", start + rsvd); num("fat_sectors", fatsz); num("cluster_bytes", clus); num("clusters", nclus)
        if (bs[65] % 2 == 1) stop("dirty-boot")
        # ---- the first FAT, whole. od puts each entry together itself (-t u4: four bytes, in the
        # byte order of the machine, which is little-endian on the MX5 as in the FAT); entry 0 must
        # then read as the first entry of a FAT does, or nothing here is believed.
        cmd = rd(start + rsvd, ceil(want * 4 / 512), 1536, "u4")
        c = 0; fat0 = -1; fat1 = -1
        while (c < want && (cmd | getline line) > 0) {
            k = split(line, a, " ")
            if (line !~ /[1-9]/) { c += k; continue }                                # a line of free entries only
            for (o = 1; o <= k && c < want; o++) {
                x = a[o] % 268435456                                                 # the top four bits are not part of the entry
                if (c >= 2) { if (x != 0) nxt[c] = x }
                else if (c == 0) fat0 = x
                else fat1 = x
                c++
            }
        }
        close(cmd)
        if (c < want || fat1 < 0) stop("fat-unreadable")
        if (fat0 != 268435200 + bs[21]) stop("fat-unreadable")                       # 0x0FFFFF00 + the media byte
        if (fl(fat1 / 134217728) % 2 == 0) stop("dirty-fat")
        if (fl(fat1 / 67108864) % 2 == 0) stop("fat-error")
        # ---- every folder: where each file and folder starts, and the two fixed names
        if (root < 2 || root >= want) stop("walk")
        qn = 0; qi = 0; ndirs = 0; nent = 0; nflexdir = 0; nfleximg = 0; flexdir = -1
        queue[qn++] = root; seen[root] = 1; own[root] = 1
        while (qi < qn) {
            d = queue[qi++]
            if (++ndirs > 20000) stop("walk")
            nrun = 0; steps = 0; cc = d
            while (cc >= 2 && cc < want) {
                if (++steps > 65536 || stamp[cc] == ndirs) stop("walk")              # too long, or a chain that loops
                stamp[cc] = ndirs
                so = data512 + (cc - 2) * spc
                if (nrun && rs[nrun] + rl[nrun] == so && rl[nrun] < 2048) rl[nrun] += spc
                else { nrun++; rs[nrun] = so; rl[nrun] = spc }
                if (!(cc in nxt)) stop("walk")
                cc = nxt[cc]
            }
            if (cc < eoc) stop("walk")                                               # a folder whose chain ends in nothing
            done = 0
            for (r = 1; r <= nrun && !done; r++) {
                cmd = rd(rs[r], rl[r], 32); got = 0
                while ((cmd | getline line) > 0) {
                    if (split(line, f, " ") < 32) continue
                    got++
                    if (done) continue
                    if (f[1] == 0) { done = 1; continue }                            # the end of this folder
                    if (f[1] == 229) continue                                        # a deleted entry
                    at = f[12]
                    if (at % 64 == 15) continue                                      # a long-name entry
                    if (fl(at / 8) % 2 == 1) continue                                # the volume label
                    if (++nent > 500000) stop("walk")
                    first = f[27] + 256 * f[28] + 65536 * (f[21] + 256 * f[22])
                    if (fl(at / 16) % 2 == 1) {                                      # a folder
                        if (f[1] == 46) continue                                     # "." and ".."
                        if (first < 2 || first >= want) stop("walk")
                        own[first]++
                        if (d == root && is83(f, "70 76 69 88 32 32 32 32 32 32 32")) { nflexdir++; flexdir = first }
                        if (first in seen) stop("walk")                              # two entries for one folder
                        seen[first] = 1; queue[qn++] = first
                        continue
                    }
                    size = f[29] + 256 * f[30] + 65536 * f[31] + 16777216 * f[32]
                    if (first >= 2 && first < want) own[first]++
                    else if (first != 0 || size != 0) stop("walk")
                    if (d == flexdir && is83(f, "70 76 69 88 32 32 32 32 73 77 71")) { nfleximg++; fxfirst = first; fxsize = size }
                }
                close(cmd)
                if (got * 32 != rl[r] * 512) stop("unreadable")
                if (dirsf != "") printf "dir %.0f %.0f\n", rs[r], rl[r] > dirsf        # what was read, for the saved map
            }
        }
        num("folders", ndirs - 1); num("entries", nent)
        if (nflexdir == 0) stop("no-folder")
        if (nflexdir > 1) stop("ambiguous")
        if (nfleximg == 0) stop("no-file")
        if (nfleximg > 1) stop("ambiguous")
        num("flex_img_bytes", fxsize)
        if (fxsize < minbytes + 0 || fxsize % 1048576 != 0 || fxsize % clus != 0) stop("size")
        # ---- its chain
        need = fxsize / clus; cc = fxfirst; n = 0
        if (cc < 2 || cc >= want) stop("chain-broken")
        while (cc >= 2 && cc < want) {
            if (cc in idx) stop("chain-broken")                                      # a loop
            idx[cc] = ++n; ord[n] = cc
            if (n > need) stop("chain-size")
            if (!(cc in nxt)) stop("chain-broken")                                   # a free cluster in the chain
            cc = nxt[cc]
        }
        if (cc < eoc) stop("chain-broken")                                           # a bad-cluster mark or nonsense, not an end mark
        if (n != need) stop("chain-size")
        # ---- nothing else leads into it or starts in it
        for (c in nxt) { x = nxt[c]; if (x in idx) { if (!(c in idx) || idx[x] != idx[c] + 1) stop("shared") } }
        for (i = 1; i <= n; i++) { c = ord[i]; if (own[c] > (i == 1 ? 1 : 0)) stop("shared") }
        # ---- the map: unbroken runs of clusters, in file order, in 512-byte sectors of the IMAGE
        np = 0
        for (i = 1; i <= n; i++) {
            p = data512 + (ord[i] - 2) * spc
            if (p < data512 || p + spc > start + totsec) stop("range")
            if (np && ps[np] + pl[np] == p) pl[np] += spc; else { np++; ps[np] = p; pl[np] = spc }
        }
        o = 0
        for (i = 1; i <= np; i++) { printf "map %.0f %.0f %.0f\n", o, pl[i], ps[i]; o += pl[i] }
        if (o * 512 != fxsize) stop("chain-size")
        num("first_cluster", fxfirst); num("pieces", np); num("sectors", o)
        out("status", "ok"); done_all = 1
        exit                                           # never read standard input
    }
    END { if (!done_all) print "status=unreadable" }' 2>/dev/null < /dev/null
}

# The reader's key=value lines, without its (many) map lines, are kept apart in $RUN/kv.
kv() { sed -n -e "s/^$1=//p" "$RUN/kv" 2>/dev/null | head -n 1; }

# ---- words for the screen and the log, for each reason
why_words() {
    case "$1" in
        no-stock-image) echo "there is no stock drive on this MX5" ;;
        no-folder|no-file) echo "FLEX/flex.img is not on the MX5 drive (any more)" ;;
        dirty-boot|dirty-fat) echo "the MX5 drive was not ejected or shut down cleanly" ;;
        fat-error|fats-differ) echo "the MX5 drive has an error in its file table" ;;
        size) echo "flex.img has a size this version does not accept" ;;
        chain-broken|chain-size|shared|range|ambiguous|walk) echo "flex.img or the MX5 drive is damaged" ;;
        differs) echo "the map did not read back the same as the file" ;;
        busy|loop|dm|mount|format) echo "the map could not be set up ($1)" ;;
        *) echo "the MX5 drive could not be read ($1)" ;;
    esac
}
tell_screen() {     # $1 = reason. Shown for TELL_S seconds, then the app starts with the Alongside drive.
    case "$1" in
        no-folder|no-file|no-stock-image) a="THE FILE FLEX.IMG IS"; b="NO LONGER ON THE"; c="MX5 DRIVE." ;;
        dirty-boot|dirty-fat) a="THE MX5 DRIVE WAS NOT"; b="EJECTED OR SHUT DOWN"; c="CLEANLY." ;;
        fat-error|fats-differ) a="THE MX5 DRIVE HAS AN"; b="ERROR IN ITS FILE"; c="TABLE." ;;
        size|chain-broken|chain-size|shared|range|ambiguous|walk) a="THE FILE FLEX.IMG OR"; b="THE MX5 DRIVE IS"; c="DAMAGED." ;;
        differs) a="THE FILE FLEX.IMG DID"; b="NOT READ BACK THE"; c="SAME TWICE." ;;
        *) a="IT COULD NOT BE SET"; b="UP AT THIS START."; c="" ;;
    esac
    case "$1" in
        no-folder|no-file|no-stock-image) x="TO USE IT AGAIN, GO"; y="BACK TO FIRMWARE 2.7"; z="AND INSTALL AGAIN." ;;
        busy|loop|dm|mount|format|differs) x="TURN THE MX5 OFF AND"; y="ON. IF IT STAYS, RUN"; z="THE HARDWARE TEST." ;;
        *) x="TO REPAIR IT, GO BACK"; y="TO FIRMWARE 2.7, START"; z="IT ONCE, INSTALL AGAIN." ;;
    esac
    [ -x "$SCREEN" ] || return 0
    "$SCREEN" "THE FLEX DRIVE INSIDE" "THE MX5 DRIVE IS NOT" "USED AT THIS START." "" "$a" "$b" "$c" "" \
        "FLEX USES ITS SMALL" "DRIVE INSTEAD. NOTHING" "WAS DELETED." "" "$x" "$y" "$z" "" "FLEX STARTS IN $TELL_S S."
    sleep "$TELL_S" 2>/dev/null || true
}

# ---- loops and the map
loop_free() { ! losetup "$1" >/dev/null 2>&1; }
loop_is_ours() { losetup "$1" 2>/dev/null | grep -q -F "$STOCK_IMG"; }     # never detach a loop that is not on the stock image
dio_on() {          # direct I/O on a loop: no second copy of the data in the page cache. Never a reason to refuse.
    [ -x "$DIO" ] && "$DIO" "$1" >/dev/null 2>&1
    d=$(cat "/sys/block/${1##*/}/loop/dio" 2>/dev/null | tr -cd '01')
    echo "${d:-unknown}"
}
dm_bounded() {      # dmsetup with a limit of 20 s (there is no timeout command here)
    dmsetup "$@" < /dev/null &
    dm_pid=$!; dm_n=0
    while kill -0 "$dm_pid" 2>/dev/null && [ "$dm_n" -lt 40 ]; do sleep 0.5 2>/dev/null || sleep 1; dm_n=$((dm_n + 1)); done
    if kill -0 "$dm_pid" 2>/dev/null; then kill -9 "$dm_pid" 2>/dev/null; wait "$dm_pid" 2>/dev/null; return 1; fi
    wait "$dm_pid"
}
map_remove() {
    rm_n=0
    while [ -e "$MAPDEV" ] || dmsetup info "$MAP" >/dev/null 2>&1; do
        dm_bounded remove --noudevsync "$MAP" >/dev/null 2>&1 && break
        rm_n=$((rm_n + 1)); [ "$rm_n" -ge 6 ] && break
        sleep 1
    done
    dmsetup mknodes >/dev/null 2>&1
    loop_is_ours "$LMAP" && losetup -d "$LMAP" 2>/dev/null
    ! dmsetup info "$MAP" >/dev/null 2>&1
}
map_create() {      # $1 = ro | rw. The table comes from the scan in $RUN/scan.
    awk -v dev="$LMAP" '$1 == "map" { printf "%s %s linear %s %s\n", $2, $3, dev, $4 }' "$RUN/scan" > "$RUN/table"
    [ -s "$RUN/table" ] || return 1
    if [ "$1" = ro ]; then losetup -r "$LMAP" "$STOCK_IMG" || return 2; else losetup "$LMAP" "$STOCK_IMG" || return 2; fi
    DIO_STATE=$(dio_on "$LMAP")
    if [ "$1" = ro ]; then dm_bounded create "$MAP" --noudevsync --readonly "$RUN/table" || { losetup -d "$LMAP"; return 3; }
    else dm_bounded create "$MAP" --noudevsync "$RUN/table" || { losetup -d "$LMAP"; return 3; }; fi
    dmsetup mknodes >/dev/null 2>&1
    [ -b "$MAPDEV" ] || { map_remove; return 3; }
    s=$(blockdev --getsz "$MAPDEV" 2>/dev/null | tr -cd '0-9')
    [ "$s" = "$(kv sectors)" ] || { map_remove; return 3; }
    return 0
}

# ---- the saved map (see THE SAVED MAP at the top)
fat_hashes() {      # $1 = first sector of the first FAT, $2 = its sectors. Sets h1, h2.
    h1=$(dd if="$STOCK_IMG" bs=512 skip="$1" count="$2" 2>/dev/null | sha256sum | cut -c1-64)
    h2=$(dd if="$STOCK_IMG" bs=512 skip=$(($1 + $2)) count="$2" 2>/dev/null | sha256sum | cut -c1-64)
}
# One hash over everything the reader read: sector 0, the boot sector, the first FAT (as h1) and
# the folder sectors listed in $1 ("dir <first sector> <sectors>" lines, nothing else), with this
# script and the image's size. $2 = the sector of the boot sector. The bytes are collected first
# and counted, so a read that came up short can never look like a match. Prints the hash, or nothing.
inputs_key() {
    kin="$RUN/key.in"
    want_bytes=$(awk '{ if ($1 != "dir" || NF != 3 || $2 !~ /^[0-9]+$/ || $3 !~ /^[0-9]+$/) bad = 1; n += $3 }
                      END { if (bad || NR < 1) print 0; else printf "%.0f", (n + 2) * 512 }' "$1" 2>/dev/null)
    [ -n "$want_bytes" ] && [ "$want_bytes" != 0 ] && [ ${#h1} = 64 ] || return 0
    {
        dd if="$STOCK_IMG" bs=512 count=1 2>/dev/null
        dd if="$STOCK_IMG" bs=512 skip="$2" count=1 2>/dev/null
        while read -r w ks kn; do
            dd if="$STOCK_IMG" bs=512 skip="$ks" count="$kn" 2>/dev/null
        done < "$1"
    } > "$kin" 2>/dev/null
    if [ "$(wc -c < "$kin" 2>/dev/null | tr -cd '0-9')" = "$want_bytes" ]; then
        { echo "az01-inside-map 1 $bytes $MIN_BYTES $h1"; sha256sum < "$0" | cut -c1-64; cat "$kin"; } | sha256sum | cut -c1-64
    fi
    rm -f "$kin"
}
# The saved file: line 1 key=<the hash above>, line 2 sum=<sha256 of all that follows>, line 3
# dirs=<N>, then the N "dir" lines, then the reader's lines exactly as it printed them.
cache_load() {      # the saved result into $RUN/scan, if every byte it was read from is unchanged. Reads only.
    [ "$USE_CACHE" != no ] && [ -s "$CACHE" ] || return 1
    ch=$(head -n 3 "$CACHE" 2>/dev/null)
    ck=$(echo "$ch" | sed -n -e '1s/^key=//p' | tr -cd '0-9a-f'); cs=$(echo "$ch" | sed -n -e '2s/^sum=//p' | tr -cd '0-9a-f')
    cnd=$(echo "$ch" | sed -n -e '3s/^dirs=//p' | tr -cd '0-9')
    [ ${#ck} = 64 ] && [ ${#cs} = 64 ] && [ -n "$cnd" ] && [ "$cnd" -ge 1 ] && [ "$cnd" -le 200000 ] || return 1
    [ "$(tail -n +3 "$CACHE" 2>/dev/null | sha256sum | cut -c1-64)" = "$cs" ] || return 1
    head -n $((3 + cnd)) "$CACHE" | tail -n "$cnd" > "$RUN/map.dirs" 2>/dev/null
    tail -n +$((4 + cnd)) "$CACHE" > "$RUN/scan" 2>/dev/null
    grep -v '^map ' "$RUN/scan" > "$RUN/kv" 2>/dev/null
    cv=$(kv vol_start); cf=$(kv fat_start); cn=$(kv fat_sectors)
    ok=no
    case "x$cv$cf$cn" in
        *[!0-9x]*) ;;
        *) if [ -n "$cv" ] && [ -n "$cf" ] && [ -n "$cn" ] && [ "$(kv status)" = ok ]; then
               fat_hashes "$cf" "$cn"
               [ ${#h1} = 64 ] && [ "$h1" = "$h2" ] && [ "$(inputs_key "$RUN/map.dirs" "$cv")" = "$ck" ] && ok=yes
           fi ;;
    esac
    rm -f "$RUN/map.dirs"
    [ "$ok" = yes ] && return 0
    rm -f "$RUN/scan" "$RUN/kv"
    return 1
}
cache_save() {      # after a full read in which everything held. Never a reason to refuse.
    [ "$USE_CACHE" != no ] && [ -s "$RUN/dirs" ] || return 0
    ck=$(inputs_key "$RUN/dirs" "$(kv vol_start)")
    if [ ${#ck} = 64 ]; then
        { echo "dirs=$(wc -l < "$RUN/dirs" | tr -cd '0-9')"; cat "$RUN/dirs" "$RUN/scan"; } > "$RUN/map.body" 2>/dev/null \
            && { echo "key=$ck"; echo "sum=$(sha256sum < "$RUN/map.body" | cut -c1-64)"; cat "$RUN/map.body"; } > "$CACHE.new" 2>/dev/null \
            && mv -f "$CACHE.new" "$CACHE" 2>/dev/null
    fi
    rm -f "$RUN/map.body" "$CACHE.new" 2>/dev/null
    return 0
}

# ---- everything that must hold before a map exists. Sets REASON, FINGER, T_SCAN_MS, CACHE_USE.
# $1 = save: use the saved map and keep the result for the next start (only a start does; the
# hardware test always reads everything and writes nothing).
examine() {
    REASON=ok; FINGER=""; CACHE_USE=off
    mkdir -p "$RUN" || { REASON=busy; return 1; }
    rm -f "$RUN/scan" "$RUN/kv" "$RUN/table" "$RUN/dirs"
    [ -f "$STOCK_IMG" ] || { REASON=no-stock-image; return 1; }
    bytes=$(ls -l "$STOCK_IMG" 2>/dev/null | awk '{ print $5 }' | head -n 1 | tr -cd '0-9')
    [ -n "$bytes" ] || { REASON=unreadable; return 1; }
    t=$(now_ms)
    if [ "${1:-}" = save ] && cache_load; then
        CACHE_USE=hit                                  # h1 = h2 was checked on the way
    else
        [ "${1:-}" = save ] && [ "$USE_CACHE" != no ] && CACHE_USE=miss
        inside_scan "$STOCK_IMG" "$bytes" "$RUN/dirs" > "$RUN/scan"
        grep -v '^map ' "$RUN/scan" > "$RUN/kv" 2>/dev/null
        REASON=$(kv status); [ -n "$REASON" ] || REASON=unreadable
        T_SCAN_MS=$(( $(now_ms) - t ))
        [ "$REASON" = ok ] || return 1
        fat_hashes "$(kv fat_start)" "$(kv fat_sectors)"
        [ ${#h1} = 64 ] && [ "$h1" = "$h2" ] || { REASON=fats-differ; return 1; }
        [ "${1:-}" = save ] && cache_save
    fi
    FINGER=$( { echo "$bytes $h1"; cat "$RUN/scan"; } | sha256sum | cut -c1-64)
    T_SCAN_MS=$(( $(now_ms) - t ))
    return 0
}

# ---- the whole file, read twice: through a read-only map and through a read-only mount
compare_whole() {
    mkdir -p "$RUN/stock"
    loop_free "$LRO" || return 1
    losetup -r -o $(( $(kv vol_start) * 512 )) "$LRO" "$STOCK_IMG" || return 1
    dio_on "$LRO" >/dev/null
    if ! mount -t vfat -o ro,noatime "$LRO" "$RUN/stock" 2>/dev/null; then losetup -d "$LRO"; return 1; fi
    a=""; b=""
    [ -f "$RUN/stock/FLEX/flex.img" ] && a=$(sha256sum < "$RUN/stock/FLEX/flex.img" | cut -c1-64)
    umount "$RUN/stock" 2>/dev/null; losetup -d "$LRO" 2>/dev/null
    b=$(sha256sum < "$MAPDEV" | cut -c1-64)
    [ ${#a} = 64 ] && [ "$a" = "$b" ]
}

# ---- the inner drive: a partition table with one exFAT partition at 1 MiB, exactly as Flex's
# create_usb_img makes its image (its fdisk lines with the start, 2048, spelled out; its mkfs.exfat line)
inner_bytes() { dd if="$MAPDEV" bs=1 skip="$1" count="$2" 2>/dev/null | od -A n -v -t u1 | tr -s ' \n' ' ' | sed -e 's/^ //' -e 's/ $//'; }
inner_formatted() {
    [ "$(inner_bytes 510 2)" = "85 170" ] && [ "$(inner_bytes 450 1)" = "7" ] && [ "$(inner_bytes 454 4)" = "0 8 0 0" ] \
        && [ "$(inner_bytes $((INNER_START + 3)) 8)" = "69 88 70 65 84 32 32 32" ]
}
inner_format() {
    loop_free "$LFMT" || return 1
    sed -e 's/\s*\([\+0-9a-zA-Z]*\).*/\1/' << EOF | fdisk "$MAPDEV" >/dev/null 2>&1
		o
		n
		p
		1
		2048

		t
		7
		w
EOF
    sync
    losetup -o "$INNER_START" "$LFMT" "$MAPDEV" || return 1
    mkfs.exfat -c 1k -L HeadRush "$LFMT" >/dev/null 2>&1; r=$?
    sync; losetup -d "$LFMT"
    [ "$r" = 0 ] && inner_formatted
}

# ---- which drive Flex's fixed path points at. The two drives are independent: the Alongside
# image is kept under another name while the map is in use, and comes back when it is not.
# The two notes Flex keeps about what it already copied onto "the" drive are kept per drive too.
swap_notes() {      # $1 = the drive going out of use, $2 = the one coming into use
    for n in unpacked_presets copied_files; do
        [ -e "$EVIL/$n" ] && mv -f "$EVIL/$n" "$EVIL/$n.$1"
        [ -e "$EVIL/$n.$2" ] && mv -f "$EVIL/$n.$2" "$EVIL/$n"
    done
    return 0
}
# While Flex's fixed path is (being) pointed at the map, SETASIDE exists: the Alongside image, its
# flag and its notes are under their ".alongside" names. use_alongside undoes exactly that, also
# after a half-done use_inside (the link not made, or made and its map gone).
use_inside() {
    mkdir -p "$EVIL"
    if [ ! -L "$USB_IMG" ]; then
        : > "$SETASIDE"
        [ -e "$USB_IMG" ] && mv -f "$USB_IMG" "$EVIL/usb.alongside.img"
        [ -e "$USB_FLAG" ] && mv -f "$USB_FLAG" "$USB_FLAG.alongside"
        swap_notes alongside inside
    fi
    ln -sfn "$MAPDEV" "$USB_IMG" || return 1
    if ! inner_formatted; then
        say "the inner drive is not formatted yet: formatting it (exFAT, as create_usb_img does)"
        inner_format || return 1
        rm -f "$EVIL/unpacked_presets" "$EVIL/copied_files"
        touch /tmp/factory_startup 2>/dev/null
    fi
    echo exfat > "$USB_FLAG"
}
use_alongside() {
    [ -L "$USB_IMG" ] || [ -e "$SETASIDE" ] || return 0
    [ -L "$USB_IMG" ] && rm -f "$USB_IMG"
    rm -f "$USB_FLAG"                                  # the inner drive's flag (or none yet): never Alongside's, that one is set aside
    swap_notes inside alongside
    [ -e "$EVIL/usb.alongside.img" ] && mv -f "$EVIL/usb.alongside.img" "$USB_IMG"
    [ -e "$USB_FLAG.alongside" ] && mv -f "$USB_FLAG.alongside" "$USB_FLAG"
    rm -f "$SETASIDE"
    return 0
}

write_state() {     # mode reason
    mkdir -p "$EVIL" 2>/dev/null
    { echo "mode=$1"; echo "reason=$2"; echo "scan_ms=${T_SCAN_MS:-0}"; echo "verify_ms=${T_VERIFY_MS:-0}"; echo "total_ms=${T_TOTAL_MS:-0}"; echo "cache=${CACHE_USE:-off}"
      echo "verified=${VERIFIED_NOW:-no}"; echo "dio=${DIO_STATE:-unknown}"; echo "mib=$(( ${BYTES_NOW:-0} / 1048576 ))"; echo "pieces=${PIECES_NOW:-0}"
    } > "$STATE.new" 2>/dev/null && mv -f "$STATE.new" "$STATE" 2>/dev/null
    mkdir -p "$RUN" 2>/dev/null && cp "$STATE" "$RUN/state" 2>/dev/null
    return 0
}

do_start() {
    t0=$(now_ms); T_SCAN_MS=0; T_VERIFY_MS=0; VERIFIED_NOW=no; DIO_STATE=unknown; BYTES_NOW=0; PIECES_NOW=0
    was=alongside; [ -L "$USB_IMG" ] && was=inside
    rm -f "$RUN/active" 2>/dev/null
    map_remove >/dev/null 2>&1                         # nothing of an earlier run is trusted
    use_alongside                                      # Flex's fixed path points at the map only after everything below held
    if examine save; then
        BYTES_NOW=$(kv flex_img_bytes); PIECES_NOW=$(kv pieces)
        if ! loop_free "$LMAP"; then REASON=busy
        else
            known=$(cat "$VERIFIED" 2>/dev/null | tr -cd '0-9a-f')
            if [ "$VERIFY" != always ] && [ "$known" = "$FINGER" ]; then VERIFIED_NOW=earlier
            else
                t=$(now_ms)
                if ! map_create ro; then REASON=dm
                elif compare_whole; then VERIFIED_NOW=yes
                else REASON=differs; fi
                map_remove >/dev/null 2>&1 || { [ "$REASON" = ok ] && REASON=dm; }
                T_VERIFY_MS=$(( $(now_ms) - t ))
                rm -f "$VERIFIED"
            fi
            if [ "$REASON" = ok ]; then
                if ! map_create rw; then REASON=dm
                elif ! use_inside; then
                    # The map is there but the inner drive could not be made usable (its loop busy,
                    # the format or the link failed). Take the map away AND put Alongside back: a
                    # link left pointing at a removed map would make Flex's create_usb_img write a
                    # 256 MiB file through it, into /dev, which is memory.
                    REASON=format; map_remove >/dev/null 2>&1; use_alongside
                else
                    [ "$VERIFIED_NOW" = yes ] && echo "$FINGER" > "$VERIFIED"
                    : > "$RUN/active"
                fi
            fi
        fi
    fi
    T_TOTAL_MS=$(( $(now_ms) - t0 ))
    mem_say "before the app starts"
    data_say "before the app starts"
    if [ "$REASON" = ok ]; then
        write_state inside ok
        say "in use: FLEX/flex.img, $((BYTES_NOW / 1048576)) MiB in $PIECES_NOW pieces. Reading the FAT took ${T_SCAN_MS} ms (saved map: ${CACHE_USE}), the whole-file comparison ${T_VERIFY_MS} ms ($VERIFIED_NOW), all of it ${T_TOTAL_MS} ms. Direct I/O on the loop: $DIO_STATE."
        return 0
    fi
    write_state alongside "$REASON"
    say "NOT in use ($REASON): $(why_words "$REASON"). Flex uses its Alongside drive. Reading the FAT took ${T_SCAN_MS} ms (saved map: ${CACHE_USE:-off}), all of it ${T_TOTAL_MS} ms."
    case "$REASON" in
        no-folder|no-file|no-stock-image) [ "$was" = inside ] && tell_screen "$REASON" ;;     # said once, when it goes away
        *) tell_screen "$REASON" ;;
    esac
    return 0
}

do_stop() {
    mem_say "at shutdown"
    data_say "at shutdown"
    [ -e "$RUN/active" ] || return 0
    sync
    umount "$USB_MNT" 2>/dev/null
    losetup "$LFMT" 2>/dev/null | grep -q -F -e "$MAPDEV" -e "$USB_IMG" && losetup -d "$LFMT" 2>/dev/null     # Flex's loop on the map
    sync
    map_remove >/dev/null 2>&1 && rm -f "$RUN/active"
    return 0
}

do_create_hook() {
    # Flex's create_usb_img is about to test and maybe (re)create its fixed path. If that path is
    # a link whose target is not a block device (the map is gone: this start's step failed half
    # way, was killed, or never ran), it must not write through it. Put Alongside back first.
    if [ -L "$USB_IMG" ] && [ ! -b "$USB_IMG" ]; then
        say "Flex's USB drive path pointed at a map that is not there: back to the Alongside drive before Flex looks at it"
        rm -f "$RUN/active" 2>/dev/null
        use_alongside
        write_state alongside dm
        return 0
    fi
    [ -e "$RUN/active" ] && [ -b "$MAPDEV" ] || return 0
    [ -L "$USB_IMG" ] && [ -e "$USB_FLAG" ] && return 0
    say "Flex asked for a new USB drive while the drive inside the MX5 drive is in use: formatting the inner drive only"
    if inner_format; then ln -sfn "$MAPDEV" "$USB_IMG"; echo exfat > "$USB_FLAG"; touch /tmp/factory_startup 2>/dev/null
    else say "formatting the inner drive failed"; fi
    return 0
}

do_check() {        # the hardware test: read-only. key=value lines only.
    T_SCAN_MS=0; ms=0; built=no; dio=unknown; cache=none; cache_ms=0
    if examine; then
        # The saved map, looked at read-only: would the next start use it, how long does that take,
        # and (the proof on this MX5) is it line for line what the full read just found?
        if [ -s "$CACHE" ]; then
            cp "$RUN/scan" "$RUN/scan.full"; full_h1=$h1; t=$(now_ms)
            if cache_load; then
                cache=valid; cmp -s "$RUN/scan" "$RUN/scan.full" || cache=WRONG
            else cache=stale; fi
            cache_ms=$(( $(now_ms) - t ))
            mv -f "$RUN/scan.full" "$RUN/scan"; grep -v '^map ' "$RUN/scan" > "$RUN/kv"; h1=$full_h1
        fi
        if loop_free "$LMAP" && ! dmsetup info "$MAP" >/dev/null 2>&1; then
            t=$(now_ms)
            if map_create ro; then built=yes; dio=$DIO_STATE; else REASON=dm; fi
            map_remove >/dev/null 2>&1
            ms=$(( $(now_ms) - t ))
        else REASON=busy; fi
    fi
    case "$REASON" in no-stock-image|no-folder) fx=no-folder ;; no-file) fx=no ;; unreadable|no-fat32|fat-unreadable|walk|dirty-boot|dirty-fat|fat-error|ambiguous) fx=unknown ;; *) fx=yes ;; esac
    [ "$REASON" = no-stock-image ] && fx=no-drive
    echo "flex_img=$fx"
    echo "map=$built"
    echo "reason=$REASON"
    echo "scan_ms=$T_SCAN_MS"
    echo "map_ms=$ms"
    echo "cache=$cache"
    echo "cache_ms=$cache_ms"
    echo "dio=$dio"
    v=$(kv flex_img_bytes); echo "mib=$(( ${v:-0} / 1048576 ))"
    v=$(kv pieces); echo "pieces=${v:-0}"
    known=$(cat "$VERIFIED" 2>/dev/null | tr -cd '0-9a-f')
    if [ -n "$FINGER" ] && [ "$known" = "$FINGER" ]; then echo "verified=yes"; else echo "verified=no"; fi
    last=$(sed -n -e 's/^mode=//p' "$STATE" 2>/dev/null | head -n 1 | tr -cd 'a-z')
    echo "last_mode=${last:-none}"
    last=$(sed -n -e 's/^reason=//p' "$STATE" 2>/dev/null | head -n 1 | tr -cd 'a-z0-9-')
    echo "last_reason=${last:-none}"
    last=$(sed -n -e 's/^total_ms=//p' "$STATE" 2>/dev/null | head -n 1 | tr -cd '0-9')
    echo "last_total_ms=${last:-0}"
    last=$(sed -n -e 's/^scan_ms=//p' "$STATE" 2>/dev/null | head -n 1 | tr -cd '0-9')
    echo "last_scan_ms=${last:-0}"
    last=$(sed -n -e 's/^cache=//p' "$STATE" 2>/dev/null | head -n 1 | tr -cd 'a-z')
    echo "last_cache=${last:-none}"
    rm -rf "$RUN/scan" "$RUN/kv" "$RUN/table" "$RUN/dirs"
    return 0
}

case "${1:-}" in
    start) do_start ;;
    stop) do_stop ;;
    create-hook) do_create_hook ;;
    check) do_check ;;
    scan) inside_scan "$2" "$(ls -l "$2" 2>/dev/null | awk '{ print $5 }' | head -n 1 | tr -cd '0-9')" "${3:-}" ;;
    *) echo "usage: $0 start|stop|create-hook|check|scan IMAGE" >&2; exit 64 ;;
esac
exit 0
