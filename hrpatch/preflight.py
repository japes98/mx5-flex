"""Preflight: check that the tools hrflex needs are installed, with versions.

Pure Python 3 standard library, macOS + Linux. Prints a readable report and
returns 0 only when every REQUIRED tool is present. Optional tools are reported
but never fail the check.

Required:
  * Python >= 3.8
  * e2fsprogs: debugfs, e2fsck, resize2fs, mke2fs, dumpe2fs  (build/verify the ext4)
  * fastboot                                                 (recon + flashing)
Optional:
  * 7zz / 7z / 7za  (only to crack a Windows .exe SFX installer; the Mac .zip needs nothing)
  * shellcheck      (developers only — lint the on-device shell assets)
"""
from __future__ import annotations
import sys, os, re, shutil, subprocess, platform
from . import hostos

_VER_RE = re.compile(r"\b\d+\.\d+(?:\.\d+)?\b")

E2FS = ("debugfs", "e2fsck", "resize2fs", "mke2fs", "dumpe2fs")


def _is_mac() -> bool:
    return sys.platform == "darwin"


def _version(tool: str) -> str:
    """Best-effort one-line version string for a tool (never raises). Scans every
    attempt's stdout+stderr for the first line that looks like a version (has an
    N.N), since e2fsprogs tools print their version to stderr and don't accept
    --version."""
    first = ""
    for args in ((tool, "-V"), (tool, "--version"), (tool, "version")):
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=5, env=hostos.c_env())
        except Exception:
            continue
        for line in (p.stdout + "\n" + p.stderr).splitlines():
            line = line.strip()
            if not line:
                continue
            if _VER_RE.search(line) and "invalid option" not in line and "usage" not in line.lower():
                return line
            if not first and "invalid option" not in line:
                first = line
    return first or "(version unknown)"


def _install_hint(what: str) -> str:
    if _is_mac():
        return {
            "e2fsprogs": "brew install e2fsprogs",
            "fastboot":  "brew install android-platform-tools",
            "7z":        "brew install sevenzip   (optional: only for the Windows updaters)",
            "shellcheck":"brew install shellcheck   (optional, developers)",
        }[what]
    # Linux: give the three common package managers.
    return {
        "e2fsprogs": "apt install e2fsprogs | dnf install e2fsprogs | pacman -S e2fsprogs",
        "fastboot":  "apt install android-sdk-platform-tools | dnf install android-tools | pacman -S android-tools",
        "7z":        "apt install 7zip | dnf install p7zip | pacman -S p7zip   (optional: only for the Windows updaters)",
        "shellcheck":"apt install shellcheck | dnf install ShellCheck | pacman -S shellcheck   (optional, developers)",
    }[what]


def run(verbose: bool = True) -> int:
    """Return 0 if all required tools are present, else 1. Prints a report."""
    from . import slim
    slim._ensure_tools_path()  # make keg-only e2fsprogs findable on macOS

    lines, ok = [], True

    # Python
    pv = sys.version_info
    py_ok = pv >= (3, 8)
    ok = ok and py_ok
    lines.append(("REQUIRED", "python3", py_ok,
                  f"{pv.major}.{pv.minor}.{pv.micro}" + ("" if py_ok else "  (need >= 3.8)")))

    # e2fsprogs
    for t in E2FS:
        present = shutil.which(t) is not None
        ok = ok and present
        lines.append(("REQUIRED", t, present,
                      f"{shutil.which(t)}  {_version(t)}" if present else _install_hint("e2fsprogs")))

    # fastboot
    fb = shutil.which("fastboot") is not None
    ok = ok and fb
    lines.append(("REQUIRED", "fastboot", fb,
                  f"{shutil.which('fastboot')}  {_version('fastboot')}" if fb else _install_hint("fastboot")))

    # optional
    sevenz = shutil.which("7zz") or shutil.which("7z") or shutil.which("7za")
    lines.append(("optional", "7zz/7z/7za", bool(sevenz),
                  f"{sevenz}" if sevenz else _install_hint("7z")))
    sc = shutil.which("shellcheck")
    lines.append(("optional", "shellcheck", bool(sc),
                  f"{sc}  {_version('shellcheck')}" if sc else _install_hint("shellcheck")))

    if verbose:
        from . import DISPLAY_NAME
        osname = "macOS" if _is_mac() else platform.system()
        print(f"{DISPLAY_NAME} preflight — {osname} ({platform.machine()})\n")
        width = max(len(n) for _k, n, _p, _d in lines)
        for kind, name, present, detail in lines:
            mark = "OK  " if present else ("MISS" if kind == "REQUIRED" else "--  ")
            print(f"  [{mark}] {name.ljust(width)}  {detail}")
        print()
        if ok:
            print("All required tools present. You're ready to build and flash.")
        else:
            miss = [n for k, n, p, _d in lines if k == "REQUIRED" and not p]
            print(f"MISSING required tool(s): {', '.join(miss)}")
            print("Install them (hints above), or run ./setup.sh, then re-run: "
                  "python3 -m hrpatch preflight")
    return 0 if ok else 1
