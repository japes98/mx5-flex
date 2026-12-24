"""
MX5-flex — the plain-language front-end (install / restore / diagnose).

This is the ONE-COMMAND experience for ordinary people (`./mx5-flex`). It wraps the
existing engine (build + gate + flash) without weakening any of it: every safety check,
hash pin, the fastboot allow-list, the unlock-code handling and the final pre-write
SHA-256 check live unchanged in build.py / recon.py / stage1.py and are called here. This
module only owns the SCREEN: plain words, live timers, safe prompts, friendly errors.

Nothing here is flashed, pushed or published automatically; the user types FLASH.
`python3 -m hrpatch …` low-level commands keep working; this is an additional surface.
"""
from __future__ import annotations
import os, sys, time, threading, traceback, shutil, tempfile, re
from . import tmpdirs

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")       # SGR colour/style escapes (stripped from logs)

NAME = "MX5-flex"
FIRMWARE = "MX5-flex firmware"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# We read the HeadRush updaters; we never run them. So the Mac .zip updater works on ANY computer,
# and it's the one we've tested. We steer everyone to it and only warn (never block) on a .exe.

# ASCII wordmark, art only (no tagline). Plain 7-bit ASCII within 80 columns so it renders in any
# terminal. Shown at the top of install / restore / diagnose so all three look finished.
BANNER = r"""
    __  ____  __ ______      ________    _______  __
   /  |/  / |/ // ____/     / ____/ /   / ____/ |/ /
  / /|_/ /|   //___ \______/ /_  / /   / __/  |   /
 / /  / //   |____/ /_____/ __/ / /___/ /___ /   |
/_/  /_//_/|_/_____/     /_/   /_____/_____//_/|_|
"""

INSTALL_INTRO = """Run Flex Prime 5.2 (5.2.0) on your HeadRush MX5, including NAM.

This tool builds the firmware from HeadRush's own updaters, then
installs it on your MX5 over USB. It takes about 10 minutes.

You'll need:
  - your MX5, its power supply and a USB cable
  - the Flex Prime 5.2 updater (Mac .zip). HeadRush's page calls it "5.2";
    the file says 5.2.0
  - the MX5 2.7 updater (Mac .zip)
Get both from headrushfx.com/downloads. Use the Mac versions on any computer.

The goal is to be as safe as possible: only the MX5's system is replaced.
Your rigs, your settings and the MX5's own drive are left as they are, so
going back to the original firmware always works.

Nothing on your MX5 changes until you type FLASH.
You can go back to the original firmware any time.

Unofficial, and at your own risk. Tested on several MX5s."""

RESTORE_INTRO = """This puts the original MX5 2.7 firmware back on your MX5.
It takes about 5 minutes.

You'll need:
  - your MX5, its power supply and a USB cable
  - the MX5 2.7 updater (Mac .zip), from headrushfx.com/downloads

Nothing on your MX5 changes until you type FLASH."""

# The desktop app's own intros and wording. The app bundles 7-Zip and takes a dropped or chosen
# file or folder, so it says what it accepts; and it never names a terminal command. Every place
# that differs goes through ui.t(terminal wording, app wording) — the terminal text is unchanged.
APP_INSTALL_INTRO = """Run Flex Prime 5.2 (5.2.0) on your HeadRush MX5, including NAM.

This app builds the firmware from HeadRush's own updaters, then
installs it on your MX5 over USB. It takes about 10 minutes.

You'll need:
  - your MX5, its power supply and a USB cable
  - "Flex Prime 5.2 Firmware Updater" (Mac or Windows). HeadRush's page
    calls it "5.2"; the file says 5.2.0
  - "MX5 2.7 Firmware Updater" (Mac or Windows)
Download both from headrushfx.com/downloads. For each one, the Mac .zip
or .app, or the Windows version, works on any computer.

The goal is to be as safe as possible: only the MX5's system is replaced.
Your rigs, your settings and the MX5's own drive are left as they are, so
going back to the original firmware always works.

Nothing on your MX5 changes until you type FLASH.
You can go back to the original firmware any time.

Unofficial, and at your own risk. Tested on several MX5s."""

APP_RESTORE_INTRO = """This puts the original MX5 2.7 firmware back on your MX5.
It takes about 5 minutes.

You'll need:
  - your MX5, its power supply and a USB cable
  - "MX5 2.7 Firmware Updater" (Mac or Windows), from headrushfx.com/downloads:
    the Mac .zip or .app, or the Windows version

Nothing on your MX5 changes until you type FLASH."""

# The ONLY web pages the app can open, each shown as a clickable link (ui.link) that opens in the
# user's browser. HeadRush's downloads PAGE, never a file: the app downloads nothing, ever. The
# window's permission list (desktop/src-tauri/capabilities/default.json) allows exactly these.
LINKS = {
    "headrushfx.com/downloads": "https://www.headrushfx.com/downloads",
    "Adding your own sounds": "https://github.com/japes98/mx5-flex#adding-your-own-sounds",
}

APP_FLOW_BUTTON = {"install": "Upgrade", "restore": "Revert",      # the start-screen buttons
                   "diagnose": "Install Hardware Test"}


def _again(ui, flow, terminal):
    """How to start this flow again: the terminal command, or the app's start-screen button."""
    return ui.t(terminal, f"choose {APP_FLOW_BUTTON.get(flow, 'Upgrade')} again")


# measured requirement for a build, incl. temp files (base + mode + reference + xz),
# with headroom. The live rootfs is 448 MiB; the gate rebuilds a second copy; slim/
# neutralise keep working copies. 6 GiB is comfortably above what a full run touches.
BUILD_FREE_BYTES_REQUIRED = 6 * 1024 * 1024 * 1024


class AppAbort(Exception):
    """User aborted (Ctrl-C / EOF / typed something other than the required word)."""


class AppError(Exception):
    """A handled error: carries one plain sentence, whether the MX5 was written, and
    what to do next. Never shows a traceback (unless --debug)."""
    def __init__(self, message, *, device_written=False, next_steps=""):
        super().__init__(message)
        self.message = message
        self.device_written = device_written
        self.next_steps = next_steps


# --------------------------------------------------------------------------- logging
class Logger:
    """Writes full detail (incl. raw fastboot output and any traceback) to a log file,
    with the unlock code and the device serial masked, and with everything personal removed by
    the one sanitizer (hrpatch/sanitize.py: the home folder, other USB devices' serials). The
    screen stays clean; on an error we print the log's path so a human can dig in.

    `scrub` is that whole treatment for one piece of text. The screen uses it too (UI.say and the
    app's JSON events), so what is shown is exactly as safe to copy as what is saved.

    Serials are masked by EXACT match: callers register each serial the moment the device
    is seen (register_secret), so every later log line that contains it is scrubbed. We
    don't guess serials from arbitrary tokens — that would over-mask ordinary words."""
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._fh = open(path, "a", encoding="utf-8")
        self._secrets = set()

    def register_secret(self, value):
        """Register a serial (or other sensitive token) to scrub from every future line."""
        v = (value or "").strip()
        if len(v) >= 4:
            self._secrets.add(v)

    def scrub(self, text):
        """`text` as it may be shown or saved: unlock code and MX5 serial masked exactly as
        before, then the home folder and other devices' serials removed (the sanitizer)."""
        from . import recon as R, sanitize
        s = R._mask_unlock(str(text))
        for sec in self._secrets:
            if sec:
                s = s.replace(sec, "<serial>")
        return sanitize.sanitize(s)

    def _mask(self, text):
        return self.scrub(_ANSI_RE.sub("", str(text)))   # logs are plain: never record colour escapes

    def write(self, text):
        try:
            self._fh.write(self._mask(text).rstrip("\n") + "\n")
            self._fh.flush()
        except Exception:
            pass

    def close(self):
        try:
            self._fh.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- UI
