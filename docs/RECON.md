# Recon & full backup — the mandatory first step (no case opening)

Everything here is **firmware-level over USB**. You never open the unit, and
every step is revertible by reflashing stock through firmware-update mode.
Do this **before** building or flashing any hybrid. It answers the go/no-go
questions so we don't learn them by bricking.

## Prerequisites (macOS)
```sh
brew install android-platform-tools   # provides `fastboot`
```

## Step 0 — Back up user content (zero risk)
On the MX5: enter **USB Transfer** (Global Settings → ⋯ → USB Transfer). The unit
mounts as a disk on the Mac. Copy **everything** off — rigs, setlists, presets,
loops, IRs. Keep a second copy. (The stock MX5 has **no** `NAM` folder — that's a
Flex/Pedalboard thing; native NAM arrives with the hybrid.)

> Note the two different USB modes: **USB Transfer** (the content disk, above) vs
> **Firmware Update** (fastboot, below). They are separate menu actions.

## Step 1 — Zero-flash fastboot sweep (read-only) — DONE
Put the MX5 in firmware-update mode (Global Settings → ⋯ → Firmware Update), connect USB.
```sh
python3 -m hrpatch recon          # or: python3 -m hrpatch.recon
```
This runs only `getvar` queries (serial is masked in the printed/saved output).

> **Fastboot safety (exact allowlist).** Every fastboot command the toolkit runs
> passes through one choke point that is an **allowlist**, not a blocklist: only
> `devices`, `getvar <var>` (read-only), the single documented `oem <unlock>`,
> `flash rootfs <image>`, and `reboot` are permitted. Everything else is refused by
> construction — not just `format`/`erase`/`*-bootloader`, but also `-w`,
> `flashall`, `update`, `set_active`, `flash:raw`, `stage`, and `--force flash …`,
> which a verb blocklist would miss. Never type raw fastboot by hand.

On this unit it returned:

| var | value |
|---|---|
| `version-bootloader` | **0.4** |
| `power-source` | **ac** |
| `max-download-size` | **0x70000000** (1.75 GiB) |
| `sparse-image-support` | **yes** |
| `partition-type:rootfs` | **ext4** |
| `partition-type:data` | **ext4** |
| `product` / `secure` / `unlocked` / `partition-size:*` / `all` / `hw-revision` | **not implemented** (no response) |

**What this settles:**
- Only **rootfs** and **data** answer `partition-type`. So the flash path writes
  the **rootfs only** — `splash`/`recoverysplash` are **left alone** (they are
  not needed and not confirmed targetable here).
- `secure`/`unlocked` aren't exposed over fastboot, so the authoritative
  secure-boot check is **offline inspection of the full eMMC image** (Step 2),
  not a getvar.
- Partition **sizes** aren't exposed either — the on-disk **GPT in the full
  image** (Step 2) is the only authoritative layout.

## Step 2 — Recon rootfs backup (one safe flash) — IMPLEMENTED

The recon-rootfs backup is **built by the toolkit** (`hrpatch backup`) and is the
safety net for everything after it. See **BACKUP.md** for the full procedure.
In brief:

1. `python3 -m hrpatch backup "HeadRush MX5 2.7 Firmware Updater - Mac.zip" recon.img`
   builds the **stock** rootfs with a boot service added that exposes the
   internal eMMC to your Mac as a **read-only USB disk** (configfs mass-storage
   gadget, LUN forced `ro=1`). It is the stock rootfs + two files; the bootloader
   is never touched and the eMMC is never written.
2. Flash `recon.img` as the **rootfs only** (same sequence as the hybrid, below).
3. Boot with USB connected → a read-only disk appears on the Mac.
4. Image it from the Mac with `dd` + `shasum` (full device → captures the GPT and
   every partition, including the idbloader/u-boot/trust regions the official
   updater never touches).
5. Reflash stock to return to a clean MX5.

The full image is what lets you **inspect for secure-boot evidence offline** and
**record the real partition table** — the two things fastboot wouldn't tell us.

> **Status: unofficial, tested on one unit.** The read-only imaging has been run
> successfully on the one tested MX5. The eMMC LUN is forced read-only before the
> gadget is bound, so a failure exposes *nothing* and can write nothing.

## The revert path (verify it BEFORE anything else)
1. Firmware-update mode + flash the **stock** MX5 rootfs → restores the OS.
2. Hold the **first two footswitches** at power-on → recovery/update mode
   (bootloader-level; works regardless of the installed OS).
These are confirmed on real MX5 hardware by the community recovery notes.

## What recon decides
| Question | Answered by | Status |
|---|---|---|
| Which partitions can we flash? | Step 1 getvar | **rootfs only** (data is user content) |
| Bootloader version / power / download limit | Step 1 getvar | 0.4 / ac / 1.75 GiB — **done** |
| Real partition sizes & layout | Step 2 full image GPT | captured from the tested unit's eMMC image |
| Is MX5 boot secure / signed? | Step 2 full image (offline) | inspect offline — getvar didn't expose it |
| How does U-Boot find the kernel? | stock `/boot/boot.scr.uimg` + Step 2 | drives the hybrid boot hand-off |

## Insurance you acquire but hope never to use
An RK3288 USB **maskrom** recovery lead + a 3.3 V USB-serial adapter. Needed
only if the device ever refuses firmware-update mode **and** footswitch recovery
fails — a true brick. Our inviolable rule (never flash the bootloader) is what
keeps that scenario off the table.
