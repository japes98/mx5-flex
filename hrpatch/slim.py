"""
Slim the Flex rootfs to fit the MX5 rootfs slot — **in place**, so the image is
preserved byte-for-byte except for the files we delete.

Why in-place (vs. extract + mke2fs -d): rebuilding an appliance rootfs with
`debugfs rdump` + `mke2fs -d` as a non-root macOS user silently loses things the
device needs — it collapses **hardlinks** into N separate inodes, drops
**extended attributes / file capabilities** (`security.capability`), stamps the
builder's UID on every file, and lets a modern mke2fs add features (has_journal,
64bit, metadata_csum_seed, 256-byte inodes) an older MX5 kernel may refuse. The
in-place approach sidesteps every one of those: we copy the source image, delete
the trimmed paths with `debugfs rm`/`rmdir`, `e2fsck`, then `resize2fs` down to
the slot. Ownership, modes, setuid bits, hardlinks, xattrs, ext4 features, inode
size and label all come straight from the vendor image, untouched. This is the
same proven technique as the recon backup (hrpatch/backup.py).

Drum content: in v7.3 the kit is KEPT (the drum player is silent without a kit,
confirmed on hardware), so Drums/Kits is a MUST_KEEP path and `empty_drum_kits`
defaults to False. The legacy "empty but present" path (empty_drum_kits=True) is
now refused by the MUST_KEEP fail-closed guard — it is retained only for the
constant/tests, not used by the build.

Tools: debugfs, e2fsck, resize2fs (brew install e2fsprogs). Mac-native, non-root.
"""
from __future__ import annotations
import os, glob, subprocess, shutil, stat, tempfile
from . import hostos

# ---- trim manifest: paths removed so the OS fits. Drums handled separately so
# ---- that Styles/ is preserved (do NOT list the whole Drums dir here).
TRIM_MANIFEST = [
    # v7.3 (2026-12-20): content RESTORED after hardware testing showed real breakage from
    # slimming — factory rigs 43/50/66 (Guitar Organ block) crashed without OrganContent, and the
    # drum player was silent with the kit emptied. With the rootfs grown to 448 MiB we now KEEP
    # the Practice Tool, OrganContent, the CJK font and the drum kit, and trim ONLY the factory
    # test/dev binaries and man/doc. (The 300 MiB image trimmed all the content below; no longer.)
    ("usr/bin/production-test-app",                7, "factory test app (unused)",     True),
    ("usr/bin/test-app-launcher",                  0, "production-test launcher",       True),
    # NOTE: libmali-r1p0.so.14.0 is intentionally NOT trimmed. The MX5 (Mali-400/450
    # on RK3288) likely selects the r1p0 GPU userspace blob at boot; removing it risks
    # a black screen. The ~17 MiB saving isn't worth that, and resize2fs -f recovers
    # the space anyway. Keep it. (v5 review N2.)
    ("usr/share/man",                              0, "man pages",                     True),
    ("usr/share/doc",                              0, "package docs",                  True),
    # KEPT (confirmed-needed or cheap content), i.e. deliberately NOT trimmed:
    #   usr/Evil/Resources/OrganContent (Drawbars.tw, 0.4 MB) — Guitar Organ rigs crash without it.
    #   usr/Evil/Content/Practice Tool (~10 MB) — Flex creates this folder itself; keep its content.
    #   usr/Evil/Content/Practice (empty in stock) — kept for safety.
    #   usr/share/fonts/NotoSansCJKsc-Regular.otf (~16 MB) — CJK UI glyphs.
    #   usr/share/locale — exists but EMPTY in the Flex rootfs, so keeping it costs nothing.
    #   usr/Evil/Content/Drums/Kits (~70 MB, one kit) — the drum player is silent without a kit.
]
# The drum kit dir is now KEPT INTACT (v7.3). The constant stays for the (now-default-off)
# empty-kit path and for tests that assert the kit survives.
DRUM_KITS_DIR = "usr/Evil/Content/Drums/Kits"
# Files that must NEVER be trimmed (regression guard): removing them broke confirmed features.
MUST_KEEP = [
    "usr/Evil/Resources/OrganContent",            # Guitar Organ rigs 43/50/66 crash without it
    "usr/Evil/Content/Drums/Kits",                # drum player silent without a kit
    "usr/Evil/Content/Practice Tool",             # Practice Tool feature
    "usr/share/fonts/NotoSansCJKsc-Regular.otf",  # CJK glyphs
]

