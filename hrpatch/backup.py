"""
Build a "recon rootfs": the STOCK MX5 rootfs, unchanged except for added files
that make the unit expose its own internal eMMC to the host Mac as a READ-ONLY
USB mass-storage disk at boot (configfs gadget, LUN forced ro=1 before the UDC is
bound). This is the safety net you flash (one low-risk flash) BEFORE any hybrid:
you then image the eMMC from the Mac with dd, so you hold a raw image of the
un-brick-critical partitions. The eMMC is never written on the device.

Why this is the low-risk option:
  * It really IS "stock + three files": we inject the files **in place** with
    debugfs into a copy of the stock rootfs image. We do NOT extract and rebuild
    the filesystem, so every existing inode, hard link, xattr and ext4 feature of
    the vendor's image is preserved byte-for-byte — nothing the MX5's older
    software might not support gets introduced.
  * No existing file is edited, nothing is trimmed, the bootloader is never touched.
  * Reverting is a normal stock reflash (or just re-run HeadRush's official updater).
  * The on-device script only READS the eMMC; it only WRITES to the USB drive.

Unofficial, tested on one unit: the read-only imaging flow has been run on the one
tested MX5. It is read-only (the eMMC LUN is forced ro=1 before the gadget is bound),
so a failure exposes nothing and can write nothing.

Mac/Linux-native: pure stdlib + e2fsprogs. Works as a non-root user.
"""
from __future__ import annotations
import os, re, tempfile, lzma, hashlib, shutil, subprocess
from . import hostos
from . import ipath
from . import installer, containers as C, slim, recon
from .tmpdirs import owned_work

ASSETS = os.path.join(os.path.dirname(__file__), "assets")

# files added to the stock image. (dest path in rootfs, asset filename, octal mode)
ADDED_FILES = [
    ("/usr/local/sbin/az01-backup.sh",          "az01-backup.sh",      0o755),
    ("/etc/systemd/system/az01-backup.service",  "az01-backup.service", 0o644),
]
ADDED_SYMLINK = ("/etc/systemd/system/multi-user.target.wants/az01-backup.service",
                 "../az01-backup.service")
MAYBE_DIRS = ["/usr/local", "/usr/local/sbin"]   # created only if missing

def _dbg(img, cmd):
    return subprocess.run(["debugfs", "-R", cmd, img], capture_output=True, text=True, env=hostos.c_env()).stdout

def _exists(img, path):
    out = _dbg(img, f'stat "{path}"')
    return "File not found" not in out and "stat:" not in out and out.strip() != ""

def _stat(img, path):
    """Return (uid, gid, full_mode) for a path, via debugfs ls -p of its parent."""
    parent = ipath.dirname(path) or "/"
    name = ipath.basename(path)
    for line in _dbg(img, f'ls -p "{parent}"').splitlines():
        f = line.split("/")
        if len(f) >= 7 and f[1].isdigit() and f[1] != "0" and f[5] == name:
            return (int(f[3]), int(f[4]), int(f[2], 8))
    raise RuntimeError(f"{path} not found in built image")

def _sha1_verify_fdt(fi):
    bad = [p.name for p in fi.payloads
           if p.hash_algo == "sha1" and hashlib.sha1(p.xz_data).hexdigest() != p.hash_value]
    if bad:
        raise ValueError(f"MX5 installer SHA-1 mismatch ({', '.join(bad)}); refusing to build")

@owned_work("hrstock-")
def stock_rootfs_sha256(mx5_installer: str, work=None):
    """(SHA-256, size) of the STOCK MX5 rootfs as carried in the official installer.
    This is the trust anchor for a stock restore: flash-rootfs matches the image you
    flash against this exact hash AND size, so an unpacked hybrid (whose rootfs
    differs) cannot pass."""
    slim._ensure_tools_path()
    mimg = installer.extract_update_img(mx5_installer, os.path.join(work, "mx5"))
    mfi = C.parse_fdt(open(mimg, "rb").read())
    _sha1_verify_fdt(mfi)                       # fail closed on a corrupt installer
    rootfs = next((p for p in mfi.payloads if p.name == "rootfs"), None)
    if rootfs is None:
        raise ValueError("installer has no rootfs payload")
    raw = rootfs.decompress()
    return hashlib.sha256(raw).hexdigest(), len(raw)

