"""hrpatch — inspect/unpack HeadRush firmware installers (macOS + Linux, stdlib only).

Usage:
  python3 -m hrpatch wizard                                               # GUIDED path: preflight -> build -> verify -> flash
  python3 -m hrpatch preflight                                            # check required tools + versions
  python3 -m hrpatch inspect <installer-or-Update.img>
  python3 -m hrpatch unpack  <installer-or-Update.img> <outdir>
  python3 -m hrpatch build   <flex-installer> <mx5-installer> <out.img>   # legacy plain hybrid repack (not flash-ready; use build-stage1)
  python3 -m hrpatch build-stage1 <flex-installer> <mx5-installer> <out-diag.img> <out-live.img> [--skip-update-img] [--cache <dir>] [--no-timings]
  python3 -m hrpatch backup  <mx5-installer> <out.img>                    # recon rootfs (safety net)
  python3 -m hrpatch build-stage0 <backup-rootfs.img> <out.img> [--mode 0a|0b] [--flex-installer <flex.exe>]  # Stage 0 boot test image
  python3 -m hrpatch recon                                                # read-only USB sweep
  python3 -m hrpatch verify-image <full-disk.img> <disk-bytes> <stock-rootfs.img> --compare <2nd-dump>
  python3 -m hrpatch verify-image --boot-area <bootN.img> [<expected-bytes>] [--compare <img2>]
  python3 -m hrpatch verify-pair <imgA> <imgB> [<disk-bytes>]             # two dumps must match outside data
  python3 -m hrpatch verify-stage1 <rootfs.img> --stock <mx5-installer> --flex <flex-installer>  # full gate + save local receipt, NO flash
  python3 -m hrpatch flash-rootfs <rootfs.img> [--stock <mx5-installer>]  # guarded rootfs-only flash (Stage 1: reuses a matching receipt)
"""
from __future__ import annotations
import sys, os, shutil, tempfile, hashlib
from . import installer, containers as C

def _verify_fdt(fi):
    bad = [p.name for p in fi.payloads
           if p.hash_algo == "sha1" and hashlib.sha1(p.xz_data).hexdigest() != p.hash_value]
    if bad:
        raise ValueError(f"SHA-1 mismatch in payload(s): {', '.join(bad)} — "
                         f"the installer is corrupt or truncated; refusing to use it")

def _verify_az0x(ai):
    bad = [f"{s.kind}#{s.index}" for s in ai.sections
           if s.sha256 and hashlib.sha256(s.data).hexdigest() != s.sha256]
    if bad:
        raise ValueError(f"SHA-256 mismatch in section(s): {', '.join(bad)} — "
                         f"the installer is corrupt or truncated; refusing to use it")

def _require_logo_and_notice(img):
    """v7.7 item 20: a Stage 1 image MUST carry the mx5-flex lock-screen logo AND the release-notes
    notice. verify-stage1 and flash-rootfs call this and REFUSE an image missing either — whatever
    the sidecar says. Raises ValueError with a plain message if either is absent."""
    from . import stage1 as S1
    try:
        S1.assert_logo_swapped(img)
    except Exception as e:
        raise ValueError("this Stage 1 image is missing the mx5-flex lock-screen logo "
                         f"(logo + release-notes notice are required): {e}")
    try:
        # the notice sits in the notes file of the Flex Prime the image was built from (its own
        # build id says which; anything else is checked as 5.2.0, as before)
        S1.assert_release_notes_notice(img, S1.flex_version_of_image(img))
    except Exception as e:
        raise ValueError("this Stage 1 image is missing the mx5-flex release-notes notice "
                         f"(logo + release-notes notice are required): {e}")


def _hp(b):  # human bytes
    for u in ("B","KiB","MiB","GiB"):
        if b < 1024: return f"{b:.0f} {u}"
        b/=1024
    return f"{b:.1f} TiB"

def inspect(path):
    work = tempfile.mkdtemp(prefix="hrpatch-")
    try:
        return _inspect(path, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)

