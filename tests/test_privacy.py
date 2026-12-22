"""
Tests for the ONE sanitizer (hrpatch/sanitize.py) and for the places it is applied: the log file,
the terminal screen and the desktop app's JSON events. Logs are attached to public issues and
forum posts, so they must not name the user or carry other USB devices' serial numbers.

No hardware, no libusb, nothing platform-specific: the Windows, macOS and Linux lines below are
text, and every platform's rules are tested on every platform.

Run:  python3 tests/test_privacy.py
"""
import io, json, os, re, shutil, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hrpatch import app as A, jsonui as J, recon as R, sanitize as S

PASSED = 0
def ok(cond, name):
    global PASSED
    if not cond:
        raise AssertionError(name)
    PASSED += 1


# The made-up people and devices in these tests.
WIN_HOME, WIN_SHORT = r"C:\Users\Some One", r"C:\Users\SOMEON~1"
MAC_HOME, LINUX_HOME = "/Users/someone", "/home/someone"
WEBCAM_SERIAL = "5A3B2C1D"                      # a Logitech webcam's serial (its Windows instance ID)
APPLE_KB_SERIAL = "CC2B1234XYZ0AB"              # Apple internal keyboard / trackpad
APPLE_CAM_SERIAL = "CCGB7K042WDDJRLX"           # Apple camera

def win():   return S.Sanitizer(homes=[WIN_HOME, WIN_SHORT])
def mac():   return S.Sanitizer(homes=[MAC_HOME], ignore_case=True)
def linux(): return S.Sanitizer(homes=[LINUX_HOME])