@owned_work("hrstock-")
def extract_stock_rootfs(mx5_installer: str, out_path: str, work=None):
    """Write the STOCK MX5 rootfs image carried in the official installer to
    `out_path` (the exact bytes a stock restore flashes). Returns (sha256, size).
    Fails closed on a corrupt installer (the installer's own SHA-1s are checked)."""
    slim._ensure_tools_path()
    mimg = installer.extract_update_img(mx5_installer, os.path.join(work, "mx5"))
    mfi = C.parse_fdt(open(mimg, "rb").read())
    _sha1_verify_fdt(mfi)                       # fail closed on a corrupt installer
    rootfs = next((p for p in mfi.payloads if p.name == "rootfs"), None)
    if rootfs is None:
        raise ValueError("installer has no rootfs payload")
    raw = rootfs.decompress()
    with open(out_path, "wb") as f:
        f.write(raw)
    return hashlib.sha256(raw).hexdigest(), len(raw)

def _dump_bytes(img, path) -> bytes:
    """Raw contents of a regular file inside an ext4 image (via debugfs dump)."""
    fd, tmp = tempfile.mkstemp(prefix="hrwalk-"); os.close(fd)
    try:
        subprocess.run(["debugfs", "-R", f'dump "{path}" {slim.dq(tmp)}', img], capture_output=True, text=True, env=hostos.c_env())
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        try: os.unlink(tmp)
        except OSError: pass


def _dump_sha256(img, path):
    """SHA-256 of a regular file's contents inside an ext4 image (via debugfs dump)."""
    fd, tmp = tempfile.mkstemp(prefix="hrwalk-"); os.close(fd)
    try:
        subprocess.run(["debugfs", "-R", f'dump "{path}" {slim.dq(tmp)}', img], capture_output=True, text=True, env=hostos.c_env())
        h = hashlib.sha256()
        with open(tmp, "rb") as f:
            for c in iter(lambda: f.read(1 << 20), b""):
                h.update(c)
        return h.hexdigest()
    finally:
        try: os.unlink(tmp)
        except OSError: pass

def _link_target(img, path):
    out = _dbg(img, f'stat "{path}"')
    m = re.search(r'Fast link dest:\s*"(.*?)"', out)
    if m:
        return m.group(1)
    # a long (slow) symlink stores its target in a data block, not inline — read it so a
    # redirected long symlink can't slip past the comparison (T-2).
    fd, tmp = tempfile.mkstemp(prefix="hrlink-"); os.close(fd)
    try:
        subprocess.run(["debugfs", "-R", f'dump "{path}" {slim.dq(tmp)}', img], capture_output=True, text=True, env=hostos.c_env())
        with open(tmp, "rb") as f:
            return "slow:" + f.read().decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        try: os.unlink(tmp)
        except OSError: pass

def _ea_list(img, path):
    """Normalised extended-attribute listing for a path (e.g. security.capability). A
    stripped, sorted string so it compares cleanly; empty when there are none."""
    out = _dbg(img, f'ea_list "{path}"')
    names = sorted(l.strip() for l in out.splitlines()
                   if l.strip() and not l.lower().startswith("extended attributes"))
    return "\n".join(names)

def _parse_ls_p(out):
    """Yield (full_from_this_block_needs_join...) — parse `ls -p` lines into
    (inode, mode, uid, gid, name). Skips the ./.. and inode-0 (deleted) entries and any
    debugfs prompt noise."""
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("debugfs:"):
            line = line[len("debugfs:"):].strip()
        f = line.split("/")
        if len(f) < 6 or not f[1].isdigit() or f[1] == "0":
            continue
        name = f[5]
        if name in ("", ".", ".."):
            continue
        yield int(f[1]), int(f[2], 8), int(f[3]), int(f[4]), name

def _debugfs_batch(img, verb, args):
    """Run `<verb> "<arg>"` for every arg in ONE debugfs process and split the output back out
    per arg. debugfs echoes each command to stdout as `debugfs: <verb> "<arg>"`, which is the only
    reliable per-command marker (its `echo` builtin prints nothing to stdout), so we key on that
    prompt line. Returns {arg: [output lines for that arg]}."""
    if not args:
        return {}
    script = "".join(f'{verb} "{a}"\n' for a in args) + "quit\n"
    out = slim.debugfs_script(img, script).stdout
    pat = re.compile(r'^debugfs:\s*' + re.escape(verb) + r'\s+"(.*)"\s*$')
    res, cur, buf = {}, None, []
    for line in out.splitlines():
        m = pat.match(line)
        if m:
            if cur is not None:
                res[cur] = buf
            cur = m.group(1); buf = []
        elif cur is not None:
            # drop a trailing `debugfs: quit` prompt or any other command echo
            if line.strip().startswith("debugfs:"):
                res[cur] = buf; cur = None; continue
            buf.append(line)
    if cur is not None:
        res[cur] = buf
    return res

