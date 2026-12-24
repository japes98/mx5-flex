"""
Dual boot TRIAL, stage 1a: the pieces that only the trial variant of the hardware test carries.

What the trial is: the hardware test, plus the means to hand the MX5 over ONCE, at a start with
footswitches 1 and 3 held, from the running test system to HeadRush's own MX5 2.7 kernel and
system with kexec. The MX5's start-up program, its settings and its boot script are not involved
in that and are never read or written. Everything the trial adds is inside the test system's own
image, so installing anything else (Flex, the normal hardware test, the original firmware)
removes all of it.

What goes into the image (all under SHARE, plus one script):

  zImage    HeadRush's MX5 2.7 kernel, byte for byte: /boot/zImage of the 2.7 system.
  initrd    an uncompressed newc cpio, put together here, the same bytes on every computer:
              /init           assets/az01-dualboot-init.sh
              /bin/busybox    HeadRush's own BusyBox from the 2.7 system (built for that kernel;
                              Flex's own BusyBox needs a newer kernel and would not start), and
                              the C library files it needs, also from the 2.7 system
              /stock/rootfs.xz  HeadRush's MX5 2.7 system exactly as it is in the 2.7 updater
              /stock/qml      stock's controller script without the one line that sends the
                              controller its update-mode message
              /stock/stub     a script that does nothing (covers stock's controller updater)
              /stock/pins     the SHA-256 the unpacked system must have
  pins      the SHA-256 of zImage and initrd, checked on the MX5 before every hand-over.

No HeadRush file is in this repository: every one of them is taken, at build time, from the
MX5 2.7 updater the user chose, and that updater must be the pinned 2.7 one (PINS below).

To make room (the kernel and the ramdisk are 68 MB, the hardware test has 48 MB free) the trial
variant leaves out the drum kit, 70 MB of samples that only the app plays. The app never runs in
the hardware test.
"""
from __future__ import annotations
import hashlib, os, struct, subprocess

from . import backup, hostos, hybrid, ipath, neutralize, slim, stage0

ASSETS = os.path.join(os.path.dirname(__file__), "assets")
SHARE = "/usr/local/share/az01-dualboot"
ZIMAGE_PATH = f"{SHARE}/zImage"
INITRD_PATH = f"{SHARE}/initrd"
PINS_PATH = f"{SHARE}/pins"
SCRIPT_PATH = "/usr/local/sbin/az01-dualboot-trial.sh"
SCRIPT_ASSET = "az01-dualboot-trial.sh"
INIT_ASSET = "az01-dualboot-init.sh"

# HeadRush MX5 2.7, measured from the official "MX5 2.7 Firmware Updater" (Mac and Windows carry
# the same update image). Anything else: no trial is built.
STOCK_VERSION = "2.7"
PINS = {
    # the rootfs payload of the update image, as it is in the updater (xz, 61,291,516 bytes)
    "rootfs_xz_sha256": "0ea301e241f696a14ededeea26d55dafe3e05ce4558e688b607c9ced21ca7fcc",
    "rootfs_xz_size": 61291516,
    # that payload unpacked: the 300 MiB system HeadRush's updater writes to the MX5
    "rootfs_sha256": "cdaf43d609f44266eaa008e6d52edc3a5a0e4b92d8e3e20191aa386920d944bc",
    "rootfs_size": 314572800,
    # /boot/zImage in that system: Linux 5.10.96-rt60
    "zimage_sha256": "ccb99b9778f502114f564cc7ef074df264400b38077ecb0d758f7f7242c9b207",
    "zimage_size": 4816688,
}

STOCK_ZIMAGE = "/boot/zImage"
STOCK_BUSYBOX = "/usr/bin/busybox"
STOCK_LIBDIR = "/usr/lib"
STOCK_LOADER = "ld-linux-armhf.so.3"
STOCK_QML = neutralize.QML_ASSIGNMENT
DFU_MARK = neutralize.DFU_SYSEX_MARK
ASK_LINE = "F0 00 01 05 00 1A 41 00 00 F7"           # the power-on question; must stay in the script
STUB = "#!/bin/sh\n# dual boot trial: the controller's updater is switched off under this ramdisk\nexit 0\n"

# The drum kit: left out of the trial variant only (see the module text).
DRUM_KITS_DIR = "/" + slim.DRUM_KITS_DIR.strip("/")

