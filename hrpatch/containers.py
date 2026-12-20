"""
Parsers for the two HeadRush firmware container formats, plus a repacker for the
MX5 (FDT) format. Pure Python 3 stdlib — runs natively on macOS.

Two formats seen in the wild:
  * MX5 / Pedalboard / Gigboard (older): a flattened-device-tree (FDT/DTB,
    magic d00dfeed) "upgrade image". Payloads (splash, recoverysplash, rootfs)
    live as /images/<name>/data properties, each XZ-compressed, each guarded by
    a child /hash node (algo=sha1). NO signatures — the device verifies SHA-1
    only, and boots an unsigned kernel. This is what we can rebuild freely.
  * Flex Prime / Core / Prime (newer): an in-house "AZ0x" container. A fixed
    header + a section table (BOOT, PART...). BOOT is itself a FIT image
    carrying an RSA-2048-signed idbloader + U-Boot (secure boot). PART sections
    (splash, updatesplash, kernel, rootfs) are XZ blobs with a SHA-256 in the
    table. We only READ this one (to lift kernel + rootfs); we never forge its
    signed bootloader.

Nothing here executes firmware. Payloads are treated as untrusted data.
"""
from __future__ import annotations
import struct, lzma, hashlib
from dataclasses import dataclass, field

# ---------- shared ----------

def _align4(n: int) -> int:
    return (n + 3) & ~3

@dataclass
class Payload:
    name: str            # partition name, e.g. "rootfs"
    description: str
    compression: str     # "xz" or "none"
    xz_data: bytes       # stored (compressed) bytes
    raw: bytes | None = None   # decompressed, filled on demand
    hash_algo: str = ""
    hash_value: str = ""

    def decompress(self) -> bytes:
        if self.raw is None:
            self.raw = lzma.decompress(self.xz_data) if self.compression == "xz" else self.xz_data
        return self.raw

# =====================================================================
#  MX5 / FDT container
# =====================================================================

FDT_MAGIC = 0xd00dfeed
FDT_BEGIN_NODE, FDT_END_NODE, FDT_PROP, FDT_NOP, FDT_END = 1, 2, 3, 4, 9

@dataclass
class FdtImage:
    root_props: dict = field(default_factory=dict)   # top-level props (compatible, description, inmusic,devices...)
    payloads: list[Payload] = field(default_factory=list)
    _raw: bytes = b""

    @property
    def compatible(self) -> str:
        v = self.root_props.get("compatible", b"")
        return v.split(b"\x00")[0].decode("ascii", "replace") if isinstance(v, bytes) else ""

def parse_fdt(data: bytes) -> FdtImage:
    (magic, totalsize, off_struct, off_strings, off_rsv, ver,
     last_comp, boot_cpu, size_strings, size_struct) = struct.unpack(">10I", data[:40])
    if magic != FDT_MAGIC:
        raise ValueError("not an FDT container")
    def cstr_at(base, off):
        end = data.index(b"\x00", base + off)
        return data[base + off:end].decode("ascii", "replace")
    img = FdtImage(_raw=data)
    pos = off_struct
    path = []                  # current node-name stack
    prop_store = {}            # tuple(path) -> dict props
    while True:
        tok = struct.unpack(">I", data[pos:pos+4])[0]; pos += 4
        if tok == FDT_BEGIN_NODE:
            end = data.index(b"\x00", pos); name = data[pos:end].decode("ascii","replace")
            pos = _align4(end + 1)
            path.append(name)
            prop_store.setdefault(tuple(path), {})
        elif tok == FDT_END_NODE:
            path.pop()
        elif tok == FDT_PROP:
            length, noff = struct.unpack(">II", data[pos:pos+8]); pos += 8
            val = data[pos:pos+length]; pos = _align4(pos + length)
            name = cstr_at(off_strings, noff)
            prop_store[tuple(path)][name] = val
        elif tok == FDT_NOP:
            continue
        elif tok == FDT_END:
            break
        else:
            raise ValueError(f"bad FDT token {tok} at {pos-4:#x}")
    # root props = props of path ('',)
    img.root_props = prop_store.get(("",), {})
    # payloads = each node directly under ('', 'images', X)
    for p, props in prop_store.items():
        if len(p) == 3 and p[1] == "images" and "data" in props:
            part = props.get("partition", b"").rstrip(b"\x00").decode("ascii","replace")
            comp = props.get("compression", b"").rstrip(b"\x00").decode("ascii","replace") or "none"
            desc = props.get("description", b"").rstrip(b"\x00").decode("ascii","replace")
            hprops = prop_store.get(p + ("hash",), {})
            pl = Payload(
                name=part or p[2], description=desc, compression=comp, xz_data=props["data"],
                hash_algo=hprops.get("algo", b"").rstrip(b"\x00").decode("ascii","replace"),
                hash_value=hprops.get("value", b"").hex() if hprops.get("value") else "",
            )
            img.payloads.append(pl)
    # order payloads by appearance in the struct block (stable)
    return img

