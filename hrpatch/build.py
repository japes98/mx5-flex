"""
Stage 1 build: a slimmed full-Flex-OS rootfs on the MX5 (HG04 / Flex 6.1 kernel + HG04 DTB).

Two images are produced from ONE slimmed base (build_stage1): a DIAGNOSTIC image and a LIVE
image, each with its own sidecar KIND, hash and flash gate (the author's v7.0 review, final decision).
The shared base is the proven pipeline:

  flex installer -> extract rootfs.img -> trim IN PLACE (empty drum kits + drop bloat;
  hardlinks/xattrs/owners preserved) -> resize2fs to the slot -> neutralise brick risks
  -> inject the MX5 boot.scr.uimg + hg04 dtb + az01b board overlay -> isolate the data partition (bind) -> strip the
  one extra ext4 feature (metadata_csum_seed) so the layout matches stock.

We never redistribute firmware: the user supplies their own official installers. Nothing here is
flash-ready on its own; flash-rootfs flashes a Stage 1 image only when the flash gate
(assert_stage1_matches_reference, requiring --stock AND --flex) proves it is the official Flex
rootfs plus ONLY the enumerated changes.
"""
from __future__ import annotations
import os, tempfile, lzma, hashlib, subprocess, shutil, time, json
from . import hostos
from . import ipath
from . import installer, containers as C, slim, neutralize, recon, hybrid, stage1 as _stage1, backup
from .tmpdirs import owned_work

# boot files the MX5 U-Boot needs, lifted from the MX5 rootfs /boot into the hybrid.
#
# rk3288-az01b.dtbo is the device-tree OVERLAY for the revised MX5 main board. The MX5 boot script
# loads zImage + ${fdtfile} and then, ONLY when U-Boot's board_name is "az01b", loads this overlay
# and applies it (`fdt apply`) before starting the kernel. It describes that board's eMMC
# (mmc-hs200-1_8v) and Ethernet delays. Without it in /boot the `if load` in the boot script fails
# silently and an az01b MX5 starts the Flex kernel with the wrong eMMC description (it stays on
# the MX5 logo); an original az01 board never asks for it. It is copied byte for byte, with the
# mode and owner it has in the MX5 2.7 rootfs.
MX5_BOOT_FILES = ["boot.scr.uimg", "rk3288-az05-hg04.dtb", "rk3288-az01b.dtbo"]
MX5_BOARD_OVERLAY = "rk3288-az01b.dtbo"
# copied with the mode and owner they have in the MX5 rootfs (the two older entries keep the
# root:0 0644 they have always been written with, so nothing about them changes)
_KEEP_STOCK_OWNER_MODE = (MX5_BOARD_OVERLAY,)
# bump when any base-build step (slim/neutralise/boot/isolate/feature-strip) changes, so the
# cached base is invalidated (v7.0 review item 11).
BASE_VERSION = "v7.3-base-2"      # -2: /boot/rk3288-az01b.dtbo is injected too

STAGE1_KIND = {"diag": "stage1-diag-rootfs", "live": "stage1-live-rootfs",
               "trial": "stage1-trial-rootfs"}     # trial: the hardware test with the dual boot trial
_KIND_MODE = {v: k for k, v in STAGE1_KIND.items()}


# ------------------------------------------------------------------ small helpers
class _Timer:
    """Per-step wall-clock timing (v7.0 review item 10). Prints when enabled."""
    def __init__(self, enabled=True, label=""):
        self.enabled, self.label, self.steps = enabled, label, []
    def step(self, name):
        return _TimerCtx(self, name)
    def report(self):
        return list(self.steps)

class _TimerCtx:
    def __init__(self, t, name): self.t, self.name = t, name
    def __enter__(self): self.t0 = time.time(); return self
    def __exit__(self, *a):
        dt = time.time() - self.t0
        self.t.steps.append((self.name, dt))
        if self.t.enabled:
            print(f"  [time]{(' ' + self.t.label) if self.t.label else ''} {self.name}: {dt:.1f}s")

def _dbg_exists(img, path):
    out = subprocess.run(["debugfs", "-R", f'stat "{path}"', img],
                         capture_output=True, text=True, env=hostos.c_env()).stdout
    return "File not found" not in out and out.strip() != ""