# The folder on the data partition (inside Flex's own folder) where the marker and the log live.
STATE_DIR_IN_DATA = "hybrid/dualboot"
# The one answer of the controller that starts a hand-over: footswitches 1 and 3, nothing else.
HANDOVER_REPLY = "f0 00 01 05 00 1a 41 00 01 05 f7"


class TrialNotPossible(RuntimeError):
    """The trial cannot be built from these updaters. str() is a plain sentence for the user."""


# ------------------------------------------------------------------ small readers
def elf_needed(data: bytes) -> list[str]:
    """The shared libraries a 32-bit little-endian ELF asks for (its DT_NEEDED entries)."""
    if data[:4] != b"\x7fELF" or data[4] != 1 or data[5] != 1:
        raise ValueError("not a 32-bit little-endian ELF file")
    shoff, = struct.unpack_from("<I", data, 0x20)
    shentsize, shnum, _ = struct.unpack_from("<HHH", data, 0x2e)
    secs = [struct.unpack_from("<10I", data, shoff + i * shentsize) for i in range(shnum)]
    out = []
    for s in secs:
        if s[1] != 6:                                   # SHT_DYNAMIC
            continue
        stroff = secs[s[6]][4]
        for o in range(s[4], s[4] + s[5], 8):
            tag, val = struct.unpack_from("<II", data, o)
            if tag == 1:                                # DT_NEEDED
                end = data.index(b"\0", stroff + val)
                out.append(data[stroff + val:end].decode("ascii"))
    return out


def _read_following_links(img: str, path: str, depth: int = 0) -> bytes:
    """A regular file's bytes from an ext4 image, following symlinks in its last part."""
    if depth > 8:
        raise RuntimeError(f"too many links at {path}")
    target = hybrid._readlink(img, path)
    if target:
        nxt = target if target.startswith("/") else ipath.dirname(path).rstrip("/") + "/" + target
        return _read_following_links(img, nxt, depth + 1)
    data = backup._dump_bytes(img, path)
    if not data:
        raise RuntimeError(f"{path} is missing or empty in the MX5 2.7 system")
    return data


# ------------------------------------------------------------------ the ramdisk
def cpio_newc(entries) -> bytes:
    """A newc cpio archive from (name, mode, data, rdev) tuples, in the order given. mode carries
    the file type; data is bytes (a symlink's target for links); rdev is (major, minor) for
    device nodes. Times are 0 and inode numbers count up from 1, so the same entries give the
    same bytes everywhere."""
    out = bytearray()
    def add(name, mode, data, rdev, ino):
        n = name.encode("ascii") + b"\0"
        nlink = 2 if (mode & 0o170000) == 0o040000 else 1
        head = "070701" + "".join(f"{v:08X}" for v in (
            ino, mode, 0, 0, nlink, 0, len(data), 0, 0, rdev[0], rdev[1], len(n), 0))
        out.extend(head.encode("ascii")); out.extend(n)
        out.extend(b"\0" * (-len(out) % 4))
        out.extend(data)
        out.extend(b"\0" * (-len(out) % 4))
    for i, (name, mode, data, rdev) in enumerate(entries, 1):
        add(name, mode, data, rdev or (0, 0), i)
    add("TRAILER!!!", 0, b"", (0, 0), 0)
    out.extend(b"\0" * (-len(out) % 512))
    return bytes(out)


def init_script() -> str:
    return open(os.path.join(ASSETS, INIT_ASSET), encoding="utf-8").read()


def trial_script() -> str:
    return open(os.path.join(ASSETS, SCRIPT_ASSET), encoding="utf-8").read()


def strip_update_message(qml: str) -> str:
    """Stock's controller script without the line that sends the update-mode message; the same
    rule the build has always applied to Flex's copy (neutralize._strip_qml_sysex). Refuses
    unless exactly one line goes and the power-on question stays."""
    lines = qml.splitlines(keepends=True)
    kept = [l for l in lines if DFU_MARK not in l]
    if len(lines) - len(kept) != 1:
        raise TrialNotPossible("The MX5 2.7 controller script is not the one this trial was written for. Nothing was built.")
    out = "".join(kept)
    if ASK_LINE not in out or DFU_MARK in out:
        raise TrialNotPossible("The MX5 2.7 controller script is not the one this trial was written for. Nothing was built.")
    return out


