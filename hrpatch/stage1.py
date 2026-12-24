"""
Stage 1 for the full slim Flex hybrid. Two images are produced from ONE slimmed base
(build.build_stage1): a DIAGNOSTIC image and a LIVE image, each with its own sidecar KIND, hash,
review and flash gate (the author's v7.0 review, final decision). Everything runs in place via debugfs,
non-root; the base is the proven slim + neutralise + boot-inject + data-isolate pipeline (Flex
6.1 kernel + HG04 DTB), with the one extra ext4 feature stripped to match stock's layout.

Shared (both images):
  * usb.img SIZE min(256, max(48, free - 128)) MiB in /usr/Evil/Scripts/create_usb_img (groundwork §5).
  * FREE-SPACE START GATE az01-hybrid-usb-guard (groundwork §5/flag 4): refuses to start the app
    when create_usb_img would (re)create usb.img and (free + space the old image would release)
    < 144 MiB — so it can't spin in the losetup loop — and says so on the MX5's screen. It accounts for runevil deleting usb.img
    when new_usb_flag is missing (v7.0 review item 4).
  * OVERLAY FRESHENER az01-hybrid-overlay-fresh: wipes the /etc,/var overlay upper/work dirs when
    the image's build-id changes, so the diagnostic boot's overlays can't bleed into the live
    boot or a later build (v7.0 review item 6).
  * ext4 feature parity: metadata_csum_seed (the only feature Flex has that stock/0b lacked) is
    stripped, so U-Boot sees the feature set it has already booted. (256-byte inodes remain — see
    docs; the first diagnostic flash is also the first U-Boot test of 256-byte inodes.)
  * Controller-flash block (no *.rbin; az01-update / az01-data-mkfs / az01config stubbed).

DIAGNOSTIC image (kind stage1-diag-rootfs): the app (evil.service) is HELD (enable link dropped)
so it can't grab the USB gadget; the read-only eMMC backup gadget owns the UDC and exposes the
extended Stage 1 probe (pass/fail per part, the main board az01/az01b and the eMMC timing,
/dev/mali0, /dev/fb0, Mali gpuinfo, /proc/asound/seq/clients, input devices, the evil.service
journal, the kernel log) as an extra read-only LUN: a 1 MiB disk holding a FAT volume
(MX5REPORT) with REPORT.TXT, which a Mac or PC mounts by itself (hrpatch/fatimg.py). The data partition is LEFT
MOUNTED and reported DATA-LIVE (nothing is unmounted — v7.0 review item 3). The probe bounded-
waits for the HG04 card + the seq port before reading (independent-review item b).

LIVE image (kind stage1-live-rootfs): the app is ENABLED and owns the USB gadget from the start;
NO backup gadget, NO probe. A persistent, size-capped systemd journal is configured so that if
the app hangs or the screen stays black, the journal survives — read it by flashing the
diagnostic image back (its read-only backup gadget exposes /var/log/journal on the data
partition). See docs.
"""
from __future__ import annotations
import os, re, subprocess, hashlib, tempfile
from . import hostos
from . import ipath
from . import slim, hybrid, neutralize, backup, stage0, loopdio

ASSETS = os.path.join(os.path.dirname(__file__), "assets")

# the official Flex Prime 5.2.0 rootfs (carved from the official installer) — the baseline the
# flash gate rebuilds the reference from. (Matches the Stage 1 groundwork report.)
KNOWN_FLEX_ROOTFS_SHA256 = "4190eafbbdbc7b72cd2e013a927c474ae2324b380bd7909a6dc16c26bebbafa7"

# The official Flex Prime 5.1 rootfs (updater "5.1.0", build jenkins-…-37962), carved from HeadRush's
# own Mac and Windows updaters, which hold the same rootfs:
#   https://cdn.inmusicbrands.com/Software/SGEE/51/HeadRush%20Flex%20Prime%205.1.0%20Firmware%20Updater%20-%20Mac.zip
#       sha256 2d21ace09a1ca781490258d77194eb3581435fd62cd4fb7a29d97923898b341f
#   https://cdn.inmusicbrands.com/Software/SGEE/51/HeadRush%20Flex%20Prime%205.1.0%20Firmware%20Updater%20-%20Win.exe.zip
#       sha256 0f34886d045e1640077a642e9844ec68e6241e1d5b80322076d8f96c0af9cc2a
# 5.1 is UNSUPPORTED ("tested once, your mileage may vary"): it is accepted when someone brings its
# updater, it is never advertised, and 5.2.0 stays the default and the version named everywhere.
# A 5.1 image is flashed ONLY when it is exactly the pinned known-good 5.1 image
# (knowngood.KNOWN_GOOD_BY_VERSION["5.1"]); there is no reference-rebuild gate for it.
KNOWN_FLEX_51_ROOTFS_SHA256 = "b199770cf4abd947114c5932bdbbe49045d07144a6f5be1e4ec6bca3092884a2"

DEFAULT_FLEX_VERSION = "5.2.0"
UNSUPPORTED_FLEX_VERSIONS = ("5.1",)


def flex_version_of(sha256: str):
    """The Flex Prime version a rootfs SHA-256 IS, for building and for the flash gate: "5.2.0",
    "5.1", or None for anything that is not one of the exact known rootfs images. Read from the
    module's pins at call time (the tests pin a made-up rootfs for the length of a test). If the
    two pins were ever the same value, nothing is known: a build must never be taken for both."""
    s = (sha256 or "").lower()
    v52, v51 = KNOWN_FLEX_ROOTFS_SHA256.lower(), KNOWN_FLEX_51_ROOTFS_SHA256.lower()
    if not s or v52 == v51:
        return None
    if s == v52:
        return DEFAULT_FLEX_VERSION
    if s == v51:
        return "5.1"
    return None


def flex_rootfs_sha256_of(version: str):
    """The pinned rootfs SHA-256 of a known version (None for an unknown one)."""
    return {DEFAULT_FLEX_VERSION: KNOWN_FLEX_ROOTFS_SHA256, "5.1": KNOWN_FLEX_51_ROOTFS_SHA256}.get(version)


def identified_flex_version(sha256: str):
    """The version installer identification shows for a Flex rootfs SHA-256: the two pins above, or
    "5.2.0" for a hash registered for identification (register_known_flex_rootfs). None: unknown."""
    v = flex_version_of(sha256)
    if v:
        return v
    return DEFAULT_FLEX_VERSION if is_known_flex_rootfs(sha256) else None


# Accepted Flex-rootfs hashes for INSTALLER IDENTIFICATION ONLY (the friendly "Flex Prime
# 5.2.0 - OK" label). Starts with the one pinned value; AUGMENTABLE so tests can register a
# synthetic installer's hash. This does NOT relax the flash gate: build.assert_stage1_matches_reference
# still requires the exact KNOWN_FLEX_ROOTFS_SHA256, so identification is cosmetic, never a trust path.
_ACCEPTED_FLEX_ROOTFS_SHA256 = {KNOWN_FLEX_ROOTFS_SHA256}

def register_known_flex_rootfs(sha256: str) -> None:
    """Add a Flex-rootfs SHA-256 that installer identification will label 'Flex Prime 5.2.0'
    (tests / an independently verified release). Identification only — not a flash trust anchor."""
    _ACCEPTED_FLEX_ROOTFS_SHA256.add((sha256 or "").lower())

def is_known_flex_rootfs(sha256: str) -> bool:
    return (sha256 or "").lower() in {h.lower() for h in _ACCEPTED_FLEX_ROOTFS_SHA256}

