#!/bin/sh
# az01-hybrid-usb-guard.sh — Stage 1 free-space floor for the Flex app's usb.img.
#
# The hybrid's create_usb_img sizes the app's USB transfer image as
#     min(256 MiB, max(48 MiB, non-root free - 128 MiB)): a small image rather than none.
# It makes none only when fewer than 96 MiB would be left, i.e. below 144 MiB free.
# (Flex's own line, free - 500 MiB, can never be met on an MX5 whose STOCK usb.img is fully
# allocated: 2600 MiB of the 3.1 GB data partition, about 280 MiB left.) Without an image,
# mount_usb_img retries losetup once a second with no exit — runevil then never reaches the app
# and evil.service sits until its 300 s start timeout, then restarts into the same loop.
#
# This guard runs BEFORE evil.service (which Requires= + After= it). It decides whether
# create_usb_img will (re)create the image this boot, and if so, whether there is room:
#   * usb.img AND new_usb_flag BOTH exist -> create_usb_img reuses the image; no check, exit 0.
#   * otherwise create_usb_img will (re)create it. runevil DELETES an existing usb.img first when
#     new_usb_flag is missing (v7.0 review item 4), releasing that image's space — so require
#     (non-root free + the space the old image would release) >= 144 MiB (the 48 MiB smallest
#     image + the 96 MiB Flex keeps for itself). Below that, fail, so evil.service is not started and never
#     enters the loop — and SAY SO ON THE SCREEN, because otherwise the MX5 just sits on its logo.
# Fail-closed if df can't be read. Never writes anything on the data partition; only ever looks
# at the HYBRID folder's usb.img (AZ01_DATA_MP is the hybrid folder), never at the stock one.
#
# WHAT FLEX ALREADY KEEPS HERE COUNTS AS FREE. The 96 MiB "for Flex itself" are for its journal,
# the journal kept from earlier starts and the /etc and /var overlays, all under system/ in the
# hybrid folder. Those files are written from the first second of every start, also of a start
# this guard then refuses: journald makes a new journal file of 4 MiB after every start that
# ended by pulling the plug. Counted as used, each refused start lowered "free" by about 4 MiB,
# and an MX5 with 148 MiB was refused at 140, then 136, then 132. So what system/ holds is added
# back, up to 48 MiB (the two journals' caps, 16 MiB each, and 16 MiB of overlay): a refused start
# leaves the number as it was. `az01-hybrid-usb-guard.sh credit` prints that number; the lines in
# create_usb_img add the same one, so the two always agree.
#
# There is NO `timeout` command here (Flex BusyBox has no such applet, no /usr/bin/timeout);
# systemd bounds the unit with TimeoutStartSec.
set -u

DATA_MP="${AZ01_DATA_MP:-/data}"
USB_IMG="${AZ01_USB_IMG:-$DATA_MP/Evil/usb.img}"
USB_FLAG="${AZ01_USB_FLAG:-$DATA_MP/Evil/new_usb_flag}"
FLOOR_MIB="${AZ01_FREE_FLOOR_MIB:-144}"   # 48 MiB smallest image + 96 MiB for Flex itself
MIN_MIB="${AZ01_USB_MIN_MIB:-48}"
HEADROOM_MIB="${AZ01_USB_HEADROOM_MIB:-128}"
CAP_MIB="${AZ01_USB_CAP_MIB:-256}"
CREDIT_CAP_MIB="${AZ01_USB_CREDIT_CAP_MIB:-48}"
INSIDE_STATE="${AZ01_INSIDE_STATE:-$DATA_MP/Evil/az01-inside.state}"

credit_mib() {      # MiB that Flex's own files under system/ already take, at most CREDIT_CAP_MIB. Always a number.
    c=$(du -k -s "$DATA_MP/system" 2>/dev/null | awk '{ print $1 }' | head -n 1)
    case "$c" in
        ''|*[!0-9]*) c=0 ;;
    esac
    c=$((c / 1024))
    [ "$c" -gt "$CREDIT_CAP_MIB" ] && c="$CREDIT_CAP_MIB"
    echo "$c"
}
if [ "${1:-}" = credit ]; then
    credit_mib
    exit 0
fi
FB_SYS="${AZ01_FB_SYS:-/sys/class/graphics/fb0}"
FB_DEV="${AZ01_FB_DEV:-/dev/fb0}"