# --------------------------------------------------------------------------- real-shaped lines
# libusb's own debug output as the app captures it ("  | " + line), and the lines around it.
WINDOWS_LINES = [
    # (line, what it must become)
    (r"  | libusb: debug [winusb_get_device_list] ENUM processing USB\VID_046D&PID_08E5" + "\\" + WEBCAM_SERIAL,
     r"  | libusb: debug [winusb_get_device_list] ENUM processing USB\VID_046D&PID_08E5\<id>"),
    (r"  | libusb: debug [winusb_get_device_list] ENUM processing USB\VID_05AC&PID_0274&MI_00\7&2a1b3c4d&0&0000",
     r"  | libusb: debug [winusb_get_device_list] ENUM processing USB\VID_05AC&PID_0274&MI_00\<id>"),
    (r"  | libusb: debug [winusb_get_device_list] ENUM processing USB\VID_05AC&PID_8600" + "\\" + APPLE_CAM_SERIAL,
     r"  | libusb: debug [winusb_get_device_list] ENUM processing USB\VID_05AC&PID_8600\<id>"),
    (r"  | libusb: debug [winusb_get_device_list] ENUM processing USB\ROOT_HUB30\4&1c2d3e4f&0&0",
     r"  | libusb: debug [winusb_get_device_list] ENUM processing USB\ROOT_HUB30\<id>"),
    (r"  | libusb: debug [winusb_get_device_list] ENUM processing HID\VID_05AC&PID_0274&MI_01\8&3b4c5d6e&0&0000",
     r"  | libusb: debug [winusb_get_device_list] ENUM processing HID\VID_05AC&PID_0274&MI_01\<id>"),
    ("  | libusb: debug [get_api_type] (bus: 1, addr: 7, depth: 1, port: 3): '\\\\?\\USB#VID_05AC&PID_0274#" + APPLE_KB_SERIAL
     + "#{a5dcbf10-6530-11d2-901f-00c04fb951ed}'",
     "  | libusb: debug [get_api_type] (bus: 1, addr: 7, depth: 1, port: 3): '\\\\?\\USB#VID_05AC&PID_0274#<id>"
     "#{a5dcbf10-6530-11d2-901f-00c04fb951ed}'"),
    (r"  | libusb: debug [winusb_get_device_list] ENUM processing USBSTOR\DISK&VEN_HEADRUSH&PROD_MX5&REV_0414\0123456789AB&0",
     r"  | libusb: debug [winusb_get_device_list] ENUM processing USBSTOR\DISK&VEN_HEADRUSH&PROD_MX5&REV_0414\<id>"),
    ("OK       libusb loads and starts: \\\\?\\C:\\Users\\Some One\\AppData\\Local\\MX5-flex\\tools\\libusb-1.0.dll",
     "OK       libusb loads and starts: %USERPROFILE%\\AppData\\Local\\MX5-flex\\tools\\libusb-1.0.dll"),
    (r"  Drag in either updater, or choose it: C:\Users\Some One\Desktop\HeadRush MX5 2.7 Firmware Updater - Win.exe.zip",
     r"  Drag in either updater, or choose it: %USERPROFILE%\Desktop\HeadRush MX5 2.7 Firmware Updater - Win.exe.zip"),
]
MACOS_LINES = [
    ("  | libusb: debug [darwin_get_cached_device] finding cached device for sessionID 0x1100000a5ac8600",
     None),                                                                     # nothing personal: unchanged
    ('  | "USB Serial Number" = "' + APPLE_KB_SERIAL + '"', '  | "USB Serial Number" = "<id>"'),
    ('    | |   "kUSBSerialNumberString" = "' + APPLE_CAM_SERIAL + '"', '    | |   "kUSBSerialNumberString" = "<id>"'),
    ("          Serial Number: " + APPLE_KB_SERIAL, "          Serial Number: <id>"),
    ('      "serial_num" : "' + APPLE_CAM_SERIAL + '",', '      "serial_num" : "<id>",'),
    ("  | libusb: debug [process_new_device] IOService:/AppleARMPE/arm-io@10F00000/AppleT810xIO/usb-drd0@2280000/"
     "Apple Internal Keyboard / Trackpad@01100000",
     "  | libusb: debug [process_new_device] IOService:/<id>"),
    ("  Details were saved to: /Users/someone/Library/Application Support/net.smallsignals.mx5flex/build/logs/install-1.log",
     "  Details were saved to: ~/Library/Application Support/net.smallsignals.mx5flex/build/logs/install-1.log"),
    ("  Saved to: /users/Someone/MX5 backup 2026-12-22", "  Saved to: ~/MX5 backup 2026-12-22"),      # case does not matter on a Mac
]
LINUX_LINES = [
    ("  | libusb: debug [linux_enumerate_device] busnum 1 devaddr 3 session_id 259", None),
    ("usb 1-1: New USB device strings: Mfr=1, Product=2, SerialNumber=3", None),  # descriptor indexes, not a serial
    ("usb 1-1: SerialNumber: " + WEBCAM_SERIAL, "usb 1-1: SerialNumber: <id>"),
    ("  iSerial                 3 " + WEBCAM_SERIAL, "  iSerial                 3 <id>"),
    ("E: ID_SERIAL_SHORT=" + WEBCAM_SERIAL, "E: ID_SERIAL_SHORT=<id>"),
    ('    ATTRS{serial}=="' + WEBCAM_SERIAL + '"', '    ATTRS{serial}=="<id>"'),
    ("/dev/disk/by-id/usb-Logitech_Webcam_" + WEBCAM_SERIAL + "-0:0 -> ../../sdb", "/dev/disk/by-id/<id> -> ../../sdb"),
    ("/sys/bus/usb/devices/1-1/serial: " + WEBCAM_SERIAL, "/sys/bus/usb/devices/1-1/serial: <id>"),
    ("Kernel command line: console=ttyS2 androidboot.serialno=HR0123456789 root=/dev/mmcblk1p7",
     "Kernel command line: console=ttyS2 androidboot.serialno=<id> root=/dev/mmcblk1p7"),
    ("  Details were saved to: /home/someone/mx5-flex/build/logs/install-1.log",
     "  Details were saved to: ~/mx5-flex/build/logs/install-1.log"),
]

def test_real_shaped_lines_from_windows_macos_and_linux():
    for name, clean, lines in (("Windows", win(), WINDOWS_LINES), ("macOS", mac(), MACOS_LINES), ("Linux", linux(), LINUX_LINES)):
        for line, want in lines:
            got = clean(line)
            ok(got == (line if want is None else want), f"{name}: {line!r} -> {got!r}")
            ok(clean(got) == got, f"{name}: cleaning twice changes nothing more: {got!r}")
    for serial in (WEBCAM_SERIAL, APPLE_KB_SERIAL, APPLE_CAM_SERIAL):
        everything = "\n".join(c(l) for c, ls in ((win(), WINDOWS_LINES), (mac(), MACOS_LINES), (linux(), LINUX_LINES)) for l, _ in ls)
        ok(serial not in everything, f"no line still carries the serial {serial}")


