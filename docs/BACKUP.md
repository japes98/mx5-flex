# The recon-rootfs backup (the safety net)

This builds a **recon rootfs**: HeadRush's **stock** MX5 rootfs, unchanged except
for a small boot service that exposes the unit's internal eMMC to your Mac as a
**read-only USB disk**. You flash it once (one low-risk, rootfs-only flash), boot
it, image the eMMC from your Mac with `dd`, verify the image, then reflash stock.
Nothing on the unit is ever written.

> **Status: unofficial, tested on one unit.** The on-device read-only imaging has
> been run successfully on the one tested MX5. It is read-only — the eMMC LUN is
> forced `ro=1` before the gadget is bound — so a failure exposes *nothing* and can
> write nothing.

## Why it's the low-risk option
- Stock rootfs + two files (in-place `debugfs` injection), so every ext4 feature,
  inode size (128) and xattr of the stock image is preserved byte-for-byte. The
  **bootloader is never touched**.
- The eMMC LUN(s) are forced **read-only** (`ro=1`) and that is re-checked before
  the USB device controller is bound, so the Mac physically cannot write the eMMC.
- The hardware-boot areas (`mmcblkNboot0/boot1`, where the Rockchip loader lives,
  separate from the main disk) are exposed as **extra read-only LUNs** when
  present, so a "full" backup really is full. If they can't be exposed the log
  says so.

## Build it (macOS, non-root)
```sh
python3 -m hrpatch backup "HeadRush MX5 2.7 Firmware Updater - Mac.zip" recon.img
```
Prints an `*** UNOFFICIAL — tested on one unit ***` banner. Injects (root:0): the gadget script
`/usr/local/sbin/az01-backup.sh`, the oneshot unit
`/etc/systemd/system/az01-backup.service` (runs `Before=evil.service`,
`Conflicts=evil.service`), and its enable symlink. Output is **rootfs-only**.

Alongside `recon.img` the build also writes the **raw rootfs** you actually flash,
`recon.img.rootfs.img`, and a sidecar `recon.img.rootfs.img.hrflash.json` recording
its SHA-256, size, and `flash_ready: true`. `flash-rootfs` reads that sidecar so it
can validate the exact bytes and refuse anything else.

