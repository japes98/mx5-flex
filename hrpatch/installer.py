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
import os, zipfile, subprocess, shutil, tempfile, struct, hashlib

FDT_MAGIC = b"\xd0\x0d\xfe\xed"
AZ0X_MAGIC = b"AZ0x"


class Identity:
    """What an installer IS, decided from its CONTENTS (never its filename).

      product : 'mx5' | 'flex' | 'other' | None
      label   : human string for the screen, e.g. 'Flex Prime 5.2.0', 'Flex Prime 5.1', 'MX5 2.7',
                'a HeadRush HG12 installer (not the MX5)', 'not a HeadRush installer'
      version : '2.7' | '5.2.0' | '5.1' | 'unknown' | ''
      ok      : True only for a usable, recognised official installer of a known product
      problem : None | 'not_installer' | 'damaged' | 'wrong_product' | 'unknown_version'
      rootfs_sha256 : set only when deep=True (needs decompression)
      detail  : one-line plain explanation for the user
    """
    def __init__(self, product=None, label="", version="", ok=False,
                 problem=None, rootfs_sha256="", detail=""):
        self.product = product; self.label = label; self.version = version
        self.ok = ok; self.problem = problem; self.rootfs_sha256 = rootfs_sha256
        self.detail = detail
    def __repr__(self):
        return f"Identity(product={self.product!r}, version={self.version!r}, ok={self.ok}, problem={self.problem!r})"


def identify(path: str, work: str | None = None, deep: bool = False) -> Identity:
    """Identify a HeadRush installer by content. Header-only by default (fast: just
    unwraps the container and reads its type/compatible/name-table and verifies the
    container's own embedded hashes so a damaged file is caught). With deep=True it
    also decompresses the rootfs and confirms the exact version against the pinned
    hashes — used to show 'Flex Prime 5.2.0 - OK' and to catch a wrong version. Never
    runs anything; a parse failure is reported, never raised."""
    from . import containers as _C
    own_work = work is None
    work = work or tempfile.mkdtemp(prefix="hrid-")
    try:
        try:
            img = extract_update_img(path, work)
            data = open(img, "rb").read()
        except Exception:
            return Identity(problem="not_installer",
                            detail="This file is not a HeadRush installer (no firmware image inside).")
        # ---- MX5 family: FDT container ----
        if data[:4] == FDT_MAGIC:
            try:
                fi = _C.parse_fdt(data)
            except Exception:
                return Identity(problem="damaged",
                                detail="This looks like a HeadRush installer but its firmware image is damaged.")
            bad = [p.name for p in fi.payloads
                   if p.hash_algo == "sha1" and hashlib.sha1(p.xz_data).hexdigest() != p.hash_value]
            if bad:
                return Identity(problem="damaged",
                                detail="This HeadRush installer is damaged or incomplete (its internal checksum "
                                       "does not match). Download it again.")
            compat = (fi.compatible or "").lower()
            if "hg04" in compat:
                ident = Identity(product="mx5", label="MX5", version="unknown",
                                 detail="A HeadRush MX5 installer.")
                if deep:
                    _version_mx5(fi, ident)
                else:
                    ident.ok = True
                return ident
            # another HeadRush product (Pedalboard/Gigboard/…): FDT but not hg04
            tag = compat.split(",")[-1] if "," in compat else compat
            return Identity(product="other", problem="wrong_product",
                            label=f"a HeadRush {tag.upper() or 'device'} installer (not the MX5)",
                            detail=f"This is a HeadRush installer, but for {tag.upper() or 'another device'}, "
                                   f"not the MX5. It cannot be used here.")
        # ---- Flex family: AZ0x container ----
        if data[:4] == AZ0X_MAGIC:
            try:
                ai = _C.parse_az0x(data)
            except Exception:
                return Identity(problem="damaged",
                                detail="This looks like a HeadRush installer but its firmware image is damaged.")
            bad = [f"{s.kind}#{s.index}" for s in ai.sections
                   if s.sha256 and hashlib.sha256(s.data).hexdigest() != s.sha256]
            if bad:
                return Identity(problem="damaged",
                                detail="This HeadRush installer is damaged or incomplete (its internal checksum "
                                       "does not match). Download it again.")
            names = " ".join(ai.names).lower()
            if "hg12" in names or "headrush" in names:
                ident = Identity(product="flex", label="Flex Prime", version="unknown",
                                 detail="A HeadRush Flex Prime installer.")
                if deep:
                    _version_flex(ai, ident)
                else:
                    ident.ok = True
                return ident
            return Identity(product="other", problem="wrong_product",
                            label="a HeadRush installer for another device (not the MX5 or Flex Prime)",
                            detail="This HeadRush installer is for another device and cannot be used here.")
        return Identity(problem="not_installer",
                        detail="This file is not a HeadRush installer.")
    finally:
        if own_work:
            shutil.rmtree(work, ignore_errors=True)