# --- usb.img cap --------------------------------------------------------------------
CREATE_USB_IMG = "/usr/Evil/Scripts/create_usb_img"
# Flex's own script sizes its USB transfer image as (free - 500 MiB), which an MX5 whose STOCK
# usb.img is fully allocated (2600 MiB of a 3.1 GB data partition: about 280 MiB left) can never
# satisfy. The hybrid's image is sized to what is there instead, and a small USB drive is
# preferred over not starting at all:
#     size = min(USB_CAP_MIB, max(USB_MIN_MIB, free - USB_HEADROOM_MIB))
#     no image (and the guard holds the app back) only when free - size < USB_RESERVE_MIB,
#     i.e. when free < FREE_FLOOR_MIB = USB_MIN_MIB + USB_RESERVE_MIB
# "free" is df -m -P column 4 (what a non-root user may use), as in the stock line.
# USB_MIN_MIB: what Flex 2.1.0's own start puts on a new USB drive is about 26.2 MiB in the 1 KiB
# clusters create_usb_img formats with: the preset archives /usr/Evil/Content/*.tar.xz unpacked
# (1227 files, 8.2 MiB; runevil's unpack_presets_once), the Practice Tool track (10.1 MiB;
# copy_file_once), the factory Impulse Responses (364 files, 7.8 MiB; restored by the app) and
# the lock screen logo. exFAT itself takes 3 MiB of the image (1 MiB before the partition, 2 MiB
# before the first cluster): a 32 MiB image holds 29.0 MiB, which would leave under 3 MiB for
# the user's own rigs; a 48 MiB image holds 45.0 MiB.
# USB_RESERVE_MIB: what Flex keeps on the data partition besides the image: /data/Evil (evil.db
# 2.5 MiB as shipped, spicecache, settings; about 10 MB measured), the /etc and /var overlays
# (about 33 MB measured, journal included), the live journal (capped at JOURNAL_MAX_MIB) and the
# kept journal of earlier starts (capped at the same).
# The STOCK usb.img (outside the hybrid folder) is never touched: 2.7 needs it after a Revert.
USB_CAP_MIB = 256
USB_HEADROOM_MIB = 128
USB_MIN_MIB = 48
USB_RESERVE_MIB = 96
FREE_FLOOR_MIB = USB_MIN_MIB + USB_RESERVE_MIB          # 144: below it the app is held back, visibly
_CAP_ANCHOR_RE = re.compile(r"^\s*img_mb_size=\$\(expr\s+\$total_free\s*-\s*500\)")
# What Flex's own files already take of that reserve counts as free, in the guard and here alike
# (the guard's `credit` prints it; see the guard's own description): without it every start that
# the guard refused made the next one less likely to pass.
USB_CREDIT_CAP_MIB = 48                                 # two journals of JOURNAL_MAX_MIB + 16 MiB of overlay
_CAP_LINES = (
    # this file is SOURCED by runevil, so it must `return`, never `exit` (that would end runevil)
    'az01_own=$("${AZ01_USB_GUARD:-/usr/local/sbin/az01-hybrid-usb-guard.sh}" credit 2>/dev/null); case "$az01_own" in \'\'|*[!0-9]*) az01_own=0 ;; esac; '
    'total_free=$(expr $total_free + $az01_own)   # hybrid credit (hrpatch Stage 1): what Flex\'s own files already take counts as free, as in the guard',
    f'[ "$total_free" -ge {FREE_FLOOR_MIB} ] 2>/dev/null || {{ echo "create_usb_img: $total_free MiB free is too little for a USB image '
    f'({USB_MIN_MIB} MiB + {USB_RESERVE_MIB} MiB for Flex itself); not creating one"; return 0 2>/dev/null || exit 0; }}   # hybrid floor (hrpatch Stage 1)',
    f'img_mb_size=$(expr $total_free - {USB_HEADROOM_MIB})   # hybrid headroom (hrpatch Stage 1): keep {USB_HEADROOM_MIB} MiB free, not 500',
    f'[ "$img_mb_size" -gt {USB_CAP_MIB} ] && img_mb_size={USB_CAP_MIB}   # hybrid cap (hrpatch Stage 1)',
    f'[ "$img_mb_size" -lt {USB_MIN_MIB} ] && img_mb_size={USB_MIN_MIB}   # hybrid minimum (hrpatch Stage 1): a small USB drive rather than none',
)
_CAP_MARK = f"img_mb_size={USB_CAP_MIB}   # hybrid cap"

# --- free-space start gate ----------------------------------------------------------
USB_GUARD_PATH = "/usr/local/sbin/az01-hybrid-usb-guard.sh"
USB_GUARD_ASSET = "az01-hybrid-usb-guard.sh"
USB_GUARD_SERVICE = "az01-hybrid-usb-guard.service"
APP_UNIT = "evil.service"
GUARD_DROPIN = f"/etc/systemd/system/{APP_UNIT}.d/10-az01-usb-guard.conf"

# --- overlay freshener (both images) ------------------------------------------------
OVL_FRESH_PATH = "/usr/local/sbin/az01-hybrid-overlay-fresh.sh"
OVL_FRESH_ASSET = "az01-hybrid-overlay-fresh.sh"
OVL_FRESH_SERVICE = "az01-hybrid-overlay-fresh.service"
BUILD_ID_PATH = "/usr/lib/az01/hybrid-build-id"

# --- diagnostic probe + backup gadget LUN -------------------------------------------
STAGE1_PROBE_PATH = "/usr/local/sbin/az01-stage1-probe.sh"
STAGE1_PROBE_ASSET = "az01-stage1-probe.sh"
STAGE1_PROBE_SERVICE = "az01-stage1-probe.service"
PROBE_LUN_FILE = stage0.PROBE_LUN_FILE
BACKUP_SERVICE = stage0.BACKUP_SERVICE
STAGE1_PROBE_DROPIN = f"/etc/systemd/system/{BACKUP_SERVICE}.d/10-az01-stage1-probe.conf"
# The report disk's template: a 1 MiB image holding a FAT12 volume (label MX5REPORT) with a
# pre-allocated REPORT.TXT, made by hrpatch/fatimg.py (fixed bytes, the same on every platform).
# The probe copies it and overwrites the file's data area in place.
REPORT_TEMPLATE_PATH = "/usr/lib/az01/report-template.img"

# --- live persistent journal --------------------------------------------------------
JOURNALD_DROPIN = "/etc/systemd/journald.conf.d/10-az01-stage1.conf"
JOURNAL_MAX_MIB = 16
JOURNAL_KEEP_FREE_MIB = 8
JOURNAL_FILE_MIB = 4
_JOURNALD_DROPIN_BODY = (
    "# Stage 1 LIVE: keep a persistent, size-capped journal so a hung app / black screen still\n"
    "# leaves a record. Read it by flashing the diagnostic image back (its read-only backup\n"
    "# gadget exposes /var/log/journal on the data partition).\n"
    "[Journal]\n"
    "Storage=persistent\n"
    f"SystemMaxUse={JOURNAL_MAX_MIB}M\n"
    # The cap must be the ONLY limit, and a hard one. journald also keeps SystemKeepFree free
    # (15% of the filesystem by default, about 475 MiB of the data partition): on an MX5 with
    # little free space that would leave it almost nothing to write to, on exactly the units whose
    # journal is needed. The space is accounted for instead: the journal's cap is part of the
    # USB_RESERVE_MIB that create_usb_img always leaves free. Small files, so rotation (where the cap
    # is enforced) happens often, also with the rate limit off.
    f"SystemKeepFree={JOURNAL_KEEP_FREE_MIB}M\n"
    f"SystemMaxFileSize={JOURNAL_FILE_MIB}M\n"
    "RuntimeMaxUse=16M\n"
    "MaxRetentionSec=0\n"
    # The app logs thousands of lines while it starts, and journald's default rate limit then
    # drops them ("Suppressed 21814 messages from evil.service"): exactly the lines that say what
    # the start did. No rate limit; the size cap above still bounds the journal.
    "RateLimitIntervalSec=0\n"
    "RateLimitBurst=0\n"
    # Write to the disk every 5 s (the default is 5 minutes), so a hard freeze or a pulled plug
    # still leaves the last lines.
    "SyncIntervalSec=5s\n"
)

# ext4 features stock/0b carried; anything beyond this (Flex adds metadata_csum_seed) is stripped
STOCK_EXT4_FEATURES = frozenset({
    "dir_index", "dir_nlink", "ext_attr", "extent", "extra_isize", "filetype", "flex_bg",
    "huge_file", "large_file", "metadata_csum", "resize_inode", "sparse_super"})

MODES = ("diag", "live", "trial")
# The modes that are the hardware test: "diag" is the test itself, "trial" is the same test plus
# the dual boot trial (dualboot.py). Everything said about the test image holds for both.
DIAG_MODES = ("diag", "trial")


