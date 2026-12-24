"""
Self-contained tests — no external firmware, no network, no root required.

Everything the FDT/AZ0x/installer tests need is synthesized in memory, so this
runs on a clean checkout on any machine (including a non-root macOS user). The
slim ownership-restore test needs e2fsprogs (mke2fs/debugfs/e2fsck); when those
aren't on PATH it SKIPS rather than fails, so `python3 tests/test_roundtrip.py`
is always green on a bare box and fully exercised where the tools exist.

Run:  python3 tests/test_roundtrip.py
"""
import sys, os, hashlib, lzma, struct, shutil, tempfile, io
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from hrpatch import containers as C, installer as I
from hrpatch.slim import dq as _dq          # quote local paths in debugfs commands (folders with spaces)

# Scratch folders of single tests are removed when the run ends, whatever happened in between:
# nothing may be left in the system's temp folder (desktop/ci/smoke.py checks that folder too).
_SCRATCH = []
def _remove_scratch():
    import gc
    gc.collect()                                           # a log file still held open (Windows)
    for p in _SCRATCH:
        shutil.rmtree(p, ignore_errors=True)
        try:
            if os.path.isfile(p): os.unlink(p)
        except OSError:
            pass
__import__("atexit").register(_remove_scratch)

def _scratch(prefix):
    d = tempfile.mkdtemp(prefix=prefix)
    _SCRATCH.append(d)
    return d


def _xz(b): return lzma.compress(b, preset=1)


# ---------------------------------------------------------------------------- fixtures, portably
# The fixtures are small root filesystems made from a folder on this computer. Windows cannot hold
# everything an MX5 filesystem holds: no file name with a backslash (systemd's
# "media-az01\x2dinternal.mount"), no ext4 symbolic links, and text files get "\r\n". So on Windows
# (or anywhere with HRTEST_FIXTURES=portable, which is how this route is tested on Linux) those
# pieces never touch the disk: they are remembered here and put straight into the image by debugfs,
# and the rest of the folder is copied in by debugfs too instead of `mke2fs -d`. The engine itself
# never uses `mke2fs -d`. On macOS and Linux nothing changes: real files, real links, `mke2fs -d`.
from hrpatch import slim as _slim
FX_PORTABLE = os.name == "nt" or os.environ.get("HRTEST_FIXTURES") == "portable"
_FX_LATER = []          # (folder on this computer, name inside it, "file"|"link", bytes|target)
_MKFS = ["mke2fs", "-q", "-F", "-t", "ext4", "-b", "1024", "-I", "128",
         "-O", "^has_journal,^64bit,^metadata_csum_seed,^orphan_file"]

_builtin_open = open
def open(file, mode="r", *args, **kw):          # noqa: A001 - on purpose, for this file only
    """Text files the tests WRITE always get "\n" line ends and UTF-8, on every platform: many of
    them go into an image or are compared byte for byte. Everything else is the normal open()."""
    if isinstance(mode, str) and "b" not in mode and any(c in mode for c in "wax") and len(args) < 2:
        kw.setdefault("newline", "\n")
        if len(args) < 1:
            kw.setdefault("encoding", "utf-8")
    return _builtin_open(file, mode, *args, **kw)

def _fx_key(folder):
    return os.path.normcase(os.path.abspath(folder))

def _fx_symlink(target, folder, name):
    """A symbolic link `folder/name` -> target in a fixture tree."""
    if not FX_PORTABLE:
        os.symlink(target, os.path.join(folder, name)); return
    if any(f == _fx_key(folder) and n == name for f, n, _k, _v in _FX_LATER) \
            or ("\\" not in name and os.path.lexists(os.path.join(folder, name))):
        raise FileExistsError(name)
    _FX_LATER.append((_fx_key(folder), name, "link", target))

def _fx_write_text(folder, name, text):
    """A text file `folder/name` in a fixture tree whose NAME Windows may not be able to hold."""
    if not FX_PORTABLE:
        open(os.path.join(folder, name), "w").write(text); return
    _FX_LATER[:] = [e for e in _FX_LATER if not (e[0] == _fx_key(folder) and e[1] == name)]
    _FX_LATER.append((_fx_key(folder), name, "file", text.encode("utf-8")))

def _typed(*paths):
    """Paths as lines typed at the terminal prompt, in the one form that is right on every
    platform: quoted. (Unquoted, the terminal reads a backslash as an escape, which is correct for a
    path dragged into a Mac or Linux terminal and wrong for C:\\Users\\... The app never types: it
    hands paths over through the JSON screen, tested in tests/test_desktop.py.)"""
    return "".join('"%s"\n' % p for p in paths)

def _dbgw(img, script):
    """Run a debugfs script that changes `img` (from a script file: see slim.debugfs_script)."""
    return _slim.debugfs_script(img, script, write=True)

def _fx_mkfs(tree, img, blocks, label=None):
    """Make the ext4 image `img` holding the fixture folder `tree`."""
    import subprocess
    lab = ["-L", label] if label else []
    if not FX_PORTABLE:
        subprocess.run(_MKFS + lab + ["-d", tree, img, blocks], check=True, capture_output=True, text=True)
        return
    subprocess.run(_MKFS + lab + [img, blocks], check=True, capture_output=True, text=True)
    root = _fx_key(tree)
    def inside(host_folder):                      # "/etc/systemd" for a folder under the tree
        rel = os.path.relpath(host_folder, root).replace(os.sep, "/")
        return "" if rel == "." else "/" + rel
    script, extra = [], tempfile.mkdtemp(prefix="hrfx-")
    try:
        for dp, dns, fns in os.walk(root):
            dns.sort()
            for dn in dns:
                script.append(f'mkdir "{inside(dp)}/{dn}"')
            for fn in sorted(fns):
                dst = f"{inside(dp)}/{fn}"
                script += [f'write {_dq(os.path.join(dp, fn))} "{dst}"', f'sif "{dst}" mode 0100644']
        n = 0
        for folder, name, kind, value in _FX_LATER:
            if not (folder == root or folder.startswith(root + os.sep)):
                continue
            dst = f"{inside(folder)}/{name}"
            if kind == "link":
                script.append(f'symlink "{dst}" "{value}"')
            else:
                tmp = os.path.join(extra, str(n)); n += 1
                _builtin_open(tmp, "wb").write(value)
                script += [f'write {_dq(tmp)} "{dst}"', f'sif "{dst}" mode 0100644']
        p = _dbgw(img, "\n".join(script) + "\nquit\n")
        bad = [l for l in (p.stdout + "\n" + p.stderr).splitlines() if any(m in l for m in _slim._DBG_ERR_MARKERS)]
        assert not bad, "fixture could not be put into the image:\n" + "\n".join(bad[:20])
    finally:
        shutil.rmtree(extra, ignore_errors=True)

def _synthetic_mx5(devices_hex="0763301a", compatible="inmusic,hg04"):
    """A tiny but real MX5 FDT upgrade image with two payloads."""
    payloads = [
        C.Payload("splash", "Splash", "xz", _xz(b"SPLASH-PIXELS" * 100)),
        C.Payload("rootfs", "Root filesystem", "xz", _xz(b"ROOTFS-BYTES" * 5000)),
    ]
    return C.build_mx5_image(compatible, devices_hex, payloads, description="HG04 upgrade image")

def _synthetic_az0x(payload=b"FLEX-ROOTFS" * 4000):
    """A minimal AZ0x container: header name-table + one PART section whose
    SHA-256 matches, matching what parse_az0x() expects."""
    off, size = 0x400, len(payload)
    buf = bytearray(off + size)
    buf[0:4] = b"AZ0x"
    names = b"\x00".join(b"splash updatesplash kernel rootfs".split())
    buf[0x38:0x38+len(names)] = names
    o = 0xa0
    digest = hashlib.sha256(payload).digest()
    buf[o:o+4] = b"PART"
    buf[o+4:o+32] = struct.pack("<IQQQ", 1, off, size, 0)
    buf[o+32:o+64] = digest
    # terminator (anything not BOOT/PART)
    buf[o+64:o+68] = b"\x00\x00\x00\x00"
    buf[off:off+size] = payload
    return bytes(buf)

def test_fdt_roundtrip():
    data = _synthetic_mx5()
    orig = C.parse_fdt(data)
    rebuilt = C.build_mx5_image(orig.compatible, orig.root_props["inmusic,devices"].hex(),
                                orig.payloads,
                                description=orig.root_props["description"].rstrip(b"\x00").decode())
    re2 = C.parse_fdt(rebuilt)
    assert re2.compatible == orig.compatible == "inmusic,hg04"
    assert {p.name for p in re2.payloads} == {p.name for p in orig.payloads}
    for a in orig.payloads:
        b = next(p for p in re2.payloads if p.name == a.name)
        assert b.xz_data == a.xz_data, f"{a.name} data differs"
        assert hashlib.sha1(b.xz_data).hexdigest() == a.hash_value, f"{a.name} hash not preserved"
        assert b.decompress() == a.decompress(), f"{a.name} raw differs"
    print(f"OK fdt_roundtrip: {len(orig.payloads)} payloads preserved, compatible={orig.compatible}")

def test_patch_recomputes_hash():
    img = C.parse_fdt(_synthetic_mx5())
    rootfs = next(p for p in img.payloads if p.name == "rootfs")
    raw = bytearray(rootfs.decompress()); raw[10] ^= 0xFF
    newxz = _xz(bytes(raw))
    newpl = C.Payload("rootfs", rootfs.description, "xz", newxz)
    payloads = [p if p.name != "rootfs" else newpl for p in img.payloads]
    out = C.parse_fdt(C.build_mx5_image(img.compatible, img.root_props["inmusic,devices"].hex(), payloads))
    r2 = next(p for p in out.payloads if p.name == "rootfs")
    assert r2.hash_value == hashlib.sha1(newxz).hexdigest(), "rebuilt hash must match new data"
    assert r2.hash_value != rootfs.hash_value, "hash must change vs stock"
    assert r2.decompress()[10] == raw[10], "modification must survive"
    print(f"OK patch_recomputes_hash: sha1={r2.hash_value[:12]}… (was {rootfs.hash_value[:12]}…)")

def test_az0x_parse_and_verify():
    payload = b"FLEX-ROOTFS" * 4000
    ai = C.parse_az0x(_synthetic_az0x(payload))
    parts = [s for s in ai.sections if s.kind == "PART"]
    assert len(parts) == 1, parts
    assert parts[0].data == payload
    assert hashlib.sha256(parts[0].data).hexdigest() == parts[0].sha256, "sha256 must verify"
    print("OK az0x_parse_and_verify: 1 PART section, sha256 matches")

def test_installer_carve_prefers_az0x_over_boot_fit():
    """A Flex SFX embeds a boot FIT (FDT magic) *and* an AZ0x container. The carver
    must return the AZ0x, never the inner FIT."""
    az = _synthetic_az0x()
    boot_fit = I.FDT_MAGIC + struct.pack(">I", 0x400) + b"\x00" * 0x3F8  # looks like an FDT, no 'inmusic'
    blob = b"MZ" + b"\x00" * 500 + boot_fit + az
    out = I._scan_for_update_img(blob)
    assert out[:4] == b"AZ0x", f"expected AZ0x, got {out[:4]!r}"
    print("OK carve_prefers_az0x: boot FIT ignored, AZ0x carved")

def test_installer_carve_skips_noninmusic_fdt():
    """With no AZ0x present, the carver must skip a leading non-inMusic FDT and
    return the real inMusic upgrade image."""
    decoy = I.FDT_MAGIC + struct.pack(">I", 0x400) + b"\x00" * 0x3F8  # no 'inmusic'
    real = _synthetic_mx5()                                           # contains 'inmusic'
    blob = b"MZ" + b"\x00" * 100 + decoy + real
    out = I._scan_for_update_img(blob)
    assert out[:4] == I.FDT_MAGIC and b"inmusic" in out, "must carve the inMusic FDT"
    assert C.parse_fdt(out).compatible == "inmusic,hg04"
    print("OK carve_skips_noninmusic_fdt: decoy skipped, inMusic FDT carved")

def _inode_and_links(img, path):
    """(inode_number, link_count) for a path, parsed from debugfs stat."""
    import subprocess, re
    out = subprocess.run(["debugfs", "-R", f'stat "{path}"', img],
                         capture_output=True, text=True).stdout
    ino = re.search(r"Inode:\s*(\d+)", out)
    lnk = re.search(r"Links:\s*(\d+)", out)
    if not ino or not lnk:
        raise AssertionError(f"could not stat {path}:\n{out}")
    return int(ino.group(1)), int(lnk.group(1))

def _has_xattr(img, path, name):
    import subprocess
    out = subprocess.run(["debugfs", "-R", f'ea_list "{path}"', img],
                         capture_output=True, text=True).stdout
    return name in out

def test_slim_trim_in_place_preserves_fidelity():
    """The whole point of the in-place trim: it must DELETE the trimmed paths while
    preserving everything else byte-for-byte — crucially hardlinks (shared inode +
    link count) and extended attributes / file capabilities, which a from-scratch
    mke2fs -d rebuild silently loses. Also checks ownership/setuid, feature set and
    inode size are untouched, and that it resizes to the slot. All non-root."""
    for t in ("mke2fs", "debugfs", "e2fsck", "resize2fs", "dumpe2fs"):
        if not shutil.which(t):
            print(f"SKIP slim_trim_in_place_preserves_fidelity: {t} not found (brew install e2fsprogs)")
            return
    from hrpatch import slim
    import subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        # source tree: a trimmed subtree (usr/share/man), a kept setuid binary, and
        # a kept file we will hardlink + give a security.capability xattr.
        tree = os.path.join(work, "src")
        os.makedirs(os.path.join(tree, "usr", "share", "man", "man1"))
        os.makedirs(os.path.join(tree, "usr", "bin"))
        os.makedirs(os.path.join(tree, "keep"))
        open(os.path.join(tree, "usr", "share", "man", "man1", "foo.1"), "wb").write(b"manpage")
        open(os.path.join(tree, "usr", "bin", "busybox"), "wb").write(b"\x7fELF" + b"\x00"*64)
        open(os.path.join(tree, "keep", "data"), "wb").write(b"keepme")
        src = os.path.join(work, "src.img")
        # match the appliance: 1K blocks, no journal/64bit/csum_seed, 128-byte inodes
        _fx_mkfs(tree, src, "16384", label="root")
        # stamp setuid + a non-root gid; add a hardlink; add a capability xattr.
        script = "\n".join([
            'sif "/usr/bin/busybox" mode 0104755',
            'sif "/keep/data" uid 0',
            'sif "/keep/data" gid 101',
            'ln "/keep/data" "/usr/bin/sh"',
            'ea_set "/keep/data" security.capability '
            '010000020000000000000000000000000000000000000000',
            'quit', ''])
        _dbgw(src, script)
        # normalize link counts (debugfs ln doesn't bump the count; e2fsck recounts)
        subprocess.run(["e2fsck","-fy",src], capture_output=True, text=True)

        # sanity: the fixture really has a 2-link inode + the xattr before we trim
        ino_a, links_a = _inode_and_links(src, "/keep/data")
        ino_b, _ = _inode_and_links(src, "/usr/bin/sh")
        assert ino_a == ino_b and links_a == 2, (ino_a, ino_b, links_a)
        assert _has_xattr(src, "/keep/data", "security.capability")
        src_f = slim.ext4_features(src); src_i = slim.ext4_inode_size(src)
        src_meta = slim.capture_metadata(src)   # the exact uid/gid/mode to preserve

        # trim: remove usr/share/man (a declared trim target), shrink to 12288 blocks
        out = os.path.join(work, "out.img")
        res = slim.trim_in_place(src, out, target_blocks_1k=12288)

        got = slim.capture_metadata(out)
        # trimmed subtree is gone; kept paths survive
        assert "/usr/share/man" not in got and "/usr/share/man/man1/foo.1" not in got
        assert "/keep/data" in got and "/usr/bin/busybox" in got
        # HARDLINK preserved: both names, same inode, link count still 2
        oino_a, olinks_a = _inode_and_links(out, "/keep/data")
        oino_b, _ = _inode_and_links(out, "/usr/bin/sh")
        assert oino_a == oino_b and olinks_a == 2, (oino_a, oino_b, olinks_a)
        # XATTR / capability preserved
        assert _has_xattr(out, "/keep/data", "security.capability"), "capability xattr lost!"
        # ownership/setuid preserved EXACTLY as in the source (not reset to builder)
        assert got["/usr/bin/busybox"] == src_meta["/usr/bin/busybox"], got["/usr/bin/busybox"]
        assert got["/usr/bin/busybox"][2] == 0o104755, oct(got["/usr/bin/busybox"][2])  # setuid bit
        assert got["/keep/data"] == src_meta["/keep/data"], got["/keep/data"]
        assert got["/keep/data"][1] == 101, got["/keep/data"]  # non-root gid preserved
        # features + inode size unchanged, resized to the slot
        assert slim.ext4_features(out) == src_f, (slim.ext4_features(out), src_f)
        assert slim.ext4_inode_size(out) == src_i
        assert res["target_blocks_1k"] == 12288
        print("OK slim_trim_in_place: hardlinks + capability xattr + setuid/owner + "
              "features/inode preserved; trimmed path removed; resized")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_slim_trim_rejects_oversize():
    """If the trimmed filesystem won't fit the target slot, trim_in_place must fail
    loudly rather than silently produce an image bigger than the partition."""
    for t in ("mke2fs", "debugfs", "e2fsck", "resize2fs", "dumpe2fs"):
        if not shutil.which(t):
            print(f"SKIP slim_trim_rejects_oversize: {t} not found"); return
    from hrpatch import slim
    import subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        tree = os.path.join(work, "src"); os.makedirs(tree)
        # ~1.5 MiB of real data so the minimum size exceeds a tiny target
        open(os.path.join(tree, "big"), "wb").write(b"\xa5" * (1500 * 1024))
        src = os.path.join(work, "src.img")
        _fx_mkfs(tree, src, "8192")
        try:
            slim.trim_in_place(src, os.path.join(work,"out.img"), target_blocks_1k=512)
        except RuntimeError as e:
            assert "slot" in str(e).lower() or "needs" in str(e).lower(), e
            print("OK slim_trim_rejects_oversize: refuses to build an image bigger than the slot")
            return
        raise AssertionError("trim_in_place did NOT reject an oversize trim")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_slim_keeps_must_keep_content():
    """v7.3 regression guard: the confirmed-needed content (OrganContent, the drum
    kit, the Practice Tool, the CJK font) must SURVIVE a trim, and if any future
    manifest/flag change ever puts a MUST_KEEP path into the delete set, _delete_list
    must FAIL CLOSED rather than silently delete it. Hardware showed removing these
    broke factory organ rigs and silenced the drum player."""
    for t in ("mke2fs", "debugfs", "e2fsck", "resize2fs", "dumpe2fs"):
        if not shutil.which(t):
            print(f"SKIP slim_keeps_must_keep_content: {t} not found"); return
    from hrpatch import slim
    import subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        tree = os.path.join(work, "src")
        # a trimmed path (man) + one representative file under each MUST_KEEP root
        os.makedirs(os.path.join(tree, "usr/share/man/man1"))
        keep_files = [
            "usr/Evil/Resources/OrganContent/Drawbars.tw",
            "usr/Evil/Content/Drums/Kits/kit1/sample.wav",
            "usr/Evil/Content/Practice Tool/tool.bin",
            "usr/share/fonts/NotoSansCJKsc-Regular.otf",
        ]
        for rel in keep_files:
            os.makedirs(os.path.join(tree, os.path.dirname(rel)), exist_ok=True)
            open(os.path.join(tree, rel), "wb").write(b"keep\x00" * 64)
        open(os.path.join(tree, "usr/share/man/man1/foo.1"), "wb").write(b"manpage")
        src = os.path.join(work, "src.img")
        _fx_mkfs(tree, src, "16384")
        subprocess.run(["e2fsck","-fy",src], capture_output=True, text=True)

        out = os.path.join(work, "out.img")
        slim.trim_in_place(src, out, target_blocks_1k=12288)
        got = slim.capture_metadata(out)
        assert "/usr/share/man" not in got, "trimmed path survived"
        for rel in keep_files:
            assert "/" + rel in got, f"MUST_KEEP content was deleted: {rel}"

        # fail-closed: if a MUST_KEEP path is (wrongly) added to the trim manifest,
        # _delete_list must refuse the whole trim.
        orig = list(slim.TRIM_MANIFEST)
        try:
            slim.TRIM_MANIFEST.append(
                ("usr/Evil/Resources/OrganContent", 0, "WRONGLY trimmed", True))
            meta = slim.capture_metadata(src)
            try:
                slim._delete_list(meta, include_optional=False, empty_drum_kits=False)
            except RuntimeError as e:
                assert "MUST_KEEP" in str(e), e
            else:
                raise AssertionError("_delete_list did NOT fail closed on a MUST_KEEP path")
        finally:
            slim.TRIM_MANIFEST[:] = orig
        print("OK slim_keeps_must_keep_content: OrganContent/Drums/Practice Tool/CJK font "
              "survive the trim; _delete_list fails closed if one is ever trimmed")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_stage1_logo_swap():
    """The opt-in lock-screen logo swap replaces usr/Evil/Resources/LockScreenLogo.png with the
    bundled mx5-flex PNG (root:0 0644), and assert_logo_swapped verifies the content matches the
    bundled asset and rejects any other logo. The power-on splash partitions are never touched."""
    for t in ("mke2fs", "debugfs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP stage1_logo_swap: {t} not found"); return
    from hrpatch import stage1, slim
    import subprocess, hashlib
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        tree = os.path.join(work, "src")
        os.makedirs(os.path.join(tree, "usr/Evil/Resources"))
        orig = os.path.join(tree, "usr/Evil/Resources/LockScreenLogo.png")
        open(orig, "wb").write(b"\x89PNG\r\n\x1a\n" + b"ORIGINAL-LOGO" * 32)
        src = os.path.join(work, "src.img")
        _fx_mkfs(tree, src, "8192")
        subprocess.run(["e2fsck","-fy",src], capture_output=True, text=True)

        # the bundled asset exists and is a PNG
        bundled = stage1.bundled_logo()
        assert os.path.isfile(bundled) and open(bundled,"rb").read(8) == b"\x89PNG\r\n\x1a\n", bundled

        # before: the in-image logo is the original, so the assertion must FAIL
        try:
            stage1.assert_logo_swapped(src)
        except RuntimeError:
            pass
        else:
            raise AssertionError("assert_logo_swapped passed before the swap")

        # swap, then it must match the bundled asset exactly
        rep = {}
        stage1.swap_lockscreen_logo(src, rep)
        subprocess.run(["e2fsck","-fy",src], capture_output=True, text=True)
        stage1.assert_logo_swapped(src)
        meta = slim.capture_metadata(src)
        assert meta["/usr/Evil/Resources/LockScreenLogo.png"] == (0, 0, 0o100644), \
            meta.get("/usr/Evil/Resources/LockScreenLogo.png")
        assert any("logo:" in c for c in rep.get("changes", [])), rep

        # a DIFFERENT expected logo must be rejected
        other = os.path.join(work, "other.png")
        open(other, "wb").write(b"\x89PNG\r\n\x1a\n" + b"different" * 8)
        try:
            stage1.assert_logo_swapped(src, other)
        except RuntimeError:
            pass
        else:
            raise AssertionError("assert_logo_swapped accepted a non-matching logo")

        # missing target must refuse (don't silently create it)
        empty = os.path.join(work, "empty.img")
        subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                        "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                        empty,"4096"], check=True, capture_output=True, text=True)
        try:
            stage1.swap_lockscreen_logo(empty, {})
        except RuntimeError:
            pass
        else:
            raise AssertionError("swap_lockscreen_logo did not refuse a missing target")
        print("OK stage1_logo_swap: LockScreenLogo.png replaced with the bundled mx5-flex PNG "
              "(root:0 0644); assertion matches the asset and rejects any other / missing target")
    finally:
        shutil.rmtree(work, ignore_errors=True)

_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "hrpatch", "assets", "az01-backup.sh")

def _run_expose(sysblock, udc_dir, extra_setup="true"):
    """Run the REAL on-device gadget script in test mode against fake sysfs dirs
    and return (result_token, configfs_root)."""
    import subprocess
    cfg = _scratch("cfg-")
    env = dict(os.environ, AZ01_TEST="1", AZ01_CONFIGFS=cfg, AZ01_SYSBLOCK=sysblock,
               AZ01_UDC_DIR=udc_dir, AZ01_DEV="/dev")
    harness = f'{extra_setup}\n. "{_SCRIPT}"\n'   # extra_setup can tweak env before sourcing
    out = subprocess.run(["sh", "-c", harness], capture_output=True, text=True, env=env).stdout
    tok = next((l[len("RESULT="):] for l in out.splitlines() if l.startswith("RESULT=")), "(none)")
    return tok, cfg

def _fake_sysblock(with_emmc=True, with_boot=False):
    d = _scratch("sysblk-")
    if with_emmc:
        os.makedirs(os.path.join(d, "mmcblk0"))
        with open(os.path.join(d, "mmcblk0", "removable"), "w") as f: f.write("0\n")
        # a removable SD card that must NOT be chosen as the internal eMMC
        os.makedirs(os.path.join(d, "mmcblk1"))
        with open(os.path.join(d, "mmcblk1", "removable"), "w") as f: f.write("1\n")
        if with_boot:
            os.makedirs(os.path.join(d, "mmcblk0boot0"))
            os.makedirs(os.path.join(d, "mmcblk0boot1"))
    return d

def _fake_udc(present=True):
    d = _scratch("udc-")
    if present:
        open(os.path.join(d, "ff580000.usb"), "w").close()
    return d

def test_backup_gadget_readonly_and_ready():
    """Happy path: with an eMMC and a UDC, the gadget comes up READY and the LUN
    is read-only (ro=1) pointing at the internal eMMC (not the SD card)."""
    import shutil as _sh
    if not _sh.which("sh"):
        print("SKIP backup_gadget_ready: no POSIX sh"); return
    sb, udc = _fake_sysblock(True), _fake_udc(True)
    tok, cfg = _run_expose(sb, udc)
    assert tok.startswith("READY") and "luns=1" in tok, f"expected READY luns=1, got {tok!r}"
    lun = os.path.join(cfg, "usb_gadget", "az01backup", "functions", "mass_storage.0", "lun.0")
    ro = open(os.path.join(lun, "ro")).read().strip()
    fl = open(os.path.join(lun, "file")).read().strip()
    assert ro == "1", f"LUN must be read-only, ro={ro!r}"
    assert fl.endswith("/mmcblk0"), f"LUN must point at the internal eMMC, file={fl!r}"
    for d in (sb, udc, cfg): shutil.rmtree(d, ignore_errors=True)
    print("OK backup_gadget_ready: READY with read-only LUN on the internal eMMC")

def test_gadget_names_for_the_hardware_test():
    """The USB names a user SEES. Unset, the backup gadget keeps its own names; the hardware
    test's drop-in sets a friendly USB product string (macOS shows it in "Allow accessory to
    connect?") and names both disks, and nothing in them says "backup" or "DATA LIVE"."""
    import re, shutil as _sh
    from hrpatch import stage1
    if not _sh.which("sh"):
        print("SKIP gadget_names_for_the_hardware_test: no POSIX sh"); return
    def names(cfg):
        g = os.path.join(cfg, "usb_gadget", "az01backup")
        rd = lambda *p: open(os.path.join(g, *p)).read().strip() if os.path.exists(os.path.join(g, *p)) else None
        msd = os.path.join(g, "functions", "mass_storage.0")
        luns = sorted(d for d in os.listdir(msd) if d.startswith("lun."))
        return (rd("strings", "0x409", "product"), rd("strings", "0x409", "manufacturer"), rd("configs", "c.1", "strings", "0x409", "configuration"),
                {rd("functions", "mass_storage.0", l, "file"): rd("functions", "mass_storage.0", l, "inquiry_string") for l in luns})
    # the backup gadget, as before
    sb, udc = _fake_sysblock(True), _fake_udc(True)
    tok, cfg = _run_expose(sb, udc)
    product, maker, config, luns = names(cfg)
    assert tok.startswith("READY") and product == "HeadRush MX5 (read-only backup, data quiesced)" and maker == "HeadRush" and config == "ro-backup", (tok, product, config)
    assert list(luns.values()) == ["HeadRushMX5 RO backup"], luns
    shutil.rmtree(cfg, ignore_errors=True)
    # the hardware test: exactly the environment its drop-in sets
    drop = stage1._STAGE1_PROBE_DROPIN_BODY
    env = dict(re.findall(r'(?m)^Environment="?(AZ01_[A-Z_]+)=([^"\n]*)"?$', drop))
    assert set(env) == {"AZ01_EXTRA_LUN_FILE", "AZ01_FORCE_DATA_LIVE", "AZ01_GADGET_PRODUCT", "AZ01_GADGET_CONFIG", "AZ01_GADGET_INQ", "AZ01_EXTRA_LUN_INQ"}, env
    assert all(('"' in l) == (" " in l.split("=", 2)[2]) for l in drop.splitlines() if l.startswith("Environment=")), "a value with spaces must be quoted for systemd"
    lunfile = os.path.join(_scratch("lun-"), "probe.img"); open(lunfile, "wb").write(b"x" * 512)
    setup = "\n".join(f"export {k}='{v}'" for k, v in dict(env, AZ01_EXTRA_LUN_FILE=lunfile).items())
    tok, cfg = _run_expose(sb, udc, extra_setup=setup)
    product, maker, config, luns = names(cfg)
    assert tok.startswith("READY") and "luns=2" in tok, tok
    assert product == "HeadRush MX5 hardware test report" == stage1.GADGET_PRODUCT and maker == "HeadRush" and config == "hardware test", (product, config)
    assert luns == {"/dev/mmcblk0": "HeadRushMX5 internal RO", lunfile: "HeadRushMX5 test report"}, luns
    for seen in [product, config] + list(luns.values()):
        assert "backup" not in seen.lower() and "live" not in seen.lower() and "inconsistent" not in seen.lower(), seen
    for inq in luns.values():                                  # SCSI INQUIRY: vendor[8] + product[16]
        assert inq[:8] == "HeadRush" and 0 < len(inq[8:]) <= 16, inq
    for d in (sb, udc, cfg, os.path.dirname(lunfile)): shutil.rmtree(d, ignore_errors=True)
    print("OK gadget_names_for_the_hardware_test: the backup gadget keeps its names; the hardware test shows "
          "'HeadRush MX5 hardware test report', 'MX5 internal RO' and 'MX5 test report'")

def test_backup_gadget_boot_luns():
    """When mmcblkNboot0/boot1 exist, they are exposed as extra LUNs, each ro=1."""
    import shutil as _sh
    if not _sh.which("sh"):
        print("SKIP backup_gadget_boot_luns: no POSIX sh"); return
    sb, udc = _fake_sysblock(True, with_boot=True), _fake_udc(True)
    tok, cfg = _run_expose(sb, udc)
    assert tok.startswith("READY") and "luns=3" in tok, f"expected 3 LUNs, got {tok!r}"
    msd = os.path.join(cfg, "usb_gadget", "az01backup", "functions", "mass_storage.0")
    files = sorted(open(os.path.join(msd, f"lun.{i}", "file")).read().strip() for i in range(3))
    ros = [open(os.path.join(msd, f"lun.{i}", "ro")).read().strip() for i in range(3)]
    assert all(r == "1" for r in ros), f"every boot LUN must be ro=1, got {ros}"
    assert any(f.endswith("boot0") for f in files) and any(f.endswith("boot1") for f in files), files
    for d in (sb, udc, cfg): shutil.rmtree(d, ignore_errors=True)
    print("OK backup_gadget_boot_luns: boot0/boot1 exposed as extra read-only LUNs")

def test_backup_gadget_refuses_without_emmc_or_udc():
    """No eMMC, or no USB device controller, must FAIL (nothing exposed)."""
    import shutil as _sh
    if not _sh.which("sh"):
        print("SKIP backup_gadget_refuses: no POSIX sh"); return
    t1, c1 = _run_expose(_fake_sysblock(False), _fake_udc(True))
    assert t1.startswith("FAIL"), f"no-eMMC must FAIL, got {t1!r}"
    t2, c2 = _run_expose(_fake_sysblock(True), _fake_udc(False))
    assert t2.startswith("FAIL"), f"no-UDC must FAIL, got {t2!r}"
    print("OK backup_gadget_refuses: no eMMC / no UDC both FAIL (nothing exposed)")

def test_backup_gadget_assert_rejects_writable_lun():
    """The ro safety gate: if the LUN somehow reads back ro=0, assert_readonly
    must reject it so we never expose a writable eMMC."""
    import shutil as _sh, subprocess
    if not _sh.which("sh"):
        print("SKIP backup_gadget_assert: no POSIX sh"); return
    cfg = _scratch("cfg-")
    lun = os.path.join(cfg, "usb_gadget", "az01backup", "functions", "mass_storage.0", "lun.0")
    os.makedirs(lun)
    open(os.path.join(lun, "ro"), "w").write("0\n")           # writable — must be rejected
    open(os.path.join(lun, "file"), "w").write("/dev/mmcblk0\n")
    harness = (f'export AZ01_TEST=1 AZ01_SOURCE_ONLY=1 AZ01_CONFIGFS="{cfg}"\n'
               f'. "{_SCRIPT}"\nEMMC=mmcblk0\n'
               f'if assert_readonly; then echo GATE=OPEN; else echo GATE=BLOCKED; fi\n')
    out = subprocess.run(["sh", "-c", harness], capture_output=True, text=True).stdout
    assert "GATE=BLOCKED" in out, f"ro=0 must be rejected, got: {out!r}"
    shutil.rmtree(cfg, ignore_errors=True)
    print("OK backup_gadget_assert: a writable (ro=0) LUN is rejected by the safety gate")

def test_fastboot_guard_blocks_destructive():
    """The single fastboot choke point: only read-only getvar, the ONE verified
    oem unlock, flash rootfs, and reboot pass. Every erase, every other oem, and
    flashing anything but rootfs is refused. The unlock code is NOT in this repo — it
    is loaded+verified from the installer at flash time; this test uses a made-up,
    well-formed token to exercise the allow-list without the real code."""
    from hrpatch import recon
    # a made-up token of the right shape (NOT the real code, which lives only in the
    # user's installer). The guard refuses it when nothing is loaded, and refuses a
    # DIFFERENT token even when one is loaded.
    FAKE = "inmusic-unlock-magic-0123456789abcdef"
    OTHER = "inmusic-unlock-magic-fedcba9876543210"
    recon.clear_oem_unlock()                       # nothing loaded for the bad cases
    bad = [["format"], ["resetenv"], ["update-bootloader"], ["flash-bootloader"],
           ["oem", "unlock"], ["oem"], ["oem", FAKE, "x"],
           ["oem", FAKE],                          # refused: NO code loaded yet
           ["flash", "uboot", "x.img"], ["flash", "kernel", "x.img"], ["flash", "data", "x.img"],
           ["flash"], ["flash", "rootfs"], ["erase", "rootfs"], ["erase", "data"], ["erase", "trust"],
           # these slip past a verb-blocklist but an exact ALLOWLIST refuses them:
           ["-w"], ["flashall"], ["update", "x.zip"], ["set_active", "b"],
           ["flash:raw", "boot", "x.img"], ["stage", "x.img"],
           ["--force", "flash", "uboot", "x.img"], ["getvar"],
           ["getvar", "all", "extra"], ["reboot", "bootloader"], ["boot", "x.img"],
           # option-like args must be refused (V5-6):
           ["flash", "rootfs", "-w"], ["getvar", "-w"], ["-S", "0", "flash", "uboot", "x"],
           ["flash", "rootfs", "--force"]]
    for b in bad:
        try:
            recon._assert_safe_fastboot(b)
        except RuntimeError:
            pass
        else:
            raise AssertionError(f"guard did NOT block {b}")
    ok = [["getvar", "version-bootloader"], ["devices"], ["reboot"],
          ["flash", "rootfs", "rootfs.img"]]
    for o in ok:
        recon._assert_safe_fastboot(o)
    # with a code loaded, ONLY that exact value passes as oem; a different token fails.
    try:
        recon._loaded_oem_unlock = FAKE
        recon._assert_safe_fastboot(["oem", FAKE])     # the one verified unlock passes
        try:
            recon._assert_safe_fastboot(["oem", OTHER])
        except RuntimeError:
            pass
        else:
            raise AssertionError("guard allowed a non-matching oem value")
    finally:
        recon.clear_oem_unlock()
    print("OK fastboot_guard: only getvar / the one verified oem unlock / flash rootfs / "
          "reboot pass; all erase + other oem + non-rootfs flash + oem-when-unloaded blocked")

