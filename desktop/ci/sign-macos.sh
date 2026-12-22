#!/usr/bin/env bash
# Sign every program the app carries INSIDE its resources (the frozen engine's many small binaries,
# the e2fsprogs tools, libusb) before `tauri build` wraps and signs the app itself. Apple's notary
# rejects an app if even one nested binary is unsigned, and `codesign --deep` is known to miss files
# in a frozen Python folder, so each Mach-O file is signed on its own, deepest first.
#
#   APPLE_SIGNING_IDENTITY="Developer ID Application: ..." bash desktop/ci/sign-macos.sh [RESOURCES_DIR]
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
res="${1:-$here/../src-tauri/resources}"
: "${APPLE_SIGNING_IDENTITY:?set APPLE_SIGNING_IDENTITY}"

count=0
# deepest paths first, so anything containing other code is signed after its contents
while IFS= read -r f; do
  if file -b "$f" | grep -q 'Mach-O'; then
    codesign --force --timestamp --options runtime --sign "$APPLE_SIGNING_IDENTITY" "$f"
    count=$((count + 1))
  fi
done < <(find "$res" -type f | awk '{ print gsub("/", "/") "\t" $0 }' | sort -rn | cut -f2-)
echo "signed $count Mach-O files under $res"

# fail loudly here rather than in the notary's log
while IFS= read -r f; do
  if file -b "$f" | grep -q 'Mach-O'; then codesign --verify --strict "$f"; fi
done < <(find "$res" -type f)
echo "all nested binaries verify"