def test_vid_and_pid_survive():
    """VID and PID say what kind of device it is, not whose: they must stay, in every form."""
    for line in (r"ENUM processing USB\VID_046D&PID_08E5" + "\\" + WEBCAM_SERIAL,
                 r"HID\VID_05AC&PID_0274&MI_01\8&3b4c5d6e&0&0000",
                 "'\\\\?\\USB#VID_0763&PID_5017#" + "ABC123" + "#{a5dcbf10-6530-11d2-901f-00c04fb951ed}'"):
        got = win()(line)
        vp = re.findall(r"VID_[0-9A-F]{4}&PID_[0-9A-F]{4}(?:&MI_[0-9A-F]{2})?", line)
        ok(vp and all(v in got for v in vp) and got.count("<id>") == 1, f"VID/PID kept, instance masked: {got!r}")
    for line in ("device: USB speed high (480 Mbit/s, USB 2); fastboot interface 0 claimed; endpoints: 0x81 IN bulk wMaxPacketSize 512",
                 "idVendor=0763, idProduct=5017, bcdDevice= 4.14", "Bus 001 Device 004: ID 0763:5017 HeadRush MX5",
                 "USB disk, VID:PID 0763:5017, 1048576 bytes, read-only/removable",
                 "(bootloader) version-bootloader: 0.4", "serialno: <serial>", "$ fastboot oem <unlock>",
                 "ff1a0000.serial: ttyS2 at MMIO 0xff1a0000 (irq = 33, base_baud = 1500000) is a 16550A",
                 "Serial: 8250/16550 driver, 4 ports, IRQ sharing disabled", "U: Uniq=",
                 "  Building ... done (0:39)", "C:\\Users\\Public\\Desktop\\x", "/Users/Shared/x"):
        for clean in (win(), mac(), linux()):
            ok(clean(line) == line, f"nothing personal here, so nothing changes: {line!r} -> {clean(line)!r}")


def test_home_folder_in_every_spelling():
    w = win()
    forms = {
        "back slashes": r"C:\Users\Some One\Desktop\x.zip",
        "forward slashes": "C:/Users/Some One/Desktop/x.zip",
        "the \\\\?\\ prefix": "\\\\?\\C:\\Users\\Some One\\Desktop\\x.zip",
        "lower case": r"c:\users\some one\Desktop\x.zip",
        "upper case": r"C:\USERS\SOME ONE\Desktop\x.zip",
        "the 8.3 short name": r"C:\Users\SOMEON~1\Desktop\x.zip",
        "a short name this computer did not report": r"C:\Users\SOMEON~2\Desktop\x.zip",
        "doubled back slashes (a Python repr, JSON)": "C:\\\\Users\\\\Some One\\\\Desktop\\\\x.zip",
        "the prefix, doubled": "\\\\\\\\?\\\\C:\\\\Users\\\\Some One\\\\Desktop\\\\x.zip",
        "another account's folder": r"C:\Users\Other Person\Desktop\x.zip",
    }
    for name, path in forms.items():
        got = w(f"chose {path!s} ok")
        ok(got.startswith("chose %USERPROFILE%") and "Desktop" in got and got.endswith("x.zip ok"), f"{name}: {got!r}")
        ok(not S.find_personal(got, homes=[WIN_HOME, WIN_SHORT]) and "some one" not in got.lower() and "someon~" not in got.lower()
           and "other person" not in got.lower(), f"{name}: nothing of the name is left: {got!r}")
    ok(w(r"C:\Users\Some Oneself\x") == r"%USERPROFILE%\x", "a longer name is its own account, replaced as a whole")
    ok(w("the folder C:\\Users\\Some One.") == "the folder %USERPROFILE%.", "the home folder itself, at the end of a sentence")
    m = mac()
    ok(m("/Users/someone/Downloads/x.zip") == "~/Downloads/x.zip" and m("/Users/someone") == "~", "macOS home")
    ok(m("/Users/someoneelse/x") == "~/x" and m("/Volumes/Users/someone/x") == "/Volumes/Users/someone/x",
       "another account is replaced too; a folder that only looks alike deeper down is not")
    l = linux()
    ok(l("/home/someone/x and /home/someone") == "~/x and ~", "Linux home")
    ok(l("/data/home/someone/x") == "/data/home/someone/x", "not the home folder: left alone")
    ok(l("/home/Someone/x") == "~/x", "another spelling is another account on Linux, and is replaced as one")
    # a home folder outside the standard place is found because this computer told us where it is
    odd = S.Sanitizer(homes=[r"D:\Profiles\Some One", "/srv/people/someone"])
    ok(odd(r"D:\Profiles\Some One\x and d:/profiles/some one/y") == r"%USERPROFILE%\x and %USERPROFILE%/y", "a Windows home elsewhere")
    ok(odd("/srv/people/someone/x") == "~/x", "a home elsewhere")