def _inject_mx5_boot(slim_img, mx5_rootfs_img, work, report):
    """Copy the MX5 boot script, the hg04 device tree and the az01b board overlay from the MX5
    rootfs /boot into the hybrid /boot. U-Boot needs these to even try to boot the Flex kernel.
    The overlay is REQUIRED: a build from an MX5 rootfs without it stops here, clearly."""
    report["boot_injected"], report["boot_missing"] = [], []
    stock_meta = None
    for name in MX5_BOOT_FILES:
        src = f"/boot/{name}"
        tmp = os.path.join(work, f"boot-{name}")
        found = _dbg_exists(mx5_rootfs_img, src)
        if found:
            subprocess.run(["debugfs", "-R", f'dump "{src}" {slim.dq(tmp)}', mx5_rootfs_img],
                           capture_output=True, text=True, env=hostos.c_env())
            found = os.path.exists(tmp) and os.path.getsize(tmp) > 0
        if not found:
            if name == MX5_BOARD_OVERLAY:
                raise RuntimeError(
                    f"the MX5 2.7 rootfs has no /boot/{MX5_BOARD_OVERLAY} (the device-tree overlay for the "
                    f"revised az01b main board). Without it a revised MX5 would not start Flex Prime, so "
                    f"nothing is built. Use HeadRush's official MX5 2.7 updater.")
            report["boot_missing"].append(name); continue
        dst = f"/boot/{name}"
        mode, uid, gid = 0o100644, 0, 0
        if name in _KEEP_STOCK_OWNER_MODE:
            if stock_meta is None:
                stock_meta = slim.capture_metadata(mx5_rootfs_img)
            uid, gid, mode = stock_meta[src]
        lines = ([f'rm "{dst}"'] if _dbg_exists(slim_img, dst) else []) + [
            f'write {slim.dq(tmp)} "{dst}"', f'sif "{dst}" mode 0{mode:o}',
            f'sif "{dst}" uid {uid}', f'sif "{dst}" gid {gid}']
        slim._run_debugfs_script(slim_img, lines)
        report["boot_injected"].append(name)


def _dump_sha256(img, path, work):
    """SHA-256 of one file inside an ext4 image (None if it is not there)."""
    if not _dbg_exists(img, path):
        return None
    fd, tmp = tempfile.mkstemp(prefix="hrbootsha-", dir=work)
    os.close(fd)
    try:
        subprocess.run(["debugfs", "-R", f'dump "{path}" {slim.dq(tmp)}', img], capture_output=True, text=True, env=hostos.c_env())
        return hashlib.sha256(open(tmp, "rb").read()).hexdigest()
    finally:
        try: os.unlink(tmp)
        except OSError: pass


def assert_board_overlay_is_stock(img, mx5_rootfs_img, work):
    """FAIL unless /boot/rk3288-az01b.dtbo in `img` is byte-identical to the one in the MX5 2.7
    rootfs and has the same mode and owner."""
    p = f"/boot/{MX5_BOARD_OVERLAY}"
    want, got = _dump_sha256(mx5_rootfs_img, p, work), _dump_sha256(img, p, work)
    if want is None:
        raise RuntimeError(f"board overlay: the MX5 2.7 rootfs has no {p}.")
    if got != want:
        raise RuntimeError(f"board overlay: {p} in the image (sha256 {got}) is not the MX5 2.7 rootfs's own "
                           f"(sha256 {want}).")
    a, b = slim.capture_metadata(img).get(p), slim.capture_metadata(mx5_rootfs_img).get(p)
    if a != b:
        raise RuntimeError(f"board overlay: {p} has owner/mode {a} in the image, {b} in the MX5 2.7 rootfs.")


# ------------------------------------------------------------------ installer carving
def _extract_flex_rootfs(flex_installer, work):
    fimg = installer.extract_update_img(flex_installer, os.path.join(work, "flex"))
    fdata = open(fimg, "rb").read()
    if fdata[:4] != b"AZ0x":
        raise ValueError("expected a Flex (AZ0x) installer")
    ai = C.parse_az0x(fdata)
    bad = [f"{s.kind}#{s.index}" for s in ai.sections
           if s.sha256 and hashlib.sha256(s.data).hexdigest() != s.sha256]
    if bad:
        raise ValueError(f"Flex installer SHA-256 mismatch ({', '.join(bad)}); refusing to build")
    raw = lzma.decompress(C.az0x_payloads(ai)["rootfs"])
    rootfs_img = os.path.join(work, "flex-rootfs.img")
    open(rootfs_img, "wb").write(raw)
    return rootfs_img, hashlib.sha256(raw).hexdigest()