def _inspect(path, work):
    img = installer.extract_update_img(path, work)
    data = open(img, "rb").read()
    print(f"installer : {os.path.basename(path)}")
    print(f"Update.img : {_hp(len(data))}  sha256={hashlib.sha256(data).hexdigest()[:16]}…")
    if data[:4] == b"\xd0\x0d\xfe\xed":
        fi = C.parse_fdt(data)
        print(f"format     : MX5-style FDT container")
        print(f"compatible : {fi.compatible}")
        dev = fi.root_props.get('inmusic,devices', b'')
        print(f"devices    : {dev.hex()}")
        print(f"payloads   :")
        for p in fi.payloads:
            ok = (hashlib.sha1(p.xz_data).hexdigest()==p.hash_value)
            print(f"   {p.name:16} {p.compression:4} stored={_hp(len(p.xz_data)):>10} "
                  f"raw={_hp(len(p.decompress())):>10} {p.hash_algo}:{p.hash_value[:12]}… "
                  f"[{'hash OK' if ok else 'HASH MISMATCH'}]")
    elif data[:4] == b"AZ0x":
        ai = C.parse_az0x(data)
        print(f"format     : Flex-style AZ0x container (signed bootloader; read-only)")
        print(f"names      : {', '.join(ai.names)}")
        print(f"sections   :")
        pay = C.az0x_payloads(ai)
        for s in ai.sections:
            print(f"   {s.kind:5} idx={s.index} {_hp(s.size):>10} tag={s.tag:#x} sha256={s.sha256[:12]}…")
        for n,b in pay.items():
            import lzma
            try: raw=len(lzma.decompress(b))
            except Exception: raw=-1
            print(f"   payload {n:14} stored={_hp(len(b)):>10} raw={_hp(raw) if raw>=0 else '?':>10}")
    else:
        print("format     : UNKNOWN")

def unpack(path, outdir):
    os.makedirs(outdir, exist_ok=True)
    work = tempfile.mkdtemp(prefix="hrpatch-")
    try:
        return _unpack(path, outdir, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)

def _unpack(path, outdir, work):
    img = installer.extract_update_img(path, work)
    data = open(img, "rb").read()
    if data[:4]==b"\xd0\x0d\xfe\xed":
        fi=C.parse_fdt(data)
        _verify_fdt(fi)                       # fail closed on a bad hash
        for p in fi.payloads:
            open(os.path.join(outdir,f"{p.name}.xz" if p.compression=='xz' else p.name),"wb").write(p.xz_data)
            open(os.path.join(outdir,f"{p.name}.img"),"wb").write(p.decompress())
            print(f"  wrote {p.name}.img ({_hp(len(p.raw))})")
    elif data[:4]==b"AZ0x":
        ai=C.parse_az0x(data)
        _verify_az0x(ai)                      # fail closed on a bad hash
        for n,b in C.az0x_payloads(ai).items():
            open(os.path.join(outdir,f"{n}.xz"),"wb").write(b)
            import lzma
            try:
                raw=lzma.decompress(b); open(os.path.join(outdir,f"{n}.img"),"wb").write(raw)
                print(f"  wrote {n}.img ({_hp(len(raw))})")
            except Exception as e:
                print(f"  wrote {n}.xz (decompress later: {e})")
        for s in [s for s in ai.sections if s.kind=='BOOT']:
            open(os.path.join(outdir,"boot.fit"),"wb").write(s.data)
            print(f"  wrote boot.fit ({_hp(len(s.data))})  [signed bootloader — do not reflash to MX5]")
    print(f"unpacked into {outdir}")