def test_this_computers_home_folders_are_found():
    env = {"USERPROFILE": r"C:\Users\Some One", "HOMEDRIVE": "D:", "HOMEPATH": r"\Profiles\Some One", "HOME": "/home/someone"}
    homes = S.detect_homes(environ=env, platform="win32")
    ok(set(homes) == {r"C:\Users\Some One", r"D:\Profiles\Some One", "/home/someone"}, f"from the environment: {homes}")
    ok(S.detect_homes(environ={}, platform="linux") == [], "nothing set: nothing to look for, and no error")
    real = S.detect_homes()
    ok(os.path.expanduser("~") in real, f"this computer's own home folder is found: {real}")
    here = os.path.join(os.path.expanduser("~"), "some folder", "x.log")
    got = S.sanitize(f"saved to {here}")
    ok(os.path.expanduser("~") not in got and ("~" in got or "%USERPROFILE%" in got), f"and removed by the default sanitizer: {got!r}")
    if os.name == "nt":                                    # the 8.3 short name, where this computer has one
        for alt in S._windows_short_and_long(os.path.expanduser("~")):
            ok(alt.lower() not in S.sanitize("x " + alt + "\\y").lower(), f"short/long form removed: {alt!r}")


def test_sanitizer_never_raises_and_leaves_plain_text_alone():
    s = win()
    for odd in ("", None, 5, b"bytes", "\ud800", "x" * 200000, "\\" * 5000, "USB\\" * 2000, "serial=" * 3000):
        try:
            s(odd); ok(True, "no error")
        except Exception as e:                                # noqa: BLE001
            ok(False, f"the sanitizer raised on {type(odd).__name__}: {e}")
    plain = "  Sending to your MX5 ... 42% (try 2 of 3)"
    ok(s(plain) is not None and s(plain) == plain, "an ordinary line is unchanged")


# --------------------------------------------------------------------------- where it is applied
class _Home:
    """with _Home(folder, *more): the sanitizer for 'this computer' treats `folder` as the home."""
    def __init__(self, *homes, ignore_case=False): self.homes, self.ic = homes, ignore_case
    def __enter__(self):
        self.saved = S._default
        S._default = S.Sanitizer(homes=list(self.homes), ignore_case=self.ic)
    def __exit__(self, *exc):
        S._default = self.saved


def _ui(answers, logger=None):
    out = io.StringIO()
    inp = io.StringIO("".join(json.dumps(a) + "\n" for a in answers))
    return J.JsonUI(flow="install", stdin=inp, stdout=out, logger=logger), out

def _events(out):
    return [json.loads(l) for l in out.getvalue().splitlines()]


