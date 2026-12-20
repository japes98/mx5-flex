"""
Verify a full-eMMC backup image that was dd'd from the MX5 (the read-only gadget
disk) on the Mac. A dd that stops early still leaves a file whose shasum looks
valid, so a checksum alone proves nothing — this checks the image is WHOLE and
internally consistent, and that its rootfs matches the known-stock rootfs.

Checks (any failure => FAILED):
  * size: the image is exactly `disk_bytes` (the gadget disk's reported size), so
    a truncated dd is caught.
  * GPT: a valid primary GPT at LBA 1 AND a valid backup GPT at the last LBA, with
    matching partition arrays — both copies, as a dd that ran short would lose the
    backup GPT.
  * partitions: every partition's [start,end] lies within the image.
  * rootfs: the bytes of the GPT partition named/located as rootfs equal the
    reference stock `rootfs.img` (from the MX5 installer / recon). Compared by
    SHA-256 over the partition's used length.
  * re-read: each non-data partition is read back and must be non-empty; the data
    partition is skipped (user content, expected to differ).

Pure stdlib. No mounting, no root. GPT parsing per UEFI spec (512-byte LBAs).
"""
from __future__ import annotations
import struct, hashlib, binascii, os

LBA = 512
_GPT_SIG = b"EFI PART"

class VerifyError(Exception):
    pass

def _u(fmt, b, off):
    return struct.unpack_from(fmt, b, off)

def _parse_gpt_header(hdr: bytes):
    if hdr[0:8] != _GPT_SIG:
        raise VerifyError("GPT signature missing")
    (sig, rev, hsize, hcrc, _res, cur_lba, bak_lba, first_lba, last_lba,
     ) = struct.unpack_from("<8sIII I QQQQ", hdr, 0)
    # entries info
    part_lba, num, esize, pcrc = struct.unpack_from("<QIII", hdr, 72)
    # header CRC: zero the crc field and crc32 the first hsize bytes
    raw = bytearray(hdr[:hsize]); struct.pack_into("<I", raw, 16, 0)
    if binascii.crc32(bytes(raw)) & 0xFFFFFFFF != hcrc:
        raise VerifyError("GPT header CRC32 mismatch")
    return {"cur_lba": cur_lba, "bak_lba": bak_lba, "first_lba": first_lba,
            "last_lba": last_lba, "part_lba": part_lba, "num": num,
            "esize": esize, "pcrc": pcrc, "hsize": hsize}

def _read(img, lba, count):
    with open(img, "rb") as f:
        f.seek(lba * LBA)
        return f.read(count * LBA)