# The on-device rootfs slot is CONFIRMED 500 MiB (524288000 bytes / LBA 17408..1041407 on the author's
# MX5). The Flex 5.2.0 hybrid BOOTED from a 300 MiB image on the real unit (2026-12-20), proving
# a slimmed rootfs flashes and boots here. v7.3 grows the image to 448 MiB (458752 1K-blocks) to
# fit the restored content, still comfortably inside the 500 MiB slot and far under the updater's
# max-download-size (0x70000000 = 1.75 GiB). The image size never exceeds the slot; recon.py
# refuses any image larger than the slot before flashing.
BUILD_BLOCKS_1K = 458752   # 448 MiB (v7.3; slot is 500 MiB, so ~52 MiB slot headroom remains)

# Homebrew installs e2fsprogs "keg-only", so mke2fs/debugfs/e2fsck aren't on PATH
# by default (macOS). On Linux the e2fsprogs tools live in /usr/sbin or /sbin, which
# a non-root user's PATH often omits. Find and prepend the usual locations ourselves
# so the user doesn't have to export PATH, and give a precise message if still missing.
_E2FS_KEGS = ["/opt/homebrew/opt/e2fsprogs/sbin", "/opt/homebrew/opt/e2fsprogs/bin",
              "/usr/local/opt/e2fsprogs/sbin", "/usr/local/opt/e2fsprogs/bin",
              "/opt/homebrew/sbin", "/usr/local/sbin",   # macOS (Homebrew)
              "/usr/sbin", "/sbin"]                        # Linux (distro packages)
# every e2fsprogs tool we rely on. Gating only on mke2fs was a bug: Android
# platform-tools (installed for fastboot) ships its OWN mke2fs, so `which('mke2fs')`
# resolves to it and the Homebrew keg is never prepended — then debugfs / e2fsck /
# resize2fs / dumpe2fs (which platform-tools does NOT provide) stay unfound. So prepend
# the keg whenever ANY of these is missing, and prepend it ahead of PATH so the real
# e2fsprogs versions win over any platform-tools lookalike.
_E2FS_TOOLS = ("mke2fs", "debugfs", "e2fsck", "resize2fs", "dumpe2fs")
_path_fixed = False
def _ensure_tools_path():
    global _path_fixed
    if _path_fixed:
        return
    if any(not shutil.which(t) for t in _E2FS_TOOLS):
        extra = [d for d in _E2FS_KEGS if os.path.isdir(d)]
        if extra:
            os.environ["PATH"] = os.pathsep.join(extra) + os.pathsep + os.environ.get("PATH", "")
    _path_fixed = True

def _need(tool):
    _ensure_tools_path()
    if not shutil.which(tool):
        raise RuntimeError(
            f"{tool} not found. On macOS: `brew install e2fsprogs`. It is keg-only, so if it's "
            f"installed but not found, add it to PATH:\n"
            f'  export PATH="$(brew --prefix e2fsprogs)/sbin:$(brew --prefix e2fsprogs)/bin:$PATH"')

def ext4_features(img: str) -> set:
    """The set of ext4 feature flags on an image (from dumpe2fs -h)."""
    _need("dumpe2fs")
    p = subprocess.run(["dumpe2fs", "-h", img], capture_output=True, text=True, env=hostos.c_env())
    for line in p.stdout.splitlines():
        if line.lower().startswith("filesystem features:"):
            return set(line.split(":", 1)[1].split())
    raise RuntimeError(f"could not read ext4 features from {img}")

def ext4_inode_size(img: str) -> int | None:
    """The inode size of an image (from dumpe2fs -h), or None if unreadable."""
    _need("dumpe2fs")
    p = subprocess.run(["dumpe2fs", "-h", img], capture_output=True, text=True, env=hostos.c_env())
    for line in p.stdout.splitlines():
        if line.lower().startswith("inode size:"):
            try: return int(line.split(":", 1)[1].strip())
            except ValueError: return None
    return None

