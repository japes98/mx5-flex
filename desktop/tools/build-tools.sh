#!/usr/bin/env bash
# Build the tools the app bundles, from source, into ONE folder. The same script runs on macOS,
# on Windows (inside Cygwin) and on Linux; the only per-platform lines are in the two `case` blocks.
#
#   bash desktop/tools/build-tools.sh [OUT_DIR]      default: desktop/src-tauri/resources/tools
#
# Result:  debugfs e2fsck resize2fs dumpe2fs tune2fs mke2fs  (e2fsprogs, GPL-2.0)
#          libusb-1.0 shared library                         (LGPL-2.1)
#          LICENSES/ with both licence texts and SOURCES.txt naming the exact versions
#
# No fastboot is built: the app talks to the MX5 through libusb (hrpatch/fastboot_usb.py).
set -euo pipefail

E2FS_VERSION="${E2FS_VERSION:-1.47.4}"       # keep in step with what Homebrew ships to CLI users
LIBUSB_VERSION="${LIBUSB_VERSION:-1.0.29}"

# Every download is checked against a pinned SHA-256 before it is unpacked; a mismatch stops the
# build. If you change a version above, you must also give the matching hash (same variable names).
#   e2fsprogs: the project's own release tarball (the same file and hash Homebrew's formula pins)
#   libusb:    the project's release assets on GitHub (source for macOS/Linux, the DLL pack for Windows)
E2FS_SHA256="${E2FS_SHA256:-2cec05f39c20ee621f14926195664e66e6017190ac8e4bbdb16d86082e43c5da}"
LIBUSB_SRC_SHA256="${LIBUSB_SRC_SHA256:-5977fc950f8d1395ccea9bd48c06b3f808fd3c2c961b44b0c2e6e29fc3a70a85}"
LIBUSB_WIN_SHA256="${LIBUSB_WIN_SHA256:-964a38152ca9a104cd00ec8d2f0617b89cd814f9b635e29763c68563d951521d}"

here="$(cd "$(dirname "$0")" && pwd)"
out="$(mkdir -p "${1:-$here/../src-tauri/resources/tools}" && cd "${1:-$here/../src-tauri/resources/tools}" && pwd)"
work="${TOOLS_WORK:-$here/../dist-tools}"
mkdir -p "$work" "$out/LICENSES"
jobs="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)"

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

fetch() {   # fetch <url> <file> <sha256>   (a file already there is checked too, never trusted)
  [ -f "$2" ] || curl -fsSL --retry 3 -o "$2" "$1"
  local got; got="$(sha256_of "$2")"
  if [ "$got" != "$3" ]; then
    echo "CHECKSUM MISMATCH for $2" >&2
    echo "  from:     $1" >&2
    echo "  expected: $3" >&2
    echo "  got:      $got" >&2
    rm -f "$2"
    exit 1
  fi
}

os="$(uname -s)"
case "$os" in
  Darwin)  exe="";     usb_lib="libusb/.libs/libusb-1.0.0.dylib"; usb_flags=""
           export MACOSX_DEPLOYMENT_TARGET="${MACOSX_DEPLOYMENT_TARGET:-11.0}" ;;
  CYGWIN*) exe=".exe"; export CPPFLAGS="${CPPFLAGS:-} -include io.h"; usb_lib=""; usb_flags="" ;;            # libusb: official Windows DLL, below
           # ^ e2fsprogs' getsize.c calls _get_osfhandle without including <io.h>; GCC 14 makes that
           #   an error (and the HANDLE cast is wrong without the declaration), so include it.
  Linux)   exe="";     usb_lib="libusb/.libs/libusb-1.0.so.0"; usb_flags="--disable-udev" ;;
  *) echo "unsupported build host: $os" >&2; exit 1 ;;
esac

# ---------------------------------------------------------------- e2fsprogs (same source everywhere)
cd "$work"
fetch "https://downloads.sourceforge.net/project/e2fsprogs/e2fsprogs/v${E2FS_VERSION}/e2fsprogs-${E2FS_VERSION}.tar.gz" \
      "e2fsprogs-${E2FS_VERSION}.tar.gz" "$E2FS_SHA256"