def _parse_mx5(mx5_installer, work):
    mimg = installer.extract_update_img(mx5_installer, os.path.join(work, "mx5"))
    data = open(mimg, "rb").read()
    mfi = C.parse_fdt(data)
    badm = [p.name for p in mfi.payloads
            if p.hash_algo == "sha1" and hashlib.sha1(p.xz_data).hexdigest() != p.hash_value]
    if badm:
        raise ValueError(f"MX5 installer SHA-1 mismatch ({', '.join(badm)}); refusing to build")
    compatible = mfi.compatible or "inmusic,hg04"
    dev = mfi.root_props.get("inmusic,devices")
    devices_hex = dev.hex() if dev else "0763301a"
    description = mfi.root_props.get("description", b"HG04 upgrade image").rstrip(b"\x00").decode()
    mx5_rootfs_img = mx5_rootfs_xz = None
    mrf = next((p for p in mfi.payloads if p.name == "rootfs"), None)
    if mrf is not None:
        mx5_rootfs_img = os.path.join(work, "mx5-rootfs.img")
        open(mx5_rootfs_img, "wb").write(mrf.decompress())
        # the payload as it is in the updater: the dual boot trial carries exactly these bytes
        mx5_rootfs_xz = os.path.join(work, "mx5-rootfs.xz")
        open(mx5_rootfs_xz, "wb").write(mrf.xz_data)
    return {"compatible": compatible, "devices_hex": devices_hex, "description": description,
            "mx5_rootfs_img": mx5_rootfs_img, "mx5_rootfs_xz": mx5_rootfs_xz,
            "sha256": hashlib.sha256(data).hexdigest()}


# ------------------------------------------------------------------ shared base build (cacheable)
def _build_base(flex_installer, mx5_installer, work, *, include_optional=False,
                strip_features=True, cache_dir=None, timer=None):
    """Produce the slimmed+neutralised+boot-injected+data-isolated(+feature-stripped) base rootfs
    and the build context. Cacheable (item 11): keyed on both installers' SHA-256 + BASE_VERSION +
    include_optional + strip_features; the cached bytes' SHA-256 is verified before use."""
    timer = timer or _Timer(enabled=False)
    with timer.step("extract Flex rootfs"):
        flex_rootfs_img, flex_sha = _extract_flex_rootfs(flex_installer, work)
    mx5 = None
    if mx5_installer:
        with timer.step("parse MX5 installer"):
            mx5 = _parse_mx5(mx5_installer, work)
    mx5_sha = mx5["sha256"] if mx5 else "none"

    ctx = {"flex_sha": flex_sha, "mx5": mx5,
           # "5.2.0", or "5.1" for the pinned 5.1 rootfs; any other rootfs is built as 5.2.0 always was
           "flex_version": _stage1.flex_version_of(flex_sha) or _stage1.DEFAULT_FLEX_VERSION,
           "compatible": mx5["compatible"] if mx5 else "inmusic,hg04",
           "devices_hex": mx5["devices_hex"] if mx5 else "0763301a",
           "description": mx5["description"] if mx5 else "HG04 upgrade image"}

    # cache lookup
    key = hashlib.sha256(
        f"{BASE_VERSION}|{flex_sha}|{mx5_sha}|opt={include_optional}|strip={strip_features}"
        .encode()).hexdigest()[:24]
    base_img = os.path.join(work, "base-rootfs.img")
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        cached = os.path.join(cache_dir, f"base-{key}.img")
        meta_f = cached + ".json"
        if os.path.exists(cached) and os.path.exists(meta_f):
            m = json.load(open(meta_f))
            with timer.step("verify cached base"):
                ok = recon.sha256_file(cached) == m.get("sha256")
            if ok:
                shutil.copyfile(cached, base_img)
                ctx["neutral"] = m.get("neutral", {})
                ctx["trim"] = m.get("trim", {})
                ctx["from_cache"] = True
                if timer.enabled:
                    print(f"  [cache] base hit {key} (verified)")
                return base_img, ctx
            elif timer.enabled:
                print(f"  [cache] base {key} failed hash check — rebuilding")

    report = {}
    with timer.step("slim (trim + resize)"):
        trim = slim.trim_in_place(flex_rootfs_img, base_img,
                                  include_optional=include_optional, empty_drum_kits=False)
    with timer.step("neutralise"):
        neutral = neutralize.neutralize(base_img)
    if mx5 and mx5["mx5_rootfs_img"]:
        with timer.step("inject MX5 boot files"):
            _inject_mx5_boot(base_img, mx5["mx5_rootfs_img"], work, neutral)
    else:
        neutral["boot_injected"], neutral["boot_missing"] = [], MX5_BOOT_FILES
    with timer.step("isolate data partition"):
        _iso = hybrid.isolate_data_partition(base_img)
    neutral["data_isolation"] = _iso
    if strip_features:
        with timer.step("ext4 feature parity (tune2fs)"):
            _stage1.match_stock_ext4_features(base_img, neutral)
    with timer.step("e2fsck base"):
        rc = subprocess.run(["e2fsck", "-fy", base_img], capture_output=True, text=True, env=hostos.c_env()).returncode
        if rc != 0:
            raise RuntimeError(f"e2fsck not clean after base edits (rc={rc})")
    # shared gates
    neutralize.assert_no_rbin(base_img)
    hybrid.assert_data_isolated(base_img, data_mp=_iso.get("data_mp"),
                                data_unit_base=ipath.basename(_iso.get("data_mount_unit", "")))
    if mx5 and mx5["mx5_rootfs_img"]:
        hybrid.assert_hybrid_boot_layout(base_img)
        assert_board_overlay_is_stock(base_img, mx5["mx5_rootfs_img"], work)
    if strip_features:
        _stage1.assert_ext4_feature_parity(base_img)

    ctx["neutral"], ctx["trim"], ctx["data_mp"] = neutral, trim, _iso.get("data_mp", "/data")
    ctx["from_cache"] = False
    if cache_dir:
        cached = os.path.join(cache_dir, f"base-{key}.img")
        shutil.copyfile(base_img, cached)
        json.dump({"sha256": recon.sha256_file(cached), "neutral": neutral, "trim": trim,
                   "base_version": BASE_VERSION},
                  open(cached + ".json", "w"))
        if timer.enabled:
            print(f"  [cache] base stored {key}")
    return base_img, ctx


