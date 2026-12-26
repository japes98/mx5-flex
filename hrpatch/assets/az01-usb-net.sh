#!/bin/sh
# az01-usb-net.sh — OPTIONAL (install --usb-net), EXPERIMENTAL: a network over the USB cable, so the
# Remote Editor (Flex's own web server, port 80 on every interface) can be opened from a computer.
# The MX5 has no Wi-Fi, and Flex itself never makes a USB network.
#
#   az01-usb-net.sh daemon      the service (az01-usb-net.service)
#   az01-usb-net.sh app-begin   Flex is about to use the USB port: let go of it NOW
#   az01-usb-net.sh stop        let go of it (the service is ending)
#
# THE APP ALWAYS COMES FIRST. The MX5 has one USB device port, and only one "gadget" can hold it.
# Flex uses it for USB Audio (gadget g1) and USB Transfer (gadget g2). Its two scripts that take
# the port call `app-begin` on their first line, which releases it before they go on; the daemon
# then takes it back only when nobody else holds it, and never in the first HOLD ticks after an
# app-begin (the app's script needs a moment: modprobe, a one second sleep).
#
# The network: this side is ADDR; the computer needs a fixed address in the same range (there is no
# DHCP server in the firmware). No IPv6. Nothing is written to the storage. No way out of the cable
# either, except in a firmware installed with --usb-internet: its service sets GW, the computer's
# address, and the MX5 then uses that computer as its way to the internet and for looking up names.
# Whether anything gets out is up to the computer: it has to share its connection.
#
# Switch it off without reinstalling: put a file named usb-network-off.txt on the HeadRush drive.
# There is no `timeout` command here (Flex BusyBox has no such applet). POSIX sh (busybox ash).
set -u

CFG="${AZ01_GADGETS:-/sys/kernel/config/usb_gadget}"
UDC_NAME="${AZ01_UDC_NAME:-ff580000.usb}"            # as in Flex's own two scripts
RUN="${AZ01_USB_NET_RUN:-/run}"
OFF_FILE="${AZ01_USB_NET_OFF:-/data/Evil/usb_mnt/usb-network-off.txt}"
IPV6_CONF="${AZ01_IPV6_CONF:-/proc/sys/net/ipv6/conf}"
ADDR="${AZ01_USB_NET_ADDR:-10.77.7.1/24}"
GW="${AZ01_USB_NET_GW:-}"                            # empty: no internet
POLL="${AZ01_USB_NET_POLL:-3}"                       # seconds between two looks
HOLD="${AZ01_USB_NET_HOLD:-5}"                       # looks to stay away after an app-begin
PAUSE="${AZ01_USB_NET_PAUSE:-40}"                    # looks to stay away after 3 failures
TICKS="${AZ01_USB_NET_TICKS:-0}"                     # tests only: end after this many (0 = never)

G="$CFG/az01net"
FLAG="$RUN/az01-usb-net.app"
LOCK="$RUN/az01-usb-net.lock"
# Fixed, locally administered addresses: the computer always sees the same network card.
MAC_MX5=02:4d:58:35:00:01
MAC_HOST=02:4d:58:35:00:02

hold=0
fails=0
off_said=0

# A failure starts with "Failed": the hardware test's report picks lines with that word out of the
# journal of earlier starts.
log() { logger -t az01-usb-net -- "$*" 2>/dev/null || true; }

# 0 if the gadget folder $1 holds a USB port (its UDC file is not empty)
holds_port() {
    held=
    [ -e "$1/UDC" ] && read -r held 2>/dev/null < "$1/UDC"
    [ -n "$held" ]
}