def _batch_ls(img, dirs):
    """`ls -p` every directory in ONE debugfs process. Returns {dir: [(ino,mode,uid,gid,name)...]}."""
    return {d: list(_parse_ls_p("\n".join(lines)))
            for d, lines in _debugfs_batch(img, "ls -p", dirs).items()}

def _batch_ea(img, paths):
    """`ea_list` every path in ONE debugfs process. Returns {path: normalised-ea-string}."""
    def _norm(lines):
        names = sorted(l.strip() for l in lines
                       if l.strip() and not l.lower().startswith("extended attributes"))
        return "\n".join(names)
    return {p: _norm(lines) for p, lines in _debugfs_batch(img, "ea_list", paths).items()}

def _walk_ext4_fast(img):
    """Single-pass walk (v7.2): ONE `rdump` for content + symlink targets, ONE batched `ls -p`
    for the full entry set + mode/uid/gid, ONE batched `ea_list` for xattrs — a few debugfs
    processes instead of ~3 per file. Produces the SAME {path: entry} dict as _walk_ext4_slow."""
    work = tempfile.mkdtemp(prefix="hrwalk-")
    root = os.path.join(work, "r"); os.makedirs(root)
    try:
        # 1. whole-tree content + symlinks, one process
        subprocess.run(["debugfs", "-R", f"rdump / {slim.dq(root)}", img], capture_output=True, text=True, env=hostos.c_env())
        # the rdump tree gives the authoritative DIRECTORY list (dirs always extract)
        fs_dirs = ["/"]
        for dp, dns, _fn in os.walk(root):
            for dn in dns:
                full = os.path.join(dp, dn)
                if not os.path.islink(full):            # a symlink-to-dir is not a directory entry
                    rel = "/" + os.path.relpath(full, root)
                    fs_dirs.append(rel)
        # 2. every entry + mode/uid/gid, one process
        by_dir = _batch_ls(img, fs_dirs)
        entries, all_paths, files, links = {}, [], [], []
        for d, rows in by_dir.items():
            for _ino, mode, uid, gid, name in rows:
                full = ("/" + name) if d == "/" else (d.rstrip("/") + "/" + name)
                typ = {0o100000: "file", 0o040000: "dir", 0o120000: "link"}.get(mode & 0o170000, "other")
                entries[full] = {"type": typ, "mode": mode, "uid": uid, "gid": gid, "xattr": ""}
                all_paths.append(full)
                if typ == "file":
                    files.append(full)
                elif typ == "link":
                    links.append(full)
        # 3. xattrs for every path, one process
        ea = _batch_ea(img, all_paths)
        for p, v in ea.items():
            if p in entries:
                entries[p]["xattr"] = v
        # 4. content sha256 from the local rdump tree (fall back to per-file dump if missing)
        for p in files:
            local = os.path.join(root, p.lstrip("/"))
            if os.path.isfile(local) and not os.path.islink(local):
                h = hashlib.sha256()
                with open(local, "rb") as fh:
                    for c in iter(lambda: fh.read(1 << 20), b""):
                        h.update(c)
                entries[p]["sha256"] = h.hexdigest()
            else:
                entries[p]["sha256"] = _dump_sha256(img, p)
        # 5. symlink targets from the local tree. ext4 stores a target < 60 bytes inline ("fast
        #    link"); a 60+ byte target is "slow" (in a data block) — the per-file walk marks those
        #    "slow:<target>", so reproduce that prefix by length to stay byte-identical.
        for p in links:
            local = os.path.join(root, p.lstrip("/"))
            if os.path.islink(local):
                tgt = os.readlink(local)
                entries[p]["target"] = ("slow:" + tgt) if len(tgt) >= 60 else tgt
            else:
                entries[p]["target"] = _link_target(img, p)
        return entries
    finally:
        shutil.rmtree(work, ignore_errors=True)

