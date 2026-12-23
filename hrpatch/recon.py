"""
Zero-flash recon over USB fastboot (macOS: `brew install android-platform-tools`).

This performs ONLY read-only `getvar` queries against the MX5 in firmware-update
mode (USB id 0763:301a). It never writes, never unlocks, never opens the case.
It discovers which partitions exist and the bootloader posture, which is the
first (safe) half of recon. Partition *sizes* and free space generally aren't
exposed over fastboot on this device, so the size question is answered by the
revertible recon-rootfs step documented in docs/RECON.md.
"""
from __future__ import annotations
import subprocess, shutil, re, os, json, hashlib, time
from . import hostos

class FlashError(RuntimeError):
    """A flash was refused or a step failed. Carries the transcript gathered so far
    so the CLI can show exactly what happened (and then exit non-zero)."""
    def __init__(self, message, transcript=None, flashed_ok=False, nothing_written=False):
        super().__init__(message)
        self.transcript = transcript or []
        # True when the rootfs write SUCCEEDED but a later step (the reboot) didn't
        # confirm — so the caller must NOT report this as an aborted/failed flash.
        self.flashed_ok = flashed_ok
        # True ONLY when the transport itself reported that flash:<part> was never sent (the
        # image did not even reach the device's memory). Then nothing was written. False means
        # "not proven", never "written".
        self.nothing_written = nothing_written

CANDIDATE_PARTITIONS = [
    "rootfs", "data", "kernel", "boot", "uboot", "u-boot", "misc", "splash",
    "recoverysplash", "updatesplash", "trust", "uboot-env", "env", "idbloader",
    "oem", "vendor", "userdata", "system", "cache", "az01-internal",
]
GETVARS = ["version-bootloader", "power-source", "max-download-size",
           "sparse-image-support", "product", "serialno", "secure", "unlocked"]

# The one permitted `oem` command is the vendor's fastboot unlock code. The code
# itself is NOT stored in this toolkit — only the SHA-256 of the expected value is
# pinned here. At flash time the code is read from the user's OWN MX5 installer
# (load_oem_unlock, below) and verified against this hash; a missing, ambiguous or
# mismatched code is refused before anything is sent to the device, and the fastboot
# allow-list refuses ALL `oem` commands until a verified code has been loaded.
KNOWN_OEM_UNLOCK_SHA256 = "f10b2ec4fa713c1f1d1f584934f501a150119acede06e6012006aa1352e8121c"
# The accepted set starts with the one pinned value above. It is AUGMENTABLE (like
# KNOWN_STOCK_ROOTFS_SHA256) so tests, and a user who has independently verified a new
# official release's unlock value, can add a hash — never the code itself, only its
# SHA-256. A code read from the installer is accepted only if its hash is in this set.
_ACCEPTED_OEM_UNLOCK_SHA256 = {KNOWN_OEM_UNLOCK_SHA256}

def register_known_oem_unlock(sha256: str) -> None:
    """Add an accepted OEM-unlock SHA-256 to the pinned set (tests / an independently
    verified official release). The code itself is never stored — only its hash."""
    _ACCEPTED_OEM_UNLOCK_SHA256.add((sha256 or "").lower())
# Strict shape of the full token in the updater binary (prefix is a format marker,
# not the secret — the secret entropy is the 16 hex chars, which live only in the
# installer). Used both to find it and to mask it out of any output.
_OEM_UNLOCK_RE = re.compile(r"inmusic-unlock-magic-[0-9a-f]{16}")
_OEM_UNLOCK_RE_B = re.compile(rb"inmusic-unlock-magic-[0-9a-f]{16}")
_loaded_oem_unlock = None          # set by load_oem_unlock(); masked everywhere it is shown
FLASHABLE_PARTITIONS = {"rootfs"}


def _mask_unlock(text) -> str:
    """Mask the unlock code anywhere it might appear in output, logs or errors, so it
    is never shown. Masks both the loaded value and the generic vendor token shape."""
    s = str(text)
    if _loaded_oem_unlock:
        s = s.replace(_loaded_oem_unlock, "<oem-unlock>")
    return _OEM_UNLOCK_RE.sub("<oem-unlock>", s)


def oem_unlock_loaded() -> bool:
    return _loaded_oem_unlock is not None


def clear_oem_unlock() -> None:
    """Forget any loaded code (used between flashes and by tests)."""
    global _loaded_oem_unlock
    _loaded_oem_unlock = None