rm -rf "e2fsprogs-${E2FS_VERSION}" && tar xzf "e2fsprogs-${E2FS_VERSION}.tar.gz"
( cd "e2fsprogs-${E2FS_VERSION}"
  # Static internal libraries (the default) and the bundled uuid/blkid, so each tool is one file
  # that depends only on the operating system (plus cygwin1.dll on Windows).
  ./configure --disable-nls --disable-fuse2fs --disable-uuidd --disable-defrag --disable-imager \
              --disable-debugfs-undo 2>/dev/null \
    || ./configure --disable-nls --disable-fuse2fs --disable-uuidd --disable-defrag --disable-imager
  make -j"$jobs" libs
  for d in debugfs e2fsck resize misc; do make -j"$jobs" -C "$d"; done
  cp "debugfs/debugfs$exe" "e2fsck/e2fsck$exe" "resize/resize2fs$exe" \
     "misc/dumpe2fs$exe" "misc/tune2fs$exe" "misc/mke2fs$exe" "$out/"
  cp NOTICE "$out/LICENSES/e2fsprogs-NOTICE.txt" )

# ---------------------------------------------------------------- libusb
case "$os" in
  CYGWIN*)
    # The engine on Windows is native Python, so it needs the native (not Cygwin) libusb DLL:
    # take the project's own release build.
    fetch "https://github.com/libusb/libusb/releases/download/v${LIBUSB_VERSION}/libusb-${LIBUSB_VERSION}.7z" "libusb-${LIBUSB_VERSION}.7z" "$LIBUSB_WIN_SHA256"
    rm -rf libusb-win && mkdir libusb-win && ( cd libusb-win && 7z x -y "../libusb-${LIBUSB_VERSION}.7z" >/dev/null )
    cp "$(find libusb-win -ipath '*VS2022/MS64/dll/libusb-1.0.dll' | head -1)" "$out/"
    cp "$(find libusb-win -iname 'COPYING' | head -1)" "$out/LICENSES/libusb-COPYING.txt" 2>/dev/null || true
    # every Cygwin DLL the tools need (cygwin1.dll and friends), found by asking the tools
    for t in debugfs e2fsck resize2fs dumpe2fs tune2fs mke2fs; do
      cygcheck "$out/$t.exe" | tr -d '\r' | sed 's/^ *//' | grep -i '\\cyg[^\\]*\.dll$' || true
    done | sort -u | while read -r dll; do cp "$(cygpath -u "$dll")" "$out/"; done
    ;;
  *)
    fetch "https://github.com/libusb/libusb/releases/download/v${LIBUSB_VERSION}/libusb-${LIBUSB_VERSION}.tar.bz2" "libusb-${LIBUSB_VERSION}.tar.bz2" "$LIBUSB_SRC_SHA256"
    rm -rf "libusb-${LIBUSB_VERSION}" && tar xjf "libusb-${LIBUSB_VERSION}.tar.bz2"
    ( cd "libusb-${LIBUSB_VERSION}"
      ./configure --disable-static $usb_flags
      make -j"$jobs"
      cp -L "$usb_lib" "$out/"
      cp COPYING "$out/LICENSES/libusb-COPYING.txt" )
    ;;
esac

cat > "$out/LICENSES/SOURCES.txt" <<TXT
These tools are unmodified builds of:
  e2fsprogs ${E2FS_VERSION}   https://downloads.sourceforge.net/project/e2fsprogs/e2fsprogs/v${E2FS_VERSION}/e2fsprogs-${E2FS_VERSION}.tar.gz   (GPL-2.0; libraries LGPL-2.0)
      sha256 ${E2FS_SHA256}
  libusb ${LIBUSB_VERSION}    https://github.com/libusb/libusb/releases/tag/v${LIBUSB_VERSION}   (LGPL-2.1)
      sha256 $(case "$os" in CYGWIN*) echo "$LIBUSB_WIN_SHA256 (libusb-${LIBUSB_VERSION}.7z)";; *) echo "$LIBUSB_SRC_SHA256 (libusb-${LIBUSB_VERSION}.tar.bz2)";; esac)
Built by desktop/tools/build-tools.sh in https://github.com/japes98/mx5-flex (GPL-3.0).
TXT
echo "tools ->"; ls -la "$out"