def test_oem_unlock_from_installer():
    """The unlock code is read from the user's OWN installer at flash time and verified
    against a pinned SHA-256 — it is NOT stored in this repo. This exercises load+verify
    with a MADE-UP token in a fake installer and a TEST-ONLY hash: found, missing,
    ambiguous (two values), wrong-hash, masked output, and oem refused when none loaded."""
    import hashlib
    from hrpatch import recon
    FAKE = b"inmusic-unlock-magic-abcdef0123456789"      # made-up; not the real code
    FAKE_SHA = hashlib.sha256(FAKE).hexdigest()
    UNREG = b"inmusic-unlock-magic-feedface0badc0de"     # made-up; never registered
    saved_pins = set(recon._ACCEPTED_OEM_UNLOCK_SHA256)

    def fake_installer(contents):
        d = tempfile.mkdtemp(prefix="hroem-test-")
        p = os.path.join(d, "FirmwareUpdater.bin")
        open(p, "wb").write(contents)
        return d, p

    try:
        recon.clear_oem_unlock()
        # oem refused while nothing is loaded
        try:
            recon._assert_safe_fastboot(["oem", FAKE.decode()])
        except RuntimeError:
            pass
        else:
            raise AssertionError("oem allowed with nothing loaded")

        # FOUND: token present, hash registered (test-only) -> loads and returns it
        recon.register_known_oem_unlock(FAKE_SHA)
        d, p = fake_installer(b"\x00\x01padding" + FAKE + b"\xff tail")
        code = recon.load_oem_unlock(p)
        assert code == FAKE.decode(), "loaded code mismatch"
        assert recon.oem_unlock_loaded() is True
        recon._assert_safe_fastboot(["oem", code])       # now allowed
        shutil.rmtree(d, ignore_errors=True)
        recon.clear_oem_unlock()

        # MISSING: no token -> FlashError, nothing loaded
        d, p = fake_installer(b"no code here at all")
        try:
            recon.load_oem_unlock(p); raise AssertionError("missing code did not raise")
        except recon.FlashError:
            pass
        assert recon.oem_unlock_loaded() is False
        shutil.rmtree(d, ignore_errors=True)

        # AMBIGUOUS: two different tokens -> FlashError
        d, p = fake_installer(FAKE + b" ... " + UNREG)
        try:
            recon.load_oem_unlock(p); raise AssertionError("two codes did not raise")
        except recon.FlashError:
            pass
        shutil.rmtree(d, ignore_errors=True)

        # WRONG HASH: a token whose hash is NOT in the accepted set -> refused, MASKED
        d, p = fake_installer(b"xx" + UNREG + b"xx")
        try:
            recon.load_oem_unlock(p); raise AssertionError("wrong-hash code did not raise")
        except recon.FlashError as e:
            msg = recon._mask_unlock(str(e))
            assert UNREG.decode() not in str(e) and UNREG.decode() not in msg, "token leaked in error"
        shutil.rmtree(d, ignore_errors=True)
    finally:
        recon._ACCEPTED_OEM_UNLOCK_SHA256.clear()
        recon._ACCEPTED_OEM_UNLOCK_SHA256.update(saved_pins)
        recon.clear_oem_unlock()
    print("OK oem_unlock_from_installer: found / missing / ambiguous / wrong-hash / masked / "
          "oem-refused-when-unloaded — code read from installer, never stored in the repo")

def test_neutralize_controller_risks():
    """neutralize must: fail if any *.rbin is present; stub the required dangerous
    executables; drop the touch-fw enable link; strip the DFU SysEx line. All
    non-root via debugfs."""
    for t in ("mke2fs", "debugfs", "e2fsck", "dumpe2fs"):
        if not shutil.which(t):
            print(f"SKIP neutralize_controller_risks: {t} not found"); return
    from hrpatch import neutralize
    import subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        # a rootfs with the dangerous components + an enable link + the QML
        tree = os.path.join(work, "src")
        for d in ("usr/sbin", "usr/bin",
                  "etc/systemd/system/multi-user.target.wants", "usr/Evil/Assignments",
                  "usr/Evil/Firmware"):
            os.makedirs(os.path.join(tree, d), exist_ok=True)
        open(os.path.join(tree, "usr/sbin/az01-update"), "wb").write(b"#!/bin/sh\nreal updater\n")
        open(os.path.join(tree, "usr/sbin/az01-data-mkfs"), "wb").write(b"#!/bin/sh\ntune2fs -O encrypt\n")
        # az01-reset-bootcount writes a bootcount reg absent under HG04 -> must be stubbed + unlinked
        open(os.path.join(tree, "usr/bin/az01-reset-bootcount"), "wb").write(b"#!/bin/sh\nwrite bootcount\n")
        open(os.path.join(tree, "etc/systemd/system/az01-reset-bootcount.service"), "wb").write(b"[Unit]\n")
        _fx_symlink("../az01-reset-bootcount.service",
                    os.path.join(tree, "etc/systemd/system/multi-user.target.wants"), "az01-reset-bootcount.service")
        open(os.path.join(tree, "etc/systemd/system/touch-fw-update.service"), "wb").write(b"[Unit]\n")
        _fx_symlink("../touch-fw-update.service",
                    os.path.join(tree, "etc/systemd/system/multi-user.target.wants"), "touch-fw-update.service")
        qml = os.path.join(tree, "usr/Evil/Assignments/HG04_Control_Surface_MIDI_1_Device.qml")
        open(qml, "wb").write(b'x\nMidi.sendSysEx("F0 00 01 05 00 1A 72 00 00 F7")\ny\n')
        open(os.path.join(tree, "usr/Evil/Firmware/firmware.json"), "wb").write(b'{"version":"10.065"}')
        src = os.path.join(work, "src.img")
        _fx_mkfs(tree, src, "16384")

        # 1. with a rogue *.rbin present, the build must refuse
        from hrpatch import slim as _slim
        bad = src + ".bad"; shutil.copyfile(src, bad)
        tf = os.path.join(work, "x.rbin"); open(tf, "wb").write(b"!Rbn\x00")
        _dbgw(bad, f'write {_dq(tf)} /usr/Evil/Firmware/UpdateImage.rbin\nquit\n')
        try:
            neutralize.assert_no_rbin(bad)
        except RuntimeError:
            pass
        else:
            raise AssertionError("assert_no_rbin did NOT catch a planted *.rbin")

        # 2. neutralize the clean image
        rep = neutralize.neutralize(src)
        got = _slim.capture_metadata(src)
        assert "/usr/sbin/az01-update" in rep["stubbed"], rep
        assert "/usr/sbin/az01-data-mkfs" in rep["stubbed"], rep
        # stub content is the no-op
        import subprocess as _s
        body = _s.run(["debugfs","-R",'cat /usr/sbin/az01-update',src],
                      capture_output=True, text=True).stdout
        assert "exit 0" in body and "real updater" not in body, body
        # enable link dropped, unit file kept
        assert "/etc/systemd/system/multi-user.target.wants/touch-fw-update.service" in rep["dropped_links"]
        assert "/etc/systemd/system/touch-fw-update.service" in got
        # az01-reset-bootcount stubbed (fails under HG04) and its enable link dropped
        assert "/usr/bin/az01-reset-bootcount" in rep["stubbed"], rep
        assert "/etc/systemd/system/multi-user.target.wants/az01-reset-bootcount.service" in rep["dropped_links"]
        rb = _s.run(["debugfs","-R",'cat /usr/bin/az01-reset-bootcount',src],
                    capture_output=True, text=True).stdout
        assert "exit 0" in rb and "write bootcount" not in rb, rb
        # DFU SysEx stripped
        q = _s.run(["debugfs","-R",'cat /usr/Evil/Assignments/HG04_Control_Surface_MIDI_1_Device.qml',src],
                   capture_output=True, text=True).stdout
        assert "1A 72" not in q, q
        print("OK neutralize: rbin refused; az01-update/az01-data-mkfs stubbed; touch-fw link "
              "dropped; DFU SysEx stripped")

        # 3. a required component missing must fail loudly
        tree2 = os.path.join(work, "src2"); os.makedirs(os.path.join(tree2, "usr/bin"))
        open(os.path.join(tree2, "usr/bin/x"), "wb").write(b"x")
        src2 = os.path.join(work, "src2.img")
        _fx_mkfs(tree2, src2, "2048")
        try:
            neutralize.neutralize(src2)
        except RuntimeError:
            print("OK neutralize_required_missing: build fails if a stub target is absent")
        else:
            raise AssertionError("neutralize did NOT fail when a required component was absent")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def _mk_ext4(src_tree, path, blocks="16384"):
    import subprocess
    _fx_mkfs(src_tree, path, blocks)

DATA_PARTUUID = "931ad49d-ad59-0849-833a-9bf00af5b60e"   # the real MX5/Flex data PARTUUID

def _write_real_data_units(tree, data_mp, data_unit_name, extra_bind=None):
    """Write the data layout VERBATIM in the real form (v5.7 review item 3): the data
    mount unit has NO Type= line and is matched only by its PARTUUID; overlayfs-setup uses
    `RequiresMountsFor=/tmp <data>`; the overlays are driven by /etc/az01/overlayfs.conf
    (systemd-tmpfiles), not by a direct data dependency."""
    sd = "etc/systemd/system"
    for d in ("boot", sd, sd + "/local-fs.target.wants", "usr/sbin", "etc/az01"):
        os.makedirs(os.path.join(tree, d), exist_ok=True)
    # data mount unit — NO Type=, matched by PARTUUID; Requires az01-internal-mkfs
    _fx_write_text(os.path.join(tree, sd), data_unit_name,
        f"[Unit]\nDescription=Mount {data_mp}\nDefaultDependencies=no\n"
        "Requires=az01-internal-mkfs.service\nRequiresMountsFor=/media\n"
        "Conflicts=umount.target\nAfter=az01-internal-mkfs.service\n"
        "Before=local-fs.target umount.target\n\n"
        f"[Mount]\nWhat=PARTUUID={DATA_PARTUUID}\nWhere={data_mp}\n\n"
        "[Install]\nWantedBy=local-fs.target\n")
    _fx_symlink(f"../{data_unit_name}",
                os.path.join(tree, sd, "local-fs.target.wants"), data_unit_name)
    # the real overlays: etc.mount/var.mount Require overlayfs-setup; upperdirs on data
    ov = ("[Unit]\nDescription=Writable {mp} via OverlayFS\nDefaultDependencies=no\n"
          "Requires=overlayfs-setup.service\nConflicts=umount.target\n"
          "After=overlayfs-setup.service\nBefore=local-fs.target umount.target\n\n"
          "[Mount]\nWhat=overlay\nWhere={mp}\nType=overlay\n"
          "Options=lowerdir={mp},upperdir=" + data_mp + "/system{mp}/overlay,"
          "workdir=" + data_mp + "/system{mp}/.work\n\n[Install]\nWantedBy=local-fs.target\n")
    open(os.path.join(tree, sd, "etc.mount"), "w").write(ov.format(mp="/etc"))
    open(os.path.join(tree, sd, "var.mount"), "w").write(ov.format(mp="/var"))
    # overlayfs-setup.service: RequiresMountsFor=/tmp <data> (item 6: keep /tmp on strip)
    open(os.path.join(tree, sd, "overlayfs-setup.service"), "w").write(
        "[Unit]\nDescription=Setup directories for overlayfs mounts\n"
        f"RequiresMountsFor=/tmp {data_mp}\nDefaultDependencies=no\n"
        "Conflicts=shutdown.target\nRefuseManualStop=yes\n\n"
        "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
        "ExecStart=/bin/systemd-tmpfiles --create --remove /etc/az01/overlayfs.conf\n")
    # the real overlayfs.conf (systemd-tmpfiles) — upper/work dirs on the data mountpoint
    open(os.path.join(tree, "etc/az01/overlayfs.conf"), "w").write(
        f"d {data_mp}/system/etc/overlay 0755 root root -\n"
        f"D {data_mp}/system/etc/.work 0755 root root -\n\n"
        f"d {data_mp}/system/var/overlay 0755 root root -\n"
        f"R {data_mp}/system/var/overlay/run\n"
        f"D {data_mp}/system/var/.work 0755 root root -\n")
    # az01-internal-mkfs references the PARTUUID device directly
    open(os.path.join(tree, "usr/sbin/az01-internal-mkfs"), "w").write(
        "#!/bin/sh\ndevice=/dev/disk/by-partuuid/" + DATA_PARTUUID + "\n"
        '/sbin/e2label "$device" >/dev/null\nret=$?\n'
        'if test $ret = 1\nthen\n    mkfs.ext4 -L az01-internal "$device"\n    ret=$?\nfi\n'
        "exit $ret\n")
    if extra_bind:
        # a unit that BIND-mounts the data path (What=<data_mp>) — Flex's
        # media-az01\\x2dinternal.mount (v5.7 review item 5)
        _fx_write_text(os.path.join(tree, sd), extra_bind,
            f"[Unit]\nDescription=Bind {data_mp} to /media/az01-internal\n"
            f"DefaultDependencies=no\nRequiresMountsFor={data_mp}\nAfter={data_unit_name}\n"
            "Before=local-fs.target\n\n"
            f"[Mount]\nWhat={data_mp}\nWhere=/media/az01-internal\nOptions=bind\n\n"
            "[Install]\nWantedBy=local-fs.target\n")

def _mk_hybrid_tree(work, name="src"):
    """A Flex-like rootfs tree in the REAL unit form: data.mount (no Type=, matched by
    PARTUUID, Where=/data), the overlays + overlayfs.conf + overlayfs-setup, a bind unit
    that remounts /data onto /media/az01-internal (item 5), /data/Evil, and /boot."""
    tree = os.path.join(work, name)
    DMP = "/data"
    _write_real_data_units(tree, DMP, "data.mount",
                           extra_bind="media-az01\\x2dinternal.mount")
    os.makedirs(os.path.join(tree, "data/Evil"), exist_ok=True)
    open(os.path.join(tree, "boot/zImage"), "wb").write(b"KERNEL" * 100)
    open(os.path.join(tree, "boot/rk3288-az05-hg04.dtb"), "wb").write(b"DTB" * 100)
    open(os.path.join(tree, "boot/boot.scr.uimg"), "wb").write(b"BOOTSCR" * 10)
    open(os.path.join(tree, "boot/rk3288-az01b.dtbo"), "wb").write(b"AZ01B-OVERLAY" * 23 + b"\x00\x01")
    open(os.path.join(tree, "data/Evil/evil.db"), "wb").write(b"db")
    return tree, DMP

WITH_BOARD_OVERLAY = True          # tests/test_check.py turns this off to make an MX5 rootfs without it
STOCK_BOARD_OVERLAY = b"\xd0\x0d\xfe\xed" + b"az01b-overlay-stand-in" * 13 + b"\x00" * 11     # 301 bytes

def test_hybrid_guards():
    """The hybrid build guards: boot layout (kernel+DTB in /boot, no extlinux, no loose
    boot files in /) and DATA ISOLATION via the bind-mount choke point (v5.6 review items
    1+2) — mask the data mount, strip every dependency on it, bind STAGE/hybrid onto the
    data mountpoint. The failed overlay-remap approach is replaced."""
    for t in ("mke2fs", "debugfs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP hybrid_guards: {t} not found"); return
    from hrpatch import hybrid
    import subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        tree, DMP = _mk_hybrid_tree(work)
        good = os.path.join(work, "good.img"); _mk_ext4(tree, good)

        # before isolation, the image is NOT isolated (bind service absent)
        try:
            hybrid.assert_data_isolated(good)
        except RuntimeError:
            pass
        else:
            raise AssertionError("assert_data_isolated passed before isolation")

        rep = hybrid.isolate_data_partition(good)
        subprocess.run(["e2fsck","-fy",good], capture_output=True, text=True)
        assert rep["data_mp"] == DMP, rep
        assert os.path.basename(rep["data_mount_unit"]) == "data.mount", rep
        hybrid.assert_data_isolated(good, data_mp=DMP, data_unit_base="data.mount")
        hybrid.assert_hybrid_boot_layout(good)             # good layout passes
        meta = __import__("hrpatch.slim", fromlist=["slim"]).capture_metadata(good)
        # the data mount unit (data.mount, matched by PARTUUID) is masked; bind svc+script+link exist
        assert hybrid._readlink(good, "/etc/systemd/system/data.mount") == "/dev/null"
        assert hybrid.BIND_SCRIPT in meta and f"/etc/systemd/system/{hybrid.BIND_SERVICE}" in meta
        assert f"/etc/systemd/system/local-fs.target.wants/{hybrid.BIND_SERVICE}" in meta
        # item 4: the bind service Requires the partition's .device unit
        svc = subprocess.run(["debugfs","-R",f'cat /etc/systemd/system/{hybrid.BIND_SERVICE}',good],
                             capture_output=True, text=True).stdout
        assert ".device" in svc and "Requires=" in svc, svc
        # item 6: overlayfs-setup's RequiresMountsFor kept /tmp but dropped the data path
        ovs = subprocess.run(["debugfs","-R",'cat /etc/systemd/system/overlayfs-setup.service',good],
                             capture_output=True, text=True).stdout
        assert "/tmp" in ovs and (DMP + "\n") not in ovs and f" {DMP}" not in ovs, ovs
        # item 5: the bind-mount consumer (What=/data) is ordered After the bind service
        dropin = subprocess.run(["debugfs","-R",
                 'cat "/etc/systemd/system/media-az01\\x2dinternal.mount.d/10-az01-hybrid.conf"', good],
                 capture_output=True, text=True).stdout
        assert hybrid.BIND_SERVICE in dropin, dropin
        print("OK hybrid_guards[isolation]: data.mount masked (by PARTUUID), deps stripped keeping "
              "/tmp, bind svc waits on the .device unit, the /data bind-mount ordered after it")

        # extlinux in /boot -> refused
        ext = os.path.join(work, "ext.img"); shutil.copyfile(good, ext)
        _dbgw(ext, 'mkdir /boot/extlinux\nwrite /dev/null /boot/extlinux/extlinux.conf\nquit\n')
        try:
            hybrid.assert_hybrid_boot_layout(ext)
        except RuntimeError as e:
            assert "extlinux" in str(e), e
        else:
            raise AssertionError("an extlinux.conf in /boot was not caught")

        # a loose zImage in / -> refused
        loose = os.path.join(work, "loose.img"); shutil.copyfile(good, loose)
        tf = os.path.join(work, "z"); open(tf, "wb").write(b"K")
        _dbgw(loose, f'write {_dq(tf)} /zImage\nquit\n')
        try:
            hybrid.assert_hybrid_boot_layout(loose)
        except RuntimeError as e:
            assert "/" in str(e) and "zImage" in str(e), e
        else:
            raise AssertionError("a loose /zImage was not caught")

        # missing /boot/zImage -> refused
        nokern = os.path.join(work, "nokern.img"); shutil.copyfile(good, nokern)
        _dbgw(nokern, 'rm /boot/zImage\nquit\n')
        subprocess.run(["e2fsck","-fy",nokern], capture_output=True, text=True)
        try:
            hybrid.assert_hybrid_boot_layout(nokern)
        except RuntimeError as e:
            assert "missing" in str(e), e
        else:
            raise AssertionError("a missing /boot/zImage was not caught")

        # missing /boot/boot.scr.uimg -> refused (the author pre-Stage-1 review, 2026-12-19)
        noscr = os.path.join(work, "noscr.img"); shutil.copyfile(good, noscr)
        _dbgw(noscr, 'rm /boot/boot.scr.uimg\nquit\n')
        subprocess.run(["e2fsck","-fy",noscr], capture_output=True, text=True)
        try:
            hybrid.assert_hybrid_boot_layout(noscr)
        except RuntimeError as e:
            assert "missing" in str(e) and "boot.scr.uimg" in str(e), e
        else:
            raise AssertionError("a missing /boot/boot.scr.uimg was not caught")
        print("OK hybrid_guards[boot]: boot layout (kernel+DTB+boot.scr.uimg present, no "
              "extlinux, no loose boot files in /) enforced")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_stage0_builder():
    """The Stage 0 builder (item 6): from a recon BACKUP image, produce a Stage 0a image
    with the data partition UNMOUNTED (masked + every dependency stripped — trap 1),
    writable overlays moved to tmpfs, and the data-format scripts stubbed. The flash gate
    proves it is backup + ONLY the Stage 0 change set (--stock) and refuses a tampered
    image; the stock kernel is kept (0a)."""
    for t in ("mke2fs", "debugfs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP stage0_builder: {t} not found"); return
    from hrpatch import backup as BK, recon, stage0 as S0, cli, hybrid
    import io, subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    saved_stdin = sys.stdin; sys.stdin = io.StringIO("")
    saved_pins = set(recon.KNOWN_STOCK_ROOTFS_SHA256)
    try:
        installer, stock_sha = _make_mx5_stock_installer(work, with_mounts=True)
        recon.register_known_stock_rootfs(stock_sha)
        # build the recon backup, then Stage 0a on it
        backup_img = os.path.join(work, "bk.img")
        r = BK.build_recon_backup(installer, backup_img, work=os.path.join(work, "bld"))
        backup_rootfs = r["rootfs_img"]
        out = os.path.join(work, "stage0a.img")
        rep = S0.build_stage0(backup_rootfs, out, mode="0a", work=os.path.join(work, "s0"))
        assert rep["kind"] == "stage0a-recon-rootfs", rep
        DMP = rep["data_mp"]

        DATA_UNIT = "media-az01\\x2dinternal.mount"   # real MX5 name (no Type=, \\x2d)
        # data unmounted invariant holds; the mkfs script is stubbed; overlays on tmpfs
        S0.assert_data_unmounted(out, DMP, DATA_UNIT)
        mkfs = subprocess.run(["debugfs","-R",'cat /usr/sbin/az01-internal-mkfs',out],
                              capture_output=True, text=True).stdout
        assert "exit 0" in mkfs and "mkfs.ext4" not in mkfs, mkfs
        etcm = subprocess.run(["debugfs","-R",'cat /etc/systemd/system/etc.mount',out],
                             capture_output=True, text=True).stdout
        assert S0.TMPFS_ROOT in etcm and DMP + "/" not in etcm, etcm
        # overlayfs.conf re-pointed at tmpfs (item 2): no data-mountpoint path remains
        ovc = subprocess.run(["debugfs","-R",'cat /etc/az01/overlayfs.conf',out],
                             capture_output=True, text=True).stdout
        assert S0.TMPFS_ROOT in ovc and DMP + "/" not in ovc, ovc
        assert hybrid._readlink(out, f"/etc/systemd/system/{DATA_UNIT}") == "/dev/null"

        # the genuine Stage 0a image passes the --stock flash gate (reaches the prompt)
        S0.assert_stage0_matches_stock(out, installer, mode="0a")
        rc = cli.main(["flash-rootfs", out, "--stock", installer])
        assert rc == 1, ("genuine Stage 0a + --stock should reach the FLASH prompt (rc 1)", rc)
        # without --stock it is refused (can't prove it's backup + only Stage 0 changes)
        rc2 = cli.main(["flash-rootfs", out])
        assert rc2 == 2, ("Stage 0 flash without --stock must be refused", rc2)

        # tamper: add an extra file -> the tree no longer matches backup+stage0
        tam = os.path.join(work, "tam.img"); shutil.copyfile(out, tam)
        shutil.copyfile(out + recon.FLASH_SIDECAR_SUFFIX, tam + recon.FLASH_SIDECAR_SUFFIX)
        tf = os.path.join(work, "x"); open(tf, "wb").write(b"evil")
        _dbgw(tam, f'write {_dq(tf)} /usr/bin/implant\nquit\n')
        subprocess.run(["e2fsck","-fy",tam], capture_output=True, text=True)
        # fix the sidecar sha so only the tree-compare (not a hash) can catch it
        open(tam + recon.FLASH_SIDECAR_SUFFIX, "w").write(__import__("json").dumps(
            {"kind":"stage0a-recon-rootfs","flash_ready":False,
             "sha256":recon.sha256_file(tam),"size":os.path.getsize(tam),"ext4":True}))
        rc3 = cli.main(["flash-rootfs", tam, "--stock", installer])
        assert rc3 == 2, ("a tampered Stage 0 image must be refused even with --stock", rc3)

        # a data-mountpoint dependency re-added -> assert_data_unmounted must fail (trap 1)
        dep = os.path.join(work, "dep.img"); shutil.copyfile(out, dep)
        tf2 = os.path.join(work, "u"); open(tf2, "w").write(
            f"[Unit]\nRequiresMountsFor={DMP}\n[Service]\nExecStart=/bin/true\n")
        _dbgw(dep, f'write {_dq(tf2)} /etc/systemd/system/sneaky.service\nquit\n')
        subprocess.run(["e2fsck","-fy",dep], capture_output=True, text=True)
        try:
            S0.assert_data_unmounted(dep, DMP, DATA_UNIT)
        except RuntimeError:
            pass
        else:
            raise AssertionError("assert_data_unmounted did not catch a re-added data-mount dependency")
        print("OK stage0_builder: Stage 0a = backup + {data unmounted (masked+deps stripped), "
              "overlays->tmpfs, mkfs no-op}; --stock flash gate accepts the genuine image and "
              "refuses a tampered one; a re-added data-mount dependency is caught")
    finally:
        sys.stdin = saved_stdin
        recon.KNOWN_STOCK_ROOTFS_SHA256.clear(); recon.KNOWN_STOCK_ROOTFS_SHA256.update(saved_pins)
        shutil.rmtree(work, ignore_errors=True)

def test_stage0b_app_enable_link_drop():
    """Stage 0b change-list item (the author + their local assistant, 2026-12-19): drop the HeadRush app's
    systemd enable link multi-user.target.wants/evil.service so the app cannot auto-start
    on the untested 6.1 kernel. drop_app_enable_link removes the .wants link(s) only, not
    evil.service itself; evil.service and non-.wants references are left intact. (0a is
    frozen + approved, so this applies in 0b only; build_stage0 mode '0b' is not built yet.)"""
    for t in ("mke2fs", "debugfs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP stage0b_app_enable_link_drop: {t} not found"); return
    from hrpatch import stage0 as S0
    import subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        tree = os.path.join(work, "t")
        for d in ("etc/systemd/system/multi-user.target.wants",
                  "lib/systemd/system/multi-user.target.wants", "lib/systemd/system"):
            os.makedirs(os.path.join(tree, d), exist_ok=True)
        # the real app unit + two enable links (/etc and /lib), plus a decoy we must keep
        open(os.path.join(tree, "lib/systemd/system/evil.service"), "wb").write(
            b"[Service]\nExecStart=/usr/Evil/runevil\n")
        open(os.path.join(tree, "lib/systemd/system/keepme.service"), "wb").write(b"[Service]\n")
        img = os.path.join(work, "img.img"); _mk_ext4(tree, img)
        # add the two symlink enable links + a non-.wants symlink to evil.service (must survive)
        _dbgw(img, (
            'symlink /etc/systemd/system/multi-user.target.wants/evil.service '
            '/lib/systemd/system/evil.service\n'
            'symlink /lib/systemd/system/multi-user.target.wants/evil.service '
            '/lib/systemd/system/evil.service\n'
            'symlink /etc/systemd/system/evil.service /lib/systemd/system/evil.service\n'
            'quit\n'))
        subprocess.run(["e2fsck","-fy",img], capture_output=True, text=True)

        rep = {}
        removed = S0.drop_app_enable_link(img, rep)
        subprocess.run(["e2fsck","-fy",img], capture_output=True, text=True)
        assert sorted(removed) == [
            "/etc/systemd/system/multi-user.target.wants/evil.service",
            "/lib/systemd/system/multi-user.target.wants/evil.service"], removed
        meta = __import__("hrpatch.slim", fromlist=["slim"]).capture_metadata(img)
        # both .wants links gone; evil.service itself + the non-.wants alias + decoy kept
        assert "/etc/systemd/system/multi-user.target.wants/evil.service" not in meta
        assert "/lib/systemd/system/multi-user.target.wants/evil.service" not in meta
        assert "/lib/systemd/system/evil.service" in meta
        assert "/etc/systemd/system/evil.service" in meta           # non-.wants alias survives
        assert "/lib/systemd/system/keepme.service" in meta
        # idempotent: a second run removes nothing
        rep2 = {}
        assert S0.drop_app_enable_link(img, rep2) == []
        print("OK stage0b_app_enable_link_drop: multi-user.target.wants/evil.service (/etc + /lib) "
              "removed; evil.service + non-.wants refs kept; idempotent")
    finally:
        shutil.rmtree(work, ignore_errors=True)

FLEX_VER = "6.1.139-inmusic-2025-05-19-rt51"

def _mk_flex_rootfs(work, name="flex", zimage=b"FLEX61KERNEL" * 600):
    """A tiny Flex-like rootfs ext4 image: /boot/zImage (the 6.1 kernel stand-in), the
    HG12 DTB (which 0b must NOT ship), and /usr/lib/modules/<ver> with a few 'signed'
    .ko (bytes ending in the appended-signature marker) plus modules.* index files."""
    tree = os.path.join(work, name)
    mdir = os.path.join(tree, "usr/lib/modules", FLEX_VER, "kernel/sound/soc/rockchip")
    os.makedirs(mdir, exist_ok=True)
    os.makedirs(os.path.join(tree, "boot"), exist_ok=True)
    open(os.path.join(tree, "boot/zImage"), "wb").write(zimage)
    open(os.path.join(tree, "boot/rk3288-az05-hg12.dtb"), "wb").write(b"HG12DTB" * 100)
    sig = b"~Module signature appended~\n"
    for ko in ("snd-soc-rockchip-i2s.ko", "snd-soc-inmusic-jp07.ko", "snd-soc-inmusic-nh08.ko"):
        open(os.path.join(mdir, ko), "wb").write(b"\x7fELF" + os.urandom(200) + sig)
    mroot = os.path.join(tree, "usr/lib/modules", FLEX_VER)
    for idx, body in (("modules.dep", "kernel/sound/soc/rockchip/snd-soc-rockchip-i2s.ko:\n"),
                      ("modules.alias", "alias snd:card snd-soc-rockchip-i2s\n"),
                      ("modules.order", "kernel/sound/soc/rockchip/snd-soc-rockchip-i2s.ko\n"),
                      ("modules.builtin", "")):
        open(os.path.join(mroot, idx), "w").write(body)
    img = os.path.join(work, name + "-rootfs.img")
    _mk_ext4(tree, img)
    return img

def test_stage0b_builder():
    """Stage 0b (the author items 6–9): the SAME 0a change set PLUS the Flex 6.1 kernel, the full
    /usr/lib/modules/<ver> tree copied BYTE-FOR-BYTE (signed .ko + modules.* indexes), the
    app enable link removed, and the probe wired — keeping the HG04 DTB (never the HG12).
    The exact-match flash gate (0b) compares every module against the Flex installer's
    copy; a stripped/extra/missing module or a shipped HG12 DTB is refused."""
    for t in ("mke2fs", "debugfs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP stage0b_builder: {t} not found"); return
    from hrpatch import backup as BK, recon, stage0 as S0, cli, hybrid
    import io, subprocess, json
    work = tempfile.mkdtemp(prefix="hrtest-")
    saved_stdin = sys.stdin; sys.stdin = io.StringIO("")
    saved_pins = set(recon.KNOWN_STOCK_ROOTFS_SHA256)
    saved_carve = S0.flex_rootfs_from_installer
    try:
        installer, stock_sha = _make_mx5_stock_installer(work, with_mounts=True)
        recon.register_known_stock_rootfs(stock_sha)
        backup_img = os.path.join(work, "bk.img")
        r = BK.build_recon_backup(installer, backup_img, work=os.path.join(work, "bld"))
        backup_rootfs = r["rootfs_img"]
        flex_rootfs = _mk_flex_rootfs(work)

        out = os.path.join(work, "stage0b.img")
        rep = S0.build_stage0(backup_rootfs, out, mode="0b", work=os.path.join(work, "s0"),
                              flex_rootfs=flex_rootfs)
        assert rep["kind"] == "stage0b-recon-rootfs", rep
        DMP = rep["data_mp"]; DATA_UNIT = "media-az01\\x2dinternal.mount"

        # 0a invariants still hold in 0b
        S0.assert_data_unmounted(out, DMP, DATA_UNIT)
        # kernel swapped byte-for-byte; HG04 kept; HG12 NOT shipped; modules present; probe wired
        S0.assert_stage0b_kernel_modules(out, flex_rootfs)
        meta = __import__("hrpatch.slim", fromlist=["slim"]).capture_metadata(out)
        assert S0.BOOT_ZIMAGE in meta and S0.EXPECTED_HG04_DTB in meta
        assert S0.FLEX_HG12_DTB not in meta, "0b must not ship the HG12 DTB"
        assert any(p.endswith(".ko") for p in meta if p.startswith(S0.FLEX_MODULES_DIR + "/"))
        assert S0.PROBE_COLLECT_PATH in meta and S0.PROBE_DROPIN in meta
        # (the Flex kernel byte-for-byte check is covered by assert_stage0b_kernel_modules)
        print("OK stage0b_builder[build]: Flex kernel + modules byte-for-byte, HG04 kept, HG12 "
              "absent, app enable link removed, probe wired; data still unmounted")

        # ---- the 0b flash gate, with the Flex carve monkeypatched to our fixture ----
        S0.flex_rootfs_from_installer = lambda inst, out_img, work=None: (
            shutil.copyfile(flex_rootfs, out_img) or out_img)
        S0.assert_stage0_matches_stock(out, installer, mode="0b", flex_installer="DUMMY_FLEX")
        # CLI: 0b flash needs BOTH --stock and --flex
        rc_noflex = cli.main(["flash-rootfs", out, "--stock", installer])
        assert rc_noflex == 2, ("0b flash without --flex must be refused", rc_noflex)
        rc_ok = cli.main(["flash-rootfs", out, "--stock", installer, "--flex", "DUMMY_FLEX"])
        assert rc_ok == 1, ("genuine 0b + --stock + --flex should reach the FLASH prompt", rc_ok)

        # tamper 1: strip a module's signature bytes -> gate + assert refuse
        tam = os.path.join(work, "tam.img"); shutil.copyfile(out, tam)
        shutil.copyfile(out + recon.FLASH_SIDECAR_SUFFIX, tam + recon.FLASH_SIDECAR_SUFFIX)
        ko = sorted(p for p in meta if p.endswith("snd-soc-rockchip-i2s.ko"))[0]
        short = os.path.join(work, "short.ko"); open(short, "wb").write(b"\x7fELFstripped")
        _dbgw(tam, f'rm {ko}\nwrite {_dq(short)} {ko}\nquit\n')
        subprocess.run(["e2fsck","-fy",tam], capture_output=True, text=True)
        try:
            S0.assert_stage0b_kernel_modules(tam, flex_rootfs)
        except RuntimeError as e:
            assert "byte-identical" in str(e), e
        else:
            raise AssertionError("a stripped module was not caught")
        open(tam + recon.FLASH_SIDECAR_SUFFIX, "w").write(json.dumps(
            {"kind":"stage0b-recon-rootfs","flash_ready":False,
             "sha256":recon.sha256_file(tam),"size":os.path.getsize(tam),"ext4":True}))
        rc_tam = cli.main(["flash-rootfs", tam, "--stock", installer, "--flex", "DUMMY_FLEX"])
        assert rc_tam == 2, ("a stripped-module 0b image must be refused", rc_tam)

        # tamper 2: ship the HG12 DTB -> refused
        hg12 = os.path.join(work, "hg12.img"); shutil.copyfile(out, hg12)
        dtf = os.path.join(work, "d"); open(dtf, "wb").write(b"HG12")
        _dbgw(hg12, f'write {_dq(dtf)} {S0.FLEX_HG12_DTB}\nquit\n')
        subprocess.run(["e2fsck","-fy",hg12], capture_output=True, text=True)
        try:
            S0.assert_stage0b_kernel_modules(hg12, flex_rootfs)
        except RuntimeError as e:
            assert "HG12" in str(e), e
        else:
            raise AssertionError("shipping the HG12 DTB was not caught")
        print("OK stage0b_builder[gate]: --stock+--flex accepts the genuine 0b image; a stripped "
              "module and a shipped HG12 DTB are both refused")
    finally:
        S0.flex_rootfs_from_installer = saved_carve
        sys.stdin = saved_stdin
        recon.KNOWN_STOCK_ROOTFS_SHA256.clear(); recon.KNOWN_STOCK_ROOTFS_SHA256.update(saved_pins)
        shutil.rmtree(work, ignore_errors=True)