# 0 if a gadget other than ours holds the port
port_taken() {
    for other in "$CFG"/*; do
        [ "$other" = "$G" ] && continue
        holds_port "$other" && return 0
    done
    return 1
}

release() {
    holds_port "$G" || return 0
    echo "" 2>/dev/null > "$G/UDC"
}

# The gadget is made once and then only bound and released, so letting go is a single write.
make_gadget() {
    [ -L "$G/configs/c.1/ecm.usb0" ] && return 0
    mkdir -p "$G" && (
        cd "$G" &&
        echo 0x1d6b > idVendor &&
        echo 0x0104 > idProduct &&
        mkdir -p strings/0x409 &&
        echo HeadRush > strings/0x409/manufacturer &&
        echo 'MX5 USB network' > strings/0x409/product &&
        mkdir -p configs/c.1/strings/0x409 &&
        echo 'USB network' > configs/c.1/strings/0x409/configuration &&
        echo 100 > configs/c.1/MaxPower &&
        mkdir -p functions/ecm.usb0 &&
        echo "$MAC_MX5" > functions/ecm.usb0/dev_addr &&
        echo "$MAC_HOST" > functions/ecm.usb0/host_addr &&
        ln -s functions/ecm.usb0 configs/c.1
    ) 2>/dev/null
}

# The kernel drops the route with the address, so both are set again every time the network comes up.
# If this fails the network stays up: the editor does not need the internet.
way_out() {
    if ip route replace default via "$GW" dev "$ifname" 2>/dev/null && resolvectl dns "$ifname" "$GW" 2>/dev/null; then
        log "internet: through $GW, if that computer shares its connection"
    else
        log "Failed: could not set up the way to the internet through $GW"
    fi
}

bring_up() {
    make_gadget || { log "Failed: could not make the USB network gadget"; return 1; }
    echo "$UDC_NAME" 2>/dev/null > "$G/UDC"
    holds_port "$G" || { log "Failed: could not take the USB port"; return 1; }
    # the kernel gives the interface its name when the gadget takes the port
    ifname=
    read -r ifname 2>/dev/null < "$G/functions/ecm.usb0/ifname"
    case "$ifname" in
        ''|*[!a-zA-Z0-9]*) log "Failed: the USB network has no usable interface name ('$ifname')"; release; return 1 ;;
    esac
    [ -e "$IPV6_CONF/$ifname/disable_ipv6" ] && echo 1 2>/dev/null > "$IPV6_CONF/$ifname/disable_ipv6"
    # flush first: the interface survives a release, and keeps its address
    ip addr flush dev "$ifname" 2>/dev/null
    if ! ip addr add "$ADDR" dev "$ifname" 2>/dev/null || ! ip link set "$ifname" up 2>/dev/null; then
        log "Failed: could not set up $ifname"; release; return 1
    fi
    log "USB network up: http://${ADDR%/*} ($ifname)"
    [ -z "$GW" ] || way_out
    return 0
}

# One look. Runs under the lock, so an app-begin can never fall between the check and the take.
tick() {
    if [ -e "$FLAG" ]; then
        rm -f "$FLAG"
        hold="$HOLD"
    elif [ "$hold" -gt 0 ]; then
        hold=$((hold - 1))
    fi
    if [ -e "$OFF_FILE" ]; then
        release
        [ "$off_said" = 1 ] || log "switched off by $OFF_FILE"
        off_said=1
        return 0
    fi
    off_said=0
    [ "$hold" -gt 0 ] && return 0
    holds_port "$G" && return 0
    port_taken && return 0
    if bring_up; then
        fails=0
    else
        fails=$((fails + 1))
        if [ "$fails" -ge 3 ]; then
            log "Failed $fails times in a row, trying again later"
            fails=0
            hold="$PAUSE"
        fi
    fi
    return 0
}

daemon() {
    n=0
    while : ; do
        { flock -w 5 9 && tick; } 9> "$LOCK"         # leaving the braces ends the lock
        n=$((n + 1))
        [ "$TICKS" -gt 0 ] && [ "$n" -ge "$TICKS" ] && return 0
        sleep "$POLL"
    done
}

# Called by Flex's own scripts. Must be quick and must never fail them: always exits 0, waits at
# most 5 seconds for the lock, and lets go of the port even if it did not get it or could not even
# make the file. (No `:` or `exec` with a redirection here: if that fails, the shell itself ends.)
app_begin() {
    true > "$FLAG"
    { flock -w 5 9; release; } 9> "$LOCK"
    release
}

case "${1:-}" in
    "daemon")    daemon ;;
    "app-begin") app_begin 2>/dev/null; exit 0 ;;
    "stop")      release; exit 0 ;;
    *)           echo "usage: $0 daemon | app-begin | stop" >&2; exit 2 ;;
esac