# ---- the message on the MX5's own screen. Best-effort: white 5x7 letters on black, drawn by awk
# straight into the framebuffer, scaled to whatever it is. Nothing is assumed about the panel:
# width and height come from fb0's `modes` (the visible size) or `virtual_size`, the depth from
# `bits_per_pixel`, the line length from `stride`. Every pixel is all-zero or all-0xFF bytes,
# which is black or white in every RGB layout (16, 24 and 32 bits); awk writes the characters
# 0 and 1 and tr turns them into those bytes. Both run with LC_ALL=C: bytes, not characters (a
# tr under a UTF-8 locale writes \377 as the two bytes C3 BF). Any value that does not make
# sense: no message. $1 = the line with the numbers; $2 = usb when deleting files in USB Transfer
# would not help (said, because it is the first thing people try); $3 = inside when a Flex drive
# Inside the MX5's own drive is the way to more room.
show_on_screen() {
    [ -c "$FB_DEV" ] || [ -f "$FB_DEV" ] || return 0
    vsize=$(cat "$FB_SYS/virtual_size" 2>/dev/null | tr -cd '0-9,')
    mode=$(head -n 1 "$FB_SYS/modes" 2>/dev/null | sed -n -e 's/^[A-Za-z]*:\([0-9][0-9]*\)x\([0-9][0-9]*\).*/\1,\2/p')
    bpp=$(cat "$FB_SYS/bits_per_pixel" 2>/dev/null | tr -cd '0-9')
    stride=$(cat "$FB_SYS/stride" 2>/dev/null | tr -cd '0-9')
    [ -n "$vsize" ] || return 0
    [ -n "$mode" ] || mode="$vsize"
    LC_ALL=C awk -v vsize="$vsize" -v mode="$mode" -v bpp="$bpp" -v stride="$stride" -v l1="$1" -v usb="${2:-}" -v inside="${3:-}" '
    BEGIN {
        split(vsize, v, ","); split(mode, m, ",")
        VW = v[1] + 0; VH = v[2] + 0; W = m[1] + 0; H = m[2] + 0
        if (W < 1 || W > VW) W = VW
        if (H < 1 || H > VH) H = VH
        B = bpp / 8
        if (B != 2 && B != 3 && B != 4) exit 1
        if (VW < 96 || VH < 64 || VW > 4096 || VH > 4096) exit 1
        S = stride + 0
        if (S < VW * B || S > VW * B + 4096) S = VW * B
        # 5x7 font: 7 rows of 5 bits each, top to bottom
        f["A"]="01110100011000111111100011000110001"; f["B"]="11110100011000111110100011000111110"
        f["C"]="01110100011000010000100001000101110"; f["D"]="11110100011000110001100011000111110"
        f["E"]="11111100001000011110100001000011111"; f["F"]="11111100001000011110100001000010000"
        f["G"]="01110100011000010111100011000101111"; f["H"]="10001100011000111111100011000110001"
        f["I"]="01110001000010000100001000010001110"; f["J"]="00111000100001000010000101001001100"
        f["K"]="10001100101010011000101001001010001"; f["L"]="10000100001000010000100001000011111"
        f["M"]="10001110111010110101100011000110001"; f["N"]="10001110011010110011100011000110001"
        f["O"]="01110100011000110001100011000101110"; f["P"]="11110100011000111110100001000010000"
        f["Q"]="01110100011000110001101011001001101"; f["R"]="11110100011000111110101001001010001"
        f["S"]="01111100001000001110000010000111110"; f["T"]="11111001000010000100001000010000100"
        f["U"]="10001100011000110001100011000101110"; f["V"]="10001100011000110001100010101000100"
        f["W"]="10001100011000110101101011101110001"; f["X"]="10001100010101000100010101000110001"
        f["Y"]="10001100010101000100001000010000100"; f["Z"]="11111000010001000100010001000011111"
        f["0"]="01110100011001110101110011000101110"; f["1"]="00100011000010000100001000010001110"
        f["2"]="01110100010000100010001000100011111"; f["3"]="11110000010000101110000010000111110"
        f["4"]="00010001100101010010111110001000010"; f["5"]="11111100001111000001000011000101110"
        f["6"]="00110010001000011110100011000101110"; f["7"]="11111000010001000100010000100001000"
        f["8"]="01110100011000101110100011000101110"; f["9"]="01110100011000101111000010001001100"
        f["."]="00000000000000000000000000110001100"; f[","]="00000000000000000000011000010001000"
        f[" "]="00000000000000000000000000000000000"
        n = 0
        t[++n] = "NOT ENOUGH FREE INTERNAL"; t[++n] = "STORAGE FOR FLEX PRIME."; t[++n] = l1; t[++n] = ""
        if (usb == "usb") { t[++n] = "DELETING FILES IN USB TRANSFER"; t[++n] = "DOES NOT FREE THIS SPACE."; t[++n] = "" }
        if (inside == "inside") { t[++n] = "CHOOSE INSIDE WHEN YOU INSTALL"; t[++n] = "TO GIVE FLEX PRIME MORE ROOM."; t[++n] = "" }
        t[++n] = "RUN THE HARDWARE TEST, OR GO"; t[++n] = "BACK TO FIRMWARE 2.7."
        cols = 0
        for (i = 1; i <= n; i++) if (length(t[i]) > cols) cols = length(t[i])
        TW = cols * 6; TH = n * 9
        k = int(W / (TW + 4)); k2 = int(H / (TH + 4)); if (k2 < k) k = k2
        if (k < 1) exit 1
        x0 = int((W - TW * k) / 2); y0 = int((H - TH * k) / 2)
        zero = ""; for (i = 0; i < B * k; i++) zero = zero "0"
        one = "";  for (i = 0; i < B * k; i++) one = one "1"
        blank = ""; for (i = 0; i < S; i++) blank = blank "0"
        left = substr(blank, 1, x0 * B); right = substr(blank, 1, S - x0 * B - TW * k * B)
        for (y = 0; y < y0; y++) printf "%s", blank
        for (i = 1; i <= n; i++) {
            for (r = 0; r < 9; r++) {
                line = left
                for (c = 1; c <= cols; c++) {
                    g = f[substr(t[i], c, 1)]; if (g == "") g = f[" "]
                    for (b = 1; b <= 6; b++)
                        line = line ((r < 7 && b < 6 && substr(g, r * 5 + b, 1) == "1") ? one : zero)
                }
                line = line right
                for (j = 0; j < k; j++) printf "%s", line
            }
        }
        for (y = y0 + TH * k; y < VH; y++) printf "%s", blank
    }' 2>/dev/null | LC_ALL=C tr '01' '\000\377' > "$FB_DEV" 2>/dev/null || true
    return 0
}