def main(argv=None):
    argv = argv or sys.argv[1:]
    if argv and argv[0] in ("preflight", "doctor"):
        from . import preflight
        return preflight.run()
    if argv and argv[0] == "wizard":
        from . import wizard
        return wizard.run(argv[1:])
    if argv and argv[0] == "check-tools":
        from . import app as A
        return A.check_tools(list(argv[1:]))
    if argv and argv[0] == "read-report-disk":
        # the one elevated read of the MX5 check's report disk (Windows fallback); see diagnose.py
        from . import diagnose as D
        return D.read_report_disk(list(argv[1:]))
    if argv and argv[0] == "diagnose-trial":
        # the hardware test with the dual boot trial: `diagnose --dual-boot-trial` under one name,
        # which is how the desktop app starts it
        argv = ["diagnose", "--dual-boot-trial"] + list(argv[1:])
    if argv and argv[0] in ("install", "restore", "diagnose", "usb-test"):
        # the plain-language, one-command front-end (what `./mx5-flex` runs)
        from . import app as A
        return {"install": A.install, "restore": A.restore, "diagnose": A.diagnose,
                "usb-test": A.usb_test}[argv[0]](list(argv[1:]))
    if len(argv)>=2 and argv[0]=="inspect": return inspect(argv[1])
    if len(argv)>=3 and argv[0]=="unpack":  return unpack(argv[1], argv[2])
    if len(argv)>=4 and argv[0]=="build":
        from . import build as B
        rest = list(argv[1:])
        if len(rest) < 3:
            print("build <flex-installer> <mx5-installer> <out.img>"); return 2
        r=B.build_slim_hybrid(rest[0], rest[2], mx5_installer=rest[1])
        print(f"built {r['out']}  [plain hybrid repack — not Stage 1, not flash-ready; use build-stage1]")
        print(f"  slim rootfs {r['slim_raw_mib']:.0f} MiB -> xz {r['xz_mib']:.0f} MiB; Update.img {r['update_img_mib']:.0f} MiB")
        print(f"  raw rootfs: {r['rootfs_img']}  (sha256 {r['rootfs_sha256'][:16]}…, flash_ready=False)")
        print()
        print("  *** NOT FLASH-READY *** rootfs-only repack with no Stage 1 wiring. Use build-stage1 for a flashable image.")
        for c in r.get("caveats", []):
            print(f"    - {c}")
        return 0
    if len(argv)>=5 and argv[0]=="build-stage1":
        from . import build as B
        rest = list(argv[1:])
        make_update_img = True
        cache_dir = None
        print_timings = True
        # v7.7 item 20: the mx5-flex lock-screen logo AND the release-notes notice are ALWAYS part
        # of a Stage 1 image now — never optional. (To use your own lock-screen art, replace
        # hrpatch/assets/mx5-flex-logo.png before building.) --logo is accepted for back-compat.
        swap_logo = True
        if "--skip-update-img" in rest:     # item 12: skip xz + Update.img wrap (raw rootfs only)
            make_update_img = False; rest.remove("--skip-update-img")
        if "--no-timings" in rest:
            print_timings = False; rest.remove("--no-timings")
        if "--logo" in rest:
            rest.remove("--logo")           # no-op now; logo is always included
        if "--cache" in rest:               # item 11: cache the slimmed base
            i = rest.index("--cache")
            if i+1 >= len(rest):
                print("--cache needs a directory"); return 2
            cache_dir = rest[i+1]; del rest[i:i+2]
        if len(rest) < 4:
            print("build-stage1 <flex-installer> <mx5-installer> <out-diag.img> <out-live.img> "
                  "[--skip-update-img] [--cache <dir>] [--no-timings]"); return 2
        r=B.build_stage1(rest[0], rest[1], rest[2], rest[3], swap_logo=swap_logo,
                         make_update_img=make_update_img, cache_dir=cache_dir,
                         print_timings=print_timings)
        for mode in ("diag", "live"):
            m = r[mode]
            print(f"built Stage 1 {mode.upper()}: kind={m['kind']}")
            if m["out"]:
                print(f"  Update.img {m['update_img_mib']:.0f} MiB")
            print(f"  raw rootfs {m['slim_raw_mib']:.0f} MiB: {m['rootfs_img']}")
            print(f"    sha256 {m['rootfs_sha256']}  (flash_ready=False)")
        print(f"\n  base_from_cache={r['base_from_cache']}  flex_rootfs_sha={r['flex_sha'][:16]}…")
        if print_timings:
            print("  timings:")
            for name, secs in r["timings"]:
                print(f"    {secs:7.1f}s  {name}")
        print()
        print("  *** NOTHING FLASHED. *** You review and approve each image separately before flashing.")
        print("  Flash the DIAGNOSTIC first:")
        print("    flash-rootfs <out-diag>.rootfs.img --stock <mx5-installer> --flex <flex-installer>")
        print("  then, only if it passes, the LIVE image over it (no stock restore in between):")
        print("    flash-rootfs <out-live>.rootfs.img --stock <mx5-installer> --flex <flex-installer>")
        for c in r["diag"].get("caveats", []):
            print(f"    - {c}")
        return 0
    if len(argv)>=3 and argv[0]=="backup":
        from . import backup as BK
        r=BK.build_recon_backup(argv[1], argv[2])
        print(f"built {r['out']}")
        print(f"  recon rootfs {r['recon_raw_mib']:.0f} MiB -> xz {r['xz_mib']:.0f} MiB; Update.img {r['update_img_mib']:.0f} MiB")
        print(f"  added: {', '.join(r['added'])}")
        print(f"  raw rootfs: {r['rootfs_img']}  (sha256 {r['rootfs_sha256'][:16]}…, flash_ready=True)")
        print()
        print("  *** UNOFFICIAL — tested on one unit *** The read-only imaging flow has been run on the one tested MX5; it is read-only, so a failure exposes nothing.")
        for c in r.get("caveats", []):
            print(f"    - {c}")
        return 0
    if len(argv)>=3 and argv[0]=="build-stage0":
        from . import stage0 as S0
        rest = list(argv[1:])
        mode = "0a"
        flex_rootfs = None
        flex_installer = None
        if "--mode" in rest:
            i = rest.index("--mode")
            if i+1 >= len(rest):
                print("--mode needs 0a or 0b"); return 2
            mode = rest[i+1]; del rest[i:i+2]
        if "--flex-rootfs" in rest:
            i = rest.index("--flex-rootfs")
            if i+1 >= len(rest):
                print("--flex-rootfs needs a path"); return 2
            flex_rootfs = rest[i+1]; del rest[i:i+2]
        if "--flex-installer" in rest:
            i = rest.index("--flex-installer")
            if i+1 >= len(rest):
                print("--flex-installer needs a path"); return 2
            flex_installer = rest[i+1]; del rest[i:i+2]
        if len(rest) < 2:
            print("build-stage0 needs <backup-rootfs.img> <out.img> [--mode 0a|0b] "
                  "[--flex-installer <flex.exe> | --flex-rootfs <flex-rootfs.img>]"); return 2
        _w = None
        try:
            if mode == "0b" and not flex_rootfs:
                if not flex_installer:
                    print("*** Stage 0b needs the Flex kernel + modules: pass --flex-installer "
                          "<official Flex installer> (or --flex-rootfs <carved rootfs>). ***")
                    return 2
                import os as _os
                _w = tempfile.mkdtemp(prefix="hrflex-fx-")
                flex_rootfs = S0.flex_rootfs_from_installer(flex_installer,
                                 _os.path.join(_w, "flex-rootfs.img"), work=_w)
            r = S0.build_stage0(rest[0], rest[1], mode=mode, flex_rootfs=flex_rootfs)
        except NotImplementedError as e:
            print(f"*** {e} ***"); return 2
        finally:
            if _w:
                shutil.rmtree(_w, ignore_errors=True)      # the carved Flex rootfs was only an input
        print(f"built Stage {r['mode']} image: {rest[1]}  (sha256 {r['sha256'][:16]}…, kind {r['kind']})")
        print(f"  changes ({len(r['changes'])}):")
        for c in r["changes"]:
            print(f"    - {c}")
        print()
        print("  *** NOT flash-ready without review *** data partition is UNMOUNTED; writable")
        if r["mode"] == "0b":
            print("  layers are on tmpfs; the Flex 6.1 kernel + its signed modules are swapped in, the")
            print("  HG04 DTB is kept, the app enable link is removed, and the probe disk is wired.")
            print("  Review this exact image, then `flash-rootfs <out.img> --stock <mx5-installer> "
                  "--flex <flex-installer>`")
            print("  proves it is backup + only these Stage 0b changes (incl. every module byte-for-byte)")
            print("  before it will prompt. The safety net is the ability to reflash bone-stock 2.7")
            print("  (footswitch 1+2 update mode), so a fresh full backup is not strictly required.")
        else:
            print("  layers are on tmpfs; the stock kernel is kept (0a). Review this exact image, then")
            print("  `flash-rootfs <out.img> --stock <mx5-installer>` proves it is backup + only these")
            print("  Stage 0 changes before it will prompt. The safety net is the ability to reflash")
            print("  bone-stock 2.7 (footswitch 1+2 update mode); a fresh backup is NOT required.")
        return 0
    if len(argv)>=1 and argv[0]=="recon":
        from . import recon as R
        if not R.have_fastboot():
            print("fastboot not found — install with: brew install android-platform-tools"); return 0
        ds=R.devices(); print("fastboot devices:", R.devices_masked() or "(none — enter firmware-update mode & connect USB)")
        if ds:
            import json; print(json.dumps(R.sweep(ds[0]), indent=2))
        return 0
    if len(argv)>=2 and argv[0]=="verify-image":
        from . import verify as V
        rest = list(argv[1:])
        compare = None
        if "--compare" in rest:
            i = rest.index("--compare")
            if i+1 >= len(rest):
                print("--compare needs an image path"); return 2
            compare = rest[i+1]; del rest[i:i+2]
        if "--boot-area" in rest:                       # boot0/boot1 image (no GPT)
            rest.remove("--boot-area")
            if len(rest) < 1:
                print("verify-image --boot-area needs: <bootN.img> [<expected-bytes>]"); return 2
            expected = None
            if len(rest) >= 2:
                try: expected = int(rest[1])
                except ValueError: print("expected-bytes must be an integer"); return 2
            ok, report = V.verify_boot_area(rest[0], expected_bytes=expected, compare=compare)
            for l in report: print(l)
            return 0 if ok else 1
        if len(rest) < 3:
            print("verify-image needs: <full-disk.img> <disk-bytes> <stock-rootfs.img> --compare <2nd-dump> "
                  "(the rootfs reference AND a second read are REQUIRED). Use --boot-area for a "
                  "boot0/boot1 image."); return 2
        if not compare:
            print("verify-image requires --compare <2nd-dump>: a single read can't tell a captured "
                  "bootloader/loader area from a damaged or zero-filled one. Take two dd reads and "
                  "pass the second with --compare. (verify-pair compares two reads on their own.)")
            return 2
        try:
            disk_bytes = int(rest[1])
        except ValueError:
            print("disk-bytes must be an integer (the gadget disk's byte size, e.g. from `diskutil info`)"); return 2
        ok, report = V.verify_backup(rest[0], disk_bytes=disk_bytes, rootfs_ref=rest[2])
        for l in report: print(l)
        print("\n-- second-read comparison (everything outside the data partition) --")
        ok2, rep2 = V.verify_pair(rest[0], compare, disk_bytes=disk_bytes)
        for l in rep2: print(l)
        return 0 if (ok and ok2) else 1
    if len(argv)>=3 and argv[0]=="verify-pair":
        from . import verify as V
        db = None
        if len(argv) >= 4:
            try: db = int(argv[3])
            except ValueError: print("disk-bytes must be an integer"); return 2
        ok, report = V.verify_pair(argv[1], argv[2], disk_bytes=db)
        for l in report: print(l)
        return 0 if ok else 1
    if len(argv)>=2 and argv[0]=="verify-stage1":
        # Run the FULL Stage 1 flash gate and SAVE a local receipt, WITHOUT flashing — so the slow
        # proof can be done before the MX5 is put in update mode (v7.2). A later flash-rootfs of the
        # same image then skips the re-proof (receipt match), keeping the final SHA-256 check.
        from . import recon as R, build as B, receipt as RC
        args = list(argv[1:])
        stock_installer = flex_installer = None
        if "--stock" in args:
            i = args.index("--stock")
            if i+1 >= len(args): print("--stock needs the MX5 installer path"); return 2
            stock_installer = args[i+1]; del args[i:i+2]
        if "--flex" in args:
            i = args.index("--flex")
            if i+1 >= len(args): print("--flex needs the Flex installer path"); return 2
            flex_installer = args[i+1]; del args[i:i+2]
        if not args:
            print("verify-stage1 needs <rootfs.img> --stock <mx5-installer> --flex <flex-installer>")
            return 2
        img = args[0]
        side = R.read_flash_sidecar(img)
        _kind = (side or {}).get("kind", "")
        if _kind not in B.STAGE1_KIND.values():
            print(f"*** {img} is not a Stage 1 image (sidecar kind={_kind!r}); verify-stage1 only "
                  f"applies to a Stage 1 diagnostic/live rootfs. ***")
            return 2
        if not stock_installer or not flex_installer:
            print("*** verify-stage1 requires BOTH --stock <mx5-installer> AND --flex "
                  "<flex-installer> (the same proof flash-rootfs runs). ***")
            return 2
        mode = B._KIND_MODE[_kind]
        ok, why, _ish, _isz = RC.check_receipt(img, mode, flex_installer, stock_installer)
        if ok:
            print(f"Stage 1 {mode}: {why} — already verified; receipt is current. Nothing to do.")
            return 0
        print(f"Stage 1 {mode}: {why}", flush=True)
        print(f"Proving {img} == official Flex rootfs + only the enumerated {mode} changes "
              f"(a few minutes)…", flush=True)
        # v7.7 item 20: refuse a Stage 1 image without the logo + notice, whatever the sidecar says,
        # and always prove against a reference that INCLUDES them (swap_logo=True).
        try:
            _require_logo_and_notice(img)
            B.assert_stage1_matches_reference(img, flex_installer, stock_installer, mode,
                                              progress=True, swap_logo=True)
        except Exception as e:
            print(f"*** VERIFY FAILED (no receipt saved): {e} ***"); return 1
        rp = RC.save_receipt(img, mode, flex_installer, stock_installer)
        print(f"\nVERIFIED. Receipt saved at {rp}")
        print("A later `flash-rootfs` of this exact image (same installers + unchanged hrpatch) "
              "will skip the re-proof; nothing was flashed.")
        return 0
    if len(argv)>=2 and argv[0]=="flash-rootfs":
        from . import recon as R
        args = list(argv[1:])
        stock_installer = None
        flex_installer = None
        if "--stock" in args:
            i = args.index("--stock")
            if i+1 >= len(args):
                print("--stock needs the MX5 installer path"); return 2
            stock_installer = args[i+1]; del args[i:i+2]
        if "--flex" in args:
            i = args.index("--flex")
            if i+1 >= len(args):
                print("--flex needs the Flex installer path"); return 2
            flex_installer = args[i+1]; del args[i:i+2]
        if not args:
            print("flash-rootfs needs <rootfs.img> [--stock <mx5-installer>] "
                  "[--flex <flex-installer> (Stage 0b)]"); return 2
        img = args[0]
        from . import build as B
        side = R.read_flash_sidecar(img)
        ref_sha = exp_size = kind = None
        _kind = (side or {}).get("kind", "")
        _stage0_kind = _kind
        _is_stage0 = _stage0_kind.startswith("stage") and _stage0_kind.endswith("-recon-rootfs")
        _is_stage1 = _kind in B.STAGE1_KIND.values()     # stage1-diag-rootfs / stage1-live-rootfs
        if side and side.get("flash_ready") is False and not _is_stage0 and not _is_stage1:
            print(f"*** REFUSING: {img} is marked NOT flash-ready (kind={side.get('kind')}). "
                  f"The hybrid is never flashed here — only a verified stock/recon rootfs. ***")
            return 2
        if _is_stage1:
            # A Stage 1 image (the slimmed Flex rootfs + the enumerated Stage 1 wiring, in one of
            # two modes). Flash is allowed ONLY when BOTH --stock and --flex prove the image is the
            # official Flex rootfs plus ONLY the enumerated changes for THIS mode (so a live image
            # relabelled diagnostic, or any tamper, is refused), and only after the author has reviewed and
            # approved this specific image.
            mode = B._KIND_MODE[_kind]
            if not stock_installer or not flex_installer:
                print("*** REFUSING: a Stage 1 flash requires BOTH --stock <mx5-installer> AND "
                      "--flex <flex-installer> so the image can be proven to be the official Flex "
                      f"5.2.0 rootfs plus ONLY the enumerated Stage 1 '{mode}' changes "
                      "(content/mode/owner/xattrs/symlinks/hardlinks), nothing else. Pass both "
                      "official installers. ***")
                return 2
            # A local receipt lets a repeat flash skip the ~minutes-long rebuild — but ONLY when the
            # image, mode, BOTH installers and the hrpatch code are all byte-for-byte the same as a
            # previous full pass (receipts live in a fixed user dir keyed by the image SHA-256, and
            # every field is recomputed; a receipt shipped in a zip / next to the image is ignored).
            from . import receipt as RC
            # v7.7 item 20: the logo + notice are mandatory. Check them FIRST — before any receipt
            # shortcut — so a receipt from an older build can never let a logo-less image through.
            try:
                _require_logo_and_notice(img)
            except Exception as e:
                print(f"*** REFUSING: {e} ***")
                return 2
            ok, why, _ish, _isz = RC.check_receipt(img, mode, flex_installer, stock_installer)
            if ok:
                print(f"*** STAGE 1 {mode.upper()}: {why} — skipping the full re-proof. The final "
                      f"SHA-256 check still runs before any bytes are written. ***", flush=True)
            else:
                print(f"Stage 1 {mode}: {why}", flush=True)
                print("Re-proving this image against a freshly built reference (this takes a few "
                      "minutes)…", flush=True)
                try:
                    B.assert_stage1_matches_reference(img, flex_installer, stock_installer, mode,
                                                      progress=True, swap_logo=True)
                except Exception as e:
                    print(f"*** REFUSING: {e} ***")
                    return 2
                rp = RC.save_receipt(img, mode, flex_installer, stock_installer)
                print(f"  verified — receipt saved at {rp}", flush=True)
            # Trust anchor: the candidate itself, now that it has been proven == a reference rebuilt
            # from the author's own official installers in THIS mode. (The image is not byte-reproducible —
            # ext4 metadata differs — so the invariant is the file tree, which the gate just proved.)
            ref_sha, exp_size = R.sha256_file(img), os.path.getsize(img)
            kind = f"{_kind} (flex+stage1-{mode}-matched)"
            print(f"*** STAGE 1 {mode.upper()} IMAGE — review-gated. Proven == official Flex rootfs + "
                  f"only the enumerated Stage 1 '{mode}' changes. Review it yourself before you "
                  f"type FLASH. ***")
        if _is_stage0:
            # A Stage 0 image (built on the backup image with the enumerated Stage 0 changes).
            # It is NOT a hybrid: it keeps the stock kernel (0a). Flash is allowed ONLY when
            # --stock proves the image is EXACTLY the backup image + the Stage 0 change set and
            # nothing else, and only after the author has reviewed the specific image.
            mode = _stage0_kind[len("stage"):-len("-recon-rootfs")] or "0a"
            if not stock_installer:
                print("*** REFUSING: a Stage 0 flash requires --stock <mx5-installer> so the image "
                      "can be proven to be the backup image PLUS only the enumerated Stage 0 changes "
                      "(data unmounted, overlays on tmpfs, mkfs no-op). Pass the official MX5 "
                      "installer. ***")
                return 2
            if mode == "0b" and not flex_installer:
                print("*** REFUSING: a Stage 0b flash also requires --flex <flex-installer> so the "
                      "Flex 6.1 kernel and EVERY signed module in the image can be proven byte-for-byte "
                      "against the official Flex installer's copy. Pass the official Flex installer. ***")
                return 2
            from . import stage0 as S0
            try:
                S0.assert_stage0_matches_stock(img, stock_installer, mode=mode,
                                               flex_installer=flex_installer)
            except Exception as e:
                print(f"*** REFUSING: {e} ***")
                return 2
            ref_sha, exp_size = side.get("sha256"), side.get("size")
            kind = f"stage{mode}-recon-rootfs (backup+stage0-matched)"
            print(f"*** STAGE {mode.upper()} IMAGE — review-gated. This is the stock kernel with the "
                  f"data partition UNMOUNTED and writable layers on tmpfs. It should be reviewed and "
                  f"approved before you type FLASH. ***")
        # Trust anchor: ONLY a flash_ready sidecar (the recon rootfs the `backup`
        # command wrote) or the stock rootfs derived from the official installer
        # (--stock). A hand-typed hash is NOT accepted, so an unpacked hybrid can't
        # self-certify with its own checksum. (A Stage 0 image was already resolved above.)
        if not _is_stage0 and not _is_stage1 and side and side.get("flash_ready") is True:
            # A sidecar is just a JSON file. Don't trust the flash_ready bool alone: require
            # the right kind AND verify the backup machinery is actually present in the image
            # (byte-matching the shipped assets), so a relabelled hybrid can't slip through.
            if side.get("kind") != "recon-backup-rootfs":
                print(f"*** REFUSING: the sidecar says flash_ready but kind={side.get('kind')!r}, "
                      f"not 'recon-backup-rootfs'. Only the recon/backup rootfs may be flashed via "
                      f"a sidecar; for a stock restore use --stock <mx5-installer>. ***")
                return 2
            # Fast asset-presence check (clear message), then the FULL stock-match: prove the
            # image is the pinned stock rootfs + ONLY the known additions, so a hybrid carrying
            # the backup files can't pass. The full match needs the official installer.
            try:
                R.assert_backup_image_content(img)
            except R.FlashError as e:
                print(f"*** REFUSING: {e} ***")
                return 2
            if not stock_installer:
                print("*** REFUSING: a recon/backup flash now requires --stock <mx5-installer> so "
                      "the image can be proven to be the pinned stock rootfs PLUS only the backup "
                      "additions (the asset-presence check alone can't prove the REST is stock). "
                      "Pass the same official MX5 installer you'd use to restore. ***")
                return 2
            from . import backup as BK
            try:
                BK.assert_backup_matches_stock(img, stock_installer)
            except Exception as e:
                print(f"*** REFUSING: {e} ***")
                return 2
            ref_sha, exp_size, kind = side.get("sha256"), side.get("size"), "recon-backup-rootfs (stock-matched)"
        elif not _is_stage0 and not _is_stage1 and stock_installer:
            from . import backup as BK
            try:
                ref_sha, exp_size = BK.stock_rootfs_sha256(stock_installer)
            except Exception as e:
                print(f"could not read the stock rootfs from {stock_installer!r}: {e}"); return 2
            # the installer's rootfs must be a PINNED known-good stock rootfs. A hybrid
            # pointed at via --stock would derive its own (different) rootfs hash and could
            # otherwise self-certify as a stock restore — this refuses that.
            if not R.is_known_stock_rootfs(ref_sha):
                print(f"*** REFUSING: the rootfs in {stock_installer!r} (sha256 {ref_sha}) is NOT a "
                      f"known-good stock MX5 rootfs. --stock must point at an OFFICIAL MX5 installer; "
                      f"this looks like a hybrid or an unrecognised image, so it cannot certify a "
                      f"stock restore. (If this really is a new official release you have verified, "
                      f"register its hash in recon.KNOWN_STOCK_ROOTFS_SHA256.) ***")
                return 2
            kind = "stock-rootfs (from installer, pinned)"
        elif not _is_stage0 and not _is_stage1:
            print("flash-rootfs needs a TRUSTED reference. Either flash the recon rootfs the "
                  "`backup` command wrote (it carries a flash_ready sidecar), or for a stock "
                  "restore pass --stock <mx5-installer> so the stock rootfs hash is taken from the "
                  "official image. A hand-supplied hash is not accepted — that is how an unpacked "
                  "hybrid could otherwise self-certify.")
            return 2
        # Read the fastboot unlock code from the user's OWN MX5 installer and verify it
        # against the pinned SHA-256 BEFORE the FLASH prompt — so a missing/ambiguous/
        # mismatched code is refused here, before anything is sent to the device. The
        # code is never stored in the toolkit and is masked in all output. Every flash
        # path (stage1 diag/live, stage0, backup, stock restore) reaches here with
        # --stock set, so the installer is always available.
        if not stock_installer:
            print("*** REFUSING: flashing needs --stock <mx5-installer> so the fastboot unlock "
                  "code can be read from your own MX5 updater. ***")
            return 2
        try:
            R.load_oem_unlock(stock_installer)
        except R.FlashError as e:
            print(f"*** REFUSING: {e} ***")
            return 2
        print("*** This WRITES the rootfs partition on the connected MX5 (rootfs only; nothing "
              "else can be written). Revert = reflash stock. ***")
        print(f"    image : {img}")
        print(f"    kind  : {kind}")
        print(f"    sha256: {ref_sha}")
        try:
            resp = input('Type "FLASH" to proceed (anything else aborts): ').strip()
        except EOFError:
            resp = ""
        if resp != "FLASH":
            print("aborted — nothing was written."); return 1
        try:
            transcript = R.flash_rootfs(img, reference_sha256=ref_sha, expected_size=exp_size)
        except R.FlashError as e:
            for cmd, out in getattr(e, "transcript", []):
                print(f"$ fastboot {cmd}\n{out}")
            if getattr(e, "flashed_ok", False):
                # the write succeeded but the reboot didn't confirm — not an aborted flash
                print(f"\n*** {e} ***")
            else:
                print(f"\n*** FLASH ABORTED: {e} ***")
            return 1
        for cmd, out in transcript:
            print(f"$ fastboot {cmd}\n{out}")
        # reached only when flash_rootfs returned normally: the flash AND the reboot
        # both confirmed (flash_rootfs raises if the reboot didn't).
        print("\nflash complete (rootfs written and reboot confirmed).")
        return 0
    print(__doc__); return 2

if __name__=="__main__":
    raise SystemExit(main())