def test_stage0b_probe_cannot_block_disk():
    """v6.0 review item 1 + independent review (a), updated for v6.1 review item 1: the probe must never stop
    the main backup disk from appearing. The guarantee is ORDERING — no audio module loads before
    the disk is up: the collector does NO modprobe and runs as its OWN oneshot unit bounded by
    systemd's TimeoutStartSec (NOT a `timeout` command — stock BusyBox has none), pulled in by the
    backup drop-in with Wants=/After= (not Requires=), so a collector failure never stops the
    gadget; udev autoload is blocked by a /usr/lib/modprobe.d install rule; and audio is loaded
    only by a delayed timer service that nothing waits on, also systemd-bounded and ordered after
    the gadget. No on-device script may call `timeout`. The extra probe LUN is additive: if its
    RAM file is missing the eMMC disk still comes up (guarded hook)."""
    for t in ("mke2fs", "debugfs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP stage0b_probe_cannot_block_disk: {t} not found"); return
    if not shutil.which("sh"):
        print("SKIP stage0b_probe_cannot_block_disk: no POSIX sh"); return
    from hrpatch import backup as BK, recon, stage0 as S0
    import io, subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    saved_pins = set(recon.KNOWN_STOCK_ROOTFS_SHA256)
    try:
        installer, stock_sha = _make_mx5_stock_installer(work, with_mounts=True)
        recon.register_known_stock_rootfs(stock_sha)
        r = BK.build_recon_backup(installer, os.path.join(work, "bk.img"),
                                  work=os.path.join(work, "bld"))
        flex_rootfs = _mk_flex_rootfs(work)
        out = os.path.join(work, "stage0b.img")
        S0.build_stage0(r["rootfs_img"], out, mode="0b", work=os.path.join(work, "s0"),
                        flex_rootfs=flex_rootfs)

        def cat(p): return subprocess.run(["debugfs","-R",f'cat {p}',out],
                                          capture_output=True, text=True).stdout
        # (a) ordering: the collector loads NO module and calls NO `timeout` command; it is its
        #     own oneshot bounded by systemd; the drop-in pulls it in with Wants=/After= (not
        #     Requires=) and carries no ExecStartPre/timeout.
        collector = cat(S0.PROBE_COLLECT_PATH)
        assert "modprobe" not in collector, "collector must not modprobe"
        # no `timeout` COMMAND (comment-aware: the scripts mention the word in comments)
        assert not S0._uses_timeout_command(collector), "no `timeout` command (stock has no applet)"
        collect_svc = cat(f"/etc/systemd/system/{S0.PROBE_COLLECT_SERVICE}")
        assert "TimeoutStartSec=" in collect_svc, "collector oneshot must be systemd-bounded"
        assert "After=local-fs.target" in collect_svc, "collector must read /proc/mounts after overlays"
        dropin = cat(S0.PROBE_DROPIN)
        assert f"Wants={S0.PROBE_COLLECT_SERVICE}" in dropin, dropin
        assert f"After={S0.PROBE_COLLECT_SERVICE}" in dropin, dropin
        assert "Requires=" not in dropin, "drop-in must Wants=, not Requires=, the collector"
        assert "ExecStartPre" not in dropin and not S0._uses_timeout_command(dropin), dropin
        svc = cat(f"/etc/systemd/system/{S0.AUDIO_PROBE_SERVICE}")
        assert "WantedBy" not in svc and "Before=" not in svc, "nothing may wait on the audio probe"
        assert "TimeoutStartSec=" in svc, "audio probe must be systemd-bounded (no `timeout` cmd)"
        assert f"After={S0.BACKUP_SERVICE}" in svc, "audio probe must be ordered after the gadget"
        assert f"ConditionPathExists={S0.PROBE_LUN_FILE}" in svc, "audio must gate on the probe LUN"
        # the audio script loads modprobe directly (no `timeout`) with a settle sleep before each
        audio = cat(S0.AUDIO_PROBE_PATH)
        assert not S0._uses_timeout_command(audio), "audio script must not call `timeout`"
        assert "modprobe --ignore-install" in audio, audio
        assert "sleep 5" in audio, "a settle sleep must precede each load (v6.1 item 3)"
        # the blacklist blocks udev autoload of all three HG04 audio modules, in the
        # always-present /usr/lib/modprobe.d (stock has no /etc/modprobe.d)
        assert S0.AUDIO_BLACKLIST.startswith("/usr/lib/modprobe.d/"), S0.AUDIO_BLACKLIST
        bl = cat(S0.AUDIO_BLACKLIST)
        for m in S0.AUDIO_MODS:
            assert f"install {m} /bin/true" in bl, (m, bl)
        # the delayed probe is >= 3 minutes out (PANIC_TIMEOUT=1 evidence window)
        tmr = cat(f"/etc/systemd/system/{S0.AUDIO_PROBE_TIMER}")
        assert "OnBootSec=180" in tmr, tmr
        # the audio probe flushes the reserved region BEFORE each load (for a LIVE read)
        assert "ABOUT TO LOAD" in audio

        # (b) the extra probe LUN is additive: run the REAL gadget script in test mode with
        #     AZ01_EXTRA_LUN_FILE pointing at (1) a MISSING file -> main eMMC disk still READY
        #     luns=1; (2) an existing file -> luns=2.
        sb, udc = _fake_sysblock(True), _fake_udc(True)
        missing = os.path.join(work, "nope.img")
        tok_missing, _ = _run_expose(sb, udc, extra_setup=f'export AZ01_EXTRA_LUN_FILE="{missing}"')
        assert tok_missing.startswith("READY") and "luns=1" in tok_missing, \
            ("a missing probe file must NOT block the main disk", tok_missing)
        present = os.path.join(work, "probe.img"); open(present, "wb").write(b"\0" * 4096)
        tok_present, _ = _run_expose(sb, udc, extra_setup=f'export AZ01_EXTRA_LUN_FILE="{present}"')
        assert tok_present.startswith("READY") and "luns=2" in tok_present, \
            ("a present probe file must be exposed as an extra read-only LUN", tok_present)
        print("OK stage0b_probe_cannot_block_disk: ordering guarantee (no module before disk) + "
              "udev blacklist + 3-min delayed isolated audio probe; a missing probe file leaves "
              "the main disk READY (luns=1), a present one adds a 2nd read-only LUN (luns=2)")
    finally:
        recon.KNOWN_STOCK_ROOTFS_SHA256.clear(); recon.KNOWN_STOCK_ROOTFS_SHA256.update(saved_pins)
        shutil.rmtree(work, ignore_errors=True)

def test_scripts_use_only_stock_commands():
    """v6.1 review item 2 — the test that WOULD have caught the missing `timeout` applet. Every
    command the on-device scripts invoke must exist in the stock rootfs, resolved from the BusyBox
    applet TABLE (not a word search) plus real files on PATH. Builds a tiny rootfs with a fake
    busybox carrying a known applet table (no `timeout`) and a real /usr/bin/systemctl, then:
      * busybox_applets() parses the table (and excludes `timeout`);
      * the real v6.2 on-device scripts pass (every bare head has a busybox symlink on PATH, and
        systemctl is a real file);
      * the v6.1 bug `busybox timeout` is REFUSED — as a bare command AND inside a unit
        `ExecStartPre=... sh -c '...'` (v6.2 review item 1: the word after `busybox` is checked
        against the applet table; unit files are checked too);
      * a bare command that is ONLY an applet name but has NO file/link on PATH is REFUSED
        (v6.2 review item 2 — require a file/link, not just an applet name);
      * the quote-aware extractor does not leak words from quoted strings / arithmetic, and does
        find a command inside $(...) and after `if`."""
    for t in ("mke2fs", "debugfs"):
        if not shutil.which(t):
            print(f"SKIP scripts_use_only_stock_commands: {t} not found"); return
    from hrpatch import stage0 as S0
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        # the applet table: `[`,`[[` then the applets the real scripts use (NO `timeout`)
        applets = ["[", "[[", "basename", "cat", "date", "dd", "dmesg", "grep", "head", "ln",
                   "lsmod", "mkdir", "modprobe", "mount", "mountpoint", "rm", "rmdir", "sleep",
                   "tail", "tr", "truncate", "umount", "uname"]
        table = b"\x00".join(a.encode() for a in applets) + b"\x00"
        tree = os.path.join(work, "root")
        os.makedirs(os.path.join(tree, "usr/bin"), exist_ok=True)
        os.makedirs(os.path.join(tree, "usr/sbin"), exist_ok=True)
        # fake busybox: padding, the anchored table, more padding
        open(os.path.join(tree, "usr/bin/busybox"), "wb").write(
            b"\x7fELF" + os.urandom(4096) + table + os.urandom(256))
        # busybox symlinks on PATH for each applet (as stock has them) — a bare command now needs
        # a file/link, not just an applet name. `modprobe` goes in sbin like stock.
        for a in applets:
            if a in ("[", "[["):
                continue
            d = "usr/sbin" if a in ("modprobe", "mountpoint") else "usr/bin"
            try:
                _fx_symlink("busybox", os.path.join(tree, d), a)
            except FileExistsError:
                pass
        # systemctl is a REAL file on PATH, not a busybox applet
        open(os.path.join(tree, "usr/bin/systemctl"), "wb").write(b"\x7fELF systemd\n")
        img = os.path.join(work, "root.img")
        _mk_ext4(tree, img)

        ap = S0.busybox_applets(img)
        assert "cat" in ap and "modprobe" in ap and "timeout" not in ap, sorted(ap)

        scripts = [(n, open(os.path.join(os.path.dirname(__file__), "..",
                                          "hrpatch/assets", n)).read(), "shell")
                   for n in ("az01-probe-collect.sh", "az01-audio-probe.sh", "az01-backup.sh")]
        S0.assert_scripts_use_only_stock_commands(img, scripts)  # must not raise

        # the v6.1 bug, as a bare command AND inside a unit sh -c, must now be REFUSED and named
        for label, kind, body in (
                ("bad.sh", "shell", "#!/bin/sh\nbusybox timeout 5 modprobe x\n"),
                ("bad.service", "unit",
                 "[Service]\nExecStartPre=-/bin/sh -c 'busybox timeout 20 /x.sh'\n")):
            try:
                S0.assert_scripts_use_only_stock_commands(img, [(label, body, kind)])
                assert False, f"`busybox timeout` must be refused ({label})"
            except RuntimeError as e:
                assert "timeout" in str(e), e

        # a bare command present ONLY in the applet table but with NO file/link on PATH is refused
        try:
            S0.assert_scripts_use_only_stock_commands(
                img, [("noio.sh", "#!/bin/sh\nxxd /x\n", "shell")], extra_applets=("xxd",))
            assert False, "a bare command with no file/link on PATH must be refused"
        except RuntimeError as e:
            assert "xxd" in str(e) and "PATH" in str(e), e

        # v6.3 gap 2: the word after `exec` (and `exec busybox`) is checked
        for body in ("#!/bin/sh\nexec timeout 5 x\n", "#!/bin/sh\nexec busybox timeout 5 x\n"):
            try:
                S0.assert_scripts_use_only_stock_commands(img, [("ex.sh", body, "shell")])
                assert False, f"`exec`-prefixed timeout must be refused: {body!r}"
            except RuntimeError as e:
                assert "timeout" in str(e), e
        assert S0._shell_command_reqs("exec timeout 5 x") == {("cmd", "timeout")}
        assert ("applet", "timeout") in S0._shell_command_reqs("exec busybox timeout 5 x")

        # v6.3 gap 1: an absolute Exec path through a usrmerge link (/bin → /usr/bin) resolves
        S0.assert_scripts_use_only_stock_commands(
            img, [("ok.service", "[Service]\nExecStart=/bin/mkdir -p /run/x\n", "unit")])
        try:
            S0.assert_scripts_use_only_stock_commands(
                img, [("bad.service", "[Service]\nExecStart=/bin/nonesuch -p /x\n", "unit")])
            assert False, "a missing absolute Exec path must be refused"
        except RuntimeError as e:
            assert "nonesuch" in str(e), e

        # v6.3 gap 3: a rootfs with no busybox is REFUSED (not silently skipped)
        noroot = os.path.join(work, "nobusybox"); os.makedirs(os.path.join(noroot, "usr/bin"))
        open(os.path.join(noroot, "usr/bin/systemctl"), "wb").write(b"\x7fELF\n")
        noimg = os.path.join(work, "nobb.img"); _mk_ext4(noroot, noimg)
        try:
            S0.assert_scripts_use_only_stock_commands(noimg, [("s.sh", "#!/bin/sh\ncat /x\n", "shell")])
            assert False, "a rootfs with no busybox must be refused"
        except RuntimeError as e:
            assert "applet table" in str(e), e

        # extractor hygiene: quoted words / arithmetic don't leak; $(...) and `if` heads are found
        cmds = S0._script_commands(
            '#!/bin/sh\n'
            'echo "this quoted text has cat dd timeout words"\n'
            'x=$((AUDIO * 1024))\n'
            'd="stamp $(date) end"\n'
            'if modprobe foo; then grep x < "$y"; fi\n')
        # echo is a builtin (dropped); date (in $(...)), modprobe (after if), grep (after then)
        assert cmds == {"date", "modprobe", "grep"}, cmds
        assert "cat" not in cmds and "dd" not in cmds and "timeout" not in cmds \
            and "AUDIO" not in cmds, cmds
        print("OK scripts_use_only_stock_commands: applet table parsed (no `timeout`); real v6.2 "
              "scripts pass; `busybox timeout` refused as a command AND in a unit sh -c; an "
              "applet-only-no-link command refused; quote/arith-aware extractor clean")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_az01_backup_data_unmounted():
    """Item 7 / Stage-0a trap 2: az01-backup.sh must report the TRUE state when the data
    partition was never mounted (a Stage 0 image) — DATA_LIVE=0 (consistent), not a false
    DATA-LIVE. Ships a `mountpoint` STAND-IN on PATH so the test runs even where the system
    has no `mountpoint` (macOS): the shim reports a path mounted iff it's in FAKE_MOUNTS,
    so both the unmounted and the mounted-and-unpausable branches can be exercised."""
    import subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        # mountpoint stand-in: `mountpoint -q <path>` exits 0 iff <path> is in $FAKE_MOUNTS
        shimdir = os.path.join(work, "bin"); os.makedirs(shimdir)
        shim = os.path.join(shimdir, "mountpoint")
        open(shim, "w").write(
            '#!/bin/sh\np=""\nfor a in "$@"; do case "$a" in -*) ;; *) p="$a" ;; esac; done\n'
            'for m in ${FAKE_MOUNTS:-}; do [ "$m" = "$p" ] && exit 0; done\nexit 1\n')
        os.chmod(shim, 0o755)
        script = os.path.join(os.path.dirname(__file__), "..", "hrpatch", "assets", "az01-backup.sh")
        def run(data_mp, test=False, fake_mounts=""):
            env = dict(os.environ, AZ01_SOURCE_ONLY="1", AZ01_DATA_MP=data_mp,
                       AZ01_TEST=("1" if test else "0"), FAKE_MOUNTS=fake_mounts,
                       PATH=shimdir + os.pathsep + os.environ.get("PATH", ""))
            return subprocess.run(["sh","-c",
                  f'. "{script}"; DATA_LIVE=99; quiesce_data; echo "DATA_LIVE=$DATA_LIVE"'],
                  env=env, capture_output=True, text=True).stdout
        # not a mountpoint -> consistent (DATA_LIVE=0), with a clear "not mounted" message
        out = run("/media/az01-internal")
        assert "DATA_LIVE=0" in out, out
        assert "not mounted" in out, out
        # test mode over any path still reports consistent (never touches real mounts)
        assert "DATA_LIVE=0" in run("/media/az01-internal", test=True, fake_mounts="/media/az01-internal")
        # mounted and un-pausable -> DATA_LIVE=1. Use a bogus path so the real umount/remount
        # calls can never touch an actual mount; they just fail, which is the point.
        bogus = os.path.join(work, "fake-mp")
        outm = run(bogus, fake_mounts=bogus)
        assert "DATA_LIVE=1" in outm, outm
        print("OK az01_backup_data_unmounted: unmounted data -> DATA_LIVE=0 (consistent, not a "
              "false DATA-LIVE); mounted+unpausable -> DATA_LIVE=1 (via a mountpoint stand-in)")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def _make_gpt_disk(path, sectors, parts):
    """Write a minimal GPT disk (512-byte LBAs) with primary+backup headers and a
    partition array, plus raw partition data. parts = [(name, first_lba, data_bytes)].
    Enough for verify.py to parse."""
    import struct, binascii
    LBA = 512
    buf = bytearray(sectors * LBA)
    num, esize = 128, 128
    arr = bytearray(num * esize)
    for i, (name, first, data) in enumerate(parts):
        last = first + (len(data) + LBA - 1)//LBA - 1
        struct.pack_into("<16s16sQQQ", arr, i*esize,
                         b"\x11"*16, bytes([i+1])+b"\x00"*15, first, last, 0)
        nm = name.encode("utf-16-le")[:72].ljust(72, b"\x00")
        arr[i*esize+56:i*esize+128] = nm
        buf[first*LBA:first*LBA+len(data)] = data
    pcrc = binascii.crc32(bytes(arr)) & 0xFFFFFFFF
    def hdr(cur, bak, parr_lba):
        h = bytearray(92)
        struct.pack_into("<8sIII I QQQQ", h, 0, b"EFI PART", 0x10000, 92, 0, 0,
                         cur, bak, 34, sectors-34)
        struct.pack_into("<QIII", h, 72, parr_lba, num, esize, pcrc)
        struct.pack_into("<I", h, 16, binascii.crc32(bytes(h)) & 0xFFFFFFFF)
        return h
    # primary header at LBA1, array at LBA2; backup array before last, backup header at last
    buf[1*LBA:1*LBA+92] = hdr(1, sectors-1, 2)
    buf[2*LBA:2*LBA+len(arr)] = arr
    bak_arr_lba = sectors - 1 - (len(arr)+LBA-1)//LBA
    buf[bak_arr_lba*LBA:bak_arr_lba*LBA+len(arr)] = arr
    buf[(sectors-1)*LBA:(sectors-1)*LBA+92] = hdr(sectors-1, 1, bak_arr_lba)
    open(path, "wb").write(buf)

def test_verify_image():
    """verify-image passes a whole, consistent backup and FAILS a truncated one and
    a corrupted-rootfs one."""
    from hrpatch import verify as V
    import struct
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        LBA = 512
        rootfs_bytes = b"ROOTFS-CONTENT" * 500           # ~7 KB
        ref = os.path.join(work, "rootfs.img"); open(ref, "wb").write(rootfs_bytes)
        sectors = 4096
        img = os.path.join(work, "disk.img")
        _make_gpt_disk(img, sectors, [("rootfs", 40, rootfs_bytes),
                                      ("data", 80, b"USERDATA" * 100)])
        disk_bytes = sectors * LBA

        ok, rep = V.verify_backup(img, disk_bytes=disk_bytes, rootfs_ref=ref)
        assert ok, "\n".join(rep)
        assert any("rootfs partition matches" in l for l in rep)

        # truncated: drop the last 8 sectors (loses the backup GPT + shrinks size)
        trunc = os.path.join(work, "trunc.img")
        data = open(img, "rb").read(); open(trunc, "wb").write(data[:-8*LBA])
        ok2, rep2 = V.verify_backup(trunc, disk_bytes=disk_bytes, rootfs_ref=ref)
        assert not ok2 and any("truncated" in l or "backup GPT" in l for l in rep2), "\n".join(rep2)

        # corrupted rootfs: flip a byte inside the rootfs partition
        corr = os.path.join(work, "corrupt.img")
        d = bytearray(open(img, "rb").read()); d[40*LBA+10] ^= 0xFF; open(corr, "wb").write(d)
        ok3, rep3 = V.verify_backup(corr, disk_bytes=disk_bytes, rootfs_ref=ref)
        assert not ok3 and any("does NOT match" in l for l in rep3), "\n".join(rep3)
        print("OK verify_image: whole image passes; truncated + corrupted-rootfs both FAIL")
    finally:
        shutil.rmtree(work, ignore_errors=True)

_FAKE_FASTBOOT = r'''#!/bin/sh
# test double for fastboot — behaviour chosen by $FAKE_FB_MODE, commands logged to
# $FAKE_FB_LOG (after the -s SERIAL prefix is stripped, as the real wrapper sends).
if [ "$1" = "-s" ]; then shift 2; fi
[ -n "$FAKE_FB_LOG" ] && echo "$*" >> "$FAKE_FB_LOG"
mode="${FAKE_FB_MODE:-ok}"
cmd="$1"
case "$cmd" in
  devices)
    if [ "$mode" = "two_devices" ]; then printf 'SER1\tfastboot\nSER2\tfastboot\n'
    else printf 'SER0001\tfastboot\n'; fi; exit 0 ;;
  getvar)
    v="$2"
    case "$v" in
      version-bootloader) val="0.4"; [ "$mode" = "bad_bootloader" ] && val="0.3" ;;
      power-source) val="ac"; [ "$mode" = "battery" ] && val="battery" ;;
      partition-type:rootfs) val="ext4"; [ "$mode" = "bad_ptype" ] && val="vfat" ;;
      partition-size:rootfs) val="Variable not implemented" ;;  # the real MX5 answer
      max-download-size) val="0x70000000"; [ "$mode" = "no_maxdl" ] && val="" ;;
      serialno) val="SER0001" ;;
      *) val="" ;;
    esac
    printf '%s: %s\nFinished. total time: 0.0s\n' "$v" "$val"; exit 0 ;;
  oem)
    if [ "$mode" = "unlock_fail" ]; then echo "FAILED (remote: 'denied')"; exit 1; fi
    echo "OKAY"; echo "Finished. total time: 0.0s"; exit 0 ;;
  flash)
    # Model a NEWER fastboot: it first probes for an Android super / dynamic-partition
    # layout the MX5 lacks and prints a benign FAILED on that lookup line, then sends
    # and writes the rootfs normally (this is the v5.1 real-hardware false-FAILED).
    case "$mode" in
      flash_fail)   # the WRITE of rootfs itself fails
        echo "FAILED (remote: 'is-logical:rootfs not supported')"
        echo "Sending 'rootfs' (307200 KB)                   OKAY [ 22.600s]"
        echo "Writing 'rootfs'                               FAILED (remote: 'write failure')"
        echo "fastboot: error: Command failed"; exit 1 ;;
      flash_send_fail)   # the SEND of rootfs fails
        echo "Sending 'rootfs' (307200 KB)                   FAILED (remote: 'data transfer failure')"
        echo "fastboot: error: Command failed"; exit 1 ;;
      flash_no_write_okay)   # Sending OKAY but NO Writing OKAY -> ambiguous -> must fail
        echo "FAILED (remote: 'super partition not found')"
        echo "Sending 'rootfs' (307200 KB)                   OKAY [ 22.600s]"
        echo "Finished. Total time: 22.700s"; exit 0 ;;
      *)   # happy path = the author's EXACT fastboot 37.0.3 output on real hardware
           # (the super-partition probe FAILS, then Sending + Writing rootfs OKAY, exit 0)
        echo "Fetching super (offset=0, size=100000)         FAILED (remote: 'unknown command')"
        echo "Failed to fetch first 1048576 bytes of super partition."
        echo "Sending 'rootfs' (307200 KB)                   OKAY [ 22.600s]"
        echo "Writing 'rootfs'                               OKAY [ 16.800s]"
        echo "Finished. Total time: 39.600s"; exit 0 ;;
    esac ;;
  reboot)
    if [ "$mode" = "reboot_fail" ]; then echo "FAILED (remote: 'unknown command')"; exit 1; fi
    echo "rebooting..."; echo "Finished."; exit 0 ;;
  *) echo "unknown"; exit 1 ;;
esac
'''

def _fake_fastboot_dir():
    d = _scratch("fb-")
    p = os.path.join(d, "fastboot")
    open(p, "w").write(_FAKE_FASTBOOT)
    os.chmod(p, 0o755)
    return d

def _mk_small_ext4(path, blocks="2048"):
    import subprocess
    subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                    "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                    "-L","root",path,blocks], check=True, capture_output=True, text=True)

def test_flash_rootfs_rejects_junk():
    """A non-ext4 file (e.g. 4 KB of random data) is refused at the magic check,
    before any device is touched. No fastboot / e2fsprogs needed."""
    from hrpatch import recon
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        junk = os.path.join(work, "junk.img")
        open(junk, "wb").write(os.urandom(4096))
        try:
            recon.flash_rootfs(junk, serial="X", reference_sha256="deadbeef", run_e2fsck=False)
        except recon.FlashError as e:
            assert "ext4" in str(e).lower(), e
            print("OK flash_rootfs_rejects_junk: a 4 KB random file is refused (not ext4)")
            return
        raise AssertionError("flash_rootfs did NOT reject a non-ext4 file")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_flash_rootfs_fake_fastboot():
    """With a fake fastboot and a real tiny ext4 image: the happy path flashes and
    reboots; every failure case (bad bootloader, battery, two devices, wrong hash,
    unlock fail, flash fail) stops BEFORE/AT the failing step, and NEVER reboots
    after a failed flash."""
    for t in ("mke2fs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP flash_rootfs_fake_fastboot: {t} not found"); return
    from hrpatch import recon
    work = tempfile.mkdtemp(prefix="hrtest-")
    saved_path = os.environ.get("PATH")
    saved = {k: os.environ.get(k) for k in ("FAKE_FB_MODE", "FAKE_FB_LOG")}
    try:
        img = os.path.join(work, "rootfs.img"); _mk_small_ext4(img)
        sha = recon.sha256_file(img); size = os.path.getsize(img)
        fbdir = _fake_fastboot_dir()
        os.environ["PATH"] = fbdir + os.pathsep + os.environ["PATH"]

        def run(mode, serial="SER0001", ref=sha):
            log = os.path.join(work, f"log-{mode}-{serial}.txt")
            open(log, "w").close()
            os.environ["FAKE_FB_MODE"] = mode; os.environ["FAKE_FB_LOG"] = log
            err = None
            try:
                recon.flash_rootfs(img, serial=serial, reference_sha256=ref,
                                   expected_size=size, do_reboot=True)
            except recon.FlashError as e:
                err = e
            cmds = [l.split()[0] for l in open(log).read().splitlines() if l.strip()]
            return err, cmds

        # happy path: a NEWER fastboot prints a benign super/is-logical lookup FAILED,
        # then Sending OKAY + Writing OKAY and exits 0 — this must be judged a SUCCESS
        # (the v5.1 real-hardware false-FAILED). unlock -> flash -> reboot, no error.
        err, cmds = run("ok")
        assert err is None, err
        assert cmds[-3:] == ["oem", "flash", "reboot"], cmds
        print("OK flash ok: benign lookup FAILED ignored; Sending+Writing OKAY -> reboot")

        # the WRITE of rootfs itself FAILED: error raised, flash attempted, NEVER rebooted
        err, cmds = run("flash_fail")
        assert err is not None and "reboot" not in cmds, cmds
        assert "oem" in cmds and "flash" in cmds, cmds

        # the SEND of rootfs FAILED (no Writing line): error, flash attempted, no reboot
        err, cmds = run("flash_send_fail")
        assert err is not None and "reboot" not in cmds, cmds
        assert "oem" in cmds and "flash" in cmds, cmds

        # exit 0 + Sending OKAY but NO 'Writing rootfs OKAY' line = ambiguous: must be
        # treated as a FAILURE and must NOT reboot (reviewer spec item 1 + 3).
        err, cmds = run("flash_no_write_okay")
        assert err is not None and "reboot" not in cmds, ("missing Writing OKAY must fail", cmds)
        assert "oem" in cmds and "flash" in cmds, cmds

        # unlock fails: error, unlock attempted, NO flash, NO reboot
        err, cmds = run("unlock_fail")
        assert err is not None and "flash" not in cmds and "reboot" not in cmds, cmds

        # max-download-size unreadable: refused BEFORE any write (no oem/flash/reboot)
        err, cmds = run("no_maxdl")
        assert err is not None and "oem" not in cmds and "flash" not in cmds, cmds
        assert "max-download" in str(err).lower(), err

        # the MX5 doesn't implement partition-size:rootfs (the fake returns "Variable not
        # implemented"), yet the happy path above still flashed — proving the slot check
        # fell back to the CONFIRMED size rather than being skipped. Now prove it still
        # REFUSES an oversize image: shrink the confirmed slot below our tiny image.
        saved_slot = recon.CONFIRMED_ROOTFS_SLOT_BYTES
        try:
            recon.CONFIRMED_ROOTFS_SLOT_BYTES = 1024    # smaller than the test image
            err, cmds = run("ok")
            assert err is not None and "oem" not in cmds and "flash" not in cmds, cmds
            assert "would not fit" in str(err), err
        finally:
            recon.CONFIRMED_ROOTFS_SLOT_BYTES = saved_slot

        # reboot command FAILS after a good write: must raise, but as flashed_ok (NOT an
        # aborted flash), and the flash must have been attempted.
        err, cmds = run("reboot_fail")
        assert err is not None and getattr(err, "flashed_ok", False), ("reboot fail must be "
                                                                       "flashed_ok", err)
        assert "oem" in cmds and "flash" in cmds and "reboot" in cmds, cmds
        assert "reboot" in str(err).lower() and "written" in str(err).lower(), err

        # wrong device profile / ambiguity: refused BEFORE any write (no oem/flash)
        for mode in ("bad_bootloader", "battery", "bad_ptype"):
            err, cmds = run(mode)
            assert err is not None and "oem" not in cmds, (mode, cmds)
        err, cmds = run("two_devices", serial=None)
        assert err is not None and "oem" not in cmds, cmds

        # wrong reference hash: refused before any device contact
        err, cmds = run("ok", ref="0"*64)
        assert err is not None and cmds == [], ("wrong-hash should touch nothing", cmds)
        print("OK flash failures: never reboots after a failed flash; bad profile / "
              "wrong hash / 2 devices all refused before writing")
    finally:
        if saved_path is not None: os.environ["PATH"] = saved_path
        for k, v in saved.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        shutil.rmtree(work, ignore_errors=True)