def stock_pieces(mx5_rootfs_img: str, mx5_rootfs_xz: str) -> dict:
    """Everything the trial takes from the MX5 2.7 updater, each checked against PINS."""
    def sha_file(p):
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    wrong = TrialNotPossible(
        f"The dual boot trial needs the official MX5 {STOCK_VERSION} Firmware Updater, and the one chosen "
        f"is a different one. Nothing was built.")
    if not mx5_rootfs_img or not mx5_rootfs_xz or not os.path.isfile(mx5_rootfs_xz):
        raise wrong
    if os.path.getsize(mx5_rootfs_xz) != PINS["rootfs_xz_size"] or sha_file(mx5_rootfs_xz) != PINS["rootfs_xz_sha256"]:
        raise wrong
    if os.path.getsize(mx5_rootfs_img) != PINS["rootfs_size"] or sha_file(mx5_rootfs_img) != PINS["rootfs_sha256"]:
        raise wrong
    zimage = backup._dump_bytes(mx5_rootfs_img, STOCK_ZIMAGE)
    if len(zimage) != PINS["zimage_size"] or hashlib.sha256(zimage).hexdigest() != PINS["zimage_sha256"]:
        raise wrong
    # everything below comes out of the system whose SHA-256 was just checked
    busybox = backup._dump_bytes(mx5_rootfs_img, STOCK_BUSYBOX)
    libs = {}
    todo = list(elf_needed(busybox)) + [STOCK_LOADER]
    while todo:
        name = todo.pop(0)
        if name in libs:
            continue
        libs[name] = _read_following_links(mx5_rootfs_img, f"{STOCK_LIBDIR}/{name}")
        todo += [n for n in elf_needed(libs[name]) if n not in libs]
    qml = strip_update_message(hybrid._cat(mx5_rootfs_img, STOCK_QML))
    applets = stage0.busybox_applets(mx5_rootfs_img, STOCK_BUSYBOX)
    return {"zimage": zimage, "busybox": busybox, "libs": libs, "qml": qml, "applets": applets,
            "rootfs_xz": mx5_rootfs_xz}


def assert_init_uses_only_stock_applets(applets):
    """Every command the ramdisk's /init runs must be an applet of HeadRush's 2.7 BusyBox: there
    is nothing else in the ramdisk."""
    reqs = stage0._shell_command_reqs(init_script())
    missing = sorted(n for kind, n in reqs if kind in ("cmd", "applet") and n not in applets)
    if missing:
        raise RuntimeError(f"dual boot trial: /init uses commands the MX5 2.7 BusyBox does not have: {missing}")


def build_initrd(pieces: dict) -> bytes:
    assert_init_uses_only_stock_applets(pieces["applets"])
    with open(pieces["rootfs_xz"], "rb") as f:
        rootfs_xz = f.read()
    D, F, L, C = 0o040755, 0o100644, 0o120777, 0o020600
    e = [(d, D, b"", None) for d in ("bin", "lib", "proc", "sys", "dev", "data", "sr", "newroot", "stock")]
    e.append(("dev/console", C, b"", (5, 1)))
    e.append(("dev/null", 0o020666, b"", (1, 3)))
    e.append(("init", 0o100755, init_script().encode("utf-8"), None))
    e.append(("bin/busybox", 0o100755, pieces["busybox"], None))
    for a in sorted(pieces["applets"]):
        if a != "busybox":
            e.append((f"bin/{a}", L, b"busybox", None))
    for name in sorted(pieces["libs"]):
        e.append((f"lib/{name}", 0o100755, pieces["libs"][name], None))
    e.append(("stock/pins", F, f"rootfs_sha256={PINS['rootfs_sha256']}\n".encode("ascii"), None))
    e.append(("stock/qml", F, pieces["qml"].encode("utf-8"), None))
    e.append(("stock/stub", 0o100755, STUB.encode("ascii"), None))
    e.append(("stock/rootfs.xz", F, rootfs_xz, None))
    return cpio_newc(e)


def pins_text(zimage: bytes, initrd: bytes) -> str:
    return (f"stock={STOCK_VERSION}\n"
            f"zimage_sha256={hashlib.sha256(zimage).hexdigest()}\n"
            f"initrd_sha256={hashlib.sha256(initrd).hexdigest()}\n"
            f"rootfs_xz_sha256={PINS['rootfs_xz_sha256']}\n"
            f"rootfs_sha256={PINS['rootfs_sha256']}\n")