class UI:
    def __init__(self, logger=None, debug=False):
        self.logger = logger
        self.debug = debug
        self.in_tty = _isatty(sys.stdin)
        self.out_tty = _isatty(sys.stdout)
        # Colour only on a real terminal and only when NO_COLOR is unset. Never in logs (the
        # Logger strips escapes) or when output is piped/redirected. The words always carry the
        # meaning on their own; colour is decoration.
        self.color = self.out_tty and not os.environ.get("NO_COLOR")
        self._last_status_len = 0

    def register_secret(self, value):
        if self.logger:
            self.logger.register_secret(value)

    def scrub(self, text):
        """What may be shown: the same treatment the log gets (Logger.scrub). Every line on the
        screen can be copied and posted, so it goes through the one sanitizer too."""
        if self.logger:
            return self.logger.scrub(text)
        from . import recon as R, sanitize
        return sanitize.sanitize(R._mask_unlock(str(text)))

    # ---- styling (returns the string styled for the terminal, or plain otherwise)
    def _sgr(self, s, code):
        return f"\x1b[{code}m{s}\x1b[0m" if self.color else s

    def bold(self, s):  return self._sgr(s, "1")
    def green(self, s): return self._sgr(s, "32")       # OK / done / found
    def red(self, s):   return self._sgr(s, "1;31")     # errors

    # ---- output
    def say(self, msg=""):
        self._clear_status()
        print(self.scrub(msg) if msg else msg)
        if self.logger:
            self.logger.write(msg)

    def status(self, msg):
        """A transient, overwritable status line (tty only); nothing on a pipe. Empty clears it."""
        if not self.out_tty:
            return
        if msg == "":
            self._clear_status()
            return
        # overwrite the previous status fully, then leave the cursor right after the new text so a
        # following _clear_status can erase exactly it (v7.7 item 16: the old code reset the saved
        # length without moving the cursor back, so the next line printed far to the right).
        if self._last_status_len > len(msg):
            sys.stdout.write("\r" + " " * self._last_status_len)
        sys.stdout.write("\r" + msg)
        sys.stdout.flush()
        self._last_status_len = len(msg)

    def _clear_status(self):
        if self.out_tty and self._last_status_len:
            sys.stdout.write("\r" + " " * self._last_status_len + "\r")
            sys.stdout.flush()
        self._last_status_len = 0

    # ---- input
    def _flush_typeahead(self):
        """Discard anything typed ahead BEFORE a prompt, but only on a real terminal —
        piped/redirected input is left intact."""
        if not self.in_tty:
            return
        try:
            import termios
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
        except Exception:
            pass

    def _raw_input(self, prompt):
        self._clear_status()
        self._flush_typeahead()
        try:
            line = input(prompt)
        except EOFError:
            raise AppAbort()
        except KeyboardInterrupt:
            raise AppAbort()
        if self.logger:
            self.logger.write(prompt + line)
        return line

    in_app = False          # True only for the desktop app's screen (jsonui.JsonUI)

    def link(self, words):
        """`words` (a key of LINKS) as a clickable link in the app. In a terminal: just the words."""
        return words

    def saved_file(self, path, what):
        """A file was saved for the user. The app offers to show it in its folder; a terminal has
        already printed where it is."""

    def linked(self, line):
        """`line` with every LINKS phrase in it made clickable (the app) or left as it is (terminal)."""
        for words in LINKS:
            if words in line:
                line = line.replace(words, self.link(words))
        return line

    def t(self, terminal, app):
        """Pick the wording for where the user is: the terminal tool, or the desktop app (which has
        buttons and a file chooser, and no command line)."""
        return app if self.in_app else terminal

    def ask_word(self, prompt, accept, *, retries=100):
        """Ask until the user types one of `accept` (case-insensitive). A bare Enter is
        NEVER accepted — it re-asks."""
        for _ in range(retries):
            raw = self._raw_input(prompt).strip()
            if not raw:
                self.say(self.t("  Please type one of: " + " / ".join(accept) + " (just pressing Enter won't do it).",
                                "  Please choose one of: " + " / ".join(accept) + "."))
                continue
            low = raw.lower()
            for a in accept:
                if low == a.lower():
                    return a
            self.say(f"  Sorry, I didn't understand {raw!r}. Type one of: " + " / ".join(accept) + ".")
        raise AppAbort()

    def ask_exact(self, prompt, word):
        """Proceed ONLY if the user types `word` exactly. Bare Enter re-asks; anything
        else aborts (used for the typed FLASH confirmation)."""
        while True:
            raw = self._raw_input(prompt).strip()
            if not raw:
                self.say(f"  (You need to type {word} to go ahead. Nothing has been changed.)")
                continue
            if raw == word:
                return True
            return False

    def ask_path(self, prompt, what):
        """Ask for a file path and keep asking until it exists. Accepts a path dragged
        into the terminal (escaped spaces), quoted, or with ~. For an installer, a FOLDER is
        accepted too: Safari unzips downloads, which leaves the Mac updater as a ".app" folder."""
        while True:
            raw = self._raw_input(prompt)
            p = _clean_path(raw)
            if not p:
                self.say(self.t("  Please enter a file (or press Ctrl-C to stop).",
                                "  Please choose a file."))
                continue
            if os.path.isfile(p):
                return p
            if what == "installer" and os.path.isdir(p):
                return p.rstrip("/\\") or p          # a dragged-in folder ends with a slash
            self.say(f"  I couldn't find that {what}: {p!r}. " +
                     self.t("Try dragging the file into this window, then press Enter.",
                            "Drag the file into this window, or use Choose file."))


def _isatty(stream):
    try:
        return stream.isatty()
    except Exception:
        return False


def _clean_path(raw):
    import re
    s = (raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1]
    else:
        s = re.sub(r"\\(.)", r"\1", s)
    return os.path.expanduser(os.path.expandvars(s))


def _mmss(secs):
    secs = int(secs)
    return f"{secs // 60}:{secs % 60:02d}"


class Stage:
    """A labelled long step with a live elapsed-time readout (tty), or plain begin/end
    lines when output isn't a terminal. Prints 'done (M:SS)' only on success."""
    def __init__(self, ui, label):
        self.ui = ui
        self.label = label
        self._stop = threading.Event()
        self._t = None
        self._start = 0.0

    def __enter__(self):
        self._start = time.time()
        if self.ui.out_tty:
            def spin():
                while not self._stop.wait(0.5):
                    self.ui.status(f"  {self.label} ... {_mmss(time.time() - self._start)}")
            self._t = threading.Thread(target=spin, daemon=True)
            self._t.start()
        else:
            self.ui.say(f"  {self.label} ...")
        return self

    def __exit__(self, exc_type, exc, tb):
        self._stop.set()
        if self._t:
            self._t.join(timeout=1)
        el = _mmss(time.time() - self._start)
        if exc_type is None:
            self.ui.say(f"  {self.label} ... done ({el})")
        else:
            self.ui.say(f"  {self.label} ... stopped ({el})")
        return False


# --------------------------------------------------------------------------- tools
E2FS_TOOLS = ("e2fsck", "debugfs", "resize2fs", "mke2fs", "dumpe2fs")
USB_PART = "the USB connection (libusb)"


def _required_tools_missing():
    """Return the list of required tools that are not on PATH (reuses preflight's list). With the
    libusb transport there is no fastboot program to look for: whether libusb loads, and why not,
    is _tools_that_cannot_run's business."""
    from . import preflight, slim, recon, hostos
    slim._ensure_tools_path()
    missing = []
    if hostos.fastboot_backend() != "libusb" and not recon.have_fastboot():
        missing.append("fastboot")
    for name in E2FS_TOOLS:
        if not shutil.which(name):
            missing.append(name)
    return missing


def _run_problem(argv):
    """None if the program starts and ends like a program (these tools answer -V with 0 or 1), else
    why not, in the system's own words: it cannot be started (no permission, not a program for
    this computer), or it dies at once (on Windows a missing DLL ends it with a huge status)."""
    import subprocess
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e) or type(e).__name__
    if p.returncode in (0, 1):
        return None
    said = ((p.stderr or "") + (p.stdout or "")).strip().splitlines()
    code = f"0x{p.returncode & 0xFFFFFFFF:08X}" if p.returncode > 255 or p.returncode < 0 else str(p.returncode)
    return f"it stopped at once with status {code}" + (f" ({said[0][:200]})" if said else "")


def _in_tools_folder(name):
    """The file for a tool in the app's tools folder, whether or not it can be run, else None."""
    from . import hostos
    d = hostos.tools_dir()
    for cand in ((name, name + ".exe") if d else ()):
        if os.path.isfile(os.path.join(d, cand)):
            return os.path.join(d, cand)
    return None


def _is_in_tools_folder(p):
    """True if this file on the computer sits directly in the app's tools folder."""
    from . import hostos
    return os.path.dirname(os.path.abspath(p)) == os.path.abspath(hostos.tools_dir())


def _tools_that_cannot_run(deep=False):
    """[(name, path tried, the real reason)] for every needed part that IS here but cannot be loaded
    or run. Never just "missing": the reason is what the system said. deep=True (the check-tools
    command) also runs tune2fs and the bundled 7-Zip, and insists that every part is the copy in
    the app's tools folder."""
    from . import hostos, slim
    slim._ensure_tools_path()
    out = []
    if hostos.fastboot_backend() == "libusb":
        from . import fastboot_usb
        # Loaded AND started (libusb_init: no device is touched, it takes milliseconds; it is
        # the one context this process then keeps using, and it is never shut down again). A USB layer that will not start must stop the flow here at step 1, not
        # after the build, at the moment of the install.
        why = fastboot_usb.load_problem(start=True)
        if not why and deep and hostos.tools_dir():
            why = _not_the_bundled_libusb(*fastboot_usb.loaded_from())
        if why:
            out.append((USB_PART, "", why))
    for name in E2FS_TOOLS + (("tune2fs",) if deep else ()):
        path = shutil.which(name) or _in_tools_folder(name)   # there, though the system will not run it
        if path:
            why = _run_problem([path, "-V"])
            if not why and deep and hostos.tools_dir() and not _is_in_tools_folder(path):
                why = "it is not the copy in the app's tools folder"
            if why:
                out.append((name, path, why))
    if deep and hostos.tools_dir():
        from . import installer as _I
        sevenz = _I._find_7z()
        why = _run_problem([sevenz, "i"]) if sevenz else "it is not in the app's tools folder"
        if why:
            out.append(("7-Zip", sevenz or hostos.tools_dir(), why))
    return out


