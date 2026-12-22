"""
The ONE place for differences between host operating systems and between the terminal tool and the
desktop app. Everything else in the package is shared. If a new platform quirk turns up, it goes
here as a small function — never as a second copy of a flow.

What lives here:
  * where bundled tools are (HRPATCH_TOOLS_DIR), so the app never needs Homebrew / apt / setup.sh;
  * which fastboot transport to use (HRPATCH_FASTBOOT = "exe" | "libusb");
  * where libusb is, for the libusb transport;
  * how to find removable volumes and their names (Windows has drive letters, not /Volumes).

Nothing here builds, gates or flashes anything.
"""
from __future__ import annotations
import os, sys

IS_WINDOWS = sys.platform.startswith("win") or sys.platform == "cygwin"
IS_MAC = sys.platform == "darwin"

FASTBOOT_BACKENDS = ("exe", "libusb")


def c_env():
    """The environment for a system tool whose OUTPUT WE PARSE (e2fsprogs, diskutil, lsblk,
    ioreg): this process's own, with the messages' language fixed to the tools' built-in English.
    On a computer set to another language resize2fs, e2fsck and the rest translate what they
    print ("Estimated minimum size of the filesystem" becomes Portuguese), and a parser that
    looks for the English words then finds nothing. Only for those tools: programs that handle
    file NAMES by the locale (the 7-Zip console program) keep the user's own."""
    env = dict(os.environ)
    env.update(LC_ALL="C", LANG="C", LANGUAGE="C")
    return env


def tools_dir():
    """Directory of bundled tools (fastboot, e2fsprogs, libusb), or None for 'use the system's'."""
    d = os.environ.get("HRPATCH_TOOLS_DIR", "").strip()
    return d if d and os.path.isdir(d) else None


def drive_phrase(path):
    """Where a folder's disk space is, in the user's words: "on drive C:", "on this Mac's drive",
    or for a Mac volume mounted separately, the name of that drive. Each platform's paths are read
    by that platform's own rules (ntpath / posixpath), which on that platform is exactly os.path."""
    if IS_WINDOWS:
        import ntpath
        drive = ntpath.splitdrive(ntpath.abspath(path))[0]
        return f"on drive {drive.upper()}" if len(drive) == 2 and drive.endswith(":") else "on this computer's drive"
    if IS_MAC:
        import posixpath                      # a Mac path, by Mac rules (what os.path is on a Mac)
        parts = posixpath.abspath(path).split("/")
        if len(parts) > 2 and parts[1] == "Volumes" and parts[2]:
            return f'on the drive "{parts[2]}"'
        return "on this Mac's drive"
    return "on this computer's drive"


_path_applied = False
def apply_tools_path():
    """Put the bundled tools FIRST on PATH so every existing shutil.which()/subprocess lookup finds
    them, unchanged. Idempotent. A no-op for the terminal tool (no HRPATCH_TOOLS_DIR)."""
    global _path_applied
    if _path_applied:
        return
    d = tools_dir()
    if d:
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
    _path_applied = True


def fastboot_backend() -> str:
    """'exe' (Google's fastboot program — the default, and the path proven on a real MX5) or
    'libusb' (hrpatch.fastboot_usb: the same wire commands sent directly, as HeadRush's own updater
    does). Both sit BEHIND recon's allow-list; this only picks the transport."""
    v = os.environ.get("HRPATCH_FASTBOOT", "").strip().lower()
    return v if v in FASTBOOT_BACKENDS else "exe"


def libusb_candidates():
    """Library names/paths to try for libusb-1.0, most specific first.

    In the app (a tools folder is set) that is ONLY the app's own copy, by its full path: the same
    rule as for 7-Zip. A copy that happens to be elsewhere on the computer is never used, so if the
    app's own cannot be loaded the app says so, with the reason, and stops. The terminal tool
    looks where it always did."""
    names = (("libusb-1.0.dll",) if IS_WINDOWS else
             ("libusb-1.0.0.dylib", "libusb-1.0.dylib") if IS_MAC else
             ("libusb-1.0.so.0", "libusb-1.0.so"))
    d = tools_dir()
    if d:
        return [os.path.join(d, n) for n in names]
    out = []
    explicit = os.environ.get("HRPATCH_LIBUSB", "").strip()
    if explicit:
        out.append(explicit)
    try:
        import ctypes.util
        found = ctypes.util.find_library("usb-1.0")
        if found:
            out.append(found)
    except Exception:
        pass
    if IS_MAC:                                  # Homebrew (`brew install libusb`), for running from source
        out += [os.path.join(d, n) for d in ("/opt/homebrew/lib", "/usr/local/lib") for n in names]
    out += list(names)
    return out


# --------------------------------------------------------------------------- removable volumes
def volume_parents():
    """Directories whose CHILDREN are mounted volumes (macOS / Linux). Empty on Windows."""
    if IS_WINDOWS:
        return []
    if IS_MAC:
        return ["/Volumes"]
    return ["/media", "/run/media"]


def volume_paths():
    """Volumes that are addressed directly rather than through a parent folder: Windows drive
    letters. Empty elsewhere."""
    if not IS_WINDOWS:
        return []
    out = []
    try:
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if mask & (1 << i):
                out.append(f"{chr(ord('A') + i)}:\\")
    except Exception:
        pass
    return out


def volume_name(path: str) -> str:
    """The name a person sees for a volume: its folder name on macOS / Linux, its label on Windows
    (where the path is just `E:\\`)."""
    base = os.path.basename(path.rstrip("/\\"))
    if not IS_WINDOWS or (base and not base.endswith(":")):
        return base
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(261)
        root = path if path.endswith("\\") else path + "\\"
        ok = ctypes.windll.kernel32.GetVolumeInformationW(root, buf, len(buf), None, None, None, None, 0)
        return buf.value if ok else ""
    except Exception:
        return ""