# ------------------------------------------------------------------ into the image
def _remove_drum_kit(img: str, report: dict):
    meta = slim.capture_metadata(img)
    under = sorted((p for p in meta if p.startswith(DRUM_KITS_DIR + "/")), key=lambda p: p.count("/"), reverse=True)
    if not under:
        raise RuntimeError(f"dual boot trial: {DRUM_KITS_DIR} is empty already; the image is not the hardware test this was written for.")
    lines = [(f'rmdir "{p}"' if (meta[p][2] & 0o170000) == 0o040000 else f'rm "{p}"') for p in under]
    slim._run_debugfs_script(img, lines)
    report.setdefault("changes", []).append(f"dual boot trial: {len(under)} entries under {DRUM_KITS_DIR} left out to make room")


def install(img: str, mx5: dict | None, report: dict):
    """Put the trial into a finished hardware test image. `mx5` is the build's MX5 context
    (build._parse_mx5): the unpacked 2.7 system and its xz payload."""
    mx5 = mx5 or {}
    pieces = stock_pieces(mx5.get("mx5_rootfs_img"), mx5.get("mx5_rootfs_xz"))
    initrd = build_initrd(pieces)
    _remove_drum_kit(img, report)
    from . import stage1
    hybrid._mkdir_p(img, SHARE)
    stage1._write_bytes(img, ZIMAGE_PATH, pieces["zimage"], mode=0o100644)
    stage1._write_bytes(img, INITRD_PATH, initrd, mode=0o100644)
    hybrid._write_file(img, PINS_PATH, pins_text(pieces["zimage"], initrd))
    hybrid._write_file(img, SCRIPT_PATH, trial_script(), mode=0o100755)
    report["dualboot_trial"] = {"stock": STOCK_VERSION, "zimage_bytes": len(pieces["zimage"]),
                                "initrd_bytes": len(initrd),
                                "initrd_sha256": hashlib.sha256(initrd).hexdigest()}
    report.setdefault("changes", []).append(
        f"dual boot trial: {ZIMAGE_PATH} ({len(pieces['zimage'])} bytes), {INITRD_PATH} ({len(initrd)} bytes), "
        f"{PINS_PATH}, {SCRIPT_PATH}")


def assert_installed(img: str):
    """FAIL unless the image carries exactly the trial: the tested script, the pinned kernel, a
    ramdisk and pins that agree with each other, and no drum kit."""
    paths = set(slim.capture_metadata(img))
    for p in (ZIMAGE_PATH, INITRD_PATH, PINS_PATH, SCRIPT_PATH):
        if p not in paths:
            raise RuntimeError(f"dual boot trial: missing {p}.")
    if hybrid._cat(img, SCRIPT_PATH) != trial_script():
        raise RuntimeError("dual boot trial: the hand-over script in the image is not the tested one.")
    zimage = backup._dump_bytes(img, ZIMAGE_PATH)
    if hashlib.sha256(zimage).hexdigest() != PINS["zimage_sha256"]:
        raise RuntimeError("dual boot trial: the kernel in the image is not HeadRush's MX5 2.7 kernel.")
    initrd = backup._dump_bytes(img, INITRD_PATH)
    if hybrid._cat(img, PINS_PATH) != pins_text(zimage, initrd):
        raise RuntimeError("dual boot trial: the pins in the image do not match its kernel and ramdisk.")
    init = init_script().encode("utf-8")
    if initrd.count(init) != 1 or initrd[:6] != b"070701":
        raise RuntimeError("dual boot trial: the ramdisk does not carry the tested /init.")
    if any(p.startswith(DRUM_KITS_DIR + "/") for p in paths):
        raise RuntimeError("dual boot trial: the drum kit is still in the image.")


def assert_absent(img: str):
    """FAIL if anything of the trial is in an image that is not the trial variant."""
    paths = set(slim.capture_metadata(img))
    found = sorted(p for p in paths if p == SCRIPT_PATH or p == SHARE or p.startswith(SHARE + "/"))
    if found:
        raise RuntimeError(f"dual boot trial: {found} must not be in this image.")