def load_oem_unlock(mx5_installer: str, work: str | None = None) -> str:
    """Read the fastboot OEM-unlock code from the user's OWN MX5 installer and verify
    it against the pinned SHA-256. The code is never stored in the toolkit; it is read
    from the updater executable inside the installer the user already supplies with
    --stock. Sets the module-global loaded code (used by the allow-list guard and the
    single unlock step) and returns it. Raises FlashError — with the code masked — if
    it is missing, ambiguous, or does not match the pin. Call this BEFORE any flash of
    any path, so a failure happens before anything is sent to the device."""
    global _loaded_oem_unlock
    from . import installer as _I
    import tempfile
    work = work or tempfile.mkdtemp(prefix="hroem-")
    try:
        try:
            files = _I.extract_installer_files(mx5_installer, work)
        except Exception as e:
            raise FlashError(f"could not open the MX5 installer to read the unlock code: "
                             f"{_mask_unlock(e)}")
        found = set()
        for f in files:
            try:
                data = open(f, "rb").read()
            except Exception:
                continue
            for m in _OEM_UNLOCK_RE_B.findall(data):
                found.add(m)
        if not found:
            raise FlashError(
                "could not find the fastboot unlock code in the MX5 installer. Pass the "
                "official MX5 updater via --stock — the code is in its updater executable "
                "(the Mac .zip works, and so does the Windows .exe). Nothing was sent to the "
                "device.")
        if len(found) > 1:
            raise FlashError(f"found {len(found)} different unlock codes in the installer — "
                             f"ambiguous; refusing. Nothing was sent to the device.")
        tok = found.pop()
        if hashlib.sha256(tok).hexdigest().lower() not in _ACCEPTED_OEM_UNLOCK_SHA256:
            raise FlashError("the unlock code in the installer did not match the pinned "
                             "SHA-256 — refusing. Nothing was sent to the device.")
        _loaded_oem_unlock = tok.decode("ascii")
        return _loaded_oem_unlock
    finally:
        shutil.rmtree(work, ignore_errors=True)

# The rootfs partition slot, CONFIRMED from the author's real eMMC image (2026-12-19):
# LBA 17408..1041407 @ 512 B = 524288000 bytes (500 MiB). The MX5 fastboot does NOT
# implement `getvar partition-size:rootfs` (it answers "Variable not implemented"), so
# the live slot size can't be read on this unit — we fall back to this confirmed value
# and REFUSE anything larger, rather than skip the size check.
CONFIRMED_ROOTFS_SLOT_BYTES = 524288000

# Pinned SHA-256s of KNOWN-GOOD stock MX5 rootfs images. The `--stock` restore path
# derives a rootfs hash from whatever installer the user points at, then flashes an
# image that matches it. If that "installer" were in fact a hybrid, its rootfs would
# differ and --stock would otherwise happily certify the hybrid as a stock restore.
# So the derived hash MUST be one of these. This is a SAFE-DIRECTION allowlist: it can
# only ever REJECT (an unrecognised stock rootfs), never make an unverified image
# trusted on its own — the image is still matched byte-for-byte to the installer's
# rootfs regardless. The set is AUGMENTABLE (register_known_stock_rootfs) so tests, and
# a user who has independently verified a new official release, can add a hash.
#
KNOWN_STOCK_ROOTFS_SHA256 = {
    # MX5 firmware 2.7 stock rootfs. CONFIRMED (2026-12-19): this matches the rootfs in
    # the official MX5 2.7 installer and is the image the author restored to the unit.
    "cdaf43d609f44266eaa008e6d52edc3a5a0e4b92d8e3e20191aa386920d944bc",
}

def register_known_stock_rootfs(sha256: str) -> None:
    """Add a known-good stock rootfs SHA-256 to the pinned set (used by tests and by a
    user who has independently verified a new official stock release)."""
    KNOWN_STOCK_ROOTFS_SHA256.add((sha256 or "").lower())

def is_known_stock_rootfs(sha256: str) -> bool:
    """True if this SHA-256 is a pinned known-good stock MX5 rootfs."""
    return (sha256 or "").lower() in {h.lower() for h in KNOWN_STOCK_ROOTFS_SHA256}

# The guard is an EXACT ALLOWLIST (not a blocklist). Only these five command
# shapes are ever allowed to reach `fastboot`; everything else is refused at this
# one choke point, so neither the toolkit nor a typo can brick the unit. A
# blocklist would miss things like `-w`, `flashall`, `update`, `set_active`,
# `flash:raw`, `stage`, or `--force flash uboot` (where the first token isn't
# `flash`); an allowlist is immune to those by construction.
#
#   devices                         (enumerate — read-only)
#   getvar <var>                    (read-only query of any variable)
#   oem <verified unlock>           (the single inMusic unlock, loaded+verified from
#                                    the installer; refused outright if none is loaded)
#   flash rootfs <image>            (the ONLY write, and only to rootfs)
#   reboot                          (leave update mode)
#   usb-test-download <bytes>       (the USB test: `download:` of made-up test data into the
#                                    device's memory and NOTHING after it. Not a fastboot
#                                    program command: only the libusb transport knows it, and
#                                    there it runs on a session that can send getvar and
#                                    download only. No flash, erase, oem or reboot. The USB
#                                    test sends the one verified `oem <unlock>` BEFORE it, as
#                                    its own command through this same allow-list: bootloader
#                                    0.4 answers a download with "permission denied" until it
#                                    has had the unlock.)
USB_TEST_VERB = "usb-test-download"
USB_TEST_BYTES = 448 * 1024 * 1024        # the size of the real firmware image

