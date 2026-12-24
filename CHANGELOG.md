# Changelog

Unofficial, and at your own risk. Tested on several MX5s. Nothing is flashed, pushed or published by
the toolkit — you do those steps yourself.

## Unreleased
- **Experimental: a dual boot trial (stage 1a), in a variant of the hardware test only.**
  "Install the hardware test with the dual boot trial" (`./mx5-flex diagnose --dual-boot-trial`)
  installs the usual test system plus HeadRush's own MX5 2.7 kernel and system, taken from the
  MX5 2.7 updater you chose and checked by SHA-256. Turned on with footswitches 1 and 3 held,
  the test system hands the MX5 over to that kernel with kexec, and the 2.7 firmware starts
  from memory without being installed. The MX5's start-up program, its settings and its boot
  script are not read or written, and 1 and 2 at power-on gives the update screen as always.
  Any other footswitches, no answer from the controller, a wrong hash or a refused kexec: the
  normal hardware test. A hand-over that was not seen to reach the 2.7 app is never followed by
  another at the next start. Under the trial the 2.7 firmware cannot update the controller:
  its firmware file is covered, the update-mode message is taken out of its controller script,
  and its updater program is covered by one that does nothing. The next hardware test reports
  how the last hand-over went, with times. Installing anything else removes the trial. Flex
  Prime 5.2.0 only. The normal hardware test and the firmware do not carry any of it. Tested
  in an emulator up to the 2.7 firmware's own start-up; not yet on an MX5.
- **Inside: a Flex Prime start no longer reads the whole file table of the MX5's drive every
  time.** On an MX5 whose Flex drive lies in 23,412 pieces that read took 30.7 s at every
  start. After a start in which every check held, the reader's result is now saved together
  with a SHA-256 over every byte it was read from (the partition table, the boot sector, the
  first FAT, every folder) and over the reading script itself. The next start reads the same
  bytes again, compares the two FATs as before, and uses the saved result only when the hash
  is the same: then a full read would give exactly those lines. No check is dropped. Anything
  the original firmware does to its drive in between (a file written or deleted, a repair, a
  pulled plug) changes those bytes, and that one start reads everything again, as before. The
  FAT itself is also read in whole entries instead of single bytes. Measured on Linux with
  the MX5's own BusyBox tools on a drive shaped like that one: 2.8 s before, 2.0 s for a full
  read now (saving included), 0.11 s with the saved map. The hardware test does the full read, and says whether
  the saved map is current and line for line the same (`inside_cache`).
- **A refused start no longer makes the next one less likely.** Below 144 MB of free internal
  storage Flex Prime's app is held back with a message on the screen. Every start, also a
  refused one, writes Flex's own journal first (a new 4 MB file after each start that ended by
  switching off), and that was counted as used: 148 MB became 140, 136, 132. What Flex's own
  files under `system/` already take (up to 48 MB) now counts as free, in the guard, in the
  lines that size the drive and in the hardware test alike. The screen also says "DELETING
  FILES IN USB TRANSFER DOES NOT FREE THIS SPACE." and, when the MX5's own drive has no Flex
  drive in it, "CHOOSE INSIDE WHEN YOU INSTALL TO GIVE FLEX PRIME MORE ROOM."
- **A small Alongside drive is said at install time.** Flex Prime's first start puts 26.5 MB
  of factory content on a new drive; a 48 MB drive then has about 18 MB left, and saving a
  rig can fail. When the hardware test has shown that Alongside would be under 80 MB, the
  storage step gives that as the reason for recommending Inside, and says in one line what to
  do if Alongside is chosen anyway. The smallest drive stays 48 MB.
- **After a Revert the app asks about Flex Prime's drive only when it knows of one** (from
  the install's storage step or the last hardware test), and then says what is there: "Flex
  Prime's 512 MB drive is still inside the MX5's drive, ready for your next install." Keep it,
  or delete it now.
- Wording: "Tested on several MX5s."
  (The firmware's and the hardware test's pins change: three scripts and one line in Flex's
  `create_usb_img`.)
- **Flex Prime's drive can live inside the MX5's own drive ("Inside").** The install has a
  storage step, always shown: with the MX5 on the original firmware in USB Transfer, the app
  finds the MX5's drive, shows how full it is and what Flex Prime would get Alongside (48 to
  256 MB, next to the MX5's drive) or Inside (a hidden file `FLEX/FLEX.IMG` of the size you
  choose, in the drive's empty space), recommends one, backs up the MX5's files first (on by
  default; counts, sizes and checksums are checked; from a read-only mount on macOS and Linux),
  writes the file, removes what the computer's own system added, ejects the drive itself and
  confirms it. On the MX5, at every start, the system reads where the file's pieces lie from
  the drive's FAT and maps them directly (device-mapper), without ever mounting the MX5's drive
  for writing. Before Flex Prime writes anything it refuses unless the drive is marked clean
  (both marks), its two FATs match, the file's chain is complete and covers exactly its size,
  no piece lies outside the file area or belongs to another file, and reading the whole map
  gives the same SHA-256 as reading the file through a read-only mount. If anything fails,
  the MX5's screen says why and Flex Prime uses a drive Alongside. Flex's reset (footswitches
  2+3) reformats only the Flex drive. The hardware test reports the state, read-only.
  On older MX5s the drive's space is only partly reserved on the MX5's internal storage and
  Inside uses real free space there: the sizes offered are then also limited so that 600 MB
  stay free (exact after a hardware test, which now says "fully" or "only partly reserved";
  a cautious estimate without one). A start logs the internal storage's free space and how
  long reading the drive's file table took. If the Flex drive cannot be made usable after the
  map is built, or Flex's drive path points at a map that is gone, the Alongside drive is
  put back before Flex Prime looks for its drive.
  (The firmware's and the hardware test's pins change: new files in both images.)
