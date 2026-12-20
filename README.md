# mx5-flex — run HeadRush Flex Prime on the HeadRush MX5

`mx5-flex` is a **macOS + Linux**, **zero-dependency** (Python 3 standard library only)
toolkit that builds, from **your own** official HeadRush installers, a firmware
image that runs the **Flex Prime 5.2.0** system (native NAM included) on the
discontinued **HeadRush MX5**. Both pedals are the same Rockchip **RK3288 /
32-bit ARM** platform, which is what makes this possible.

> ### ⚠️ Unofficial. At your own risk. Tested on one unit.
> This is a community tool, **not** made or supported by inMusic/HeadRush. It has
> been built and run on **exactly one MX5**. Modifying firmware can brick a device.
> It ships **no HeadRush firmware, kernels, images, kits or songs** — you download
> the two official installers yourself and the toolkit builds everything locally on
> your Mac. If anything here differs on your unit, the tool is designed to **refuse
> and stop** rather than guess (see [docs/PORTABILITY.md](docs/PORTABILITY.md)).
> There is a tested way back to stock (below), but no guarantees. Proceed only if
> you accept the risk.

---

## What you get

Flex Prime 5.2 running on the MX5. On the one unit it was tested on, these are
**confirmed working**: the screen, touch, knobs, footswitches and lights; loading
NAM models (including your own NAM files); sound; the looper; the expression pedal;
USB Transfer; and saving presets across a restart.

The final 448 MiB build also **restores** the content a tighter earlier build had
dropped — the one factory drum kit, the Practice Tool song, the Guitar Organ data
(whose absence crashed a few factory rigs) and the CJK font.

A note on what was actually tested here: on the tested unit, a **drum kit and a
practice song did play** — but with the earlier, smaller (~300 MiB) image, after being
**copied onto the device over USB Transfer**. What is *not* yet confirmed on hardware is
the **built-in** copies of that content baked into the 448 MiB image. So the feature
works; it is only the 448 MiB image's bundled drums/practice/organ content that is
expected-to-work rather than proven end-to-end.

**Known limits** — read these before you start:

- **No Wi-Fi / no cloud features.** The MX5 appears to have no Wi-Fi hardware (the
  stock device tree disables SDIO, the stock kernel has no Wi-Fi driver, and no
  chip is detected). Anything that needs the network — cloud login, downloading
  models in-app, registration — will not work. Put NAM files on over USB Transfer
  instead.
- **No in-app updates.** The build neutralises the on-device updater (it is stubbed
  to a no-op), so a "firmware update" from the menu simply does nothing — it will not
  install anything. To change firmware, rebuild and reflash with this toolkit instead.
- **Factory reset is untested** and is best avoided. Its script would also erase
  any files you copied on over USB Transfer.
- **On-device storage for transferred files is capped at 256 MiB.**
- **Untested, use at your own risk:** long playing sessions (the unit was tested over
  shorter runs, not for hours of continuous use), **USB audio** (the MX5 as a USB sound
  card to a computer), and **Bluetooth**. None of these were exercised on the tested
  unit, so treat them as unknown rather than working.
- **Cosmetic:** when you change rig, the sound switches immediately; the screen and
  lights catch up within about a second.

---

## Setup (one step)

Download or clone this toolkit, then from its folder run:
```sh
./setup.sh                      # installs the tools it needs (macOS or Linux), then checks them
```
`setup.sh` uses your system package manager — **Homebrew** on macOS,
**apt/dnf/pacman/zypper** on Linux — and may ask for your password (sudo) on Linux.
It is safe to re-run. At any time you can re-check your tools without installing:
```sh
python3 -m hrpatch preflight    # lists each required/optional tool, its path and version
```

### Requirements (what `setup.sh` installs)

- A **Mac** (Apple Silicon or Intel) **or a Linux PC**, and a USB cable to the MX5.
- **Python 3** (≥ 3.8; ships with macOS and every Linux desktop).
- **`e2fsprogs`** — `debugfs`, `e2fsck`, `resize2fs`, `mke2fs`, `dumpe2fs` (builds
  and checks the ext4 image; the toolkit finds it on PATH for you).
