"""
Self-contained tests — no external firmware, no network, no root required.

Everything the FDT/AZ0x/installer tests need is synthesized in memory, so this
runs on a clean checkout on any machine (including a non-root macOS user). The
slim ownership-restore test needs e2fsprogs (mke2fs/debugfs/e2fsck); when those
aren't on PATH it SKIPS rather than fails, so `python3 tests/test_roundtrip.py`
is always green on a bare box and fully exercised where the tools exist.

Run:  python3 tests/test_roundtrip.py
"""
import sys, os, hashlib, lzma, struct, shutil, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from hrpatch import containers as C, installer as I

def _xz(b): return lzma.compress(b, preset=1)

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
        subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                        "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                        "-L","root","-d",tree,src,"16384"], check=True,
                       capture_output=True, text=True)
        # stamp setuid + a non-root gid; add a hardlink; add a capability xattr.
        script = "\n".join([
            'sif "/usr/bin/busybox" mode 0104755',
            'sif "/keep/data" uid 0',
            'sif "/keep/data" gid 101',
            'ln "/keep/data" "/usr/bin/sh"',
            'ea_set "/keep/data" security.capability '
            '010000020000000000000000000000000000000000000000',
            'quit', ''])
        subprocess.run(["debugfs","-w","-f","/dev/stdin",src], input=script,
                       capture_output=True, text=True)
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
        subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                        "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                        "-d",tree,src,"8192"], check=True, capture_output=True, text=True)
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
        subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                        "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                        "-d",tree,src,"16384"], check=True, capture_output=True, text=True)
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
        subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                        "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                        "-d",tree,src,"8192"], check=True, capture_output=True, text=True)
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
    cfg = tempfile.mkdtemp(prefix="cfg-")
    env = dict(os.environ, AZ01_TEST="1", AZ01_CONFIGFS=cfg, AZ01_SYSBLOCK=sysblock,
               AZ01_UDC_DIR=udc_dir, AZ01_DEV="/dev")
    harness = f'{extra_setup}\n. "{_SCRIPT}"\n'   # extra_setup can tweak env before sourcing
    out = subprocess.run(["sh", "-c", harness], capture_output=True, text=True, env=env).stdout
    tok = next((l[len("RESULT="):] for l in out.splitlines() if l.startswith("RESULT=")), "(none)")
    return tok, cfg