- **The hardware test asks three read-only questions for a possible dual boot** (nothing is
  built on them yet): whether the kernel could hand over to another system (kexec: it looks,
  it never loads or runs anything), which footswitches the controller says were held at
  power-on (the same ten bytes both HeadRush apps send at every start, sent once, reply
  shown raw and decoded with the times), and how much room the system slot has. The summary
  shows them as "Dual boot check: ..." lines. Only the hardware test's image changes.
- README brought up to date: several MX5s, Mac and Windows, the storage places, the desktop
  app first, all five test suites.
- **Slow USB is named.** When the MX5 in update mode has connected at USB 1.1 speed, the USB
  test says "works, but slow" and an install warns before sending, with the likely cause (the
  cable was plugged in while the MX5 restarted into update mode) and the fix (re-plug after
  the update screen appears), and lets you check again or go on.
- Docs and the app call the Flex Prime version "5.2 (5.2.0)": HeadRush's downloads page lists
  it as "5.2", the file is named 5.2.0.
- CI: a small Linux job runs the test suites on every build, so the tests of the scripts
  that run on the MX5 (hardware test, drive scan, map builder) no longer run on one machine only.
- **The USB test now unlocks before it sends.** The MX5's bootloader (0.4) answers a download
  with "permission denied" until it has had its unlock code, so the USB test failed on a real
  MX5. It now sends the one verified unlock first and the test download after it, the same
  order as an install. For that it asks for the MX5 2.7 updater, which is where the code is
  read from and verified; without a verified code nothing is sent. It still sends no flash,
  no erase and no restart, and writes nothing.