## Flash the recon rootfs (the one safe flash)
1. **Back up your content first** over USB Transfer (Global Settings → ⋯ → USB
   Transfer): rigs, setlists, presets, loops, IRs. (The MX5 has **no** `NAM`
   folder — that's a Flex/Pedalboard thing.)
2. Flash the raw rootfs the build produced — **rootfs only**, through the guarded
   tool so nothing else can be written:
   ```sh
   # MX5 in Firmware Update mode (Global Settings → ⋯ → Firmware Update), USB connected
   python3 -m hrpatch flash-rootfs recon.img.rootfs.img \
           --stock "HeadRush MX5 2.7 Firmware Updater - Mac.zip"
   ```
   **`--stock` is required for a backup flash** (since v5.4): the tool rebuilds the
   reference backup from the official installer and proves the image you're flashing is
   the pinned stock rootfs **plus only** the backup additions, file-by-file — so a
   tampered or hybrid image can't be flashed through the backup path. Pass the same
   official MX5 installer you'd use to restore.
   Before it unlocks anything, `flash-rootfs` **validates**: exactly one device,
   bootloader **0.4**, power **ac** (refuses battery), the image is a clean ext4 of
   the expected size whose **SHA-256 matches the sidecar**, and it fits the slot and
   download buffer. It will **refuse the hybrid** (its sidecar says `flash_ready:
   false`). Then it asks you to type **`FLASH`** to proceed. It runs only: read-only
   preflight → the one documented inMusic unlock → `flash rootfs` → `reboot`. It
   **stops at the first failed step and never reboots after a failed flash** (so you
   can retry in update mode), and it cannot erase or flash any other partition.

## Image it from your Mac
Reboot with the unit connected by USB. On success a **new read-only disk** appears
on the Mac. Check whether the data partition was paused: the disk's media name
(shown by `diskutil list` / Finder) is **"MX5 RO backup"** in the good case, or
**"MX5 RO DATA-LIVE"** if the data partition couldn't be unmounted (only its region of
the image may be inconsistent; rootfs + boot regions are still fine). macOS shows only
the 16-character SCSI *product* field, which is why the name reads "MX5 RO backup"
rather than the full "HeadRush MX5 …"; the 8-character vendor prefix ("HeadRush") is
not shown by `diskutil`. The longer, unabridged USB product string
("HeadRush MX5 (read-only backup, …)") says the same — see it with `system_profiler
SPUSBDataType`. Also **count the disks that appear**: the main eMMC, plus up to two
small boot-area disks (`boot0`/`boot1`) if present — a boot area that couldn't be
exposed is only logged on the unit, so a missing small disk means one was dropped.
If macOS pops up a dialog, click **Ignore** or **Eject** — **never Initialize**
(Initialize would try to write the disk; the gadget is read-only so it would fail,
but don't invite it).

Take **two** independent reads — the second lets the verifier confirm the loader/
bootloader areas are stable (a zero-filled or flaky region is caught by comparing
them), which a single read cannot:
```sh
diskutil list                      # find the newly-attached read-only external
diskutil info /dev/diskN           # note "Disk Size" in bytes — you need it to verify
diskutil unmountDisk /dev/diskN    # clean read; stays read-only regardless
sudo dd if=/dev/rdiskN of=mx5-emmc-full.img  bs=4m
sudo dd if=/dev/rdiskN of=mx5-emmc-full2.img bs=4m   # second read
```
Then **verify the image is whole** (a short `dd` leaves a file whose plain shasum
still looks valid, so checksum alone proves nothing). The rootfs reference is
**required**:
```sh
python3 -m hrpatch verify-image mx5-emmc-full.img <disk-size-bytes> \
        recon.img.rootfs.img --compare mx5-emmc-full2.img
```
This checks: size == disk size; **both** GPT copies present, CRC-valid and
cross-referenced (including the backup partition-array CRC); every partition fits;
**no non-data partition is all-zero** (a zeroed bootloader/loader partition FAILS);
the rootfs partition matches `recon.img.rootfs.img`; and — via `--compare` —
everything **outside the data partition** is byte-identical between the two reads.
It prints `RESULT: PASSED`/`FAILED` and exits non-zero on FAILED. If FAILED,
re-image — do not trust the backup.

Also image each extra read-only disk macOS shows (the `boot0/boot1` LUNs). They have
no GPT, so verify them in **boot-area mode** (size + a second-read stability check):
```sh
sudo dd if=/dev/rdiskM of=mx5-boot0.img  bs=4m
sudo dd if=/dev/rdiskM of=mx5-boot0b.img bs=4m
python3 -m hrpatch verify-image --boot-area mx5-boot0.img <boot0-size-bytes> \
        --compare mx5-boot0b.img
```
On a real MX5 the bootloader lives on the **main eMMC**, so `boot0`/`boot1` (4 MiB
each) read back **entirely zero** — confirmed on the one tested unit. That is expected: boot-area
mode reports an all-zero area as an **EMPTY/UNUSED warning, not a failure** (a short or
partial read still fails). The un-brick-critical loader is captured in the main disk
image, not here.

## Getting back / exit route
**With the recon rootfs (or any non-stock image) flashed, the HeadRush app never
starts, so there is no on-screen way out.** The way back is the hardware recovery
combo:

> **Hold footswitches 1 and 2 while powering on** → update mode. *(Verified on
> stock MX5 2.7 on the one tested unit.)*

Then reflash **stock** (rootfs only). `flash-rootfs` only accepts a *trusted*
reference — the recon rootfs's `flash_ready` sidecar, or the stock rootfs taken
from the official installer via `--stock`. For a stock restore, unpack the stock
rootfs and point `--stock` at the same installer, so the tool derives the stock
hash itself and matches it (a hand-typed hash is not accepted, so an unpacked
hybrid can't self-certify):
```sh
python3 -m hrpatch unpack "HeadRush MX5 2.7 Firmware Updater - Mac.zip" ./stock
python3 -m hrpatch flash-rootfs ./stock/rootfs.img --stock "HeadRush MX5 2.7 Firmware Updater - Mac.zip"
```
…or just run HeadRush's official Mac updater (same effect, and it restores
splash/recoverysplash too). Keep that stock updater handy before you start.

## Restore individual partitions (last resort)
The full-device image is your insurance for the partitions the official updater
doesn't touch. Restoring one from it is the **one** operation here that *writes*
the eMMC, so do it only with a verified image and deliberate offsets (the image's
GPT gives sizes/offsets). Writing a wrong offset is exactly the risk this backup
exists to insure against — ask before doing it.
