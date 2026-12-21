#!/usr/bin/env python3
"""
Freeze the engine for the desktop app. ONE script for macOS and Windows (and Linux, for testing).

    python3 desktop/engine/freeze.py            # -> desktop/src-tauri/resources/engine/

It runs PyInstaller in one-folder mode and ALSO ships the hrpatch package as plain files next to the
frozen code. That keeps two things true inside the app that are true in a checkout:
  * the on-device assets (hrpatch/assets/*) are found by path, and
  * receipt.code_fingerprint() hashes the real source files, so a receipt means the same thing.
Needs: pip install pyinstaller
"""
import os, shutil, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
OUT = os.path.join(HERE, "..", "src-tauri", "resources", "engine")
WORK = os.path.join(HERE, "..", "dist-engine")
NAME = "mx5flex-engine"


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    pkg = os.path.join(REPO, "hrpatch")
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--console",
        "--name", NAME,
        # UTF-8 everywhere inside the frozen engine. A frozen program ignores the PYTHONUTF8
        # environment variable, and on Windows the default is the computer's code page: the JSON
        # sent to the app, the tools' output and every text file would then depend on it.
        "--python-option", "X utf8=1",
        "--paths", REPO,
        "--add-data", f"{pkg}{os.pathsep}hrpatch",
        "--distpath", os.path.join(WORK, "dist"),
        "--workpath", os.path.join(WORK, "work"),
        "--specpath", WORK,
        os.path.join(HERE, "entry.py"),
    ], check=True, cwd=REPO)
    built = os.path.join(WORK, "dist", NAME)
    # derived files must not ride along (they would change the code fingerprint)
    for dp, dn, _fn in os.walk(built):
        for d in list(dn):
            if d == "__pycache__":
                shutil.rmtree(os.path.join(dp, d)); dn.remove(d)
    shutil.rmtree(OUT, ignore_errors=True)
    shutil.copytree(built, OUT, symlinks=True)
    print("engine frozen ->", os.path.normpath(OUT))


if __name__ == "__main__":
    main()