def _assert_safe_fastboot(args):
    a = tuple(args)
    if not a:
        return                                    # no-op invocation
    # reject any option-like argument: no allowed command takes a dash flag, and this
    # stops things like `flash rootfs -w` / `getvar -w` sneaking a flag past the shapes.
    if any(isinstance(x, str) and x.startswith("-") for x in a):
        raise RuntimeError(f"refusing fastboot command {_mask_unlock(list(a))}: option-like "
                           f"arguments (starting with '-') are not allowed.")
    if a == ("devices",) or a == ("reboot",):
        return
    if len(a) == 2 and a[0] == "getvar":
        return                                    # read-only, any variable
    if len(a) == 2 and a[0] == "oem":
        # The ONLY permitted oem command is the one unlock code that has been loaded and
        # verified from the installer. If none is loaded, ALL oem commands are refused.
        if _loaded_oem_unlock is not None and a[1] == _loaded_oem_unlock:
            return
        raise RuntimeError(
            "refusing fastboot `oem` command: the one permitted unlock code must be "
            "loaded and verified from the MX5 installer first (none is loaded, or the "
            "value does not match the verified code). No oem command is allowed otherwise.")
    if len(a) == 3 and a[0] == "flash" and a[1] in FLASHABLE_PARTITIONS:
        return                                    # flash rootfs <image>
    if len(a) == 2 and a[0] == USB_TEST_VERB and isinstance(a[1], str) and a[1].isascii() \
            and a[1].isdigit() and 0 < int(a[1]) <= CONFIRMED_ROOTFS_SLOT_BYTES:
        return                                    # download-only USB test, never larger than the slot
    raise RuntimeError(
        f"refusing fastboot command {_mask_unlock(list(a))}: the toolkit ALLOWS ONLY "
        f"`devices`, `getvar <var>`, the one verified `oem <unlock>`, "
        f"`flash rootfs <image>`, and `reboot`. Everything else is blocked — "
        f"including erase/format/-w/flashall/update/set_active/flash:raw/stage/"
        f"--force …/flashing/boot/continue/reboot-bootloader and any other oem or "
        f"flash target.")

def _fb_run(*args, serial=None, timeout=10):
    """Run fastboot, returning (returncode, output). returncode 255 on an exception
    (fastboot missing, timeout, etc.). The guard runs first, as always.

    start_new_session=True puts fastboot in its OWN process group/session, so a Ctrl-C typed
    in the terminal (delivered to the foreground process GROUP) does NOT reach fastboot — an
    interrupted write is the one thing that can brick the unit. The front-end also installs a
    SIGINT handler for the whole flash; this is the belt to that braces."""
    _assert_safe_fastboot(args)
    # Transport choice happens only AFTER the allow-list above has approved the command. The default
    # is Google's fastboot program, exactly as before; "libusb" sends the same command directly.
    from . import hostos
    if hostos.fastboot_backend() == "libusb":
        from . import fastboot_usb
        try:
            return fastboot_usb.run(args, serial=serial, timeout=timeout)
        except Exception as e:
            return 255, f"<error: {e}>"
    if args and args[0] == USB_TEST_VERB:
        # not a command of the fastboot program: never hand it one
        return 1, "FAILED (the USB test runs over the libusb connection only)"
    fb = shutil.which("fastboot") or "fastboot"
    cmd = [fb] + (["-s", serial] if serial else []) + list(args)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           start_new_session=True)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:
        return 255, f"<error: {e}>"

def _fb(*args, serial=None, timeout=10):
    return _fb_run(*args, serial=serial, timeout=timeout)[1]

def _step_failed(rc: int, out: str) -> bool:
    """True if a fastboot step clearly failed. fastboot prints 'FAILED (...)' on
    error and a non-zero exit; our wrapper returns 255 + '<error: ...>' if the
    process itself could not run. Either means: stop, do not continue."""
    if rc != 0:
        return True
    if "<error:" in out:
        return True
    return bool(re.search(r"\bFAIL", out, re.IGNORECASE))

def _flash_succeeded(rc: int, out: str) -> bool:
    """Decide whether a `flash rootfs` step actually wrote the image.

    Newer fastboot first probes for an Android super / dynamic-partition layout
    the MX5 does not have, and prints a benign `FAILED (...)` on that *lookup* line
    before it goes on to send and write the rootfs normally. `_step_failed()` treats
    any 'FAILED' substring as a failed flash, so on the author's real hardware (v5.1 flash
    log) the tool stopped before rebooting even though the write completed OKAY.

    So the flash step is judged by fastboot's own result, not by substring:
      * the process must exit 0 (non-zero exit / timeout / our '<error:' => fail);
      * there must be a `Sending ... rootfs ...` line ending OKAY, AND a
        `Writing ... rootfs ...` line ending OKAY — a missing Writing OKAY is a
        failure;
      * a `FAILED` ON the Sending-rootfs or Writing-rootfs line is a real failure;
      * a `FAILED` on any OTHER (lookup-style: getvar / is-logical / super) line is
        ignored.
    Anything ambiguous returns False, so the caller does NOT reboot and exits
    non-zero.
    """
    if rc != 0:
        return False
    if "<error:" in out:
        return False
    # EVERY Sending-rootfs and Writing-rootfs line must end OKAY — not just one. A large
    # image is sent in several sparse chunks ("Sending sparse 'rootfs' 2/3 … / Writing
    # 'rootfs' …" repeated); if any one chunk's Writing isn't OKAY (FAILED, or a line
    # with neither OKAY nor FAILED, i.e. ambiguous) the flash is incomplete. Lines that
    # are neither Sending- nor Writing-rootfs (the benign super/is-logical lookup FAILED)
    # are ignored. We require at least one of each to have appeared.
    sends = writes = 0
    for raw in (out or "").splitlines():
        low = raw.strip().lower()
        if not low:
            continue
        is_send = low.startswith("sending") and "rootfs" in low
        is_write = low.startswith("writing") and "rootfs" in low
        if not (is_send or is_write):
            continue                         # other line: benign lookup FAILED ignored
        line_ok = ("okay" in low) and ("fail" not in low)
        if not line_ok:
            return False                     # this send/write chunk didn't confirm OKAY
        if is_send:
            sends += 1
        else:
            writes += 1
    # at least one of each, AND a Writing OKAY for EVERY Sending chunk — this closes the
    # gap where the last sparse chunk is sent but its write never confirms (writes < sends).
    return sends >= 1 and writes >= sends