def test_verify_damaged_images():
    """verify-image must FAIL: a zeroed (bootloader-class) partition, a corrupt
    BACKUP GPT partition array, and a missing rootfs reference."""
    from hrpatch import verify as V
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        LBA = 512
        rootfs_bytes = b"ROOTFS-CONTENT" * 500
        ref = os.path.join(work, "rootfs.img"); open(ref, "wb").write(rootfs_bytes)
        sectors = 4096
        good = os.path.join(work, "disk.img")
        # a 'bootloader' partition that is all zeros (not captured)
        _make_gpt_disk(good, sectors, [("bootloader", 34, b"\x00" * 2048),
                                       ("rootfs", 60, rootfs_bytes),
                                       ("data", 120, b"USERDATA" * 100)])
        disk_bytes = sectors * LBA

        ok, rep = V.verify_backup(good, disk_bytes=disk_bytes, rootfs_ref=ref)
        assert not ok and any("entirely zero" in l for l in rep), "\n".join(rep)

        # missing reference is now a failure, not a warning
        ok2, rep2 = V.verify_backup(good, disk_bytes=disk_bytes, rootfs_ref=None)
        assert not ok2 and any("no rootfs reference" in l for l in rep2), "\n".join(rep2)

        # corrupt the BACKUP GPT partition array (primary stays valid)
        bak_arr_lba = sectors - 1 - (128*128 + LBA - 1)//LBA
        corr = os.path.join(work, "corrupt-bak.img")
        d = bytearray(open(good, "rb").read()); d[bak_arr_lba*LBA + 100] ^= 0xFF
        open(corr, "wb").write(d)
        ok3, rep3 = V.verify_backup(corr, disk_bytes=disk_bytes, rootfs_ref=ref)
        assert not ok3 and any("backup GPT partition array" in l for l in rep3), "\n".join(rep3)

        # backup array that DIFFERS from primary but has a valid CRC (V5-2): recompute
        # the backup header's array-CRC + header-CRC so only the "arrays differ" check
        # can catch it.
        import binascii
        num, esize = 128, 128; arrlen = num*esize
        bak_arr_lba = sectors - 1 - (arrlen + LBA - 1)//LBA
        bh = (sectors - 1) * LBA
        mism = os.path.join(work, "mism.img"); d2 = bytearray(open(good, "rb").read())
        d2[bak_arr_lba*LBA + 200] ^= 0xFF
        new_arr = bytes(d2[bak_arr_lba*LBA: bak_arr_lba*LBA + arrlen])
        struct.pack_into("<I", d2, bh + 88, binascii.crc32(new_arr) & 0xFFFFFFFF)
        hdr = bytearray(d2[bh:bh+92]); struct.pack_into("<I", hdr, 16, 0)
        struct.pack_into("<I", d2, bh + 16, binascii.crc32(bytes(hdr)) & 0xFFFFFFFF)
        open(mism, "wb").write(d2)
        ok4, rep4 = V.verify_backup(mism, disk_bytes=disk_bytes, rootfs_ref=ref)
        assert not ok4 and any("partition arrays differ" in l for l in rep4), "\n".join(rep4)
        print("OK verify_damaged: zeroed partition, missing reference, corrupt backup GPT "
              "array, and a valid-CRC-but-divergent backup array all FAIL")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_verify_pair_and_boot_area():
    """Two dumps must be identical outside the data partition (catches an unstable
    or zero-filled loader/gap); and the boot-area mode checks size + stability for
    a GPT-less boot0/boot1 image."""
    from hrpatch import verify as V
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        LBA = 512
        rootfs_bytes = b"ROOTFS" * 800
        sectors = 4096
        a = os.path.join(work, "a.img")
        _make_gpt_disk(a, sectors, [("rootfs", 40, rootfs_bytes),
                                    ("data", 120, b"USERDATA" * 100)])
        disk_bytes = sectors * LBA
        # simulate a captured Rockchip loader in the pre-first-partition gap (sectors
        # 34..39) so the loader-gap-non-zero check has real content to see.
        da = bytearray(open(a, "rb").read()); da[34*LBA:34*LBA+16] = b"IDBLOADER-BYTES!"
        open(a, "wb").write(da)
        b = os.path.join(work, "b.img"); shutil.copyfile(a, b)

        ok, rep = V.verify_pair(a, b, disk_bytes=disk_bytes)
        assert ok, "\n".join(rep)
        # same file twice must be refused (V5-2)
        oks, reps = V.verify_pair(a, a, disk_bytes=disk_bytes)
        assert not oks and any("same file" in l for l in reps), "\n".join(reps)
        # a loader gap that is all-zero in both reads, with NO loader partition carrying
        # data, must FAIL (the loader really wasn't captured)
        z = os.path.join(work, "z.img"); z2 = os.path.join(work, "z2.img")
        _make_gpt_disk(z, sectors, [("rootfs", 40, rootfs_bytes), ("data", 120, b"U"*800)])
        shutil.copyfile(z, z2)
        okz, repz = V.verify_pair(z, z2, disk_bytes=disk_bytes)
        assert not okz and any("loader" in l and "zero" in l for l in repz), "\n".join(repz)

        # REAL MX5 layout (v5.2): uboot-spl at LBA 64 (non-zero), so the LBA 34..63 gap
        # is legitimately ZERO. This must PASS — an empty gap is fine when the loader
        # partitions themselves carry data. (v5.1's gap check would have false-FAILED it.)
        r1 = os.path.join(work, "real.img"); r2 = os.path.join(work, "real2.img")
        _make_gpt_disk(r1, sectors, [("uboot-spl", 64, b"SPL-LOADER-BYTES!" * 4),
                                     ("uboot", 256, b"UBOOT-BYTES" * 10),
                                     ("rootfs", 400, rootfs_bytes),
                                     ("data", 1200, b"U" * 800)])
        shutil.copyfile(r1, r2)
        okr, repr_ = V.verify_pair(r1, r2, disk_bytes=disk_bytes)
        assert okr and any("loader IS captured" in l for l in repr_), "\n".join(repr_)
        # same layout but uboot-spl/uboot zeroed -> empty gap AND empty loader parts -> FAIL
        rz = os.path.join(work, "realz.img"); rz2 = os.path.join(work, "realz2.img")
        _make_gpt_disk(rz, sectors, [("uboot-spl", 64, b"\x00" * 64),
                                     ("uboot", 256, b"\x00" * 64),
                                     ("rootfs", 400, rootfs_bytes),
                                     ("data", 1200, b"U" * 800)])
        shutil.copyfile(rz, rz2)
        okrz, reprz = V.verify_pair(rz, rz2, disk_bytes=disk_bytes)
        assert not okrz and any("NOT captured" in l for l in reprz), "\n".join(reprz)
        # flip a byte in the loader gap of b (outside user data) -> differ FAIL
        d = bytearray(open(b, "rb").read()); d[35*LBA + 7] ^= 0xFF; open(b, "wb").write(d)
        ok2, rep2 = V.verify_pair(a, b, disk_bytes=disk_bytes)
        assert not ok2 and any("DIFFER" in l for l in rep2), "\n".join(rep2)
        # flipping a byte INSIDE the data partition must NOT fail the pair check
        c = os.path.join(work, "c.img"); shutil.copyfile(a, c)
        d2 = bytearray(open(c, "rb").read()); d2[120*LBA + 3] ^= 0xFF; open(c, "wb").write(d2)
        ok3, rep3 = V.verify_pair(a, c, disk_bytes=disk_bytes)
        assert ok3, "data-only difference should be ignored:\n" + "\n".join(rep3)

        # boot-area mode (no GPT): good, zeroed, wrong-size, unstable
        boot = os.path.join(work, "boot0.img"); open(boot, "wb").write(os.urandom(4096))
        okb, repb = V.verify_boot_area(boot, expected_bytes=4096)
        assert okb, "\n".join(repb)
        # an all-zero boot area is now an EMPTY/UNUSED warning, NOT a failure (v5.2):
        # on a real MX5 the bootloader is on the main eMMC and boot0/boot1 read zero.
        zero = os.path.join(work, "bootz.img"); open(zero, "wb").write(b"\x00" * 4096)
        okz, repz0 = V.verify_boot_area(zero, expected_bytes=4096)
        assert okz and any("EMPTY/UNUSED" in l for l in repz0), "\n".join(repz0)
        assert any(l.startswith("RESULT: PASSED (BLANK") for l in repz0), "\n".join(repz0)
        oks, _ = V.verify_boot_area(boot, expected_bytes=8192)
        assert not oks
        boot2 = os.path.join(work, "boot0b.img")
        dd = bytearray(open(boot, "rb").read()); dd[100] ^= 0xFF; open(boot2, "wb").write(dd)
        oku, repu = V.verify_boot_area(boot, expected_bytes=4096, compare=boot2)
        assert not oku and any("differ" in l for l in repu), "\n".join(repu)
        print("OK verify_pair + boot_area: outside-data diffs fail, data-only diffs "
              "ignored; boot area size/zero/stability checked")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_cli_v51_guards():
    """v5.1 CLI guards: verify-image (full-disk) REQUIRES --compare, and flash-rootfs
    refuses an image with no flash_ready sidecar and no --stock installer (so a
    hand-typed hash / unpacked hybrid can't self-certify). Pure arg-logic."""
    from hrpatch import cli
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        # verify-image full-disk without --compare -> refused (rc 2)
        rc = cli.main(["verify-image", os.path.join(work, "x.img"), "4096",
                       os.path.join(work, "ref.img")])
        assert rc == 2, f"verify-image must require --compare, got rc={rc}"
        # flash-rootfs with no sidecar and no --stock -> refused (rc 2), no flashing
        noside = os.path.join(work, "loose-rootfs.img"); open(noside, "wb").write(b"\x00"*64)
        rc2 = cli.main(["flash-rootfs", noside])
        assert rc2 == 2, f"flash-rootfs must refuse an unanchored image, got rc={rc2}"
        print("OK cli_v51_guards: verify-image requires --compare; flash-rootfs refuses "
              "an image with no trusted reference")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_flash_sidecar_content_gate():
    """A sidecar is just JSON, so flipping flash_ready to true on a hybrid must NOT be
    enough to flash it. flash-rootfs now requires kind == recon-backup-rootfs AND verifies
    the backup script+service are actually present and byte-match the shipped assets. A
    real backup-signature image passes (and reaches the FLASH prompt); a relabelled plain
    image, and a wrong-kind sidecar, are refused."""
    for t in ("mke2fs", "debugfs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP flash_sidecar_content_gate: {t} not found"); return
    from hrpatch import backup as BK, recon, cli
    import io, json, subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    saved_stdin = sys.stdin; sys.stdin = io.StringIO("")
    try:
        def _mk(path, blocks="4096"):
            subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                            "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                            "-L","root",path,blocks], check=True, capture_output=True, text=True)
        def _sidecar(img, kind):
            meta = {"kind": kind, "flash_ready": True, "sha256": recon.sha256_file(img),
                    "size": os.path.getsize(img), "ext4": True}
            open(img + recon.FLASH_SIDECAR_SUFFIX, "w").write(json.dumps(meta))

        # backup-signature image: a stock-like ext4 carrying the EXACT shipped backup assets
        bimg = os.path.join(work, "backup-rootfs.img"); _mk(bimg)
        script = ["mkdir /usr", "mkdir /usr/local", "mkdir /usr/local/sbin",
                  "mkdir /etc", "mkdir /etc/systemd", "mkdir /etc/systemd/system",
                  "mkdir /etc/systemd/system/multi-user.target.wants"]
        for dst, asset, _m in BK.ADDED_FILES:
            script.append(f'write {_dq(os.path.join(BK.ASSETS, asset))} {dst}')
        lrel, ltar = BK.ADDED_SYMLINK
        script += [f'symlink {lrel} {ltar}', "quit", ""]
        _dbgw(bimg, "\n".join(script))
        subprocess.run(["e2fsck","-fy",bimg], capture_output=True, text=True)
        recon.assert_backup_image_content(bimg)          # must not raise
        _sidecar(bimg, "recon-backup-rootfs")
        # a backup flash now REQUIRES --stock (so the rest can be proven stock); without it,
        # even an asset-complete image is refused rc 2.
        rc = cli.main(["flash-rootfs", bimg])
        assert rc == 2, ("a backup flash without --stock must be refused", rc)

        # a plain ext4 (stand-in hybrid) with a FORGED flash_ready + recon-backup sidecar
        hyb = os.path.join(work, "hybrid-rootfs.img"); _mk(hyb)
        _sidecar(hyb, "recon-backup-rootfs")
        rc2 = cli.main(["flash-rootfs", hyb])
        assert rc2 == 2, ("a relabelled hybrid (no backup assets) must be refused", rc2)

        # a sidecar with the WRONG kind is refused by the kind gate, before content
        _sidecar(hyb, "slim-hybrid-rootfs")
        # flash_ready False path already refuses; force True with the wrong kind:
        meta = json.load(open(hyb + recon.FLASH_SIDECAR_SUFFIX))
        meta["flash_ready"] = True; open(hyb + recon.FLASH_SIDECAR_SUFFIX, "w").write(json.dumps(meta))
        rc3 = cli.main(["flash-rootfs", hyb])
        assert rc3 == 2, ("a wrong-kind sidecar must be refused", rc3)

        # enable link REDIRECTED: assets present but the symlink points elsewhere -> refused
        redir = os.path.join(work, "redir-rootfs.img"); _mk(redir)
        script2 = ["mkdir /usr", "mkdir /usr/local", "mkdir /usr/local/sbin",
                   "mkdir /etc", "mkdir /etc/systemd", "mkdir /etc/systemd/system",
                   "mkdir /etc/systemd/system/multi-user.target.wants"]
        for dst, asset, _m in BK.ADDED_FILES:
            script2.append(f'write {_dq(os.path.join(BK.ASSETS, asset))} {dst}')
        script2 += [f'symlink {lrel} ../evil.service', "quit", ""]   # wrong target
        _dbgw(redir, "\n".join(script2))
        subprocess.run(["e2fsck","-fy",redir], capture_output=True, text=True)
        try:
            recon.assert_backup_image_content(redir)
        except recon.FlashError as e:
            assert "points to" in str(e), e
        else:
            raise AssertionError("a redirected enable symlink was NOT caught")
        print("OK flash_sidecar_content_gate: a backup flash requires --stock; a relabelled "
              "hybrid, a wrong-kind sidecar, and a redirected enable link are all refused")
    finally:
        sys.stdin = saved_stdin
        shutil.rmtree(work, ignore_errors=True)

def _make_mx5_stock_installer(work, ext4_blocks="8192", with_mounts=False):
    """A real MX5 FDT installer whose 'rootfs' payload is a REAL small ext4 (so
    build_recon_backup can inject into it). Returns (installer_path, stock_sha256).
    with_mounts=True adds the data-partition mount unit, the /etc and /var overlay
    mounts (upperdirs on the data partition), the overlayfs-setup helper that REQUIRES
    the data mount (Stage-0a trap 1), and az01-internal-mkfs — reproducing the real
    Flex/stock layout so the Stage 0 builder has something to transform."""
    import subprocess
    tree = os.path.join(work, "stocktree" + ("-m" if with_mounts else ""))
    # a real MX5 stock rootfs already has /etc/systemd/system (the build only creates the
    # wants/ subdir and /usr/local[/sbin] if missing), so the fixture must too.
    for d in ("usr/bin", "usr/sbin", "etc/systemd/system", "boot"):
        os.makedirs(os.path.join(tree, d), exist_ok=True)
    open(os.path.join(tree, "usr/bin/az01"), "wb").write(b"#!/bin/sh\nstock\n")
    open(os.path.join(tree, "etc/os-release"), "wb").write(b'NAME="HeadRush MX5"\n')
    open(os.path.join(tree, "boot/zImage"), "wb").write(b"KERNEL" * 200)
    # a real MX5 rootfs ships BusyBox with the applets the on-device scripts + prep service use,
    # plus symlinks on PATH, and systemd. The Stage 0b command-existence gate now runs on the
    # built image and REFUSES if busybox is absent (v6.3 gap 3), so the fixture must carry it.
    _bb_applets = ["[", "[[", "basename", "cat", "date", "dd", "dmesg", "grep", "head", "ln",
                   "lsmod", "mkdir", "modprobe", "mount", "mountpoint", "rm", "rmdir", "sleep",
                   "tail", "tr", "true", "truncate", "umount", "uname"]
    _bb_table = b"\x00".join(a.encode() for a in _bb_applets) + b"\x00"
    open(os.path.join(tree, "usr/bin/busybox"), "wb").write(
        b"\x7fELF" + os.urandom(2048) + _bb_table + os.urandom(64))
    for _a in _bb_applets:
        if _a in ("[", "[["):
            continue
        _d = "usr/sbin" if _a in ("modprobe", "mountpoint") else "usr/bin"
        try:
            _fx_symlink("busybox", os.path.join(tree, _d), _a)
        except FileExistsError:
            pass
    open(os.path.join(tree, "usr/bin/systemctl"), "wb").write(b"\x7fELF systemd\n")
    # the real MX5 rootfs carries the HG04 device tree in /boot (Stage 0b keeps it)
    open(os.path.join(tree, "boot/rk3288-az05-hg04.dtb"), "wb").write(b"HG04DTB" * 100)
    # ... and the device-tree overlay for the revised (az01b) main board, 301 bytes as on the real one
    if WITH_BOARD_OVERLAY:
        open(os.path.join(tree, "boot/rk3288-az01b.dtbo"), "wb").write(STOCK_BOARD_OVERLAY)
    if with_mounts:
        # the REAL MX5 unit set verbatim (no Type=, the \x2d data-unit name,
        # overlayfs.conf, overlayfs-setup with RequiresMountsFor=/tmp <data>)
        _write_real_data_units(tree, "/media/az01-internal", "media-az01\\x2dinternal.mount")
    ext4 = os.path.join(work, "stock-rootfs" + ("-m" if with_mounts else "") + ".img")
    _fx_mkfs(tree, ext4, ext4_blocks, label="root")
    raw = open(ext4, "rb").read()
    stock_sha = hashlib.sha256(raw).hexdigest()
    payloads = [C.Payload("rootfs", "Root filesystem", "xz", lzma.compress(raw, preset=1))]
    img = C.build_mx5_image("inmusic,hg04", "0763301a", payloads, description="HG04 upgrade image")
    installer = os.path.join(work, "mx5-stock-installer" + ("-m" if with_mounts else "") + ".img")
    # Append a MADE-UP unlock token after the FDT image (parse_fdt reads totalsize from the
    # header and ignores trailing bytes, and payload digests are SHA-1 over the xz payload,
    # so this is invisible to every other consumer). This lets the flash paths read+verify a
    # code from this stand-in installer exactly as they would from a real one — the REAL code
    # is never used in tests. Register the fake's hash so load_oem_unlock accepts it.
    from hrpatch import recon as _recon
    _FAKE_TOKEN = b"inmusic-unlock-magic-0123456789abcdef"
    _recon.register_known_oem_unlock(hashlib.sha256(_FAKE_TOKEN).hexdigest())
    open(installer, "wb").write(img + b"\n" + _FAKE_TOKEN + b"\n")
    return installer, stock_sha

def test_flash_backup_matches_stock():
    """The full close of the author's v5.3 hole: a backup flash must prove the image is the PINNED
    stock rootfs plus ONLY the known additions. A genuine backup (built from the installer)
    passes and reaches the FLASH prompt; a tampered backup (an extra file) and a hybrid
    carrying the backup assets are both refused."""
    for t in ("mke2fs", "debugfs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP flash_backup_matches_stock: {t} not found"); return
    from hrpatch import backup as BK, recon, cli
    import io, subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    saved_stdin = sys.stdin; sys.stdin = io.StringIO("")
    saved_pins = set(recon.KNOWN_STOCK_ROOTFS_SHA256)
    try:
        installer, stock_sha = _make_mx5_stock_installer(work)
        recon.register_known_stock_rootfs(stock_sha)      # pin this synthetic stock

        # genuine backup, built from the installer
        out = os.path.join(work, "genuine.img")
        r = BK.build_recon_backup(installer, out, work=os.path.join(work, "bld"))
        genuine = r["rootfs_img"]                          # carries a flash_ready sidecar
        BK.assert_backup_matches_stock(genuine, installer)  # must not raise
        rc = cli.main(["flash-rootfs", genuine, "--stock", installer])
        assert rc == 1, ("a genuine backup + --stock should reach the FLASH prompt (rc 1)", rc)

        # tamper: add an extra file to the genuine backup -> no longer stock+additions
        tampered = os.path.join(work, "tampered.img"); shutil.copyfile(genuine, tampered)
        tf = os.path.join(work, "extra"); open(tf, "wb").write(b"evil")
        _dbgw(tampered, f'write {_dq(tf)} /usr/bin/implant\nquit\n')
        subprocess.run(["e2fsck","-fy",tampered], capture_output=True, text=True)
        try:
            BK.assert_backup_matches_stock(tampered, installer)
        except RuntimeError:
            pass
        else:
            raise AssertionError("assert_backup_matches_stock did NOT catch an extra implanted file")
        # the tampered image still has a valid-looking sidecar -> cli must refuse it
        open(tampered + recon.FLASH_SIDECAR_SUFFIX, "w").write(
            __import__("json").dumps({"kind":"recon-backup-rootfs","flash_ready":True,
                                      "sha256":recon.sha256_file(tampered),
                                      "size":os.path.getsize(tampered),"ext4":True}))
        rc2 = cli.main(["flash-rootfs", tampered, "--stock", installer])
        assert rc2 == 2, ("a tampered backup must be refused even with --stock", rc2)

        # xattr bypass (T-2): add a file capability to a stock file in a genuine backup.
        # Content/mode/owner are unchanged, so only the xattr compare catches it.
        capimg = os.path.join(work, "cap.img"); shutil.copyfile(genuine, capimg)
        _dbgw(capimg, ('ea_set "/usr/bin/az01" security.capability '
                              '010000020000000000000000000000000000000000000000\nquit\n'))
        subprocess.run(["e2fsck","-fy",capimg], capture_output=True, text=True)
        try:
            BK.assert_backup_matches_stock(capimg, installer)
        except RuntimeError:
            pass
        else:
            raise AssertionError("an added file capability (xattr) was NOT caught")
        print("OK flash_backup_matches_stock: genuine backup proven stock+additions and reaches "
              "the prompt; a tampered backup (extra file) and an added capability xattr are both "
              "refused even with --stock")
    finally:
        sys.stdin = saved_stdin
        recon.KNOWN_STOCK_ROOTFS_SHA256.clear(); recon.KNOWN_STOCK_ROOTFS_SHA256.update(saved_pins)
        shutil.rmtree(work, ignore_errors=True)

def test_parsed_tools_run_in_the_c_locale():
    """Issue #2: on a Mac set to Portuguese the build failed, because resize2fs translated the
    line the build reads. Every system tool whose output is parsed (e2fsprogs, diskutil, lsblk,
    ioreg) must be started with LC_ALL=C LANG=C. Checked three ways: every such call in the
    source passes that environment; a stand-in resize2fs that answers in Portuguese unless the
    locale is C is understood; and the real tools are still found (PATH is kept)."""
    import ast, glob, subprocess
    from hrpatch import hostos, slim, diagnose
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    saved = {k: os.environ.get(k) for k in ("LC_ALL", "LANG", "LANGUAGE", "PATH")}
    try:
        os.environ.update(LC_ALL="pt_BR.UTF-8", LANG="pt_BR.UTF-8", LANGUAGE="pt_BR:pt")
        env = hostos.c_env()
        assert env["LC_ALL"] == "C" and env["LANG"] == "C" and env["LANGUAGE"] == "C" and env["PATH"] == os.environ["PATH"], env
        assert os.environ["LC_ALL"] == "pt_BR.UTF-8", "this program's own environment must not change"

        # 1. the source: no call of a parsed tool without it
        tools = {"debugfs", "e2fsck", "dumpe2fs", "resize2fs", "tune2fs", "mke2fs", "diskutil", "lsblk", "ioreg"}
        found, missing = 0, []
        for path in sorted(glob.glob(os.path.join(root, "hrpatch", "*.py"))):
            for n in ast.walk(ast.parse(open(path, encoding="utf-8").read())):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("run", "Popen", "check_output", "check_call", "call")
                        and isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess" and n.args):
                    continue
                a = n.args[0]
                while isinstance(a, ast.BinOp):
                    a = a.left
                if isinstance(a, ast.List) and a.elts and isinstance(a.elts[0], ast.Constant) and a.elts[0].value in tools:
                    found += 1
                    kw = [k for k in n.keywords if k.arg == "env"]
                    if not (kw and isinstance(kw[0].value, ast.Call) and getattr(kw[0].value.func, "attr", "") == "c_env"):
                        missing.append(f"{os.path.basename(path)}:{n.lineno} {a.elts[0].value}")
        assert found >= 35 and not missing, f"{found} calls of parsed tools; without the C locale: {missing}"
        assert set(diagnose.C_LOCALE_TOOLS) == {"diskutil", "lsblk", "ioreg"}

        # 2. a resize2fs that speaks Portuguese unless told LC_ALL=C LANG=C
        bindir = _scratch("hrtest-locale-")
        fake = os.path.join(bindir, "resize2fs")
        open(fake, "w").write('#!/bin/sh\nif [ "$LC_ALL" = C ] && [ "$LANG" = C ]; then\n'
                              '  echo "Estimated minimum size of the filesystem: 387654"\nelse\n'
                              '  echo "Tamanho mínimo estimado do sistema de arquivos: 387654"\nfi\n')
        os.chmod(fake, 0o755)
        if sys.platform.startswith("win"):
            print("     (the stand-in resize2fs is a shell script: that part is not run on Windows)")
        else:
            os.environ["PATH"] = bindir + os.pathsep + saved["PATH"]
            said = subprocess.run(["resize2fs", "-P", "x.img"], capture_output=True, text=True).stdout
            assert "Tamanho" in said, "the stand-in must answer in Portuguese by default: " + said
            assert slim._resize_min_blocks("x.img") == 387654, "resize2fs -P was not understood on a Portuguese system"
            # and the disk tools of the hardware test get the same environment
            seen = {}
            real_run = subprocess.run
            def spy(argv, **kw):
                seen[os.path.basename(argv[0])] = kw.get("env")
                raise OSError("not run in this test")
            subprocess.run = spy
            try:
                for tool in ("diskutil", "lsblk", "ioreg", "powershell.exe", "osascript"):
                    diagnose._run([tool, "x"])
            finally:
                subprocess.run = real_run
            assert all(seen[t] and seen[t]["LC_ALL"] == "C" and seen[t]["LANG"] == "C" for t in ("diskutil", "lsblk", "ioreg")), seen
            assert seen["powershell.exe"] is None and seen["osascript"] is None, "only the parsed tools: the system's own prompts keep the user's language"
    finally:
        for k, v in saved.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
    print(f"OK parsed_tools_run_in_the_c_locale: {found} calls of e2fsprogs/diskutil/lsblk pass LC_ALL=C LANG=C; "
          "a Portuguese resize2fs is understood")

def test_ensure_tools_path_finds_all_e2fsprogs():
    """_ensure_tools_path must prepend the e2fsprogs keg when ANY required tool is
    missing — not just mke2fs. Simulates Android platform-tools (which ships its own
    mke2fs) being on PATH while debugfs/e2fsck/resize2fs/dumpe2fs are only in the keg:
    the old 'if not which(mke2fs)' would skip the keg and never find debugfs."""
    from hrpatch import slim
    saved_path = os.environ.get("PATH")
    saved_fixed = slim._path_fixed
    saved_kegs = list(slim._E2FS_KEGS)
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        def _mk_exe(d, name):
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, name); open(p, "w").write("#!/bin/sh\nexit 0\n"); os.chmod(p, 0o755)
        # platform-tools dir ships ONLY mke2fs; the keg has the full e2fsprogs set
        ptools = os.path.join(work, "platform-tools"); _mk_exe(ptools, "mke2fs")
        keg = os.path.join(work, "e2fskeg")
        for t in ("mke2fs", "debugfs", "e2fsck", "resize2fs", "dumpe2fs"):
            _mk_exe(keg, t)
        os.environ["PATH"] = ptools        # mke2fs resolves, debugfs does NOT
        assert shutil.which("mke2fs") and not shutil.which("debugfs")
        slim._E2FS_KEGS = [keg]; slim._path_fixed = False
        slim._ensure_tools_path()
        for t in ("debugfs", "e2fsck", "resize2fs", "dumpe2fs"):
            assert shutil.which(t), f"{t} must be found after prepending the keg"
        print("OK ensure_tools_path: keg prepended when debugfs (etc.) missing even though "
              "a platform-tools mke2fs is on PATH")
    finally:
        slim._path_fixed = saved_fixed
        slim._E2FS_KEGS = saved_kegs
        if saved_path is not None: os.environ["PATH"] = saved_path
        shutil.rmtree(work, ignore_errors=True)

def test_flash_succeeded_unit():
    """The flash-success judge (reviewer spec): exit 0 AND a Sending-rootfs OKAY AND a
    Writing-rootfs OKAY => success; a benign lookup FAILED is ignored; a FAILED on the
    Sending/Writing-rootfs line, a missing Writing OKAY, a non-zero exit, or our
    '<error:' all => failure."""
    from hrpatch import recon
    # the author's EXACT fastboot 37.0.3 output on the real MX5 (the v5.1 false-FAILED case)
    ok_out = ("Fetching super (offset=0, size=100000)  FAILED (remote: 'unknown command')\n"
              "Failed to fetch first 1048576 bytes of super partition.\n"
              "Sending 'rootfs' (307200 KB)        OKAY [ 22.600s]\n"
              "Writing 'rootfs'                    OKAY [ 16.800s]\n"
              "Finished. Total time: 39.600s")
    assert recon._flash_succeeded(0, ok_out), "the author's real lookup-FAILED + both OKAY must pass"
    # non-zero exit even with both OKAY -> fail
    assert not recon._flash_succeeded(1, ok_out)
    # our wrapper error -> fail
    assert not recon._flash_succeeded(0, "<error: fastboot timed out>")
    # Writing rootfs FAILED -> fail
    assert not recon._flash_succeeded(0,
        "Sending 'rootfs' (307200 KB)  OKAY [ 22.600s]\nWriting 'rootfs'  FAILED (remote: 'x')")
    # Sending rootfs FAILED -> fail
    assert not recon._flash_succeeded(0, "Sending 'rootfs' (307200 KB)  FAILED (remote: 'x')")
    # Sending OKAY but NO Writing OKAY (ambiguous) -> fail
    assert not recon._flash_succeeded(0,
        "FAILED (remote: 'is-logical')\nSending 'rootfs' (307200 KB)  OKAY [ 22.600s]\nFinished.")
    # Writing OKAY but NO Sending OKAY -> fail
    assert not recon._flash_succeeded(0, "Writing 'rootfs'  OKAY [ 16.800s]\nFinished.")
    # a FAILED with no rootfs OKAY lines at all -> fail
    assert not recon._flash_succeeded(0, "FAILED (remote: 'unknown command')")
    # MULTI-PART (sparse): every Sending/Writing chunk must be OKAY
    sparse_ok = ("Sending sparse 'rootfs' 1/2 (307200 KB)  OKAY [ 10.0s]\n"
                 "Writing 'rootfs'                         OKAY [  8.0s]\n"
                 "Sending sparse 'rootfs' 2/2 (131072 KB)  OKAY [  5.0s]\n"
                 "Writing 'rootfs'                         OKAY [  4.0s]\n"
                 "Finished. Total time: 27.0s")
    assert recon._flash_succeeded(0, sparse_ok), "all sparse chunks OKAY must pass"
    # one of the sparse Writing chunks is NOT okay (exit still 0) -> fail
    sparse_bad_write = ("Sending sparse 'rootfs' 1/2 (307200 KB)  OKAY [ 10.0s]\n"
                        "Writing 'rootfs'                         OKAY [  8.0s]\n"
                        "Sending sparse 'rootfs' 2/2 (131072 KB)  OKAY [  5.0s]\n"
                        "Writing 'rootfs'                         FAILED (remote: 'x')")
    assert not recon._flash_succeeded(0, sparse_bad_write), "a failed sparse chunk must fail"
    # one sparse Send chunk not okay -> fail
    sparse_bad_send = ("Sending sparse 'rootfs' 1/2 (307200 KB)  OKAY [ 10.0s]\n"
                       "Writing 'rootfs'                         OKAY [  8.0s]\n"
                       "Sending sparse 'rootfs' 2/2 (131072 KB)  FAILED (remote: 'x')")
    assert not recon._flash_succeeded(0, sparse_bad_send)
    # LAST-CHUNK GAP: the final sparse chunk is SENT (OKAY) but its Writing line never
    # appears -> writes < sends -> must fail (not masked by earlier chunks' OKAY).
    sparse_missing_last_write = ("Sending sparse 'rootfs' 1/2 (307200 KB)  OKAY [ 10.0s]\n"
                                 "Writing 'rootfs'                         OKAY [  8.0s]\n"
                                 "Sending sparse 'rootfs' 2/2 (131072 KB)  OKAY [  5.0s]\n"
                                 "Finished. Total time: 23.0s")
    assert not recon._flash_succeeded(0, sparse_missing_last_write), "missing last Writing must fail"
    print("OK flash_succeeded_unit: judged by exit code + EVERY Sending/Writing rootfs OKAY "
          "(incl. sparse chunks); lookup FAILED ignored; missing/failed OKAY all fail")

def test_cli_stock_pin():
    """--stock must only accept an installer whose stock rootfs hash is PINNED, so a
    hybrid pointed at via --stock can't self-certify. Unknown hash => refused (rc 2)
    before any FLASH prompt; after registering the hash, the pin check passes (and the
    typed-FLASH prompt then aborts under EOF -> rc 1). Pure stdlib, no fastboot."""
    from hrpatch import cli, backup as BK, recon
    import io
    work = tempfile.mkdtemp(prefix="hrtest-")
    saved = set(recon.KNOWN_STOCK_ROOTFS_SHA256)
    saved_oem = set(recon._ACCEPTED_OEM_UNLOCK_SHA256)
    saved_stdin = sys.stdin
    # The CLI prompts `input("Type FLASH")`; with a real open stdin that BLOCKS. Give it
    # an empty stream so input() raises EOFError immediately, no matter how the suite is
    # launched (don't rely on the runner's stdin being closed).
    sys.stdin = io.StringIO("")
    try:
        installer_path = os.path.join(work, "mx5-installer.img")
        # append a made-up unlock token (parse ignores trailing bytes) + register its hash,
        # so load_oem_unlock can read+verify a code from this stand-in installer
        _FAKE_TOKEN = b"inmusic-unlock-magic-0123456789abcdef"
        recon.register_known_oem_unlock(hashlib.sha256(_FAKE_TOKEN).hexdigest())
        open(installer_path, "wb").write(_synthetic_mx5() + b"\n" + _FAKE_TOKEN + b"\n")
        stock_sha, _sz = BK.stock_rootfs_sha256(installer_path)
        assert not recon.is_known_stock_rootfs(stock_sha), "synthetic hash must start unpinned"
        img = os.path.join(work, "flashme.img"); open(img, "wb").write(b"\x00" * 64)

        # unknown stock hash -> refused (rc 2), never reaches the FLASH prompt
        rc = cli.main(["flash-rootfs", img, "--stock", installer_path])
        assert rc == 2, f"--stock with an unpinned rootfs must refuse, got rc={rc}"

        # register it (augmentable) -> pin check passes; EOF at the prompt aborts (rc 1)
        recon.register_known_stock_rootfs(stock_sha)
        assert recon.is_known_stock_rootfs(stock_sha)
        rc2 = cli.main(["flash-rootfs", img, "--stock", installer_path])
        assert rc2 == 1, f"after pinning, the FLASH prompt should abort under EOF (rc 1), got {rc2}"
        print("OK cli_stock_pin: --stock refuses an unpinned (hybrid-shaped) rootfs; a "
              "registered known-good stock hash passes the pin check")
    finally:
        sys.stdin = saved_stdin
        recon.KNOWN_STOCK_ROOTFS_SHA256.clear()
        recon.KNOWN_STOCK_ROOTFS_SHA256.update(saved)
        recon._ACCEPTED_OEM_UNLOCK_SHA256.clear()
        recon._ACCEPTED_OEM_UNLOCK_SHA256.update(saved_oem)
        shutil.rmtree(work, ignore_errors=True)

def test_backup_gadget_boot_lun_drop():
    """A boot area that the gadget can't open is DROPPED with a message, and the
    main eMMC LUN still comes up READY (N3)."""
    import shutil as _sh, subprocess
    if not _sh.which("sh"):
        print("SKIP backup_gadget_boot_lun_drop: no POSIX sh"); return
    sb, udc = _fake_sysblock(True, with_boot=True), _fake_udc(True)
    cfg = _scratch("cfg-")
    env = dict(os.environ, AZ01_TEST="1", AZ01_CONFIGFS=cfg, AZ01_SYSBLOCK=sb,
               AZ01_UDC_DIR=udc, AZ01_DEV="/dev", AZ01_TEST_UNOPENABLE="mmcblk0boot0")
    out = subprocess.run(["sh", "-c", f'. "{_SCRIPT}"'], capture_output=True, text=True, env=env).stdout
    tok = next((l[len("RESULT="):] for l in out.splitlines() if l.startswith("RESULT=")), "(none)")
    assert tok.startswith("READY") and "luns=2" in tok, f"expected READY luns=2, got {tok!r}"
    assert "dropping it" in out, f"expected a drop message, got:\n{out}"
    msd = os.path.join(cfg, "usb_gadget", "az01backup", "functions", "mass_storage.0")
    files = [open(os.path.join(msd, f"lun.{i}", "file")).read().strip() for i in range(2)]
    assert any(f.endswith("/mmcblk0") for f in files), files
    assert any(f.endswith("boot1") for f in files), files
    assert not any(f.endswith("boot0") for f in files), f"boot0 should have been dropped: {files}"
    for d in (sb, udc, cfg): shutil.rmtree(d, ignore_errors=True)
    print("OK backup_gadget_boot_lun_drop: unopenable boot0 dropped; main eMMC + boot1 still READY")