# ---------------------------------------------------------------- usb.img cap
def cap_usb_img(img: str, report: dict, cap_mib: int = USB_CAP_MIB):
    """Insert the hybrid usb.img cap line into create_usb_img, right after the
    `img_mb_size=$(expr $total_free - 500)` line. Idempotent. FAILS if create_usb_img or its
    anchor line is absent — the cap must not silently no-op."""
    if not hybrid._exists(img, CREATE_USB_IMG):
        raise RuntimeError(f"usb.img cap: {CREATE_USB_IMG} not found in the Flex rootfs.")
    body = hybrid._cat(img, CREATE_USB_IMG)
    if _CAP_MARK in body:
        report.setdefault("changes", []).append(f"usb.img cap: already present in {CREATE_USB_IMG}")
        report["usb_cap_mib"] = cap_mib
        return
    out, inserted = [], False
    for line in body.splitlines():
        out.append(line)
        if not inserted and _CAP_ANCHOR_RE.match(line):
            indent = line[:len(line) - len(line.lstrip())]
            out.extend(indent + l for l in _CAP_LINES)
            inserted = True
    if not inserted:
        raise RuntimeError(f"usb.img cap: could not find the `img_mb_size=$(expr $total_free - 500)` "
                           f"anchor in {CREATE_USB_IMG} — the script changed; refusing to build.")
    meta = slim.capture_metadata(img)
    uid, gid, mode = meta[CREATE_USB_IMG]
    hybrid._write_file(img, CREATE_USB_IMG, "\n".join(out) + "\n", mode=mode, uid=uid, gid=gid)
    report.setdefault("changes", []).append(
        f"usb.img size: min({cap_mib}, max({USB_MIN_MIB}, free - {USB_HEADROOM_MIB})) MiB, none below {FREE_FLOOR_MIB} free, added to {CREATE_USB_IMG}")
    report["usb_cap_mib"] = cap_mib


def assert_usb_img_capped(img: str, cap_mib: int = USB_CAP_MIB):
    body = hybrid._cat(img, CREATE_USB_IMG)
    lines = body.splitlines()
    for i, line in enumerate(lines):
        if _CAP_ANCHOR_RE.match(line):
            if [l.strip() for l in lines[i + 1:i + 1 + len(_CAP_LINES)]] == list(_CAP_LINES) and cap_mib == USB_CAP_MIB:
                return
            raise RuntimeError(f"usb.img cap: the size lines (free - {USB_HEADROOM_MIB}, at most {cap_mib}, at least "
                               f"{USB_MIN_MIB}, none below {FREE_FLOOR_MIB} free) do not follow the $total_free-500 line in {CREATE_USB_IMG}.")
    raise RuntimeError(f"usb.img cap: the $total_free-500 anchor is missing from {CREATE_USB_IMG}.")


# ---------------------------------------------------------------- free-space start gate
_GUARD_SERVICE_BODY = (
    "[Unit]\n"
    "Description=Stage 1: hold the app back when there is no room for its USB image, and say so on the screen\n"
    "DefaultDependencies=no\n"
    f"After={hybrid.BIND_SERVICE} local-fs.target\n"
    f"Before={APP_UNIT}\n"
    "[Service]\n"
    "Type=oneshot\n"
    "RemainAfterExit=yes\n"
    "Environment=AZ01_DATA_MP={data_mp}\n"
    "Environment=AZ01_USB_IMG={usb_img}\n"
    "Environment=AZ01_USB_FLAG={usb_flag}\n"
    f"Environment=AZ01_FREE_FLOOR_MIB={FREE_FLOOR_MIB}\n"
    f"ExecStart={USB_GUARD_PATH}\n"
    "TimeoutStartSec=60\n"
    "TimeoutStopSec=5\n"
)
_GUARD_DROPIN_BODY = (
    "[Unit]\n"
    f"Requires={USB_GUARD_SERVICE}\n"
    f"After={USB_GUARD_SERVICE}\n"
)


def install_usb_guard(img: str, data_mp: str, report: dict):
    usb_img = data_mp.rstrip("/") + "/Evil/usb.img"
    usb_flag = data_mp.rstrip("/") + "/Evil/new_usb_flag"
    guard = open(os.path.join(ASSETS, USB_GUARD_ASSET)).read()
    hybrid._write_file(img, USB_GUARD_PATH, guard, mode=0o100755)
    hybrid._write_file(img, f"/etc/systemd/system/{USB_GUARD_SERVICE}",
                       _GUARD_SERVICE_BODY.format(data_mp=data_mp, usb_img=usb_img, usb_flag=usb_flag))
    hybrid._mkdir_p(img, ipath.dirname(GUARD_DROPIN))
    hybrid._write_file(img, GUARD_DROPIN, _GUARD_DROPIN_BODY)
    report.setdefault("changes", []).append(
        f"usb guard: {USB_GUARD_SERVICE} (Before {APP_UNIT}; floor {FREE_FLOOR_MIB} MiB on {data_mp})")


def assert_usb_guard(img: str):
    meta = slim.capture_metadata(img)
    paths = set(meta)
    for p in (USB_GUARD_PATH, f"/etc/systemd/system/{USB_GUARD_SERVICE}", GUARD_DROPIN):
        if p not in paths:
            raise RuntimeError(f"usb guard: missing {p}.")
    svc = hybrid._cat(img, f"/etc/systemd/system/{USB_GUARD_SERVICE}")
    if f"Before={APP_UNIT}" not in svc or USB_GUARD_PATH not in svc:
        raise RuntimeError("usb guard: the guard service does not run Before evil.service / ExecStart the script.")
    drop = hybrid._cat(img, GUARD_DROPIN)
    if f"Requires={USB_GUARD_SERVICE}" not in drop or f"After={USB_GUARD_SERVICE}" not in drop:
        raise RuntimeError("usb guard: evil.service drop-in does not Requires=/After= the guard.")


# ---------------------------------------------------------------- overlay freshener + build id
_OVL_FRESH_SERVICE_BODY = (
    "[Unit]\n"
    "Description=Stage 1: wipe stale /etc,/var overlay dirs when the image build-id changes\n"
    "DefaultDependencies=no\n"
    f"After={hybrid.BIND_SERVICE}\n"
    # BEFORE the overlay setup + mounts so it wipes before they are (re)created
    "Before=overlayfs-setup.service etc.mount var.mount local-fs.target\n"
    "[Service]\n"
    "Type=oneshot\n"
    "RemainAfterExit=yes\n"
    "Environment=AZ01_DATA_MP={data_mp}\n"
    f"ExecStart={OVL_FRESH_PATH}\n"
    "TimeoutStartSec=30\n"
    "TimeoutStopSec=5\n"
    "[Install]\n"
    "WantedBy=local-fs.target\n"
)


def write_build_id(img: str, build_id: str, report: dict):
    hybrid._mkdir_p(img, ipath.dirname(BUILD_ID_PATH))
    hybrid._write_file(img, BUILD_ID_PATH, build_id + "\n", mode=0o100644)
    report["build_id"] = build_id


def install_overlay_freshener(img: str, data_mp: str, report: dict):
    fresh = open(os.path.join(ASSETS, OVL_FRESH_ASSET)).read()
    hybrid._write_file(img, OVL_FRESH_PATH, fresh, mode=0o100755)
    hybrid._write_file(img, f"/etc/systemd/system/{OVL_FRESH_SERVICE}",
                       _OVL_FRESH_SERVICE_BODY.format(data_mp=data_mp))
    hybrid._mkdir_p(img, "/etc/systemd/system/local-fs.target.wants")
    hybrid._symlink(img, f"/etc/systemd/system/local-fs.target.wants/{OVL_FRESH_SERVICE}",
                    f"../{OVL_FRESH_SERVICE}")
    report.setdefault("changes", []).append(
        f"overlay freshener: {OVL_FRESH_SERVICE} (After {hybrid.BIND_SERVICE}, Before the overlays; "
        f"wipes /etc,/var overlay dirs on a build-id change)")


def assert_overlay_freshener(img: str):
    meta = set(slim.capture_metadata(img))
    for p in (OVL_FRESH_PATH, f"/etc/systemd/system/{OVL_FRESH_SERVICE}",
              f"/etc/systemd/system/local-fs.target.wants/{OVL_FRESH_SERVICE}", BUILD_ID_PATH):
        if p not in meta:
            raise RuntimeError(f"overlay freshener: missing {p}.")
    svc = hybrid._cat(img, f"/etc/systemd/system/{OVL_FRESH_SERVICE}")
    if f"After={hybrid.BIND_SERVICE}" not in svc or "Before=" not in svc:
        raise RuntimeError("overlay freshener: not ordered After the data bind and Before the overlays.")