def _parse_fastboot_size(out: str):
    """Pull a byte size out of a `getvar partition-size:...` / `max-download-size`
    response (hex 0x… or decimal), or None if the var isn't exposed."""
    if not out or "<error:" in out or re.search(r"\bFAIL", out, re.IGNORECASE):
        return None
    m = re.search(r"(0x[0-9a-fA-F]+|\b\d{3,}\b)", out)
    if not m:
        return None
    tok = m.group(1)
    try:
        return int(tok, 16) if tok.lower().startswith("0x") else int(tok)
    except ValueError:
        return None

def _getvar_value(out: str) -> str:
    """The value of a `getvar` reply, e.g. '0.4' from 'version-bootloader: 0.4', or
    'ext4' from 'partition-type:rootfs: ext4' — the variable name can itself contain
    a colon, so take the text after the LAST colon."""
    for line in (out or "").splitlines():
        line = line.strip()
        if "<error:" in line:
            return ""
        if ":" in line:
            return line.rsplit(":", 1)[1].strip()
        if line and "finished" not in line.lower():
            return line
    return ""

# ---- flash sidecar ---------------------------------------------------------
# A build writes a small JSON sidecar next to the RAW rootfs image it produces,
# recording the image's SHA-256, size, and whether it is flash-ready. flash-rootfs
# reads it so it can (a) validate the exact bytes it is about to write and (b)
# REFUSE the hybrid (flash_ready False). Firmware bytes are never trusted blind.
FLASH_SIDECAR_SUFFIX = ".hrflash.json"

def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def write_flash_sidecar(rootfs_img: str, kind: str, flash_ready: bool, extra: dict | None = None) -> str:
    meta = {"kind": kind, "flash_ready": bool(flash_ready),
            "sha256": sha256_file(rootfs_img), "size": os.path.getsize(rootfs_img),
            "ext4": True}
    if extra:
        meta.update(extra)
    path = rootfs_img + FLASH_SIDECAR_SUFFIX
    with open(path, "w") as f:
        json.dump(meta, f, indent=2)
    return path

def read_flash_sidecar(rootfs_img: str):
    path = rootfs_img + FLASH_SIDECAR_SUFFIX
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None

def assert_backup_image_content(rootfs_img):
    """Content-verify a recon/backup rootfs image before it may be flashed via its
    sidecar. A sidecar is just a JSON file: flipping `flash_ready` to true on a hybrid
    must NOT be enough to flash it (the reviewer demonstrated exactly that). So instead
    of trusting the label, extract the backup machinery FROM THE IMAGE and byte-match it
    to the shipped assets, and confirm the enable symlink is present. A plain hybrid
    lacks these files, so a relabelled hybrid is refused here. Requires debugfs
    (e2fsprogs). Raises FlashError on any missing/altered file."""
    from . import slim, backup as BK
    slim._ensure_tools_path()
    if not shutil.which("debugfs"):
        raise FlashError("debugfs not found — install e2fsprogs so the backup image's content "
                         "can be verified before flashing (brew install e2fsprogs).")
    import tempfile
    for dst, asset, _mode in BK.ADDED_FILES:
        want = open(os.path.join(BK.ASSETS, asset), "rb").read()
        fd, tmp = tempfile.mkstemp(prefix="hrflash-ck-"); os.close(fd)
        try:
            subprocess.run(["debugfs", "-R", f'dump "{dst}" {slim.dq(tmp)}', rootfs_img],
                           capture_output=True, text=True, env=hostos.c_env())
            try:
                with open(tmp, "rb") as f:
                    got = f.read()
            except OSError:
                got = b""
        finally:
            try: os.unlink(tmp)
            except OSError: pass
        if not got:
            raise FlashError(f"refusing to flash: {dst} is MISSING from the image — this is not a "
                             f"recon/backup rootfs. A sidecar label is not enough; the backup "
                             f"machinery must actually be present in the image.")
        if got != want:
            raise FlashError(f"refusing to flash: {dst} in the image does NOT match the shipped "
                             f"asset {asset!r} — the backup machinery was altered, or it was built "
                             f"by a different hrpatch version (rebuild it with `backup`), or this "
                             f"is not the real backup image.")
    lrel, ltarget = BK.ADDED_SYMLINK
    out = subprocess.run(["debugfs", "-R", f'stat "{lrel}"', rootfs_img],
                         capture_output=True, text=True, env=hostos.c_env()).stdout
    if "File not found" in out or "stat:" in out or not out.strip():
        raise FlashError(f"refusing to flash: the backup enable symlink {lrel} is missing — this "
                         f"is not a valid recon/backup rootfs.")
    # it must be a symlink, and point where the service expects — not at some other unit.
    m = re.search(r'Fast link dest:\s*"(.*?)"', out)
    got_target = m.group(1) if m else None
    if "symlink" not in out.lower() or got_target != ltarget:
        raise FlashError(f"refusing to flash: the backup enable symlink {lrel} points to "
                         f"{got_target!r}, not the expected {ltarget!r} — not a valid recon/backup "
                         f"rootfs (the enable link was altered or redirected).")