def test_overlay_freshener_keeps_the_journal_across_an_image_change():
    """az01-hybrid-overlay-fresh.sh, run for real: on a build-id change the /var overlay's journal
    is MOVED to system/prev-journal (a rename, replacing an older one, trimmed to the cap) and
    everything else in the overlay dirs is wiped as before; the same id changes nothing; the
    hardware test's own journal is not kept."""
    import subprocess, time
    from hrpatch import stage1
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hrpatch", "assets", "az01-hybrid-overlay-fresh.sh")
    work = _scratch("hrtest-fresh-")
    data, idf = os.path.join(work, "data"), os.path.join(work, "build-id")
    sysd = os.path.join(data, "system")
    jdir = os.path.join(sysd, "var/overlay/log/journal")
    prev = os.path.join(sysd, "prev-journal")
    mid = "0123456789abcdef0123456789abcdef"

    def put(path, content=b"x"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").write(content)

    def fill(tag, journal=True):
        for rel in ("etc/overlay/hostname", "etc/.work/work/x", "var/overlay/lib/thing", "var/overlay/log/other.log", "var/.work/work/y"):
            put(os.path.join(sysd, rel), tag.encode())
        if journal:
            put(os.path.join(jdir, mid, "system.journal"), b"JOURNAL-" + tag.encode())
            put(os.path.join(jdir, mid, "system@old.journal"), b"OLD-" + tag.encode())

    def run(build_id, **env):
        open(idf, "w").write(build_id + "\n")
        return subprocess.run(["sh", script], env=dict(os.environ, AZ01_DATA_MP=data, AZ01_BUILD_ID_FILE=idf, **env),
                              capture_output=True, text=True, timeout=60)

    def tree(root):
        return sorted(os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs)

    # 1. the live system ran (its journal is in the /var overlay); now the hardware test boots
    fill("live1"); put(os.path.join(sysd, ".az01-hybrid-build-id"), b"live-aaaa\n")
    put(os.path.join(data, "Evil", "evil.db"), b"the user's data")
    ino = os.stat(os.path.join(jdir, mid, "system.journal")).st_ino
    r = run("diag-bbbb")
    assert r.returncode == 0 and "kept the journal" in r.stdout, r.stdout + r.stderr
    assert tree(prev) == [f"{mid}/system.journal", f"{mid}/system@old.journal"], tree(prev)
    assert open(os.path.join(prev, mid, "system.journal"), "rb").read() == b"JOURNAL-live1"
    assert os.stat(os.path.join(prev, mid, "system.journal")).st_ino == ino, "the journal was copied, not renamed"
    for d in ("etc/overlay", "etc/.work", "var/overlay", "var/.work"):
        assert not os.path.exists(os.path.join(sysd, d)), f"{d} was not wiped"
    assert tree(sysd) == [".az01-hybrid-build-id", f"prev-journal/{mid}/system.journal", f"prev-journal/{mid}/system@old.journal"], tree(sysd)
    assert open(os.path.join(sysd, ".az01-hybrid-build-id")).read() == "diag-bbbb\n"
    assert open(os.path.join(data, "Evil", "evil.db"), "rb").read() == b"the user's data", "nothing outside system/ is touched"

    # 2. the same image again: nothing changes (overlays AND the kept journal stay)
    fill("diag1")
    before = tree(sysd)
    r = run("diag-bbbb")
    assert r.returncode == 0 and "unchanged" in r.stdout and tree(sysd) == before
    assert open(os.path.join(prev, mid, "system.journal"), "rb").read() == b"JOURNAL-live1"

    # 3. a newer hardware test, then back to live: the test's OWN journal is wiped with the rest,
    #    and the journal of the Flex starts is still the kept one
    for new_id in ("diag-cccc", "live-aaaa"):
        fill("diagN")
        r = run(new_id)
        assert r.returncode == 0 and "kept the journal" not in r.stdout, r.stdout
        assert not os.path.exists(os.path.join(sysd, "var/overlay")) and not os.path.exists(os.path.join(sysd, "etc/overlay"))
        assert open(os.path.join(prev, mid, "system.journal"), "rb").read() == b"JOURNAL-live1", "a hardware test's journal replaced the Flex one"

    # 4. live ran again and failed again; the hardware test comes back: the NEWER journal replaces the older
    fill("live2")
    os.remove(os.path.join(jdir, mid, "system@old.journal"))
    r = run("diag-cccc")
    assert r.returncode == 0 and tree(prev) == [f"{mid}/system.journal"], tree(prev)
    assert open(os.path.join(prev, mid, "system.journal"), "rb").read() == b"JOURNAL-live2"

    # 5. no journal in the overlay: the older kept one stays, the rest is wiped
    fill("live3", journal=False)
    r = run("diag-dddd")
    assert r.returncode == 0 and not os.path.exists(os.path.join(sysd, "var/overlay"))
    assert open(os.path.join(prev, mid, "system.journal"), "rb").read() == b"JOURNAL-live2"

    # 6. no marker at all (first start after an install over an older system): kept as well
    shutil.rmtree(sysd); fill("first")
    r = run("diag-eeee")
    assert r.returncode == 0 and open(os.path.join(prev, mid, "system.journal"), "rb").read() == b"JOURNAL-first"

    # 7. the cap: a journal bigger than it loses its OLDEST files until it fits (journald keeps
    #    the live one at 16 MiB already; the script's own figure is the same)
    shutil.rmtree(sysd); fill("big", journal=False)
    put(os.path.join(sysd, ".az01-hybrid-build-id"), b"live-aaaa\n")
    now = time.time()
    for i, name in enumerate(("system@1.journal", "system@2.journal", "system@3.journal", "system.journal")):
        f = os.path.join(jdir, mid, name)
        put(f, os.urandom(300 * 1024))
        os.utime(f, (now - 1000 + i * 100, now - 1000 + i * 100))
    r = run("diag-ffff", AZ01_PREV_JOURNAL_MAX_KIB="700")
    assert r.returncode == 0 and tree(prev) == [f"{mid}/system.journal", f"{mid}/system@3.journal"], tree(prev)
    body = open(script).read()
    assert 'PREV_MAX_KIB="${AZ01_PREV_JOURNAL_MAX_KIB:-16384}"' in body and stage1.JOURNAL_MAX_MIB * 1024 == 16384, "the cap is the journal's own 16 MiB"
    # the kept journal can never grow: it is replaced, not added to, at each image change, then trimmed
    assert 'rm -rf "$PREV_JOURNAL"' in body and body.index('rm -rf "$PREV_JOURNAL"') < body.index('mv "$JOURNAL" "$PREV_JOURNAL"'), "the old kept journal goes first"
    assert "cp " not in body and 'mv "$JOURNAL" "$PREV_JOURNAL"' in body, "a rename, never a copy"
    print("ok   overlay_freshener_keeps_the_journal_across_an_image_change")


def test_usb_image_size_and_guard_verdict_by_free_space():
    """The space fix, run for real (the lines stage1 puts into create_usb_img, and the guard
    script): USB image = min(256, max(48, free - 128)) MiB, a small drive rather than none; only
    when fewer than 96 MiB would be left (free < 48 + 96 = 144) is no image made and the app held
    back. The guard counts what an old image without its flag gives back. At 100, 128, 150, 200,
    280, 400, 756 and 2000 MiB free, with and without a hybrid usb.img. When the guard blocks it
    draws a message into the framebuffer; the picture is decoded again here."""
    import re, subprocess
    from hrpatch import stage1
    assert (stage1.USB_CAP_MIB, stage1.USB_HEADROOM_MIB, stage1.USB_MIN_MIB, stage1.USB_RESERVE_MIB, stage1.FREE_FLOOR_MIB) == (256, 128, 48, 96, 144)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    guard = os.path.join(root, "hrpatch", "assets", "az01-hybrid-usb-guard.sh")
    work = _scratch("hrtest-space-")
    data = os.path.join(work, "data"); os.makedirs(os.path.join(data, "Evil"))
    img, flag = os.path.join(data, "Evil", "usb.img"), os.path.join(data, "Evil", "new_usb_flag")
    bindir = os.path.join(work, "bin"); os.makedirs(bindir)
    # df and du as the MX5 would answer (the test's own disk says nothing about an MX5)
    open(os.path.join(bindir, "df"), "w").write(
        '#!/bin/sh\necho "Filesystem 1048576-blocks Used Available Capacity Mounted on"\n'
        'echo "/dev/mmcblk0p8 3093 2700 $FAKE_FREE_MIB 95% /data"\n')
    open(os.path.join(bindir, "du"), "w").write('#!/bin/sh\ncase "$*" in\n*usb.img*) echo "$FAKE_IMG_KIB\t/data/Evil/usb.img" ;;\n'
                                                '*) echo "${FAKE_OWN_KIB:-0}\t/data/system" ;;\nesac\n')
    for t in ("df", "du"):
        os.chmod(os.path.join(bindir, t), 0o755)
    fbsys, fbdev = os.path.join(work, "fb0"), os.path.join(work, "fb0.raw")
    os.makedirs(fbsys)

    def guard_env(free, img_kib=0, own_kib=0, **env):
        e = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_FREE_MIB=str(free), FAKE_IMG_KIB=str(img_kib), FAKE_OWN_KIB=str(own_kib),
                 AZ01_DATA_MP=data, AZ01_FREE_FLOOR_MIB=str(stage1.FREE_FLOOR_MIB), AZ01_FB_SYS=fbsys, AZ01_FB_DEV=fbdev, AZ01_USB_GUARD=guard, LC_ALL="C")
        e.update(env)
        return e
    def run_guard(free, img_kib=0, own_kib=0, **env):
        return subprocess.run(["sh", guard], env=guard_env(free, img_kib, own_kib, **env), capture_output=True, text=True, timeout=60)

    # the create_usb_img lines exactly as the build inserts them, after the stock line, in a file
    # that is SOURCED as runevil sources create_usb_img
    snippet = os.path.join(work, "create_usb_img")
    open(snippet, "w").write("img_mb_size=$(expr $total_free - 500) # space for evil.db and /var + /etc overlays\n"
                             + "\n".join(stage1._CAP_LINES) + '\necho "CREATE=$img_mb_size"\n')
    def create_size(free, own_kib=0):
        r = subprocess.run(["sh", "-c", f'total_free={free}; . "{snippet}"; echo "RUNEVIL-GOES-ON"'], capture_output=True, text=True, timeout=30,
                           env=guard_env(free, own_kib=own_kib))
        assert "RUNEVIL-GOES-ON" in r.stdout, f"create_usb_img must return to runevil, never end it: {r.stdout!r} {r.stderr!r}"
        m = re.search(r"CREATE=(-?\d+)", r.stdout)
        return int(m.group(1)) if m else None

    # ---- no hybrid usb.img yet (the first start after an install)
    want = {100: (False, None), 128: (False, None), 150: (True, 48), 200: (True, 72), 280: (True, 152), 400: (True, 256), 756: (True, 256), 2000: (True, 256)}
    for free, (allowed, size) in want.items():
        for f in (img, flag):
            if os.path.exists(f): os.remove(f)
        r = run_guard(free)
        assert (r.returncode == 0) is allowed, f"{free} MiB free: guard {r.returncode} {r.stdout} {r.stderr}"
        made = create_size(free)
        assert made == size, f"{free} MiB free: create_usb_img would make {made} MiB, want {size}"
        if allowed:
            assert f"allowed: {free} MiB effective free" in r.stdout and f"(>= 144); the app may (re)create usb.img ({size} MiB)" in r.stdout, r.stdout
            assert (f"Smaller than 256 MiB: only {free} MiB free." in r.stdout) is (size < 256), f"a smaller drive is said, with why: {r.stdout}"
            assert size == min(256, max(48, free - 128)) and free - size >= stage1.USB_RESERVE_MIB, "at least 96 MiB must stay free"
        else:
            assert f"only {free} MiB effective free" in r.stderr and "(floor 144 MiB)" in r.stderr and "refusing to start the app" in r.stderr, r.stderr
    # the edges: 143 is refused, 144 gets the smallest image and leaves exactly 96; the smallest lasts up to 176
    assert run_guard(143).returncode == 1 and run_guard(144).returncode == 0 and create_size(144) == 48
    assert create_size(176) == 48 and create_size(177) == 49 and create_size(383) == 255 and create_size(384) == 256
    for free in (143, 128, 100, 0, -5):
        assert create_size(free) is None, f"{free} MiB: no image may be made"
    r = subprocess.run(["sh", "-c", f'total_free=; . "{snippet}"; echo "RUNEVIL-GOES-ON"'], capture_output=True, text=True, env=guard_env(0, own_kib=200 * 1024))
    assert "CREATE=" not in r.stdout and "RUNEVIL-GOES-ON" in r.stdout, "free space unreadable: no image, and runevil goes on"
    # on a machine without the guard (its path as on the MX5): the lines still work, with nothing added
    r = subprocess.run(["sh", "-c", f'total_free=150; . "{snippet}"; echo "RUNEVIL-GOES-ON"'], capture_output=True, text=True, env=dict(guard_env(150, own_kib=99999), AZ01_USB_GUARD="/nonexistent/guard"))
    assert "CREATE=48" in r.stdout and "RUNEVIL-GOES-ON" in r.stdout, r.stdout + r.stderr

    # ---- what Flex's own files already take counts as free: a refused start leaves the number as it was.
    # Every start writes under system/ before the guard runs (a new 4 MiB journal file after each start
    # that ended by pulling the plug). The tester's MX5: 148 MiB before Flex wrote anything.
    def credit(own_kib, **env):
        r = subprocess.run(["sh", guard, "credit"], env=guard_env(0, own_kib=own_kib, **env), capture_output=True, text=True, timeout=60)
        assert r.returncode == 0 and r.stderr == "", r.stderr
        return r.stdout
    assert credit(0) == "0\n" and credit(4096) == "4\n" and credit(48 * 1024) == "48\n" and credit(300 * 1024) == "48\n" and credit("") == "0\n" and credit("x") == "0\n", \
        "the credit: whole MiB, at most 48, and always a number"
    assert stage1.USB_CREDIT_CAP_MIB == 48 == 2 * stage1.JOURNAL_MAX_MIB + 16 and stage1.FREE_FLOOR_MIB - stage1.USB_MIN_MIB - stage1.USB_CREDIT_CAP_MIB >= 48, \
        "the credit covers both journals at their caps, and at the floor at least 48 MiB are still really free after the smallest drive is made"
    assert f'CREDIT_CAP_MIB="${{AZ01_USB_CREDIT_CAP_MIB:-{stage1.USB_CREDIT_CAP_MIB}}}"' in open(guard).read()
    r = run_guard(140, own_kib=8 * 1024)
    assert r.returncode == 0 and "allowed: 148 MiB effective free" in r.stdout and create_size(140, own_kib=8 * 1024) == 48, \
        f"148 MiB of which Flex's first seconds took 8: allowed, as it would have been before them: {r.stdout} {r.stderr}"
    seen = set()
    for n in range(0, 11):                                   # start after start refused, each one 4 MiB of journal more
        own = 4 + 4 * n
        r = run_guard(143 - own, own_kib=own * 1024)
        seen.add((r.returncode, re.search(r"only (\d+) MiB effective free", r.stderr).group(1), create_size(143 - own, own_kib=own * 1024)))
    assert seen == {(1, "143", None)}, f"eleven refused starts (journald itself stops at its 16 MiB cap): the same number and verdict every time: {seen}"
    assert f"(139 free + 0 released by the old image + 4 that Flex's own files already take)" in run_guard(139, own_kib=4096).stderr
    # the guard and create_usb_img always agree, with any mix of free space and own files
    for free in (0, 60, 95, 96, 100, 120, 139, 140, 143, 144, 150, 200, 400):
        for own in (0, 3, 4, 8, 44, 47, 48, 49, 96, 500):
            allowed, made = run_guard(free, own_kib=own * 1024).returncode == 0, create_size(free, own_kib=own * 1024)
            eff = free + min(own, 48)
            assert allowed is (made is not None) is (eff >= 144), f"{free} free, {own} own: guard {allowed}, create {made}"
            if made:
                assert made == min(256, max(48, eff - 128)) and free - made >= 48, f"{free} free, {own} own: {made} MiB, and at least 48 MiB really free afterwards"
    # with real files and the real du: a journal file of 4 MiB more under system/ and 4 MiB less free, three times over
    real = os.path.join(work, "real"); os.makedirs(os.path.join(real, "Evil")); jdir = os.path.join(real, "system", "var", "overlay", "log", "journal"); os.makedirs(jdir)
    rbin = os.path.join(work, "rbin"); os.makedirs(rbin); shutil.copy(os.path.join(bindir, "df"), rbin)
    numbers = []
    for n in range(1, 4):
        open(os.path.join(jdir, f"system@{n}.journal"), "wb").write(os.urandom(4 * 1048576))
        e = guard_env(148 - 4 * n, AZ01_DATA_MP=real, PATH=rbin + os.pathsep + os.environ["PATH"])
        r = subprocess.run(["sh", guard], env=e, capture_output=True, text=True, timeout=60)
        numbers.append((r.returncode, re.search(r"(\d+) MiB effective free", r.stdout + r.stderr).group(1)))
    assert numbers == [(0, "148")] * 3, f"real files: {numbers}"
    shutil.rmtree(real)

    # ---- a hybrid usb.img WITH its flag: reused, no check, whatever is free
    open(img, "wb").write(b"x"); open(flag, "w").write("exfat\n")
    for free in want:
        r = run_guard(free, img_kib=256 * 1024)
        assert r.returncode == 0 and "allowed:" in r.stdout and "image is reused, no space check" in r.stdout, f"{free}: {r.stdout} {r.stderr}"
    # ---- a hybrid usb.img WITHOUT its flag: runevil deletes it first, so its space counts
    os.remove(flag)
    old = 100                                                # MiB the old image really occupies
    for free, (_a, _s) in want.items():
        r = run_guard(free, img_kib=old * 1024)
        eff = free + old
        assert (r.returncode == 0) is (eff >= 144), f"{free}+{old}: {r.returncode}"
        if eff >= 144:
            assert f"allowed: {eff} MiB effective free" in r.stdout and f"usb.img ({min(256, max(48, eff - 128))} MiB)" in r.stdout, r.stdout
        else:
            assert f"only {eff} MiB effective free on {data} ({free} free + {old} released by the old image + 0 that Flex's own files already take)" in r.stderr, r.stderr
    r = run_guard(30, img_kib=100 * 1024)
    assert r.returncode == 1 and "only 130 MiB effective free" in r.stderr, r.stderr
    os.remove(img)
    # df unreadable: fail closed
    r = run_guard("")
    assert r.returncode == 1 and "could not read free space" in r.stderr, r.stderr
    # the guard never writes on the data partition and never looks at the stock image
    body = open(guard).read()
    code = re.sub(r"(?m)^\s*#.*$", "", body)
    assert "rm " not in code and "fallocate" not in code and "truncate" not in code and "mkdir" not in code and "media/az01-internal" not in code, "the guard must change nothing"
    writes = [l.strip() for l in code.splitlines() if re.search(r"(?<![0-9&>])>>?\s*[\"/]", l.replace("2>/dev/null", ""))]
    assert len(writes) == 1 and '> "$FB_DEV"' in writes[0], f"the only thing the guard writes is the screen: {writes}"

    # ---- the message on the screen, in three framebuffer formats (nothing is assumed about the panel)
    # bytes, not characters: a tr under a UTF-8 locale (macOS) writes \\377 as C3 BF, and the
    # picture would be longer than the framebuffer. The guard keeps the toolkit's own locale rule.
    assert "LC_ALL=C tr '01' '\\000\\377' > \"$FB_DEV\"" in body and "    LC_ALL=C awk -v vsize=" in body, "the screen's awk and tr run with LC_ALL=C"
    assert ">= 144 MiB (the 48 MiB smallest" in body and "max(48 MiB, non-root free - 128 MiB)" in body and "64 MiB" not in body and "192" not in body, "the guard's own description has the numbers it uses"
    font = dict(re.findall(r'f\["(.)"\]="([01]{35})"', body))
    assert len(font) == 39, f"A-Z, 0-9, '.', ',' and space: {len(font)} glyphs"
    def decode(raw, vw, vh, bpp, stride, w, h, n, cols=30):
        B = bpp // 8
        assert len(raw) == vh * stride, f"the whole framebuffer is written, no more: {len(raw)} != {vh * stride}"
        assert set(raw) <= {0, 255}, "only black and white bytes"
        lit = lambda x, y: raw[y * stride + x * B] == 255
        for x in range(vw):                                  # every byte of a pixel is the same
            for y in range(0, vh, 7):
                px = raw[y * stride + x * B:y * stride + x * B + B]
                assert px in (b"\x00" * B, b"\xff" * B), px
        ys = [y for y in range(vh) if any(raw[y * stride:y * stride + vw * B])]
        xs = [x for x in range(vw) if any(lit(x, y) for y in ys)]
        assert ys and ys[-1] < h and xs[-1] < w, "the text is inside the visible screen"
        k = min(w // (cols * 6 + 4), h // (n * 9 + 4))
        x0, y0 = (w - cols * 6 * k) // 2, (h - n * 9 * k) // 2
        lines = []
        for i in range(n):
            t = ""
            for c in range(cols):
                bits = "".join("1" if lit(x0 + (c * 6 + b) * k + k // 2, y0 + (i * 9 + r) * k + k // 2) else "0" for r in range(7) for b in range(5))
                got = [ch for ch, g in font.items() if g == bits]
                assert got, f"line {i} column {c}: not a letter of the font: {bits}"
                t += got[0]
            lines.append(t.rstrip())
        return lines, k
    for vw, vh, bpp, stride, mode in ((800, 480, 32, 3200, "U:800x480p-60"), (480, 272, 16, 960, ""), (800, 960, 32, 3328, "U:800x480p-60"), (480, 800, 24, 1440, "")):
        for name, val in (("virtual_size", f"{vw},{vh}"), ("bits_per_pixel", str(bpp)), ("stride", str(stride)), ("modes", mode)):
            open(os.path.join(fbsys, name), "w").write(val + "\n")
        open(fbdev, "wb").close()
        w, h = (int(x) for x in re.findall(r"\d+", mode)[:2]) if mode else (vw, vh)
        top = ["NOT ENOUGH FREE INTERNAL", "STORAGE FOR FLEX PRIME.", "130 MB FREE, NEEDS 144 MB.", "", "DELETING FILES IN USB TRANSFER", "DOES NOT FREE THIS SPACE.", ""]
        hint = ["CHOOSE INSIDE WHEN YOU INSTALL", "TO GIVE FLEX PRIME MORE ROOM.", ""]
        end = ["RUN THE HARDWARE TEST, OR GO", "BACK TO FIRMWARE 2.7."]
        # the way to more room is named only when the MX5's own drive is there without a Flex drive in it
        state = os.path.join(data, "Evil", "az01-inside.state")
        for reason, want_hint in ((None, False), ("no-folder", True), ("no-file", True), ("no-stock-image", False), ("dirty-boot", False), ("ok", False)):
            if reason is None:
                if os.path.exists(state): os.remove(state)
            else:
                open(state, "w").write(f"mode=alongside\nreason={reason}\nscan_ms=10\n")
            r = run_guard(130)
            assert r.returncode == 1, r.stderr
            want_lines = top + (hint if want_hint else []) + end
            lines, k = decode(open(fbdev, "rb").read(), vw, vh, bpp, stride, w, h, len(want_lines))
            assert lines == want_lines, (reason, lines)
            assert k >= 2 and max(len(l) for l in lines) <= 30 and len(lines) <= 12, f"letters at least twice their 5x7 size, also on the smallest panel: {k}"
        os.remove(state)
        r = run_guard("")
        lines, k = decode(open(fbdev, "rb").read(), vw, vh, bpp, stride, w, h, 6, cols=29)
        assert r.returncode == 1 and lines == top[:2] + ["FREE SPACE COULD NOT BE READ.", ""] + end and k >= 2, lines
    # allowed: nothing is drawn; a framebuffer that makes no sense: nothing is drawn, the verdict stands
    open(fbdev, "wb").close()
    assert run_guard(400).returncode == 0 and os.path.getsize(fbdev) == 0, "an allowed start draws nothing"
    for name, val in (("bits_per_pixel", "8"), ("virtual_size", "0,0"), ("virtual_size", "99999,99999")):
        open(os.path.join(fbsys, "virtual_size"), "w").write("800,480\n"); open(os.path.join(fbsys, "bits_per_pixel"), "w").write("32\n")
        open(os.path.join(fbsys, name), "w").write(val + "\n")
        open(fbdev, "wb").close()
        r = run_guard(130)
        assert r.returncode == 1 and "refusing" in r.stderr and os.path.getsize(fbdev) == 0, f"{name}={val}: {os.path.getsize(fbdev)}"
    shutil.rmtree(fbsys)
    r = run_guard(130, AZ01_FB_DEV=os.path.join(work, "no-such-fb"))
    assert r.returncode == 1 and "refusing" in r.stderr and not os.path.exists(os.path.join(work, "no-such-fb")), "no screen: still refused, nothing created"
    print("OK usb_image_size_and_guard_verdict_by_free_space: 100 and 128 blocked; 150 -> 48, 200 -> 72, 280 -> 152, 400/756/2000 -> 256 MiB; "
          "an image with its flag is reused, one without gives its space back; what Flex's own files take counts as free (a refused start "
          "leaves the number as it was); the blocked message is drawn and reads back")


def _mk_stage1_flex_tree(work, name="flex1"):
    """A Flex-like rootfs for Stage 1: the real data layout + /boot (via _mk_hybrid_tree),
    plus create_usb_img with the stock `$total_free - 500` anchor, evil.service + its enable
    link, a fake busybox carrying the applets the Stage 1 scripts use (+ PATH symlinks), and
    real journalctl/systemctl binaries. No *.rbin, and stubbed az01-update/az01-data-mkfs so
    the controller-flash assert passes."""
    tree, DMP = _mk_hybrid_tree(work, name)
    sd = "etc/systemd/system"
    for d in ("usr/Evil/Scripts", "usr/bin", "usr/sbin",
              sd + "/multi-user.target.wants"):
        os.makedirs(os.path.join(tree, d), exist_ok=True)
    # create_usb_img with the exact stock anchor line
    open(os.path.join(tree, "usr/Evil/Scripts/create_usb_img"), "w").write(
        "#!/bin/sh\n. /usr/Evil/Scripts/def_vars\nmkdir -p /data/Evil\n"
        "if [ ! -e $img_path ]; then\n"
        "\ttotal_free=`df -m -P $evil_path | awk '/\\// { print $4 }'`\n"
        "\timg_mb_size=$(expr $total_free - 500) # space for evil.db and /var + /etc overlays\n"
        "\timg_block_size=4096\n"
        "\tdd if=/dev/zero of=$img_path bs=$img_block_size seek=1 count=0\n"
        "fi\n")
    # evil.service + its enable link (must be dropped by the diagnostic wiring)
    open(os.path.join(tree, sd, "evil.service"), "w").write(
        "[Unit]\nDescription=HeadRush app\n[Service]\nExecStart=/usr/Evil/Evil\n"
        "[Install]\nWantedBy=multi-user.target\n")
    _fx_symlink("../evil.service",
                os.path.join(tree, sd, "multi-user.target.wants"), "evil.service")
    # stubbed dangerous executables (so assert_controller_flash_blocked passes)
    for stem in ("az01-update", "az01-data-mkfs"):
        open(os.path.join(tree, "usr/sbin", stem), "w").write(
            "#!/bin/sh\n# neutralised by hrpatch: this component is disabled on the MX5 hybrid\nexit 0\n")
    # fake busybox + applets the guard + probe need, with PATH symlinks
    applets = ["[", "[[", "awk", "basename", "blockdev", "cat", "chmod", "cmp", "cp", "cut", "date", "dd", "df", "dmesg", "du",
               "fdisk", "grep", "gunzip", "head", "kill", "ln", "losetup", "ls", "lsmod", "mkdir", "modprobe", "mount", "mountpoint", "mv",
               "od", "printf", "rm", "rmdir", "sed", "sha256sum", "sleep", "sort", "sync", "tail", "touch", "tr", "truncate", "umount",
               "uname", "wc", "zcat"]
    table = b"\x00".join(a.encode() for a in applets) + b"\x00"
    open(os.path.join(tree, "usr/bin/busybox"), "wb").write(
        b"\x7fELF" + os.urandom(2048) + table + os.urandom(128))
    for a in applets:
        if a in ("[", "[["):
            continue
        try:
            _fx_symlink("busybox", os.path.join(tree, "usr/bin"), a)
        except FileExistsError:
            pass
    # journalctl + systemctl are REAL binaries on PATH (not busybox applets)
    for b in ("journalctl", "systemctl"):
        open(os.path.join(tree, "usr/bin", b), "wb").write(b"\x7fELF systemd\n")
    # ... and so are the two tools the "Inside the MX5 drive" map builder needs beyond BusyBox
    for b in ("dmsetup", "mkfs.exfat"):
        open(os.path.join(tree, "usr/sbin", b), "wb").write(b"\x7fELF tool\n")
    return tree, DMP

def _synthetic_installer_pair(work, flex_version="5.2.0"):
    """A Flex updater and an MX5 updater, both made up but REAL in shape (an AZ0x container and an
    FDT container, each holding a real small ext4), that the whole unchanged pipeline accepts: the
    build, the flash gate's reference build and the stock restore. Returns
    (flex_installer, flex_rootfs_sha256, mx5_installer, mx5_rootfs_sha256). The caller pins the two
    hashes for the length of its test (and puts the pins back); the real pins are never used.
    flex_version "5.1" makes a rootfs shaped like Flex Prime 5.1's: its newest release notes are
    5.1.0.md and it has no 5.2.0.md (tests/test_check.py)."""
    tree, _dmp = _mk_stage1_flex_tree(work, "flexsrc")
    for d in ("usr/Evil/Resources", "usr/Evil/ReleaseNotes"):
        os.makedirs(os.path.join(tree, d), exist_ok=True)
    open(os.path.join(tree, "usr/Evil/Resources/LockScreenLogo.png"), "wb").write(
        b"\x89PNG\r\n\x1a\n" + b"ORIGINAL-LOGO" * 32)
    open(os.path.join(tree, "usr/Evil/ReleaseNotes/5.1.0.md"), "wb").write(
        b"Firmware v5.1.0\n\n## Introducing Neural Amp Modeler Support\n- Load 1 NAM A2 per rig\n")
    if flex_version != "5.1":
        open(os.path.join(tree, "usr/Evil/ReleaseNotes/5.2.0.md"), "wb").write(
            b"Firmware v5.2.0\n\n### NAM (Neural Amp Modeler)\n- up to 2 NAM A2 Full\n")
    img = os.path.join(work, "flex-rootfs.img"); _mk_ext4(tree, img, blocks="32768")
    raw = open(img, "rb").read()
    payload = lzma.compress(raw, preset=1)
    off = 0x400                                              # one PART section named rootfs
    buf = bytearray(off + len(payload))
    buf[0:4] = b"AZ0x"; buf[0x38:0x38 + 6] = b"rootfs"
    buf[0xa0:0xa4] = b"PART"
    buf[0xa4:0xc0] = struct.pack("<IQQQ", 1, off, len(payload), 0)
    buf[0xc0:0xe0] = hashlib.sha256(payload).digest()
    buf[off:] = payload
    flex = os.path.join(work, "flex-installer.img"); open(flex, "wb").write(bytes(buf))
    mx5, mx5_sha = _make_mx5_stock_installer(work, with_mounts=True)
    return flex, hashlib.sha256(raw).hexdigest(), mx5, mx5_sha

def _build_stage1_mode(work, name, mode):
    """Build one Stage 1 image (diag or live) on an isolated, feature-matched synthetic Flex
    rootfs and return (img_path, data_mp, report). No installers needed."""
    from hrpatch import hybrid, stage1
    import subprocess
    tree, DMP = _mk_stage1_flex_tree(work, name=name)
    img = os.path.join(work, name + ".img"); _mk_ext4(tree, img, blocks="32768")
    hybrid.isolate_data_partition(img)                      # build isolates the data partition first
    subprocess.run(["e2fsck", "-fy", img], capture_output=True, text=True)
    report = {}
    stage1.match_stock_ext4_features(img, report)           # the author check 1: tune2fs strip + parity
    subprocess.run(["e2fsck", "-fy", img], capture_output=True, text=True)
    FLEX_SHA = "f" * 64                                     # a stand-in Flex rootfs sha for build-id
    stage1.apply_stage1(img, DMP, mode, FLEX_SHA, report)
    subprocess.run(["e2fsck", "-fy", img], capture_output=True, text=True)
    return img, DMP, report

def test_stage1_builder():
    """v7.1 two-image Stage 1 on the isolated Flex hybrid. Builds BOTH a diagnostic and a live
    image on the same slimmed+feature-matched base and asserts every mode gate, then the negative
    cases: a live image relabelled diagnostic, evil re-enabled in diagnostic, an unstubbed
    az01config / az01-update, an added *.rbin, the anchor-gated usb cap, and the command gate."""
    for t in ("mke2fs", "debugfs", "e2fsck", "tune2fs"):
        if not shutil.which(t):
            print(f"SKIP stage1_builder: {t} not found"); return
    from hrpatch import hybrid, stage1, slim as _slim
    import subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        # ---- DIAGNOSTIC image -------------------------------------------------
        dimg, DMP, drep = _build_stage1_mode(work, "flexdiag", "diag")
        stage1.assert_stage1(dimg, "diag")                  # every diag gate at once
        stage1.assert_usb_img_capped(dimg); stage1.assert_usb_guard(dimg)
        stage1.assert_overlay_freshener(dimg); stage1.assert_ext4_feature_parity(dimg)
        stage1.assert_controller_flash_blocked(dimg)
        stage1.assert_stage1_scripts_stock(dimg, "diag")
        stage1.assert_diagnostic(dimg)
        meta = _slim.capture_metadata(dimg)
        # app HELD: no evil enable link in .wants/ or .requires/; evil.service itself kept
        assert not stage1._evil_enable_links(meta), "diagnostic must drop the evil enable link"
        assert "/etc/systemd/system/evil.service" in meta
        # backup gadget + probe + LUN drop-in present; freshener + build-id present
        assert "/usr/local/sbin/az01-backup.sh" in meta
        assert stage1.STAGE1_PROBE_PATH in meta and stage1.STAGE1_PROBE_DROPIN in meta
        assert stage1.OVL_FRESH_PATH in meta and stage1.BUILD_ID_PATH in meta
        # the LUN drop-in forces DATA-LIVE (item 3: nothing is unmounted) + exposes the probe LUN
        drop = hybrid._cat(dimg, stage1.STAGE1_PROBE_DROPIN)
        assert "AZ01_FORCE_DATA_LIVE=1" in drop and "AZ01_EXTRA_LUN_FILE=" in drop, drop
        # usb cap sits right after the stock anchor, no backup gadget in a diag? (it IS present)
        body = hybrid._cat(dimg, stage1.CREATE_USB_IMG).splitlines()
        ai = next(i for i, l in enumerate(body) if "expr $total_free - 500" in l)
        n_cap = len(stage1._CAP_LINES)
        assert n_cap == 5 and [l.strip() for l in body[ai + 1:ai + 1 + n_cap]] == list(stage1._CAP_LINES), body[ai:ai + 1 + n_cap]
        assert "expr $total_free - 128" in body[ai + 3] and "img_mb_size=256" in body[ai + 4] and "-lt 48" in body[ai + 5] and "-ge 144" in body[ai + 2] and "return 0" in body[ai + 2]
        assert "az01-hybrid-usb-guard.sh}\" credit" in body[ai + 1] and "total_free=$(expr $total_free + $az01_own)" in body[ai + 1], "the guard's own sum, before the floor is looked at"
        # idempotent cap
        stage1.cap_usb_img(dimg, {})
        assert hybrid._cat(dimg, stage1.CREATE_USB_IMG).count("hybrid cap") == 1

        # ---- LIVE image -------------------------------------------------------
        limg, _DMP, lrep = _build_stage1_mode(work, "flexlive", "live")
        stage1.assert_stage1(limg, "live")                  # every live gate at once
        stage1.assert_live(limg)
        lmeta = _slim.capture_metadata(limg)
        # app ENABLED; NO backup gadget / NO probe; persistent capped journal present
        assert stage1._evil_enable_links(lmeta), "live must keep evil.service enabled"
        assert "/usr/local/sbin/az01-backup.sh" not in lmeta, "live must NOT ship the backup gadget"
        assert stage1.STAGE1_PROBE_PATH not in lmeta, "live must NOT ship the probe"
        assert stage1.JOURNALD_DROPIN in lmeta
        jd = hybrid._cat(limg, stage1.JOURNALD_DROPIN)
        assert "Storage=persistent" in jd and "SystemMaxUse=16M" in jd, jd
        # the cap is the only limit and a hard one: no 15% keep-free (475 MiB of an MX5's data
        # partition), small files so the cap is enforced often also with the rate limit off; and
        # both journals at their caps fit into what create_usb_img always leaves free
        assert "\nSystemKeepFree=8M\n" in jd and "\nSystemMaxFileSize=4M\n" in jd, jd
        assert 2 * stage1.JOURNAL_MAX_MIB + stage1.JOURNAL_FILE_MIB + 48 <= stage1.USB_RESERVE_MIB == 96, "journals 16 + 16 + 4 MiB and 48 MiB for Flex's own files fit into the 96 MiB"
        # no rate limit (the app's start-up lines were being dropped), synced every 5 s, cap kept
        assert "\nRateLimitIntervalSec=0\n" in jd and "\nRateLimitBurst=0\n" in jd and "\nSyncIntervalSec=5s\n" in jd, jd
        assert jd.split("[Journal]\n", 1)[1].count("=") == 9 and stage1.JOURNALD_DROPIN not in meta, "the test image's journald is left as it is"
        assert "/var/log/journal" in lmeta
        # build-ids differ between modes (item 6: the freshener wipes on the diag->live change)
        assert stage1.build_id_for("diag", "f"*64) != stage1.build_id_for("live", "f"*64)

        # ---- NEGATIVES --------------------------------------------------------
        # N1: a LIVE image relabelled diagnostic must fail the diagnostic assert
        try:
            stage1.assert_diagnostic(limg)
            assert False, "assert_diagnostic must reject a live image (app enabled, no gadget)"
        except RuntimeError as e:
            assert "evil.service" in str(e) or "backup gadget" in str(e), e
        # N2: a DIAGNOSTIC image must fail the live assert (backup gadget present / app held)
        try:
            stage1.assert_live(dimg)
            assert False, "assert_live must reject a diagnostic image"
        except RuntimeError as e:
            pass
        # N3: re-enabling evil in the diagnostic image fails assert_diagnostic
        en = os.path.join(work, "enabled.img"); shutil.copyfile(dimg, en)
        _dbgw(en, "symlink /etc/systemd/system/multi-user.target.wants/evil.service "
                             "../evil.service\nquit\n")
        try:
            stage1.assert_diagnostic(en)
            assert False, "diagnostic assert must fail when an evil.service enable link remains"
        except RuntimeError as e:
            assert "enable link" in str(e), e
        # N3b (v7.2): a unit that PULLS evil.service via Wants= must be caught by the diagnostic
        # assert's batched unit scan (this exercises _batch_cat, which v7.2 fixed — it had been
        # reading nothing). Inject a pulling unit and require refusal.
        pull = os.path.join(work, "pull.img"); shutil.copyfile(dimg, pull)
        _pu = os.path.join(work, "pullme.service")
        open(_pu, "w").write("[Unit]\nDescription=pull evil\nWants=evil.service\n[Service]\n"
                             "ExecStart=/bin/true\n[Install]\nWantedBy=multi-user.target\n")
        subprocess.run(["debugfs","-w","-R",f"write {_dq(_pu)} /etc/systemd/system/pullme.service",pull],
                       capture_output=True, text=True)
        subprocess.run(["e2fsck","-fy",pull], capture_output=True, text=True)
        try:
            stage1.assert_diagnostic(pull)
            assert False, "diagnostic assert must catch a unit that Wants=evil.service"
        except RuntimeError as e:
            assert "pulls" in str(e) and "evil.service" in str(e), e
        # N4: an UNSTUBBED controller-flash tool fails the block — one case PER STEM:
        # az01config (independent-review item a), az01-update, az01-data-mkfs (v7.1.1).
        for stem in ("az01config", "az01-update", "az01-data-mkfs"):
            cfg = os.path.join(work, f"unstub-{stem}.img"); shutil.copyfile(dimg, cfg)
            _realf = os.path.join(work, f"{stem}.real")
            open(_realf, "w").write(f"#!/bin/sh\n/sbin/{stem}-real \"$@\"\n")   # NOT stubbed
            subprocess.run(["debugfs", "-w", "-R", f"rm /usr/sbin/{stem}", cfg],
                           capture_output=True, text=True)   # no-op if absent (e.g. az01config)
            subprocess.run(["debugfs", "-w", "-R", f"write {_dq(_realf)} /usr/sbin/{stem}", cfg],
                           capture_output=True, text=True)
            subprocess.run(["e2fsck", "-fy", cfg], capture_output=True, text=True)
            try:
                stage1.assert_controller_flash_blocked(cfg)
                assert False, f"controller-flash block must reject an unstubbed {stem}"
            except RuntimeError as e:
                assert stem in str(e) or "not stubbed" in str(e), (stem, e)
        # N5: an added *.rbin fails the controller-flash block
        rb = os.path.join(work, "rbin.img"); shutil.copyfile(dimg, rb)
        _rbf = os.path.join(work, "x.rbin"); open(_rbf, "wb").write(b"\x00rbin")
        subprocess.run(["debugfs", "-w", "-R", f"write {_dq(_rbf)} /usr/x.rbin", rb],
                       capture_output=True, text=True)
        subprocess.run(["e2fsck", "-fy", rb], capture_output=True, text=True)
        try:
            stage1.assert_controller_flash_blocked(rb)
            assert False, "controller-flash block must reject an added *.rbin"
        except RuntimeError as e:
            pass
        # N6: create_usb_img without the stock anchor -> cap refuses (no silent no-op)
        bad = os.path.join(work, "noanchor")
        os.makedirs(os.path.join(bad, "usr/Evil/Scripts"))
        open(os.path.join(bad, "usr/Evil/Scripts/create_usb_img"), "w").write(
            "#!/bin/sh\nimg_mb_size=2600\n")
        bimg = os.path.join(work, "noanchor.img"); _mk_ext4(bad, bimg)
        try:
            stage1.cap_usb_img(bimg, {})
            assert False, "cap must refuse when the anchor line is absent"
        except RuntimeError as e:
            assert "anchor" in str(e), e
        # N7: the command gate refuses a script calling a command the rootfs lacks
        try:
            stage1.stage0.assert_scripts_use_only_stock_commands(
                dimg, [("x.sh", "#!/bin/sh\nnotacmd /x\n", "shell")])
            assert False, "the command gate must refuse an unsatisfiable command"
        except RuntimeError as e:
            assert "notacmd" in str(e), e

        print("OK stage1_builder: diag + live from one base; ext4 feature parity (tune2fs); diag "
              "holds app + backup gadget + probe LUN (DATA-LIVE) + freshener; live keeps app + "
              "persistent capped journal, NO gadget/probe; relabel/enable/unstubbed-"
              "{az01config,az01-update,az01-data-mkfs}/.rbin/anchor/command negatives all caught")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_stage1_flash_gate_compare():
    """v7.1.2 review finding 1: exercise the Stage 1 flash gate's COMPARISON ENGINE in CI
    (`build._assert_stage1_tree_matches` — the tree/hardlink compare the full installer gate runs
    after it rebuilds the reference). Also a quick candidate ext4-feature-parity negative (finding
    2). No installers needed — uses synthetic images."""
    for t in ("mke2fs", "debugfs", "e2fsck", "tune2fs"):
        if not shutil.which(t):
            print(f"SKIP stage1_flash_gate_compare: {t} not found"); return
    from hrpatch import build as B, stage1, slim as _slim
    import subprocess
    work = tempfile.mkdtemp(prefix="hrtest-")
    try:
        # one genuine diagnostic image; ref + candidate are copies of it (identical trees)
        img, _DMP, _rep = _build_stage1_mode(work, "gateflex", "diag")
        ref = os.path.join(work, "ref.img"); shutil.copyfile(img, ref)
        cand = os.path.join(work, "cand.img"); shutil.copyfile(img, cand)
        flexish = os.path.join(work, "flexish.img"); shutil.copyfile(img, flexish)  # hardlink lower

        # ACCEPT: identical candidate passes the comparison engine
        B._assert_stage1_tree_matches(cand, ref, flexish)

        def _refused(label, mutate, needle):
            c = os.path.join(work, label + ".img"); shutil.copyfile(img, c)
            mutate(c)
            subprocess.run(["e2fsck", "-fy", c], capture_output=True, text=True)
            try:
                B._assert_stage1_tree_matches(c, ref, flexish)
                assert False, f"gate compare must refuse: {label}"
            except RuntimeError as e:
                assert needle in str(e), (label, e)

        # REFUSE 1: altered file content -> "differs from the reference"
        _altf = os.path.join(work, "alt"); open(_altf, "w").write("#!/bin/sh\n# tampered\nexit 0\n")
        _refused("altered",
                 lambda c: (subprocess.run(["debugfs","-w","-R","rm /usr/sbin/az01-update",c],
                                           capture_output=True,text=True),
                            subprocess.run(["debugfs","-w","-R",f"write {_dq(_altf)} /usr/sbin/az01-update",c],
                                           capture_output=True,text=True)),
                 "differs from the reference")
        # REFUSE 2: an added file -> "file set differs" (UNEXPECTED)
        _newf = os.path.join(work, "new"); open(_newf, "w").write("x\n")
        _refused("added",
                 lambda c: subprocess.run(["debugfs","-w","-R",f"write {_dq(_newf)} /usr/sneaked-in",c],
                                          capture_output=True,text=True),
                 "file set differs")
        # REFUSE 3: a removed file -> "file set differs" (Missing)
        _refused("removed",
                 lambda c: subprocess.run(["debugfs","-w","-R","rm /usr/sbin/az01-data-mkfs",c],
                                          capture_output=True,text=True),
                 "file set differs")

        # finding 2 (candidate feature parity), cheap negative: add back a non-stock feature and
        # the gate's candidate feature-parity assert must refuse.
        bad = os.path.join(work, "featbad.img"); shutil.copyfile(img, bad)
        subprocess.run(["tune2fs", "-O", "metadata_csum_seed", bad], capture_output=True, text=True)
        try:
            stage1.assert_ext4_feature_parity(bad)
            assert False, "feature parity must refuse a candidate with metadata_csum_seed re-added"
        except RuntimeError as e:
            assert "feature set" in str(e), e

        print("OK stage1_flash_gate_compare: identical candidate accepted; altered content, added "
              "file, removed file all refused by the tree compare; candidate feature-parity refuses "
              "a re-added non-stock ext4 feature")
    finally:
        shutil.rmtree(work, ignore_errors=True)

def test_stage1_receipt():
    """v7.2: a local verification receipt lets a repeat flash skip the rebuild ONLY when the image,
    mode, BOTH installers and the hrpatch code are all unchanged. A changed image, changed
    installer, changed code, or wrong mode must each force a full check. No debugfs needed."""
    from hrpatch import receipt as RC
    work = tempfile.mkdtemp(prefix="hrtest-")
    old_env = os.environ.get("HRFLEX_RECEIPT_DIR")
    try:
        os.environ["HRFLEX_RECEIPT_DIR"] = os.path.join(work, "receipts")
        img = os.path.join(work, "diag.rootfs.img"); open(img, "wb").write(b"IMAGE-A" * 1000)
        flex = os.path.join(work, "flex.exe"); open(flex, "wb").write(b"FLEX-INSTALLER" * 100)
        mx5 = os.path.join(work, "mx5.exe"); open(mx5, "wb").write(b"MX5-INSTALLER" * 100)

        # fresh image: no receipt -> full check
        ok, why, _s, _z = RC.check_receipt(img, "diag", flex, mx5)
        assert not ok and "no local receipt" in why, why
        # save a receipt for the passing combination
        rp = RC.save_receipt(img, "diag", flex, mx5)
        assert os.path.exists(rp)
        # exact same inputs -> valid, skip the rebuild
        ok, why, _s, _z = RC.check_receipt(img, "diag", flex, mx5)
        assert ok, why
        # WRONG MODE -> full check
        ok, why, _s, _z = RC.check_receipt(img, "live", flex, mx5)
        assert not ok and "mode" in why, why
        # CHANGED INSTALLER (mx5 bytes differ) -> full check
        open(mx5, "wb").write(b"MX5-INSTALLER-TAMPERED" * 100)
        ok, why, _s, _z = RC.check_receipt(img, "diag", flex, mx5)
        assert not ok and "mx5_installer_sha256" in why, why
        open(mx5, "wb").write(b"MX5-INSTALLER" * 100)   # restore
        assert RC.check_receipt(img, "diag", flex, mx5)[0]
        # CHANGED IMAGE (bytes differ -> different SHA -> no receipt for the new SHA) -> full check
        open(img, "wb").write(b"IMAGE-B" * 1000)
        ok, why, _s, _z = RC.check_receipt(img, "diag", flex, mx5)
        assert not ok and "no local receipt" in why, why
        open(img, "wb").write(b"IMAGE-A" * 1000)        # restore
        assert RC.check_receipt(img, "diag", flex, mx5)[0]
        # CHANGED CODE (hrpatch fingerprint differs) -> full check
        real_fp = RC.code_fingerprint
        try:
            RC.code_fingerprint = lambda: "0" * 64
            ok, why, _s, _z = RC.check_receipt(img, "diag", flex, mx5)
            assert not ok and "code_fingerprint" in why, why
        finally:
            RC.code_fingerprint = real_fp
        # a receipt placed NEXT TO the image is NOT trusted (receipts only come from the user dir)
        open(img + ".hrreceipt.json", "w").write('{"image_sha256":"x"}')
        # fresh image sha with the local receipt removed -> still a full check despite the sidecar
        os.remove(rp)
        ok, why, _s, _z = RC.check_receipt(img, "diag", flex, mx5)
        assert not ok and "no local receipt" in why, why
        print("OK stage1_receipt: valid only when image+mode+both installers+code all match; "
              "changed image/installer/code and wrong mode each force a full check; a receipt "
              "beside the image is ignored")
    finally:
        if old_env is None:
            os.environ.pop("HRFLEX_RECEIPT_DIR", None)
        else:
            os.environ["HRFLEX_RECEIPT_DIR"] = old_env
        shutil.rmtree(work, ignore_errors=True)

def test_wizard_path_parsing():
    """The wizard accepts the three path forms a terminal user actually produces — a file
    dragged in (backslash-escaped spaces), a quoted path, and a ~ path — and on a bad path it
    re-asks instead of exiting."""
    from hrpatch import wizard
    d = tempfile.mkdtemp(prefix="hrwz-")
    old_ask = wizard._ask
    try:
        f = os.path.join(d, "My Installer.zip")
        open(f, "w").close()
        dragged = f.replace(" ", "\\ ")                     # Finder drag-in style
        assert wizard._clean_path(dragged) == f, "dragged (escaped) path"
        assert wizard._clean_path('"%s"' % f) == f, "double-quoted path"
        assert wizard._clean_path("'%s'" % f) == f, "single-quoted path"
        assert wizard._clean_path("   %s   " % f) == f, "surrounding whitespace"
        home = os.path.expanduser("~")
        assert wizard._clean_path("~/x") == os.path.join(home, "x"), "~ expansion"

        # _prompt_path must re-ask on a missing path, then accept a good one — never SystemExit.
        answers = iter(["/no/such/file.zip", dragged])
        wizard._ask = lambda *a, **k: next(answers)
        assert wizard._prompt_path("p", "installer") == f, "re-ask then accept (file)"

        answers = iter(["/nope", '"%s"' % d])
        wizard._ask = lambda *a, **k: next(answers)
        assert wizard._prompt_path("p", "folder", kind="dir") == d, "re-ask then accept (dir)"
        print("OK wizard_path_parsing: dragged/quoted/~ paths accepted; a bad path re-asks, never exits")
    finally:
        wizard._ask = old_ask
        shutil.rmtree(d, ignore_errors=True)

# =========================================================================== v7.6 front-end
# The ./mx5-flex plain-language front-end (install / restore / diagnose), the release-notes
# notice gate, content-based installer identification incl. the Windows-updater/7-Zip path, the
# safe prompts, device-wait classification, the single flash, the diagnostic report reader, and
# the friendly (no-traceback, masked-log) error handling.

def _mk_ext4_relnotes(path, body, blocks="4096"):
    import subprocess
    subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", "-b", "1024", "-I", "256",
                    "-O", "^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                    "-L", "root", path, blocks], check=True, capture_output=True, text=True)
    d = _scratch("hrtmp-"); f = os.path.join(d, "rn.md"); open(f, "wb").write(body)
    script = ("mkdir /usr\nmkdir /usr/Evil\nmkdir /usr/Evil/ReleaseNotes\n"
              f'write {_dq(f)} /usr/Evil/ReleaseNotes/5.2.0.md\nquit\n')
    _dbgw(path, script)
    shutil.rmtree(d, ignore_errors=True)


def _overwrite_relnotes(path, body):
    import subprocess
    from hrpatch import stage1
    d = _scratch("hrtmp-"); f = os.path.join(d, "rn.md"); open(f, "wb").write(body)
    script = (f'rm "{stage1.RELNOTES_PATH}"\nwrite {_dq(f)} "{stage1.RELNOTES_PATH}"\n'
              f'sif "{stage1.RELNOTES_PATH}" mode 0100644\nquit\n')
    _dbgw(path, script)
    shutil.rmtree(d, ignore_errors=True)


def test_release_notes_notice():
    for t in ("mke2fs", "debugfs"):
        if not shutil.which(t):
            print(f"SKIP release_notes_notice: {t} not found"); return
    from hrpatch import stage1, backup
    OFFICIAL = b"Firmware v5.2.0\n\n### NAM (Neural Amp Modeler)\n- up to 2 NAM A2 Full\n- up to 4 NAM A2 Lite\n"
    NOTICE = stage1.RELNOTES_NOTICE.encode()
    # pure compose: version line stays first, exactly one notice, blank-separated --- divider
    mod = stage1.compose_release_notes(OFFICIAL)
    assert mod.startswith(b"Firmware v5.2.0\n\n### This MX5 is running MX5-flex, an UNOFFICIAL firmware"), mod[:80]
    assert mod.count(NOTICE) == 1
    assert mod.endswith(b"\n---\n\n### NAM (Neural Amp Modeler)\n- up to 2 NAM A2 Full\n- up to 4 NAM A2 Lite\n")
    assert b"\n\n---\n\n" in mod                      # divider has blank lines on both sides
    try:
        stage1.compose_release_notes(mod); raise AssertionError("re-compose must refuse (already present)")
    except RuntimeError:
        pass
    work = tempfile.mkdtemp(prefix="hrrn-")
    try:
        img = os.path.join(work, "rn.img"); _mk_ext4_relnotes(img, OFFICIAL)
        stage1.inject_release_notes_notice(img, {})
        stage1.assert_release_notes_notice(img)
        got = backup._dump_bytes(img, stage1.RELNOTES_PATH)
        assert got == mod, "on-image file must equal the composed text"
        # tamper: a second notice copy must fail the gate
        _overwrite_relnotes(img, got + NOTICE)
        try:
            stage1.assert_release_notes_notice(img); raise AssertionError("two notices must fail the gate")
        except RuntimeError:
            pass
        # a rootfs with no release notes: inject refuses rather than inventing the file
        empty = os.path.join(work, "empty.img"); _mk_small_ext4(empty)
        try:
            stage1.inject_release_notes_notice(empty, {}); raise AssertionError("missing file must refuse")
        except RuntimeError:
            pass
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("OK release_notes_notice: compose keeps the version line + exactly one notice + a "
          "blank-separated divider; inject/assert pass on a real ext4; double-notice and "
          "missing-file are refused")


def test_identify_installer_cases():
    # Content-based identification via the MX5 (FDT) path, which the synthetic builder models
    # faithfully. (Deep Flex identification is exercised against the real Flex updater by hand;
    # the synthetic AZ0x builder doesn't carry the hg12/headrush name table identify keys on.)
    from hrpatch import installer as I, recon
    work = tempfile.mkdtemp(prefix="hrid-")
    try:
        # genuine MX5 (deep): register the synthetic stock rootfs hash so the version resolves
        mx5_raw = b"ROOTFS-BYTES" * 5000
        recon.register_known_stock_rootfs(hashlib.sha256(mx5_raw).hexdigest())
        mx5p = os.path.join(work, "mx5.bin"); open(mx5p, "wb").write(_synthetic_mx5())
        i = I.identify(mx5p, deep=True)
        assert i.product == "mx5" and i.version == "2.7" and i.ok, i
        # fast identify also recognises the product without decompressing
        i = I.identify(mx5p)
        assert i.product == "mx5" and i.ok, i
        # unknown version: an hg04 installer whose rootfs isn't the pinned 2.7
        up = os.path.join(work, "umx5.bin")
        open(up, "wb").write(C.build_mx5_image(
            "inmusic,hg04", "0763301a",
            [C.Payload("rootfs", "Root filesystem", "xz", _xz(b"OTHER-ROOTFS" * 5000))],
            description="HG04 upgrade image"))
        i = I.identify(up, deep=True)
        assert i.product == "mx5" and i.problem == "unknown_version", i
        # wrong product: an FDT installer that isn't hg04
        wp = os.path.join(work, "pb.bin"); open(wp, "wb").write(_synthetic_mx5(compatible="inmusic,hg07"))
        i = I.identify(wp)
        assert i.product == "other" and i.problem == "wrong_product", i
        # not an installer: random bytes
        np = os.path.join(work, "junk"); open(np, "wb").write(os.urandom(500))
        i = I.identify(np)
        assert i.problem == "not_installer", i
        # damaged: corrupt a payload so its embedded checksum no longer matches
        b = bytearray(_synthetic_mx5()); b[-80] ^= 0xFF
        dp = os.path.join(work, "dmg.bin"); open(dp, "wb").write(bytes(b))
        i = I.identify(dp)
        assert i.problem == "damaged", i
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("OK identify_installer_cases: MX5 2.7 identified by content (fast + deep); "
          "unknown-version, wrong-product, not-installer and damaged each reported")


def test_windows_updater_detection():
    from hrpatch import installer as I
    import zipfile
    work = _scratch("hrwin-")
    try:
        exe = os.path.join(work, "MX5 Win.exe"); open(exe, "wb").write(b"MZ" + os.urandom(100))
        assert I.is_windows_updater(exe), "bare .exe should be a Windows updater"
        wz = os.path.join(work, "MX5 Win.exe.zip")
        with zipfile.ZipFile(wz, "w") as z: z.writestr("FirmwareUpdater.exe", b"MZ fake pe")
        assert I.is_windows_updater(wz), ".exe.zip should be a Windows updater"
        mz = os.path.join(work, "MX5 Mac.zip")
        with zipfile.ZipFile(mz, "w") as z: z.writestr("Update.img", b"\xd0\x0d\xfe\xed")
        assert not I.is_windows_updater(mz), "Mac .zip (no .exe) is not a Windows updater"
        img = os.path.join(work, "Update.img"); open(img, "wb").write(b"\xd0\x0d\xfe\xed" + os.urandom(50))
        assert not I.is_windows_updater(img), "a bare image is not a Windows updater"
        assert isinstance(I.has_7z(), bool)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("OK windows_updater_detection: Win.exe and Win.exe.zip detected; Mac .zip and a bare "
          "image are not; has_7z() reports a bool")


class _FakeIn(io.StringIO):
    def __init__(self, s="", tty=False):
        super().__init__(s); self._tty = tty
    def isatty(self): return self._tty
    def fileno(self): return 0


def test_app_ui_prompts():
    import termios
    from hrpatch import app
    old = sys.stdin
    try:
        ui = app.UI(); ui.in_tty = False; ui.out_tty = False
        sys.stdin = _FakeIn("\n\nskip\n")              # bare Enter twice, then a valid word
        assert ui.ask_word("x ", ["done", "skip"]) == "skip"
        sys.stdin = _FakeIn("\nnope\n")                # blank re-asks, then a non-FLASH -> False
        assert ui.ask_exact("y ", "FLASH") is False
        sys.stdin = _FakeIn("FLASH\n")
        assert ui.ask_exact("y ", "FLASH") is True
        sys.stdin = _FakeIn("")                         # EOF aborts
        try:
            ui.ask_word("x ", ["a"]); raise AssertionError("EOF should abort")
        except app.AppAbort:
            pass
    finally:
        sys.stdin = old
    # typed-ahead flush: termios.tcflush(TCIFLUSH) is called ONLY on a tty, never on a pipe
    calls = []; orig = termios.tcflush
    termios.tcflush = lambda fd, q: calls.append(q)
    try:
        sys.stdin = _FakeIn("", tty=True)
        ui2 = app.UI(logger=None); ui2.in_tty = True
        ui2._flush_typeahead(); assert calls == [termios.TCIFLUSH], calls
        calls.clear(); ui2.in_tty = False
        ui2._flush_typeahead(); assert calls == [], "pipes must NOT be flushed"
    finally:
        termios.tcflush = orig; sys.stdin = old
    print("OK app_ui_prompts: bare Enter re-asks and never confirms; FLASH must be typed exactly; "
          "EOF aborts; typed-ahead is flushed only on a terminal")


def test_app_wait_for_mx5():
    from hrpatch import app, recon
    saved = recon.devices
    try:
        def run(seq):
            it = iter(seq); out = []
            recon.devices = lambda: next(it)
            ui = app.UI(); ui.in_tty = False; ui.out_tty = False
            ui.say = lambda m="": out.append(m); ui.status = lambda m: None
            ui.logger = type("L", (), {"register_secret": lambda self, v: None})()
            app._wait_for_mx5(ui, poll=0, hint_after=1e9, sleep=lambda s: None, now=lambda: 0.0)
            return out
        out = run([[], [], ["SERoneAA"]])
        assert any("found" in m for m in out)
        assert all("SERoneAA" not in m for m in out), "a serial must never be shown"
        out = run([["Sdup", "Sdup"], ["Sdup"]])         # USB glitch: same serial twice
        assert any("more than once" in m for m in out)
        out = run([["Sa", "Sb"], ["Sa"]])               # two different devices
        assert any("more than one device" in m for m in out)
    finally:
        recon.devices = saved
    print("OK app_wait_for_mx5: waits for exactly one; a duplicate same-serial USB glitch and two "
          "different devices are each explained; the serial is never printed")


def test_app_flash_timer_once():
    from hrpatch import app, recon
    saved = recon.flash_rootfs
    out = []
    ui = app.UI(); ui.in_tty = False; ui.out_tty = False
    ui.say = lambda m="": out.append(m); ui.status = lambda m: None
    log = type("L", (), {"write": lambda self, t: None})()
    try:
        calls = {"n": 0}
        def ok(img, reference_sha256=None, expected_size=None):
            calls["n"] += 1
            return [("flash rootfs", "Sending rootfs OKAY\nWriting rootfs OKAY")]
        recon.flash_rootfs = ok
        app._flash_with_timer(ui, "img.img", "sha", 123, log)
        assert calls["n"] == 1, "the rootfs must be flashed exactly once"
        assert any("Sending" in m for m in out) and any("Writing" in m for m in out)
        def fail_written(img, **k):
            raise recon.FlashError("reboot didn't confirm", transcript=[("flash rootfs", "x")], flashed_ok=True)
        recon.flash_rootfs = fail_written
        try:
            app._flash_with_timer(ui, "i", "s", 1, log); raise AssertionError("should raise")
        except app.AppError as e:
            assert e.device_written is True, "flashed_ok=True must mean device_written"
        def fail_clean(img, **k):
            raise recon.FlashError("didn't start", transcript=[], flashed_ok=False)
        recon.flash_rootfs = fail_clean
        try:
            app._flash_with_timer(ui, "i", "s", 1, log); raise AssertionError("should raise")
        except app.AppError as e:
            assert e.device_written is False
    finally:
        recon.flash_rootfs = saved
    print("OK app_flash_timer_once: flashes exactly once; Sending/Writing shown from the "
          "transcript; device_written follows flashed_ok (never claims nothing was written)")


def test_app_install_restore_fake_fastboot():
    for t in ("mke2fs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP app_install_restore_fake_fastboot: {t} not found"); return
    from hrpatch import app, recon
    work = tempfile.mkdtemp(prefix="hrflow-")
    saved_path = os.environ.get("PATH")
    saved = {k: getattr(app, k) for k in ("_get_both_installers", "_get_installer", "_ensure_tools",
             "_build_or_reuse", "_wait_for_mx5", "_check_free_space", "_stock_reference",
             "_stock_image_for")}
    saved_env = {k: os.environ.get(k) for k in ("FAKE_FB_MODE", "FAKE_FB_LOG")}
    saved_pins = set(recon._ACCEPTED_OEM_UNLOCK_SHA256)
    old_stdin = sys.stdin
    try:
        img = os.path.join(work, "live.img.rootfs.img"); _mk_small_ext4(img)
        sha = recon.sha256_file(img); size = os.path.getsize(img)
        fbdir = _fake_fastboot_dir()
        os.environ["PATH"] = fbdir + os.pathsep + (saved_path or "")
        fblog = os.path.join(work, "fb.log"); open(fblog, "w").close()
        os.environ["FAKE_FB_MODE"] = "ok"; os.environ["FAKE_FB_LOG"] = fblog
        FAKE = b"inmusic-unlock-magic-0123456789abcdef"      # made-up; test-only pin
        recon.register_known_oem_unlock(hashlib.sha256(FAKE).hexdigest())
        mx5file = os.path.join(work, "mx5.bin"); open(mx5file, "wb").write(b"pad" + FAKE + b"pad")
        flexfile = os.path.join(work, "flex.bin"); open(flexfile, "wb").write(b"flex")

        app._ensure_tools = lambda ui, **k: None
        app._check_free_space = lambda *a, **k: None
        app._get_both_installers = lambda ui: (flexfile, mx5file)
        app._get_installer = lambda ui, want, prompt: (mx5file, None)   # restore asks for one
        app._build_or_reuse = lambda ui, flex, mx5, bd, mode: (img, sha, size)
        app._wait_for_mx5 = lambda ui, **k: None
        # _load_unlock stays REAL: it reads the token from mx5file and caches it.

        def flashes():
            return [l for l in open(fblog).read().splitlines() if l.split()[:1] == ["flash"]]

        sys.stdin = _FakeIn("yes\nskip\nskip\nFLASH\n")  # on 2.7, skip the storage step (and with it the backup), then FLASH
        rc = app.install(["--build-dir", work])
        assert rc == 0, "install should finish"
        assert len(flashes()) == 1, ("install must flash exactly once", flashes())

        open(fblog, "w").close()
        app._stock_reference = lambda ui, mx5: (sha, size)
        app._stock_image_for = lambda mx5, bd: img
        sys.stdin = _FakeIn("FLASH\n")
        rc = app.restore(["--build-dir", work])
        assert rc == 0, "restore should finish"
        assert len(flashes()) == 1, ("restore must flash exactly once", flashes())
    finally:
        os.environ["PATH"] = saved_path or ""
        for k, v in saved.items(): setattr(app, k, v)
        for k, v in saved_env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        recon._ACCEPTED_OEM_UNLOCK_SHA256.clear(); recon._ACCEPTED_OEM_UNLOCK_SHA256.update(saved_pins)
        recon.clear_oem_unlock()
        sys.stdin = old_stdin
        shutil.rmtree(work, ignore_errors=True)
    print("OK app_install_restore_fake_fastboot: a full install and a full restore each drive the "
          "real flash path against a fake fastboot and write the rootfs EXACTLY once")


def test_app_diagnose_report():
    from hrpatch import diagnose as D
    MAGIC, SIZE = D.REPORT_MAGIC, D.REPORT_SIZE

    class Disks:
        def __init__(self, cands, data=b""): self._c = cands; self._d = data
        def candidates(self): return self._c
        def read_report(self, i): return self._d

    one = [{"id": "/dev/disk4", "size": SIZE, "external": True, "usb": True, "removable": True}]
    good = (MAGIC + b"\n=== GPU ===\ncrw-rw---- 1 root root 199, 0 /dev/mali0\n"
            b"crw-rw---- 1 root root 29, 0 /dev/fb0\n"
            b"card/seq bounded wait: card=yes seq=yes after 5s\n")
    d = Disks(one, good)
    disk = D.poll_for_report(d, set(), deadline=10, now=lambda: 0, sleep=lambda s: None)
    assert disk == "/dev/disk4"
    rep = D.read_and_parse(d, disk)
    assert rep.screen and rep.graphics and rep.sound and rep.controls and rep.all_ok()

    bad = (MAGIC + b"\nls: /dev/fb0: No such file or directory\n"
           b"crw-rw---- 1 root root 199, 0 /dev/mali0\n"
           b"card/seq bounded wait: card=no seq=yes after 5s\n")
    rep2 = D.read_and_parse(Disks(one, bad), "/dev/disk4")
    assert (not rep2.screen) and rep2.graphics and (not rep2.sound) and rep2.controls and not rep2.all_ok()

    for disks in (Disks([], good),                                   # nothing appears
                  Disks([{"id": "/dev/disk5", "size": 123, "external": True,
                          "usb": True, "removable": True}], good),   # wrong size
                  Disks([{"id": "/dev/disk6", "size": SIZE, "external": False,
                          "usb": True, "removable": True}], good)):  # not external
        try:
            D.poll_for_report(disks, set(), deadline=0, now=lambda: 0, sleep=lambda s: None)
            raise AssertionError("a non-qualifying disk must time out as unreadable")
        except D.ReportUnreadable:
            pass
    try:
        D.read_and_parse(Disks(one, b"not the report"), "/dev/disk4")
        raise AssertionError("wrong magic must be unreadable")
    except D.ReportUnreadable:
        pass
    print("OK app_diagnose_report: one qualifying 1 MiB external USB report disk is found and "
          "parsed (screen/graphics/sound/controls); wrong size/bus/magic and no-disk all raise "
          "ReportUnreadable")


def test_app_ensure_tools():
    from hrpatch import app
    old = sys.stdin
    saved_req = app._required_tools_missing; saved_root = app.REPO_ROOT
    work = tempfile.mkdtemp(prefix="hret-")
    try:
        ui = app.UI(); ui.in_tty = False; ui.out_tty = False
        out = []; ui.say = lambda m="": out.append(m)
        app._required_tools_missing = lambda: []
        app._ensure_tools(ui); assert any("ready" in m.lower() for m in out)

        app._required_tools_missing = lambda: ["fastboot"]
        sys.stdin = _FakeIn("n\n")
        try:
            app._ensure_tools(ui); raise AssertionError("declining should abort")
        except app.AppAbort:
            pass

        setup = os.path.join(work, "setup.sh")
        open(setup, "w").write("#!/bin/sh\nexit 0\n"); os.chmod(setup, 0o755)
        app.REPO_ROOT = work
        state = {"n": 0}
        def miss():
            state["n"] += 1
            return ["fastboot"] if state["n"] == 1 else []
        app._required_tools_missing = miss
        sys.stdin = _FakeIn("y\n")
        app._ensure_tools(ui)                             # setup ok + tools now present -> returns

        open(setup, "w").write("#!/bin/sh\nexit 1\n")
        app._required_tools_missing = lambda: ["fastboot"]
        sys.stdin = _FakeIn("y\n")
        try:
            app._ensure_tools(ui); raise AssertionError("a failed setup should raise AppError")
        except app.AppError:
            pass
    finally:
        app._required_tools_missing = saved_req; app.REPO_ROOT = saved_root
        sys.stdin = old; shutil.rmtree(work, ignore_errors=True)
    print("OK app_ensure_tools: tools-ready / declined-aborts / installed-then-present / "
          "setup-failed-raises (never auto-installs Homebrew)")


def test_app_no_traceback_masked_log():
    from hrpatch import app
    old = sys.stdin
    saved = {k: getattr(app, k) for k in ("_get_both_installers", "_ensure_tools",
             "_build_or_reuse", "_check_free_space")}
    work = tempfile.mkdtemp(prefix="hrlog-")
    try:
        app._ensure_tools = lambda ui, **k: None
        app._check_free_space = lambda *a, **k: None
        app._get_both_installers = lambda ui: ("f", "m")
        def boom(*a, **k):
            raise ValueError("inmusic-unlock-magic-0123456789abcdef leaked in an error")
        app._build_or_reuse = boom
        out = []
        import builtins
        real_print = builtins.print
        sys.stdin = _FakeIn("yes\nskip\nskip\n")
        rc = app.install(["--build-dir", work])
        assert rc == 1
        logs = []
        for r, _, fs in os.walk(os.path.join(work, "logs")):
            logs += [os.path.join(r, f) for f in fs]
        assert logs, "an unexpected error must leave a log file"
        logtext = open(logs[0]).read()
        assert "Traceback" in logtext, "the full traceback belongs in the log"
        assert "inmusic-unlock-magic-0123456789abcdef" not in logtext, "the unlock token must be masked in the log"

        # Logger also masks a registered device serial, by exact match
        lg = app.Logger(os.path.join(work, "m.log"))
        lg.register_secret("SER12345XY")
        lg.write("flashing SER12345XY now")
        lg.close()
        assert "SER12345XY" not in open(os.path.join(work, "m.log")).read()
    finally:
        for k, v in saved.items(): setattr(app, k, v)
        sys.stdin = old; shutil.rmtree(work, ignore_errors=True)
    print("OK app_no_traceback_masked_log: an unexpected error gives one plain sentence and a log "
          "path; the full traceback goes only to the log, with the unlock code and serial masked")


# --------------------------------------------------------------------------- v7.7 front-end
def _ui_nontty(stdin_text=""):
    """A UI with no terminal (so no colour, no status spinner) reading scripted input, collecting
    every say() line into .out for assertions."""
    from hrpatch import app
    ui = app.UI()
    ui.in_tty = False; ui.out_tty = False; ui.color = False
    ui.out = []
    _real_say = ui.say
    def say(m=""):
        ui.out.append(m)
    ui.say = say
    if stdin_text is not None:
        sys.stdin = _FakeIn(stdin_text)
    return ui


def test_app_flash_wording_flash_sent():
    """Item 2: once `flash` is sent, a failure NEVER says 'unchanged' (the firmware may be half
    written); a failure BEFORE `flash` does. flashed_ok keeps the 'written' wording. The restore
    flow uses restore words and the ./mx5-flex restore command."""
    from hrpatch import app, recon
    old_stdin = sys.stdin
    saved = recon.flash_rootfs
    try:
        logger = app.Logger(os.path.join(_scratch("hrw-"), "l.log"))

        def raise_with(transcript, flashed_ok=False):
            def fr(*a, **k):
                raise recon.FlashError("boom", transcript, flashed_ok=flashed_ok)
            return fr

        # (a) failure BEFORE flash was sent -> "unchanged"
        recon.flash_rootfs = raise_with([("getvar version-bootloader", "0.4")])
        ui = _ui_nontty()
        try:
            app._flash_with_timer(ui, "x", "sha", 1, logger, flow="install"); raise AssertionError("should raise")
        except app.AppError as e:
            assert not e.device_written, "pre-flash failure must not mark the device written"
            assert "unchanged" in e.next_steps.lower(), e.next_steps
            assert "didn't finish" in e.message and "incomplete" not in e.message, e.message

        # (b) failure AT/AFTER flash -> may be incomplete, NEVER "unchanged"
        recon.flash_rootfs = raise_with([("getvar version-bootloader", "0.4"),
                                         ("flash rootfs", "Writing 'rootfs' FAILED")])
        ui = _ui_nontty()
        try:
            app._flash_with_timer(ui, "x", "sha", 1, logger, flow="install"); raise AssertionError("should raise")
        except app.AppError as e:
            assert e.device_written, "a sent flash must mark the device possibly written"
            assert "incomplete" in e.message, e.message
            assert "unchanged" not in (e.message + e.next_steps).lower(), (e.message, e.next_steps)
            assert "./mx5-flex" in e.next_steps and "restore" not in e.next_steps.split("./mx5-flex")[1][:3]

        # (c) restore flow wording + command
        recon.flash_rootfs = raise_with([("flash rootfs", "FAILED")])
        ui = _ui_nontty()
        try:
            app._flash_with_timer(ui, "x", "sha", 1, logger, flow="restore"); raise AssertionError("should raise")
        except app.AppError as e:
            assert "restore didn't finish" in e.message, e.message
            assert "./mx5-flex restore" in e.next_steps, e.next_steps

        # (d) flashed_ok -> written-but-reboot-unconfirmed wording (unchanged from v7.6)
        recon.flash_rootfs = raise_with([("flash rootfs", "OKAY")], flashed_ok=True)
        ui = _ui_nontty()
        try:
            app._flash_with_timer(ui, "x", "sha", 1, logger, flow="install"); raise AssertionError("should raise")
        except app.AppError as e:
            assert e.device_written and "written" in e.message, e.message
        logger.close()
    finally:
        recon.flash_rootfs = saved
        sys.stdin = old_stdin
    print("OK app_flash_wording_flash_sent: a flash-sent failure says 'may be incomplete' and never "
          "'unchanged'; a pre-flash failure says 'unchanged'; restore uses restore words/command")


def test_app_flash_normal_lines():
    """Item 14: while flashing, show one line saying it usually takes about a minute; restore says 'Restoring'; a slow flash adds the 'Taking longer than usual' line."""
    import time as _time
    for t in ("mke2fs",):
        if not shutil.which(t):
            print("SKIP app_flash_normal_lines: mke2fs not found"); return
    from hrpatch import app, recon
    work = tempfile.mkdtemp(prefix="hrfn-")
    saved_path = os.environ.get("PATH")
    saved_env = {k: os.environ.get(k) for k in ("FAKE_FB_MODE", "FAKE_FB_LOG")}
    saved_pins = set(recon._ACCEPTED_OEM_UNLOCK_SHA256)
    saved_fr = recon.flash_rootfs
    saved_time = app.time
    try:
        img = os.path.join(work, "r.img"); _mk_small_ext4(img)
        sha = recon.sha256_file(img); size = os.path.getsize(img)
        fbdir = _fake_fastboot_dir()
        os.environ["PATH"] = fbdir + os.pathsep + (saved_path or "")
        fblog = os.path.join(work, "fb.log"); open(fblog, "w").close()
        os.environ["FAKE_FB_MODE"] = "ok"; os.environ["FAKE_FB_LOG"] = fblog
        FAKE = b"inmusic-unlock-magic-0123456789abcdef"
        recon.register_known_oem_unlock(hashlib.sha256(FAKE).hexdigest())
        recon._loaded_oem_unlock = FAKE.decode()
        logger = app.Logger(os.path.join(work, "l.log"))

        ui = _ui_nontty()
        app._flash_with_timer(ui, img, sha, size, logger, flow="install")
        joined = "\n".join(ui.out)
        assert "Installing ... (usually takes about a minute)" in joined, joined
        assert "This is normal" not in joined, joined

        ui = _ui_nontty()
        app._flash_with_timer(ui, img, sha, size, logger, flow="restore")
        assert "Restoring ... (usually takes about a minute)" in "\n".join(ui.out)

        # slow flash: a stub that sleeps, plus a clock that reports >120 s so the loop prints the
        # 'Taking longer than usual' line (it runs on the main thread, so the SIGINT guard is safe).
        recon.flash_rootfs = lambda *a, **k: (_time.sleep(0.6) or [("flash rootfs", "Sending OKAY\nWriting OKAY")])
        class _Clock:
            def __init__(self): self.vals = iter([0.0] + [200.0] * 500)
            def time(self): return next(self.vals, 200.0)
            def sleep(self, s): _time.sleep(0.05)
        app.time = _Clock()
        ui = _ui_nontty()
        app._flash_with_timer(ui, img, sha, size, logger, flow="install")
        assert any("Taking longer than usual" in m for m in ui.out), ui.out
        logger.close()
    finally:
        app.time = saved_time
        recon.flash_rootfs = saved_fr
        os.environ["PATH"] = saved_path or ""
        for k, v in saved_env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        recon._ACCEPTED_OEM_UNLOCK_SHA256.clear(); recon._ACCEPTED_OEM_UNLOCK_SHA256.update(saved_pins)
        recon.clear_oem_unlock()
        shutil.rmtree(work, ignore_errors=True)
    print("OK app_flash_normal_lines: one 'usually takes about a minute' line shown; restore says "
          "'Restoring'; a slow flash adds 'Taking longer than usual'")


def test_app_flash_sigint_pty():
    """Item 1 (THE key test): a REAL pty. Ctrl-C twice during a slow write must NOT stop the flash.
    The fake fastboot (started in its own session) runs to completion and the reboot is sent; the app
    only prints the please-wait reminder and then finishes. Run under a pty, NOT a background job
    (background jobs ignore SIGINT and would pass falsely)."""
    import time as _time, subprocess, pty, signal as _sig
    for t in ("mke2fs",):
        if not shutil.which(t):
            print("SKIP app_flash_sigint_pty: mke2fs not found"); return
    from hrpatch import recon
    work = tempfile.mkdtemp(prefix="hrpty-")
    try:
        img = os.path.join(work, "r.img"); _mk_small_ext4(img)
        sha = recon.sha256_file(img); size = os.path.getsize(img)
        fblog = os.path.join(work, "fb.log"); open(fblog, "w").close()
        # a SLOW fake fastboot: the flash step sleeps ~4 s so we have time to send two Ctrl-Cs.
        fbdir = os.path.join(work, "fb"); os.makedirs(fbdir)
        fb = os.path.join(fbdir, "fastboot")
        open(fb, "w").write(
            '#!/bin/sh\n'
            'if [ "$1" = "-s" ]; then shift 2; fi\n'
            '[ -n "$FAKE_FB_LOG" ] && echo "$*" >> "$FAKE_FB_LOG"\n'
            'case "$1" in\n'
            '  devices) printf "SER0001\\tfastboot\\n"; exit 0 ;;\n'
            '  getvar) case "$2" in\n'
            '      version-bootloader) v=0.4 ;; power-source) v=ac ;;\n'
            '      partition-type:rootfs) v=ext4 ;; max-download-size) v=0x70000000 ;;\n'
            '      *) v="" ;; esac\n'
            '    printf "%s: %s\\nFinished. total time: 0.0s\\n" "$2" "$v"; exit 0 ;;\n'
            '  oem) echo OKAY; exit 0 ;;\n'
            '  flash) sleep 4; echo "Sending \'rootfs\' (1 KB) OKAY [ 1.0s]";'
            ' echo "Writing \'rootfs\' OKAY [ 1.0s]"; echo "Finished."; exit 0 ;;\n'
            '  reboot) echo rebooting; echo Finished.; exit 0 ;;\n'
            '  *) echo unknown; exit 1 ;;\n'
            'esac\n')
        os.chmod(fb, 0o755)

        FAKE = "inmusic-unlock-magic-0123456789abcdef"
        driver = os.path.join(work, "driver.py")
        open(driver, "w").write(
            "import os, sys\n"
            "sys.path.insert(0, %r)\n" % os.path.dirname(os.path.dirname(os.path.abspath(__file__))) +
            "from hrpatch import app, recon\n"
            "recon.register_known_oem_unlock(__import__('hashlib').sha256(%r.encode()).hexdigest())\n" % FAKE +
            "recon._loaded_oem_unlock = %r\n" % FAKE +
            "lg = app.Logger(os.path.join(%r, 'drv.log'))\n" % work +
            "ui = app.UI(logger=lg)\n"
            "try:\n"
            "    app._flash_with_timer(ui, %r, %r, %d, lg, flow='install')\n" % (img, sha, size) +
            "    print('FLASH_OK', flush=True)\n"
            "except app.AppError as e:\n"
            "    print('FLASH_ERR', e.message, flush=True)\n"
            "lg.close()\n")

        env = dict(os.environ)
        env["PATH"] = fbdir + os.pathsep + env.get("PATH", "")
        env["FAKE_FB_LOG"] = fblog
        env["PYTHONUNBUFFERED"] = "1"

        def _make_ctty():
            # own session + make the pty slave (fd 0, already dup'd by subprocess) our controlling
            # terminal, so a Ctrl-C byte on the master is turned into SIGINT for THIS process group.
            os.setsid()
            import fcntl as _f, termios as _t
            _f.ioctl(0, _t.TIOCSCTTY, 0)
        mo, sl = pty.openpty()
        p = subprocess.Popen([sys.executable, driver], stdin=sl, stdout=sl, stderr=sl,
                             env=env, close_fds=True, preexec_fn=_make_ctty)
        os.close(sl)
        # Item 8: keep draining the pty from the start in a reader thread. On macOS a second Ctrl-C
        # discards terminal output that hasn't been read yet, so if we only read AFTER both Ctrl-Cs
        # we'd lose the please-wait reminder and fail falsely. Continuous reading keeps nothing
        # sitting unread when the second Ctrl-C arrives.
        import threading as _th
        chunks = []
        def _drain():
            while True:
                try:
                    c = os.read(mo, 4096)
                except OSError:
                    break
                if not c:
                    break
                chunks.append(c)
        reader = _th.Thread(target=_drain, daemon=True)
        reader.start()
        # wait for the flash to start (the fake logs "flash ..." before its sleep), then interrupt twice
        _time.sleep(1.5)
        os.write(mo, b"\x03")
        _time.sleep(0.4)
        os.write(mo, b"\x03")
        try:
            p.wait(timeout=20)
        except Exception:
            p.kill()
        _time.sleep(0.2)
        os.close(mo)
        reader.join(timeout=2)
        text = b"".join(chunks).decode("utf-8", "replace")
        log = open(fblog).read()
        assert "please wait" in text.lower(), ("expected a please-wait reminder, got:\n" + text)
        assert "FLASH_OK" in text, ("the flash must finish despite Ctrl-C, got:\n" + text)
        logcmds = [l.split()[0] for l in log.splitlines() if l.strip()]
        assert "flash" in logcmds and "reboot" in logcmds, ("fake fastboot must finish + reboot: " + log)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("OK app_flash_sigint_pty: two Ctrl-Cs during a slow write (real pty) only print the "
          "please-wait reminder; the fake fastboot finishes and the reboot is sent")


def test_app_get_both_installers_either_order():
    """Item 8: the two updaters are accepted in EITHER order; the one not yet seen is asked for; the
    same file twice is refused with a clear message. Item 9: 'Checking the file ...' is shown."""
    from hrpatch import app, installer as I
    old_stdin = sys.stdin
    saved = {"identify": I.identify, "win": I.is_windows_updater}
    work = tempfile.mkdtemp(prefix="hrboth-")
    try:
        flex = os.path.join(work, "a.bin"); open(flex, "w").write("flex")
        mx5 = os.path.join(work, "b.bin"); open(mx5, "w").write("mx5")
        def fake_identify(path, work=None, deep=False):
            if os.path.abspath(path) == os.path.abspath(flex):
                return I.Identity(product="flex", label="Flex Prime 5.2.0", version="5.2.0", ok=True)
            if os.path.abspath(path) == os.path.abspath(mx5):
                return I.Identity(product="mx5", label="MX5 2.7", version="2.7", ok=True)
            return I.Identity(problem="not_installer", detail="not an installer")
        I.identify = fake_identify
        I.is_windows_updater = lambda p: False

        def _capture(ui):
            prompts = []
            orig = ui.ask_path
            ui.ask_path = lambda p, w: (prompts.append(p) or orig(p, w))
            return prompts

        # MX5 first, then Flex
        ui = _ui_nontty(_typed(mx5, flex)); prompts = _capture(ui)
        f, m = app._get_both_installers(ui)
        assert os.path.abspath(f) == os.path.abspath(flex) and os.path.abspath(m) == os.path.abspath(mx5)
        assert any("Checking the file" in x for x in ui.out), ui.out
        assert "either updater" in prompts[0], prompts
        assert any("Now drag in the Flex Prime 5.2.0 updater" in p for p in prompts), prompts

        # Flex first, then MX5
        ui = _ui_nontty(_typed(flex, mx5)); prompts = _capture(ui)
        f, m = app._get_both_installers(ui)
        assert os.path.abspath(f) == os.path.abspath(flex) and os.path.abspath(m) == os.path.abspath(mx5)
        assert any("Now drag in the MX5 2.7 updater" in p for p in prompts), prompts

        # same file twice, then the right one
        ui = _ui_nontty(_typed(flex, flex, mx5)); _capture(ui)
        f, m = app._get_both_installers(ui)
        assert os.path.abspath(m) == os.path.abspath(mx5)
        assert any("same file" in x.lower() for x in ui.out), ui.out
    finally:
        I.identify = saved["identify"]; I.is_windows_updater = saved["win"]
        sys.stdin = old_stdin
        shutil.rmtree(work, ignore_errors=True)
    print("OK app_get_both_installers_either_order: updaters accepted in either order; 'Checking the "
          "file ...' shown; the still-needed one is asked for; the same file twice is refused")


def test_app_restore_checks_tools():
    """Item 3: restore checks the tools like install does (today it would wait forever with no
    fastboot). We stub _ensure_tools to record the call and abort, and confirm restore called it."""
    from hrpatch import app
    old_stdin = sys.stdin
    saved = {k: getattr(app, k) for k in ("_ensure_tools", "_get_installer", "_wait_for_mx5")}
    work = tempfile.mkdtemp(prefix="hrrt-")
    try:
        called = {"tools": False}
        def ensure(ui, **k):
            called["tools"] = True
            raise app.AppAbort()        # stop right after, so we don't need a device
        app._ensure_tools = ensure
        sys.stdin = _FakeIn("")
        rc = app.restore(["--build-dir", work])
        assert called["tools"], "restore must check tools"
        assert rc == 1
    finally:
        for k, v in saved.items(): setattr(app, k, v)
        sys.stdin = old_stdin
        shutil.rmtree(work, ignore_errors=True)
    print("OK app_restore_checks_tools: restore runs the same tools check as install")


def test_app_build_or_reuse_abort_keeps_image():
    """Item 4: a Ctrl-C at the 'Use it? [use/rebuild]' prompt must STOP and leave the finished image
    alone — not be swallowed as a check failure that deletes and rebuilds it."""
    from hrpatch import app, receipt as RC, stage1 as S1
    old_stdin = sys.stdin
    saved = {"cr": RC.check_receipt, "logo": S1.assert_logo_swapped, "when": app._receipt_when}
    work = tempfile.mkdtemp(prefix="hrbr-")
    try:
        img = os.path.join(work, "live.img.rootfs.img")
        open(img, "wb").write(b"not really an image but must survive")
        before = open(img, "rb").read()
        RC.check_receipt = lambda *a, **k: (True, "ok", "sha", 1)
        S1.assert_logo_swapped = lambda *a, **k: None
        app._receipt_when = lambda *a, **k: "earlier"
        ui = _ui_nontty("")            # EOF at the prompt -> AppAbort
        try:
            app._build_or_reuse(ui, "flex", "mx5", work, "live")
            raise AssertionError("Ctrl-C at the reuse prompt must propagate")
        except app.AppAbort:
            pass
        assert os.path.isfile(img) and open(img, "rb").read() == before, "the finished image must be untouched"
    finally:
        RC.check_receipt = saved["cr"]; S1.assert_logo_swapped = saved["logo"]; app._receipt_when = saved["when"]
        sys.stdin = old_stdin
        shutil.rmtree(work, ignore_errors=True)
    print("OK app_build_or_reuse_abort_keeps_image: Ctrl-C at the reuse prompt stops and leaves the "
          "built image in place")


def test_app_ensure_tools_runs_bash():
    """Item 5: _ensure_tools runs the setup script with BASH (setup.sh uses `set -o pipefail`, which
    fails under dash), and does not wrap it in a status-timer Stage (so a sudo prompt stays visible)."""
    from hrpatch import app
    old_stdin = sys.stdin
    saved_req = app._required_tools_missing; saved_root = app.REPO_ROOT
    work = tempfile.mkdtemp(prefix="hreb-")
    try:
        # a script that only succeeds under bash
        setup = os.path.join(work, "setup.sh")
        open(setup, "w").write('#!/bin/sh\n[ -n "$BASH_VERSION" ] || exit 7\nexit 0\n')
        os.chmod(setup, 0o755)
        app.REPO_ROOT = work
        state = {"n": 0}
        def miss():
            state["n"] += 1
            return ["fastboot"] if state["n"] == 1 else []
        app._required_tools_missing = miss
        ui = _ui_nontty("y\n")
        app._ensure_tools(ui)          # if it ran under /bin/sh (dash) it would raise AppError
        assert any("Tools ready" in m for m in ui.out), ui.out
        # not wrapped in a Stage timer: no "Installing the tools ... done (" line
        assert not any("Installing the tools ... done" in m for m in ui.out), ui.out
    finally:
        app._required_tools_missing = saved_req; app.REPO_ROOT = saved_root
        sys.stdin = old_stdin
        shutil.rmtree(work, ignore_errors=True)
    print("OK app_ensure_tools_runs_bash: setup runs under bash (pipefail works) and not inside a "
          "status-timer Stage")


def test_app_wait_for_mx5_multi_once():
    """Item 17: the 'more than one device' message prints ONCE when that state begins, not every
    poll. Item 16 regression lives in test_ui_status_clear below."""
    from hrpatch import app, recon
    saved = recon.classify_devices
    try:
        seq = iter([("multi_different", ["A", "B"])] * 3 + [("one", ["A"])])
        recon.classify_devices = lambda: next(seq)
        ui = _ui_nontty()
        clock = {"t": 0.0}
        app._wait_for_mx5(ui, poll=0, hint_after=1e9,
                          sleep=lambda s: None, now=lambda: clock.__setitem__("t", clock["t"] + 1) or clock["t"])
        multi = [m for m in ui.out if "more than one device" in m]
        assert len(multi) == 1, ("multi message must print once, got", multi)
        assert any("found" in m for m in ui.out), ui.out
    finally:
        recon.classify_devices = saved
    print("OK app_wait_for_mx5_multi_once: the 'more than one device' message prints once per state, "
          "not on every poll")


def test_ui_status_clear():
    """Item 16: status() then a shorter status/clear must erase the old text in place (not reset the
    saved length without moving the cursor back, which left 'found.' printed far to the right)."""
    from hrpatch import app
    ui = app.UI(); ui.out_tty = True; ui.color = False
    buf = io.StringIO()
    real = sys.stdout; sys.stdout = buf
    try:
        ui.status("  Waiting for your MX5 ... 0:42")
        ui._clear_status()
    finally:
        sys.stdout = real
    s = buf.getvalue()
    assert ui._last_status_len == 0, "clear must reset the saved length"
    # the clear writes CR + enough spaces to cover the old text + CR
    assert "\r" in s and (" " * 10) in s, repr(s)
    print("OK ui_status_clear: a status line is erased in place and the saved length is reset")


def test_require_logo_and_notice_refuses():
    """Item 20: verify-stage1 / flash-rootfs REFUSE a Stage 1 image without the logo + notice,
    whatever the sidecar says. The guard raises a plain error on an image that lacks them."""
    for t in ("mke2fs",):
        if not shutil.which(t):
            print("SKIP require_logo_and_notice_refuses: mke2fs not found"); return
    from hrpatch import cli
    work = tempfile.mkdtemp(prefix="hrln-")
    try:
        img = os.path.join(work, "plain.img"); _mk_small_ext4(img)   # no logo, no notice
        try:
            cli._require_logo_and_notice(img)
            raise AssertionError("an image without the logo/notice must be refused")
        except ValueError as e:
            assert "logo" in str(e).lower() or "notice" in str(e).lower(), e
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("OK require_logo_and_notice_refuses: a Stage 1 image missing the logo/notice is refused")


def test_app_diagnose_timed_out():
    """Item 6: an unfinished (placeholder) report must NOT show four 'not found' results — it says
    the check didn't finish. And the host deadline is five minutes, not two."""
    from hrpatch import diagnose as D
    assert D.POLL_DEADLINE_S >= 300.0, D.POLL_DEADLINE_S
    placeholder = D.REPORT_MAGIC + b"\ncollecting (if this persists, the probe didn't finish)\n"
    rep = D.Report(placeholder)
    assert rep.timed_out
    ui = _ui_nontty()
    D._show_report(ui, rep)
    joined = "\n".join(ui.out)
    assert "didn't finish" in joined, joined
    assert "not found" not in joined, joined
    print("OK app_diagnose_timed_out: a placeholder report says the check didn't finish (not four "
          "'not found'); the host deadline is five minutes")


def test_app_diagnose_build_before_update_mode():
    """Item 6: when the user picks install after the check, we BUILD the image BEFORE asking them to
    put the MX5 back into update mode (so they don't sit in update mode through the build)."""
    from hrpatch import app, diagnose as D
    old_stdin = sys.stdin
    saved = {k: getattr(app, k) for k in ("_build_or_reuse", "_wait_for_mx5", "_load_unlock")}
    order = []
    try:
        app._build_or_reuse = lambda ui, flex, mx5, bd, mode: (order.append("build") or ("img", "sha", 1))
        app._wait_for_mx5 = lambda ui, **k: order.append("wait")
        app._load_unlock = lambda ui, mx5: order.append("unlock")
        ui = _ui_nontty("install\nnope\n")   # choose install, then a non-FLASH to stop
        logger = app.Logger(os.path.join(_scratch("hrd-"), "l.log"))
        # record when the update-mode instructions are printed
        real_say = ui.say
        def say(m=""):
            if "Put the MX5 back into update mode" in m:
                order.append("update_mode_prompt")
            real_say(m)
        ui.say = say
        D._offer_next(ui, logger, ["--build-dir", _scratch("hrtmp-")], "flex", "mx5")
        logger.close()
        assert "build" in order and "update_mode_prompt" in order, order
        assert order.index("build") < order.index("update_mode_prompt"), order
        assert order.index("build") < order.index("wait"), order
    finally:
        for k, v in saved.items(): setattr(app, k, v)
        sys.stdin = old_stdin
    print("OK app_diagnose_build_before_update_mode: install-after-diagnose builds before asking the "
          "user to re-enter update mode")


# --------------------------------------------------------------------------- item 10: sounds backup
def _make_headrush_drive(root, files):
    """Create a fake HeadRush drive tree under root: the three marker folders plus `files`
    ({relpath: bytes})."""
    drive = os.path.join(root, "HeadRush")
    for f in ("Rigs", "Blocks", "Setlists"):
        os.makedirs(os.path.join(drive, f), exist_ok=True)
    for rel, data in files.items():
        p = os.path.join(drive, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "wb").write(data)
    return drive


def _tree_snapshot(root):
    snap = {}
    for dp, dn, fn in os.walk(root):
        for f in fn:
            full = os.path.join(dp, f)
            snap[os.path.relpath(full, root)] = (os.path.getsize(full), hashlib.sha256(open(full, "rb").read()).hexdigest())
    return snap


def test_sounds_backup_find_and_plan():
    """Item 10: a HeadRush drive is recognised by name AND the Rigs/Blocks/Setlists folders; system
    files are skipped by plan_copy."""
    from hrpatch import sounds_backup as SB
    work = tempfile.mkdtemp(prefix="hrsbf-")
    try:
        drive = _make_headrush_drive(work, {"Rigs/a.rig": b"a", "._hidden": b"x",
                                            ".Trashes/junk": b"y", "Setlists/s.set": b"z"})
        # a decoy that is NOT a headrush drive (wrong name)
        os.makedirs(os.path.join(work, "USB", "Rigs")); os.makedirs(os.path.join(work, "USB", "Blocks"))
        os.makedirs(os.path.join(work, "USB", "Setlists"))
        found = SB.find_headrush_drives([work])
        assert found == [drive], found
        rels, total, scan_errors = SB.plan_copy(drive)
        # plan_copy gives paths in this computer's own form ("Rigs\\a.rig" on Windows); they are only
        # ever joined back onto the drive and the backup folder, never compared with "/" paths.
        assert os.path.join("Rigs", "a.rig") in rels and os.path.join("Setlists", "s.set") in rels, rels
        assert "._hidden" not in rels and not any(".Trashes" in r for r in rels), rels
        assert total == 2       # "a" + "z"
        assert scan_errors == [], scan_errors
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("OK sounds_backup_find_and_plan: a HeadRush drive is matched by name+folders; system/hidden "
          "files are skipped")


def test_sounds_backup_success_readonly():
    """Item 10: a full backup copies to a temp name, verifies contents, renames to the final name,
    and writes NOTHING to the source."""
    from hrpatch import sounds_backup as SB
    work = tempfile.mkdtemp(prefix="hrsbs-")
    dest = tempfile.mkdtemp(prefix="hrsbd-")
    try:
        drive = _make_headrush_drive(work, {"Rigs/a.rig": b"aaa", "Setlists/x/y.set": b"bbbb",
                                            "Blocks/b.blk": b"c"})
        before = _tree_snapshot(drive)
        ui = _ui_nontty("synced\n")               # confirm Sync after the eject step
        path = SB.back_up(ui, find=lambda: [drive], dest_parent=dest, exists=lambda p: False)
        assert path and os.path.isdir(path) and not path.endswith(".partial"), path
        # every file copied, contents identical
        assert _tree_snapshot(path) == before, "backup contents must match the drive"
        # nothing written to the source
        assert _tree_snapshot(drive) == before, "the source drive must be unchanged"
        assert not os.path.isdir(path + ".partial"), "the temp folder must be renamed away"
        assert any("Saved to:" in m for m in ui.out), ui.out
        assert any("eject" in m.lower() for m in ui.out), ui.out
    finally:
        shutil.rmtree(work, ignore_errors=True); shutil.rmtree(dest, ignore_errors=True)
    print("OK sounds_backup_success_readonly: a backup copies + verifies + renames to the final name; "
          "the source drive is never written")


def test_sounds_backup_existing_folder_and_low_space():
    """Item 10: an existing backup folder is never overwritten (a new name is chosen); too little free
    space is reported and 'skip' makes no backup."""
    from hrpatch import sounds_backup as SB
    import shutil as _sh
    work = tempfile.mkdtemp(prefix="hrsbe-")
    dest = tempfile.mkdtemp(prefix="hrsbp-")
    saved_du = _sh.disk_usage
    try:
        drive = _make_headrush_drive(work, {"Rigs/a.rig": b"a"})
        # pre-create today's backup folder so the real one must get "(2)"
        base = SB.unique_backup_dir(dest)
        os.makedirs(base)
        assert SB.unique_backup_dir(dest).endswith("(2)"), SB.unique_backup_dir(dest)

        ui = _ui_nontty("synced\n")
        path = SB.back_up(ui, find=lambda: [drive], dest_parent=dest, exists=lambda p: False)
        assert path and path != base and os.path.isdir(path), path

        # low space -> report + skip (still ends with the eject + Sync step)
        class FakeDU:
            free = 1; total = 10; used = 9
        _sh.disk_usage = lambda p: FakeDU()
        ui = _ui_nontty("skip\nsynced\n")
        path2 = SB.back_up(ui, find=lambda: [drive], dest_parent=dest, exists=lambda p: False)
        assert path2 is None, path2
        assert any("enough free space" in m.lower() for m in ui.out), ui.out
    finally:
        _sh.disk_usage = saved_du
        shutil.rmtree(work, ignore_errors=True); shutil.rmtree(dest, ignore_errors=True)
    print("OK sounds_backup_existing_folder_and_low_space: an existing backup is never overwritten; "
          "low space is reported and 'skip' makes no backup")


def test_sounds_backup_failed_copy():
    """Item 10: a file that can't be copied is named, the backup is NOT called done, the final folder
    is not created, and 'skip' carries on."""
    from hrpatch import sounds_backup as SB
    work = tempfile.mkdtemp(prefix="hrsbx-")
    dest = tempfile.mkdtemp(prefix="hrsby-")
    try:
        drive = _make_headrush_drive(work, {"Rigs/ok.rig": b"ok", "Rigs/bad.rig": b"bad"})
        bad = os.path.join(drive, "Rigs/bad.rig")
        os.chmod(bad, 0)        # unreadable -> copy fails (running as non-root)
        unreadable = False
        try:
            with open(bad, "rb"):
                pass
        except OSError:
            unreadable = True
        if not unreadable:
            print("SKIP sounds_backup_failed_copy: running as root, can't make a file unreadable"); return
        ui = _ui_nontty("skip\nsynced\n")
        path = SB.back_up(ui, find=lambda: [drive], dest_parent=dest, exists=lambda p: False)
        assert path is None, "an incomplete backup must not return a finished path"
        joined = "\n".join(ui.out)
        assert "bad.rig" in joined, joined
        assert not any(d == f"MX5 Backup {__import__('time').strftime('%Y-%m-%d')}" for d in os.listdir(dest)), \
            "no finished backup folder for an incomplete copy"
    finally:
        try: os.chmod(os.path.join(work, "HeadRush/Rigs/bad.rig"), 0o644)
        except OSError: pass
        shutil.rmtree(work, ignore_errors=True); shutil.rmtree(dest, ignore_errors=True)
    print("OK sounds_backup_failed_copy: a failed file is named, the backup isn't called done, and no "
          "finished folder is left")


def test_sounds_backup_manual_fallback():
    """Item 10: no drive within the wait (or WSL) -> manual steps, and the user can continue (skip the
    auto backup) or stop."""
    from hrpatch import app, sounds_backup as SB
    work = tempfile.mkdtemp(prefix="hrsbm-")
    try:
        def _clock():
            # an advancing clock so the give-up deadline is actually reached (constant now = hang)
            t = {"v": 0.0}
            def now():
                t["v"] += 1.0
                return t["v"]
            return now

        ui = _ui_nontty("continue\n")
        res = SB.back_up(ui, find=lambda: [], dest_parent=work,
                         wait_kwargs={"give_up_after": 0.5, "now": _clock(), "sleep": lambda s: None})
        assert res is None
        assert any("couldn't find the HeadRush drive" in m for m in ui.out), ui.out

        ui = _ui_nontty("stop\n")
        try:
            SB.back_up(ui, find=lambda: [], dest_parent=work,
                       wait_kwargs={"give_up_after": 0.5, "now": _clock(), "sleep": lambda s: None})
            raise AssertionError("'stop' must abort")
        except app.AppAbort:
            pass
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("OK sounds_backup_manual_fallback: no drive -> manual steps; continue skips the auto backup, "
          "stop aborts")


# --------------------------------------------------------------------------- v7.8 fixes
def test_sounds_backup_unreadable_folder_retry():
    """Item 1: an unreadable folder is a FAILURE (os.walk onerror), named, never silently left out;
    the backup is not called done; a retry rescans the drive and, once readable, succeeds."""
    from hrpatch import sounds_backup as SB
    work = tempfile.mkdtemp(prefix="hrur-")
    dest = tempfile.mkdtemp(prefix="hrud-")
    locked = None
    try:
        drive = _make_headrush_drive(work, {"Rigs/ok.rig": b"ok", "Rigs/Locked/deep.rig": b"deep"})
        locked = os.path.join(drive, "Rigs", "Locked")
        os.chmod(locked, 0)                      # unreadable dir -> os.walk onerror
        rels, total, scan_errors = SB.plan_copy(drive)
        if not scan_errors:
            print("SKIP sounds_backup_unreadable_folder_retry: running as root, can't block a folder"); return
        assert any("Locked" in e for e in scan_errors), scan_errors

        # drive back_up: first pass fails on the locked folder; our wrapped ask_word unlocks it and
        # answers "retry", which must rescan; the eject step then gets "synced".
        ui = _ui_nontty("synced\n")
        real_ask = ui.ask_word
        state = {"fixed": False}
        def ask(prompt, accept, **k):
            if "retry" in accept and not state["fixed"]:
                os.chmod(locked, 0o755)          # make it readable, then retry (rescan)
                state["fixed"] = True
                return "retry"
            return real_ask(prompt, accept, **k)
        ui.ask_word = ask
        path = SB.back_up(ui, find=lambda: [drive], dest_parent=dest, exists=lambda p: False)
        assert path and os.path.isdir(path), path
        assert os.path.isfile(os.path.join(path, "Rigs", "Locked", "deep.rig")), "retry must rescan + copy the once-locked folder"
        joined = "\n".join(ui.out)
        assert "Locked" in joined and "could not be backed up" in joined, joined
    finally:
        if locked:
            try: os.chmod(locked, 0o755)
            except OSError: pass
        shutil.rmtree(work, ignore_errors=True); shutil.rmtree(dest, ignore_errors=True)
    print("OK sounds_backup_unreadable_folder_retry: an unreadable folder is a named failure (not a "
          "silent omission); retry rescans and succeeds once it's readable")


def test_sounds_backup_eject_and_sync():
    """Item 2: after a backup the user must eject (detected by the mount point going away) and tap
    Sync; bare Enter at 'synced' re-asks; Ctrl-C stops cleanly."""
    from hrpatch import app, sounds_backup as SB
    old_stdin = sys.stdin
    try:
        gone = {"n": 0}
        def exists(p):                 # 'present' for two polls, then ejected
            gone["n"] += 1
            return gone["n"] <= 2
        ui = _ui_nontty("\nsynced\n")  # bare Enter first (re-asks), then synced
        SB._wait_eject_and_sync(ui, "/Volumes/HeadRush", exists=exists,
                                sleep=lambda s: None, now=lambda: gone["n"] * 1.0)
        joined = "\n".join(ui.out)
        assert "Eject the HeadRush drive" in joined, joined
        assert "Waiting for you to eject" in joined and "done." in joined, joined
        assert "Tap Sync on the MX5" in joined, joined
        assert any("one of: synced" in m for m in ui.out), ("bare Enter must re-ask", ui.out)

        # Ctrl-C (EOF) at the synced prompt aborts
        ui = _ui_nontty("")
        try:
            SB._wait_eject_and_sync(ui, "/Volumes/HeadRush", exists=lambda p: False,
                                    sleep=lambda s: None, now=lambda: 1.0)
            raise AssertionError("EOF/Ctrl-C at 'synced' must abort")
        except app.AppAbort:
            pass
    finally:
        sys.stdin = old_stdin
    print("OK sounds_backup_eject_and_sync: eject detected by the mount point vanishing; bare Enter "
          "re-asks 'synced'; Ctrl-C aborts")


def test_app_second_file_problem_message():
    """Item 5: a random file, a damaged updater, or another HeadRush product as the SECOND updater
    gets a proper explanation (via _problem_line), never the misleading 'That's the  installer again.'"""
    from hrpatch import app, installer as I
    old_stdin = sys.stdin
    saved = {"identify": I.identify, "win": I.is_windows_updater}
    work = tempfile.mkdtemp(prefix="hr2nd-")
    try:
        mx5 = os.path.join(work, "mx5.bin"); open(mx5, "w").write("mx5")
        flex = os.path.join(work, "flex.bin"); open(flex, "w").write("flex")
        junk = os.path.join(work, "junk.bin"); open(junk, "w").write("junk")
        broken = os.path.join(work, "broken.bin"); open(broken, "w").write("broken")
        other = os.path.join(work, "other.bin"); open(other, "w").write("other")
        def fake_identify(path, work=None, deep=False):
            ap = os.path.abspath(path)
            if ap == os.path.abspath(mx5): return I.Identity(product="mx5", label="MX5 2.7", version="2.7", ok=True)
            if ap == os.path.abspath(flex): return I.Identity(product="flex", label="Flex Prime 5.2.0", version="5.2.0", ok=True)
            if ap == os.path.abspath(junk): return I.Identity(problem="not_installer", detail="That doesn't look like a HeadRush installer. Please choose the installer file.")
            if ap == os.path.abspath(broken): return I.Identity(problem="damaged", detail="That installer looks damaged or incomplete.")
            return I.Identity(product="other", problem="wrong_product", detail="That's a HeadRush HG12 installer (not the MX5 or Flex Prime 5.2.0).")
        I.identify = fake_identify
        I.is_windows_updater = lambda p: False

        # first = MX5 (valid); second attempts: junk, broken, other; then the real flex
        ui = _ui_nontty(_typed(mx5, junk, broken, other, flex))
        f, m = app._get_both_installers(ui)
        assert os.path.abspath(f) == os.path.abspath(flex) and os.path.abspath(m) == os.path.abspath(mx5)
        joined = "\n".join(ui.out)
        assert "installer again" not in joined, ("item 5: must NOT say 'installer again' for a non-product", joined)
        assert "doesn't look like a HeadRush installer" in joined, joined
        assert "damaged" in joined, joined
        assert "HG12" in joined, joined
    finally:
        I.identify = saved["identify"]; I.is_windows_updater = saved["win"]
        sys.stdin = old_stdin
        shutil.rmtree(work, ignore_errors=True)
    print("OK app_second_file_problem_message: a random/damaged/other-product second updater is "
          "explained via _problem_line, never 'That's the  installer again.'")


def test_app_unexpected_after_flash():
    """Item 7: an unexpected error AFTER flashing has started must never say the MX5 is unchanged."""
    from hrpatch import app
    logger = app.Logger(os.path.join(_scratch("hrux-"), "l.log"))
    try:
        # before any flash: safe to say unchanged
        ui = _ui_nontty(); ui._logpath = logger.path
        app._on_unexpected(ui, logger, RuntimeError("boom"), flow="install")
        assert any("was not changed" in m for m in ui.out), ui.out

        # after the write has begun: never claim unchanged
        ui = _ui_nontty(); ui._logpath = logger.path; ui._flashing_started = True
        app._on_unexpected(ui, logger, RuntimeError("boom"), flow="install")
        joined = "\n".join(ui.out)
        assert "was not changed" not in joined, joined
        assert "may be incomplete" in joined, joined
        assert "./mx5-flex" in joined, joined
    finally:
        logger.close()
    print("OK app_unexpected_after_flash: an unexpected error before a flash says 'not changed'; after "
          "the write has started it never does")


def test_app_flash_lines_pty():
    """Item 6 on a REAL pty: one verb+timer line updates in place,
    and on finish it becomes '<verb> ... done (M:SS)'; Sending/Writing kept."""
    import time as _time, subprocess, pty
    for t in ("mke2fs",):
        if not shutil.which(t):
            print("SKIP app_flash_lines_pty: mke2fs not found"); return
    from hrpatch import recon
    work = tempfile.mkdtemp(prefix="hrfl-")
    try:
        img = os.path.join(work, "r.img"); _mk_small_ext4(img)
        sha = recon.sha256_file(img); size = os.path.getsize(img)
        fblog = os.path.join(work, "fb.log"); open(fblog, "w").close()
        fbdir = os.path.join(work, "fb"); os.makedirs(fbdir)
        fb = os.path.join(fbdir, "fastboot")
        open(fb, "w").write(
            '#!/bin/sh\n'
            'if [ "$1" = "-s" ]; then shift 2; fi\n'
            '[ -n "$FAKE_FB_LOG" ] && echo "$*" >> "$FAKE_FB_LOG"\n'
            'case "$1" in\n'
            '  devices) printf "SER0001\\tfastboot\\n"; exit 0 ;;\n'
            '  getvar) case "$2" in\n'
            '      version-bootloader) v=0.4 ;; power-source) v=ac ;;\n'
            '      partition-type:rootfs) v=ext4 ;; max-download-size) v=0x70000000 ;;\n'
            '      *) v="" ;; esac\n'
            '    printf "%s: %s\\nFinished. total time: 0.0s\\n" "$2" "$v"; exit 0 ;;\n'
            '  oem) echo OKAY; exit 0 ;;\n'
            '  flash) sleep 2; echo "Sending \'rootfs\' (1 KB) OKAY [ 1.0s]";'
            ' echo "Writing \'rootfs\' OKAY [ 1.0s]"; echo "Finished."; exit 0 ;;\n'
            '  reboot) echo rebooting; echo Finished.; exit 0 ;;\n'
            '  *) echo unknown; exit 1 ;;\n'
            'esac\n')
        os.chmod(fb, 0o755)
        FAKE = "inmusic-unlock-magic-0123456789abcdef"
        driver = os.path.join(work, "driver.py")
        open(driver, "w").write(
            "import os, sys\n"
            "sys.path.insert(0, %r)\n" % os.path.dirname(os.path.dirname(os.path.abspath(__file__))) +
            "from hrpatch import app, recon\n"
            "recon.register_known_oem_unlock(__import__('hashlib').sha256(%r.encode()).hexdigest())\n" % FAKE +
            "recon._loaded_oem_unlock = %r\n" % FAKE +
            "lg = app.Logger(os.path.join(%r, 'drv.log'))\n" % work +
            "ui = app.UI(logger=lg)\n"
            "app._flash_with_timer(ui, %r, %r, %d, lg, flow='install')\n" % (img, sha, size) +
            "print('FLASH_OK', flush=True)\n"
            "lg.close()\n")
        env = dict(os.environ)
        env["PATH"] = fbdir + os.pathsep + env.get("PATH", "")
        env["FAKE_FB_LOG"] = fblog
        env["PYTHONUNBUFFERED"] = "1"
        def _make_ctty():
            os.setsid()
            import fcntl as _f, termios as _t
            _f.ioctl(0, _t.TIOCSCTTY, 0)
        mo, sl = pty.openpty()
        p = subprocess.Popen([sys.executable, driver], stdin=sl, stdout=sl, stderr=sl,
                             env=env, close_fds=True, preexec_fn=_make_ctty)
        os.close(sl)
        import threading as _th
        chunks = []
        def _drain():
            while True:
                try:
                    c = os.read(mo, 4096)
                except OSError:
                    break
                if not c:
                    break
                chunks.append(c)
        reader = _th.Thread(target=_drain, daemon=True); reader.start()
        try:
            p.wait(timeout=20)
        except Exception:
            p.kill()
        _time.sleep(0.2); os.close(mo); reader.join(timeout=2)
        text = b"".join(chunks).decode("utf-8", "replace")
        assert __import__("re").search(r"Installing \.\.\. \d:\d\d \(usually takes about a minute\)", text), text
        assert "This is normal" not in text, text
        assert "Installing ... done (" in text, ("the live line must become a done line", text)
        assert "Sending ... done" in text and "Writing ... done" in text, text
        assert "FLASH_OK" in text, text
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("OK app_flash_lines_pty: on a real pty the verb+timer updates "
          "in place and becomes '... done (M:SS)'; Sending/Writing kept")



# =========================================================================== v7.8.2
def test_app_requires_firmware_27():
    """The install flow's required first step, BEFORE anything is asked for or built: run HeadRush's
    own MX5 2.7 updater, then confirm it finished and the MX5 started normally. "no" stops with the
    get-it-working-first line; a bare Enter never counts as yes. Nothing tells the user to look up
    a firmware version (the MX5 does not visibly show one)."""
    from hrpatch import app
    QUESTION = "Did HeadRush's updater finish, and did your MX5 start normally afterwards?"
    saved = {k: getattr(app, k) for k in ("_ensure_tools", "_get_both_installers", "_build_or_reuse")}
    work = tempfile.mkdtemp(prefix="hr27-")
    old_stdin, old_stdout = sys.stdin, sys.stdout
    called = []
    try:
        app._ensure_tools = lambda ui: called.append("tools")
        app._get_both_installers = lambda ui: called.append("installers") or ("f", "m")
        app._build_or_reuse = lambda *a, **k: called.append("build") or ("i", "s", 1)

        # "no" -> stops before the updaters and the build, with the agreed wording
        sys.stdin = _FakeIn("\nno\n"); sys.stdout = buf = io.StringIO()
        rc = app.install(["--build-dir", work])
        sys.stdout = old_stdout
        out = buf.getvalue()
        assert rc == 1 and called == [], (rc, called)
        flat = " ".join(out.split())
        assert ("First, run HeadRush's own MX5 2.7 Firmware Updater on your MX5, even if you think it's "
                "already on 2.7. This puts your MX5 in the exact state MX5-flex was tested from. It keeps "
                "your rigs and settings.") in flat, out
        assert QUESTION in out, out
        assert "Get your MX5 working with HeadRush's own MX5 2.7 Firmware Updater first" in out, out
        assert "just pressing Enter won't do it" in out, "a bare Enter must re-ask, not confirm"
        assert out.index(QUESTION) < out.index("Get your MX5 working"), out
        assert out.index("First, run HeadRush's own") < out.index(QUESTION), "the step comes before its question"
        for gone in ("Global Settings", "Info)", "show 2.7", "check under"):
            assert gone not in out, f"the old 'look up the version' wording is gone: {gone!r}"
        assert "1 of 4" not in out, "nothing else may start after a no"

        # "yes" -> goes on to the updaters (then we stop it at the backup question with EOF)
        sys.stdin = _FakeIn("yes\n"); sys.stdout = buf = io.StringIO()
        rc = app.install(["--build-dir", work])
        sys.stdout = old_stdout
        out = buf.getvalue()
        assert called == ["tools", "installers"], called
        assert out.index(QUESTION) < out.index("1 of 4 - Your HeadRush updaters"), out
        # the same wording in the README and the install guide, and no "look up the version" anywhere
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for doc in ("README.md", os.path.join("docs", "INSTALL.md")):
            if not os.path.isfile(os.path.join(root, doc)):
                continue                                     # a copy of hrpatch/ and tests/ alone (tests/test_spaces.py)
            text = " ".join(open(os.path.join(root, doc), encoding="utf-8").read().split())
            assert "run HeadRush's own MX5 2.7 Firmware Updater on your MX5, even if you think it's already on 2.7" in text, doc
            assert QUESTION in text, doc
            assert "Global Settings \u2192 Info" not in text and "show 2.7" not in text and "shows 2.7" not in text, doc
        src = open(os.path.join(root, "hrpatch", "app.py"), encoding="utf-8").read()
        assert "FIRMWARE_27" not in src and "Global Settings" not in src, "the old wording is gone from the engine"
        print("OK app_requires_firmware_27: install starts with 'run HeadRush's own updater first' and its "
              "yes/no question; no stops before anything is built; Enter re-asks; yes continues; README "
              "and install guide say the same; nothing mentions looking up a version")
    finally:
        sys.stdin, sys.stdout = old_stdin, old_stdout
        for k, v in saved.items():
            setattr(app, k, v)
        shutil.rmtree(work, ignore_errors=True)


TESTS = [
    test_wizard_path_parsing,
    test_stage1_builder, test_stage1_flash_gate_compare, test_stage1_receipt,
    test_fdt_roundtrip, test_patch_recomputes_hash, test_az0x_parse_and_verify,
    test_installer_carve_prefers_az0x_over_boot_fit, test_installer_carve_skips_noninmusic_fdt,
    test_slim_trim_in_place_preserves_fidelity, test_slim_trim_rejects_oversize,
    test_slim_keeps_must_keep_content, test_stage1_logo_swap,
    test_backup_gadget_readonly_and_ready, test_backup_gadget_boot_luns,
    test_gadget_names_for_the_hardware_test,
    test_backup_gadget_boot_lun_drop,
    test_backup_gadget_refuses_without_emmc_or_udc,
    test_backup_gadget_assert_rejects_writable_lun,
    test_fastboot_guard_blocks_destructive, test_oem_unlock_from_installer,
    test_neutralize_controller_risks, test_hybrid_guards, test_stage0_builder,
    test_stage0b_app_enable_link_drop, test_stage0b_builder,
    test_stage0b_probe_cannot_block_disk,
    test_scripts_use_only_stock_commands,
    test_overlay_freshener_keeps_the_journal_across_an_image_change,
    test_usb_image_size_and_guard_verdict_by_free_space,
    test_az01_backup_data_unmounted, test_verify_image,
    test_flash_rootfs_rejects_junk, test_flash_rootfs_fake_fastboot,
    test_verify_damaged_images, test_verify_pair_and_boot_area,
    test_cli_v51_guards, test_flash_succeeded_unit, test_cli_stock_pin,
    test_flash_sidecar_content_gate, test_flash_backup_matches_stock,
    test_ensure_tools_path_finds_all_e2fsprogs,
    test_parsed_tools_run_in_the_c_locale,
    # v7.6 front-end
    test_release_notes_notice, test_identify_installer_cases, test_windows_updater_detection,
    test_app_ui_prompts, test_app_wait_for_mx5, test_app_flash_timer_once,
    test_app_install_restore_fake_fastboot, test_app_diagnose_report,
    test_app_ensure_tools, test_app_no_traceback_masked_log,
    # v7.7 front-end
    test_app_flash_wording_flash_sent, test_app_flash_normal_lines, test_app_flash_sigint_pty,
    test_app_get_both_installers_either_order, test_app_restore_checks_tools,
    test_app_build_or_reuse_abort_keeps_image, test_app_ensure_tools_runs_bash,
    test_app_wait_for_mx5_multi_once, test_ui_status_clear, test_require_logo_and_notice_refuses,
    test_app_diagnose_timed_out, test_app_diagnose_build_before_update_mode,
    test_sounds_backup_find_and_plan, test_sounds_backup_success_readonly,
    test_sounds_backup_existing_folder_and_low_space, test_sounds_backup_failed_copy,
    test_sounds_backup_manual_fallback,
    # v7.8 fixes
    test_sounds_backup_unreadable_folder_retry, test_sounds_backup_eject_and_sync,
    test_app_second_file_problem_message, test_app_unexpected_after_flash,
    test_app_flash_lines_pty,
    # v7.8.2
    test_app_requires_firmware_27,
]

def test_image_walks_agree_without_a_host_tree():
    """The gate compares two images file by file. On Windows that walk must never recreate the
    image's tree on the computer: Windows cannot hold a name with a backslash or : * ? " < > |,
    folds upper and lower case, and has no ext4 links, so files would silently drop out of BOTH
    sides. The Windows walk (backup._walk_ext4_flat) reads everything through debugfs instead. It
    must give exactly the same answer as the original per-file walk, and on macOS/Linux as the
    fast walk too, for an image full of names Windows cannot hold."""
    for t in ("mke2fs", "debugfs", "e2fsck"):
        if not shutil.which(t):
            print(f"SKIP image_walks_agree_without_a_host_tree: {t} not found"); return
    from hrpatch import backup as BK, hostos
    work = tempfile.mkdtemp(prefix="hrwalk test ")
    saved_env = os.environ.get("HRFLEX_WALK")
    saved_win = hostos.IS_WINDOWS
    try:
        img = os.path.join(work, "w.img"); _mk_small_ext4(img, blocks="4096")
        src = os.path.join(work, "data.bin"); open(src, "wb").write(os.urandom(5000))
        empty = os.path.join(work, "empty.bin"); open(empty, "wb").close()
        unit = "/etc/systemd/system/media-az01\\x2dinternal.mount"
        long_target = "/" + "/".join(["very-long-directory-name"] * 4) + "/target"     # > 60 bytes: a "slow" link
        script = ["mkdir /etc", "mkdir /etc/systemd", "mkdir /etc/systemd/system",
                  'mkdir "/etc/systemd/system/local-fs.target.wants"', f'mkdir "{unit}.d"',
                  f'write {_dq(src)} "{unit}"', f'write {_dq(src)} "{unit}.d/10-x.conf"',
                  f'symlink "/etc/systemd/system/local-fs.target.wants/media-az01\\x2dinternal.mount" "../media-az01\\x2dinternal.mount"',
                  "mkdir /odd"]
        for name in ("a:b", "star*", "what?", "lt<gt>", "pipe|", "README", "Readme", "readme",
                     "with space", "trailing.", "CON", "it's"):
            script.append(f'write {_dq(src)} "/odd/{name}"')
        script += [f'write {_dq(empty)} "/odd/empty"', 'sif "/odd/README" mode 0104755', 'sif "/odd/Readme" uid 7',
                   'sif "/odd/readme" gid 9', f'symlink "/odd/slow link" "{long_target}"',
                   'symlink "/odd/fast" "README"',
                   'ea_set "/odd/README" security.capability 010000020000000000000000000000000000000000000000']
        p = _dbgw(img, "\n".join(script) + "\nquit\n")
        bad = [l for l in (p.stdout + p.stderr).splitlines() if any(m in l for m in _slim._DBG_ERR_MARKERS)]
        assert not bad, bad
        subprocess_out = __import__("subprocess").run(["e2fsck", "-fy", img], capture_output=True, text=True)
        assert subprocess_out.returncode in (0, 1), subprocess_out.stdout

        before = set(os.listdir(tempfile.gettempdir()))
        flat = BK._walk_ext4_flat(img)
        slow = BK._walk_ext4_slow(img)
        assert flat == slow, sorted(k for k in set(flat) | set(slow) if flat.get(k) != slow.get(k))
        assert len(flat) >= 24 and flat[unit]["type"] == "file" and flat[unit + ".d/10-x.conf"]["type"] == "file"
        assert flat["/etc/systemd/system/local-fs.target.wants/media-az01\\x2dinternal.mount"]["target"] \
            == "../media-az01\\x2dinternal.mount"
        assert flat["/odd/slow link"]["target"] == "slow:" + long_target and flat["/odd/fast"]["target"] == "README"
        assert len({flat["/odd/" + n]["sha256"] for n in ("README", "Readme", "readme", "a:b", "what?")}) == 1
        assert flat["/odd/empty"]["sha256"] == hashlib.sha256(b"").hexdigest()
        assert flat["/odd/README"]["mode"] == 0o104755 and flat["/odd/Readme"]["uid"] == 7 and flat["/odd/readme"]["gid"] == 9
        assert flat["/odd/README"]["xattr"] and not flat["/odd/Readme"]["xattr"]
        if os.name != "nt":
            # where the fast walk is used, it still gives the same answer
            assert BK._walk_ext4_fast(img) == flat
        # which walk the build uses: flat on Windows, always; the fast one elsewhere, as before
        calls = []
        real = (BK._walk_ext4_fast, BK._walk_ext4_flat, BK._walk_ext4_slow)
        BK._walk_ext4_fast = lambda i: calls.append("fast") or {}
        BK._walk_ext4_flat = lambda i: calls.append("flat") or {}
        BK._walk_ext4_slow = lambda i: calls.append("slow") or {}
        try:
            os.environ.pop("HRFLEX_WALK", None)
            hostos.IS_WINDOWS = True;  BK._walk_ext4(img)
            hostos.IS_WINDOWS = False; BK._walk_ext4(img)
            os.environ["HRFLEX_WALK"] = "flat"; BK._walk_ext4(img)
            os.environ["HRFLEX_WALK"] = "slow"; BK._walk_ext4(img)
        finally:
            BK._walk_ext4_fast, BK._walk_ext4_flat, BK._walk_ext4_slow = real
        assert calls == ["flat", "fast", "flat", "slow"], calls
        left = set(os.listdir(tempfile.gettempdir())) - before
        assert not [n for n in left if n.startswith(("hrwalk-", "hrdbg-"))], left
    finally:
        hostos.IS_WINDOWS = saved_win
        if saved_env is None: os.environ.pop("HRFLEX_WALK", None)
        else: os.environ["HRFLEX_WALK"] = saved_env
        shutil.rmtree(work, ignore_errors=True)
    print("OK image_walks_agree_without_a_host_tree: the Windows walk equals the per-file walk (and the fast "
          "walk where that is used) on an image with backslash names, : * ? < > |, names differing only "
          "in case, fast and slow links, an empty file and xattrs; Windows always uses it")


def test_debugfs_never_reads_a_script_from_stdin():
    """A Cygwin debugfs started by the Windows app has no /dev/stdin, so a script fed that way does
    nothing at all. Every script must go through slim.debugfs_script (a script FILE), and the
    image's tree is only ever copied to this computer by the fast walk, which Windows never uses."""
    import glob, re
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hrpatch")
    for f in sorted(glob.glob(os.path.join(root, "*.py"))):
        src = _builtin_open(f, encoding="utf-8").read()
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
        name = os.path.basename(f)
        assert not re.search(r'["\']/dev/stdin["\']', code), f"{name} passes /dev/stdin to a tool"
        assert not re.search(r'subprocess\.\w+\(\s*\[\s*["\'](debugfs|e2fsck|resize2fs|dumpe2fs|tune2fs|mke2fs)["\'][^\n]*\n?[^\n]*input=', code), \
            f"{name} feeds an e2fsprogs tool through stdin"
        assert '"-d"' not in code or name == "cli.py", f"{name}: the build must not use mke2fs -d"
        if name != "backup.py":
            assert "rdump" not in code.replace("`rdump`", "").replace("debugfs rdump", ""), f"{name} uses rdump"
    bk = _builtin_open(os.path.join(root, "backup.py"), encoding="utf-8").read()
    assert bk.count('f"rdump / ') == 1 and "def _walk_ext4_fast" in bk, "rdump belongs to the fast walk only"
    # and the helper really runs a script, in order, with a space in the image's folder
    for t in ("mke2fs", "debugfs"):
        if not shutil.which(t):
            print(f"SKIP debugfs_never_reads_a_script_from_stdin: {t} not found"); return
    work = tempfile.mkdtemp(prefix="hr script file ")
    try:
        img = os.path.join(work, "s.img"); _mk_small_ext4(img)
        f = os.path.join(work, "x y.bin"); open(f, "wb").write(b"hello")
        p = _slim.debugfs_script(img, f'mkdir /a\nwrite {_dq(f)} "/a/x y"\nquit\n', write=True)
        assert "debugfs: mkdir /a" in p.stdout, p.stdout
        out = _slim.debugfs_script(img, 'cat "/a/x y"\nquit\n').stdout
        assert "hello" in out, out
        try:
            _slim._run_debugfs_script(img, ['rm "/no/such/file"'])
            raise AssertionError("an error line must still fail closed")
        except RuntimeError:
            pass
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("OK debugfs_never_reads_a_script_from_stdin: no /dev/stdin, no stdin-fed e2fsprogs tool, no mke2fs -d "
          "and no rdump outside the fast walk in the engine; scripts run from a file and errors still fail closed")


# Windows: no /dev/stdin, and the image's tree never goes onto the computer's disk
TESTS += [test_image_walks_agree_without_a_host_tree, test_debugfs_never_reads_a_script_from_stdin]


# ---------------------------------------------------------------------------- paths inside the image
def _looks_like_image_path(p):
    """True for a path from INSIDE the image that os.path must never be given: it starts at the
    image's root ("/") and has a backslash in a name. A path on a Windows computer also has
    backslashes, but it starts with a drive letter ("C:\\Users\\...") or "\\\\server", never with one
    "/"; and a path on a Mac or Linux computer starts with "/" but has no backslash."""
    return isinstance(p, str) and p.startswith("/") and not p.startswith("//") and "\\" in p


class _WindowsPathRules:
    """While this is open, os.path.basename / dirname / split follow Windows rules, where a
    backslash is a separator too, and every path from inside the image that they are handed is
    recorded in .seen. On a Mac or Linux computer the three are swapped for versions that split at
    a backslash as well (paths on such a computer hold none, so nothing else changes). On Windows
    they already work that way, so there they are only watched. hrpatch.ipath is not affected
    (that is the point)."""
    def __enter__(self):
        import hrpatch.ipath                                 # bound to posixpath before the switch
        self.saved = (os.path.basename, os.path.dirname, os.path.split)
        real_base, real_dir, real_split = self.saved
        self.seen = seen = []                                # image paths os.path was given
        simulate = os.name != "nt"
        def note(p):
            if _looks_like_image_path(p):
                seen.append(p)
        def wsplit(p):
            note(p)
            if not simulate or not isinstance(p, str):
                return real_split(p)
            m = max(p.rfind("/"), p.rfind("\\"))
            head, tail = p[:m + 1], p[m + 1:]
            return (head.rstrip("/\\") or head), tail
        def wbase(p):
            note(p)
            return wsplit(p)[1] if simulate and isinstance(p, str) else real_base(p)
        def wdir(p):
            note(p)
            return wsplit(p)[0] if simulate and isinstance(p, str) else real_dir(p)
        os.path.split, os.path.basename, os.path.dirname = wsplit, wbase, wdir
        return self
    def __exit__(self, *exc):
        os.path.basename, os.path.dirname, os.path.split = self.saved


def test_image_paths_use_posix_rules_on_every_platform():
    """A path inside the image is a Linux path on every computer: a backslash is part of the name
    (systemd's "media-az01\x2dinternal.mount"), never a separator. Checked three ways: the helper
    itself; the builders and gates run again under Windows path rules (this is what failed on
    Windows, and it fails the same way on a Mac or Linux if an os.path call comes back); and a
    whole build plus flash gate under those rules."""
    for t in ("mke2fs", "debugfs", "e2fsck", "tune2fs", "resize2fs"):
        if not shutil.which(t):
            print(f"SKIP image_paths_use_posix_rules_on_every_platform: {t} not found"); return
    from hrpatch import ipath, build as B, stage1 as S1, recon, backup as BK
    unit = "/etc/systemd/system/media-az01\\x2dinternal.mount"
    assert ipath.basename(unit) == "media-az01\\x2dinternal.mount"
    assert ipath.dirname(unit) == "/etc/systemd/system"
    assert ipath.split(unit) == ("/etc/systemd/system", "media-az01\\x2dinternal.mount")
    assert ipath.dirname("/boot") == "/" and ipath.basename("C:\\x") == "C:\\x"
    assert ipath.join("/etc", "a\\b") == "/etc/a\\b" and ipath.splitext("/a\\b.mount") == ("/a\\b", ".mount")
    assert ipath.dirname(f"/etc/systemd/system/{ipath.basename(unit)}.d/10-az01-hybrid.conf") == \
        "/etc/systemd/system/media-az01\\x2dinternal.mount.d"
    with _WindowsPathRules() as rules:
        assert os.path.basename(unit) == "x2dinternal.mount"          # the Windows answer, here
        assert ipath.basename(unit) == "media-az01\\x2dinternal.mount"
        assert set(rules.seen) == {unit}, rules.seen                   # ...and the watcher saw it
        # the watcher tells the two kinds of path apart, whatever computer this is
        for host in ("C:\\Users\\RUNNER~1\\AppData\\Local\\Temp\\hroem-h9mw2cp1", "C:\\Temp\\hrs1gate-lzqrmemb\\fx",
                     "\\\\server\\share\\build", "D:/work\\x", "/tmp/hrs1gate-abc/fx", "/Users/Some One/build", "rel\\x", ""):
            assert not _looks_like_image_path(host), host
        for inside in (unit, "/usr/lib/systemd/system/system-systemd\\x2dcryptsetup.slice", "/a\\b"):
            assert _looks_like_image_path(inside), inside
        del rules.seen[:]
        # the builders and gates that name the data unit (the fixtures carry the real unit names)
        reruns = [test_stage0_builder, test_stage0b_builder, test_hybrid_guards, test_stage1_builder]
        buf, out = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            for t in reruns:
                t()
        finally:
            sys.stdout = out
        assert "SKIP" not in buf.getvalue(), buf.getvalue()
        # a whole build and the flash gate (which builds its own reference with the same code)
        work = tempfile.mkdtemp(prefix="hrtest-ipath-")
        saved = (S1.KNOWN_FLEX_ROOTFS_SHA256, set(recon.KNOWN_STOCK_ROOTFS_SHA256), set(recon._ACCEPTED_OEM_UNLOCK_SHA256))
        try:
            flex, flex_sha, mx5, mx5_sha = _synthetic_installer_pair(work)
            S1.KNOWN_FLEX_ROOTFS_SHA256 = flex_sha
            recon.register_known_stock_rootfs(mx5_sha)
            out_base = os.path.join(work, "live.img")
            B.build_one(flex, mx5, out_base, "live")
            img = out_base + ".rootfs.img"
            B.assert_stage1_matches_reference(img, flex, mx5, "live", swap_logo=True)
            tree = BK._walk_ext4(img)
            names = [p for p in tree if "\\" in p]
            assert names, "the made-up image should carry systemd's backslash unit names"
            for p in names:                                  # each one in the folder it belongs to
                assert ipath.dirname(p) in tree, p
            dropins = [p for p in tree if p.endswith(".d/10-az01-hybrid.conf")]
            assert any("\\x2d" in p for p in dropins), ("the data unit's drop-in folder keeps the unit's full name", dropins)
            assert not [p for p in tree if p.startswith("/etc/systemd/system/x2d")], "no unit cut at its backslash"
        finally:
            S1.KNOWN_FLEX_ROOTFS_SHA256 = saved[0]
            recon.KNOWN_STOCK_ROOTFS_SHA256.clear(); recon.KNOWN_STOCK_ROOTFS_SHA256.update(saved[1])
            recon._ACCEPTED_OEM_UNLOCK_SHA256.clear(); recon._ACCEPTED_OEM_UNLOCK_SHA256.update(saved[2])
            shutil.rmtree(work, ignore_errors=True)
        assert not rules.seen, ("os.path was given a path from inside the image", sorted(set(rules.seen))[:5])
    print("OK image_paths_use_posix_rules_on_every_platform: hrpatch.ipath keeps a backslash in the name; the "
          f"{len(reruns)} builder and gate tests and a whole build with its flash gate pass under Windows path "
          "rules, and os.path never saw a name from inside the image")


# os.path calls in the engine that take a path on THIS computer. Anything not listed fails
# test_engine_never_uses_os_path_for_image_paths until someone decides which kind of path it is:
# a path inside the image uses hrpatch.ipath; a path on this computer is added here.
_HOST_PATH_CALLS = {
    "app.py": ["os.path.dirname(os.path.dirname(os.path.abspath(__file__)))", "os.path.dirname(os.path.abspath(__file__))",
               "os.path.dirname(path)",                                        # the log file's folder
               "os.path.dirname(os.path.abspath(p))"],                         # is a tool in the app's tools folder?
    "backup.py": ["os.path.dirname(__file__)"],
    "dualboot.py": ["os.path.dirname(__file__)"],                              # the assets folder on this computer
    "cli.py": ["os.path.basename(path)"],                                      # the updater file the user named
    "diagnose.py": ["os.path.dirname(p)",                                      # walking up /sys on this computer
                    "os.path.dirname(os.path.dirname(os.path.abspath(__file__)))",
                    "os.path.dirname(os.path.abspath(__file__))"],             # where this program is, to start it again
    "hostos.py": ["os.path.basename(path.rstrip('/\\\\'))"],                   # a dropped folder's name
    "installer.py": ["os.path.basename(p)", "os.path.dirname(dst)", "os.path.basename(path)"],   # unpacked updater files
    "receipt.py": ["os.path.dirname(os.path.abspath(__file__))"],
    "sounds_backup.py": ["os.path.dirname(dst_file)"],                         # the user's backup folder
    "stage0.py": ["os.path.dirname(__file__)"],
    "stage1.py": ["os.path.dirname(__file__)", "os.path.basename(src)"],       # the logo PNG on this computer
    "tmpdirs.py": ["os.path.dirname(path)"],
    "wizard.py": ["os.path.dirname(os.path.abspath(mx5))"],
}

def test_engine_never_uses_os_path_for_image_paths():
    """Static check, so the Windows bug cannot come back: in hrpatch/, os.path.basename / dirname /
    split / splitext / normpath may only be called on a path on this computer (each such call is
    listed above). No os.path.join or os.sep on something that starts like an image path, and no
    ntpath or pathlib in the modules that edit the image."""
    import ast, glob
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hrpatch")
    IMAGE_MODULES = {"hybrid.py", "neutralize.py", "stage0.py", "stage1.py", "slim.py", "build.py", "backup.py"}
    problems, found = [], {}
    for f in sorted(glob.glob(os.path.join(root, "*.py"))):
        name = os.path.basename(f)
        tree = ast.parse(open(f, encoding="utf-8").read())
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Attribute) \
                    and n.func.value.attr == "path" and ast.unparse(n.func.value).split(".")[0] in ("os", "_os"):
                call = ast.unparse(n)
                if n.func.attr in ("basename", "dirname", "split", "splitext", "normpath"):
                    found.setdefault(name, set()).add(call.replace("_os.", "os."))
                    if call.replace("_os.", "os.") not in _HOST_PATH_CALLS.get(name, []):
                        problems.append(f"{name}:{n.lineno}: {call}  (inside the image? use ipath; on this computer? list it)")
                if n.func.attr == "join" and n.args and isinstance(n.args[0], ast.Constant) \
                        and isinstance(n.args[0].value, str) and n.args[0].value.startswith("/") and name in IMAGE_MODULES:
                    problems.append(f"{name}:{n.lineno}: {call}  (an image path joined with os.path)")
            if name in IMAGE_MODULES:
                if isinstance(n, ast.Attribute) and n.attr in ("sep", "altsep") and ast.unparse(n.value) in ("os", "os.path"):
                    problems.append(f"{name}:{n.lineno}: {ast.unparse(n)} in a module that edits the image")
                if isinstance(n, (ast.Import, ast.ImportFrom)):
                    mods = [a.name for a in n.names] + [getattr(n, "module", None) or ""]
                    if any(m in ("ntpath", "pathlib") for m in mods):
                        problems.append(f"{name}:{n.lineno}: imports {mods} in a module that edits the image")
    assert not problems, "\n" + "\n".join(problems)
    stale = [f"{k}: {c}" for k, calls in _HOST_PATH_CALLS.items() for c in calls if c not in found.get(k, set())]
    assert not stale, ("listed host-path calls that are no longer in the engine", stale)
    # the check itself catches the bug: the old line is refused
    old = ast.parse("def f(unit):\n    return os.path.basename(unit)\n")
    call = next(ast.unparse(n) for n in ast.walk(old) if isinstance(n, ast.Call))
    assert call not in _HOST_PATH_CALLS.get("hybrid.py", []) and call not in _HOST_PATH_CALLS.get("neutralize.py", [])
    uses = sum(open(f, encoding="utf-8").read().count("ipath.") for f in glob.glob(os.path.join(root, "*.py")))
    assert uses >= 40, uses
    print(f"OK engine_never_uses_os_path_for_image_paths: {sum(len(v) for v in found.values())} os.path name calls in "
          f"the engine, each a listed path on this computer; {uses} image-path calls go through hrpatch.ipath")


TESTS += [test_image_paths_use_posix_rules_on_every_platform, test_engine_never_uses_os_path_for_image_paths]


# ---------------------------------------------------------------------------- Windows
# The ONLY tests Windows may leave out, each with its reason. On Windows the terminal tool does not
# exist: the desktop app is the only way in, and it talks to the MX5 through libusb. So everything
# the app uses (builds, gates, debugfs quoting, the updaters, the flows) runs there, and only what
# belongs to a terminal, to a POSIX shell or to the terminal tool's fastboot program is left out.
# Anything else that skips on Windows is a failure, exactly like any skip on macOS and Linux.
_TERMINAL = "terminal only: "
_PEDAL_SH = ("runs the MX5's own shell script on this computer; that script only ever runs on the "
             "pedal, and the macOS and Linux jobs test it")
_FB_PROGRAM = ("drives a stand-in for Google's fastboot program (a shell script), which only the terminal "
               "tool uses; the app's libusb route is tested with a simulated MX5 in tests/test_desktop.py")
_POSIX_MODE = "needs POSIX file permissions to make a file or folder unreadable"
WINDOWS_SKIPS = {
    "test_wizard_path_parsing":          _TERMINAL + "paths dragged into a terminal (backslash-escaped spaces)",
    "test_app_ui_prompts":               _TERMINAL + "typed prompts on a terminal (termios)",
    "test_app_flash_sigint_pty":         _TERMINAL + "Ctrl-C (SIGINT) on a pseudo-terminal",
    "test_app_flash_lines_pty":          _TERMINAL + "live line drawing on a pseudo-terminal",
    "test_app_ensure_tools":             _TERMINAL + "the offer to run setup.sh",
    "test_app_ensure_tools_runs_bash":   _TERMINAL + "running setup.sh with bash",
    "test_ensure_tools_path_finds_all_e2fsprogs": _TERMINAL + "finding Homebrew's e2fsprogs (shell stand-ins)",
    "test_flash_rootfs_fake_fastboot":        _FB_PROGRAM,
    "test_app_install_restore_fake_fastboot": _FB_PROGRAM,
    "test_app_flash_normal_lines":            _FB_PROGRAM,
    "test_backup_gadget_readonly_and_ready":          _PEDAL_SH,
    "test_backup_gadget_boot_luns":                   _PEDAL_SH,
    "test_backup_gadget_boot_lun_drop":               _PEDAL_SH,
    "test_backup_gadget_refuses_without_emmc_or_udc": _PEDAL_SH,
    "test_backup_gadget_assert_rejects_writable_lun": _PEDAL_SH,
    "test_az01_backup_data_unmounted":                _PEDAL_SH,
    "test_stage0b_probe_cannot_block_disk":           _PEDAL_SH,
    "test_overlay_freshener_keeps_the_journal_across_an_image_change": _PEDAL_SH,
    "test_gadget_names_for_the_hardware_test":        _PEDAL_SH,
    "test_usb_image_size_and_guard_verdict_by_free_space": _PEDAL_SH,
    "test_sounds_backup_failed_copy":             _POSIX_MODE,
    "test_sounds_backup_unreadable_folder_retry": _POSIX_MODE,
}
_unknown = sorted(set(WINDOWS_SKIPS) - {t.__name__ for t in TESTS})
assert not _unknown, f"WINDOWS_SKIPS names tests that do not exist: {_unknown}"


def skips_here(platform=None):
    """{test name: reason} for the tests this platform may leave out. Empty except on Windows."""
    return dict(WINDOWS_SKIPS) if (platform or os.name) == "nt" else {}


def run_all(tests, allowed=None):
    """Run every test (one failure does not hide the next) and return (passed, named_skips,
    other_skips, failed) as lists of names. `allowed` is skips_here(): those tests are not run."""
    import io, traceback
    allowed = skips_here() if allowed is None else allowed
    passed, named, other, failed = [], [], [], []
    for t in tests:
        name = t.__name__
        if name in allowed:
            print(f"SKIP (Windows) {name}: {allowed[name]}")
            named.append(name); continue
        buf = io.StringIO()
        _stdout, _stdin = sys.stdout, sys.stdin
        sys.stdout = buf
        try:
            t()
            err = None
        except BaseException as e:                       # noqa: BLE001 - report it and go on
            if isinstance(e, KeyboardInterrupt):
                raise
            err = "".join(traceback.format_exception(type(e), e, e.__traceback__))
        finally:
            sys.stdout, sys.stdin = _stdout, _stdin
        out = buf.getvalue().strip()
        if out:
            print(out)
        if err is not None:
            print(f"FAIL {name}\n{err.rstrip()}")
            failed.append(name)
        elif "SKIP" in out:
            other.append(name)
        else:
            passed.append(name)
    return passed, named, other, failed


if __name__ == "__main__":
    passed, named, other, failed = run_all(TESTS)
    print("-" * 60)
    if named:
        print(f"{len(named)} left out on Windows by name (see WINDOWS_SKIPS): " + ", ".join(named))
    if failed:
        print(f"{len(failed)} FAILED: " + ", ".join(failed))
    if other:
        print(f"{len(other)} SKIPPED (install e2fsprogs / sha256sum to run them) "
              f"— NOT a full pass: " + ", ".join(other))
    if failed or other:
        print(f"{len(passed)} passed — NOT a full pass")
        raise SystemExit(1)   # a SKIP is not a pass: CI must have the tools (M4)
    print(f"ALL {len(passed)} TESTS PASSED" + (f" ({len(named)} named Windows skips)" if named else ""))