def _emit_fdt(root_props: dict, images: list[Payload]) -> bytes:
    """Rebuild a minimal FDT upgrade image: root props + /images/<name>/{...}/hash.
    SHA-1 hashes are recomputed from the (compressed) data, matching the device's check."""
    strings = bytearray(b"\x00")
    stroff = {}
    def soff(s: str) -> int:
        if s in stroff: return stroff[s]
        o = len(strings); strings.extend(s.encode()+b"\x00"); stroff[s] = o; return o
    out = bytearray()
    def begin(name): out.extend(struct.pack(">I", FDT_BEGIN_NODE)); b=name.encode()+b"\x00"; out.extend(b); out.extend(b"\x00"*(_align4(len(b))-len(b)))
    def end(): out.extend(struct.pack(">I", FDT_END_NODE))
    def prop(name, val: bytes):
        out.extend(struct.pack(">III", FDT_PROP, len(val), soff(name))); out.extend(val)
        out.extend(b"\x00"*(_align4(len(val))-len(val)))
    begin("")                                   # root
    for k, v in root_props.items():
        prop(k, v if isinstance(v, bytes) else str(v).encode()+b"\x00")
    begin("images")
    for pl in images:
        begin(pl.name)
        prop("description", pl.description.encode()+b"\x00")
        prop("data", pl.xz_data)
        prop("partition", pl.name.encode()+b"\x00")
        if pl.compression and pl.compression != "none":
            prop("compression", pl.compression.encode()+b"\x00")
        begin("hash")
        prop("value", bytes.fromhex(hashlib.sha1(pl.xz_data).hexdigest()))
        prop("algo", b"sha1\x00")
        end()                                   # hash
        end()                                   # image
    end()                                       # images
    end()                                       # root
    out.extend(struct.pack(">I", FDT_END))
    struct_block = bytes(out)
    # assemble header. The reserve map is one terminating 16-byte zero entry placed
    # right after the 40-byte header; the struct block is 4-aligned after that.
    off_struct = _align4(56)
    off_strings = off_struct + len(struct_block)
    totalsize = off_strings + len(strings)
    buf = bytearray(totalsize)
    buf[0:40] = struct.pack(">10I", FDT_MAGIC, totalsize, off_struct, off_strings,
                            40, 17, 16, 0, len(strings), len(struct_block))
    buf[40:56] = b"\x00"*16
    buf[off_struct:off_struct+len(struct_block)] = struct_block
    buf[off_strings:off_strings+len(strings)] = strings
    return bytes(buf)

def build_mx5_image(compatible: str, devices_hex: str, payloads: list[Payload],
                    description: str = "HG04 upgrade image") -> bytes:
    root = {
        "description": description.encode()+b"\x00",
        "compatible": compatible.encode()+b"\x00",
        "inmusic,devices": bytes.fromhex(devices_hex),
    }
    return _emit_fdt(root, payloads)

# =====================================================================
#  Flex / AZ0x container (read-only)
# =====================================================================

AZ0X_MAGIC = b"AZ0x"

@dataclass
class Az0xSection:
    kind: str            # "BOOT" or "PART"
    index: int
    offset: int
    size: int
    tag: int
    sha256: str
    data: bytes

@dataclass
class Az0xImage:
    names: list[str]
    sections: list[Az0xSection]
    _raw: bytes = b""

def parse_az0x(data: bytes) -> Az0xImage:
    if data[:4] != AZ0X_MAGIC:
        raise ValueError("not an AZ0x container")
    # name table lives in the header; collect printable tokens from 0x38..0x98
    import re
    names = [t.decode() for t in re.findall(rb"[ -~]{3,}", data[0x38:0x98])]
    secs = []
    o = 0xa0
    while o + 64 <= len(data):
        tag4 = data[o:o+4]
        if tag4 not in (b"BOOT", b"PART"):
            break
        idx, off, size, extra = struct.unpack("<IQQQ", data[o+4:o+32])
        digest = data[o+32:o+64]
        secs.append(Az0xSection(tag4.decode(), idx, off, size, extra,
                                digest.hex(), data[off:off+size]))
        o += 64
    return Az0xImage(names=names, sections=secs, _raw=data)

# map AZ0x PART sections to logical names using the header name table order
def az0x_payloads(img: Az0xImage) -> dict[str, bytes]:
    """Return {logical_name: compressed_bytes} for PART sections.

    ASSUMPTION (positional): the recognized payload names in the header name table
    appear in the SAME ORDER as the PART sections in the section table. This holds
    on the shipping Flex 5.2.0 image (rootfs is correctly the largest section). The
    per-section SHA-256 validates each section's BYTES but NOT this name→section
    label, so a future image that reordered names vs. sections could silently
    mislabel. We fail loudly if the counts don't line up, which is the most likely
    symptom of that drift; a reader that needs certainty should cross-check sizes."""
    part_names = [n for n in img.names if n in
                  ("splash", "updatesplash", "kernel", "rootfs")]
    parts = [s for s in img.sections if s.kind == "PART"]
    if len(part_names) != len(parts):
        raise ValueError(f"AZ0x name/section mismatch: {len(part_names)} known names "
                         f"{part_names} vs {len(parts)} PART sections — the positional "
                         f"name→section mapping is unreliable for this image")
    mapping = {name: sec for name, sec in zip(part_names, parts)}
    # Size cross-check: the rootfs is, by a wide margin, the largest PART (the OS
    # vs. splash/kernel). If the positional mapping labelled some other, much
    # smaller section "rootfs", the name order drifted from the section order and
    # we would slim the WRONG partition — the per-section SHA-256 wouldn't catch it
    # because it validates bytes, not the label. Fail loudly instead.
    if "rootfs" in mapping and len(parts) > 1:
        largest = max(parts, key=lambda s: s.size)
        if mapping["rootfs"] is not largest:
            raise ValueError("AZ0x rootfs label does not map to the largest PART "
                             "section — positional name→section mapping is unreliable "
                             "for this image; refusing to risk slimming the wrong one")
    return {name: sec.data for name, sec in mapping.items()}