def have_fastboot() -> bool:
    from . import hostos
    if hostos.fastboot_backend() == "libusb":
        from . import fastboot_usb
        return fastboot_usb.available()
    return shutil.which("fastboot") is not None

def devices():
    if not have_fastboot():
        return []
    out = _fb("devices")
    return [l.split()[0] for l in out.splitlines()
            if l.strip() and "<error" not in l and "\t" in l]

def devices_masked():
    """The connected serials with each masked for display/sharing (keep a short
    suffix). Use this anywhere the list is printed; use devices() only to target."""
    return [_redact_serial(s) for s in devices()]

def classify_devices():
    """Classify what `fastboot devices` currently shows, for the install/restore wait
    loop — WITHOUT ever de-duplicating (flash_rootfs still demands exactly one entry).

      ('none', [])              nothing in update mode yet
      ('one', [serial])         exactly one entry — ready
      ('dup_same', [s, s, …])   the SAME serial listed more than once: a known macOS
                                USB glitch (one MX5, a flaky cable/port). Explain and
                                keep waiting; do NOT collapse to one and proceed.
      ('multi_different', [...]) two or more DIFFERENT serials: more than one device —
                                ask the user to connect only the MX5.
    Serials are never shown to the user; callers use the count/kind only."""
    ds = devices()
    if not ds:
        return ("none", ds)
    if len(ds) == 1:
        return ("one", ds)
    if len(set(ds)) == 1:
        return ("dup_same", ds)
    return ("multi_different", ds)

def _redact_serial(value: str) -> str:
    """Mask a device serial so the report is safe to paste/share, keeping only a
    short suffix for correlation. `value` is the full `getvar serialno` output,
    which on fastboot is like 'serialno: ABCD1234' plus a trailing 'Finished.
    total time: …' line — so pull the serial off its own line, not the tail."""
    serial = ""
    for line in value.splitlines():
        line = line.strip()
        if line.lower().startswith("serialno"):
            serial = line.split(":", 1)[-1].strip()
            break
        if ":" not in line and line and "finished" not in line.lower():
            serial = line            # bare value form
            break
    if len(serial) <= 4:
        return "****"
    return "…" + serial[-4:]

EXT4_MAGIC_OFFSET = 0x438           # superblock magic lives 0x38 into the 1024-byte sb at LBA2
EXT4_MAGIC = b"\x53\xef"            # 0xEF53, little-endian

def _validate_rootfs_image(rootfs_img, reference_sha256, expected_size, run_e2fsck):
    """Fully validate the input BEFORE any device is touched. Raises FlashError on
    any problem; returns (size, sha256). Checks, in order:
      * file exists and is non-empty
      * exact byte size, when expected_size is given
      * ext4 superblock magic (0xEF53) — not an installer, dump, or junk
      * clean read-only e2fsck (filesystem is consistent), when run_e2fsck
      * SHA-256 matches the known-good reference (stock or recon rootfs) — REQUIRED:
        we never flash firmware bytes we haven't matched to something trusted.
    """
    if not os.path.isfile(rootfs_img):
        raise FlashError(f"rootfs image not found: {rootfs_img}")
    size = os.path.getsize(rootfs_img)
    if size == 0:
        raise FlashError(f"refusing to flash {rootfs_img!r}: file is empty")
    if expected_size is not None and size != expected_size:
        raise FlashError(f"refusing to flash {rootfs_img!r}: size is {size} bytes, expected "
                         f"{expected_size} (the size of the trusted reference image — the stock "
                         f"rootfs, or the recon/backup rootfs just built). This is the IMAGE's "
                         f"expected size, not the partition slot (the slot size is read from the "
                         f"device). Wrong image or a bad build.")
    with open(rootfs_img, "rb") as f:
        f.seek(EXT4_MAGIC_OFFSET)
        magic = f.read(2)
    if magic != EXT4_MAGIC:
        raise FlashError(
            f"refusing to flash {rootfs_img!r}: it is not an ext4 filesystem "
            f"(ext4 superblock magic 0xEF53 is missing at offset {EXT4_MAGIC_OFFSET}). "
            f"The rootfs slot must only ever receive an ext4 rootfs image — this guard "
            f"stops a wrong file (an installer, a full-disk dump, junk) being written.")
    if run_e2fsck:
        from . import slim
        slim._ensure_tools_path()
        if not shutil.which("e2fsck"):
            raise FlashError("e2fsck not found — install e2fsprogs so the image can be "
                             "integrity-checked before flashing (brew install e2fsprogs).")
        r = subprocess.run(["e2fsck", "-fn", rootfs_img], capture_output=True, text=True, env=hostos.c_env())
        if r.returncode != 0:
            raise FlashError(f"refusing to flash: e2fsck is not clean (rc={r.returncode}) — the "
                             f"image filesystem is damaged:\n{(r.stdout or r.stderr)[-400:]}")
    sha = sha256_file(rootfs_img)
    if not reference_sha256:
        raise FlashError(
            "refusing to flash without a reference: pass the SHA-256 of the exact image you "
            "intend to write (the stock rootfs, or the recon/backup rootfs just built — the "
            "build writes a .hrflash.json sidecar with it). We never flash unverified bytes.\n"
            f"  this image's SHA-256 = {sha}")
    if sha.lower() != reference_sha256.lower():
        raise FlashError(f"refusing to flash: image SHA-256 {sha} does NOT match the reference "
                         f"{reference_sha256} — this is not the image you verified.")
    return size, sha