# ------------------------------------------------------------------ per-mode finish
def _finish_mode(base_img, out_img, ctx, mode, *, make_update_img=True, timer=None,
                 swap_logo=False, logo_png=None):
    """Copy the base, apply the Stage 1 mode (diag/live), assert every gate, write the raw
    rootfs + a sidecar carrying the mode KIND, and (unless make_update_img is False) wrap an
    MX5 Update.img. Returns a report."""
    timer = timer or _Timer(enabled=False)
    data_mp = ctx.get("data_mp", "/data")
    mode_img = out_img + ".work.img"
    shutil.copyfile(base_img, mode_img)
    report = dict(ctx.get("neutral", {}))
    with timer.step(f"apply Stage 1 ({mode})"):
        _stage1.apply_stage1(mode_img, data_mp, mode, ctx["flex_sha"], report,
                             swap_logo=swap_logo, logo_png=logo_png, mx5=ctx.get("mx5"))
    with timer.step(f"e2fsck ({mode})"):
        rc = subprocess.run(["e2fsck", "-fy", mode_img], capture_output=True, text=True, env=hostos.c_env()).returncode
        if rc != 0:
            raise RuntimeError(f"e2fsck not clean after Stage 1 {mode} edits (rc={rc})")
    flex_version = ctx.get("flex_version") or _stage1.DEFAULT_FLEX_VERSION
    with timer.step(f"assert gates ({mode})"):
        _stage1.assert_stage1(mode_img, mode, swap_logo=swap_logo, logo_png=logo_png,
                              flex_version=flex_version)

    raw = open(mode_img, "rb").read()
    rootfs_out = out_img + ".rootfs.img"
    shutil.copyfile(mode_img, rootfs_out)
    extra = {"logo_swapped": bool(swap_logo)} if swap_logo else {}
    if flex_version != _stage1.DEFAULT_FLEX_VERSION:
        extra["flex_version"] = flex_version         # a note for people; the gate never reads it
    recon.write_flash_sidecar(rootfs_out, kind=STAGE1_KIND[mode], flash_ready=False,
                              extra=extra or None)

    update_img_mib = None
    if make_update_img:
        with timer.step(f"xz + wrap Update.img ({mode})"):
            xz = lzma.compress(raw, preset=6)
            payloads = [C.Payload(name="rootfs", description="Root filesystem",
                                  compression="xz", xz_data=xz)]
            img = C.build_mx5_image(ctx["compatible"], ctx["devices_hex"], payloads,
                                    description=ctx["description"])
            open(out_img, "wb").write(img)
            update_img_mib = len(img) / 2**20

    os.unlink(mode_img)
    return {"mode": mode, "kind": STAGE1_KIND[mode], "flex_version": flex_version,
            "out": out_img if make_update_img else None, "rootfs_img": rootfs_out,
            "rootfs_sha256": recon.sha256_file(rootfs_out), "rootfs_size": len(raw),
            "slim_raw_mib": len(raw) / 2**20, "update_img_mib": update_img_mib,
            "flash_ready": False, "report": report,
            "caveats": _stage1_caveats(mode, report, ctx)}