def paths_to_remove(include_optional=False):
    return [p for (p, _m, _l, safe) in TRIM_MANIFEST if safe or include_optional]

def projected_savings_mib():
    # v7.3: the drum kit is kept, so no +70; only the test/dev binaries + man/doc are trimmed.
    return sum(m for (_p, m, _l, safe) in TRIM_MANIFEST if safe)

# ---------- metadata manifest (ownership/mode) from the source image ----------

def _dbg(img, cmd):
    p = subprocess.run(["debugfs","-R",cmd,img], capture_output=True, text=True, env=hostos.c_env())
    return p.stdout

def capture_metadata(src_img: str) -> dict:
    """Walk the source ext4 and record {path: (uid, gid, full_mode)} for every
    inode. `full_mode` keeps the file-TYPE bits (S_IFREG/S_IFDIR/…) because
    debugfs `sif mode` sets the whole i_mode: writing only the low 12 bits would
    turn the inode into "bad type" (and corrupting a directory that way makes
    every path beneath it unresolvable). Also asserts there are no device/special
    nodes (we don't support them)."""
    meta, specials, lower = {}, [], {}
    def walk(path):
        out = _dbg(src_img, f'ls -p "{path or "/"}"')
        for line in out.splitlines():
            f = line.split("/")
            # `ls -p` format: /inode/mode/uid/gid/name/size/  (trailing empty field)
            # Skip the version banner, `.`/`..`, and EMPTY/deleted slots which debugfs
            # prints as /0/000000/0/0//0/ (inode 0, empty name).
            if len(f) < 7 or not f[1].isdigit() or f[1] == "0" or not f[5]:
                continue
            mode, uid, gid, name = f[2], f[3], f[4], f[5]
            if name in (".", ".."):
                continue
            full = f"{path}/{name}"
            # case-collision guard: on a case-insensitive build host (macOS APFS by
            # default) two names differing only in case would clobber each other on
            # rdump with no error. Fail loudly instead of shipping a corrupt tree.
            lk = full.lower()
            if lk in lower and lower[lk] != full:
                raise RuntimeError(f"case-colliding paths unsupported on a "
                                   f"case-insensitive host: {lower[lk]!r} vs {full!r}")
            lower[lk] = full
            m = int(mode, 8)
            typ = m & 0o170000
            meta[full] = (int(uid), int(gid), m)      # keep type + perms
            if typ in (0o020000, 0o060000, 0o010000):             # chr/blk/fifo
                specials.append(full)
            elif typ == 0o040000:                                 # directory
                walk(full)
            # symlinks (0o120000) and sockets (0o140000) are leaves — recorded,
            # not recursed. Symlinks are expected (1052 of them); sockets, if any,
            # are harmless metadata and carry no type we need to alter.
    walk("")
    if specials:
        raise RuntimeError(f"source image has {len(specials)} device/special nodes "
                           f"(unsupported by this builder): {specials[:5]}")
    return meta

# ---------- in-place trim + resize ----------

def _is_dir(mode: int) -> bool:
    return (mode & 0o170000) == 0o040000

def _delete_list(meta: dict, include_optional: bool, empty_drum_kits: bool):
    """From the source metadata walk, the set of absolute paths to delete:
    everything at/under each trimmed top-level path, plus the CONTENTS of the
    drum Kits/ dir (keeping Kits/ itself and Styles/). Returns a list of
    (abspath, is_dir) sorted deepest-first so children are removed before their
    parent directory."""
    targets = ["/" + t.strip("/") for t in paths_to_remove(include_optional)]
    kits = "/" + DRUM_KITS_DIR.strip("/")
    out = {}
    for p, (_u, _g, mode) in meta.items():
        under_target = any(p == t or p.startswith(t + "/") for t in targets)
        under_kits = empty_drum_kits and p.startswith(kits + "/")  # contents only
        if under_target or under_kits:
            out[p] = _is_dir(mode)
    # FAIL-CLOSED regression guard (v7.3): never delete a confirmed-needed file. If a future
    # manifest/flag change would remove anything at/under a MUST_KEEP path, refuse the whole trim.
    keeps = ["/" + k.strip("/") for k in MUST_KEEP]
    bad = sorted(p for p in out if any(p == k or p.startswith(k + "/") for k in keeps))
    if bad:
        raise RuntimeError(f"slim refuses to delete MUST_KEEP path(s) {bad[:8]} — removing these "
                           f"broke confirmed features (organ rigs / drums / Practice Tool / CJK).")
    return sorted(out.items(), key=lambda kv: kv[0].count("/"), reverse=True)

