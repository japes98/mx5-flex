#!/usr/bin/env bash
# Build the tools the app bundles, from source, into ONE folder. The same script runs on macOS,
# on Windows (inside Cygwin) and on Linux; the only per-platform lines are in the two `case` blocks.
#
#   bash desktop/tools/build-tools.sh [OUT_DIR]      default: desktop/src-tauri/resources/tools
#
# Result:  debugfs e2fsck resize2fs dumpe2fs tune2fs mke2fs  (e2fsprogs, GPL-2.0)
#          libusb-1.0 shared library                         (LGPL-2.1)
#          7-Zip console program: 7zz (macOS, Linux) or 7za.exe (Windows), the official build,
#          so the app can open the WINDOWS HeadRush updaters too (they are 7-Zip archives)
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

# 7-Zip: the author's own builds, from his release page (github.com/ip7z/7zip, which 7-zip.org
# links to). Not built here. Windows and Linux take the current release. macOS takes 26.05 because
# the 26.06 Mac package is Apple-Silicon-only; 26.05 is the newest that also runs on Intel Macs.
#   Windows: 7za.exe from the "extra" package. It has no RAR code at all.
#   macOS/Linux: 7zz. It can read RAR, so its licence carries the "unRAR restriction" (shipped in
#   LICENSES/7-Zip-License.txt). The app only ever uses it to unpack 7z archives.
SEVENZIP_VERSION="${SEVENZIP_VERSION:-26.06}"
SEVENZIP_MAC_VERSION="${SEVENZIP_MAC_VERSION:-26.05}"
SEVENZIP_WIN_SHA256="${SEVENZIP_WIN_SHA256:-396c180f12d2247c24b0b1fcd482c6fc2a2700f61211ffede1061dd971f5e104}"
SEVENZIP_MAC_SHA256="${SEVENZIP_MAC_SHA256:-12ef6830317743cfd3f0ab1724bde43fcc270d8b6d8564f8c12c2a2b7f993570}"
SEVENZIP_LINUX_SHA256="${SEVENZIP_LINUX_SHA256:-2b539cf067b2ad48e1baa5093dbaa8818b73542d1222a0ffde9dc5f2922ea62e}"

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
# The licence text comes from the pinned SOURCE tarball on every platform. (The Windows DLL pack
# carries no licence file, and LGPL-2.1 section 1 wants a copy of the licence to go with the library.)
fetch "https://github.com/libusb/libusb/releases/download/v${LIBUSB_VERSION}/libusb-${LIBUSB_VERSION}.tar.bz2" "libusb-${LIBUSB_VERSION}.tar.bz2" "$LIBUSB_SRC_SHA256"
rm -rf libusb-licence && mkdir libusb-licence
tar xjf "libusb-${LIBUSB_VERSION}.tar.bz2" -C libusb-licence "libusb-${LIBUSB_VERSION}/COPYING"
cp "libusb-licence/libusb-${LIBUSB_VERSION}/COPYING" "$out/LICENSES/libusb-COPYING.txt"
grep -q "GNU LESSER GENERAL PUBLIC LICENSE" "$out/LICENSES/libusb-COPYING.txt" && grep -q "Version 2.1" "$out/LICENSES/libusb-COPYING.txt" \
  || { echo "LICENSES/libusb-COPYING.txt is not the LGPL-2.1 text" >&2; exit 1; }
case "$os" in
  CYGWIN*)
    # The engine on Windows is native Python, so it needs the native (not Cygwin) libusb DLL:
    # take the project's own release build.
    fetch "https://github.com/libusb/libusb/releases/download/v${LIBUSB_VERSION}/libusb-${LIBUSB_VERSION}.7z" "libusb-${LIBUSB_VERSION}.7z" "$LIBUSB_WIN_SHA256"
    rm -rf libusb-win && mkdir libusb-win && ( cd libusb-win && 7z x -y "../libusb-${LIBUSB_VERSION}.7z" VS2022/MS64/dll/libusb-1.0.dll >/dev/null )   # only what we ship: Cygwin's 7z cannot unpack the ARM64 files in this archive
    cp "$(find libusb-win -ipath '*VS2022/MS64/dll/libusb-1.0.dll' | head -1)" "$out/"
    # every Cygwin DLL the tools need (cygwin1.dll and friends), found by asking the tools
    for t in debugfs e2fsck resize2fs dumpe2fs tune2fs mke2fs; do
      cygcheck "$out/$t.exe" | tr -d '\r' | sed 's/^ *//' | grep -i '\\cyg[^\\]*\.dll$' || true
    done | sort -u | while read -r dll; do cp "$(cygpath -u "$dll")" "$out/"; done
    ;;
  *)
    rm -rf "libusb-${LIBUSB_VERSION}" && tar xjf "libusb-${LIBUSB_VERSION}.tar.bz2"
    ( cd "libusb-${LIBUSB_VERSION}"
      ./configure --disable-static $usb_flags
      make -j"$jobs"
      cp -L "$usb_lib" "$out/" )
    ;;
esac