def _stage1_caveats(mode, report, ctx):
    neutral = ctx.get("neutral", {})
    common = [
        "NOT FLASH-READY on its own: flash-rootfs flashes a Stage 1 image only when the flash "
        "gate (--stock AND --flex) proves it is the official Flex rootfs plus ONLY the enumerated "
        "changes. The sidecar kind is per-image (diagnostic vs live).",
        f"EXT4 PARITY: the one extra feature (metadata_csum_seed) is stripped; the feature set now "
        f"matches stock. 256-byte inodes REMAIN (stock/0b were 128) — U-Boot mounted and booted a "
        f"256-byte-inode rootfs on the real MX5 (2026-12-20), so this is now PROVEN on hardware; "
        f"recovery is still footswitch 1+2 + a stock reflash.",
        f"usb.img SIZE min({_stage1.USB_CAP_MIB}, max({_stage1.USB_MIN_MIB}, free - {_stage1.USB_HEADROOM_MIB})) MiB; free-space START GATE refuses the app when "
        f"create_usb_img would (re)create usb.img and (free + released) < {_stage1.FREE_FLOOR_MIB} "
        f"MiB; OVERLAY FRESHENER wipes stale /etc,/var overlays on a build-id change.",
        "CONTROLLER-FLASH BLOCKED: no *.rbin; az01-update / az01-data-mkfs / az01config stubbed.",
        "DATA IS MOUNTED READ-WRITE and a /hybrid subfolder is created on it; a stock restore does "
        "NOT remove it (see docs).",
    ]
    if mode in _stage1.DIAG_MODES:
        common.insert(1,
            "DIAGNOSTIC image: the app is HELD; the read-only eMMC backup gadget exposes the "
            "extended probe (/dev/mali0, /dev/fb0, Mali gpuinfo, /proc/asound/seq/clients, the "
            "evil.service journal) as a 2nd read-only LUN; the probe bounded-waits for the HG04 "
            "card + the seq port; the data partition is reported DATA-LIVE and nothing is unmounted.")
    else:
        common.insert(1,
            "LIVE image: the app is ENABLED and owns the USB from the start; NO backup gadget / "
            "probe. A persistent, size-capped journal is kept — read it if the screen stays black "
            "by flashing the diagnostic image back (its read-only gadget exposes /var/log/journal).")
    return common


# ------------------------------------------------------------------ two-image Stage 1 build
@owned_work("hrstage1-")
def build_stage1(flex_installer, mx5_installer, out_diag, out_live, *, work=None,
                 include_optional=False, make_update_img=True, cache_dir=None, print_timings=True,
                 swap_logo=False, logo_png=None):
    """Build BOTH Stage 1 images from one slimmed base. Returns {'diag': ..., 'live': ...,
    'base': ..., 'timings': [...]}. Requires the MX5 installer (for the boot files + identity).

    swap_logo: replace the rootfs lock-screen logo with the bundled mx5-flex PNG (or logo_png) and
    inject the release-notes notice. It is an enumerated change the flash gate accounts for. The
    mx5-flex commands (build-stage1, the wizard and the ./mx5-flex front-end) always pass True as of
    v7.7; the low-level default stays OFF so a plain no-logo reference build is still possible."""
    if not mx5_installer:
        raise ValueError("Stage 1 needs the MX5 installer (for the boot files + HG04 identity).")
    timer = _Timer(enabled=print_timings)
    with timer.step("build base (slim once)"):
        base_img, ctx = _build_base(flex_installer, mx5_installer, work,
                                    include_optional=include_optional, strip_features=True,
                                    cache_dir=cache_dir, timer=timer)
    diag = _finish_mode(base_img, out_diag, ctx, "diag", make_update_img=make_update_img,
                        timer=timer, swap_logo=swap_logo, logo_png=logo_png)
    live = _finish_mode(base_img, out_live, ctx, "live", make_update_img=make_update_img,
                        timer=timer, swap_logo=swap_logo, logo_png=logo_png)
    return {"diag": diag, "live": live, "base_from_cache": ctx.get("from_cache", False),
            "flex_sha": ctx["flex_sha"], "flex_version": ctx.get("flex_version"),
            "timings": timer.report()}