def _version_mx5(fi, ident):
    from . import containers as _C, recon as _R
    roots = [p for p in fi.payloads if p.name == "rootfs"]
    if not roots:
        ident.problem = "damaged"; ident.detail = "The MX5 installer has no root filesystem — it is damaged."
        return
    sha = hashlib.sha256(roots[0].decompress()).hexdigest()
    ident.rootfs_sha256 = sha
    if _R.is_known_stock_rootfs(sha):
        ident.version = "2.7"; ident.label = "MX5 2.7"; ident.ok = True
        ident.detail = "The official HeadRush MX5 2.7 installer."
    else:
        ident.problem = "unknown_version"; ident.version = "unknown"
        ident.detail = ("This is a HeadRush MX5 installer, but not the recognised 2.7 version "
                        "(or it has been modified). Use the official MX5 2.7 updater.")


def _version_flex(ai, ident):
    from . import containers as _C, stage1 as _S
    pay = _C.az0x_payloads(ai)
    if "rootfs" not in pay:
        ident.problem = "damaged"; ident.detail = "The Flex installer has no root filesystem — it is damaged."
        return
    import lzma
    try:
        raw = lzma.decompress(pay["rootfs"])
    except Exception:
        ident.problem = "damaged"; ident.detail = "The Flex installer's firmware image is damaged."
        return
    sha = hashlib.sha256(raw).hexdigest()
    ident.rootfs_sha256 = sha
    version = _S.identified_flex_version(sha)
    if version == "5.1":
        # accepted, never advertised: see stage1.KNOWN_FLEX_51_ROOTFS_SHA256
        ident.version = "5.1"; ident.label = "Flex Prime 5.1"; ident.ok = True
        ident.detail = "The official HeadRush Flex Prime 5.1 installer (unsupported here)."
    elif version:
        ident.version = "5.2.0"; ident.label = "Flex Prime 5.2.0"; ident.ok = True
        ident.detail = "The official HeadRush Flex Prime 5.2.0 installer."
    else:
        ident.problem = "unknown_version"; ident.version = "unknown"
        ident.detail = ("This is a HeadRush Flex Prime installer, but not the recognised 5.2.0 version "
                        "(or it has been modified). Use the official Flex Prime 5.2.0 updater.")

def _find_7z():
    """A 7-Zip console program. In the desktop app (it sets the tools folder) ONLY the bundled one,
    by its full path, so the app never depends on, or runs, whatever 7-Zip happens to be installed
    on the computer or lying in the current folder; without one there, None. In the terminal tool:
    7zz / 7z / 7za from PATH."""
    from . import hostos
    names = ("7zz", "7z", "7za")
    bundled = hostos.tools_dir()
    if bundled:
        # looked up by exact file name, not with shutil.which: on Windows that also searches the
        # current folder and hands back the name with PATHEXT's spelling ("7za.EXE")
        for c in names:
            for ext in ("", ".exe"):
                p = os.path.join(bundled, c + ext)
                if os.path.isfile(p):
                    return p
        return None
    for c in names:
        if shutil.which(c): return c
    return None


def has_7z() -> bool:
    """True if a 7-Zip binary (7z/7za/7zz) is on PATH."""
    return _find_7z() is not None