# `reboot` is answered at once or not at all (a device that restarts may never send its OKAY):
# a long wait here only keeps "don't unplug" on the screen after the device has already left.
REBOOT_TIMEOUT = 15        # seconds for the reboot command itself
REBOOT_GONE_WAIT = 5       # then up to this long for the device to drop out of `devices`

# Set by a front-end: called once, when flash rootfs has returned OKAY (the image IS written),
# before `reboot` is sent.
on_written = None

def flash_rootfs(rootfs_img, serial=None, do_reboot=True, *,
                 reference_sha256=None, expected_size=None, run_e2fsck=True,
                 require_bootloader="0.4", require_power="ac"):
    """Flash a rootfs image through the guarded choke point. This is the ONLY write
    path the toolkit offers, and the allowlist guard makes it physically unable to
    touch anything but the rootfs partition.

    Full validation happens BEFORE the device is unlocked:
      * the image is a real, consistent ext4 of the expected size whose SHA-256
        matches a trusted reference (see `_validate_rootfs_image`);
      * exactly one device is in firmware-update mode;
      * the device profile matches the MX5 recon profile — bootloader `require_bootloader`,
        power source `require_power` (mains, never battery), and max-download big
        enough for the image, plus the rootfs slot (when exposed) not smaller.
    Only then: the one documented unlock, then flash rootfs. It STOPS at the first
    failed step (non-zero exit / FAILED / timeout) and NEVER sends `reboot` after a
    failed flash — it leaves the unit in update mode so you can retry. On any failure
    it raises FlashError (carrying the transcript) so the caller exits non-zero; on
    success it returns the transcript. Requires `fastboot`."""
    # validate the input first — a wrong/junk file is refused even before we require
    # fastboot, so the check holds on any box.
    img_size, _sha = _validate_rootfs_image(rootfs_img, reference_sha256,
                                            expected_size, run_e2fsck)

    if not have_fastboot():
        raise FlashError("fastboot not found — brew install android-platform-tools")

    # exactly one device: ambiguous (or zero) targets are refused, so we never flash
    # the wrong unit. A caller that passes an explicit serial has already chosen.
    if serial is None:
        ds = devices()
        if len(ds) != 1:
            raise FlashError(
                f"refusing to flash: need exactly one device in firmware-update mode, "
                f"found {len(ds)}. Connect only the MX5 (and nothing else in fastboot).")
        serial = ds[0]

    transcript = []
    def step(label, *args, timeout=10):
        rc, out = _fb_run(*args, serial=serial, timeout=timeout)
        # mask the unlock code in anything recorded for display (fastboot may echo args)
        transcript.append((_mask_unlock(label), _mask_unlock((out + f"\n[fastboot exit code: {rc}]").strip())))
        return rc, out

    # read-only preflight, then ENFORCE the expected device profile before writing.
    pre = {}
    for v in ("version-bootloader", "power-source", "partition-type:rootfs",
              "partition-size:rootfs", "max-download-size"):
        _, out = step(f"getvar {v}", "getvar", v)
        pre[v] = out

    if require_bootloader:
        bl = _getvar_value(pre["version-bootloader"])
        if bl != require_bootloader:
            raise FlashError(f"refusing to flash: bootloader is {bl!r}, expected "
                             f"{require_bootloader!r} (the MX5 recon profile). Wrong/updated "
                             f"device — not writing.", transcript)
    if require_power:
        pw = _getvar_value(pre["power-source"])
        if require_power not in pw:
            raise FlashError(f"refusing to flash: power source is {pw!r}, expected "
                             f"{require_power!r} (mains). Flashing on battery risks a brick.",
                             transcript)
    # the target partition must actually be the ext4 rootfs (documented as required,
    # and it is what recon saw). An unreadable or non-ext4 type is refused.
    ptype = _getvar_value(pre.get("partition-type:rootfs", "")).lower()
    if ptype != "ext4":
        raise FlashError(f"refusing to flash: partition-type:rootfs is {ptype or '(unreadable)'!r}, "
                         f"expected 'ext4'. Not the expected rootfs slot — not writing.", transcript)

    slot = _parse_fastboot_size(pre.get("partition-size:rootfs", ""))
    maxdl = _parse_fastboot_size(pre.get("max-download-size", ""))
    # The MX5 doesn't implement partition-size:rootfs, so `slot` is usually None here.
    # Don't silently skip the fit check — fall back to the CONFIRMED slot size and refuse
    # anything larger. (If the device ever does report a size, that live value wins.)
    slot_source = "device"
    if slot is None:
        slot, slot_source = CONFIRMED_ROOTFS_SLOT_BYTES, "confirmed fallback (device did not report it)"
    if img_size > slot:
        raise FlashError(f"refusing to flash: image is {img_size} bytes but the rootfs slot is "
                         f"only {slot} bytes [{slot_source}] — it would not fit.", transcript)
    # max-download-size must be readable: without it we cannot confirm the transfer
    # will complete, and a silently-truncated download could write a short rootfs.
    if maxdl is None:
        raise FlashError("refusing to flash: could not read max-download-size from the device — "
                         "without it we cannot confirm the transfer will complete in one chunk. "
                         "Not writing; leave the unit in update mode and retry.", transcript)
    if img_size > maxdl:
        raise FlashError(f"refusing to flash: image is {img_size} bytes, larger than the device's "
                         f"max-download-size {maxdl} — the transfer cannot complete.", transcript)

    # the one allowed unlock, then flash rootfs only. Stop at the FIRST failure.
    # The code must already have been loaded + verified from the installer (load_oem_unlock),
    # before any FLASH prompt. The label is masked; the code never appears in output.
    if _loaded_oem_unlock is None:
        raise FlashError("no verified unlock code is loaded — refusing to flash. The code is "
                         "read from the MX5 installer (--stock) and verified before flashing; "
                         "nothing was sent to the device.", transcript)
    rc, out = step("oem <unlock>", "oem", _loaded_oem_unlock, timeout=600)
    if _step_failed(rc, out):
        raise FlashError("unlock step failed — NOT flashing, NOT rebooting. "
                         "The device was not written; leave it in update mode and retry.",
                         transcript)

    rc, out = step("flash rootfs", "flash", "rootfs", rootfs_img, timeout=600)
    _add_usb_details(transcript, "flash rootfs")
    if not _flash_succeeded(rc, out) and _never_sent("rootfs", out):
        # The transport says flash:rootfs was never sent: the image did not get into the
        # device's memory (after its own retries), so the write never began.
        raise FlashError(
            "the image could not be sent to the device, so flash:rootfs was never sent and "
            "NOTHING was written. NOT rebooting. The device will start as before.",
            transcript, nothing_written=True)
    if not _flash_succeeded(rc, out):
        raise FlashError(
            "flash rootfs did not complete cleanly — NOT rebooting. The write is judged "
            "by fastboot's exit code plus the 'Sending rootfs' and 'Writing rootfs' OKAY "
            "lines; one of those was missing or FAILED (a benign super-partition lookup "
            "FAILED is ignored, so this is a real failure or an ambiguous result). Leave the "
            "unit in update mode; the rootfs may be partially written, so re-run the flash "
            "before you power-cycle.", transcript)

    # The image is written. From here nothing can harm the device: tell the front-end, so it can
    # stop saying "don't unplug" while the restart is asked for.
    if on_written is not None:
        try:
            on_written()
        except Exception:
            pass
    if do_reboot:
        rc, out = step("reboot", "reboot", timeout=REBOOT_TIMEOUT)   # only reached after a clean flash
        _add_left_behind(transcript)
        if _step_failed(rc, out):
            # No (clean) answer to `reboot`. A device that restarts may never send its OKAY, so
            # look whether it is still in update mode: gone means it restarted, and that is a
            # normal end. Only a device that is still there did not restart.
            gone, seen = _left_update_mode(serial)
            transcript.append(("reboot: is the device still in update mode?", seen))
            if gone:
                return transcript
            # The rootfs IS written — don't call this a failed flash. But the reboot
            # command didn't confirm, so the caller must not print "flash complete".
            raise FlashError(
                "flash rootfs SUCCEEDED and the rootfs IS written, but the `reboot` command "
                "did not confirm. Power-cycle the unit manually (unplug and replug its power); "
                "do NOT re-flash.", transcript, flashed_ok=True)
    return transcript