@owned_work("hrstage1-")
def build_one(flex_installer, mx5_installer, out_img, mode, *, work=None,
              include_optional=False, make_update_img=False, cache_dir=None, print_timings=False,
              swap_logo=True, logo_png=None):
    """Build ONE Stage 1 image (just the slim base + the given mode) and return its report.
    Same pipeline and gates as build_stage1, but only the one mode is finished — the usability
    front-end uses this to build ONLY the live image for a normal install, and the
    diagnostic image for the diagnose flow. swap_logo defaults True: the MX5-flex lock-screen
    logo is always installed. Nothing is flashed."""
    if mode not in _stage1.MODES:
        raise ValueError(f"unknown Stage 1 mode {mode!r}")
    if not mx5_installer:
        raise ValueError("Stage 1 needs the MX5 installer (for the boot files + HG04 identity).")
    timer = _Timer(enabled=print_timings)
    base_img, ctx = _build_base(flex_installer, mx5_installer, work,
                                include_optional=include_optional, strip_features=True,
                                cache_dir=cache_dir, timer=timer)
    rep = _finish_mode(base_img, out_img, ctx, mode, make_update_img=make_update_img,
                       timer=timer, swap_logo=swap_logo, logo_png=logo_png)
    rep["base_from_cache"] = ctx.get("from_cache", False)
    rep["flex_sha"] = ctx["flex_sha"]
    return rep


# ------------------------------------------------------------------ flash gate (item 1)
def _hardlink_groups(img):
    """{inode: sorted([paths])} for every regular-file inode with >1 link in the image."""
    import collections
    ino_paths = collections.defaultdict(list)
    def walk(p):
        out = subprocess.run(["debugfs", "-R", f'ls -p "{p or "/"}"', img],
                             capture_output=True, text=True, env=hostos.c_env()).stdout
        for line in out.splitlines():
            f = line.split("/")
            if len(f) < 7 or not f[1].isdigit() or f[1] == "0" or not f[5]:
                continue
            ino, mode, name = int(f[1]), int(f[2], 8), f[5]
            if name in (".", ".."):
                continue
            full = f"{p}/{name}"; t = mode & 0o170000
            if t == 0o040000:
                walk(full)
            elif t == 0o100000:
                ino_paths[ino].append(full)
    walk("")
    return {i: sorted(ps) for i, ps in ino_paths.items() if len(ps) > 1}

def _say(progress, msg):
    """Flushed progress line (v7.2 review item 4) when progress output is requested."""
    if progress:
        print(f"  [gate] {msg}", flush=True)


@owned_work("hrs1gate-")
def assert_stage1_matches_reference(candidate_rootfs_img, flex_installer, mx5_installer, mode,
                                    work=None, progress=False, swap_logo=False, logo_png=None):
    """THE STAGE 1 FLASH GATE (v7.0 review item 1). Prove `candidate_rootfs_img` is the official
    Flex rootfs plus ONLY the enumerated slim/neutralise/boot/isolation/feature/Stage-1 changes —
    by rebuilding a reference from the user's OWN official installers and comparing them
    file-by-file (content SHA-256, mode, owner, xattrs, symlink target), then proving the hardlink
    structure of the untouched files still matches the OFFICIAL Flex rootfs (item: feature strip
    must not have disturbed contents/modes/owners/xattrs/hardlinks). Raises RuntimeError on ANY
    divergence. Requires --stock (mx5_installer) AND --flex (flex_installer). Deliberately slow;
    pass progress=True for flushed step output."""
    if mode not in _stage1.MODES:
        raise ValueError(f"unknown Stage 1 mode {mode!r}")
    # 1. the Flex baseline must be the pinned official rootfs
    _say(progress, "1/6 pinning the Flex installer (official rootfs SHA-256) …")
    flex_rootfs_img, flex_sha = _extract_flex_rootfs(flex_installer, os.path.join(work, "fx"))
    flex_version = _stage1.flex_version_of(flex_sha)
    if flex_version is None:
        raise RuntimeError(f"Stage 1 flash gate: the --flex installer's rootfs (sha256 {flex_sha}) is "
                           f"NOT the known-good official Flex 5.2.0 rootfs — refusing to use it as the "
                           f"comparison baseline.")
    if flex_version in _stage1.UNSUPPORTED_FLEX_VERSIONS:
        # An UNSUPPORTED version (Flex Prime 5.1) has NO reference gate. A reference rebuilt by
        # this code only proves "this code built it", and nobody has tested what this code builds
        # from 5.1 unless it is exactly the image that was tested. So the one and only way in is
        # an exact match with that version's OWN pinned known-good image.
        return _assert_unsupported_is_pinned(candidate_rootfs_img, mx5_installer, mode, flex_version,
                                             progress=progress)
    # 1b. PIN THE MX5 INSTALLER too (v7.1.2 review finding 2): its boot files (kernel/DTB) go into
    #     the reference, so a doctored MX5 installer could otherwise define the "known-good" image.
    #     Require its rootfs to be a known-good official stock MX5 rootfs, like the stock-restore path.
    _say(progress, "2/6 pinning the MX5 installer (known-good stock rootfs) …")
    mx5_sha, _mx5_size = backup.stock_rootfs_sha256(mx5_installer)
    if not recon.is_known_stock_rootfs(mx5_sha):
        raise RuntimeError(f"Stage 1 flash gate: the --stock installer's rootfs (sha256 {mx5_sha}) is "
                           f"NOT a known-good official MX5 rootfs — refusing to derive the reference's "
                           f"boot files + identity from an unpinned MX5 image.")
    # 2. rebuild the reference in the SAME mode from the official installers
    _say(progress, f"3/6 rebuilding the {mode} reference from the official installers (slow) …")
    base_img, ctx = _build_base(flex_installer, mx5_installer, os.path.join(work, "ref"),
                                strip_features=True)
    ref_rootfs = os.path.join(work, "ref-stage1.img")
    shutil.copyfile(base_img, ref_rootfs)
    _stage1.apply_stage1(ref_rootfs, ctx.get("data_mp", "/data"), mode, ctx["flex_sha"], {},
                         swap_logo=swap_logo, logo_png=logo_png, mx5=ctx.get("mx5"))
    subprocess.run(["e2fsck", "-fy", ref_rootfs], capture_output=True, text=True, env=hostos.c_env())
    _stage1.assert_stage1(ref_rootfs, mode, swap_logo=swap_logo, logo_png=logo_png)

    # 2b. the candidate's ext4 FEATURE SET must itself match stock exactly (v7.1.2 review finding 2):
    #     _walk_ext4 compares file contents/metadata, NOT the superblock, so without this a candidate
    #     with the risky feature left in (e.g. metadata_csum_seed) or an extra incompat feature would
    #     pass on tree alone. This is the same check the build runs; re-assert it on the candidate.
    _say(progress, "4/6 checking the candidate's ext4 feature set matches stock …")
    _stage1.assert_ext4_feature_parity(candidate_rootfs_img)

    return _assert_stage1_tree_matches(candidate_rootfs_img, ref_rootfs, flex_rootfs_img,
                                       progress=progress)