def _walk_ext4_flat(img):
    """The walk for Windows: the SAME {path: entry} dict as the other two, without ever recreating
    the image's tree on this computer. `rdump` cannot be trusted there: Windows cannot hold a file
    name with a backslash (systemd's "media-az01\\x2dinternal.mount") or with : * ? " < > |, it
    folds upper and lower case together, and its links are not ext4 links — a file that could not
    be written out would simply be missing from BOTH sides of a comparison. So here the directory
    list comes from `ls` alone, level by level; every regular file is dumped by ONE debugfs process
    to a NUMBERED temp file (the image's names never become names on this computer); and link
    targets are read with `stat`. A few debugfs processes in all, like the fast walk."""
    entries, all_paths, files, links = {}, [], [], []
    level = ["/"]
    while level:                                         # 1. every entry + mode/uid/gid, per level
        by_dir = _batch_ls(img, level)
        nxt = []
        for d in level:
            for _ino, mode, uid, gid, name in by_dir.get(d, []):
                full = ("/" + name) if d == "/" else (d.rstrip("/") + "/" + name)
                typ = {0o100000: "file", 0o040000: "dir", 0o120000: "link"}.get(mode & 0o170000, "other")
                entries[full] = {"type": typ, "mode": mode, "uid": uid, "gid": gid, "xattr": ""}
                all_paths.append(full)
                if typ == "file":
                    files.append(full)
                elif typ == "link":
                    links.append(full)
                elif typ == "dir":
                    nxt.append(full)
        level = nxt
    for p, v in _batch_ea(img, all_paths).items():       # 2. xattrs, one process
        if p in entries:
            entries[p]["xattr"] = v
    work = tempfile.mkdtemp(prefix="hrwalk-")
    try:                                                 # 3. contents, one process, numbered files
        script = "".join(f'dump "{p}" {slim.dq(os.path.join(work, str(i)))}\n' for i, p in enumerate(files))
        if script:
            slim.debugfs_script(img, script + "quit\n")
        for i, p in enumerate(files):
            local = os.path.join(work, str(i))
            if os.path.isfile(local):
                h = hashlib.sha256()
                with open(local, "rb") as fh:
                    for c in iter(lambda: fh.read(1 << 20), b""):
                        h.update(c)
                entries[p]["sha256"] = h.hexdigest()
                os.unlink(local)
            else:
                entries[p]["sha256"] = _dump_sha256(img, p)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    stats = _debugfs_batch(img, "stat", links)           # 4. link targets, one process
    for p in links:
        m = re.search(r'Fast link dest:\s*"(.*?)"', "\n".join(stats.get(p, [])))
        entries[p]["target"] = m.group(1) if m else _link_target(img, p)
    return entries

def _walk_ext4_slow(img):
    """The original per-file walk (kept as a reference / fallback)."""
    entries = {}
    def ls(d):
        for line in _dbg(img, f'ls -p "{d}"').splitlines():
            f = line.split("/")
            if len(f) < 6 or not f[1].isdigit() or f[1] == "0":
                continue
            name = f[5]
            if name in ("", ".", ".."):
                continue
            full = ("/" + name) if d == "/" else (d.rstrip("/") + "/" + name)
            mode = int(f[2], 8); uid = int(f[3]); gid = int(f[4])
            typ = {0o100000: "file", 0o040000: "dir", 0o120000: "link"}.get(mode & 0o170000, "other")
            e = {"type": typ, "mode": mode, "uid": uid, "gid": gid,
                 "xattr": _ea_list(img, full)}       # compare xattrs/capabilities too (T-2)
            if typ == "file":
                e["sha256"] = _dump_sha256(img, full)
            elif typ == "link":
                e["target"] = _link_target(img, full)
            entries[full] = e
            if typ == "dir":
                ls(full)
    ls("/")
    return entries

def _walk_ext4(img):
    """{path: entry} for every entry in the image. entry = {type, mode, uid, gid} plus
    sha256 (regular files) or target (symlinks). Timestamps and inode NUMBERS are not
    captured — they legitimately differ between two builds; everything that defines the
    image's behaviour is. Uses the fast single-pass walk when `rdump` is usable, else the
    original per-file walk; set HRFLEX_WALK=slow to force the original."""
    import shutil as _sh
    how = os.environ.get("HRFLEX_WALK", "")
    if how == "slow" or not _sh.which("debugfs"):
        return _walk_ext4_slow(img)
    from . import hostos
    if how == "flat" or hostos.IS_WINDOWS:                # never put the image's tree on a Windows disk
        return _walk_ext4_flat(img)
    return _walk_ext4_fast(img)