- Hardware test report, "previous Flex starts": a start in which Flex was reset (footswitches
  2+3) no longer reads "app never started". The reset deletes the journal files of the running
  start, so systemd's own start entry for the app is gone; the app's own lines ("Finish App
  Load!" and others) now count as started as well, the end reasons are looked for in the whole
  start, "Requested Factory Reset" is an end reason next to "Requested Power Off", and the
  report and the summary say when the journal was wiped while the start ran (`prev_reset`,
  `prev_journal_wiped`). (This changes the hardware test's pin; the firmware's is unchanged.)

- Hardware test report: **how full the original firmware's USB drive is.** The test reads
  `Evil/usb.img` straight from its FAT, strictly read-only (the file is only ever read with
  `dd`; nothing mounts, checks or writes it) and without a single file or folder name: partition
  table or bare FAT, the FAT type, total / used / free, the number of files and folders, where
  the highest used cluster ends, what a shrink to 512, 1024 or 1536 MiB would have to move, and
  what punching holes could free, whether the drive is marked dirty, whether its two FATs
  match, and whether a file `FLEX/flex.img` is on it (its size and in how many pieces it lies;
  these two fixed names are the only ones compared). If there is no image or no FAT in it, the report says so and
  goes on. The app's summary has one line: "Stock MX5 drive: 412 MB used of 2600 MB". (Part of
  the same change to the hardware test's pin.)

## v7.9 — fixes the hang on the MX5 logo, "Install Hardware Test", and no personal details in logs
- **The az01b board overlay is now in the image.** The MX5 2.7 `/boot` has four files; the
  build copied three and left out `rk3288-az01b.dtbo`. The MX5 boot script applies that overlay
  when `board_name` is `az01b` (the revised main board), and it is what sets `mmc-hs200-1_8v`
  on the internal storage. Without it a revised MX5 can hang at the logo. It is now copied
  byte for byte, with the stock mode and owner, into both images. The build stops with a clear
  message if the MX5 2.7 rootfs has no such file, the boot-layout gate requires it, and a new
  gate compares it with the stock file. The known-good pin for the firmware changes (one more
  entry: 7952), and the check image is pinned as well.
- **"Install Hardware Test"** is a text link on the app's start screen, below the two cards
  Upgrade and Revert (Mac and Windows), and is still `./mx5-flex diagnose` in a terminal. It temporarily replaces the
  MX5's firmware with a test system, and says so before the write. Same safety rules as the
  install: only `rootfs` is written, a word is typed first (TEST), the image is built from your own updaters, gated, and pinned. The
  report now comes back on a tiny FAT disk (`MX5REPORT`, one file `REPORT.TXT`) that a Mac or a
  Windows PC opens by itself, so reading it needs no administrator rights; only if the computer
  does not open it is there one system prompt, for one read, with the reason given first.
  The report has a pass/fail line for each part, the board (`board_name` az01 or az01b, read from the
  eMMC's U-Boot environment as the boot script sees it, and `AZ05<suffix> rev <rev>` as
  HeadRush's own script reports it), how the internal
  storage is running, failed services and kernel errors first. No report within five minutes
  is a result too and leads straight to the original firmware. The flow always ends with
  "Install Flex Prime" (only if every part passed) or "Go back to the original firmware", and
  "Save report to share" writes one file.
- The hardware test's report also shows what an earlier firmware mod may have left behind
  (HeadRush's updater rewrites only the system): the data partition's space and its names one
  level deep (never contents), whether the hybrid folder was bound, and from the U-Boot
  environment the variable names plus the values of the seven boot variables. The summary says
  "env keys: same as the tested unit" or lists the extra and missing names.
  The summary also has a plain line such as "data drive: 3.1 GB, 480 MB free" and a line on
  the space for Flex Prime's first start (see the next entry).
- **Flex Prime now starts on an MX5 with little free internal storage.** The original firmware
  (2.1 and later) keeps its own USB drive in a 2600 MiB file that is fully allocated, which
  leaves about 280 MiB free on the 3.1 GB data partition. Flex's own script wanted 500 MiB on
  top of its USB drive, the firmware's guard therefore asked for 756 MiB, and on such a unit
  the app was never started: the MX5 sat on its logo and said nothing. Now the firmware makes
  Flex's USB drive `min(256, max(48, free - 128))` MiB: a smaller drive rather than none. Only
  when fewer than 96 MiB would be left (under 144 MiB free) is the app held back, and then the
  MX5 says so on its screen ("Not enough free internal storage for Flex Prime: N MB free,
  needs 144 MB. Run the hardware test, or go back to firmware 2.7."). The original firmware's
  USB drive file is never changed: firmware 2.7 needs it after a Revert. The 48 MiB minimum
  holds what Flex puts on a new USB drive (about 26 MiB of presets, impulse responses and the
  practice track) with room to spare. The journal's cap goes from 32 to 16 MiB, for the live
  journal and for the kept one alike, with small files and no 15% keep-free rule, so that both
  fit into those 96 MiB. (This changes both pins.)
  The hardware test reports the original USB drive file's size against what it occupies,
  Flex's own USB drive, what is free and what is kept for root, and the guard's verdict for a
  first start; each previous start shows what the guard did (`prev_guard`,
  `prev_guard_free_mib`). The app's summary has one line: "Space for Flex Prime: OK (USB drive
  152 MB, smaller than the usual 256 MB: only 280 MB free on the internal storage)" or "Too
  little free space: 112 MB (needs 144 MB)" with a short explanation.
- **A Mac now recognises the hardware test's report disk.** A real Mac reports none of the
  "removable" flags for it, so the app waited five minutes and said no report came back,
  although Finder had mounted `MX5REPORT`. Read-only media now counts as removable on a Mac
  (as on Windows and Linux), and on every system a new 1 MiB disk whose volume is labelled
  `MX5REPORT` is the report disk whatever its flags. The log lists each new disk's flags
  (external, usb, removable, read-only, labels; no names or serials) and the rule that accepted
  or rejected it. If a disk that looks like the report disk appeared and was still not taken,
  the app no longer blames the MX5's start-up: it says the report disk was seen but not
  recognised, and to copy `REPORT.TXT` from the `MX5REPORT` drive.
- **Flex Prime's journal no longer drops the app's start-up lines.** journald's rate limit
  suppressed tens of thousands of lines from the app. The firmware's journald settings now have
  no rate limit and sync every 5 seconds; the size cap stays. (This changes the firmware's pin.)
- Hardware test report, "previous Flex starts": a "key lines" part for each start, taken from
  the whole start (versions, DFU, "Finish App Load", requests to reboot or power off, failures);
  the repeated Qt line "QCoreApplication::postEvent: Unexpected null receiver" is left out; and
  the summary is taken from the whole start too, with how it ended in the app's own words, for
  example "app started, finished loading, ended with: Requested reboot to loader".
- Hardware test report: the board revision leads with what the MX5's info screen shows,
  "BRev. B" (`inmusic,az01-pcb-rev`), followed by what HeadRush's stock script reads
  (`inmusic,az05-pcb-rev`).
- The hardware test's USB names are its own: macOS's "Allow accessory to connect?" shows
  "HeadRush MX5 hardware test report", and its two disks are "MX5 internal RO" and
  "MX5 test report". The backup image keeps its names.
- **Builds no longer fail on a computer set to another language** (issue #2: Portuguese). Every
  system tool whose output is read (e2fsprogs, diskutil, lsblk, ioreg) runs with
  `LC_ALL=C LANG=C`.
- **The journal of the earlier Flex Prime starts is kept for the hardware test.** Flex Prime
  keeps a journal on the data partition, in its `/var` overlay, and the step that wipes the
  overlays when another image starts (`az01-hybrid-overlay-fresh`) used to delete it just before
  the hardware test could read it. It now moves the journal folder to `system/prev-journal`
  first (a rename, replacing an older one, kept within the journal's own size cap), and wipes
  the rest as before. The hardware test's own journal is not kept. The test reads it read-only
  and its report has a section "previous Flex starts": the list of starts and, for the last
  three, the app's and the USB guard's lines, the data bind's and the freshener's lines, failed
  units, kernel warnings and errors, and whether the app was started at all. The summary has
  one line, such as "previous Flex starts: 3 found, app never started: usb guard refused
  (612 MiB free)". This changes both images, so both known-good pins change.
- Windows: the report is read from the mounted `MX5REPORT` volume even when Windows lists no
  partition for the report disk (the volume is also asked for directly by its label), so the
  administrator prompt is no longer needed there. The log says what Windows reported for the
  report disk: counts, labels and yes/no, never a path or an ID.
- The list of U-Boot variable names of the tested unit is complete (42 names; the two
  `fastboot.partition-type:*` names are optional), and names with `.` or `:` are kept.
- The saved report holds the MX5's report once (the copy inside the run's log is left out).
- The start screen's footer reads "Nothing on your MX5 changes until you confirm."
- Tests: scratch folders (`hr tools *`, `hr7z-*`, `hrd-*`, `hrsys-*`, `hrux-*`, `hrw-*`,
  `hrwin-*`) are removed when a test run ends.
- **Logs and everything shown on screen no longer name you.** One sanitizer
  (`hrpatch/sanitize.py`) replaces the home folder with `~` or `%USERPROFILE%` and masks the
  instance part of Windows device IDs and other devices' serial numbers on macOS and Linux.
  VID and PID stay. The MX5's serial and the unlock code are masked as before.
- **The install starts with a required first step** in place of the firmware 2.7 question: run
  HeadRush's own MX5 2.7 Firmware Updater first, then answer whether it finished and the MX5
  started normally. Nothing asks you to look up a version number on the MX5.
- New tests: `tests/test_privacy.py`, `tests/test_check.py`.

## v7.8.2 — folders with spaces, and a firmware 2.7 check
- **Folders with a space in their name no longer break the build.** Every local file named in
  a `debugfs` command is now quoted (`slim.dq`, 15 places). Before, if the toolkit was unzipped
  into a folder with a space, or the build or temp folder had one, boot files went missing from
  the image and the build stopped safely at `assert_hybrid_boot_layout`. Nothing was sent to the
  MX5 in that case. New `tests/test_spaces.py` builds and checks in folders with spaces.
- **The install now asks you to confirm your MX5 is on firmware 2.7 first.** The tool
  can't read the firmware version itself. If you answer
  "no" it stops with "Update it with HeadRush's MX5 2.7 updater first". The bootloader check
  is unchanged. README "What you need" says the same (`test_app_requires_firmware_27`).
- Desktop app (not released): it has its own wording where the terminal tool names a command
  ("To install Flex Prime again, choose Upgrade."), and its intros say what it accepts (the
  Mac .zip or .app, or the Windows version). The terminal tool's wording is unchanged.
- For Windows: debugfs scripts are passed as a script file instead of through `/dev/stdin`
  (same output on macOS and Linux), and on Windows the gate reads the image's files through
  debugfs alone, without copying its tree to the computer's disk.
- For Windows: files written into the image keep Unix line ends, and a 7-Zip that cannot
  start is treated like one that found nothing. On macOS and Linux both give the same bytes
  and the same answers as before.
- Desktop app (not released): **a part that is there but cannot be loaded or run is reported
  with the system's own reason**, not as "missing". On Windows the bundled `libusb-1.0.dll` came
  out of the tools build without the "execute" right, Windows refused to load it, and the app
  said "missing some of its parts: fastboot". Now: "the USB connection (libusb) couldn't be
  loaded: <file>: <what the system said>", and for a tool "debugfs is here but can't be run
  (<file>): <reason>". `build-tools.sh` makes every shipped program and library readable and
  executable. New command `check-tools` loads libusb (and starts it), runs each e2fsprogs tool
  and the bundled 7-Zip, and prints each failure with its reason; CI runs it right after the
  tools build and, on Windows, again on the copy the installer puts on the disk. The terminal
  tool's messages for missing tools are unchanged.
- Desktop app (not released): **the app uses only its own libusb**, loaded by its full path
  from the app's tools folder, the same rule as for 7-Zip; a copy elsewhere on the computer is
  never used, and `HRPATCH_LIBUSB` is ignored there. The tools check at the start of every flow
  now also starts libusb (`libusb_init` / `libusb_exit`, no device is touched), so a USB layer
  that cannot start stops at step 1 with libusb's own error, not after the build. The terminal
  tool finds libusb as before.
- Desktop app (not released): **a failed USB transfer before the write says so, and is retried.**
  First test on an old Windows PC: every small command worked, then sending the firmware failed
  with libusb error -9 (`LIBUSB_ERROR_PIPE`) and the app said the MX5 "may have been changed",
  although `flash:rootfs` had never been sent. (HeadRush's own updater fails on the same PC.) Now:
  - The data goes only to the MX5's memory until `flash:<part>` is sent. A failure before that
    is retried as a WHOLE download, up to 3 times (clear the halt, reset, or finish the abandoned
    download with zeros; a partly sent download is never continued). `flash:<part>` is sent once
    and never retried. The allow-list, the hash pins and the pre-write check are unchanged.
  - If `flash:<part>` was never sent the app says "Nothing was written to your MX5. It will start
    as before." and what to try; on Windows it names the USB 3.0 problem of some older computers
    and a USB 2.0 hub. "May have been changed" is kept for a failure after `flash:<part>`.
  - Stop and Quit are locked from the moment `flash:<part>` is sent, not while the firmware is
    still being sent (libusb route; with Google's fastboot program the lock begins as before).
  - The log says where it failed ("download failed in data chunk 1 of 448 (0 of 469762048 bytes
    sent): USB write failed (libusb error -9, LIBUSB_ERROR_PIPE)"), the libusb version, USB speed,
    the interface and both endpoints with their packet size, and libusb's own debug output for
    the flash step. Never the serial number or the unlock code.
  - No change to how a transfer that works is made: the same commands, the same 1 MiB pieces
    (HeadRush's own Windows updater also sends 1 MiB per transfer, with libusb 1.0.24).
- Desktop app (not released): **a hang after a finished Revert on a Mac is fixed.** The MX5 was
  written and had restarted, but the app stayed on "Don't unplug" until it was force-quit:
  `libusb_exit` had deadlocked inside libusb against its own hotplug thread, because the MX5
  was detaching at that moment. Every fastboot command used to make and destroy its own libusb
  context. Now there is ONE context per engine process, made when first needed (the tools check
  at step 1 starts it) and never shut down by a flow; and the libusb calls that can block with
  no timeout of their own (close, release_interface, reset_device, clear_halt, exit) run on a
  side thread with a deadline. One that does not come back is noted in the log and left
  behind; the flow goes on.
- **The restart after a written image no longer waits 10 minutes for an answer.** An MX5 that
  restarts at once may never confirm the `reboot` command; the tool then sat on "Don't unplug"
  although the MX5 had already restarted. Now `reboot` waits 15 seconds; with no answer, a
  device that is gone from update mode counts as restarted and the install ends normally, and
  only one that is still there gets "written, but the MX5 didn't confirm its restart". Once the
  image is written the screen says "Written. Restarting your MX5 ...", not "don't unplug".
- Desktop app (not released): libusb's debug level is set with the fixed-argument
  `libusb_set_debug`, not the variadic `libusb_set_option` (unreliable from Python on Apple
  silicon), and the log says which call was made. A reused firmware's SHA-256 is taken before
  and after its content check, and that value is what the pre-write check compares against.
- Desktop app (not released): **a USB test that needs no build** ("Run the USB test" on the start
  screen, `hrpatch usb-test --json`). It reads the same values from the MX5 as an install, then
  only sends 448 MiB of made-up data into the MX5's memory (as much as the real firmware, same
  pieces, same retries) and reports the speed or the error. The allow-list gained exactly one
  shape for it, `usb-test-download <bytes>`, which can only put `getvar:` and `download:` on the
  wire: no unlock, no `flash:`, no `erase:`, no reboot. libusb route only.
- Desktop app (not released): **a finished firmware is reused if it is identical to the known-good
  one**, also after an app update. Before, any change to the code meant a new build and check
  (50 minutes on an old PC). Now a finished image in the build folder is checked (size,
  `e2fsck -fn`, ext4 features, every path with its type, mode, owner and content hash, and the
  hardlink structure) against values pinned in `hrpatch/knowngood.py`; on an exact match the app
  offers "Use it" and skips build and gate. Anything else builds and checks as before. CI fails
  unless all three platforms build exactly the pinned firmware. The check took 6 seconds on the
  full image on Linux (the gate: many minutes).
- Desktop app (not released): the Windows installer no longer asks you to accept the GPL (using
  the software needs no acceptance); LICENSE is still installed with the app. On Windows the
  hints while waiting for the MX5 say "a USB port on the back of the computer, not a hub".
- **Temp folders are removed again.** Each build and each check unpacked several hundred MB
  into the system temp folder and left it there (`hrs1gate-*`, `hrstock-*`, `hrstage1-*`,
  `hrmatch-*`, `hrbackup-*` and others), so a few runs could fill the disk. Every folder the
  toolkit makes for itself is now removed when the step ends: on success, on an error and on
  Stop (`hrpatch/tmpdirs.py`, `owned_work`). A folder you pass with `work=` is still yours.
  `inspect` and `unpack` no longer leave their extraction behind either. Folders left by
  earlier versions are not touched: delete those names from your temp folder once by hand.
- Desktop app (not released): all temp work is inside the app's build folder (`build/tmp`),
  cleared at the start of every run, and removed at the end (also by the window when Stop
  ended the build). The unpacked updaters (`build/work`) and the stock image are removed at
  the end as well, and only the newest cached base image is kept. What stays is the finished
  firmware, one cached base image and the logs. The free-space message says where and how
  much: "there isn't enough free space on this Mac's drive / on drive C: ... 3641 MB free,
  about 6144 MB needed", then how much to free.
- Desktop app: headrushfx.com/downloads is a link on the start screen and in both intros,
  which name exactly what to download ("Flex Prime 5.2.0 Firmware Updater" and "MX5 2.7
  Firmware Updater", Mac or Windows). "Adding your own sounds" at the end is a link to that
  README section on GitHub. Links open in your browser; the window can open those two pages
  and nothing else, and the app still downloads nothing.
- For Windows: paths INSIDE the firmware image now always follow Linux rules
  (`hrpatch/ipath.py`), on every platform. Before, they went through `os.path`, and on
  Windows that treats a backslash as a separator, so systemd's unit name
  `media-az01\x2dinternal.mount` was cut to `x2dinternal.mount` (45 places in `hybrid`,
  `neutralize`, `stage0`, `stage1`, `build`, `backup`). macOS and Linux builds are unchanged.
  Two tests keep it that way on every platform: the builders, the gates and a whole build are
  run again under Windows path rules, and a scan refuses any new `os.path` name call in the
  engine that is not listed as a path on this computer.
- Desktop app: it only ever runs the 7-Zip it ships. With no bundled 7-Zip it says so instead
  of using one that happens to be installed.
- CI: an installer is offered for download only after all three platforms built the same
  file tree. Installers from a run where that comparison failed, or did not happen, are
  deleted.
- The firmware and everything that writes to the MX5 are unchanged from v7.8: a build in a
  folder with spaces gives the same file tree as the v7.8 image (7951 entries).

## v7.8.1 — wording and README
- While flashing there is now one line, "Installing ... 0:45 (usually takes about a
  minute)". The odd "This is normal. Keep the MX5 plugged in." line is gone.
- README: the full warning is back, and the sections are in a more useful order.
- The firmware and everything that writes to the MX5 are unchanged from v7.8.

## v7.8 — a trustworthy backup and clearer flashing

Built on v7.7, which was **confirmed on the real MX5** (2026-12-20): a backup was
made over USB Transfer, the firmware installed, and a restore put the originals
back — all on the device. The firmware contents, flash gate, hash pins, fastboot
allow-list, unlock-code handling and the final pre-write SHA-256 check are
**unchanged** from v7.7, so what gets written to the device is the same proven image.

**Changed in v7.8, verified in software only (not re-run on hardware):**

- **An incomplete backup can no longer report success.** `plan_copy` now walks the
  drive with an `onerror` hook, so an unreadable folder or file is a **named failure**
  instead of being silently skipped. (Before, making Rigs unreadable copied 1382 of
  1761 files and still said "done".) The final backup name is given only when the whole
  scan **and** every file succeeds; otherwise the failures are named, the half-finished
  folder is removed, and you can retry (which rescans the drive) or skip
  (`test_sounds_backup_unreadable_folder_retry`).
- **It stops after the backup so you don't miss the eject step.** After every backup
  attempt that found a drive — saved, failed or skipped — the tool now waits: it asks
  you to eject the HeadRush drive (detected by the mount point going away), then to tap
  **Sync** on the MX5 and type "synced" before it goes on. A bare Enter re-asks; Ctrl-C
  stops cleanly (`test_sounds_backup_eject_and_sync`).
- **"Tap Sync" wording everywhere,** replacing "close USB Transfer on the MX5", in the
  by-hand steps, the restore ending and the README's "Putting your backup back".
- **Progress while verifying the copy:** "Checking the copy ... 412 of 1761".
- **A wrong or damaged second updater is explained,** via the same `_problem_line`
  used for the first file, instead of the misleading "That's the  installer again."
  (`test_app_second_file_problem_message`).
- **Clearer flashing lines.** The verb and timer ("Installing (usually about a minute)
  ... 0:45", or "Restoring ...") now sit **above** "This is normal. Keep the MX5
  plugged in." and update in place, collapsing to "Installing ... done (1:01)" on
  finish; "Sending ... done" and "Writing ... done" are kept
  (`test_app_flash_lines_pty`).
- **The Ctrl-C handler is write-safe.** The SIGINT handler now only sets a flag; the
  "please wait" reminder is printed from the main loop, so a print can never raise
  mid-handler and wrongly report "not changed" during a write. `_on_unexpected` never
  says "not changed" once flashing has started
  (`test_app_unexpected_after_flash`).
- **The suite passes on a Mac.** `test_app_flash_sigint_pty` kept a terminal reader
  going between Ctrl-Cs (on macOS a second Ctrl-C discards unread output, which made
  the test — not the feature — fail). Zero-skip suite grows to **71**.
- **Docs:** the README no longer says "the two use different formats"; it explains that
  old MX5 rigs and presets stay hidden in Flex Prime because it keeps its files in a
  separate place, and come back on restore; the backup step mentions ejecting the drive
  and tapping Sync.

## v7.7 — safer flashing, a real backup, a finished look

Built on v7.6, which was **confirmed on the real MX5** (2026-12-20): installed with
`./mx5-flex` in a single flash, the unit boots into Flex Prime, and its rigs, drums
and the practice song work. The firmware changes, flash gate, hash pins, fastboot
allow-list, unlock-code handling and the final pre-write SHA-256 check are unchanged.

**Proven on the real MX5 (carried over from v7.6):** the live 448 MiB image builds,
passes the gate, installs in one flash, and runs. v7.7 does not change what gets
written to the device, so the on-device result stands.

**Changed in v7.7, verified in software only (not re-run on hardware):**

- **A Ctrl-C can no longer interrupt the write.** The `fastboot flash` step runs in
  its own session (`start_new_session`), and a SIGINT handler now covers the whole
  flash, so repeated Ctrl-C only prints "please wait" and the write runs to
  completion. Tested with a **real pty**: two Ctrl-Cs during a slow fake write, and
  the fake fastboot still finishes and the reboot is sent (`test_app_flash_sigint_pty`).
- **Honest wording after a failed flash.** Once `flash` has been sent, a failure or
  timeout never says "unchanged" — it says the firmware may be incomplete and to run
  it again while the MX5 stays in update mode. "Unchanged" is said only when the
  failure came **before** `flash` was sent (`test_app_flash_wording_flash_sent`).
- **Restore now checks the tools like install does** (previously it could wait forever
  with no fastboot), and the Ctrl-C-at-the-reuse-prompt bug that could delete a finished
  image and rebuild it is fixed (`test_app_restore_checks_tools`,
  `test_app_build_or_reuse_abort_keeps_image`).
- **Tool install runs under bash** (the setup script uses `set -o pipefail`, which
  fails under dash) and no longer draws a timer over a sudo password prompt
  (`test_app_ensure_tools_runs_bash`).
- **A real, read-only backup.** The backup step now copies your rigs, presets and
  other files off the MX5 for you — recognising the HeadRush drive by name **and** its
  Rigs/Blocks/Setlists folders, checking free space, copying to a temporary folder and
  renaming it only after every file's contents are verified, never overwriting an
  existing backup, and naming any file that fails. It only ever **reads** the MX5
  drive. No drive (or WSL) falls back to by-hand steps. New module
  `hrpatch/sounds_backup.py`; tests cover success-and-read-only, an existing folder, low
  space, a failed copy, and the manual fallback.
- **Diagnose:** waits up to **five minutes** for the report (the probe can poll for a
  late device for ~3 minutes), says "the check didn't finish" instead of four false
  "not found" lines when it reads a placeholder, and **builds the install image before**
  asking you to re-enter update mode (`test_app_diagnose_timed_out`,
  `test_app_diagnose_build_before_update_mode`).
- **Updaters accepted in either order,** recognised by content, with "Checking the
  file ..." shown while it reads (Flex takes a few silent seconds)
  (`test_app_get_both_installers_either_order`).
- **Finished look across install, restore and diagnose:** the ASCII banner, a short
  intro, bold step headings, and green for OK/done/found, red for errors — with the
  words still carrying the meaning when there's no colour, and **no** styling in logs,
  when piped, or when `NO_COLOR` is set. Flashing shows "Installing (usually about a
  minute) ..." and "This is normal. Keep the MX5 plugged in.", and after two minutes
  "Taking longer than usual, but still working. Don't unplug." Fixed a status-line bug
  that printed "found." far to the right, and the "more than one device" message now
  prints once per state instead of every two seconds (`test_app_flash_normal_lines`,
  `test_ui_status_clear`, `test_app_wait_for_mx5_multi_once`).
- **Logo + notice are mandatory, not optional.** `build-stage1` and the wizard always
  include them, and `verify-stage1` and `flash-rootfs` now **refuse** a Stage 1 image
  without them, whatever the sidecar says (`test_require_logo_and_notice_refuses`).
  Note: swapping the rootfs logo does not force the picture on an MX5 that already has
  Flex files — Flex copies it to the drive only on its first start — so the README and
  comments now explain how to change it by hand (replace `LockScreenLogo.png` on the
  HeadRush drive; ours is a 500 × 288 PNG).
- **Docs:** README install + backup steps updated, with "your old MX5 rigs don't show
  in Flex Prime but come back when you restore" and a "Putting your backup back"
  section; `docs/GATES.md` now records the 448 MiB image as confirmed on the device.
- **Tests:** zero-skip suite grows to 66, adding coverage for every change above. The
  `LICENSE` file is left out of the release zip (the repo carries the official GPL-3.0;
  our copy differed slightly).

## v7.6 — the usability release
- **One command: `./mx5-flex`.** A plain-language front-end anyone can use —
  `./mx5-flex` to install, `./mx5-flex restore` to go back to stock, `./mx5-flex
  diagnose` to check the hardware first. A four-answer install flow (two installers,
  back-up done/skip, FLASH) with a single flash, plain screens, live elapsed timers,
  and friendly errors. The low-level `python3 -m hrpatch …` commands still work
  unchanged underneath. New modules `hrpatch/app.py` and `hrpatch/diagnose.py`.
- **Installers identified by their contents, never their filename.** The tool reads
  each updater, names it ("Flex Prime 5.2.0 - OK"), and catches a swapped pair, the
  same file twice, the wrong product, the wrong version, or a damaged download — and
  re-asks. Everyone is steered to the **Mac `.zip`** of both updaters (it only reads
  them, so the Mac version works on any computer). The **Windows** updaters work too
  (identical firmware) but need **7-Zip**; `Win.exe` and `Win.exe.zip` are both
  accepted, and a Windows updater with no 7-Zip is detected up front with a clear
  message instead of a cryptic failure.
- **Safe prompts.** Typed-ahead is flushed before each prompt on a terminal (never on
  a pipe), a bare Enter never confirms or quits, and the install still requires you to
  type **FLASH**. Device polling explains the macOS "same serial twice" USB glitch
  (keep waiting) and "two different devices" (connect only the MX5), and never prints a
  serial. A Ctrl-C during the actual write is ignored so the flash can't be interrupted
  mid-way; any other stop prints the exact resume command.
- **No tracebacks on screen.** Errors are one plain sentence plus whether the MX5 was
  written and what to do next; the full detail (including raw fastboot output) goes to a
  log file whose path is printed, with the unlock code and device serial masked.
- **Branding, always on.** The lock-screen logo is swapped for the new MX5-FLEX logo,
  and the on-device release notes get an "unofficial firmware" notice prepended (the
  HeadRush text underneath is unchanged). Both are enumerated Stage 1 changes the flash
  gate rebuilds and proves, so a cached image without them is never reused. New tests
  `test_release_notes_notice`, `test_identify_installer_cases`,
  `test_windows_updater_detection`, and the `test_app_*` front-end suite (install and
  restore flash exactly once against a fake fastboot; diagnose report pass/fail/
  unreadable; prompts; device cases; masked logs). Suite is zero-skip.
- **Licence is now GPL-3.0.** README rewritten for ordinary users, with an "Adding your
  own sounds" guide. `push-to-github.sh` removed.

## v7.5
- **The fastboot unlock code is no longer stored in this repo.** Only its SHA-256 is
  pinned. At flash time the code is read from your own MX5 installer (the one you pass
  with `--stock`), verified against the pin, and masked in all output. The fastboot
  allow-list refuses every `oem` command until a verified code is loaded, and the load
  runs before the FLASH prompt on every flash path, so a missing/ambiguous/mismatched
  code is refused before anything reaches the device. Flashing now requires `--stock`.
  New test `test_oem_unlock_from_installer` (found / missing / ambiguous / wrong-hash /
  masked / oem-refused-when-unloaded); `PORTABILITY.md` rewritten.
- **The code is in the installer** — in the updater executable (macOS `Firmware Updater`
  Mach-O; Windows `FirmwareUpdater.exe` inside the SFX `.exe`, confirmed). It is **not**
  in `lolgab/mods-for-legacy-headrush`.
- **Wizard safety.** "Did the diagnostic pass?" now defaults to No (Enter no longer
  means pass). The diagnostic and raw-backup steps list disks before, wait for you, then
  show only the **new** disk(s). First-boot/diagnostic text now says to let the unit
  restart on its own (the tool already reboots) and power-cycle only if it doesn't.
- **Docs.** `SLIM.md` corrected — the finished hybrid does **not** keep
  `metadata_csum_seed` (it is stripped). README known-limits add long sessions, USB audio
  and Bluetooth as untested, and clarify that drums/a practice song did play on the tested
  unit via USB Transfer (300 MiB image); only the 448 MiB built-in copies are unconfirmed.
  `BACKUP.md` wording neutralised. `.gitignore` also ignores `*.img.json` sidecars.

## v7.4 — public release candidate
- **Wizard accepts real-world paths.** Installer and folder prompts now take a file
  dragged into Terminal (backslash-escaped spaces), quoted paths and `~` paths, and
  re-ask on a bad path instead of exiting. New test: `test_wizard_path_parsing`.
- **Wizard revert is checked.** After the optional raw backup, the wizard prompts you
  back into update mode, flashes stock, checks the return code and stops on failure.
- **Clear diagnostic pass/fail.** After the diagnostic flash the wizard explains that
  the Flex screen is deliberately held and gives the exact pass signs (read-only USB
  disks appear; the probe shows `/dev/mali0`, `/dev/fb0`, the HG04 sound card and the
  "HG04 Control Surface MIDI 1" port — the `card=yes seq=yes` line), allows a few
  minutes for the 120 s probe wait, and tells macOS users to click Ignore/Eject,
  never Initialize.
- **Custom logo.** The `--logo-png` flag is removed (the flash gate could not account
  for an arbitrary runtime PNG). To use your own art, replace
  `hrpatch/assets/mx5-flex-logo.png` and build with `--logo`; that goes through the
  gate unchanged.
- **Docs refreshed for the current state.** Rewrote `GATES.md` as a short description
  of the live safety checks; rewrote `SLIM.md` for the 448 MiB build (only test/dev
  and man/doc trimmed — drum kit, Practice Tool, Guitar Organ data and CJK font are
  kept); removed the stale `INSTALL.md`; corrected the in-app-update note (the updater
  is stubbed to a no-op, it does not install a HeadRush image); removed the claim that
  a full raw backup can be written back (it cannot — it is forensic insurance); the
  read-only imaging mode is now described as run on the one tested unit.
- **Repo hygiene.** `push-to-github.sh` description updated; `.gitignore` adds `*.m4a`
  and makes built images, `stock-rootfs.img`, caches, receipts and raw backups
  un-committable. Keeps pushing to a **private** repo by default.
- **Not claimed:** that the 448 MiB image boots on hardware. The hybrid boots and
  runs on the tested unit from the earlier build; the 448 MiB image is the next thing
  to confirm on the device.
- Image contents, the flash gate and the permitted fastboot commands are **unchanged**
  from v7.3. All tests pass with zero skips.

## Earlier history (summary)
- **v7.3** — final 448 MiB build: restored the drum kit, Practice Tool song, Guitar
  Organ data and CJK font that the earlier 300 MiB trim had dropped; added the guided
  wizard, backup/revert to stock 2.7, one-step `setup.sh` + `preflight`, macOS+Linux
  (WSL2 documented), the ASCII banner and the opt-in boot logo. Renamed public-facing
  to **mx5-flex**.
- **v7.0–v7.2** — Stage 1 slim-Flex hybrid builder (diagnostic + live images), the
  USB free-space start gate, 256 MiB `usb.img` cap, the read-only diagnostic first
  boot, and the `verify-stage1` local receipt + faster ext4 walk. **The hybrid first
  booted and ran on the MX5 during this series (2026-12-20).**
- **v3–v6** — in-place `debugfs`/`resize2fs` trim (preserves hardlinks, xattrs,
  features, inode size); the read-only eMMC backup gadget and `verify-image`; the
  fastboot allow-list and the hardened, return-code-aware `flash-rootfs`; controller-
  flash and data-mkfs neutralisation; Stage 0 boot-test images.
- **v1–v2** — installer unpack/repack, FDT handling, SHA-verified carve of both
  official installers.