def _run_7z(sevenz, outdir, archive):
    """Unpack `archive` into `outdir` with 7-Zip. Its exit code was never trusted (the callers look
    for the files they need), and a 7-Zip that cannot even start (damaged, or blocked by the
    system) is treated the same way: nothing came out."""
    try:
        subprocess.run([sevenz, "x", "-y", f"-o{outdir}", archive],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except OSError:
        pass


def is_windows_updater(path: str) -> bool:
    """True if this is a HeadRush WINDOWS updater — a 7-Zip self-extracting `.exe`, or a `.zip`
    that wraps one (the MX5 one downloads as `Win.exe.zip`, the Flex one as `Win.exe`). Both forms
    need 7-Zip to open. A Mac `.zip` updater (no `.exe` inside) returns False. Content-based: the
    filename is never trusted."""
    try:
        with open(path, "rb") as f:
            head = f.read(2)
    except OSError:
        return False
    if head == b"MZ":                         # a bare Windows PE (the SFX .exe)
        return True
    if head == b"PK" and zipfile.is_zipfile(path):
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
        except Exception:
            return False
        return any(n.lower().endswith(".exe") for n in names)   # Win.exe.zip wraps a PE .exe
    return False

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

# ---- an UNZIPPED Mac updater: the "<name>.app" folder -------------------------------------------
# Safari unzips downloads by default, so a Mac user often has "HeadRush MX5 2.7 Firmware
# Updater.app" (a folder) and no .zip. It holds the same files as the zip: the firmware at
# Contents/Resources/Update.img and the updater program at Contents/MacOS/. A folder is treated
# exactly like the zip it came from — read only, nothing in it is run, and it is identified by its
# CONTENTS, never by its name.
_BUNDLE_SCAN_LIMIT = 5000        # a folder with more files than this is not an updater


def is_bundle(path: str) -> bool:
    """True if `path` is a folder (an unzipped Mac updater is one). Says nothing about whether it
    is a real updater — identify() decides that from what is inside."""
    return os.path.isdir(path)


def _bundle_files(root: str) -> list[str]:
    """Every regular file in the folder, in a fixed order. Symbolic links are never followed or
    returned, so nothing outside the folder can be pulled in. Raises if the folder is too big to
    be an updater (someone picked Downloads or a whole disk)."""
    out = []
    for r, dirs, fs in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(r, d)))
        for f in sorted(fs):
            p = os.path.join(r, f)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            out.append(p)
            if len(out) > _BUNDLE_SCAN_LIMIT:
                raise FileNotFoundError("that folder is too large to be a HeadRush updater")
    return out


def _bundle_update_img(root: str) -> str:
    """The Update.img inside an unzipped updater folder: the standard place first, else the ONE
    Update.img anywhere in the folder. Two or more (a folder holding both updaters) is refused —
    guessing which one was meant is not safe."""
    std = os.path.join(root, "Contents", "Resources", "Update.img")
    if os.path.isfile(std) and not os.path.islink(std):
        return std
    found = [p for p in _bundle_files(root) if os.path.basename(p) == "Update.img"]
    if len(found) != 1:
        raise FileNotFoundError("could not locate exactly one Update.img inside the folder")
    return found[0]


def installer_digest(path: str) -> str:
    """One SHA-256 that changes if anything in the installer changes. For a file it is simply the
    file's SHA-256 (as before). For an unzipped updater folder it covers every file's relative
    path, size and SHA-256."""
    def _file(p):
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for c in iter(lambda: f.read(1 << 20), b""):
                h.update(c)
        return h.hexdigest()
    if not is_bundle(path):
        return _file(path)
    h = hashlib.sha256(b"hrpatch-folder-v1\0")
    for p in _bundle_files(path):
        rel = os.path.relpath(p, path).replace(os.sep, "/")
        h.update(rel.encode("utf-8", "surrogateescape")); h.update(b"\0")
        h.update(str(os.path.getsize(p)).encode()); h.update(b"\0")
        h.update(_file(p).encode()); h.update(b"\0")
    return h.hexdigest()


def extract_installer_files(path: str, workdir: str) -> list[str]:
    """Extract EVERY file from an installer to workdir and return their paths.

    Unlike extract_update_img (which carves just the firmware payload), this expands the
    whole installer — the outer zip (a macOS .zip holding the .app, or a Windows
    .exe.zip) and then any inner 7-Zip SFX .exe — so a caller can scan the vendor
    *updater executable* (the macOS `Firmware Updater` Mach-O, or Windows
    `FirmwareUpdater.exe`), which is where the fastboot unlock code lives. Never runs
    anything. Needs `7z` only for a Windows SFX .exe; a macOS .zip needs nothing extra."""
    os.makedirs(workdir, exist_ok=True)
    if is_bundle(path):
        # an unzipped Mac updater (.app folder): copy its files in, as unzipping the .zip would
        # have. The user's folder is only read.
        for src in _bundle_files(path):
            dst = os.path.join(workdir, os.path.relpath(src, path))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)
    elif zipfile.is_zipfile(path):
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
                _run_7z(sevenz, sub, f)
    return list(_walk(workdir))

def extract_update_img(path: str, workdir: str) -> str:
    """Return the path to an extracted Update.img under workdir."""
    os.makedirs(workdir, exist_ok=True)
    if is_bundle(path):
        # an unzipped Mac updater (.app folder). Hand back a COPY, never a path inside the user's
        # folder, so nothing downstream can touch their files.
        out = os.path.join(workdir, "Update.img")
        shutil.copyfile(_bundle_update_img(path), out)
        return out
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
            _run_7z(sevenz, sub, exe)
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