@owned_work("hrmatch-")
def assert_backup_matches_stock(backup_img: str, mx5_installer: str, work=None):
    """Prove a recon/backup image is EXACTLY the pinned stock rootfs plus the known
    backup additions — not a hybrid wearing the backup files (the hole the author found: the
    asset-presence check alone didn't prove the REST is stock). Rebuilds the reference
    backup from the official installer (whose stock rootfs hash must be pinned) and
    compares the two images file-by-file: every path, type, mode, owner, extended
    attributes (e.g. file capabilities), symlink target and file-content SHA-256 must
    match. Timestamps and inode numbers are ignored (they differ between builds). Raises
    RuntimeError on ANY divergence. Requires e2fsprogs.
    NOTE: this reads every file, so on a full rootfs it is deliberately slow."""
    slim._ensure_tools_path()
    sha, _sz = stock_rootfs_sha256(mx5_installer, work=os.path.join(work, "stk"))
    if not recon.is_known_stock_rootfs(sha):
        raise RuntimeError(f"the installer's stock rootfs (sha256 {sha}) is NOT a known-good stock "
                           f"MX5 rootfs — refusing to use it as the comparison baseline.")
    ref_out = os.path.join(work, "ref-backup.img")
    build_recon_backup(mx5_installer, ref_out, work=os.path.join(work, "bld"))
    ref = _walk_ext4(ref_out + ".rootfs.img")
    got = _walk_ext4(backup_img)
    only_ref = sorted(set(ref) - set(got))
    only_got = sorted(set(got) - set(ref))
    if only_ref or only_got:
        raise RuntimeError(
            "the image is NOT stock + the backup additions — its file tree differs from a "
            "freshly built reference. "
            + (f"Missing (in stock, absent here): {only_ref[:8]}. " if only_ref else "")
            + (f"UNEXPECTED (not in stock+additions): {only_got[:8]}. " if only_got else "")
            + "A hybrid or a tampered image is refused.")
    diffs = sorted(p for p in ref if ref[p] != got[p])
    if diffs:
        raise RuntimeError(f"the image differs from stock + the backup additions at {diffs[:8]} "
                           f"(content or metadata mismatch) — a hybrid or tampered image is refused.")