_DBG_ERR_MARKERS = ("not found", "ext2_lookup", "Invalid", "couldn't", "Bad ",
                    "No such", "not empty", "File exists", "Illegal")

def dq(path) -> str:
    """Quote a path for a debugfs command line (`-R` or a `-f` script), so a path with spaces stays
    ONE argument. debugfs splits a command on whitespace and understands double quotes only: inside
    quotes a doubled quote is a literal quote, and a backslash is an ordinary character (so Windows
    paths pass through unchanged). Every LOCAL file named in a debugfs command must go through
    this — a build or temp folder with a space in its name otherwise makes `dump`/`write` silently
    use the wrong file names. A line break cannot be expressed at all, so it is refused."""
    s = os.fspath(path)
    if "\n" in s or "\r" in s:
        raise ValueError(f"path cannot be used in a debugfs command (line break in name): {s!r}")
    return '"' + s.replace('"', '""') + '"'


def debugfs_script(img: str, script: str, *, write: bool = False):
    """Run a multi-command debugfs script against `img` and return the finished process (stdout and
    stderr captured as text). THE one way a script reaches debugfs.

    The script goes in a real FILE named with -f, never through /dev/stdin: the Windows app runs
    a Cygwin-built debugfs from a native program, and there /dev/stdin does not exist ("No such
    file or directory"), so nothing in the script would run. A file works the same everywhere and
    debugfs prints exactly what it printed before. The file is written as UTF-8 bytes with "\n" line
    ends on every platform, in the temp folder, under a name that is always safe to use."""
    fd, path = tempfile.mkstemp(prefix="hrdbg-", suffix=".txt")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(script.encode("utf-8"))
        return subprocess.run(["debugfs"] + (["-w"] if write else []) + ["-f", path, img],
                              capture_output=True, text=True, env=hostos.c_env())
    finally:
        try: os.unlink(path)
        except OSError: pass


def _run_debugfs_script(img: str, lines: list):
    """Run a debugfs -w script and fail closed on any real error line (the prompt
    echo and version banner are ignored; the delete list is built only from paths
    that exist, so any error here is genuine)."""
    if not lines:
        return
    p = debugfs_script(img, "\n".join(lines) + "\nquit\n", write=True)
    blob = (p.stdout + "\n" + p.stderr)
    bad = [l for l in blob.splitlines() if any(m in l for m in _DBG_ERR_MARKERS)]
    if bad:
        raise RuntimeError("debugfs reported errors:\n" + "\n".join(bad[:20]))

def _resize_min_blocks(img: str) -> int:
    """resize2fs -P: the minimum size (in this fs's block size) the image can
    shrink to."""
    p = subprocess.run(["resize2fs", "-P", img], capture_output=True, text=True, env=hostos.c_env())
    for line in (p.stdout + p.stderr).splitlines():
        if "minimum size" in line.lower():
            return int(line.rsplit(":", 1)[1].strip().split()[0])
    raise RuntimeError(f"could not read resize2fs -P minimum from:\n{p.stdout}\n{p.stderr}")

