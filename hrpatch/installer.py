"""
Locate and extract the inner Update.img from an official HeadRush installer,
on macOS, without executing anything.

Accepts:
  * a Windows updater (".exe" or ".exe.zip") — a 7-Zip self-extractor,
  * a macOS updater (".zip") — an ordinary zip holding the .app,
  * a bare Update.img.

Strategy: never run the installer. Unwrap any outer zip with Python's zipfile;
for the 7-Zip SFX, shell out to `7z`/`7za`/`7zz` if present, else fall back to a
raw scan for the FDT (d00dfeed) or AZ0x magic across the file. The raw scan is
enough to lift the payload we care about even with no 7-Zip installed.
"""
from __future__ import annotations
import os, zipfile, subprocess, shutil, tempfile, struct

FDT_MAGIC = b"\xd0\x0d\xfe\xed"
AZ0X_MAGIC = b"AZ0x"

def _find_7z():
    for c in ("7zz", "7z", "7za"):
        if shutil.which(c): return c
    return None

def _scan_for_update_img(blob: bytes) -> bytes | None:
    """Carve a self-describing Update.img out of a larger blob (e.g. a Windows
    SFX .exe) without running it.

    Ordering matters. A FLEX installer embeds BOTH an AZ0x container AND, inside
    its signed BOOT section, a FIT image that also starts with the FDT magic
    (d00dfeed). An earlier version scanned for FDT first and happily carved that
    inner boot FIT instead of the real firmware. So:

      1. AZ0x first. MX5/Pedalboard/Gigboard installers contain no AZ0x magic, so
         finding one unambiguously means a Flex-family image; we bound the carve
         using the container's own section table rather than running to EOF.
      2. Otherwise scan every FDT occurrence and accept the first whose body
         contains `inmusic` — the real inMusic upgrade image carries
         compatible="inmusic,hgNN"; a bare boot FIT does not."""
    # ---- 1. AZ0x (Flex family) ----
    j = blob.find(AZ0X_MAGIC)
    if j != -1:
        tail = blob[j:]
        try:
            from . import containers as _C
            img = _C.parse_az0x(tail)
            end = max((s.offset + s.size) for s in img.sections) if img.sections else len(tail)
            if 0 < end <= len(tail):
                return tail[:end]
        except Exception:
            pass
        return tail   # parse failed — fall back to magic..EOF

    # ---- 2. FDT, skipping any boot FIT (must say inmusic) ----
    start = 0
    while True:
        i = blob.find(FDT_MAGIC, start)
        if i == -1 or i + 8 > len(blob):
            return None
        total = struct.unpack(">I", blob[i+4:i+8])[0]
        if 0x100 < total <= len(blob) - i:
            cand = blob[i:i+total]
            if b"inmusic" in cand:
                return cand
        start = i + 4   # keep looking for the next FDT

def extract_installer_files(path: str, workdir: str) -> list[str]:
    """Extract EVERY file from an installer to workdir and return their paths.

    Unlike extract_update_img (which carves just the firmware payload), this expands the
    whole installer — the outer zip (a macOS .zip holding the .app, or a Windows
    .exe.zip) and then any inner 7-Zip SFX .exe — so a caller can scan the vendor
    *updater executable* (the macOS `Firmware Updater` Mach-O, or Windows
    `FirmwareUpdater.exe`), which is where the fastboot unlock code lives. Never runs
    anything. Needs `7z` only for a Windows SFX .exe; a macOS .zip needs nothing extra."""
    os.makedirs(workdir, exist_ok=True)
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            z.extractall(workdir)
    else:
        # a bare file (e.g. a Windows SFX .exe, or a bare Update.img): bring it in so the
        # SFX-expansion pass below can reach it uniformly.
        dst = os.path.join(workdir, os.path.basename(path))
        if os.path.abspath(dst) != os.path.abspath(path):
            shutil.copy2(path, dst)

    def _walk(root):
        for r, _d, fs in os.walk(root):
            for f in fs:
                yield os.path.join(r, f)

    sevenz = _find_7z()
    if sevenz:
        for f in list(_walk(workdir)):
            if f.lower().endswith(".exe"):
                sub = tempfile.mkdtemp(dir=workdir)
                subprocess.run([sevenz, "x", "-y", f"-o{sub}", f],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return list(_walk(workdir))

def extract_update_img(path: str, workdir: str) -> str:
    """Return the path to an extracted Update.img under workdir."""
    os.makedirs(workdir, exist_ok=True)
    data = open(path, "rb").read()

    # bare Update.img?
    if data[:4] in (FDT_MAGIC, AZ0X_MAGIC):
        out = os.path.join(workdir, "Update.img"); open(out, "wb").write(data); return out

    # outer .zip (mac updater, or win .exe.zip)
    inner = []
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            z.extractall(workdir)
            for root, _, files in os.walk(workdir):
                for f in files:
                    inner.append(os.path.join(root, f))
    else:
        inner = [path]

    # look for a direct Update.img, a .app bundle (mac), or a .exe (win SFX)
    candidates = [p for p in inner if os.path.basename(p) == "Update.img"]
    if candidates:
        return candidates[0]

    exes = [p for p in inner if p.lower().endswith(".exe")]
    apps_payloads = [p for p in inner if p.endswith("Update.img")]
    for p in apps_payloads:
        return p

    sevenz = _find_7z()
    for exe in exes:
        if sevenz:
            sub = tempfile.mkdtemp(dir=workdir)
            subprocess.run([sevenz, "x", "-y", f"-o{sub}", exe],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            for root, _, files in os.walk(sub):
                for f in files:
                    if f == "Update.img":
                        return os.path.join(root, f)
        # fall back to raw carve of the SFX
        carved = _scan_for_update_img(open(exe, "rb").read())
        if carved:
            out = os.path.join(workdir, "Update.img"); open(out, "wb").write(carved); return out

    # last resort: carve the original file
    carved = _scan_for_update_img(data)
    if carved:
        out = os.path.join(workdir, "Update.img"); open(out, "wb").write(carved); return out
    raise FileNotFoundError("could not locate Update.img inside the installer")
