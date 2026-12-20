# Upstream reference: lolgab/mods-for-legacy-headrush

This toolkit's goal is the **real Flex Prime system on the MX5** (the full hybrid), using
the community project **[lolgab/mods-for-legacy-headrush](https://github.com/lolgab/mods-for-legacy-headrush)**
as the *proven reference* for the mechanics — installer rebuilding on a Mac, root
/ eMMC access over USB, and recovery — not as the end product. lolgab's own
deliverable is stock MX5 2.7 firmware **plus a NAM hook** (an "Anxiety OD" NAM
mod and ported models); we are not shipping that. This page records where
hrpatch matches it, where it differs, and why, and prefers its hardware-proven
methods where the two overlap.

> Facts below are read from lolgab's README, `docs/RECOVERY.md`, and
> `mods/usb_console/README.md` (Dec 2026). Some low-level details (exact partition
> table, kernel config) are not published there and are marked unknown.

## Side-by-side

| Area | lolgab (proven on real MX5) | hrpatch (this toolkit) | Verdict |
|---|---|---|---|
| Build host | One universal macOS binary; no extra tools | Python-3 stdlib + Homebrew `e2fsprogs` | Both Mac-native, no device to build. Match. |
| Source handling | Downloads official updater, patches the **exact** 2.7 image matched by SHA-256; never redistributes | User supplies official installers; SHA-1 (MX5/FDT) + SHA-256 (Flex/AZ0x) verified, refuses on mismatch; never redistributes | Match on the safety contract. |
| What's changed | Small **byte-patch** of the stock image to add a NAM hook; keeps the MX5 OS | Transplants the **whole Flex rootfs** into an MX5 FDT container | Differ by goal (NAM-on-stock vs. full Flex OS). |
| Rootfs edits | In-place patch of the shipped image | **In-place** trim with `debugfs` + `resize2fs` (v3) — no rebuild | Match in philosophy: modify in place, don't rebuild. v3 adopted this after a review found a rebuild loses hardlinks/xattrs. |
| eMMC / root access | **USB serial root console** mod: configfs gadget `g3`, two CDC-ACM functions (`acm.usb0/1`), idProduct `0x5017`, bound to `ff580000.usb`; `/bin/sh` on `/dev/ttyGS0` | **Read-only mass-storage gadget**: configfs gadget, eMMC as `lun.0 ro=1`, imaged from the Mac with `dd` | Complementary. See "What we adopt". |
| Kernel gadget support | README states the kernel has `usb_f_acm` built in; stock modes `g1` (audio) and `g2` (USB drive = mass-storage) | Our backup uses the same configfs **mass_storage** function the stock `g2`/`setup-mass-storage.sh` uses | lolgab confirms the gadget functions are **built into the stock kernel** — our backup relies on an existing capability, not a module we'd have to add. |
| Recovery | Hold the **first two footswitches** at power-on → firmware-update mode → reflash the kept stock `Update.img` | Same footswitch combo + reflash stock rootfs, or official updater | Match. |
| Maskrom | Not used | Listed only as a last-resort insurance; the survey says **do not rely on it** | Match: footswitch recovery is the real safety net; never flash the bootloader. |
| Partition layout | Not published | **Confirmed** from the tested unit's eMMC image (2026-12-19): 7 partitions — uboot-spl (LBA 64), env (192), uboot (256), splash (1024), recoverysplash (9216), rootfs (17408–1041407 = **500 MiB**), data (1041408–7634910). U-Boot SPL/U-Boot 2016.05-inmusic, built Feb 2021. | **Confirmed.** The ~500 MiB rootfs matches the sibling-board survey. The build target is 448 MiB (`slim.BUILD_BLOCKS_1K`), keeping the full Flex content with ~52 MiB of slot headroom. |
| NAM | Real NAM/NAM-TWO pedals, `/NAM` folder, `nam-library-cli`; on MX5/Gigboard marked experimental, untested on hardware | We ship the full Flex userland (native NAM/TONE3000) | Differ by goal; our path gives native NAM rather than a hook. |

## What we adopt from lolgab (prefer proven over ours)

1. **Use the serial root console for interactive recon.** lolgab's USB-console mod
   is hardware-proven and gives a real root shell over `/dev/ttyGS0`. It is the
   right tool to **confirm the live partition table, rootfs slot size, U-Boot
   environment, and secure-boot status on the device** — the facts fastboot
   wouldn't give us (RECON.md). Our read-only mass-storage gadget is still the way
   to pull the bulk `dd` image, but the shell is better for inspection. (Note the
   console's own warning: anyone with USB access gets root — fine for a bench, not
   for a shipped unit.)
2. **Kernel already has the gadget functions.** We no longer need to assume; the
   stock kernel carries the mass-storage/ACM gadget functions (lolgab confirms
   `g2` = USB drive and `usb_f_acm`). Our backup gadget is a configuration of an
   existing capability.
3. **Recovery = footswitch + reflash stock; not maskrom.** Keep the unmodified
   stock updater as the restore path; never flash the bootloader.
4. **Match their FDT repack, don't reinvent it.** Where our `build_mx5_image`
   overlaps lolgab's patched-updater output, our emitted FDT should be
   byte-compatible with what the stock updater accepts. (To verify once we can
   diff against a lolgab-produced image.)

## Where we deliberately differ (and why)
- **Whole-rootfs transplant, not a byte-patch.** This toolkit targets the real Flex OS, so we
  replace the rootfs rather than patch the MX5 one. That is a bigger change and
  carries the extra gates below (boot hand-off, STM32, size).
- **Automated read-only image, not just a shell.** For an unattended, low-risk
  full backup we prefer a gadget that can only be read, so a slip can't write the
  eMMC. We use the shell for inspection, the gadget for the bulk image.

See `GATES.md` for the hard gates this larger goal adds.