- **`fastboot`** — the Android platform-tools `fastboot` (recon and flashing).
- **The two official HeadRush installers, downloaded by you** from HeadRush — the
  **MX5 2.7** updater and the **Flex Prime 5.2.0** updater. The Mac `.zip` installers
  need nothing extra and also work on Linux, so the `.zip` is the simplest to use
  anywhere. The Windows `.exe` installer works too (**confirmed** — the fastboot unlock
  code is read from inside it), but because it is a 7-Zip self-extracting archive it
  needs **`7z` installed** so the toolkit can expand it; the Mac `.zip` needs no `7z`.
- A guitar, so you can confirm sound after the first boot.

### Windows (via WSL2) — should work, untested

Primary platforms are **macOS and Linux**. On a Windows PC, run everything inside
**WSL2 (Ubuntu)** — the toolkit, `setup.sh`, the preflight and the wizard are the
same Linux code there. This path **should work but has not been confirmed on a real
PC yet**; treat it as experimental and keep your backup.

1. Install WSL2 + Ubuntu: in an admin PowerShell, `wsl --install -d Ubuntu`, reboot,
   finish the Ubuntu first-run.
2. In Ubuntu: clone/copy this toolkit, then `./setup.sh` (installs `e2fsprogs`, etc.).
3. **Flashing needs the MX5's USB inside WSL.** WSL doesn't see USB devices by
   default. Two options:
   - **usbipd-win** (keeps everything in WSL): on Windows `winget install
     usbipd`, then with the MX5 in update mode: `usbipd list`, `usbipd bind
     --busid <b>`, `usbipd attach --wsl --busid <b>`. The device now appears in
     Ubuntu and `python3 -m hrpatch ...` flashes as on Linux.
   - **Windows `fastboot.exe`** (build in WSL, flash from Windows): build and
     `verify-stage1` in WSL, then flash from a Windows terminal with the official
     Android platform-tools `fastboot.exe` and the **Google USB Driver** bound to
     the MX5 (use *Zadig* if Windows doesn't offer the driver). Same image, same
     steps.

Native Windows (without WSL) is **not** supported: the build needs the Linux
`e2fsprogs` tools and this toolkit does not ship a Windows ext4 replacement.

---

## Quick start — the guided wizard (recommended)

One command walks you through the whole thing: it checks your tools, asks for your
two installers, builds the images, proves them with the full flash gate, then guides
you through the backup, entering update mode, and the flash — with plain prompts and
an explicit **FLASH** confirm before anything is written.
```sh
./setup.sh                        # once, to install the tools
python3 -m hrpatch wizard         # the guided path: check -> build -> verify -> backup -> flash
python3 -m hrpatch wizard --revert   # go back to stock 2.7 at any time
```
The wizard checks your tools, asks for your two installers, builds and **proves**
the images, walks you through a backup, then guides the flash. It only wraps the
commands below; it does not skip or weaken any check, and nothing is flashed until
you type `FLASH`. If you prefer to drive each step yourself, use the advanced path.

### Backups and reverting — what's covered

- **Reverting is automatic and proven.** `wizard --revert` (or the stock-restore
  command) rebuilds HeadRush's stock **MX5 2.7** rootfs from *your own* installer and
  flashes it. You don't need a backup to go back to stock.
- **Your content is preserved by design.** Installing the hybrid and reverting both
  write **only the rootfs**; your **data partition** — rigs, setlists, presets, loops,
  IRs, and (on the hybrid) NAM files — is not erased either way, so it survives the
  round trip. Avoid the on-device *factory reset*, which would erase it.
- **The surest content backup is USB Transfer:** copy your rigs/IRs/presets off to
  your computer before flashing. That's what you'd restore from (by copying them
  back over USB Transfer). The wizard prompts you to do this.
- **A full raw device image is optional and limited.** The wizard can, on request,
  flash a **read-only** imaging mode and have you `dd` the whole eMMC to a file. That
  imaging mode has been run on the one tested MX5, and it is read-only, so a failure
  exposes nothing. Note, though, that by design this toolkit **will not write an image
  back** (there is no low-level restore path — that's the main brick risk it refuses to
  take), so the raw image is **forensic insurance, not a restore path**. A *fully
  hands-off* backup isn't offered because exposing the eMMC needs that extra flash and a
  manual `dd` against a disk you pick (auto-selecting it could wipe your computer's own
  disk).

---

## Advanced: the individual commands

Work through these in order. Nothing is flashed until step 4, and every build
step is an artifact you can inspect first. Replace the installer filenames with
wherever you saved yours.

### 0. Know your way back first
The recovery combo is **hold footswitches 1 + 2 while powering on** → the unit
enters firmware-update mode → reflash the stock MX5 2.7 image (step 7). Confirm you
can get into update mode *before* you change anything.

### 1. Back up the whole device
Build a **recon rootfs** that exposes the internal eMMC to your Mac as a
**read-only** USB disk, then image it with `dd`. This is your safety net — do not
skip it.
```sh
python3 -m hrpatch backup "HeadRush MX5 2.7 Firmware Updater - Mac.zip" recon.img
# flash recon.img.rootfs.img (step 4 pattern, with --stock), reboot into the gadget,
# then on the Mac: dd if=/dev/diskN of=mx5-full-backup.img bs=4m   (see docs/BACKUP.md)
```
Keep `mx5-full-backup.img` somewhere safe. See [docs/BACKUP.md](docs/BACKUP.md).

### 2. Build the Flex hybrid images
One command builds **two** images from one slimmed base: a **diagnostic** image
and the **live** image. Both are built from *your* installers; neither is
flash-ready on its own (the flash gate proves them first).
```sh
python3 -m hrpatch build-stage1 \
    "HeadRush Flex Prime 5.2.0 Firmware Updater - Mac.zip" \
    "HeadRush MX5 2.7 Firmware Updater - Mac.zip" \
    diag.img live.img --cache ./cache
```
This produces `diag.img.rootfs.img` and `live.img.rootfs.img` (448 MiB each).

### 3. Verify before you touch the device
Prove each image is the official Flex rootfs plus **only** the documented changes.
This runs the full flash gate and saves a local receipt, without flashing:
```sh
python3 -m hrpatch verify-stage1 live.img.rootfs.img \
    --stock "HeadRush MX5 2.7 Firmware Updater - Mac.zip" \
    --flex  "HeadRush Flex Prime 5.2.0 Firmware Updater - Mac.zip"
```

### 4. Flash — diagnostic first, then live
Put the MX5 in firmware-update mode (footswitch 1 + 2 at power-on), connect USB,
and flash the **diagnostic** image first. Only if it checks out, flash the **live**
image directly over it (no stock restore in between).
```sh
python3 -m hrpatch flash-rootfs diag.img.rootfs.img \
    --stock "HeadRush MX5 2.7 Firmware Updater - Mac.zip" \
    --flex  "HeadRush Flex Prime 5.2.0 Firmware Updater - Mac.zip"
# then:
python3 -m hrpatch flash-rootfs live.img.rootfs.img \
    --stock "HeadRush MX5 2.7 Firmware Updater - Mac.zip" \
    --flex  "HeadRush Flex Prime 5.2.0 Firmware Updater - Mac.zip"
```
The flasher **only ever writes the rootfs partition** — it cannot touch the
bootloader. It validates the image, the device profile and power source before it
unlocks, and it never reboots after a failed write.

### 5. First boot
Power-cycle normally. Flex Prime should come up. Check: the screen and touch, the
knobs, footswitches and lights, load a NAM model, and **plug in a guitar to confirm
sound**. Try the looper and save a preset, then restart to confirm it persisted.

### 6. Adding your own files over USB Transfer
Connect the MX5 over USB and use its **USB Transfer** mode to copy NAM models (and
other supported content) onto the unit. This is the way to get models on without
Wi-Fi. Remember the 256 MiB cap, and that a factory reset would wipe these.

### 7. Going back to stock 2.7
Easiest: `python3 -m hrpatch wizard --revert` (it extracts the stock rootfs from
your installer and guides the flash). By hand, enter firmware-update mode
(footswitch 1 + 2 at power-on) and reflash the stock image from the official MX5
installer:
```sh
python3 -m hrpatch unpack "HeadRush MX5 2.7 Firmware Updater - Mac.zip" ./stock
python3 -m hrpatch flash-rootfs ./stock/rootfs.img \
    --stock "HeadRush MX5 2.7 Firmware Updater - Mac.zip"
```
A stock restore writes only the rootfs, so your data partition is untouched; it does
not remove the `/hybrid` folder the live image created there.

---

## Will it work on *my* MX5?

Maybe — it has only been proven on one. The toolkit pins the exact stock MX5 2.7
and Flex 5.2.0 rootfs images, the bootloader profile, the power source, and the
partition slot size, and **refuses, with a clear reason, if your unit differs**
(different firmware version, bootloader, or partition layout). That is deliberate:
a mismatch means *untested*, not *go ahead anyway*.
[docs/PORTABILITY.md](docs/PORTABILITY.md) lists every per-unit assumption, what
happens when it does not match, and how to register a new official release hash if
you have independently verified one.

## How it works

**Same chip, two pedals.** The MX5 and the Flex Prime are built on the **same
Rockchip RK3288** (32-bit ARM) platform. HeadRush's own firmware identifies each
board by a hardware code — the MX5 is **HG04**, the Flex Prime is **HG12** — which
mostly selects the matching device tree (the file that tells the kernel what
hardware is attached) and a few board tweaks. Because the silicon is the same, the
Flex Prime operating system can run on the MX5 if it is given the MX5's own boot
pieces.

**What the hybrid actually is.** It keeps the **MX5's own bootloader untouched**
(this is the golden safety rule — the bootloader is never flashed), keeps the MX5's
**boot script and its HG04 device tree**, and puts the **Flex Prime kernel, system
and app on top**. So the MX5 boots exactly as it always did, up to the point of
loading an operating system, and from there it loads Flex Prime instead of the MX5
firmware. Only the **rootfs** partition is ever written.

**How the image is built from your installers.** You supply both official
installers; the toolkit never ships firmware. It opens each one (an inMusic update
container), verifies it with the installer's own checksums, and extracts the pieces:
the Flex Prime root filesystem, and the MX5's boot script + HG04 device tree. It
then takes the Flex rootfs and changes it **in place** with filesystem tools
(`debugfs`, `resize2fs`) rather than rebuilding it — so every file's ownership,
permissions, setuid bits, hardlinks, extended attributes and the filesystem's own
feature flags stay **byte-for-byte identical to HeadRush's image**. On top of that
unchanged base it makes only a short, enumerated list of changes:

- inject the MX5 boot script and the HG04 device tree, so the MX5 bootloader loads
  this kernel;
- neutralise the paths that could flash the pedal's controller or reformat the data
  partition (defence against a brick), and refuse to build if a controller-firmware
  blob is present;
- fit the image to the MX5's rootfs slot and keep the filesystem feature set exactly
  equal to the stock MX5 image (so the MX5 kernel is never asked for a feature it
  doesn't support);
- isolate the data partition under a `/hybrid` folder so your files and a stock
  install don't collide.

**The gate — proof before any write.** Before it will flash, the toolkit rebuilds a
reference from *your* two installers and proves the image you're about to write is
**the official Flex rootfs plus only that enumerated list** — nothing added, removed
or altered. It also pins the exact stock MX5 and Flex versions and checks the pedal's
bootloader and power. If anything differs, it stops with a specific reason. (Builds
are not byte-for-byte reproducible because ext4 writes metadata non-deterministically,
so the thing that is pinned and proven is the **file tree**, not a single checksum.)

**Flashing and getting back.** Flashing writes **only the rootfs partition** over
USB in firmware-update mode (footswitches 1 + 2 at power-on); the tool physically
cannot write any other partition, validates everything before it unlocks, requires
mains power, and never reboots after a failed write. To return to stock, enter
update mode again and reflash the stock MX5 2.7 image, which the toolkit rebuilds
from your own official installer.

See [docs/](docs/) for the depth: `PORTABILITY.md`, `SLIM.md`, `GATES.md`,
`BACKUP.md`, `RECON.md`, `UPSTREAM.md`.

## Credits

Built on the groundwork of the community project
[lolgab/mods-for-legacy-headrush](https://github.com/lolgab/mods-for-legacy-headrush)
(installer rebuilding, root/eMMC access, the footswitch recovery path).

## Tests

Self-contained — no firmware, no network, no root. The ext4 tests need
`e2fsprogs` and skip cleanly without it.
```sh
python3 tests/test_roundtrip.py
```

## License

See [LICENSE](LICENSE). Unofficial; not affiliated with or endorsed by inMusic or
HeadRush. "HeadRush", "MX5" and "Flex Prime" are trademarks of their owner and are
used here only to describe compatibility.
