#!/bin/sh
# az01-hybrid-screen.sh : a message on the MX5's own screen, for scripts that run before the app.
#     az01-hybrid-screen.sh "LINE ONE" "LINE TWO" ...
#
# Best-effort: white 5x7 letters on black, drawn by awk straight into the framebuffer, scaled to
# whatever it is. Capital letters, digits, full stop, comma and space only. Nothing is assumed
# about the panel: width and height come from fb0's `modes` (the visible size) or `virtual_size`,
# the depth from `bits_per_pixel`, the line length from `stride`. Every pixel is all-zero or
# all-0xFF bytes, which is black or white in every RGB layout (16, 24 and 32 bits); awk writes
# the characters 0 and 1 and tr turns them into those bytes. Both run with LC_ALL=C: bytes, not
# characters. Any value that does not make sense: no message. The same drawing code as the
# free-space guard's (az01-hybrid-usb-guard.sh), with the lines given by the caller.
FB_SYS="${AZ01_FB_SYS:-/sys/class/graphics/fb0}"
FB_DEV="${AZ01_FB_DEV:-/dev/fb0}"

az01_screen() {
    [ -c "$FB_DEV" ] || [ -f "$FB_DEV" ] || return 0
    vsize=$(cat "$FB_SYS/virtual_size" 2>/dev/null | tr -cd '0-9,')
    mode=$(head -n 1 "$FB_SYS/modes" 2>/dev/null | sed -n -e 's/^[A-Za-z]*:\([0-9][0-9]*\)x\([0-9][0-9]*\).*/\1,\2/p')
    bpp=$(cat "$FB_SYS/bits_per_pixel" 2>/dev/null | tr -cd '0-9')
    stride=$(cat "$FB_SYS/stride" 2>/dev/null | tr -cd '0-9')
    [ -n "$vsize" ] || return 0
    [ -n "$mode" ] || mode="$vsize"
    printf '%s\n' "$@" | LC_ALL=C awk -v vsize="$vsize" -v mode="$mode" -v bpp="$bpp" -v stride="$stride" '
    { t[++n] = $0 }
    END {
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

az01_screen "$@"
exit 0