def _left_update_mode(serial, wait=None):
    """After a `reboot` that got no clean answer: is the device `serial` gone from `devices`?
    Looks for up to `wait` seconds, because a restarting device takes a moment to drop off USB.
    Returns (gone, what was seen). Gone only if a `devices` listing WORKED and does not show it;
    if the listing itself fails, nothing is known and the answer is no."""
    end = time.time() + (REBOOT_GONE_WAIT if wait is None else wait)
    seen = "no listing"
    while True:
        rc, out = _fb_run("devices", timeout=5)
        if rc == 0 and "<error" not in out:
            here = [l.split()[0] for l in out.splitlines() if l.strip() and "\t" in l]
            if serial not in here:
                return True, f"no: `devices` no longer shows it ({len(here)} other device(s)), so it restarted"
            seen = "yes: `devices` still shows it"
        else:
            seen = f"unknown: `devices` could not be read (exit code {rc})"
        if time.time() >= end:
            return False, seen
        time.sleep(0.5)

def _never_sent(part, out):
    """True only if the libusb transport put its own "never sent" line in the output."""
    from . import fastboot_usb
    return fastboot_usb.never_sent(part) in (out or "")


def _add_left_behind(transcript):
    """If the libusb transport had to leave a libusb call behind because it did not come back
    (see fastboot_usb.bounded), say so in the transcript, so it is in the log."""
    from . import hostos
    if hostos.fastboot_backend() != "libusb":
        return
    from . import fastboot_usb
    if fastboot_usb.left_behind:
        transcript.append(("libusb calls that did not come back (left behind, the flow went on)",
                           ", ".join(fastboot_usb.left_behind)))