def _not_the_bundled_libusb(used, refused):
    """check-tools, with a tools folder: libusb must have come FROM that folder. If a copy elsewhere
    on this computer was loaded instead, say what was wrong with the app's own."""
    from . import hostos
    d = os.path.abspath(hostos.tools_dir())
    inside = lambda p: _is_in_tools_folder(p) and os.path.isfile(p)
    if used and inside(used):
        return None
    mine = [why if c in why else f"{c}: {why}" for c, why in refused if inside(c)]
    return ("; ".join(mine) if mine else f"there is no libusb library in {d}") + f" (a copy outside the app loaded instead: {used})"


def _cannot_run_text(name, path, why):
    if name == USB_PART:
        if why.startswith("libusb loaded but"):
            return f"{USB_PART} couldn't be started: {why}"
        return f"{USB_PART} couldn't be loaded: {why}"
    return f"{name} is here but can't be run ({path}): {why}"


def check_tools(args):
    """`check-tools`: every part the flows need, loaded or run for real, each with its own error.
    Exit 0 only if all of them work. CI runs it right after the tools are built, and again on the
    installed app, with the app's own settings (HRPATCH_TOOLS_DIR, HRPATCH_FASTBOOT=libusb)."""
    from . import hostos
    hostos.apply_tools_path()
    missing = _required_tools_missing()
    broken = _tools_that_cannot_run(deep=True)
    missing = [m for m in missing if m not in [b[0] for b in broken]]
    print(f"tools folder: {hostos.tools_dir() or '(none: tools come from PATH)'}; USB through: {hostos.fastboot_backend()}")
    for name in missing:
        print(f"MISSING  {name}")
    for name, path, why in broken:
        print("BROKEN   " + _cannot_run_text(name, path, why))
    if missing or broken:
        return 1
    if hostos.fastboot_backend() == "libusb":
        from . import fastboot_usb
        print(f"OK       libusb loads and starts: {fastboot_usb.loaded_from()[0]}")
    from . import installer as _I
    for name in E2FS_TOOLS + ("tune2fs",):
        print(f"OK       {name} runs: {shutil.which(name)}")
    if hostos.tools_dir():
        print(f"OK       7-Zip runs: {_I._find_7z()}")
    print("OK       every part loads and runs")
    return 0


def _ensure_tools(ui, *, windows_exe=False):
    missing = _required_tools_missing()
    broken = _tools_that_cannot_run()
    missing = [m for m in missing if m not in [b[0] for b in broken]]   # there but unusable is not "missing"
    if not missing and not broken:
        ui.say("  " + ui.green("Tools ready."))
        return
    if broken:
        # Here but refused by the system. Nothing a setup script can install; say exactly what the
        # system said, on the screen and in the log.
        lines = [_cannot_run_text(*b) for b in broken]
        for line in lines:
            ui.say("  " + (line[0].upper() + line[1:] if line.startswith("the ") else line))
        # loaded but not started is this computer's USB system, not a damaged copy of the app
        only_start = all(b[0] == USB_PART and b[2].startswith("libusb loaded but") for b in broken)
        raise AppError("; ".join(lines) + ".",
                       next_steps=ui.t("Reinstall the tools (./setup.sh), then run this again.",
                                       "Restart this computer and try again. If it happens again, send us this message."
                                       if only_start else
                                       "Download the app again and reinstall it. If it happens again, "
                                       "send us this message."))
    ui.say("  Some tools this needs aren't installed yet:")
    for m in missing:
        ui.say(f"    - {m}")
    from . import installer as _I
    if windows_exe and not _I.has_7z():
        ui.say("    - 7z (needed to open a Windows .exe installer)")
    if ui.in_app:
        # The app carries its own tools; there is nothing to install by hand and no setup script.
        raise AppError("this copy of the app is missing some of its parts: " + ", ".join(missing) + ".",
                       next_steps="Download the app again and reinstall it.")
    ans = ui.ask_word("  Install them now? [y/N] ", ["y", "n", "yes", "no"])
    if ans in ("n", "no"):
        ui.say("\n  No problem. Install them yourself, then run this again.")
        if sys.platform == "darwin":
            ui.say("  On a Mac these come from Homebrew. If you don't have Homebrew, see https://brew.sh")
        raise AppAbort()
    # run setup.sh; never install Homebrew automatically
    setup = os.path.join(REPO_ROOT, "setup.sh")
    if not os.path.isfile(setup):
        raise AppError("the setup script is missing, so I can't install the tools for you.",
                       next_steps="Install e2fsprogs and android-platform-tools yourself, then run this again.")
    import subprocess
    # Run with bash: setup.sh uses `set -o pipefail`, which fails under dash (Debian/Ubuntu /bin/sh).
    # Do NOT wrap this in a Stage timer and do NOT redirect its output: setup.sh may run `sudo`, whose
    # password prompt must stay visible and must not be overwritten by a spinning status line.
    ui.say("  Installing the tools (you may be asked for your password) ...")
    bash = shutil.which("bash") or "/bin/bash"
    rc = subprocess.run([bash, setup]).returncode
    still = _required_tools_missing()
    if rc != 0 or still:
        if sys.platform == "darwin" and (shutil.which("brew") is None):
            ui.say("  It looks like Homebrew isn't installed. Install it from https://brew.sh, then run this again.")
        raise AppError("I couldn't install everything automatically.",
                       next_steps="Install these yourself, then run this again: " + ", ".join(still or missing))
    ui.say("  " + ui.green("Tools ready."))


# --------------------------------------------------------------------------- installers
def _identify_file(ui, path):
    """Identify one dragged-in file, showing 'Checking the file ...' while it works (Flex takes
    ~7 silent seconds). Returns an Identity, or None if the file plainly isn't usable (message
    already printed). Never uses the filename — only the contents."""
    from . import installer as I
    # A Windows updater (Win.exe / Win.exe.zip) needs 7-Zip. Catch that up front, before the engine
    # fails with a cryptic "could not locate Update.img" message.
    windows = I.is_windows_updater(path)
    if windows and not I.has_7z():
        _say_use_mac_zips(ui, "This is the Windows version, and 7-Zip is needed to open it.")
        return None
    with Stage(ui, "Checking the file"):
        ident = I.identify(path, deep=True)
    if windows and ident.problem == "not_installer":
        # 7-Zip is there but nothing usable came out (not a HeadRush updater, or 7-Zip could not
        # run). Never leave the user with "no firmware image inside" for a Windows file.
        _say_use_mac_zips(ui, "I couldn't open this Windows file.")
        return None
    return ident


USE_MAC_ZIPS = "Use the Mac .zip versions instead."


def _say_use_mac_zips(ui, why):
    """The one message for a Windows updater that can't be opened. The desktop app bundles 7-Zip,
    so there it should never appear; the terminal tool also says how to get 7-Zip."""
    from . import hostos
    ui.say(f"  {why}")
    ui.say(f"  {USE_MAC_ZIPS} They work on any computer and need nothing extra.")
    if not hostos.tools_dir():
        ui.say("  (Or install 7-Zip and try again: ./setup.sh offers to do it.)")


def _problem_line(ident, want_label):
    """The plain sentence for a file that wasn't the wanted installer (or was damaged)."""
    if ident.problem == "not_installer":
        return "That doesn't look like a HeadRush installer. Please choose the installer file."
    if ident.problem == "damaged":
        return ident.detail
    if ident.problem == "unknown_version":
        return ident.detail
    if not ident.ok:
        return (f"I couldn't confirm that's the official {want_label} installer. "
                "Please use the official HeadRush updater.")
    return None


# Flex Prime 5.1: accepted when someone brings its updater, never advertised (the intro and the
# prompts name 5.2.0 only). Choosing it asks ONE question, once per run.
UNSUPPORTED_NOTICE = ("Flex Prime {v} is unsupported here: it has been tested once, on one MX5.",
                      "Use Flex Prime 5.2.0 unless you have a reason to use {v}.")
UNSUPPORTED_CONTINUE, UNSUPPORTED_USE_DEFAULT = "Continue", "Use 5.2.0"


def _accept_flex_version(ui, path, ident):
    """Called for every Flex updater that was identified and is OK. Records which version it is
    (for the log, and for the reuse check before a build), and for an unsupported version asks the
    one-time confirmation. Returns False when the user chose to use 5.2.0 instead: the caller then
    asks for the Flex updater again. The flash gate does not rely on any of this: it reads the
    version from the updater's contents again."""
    from . import stage1 as S1
    version = ident.version
    if version in S1.UNSUPPORTED_FLEX_VERSIONS and version not in getattr(ui, "_unsupported_confirmed", set()):
        ui.say("")
        for line in UNSUPPORTED_NOTICE:
            ui.say("  " + line.format(v=version))
        a = ui.ask_word(ui.t(f'  Type "continue" to go on with {version}, or "use 5.2.0": ',
                             f"  Continue with {version}, or use 5.2.0? "),
                        [UNSUPPORTED_CONTINUE, UNSUPPORTED_USE_DEFAULT])
        if a != UNSUPPORTED_CONTINUE:
            ui.say("  OK. Choose the Flex Prime 5.2.0 updater instead.")
            if ui.logger:
                ui.logger.write(f"Flex Prime {version} updater offered; the user chose to use 5.2.0 instead")
            return False
        ui._unsupported_confirmed = getattr(ui, "_unsupported_confirmed", set()) | {version}
    if not hasattr(ui, "_flex_versions"):
        ui._flex_versions = {}
    ui._flex_versions[os.path.abspath(path)] = version
    if ui.logger:
        ui.logger.write(f"Flex Prime version of the chosen updater: {version}" +
                        (" (UNSUPPORTED: accepted only as the pinned known-good build)"
                         if version in S1.UNSUPPORTED_FLEX_VERSIONS else ""))
    return True