def _fake_sysblock(with_emmc=True, with_boot=False):
    d = tempfile.mkdtemp(prefix="sysblk-")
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
    d = tempfile.mkdtemp(prefix="udc-")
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
    cfg = tempfile.mkdtemp(prefix="cfg-")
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
        os.symlink("../az01-reset-bootcount.service",
                   os.path.join(tree, "etc/systemd/system/multi-user.target.wants/az01-reset-bootcount.service"))
        open(os.path.join(tree, "etc/systemd/system/touch-fw-update.service"), "wb").write(b"[Unit]\n")
        os.symlink("../touch-fw-update.service",
                   os.path.join(tree, "etc/systemd/system/multi-user.target.wants/touch-fw-update.service"))
        qml = os.path.join(tree, "usr/Evil/Assignments/HG04_Control_Surface_MIDI_1_Device.qml")
        open(qml, "wb").write(b'x\nMidi.sendSysEx("F0 00 01 05 00 1A 72 00 00 F7")\ny\n')
        open(os.path.join(tree, "usr/Evil/Firmware/firmware.json"), "wb").write(b'{"version":"10.065"}')
        src = os.path.join(work, "src.img")
        subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                        "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                        "-d",tree,src,"16384"], check=True, capture_output=True, text=True)

        # 1. with a rogue *.rbin present, the build must refuse
        from hrpatch import slim as _slim
        bad = src + ".bad"; shutil.copyfile(src, bad)
        tf = os.path.join(work, "x.rbin"); open(tf, "wb").write(b"!Rbn\x00")
        subprocess.run(["debugfs","-w","-f","/dev/stdin",bad],
                       input=f'write {tf} /usr/Evil/Firmware/UpdateImage.rbin\nquit\n',
                       text=True, capture_output=True)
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
        subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                        "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                        "-d",tree2,src2,"2048"], check=True, capture_output=True, text=True)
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
    subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                    "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                    "-d",src_tree,path,blocks], check=True, capture_output=True, text=True)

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
    open(os.path.join(tree, sd, data_unit_name), "w").write(
        f"[Unit]\nDescription=Mount {data_mp}\nDefaultDependencies=no\n"
        "Requires=az01-internal-mkfs.service\nRequiresMountsFor=/media\n"
        "Conflicts=umount.target\nAfter=az01-internal-mkfs.service\n"
        "Before=local-fs.target umount.target\n\n"
        f"[Mount]\nWhat=PARTUUID={DATA_PARTUUID}\nWhere={data_mp}\n\n"
        "[Install]\nWantedBy=local-fs.target\n")
    os.symlink(f"../{data_unit_name}",
               os.path.join(tree, sd, "local-fs.target.wants", data_unit_name))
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
        open(os.path.join(tree, sd, extra_bind), "w").write(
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
    open(os.path.join(tree, "data/Evil/evil.db"), "wb").write(b"db")
    return tree, DMP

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
        subprocess.run(["debugfs","-w","-f","/dev/stdin",ext],
                       input='mkdir /boot/extlinux\nwrite /dev/null /boot/extlinux/extlinux.conf\nquit\n',
                       capture_output=True, text=True)
        try:
            hybrid.assert_hybrid_boot_layout(ext)
        except RuntimeError as e:
            assert "extlinux" in str(e), e
        else:
            raise AssertionError("an extlinux.conf in /boot was not caught")

        # a loose zImage in / -> refused
        loose = os.path.join(work, "loose.img"); shutil.copyfile(good, loose)
        tf = os.path.join(work, "z"); open(tf, "wb").write(b"K")
        subprocess.run(["debugfs","-w","-f","/dev/stdin",loose],
                       input=f'write {tf} /zImage\nquit\n', capture_output=True, text=True)
        try:
            hybrid.assert_hybrid_boot_layout(loose)
        except RuntimeError as e:
            assert "/" in str(e) and "zImage" in str(e), e
        else:
            raise AssertionError("a loose /zImage was not caught")

        # missing /boot/zImage -> refused
        nokern = os.path.join(work, "nokern.img"); shutil.copyfile(good, nokern)
        subprocess.run(["debugfs","-w","-f","/dev/stdin",nokern],
                       input='rm /boot/zImage\nquit\n', capture_output=True, text=True)
        subprocess.run(["e2fsck","-fy",nokern], capture_output=True, text=True)
        try:
            hybrid.assert_hybrid_boot_layout(nokern)
        except RuntimeError as e:
            assert "missing" in str(e), e
        else:
            raise AssertionError("a missing /boot/zImage was not caught")

        # missing /boot/boot.scr.uimg -> refused (the author pre-Stage-1 review, 2026-12-19)
        noscr = os.path.join(work, "noscr.img"); shutil.copyfile(good, noscr)
        subprocess.run(["debugfs","-w","-f","/dev/stdin",noscr],
                       input='rm /boot/boot.scr.uimg\nquit\n', capture_output=True, text=True)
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
        subprocess.run(["debugfs","-w","-f","/dev/stdin",tam],
                       input=f'write {tf} /usr/bin/implant\nquit\n', capture_output=True, text=True)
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
        subprocess.run(["debugfs","-w","-f","/dev/stdin",dep],
                       input=f'write {tf2} /etc/systemd/system/sneaky.service\nquit\n',
                       capture_output=True, text=True)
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
        subprocess.run(["debugfs","-w","-f","/dev/stdin",img], input=(
            'symlink /etc/systemd/system/multi-user.target.wants/evil.service '
            '/lib/systemd/system/evil.service\n'
            'symlink /lib/systemd/system/multi-user.target.wants/evil.service '
            '/lib/systemd/system/evil.service\n'
            'symlink /etc/systemd/system/evil.service /lib/systemd/system/evil.service\n'
            'quit\n'), capture_output=True, text=True)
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
        subprocess.run(["debugfs","-w","-f","/dev/stdin",tam],
                       input=f'rm {ko}\nwrite {short} {ko}\nquit\n', capture_output=True, text=True)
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
        subprocess.run(["debugfs","-w","-f","/dev/stdin",hg12],
                       input=f'write {dtf} {S0.FLEX_HG12_DTB}\nquit\n', capture_output=True, text=True)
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
                os.symlink("busybox", os.path.join(tree, d, a))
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
    d = tempfile.mkdtemp(prefix="fb-")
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
            script.append(f'write {os.path.join(BK.ASSETS, asset)} {dst}')
        lrel, ltar = BK.ADDED_SYMLINK
        script += [f'symlink {lrel} {ltar}', "quit", ""]
        subprocess.run(["debugfs","-w","-f","/dev/stdin",bimg], input="\n".join(script),
                       capture_output=True, text=True)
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
            script2.append(f'write {os.path.join(BK.ASSETS, asset)} {dst}')
        script2 += [f'symlink {lrel} ../evil.service', "quit", ""]   # wrong target
        subprocess.run(["debugfs","-w","-f","/dev/stdin",redir], input="\n".join(script2),
                       capture_output=True, text=True)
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
            os.symlink("busybox", os.path.join(tree, _d, _a))
        except FileExistsError:
            pass
    open(os.path.join(tree, "usr/bin/systemctl"), "wb").write(b"\x7fELF systemd\n")
    # the real MX5 rootfs carries the HG04 device tree in /boot (Stage 0b keeps it)
    open(os.path.join(tree, "boot/rk3288-az05-hg04.dtb"), "wb").write(b"HG04DTB" * 100)
    if with_mounts:
        # the REAL MX5 unit set verbatim (no Type=, the \x2d data-unit name,
        # overlayfs.conf, overlayfs-setup with RequiresMountsFor=/tmp <data>)
        _write_real_data_units(tree, "/media/az01-internal", "media-az01\\x2dinternal.mount")
    ext4 = os.path.join(work, "stock-rootfs" + ("-m" if with_mounts else "") + ".img")
    subprocess.run(["mke2fs","-q","-F","-t","ext4","-b","1024","-I","128",
                    "-O","^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                    "-L","root","-d",tree,ext4,ext4_blocks], check=True, capture_output=True, text=True)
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
        subprocess.run(["debugfs","-w","-f","/dev/stdin",tampered],
                       input=f'write {tf} /usr/bin/implant\nquit\n', capture_output=True, text=True)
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
        subprocess.run(["debugfs","-w","-f","/dev/stdin",capimg],
                       input=('ea_set "/usr/bin/az01" security.capability '
                              '010000020000000000000000000000000000000000000000\nquit\n'),
                       capture_output=True, text=True)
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
    cfg = tempfile.mkdtemp(prefix="cfg-")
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
    os.symlink("../evil.service",
               os.path.join(tree, sd, "multi-user.target.wants", "evil.service"))
    # stubbed dangerous executables (so assert_controller_flash_blocked passes)
    for stem in ("az01-update", "az01-data-mkfs"):
        open(os.path.join(tree, "usr/sbin", stem), "w").write(
            "#!/bin/sh\n# neutralised by hrpatch: this component is disabled on the MX5 hybrid\nexit 0\n")
    # fake busybox + applets the guard + probe need, with PATH symlinks
    applets = ["[", "[[", "awk", "basename", "cat", "chmod", "date", "dd", "df", "dmesg", "du",
               "grep", "head", "ln", "ls", "lsmod", "mkdir", "modprobe", "mount", "mountpoint",
               "rm", "rmdir", "sleep", "sync", "tail", "tr", "truncate", "umount", "uname"]
    table = b"\x00".join(a.encode() for a in applets) + b"\x00"
    open(os.path.join(tree, "usr/bin/busybox"), "wb").write(
        b"\x7fELF" + os.urandom(2048) + table + os.urandom(128))
    for a in applets:
        if a in ("[", "[["):
            continue
        try:
            os.symlink("busybox", os.path.join(tree, "usr/bin", a))
        except FileExistsError:
            pass
    # journalctl + systemctl are REAL binaries on PATH (not busybox applets)
    for b in ("journalctl", "systemctl"):
        open(os.path.join(tree, "usr/bin", b), "wb").write(b"\x7fELF systemd\n")
    return tree, DMP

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
        assert "img_mb_size=256" in body[ai + 1], body[ai:ai + 2]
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
        assert "Storage=persistent" in jd and "SystemMaxUse=" in jd, jd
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
        subprocess.run(["debugfs", "-w", "-f", "/dev/stdin", en],
                       input="symlink /etc/systemd/system/multi-user.target.wants/evil.service "
                             "../evil.service\nquit\n", capture_output=True, text=True)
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
        subprocess.run(["debugfs","-w","-R",f"write {_pu} /etc/systemd/system/pullme.service",pull],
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
            subprocess.run(["debugfs", "-w", "-R", f"write {_realf} /usr/sbin/{stem}", cfg],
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
        subprocess.run(["debugfs", "-w", "-R", f"write {_rbf} /usr/x.rbin", rb],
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
                            subprocess.run(["debugfs","-w","-R",f"write {_altf} /usr/sbin/az01-update",c],
                                           capture_output=True,text=True)),
                 "differs from the reference")
        # REFUSE 2: an added file -> "file set differs" (UNEXPECTED)
        _newf = os.path.join(work, "new"); open(_newf, "w").write("x\n")
        _refused("added",
                 lambda c: subprocess.run(["debugfs","-w","-R",f"write {_newf} /usr/sneaked-in",c],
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

TESTS = [
    test_wizard_path_parsing,
    test_stage1_builder, test_stage1_flash_gate_compare, test_stage1_receipt,
    test_fdt_roundtrip, test_patch_recomputes_hash, test_az0x_parse_and_verify,
    test_installer_carve_prefers_az0x_over_boot_fit, test_installer_carve_skips_noninmusic_fdt,
    test_slim_trim_in_place_preserves_fidelity, test_slim_trim_rejects_oversize,
    test_slim_keeps_must_keep_content, test_stage1_logo_swap,
    test_backup_gadget_readonly_and_ready, test_backup_gadget_boot_luns,
    test_backup_gadget_boot_lun_drop,
    test_backup_gadget_refuses_without_emmc_or_udc,
    test_backup_gadget_assert_rejects_writable_lun,
    test_fastboot_guard_blocks_destructive, test_oem_unlock_from_installer,
    test_neutralize_controller_risks, test_hybrid_guards, test_stage0_builder,
    test_stage0b_app_enable_link_drop, test_stage0b_builder,
    test_stage0b_probe_cannot_block_disk,
    test_scripts_use_only_stock_commands,
    test_az01_backup_data_unmounted, test_verify_image,
    test_flash_rootfs_rejects_junk, test_flash_rootfs_fake_fastboot,
    test_verify_damaged_images, test_verify_pair_and_boot_area,
    test_cli_v51_guards, test_flash_succeeded_unit, test_cli_stock_pin,
    test_flash_sidecar_content_gate, test_flash_backup_matches_stock,
    test_ensure_tools_path_finds_all_e2fsprogs,
]

if __name__ == "__main__":
    import io
    ran = skipped = 0
    for t in TESTS:
        buf = io.StringIO()
        _stdout = sys.stdout; sys.stdout = buf
        try:
            t()
        finally:
            sys.stdout = _stdout
        out = buf.getvalue().strip()
        print(out)
        if "SKIP" in out:
            skipped += 1
        else:
            ran += 1
    print("-" * 60)
    if skipped:
        print(f"{ran} passed, {skipped} SKIPPED (install e2fsprogs / sha256sum to run them) "
              f"— NOT a full pass")
        raise SystemExit(1)   # a SKIP is not a pass: CI must have the tools (M4)
    else:
        print(f"ALL {ran} TESTS PASSED")