# ---------------------------------------------------------------- ext4 feature parity (item 9)
def match_stock_ext4_features(img: str, report: dict):
    """Strip every ext4 feature the stock/0b rootfs did NOT carry (in practice just
    metadata_csum_seed) so U-Boot sees the feature set it has already booted. 256-byte inodes
    remain (inode size is read from the superblock, not a feature flag; can't be changed without a
    rebuild that would collapse the 712 hardlinks). Runs e2fsck after and verifies parity."""
    slim._ensure_tools_path()
    import shutil as _sh
    if not _sh.which("tune2fs"):
        raise RuntimeError("tune2fs not found (brew install e2fsprogs) — needed to match stock's ext4 features.")
    cur = slim.ext4_features(img)
    extra = sorted(cur - STOCK_EXT4_FEATURES)
    # the author's check 1: remove via tune2fs (NOT by editing the flag) so checksums stay valid.
    for feat in extra:
        r = subprocess.run(["tune2fs", "-O", f"^{feat}", img], capture_output=True, text=True, env=hostos.c_env())
        if r.returncode != 0:
            raise RuntimeError(f"ext4 feature parity: could not strip {feat!r}:\n{r.stdout}\n{r.stderr}")
    # then require a CLEAN read-only check (e2fsck -fn, rc 0) ...
    rc = subprocess.run(["e2fsck", "-fn", img], capture_output=True, text=True, env=hostos.c_env())
    if rc.returncode != 0:
        raise RuntimeError(f"ext4 feature parity: e2fsck -fn not clean after stripping {extra} "
                           f"(rc={rc.returncode}):\n{rc.stdout[-400:]}")
    # ... and an EXACT match to stock's feature list.
    now = slim.ext4_features(img)
    if now != set(STOCK_EXT4_FEATURES):
        raise RuntimeError(f"ext4 feature parity: feature set does not match stock exactly after "
                           f"stripping. extra={sorted(now - STOCK_EXT4_FEATURES)} "
                           f"missing={sorted(set(STOCK_EXT4_FEATURES) - now)}.")
    report.setdefault("changes", []).append(
        f"ext4 feature parity: stripped {extra or '(none)'} via tune2fs; e2fsck -fn clean; feature "
        f"set == stock (inode size kept at {slim.ext4_inode_size(img)}).")
    report["ext4_features"] = sorted(now)
    report["ext4_stripped"] = extra


def assert_ext4_feature_parity(img: str):
    """the author's check 1 (verify side): the feature set EXACTLY matches stock's (not merely a subset)."""
    now = slim.ext4_features(img)
    if now != set(STOCK_EXT4_FEATURES):
        raise RuntimeError(f"ext4 feature parity: feature set != stock. "
                           f"extra={sorted(now - STOCK_EXT4_FEATURES)} "
                           f"missing={sorted(set(STOCK_EXT4_FEATURES) - now)} "
                           f"(U-Boot 2016.05 may refuse an unknown incompat feature).")


# ---------------------------------------------------------------- controller-flash block (+ az01config)
def assert_controller_flash_blocked(img: str):
    """Re-assert the controller-flash safety: NO *.rbin, and az01-update / az01-data-mkfs /
    az01config stubbed (az01config writes board config to an eMMC partition that is U-Boot on the
    MX5 — independent-review item a). Any present-but-unstubbed one fails the build."""
    neutralize.assert_no_rbin(img)
    meta = slim.capture_metadata(img)
    for stem in ("az01-update", "az01-data-mkfs", "az01config"):
        for p in [p for p in meta if ipath.basename(p) == stem and (meta[p][2] & 0o170000) == 0o100000]:
            data = subprocess.run(["debugfs", "-R", f'cat "{p}"', img],
                                  capture_output=True, text=True, env=hostos.c_env()).stdout
            if "neutralised by hrpatch" not in data:
                raise RuntimeError(f"Stage 1 controller block: {p} is not stubbed (expected the hrpatch no-op).")


# ---------------------------------------------------------------- diagnostic image
_STAGE1_PROBE_SERVICE_BODY = (
    "[Unit]\n"
    "Description=Stage 1 diagnostic: collect GPU/display/ALSA-seq/journal diagnostics into the probe LUN\n"
    "DefaultDependencies=no\n"
    "After=local-fs.target sysinit.target\n"
    "[Service]\n"
    "Type=oneshot\n"
    f"ExecStart={STAGE1_PROBE_PATH}\n"
    # the probe bounded-waits for the late card/seq, so give it room; still no `timeout` command.
    "TimeoutStartSec=180\n"
    "TimeoutStopSec=5\n"
)
GADGET_PRODUCT = "HeadRush MX5 hardware test report"       # the USB product string
GADGET_CONFIG = "hardware test"
GADGET_INQ = "HeadRushMX5 internal RO"                      # internal storage, read-only: "MX5 internal RO"
REPORT_LUN_INQ = "HeadRushMX5 test report"                  # the report disk: "MX5 test report"
_STAGE1_PROBE_DROPIN_BODY = (
    "[Unit]\n"
    f"Wants={STAGE1_PROBE_SERVICE}\n"
    f"After={STAGE1_PROBE_SERVICE}\n"
    "[Service]\n"
    f"Environment=AZ01_EXTRA_LUN_FILE={PROBE_LUN_FILE}\n"
    # the Flex data partition is LEFT MOUNTED (nothing is unmounted); report DATA-LIVE honestly.
    "Environment=AZ01_FORCE_DATA_LIVE=1\n"
    # What the user SEES of this gadget is named for the hardware test, not for a backup: macOS
    # shows the USB product string in "Allow accessory to connect?", and the inquiry strings are
    # the disks' names in Disk Utility (8 characters of vendor, then at most 16 of product).
    f'Environment="AZ01_GADGET_PRODUCT={GADGET_PRODUCT}"\n'
    f'Environment="AZ01_GADGET_CONFIG={GADGET_CONFIG}"\n'
    f'Environment="AZ01_GADGET_INQ={GADGET_INQ}"\n'
    f'Environment="AZ01_EXTRA_LUN_INQ={REPORT_LUN_INQ}"\n'
)


def _install_backup_gadget(img: str, report: dict):
    for dst, _a, _m in backup.ADDED_FILES:
        if hybrid._exists(img, dst):
            raise RuntimeError(f"Stage 1 diagnostic: {dst} already present — refusing to overwrite.")
    for d in backup.MAYBE_DIRS:
        hybrid._mkdir_p(img, d)
    for dst, asset, mode in backup.ADDED_FILES:
        text = open(os.path.join(backup.ASSETS, asset)).read()
        hybrid._write_file(img, dst, text, mode=0o100000 | mode)
    lrel, ltarget = backup.ADDED_SYMLINK
    hybrid._mkdir_p(img, ipath.dirname(lrel))
    hybrid._symlink(img, lrel, ltarget)
    report.setdefault("changes", []).append(
        f"backup gadget injected: {[d for d,_a,_m in backup.ADDED_FILES]} + enable link {lrel}")


def install_diagnostic(img: str, report: dict):
    """DIAGNOSTIC image: hold the app, inject the read-only backup gadget, install the extended
    probe + the backup-service LUN drop-in (DATA-LIVE forced, nothing unmounted)."""
    removed = stage0.drop_app_enable_link(img, report)
    if not removed:
        report.setdefault("changes", []).append("app enable link: none found to drop (evil.service was not enabled)")
    report["app_enable_links_dropped"] = removed
    _install_backup_gadget(img, report)
    probe = open(os.path.join(ASSETS, STAGE1_PROBE_ASSET)).read()
    hybrid._write_file(img, STAGE1_PROBE_PATH, probe, mode=0o100755)
    _write_report_template(img)
    hybrid._write_file(img, f"/etc/systemd/system/{STAGE1_PROBE_SERVICE}", _STAGE1_PROBE_SERVICE_BODY)
    hybrid._mkdir_p(img, ipath.dirname(STAGE1_PROBE_DROPIN))
    hybrid._write_file(img, STAGE1_PROBE_DROPIN, _STAGE1_PROBE_DROPIN_BODY)
    report.setdefault("changes", []).append(
        f"Stage 1 probe: {STAGE1_PROBE_SERVICE} + LUN drop-in on {BACKUP_SERVICE} (reads mali0/fb0/"
        f"gpuinfo/seq-clients/evil-journal; bounded-waits for card+seq; DATA-LIVE forced)")