def _flex_version_hint(ui, flex):
    """The version recorded when `flex` was chosen in this run ("5.2.0" if it was not)."""
    from . import stage1 as S1
    return getattr(ui, "_flex_versions", {}).get(os.path.abspath(flex), S1.DEFAULT_FLEX_VERSION)


def _get_installer(ui, want, prompt):
    """Ask for ONE installer and keep asking until it is the wanted product ('flex'|'mx5'), using
    its CONTENTS (never its filename). Confirms the exact version."""
    want_label = "Flex Prime 5.2.0" if want == "flex" else "MX5 2.7"
    while True:
        path = ui.ask_path(prompt, "installer")
        ident = _identify_file(ui, path)
        if ident is None:
            continue
        if ident.product != want:
            if ident.product in ("flex", "mx5"):
                ui.say(f"  That's the {ident.label} installer, but here I need the {want_label} installer.")
            else:
                ui.say("  " + (_problem_line(ident, want_label) or ident.detail))
            continue
        bad = _problem_line(ident, want_label)
        if bad:
            ui.say("  " + bad)
            continue
        ui.say("  " + ui.green(f"{ident.label} - OK"))
        if ident.product == "flex" and not _accept_flex_version(ui, path, ident):
            continue
        return path, ident


def _get_both_installers(ui):
    """Step 1: get the Flex and MX5 installers in EITHER order. The user drags in whichever updater
    they have; we recognise it by content, keep it, and ask only for the other. Identified by
    content so a swapped pair (or the same file twice) is handled cleanly."""
    paths = {}  # want -> abspath
    idents = {}
    # First file: accept either product.
    while "flex" not in paths and "mx5" not in paths:
        path = ui.ask_path(ui.t("  Drag in either updater and press Enter: ",
                                 "  Drag in either updater, or choose it: "), "installer")
        ident = _identify_file(ui, path)
        if ident is None:
            continue
        if ident.product not in ("flex", "mx5"):
            ui.say("  " + (_problem_line(ident, "HeadRush") or ident.detail))
            continue
        bad = _problem_line(ident, ident.label)
        if bad:
            ui.say("  " + bad)
            continue
        ui.say("  " + ui.green(f"{ident.label} - OK"))
        if ident.product == "flex" and not _accept_flex_version(ui, path, ident):
            continue
        paths[ident.product] = os.path.abspath(path)
        idents[ident.product] = ident
    # Second file: ask only for the one we still need.
    need = "mx5" if "flex" in paths else "flex"
    have_label = "MX5 2.7" if "mx5" in paths else "Flex Prime 5.2.0"
    want_prompt = ("  Now drag in the MX5 2.7 updater" if need == "mx5"
                   else "  Now drag in the Flex Prime 5.2.0 updater") + ui.t(" and press Enter: ", ", or choose it: ")
    while True:
        path = ui.ask_path(want_prompt, "installer")
        if os.path.abspath(path) == next(iter(paths.values())):
            ui.say(f"  That's the same file as the {have_label} installer. I need the other updater here.")
            continue
        ident = _identify_file(ui, path)
        if ident is None:
            continue
        want_label = "MX5 2.7" if need == "mx5" else "Flex Prime 5.2.0"
        if ident.product not in ("flex", "mx5"):
            # a random file, a damaged updater, or another HeadRush product — explain it properly
            # instead of the misleading "That's the  installer again." (item 5). Its own detail is
            # the most specific (e.g. names an HG12 installer); fall back to _problem_line.
            ui.say("  " + (ident.detail or _problem_line(ident, want_label)
                           or "That doesn't look like a HeadRush installer."))
            continue
        if ident.product != need:
            ui.say(f"  That's the {ident.label} installer again. I need the {want_label} installer here.")
            continue
        bad = _problem_line(ident, want_label)
        if bad:
            ui.say("  " + bad)
            continue
        ui.say("  " + ui.green(f"{ident.label} - OK"))
        if ident.product == "flex" and not _accept_flex_version(ui, path, ident):
            continue
        paths[need] = os.path.abspath(path)
        return paths["flex"], paths["mx5"]


# --------------------------------------------------------------------------- device wait
def _usb_port_words():
    """Where the cable should go. On a Windows PC the front ports and hubs are the usual trouble."""
    from . import hostos
    return "a USB port on the back of the computer, not a hub" if hostos.IS_WINDOWS else "this computer"


USB_TRY_NEXT = "a USB port on the back of the computer, no hub, another cable"


def _usb_failed_next(ui, then):
    """What to say when the firmware (or the test data) never got across the USB cable, so
    flash:<part> was never sent. `then` is how to try again."""
    from . import hostos
    first = "Nothing was written to your MX5. It will start as before."
    if hostos.IS_WINDOWS:
        return (first + "\n  Some older Windows computers can't send firmware over their USB 3.0 ports"
                "\n  (HeadRush's own updater has the same problem). Try a USB 2.0 hub between the"
                "\n  computer and the MX5, or use a Mac or a newer PC." + (f"\n  {then}" if then else ""))
    return first + f"\n  Try {USB_TRY_NEXT}." + (f" {then}" if then else "")


def _wait_for_mx5(ui, *, poll=2.0, hint_after=60.0, sleep=time.sleep, now=time.time):
    """Wait until exactly one MX5 is in update mode. Handles the macOS 'same serial listed
    twice' USB glitch (keep waiting) and the 'two different devices' case (ask for one).
    Never prints a serial."""
    from . import recon as R
    start = now()
    hinted = False
    last_kind = None       # so a dup/multi message prints ONCE each time that state BEGINS (item 17)
    while True:
        kind, ds = R.classify_devices()
        for s in ds:                      # scrub any serial we've seen from the log
            ui.register_secret(s)
        if kind == "one":
            ui._clear_status()            # erase the transient "Waiting ..." line in place (item 16)
            ui.say("  Waiting for your MX5 ... " + ui.green("found."))
            return
        if kind != last_kind:
            # entering a new state: say its message once, not every poll.
            if kind == "dup_same":
                ui.say("\n  Your MX5 showed up more than once with the same ID — that's one MX5 and a USB"
                       "\n  hiccup, not two. Try a different USB port or cable, or unplug and replug the MX5."
                       "\n  I'll keep waiting.")
            elif kind == "multi_different":
                ui.say("\n  I can see more than one device in update mode. Please connect ONLY the MX5"
                       "\n  (unplug anything else), and I'll carry on.")
            last_kind = kind
        el = now() - start
        if el > hint_after and not hinted:
            hinted = True
            ui.say("\n  Still looking for your MX5. Check that:"
                   "\n    1. it's turned on while holding footswitches 1 and 2,"
                   "\n    2. the USB cable is in " + _usb_port_words() + ","
                   "\n    3. you're using a data USB cable (not charge-only).")
        ui.status(f"  Waiting for your MX5 ... {_mmss(el)}")
        sleep(poll)


# --------------------------------------------------------------------------- flashing
# A slow link. The MX5's update mode is a USB 2 ("high speed") device; when the computer reports it
# at "full speed" (USB 1.1) everything still works, about 12 times slower: 448 MB took 505.6 s at
# 0.9 MB/s on a Mac, against 33.9 s after re-plugging. Seen when the cable was left in while the
# MX5 restarted into update mode.
SLOW_USB_LINES = (
    "This USB connection is slow. The MX5 has connected at the old USB 1.1 speed,",
    "about 12 times slower than normal: {what} takes 8 to 9 minutes instead",
    "of under a minute.",
    "The likely cause: the cable was plugged in while the MX5 restarted into",
    "update mode.",
    "To fix it: unplug the cable, wait until the MX5 shows the update screen, then",
    "plug it in again, straight into the computer (no hub).",
)


def _usb_is_slow():
    """True when libusb says the MX5 in update mode is on a full-speed or low-speed link. False
    when it is faster OR when that cannot be told (the fastboot program is in use, no libusb)."""
    from . import hostos
    try:
        if hostos.fastboot_backend() != "libusb":
            return False
        from . import fastboot_usb
        return fastboot_usb.link_speed() in fastboot_usb.SLOW_SPEEDS
    except Exception:
        return False


def _say_slow_usb(ui, what):
    ui.say("")
    for i, line in enumerate(SLOW_USB_LINES):
        line = line.format(what=what)
        ui.say("  " + (ui.bold(line) if i == 0 else line))