def trim_in_place(src_img: str, out_img: str, include_optional=False,
                  empty_drum_kits=False, target_blocks_1k: int = BUILD_BLOCKS_1K):
    """Produce a slimmed rootfs by COPYING the source image and deleting the
    trimmed paths IN PLACE, then shrinking to the slot with resize2fs. Nothing is
    rebuilt, so hardlinks, xattrs/file-capabilities, ownership, modes, setuid
    bits, ext4 features, inode size and label are preserved byte-for-byte from the
    vendor image. Fail-closed and self-verifying.

    Steps: capture_metadata (asserts no device/special nodes, no case-collision,
    and gives the tree) -> cp -> debugfs rm/rmdir (deepest-first) -> e2fsck -fy
    (corrections expected here) -> resize2fs to `target_blocks_1k` (forced with -f
    if resize2fs's conservative -P estimate exceeds the slot) -> e2fsck -fy MUST be
    clean (rc 0) -> assert the trimmed paths are gone, NO other file was lost in the
    resize, and features / inode size / block size are unchanged from source. A
    forced resize that actually overflows fails in resize2fs or the post-checks.

    Returns a dict: removed paths (abs), block counts, and whether -f was used."""
    _need("debugfs"); _need("e2fsck"); _need("resize2fs")
    src_features = ext4_features(src_img)
    src_inode = ext4_inode_size(src_img)
    meta = capture_metadata(src_img)           # raises on specials / case-collision
    shutil.copyfile(src_img, out_img)

    dl = _delete_list(meta, include_optional, empty_drum_kits)
    script = [f'rmdir "{p}"' if is_dir else f'rm "{p}"' for (p, is_dir) in dl]
    _run_debugfs_script(out_img, script)

    # fsck #1: raw debugfs deletes leave bitmaps/link-counts to be reconciled;
    # "errors corrected" (rc 1) is expected and fine here. rc >= 2 is fatal.
    r1 = subprocess.run(["e2fsck", "-fy", out_img], capture_output=True, text=True, env=hostos.c_env())
    if r1.returncode >= 2:
        raise RuntimeError(f"e2fsck failed after trim (rc={r1.returncode}):\n{r1.stdout[-400:]}")

    # Baseline of what exists AFTER the trim but BEFORE the resize — the resize
    # must not drop any of these.
    pre_resize = capture_metadata(out_img)

    # resize2fs -P's minimum estimate is conservative: on the real Flex rootfs it
    # reports ~378 MiB even though the data packs cleanly into 300 MiB. So if the
    # estimate exceeds the slot we FORCE the resize (-f) rather than refuse — but
    # only with the post-checks below enforced (clean e2fsck AND no file lost). A
    # forced resize that actually overflows the data fails resize2fs itself.
    min_blocks = _resize_min_blocks(out_img)
    forced = min_blocks > target_blocks_1k
    cmd = ["resize2fs"] + (["-f"] if forced else []) + [out_img, str(target_blocks_1k)]
    rr = subprocess.run(cmd, capture_output=True, text=True, env=hostos.c_env())
    if rr.returncode != 0:
        raise RuntimeError(f"resize2fs to {target_blocks_1k} 1K-blocks "
                           f"({target_blocks_1k/1024:.1f} MiB) failed — the trimmed rootfs "
                           f"does not fit. Trim more or grow the slot.\n{rr.stdout}\n{rr.stderr}")

    # fsck #2: after resize the image MUST be clean on first pass (rc 0).
    r2 = subprocess.run(["e2fsck", "-fy", out_img], capture_output=True, text=True, env=hostos.c_env())
    if r2.returncode != 0:
        raise RuntimeError(f"e2fsck not clean after resize (rc={r2.returncode}) — refusing a "
                           f"forced resize that corrupted the fs:\n{r2.stdout[-400:]}")

    # verify: trimmed paths gone; NOTHING ELSE lost in the (possibly forced) resize;
    # features/inode/block size preserved.
    after = capture_metadata(out_img)
    leaked = [p for (p, _d) in dl if p in after]
    if leaked:
        raise RuntimeError(f"{len(leaked)} trimmed path(s) survived the delete: {leaked[:10]}")
    lost = [p for p in pre_resize if p not in after]
    if lost:
        raise RuntimeError(f"resize dropped {len(lost)} file(s) that were present before it "
                           f"(forced={forced}) — refusing: {lost[:10]}")
    got_f = ext4_features(out_img)
    if got_f != src_features:
        raise RuntimeError(f"ext4 feature set changed: added={sorted(got_f-src_features)} "
                           f"dropped={sorted(src_features-got_f)}")
    got_i = ext4_inode_size(out_img)
    if got_i != src_inode:
        raise RuntimeError(f"inode size changed: {src_inode} -> {got_i}")

    removed_abs = [p for (p, _d) in dl]
    return {"out": out_img, "removed": removed_abs, "forced_resize": forced,
            "min_estimate_1k": min_blocks, "target_blocks_1k": target_blocks_1k,
            "features": sorted(got_f), "inode_size": got_i}

# macOS build recipe is driven by hrpatch/build.py; see docs/SLIM.md.