# ---------------------------------------------------------------- 7-Zip (official binary, not built)
sevenzip_url() { echo "https://github.com/ip7z/7zip/releases/download/$1/7z${1/./}-$2"; }
rm -rf 7zip-pkg && mkdir 7zip-pkg
case "$os" in
  CYGWIN*)
    sz_ver="$SEVENZIP_VERSION"; sz_file="7z${sz_ver/./}-extra.7z"; sz_sha="$SEVENZIP_WIN_SHA256"; sz_bin="7za.exe"
    sz_note="7za.exe (x64), no RAR code"
    fetch "$(sevenzip_url "$sz_ver" extra.7z)" "$sz_file" "$sz_sha"
    ( cd 7zip-pkg && 7z x -y "../$sz_file" x64/7za.exe License.txt >/dev/null )   # only what we ship
    cp 7zip-pkg/x64/7za.exe "$out/" ;;
  Darwin)
    sz_ver="$SEVENZIP_MAC_VERSION"; sz_file="7z${sz_ver/./}-mac.tar.xz"; sz_sha="$SEVENZIP_MAC_SHA256"; sz_bin="7zz"
    sz_note="7zz (universal: Intel + Apple Silicon); includes RAR reading, see the unRAR restriction in 7-Zip-License.txt"
    fetch "$(sevenzip_url "$sz_ver" mac.tar.xz)" "$sz_file" "$sz_sha"
    tar -C 7zip-pkg -xJf "$sz_file"
    cp 7zip-pkg/7zz "$out/" ;;
  Linux)
    [ "$(uname -m)" = "x86_64" ] || { echo "7-Zip: only the x86_64 Linux build is pinned here" >&2; exit 1; }
    sz_ver="$SEVENZIP_VERSION"; sz_file="7z${sz_ver/./}-linux-x64.tar.xz"; sz_sha="$SEVENZIP_LINUX_SHA256"; sz_bin="7zz"
    sz_note="7zz (x86_64); includes RAR reading, see the unRAR restriction in 7-Zip-License.txt"
    fetch "$(sevenzip_url "$sz_ver" linux-x64.tar.xz)" "$sz_file" "$sz_sha"
    tar -C 7zip-pkg -xJf "$sz_file"
    cp 7zip-pkg/7zz "$out/" ;;
esac
cp 7zip-pkg/License.txt "$out/LICENSES/7-Zip-License.txt"
chmod +x "$out/$sz_bin"
# it must actually run on this machine (wrong architecture or a blocked binary stops the build here,
# not later in front of a user)
"$out/$sz_bin" i >/dev/null || { echo "the bundled 7-Zip ($sz_bin) does not run here" >&2; exit 1; }

cat > "$out/LICENSES/SOURCES.txt" <<TXT
These tools are unmodified builds of:
  e2fsprogs ${E2FS_VERSION}   https://downloads.sourceforge.net/project/e2fsprogs/e2fsprogs/v${E2FS_VERSION}/e2fsprogs-${E2FS_VERSION}.tar.gz   (GPL-2.0; libraries LGPL-2.0)
      sha256 ${E2FS_SHA256}
  libusb ${LIBUSB_VERSION}    https://github.com/libusb/libusb/releases/tag/v${LIBUSB_VERSION}   (LGPL-2.1)
      sha256 $(case "$os" in CYGWIN*) echo "$LIBUSB_WIN_SHA256 (libusb-${LIBUSB_VERSION}.7z, the library); $LIBUSB_SRC_SHA256 (libusb-${LIBUSB_VERSION}.tar.bz2, the licence text)";; *) echo "$LIBUSB_SRC_SHA256 (libusb-${LIBUSB_VERSION}.tar.bz2)";; esac)
And this program, exactly as its author published it (not rebuilt):
  7-Zip ${sz_ver}   $(sevenzip_url "$sz_ver" "${sz_file#*-}")   (LGPL-2.1 and others, see 7-Zip-License.txt)
      ${sz_note}
      sha256 ${sz_sha} (${sz_file})
Built by desktop/tools/build-tools.sh in https://github.com/japes98/mx5-flex (GPL-3.0).
TXT
# every licence text must be there and non-empty, on every platform
for f in e2fsprogs-NOTICE.txt libusb-COPYING.txt 7-Zip-License.txt SOURCES.txt; do
  [ -s "$out/LICENSES/$f" ] || { echo "missing licence file: LICENSES/$f" >&2; exit 1; }
done
# ---------------------------------------------------------------- permissions
# Everything at the top of the tools folder is a program or a library the engine loads, so every
# one of them must be readable AND executable by everyone. This matters most on Windows: a DLL
# unpacked by Cygwin's 7z and copied with Cygwin's cp arrives rw-r----- ; on NTFS that is an ACL
# with no "execute" right, and Windows then refuses to load it (LoadLibrary: access denied), though
# the file is there. The licence texts only need to be readable.
chmod 755 "$out" "$out/LICENSES"
find "$out" -maxdepth 1 -type f -exec chmod 755 {} +
find "$out/LICENSES" -type f -exec chmod 644 {} +
for f in "$out"/*; do
  [ -f "$f" ] || continue
  [ -r "$f" ] && [ -x "$f" ] || { echo "not readable and executable after chmod: $f" >&2; ls -la "$f" >&2; exit 1; }
done
echo "tools ->"; ls -la "$out"