def _add_usb_details(transcript, label):
    """What the libusb transport noted about the link during the step just run (speed, endpoints,
    where a download stopped, each retry, libusb's debug output) goes in the transcript as its own
    entry, so it reaches the log without being read by the OKAY/FAILED parsers."""
    from . import hostos
    if hostos.fastboot_backend() != "libusb":
        return
    from . import fastboot_usb
    if fastboot_usb.last_details:
        transcript.append((f"{label}: USB details", _mask_unlock("\n".join(fastboot_usb.last_details))))


def usb_test(serial=None, size=USB_TEST_BYTES, require_bootloader="0.4"):
    """The USB test: the same read-only queries as a flash, the one verified unlock, then ONLY a
    download of `size` bytes of made-up test data into the device's memory, in the same chunks and
    with the same retries as the real thing. The unlock comes FIRST: the MX5's bootloader (0.4)
    refuses a download with "permission denied" until it has had it, exactly as before a flash.
    It sends no flash, no erase and no reboot: the only commands it can issue are `getvar`, the
    one loaded and verified `oem <unlock>` and `usb-test-download` (see the allow-list), and the
    transport runs the download on a session that can put nothing but getvar: and download: on
    the wire. The unlock code must have been loaded and verified from the user's own MX5 updater
    (load_oem_unlock) before this is called; without it nothing at all is sent.

    Returns the transcript on success; raises FlashError (with the transcript, nothing_written=True)
    otherwise. Nothing on the device is changed either way; turning it off and on clears the test
    data from its memory."""
    transcript = []
    def fail(msg):
        return FlashError(msg, transcript, nothing_written=True)
    from . import hostos
    if hostos.fastboot_backend() != "libusb":
        raise fail("the USB test runs over the libusb connection only (HRPATCH_FASTBOOT=libusb).")
    if not have_fastboot():
        raise fail("libusb could not be loaded.")
    if _loaded_oem_unlock is None:
        raise fail("no verified unlock code is loaded: the MX5 refuses a download without it. The code is "
                   "read from the MX5 updater and verified first; nothing was sent to the device.")
    if serial is None:
        ds = devices()
        if len(ds) != 1:
            raise fail(f"need exactly one device in firmware-update mode, found {len(ds)}.")
        serial = ds[0]
    def step(label, *args, timeout=10):
        rc, out = _fb_run(*args, serial=serial, timeout=timeout)
        transcript.append((label, (out + f"\n[fastboot exit code: {rc}]").strip()))
        return rc, out
    pre = {}
    for v in ("version-bootloader", "power-source", "partition-type:rootfs",
              "partition-size:rootfs", "max-download-size"):
        _, out = step(f"getvar {v}", "getvar", v)
        pre[v] = out
    bl = _getvar_value(pre["version-bootloader"])
    if require_bootloader and bl != require_bootloader:
        raise fail(f"bootloader is {bl!r}, expected {require_bootloader!r}: this does not look like "
                   f"an MX5 in update mode. Nothing was sent.")
    maxdl = _parse_fastboot_size(pre.get("max-download-size", ""))
    if maxdl is None or size > maxdl:
        raise fail(f"the device's max-download-size ({maxdl}) does not allow a {size}-byte download. "
                   f"Nothing was sent.")
    # the unlock FIRST, then the download (the order of a flash). The label is masked; the code
    # never appears in output. Stop at the first failure: no download after a failed unlock.
    rc, out = step("oem <unlock>", "oem", _loaded_oem_unlock, timeout=600)
    if _step_failed(rc, out):
        raise fail("the unlock step failed, so the test download was not sent. Nothing was written.")
    rc, out = step("usb-test download", USB_TEST_VERB, str(size), timeout=600)
    _add_usb_details(transcript, "usb-test download")
    if rc != 0 or "usb-test:" not in out:
        raise fail("the test download did not go through.")
    return transcript

def sweep(serial=None, redact=True):
    """Read-only getvar sweep. With redact=True (default) the device serial in the
    returned report is masked, so the report can be shared without leaking it."""
    report = {"getvar": {}, "partitions": {}}
    for v in GETVARS:
        out = _fb("getvar", v, serial=serial)
        if v == "serialno" and redact and "<error" not in out:
            out = _redact_serial(out)
        report["getvar"][v] = out
    for part in CANDIDATE_PARTITIONS:
        r = _fb("getvar", f"partition-type:{part}", serial=serial)
        if "FAIL" not in r.upper() and "not found" not in r.lower() and "<error" not in r:
            report["partitions"][part] = r
    return report

if __name__ == "__main__":
    ds = devices()
    print("fastboot devices:", devices_masked() or "(none — put the MX5 in firmware-update mode and connect USB)")
    if ds:
        import json; print(json.dumps(sweep(ds[0]), indent=2))
