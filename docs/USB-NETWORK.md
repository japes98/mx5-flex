# Remote Editor over USB (optional, experimental)

> **Works on one MX5** (2026-12-26, original az01 board, with a computer running Ubuntu 26.04). It is
> still experimental, and off unless you ask for it. See [What has been tried](#what-has-been-tried).

Flex Prime's Remote Editor is a web page served by the pedal itself. On a Flex Prime you reach it
over Wi-Fi. The MX5 has no Wi-Fi, but the Flex kernel can make a network over the USB cable. This
option adds a small service that does so.

## Install

```sh
./mx5-flex install --usb-net
```

It is the normal install with one more, enumerated change. The flash gate proves the image is
HeadRush's Flex rootfs plus the usual changes plus exactly the ones listed below. To get rid of it,
install again without `--usb-net`. Rigs, presets and files on the HeadRush drive are kept either way.
Settings that Flex keeps in `/etc` and `/var` start fresh, as with every change of firmware.

`--usb-internet` instead of `--usb-net` gives the same firmware, which also reaches the internet through
the computer. See [Internet through the computer](#internet-through-the-computer).

## Set up the computer (once)

The pedal is always `10.77.7.1`. It has no DHCP server, so the computer needs a fixed address:
`10.77.7.2`, mask `255.255.255.0`, no gateway, no DNS.

**Linux with NetworkManager** (Ubuntu, Fedora). This touches only the MX5's network card, which
always has the same hardware address:

```sh
nmcli connection add type ethernet con-name mx5-usb ifname '*' ethernet.mac-address 02:4D:58:35:00:02 ipv4.method manual ipv4.addresses 10.77.7.2/24 ipv4.never-default yes ipv6.method disabled
```

To remove it: `nmcli connection delete mx5-usb`.

**A name instead of the number** (optional, Linux and Mac). The MX5 does not announce a name on this
network, so give it one in the computer's own list. Any name will do:

```sh
echo '10.77.7.1 headrushprime.local' | sudo tee -a /etc/hosts
```

Then <http://headrushprime.local> works too. Type the `http://` the first time, or the browser may
search for it instead. To undo it, delete that line from `/etc/hosts`.

**Mac:** System Settings > Network > "MX5 USB network" > Details > TCP/IP > Manually, with the
address above. **Windows:** it has no built-in driver for this kind of USB network card.

## Use

1. On the MX5, in Global Settings: **USB Audio: Off**. Wi-Fi: On. HeadRush Remote: On. (There is no
   Wi-Fi to connect to, and the MX5 will say so. The app only allows HeadRush Remote while its Wi-Fi
   setting is on.)
2. Connect the USB cable. The network comes up within about 20 seconds.
3. Open <http://10.77.7.1> in a browser. HeadRush recommends Chrome, Edge or Safari.

**USB Audio and USB Transfer come first.** The MX5 has one USB port for one purpose at a time. When
Flex starts either of them, the network goes away; when Flex is done, it comes back by itself.

**Switch it off without reinstalling:** put an empty file named `usb-network-off.txt` on the HeadRush
drive (USB Transfer). Delete the file to switch it on again.

## Internet through the computer

> **Works on the same MX5** (2026-12-26). Still experimental.

```sh
./mx5-flex install --usb-internet
```

This firmware sends everything that is not for the computer itself to `10.77.7.2`, and asks that address
for names. Nothing gets out until the computer shares its connection, so the computer is the switch.

**Linux with NetworkManager.** With the `mx5-usb` connection from above, share the connection:

```sh
nmcli connection modify mx5-usb ipv4.method shared
```

```sh
nmcli connection up mx5-usb
```

To stop sharing, use `ipv4.method manual` in the first command and run the second one again. The Remote
Editor works either way.

**Only if nothing gets out and Docker is installed:** Docker normally blocks connections that a computer
passes on for others. Ubuntu's NetworkManager makes its own way past that (the computer above has
Docker and did not need this); one that uses nftables does not. These two rules allow the MX5's
connections, until the computer or Docker restarts:

```sh
sudo iptables -I DOCKER-USER -i enx024d58350002 -j ACCEPT
```

```sh
sudo iptables -I DOCKER-USER -o enx024d58350002 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
```

`enx024d58350002` is the usual name of the MX5's network card; `ip -br addr` shows the name on yours.
The same commands with `-D` instead of `-I` take the rules away.

**Mac and Windows:** no instructions yet. Their own sharing functions use other addresses.

What to expect:

- **HeadRush Cloud and TONE3000 in the Remote Editor** are what this is for. The pedal does the
  downloading, the editor only shows it.
- **Pages on the MX5's own screen that ask for Wi-Fi** may go on asking for it: the app looks for a Wi-Fi
  connection there, not for the internet.
- **Do not use the pedal's online firmware update.** The part that would write it is switched off in this
  firmware, so it cannot install, but it would download a large file for nothing.
- HeadRush's servers will see a Flex Prime, and Flex can send them reports and fetch content by itself.
  How they treat an MX5 that runs Flex is not known.

## What has been tried

On one MX5, over the USB cable, with Linux:

- The network comes up by itself, and the computer connects to it by itself.
- The Remote Editor opens by address and by name, and shows the pedal's current rig with its blocks.
- Making, changing and saving rigs, through the same interface on the pedal that the editor's page uses.
- USB Transfer: the network goes away while it is open, and comes back by itself afterwards.
- With `--usb-internet`: the pedal reaches the internet, sets its own clock, shows HeadRush Cloud's public
  list, and signs in to TONE3000 from the Remote Editor.

Not tried on a pedal yet (please report how it goes):

- The network going away for USB Audio and coming back afterwards, and the `usb-network-off.txt` file.
  These are only tested on a computer, against a made-up USB port (`tests/test_usb_net.py`).
- Signing in to HeadRush Cloud, and downloading from or uploading to either service.
- A Mac, and an MX5 with the revised az01b board.

The editor's Cloud page needs the internet, which the MX5 does not have with `--usb-net` alone.

## What it changes in the firmware

| | |
|---|---|
| Added | `/usr/local/sbin/az01-usb-net.sh`, `az01-usb-net.service` and its enable link |
| Changed | one line at the top of Flex's `usb-otg-audio-start.sh` and `setup-mass-storage.sh`, so the network lets go of the port before Flex takes it |
| With `--usb-internet` | one more line in the service: the computer's address, as the way out |
| Removed | the enable link of Flex's SSH server. It accepts HeadRush's own certificates; without a network nobody could reach it, and with one it should not be there |

The bootloader is not touched, and the Flex app itself is not modified. The page has no password
unless you turn on "Authorize with PIN" in HeadRush Remote; only the computer on the cable can reach
it. Sharing that computer's internet connection does not change this: it lets the pedal out, not others in.

## If it does not work

- `ping 10.77.7.1` answers, but no page: the network is fine. Check HeadRush Remote on the MX5.
- No answer: check that USB Audio is off, then `ip addr` on the computer. A network card with the
  address `02:4d:58:35:00:02` must be there. If it is not, the pedal did not make the network.
- The editor works, but Cloud does not: check that the computer shares its connection
  (`nmcli -g ipv4.method connection show mx5-usb` must say `shared`), and the Docker rules above.
- `./mx5-flex diagnose` shows what went wrong in earlier Flex starts: look for `az01-usb-net` and
  "Failed" under "key lines of the whole start". (A network that came up without trouble is not
  listed.) The test replaces the firmware, so install again afterwards.
- MX5 not starting at all: update mode (footswitches 1 and 2 at power-on) always works. Install
  without the option, or `./mx5-flex restore`.