def test_a_whole_simulated_install_log_has_no_home_path_and_no_instance_id():
    """An install as the tester ran it, on Windows: updaters chosen from their Desktop, the app's
    own libusb in their AppData, a libusb debug block listing every USB device on the computer. The
    log file and everything on the screen must come out with no home path in any spelling and no
    unmasked instance ID; the MX5's serial and the unlock code stay masked exactly as before."""
    work = tempfile.mkdtemp(prefix="hr privacy ")
    mx5_serial, unlock = "HR0123456789AB", "0123456789abcdef0123456789abcdef"
    flex = WIN_HOME + r"\Desktop\HeadRush Flex Prime 5.2.0 Firmware Updater - Win.exe"
    mx5 = WIN_HOME + r"\Desktop\HeadRush MX5 2.7 Firmware Updater - Win.exe.zip"
    dll = "\\\\?\\" + WIN_HOME + r"\AppData\Local\MX5-flex\tools\libusb-1.0.dll"
    saved_isfile, saved_unlock = os.path.isfile, R._loaded_oem_unlock
    try:
        with _Home(WIN_HOME, WIN_SHORT):
            logger = A.Logger(os.path.join(work, "logs", "install.log"))
            R._loaded_oem_unlock = unlock
            ui, out = _ui([{"id": 1, "answer": "yes"}, {"id": 2, "answer": flex}, {"id": 3, "answer": mx5},
                           {"id": 4, "answer": WIN_SHORT + r"\Desktop\missing.zip"}, {"id": 5, "answer": mx5}], logger)
            ui.register_secret(mx5_serial)
            os.path.isfile = lambda p: p in (flex, mx5) or saved_isfile(p)
            # the screen transcript: the first step, the two updaters, a file that is not there
            ok(A._confirm_headrush_updater_ran(ui), "the first step is answered yes")
            ok(ui.ask_path("  Drag in either updater, or choose it: ", "installer") == flex, "the path itself is untouched")
            ok(ui.ask_path("  Now drag in the MX5 2.7 updater, or choose it: ", "installer") == mx5, "the path itself is untouched")
            ok(ui.ask_path("  Again: ", "installer") == mx5, "a wrong path is reported, then the right one is taken")
            ui.say(f"  Saved to: {WIN_HOME}\\MX5 backup 2026-12-22")
            ui.status(f"  Checking {mx5} ... 0:03")
            print_guard = J._StdoutGuard(ui._emit)                 # a lower layer's print()
            print_guard.write(f"  [gate] reference built in {WIN_SHORT}\\AppData\\Local\\Temp\\hrs1gate-1\n")
            # the fastboot transcript, the USB details and the libusb debug block, as _flash_with_timer logs them
            transcript = [
                ("getvar serialno", f"serialno: {mx5_serial}\nFinished. Total time: 0.001s\n[fastboot exit code: 0]"),
                (f"oem {unlock}", "OKAY\n[fastboot exit code: 0]"),
                ("flash rootfs: USB details", "\n".join([
                    f"libusb 1.0.27.11882 loaded from {dll}",
                    "device: USB speed high (480 Mbit/s, USB 2); fastboot interface 0 claimed; endpoints: "
                    "0x81 IN bulk wMaxPacketSize 512, 0x01 OUT bulk wMaxPacketSize 512; using OUT 0x01, IN 0x81",
                    "libusb debug output (412 lines, the first 150 and last 350 kept):"]
                    + [l for l, _ in WINDOWS_LINES]
                    + [r"  | libusb: debug [winusb_get_device_list] ENUM processing USB\VID_0763&PID_5016" + "\\" + mx5_serial])),
            ]
            for cmd, text in transcript:
                logger.write(f"$ fastboot {R._mask_unlock(cmd)}\n{text}")
            # an error message that names a file
            A._on_error(ui, logger, A.AppError(f"I couldn't open {flex}.", next_steps=f"Look in {WIN_HOME}\\Desktop."))
            logger.close()
        log = open(logger.path, encoding="utf-8").read()
        events = _events(out)
        screen = "\n".join(e.get("text", "") for e in events if e["event"] != "hello")
        for what, text in (("the log file", log), ("the screen", screen)):
            low = text.lower()
            ok("some one" not in low and "someon~1" not in low, f"{what}: the user name is nowhere")
            ok(S.find_personal(text, homes=[WIN_HOME, WIN_SHORT]) == [], f"{what}: no home path, no unmasked instance ID: "
               f"{S.find_personal(text, homes=[WIN_HOME, WIN_SHORT])[:3]}")
            ok(not re.search(r"[A-Za-z]:[\\/]+Users[\\/]", text), f"{what}: no C:\\Users\\ path at all")
            ok(mx5_serial not in text and unlock not in text, f"{what}: the MX5's serial and the unlock code are still masked")
        for serial in (WEBCAM_SERIAL, APPLE_KB_SERIAL, APPLE_CAM_SERIAL, "7&2a1b3c4d&0&0000", "0123456789AB&0"):
            ok(serial not in log, f"the log: another device's instance ID is gone ({serial})")
        ok("%USERPROFILE%\\Desktop\\HeadRush MX5 2.7 Firmware Updater - Win.exe.zip" in log
           and "%USERPROFILE%\\AppData\\Local\\MX5-flex\\tools\\libusb-1.0.dll" in log, "the log still says WHICH file, relative to the home folder")
        ok(r"USB\VID_046D&PID_08E5\<id>" in log and r"USB\VID_05AC&PID_0274&MI_00\<id>" in log
           and r"USB\VID_0763&PID_5016\<id>" in log, "VID and PID survive in the libusb debug block")
        ok("serialno: <serial>" in log and ("$ fastboot " + R._mask_unlock(f"oem {unlock}")) in log
           and "<" in R._mask_unlock(f"oem {unlock}"), "the serial and unlock masks exactly as before")
        ok("USB speed high (480 Mbit/s, USB 2)" in log and "wMaxPacketSize 512" in log, "the useful USB details are untouched")
        ok("%USERPROFILE%\\MX5 backup 2026-12-22" in screen and "couldn't find that installer" in screen
           and "I couldn't open %USERPROFILE%\\Desktop\\HeadRush Flex Prime" in screen, "the screen still makes sense")
        ok(any(e["event"] == "log" and "%USERPROFILE%" in e["text"] for e in events), "a stray print from a lower layer is cleaned too")
        ok(events[0]["event"] == "hello" and events[0]["log"] == logger.path,
           "the one real path on the wire is hello.log: the window never shows it, it hands it to the system to reveal the file")
    finally:
        os.path.isfile, R._loaded_oem_unlock = saved_isfile, saved_unlock
        shutil.rmtree(work, ignore_errors=True)


