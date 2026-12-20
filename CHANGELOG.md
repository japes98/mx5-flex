# Changelog

Unofficial. Tested on one HeadRush MX5. Nothing is flashed, pushed or published by
the toolkit — you do those steps yourself.

## v7.5
- **The fastboot unlock code is no longer stored in this repo.** Only its SHA-256 is
  pinned. At flash time the code is read from your own MX5 installer (the one you pass
  with `--stock`), verified against the pin, and masked in all output. The fastboot
  allow-list refuses every `oem` command until a verified code is loaded, and the load
  runs before the FLASH prompt on every flash path, so a missing/ambiguous/mismatched
  code is refused before anything reaches the device. Flashing now requires `--stock`.
  New test `test_oem_unlock_from_installer` (found / missing / ambiguous / wrong-hash /
  masked / oem-refused-when-unloaded); `PORTABILITY.md` rewritten.
- **The code is in the installer** — in the updater executable (macOS `Firmware Updater`
  Mach-O; Windows `FirmwareUpdater.exe` inside the SFX `.exe`, confirmed). It is **not**
  in `lolgab/mods-for-legacy-headrush`.
- **Wizard safety.** "Did the diagnostic pass?" now defaults to No (Enter no longer
  means pass). The diagnostic and raw-backup steps list disks before, wait for you, then
  show only the **new** disk(s). First-boot/diagnostic text now says to let the unit
  restart on its own (the tool already reboots) and power-cycle only if it doesn't.
- **Docs.** `SLIM.md` corrected — the finished hybrid does **not** keep
  `metadata_csum_seed` (it is stripped). README known-limits add long sessions, USB audio
  and Bluetooth as untested, and clarify that drums/a practice song did play on the tested
  unit via USB Transfer (300 MiB image); only the 448 MiB built-in copies are unconfirmed.
  `BACKUP.md` wording neutralised. `.gitignore` also ignores `*.img.json` sidecars.

## v7.4 — public release candidate
- **Wizard accepts real-world paths.** Installer and folder prompts now take a file
  dragged into Terminal (backslash-escaped spaces), quoted paths and `~` paths, and
  re-ask on a bad path instead of exiting. New test: `test_wizard_path_parsing`.
- **Wizard revert is checked.** After the optional raw backup, the wizard prompts you
  back into update mode, flashes stock, checks the return code and stops on failure.
- **Clear diagnostic pass/fail.** After the diagnostic flash the wizard explains that
  the Flex screen is deliberately held and gives the exact pass signs (read-only USB
  disks appear; the probe shows `/dev/mali0`, `/dev/fb0`, the HG04 sound card and the
  "HG04 Control Surface MIDI 1" port — the `card=yes seq=yes` line), allows a few
  minutes for the 120 s probe wait, and tells macOS users to click Ignore/Eject,
  never Initialize.
- **Custom logo.** The `--logo-png` flag is removed (the flash gate could not account
  for an arbitrary runtime PNG). To use your own art, replace
  `hrpatch/assets/mx5-flex-logo.png` and build with `--logo`; that goes through the
  gate unchanged.
- **Docs refreshed for the current state.** Rewrote `GATES.md` as a short description
  of the live safety checks; rewrote `SLIM.md` for the 448 MiB build (only test/dev
  and man/doc trimmed — drum kit, Practice Tool, Guitar Organ data and CJK font are
  kept); removed the stale `INSTALL.md`; corrected the in-app-update note (the updater
  is stubbed to a no-op, it does not install a HeadRush image); removed the claim that
  a full raw backup can be written back (it cannot — it is forensic insurance); the
  read-only imaging mode is now described as run on the one tested unit.
- **Repo hygiene.** `push-to-github.sh` description updated; `.gitignore` adds `*.m4a`
  and makes built images, `stock-rootfs.img`, caches, receipts and raw backups
  un-committable. Keeps pushing to a **private** repo by default.
- **Not claimed:** that the 448 MiB image boots on hardware. The hybrid boots and
  runs on the tested unit from the earlier build; the 448 MiB image is the next thing
  to confirm on the device.
- Image contents, the flash gate and the permitted fastboot commands are **unchanged**
  from v7.3. All tests pass with zero skips.

## Earlier history (summary)
- **v7.3** — final 448 MiB build: restored the drum kit, Practice Tool song, Guitar
  Organ data and CJK font that the earlier 300 MiB trim had dropped; added the guided
  wizard, backup/revert to stock 2.7, one-step `setup.sh` + `preflight`, macOS+Linux
  (WSL2 documented), the ASCII banner and the opt-in boot logo. Renamed public-facing
  to **mx5-flex**.
- **v7.0–v7.2** — Stage 1 slim-Flex hybrid builder (diagnostic + live images), the
  USB free-space start gate, 256 MiB `usb.img` cap, the read-only diagnostic first
  boot, and the `verify-stage1` local receipt + faster ext4 walk. **The hybrid first
  booted and ran on the MX5 during this series (2026-12-20).**
- **v3–v6** — in-place `debugfs`/`resize2fs` trim (preserves hardlinks, xattrs,
  features, inode size); the read-only eMMC backup gadget and `verify-image`; the
  fastboot allow-list and the hardened, return-code-aware `flash-rootfs`; controller-
  flash and data-mkfs neutralisation; Stage 0 boot-test images.
- **v1–v2** — installer unpack/repack, FDT handling, SHA-verified carve of both
  official installers.