def _warn_slow_usb(ui, what="an install", *, slow=None, wait=None):
    """Before anything is sent: if the link is slow, say so and let the user re-plug (and check
    again) or go on slowly. Returns True when it goes on over a slow link."""
    slow = slow or _usb_is_slow
    wait = wait or _wait_for_mx5
    while slow():
        _say_slow_usb(ui, what)
        check, go = ui.t("check", "I re-plugged it, check again"), ui.t("continue", "Continue slowly")
        if ui.ask_word(ui.t('  Re-plug now and type "check", or type "continue" to go on slowly: ',
                            "  Re-plug the cable now, or continue slowly? "), [check, go]) == go:
            ui.say("  Going on over the slow connection. It works; it only takes longer.")
            return True
        wait(ui)
    return False


def _sending_line(pct, attempt):
    from . import fastboot_usb
    return (f"  Sending to your MX5 ... {pct}%" +
            (f" (try {attempt} of {fastboot_usb.DOWNLOAD_ATTEMPTS})" if attempt > 1 else ""))


def _flash_sent(transcript):
    """True once the `flash rootfs` command has actually been sent to the device. Before that,
    the write has not begun and the MX5 is unchanged; at or after it, the firmware may be
    partially written. Decided from the transcript labels, which recon fills step by step."""
    return any(str(label).startswith("flash") for label, _out in (transcript or []))


WRITTEN_RESTARTING = "Written. Restarting your MX5 ..."