def _read_array_bytes(img, h):
    """The raw partition-array bytes a GPT header points at (num*esize bytes)."""
    data = _read(img, h["part_lba"], (h["num"] * h["esize"] + LBA - 1) // LBA)
    return data[:h["num"] * h["esize"]]

def _parse_entries(img, h):
    data = _read(img, h["part_lba"], (h["num"] * h["esize"] + LBA - 1) // LBA)
    data = data[:h["num"] * h["esize"]]
    if binascii.crc32(data) & 0xFFFFFFFF != h["pcrc"]:
        raise VerifyError("GPT partition-array CRC32 mismatch")
    parts = []
    for i in range(h["num"]):
        e = data[i*h["esize"]:(i+1)*h["esize"]]
        type_guid = e[0:16]
        if type_guid == b"\x00"*16:
            continue
        first, last = struct.unpack_from("<QQ", e, 32)
        name = e[56:128].decode("utf-16-le", "replace").rstrip("\x00")
        parts.append({"index": i, "first": first, "last": last, "name": name})
    return parts

def _sha256_region(img, first_lba, nbytes):
    h = hashlib.sha256()
    with open(img, "rb") as f:
        f.seek(first_lba * LBA)
        remaining = nbytes
        while remaining > 0:
            chunk = f.read(min(1 << 20, remaining))
            if not chunk:
                break
            h.update(chunk); remaining -= len(chunk)
    return h.hexdigest(), nbytes - remaining  # digest, bytes actually read

def _scan_region(img, first_lba, nbytes):
    """Read a region once, reporting (digest, bytes_read, all_zero). all_zero tells
    a zeroed/unread backing store (e.g. a bootloader partition the gadget exposed as
    zeros) apart from a real capture, which a SHA-256 alone cannot."""
    h = hashlib.sha256()
    all_zero = True
    with open(img, "rb") as f:
        f.seek(first_lba * LBA)
        remaining = nbytes
        while remaining > 0:
            chunk = f.read(min(1 << 20, remaining))
            if not chunk:
                break
            h.update(chunk)
            if all_zero and chunk.count(0) != len(chunk):
                all_zero = False
            remaining -= len(chunk)
    return h.hexdigest(), nbytes - remaining, all_zero

def verify_backup(image: str, disk_bytes: int | None = None,
                  rootfs_ref: str | None = None, rootfs_part="rootfs",
                  data_part="data", require_reference=True):
    """Verify a full-disk backup image. Returns (ok: bool, report: list[str]).
    Never raises for a verification failure — it records it and returns ok=False;
    it raises only for a usage error (missing file). With require_reference (the
    default) a missing stock-rootfs reference is a FAILURE, not a warning — an
    unreferenced backup proves nothing about its contents."""
    report, ok = [], True
    def fail(msg):
        nonlocal ok; ok = False; report.append("FAIL: " + msg)
    def good(msg):
        report.append("ok:   " + msg)

    if not os.path.isfile(image):
        raise VerifyError(f"image not found: {image}")
    size = os.path.getsize(image)

    # 1. size == disk size (catch a truncated dd)
    if disk_bytes is not None:
        if size == disk_bytes:
            good(f"size == disk size ({size} bytes)")
        else:
            fail(f"size {size} != disk size {disk_bytes} — dd likely stopped early (truncated)")
    else:
        report.append("warn: disk size not provided — cannot detect a truncated dd by size")
    if size % LBA:
        fail(f"size {size} is not a whole number of {LBA}-byte sectors")

    # 2. primary GPT at LBA 1 and backup GPT at the last LBA
    prim = bak = None
    try:
        prim = _parse_gpt_header(_read(image, 1, 1))
        good("primary GPT header valid (LBA 1)")
    except VerifyError as e:
        fail(f"primary GPT: {e}")
    last_lba = size // LBA - 1
    try:
        bak = _parse_gpt_header(_read(image, last_lba, 1))
        good(f"backup GPT header valid (last LBA {last_lba})")
    except VerifyError as e:
        fail(f"backup GPT (last LBA {last_lba}): {e} — a short dd loses the backup GPT")

    if prim and bak:
        if prim["bak_lba"] == last_lba and bak["cur_lba"] == last_lba:
            good("primary and backup GPT reference each other correctly")
        else:
            fail(f"GPT cross-reference off: primary.bak_lba={prim['bak_lba']} last={last_lba} "
                 f"backup.cur_lba={bak['cur_lba']} — image size/backup GPT inconsistent")

    # the BACKUP GPT's own partition array must also be present and CRC-valid — a
    # dd that damaged the tail can corrupt it while the primary still looks fine —
    # and it must MATCH the primary array (a valid-CRC but divergent backup array
    # would otherwise slip through).
    if bak:
        try:
            _parse_entries(image, bak)
            good("backup GPT partition-array CRC valid")
            if prim:
                pa = _read_array_bytes(image, prim)
                ba = _read_array_bytes(image, bak)
                if pa == ba:
                    good("primary and backup partition arrays are identical")
                else:
                    fail("primary and backup GPT partition arrays differ — the table is "
                         "inconsistent between the two copies")
        except VerifyError as e:
            fail(f"backup GPT partition array: {e}")

    parts = []
    if prim:
        try:
            parts = _parse_entries(image, prim)
            good(f"partition table: {len(parts)} partitions " +
                 ", ".join(f"{p['name'] or '?'}[{p['first']}-{p['last']}]" for p in parts))
        except VerifyError as e:
            fail(f"partition array: {e}")

    # 3. every partition lies within the image; non-data parts read non-empty
    for p in parts:
        end_byte = (p["last"] + 1) * LBA
        if end_byte > size:
            fail(f"partition {p['name'] or p['index']} ends at byte {end_byte} > image size {size}")
            continue
        if p["name"].lower() == data_part:
            good(f"partition {p['name']} present (content not compared — user data)")
            continue
        nbytes = (p["last"] - p["first"] + 1) * LBA
        digest, got, all_zero = _scan_region(image, p["first"], nbytes)
        if got != nbytes:
            fail(f"partition {p['name'] or p['index']} could not be fully read ({got}/{nbytes})")
        elif all_zero:
            fail(f"partition {p['name'] or p['index']} is entirely zero ({nbytes} bytes) — "
                 f"it was NOT captured (a zeroed bootloader/loader partition would brick a "
                 f"restore). The backup is not usable.")
        else:
            good(f"partition {p['name'] or p['index']} readable, non-zero ({nbytes} bytes)")

    # 4. rootfs matches the known-stock reference
    if rootfs_ref:
        rp = next((p for p in parts if p["name"].lower() == rootfs_part), None)
        if rp is None:
            fail(f"no '{rootfs_part}' partition found to compare against the reference")
        elif not os.path.isfile(rootfs_ref):
            raise VerifyError(f"rootfs reference not found: {rootfs_ref}")
        else:
            ref_len = os.path.getsize(rootfs_ref)
            ref_hash = hashlib.sha256(open(rootfs_ref, "rb").read()).hexdigest()
            # compare the first ref_len bytes of the rootfs partition (the fs may be
            # smaller than its partition slot; the reference is the exact fs image)
            part_bytes = (rp["last"] - rp["first"] + 1) * LBA
            if ref_len > part_bytes:
                fail(f"rootfs reference ({ref_len}) larger than the rootfs partition ({part_bytes})")
            else:
                digest, got = _sha256_region(image, rp["first"], ref_len)
                if digest == ref_hash:
                    good(f"rootfs partition matches the stock reference (SHA-256 over {ref_len} bytes)")
                else:
                    fail("rootfs partition does NOT match the stock reference — image is corrupt "
                         "or not this device's rootfs")
    elif require_reference:
        fail("no rootfs reference given — refusing to pass a backup whose rootfs is "
             "unverified. Pass the stock/recon rootfs.img so its SHA-256 can be matched.")
    else:
        report.append("warn: no rootfs reference given — rootfs content not verified")

    report.append("RESULT: " + ("PASSED" if ok else "FAILED"))
    return ok, report

def verify_boot_area(image: str, expected_bytes: int | None = None,
                     compare: str | None = None):
    """Verify a hardware-boot-area image (mmcblkNboot0 / boot1). These have NO GPT —
    they are the raw Rockchip loader areas — so the GPT checks don't apply. Instead:
      * size: whole sectors, and == expected_bytes when given (catches a short dd);
      * all-zero: reported as an EMPTY/UNUSED warning, NOT a failure — on a real MX5
        the bootloader lives on the main eMMC, so boot0/boot1 legitimately read back
        all-zero (confirmed on the author's unit). A short/partial read is still a failure.
      * stability: when a second dump is given, the two must be byte-identical
        (the gadget is read-only, so two reads of a boot area must match).
    Returns (ok, report)."""
    report, ok, blank = [], True, False
    def fail(msg):
        nonlocal ok; ok = False; report.append("FAIL: " + msg)
    def good(msg):
        report.append("ok:   " + msg)

    if not os.path.isfile(image):
        raise VerifyError(f"image not found: {image}")
    size = os.path.getsize(image)
    if size == 0:
        fail("image is empty"); report.append("RESULT: FAILED"); return ok, report
    if size % LBA:
        fail(f"size {size} is not a whole number of {LBA}-byte sectors")
    if expected_bytes is not None:
        if size == expected_bytes:
            good(f"size == expected ({size} bytes)")
        else:
            fail(f"size {size} != expected {expected_bytes} — truncated or wrong area")
    else:
        good(f"size {size} bytes")

    _d, got, all_zero = _scan_region(image, 0, size)
    if got != size:
        fail(f"could not fully read the image ({got}/{size})")
    elif all_zero:
        blank = True
        report.append("warn: boot area is entirely zero — likely EMPTY/UNUSED. On this MX5 the "
                      "bootloader is on the main eMMC, so boot0/boot1 read back all-zero; that is "
                      "expected here, not a capture failure. (A short/partial read WOULD fail.)")
    else:
        good("boot area readable and non-zero")

    if compare:
        if not os.path.isfile(compare):
            raise VerifyError(f"compare image not found: {compare}")
        if os.path.getsize(compare) != size:
            fail(f"the second dump is {os.path.getsize(compare)} bytes, not {size} — not the same area")
        else:
            with open(image, "rb") as fa, open(compare, "rb") as fb:
                diff_at, pos = None, 0
                while True:
                    ca, cb = fa.read(1 << 20), fb.read(1 << 20)
                    if not ca and not cb:
                        break
                    if ca != cb:
                        for k in range(min(len(ca), len(cb))):
                            if ca[k] != cb[k]:
                                diff_at = pos + k; break
                        if diff_at is None:
                            diff_at = pos + min(len(ca), len(cb))
                        break
                    pos += len(ca)
            if diff_at is not None:
                fail(f"the two dumps differ at byte {diff_at} — the boot area read is unstable")
            else:
                good("both dumps identical")

    # "BLANK" is reported DISTINCTLY from a captured-and-verified "PASSED": the area read
    # cleanly and is simply empty/unused, which is NOT proof of a failed capture.
    if not ok:
        report.append("RESULT: FAILED")
    elif blank:
        report.append("RESULT: PASSED (BLANK — boot area read cleanly but is empty/unused)")
    else:
        report.append("RESULT: PASSED")
    return ok, report

def _data_byte_range(image, data_part="data"):
    """(first_byte, last_byte_exclusive) of the data partition in `image`, or None
    if there is no readable GPT / no data partition."""
    try:
        h = _parse_gpt_header(_read(image, 1, 1))
        parts = _parse_entries(image, h)
    except VerifyError:
        return None
    for p in parts:
        if p["name"].lower() == data_part:
            return (p["first"] * LBA, (p["last"] + 1) * LBA)
    return None

def _first_partition_lba(image):
    """The lowest first-LBA across all GPT partitions, or None. The region between
    the GPT metadata and this is the raw loader/bootloader gap (idbloader, u-boot)."""
    try:
        h = _parse_gpt_header(_read(image, 1, 1))
        parts = _parse_entries(image, h)
    except VerifyError:
        return None
    return min((p["first"] for p in parts), default=None)

# Partition names that hold the un-brick-critical Rockchip loader. On the real MX5 the
# loader is in these partitions (uboot-spl at LBA 64, uboot at 256, …), NOT in the raw
# pre-first-partition gap — so an empty gap is fine as long as one of these is non-zero.
LOADER_PART_NAMES = {"uboot-spl", "uboot_spl", "spl", "idbloader", "idblock",
                     "uboot", "u-boot", "uboot-env", "env", "trust", "loader"}

def _nonzero_loader_partitions(image):
    """Names of the loader/bootloader partitions that actually carry data (fully read,
    not all-zero). Empty list if there are none or none could be read."""
    try:
        h = _parse_gpt_header(_read(image, 1, 1))
        parts = _parse_entries(image, h)
    except VerifyError:
        return []
    out = []
    for p in parts:
        if (p["name"] or "").lower() not in LOADER_PART_NAMES:
            continue
        nbytes = (p["last"] - p["first"] + 1) * LBA
        _d, got, all_zero = _scan_region(image, p["first"], nbytes)
        if got == nbytes and not all_zero:
            out.append(p["name"])
    return out

def verify_pair(image_a: str, image_b: str, data_part="data",
                disk_bytes: int | None = None):
    """Compare two independent dd images of the same READ-ONLY backup. Everything
    OUTSIDE the data partition (the raw loader gap, bootloader/loader partitions,
    rootfs, kernel, both GPTs) must be byte-identical between the two reads, because
    the gadget is read-only — a stable region that differs between dumps, or that is
    all-zero in both, means that region was not really captured (e.g. a bootloader
    partition the gadget surfaced as zeros). This is the check that turns "two dd
    images" into proof the bootloader was backed up, not zero-filled.
    Returns (ok, report). Never raises for a verification failure."""
    report, ok = [], True
    def fail(msg):
        nonlocal ok; ok = False; report.append("FAIL: " + msg)
    def good(msg):
        report.append("ok:   " + msg)

    for img in (image_a, image_b):
        if not os.path.isfile(img):
            raise VerifyError(f"image not found: {img}")
    if os.path.realpath(image_a) == os.path.realpath(image_b):
        fail("the two images are the same file — pass two independent dd reads, not one file twice")
        report.append("RESULT: FAILED")
        return ok, report
    sa, sb = os.path.getsize(image_a), os.path.getsize(image_b)
    if sa != sb:
        fail(f"the two images differ in size ({sa} vs {sb}) — not two dumps of the same disk")
        report.append("RESULT: FAILED")
        return ok, report
    good(f"both images are {sa} bytes")
    if disk_bytes is not None and sa != disk_bytes:
        fail(f"image size {sa} != disk size {disk_bytes} — a truncated dd")

    # the raw loader/bootloader gap (between the GPT metadata and the first partition)
    # must be non-zero on its OWN — otherwise a zeroed loader is masked by the
    # non-zero GPT when the whole pre-data region is tested together.
    first_lba = _first_partition_lba(image_a)
    if first_lba and first_lba > 34:
        gap_start, gap_end = 34 * LBA, first_lba * LBA
        _d, got, gap_zero = _scan_region(image_a, 34, gap_end - gap_start)
        if got != gap_end - gap_start:
            fail(f"could not read the loader gap [{gap_start}, {gap_end})")
        elif not gap_zero:
            good(f"loader/bootloader gap [{gap_start}, {gap_end}) is non-zero")
        else:
            # An empty gap is NORMAL when the loader lives in its own partitions: the
            # real MX5 has uboot-spl at LBA 64, so LBA 34..63 is legitimately zero. Only
            # fail if the gap is zero AND no loader partition carries real bytes.
            loaders = _nonzero_loader_partitions(image_a)
            if loaders:
                good(f"loader gap [{gap_start}, {gap_end}) is empty, but loader partition(s) "
                     f"{', '.join(loaders)} carry data — the loader IS captured (the normal MX5 "
                     f"layout: the first partition is at LBA {first_lba}, not the gap)")
            else:
                fail(f"the loader/bootloader gap [{gap_start}, {gap_end}) is entirely zero AND no "
                     f"loader partition (uboot-spl / uboot / env / idbloader) carries data — the "
                     f"Rockchip loader was NOT captured; the backup cannot restore a brick")

    dr = _data_byte_range(image_a, data_part)
    if dr:
        good(f"data partition at bytes [{dr[0]}, {dr[1]}) excluded from the comparison")
        ranges = [(0, dr[0]), (dr[1], sa)]
    else:
        report.append("warn: no data partition found — comparing the whole image")
        ranges = [(0, sa)]

    CH = 1 << 20
    with open(image_a, "rb") as fa, open(image_b, "rb") as fb:
        for start, end in ranges:
            if end <= start:
                continue
            fa.seek(start); fb.seek(start)
            pos = start
            region_all_zero = True
            diff_at = None
            while pos < end:
                n = min(CH, end - pos)
                ca, cb = fa.read(n), fb.read(n)
                if len(ca) != n or len(cb) != n:
                    fail(f"could not read bytes [{pos}, {pos+n}) from one of the images")
                    break
                if diff_at is None and ca != cb:
                    for k in range(n):
                        if ca[k] != cb[k]:
                            diff_at = pos + k; break
                if region_all_zero and ca.count(0) != len(ca):
                    region_all_zero = False
                pos += n
            label = f"bytes [{start}, {end})"
            if diff_at is not None:
                fail(f"the two dumps DIFFER at byte {diff_at} (in {label}, outside user data) "
                     f"— a read-only region must be identical across dumps; the backup is unstable")
            elif region_all_zero:
                fail(f"{label} is entirely zero in BOTH dumps — that region "
                     f"(bootloader/loader) was not captured; the backup is not usable")
            else:
                good(f"{label} identical across both dumps and non-zero")

    report.append("RESULT: " + ("PASSED" if ok else "FAILED"))
    return ok, report
