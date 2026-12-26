# MX5-flex

Run Flex Prime firmware on your HeadRush MX5.

> ### 🆕 Desktop installer app for Mac and Windows (test build)
>
> No command line needed. **[Download the app](https://github.com/japes98/mx5-flex/releases)**
> and follow the **[step-by-step install guide with screenshots](https://github.com/japes98/mx5-flex/blob/main/docs/INSTALL.md)**.
> Please read the warning below first.

> ### ⚠️ Unofficial. Not affiliated with HeadRush. At your own risk.
>
> **This is an independent community project.** It is not made, endorsed or supported
> by HeadRush or inMusic. HeadRush, MX5 and Flex Prime are their trademarks, used here
> only to say what this works with.
>
> **MX5 only.** Don't use this on a Gigboard, Pedalboard or any other HeadRush pedal.
> The tool can't tell them apart yet, and it could brick them.
>
> **Changing firmware can brick your MX5 and may void your warranty.** HeadRush's
> license terms may not allow it either. Whether to do it is your decision, and you're
> responsible for any damage or lost data. There is no warranty of any kind.
>
> **Tested on one MX5.** It's designed to be as safe and reversible as possible, and it can
> put the original MX5 2.7 firmware back, but neither is guaranteed.
>
> **Please don't ask HeadRush for help with this firmware.** Put the original firmware
> back first, or [open an issue here](https://github.com/japes98/mx5-flex/issues).
>
> **There's no HeadRush firmware in this project.** You download HeadRush's two
> official updaters yourself, and everything is built on your own computer.
>
> **Only go ahead if you accept the risk.**

## What you get

Flex Prime 5.2.0 on your MX5, including Neural Amp Modeler (NAM) support. These
all work on the MX5 we tested: sound, touchscreen, knobs, footswitches, lights,
expression pedal, looper, drums, practice tool, NAM, USB Transfer and saved
presets.

## What's different from a real Flex Prime

- **No Wi-Fi, Bluetooth or cloud features.** The MX5 doesn't appear to have the
  hardware. Add NAM files, drum kits and songs by USB Transfer instead.
- **One drum kit and one practice song are included.** HeadRush lists 16 kits for
  the Flex Prime, but its firmware file only contains one. You can add more by
  USB Transfer.
- **Updates from the MX5's menu do nothing.** Use this tool to change firmware.
- **USB Transfer space is 256 MB.**
- **The lock screen and release notes say this is unofficial firmware.** To change
  the lock screen picture, replace `LockScreenLogo.png` on the HeadRush drive using
  USB Transfer. Ours is a 500 × 288 PNG. (Flex only copies our picture onto the drive
  the very first time it starts, so if your MX5 already had Flex files, it keeps
  whatever picture is there — replace it this way to change it.)

## Not tested

- **USB audio** (using the MX5 as a sound card for your computer).
- **Factory reset.** Avoid it for now: it may erase files you've added.

## How it works, and why it's built to be safe

Think of the MX5 as a small computer with three parts:

- **A startup chip (the bootloader).** It starts the pedal and runs update mode
  (footswitches 1 and 2 at power-on).
- **A system drive.** It holds the operating system and the HeadRush app together.
  This is what HeadRush's updaters replace.
- **A separate drive for your stuff:** rigs, presets, IRs and settings.

The MX5 and the Flex Prime use the same processor, so the Flex Prime's system can run
on the MX5. MX5-flex takes the Flex Prime system out of HeadRush's own Flex Prime 5.2.0
updater and adds two small files from HeadRush's MX5 2.7 updater: the startup
instructions and the map of the MX5's hardware. It also makes a few small changes so it
fits the MX5, such as the control mapping and blocking in-app updates. The Flex Prime
app itself is not modified at all. Then it writes the result to the MX5's system drive.

**What makes this as safe as we could make it:**

- **The startup chip is never touched,** so update mode always works, even if an
  install goes wrong.
- **Only the system drive is ever written.** Your rigs and settings live on the other
  drive, so they're still there when you go back.
- **Going back writes HeadRush's original MX5 2.7 system back to the system drive,**
  taken straight from HeadRush's own updater. It's the same system every MX5 on 2.7 has.
- **Nothing is downloaded from us.** Everything is built on your own computer from
  HeadRush's official files, and checked against a known-good result before anything is
  written. The tool stops if your MX5 doesn't look exactly as expected.

### The details

**Same chip, two pedals.** The MX5 and the Flex Prime are built on the same
Rockchip RK3288 platform. HeadRush's firmware identifies each board by a hardware
code — the MX5 is HG04, the Flex Prime is HG12 — which mostly selects the matching
device tree. Because the silicon is the same, Flex Prime can run on the MX5 if it's
given the MX5's own boot pieces.

**What the install actually is.** It keeps the **MX5's own bootloader untouched**
(the golden safety rule), keeps the MX5's boot script and HG04 device tree, and
puts the Flex Prime system on top. Only the **rootfs** partition is ever written —
the tool physically cannot write any other partition.

**Built from your updaters.** MX5-flex opens each official updater, verifies it with
the updater's own checksums, and changes the Flex rootfs **in place** so every
file's ownership, permissions and attributes stay identical to HeadRush's image. On
top of that it makes only a short, enumerated list of changes (inject the MX5 boot
pieces; neutralise anything that could flash the controller or reformat your data;
fit the MX5's rootfs slot; isolate your data so a stock install doesn't collide;
swap the lock-screen logo and add the "unofficial firmware" notice to the release
notes).

**Proof before any write.** Before flashing, MX5-flex rebuilds a reference from
*your* two updaters and proves the image is the official Flex rootfs plus **only**
that enumerated list — nothing else added, removed or altered — and checks the
pedal's bootloader and power. If anything differs, it stops with a specific reason.

## What you need

- **First, run HeadRush's own MX5 2.7 Firmware Updater on your MX5, even if you think it's
  already on 2.7.** This puts your MX5 in the exact state MX5-flex was tested from. It keeps
  your rigs and settings. The install asks: "Did HeadRush's updater finish, and did your MX5
  start normally afterwards?" If the answer is no, get your MX5 working with HeadRush's
  updater first.
- A **Mac or Linux computer** (on Windows, use WSL2 — Ubuntu). A USB cable to the
  MX5. A guitar, to check the sound after.
- **Both official HeadRush updaters, the Mac `.zip` version of each:** the
  **MX5 2.7** updater and the **Flex Prime 5.2.0** updater, from
  [headrushfx.com/downloads](https://www.headrushfx.com/downloads). Use the Mac
  `.zip` whatever computer you're on. The tool only reads these files and never runs
  them, so the Mac version works on any computer.
- **Safari may unzip the downloads for you**, leaving
  `HeadRush MX5 2.7 Firmware Updater.app` (and the Flex Prime one) instead of the
  `.zip`. Either form works: drag in the `.zip` or the unzipped `.app`.
- The **Windows** updaters work too (the firmware inside is identical), but in the
  terminal tool they need **7-Zip** installed to open, so the Mac `.zip` is still the
  one to use there. `./setup.sh` installs 7-Zip if it can. The MX5 one downloads as
  `Win.exe.zip` and the Flex Prime one as `Win.exe`; both are accepted. Without
  7-Zip, MX5-flex will say "Use the Mac .zip versions instead".
- The **desktop installer app** (see the [install guide](docs/INSTALL.md)) accepts either version, Mac or
  Windows, with nothing extra to install: it carries its own 7-Zip.

MX5-flex ships **no HeadRush firmware** — you provide the two updaters and it
builds everything on your own computer. The toolkit runs on macOS and Linux (and on
Windows under WSL2); it has only been run against a real MX5 on a Mac.

## Set up (one step)

Download or clone this toolkit, then from its folder run:

```sh
./setup.sh
```

This installs the few tools MX5-flex needs (`e2fsprogs` and `fastboot`) using your
system's package manager — **Homebrew** on macOS, **apt/dnf/pacman/zypper** on
Linux — and checks Python 3 is present. It's safe to re-run. On a Mac, if Python 3
is missing, run `xcode-select --install` first.

## Install

One command does the whole thing. Nothing is written to your MX5 until you type
**FLASH**.

```sh
./mx5-flex
```

It walks you through four short steps:

1. **Your updaters** — drag in the two Mac `.zip` updaters, **in either order**. It
   recognises each one by reading it (not by its filename) and asks only for the one
   it still needs.
2. **Back up your sounds** — recommended. The tool can copy your rigs, presets and
   other files off the MX5 for you: type `backup`, open **USB Transfer** on the MX5,
   and it saves a copy to a dated folder on your computer (it only ever **reads** from
   the MX5 — it never changes anything on it). When it's done it asks you to eject the
   HeadRush drive and tap **Sync** on the MX5 before it goes on. Type `skip` to skip it.
3. **Building** — it builds your firmware and proves it. This takes a few minutes;
   you don't need to do anything.
4. **Install** — put the MX5 into update mode (hold footswitches **1 and 2** while
   you turn it on, **until you see the update screen**, then plug in USB), type
   **FLASH**, and it installs.

When it finishes, the MX5 restarts into Flex Prime.

**Your old MX5 rigs and presets won't show up in Flex Prime**, because it keeps its
files in a separate place on the MX5. They come back if you restore the original
firmware (below). This is why the backup step is worth doing: it keeps a copy on
your computer either way.

## Adding your own sounds

The MX5 has no Wi-Fi, so you add files from your computer with USB Transfer.

1. Connect the MX5 to your computer by USB and open **USB Transfer** on the MX5.
2. A drive called **HeadRush** appears on your computer.
3. Copy your files into the matching folder:

| What | Folder on the HeadRush drive | File type |
|---|---|---|
| NAM models | `Neural Amp Modeler/User` | `.nam` |
| Songs for the Practice Tool | `Practice Tool` | `.m4a` |
| Drum kits | `Drum Machine/Kits` | `.hrkit`, plus any pictures that came with it |
| Cab impulse responses | `Impulse Responses` | `.wav` |

4. **Eject** the HeadRush drive on your computer.
5. Tap **Sync** on the MX5. Don't unplug it or turn it off until it finishes.

**Good to know**

- All the files you add share 256 MB. A song is usually a few MB, but a drum kit
  can be much bigger.
- You can download free NAM models from TONE3000 on your computer. Both NAM A1 and
  A2 files work, although A2 has fewer limits.
- Each rig can use 1 A1 model, up to 2 A2 Full models, or up to 4 A2 Lite models.
- We've only tested `.m4a` songs. Other formats may work.
- Keep copies of your files on your computer.

## Found this on an MX5 you bought?

Your pedal is running unofficial firmware. To go back to the original, do the
[one-step setup](#set-up-one-step) on your computer, then follow the
[restore steps](#restore) below.

## Restore

To put the original HeadRush MX5 2.7 firmware back:

```sh
./mx5-flex restore
```

Give it the MX5 2.7 updater (Mac `.zip`), put the MX5 into update mode (footswitches
**1 and 2** while turning it on, **until you see the update screen**, then USB), and
type **FLASH**. It rebuilds the original firmware from your own updater and installs
it. Your rigs, presets and saved content are not erased, so they should be just as
you left them.

### Putting your backup back

If anything is missing after a restore, you can copy it back from the backup the
install step made:

1. Open **USB Transfer** on the MX5.
2. On your computer, open your backup folder (the install step told you its path,
   e.g. `~/MX5 Backup 2026-12-20`).
3. Copy the files back into the same folders on the HeadRush drive.
4. **Eject** the HeadRush drive and tap **Sync** on the MX5.

## Check first (optional)

If you want to know whether Flex Prime will see your MX5's screen, graphics, sound
and controls before installing for good, install the hardware test:

```sh
./mx5-flex diagnose
```

> Install Hardware Test: this temporarily replaces your MX5's firmware with a test
> system. For about 10 minutes your MX5 can't be used as a pedal and stays on its
> loading screen; that's expected. When the test finishes, you choose: go back to
> the original firmware (about a minute), or install Flex Prime if every part
> passed. Your rigs, presets and settings are not changed.

You confirm the write by typing **TEST**. The test tells you in plain words whether
each part is seen, and which main board your MX5 has (`board_name` az01, or the
revised az01b, read the way the MX5's own boot script reads it). On a Mac you may see
a few "disk not readable" pop-ups — click **Ignore**. Afterwards it offers to install
Flex Prime (if every part passed) or to restore the original, and `save` writes the
report and the log to one file you can share (your user name and any serial numbers
are removed). The report also says how much internal storage is free and how big Flex
Prime's USB drive will be, and it includes the log of your earlier Flex Prime starts,
so a start that hung can be seen afterwards.

The report arrives on a small read-only USB disk named `MX5REPORT`, which your
computer opens by itself, so no password is needed. If no report comes back within
five minutes, that is a result too: the MX5 didn't start the Flex Prime system far
enough to report, which points at the start-up core (kernel) or the hardware
description, not the app. The tool says so and takes you straight to restoring the
original. If the report disk did appear but the tool didn't recognise it, it says
that instead, and you can copy `REPORT.TXT` from the `MX5REPORT` drive yourself. In the desktop app this is the link **Install the hardware test** on the start
screen, below Upgrade and Revert.

## Will it work on my MX5?

Maybe — it has only been proven on one. MX5-flex pins the exact MX5 2.7 and Flex
Prime 5.2.0 versions, the bootloader profile, the power source and the partition
size, and **stops with a clear reason if your unit differs**. A mismatch means
*untested*, not *go ahead anyway*. [docs/PORTABILITY.md](docs/PORTABILITY.md) lists
every per-unit assumption.

**Free internal storage differs a lot between MX5s.** The original firmware keeps its
USB drive in a 2.6 GB file on the 3 GB internal storage. On many MX5s that whole file
is reserved, which leaves about 270 MB free; on others (an older factory image, for
example) much more. Flex Prime gets its own USB drive in what is left, never touching
the original one: up to 256 MB, smaller when space is tight (at least 48 MB). Only
below 144 MB free does Flex Prime not start, and then the MX5 says so on its screen.
The hardware test shows the numbers for your MX5 before you install.

## Advanced

MX5-flex is a wrapper around a lower-level toolkit. If you'd rather drive each step
yourself, the underlying commands still work — `python3 -m hrpatch wizard` for a
guided path, or `inspect` / `build-stage1` / `verify-stage1` / `flash-rootfs` for
the individual steps. See [docs/](docs/) for the detail: `PORTABILITY.md`,
`GATES.md`, `BACKUP.md`, `RECON.md`.

**Experimental: the Remote Editor over USB.** `./mx5-flex install --usb-net` adds a network over the
USB cable, so Flex's web editor can be opened without Wi-Fi. It works on the one MX5 it has been tried
on, with Linux. `--usb-internet` instead also lets the pedal reach the internet through the computer,
for TONE3000 and HeadRush Cloud in the editor. See [docs/USB-NETWORK.md](docs/USB-NETWORK.md) for how to
set up the computer and what has not been tried yet.

## See also

[lolgab/mods-for-legacy-headrush](https://github.com/lolgab/mods-for-legacy-headrush)
is a separate project that keeps the original MX5 firmware and adds NAM to it. We
used its public notes as a reference. No code is shared.

## Tests

Self-contained — no firmware, no network, no root:

```sh
python3 tests/test_roundtrip.py
```

## License

[GPL-3.0](LICENSE). Unofficial; not affiliated with or endorsed by inMusic or
HeadRush. "HeadRush", "MX5" and "Flex Prime" are trademarks of their owner and are
used here only to describe compatibility.