class UnsupportedVersionNotVerified(RuntimeError):
    """An image built from an unsupported Flex Prime version is not that version's pinned
    known-good image. str() is the plain sentence for the user; .why is the detail for the log."""
    def __init__(self, version, why):
        self.version, self.why = version, why
        super().__init__(unsupported_message(version))


def unsupported_message(version):
    return (f"Flex Prime {version} is unsupported, and this firmware could not be verified with this "
            f"version of the app. Nothing was installed. Use the official Flex Prime "
            f"{_stage1.DEFAULT_FLEX_VERSION} updater instead.")


def _assert_unsupported_is_pinned(candidate_rootfs_img, mx5_installer, mode, flex_version, progress=False):
    """The whole flash gate for an unsupported Flex Prime version: the MX5 installer is pinned as
    always, and the candidate must be EXACTLY that version's own pinned known-good image
    (knowngood.check: size, clean ext4, stock feature set, file tree, hardlinks). No fallback of
    any kind: a stale pin, a missing pin or any difference is a refusal."""
    from . import knowngood
    _say(progress, "2/3 pinning the MX5 installer (known-good stock rootfs) …")
    mx5_sha, _mx5_size = backup.stock_rootfs_sha256(mx5_installer)
    if not recon.is_known_stock_rootfs(mx5_sha):
        raise RuntimeError(f"Stage 1 flash gate: the --stock installer's rootfs (sha256 {mx5_sha}) is "
                           f"NOT a known-good official MX5 rootfs — refusing.")
    _say(progress, f"3/3 comparing with the pinned known-good Flex Prime {flex_version} {mode} image …")
    same, why = knowngood.check(candidate_rootfs_img, mode, version=flex_version)
    if not same:
        raise UnsupportedVersionNotVerified(flex_version, why)
    return True