def test_terminal_screen_and_stderr_are_sanitized_too():
    work = tempfile.mkdtemp(prefix="hr privacy ")
    old_out, old_err = sys.stdout, sys.stderr
    try:
        with _Home(MAC_HOME, ignore_case=True):
            logger = A.Logger(os.path.join(work, "t.log"))
            sys.stdout = buf = io.StringIO()
            ui = A.UI(logger=logger)
            ui.say(f"  Saved to: {MAC_HOME}/MX5 backup")
            ui.say('  "USB Serial Number" = "' + APPLE_KB_SERIAL + '"')
            sys.stdout = old_out
            ok("someone" not in buf.getvalue() and "~/MX5 backup" in buf.getvalue() and APPLE_KB_SERIAL not in buf.getvalue(),
               f"the terminal screen: {buf.getvalue()!r}")
            # --json: stderr goes through the guard for the length of the flow, and is put back after
            sys.stdin, sys.stdout = io.StringIO(""), io.StringIO()
            wire = sys.stdout
            try:
                ui2, lg2 = A._start("usb-test", ["--json", "--build-dir", work])
                ok(sys.stderr is not old_err, "stderr is guarded while the flow runs")
                sys.stderr.write(f'  File "{MAC_HOME}/src/mx5-flex/hrpatch/app.py", line 1, in install\n')
                A._finish(lg2, ["--json", "--build-dir", work])
            finally:
                sys.stdin, sys.stdout = sys.__stdin__, old_out
            ok(sys.stderr is old_err, "and put back when the flow ends")
            ev = [json.loads(l) for l in wire.getvalue().splitlines() if l.strip()]
            line = next(e["text"] for e in ev if e["event"] == "log")
            ok("someone" not in line and '"~/src/mx5-flex/hrpatch/app.py"' in line, f"a traceback line on stderr: {line!r}")
            logger.close()
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        shutil.rmtree(work, ignore_errors=True)


def test_everything_written_or_shown_goes_through_the_one_sanitizer():
    """A scan of the engine, so a new way of writing to the log or the screen cannot skip it."""
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hrpatch")
    app = open(os.path.join(root, "app.py"), encoding="utf-8").read()
    jsn = open(os.path.join(root, "jsonui.py"), encoding="utf-8").read()
    logger = app.split("class Logger:", 1)[1].split("\nclass UI:", 1)[0]
    ok("sanitize.sanitize(s)" in logger and "self._fh.write(self._mask(text)" in logger and logger.count("self._fh.write(") == 1,
       "the log file has one write, and it masks and sanitizes")
    ok("R._mask_unlock(str(text))" in logger and 's.replace(sec, "<serial>")' in logger, "<unlock> and <serial> masking is still there")
    ui = app.split("\nclass UI:", 1)[1].split("\ndef _isatty", 1)[0]
    ok("print(self.scrub(msg) if msg else msg)" in ui and ui.count("print(") == 1, "the terminal screen has one print, through scrub")
    emit = jsn.split("    def _emit(self, obj):", 1)[1].split("\n    # ----", 1)[0]
    ok('self.scrub(obj["text"])' in emit and "self._wire_out.write(" in emit and jsn.count("self._wire_out.write(") == 1,
       "the app's wire has one write, and every text on it is scrubbed first")
    ok(set(J.JsonUI._TEXT_EVENTS) == {"say", "status", "prompt", "log"}, "every event that carries words")
    # no other module opens the log or prints around the UI in the plain-language flows
    for name in ("diagnose.py", "sounds_backup.py"):
        src = open(os.path.join(root, name), encoding="utf-8").read()
        ok("print(" not in src, f"{name} never prints around the screen")
    diag = open(os.path.join(root, "diagnose.py"), encoding="utf-8").read()
    ok("return logger.scrub(" in diag.split("def shareable_text", 1)[1].split("\ndef ", 1)[0],
       "the saved report file is scrubbed as a whole")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok  ", name)
    print(f"\n{PASSED} checks passed")
