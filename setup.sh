#!/usr/bin/env bash
# mx5-flex one-step setup — installs the tools mx5-flex needs on macOS or Linux, then
# runs the preflight check. Safe to re-run (it only installs what's missing).
#
#   ./setup.sh
#
# It installs: e2fsprogs (debugfs/e2fsck/resize2fs/mke2fs/dumpe2fs), the fastboot
# tool (android platform-tools), and optionally 7-Zip (for the Windows HeadRush updaters). It also checks for Python 3.
#
# It uses your system package manager (Homebrew on macOS; apt/dnf/pacman/zypper on
# Linux) and may ask for your password (sudo) on Linux. It never downloads or
# touches any HeadRush firmware.
set -euo pipefail

cd "$(dirname "$0")"
say() { printf '• %s\n' "$*"; }
err() { printf 'error: %s\n' "$*" >&2; }

have() { command -v "$1" >/dev/null 2>&1; }

# Python 3 first — everything else runs through it.
if ! have python3; then
  err "Python 3 isn't installed."
  if [ "$(uname -s)" = "Darwin" ]; then
    err "On a Mac, run:  xcode-select --install   (it includes python3), then re-run ./setup.sh"
  else
    err "Install python3 with your package manager (e.g. 'sudo apt-get install python3'), then re-run ./setup.sh"
  fi
  exit 1
fi

OS="$(uname -s)"

install_mac() {
  if ! have brew; then
    err "Homebrew not found. Install it from https://brew.sh then re-run ./setup.sh"
    exit 1
  fi
  have debugfs  || { say "installing e2fsprogs (keg-only)…"; brew install e2fsprogs; }
  have fastboot || { say "installing android-platform-tools (fastboot)…"; brew install android-platform-tools; }
  # optional: only needed to open the WINDOWS HeadRush updaters (the Mac .zips need nothing)
  have 7zz || have 7z || have 7za || { say "installing 7-Zip (optional, for the Windows updaters)…"; brew install sevenzip || true; }
}

install_linux() {
  local sudo=""
  [ "$(id -u)" -ne 0 ] && sudo="sudo"
  if have apt-get; then
    say "using apt…"; $sudo apt-get update -y
    $sudo apt-get install -y e2fsprogs || true
    # optional: only needed to open the WINDOWS HeadRush updaters
    have 7zz || have 7z || have 7za || $sudo apt-get install -y 7zip 2>/dev/null || $sudo apt-get install -y p7zip-full || true
    $sudo apt-get install -y fastboot 2>/dev/null \
      || $sudo apt-get install -y android-sdk-platform-tools 2>/dev/null \
      || $sudo apt-get install -y android-tools-fastboot 2>/dev/null || true
  elif have dnf; then
    say "using dnf…"; $sudo dnf install -y e2fsprogs android-tools p7zip || true
  elif have pacman; then
    say "using pacman…"; $sudo pacman -Sy --noconfirm e2fsprogs android-tools p7zip || true
  elif have zypper; then
    say "using zypper…"; $sudo zypper install -y e2fsprogs android-tools p7zip || true
  else
    err "no supported package manager found (apt/dnf/pacman/zypper)."
    err "install these yourself: e2fsprogs, a fastboot tool (android platform-tools), p7zip (optional)."
    exit 1
  fi
}

say "mx5-flex setup on ${OS}"
case "$OS" in
  Darwin) install_mac ;;
  Linux)  install_linux ;;
  *) err "unsupported OS: $OS (this toolkit targets macOS and Linux)"; exit 1 ;;
esac

echo
say "running preflight…"
echo
python3 -m hrpatch preflight || {
  echo
  err "some required tools are still missing — see the hints above."
  exit 1
}
echo
say "setup complete. Next: run ./mx5-flex to install Flex Prime (or ./mx5-flex diagnose to check first)."
