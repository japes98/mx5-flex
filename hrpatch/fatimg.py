"""
The report disk of the MX5 check: a 1 MiB disk image holding one FAT12 volume, label MX5REPORT,
with one file, REPORT.TXT.

Why a filesystem at all: the check used to hand over its report as raw text on an unformatted
1 MiB USB disk, which a computer can only read with administrator rights (a raw disk read), and
which makes Windows offer to format it. A tiny FAT volume is mounted read-only by macOS, Windows
and Linux desktops by themselves, with no elevation and no pop-up, and the report is then an
ordinary file.

Why a TEMPLATE: the probe on the MX5 is a stock-BusyBox shell script; there is no mkfs.fat there.
So the whole image is made HERE, at build time, as fixed bytes (`template()`), and shipped in the
check image. REPORT.TXT is pre-allocated as ONE contiguous run of clusters of a fixed size, filled
with line feeds. The probe copies the template and overwrites the file's data area in place with
`dd seek=<DATA_OFFSET/512> conv=notrunc`, never more than REPORT_BYTES. Nothing in the FAT or the
directory ever changes on the MX5, so the image is a valid filesystem at every moment.

Layout (512-byte sectors, 2048 in all = exactly 1 MiB, the size the host looks for):
  sector 0        MBR, one partition of type 0x01 (FAT12) from sector 8 to the end. Windows wants
                  a partition table on a disk that says it is not removable; macOS and Linux are
                  happy either way.
  sector 8        the FAT12 boot sector (1 sector per cluster, 2 FATs of 6 sectors, 32 root entries)
  sector 9..20    the two FATs
  sector 21..22   the root directory: the volume label, then REPORT.TXT
  sector 23..     the data area; REPORT.TXT is clusters 2 .. 2+REPORT_CLUSTERS-1 (DATA_OFFSET)

Everything is deterministic: no clock, no random volume ID. The same code makes the same bytes on
every platform, so the check image's file tree is the same everywhere and can be pinned.

`read_report()` is the reverse, for the host: given the bytes of the whole disk (or of the
partition), check that it IS this volume and return REPORT.TXT. The host uses it when the volume
was not mounted and the disk had to be read raw, and the tests use it to prove the template.
"""
from __future__ import annotations
import struct

SECTOR = 512
DISK_BYTES = 1024 * 1024                    # the whole LUN: exactly 1 MiB (the host's size check)
DISK_SECTORS = DISK_BYTES // SECTOR         # 2048
PART_START = 8                              # sectors
PART_SECTORS = DISK_SECTORS - PART_START    # 2040
RESERVED = 1
NUM_FATS = 2
FAT_SECTORS = 6
ROOT_ENTRIES = 32
ROOT_SECTORS = ROOT_ENTRIES * 32 // SECTOR  # 2
DATA_START = PART_START + RESERVED + NUM_FATS * FAT_SECTORS + ROOT_SECTORS      # sector 23
DATA_OFFSET = DATA_START * SECTOR           # 11776: where REPORT.TXT's bytes begin on the disk
DATA_SEEK_512 = DATA_START                  # the probe's `dd bs=512 seek=` value
CLUSTERS = PART_SECTORS - (DATA_START - PART_START)                              # 2025 (< 4085: FAT12)
REPORT_CLUSTERS = 1920
REPORT_BYTES = REPORT_CLUSTERS * SECTOR     # 983040 = 960 KiB: the fixed size of REPORT.TXT

LABEL = "MX5REPORT"
FILE_NAME = "REPORT.TXT"
VOLUME_ID = 0x4D583552                      # "MX5R": fixed, so the image is the same every time
PLACEHOLDER = b"=== az01 Stage 1 probe: collecting (if this persists, the collector timed out) ===\n"
PAD = b"\n"                                 # what fills REPORT.TXT after the text

# FAT timestamps are fixed too: 2026-01-01 00:00:00
_DATE = ((2026 - 1980) << 9) | (1 << 5) | 1
_TIME = 0


def _name83(name):
    base, _, ext = name.partition(".")
    return (base.upper().ljust(8)[:8] + ext.upper().ljust(3)[:3]).encode("ascii")


def _dir_entry(name11, attr, first_cluster, size):
    return struct.pack("<11sBBBHHHHHHHI", name11, attr, 0, 0, _TIME, _DATE, _DATE, 0, _TIME, _DATE,
                       first_cluster, size)


def _fat12(entries):
    out = bytearray()
    for i in range(0, len(entries), 2):
        a = entries[i]
        b = entries[i + 1] if i + 1 < len(entries) else 0
        out += bytes((a & 0xFF, ((a >> 8) & 0x0F) | ((b & 0x0F) << 4), (b >> 4) & 0xFF))
    return bytes(out)


