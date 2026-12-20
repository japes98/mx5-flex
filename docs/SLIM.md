# Fitting the Flex OS into the MX5's rootfs slot (no repartitioning)

The Flex 5.2.0 root filesystem is about **374 MiB**. The MX5's rootfs slot is
**confirmed 500 MiB** (524288000 bytes, LBA 17408..1041407 — from the real eMMC
image of the tested unit, 2026-12-19). The build target is **448 MiB**
(`slim.BUILD_BLOCKS_1K = 458752`), which keeps the full Flex content with ~52 MiB of
slot headroom.

## What is removed (and what is kept)
Only the factory **test/dev** binaries and the **man/doc** pages are trimmed:

| Path | ~MiB | Why it's safe to drop |
|---|---:|---|
| `usr/bin/production-test-app`, `test-app-launcher` | ~7 | factory test tooling, not used in normal play (also the only other `midifirmup` callers — removing them is a controller-safety layer too) |
| `usr/share/man`, `usr/share/doc` | ~2 | offline manual pages |

Everything a player touches is **kept**: the cab impulse responses, the web editor,
the drum machine **and its factory kit**, the Practice Tool content, the Guitar Organ
`OrganContent` (its absence crashed factory rigs 43/50/66), and the CJK UI font. A
fail-closed `MUST_KEEP` guard refuses the trim if any of those would be deleted.

> An earlier, tighter **300 MiB** build (through v7.1.x) also dropped the drum kit,
> Practice Tool and CJK font. On the tested unit that broke real features — the Guitar
> Organ rigs crashed and the drum player was silent — so the target was raised to 448
> MiB and that content restored. This is why the trim list is now so short.

## How it's done — in place, never a rebuild
This is automated by `python3 -m hrpatch build-stage1 …`; the steps below are what
`slim.trim_in_place` does, all as a **normal (non-root) user**:
```sh
brew install e2fsprogs            # debugfs, e2fsck, resize2fs, dumpe2fs (Linux: apt/dnf/… )
```
**Why in place.** A from-scratch rebuild (`debugfs rdump` a tree, then `mke2fs -d`) as
a non-root user silently loses things the Flex OS needs: it collapses **hardlinks**
into separate inodes, drops **xattrs / file capabilities** (`security.capability`),
and stamps your UID on every file. The trim sidesteps all of it by never rebuilding —
the trim keeps the **Flex source's** ext4 layout (its 256-byte inodes, hardlinks and
xattrs). Note this is the trim step only: a later build step then **strips** the one
extra feature `metadata_csum_seed` (via `tune2fs`) so the **finished hybrid's** feature
set matches the stock MX5 image the on-board U-Boot expects — so the shipped hybrid does
**not** keep `metadata_csum_seed` (see the ext4 baseline note in [GATES.md](GATES.md)):

1. Sanity-read the source (`slim.capture_metadata`): assert no device/special nodes
   and no case-colliding names, and get the file tree.
2. **Copy** the vendor rootfs image. Ownership, modes, setuid bits, hardlinks,
   xattrs, ext4 features, inode size and label are already correct.
3. **Delete** the trimmed paths with `debugfs rm`/`rmdir` (deepest-first). Any
   debugfs error is fatal.
4. `e2fsck -fy` (corrections after raw deletes are expected; rc ≥ 2 is fatal).
5. `resize2fs` to the target (458752 1K-blocks = 448 MiB; slot is 500 MiB).
   `resize2fs -P`'s estimate is conservative, so if it exceeds the slot the resize is
   **forced** (`-f`) — but only with the post-checks below enforced. A forced resize
   that actually overflows fails in resize2fs itself.
6. `e2fsck -fy` again — this pass **must be clean (rc 0)**.
7. Verify the trimmed paths are gone, **no other file was lost** in the resize, and
   the feature set + inode size are unchanged from the Flex source.

The regression test `test_slim_trim_in_place_preserves_fidelity` proves a hardlink
and a `security.capability` xattr survive the trim; `test_slim_keeps_must_keep_content`
proves the kept content is never deleted. This is the same in-place technique the
recon backup uses (`hrpatch/backup.py`), and it matches lolgab's modify-in-place
approach (see [UPSTREAM.md](UPSTREAM.md)).

## Want more room?
The slot is **500 MiB**, so the full untrimmed Flex rootfs (~490 MiB) would fit
without repartitioning. The 448 MiB target keeps all the bundled content with ~52 MiB
of headroom; going to the full ~490 MiB is possible but unnecessary. You can also load
extra drum kits / IRs at runtime over USB Transfer (the MX5 is a USB peripheral, so
content goes on the way any other user content does).

## Reverting
Reverting is a stock reflash — `python3 -m hrpatch wizard --revert`, or `flash-rootfs`
with `--stock` (see the README and [BACKUP.md](BACKUP.md)). The optional full-device
image is built by `hrpatch backup` and described in BACKUP.md / RECON.md.