def _assert_stage1_tree_matches(candidate_rootfs_img, ref_rootfs, flex_rootfs_img, progress=False):
    """The comparison core of the Stage 1 flash gate, split out so it can be exercised in CI on
    synthetic images (v7.1.2 review finding 1). Proves the candidate's file TREE equals the
    reference's (content/mode/owner/xattr/symlink + file set) and that the hardlink structure
    matches the reference AND preserves the official Flex rootfs's hardlink groups for untouched
    files. Raises RuntimeError on any divergence."""
    # 3. file-by-file tree compare candidate vs reference (content/mode/owner/xattr/symlink)
    _say(progress, "5/6 walking + comparing the candidate and reference file trees …")
    ref = backup._walk_ext4(ref_rootfs)
    got = backup._walk_ext4(candidate_rootfs_img)
    only_ref, only_got = sorted(set(ref) - set(got)), sorted(set(got) - set(ref))
    if only_ref or only_got:
        raise RuntimeError(
            "Stage 1 flash gate: the image is NOT the official Flex rootfs + only the enumerated "
            "changes — its file set differs from a freshly built reference. "
            + (f"Missing: {only_ref[:8]}. " if only_ref else "")
            + (f"UNEXPECTED: {only_got[:8]}. " if only_got else "")
            + "A tampered or wrong-mode image (e.g. a live image relabelled diagnostic) is refused.")
    diffs = sorted(p for p in ref if ref[p] != got[p])
    if diffs:
        raise RuntimeError(f"Stage 1 flash gate: the image differs from the reference at {diffs[:8]} "
                           f"(content or metadata mismatch) — refused.")

    _say(progress, "6/6 checking hardlink structure …")
    # 4. hardlinks: the candidate must match the reference AND preserve the OFFICIAL Flex rootfs's
    #    hardlink groups for every untouched file (the feature strip must not have collapsed them).
    cg, rg = _hardlink_groups(candidate_rootfs_img), _hardlink_groups(ref_rootfs)
    if {tuple(v) for v in cg.values()} != {tuple(v) for v in rg.values()}:
        raise RuntimeError("Stage 1 flash gate: hardlink structure differs from the reference "
                           "(a rebuild that collapsed hardlinks is refused).")
    official = backup._walk_ext4(flex_rootfs_img)
    off_groups = _hardlink_groups(flex_rootfs_img)
    cand_path_ino = {}  # rebuild path->inode for the candidate
    def _ino_map(img):
        import collections
        m = {}
        def walk(p):
            out = subprocess.run(["debugfs", "-R", f'ls -p "{p or "/"}"', img],
                                 capture_output=True, text=True, env=hostos.c_env()).stdout
            for line in out.splitlines():
                f = line.split("/")
                if len(f) < 7 or not f[1].isdigit() or f[1] == "0" or not f[5]:
                    continue
                ino, mode, name = int(f[1]), int(f[2], 8), f[5]
                if name in (".", ".."):
                    continue
                full = f"{p}/{name}"; t = mode & 0o170000
                if t == 0o040000:
                    walk(full)
                elif t == 0o100000:
                    m[full] = ino
        walk("")
        return m
    cand_path_ino = _ino_map(candidate_rootfs_img)
    for _ino, paths in off_groups.items():
        # only check groups whose members all survive unchanged in the candidate (same content)
        if all(p in got and p in official and got[p].get("sha256") == official[p].get("sha256")
               for p in paths):
            inodes = {cand_path_ino.get(p) for p in paths if p in cand_path_ino}
            if len(inodes) != 1:
                raise RuntimeError(f"Stage 1 flash gate: hardlinked-in-Flex paths {paths[:4]} are no "
                                   f"longer a single inode in the image — the feature strip/build must "
                                   f"preserve the official Flex rootfs's hardlinks.")
    return True


# ------------------------------------------------------------------ legacy plain hybrid
@owned_work("hrbuild-")
def build_slim_hybrid(flex_installer: str, out_img: str, mx5_installer: str | None = None,
                      include_optional=False, work=None):
    """The original single-image hybrid repack (no Stage 1 wiring, features NOT stripped,
    not flash-ready). Kept for inspection; the flashable Stage 1 images come from build_stage1."""
    base_img, ctx = _build_base(flex_installer, mx5_installer, work,
                                include_optional=include_optional, strip_features=False)
    raw = open(base_img, "rb").read()
    xz = lzma.compress(raw, preset=6)
    payloads = [C.Payload(name="rootfs", description="Root filesystem", compression="xz", xz_data=xz)]
    img = C.build_mx5_image(ctx["compatible"], ctx["devices_hex"], payloads, description=ctx["description"])
    open(out_img, "wb").write(img)
    rootfs_out = out_img + ".rootfs.img"
    shutil.copyfile(base_img, rootfs_out)
    recon.write_flash_sidecar(rootfs_out, kind="hybrid-rootfs", flash_ready=False)
    return {"out": out_img, "rootfs_img": rootfs_out,
            "rootfs_sha256": recon.sha256_file(rootfs_out), "rootfs_size": len(raw),
            "neutralize": ctx.get("neutral", {}), "flash_ready": False,
            "slim_raw_mib": len(raw) / 2**20, "xz_mib": len(xz) / 2**20,
            "update_img_mib": len(img) / 2**20,
            "caveats": ["Study image only (no Stage 1 wiring); not flash-ready."]}
