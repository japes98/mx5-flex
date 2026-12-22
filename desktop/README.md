# MX5-flex desktop app (work in progress)

A small Mac and Windows app in front of the existing engine. **Status: not released; one
install on one real MX5 so far (see below).** The command-line tool (`./mx5-flex`) is unchanged and remains the proven path.

## Read this first

- **The app talks to the MX5 through libusb by default, on every platform** (macOS and Windows
  alike). It does not use Google's `fastboot` program unless you set `MX5FLEX_FASTBOOT=exe`.
- **The libusb route has been proven on one Mac with one MX5 only.** One install of Flex Prime
  through the app has worked on that pair. Revert through the app, Windows, and any other Mac or
  MX5 have not been tried.
- **If an install from the app fails partway, the way back is `./mx5-flex restore` in a terminal.**
  That uses Google's `fastboot`, the route the command-line tool has always used. Leave the MX5
  plugged in and in update mode and run it.

## How it is put together

```
 ┌──────────────── desktop/ui (HTML/CSS/JS, shared by every platform) ───────────────┐
 │ renders engine events: status window, steps, progress bar, file pickers, FLASH box  │
 └───────────────▲──────────────────────────────────────────────┬─────────────────────┘
                 │ JSON lines (events)                           │ JSON lines (answers)
 ┌───────────────┴──────── desktop/src-tauri (Rust shell) ───────▼─────────────────────┐
 │ starts the engine, relays lines, refuses to quit while the MX5 is being written      │
 └───────────────▲──────────────────────────────────────────────┬─────────────────────┘
 ┌───────────────┴────── hrpatch (the engine, same code as the CLI) ▼───────────────────┐
 │ app.py flows ─ jsonui.JsonUI (screen) ─ build / gate / recon (UNCHANGED safety code) │
 │ recon._fb_run: allow-list FIRST, then transport: fastboot program | fastboot_usb     │
 └───────────────┬──────────────────────────────────────────────┬─────────────────────┘
        bundled e2fsprogs (debugfs, e2fsck, …)             bundled libusb → MX5
```

One of everything:

| Concern | Where it lives | Platform-specific part |
| --- | --- | --- |
| Flows, wording, prompts, safety decisions | `hrpatch/app.py` and below (shared with the CLI) | none |
| Screen protocol | `hrpatch/jsonui.py` | none |
| Host differences | `hrpatch/hostos.py` | tool folder, libusb file name, drive letters vs `/Volumes` |
| USB transport | `hrpatch/fastboot_usb.py` (libusb) or Google's fastboot, chosen by `HRPATCH_FASTBOOT` | none (libusb hides it) |
| Window | `desktop/ui/` | none |
| Shell | `desktop/src-tauri/src/lib.rs` | `platform.rs` (engine file name, hide console on Windows) |
| Freezing the engine | `desktop/engine/freeze.py` | none |
| Bundled tools | `desktop/tools/build-tools.sh` | two `case` blocks (Cygwin on Windows) |
| CI | `.github/workflows/desktop.yml` | matrix rows and three `if:` steps |

| Temp folders | `hrpatch/tmpdirs.py` | none |
| Links the window may open | `LINKS` in `hrpatch/app.py`, allowed in `capabilities/default.json` | none |

**Where the app writes.** Everything is in its build folder (the app-data folder, `build/`):
`live.img.rootfs.img` and its sidecar, `cache/` (one base image), `logs/`, and while a flow runs
`tmp/` (all temp work) and `work/` (the unpacked updaters). `tmp/` and `work/` are emptied at the
start of every run and removed at the end, by the engine, and by the shell when Stop ended the
engine. The one thing outside it is the small build receipt (`receipt.py` keeps it in a fixed
per-user folder on purpose). The sounds backup goes where the user chose.

**Links.** The window can open two pages in the user's browser and nothing else: HeadRush's
downloads page and the README's "Adding your own sounds" on GitHub. Never a file; the app
downloads nothing.