if [ -e "$USB_IMG" ] && [ -e "$USB_FLAG" ]; then
    echo "az01-hybrid-usb-guard: allowed: $USB_IMG and new_usb_flag both exist; image is reused, no space check."
    exit 0
fi

free_mib=$(df -m -P "$DATA_MP" 2>/dev/null | awk '/\// { print $4 }' | head -n 1)
case "$free_mib" in
    ''|*[!0-9]*)
        echo "az01-hybrid-usb-guard: could not read free space on $DATA_MP (got '${free_mib}') — refusing to start the app." >&2
        show_on_screen "FREE SPACE COULD NOT BE READ."
        exit 1
        ;;
esac

release_mib=0
if [ -e "$USB_IMG" ]; then
    release_kib=$(du -k -s "$USB_IMG" 2>/dev/null | awk '{ print $1 }' | head -n 1)
    case "$release_kib" in
        ''|*[!0-9]*) release_kib=0 ;;
    esac
    release_mib=$((release_kib / 1024))
fi
own_mib=$(credit_mib)
effective_mib=$((free_mib + release_mib + own_mib))

if [ "$effective_mib" -lt "$FLOOR_MIB" ]; then
    echo "az01-hybrid-usb-guard: only ${effective_mib} MiB effective free on $DATA_MP (${free_mib} free + ${release_mib} released by the old image + ${own_mib} that Flex's own files already take) and create_usb_img will (re)create usb.img (floor ${FLOOR_MIB} MiB) — refusing to start the app so it does not spin in the losetup retry loop." >&2
    # Inside is the way out when the MX5's own drive is there, readable, and has no Flex drive in
    # it yet: that is what the map script wrote down a moment ago (it runs before this guard).
    inside=""
    grep -q -E '^reason=(no-folder|no-file)$' "$INSIDE_STATE" 2>/dev/null && inside=inside
    show_on_screen "${effective_mib} MB FREE, NEEDS ${FLOOR_MIB} MB." usb "$inside"
    exit 1
fi

usb_mib=$((effective_mib - HEADROOM_MIB))
[ "$usb_mib" -gt "$CAP_MIB" ] && usb_mib="$CAP_MIB"
[ "$usb_mib" -lt "$MIN_MIB" ] && usb_mib="$MIN_MIB"
smaller=""
[ "$usb_mib" -lt "$CAP_MIB" ] && smaller=" Smaller than ${CAP_MIB} MiB: only ${effective_mib} MiB free."
echo "az01-hybrid-usb-guard: allowed: ${effective_mib} MiB effective free on $DATA_MP (>= ${FLOOR_MIB}); the app may (re)create usb.img (${usb_mib} MiB).${smaller}"
exit 0