def _write_report_template(img: str):
    """Put the report disk's template (fatimg.template(): fixed bytes) into the image, root:0 0644."""
    from . import fatimg
    hybrid._mkdir_p(img, ipath.dirname(REPORT_TEMPLATE_PATH))
    fd, tmp = tempfile.mkstemp(prefix="hrtemplate-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(fatimg.template())
        p = REPORT_TEMPLATE_PATH
        slim._run_debugfs_script(img, ([f'rm "{p}"'] if hybrid._exists(img, p) else []) + [
            f'write {slim.dq(tmp)} "{p}"', f'sif "{p}" mode 0100644', f'sif "{p}" uid 0', f'sif "{p}" gid 0'])
    finally:
        os.unlink(tmp)


def assert_report_template(img: str):
    """FAIL unless the report disk's template in the image is exactly fatimg.template(), is a
    readable MX5REPORT volume, and the probe writes the report exactly into REPORT.TXT's data area
    and never past its end (the numbers in the script are the template's own)."""
    from . import fatimg
    fd, tmp = tempfile.mkstemp(prefix="hrtemplate-")
    os.close(fd)
    try:
        subprocess.run(["debugfs", "-R", f'dump "{REPORT_TEMPLATE_PATH}" {slim.dq(tmp)}', img],
                       capture_output=True, text=True, env=hostos.c_env())
        got = open(tmp, "rb").read()
    finally:
        os.unlink(tmp)
    want = fatimg.template()
    if got != want:
        raise RuntimeError(f"Stage 1 diagnostic: {REPORT_TEMPLATE_PATH} is not the report-disk template "
                           f"({len(got)} bytes, sha256 {hashlib.sha256(got).hexdigest()}).")
    if len(got) != fatimg.DISK_BYTES or fatimg.report_text(fatimg.read_report(got)) != fatimg.PLACEHOLDER.rstrip(b"\n"):
        raise RuntimeError("Stage 1 diagnostic: the report-disk template is not a 1 MiB MX5REPORT volume "
                           "holding the placeholder.")
    probe = hybrid._cat(img, STAGE1_PROBE_PATH)
    for need in (f'REPORT_SEEK="${{AZ01_REPORT_SEEK:-{fatimg.DATA_SEEK_512}}}"',
                 f'REPORT_BYTES="${{AZ01_REPORT_BYTES:-{fatimg.REPORT_BYTES}}}"',
                 f'TEMPLATE="${{AZ01_REPORT_TEMPLATE:-{REPORT_TEMPLATE_PATH}}}"',
                 'head -c "$REPORT_BYTES"', 'bs=512 seek="$REPORT_SEEK" conv=notrunc'):
        if need not in probe:
            raise RuntimeError(f"Stage 1 diagnostic: the probe does not write the report into REPORT.TXT's "
                               f"data area as the template lays it out (missing {need!r}).")


def _evil_enable_links(meta):
    return [p for p, (_u, _g, m) in meta.items()
            if ipath.basename(p) == APP_UNIT and (m & 0o170000) == 0o120000
            and (".wants/" in p or ".requires/" in p)]


def _batch_cat(img, paths):
    """Read several files from the image in ONE debugfs process (v7.0 review item 13).
    Returns {path: text}. Keys on debugfs's own `debugfs: cat "<path>"` command echo (its `echo`
    builtin prints nothing to stdout, so an echo delimiter never appeared — v7.2 fix)."""
    return {p: "\n".join(lines) for p, lines in backup._debugfs_batch(img, "cat", paths).items()}


def assert_diagnostic(img: str):
    """FAIL unless the diagnostic image is safe: the app is HELD (no evil.service enable link in
    .wants/ OR .requires/, no other unit pulls it via Wants/Requires/BindsTo/Upholds — v7.0 review
    item 8), the read-only backup gadget is present, and the probe + LUN drop-in (DATA-LIVE +
    AZ01_EXTRA_LUN_FILE) are wired."""
    meta = slim.capture_metadata(img)
    paths = set(meta)
    # app held: no enable links
    bad = _evil_enable_links(meta)
    if bad:
        raise RuntimeError(f"Stage 1 diagnostic: evil.service enable link(s) remain ({bad}) — the app "
                           f"must be held so it can't grab the USB gadget.")
    # app held: no other unit pulls evil.service via a start dependency
    pull_keys = ("Wants", "Requires", "BindsTo", "Upholds", "Requisite")
    unit_files = [p for p in paths
                  if "/systemd/system" in p and (meta[p][2] & 0o170000) == 0o100000
                  and p.endswith((".service", ".target", ".socket", ".timer", ".path", ".mount"))]
    for up, body in _batch_cat(img, unit_files).items():
        for line in body.splitlines():
            s = line.strip()
            if "=" not in s or s.startswith(("#", ";")):
                continue
            k, v = s.split("=", 1)
            if k.strip() in pull_keys and APP_UNIT in v.split():
                raise RuntimeError(f"Stage 1 diagnostic: {up} pulls {APP_UNIT} via {k.strip()}= — the "
                                   f"app would start. Remove it.")
    # backup gadget + probe wired
    for dst, _a, _m in backup.ADDED_FILES:
        if dst not in paths:
            raise RuntimeError(f"Stage 1 diagnostic: backup gadget file {dst} missing.")
    if backup.ADDED_SYMLINK[0] not in paths:
        raise RuntimeError(f"Stage 1 diagnostic: backup gadget enable link {backup.ADDED_SYMLINK[0]} missing.")
    for p in (STAGE1_PROBE_PATH, f"/etc/systemd/system/{STAGE1_PROBE_SERVICE}", STAGE1_PROBE_DROPIN,
              REPORT_TEMPLATE_PATH):
        if p not in paths:
            raise RuntimeError(f"Stage 1 diagnostic: missing {p}.")
    assert_report_template(img)
    drop = hybrid._cat(img, STAGE1_PROBE_DROPIN)
    if f"Wants={STAGE1_PROBE_SERVICE}" not in drop or "AZ01_EXTRA_LUN_FILE=" not in drop \
       or "AZ01_FORCE_DATA_LIVE=1" not in drop:
        raise RuntimeError("Stage 1 diagnostic: the backup-service drop-in must expose the probe LUN "
                           "AND force DATA-LIVE.")
    if f'"AZ01_GADGET_PRODUCT={GADGET_PRODUCT}"' not in drop or "backup" in GADGET_PRODUCT.lower() \
       or any(len(q) > 24 or not q.startswith("HeadRush") for q in (GADGET_INQ, REPORT_LUN_INQ)):
        raise RuntimeError("Stage 1 diagnostic: the USB names the user sees must be the hardware test's "
                           "(product string set, inquiry strings 8 + at most 16 characters).")


# ---------------------------------------------------------------- "Inside the MX5 drive"
# Flex's USB drive as one file, FLEX/flex.img, in the free space of the ORIGINAL firmware's own
# USB drive. The desktop app makes the file through the original firmware's USB Transfer; on the
# MX5, az01-hybrid-inside.sh maps it at every start (see that script for every check it makes
# first) and Flex's fixed path /data/Evil/usb.img becomes a link to the map. When any check does
# not hold, Flex uses the Alongside image as before and the MX5 says why on its screen.
#   both images   the script, the screen helper, the direct-I/O helper, and ONE line in
#                 create_usb_img, so that Flex's own factory reset formats the inner drive again
#                 where it would otherwise delete "usb.img" and make a small Alongside image
#   live image    the unit that runs `start` before the free-space guard and the app, and `stop`
#                 at shutdown
#   check image   no unit: the probe runs `check` (read-only) and reports what it found
INSIDE_PATH = "/usr/local/sbin/az01-hybrid-inside.sh"
INSIDE_ASSET = "az01-hybrid-inside.sh"
SCREEN_PATH = "/usr/local/sbin/az01-hybrid-screen.sh"
SCREEN_ASSET = "az01-hybrid-screen.sh"
INSIDE_SERVICE = "az01-hybrid-inside.service"
INSIDE_DROPIN = f"/etc/systemd/system/{APP_UNIT}.d/05-az01-inside.conf"
INSIDE_FOLDER = "FLEX"
INSIDE_FILE = "FLEX.IMG"                    # written in capitals: a plain 8.3 name on every computer
INSIDE_MIN_MIB = 64
_INSIDE_HOOK_ANCHOR = ". /usr/Evil/Scripts/def_vars"
_INSIDE_HOOK_LINE = (f"[ -x {INSIDE_PATH} ] && {INSIDE_PATH} create-hook   "
                     "# hybrid inside (hrpatch Stage 1): while FLEX/flex.img is in use, a new USB drive means: format the inner drive")
_INSIDE_SERVICE_BODY = (
    "[Unit]\n"
    "Description=Stage 1: use FLEX/flex.img inside the MX5 drive as Flex's USB drive when every check holds, else say so on the screen\n"
    "DefaultDependencies=no\n"
    f"After={hybrid.BIND_SERVICE} local-fs.target\n"
    f"Before={USB_GUARD_SERVICE} {APP_UNIT} shutdown.target umount.target\n"
    "Conflicts=shutdown.target umount.target\n"
    "[Service]\n"
    "Type=oneshot\n"
    "RemainAfterExit=yes\n"
    "Environment=AZ01_DATA_MP={data_mp}\n"
    f"Environment=AZ01_STAGE_MP={hybrid.STAGE_MP}\n"
    f"ExecStart={INSIDE_PATH} start\n"
    f"ExecStop={INSIDE_PATH} stop\n"
    "TimeoutStartSec=1200\n"
    "TimeoutStopSec=60\n"
)
_INSIDE_DROPIN_BODY = (
    "[Unit]\n"
    f"Wants={INSIDE_SERVICE}\n"
    f"After={INSIDE_SERVICE}\n"
)


def _write_bytes(img: str, path: str, data: bytes, mode: int = 0o100755):
    parent = ipath.dirname(path)
    if parent and parent != "/" and not hybrid._exists(img, parent):
        hybrid._mkdir_p(img, parent)
    tf = tempfile.NamedTemporaryFile("wb", delete=False)
    try:
        tf.write(data); tf.close()
        lines = ([f'rm "{path}"'] if hybrid._exists(img, path) else []) + [
            f'write {slim.dq(tf.name)} "{path}"', f'sif "{path}" mode 0{mode:o}',
            f'sif "{path}" uid 0', f'sif "{path}" gid 0']
        slim._run_debugfs_script(img, lines)
    finally:
        os.unlink(tf.name)


def _inside_asset(name: str) -> str:
    return open(os.path.join(ASSETS, name), encoding="utf-8").read()


def install_inside(img: str, data_mp: str, mode: str, report: dict):
    hybrid._write_file(img, INSIDE_PATH, _inside_asset(INSIDE_ASSET), mode=0o100755)
    hybrid._write_file(img, SCREEN_PATH, _inside_asset(SCREEN_ASSET), mode=0o100755)
    _write_bytes(img, loopdio.DEVICE_PATH, loopdio.program())
    body = hybrid._cat(img, CREATE_USB_IMG)
    if _INSIDE_HOOK_LINE not in body:
        lines = body.splitlines()
        at = [i for i, l in enumerate(lines) if l.strip() == _INSIDE_HOOK_ANCHOR]
        if len(at) != 1:
            raise RuntimeError(f"inside: the line `{_INSIDE_HOOK_ANCHOR}` is not in {CREATE_USB_IMG} exactly once; the script changed, refusing to build.")
        lines.insert(at[0] + 1, _INSIDE_HOOK_LINE)
        meta = slim.capture_metadata(img)
        uid, gid, fmode = meta[CREATE_USB_IMG]
        hybrid._write_file(img, CREATE_USB_IMG, "\n".join(lines) + "\n", mode=fmode, uid=uid, gid=gid)
    if mode == "live":
        hybrid._write_file(img, f"/etc/systemd/system/{INSIDE_SERVICE}", _INSIDE_SERVICE_BODY.format(data_mp=data_mp))
        hybrid._mkdir_p(img, ipath.dirname(INSIDE_DROPIN))
        hybrid._write_file(img, INSIDE_DROPIN, _INSIDE_DROPIN_BODY)
    report.setdefault("changes", []).append(
        f"inside: {INSIDE_PATH} (+ screen and direct-I/O helpers), one line in {CREATE_USB_IMG}"
        + (f", {INSIDE_SERVICE} before {USB_GUARD_SERVICE} and {APP_UNIT}" if mode == "live" else "; run read-only by the probe"))


def assert_inside(img: str, mode: str):
    """FAIL unless the image carries exactly the tested map script and helpers, create_usb_img
    calls the script once right after it reads its variables, and (live) the unit runs it before
    the free-space guard and the app and stops it at shutdown; (check image) there is no unit,
    because that image never writes."""
    paths = set(slim.capture_metadata(img))
    for p in (INSIDE_PATH, SCREEN_PATH, loopdio.DEVICE_PATH):
        if p not in paths:
            raise RuntimeError(f"inside: missing {p}.")
    if hybrid._cat(img, INSIDE_PATH) != _inside_asset(INSIDE_ASSET) or hybrid._cat(img, SCREEN_PATH) != _inside_asset(SCREEN_ASSET):
        raise RuntimeError("inside: the map script or the screen helper in the image is not the tested one.")
    got = subprocess.run(["debugfs", "-R", f'cat "{loopdio.DEVICE_PATH}"', img], capture_output=True, env=hostos.c_env()).stdout
    if got != loopdio.program():
        raise RuntimeError("inside: the direct-I/O helper in the image is not the tested one.")
    lines = [l.strip() for l in hybrid._cat(img, CREATE_USB_IMG).splitlines()]
    if lines.count(_INSIDE_HOOK_LINE) != 1 or lines.count(_INSIDE_HOOK_ANCHOR) != 1 \
       or lines.index(_INSIDE_HOOK_LINE) != lines.index(_INSIDE_HOOK_ANCHOR) + 1:
        raise RuntimeError(f"inside: {CREATE_USB_IMG} does not call the map script right after it reads its variables.")
    unit, dropin = f"/etc/systemd/system/{INSIDE_SERVICE}", INSIDE_DROPIN
    if mode == "live":
        if unit not in paths or dropin not in paths:
            raise RuntimeError(f"inside: missing {unit} or {dropin}.")
        svc = hybrid._cat(img, unit)
        if f"Before={USB_GUARD_SERVICE} {APP_UNIT}" not in svc or f"ExecStart={INSIDE_PATH} start" not in svc \
           or f"ExecStop={INSIDE_PATH} stop" not in svc or f"After={hybrid.BIND_SERVICE}" not in svc:
            raise RuntimeError("inside: the unit does not run the map script after the data folder is in place and before the guard and the app.")
        if f"Wants={INSIDE_SERVICE}" not in hybrid._cat(img, dropin):
            raise RuntimeError("inside: the app does not pull the unit in.")
    elif unit in paths or dropin in paths:
        raise RuntimeError("inside: the check image must not carry the unit; it never writes.")


# ---------------------------------------------------------------- live image
def install_live(img: str, report: dict):
    """LIVE image: keep evil.service ENABLED (the app owns the USB from the start), ship NO backup
    gadget / NO probe, and configure a persistent, size-capped systemd journal."""
    meta = slim.capture_metadata(img)
    # keep the app enabled: ensure an enable link exists (Flex ships one; assert it)
    if not _evil_enable_links(meta):
        raise RuntimeError("Stage 1 live: evil.service has no enable link — the app would not start.")
    hybrid._mkdir_p(img, ipath.dirname(JOURNALD_DROPIN))
    hybrid._write_file(img, JOURNALD_DROPIN, _JOURNALD_DROPIN_BODY)
    hybrid._mkdir_p(img, "/var/log/journal")   # presence makes journald persist immediately
    report.setdefault("changes", []).append(
        f"live: evil.service kept enabled; persistent journal capped at {JOURNAL_MAX_MIB} MiB "
        f"({JOURNALD_DROPIN}); NO backup gadget / probe")


def assert_live(img: str):
    """FAIL unless the live image runs the app and ships NO diagnostic gadget: evil.service is
    enabled, the journald cap drop-in is present, and neither the backup gadget nor the probe is
    present (the app owns the USB)."""
    meta = slim.capture_metadata(img)
    paths = set(meta)
    if not _evil_enable_links(meta):
        raise RuntimeError("Stage 1 live: evil.service is not enabled — the app would not start.")
    if JOURNALD_DROPIN not in paths:
        raise RuntimeError(f"Stage 1 live: missing the persistent-journal drop-in {JOURNALD_DROPIN}.")
    jd = hybrid._cat(img, JOURNALD_DROPIN)
    if "Storage=persistent" not in jd or f"SystemMaxUse={JOURNAL_MAX_MIB}M" not in jd:
        raise RuntimeError("Stage 1 live: the journal is not persistent + size-capped.")
    if 2 * JOURNAL_MAX_MIB + JOURNAL_FILE_MIB + 48 > USB_RESERVE_MIB or f"SystemMaxFileSize={JOURNAL_FILE_MIB}M" not in jd \
       or f"SystemKeepFree={JOURNAL_KEEP_FREE_MIB}M" not in jd:
        # live journal + the kept journal of earlier starts (same cap) + one file of overshoot +
        # 48 MiB for evil.db, /data/Evil and the overlays (about 43 MB measured) must fit
        raise RuntimeError("Stage 1 live: the journal caps do not fit inside the headroom create_usb_img leaves free.")
    if "RateLimitIntervalSec=0" not in jd or "SyncIntervalSec=5s" not in jd:
        raise RuntimeError("Stage 1 live: the journal would drop the app's start-up lines (rate limit) or sync too rarely.")
    for dst, _a, _m in backup.ADDED_FILES:
        if dst in paths:
            raise RuntimeError(f"Stage 1 live: the backup gadget ({dst}) must NOT be present — the app owns the USB.")
    if STAGE1_PROBE_PATH in paths or f"/etc/systemd/system/{STAGE1_PROBE_SERVICE}" in paths \
       or REPORT_TEMPLATE_PATH in paths:
        raise RuntimeError("Stage 1 live: the diagnostic probe must NOT be present.")


# ---------------------------------------------------------------- command-existence gate (mode-aware)
def assert_stage1_scripts_stock(img: str, mode: str):
    """Run the command-existence gate over exactly the Stage 1 shell assets + units that this mode
    installs, PLUS the data-bind and (diagnostic) backup scripts + their units read FROM THE IMAGE
    (v7.0 review items 2, 5/7). Checks against the Flex rootfs's own busybox + PATH."""
    data_mp = "/data"
    items = [
        (USB_GUARD_ASSET, open(os.path.join(ASSETS, USB_GUARD_ASSET)).read(), "shell"),
        (OVL_FRESH_ASSET, open(os.path.join(ASSETS, OVL_FRESH_ASSET)).read(), "shell"),
        (USB_GUARD_SERVICE, _GUARD_SERVICE_BODY.format(
            data_mp=data_mp, usb_img=data_mp + "/Evil/usb.img", usb_flag=data_mp + "/Evil/new_usb_flag"), "unit"),
        (OVL_FRESH_SERVICE, _OVL_FRESH_SERVICE_BODY.format(data_mp=data_mp), "unit"),
        (INSIDE_ASSET, _inside_asset(INSIDE_ASSET), "shell"),
        (SCREEN_ASSET, _inside_asset(SCREEN_ASSET), "shell"),
    ]
    if mode == "live":
        items.append((INSIDE_SERVICE, _INSIDE_SERVICE_BODY.format(data_mp=data_mp), "unit"))
    # the data-bind script + unit, read from the image (always present after isolation)
    for p, kind in ((hybrid.BIND_SCRIPT, "shell"),
                    (f"/etc/systemd/system/{hybrid.BIND_SERVICE}", "unit")):
        if hybrid._exists(img, p):
            items.append((ipath.basename(p), hybrid._cat(img, p), kind))
    if mode == "trial":
        from . import dualboot
        items.append((dualboot.SCRIPT_ASSET, dualboot.trial_script(), "shell"))
    if mode in DIAG_MODES:
        items.append((STAGE1_PROBE_ASSET, open(os.path.join(ASSETS, STAGE1_PROBE_ASSET)).read(), "shell"))
        items.append((STAGE1_PROBE_SERVICE, _STAGE1_PROBE_SERVICE_BODY, "unit"))
        # the injected backup gadget script + unit, read from the image
        for p, kind in (("/usr/local/sbin/az01-backup.sh", "shell"),
                        (f"/etc/systemd/system/{BACKUP_SERVICE}", "unit")):
            if hybrid._exists(img, p):
                items.append((ipath.basename(p), hybrid._cat(img, p), kind))
    stage0.assert_scripts_use_only_stock_commands(img, items)


# ---------------------------------------------------------------- orchestration
def build_id_for(mode: str, flex_rootfs_sha: str) -> str:
    """Deterministic per (mode, Flex rootfs) so the diagnostic and live images differ (the overlay
    freshener wipes on the diag->live change) and a rebuild of the same image reproduces it."""
    return f"{mode}-" + hashlib.sha256(f"{mode}:{flex_rootfs_sha}".encode()).hexdigest()[:12]


def flex_version_of_image(img: str):
    """Which known Flex Prime a finished Stage 1 image was BUILT FROM, read from the image itself:
    its build id is derived from the Flex rootfs SHA-256 (build_id_for). Returns "5.2.0", "5.1",
    or None when the build id is missing or is not one of the known builds'. Never raises."""
    try:
        got = backup._dump_bytes(img, BUILD_ID_PATH).decode("ascii", "replace").strip()
    except Exception:  # noqa: BLE001 - an unreadable image is simply not a known build
        return None
    if not got:
        return None
    for version in (DEFAULT_FLEX_VERSION,) + tuple(UNSUPPORTED_FLEX_VERSIONS):
        sha = flex_rootfs_sha256_of(version)
        if sha and got in {build_id_for(m, sha) for m in MODES}:
            return version
    return None


# ---------------------------------------------------------------- lock-screen logo swap
# The MX5's power-on splash is on the stock `splash`/`recoverysplash` PARTITIONS, drawn by the
# bootloader — those are NEVER touched (not in the rootfs). The ONLY logo that lives in the rootfs
# is the Flex lock-screen logo below. Swapping it is an enumerated Stage 1 change (always included
# as of v7.7) that the flash gate accounts for (the reference is rebuilt with the SAME swap, so the
# trees still match). The replacement is a file BUNDLED IN THE TOOLKIT (not user-supplied firmware),
# like the injected boot script — so a sidecar that merely claims the swap can only pull in a known
# toolkit asset.
#
# IMPORTANT (v7.7 item 19): swapping this rootfs file does NOT guarantee the picture a user sees on
# the device changes. Flex copies LockScreenLogo.png out to the HeadRush USB drive only on its very
# FIRST start; an MX5 that already has Flex files on its drive keeps whatever picture is there. We
# do NOT force the drive copy (a user may have put their own art there). To change the picture on
# such a unit, the user replaces LockScreenLogo.png on the HeadRush drive via USB Transfer.
LOGO_PATH = "/usr/Evil/Resources/LockScreenLogo.png"
LOGO_ASSET = "mx5-flex-logo.png"


def bundled_logo() -> str:
    return os.path.join(ASSETS, LOGO_ASSET)


def swap_lockscreen_logo(img: str, report: dict, logo_png: str | None = None):
    """Replace the rootfs lock-screen logo with the bundled mx5-flex placeholder (or a caller-
    supplied PNG), preserving root:0 0644. In place via debugfs."""
    src = logo_png or bundled_logo()
    if not os.path.isfile(src):
        raise RuntimeError(f"logo swap: replacement PNG not found: {src!r}")
    stat = subprocess.run(["debugfs", "-R", f'stat "{LOGO_PATH}"', img],
                          capture_output=True, text=True, env=hostos.c_env()).stdout
    if "File not found" in stat or not stat.strip():
        raise RuntimeError(f"logo swap: {LOGO_PATH} not present in the Flex rootfs — refusing.")
    slim._run_debugfs_script(img, [
        f'rm "{LOGO_PATH}"', f'write {slim.dq(src)} "{LOGO_PATH}"',
        f'sif "{LOGO_PATH}" mode 0100644', f'sif "{LOGO_PATH}" uid 0', f'sif "{LOGO_PATH}" gid 0'])
    report.setdefault("changes", []).append(f"logo: {LOGO_PATH} <- {os.path.basename(src)}")


def assert_logo_swapped(img: str, logo_png: str | None = None):
    """The in-image lock-screen logo must be byte-identical to the bundled (or supplied) PNG."""
    src = logo_png or bundled_logo()
    want = hashlib.sha256(open(src, "rb").read()).hexdigest()
    got = backup._dump_sha256(img, LOGO_PATH)
    if got != want:
        raise RuntimeError(f"logo swap: {LOGO_PATH} content {got[:16]}… != expected {want[:16]}….")


# The rootfs release notes carry a short, mandatory "this is unofficial firmware" notice, so anyone
# reading them on the device knows the build is not HeadRush's. Like the logo swap, this is an
# enumerated Stage 1 change the flash gate accounts for (the reference is rebuilt with the SAME
# injection, so the trees still match). The HeadRush text underneath is left exactly as shipped; the
# only change is the notice prepended below the version-marker first line, blank-separated from a `---`
# divider. The transform is deterministic, so cached/finished images without it never match the gate.
RELNOTES_PATH = "/usr/Evil/ReleaseNotes/5.2.0.md"
RELNOTES_NOTICE = (
    "### This MX5 is running MX5-flex, an UNOFFICIAL firmware\n"
    "This pedal has been modified to run Flex Prime 5.2.0. It is not made or\n"
    "supported by HeadRush. For help, or to go back to the original MX5 firmware:\n"
    "**github.com/japes98/mx5-flex**\n"
)
# Flex Prime 5.1 shows its own notes file (the newest one in its rootfs; it has no 5.2.0.md), and
# the notice names the version that is really running. Nothing else in Stage 1 differs for 5.1.
RELNOTES_BY_VERSION = {
    DEFAULT_FLEX_VERSION: (RELNOTES_PATH, RELNOTES_NOTICE),
    "5.1": ("/usr/Evil/ReleaseNotes/5.1.0.md", RELNOTES_NOTICE.replace("Flex Prime 5.2.0", "Flex Prime 5.1")),
}


def _relnotes(flex_version=None):
    """(path, notice) for a Flex version. The 5.2.0 pair is read from the two module values, as
    always; an unknown version is an error, never a silent 5.2.0."""
    v = flex_version or DEFAULT_FLEX_VERSION
    if v == DEFAULT_FLEX_VERSION:
        return RELNOTES_PATH, RELNOTES_NOTICE
    if v not in RELNOTES_BY_VERSION:
        raise RuntimeError(f"release-notes notice: no notes file is known for Flex Prime {v!r}.")
    return RELNOTES_BY_VERSION[v]
_RELNOTES_VERSION_RE = re.compile(rb"^Firmware v\d")


def _relnotes_block(flex_version=None) -> bytes:
    # blank line, the notice, blank line, then the `---` divider.
    return b"\n" + _relnotes(flex_version)[1].encode() + b"\n---\n"


def compose_release_notes(official: bytes, flex_version=None) -> bytes:
    """official + exactly the unofficial notice. Keeps a version-marker first line first if present,
    with a blank-line-separated `---` divider between the notice and the HeadRush body."""
    notice = _relnotes(flex_version)[1].encode()
    if notice in official:
        raise RuntimeError("release-notes notice: the official text already contains the notice — refusing.")
    block = _relnotes_block(flex_version)
    nl = official.find(b"\n")
    if nl != -1 and _RELNOTES_VERSION_RE.match(official):
        return official[:nl + 1] + block + official[nl + 1:]
    return notice + b"\n---\n\n" + official


def inject_release_notes_notice(img: str, report: dict, flex_version=None):
    """Prepend the unofficial-firmware notice to the rootfs release notes, in place via debugfs."""
    RELNOTES_PATH = _relnotes(flex_version)[0]            # this version's own notes file
    official = backup._dump_bytes(img, RELNOTES_PATH)
    if not official.strip():
        raise RuntimeError(f"release-notes notice: {RELNOTES_PATH} not present in the Flex rootfs — refusing.")
    modified = compose_release_notes(official, flex_version)
    fd, tmp = tempfile.mkstemp(prefix="hrrelnotes-"); os.close(fd)
    try:
        with open(tmp, "wb") as f:
            f.write(modified)
        slim._run_debugfs_script(img, [
            f'rm "{RELNOTES_PATH}"', f'write {slim.dq(tmp)} "{RELNOTES_PATH}"',
            f'sif "{RELNOTES_PATH}" mode 0100644', f'sif "{RELNOTES_PATH}" uid 0',
            f'sif "{RELNOTES_PATH}" gid 0'])
    finally:
        try: os.unlink(tmp)
        except OSError: pass
    report.setdefault("changes", []).append(f"release notes: {RELNOTES_PATH} <- unofficial notice prepended")


def assert_release_notes_notice(img: str, flex_version=None):
    """The on-image release notes must equal the official text with EXACTLY the unofficial notice
    prepended (one copy, correctly placed). Any other diff is caught by the reference-rebuild gate."""
    RELNOTES_PATH, _notice = _relnotes(flex_version)
    data = backup._dump_bytes(img, RELNOTES_PATH)
    notice = _notice.encode()
    if data.count(notice) != 1:
        raise RuntimeError(
            f"release-notes notice: expected exactly one copy of the unofficial notice in {RELNOTES_PATH}.")
    block = _relnotes_block(flex_version)
    nl = data.find(b"\n")
    if nl != -1 and _RELNOTES_VERSION_RE.match(data):
        if data[nl + 1: nl + 1 + len(block)] != block:
            raise RuntimeError(
                f"release-notes notice: the notice is not correctly placed after the version line in {RELNOTES_PATH}.")
    elif not data.startswith(notice):
        raise RuntimeError(f"release-notes notice: {RELNOTES_PATH} does not begin with the unofficial notice.")


def apply_stage1(img: str, data_mp: str, mode: str, flex_rootfs_sha: str,
                 report: dict | None = None, swap_logo: bool = False,
                 logo_png: str | None = None, mx5: dict | None = None) -> dict:
    """Apply the shared Stage 1 pieces (cap, guard, overlay freshener, build-id) + the mode image
    (diagnostic or live) to the slimmed+neutralised+isolated+feature-stripped base IN PLACE. The
    caller runs e2fsck afterwards and then the asserts. Returns the report.

    swap_logo: also replace the rootfs lock-screen logo with the bundled mx5-flex PNG and inject the
    release-notes notice (always True for an mx5-flex build as of v7.7; see item 19 note above)."""
    if mode not in MODES:
        raise ValueError(f"unknown Stage 1 mode {mode!r} (expected one of {MODES})")
    report = report if report is not None else {}
    report["mode"] = mode
    cap_usb_img(img, report)
    install_usb_guard(img, data_mp, report)
    write_build_id(img, build_id_for(mode, flex_rootfs_sha), report)
    install_overlay_freshener(img, data_mp, report)
    install_inside(img, data_mp, mode, report)
    if mode in DIAG_MODES:
        install_diagnostic(img, report)
    else:
        install_live(img, report)
    if mode == "trial":
        # the dual boot trial: HeadRush's MX5 2.7 kernel and system from the chosen MX5 updater
        # (`mx5`: build._parse_mx5), the hand-over script, and no drum kit to make room
        from . import dualboot
        dualboot.install(img, mx5, report)
    # which Flex Prime this rootfs is decides ONE thing here: which release-notes file carries the
    # notice. Anything that is not the pinned 5.1 rootfs is handled as 5.2.0, as it always was.
    flex_version = flex_version_of(flex_rootfs_sha) or DEFAULT_FLEX_VERSION
    report["flex_version"] = flex_version
    if swap_logo:
        swap_lockscreen_logo(img, report, logo_png)
        inject_release_notes_notice(img, report, flex_version)
    report["logo_swapped"] = bool(swap_logo)
    report["relnotes_notice"] = bool(swap_logo)
    return report


def assert_stage1(img: str, mode: str, swap_logo: bool = False, logo_png: str | None = None,
                  flex_version: str | None = None):
    """Every Stage 1 gate for the given mode (flex_version: which Flex Prime the image was built
    from, for the release-notes gate; 5.2.0 unless said otherwise)."""
    assert_usb_img_capped(img)
    assert_usb_guard(img)
    assert_overlay_freshener(img)
    assert_inside(img, mode)
    assert_ext4_feature_parity(img)
    assert_controller_flash_blocked(img)
    assert_stage1_scripts_stock(img, mode)
    if swap_logo:
        assert_logo_swapped(img, logo_png)
        assert_release_notes_notice(img, flex_version)
    from . import dualboot
    if mode in DIAG_MODES:
        assert_diagnostic(img)
    else:
        assert_live(img)
    if mode == "trial":
        dualboot.assert_installed(img)
    else:
        dualboot.assert_absent(img)