def _flash_with_timer(ui, img, ref_sha, exp_size, logger, *, flow="install"):
    """Run the (unchanged) recon.flash_rootfs with a single live timer, then report Sending/Writing
    from fastboot's own OKAY lines in the transcript. Returns the transcript. Raises AppError on
    failure (never a traceback)."""
    from . import recon as R
    import signal
    verb = "Restoring" if flow == "restore" else "Installing"
    verb_lc = "restore" if flow == "restore" else "install"
    resume_cmd = {"restore": "./mx5-flex restore", "diagnose": "./mx5-flex diagnose"}.get(flow, "./mx5-flex")
    result = {}
    def work():
        try:
            result["tr"] = R.flash_rootfs(img, reference_sha256=ref_sha, expected_size=exp_size)
        except BaseException as e:  # noqa: BLE001 - captured, re-raised on the main thread
            result["err"] = e

    # Whole-flash Ctrl-C guard. fastboot already runs in its own session (start_new_session), so the
    # terminal's Ctrl-C no longer reaches it — but it still reaches us. The handler ONLY sets a flag
    # (item 7: printing inside a signal handler can raise mid-write, and the fallback could then
    # wrongly say nothing was changed). The MAIN LOOP prints the reminder; the write runs to the end.
    sigint = {"hit": False, "reminded": False}
    def on_sigint(signum, frame):
        sigint["hit"] = True
    on_main = threading.current_thread() is threading.main_thread()
    prev_handler = None
    if on_main:
        try:
            prev_handler = signal.signal(signal.SIGINT, on_sigint)
        except (ValueError, OSError):
            prev_handler = None

    # Once the write is under way, nothing may claim the MX5 is unchanged (item 7 / _on_unexpected),
    # and the app locks Stop and Quit. With the libusb transport the image is first sent into the
    # MX5's MEMORY (which changes nothing, and may be retried), and the transport tells us the
    # moment before it sends flash:rootfs: the lock begins exactly there. Google's fastboot
    # program gives no such signal, so with it the lock begins here, as before.
    from . import hostos, fastboot_usb
    over_libusb = hostos.fastboot_backend() == "libusb"
    sending = {"pct": -1, "shown": -1, "try": 1}
    def write_begins():
        ui._flashing_started = True
    def progress(sent, size, attempt):
        sending["pct"], sending["try"] = (sent * 100 // size if size else 100), attempt
    # ... and once flash:rootfs has returned OKAY the image IS written: from then on the only
    # thing left is asking the MX5 to restart, and nothing says "don't unplug" any more.
    # (Called on the flashing thread: the line is shown there and then, under a lock shared with
    # the loop below, so a "don't unplug" can never come after it.)
    written = {"yes": False}
    screen = threading.Lock()
    def now_written():
        with screen:
            written["yes"] = True
            if not ui.out_tty:
                ui.status("  " + WRITTEN_RESTARTING)
    saved_written = R.on_written
    R.on_written = now_written
    saved_hooks = (fastboot_usb.on_write_begins, fastboot_usb.on_progress)
    if over_libusb:
        fastboot_usb.on_write_begins, fastboot_usb.on_progress = write_begins, progress
    else:
        ui._flashing_started = True

    # One flashing line, with its timer updated in place on a tty. On a pipe it is printed once.
    header = f"  {verb} ..."
    usual = "(usually takes about a minute)"
    region = {"drawn": False}
    def draw_region(el):
        if not ui.out_tty:
            return
        if written["yes"]:
            sys.stdout.write(f"\r\x1b[J  {WRITTEN_RESTARTING}")
        else:
            sys.stdout.write(f"\r\x1b[J{header} {_mmss(el)} {usual}")
        sys.stdout.flush()
        region["drawn"] = True
    def lift_region():
        if ui.out_tty and region["drawn"]:
            sys.stdout.write("\r\x1b[J")      # erase the line so a persistent line can print
            sys.stdout.flush()
            region["drawn"] = False

    start = time.time()
    t = threading.Thread(target=work)
    t.start()
    if ui.out_tty:
        draw_region(0)
    else:
        ui.say(f"{header} {usual}")
    slow_warned = False
    try:
        while t.is_alive():
            el = time.time() - start
            if sigint["hit"] and not sigint["reminded"] and not written["yes"]:
                sigint["reminded"] = True
                lift_region()
                ui.say(f"\n  The {verb_lc} is under way — please wait. Do NOT unplug the MX5; stopping now"
                       "\n  could leave it unable to start. I'll tell you the moment it's finished.")
            elif ui.out_tty:
                draw_region(el)
            if el > 120 and not slow_warned and not written["yes"]:
                slow_warned = True
                lift_region()
                ui.say("  " + ui.bold("Taking longer than usual, but still working. Don't unplug."))
            with screen:
                if written["yes"] or ui.out_tty or not over_libusb:
                    pass
                elif getattr(ui, "_flashing_started", False):
                    if sending["shown"] != "writing":
                        sending["shown"] = "writing"
                        ui.status("  Writing to your MX5 ... don't unplug it")
                elif sending["pct"] != sending["shown"]:
                    sending["shown"] = sending["pct"]
                    ui.status(_sending_line(sending["pct"], sending["try"]))
            time.sleep(0.5)
        t.join()
    finally:
        fastboot_usb.on_write_begins, fastboot_usb.on_progress = saved_hooks
        R.on_written = saved_written
        if on_main and prev_handler is not None:
            try:
                signal.signal(signal.SIGINT, prev_handler)
            except (ValueError, OSError):
                pass
    total_el = time.time() - start
    lift_region()          # erase the live line; the "... done" line replaces it below
    ui._clear_status()

    if "err" in result:
        e = result["err"]
        tr = getattr(e, "transcript", []) or []
        for cmd, out in tr:
            logger.write(f"$ fastboot {cmd}\n{out}")
        logger.write("".join(traceback.format_exception(type(e), e, e.__traceback__)))
        if getattr(e, "flashed_ok", False):
            # the rootfs WAS written but the reboot didn't confirm — never say nothing was written
            raise AppError("the firmware was written, but the MX5 didn't confirm its restart.",
                           device_written=True,
                           next_steps="Unplug the MX5's power, wait a few seconds, and plug it back in. "
                                      "Do NOT re-install. If it doesn't come up, " +
                                      ui.t("run: ./mx5-flex restore", "choose Revert."))
        if getattr(e, "nothing_written", False) and not getattr(ui, "_flashing_started", False):
            # The transport reported that flash:rootfs was never sent: the firmware did not get
            # across the USB cable into the MX5's memory, so the write never began.
            raise AppError(
                "the firmware could not be sent to your MX5 over USB.", device_written=False,
                next_steps=_usb_failed_next(ui, ui.t(
                    f"Then run this again: {resume_cmd}",
                    f"Then choose {APP_FLOW_BUTTON.get(flow, 'Upgrade')} again. The USB test on the start "
                    "screen checks a port or hub in about a minute.")))
        if _flash_sent(tr):
            # the `flash` command WAS sent, so the firmware may be half-written. NEVER say
            # "unchanged" from here (item 2).
            raise AppError(
                f"the {verb_lc} didn't finish, so the firmware on your MX5 may be incomplete.",
                device_written=True,
                next_steps="Keep it plugged in and in update mode, and " +
                           _again(ui, flow, f"run this again: {resume_cmd}") + ui.t("", "."))
        # failure came BEFORE `flash` was sent: the MX5 really is untouched.
        raise AppError(f"the {verb_lc} didn't finish.", device_written=False,
                       next_steps="Your MX5 is unchanged. Keep it in update mode and " +
                                  _again(ui, flow, f"run this again: {resume_cmd}") + ui.t("", "."))
    tr = result.get("tr", [])
    for cmd, out in tr:
        logger.write(f"$ fastboot {cmd}\n{out}")
    # the live line becomes "Installing/Restoring ... done (M:SS)" (item 6)
    ui.say("  " + ui.green(f"{verb} ... done ({_mmss(total_el)})"))
    # friendly Sending/Writing confirmation from fastboot's own lines
    blob = "\n".join(out for _c, out in tr).lower()
    if "sending" in blob:
        ui.say("  " + ui.green("Sending ... done"))
    if "writing" in blob:
        ui.say("  " + ui.green("Writing ... done"))
    return tr


# --------------------------------------------------------------------------- build dir
def _build_dir(args):
    bd = None
    if "--build-dir" in args:
        i = args.index("--build-dir")
        if i + 1 < len(args):
            bd = args[i + 1]
    bd = bd or os.path.join(REPO_ROOT, "build")
    os.makedirs(bd, exist_ok=True)
    return bd


def _backup_dir(args):
    """Where the sounds backup is saved: --backup-dir <folder> (the desktop app's folder picker), or
    None for the default (the home folder)."""
    if "--backup-dir" in args:
        i = args.index("--backup-dir")
        if i + 1 < len(args) and os.path.isdir(args[i + 1]):
            return args[i + 1]
    return None


def _check_free_space(ui, path, need=BUILD_FREE_BYTES_REQUIRED):
    try:
        free = shutil.disk_usage(path).free
    except Exception:
        return
    if free < need:
        from . import hostos
        where = hostos.drive_phrase(path)
        mb = lambda n: -(-n // (1024 * 1024))             # whole MB, rounded up
        raise AppError(f"there isn't enough free space {where} to build the firmware: "
                       f"{mb(free)} MB free, about {mb(need)} MB needed.",
                       next_steps=f"Free up about {mb(need - free)} MB {where} and " +
                                  _again(ui, "install", "run this again") + ".")


# --------------------------------------------------------------------------- intro
def _intro(ui, heading, intro_text):
    """Print the ASCII banner (art only), a bold one-line heading, then the intro paragraph. Used
    by install / restore / diagnose so all three look finished."""
    for line in BANNER.strip("\n").splitlines():
        ui.say(line)
    ui.say("")
    ui.say(ui.bold(heading))
    ui.say("")
    for line in intro_text.splitlines():
        ui.say(ui.linked(line))
    ui.say("")


# --------------------------------------------------------------------------- install
# The required first step of an install. The MX5 does not visibly show its firmware version, so
# nothing here asks the user to look one up: they run HeadRush's own updater, which puts the MX5
# in the exact state MX5-flex was tested from, and say whether that went well.
FIRST_STEP_LINES = (
    "First, run HeadRush's own MX5 2.7 Firmware Updater on your MX5, even if you",
    "think it's already on 2.7. This puts your MX5 in the exact state MX5-flex was",
    "tested from. It keeps your rigs and settings.",
)
FIRST_STEP_QUESTION = "Did HeadRush's updater finish, and did your MX5 start normally afterwards?"
FIRST_STEP_STOP = "Get your MX5 working with HeadRush's own MX5 2.7 Firmware Updater first"


def _confirm_headrush_updater_ran(ui):
    """The required first step, before anything is asked for or built: the user runs HeadRush's
    own MX5 2.7 updater and confirms it finished and the MX5 started normally. The tool cannot
    check this itself (update mode only reports the bootloader version, and the MX5 shows no
    firmware version), so this is the user's word; the bootloader check in the device wait stays
    exactly as it is. Returns False (after saying why) if they say no."""
    ui.say(ui.bold("Before you start"))
    for line in FIRST_STEP_LINES:
        ui.say("  " + line)
    ui.say("")
    ans = ui.ask_word(ui.t(f'  {FIRST_STEP_QUESTION} Type "yes" or "no": ',
                           f"  {FIRST_STEP_QUESTION} "), ["yes", "no"])
    if ans == "no":
        ui.say("")
        ui.say(f"  {FIRST_STEP_STOP}, then " + _again(ui, "install", "run this again") + ".")
        ui.say("  Nothing was changed on your MX5.")
        return False
    ui.say("")
    return True


def install(args):
    ui, logger = _start("install", args)
    try:
        _intro(ui, "Install Flex Prime on your HeadRush MX5", ui.t(INSTALL_INTRO, APP_INSTALL_INTRO))

        if not _confirm_headrush_updater_ran(ui):
            return 1

        ui.say(ui.bold("1 of 4 - Your HeadRush updaters"))
        _ensure_tools(ui)
        flex, mx5 = _get_both_installers(ui)

        ui.say("")
        ui.say(ui.bold("2 of 4 - Storage and backup"))
        from . import inside as IN
        try:
            place = IN.storage_step(ui, build_dir=_build_dir(args), backup_dir=_backup_dir(args))
        except IN.InsideError as e:
            raise AppError(str(e), next_steps="Nothing was installed. Tap Sync on the MX5 if USB Transfer is "
                                              "open, then " + _again(ui, "install", "run this again") + ".")

        ui.say("")
        ui.say(ui.bold("3 of 4 - Building your firmware"))
        ui.say("  This takes a few minutes. You don't need to do anything.")
        build_dir = _build_dir(args)
        _check_free_space(ui, build_dir)
        live_img, ref_sha, exp_size = _build_or_reuse(ui, flex, mx5, build_dir, "live")

        ui.say("")
        ui.say(ui.bold("4 of 4 - Install"))
        ui.say("  1. Unplug USB and turn the MX5 off.")
        ui.say("  2. Hold footswitches 1 and 2 while you turn it back on, until you")
        ui.say("     see the update screen.")
        ui.say("  3. Plug USB into this computer.")
        _wait_for_mx5(ui)
        _warn_slow_usb(ui, "an install")
        _load_unlock(ui, mx5)
        ui.say("")
        ui.say("  " + ui.bold("Don't unplug or turn off the MX5 until this says it's finished."))
        if not ui.ask_exact(f"  Type {ui.bold('FLASH')} to install: ", "FLASH"):
            ui.say("\n  That wasn't FLASH, so nothing was installed. " +
                   ui.t("Run this again", "Choose Upgrade again") + " when you're ready.")
            return 1
        _flash_with_timer(ui, live_img, ref_sha, exp_size, logger, flow="install")

        ui.say("")
        ui.say(ui.bold("Finished!") + " Your MX5 is restarting into Flex Prime.")
        ui.say("  If it asks about loading your last saved state, either answer is fine.")
        if place["mode"] == "inside":
            ui.say("  At each start Flex Prime first checks the Flex drive inside the MX5's drive.")
            ui.say("  The first start checks all of it and takes longer. If it can't be used, the")
            ui.say("  MX5's screen says why, and Flex Prime uses a drive Alongside instead.")
        ui.say(ui.t("  To add NAM files, songs and more, see 'Adding your own sounds' in the README.",
                    "  To add NAM files, songs and more, see " + ui.link("Adding your own sounds") +
                    " on the MX5-flex page on GitHub."))
        ui.say(ui.t("  To go back to the original firmware: ./mx5-flex restore",
                    "  To go back to the original firmware, choose Revert."))
        return 0
    except (AppAbort, KeyboardInterrupt):
        return _on_abort(ui, "install")
    except AppError as e:
        return _on_error(ui, logger, e)
    except Exception as e:  # noqa: BLE001
        return _on_unexpected(ui, logger, e, flow="install")
    finally:
        _finish(logger, args)


# --------------------------------------------------------------------------- restore
def restore(args):
    ui, logger = _start("restore", args)
    try:
        _intro(ui, "Restore your HeadRush MX5", ui.t(RESTORE_INTRO, APP_RESTORE_INTRO))

        ui.say(ui.bold("1 of 2 - Your MX5 updater"))
        _ensure_tools(ui)                 # restore needs the same tools as install (item 3)
        mx5, _ = _get_installer(ui, "mx5", ui.t("  Drag in the MX5 2.7 updater and press Enter: ",
                                              "  Drag in the MX5 2.7 updater, or choose it: "))

        ui.say("")
        ui.say(ui.bold("2 of 2 - Restore"))
        ui.say("  1. Unplug USB and turn the MX5 off.")
        ui.say("  2. Hold footswitches 1 and 2 while you turn it back on, until you")
        ui.say("     see the update screen.")
        ui.say("  3. Plug USB into this computer.")
        _wait_for_mx5(ui)
        _warn_slow_usb(ui, "going back")
        ref_sha, exp_size = _stock_reference(ui, mx5)
        _load_unlock(ui, mx5)
        stock_img = _stock_image_for(mx5, _build_dir(args))
        ui.say("")
        ui.say("  " + ui.bold("Don't unplug or turn off the MX5 until this says it's finished."))
        if not ui.ask_exact(f"  Type {ui.bold('FLASH')} to restore: ", "FLASH"):
            ui.say("\n  That wasn't FLASH, so nothing was changed.")
            return 1
        _flash_with_timer(ui, stock_img, ref_sha, exp_size, logger, flow="restore")

        ui.say("")
        ui.say(ui.bold("Finished!") + " Your MX5 is restarting with the original firmware.")
        ui.say("  Your rigs and presets should be just as you left them.")
        from . import sounds_backup as BK
        latest = BK.find_latest_backup(_backup_dir(args))
        if latest:
            ui.say("  If anything is missing, open USB Transfer on the MX5 and copy")
            ui.say(f"  it back from your backup: {latest}")
            ui.say("  Then eject the HeadRush drive and tap Sync on the MX5.")
        ui.say(ui.t("  To install Flex Prime again: ./mx5-flex",
                    "  To install Flex Prime again, choose Upgrade."))
        from . import inside as IN
        try:
            IN.offer_delete(ui, build_dir=_build_dir(args))
        except (IN.InsideError, OSError):
            ui.say("  The MX5's drive could not be read, so nothing on it was changed.")
        except AppAbort:
            pass                          # the Revert itself is finished; stopping here changes nothing
        return 0
    except (AppAbort, KeyboardInterrupt):
        return _on_abort(ui, "restore")
    except AppError as e:
        return _on_error(ui, logger, e)
    except Exception as e:  # noqa: BLE001
        return _on_unexpected(ui, logger, e, flow="restore")
    finally:
        _finish(logger, args)


# --------------------------------------------------------------------------- USB test
USB_TEST_INTRO = """This checks the USB connection between this computer and your MX5.

It sends 448 MB of test data to the MX5 the same way an install sends the
firmware, and reports how it went. It builds nothing and writes nothing:
the test data only goes into the MX5's memory and is gone when you turn
the MX5 off. Use it to try a different USB port or cable in about a minute.

You'll need the MX5 2.7 updater: the MX5 only accepts data after its
unlock code, which is read from your own updater, as for an install."""


def usb_test(args):
    """`usb-test`: the read-only queries, the one verified unlock, then a download of test data
    only. See recon.usb_test: no flash, no erase, no reboot can be sent from here. The unlock code
    comes from the user's own MX5 updater, read and verified as for an install."""
    ui, logger = _start("usb-test", args)
    from . import recon as R, fastboot_usb, hostos
    try:
        os.environ.setdefault("HRPATCH_FASTBOOT", "libusb")       # this test only exists over libusb
        if hostos.fastboot_backend() != "libusb":
            raise AppError("the USB test only works over the libusb connection.",
                           next_steps="Run it as: HRPATCH_FASTBOOT=libusb ./mx5-flex usb-test")
        _intro(ui, "USB test", USB_TEST_INTRO)
        ui.say(ui.bold("1 of 2 - Your MX5 updater"))
        _ensure_tools(ui)
        mx5, _ = _get_installer(ui, "mx5", ui.t("  Drag in the MX5 2.7 updater and press Enter: ",
                                              "  Drag in the MX5 2.7 updater, or choose it: "))
        ui.say("")
        ui.say(ui.bold("2 of 2 - USB test"))
        ui.say("  1. Unplug USB and turn the MX5 off.")
        ui.say("  2. Hold footswitches 1 and 2 while you turn it back on, until you")
        ui.say("     see the update screen.")
        ui.say("  3. Plug USB into " + _usb_port_words() + ".")
        _wait_for_mx5(ui)
        slow_link = _usb_is_slow()
        _load_unlock(ui, mx5)             # before anything is sent: the MX5 refuses a download without it

        state = {"pct": -1, "shown": -1, "try": 1}
        def progress(sent, size, attempt):
            state["pct"], state["try"] = (sent * 100 // size if size else 100), attempt
        result = {}
        def work():
            try:
                result["tr"] = R.usb_test()
            except BaseException as e:  # noqa: BLE001 - re-raised below, on the main thread
                result["err"] = e
        saved = fastboot_usb.on_progress
        fastboot_usb.on_progress = progress
        start = time.time()
        try:
            t = threading.Thread(target=work)
            t.start()
            ui.say("  Sending test data ...")
            while t.is_alive():
                if state["pct"] != state["shown"]:
                    state["shown"] = state["pct"]
                    ui.status(_sending_line(state["pct"], state["try"]))
                time.sleep(0.5)
            t.join()
        finally:
            fastboot_usb.on_progress = saved
        ui._clear_status()

        err = result.get("err")
        tr = result.get("tr") if err is None else (getattr(err, "transcript", []) or [])
        for cmd, out in tr:
            logger.write(f"$ fastboot {cmd}\n{out}")
        # the facts worth seeing on the screen: the device line and each try (not libusb's own chatter)
        for label, out in tr:
            if label.endswith("USB details"):
                for line in out.splitlines():
                    if line.startswith(("device:", "download attempt", "  recover:")):
                        ui.say("  " + line.strip())
        if err is not None:
            if not isinstance(err, R.FlashError):
                raise err
            steps = [out for label, out in tr if not label.endswith("USB details")]
            said = next((l.strip() for l in (steps[-1] if steps else "").splitlines() if "FAILED" in l), str(err))
            refused = "remote:" in said
            raise AppError(
                "the USB test failed: " + said, device_written=False,
                next_steps=("Nothing was written to your MX5. It will start as before.\n  "
                            "The MX5 itself refused this step. Send us this message and the details file."
                            if refused else
                            _usb_failed_next(ui, "Then run the USB test again. If the MX5 is not found, turn it "
                                                 "off and on into update mode again.")))
        speed = next((l for _c, out in tr for l in out.splitlines() if l.startswith("usb-test:")), "")
        took = time.time() - start
        if slow_link:
            ui.say("  " + ui.bold(f"The USB connection works, but slow ({_mmss(took)})."))
        else:
            ui.say("  " + ui.green(f"The USB connection works ({_mmss(took)})."))
        if speed:
            ui.say("  " + speed.replace("usb-test: ", "Sent ").replace(", tries: 1", "").replace(", tries:", "; tries needed:"))
        if state["try"] > 1:
            ui.say("  " + ui.bold(f"It needed {state['try']} tries, so this port or cable is not reliable. "
                                  f"Try {USB_TRY_NEXT}."))
        if slow_link:
            _say_slow_usb(ui, "an install")
            ui.say("  Then run the USB test again: it should take about half a minute.")
        ui.say("")
        ui.say("  Nothing was written to your MX5. You can run the test again now, or go")
        ui.say("  on to " + ui.t("the install", "Upgrade") + ": the MX5 can stay in update mode. To use it normally,")
        ui.say("  turn it off and on; it starts as before.")
        return 0
    except (AppAbort, KeyboardInterrupt):
        ui.say("\n  Stopped. Nothing was written to your MX5; turn it off and on and it starts as before.")
        return 1
    except AppError as e:
        return _on_error(ui, logger, e)
    except Exception as e:  # noqa: BLE001
        return _on_unexpected(ui, logger, e, flow="usb-test")
    finally:
        _finish(logger, args)


# --------------------------------------------------------------------------- build helpers
def _build_or_reuse(ui, flex, mx5, build_dir, mode):
    """Build the live/diag image (or reuse a finished one proven by a valid receipt AND the
    current logo), run the full flash gate, and return (img, ref_sha, exp_size)."""
    from . import build as B, recon as R, receipt as RC, stage1 as S1
    # the same rules for both images; only the words differ for the test image
    built = "firmware" if mode == "live" else "test system"
    out_base = os.path.join(build_dir, f"{mode}.img")
    img = out_base + ".rootfs.img"
    # Which Flex Prime the chosen updater is (identified by content when it was chosen). It picks
    # the pins a finished image is compared with below; the build and the flash gate read the
    # version from the updater's contents themselves.
    version = _flex_version_hint(ui, flex)

    def _log_version(how):
        if ui.logger:
            ui.logger.write(f"{mode} image {how}: built from Flex Prime {S1.flex_version_of_image(img) or 'unknown'}"
                            f" (the chosen updater is Flex Prime {version})")

    # reuse?  only with a valid receipt (same installers + code, incl. the logo asset) AND
    # the current logo actually present in the image. The receipt/logo CHECK may fail for all
    # sorts of reasons (fall through to a clean rebuild); but a Ctrl-C at the "Use it?" prompt
    # must STOP, not be mistaken for a check failure that deletes the finished image (item 4).
    reuse_ok = False
    if os.path.isfile(img):
        try:
            ok, _why, _s, _z = RC.check_receipt(img, mode, flex, mx5)
            logo_ok = True
            try:
                S1.assert_logo_swapped(img)
            except Exception:
                logo_ok = False
            reuse_ok = bool(ok and logo_ok)
        except Exception:
            reuse_ok = False  # fall through to a clean rebuild
    if reuse_ok:
        when = _receipt_when(img, mode, flex, mx5)
        # ask OUTSIDE the try: AppAbort / KeyboardInterrupt here must propagate and leave the
        # existing image untouched.
        a = ui.ask_word(f"  A ready {FIRMWARE if mode == 'live' else built} from {when} is here. " +
                        ui.t("Use it? [use/rebuild] ", "Use it, or rebuild? "),
                        ["use", "rebuild"])
        if a == "use":
            ui.say(f"  Using the {built} already built.")
            _log_version("reused (receipt)")
            return img, R.sha256_file(img), os.path.getsize(img)
    elif os.path.isfile(img):
        # No receipt for this version of the tool (a new version always starts without one). The
        # image may still be exactly the known-good firmware: check WHAT IS IN IT against the
        # pinned description (hrpatch/knowngood.py). An exact match needs no build and no gate;
        # anything else is rebuilt and gated as usual. Stop here still means stop.
        from . import knowngood as KG
        if mode in KG.KNOWN_GOOD_BY_VERSION.get(version, {}):
            # The hash is taken BEFORE the check and again after it: only if both are the same
            # is the file that was checked provably the file whose hash goes to the flash (which
            # compares the file with that hash once more right before it writes).
            with Stage(ui, f"Checking the {built} you already built"):
                sha_before = R.sha256_file(img)
                # this version's own pins, never another's (5.2.0: the call it has always been)
                same, why = (KG.check(img, mode) if version == S1.DEFAULT_FLEX_VERSION
                             else KG.check(img, mode, version=version))
                sha_after = R.sha256_file(img)
                if same and sha_after != sha_before:
                    same, why = False, "the image file changed while it was being checked"
            if same:
                a = ui.ask_word(f"  The {built} you already built is identical to the known-good {built}"
                                " (checked). " + ui.t("Use it? [use/rebuild] ", "Use it, or rebuild? "),
                                ["use", "rebuild"])
                if a == "use":
                    ui.say(f"  Using the {built} you already built (checked: identical to the known-good {built}).")
                    _log_version("reused (identical to the known-good image)")
                    return img, sha_before, KG.KNOWN_GOOD_BY_VERSION[version][mode]["size"]
            else:
                ui.say(f"  The {built} already here can't be reused, so it will be built again.")
                if ui.logger:
                    ui.logger.write(f"known-good check: {why}")

    # The installers were already identified by content (deep) when the user chose them, so the
    # versions are confirmed; go straight to the build. The flash gate below rebuilds a reference
    # from scratch and requires a byte-identical tree, which re-proves everything independently.
    cache = os.path.join(build_dir, "cache")
    work = os.path.join(build_dir, "work")
    if os.path.isfile(img):
        try: os.unlink(img)
        except OSError: pass
    try:
        with Stage(ui, "Building"):
            B.build_one(flex, mx5, out_base, mode, swap_logo=True, make_update_img=False,
                        cache_dir=cache, print_timings=False, work=work)
    finally:
        tmpdirs.remove_tree(work)                     # the unpacked updaters: GBs, and only an input
    _prune_cache(cache)
    # build_one wrote out_base + ".rootfs.img" (and a sidecar). Prove it, then receipt.
    try:
        with Stage(ui, f"Checking the {built} is correct"):
            B.assert_stage1_matches_reference(img, flex, mx5, mode, swap_logo=True)
            RC.save_receipt(img, mode, flex, mx5)
    except B.UnsupportedVersionNotVerified as e:
        # An unsupported version (5.1) that is not exactly its pinned known-good image: refused,
        # with no other check to fall back on. The image is removed so it cannot be picked up.
        if ui.logger:
            ui.logger.write(f"Flex Prime {e.version} {mode} image refused: {e.why}")
        for f in (img, img + R.FLASH_SIDECAR_SUFFIX):
            try: os.unlink(f)
            except OSError: pass
        raise AppError(f"Flex Prime {e.version} is unsupported, and the {built} built from it could not be "
                       f"verified with this version of the app. It was not installed.",
                       next_steps=f"Use the official Flex Prime {S1.DEFAULT_FLEX_VERSION} updater instead.")
    _log_version("built and verified")
    return img, R.sha256_file(img), os.path.getsize(img)


def _prune_cache(cache):
    """Keep only the newest cached base image. A new pair of updaters (or a new version of this
    tool) makes a new one, and the old ones would otherwise stay for ever at ~450 MB each."""
    try:
        imgs = sorted((f for f in os.listdir(cache) if f.startswith("base-") and f.endswith(".img")),
                      key=lambda f: os.path.getmtime(os.path.join(cache, f)))
    except OSError:
        return
    for old in imgs[:-1]:
        for f in (old, old + ".json"):
            try: os.unlink(os.path.join(cache, f))
            except OSError: pass


def _receipt_when(img, mode, flex, mx5):
    from . import receipt as RC
    try:
        import json
        p = RC._receipt_path(RC._sha256_file(img))
        return json.load(open(p)).get("created", "earlier")
    except Exception:
        return "earlier"


def _stock_reference(ui, mx5):
    """The pinned stock-rootfs reference for a restore (same trust rule as flash-rootfs)."""
    from . import backup as BK, recon as R
    ref_sha, exp_size = BK.stock_rootfs_sha256(mx5)
    if not R.is_known_stock_rootfs(ref_sha):
        raise AppError("that MX5 installer isn't a recognised official MX5 2.7 updater.",
                       next_steps="Use the official MX5 2.7 updater from HeadRush.")
    return ref_sha, exp_size


STOCK_IMAGE_NAME = "stock.rootfs.img"


def _stock_image_for(mx5, build_dir):
    """Write the stock MX5 rootfs out of the installer so it can be flashed back."""
    from . import backup as BK
    out = os.path.join(build_dir, STOCK_IMAGE_NAME)
    BK.extract_stock_rootfs(mx5, out)
    return out


def _load_unlock(ui, mx5):
    """Read + verify the fastboot unlock code from the user's own installer BEFORE any
    flash prompt (unchanged trust path). Friendly message on failure."""
    from . import recon as R
    try:
        R.load_oem_unlock(mx5)
    except R.FlashError:
        raise AppError("I couldn't read the unlock code from your MX5 installer.",
                       next_steps="Make sure you used the official MX5 2.7 updater, then try again. "
                                  "If it was the Windows version, " + USE_MAC_ZIPS[0].lower() + USE_MAC_ZIPS[1:])


# --------------------------------------------------------------------------- error handling
def _start(flow, args):
    from . import hostos
    hostos.apply_tools_path()                 # bundled tools first, when the desktop app set them
    debug = "--debug" in args
    build_dir = _build_dir(args)
    tmpdirs.remove_tree(os.path.join(build_dir, "work"))                 # left by a run that was killed
    if "--json" in args:
        # The app keeps ALL its temp work inside its own build folder: one place, one drive, the
        # one the free-space check measures, and emptied here even if the last run was killed.
        tmpdirs.use_private_temp(os.path.join(build_dir, "tmp"))
    logdir = os.path.join(build_dir, "logs")
    logpath = os.path.join(logdir, f"{flow}-{time.strftime('%Y%m%d-%H%M%S')}.log")
    logger = Logger(logpath)
    if "--json" in args:                      # the desktop app's screen: same flows, JSON lines
        from .jsonui import JsonUI, guard_stderr
        ui = JsonUI(logger=logger, debug=debug, flow=flow)
        global _stderr_before
        if _stderr_before is None:
            _stderr_before = guard_stderr(ui)
    else:
        ui = UI(logger=logger, debug=debug)
    ui._logpath = logpath
    return ui, logger


_stderr_before = None        # the real stderr while a --json flow has it guarded (jsonui.guard_stderr)


def _finish(logger, args):
    """The last step of every flow, on success, error or Stop: close the log and remove what the
    run made for itself. What stays in the build folder is only what the next run can use: the
    finished firmware with its sidecar, one cached base image, and the logs."""
    global _stderr_before
    if _stderr_before is not None:
        sys.stderr, _stderr_before = _stderr_before, None
    try:
        logger.close()
    finally:
        build_dir = _build_dir(args)
        tmpdirs.remove_tree(os.path.join(build_dir, "work"))
        try: os.unlink(os.path.join(build_dir, STOCK_IMAGE_NAME))    # re-made from the updater each time
        except OSError: pass
        tmpdirs.end_private_temp()


def _on_abort(ui, flow):
    ui.say("\n  Stopped. Nothing was changed on your MX5.")
    suffix = {"install": "", "restore": " restore", "diagnose": " diagnose"}.get(flow, "")
    ui.say("  To pick up where you left off, " + _again(ui, flow, "run: ./mx5-flex" + suffix) + ui.t("", "."))
    return 1


def _on_error(ui, logger, e: AppError):
    ui.say("")
    ui.say("  " + ui.red("Sorry — " + e.message))
    if e.device_written:
        ui.say("  Your MX5 MAY have been changed.")
    if e.next_steps:
        ui.say("  " + e.next_steps)
    ui.say(f"  Details were saved to: {getattr(ui, '_logpath', logger.path)}")
    if ui.debug:
        raise e
    return 1


def _on_unexpected(ui, logger, e, flow):
    logger.write("".join(traceback.format_exception(type(e), e, e.__traceback__)))
    ui.say("")
    ui.say("  " + ui.red("Sorry — something went wrong and I stopped."))
    # Normal flash failures come through _flash_with_timer as an AppError (handled above), so this
    # path is for truly unexpected errors. But one can still arrive AFTER the write has begun (item
    # 7). Once flashing has started we must NEVER promise the MX5 is unchanged.
    if getattr(ui, "_flashing_started", False):
        resume = "./mx5-flex restore" if flow == "restore" else "./mx5-flex"
        ui.say("  The " + ("restore" if flow == "restore" else "install") + " had already started, so "
               "the firmware on your MX5 may be incomplete.")
        ui.say("  Keep it plugged in and in update mode, and " +
               _again(ui, flow, f"run this again: {resume}") + ui.t("", "."))
    else:
        ui.say("  Your MX5 was not changed.")
        ui.say("  You can " + _again(ui, flow, "run this again") + ".")
    ui.say(f"  Details were saved to: {getattr(ui, '_logpath', logger.path)}")
    if ui.debug:
        raise e
    return 1


# --------------------------------------------------------------------------- diagnose
def diagnose(args):
    from . import diagnose as D  # the diagnose flow lives in its own module
    return D.run(args)
