# Portability — what is tied to the one tested unit, and the fastboot unlock string

This toolkit has been proven on **one** HeadRush MX5. This document lists every
value that is pinned or confirmed from that unit, says whether it is actually
unit-specific or model/version-wide, and — crucially — what the toolkit does when
**your** unit does not match. The design rule is: **a mismatch means "untested",
so refuse and stop, never guess.**

## The fastboot unlock string

The flasher sends exactly one `oem` command: the vendor's fastboot unlock string.
**That string is not stored anywhere in this repository.** The only thing pinned in
the source is its SHA-256:

```
hrpatch/recon.py:  KNOWN_OEM_UNLOCK_SHA256 = "f10b2ec4…52e8121c"
```

At flash time the toolkit reads the string from **your own MX5 installer** (the one
you already pass with `--stock`), verifies it against that hash, and only then allows
the single unlock step. The fastboot allow-list refuses **all** `oem` commands until a
code has been loaded and verified, so nothing can be sent to the device if the code is
missing, ambiguous, or does not match the pin.

### It *is* in the installer — read it from there

An earlier version of this document said the string could not be read from the
installer. That was wrong: the earlier search only looked inside the **firmware image**
(`Update.img`), not the **updater executable** that ships alongside it. The string is
in plaintext in the updater binary:

- **macOS `.zip`** — in the app bundle's updater Mach-O,
  `…​.app/Contents/MacOS/Firmware Updater`.
- **Windows `.exe`** — **confirmed present** too. The `.exe` is a 7-Zip self-extracting
  archive; a raw byte-grep of the outer `.exe` finds nothing, but after expanding it
  (`7z x`) the inner `FirmwareUpdater.exe` contains exactly one copy of the string. The
  toolkit does this expansion itself (`installer.extract_installer_files`), so either
  installer works. (Expanding the Windows `.exe` needs `7z`; the macOS `.zip` needs
  nothing extra — see the README note on which installer to use on Linux.)

How the loader works (`recon.load_oem_unlock`):

- scans every extracted file for the strict token shape
  `inmusic-unlock-magic-` + 16 hex chars;
- requires **exactly one** distinct value — zero ⇒ "not found", two or more ⇒
  "ambiguous", both refused;
- verifies that value's SHA-256 against the pin above — a mismatch is refused;
- runs **before any flash prompt on every flash path** (raw-backup restore, stock
  restore, diagnostic, and live), so a bad or missing installer fails before anything
  reaches the device;
- the string is **masked** (`<oem-unlock>`) in all output, logs, and error messages, so
  it never appears on screen or in a transcript.

It is a **model-wide vendor value** (the same for these units), not anything specific to
the tested unit.

**Not from a third-party project.** The string is recovered only from inMusic's own
official installer, as above. It is **not** in
`lolgab/mods-for-legacy-headrush` — that project reflashes the official updater and does
not need the fastboot unlock, so it does not carry this string. (This repo still credits
lolgab elsewhere for the broader legacy-HeadRush groundwork, just not for this value.)

## Per-unit / per-version pinned values

| Value | Where | Confirmed from | Really unit-specific? | If your unit differs |
|---|---|---|---|---|
| Stock MX5 rootfs SHA-256 `cdaf43d6…d944bc` | `recon.KNOWN_STOCK_ROOTFS_SHA256` | the official **MX5 2.7** installer | No — tied to firmware **version 2.7**, same for every 2.7 unit | `--stock` **refuses**: "not a known-good stock MX5 rootfs". Register a new hash only after you have independently verified an official release (`register_known_stock_rootfs`). |
| Flex rootfs SHA-256 `4190eafb…bafa7` | Stage 1 build/gate | the official **Flex 5.2.0** installer | No — tied to Flex **version 5.2.0** | The flash gate **refuses** a Flex rootfs whose hash does not match. |
| Rootfs slot size `524288000` (500 MiB) | `recon.CONFIRMED_ROOTFS_SLOT_BYTES` | one unit's eMMC image | Expected model-wide (matches the sibling-board survey); used **only as a fallback** | The device is asked first; the fallback is used only when it does not report a size, and an image larger than the slot is **refused**. |
| Bootloader version `0.4` | `recon.flash_rootfs(require_bootloader=…)` | the tested unit | Likely model/version-wide | **Refuses**: "bootloader is `X`, expected `0.4` (the MX5 recon profile). Wrong/updated…". |
| Power source `ac` (mains) | `recon.flash_rootfs(require_power=…)` | universal safety rule | Not unit-specific | **Refuses** to flash on battery (brick risk). |
| MX5 device tree `rk3288-az05-hg04.dtb` | Stage 1 build | HG04 = the MX5 hardware id | Model-wide; **lifted from your own MX5 rootfs** at build time | n/a — it comes from your installer, not from the tested unit. |
| Data `PARTUUID 931ad49d-…b60e` | `hybrid.DATA_PARTUUID` | present **inside the Flex rootfs** itself | Model-wide (baked into the vendor image) | n/a — it is read from the rootfs, not from the tested unit's disk. |
| `max-download-size 0x70000000` | read live over fastboot | the device | read at run time | an image larger than the device's own max is **refused**. |

### Nothing is keyed to the unit's identity

No serial number, MAC, or other unit-unique identity is pinned anywhere. The
device serial is read-only and is **redacted** in the recon report so the report is
safe to share. The only two values confirmed from a single physical unit are the
**slot size** (used only as a fallback, and consistent with the sibling-board
survey) and the **bootloader version** (`0.4`), and both lead to a clear refusal if
they do not match.

### Net effect for another owner

A different MX5 is accepted **only** when its stock firmware is 2.7, its Flex
installer is 5.2.0, its bootloader is `0.4`, it is on mains, and the rootfs image
fits the slot. Any other combination stops with a specific message naming what did
not match — by design, so an untested unit is never flashed on a guess.