@owned_work("hrbackup-")
def build_recon_backup(mx5_installer: str, out_img: str, work=None):
    slim._ensure_tools_path()      # prepend Homebrew e2fsprogs keg (keg-only on macOS)
    for t in ("debugfs", "e2fsck"):
        if not shutil.which(t):
            raise RuntimeError(f"{t} not found — on macOS: brew install e2fsprogs")

    # 1. stock MX5 rootfs, written out unchanged
    mimg = installer.extract_update_img(mx5_installer, os.path.join(work, "mx5"))
    mfi = C.parse_fdt(open(mimg, "rb").read())
    _sha1_verify_fdt(mfi)
    rootfs = next((p for p in mfi.payloads if p.name == "rootfs"), None)
    if rootfs is None:
        raise ValueError("MX5 installer has no rootfs payload")
    recon_img = os.path.join(work, "recon-rootfs.img")
    with open(recon_img, "wb") as f:
        f.write(rootfs.decompress())

    # refuse to clobber anything that already exists in the stock image
    for dst, _a, _m in ADDED_FILES:
        if _exists(recon_img, dst):
            raise RuntimeError(f"refusing to overwrite existing {dst} in stock rootfs")
    if _exists(recon_img, ADDED_SYMLINK[0]):
        raise RuntimeError(f"refusing to overwrite existing {ADDED_SYMLINK[0]}")

    # 2. inject in place with debugfs (additions only; existing inodes untouched)
    script = []
    # the symlink's parent (…/multi-user.target.wants) may not exist in a stock
    # image that has nothing enabled there — create it (and the other maybe-dirs)
    # if missing so the enable symlink lands instead of failing.
    lrel, ltarget = ADDED_SYMLINK
    for d in MAYBE_DIRS + [ipath.dirname(lrel)]:
        if not _exists(recon_img, d):
            script.append(f'mkdir {d}')              # debugfs mkdir -> root:0 0755
    for dst, asset, mode in ADDED_FILES:
        src = os.path.join(ASSETS, asset)
        script.append(f'write {slim.dq(src)} {dst}')          # debugfs write -> root:0, mode 0644
        script.append(f'sif {dst} mode 0{0o100000 | mode:o}')
        script.append(f'sif {dst} uid 0')
        script.append(f'sif {dst} gid 0')
    script.append(f'symlink {lrel} {ltarget}')       # debugfs symlink -> root:0
    p = slim.debugfs_script(recon_img, "\n".join(script) + "\nquit\n", write=True)
    blob = p.stdout + "\n" + p.stderr
    bad = [l for l in blob.splitlines()
           if any(s in l for s in ("not found", "ext2_lookup", "Invalid", "couldn't",
                                    "File exists", "No space", "No such", "Bad "))]
    if bad:
        raise RuntimeError("debugfs injection reported errors:\n" + "\n".join(bad[:20]))

    # 3. fail-closed fsck (features are unchanged from stock, so this must be clean)
    r = subprocess.run(["e2fsck", "-fy", recon_img], capture_output=True, text=True, env=hostos.c_env())
    if r.returncode != 0:
        raise RuntimeError(f"e2fsck not clean (rc={r.returncode}):\n{r.stdout[-400:]}")

    # 4. verify our additions are present + root:0 with the right modes
    for dst, _a, mode in ADDED_FILES:
        uid, gid, m = _stat(recon_img, dst)
        if (uid, gid, m) != (0, 0, 0o100000 | mode):
            raise RuntimeError(f"injected file wrong owner/mode: {dst} -> {(uid, gid, oct(m))}")
    luid, lgid, lm = _stat(recon_img, lrel)
    if (luid, lgid, lm & 0o170000) != (0, 0, 0o120000):
        raise RuntimeError(f"injected symlink wrong owner/type: {lrel} -> {(luid, lgid, oct(lm))}")

    raw = open(recon_img, "rb").read()

    # 5. xz + wrap in an MX5-format Update.img — ROOTFS ONLY. Recon showed the MX5
    #    only answers partition-type for rootfs/data; splash/recoverysplash aren't
    #    flashable targets and must be left alone, so we include only the rootfs
    #    payload. A flash of this image therefore writes rootfs and nothing else.
    xz = lzma.compress(raw, preset=6)
    payloads = [C.Payload(name="rootfs", description="Root filesystem", compression="xz", xz_data=xz)]
    dev = mfi.root_props.get("inmusic,devices")
    img = C.build_mx5_image(mfi.compatible or "inmusic,hg04",
                            dev.hex() if dev else "0763301a", payloads,
                            description=(mfi.root_props.get("description", b"HG04 upgrade image")
                                         .rstrip(b"\x00").decode()))
    with open(out_img, "wb") as f:
        f.write(img)

    # persist the RAW recon rootfs + a sidecar (flash_ready=True): this is the exact
    # image flash-rootfs may write, and its SHA-256 is the reference verify-image and
    # flash-rootfs match against. (It is stock + 3 added files — the low-risk flash.)
    rootfs_out = out_img + ".rootfs.img"
    with open(rootfs_out, "wb") as f:
        f.write(raw)
    recon.write_flash_sidecar(rootfs_out, kind="recon-backup-rootfs", flash_ready=True)

    return {
        "out": out_img,
        "rootfs_img": rootfs_out,
        "rootfs_sha256": recon.sha256_file(rootfs_out), "rootfs_size": len(raw),
        "added": [d for d, _a, _m in ADDED_FILES] + [lrel],
        "recon_raw_mib": len(raw) / 2**20, "xz_mib": len(xz) / 2**20,
        "update_img_mib": len(img) / 2**20,
        "flash_ready": False,
        "caveats": [
            "UNOFFICIAL, tested on one unit: the boot-time USB-gadget setup (configfs, UDC "
            "binding, read-only LUN) follows the stock setup-mass-storage.sh and has been "
            "run successfully on the one tested MX5; it is read-only, so a failure exposes nothing.",
            "Running this is ONE low-risk flash (stock rootfs + 3 added files, "
            "injected in place so ext4 features/inode size are unchanged). Revert by "
            "reflashing stock / re-running HeadRush's official updater.",
            "On boot it exposes the whole internal eMMC to the Mac as a READ-ONLY "
            "USB disk (ro=1, enforced). You image + verify it on the Mac; nothing "
            "writes the eMMC. The full-disk image also carries the partition table "
            "and the bootloader area for secure-boot inspection.",
            "Flash ROOTFS ONLY (this image contains only a rootfs payload). Leave "
            "splash/recoverysplash alone.",
        ],
    }