def template(text=PLACEHOLDER):
    """The whole 1 MiB disk image, with REPORT.TXT holding `text` (padded with line feeds)."""
    if len(text) > REPORT_BYTES:
        raise ValueError("the report text is larger than REPORT.TXT")
    img = bytearray(DISK_BYTES)

    # ---- MBR: one FAT12 partition. CHS fields say "use LBA" (0xFE 0xFF 0xFF).
    part = struct.pack("<B3sB3sII", 0x00, b"\xfe\xff\xff", 0x01, b"\xfe\xff\xff", PART_START, PART_SECTORS)
    img[440:444] = struct.pack("<I", VOLUME_ID)             # disk signature (Windows wants one)
    img[446:446 + 16] = part
    img[510:512] = b"\x55\xaa"

    # ---- boot sector (BPB)
    bs = bytearray(SECTOR)
    bs[0:3] = b"\xeb\x3c\x90"
    bs[3:11] = b"MX5FLEX "
    struct.pack_into("<HBHBHHBHHHII", bs, 11,
                     SECTOR, 1, RESERVED, NUM_FATS, ROOT_ENTRIES, PART_SECTORS, 0xF8, FAT_SECTORS,
                     63, 255, PART_START, 0)
    struct.pack_into("<BBBI11s8s", bs, 36, 0x80, 0, 0x29, VOLUME_ID,
                     LABEL.ljust(11).encode("ascii"), b"FAT12   ")
    bs[510:512] = b"\x55\xaa"
    p = PART_START * SECTOR
    img[p:p + SECTOR] = bs

    # ---- the FATs: REPORT.TXT is one contiguous chain, clusters 2 .. 2+REPORT_CLUSTERS-1
    entries = [0xFF8, 0xFFF] + [0] * CLUSTERS
    for c in range(2, 2 + REPORT_CLUSTERS):
        entries[c] = c + 1
    entries[2 + REPORT_CLUSTERS - 1] = 0xFFF
    fat = _fat12(entries).ljust(FAT_SECTORS * SECTOR, b"\x00")
    assert len(fat) == FAT_SECTORS * SECTOR
    for n in range(NUM_FATS):
        o = (PART_START + RESERVED + n * FAT_SECTORS) * SECTOR
        img[o:o + len(fat)] = fat

    # ---- root directory: the label, then the file (read-only)
    root = (PART_START + RESERVED + NUM_FATS * FAT_SECTORS) * SECTOR
    img[root:root + 32] = _dir_entry(LABEL.ljust(11).encode("ascii"), 0x08, 0, 0)
    img[root + 32:root + 64] = _dir_entry(_name83(FILE_NAME), 0x01, 2, REPORT_BYTES)

    # ---- the file's data
    img[DATA_OFFSET:DATA_OFFSET + REPORT_BYTES] = text + PAD * (REPORT_BYTES - len(text))
    return bytes(img)


class NotTheReportDisk(ValueError):
    """These bytes are not the MX5 check's report volume."""


def read_report(data):
    """REPORT.TXT's bytes (all REPORT_BYTES of them, padding included) out of the bytes of the
    whole disk, or of the FAT partition alone. Strict: it must be a FAT12 volume labelled
    MX5REPORT with a REPORT.TXT; anything else raises NotTheReportDisk."""
    data = bytes(data)
    if len(data) < SECTOR:
        raise NotTheReportDisk("too short to be a disk")
    base = 0
    if data[510:512] == b"\x55\xaa" and data[54:59] != b"FAT12" and data[446 + 4] in (0x01, 0x04, 0x06, 0x0E):
        base = struct.unpack_from("<I", data, 446 + 8)[0] * SECTOR          # an MBR: go to its partition
    bs = data[base:base + SECTOR]
    if len(bs) < SECTOR or bs[510:512] != b"\x55\xaa" or bs[54:59] != b"FAT12":
        raise NotTheReportDisk("no FAT12 volume")
    (bps, spc, reserved, nfats, root_entries, total16, _media, fat_sectors) = struct.unpack_from("<HBHBHHBH", bs, 11)
    if bps != SECTOR or spc < 1 or nfats < 1:
        raise NotTheReportDisk("an unexpected FAT layout")
    label = bs[43:54].decode("ascii", "replace").strip()
    root = base + (reserved + nfats * fat_sectors) * bps
    data_start = root + root_entries * 32
    fat_at = base + reserved * bps
    fat = data[fat_at:fat_at + fat_sectors * bps]
    found = None
    for i in range(root_entries):
        e = data[root + i * 32:root + i * 32 + 32]
        if len(e) < 32 or e[0] == 0:
            break
        if e[0] == 0xE5 or e[11] == 0x0F:
            continue
        if e[11] & 0x08:
            label = e[0:11].decode("ascii", "replace").strip() or label
            continue
        if e[0:11] == _name83(FILE_NAME):
            found = (struct.unpack_from("<H", e, 26)[0], struct.unpack_from("<I", e, 28)[0])
    if label != LABEL:
        raise NotTheReportDisk(f"the volume is labelled {label!r}, not {LABEL}")
    if not found:
        raise NotTheReportDisk(f"the volume has no {FILE_NAME}")
    cluster, size = found
    out = bytearray()
    seen = 0
    while 2 <= cluster < 0xFF0 and len(out) < size:
        o = data_start + (cluster - 2) * spc * bps
        out += data[o:o + spc * bps]
        n = cluster * 3 // 2
        if n + 1 >= len(fat):
            break
        pair = fat[n] | (fat[n + 1] << 8)
        cluster = (pair >> 4) if cluster & 1 else (pair & 0x0FFF)
        seen += 1
        if seen > 4096:
            raise NotTheReportDisk("the cluster chain does not end")
    if len(out) < size:
        raise NotTheReportDisk(f"{FILE_NAME} is cut short")
    return bytes(out[:size])


def report_text(file_bytes):
    """REPORT.TXT without its padding."""
    return bytes(file_bytes).rstrip(b"\n\x00 ")