What did **not** change: firmware contents, the gate, hash pins, the fastboot allow-list, unlock-code
handling and the final pre-write hash check. The engine edits are: a `--json` screen, a
`--backup-dir` option, bundled-tool lookup, drive discovery through `hostos`, and a transport
switch placed *after* the allow-list in `recon._fb_run` (default: Google's fastboot, as before).

## Decisions taken (change any of these freely)

- **USB:** the app uses libusb on both platforms, as HeadRush's own updater does. It loads only
  its own copy, by full path from its tools folder, never one found elsewhere on the computer,
  and loads and starts it in the tools check at step 1; if that fails it says why and stops. The CLI still
  defaults to Google's fastboot. `MX5FLEX_FASTBOOT=exe` switches the app back.
- **Updaters:** the user still picks the two HeadRush updater files; the app does not download them.
  Safari unzips downloads by default, so a Mac user may have the updater as a `.app` instead of
  the `.zip`; both forms are accepted, by drag-in or the file picker, and are only read.
  The app accepts either version of each: the Mac `.zip`, or the Windows one (`Win.exe` for
  Flex Prime, `Win.exe.zip` for the MX5). The Windows ones are 7-Zip archives, so the app
  carries the official 7-Zip console program in its tools folder (`7zz` on macOS, `7za.exe` on
  Windows) and never needs one from the computer. It only unpacks the updater; nothing in it
  is run.
- **Windows signing:** unsigned for the first builds.
- **Install Hardware Test** (the CLI's `diagnose`) is a text link on the start screen, below
  the two cards (Upgrade and Revert) and the downloads line, on macOS and Windows: "Hangs on the
  logo, or want to check your MX5 first? Install the hardware test". Its own screen carries the
  full notice. It is not a harmless check, and the app says so before the write:
  "Install Hardware Test: this temporarily replaces your MX5's firmware with a test system. For
  about 10 minutes your MX5 can't be used as a pedal and stays on its loading screen; that's
  expected. When the test finishes, you choose: go back to the original firmware (about a minute),
  or install Flex Prime if every part passed. Your rigs, presets and settings are not changed."
  The confirmation word is TEST. The
  test image hands its report over as a 1 MiB read-only USB disk holding a FAT volume
  (`MX5REPORT`, one file `REPORT.TXT`, made by `hrpatch/fatimg.py`), which both systems mount by
  themselves: no administrator rights and no "format this disk?" message. Only if the volume is
  not mounted does the app fall back to one raw read of that disk, through the system's own
  elevation prompt, after saying why. The report disk is still identified strictly: new since
  the flash, on USB, external, exactly 1 MiB, labelled `MX5REPORT`, and `REPORT.TXT` begins with
  the probe's header.
- **Logs are safe to post.** Everything written to the log or shown in the window goes through
  one sanitizer (`hrpatch/sanitize.py`): the home folder becomes `%USERPROFILE%` or `~`, and the
  instance part of every device ID (other USB devices' serial numbers) becomes `<id>`. VID and
  PID are kept.

## Try it on a Mac from source (first test, with a real MX5)

Needs what the CLI already needs (`./setup.sh`), plus `brew install libusb`, Node 20+ and Rust.

1. **Read-only check.** Put the MX5 in update mode (hold footswitches 1 and 2 while powering on),
   plug it in, then run both and compare. Neither writes anything.
   ```
   python3 -m hrpatch recon                              # Google's fastboot (known good)
   HRPATCH_FASTBOOT=libusb python3 -m hrpatch recon      # the new libusb transport
   ```
   Both should list one device and the same bootloader version (`0.4`), power source and
   `max-download-size`. If the second differs or shows no device, stop and send the output.
2. **Run the app.** `cd desktop && npm install && npm run dev`
3. **Revert first**, then **Upgrade**. Reverting flashes stock 2.7, which is the safest first write
   through the new transport. If anything goes wrong, the way back is the proven one:
   `./mx5-flex restore` in a terminal (Google's fastboot).

## What has and hasn't been tested

Tested on Linux, without a pedal:
- `tests/test_roundtrip.py` (existing suite) and `tests/test_desktop.py` (JSON screen, platform
  adapter, libusb transport against a simulated device, allow-list ordering).
- `desktop/ci/smoke.py`: the frozen engine, driven like the app, builds the firmware from both real
  updaters, passes the unchanged gate and reaches "Waiting for your MX5". Three separate builds
  gave different image bytes (expected, see `docs/GATES.md`) and the **same file-tree hash**.
- The Rust shell compiles, and the real app window ran the real engine up to its first question.
- Windows updaters: with only a tools folder built by `build-tools.sh` (its `7zz`), the smoke
  test built from the two Windows `.exe` updaters and gave the same file-tree hash as from the
  Mac `.zip`s. That was the Linux build of 7-Zip; the macOS `7zz` and Windows `7za.exe` first run in CI.

What the Windows job runs. The terminal tool does not exist on Windows, so the app is the only
way in, and everything the app uses is tested there: builds, gates, `debugfs` quoting, the
updaters and 7-Zip, `.app` folders, the JSON screen, and the flash gates plus a whole Upgrade
and Revert through libusb with a simulated MX5 (`tests/test_desktop.py`). Only tests named in
`WINDOWS_SKIPS` (`tests/test_roundtrip.py`) and `WINDOWS_PART_SKIPS` (`tests/test_desktop.py`)
are left out, each with its reason: terminal-only behaviour (drag-in escaping, tty drawing,
Ctrl-C, `setup.sh`), the MX5's own shell scripts, the terminal tool's fastboot program, and
two tests that need POSIX file permissions. Any other skip fails the job, and on macOS and
Linux every skip still does. The frozen engine is built in UTF-8 mode
(`--python-option "X utf8=1"`), because a frozen engine ignores `PYTHONUTF8`.

Two things the engine does differently because of Windows (both tested on Linux by forcing them):
- debugfs scripts go in a script file (`slim.debugfs_script`), never through `/dev/stdin`, which a
  Cygwin `debugfs` started by a native program does not have. This is the same on every platform.
- On Windows the gate's file-by-file walk (`backup._walk_ext4_flat`) never copies the image's tree
  onto the computer. Windows cannot hold names such as `media-az01\x2dinternal.mount`, and has no
  ext4 links, so `rdump` would silently drop files from both sides of a comparison. macOS and
  Linux keep the fast `rdump` walk; `HRFLEX_WALK=flat` forces the Windows one anywhere.
The test fixtures follow the same rule on Windows (`HRTEST_FIXTURES=portable` forces it anywhere).

Tested once on a real Windows PC (an old one, app from commit 8725589): installer, both Windows
updaters, backup, build, gate and finding the MX5 worked; sending the firmware failed with
`LIBUSB_ERROR_PIPE` before anything was written, and HeadRush's own updater fails on that PC too.
The retry, the "nothing was written" message, the USB test and the reuse of a finished build were
added after that and have only run against the simulated MX5.

Not tested anywhere yet:
- Revert through the app on a real MX5. (Read-only recon and one Upgrade through libusb have
  worked, on one Mac with one MX5.)
- macOS: bundled-tools build, freezing, signing, notarization, the `.dmg`.
- Windows: everything. In particular e2fsprogs built with Cygwin being driven by a native engine
  (Windows-style paths inside `debugfs` commands and `/dev/stdin` scripts are the likely trouble
  spots), and the libusb transport, which waits on the read-only test with a Windows PC.
- `.github/workflows/desktop.yml` has never run. Runner names and action versions are best guesses.

## Building a release (CI)

Run the "desktop app" workflow by hand. Per platform it builds the tools, checks that every one of
them loads or runs under the native Python (`python -m hrpatch check-tools`: libusb is loaded from
the tools folder and started, each e2fsprogs tool and the bundled 7-Zip is run, and a failure
prints the system's own reason), runs the tests, freezes
the engine, runs the smoke test using only the bundled tools, signs (if secrets are present) and
builds the app. The `compare` job then fails unless all three platforms produced the same firmware
file tree. That job matters: each platform's flash gate compares the build with a reference made
by the same code on the same platform, so only the comparison across platforms can catch a
platform that builds something different. The installers are held as `unverified-*` until
`compare` passes, then offered as `MX5-flex-*` by the `publish` job; the held copies are deleted
at the end of every run. On Windows the job also installs the NSIS installer silently into a scratch
folder and runs `check-tools` with the installed engine on the installed tools folder, so a
library that the installer leaves unloadable stops the run.

**Paths inside the image** go through `hrpatch/ipath.py` (Linux rules everywhere), never `os.path`
(this computer's rules: on Windows a backslash is a separator, and systemd unit names contain
one). `tests/test_roundtrip.py` enforces it.
