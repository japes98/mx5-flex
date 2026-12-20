# Safety checks

This is what keeps a mistake recoverable. The tool is built so that the only thing
it can ever write to the pedal is the **rootfs**, and so that it refuses to write
anything it has not proven. These checks are enforced in code, not left to the user.

## The golden rule — the bootloader is never written
Every flash is **rootfs only**. The MX5's own bootloader, boot script and HG04
device tree stay in place, so the unit always boots far enough to re-enter
firmware-update mode. The Flex `Update.img` carries its own signed bootloader; the
toolkit only ever extracts and ships the **rootfs** PART from it, never the BOOT
section.

## Fastboot is an allow-list, not a block-list
Every fastboot command the toolkit runs passes through one choke point that permits
**only**: `devices`, read-only `getvar <var>`, the single documented inMusic `oem`
unlock, `flash rootfs <image>`, and `reboot`. Everything else is refused by
construction — not just `format`/`erase`/`*-bootloader`, but also `-w`, `flashall`,
`update`, `set_active`, `flash:raw`, `stage`, and `--force flash …`. Never type raw
fastboot by hand.

## Nothing flashes until it is proven
`flash-rootfs` validates before it unlocks: exactly one device, bootloader **0.4**,
power **ac** (refuses battery), and an image that is a clean ext4 of the expected
size whose SHA-256 matches a **trusted reference** — the `flash_ready` sidecar from
`hrpatch backup`, or a Stage 1 image proven by the flash gate, or the stock rootfs
derived from a `--stock` installer. A hand-typed hash is not accepted, so an unpacked
hybrid cannot self-certify. It then asks you to type **`FLASH`**. It stops at the
first failed step and **never reboots after a failed write**.

## The flash gate — Stage 1 images
Before a Stage 1 image can be flashed, the toolkit rebuilds a reference from **your
own** Flex and MX5 installers and proves the candidate is the **official Flex rootfs
plus only the enumerated changes** — nothing added, removed or altered — by comparing
the whole file tree and hardlink structure. The ext4 feature set is made to match the
stock MX5 image (the one extra feature, `metadata_csum_seed`, is stripped) and
`e2fsck` must be clean. Builds are not byte-reproducible (ext4 writes metadata
non-deterministically), so the invariant that is pinned and proven is the **file
tree**, not a single checksum. `verify-stage1` runs this gate and writes a local
receipt; `flash-rootfs` re-proves unless the receipt still matches the exact image,
both installers and the toolkit code.

## Build-time neutralisation (so the running system can't brick itself)
The build:
- **refuses to build if any controller-firmware blob (`*.rbin`) is present** and
  leaves `firmware.json` byte-identical, so the control surface is never reflashed
  (the Flex 5.2.0 image ships no `*.rbin`); the DFU-enter SysEx line and the
  `production-test-app`/`test-app-launcher` are removed as extra layers;
- **stubs the on-device system updater** (`az01-update`, the only binary that imports
  the bootloader-write path) and `az01-image` to no-ops, so the Firmware Update screen
  cannot write anything;
- **stubs `az01-data-mkfs`**, so first boot cannot reformat or encrypt the data
  partition;
- **drops `touch-fw-update`'s enable link** (the MX5 touch chip is a different part
  it cannot flash anyway);
- isolates the data partition under a `/hybrid` folder so your files and a stock
  install don't collide.
The Flex web editor (`az0x-webserver`) is **kept**; by its imports it uses only the
open/verify/inspect functions, not the write path. Masking it is available opt-in
(`neutralize(disable_services=["az0x-webserver"])`).

## Portability pins
The toolkit pins the stock MX5 2.7 and Flex 5.2.0 rootfs hashes, the bootloader
profile, the power source and the rootfs slot size, and **refuses with a specific
reason** if your unit differs. See [PORTABILITY.md](PORTABILITY.md).

## Recovery (verified on hardware)
Holding **footswitches 1 + 2 at power-on enters update mode** on stock MX5 2.7 —
confirmed on the tested unit. This is the way back for everything here: reflash the
stock rootfs (rootfs only, rebuilt from your installer). Stock update images carry no
bootloader; maskrom is **not** demonstrated on these boards, so don't rely on it.

## What has and hasn't been proven on hardware
The hybrid **boots and runs** on the one tested MX5 (confirmed 2026-12-20), and the
read-only imaging/backup mode has been run on it too. The current **448 MiB** build
grew from the 300 MiB image that first booted, and the boot path reads the filesystem
rather than a fixed size, so it is expected to boot the same way — but the 448 MiB
image has **not yet been separately confirmed on the device**. Everything is still
**unofficial and proven on exactly one unit**.

## ext4 baseline note (hybrid vs. backup)
Two different images, two correct baselines:
- **Backup** = the stock **MX5** rootfs (128-byte inodes, no `metadata_csum_seed`),
  preserved byte-for-byte by in-place injection.
- **Hybrid** = the **Flex** rootfs (256-byte inodes). The in-place trim preserves the
  Flex source's layout exactly (rebuilding to the MX5 128-inode baseline would lose
  hardlinks and file capabilities), while the feature set is matched to stock as
  above. This is correct for running the Flex OS under the Flex kernel.
