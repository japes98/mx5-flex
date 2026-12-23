"""
Tests for the desktop-app seams: the JSON-lines screen, the platform adapter, and the libusb
fastboot transport (against a simulated device — no hardware, no libusb needed).

Run:  python3 tests/test_desktop.py
"""
import io, json, os, shutil, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from hrpatch import app as A, jsonui as J, hostos as H, fastboot_usb as F, recon as R

WINDOWS = os.name == "nt"
# The ONLY parts of these tests Windows may leave out, each with its reason. They are printed at the
# end of a Windows run; nothing is ever left out on macOS or Linux. (The whole-test list for the
# main suite is WINDOWS_SKIPS in tests/test_roundtrip.py.)
WINDOWS_PART_SKIPS = {
    "names_with_quote_or_backslash":
        'Windows cannot have a file whose name contains " or \\, so those two names are left out',
    "terminal_drag_in_forms":
        "terminal only: a path dragged into a terminal (backslash-escaped spaces)",
}
_SKIPPED_PARTS = []
def windows_only_skip(key):
    """True on Windows for a part named in WINDOWS_PART_SKIPS (and it is recorded). False elsewhere."""
    assert key in WINDOWS_PART_SKIPS, key
    if WINDOWS:
        if key not in _SKIPPED_PARTS:
            _SKIPPED_PARTS.append(key)
        return True
    return False

# Scratch folders of single tests are removed when the run ends, whatever happened in between:
# nothing may be left in the system's temp folder (desktop/ci/smoke.py checks that folder too).
_SCRATCH = []
def _remove_scratch():
    import gc
    gc.collect()                                           # a log file still held open (Windows)
    for p in _SCRATCH:
        shutil.rmtree(p, ignore_errors=True)
        try:
            if os.path.isfile(p): os.unlink(p)
        except OSError:
            pass
__import__("atexit").register(_remove_scratch)

def _scratch(prefix):
    d = tempfile.mkdtemp(prefix=prefix)
    _SCRATCH.append(d)
    return d


PASSED = 0
def ok(cond, name):
    global PASSED
    if not cond:
        raise AssertionError(name)
    PASSED += 1


# --------------------------------------------------------------------------- JSON screen
def _ui(answers):
    out = io.StringIO()
    inp = io.StringIO("".join(json.dumps(a) + "\n" for a in answers))
    return J.JsonUI(flow="install", stdin=inp, stdout=out), out

def _as_shown(text):
    """`text` as the screen and the log show it: through the one sanitizer (hrpatch/sanitize.py).
    A temp folder is inside the home folder on Windows, so a path the engine shows there starts
    with %USERPROFILE%."""
    from hrpatch import sanitize
    return sanitize.sanitize(text)

def _events(out):
    return [json.loads(l) for l in out.getvalue().splitlines()]

def test_say_spans_and_hello():
    ui, out = _ui([])
    ui.say("  " + ui.green("MX5 2.7 - OK") + " and " + ui.bold("bold"))
    ev = _events(out)
    ok(ev[0]["event"] == "hello" and ev[0]["v"] == 1 and ev[0]["flow"] == "install", "hello")
    ok(ev[1] == {"v": 1, "event": "say", "text": "  MX5 2.7 - OK and bold",
                 "spans": [[2, 14, "green"], [19, 23, "bold"]]}, "spans")
    ok("\x1b" not in out.getvalue() and "\ue000" not in out.getvalue(), "no escapes on the wire")

def test_ask_word_is_decided_by_base_class():
    ui, out = _ui([{"id": 1, "answer": ""}, {"id": 2, "answer": "nonsense"}, {"id": 3, "answer": "BACKUP"}])
    ok(ui.ask_word('Type "backup" or "skip": ', ["backup", "skip"]) == "backup", "word accepted case-insensitively")
    prompts = [e for e in _events(out) if e["event"] == "prompt"]
    ok(len(prompts) == 3 and prompts[0]["kind"] == "word" and prompts[0]["accept"] == ["backup", "skip"], "prompt meta")

def test_flash_confirmation_is_exact():
    for answer, want in (("FLASH", True), ("flash", False), ("FLASH ", True), ("yes", False)):
        ui, out = _ui([{"id": 1, "answer": answer}])
        ok(ui.ask_exact("Type FLASH to install: ", "FLASH") is want, f"exact {answer!r}")
    ui, out = _ui([{"id": 1, "answer": ""}, {"id": 2, "answer": "FLASH"}])
    ok(ui.ask_exact("Type FLASH: ", "FLASH") is True, "empty re-asks")
    ok([e for e in _events(out) if e["event"] == "prompt"][0]["word"] == "FLASH", "exact meta")

def test_abort_and_eof_and_stale_answers():
    for answers in ([{"abort": True}], []):
        ui, _ = _ui(answers)
        try:
            ui.ask_exact("Type FLASH: ", "FLASH"); ok(False, "should abort")
        except A.AppAbort:
            ok(True, "abort")
    # an answer carrying the wrong id (a late click) must NOT be taken as the FLASH confirmation
    ui, _ = _ui([{"id": 99, "answer": "FLASH"}, "junk", {"id": 1, "answer": "no"}])
    ok(ui.ask_exact("Type FLASH: ", "FLASH") is False, "stale id ignored")

def test_paths_survive_backslashes_spaces_and_quotes():
    d = _scratch("hrtmp-")
    names = ["plain.zip", "with space.zip", "it's.zip"]
    if not windows_only_skip("names_with_quote_or_backslash"):
        names += ['quo"te.zip', "back\\slash.zip", "both'\".zip"]
    for name in names:
        p = os.path.join(d, name)
        open(p, "w").close()
        ui, _ = _ui([{"id": 1, "answer": p}])
        ok(ui.ask_path("Drag in: ", "installer") == p, f"path {name!r}")
    ok(A._clean_path(J._quote_for_clean_path("C:\\Users\\jp\\MX5 2.7.zip")) == "C:\\Users\\jp\\MX5 2.7.zip", "windows path")

WINDOWS_PATH = "C:\\Users\\Some One\\Downloads\\x.exe"

def test_windows_path_reaches_the_engine_unchanged():
    """What the Windows file chooser hands over (backslashes, a space in the user name) must come
    out of the app's prompt exactly as it went in, on every platform: nothing un-escaped, nothing
    split. The answer travels as one JSON line, as the app sends it."""
    ok(WINDOWS_PATH == r"C:\Users\Some One\Downloads\x.exe", "the path under test")
    asked = []
    real_isfile = os.path.isfile
    os.path.isfile = lambda p: (asked.append(p) or True) if p == WINDOWS_PATH else real_isfile(p)
    try:
        for what in ("installer", "file"):
            ui, out = _ui([{"id": 1, "answer": WINDOWS_PATH}])
            got = ui.ask_path("Choose: ", what)
            ok(got == WINDOWS_PATH, f"prompt for a {what}: path returned unchanged, got {got!r}")
            ok(not any("couldn't find" in e.get("text", "") for e in _events(out)), "accepted first time")
    finally:
        os.path.isfile = real_isfile
    ok(asked == [WINDOWS_PATH, WINDOWS_PATH], f"the engine looked for exactly that path: {asked!r}")
    # the same through a real file: a folder with a space, the platform's own separators
    d = tempfile.mkdtemp(prefix="Some One ")
    try:
        p = os.path.join(d, "Down loads", "x.exe"); os.makedirs(os.path.dirname(p)); open(p, "w").close()
        ui, _ = _ui([{"id": 1, "answer": p}])
        ok(ui.ask_path("Choose: ", "installer") == p, "a real file under a folder with a space")
        if WINDOWS:
            ok("\\" in p and p[1:3] == ":\\", "and that was a real Windows path")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # the terminal's un-escaping would have damaged it; the app must never take that route
    ok(A._clean_path(WINDOWS_PATH) != WINDOWS_PATH, "unquoted, the terminal rule would eat the backslashes")

def test_critical_event_when_flashing_starts():
    ui, out = _ui([])
    ok(getattr(ui, "_flashing_started", False) is False, "not flashing")
    ui._flashing_started = True
    ok(ui._flashing_started is True, "flag readable")
    ok({"v": 1, "event": "critical", "on": True} in _events(out), "critical event")

def test_stdout_guard_wraps_stray_prints():
    seen = []
    g = J._StdoutGuard(seen.append)
    g.write("  [gate] checking"); g.write(" files\nnext"); g.write("\n")
    ok(seen == [{"event": "log", "text": "  [gate] checking files"}, {"event": "log", "text": "next"}], "guard")


# --------------------------------------------------------------------------- platform adapter
def test_hostos_backend_and_tools_path():
    old = dict(os.environ)
    try:
        os.environ.pop("HRPATCH_FASTBOOT", None)
        ok(H.fastboot_backend() == "exe", "default is Google's fastboot")
        os.environ["HRPATCH_FASTBOOT"] = "LibUSB"
        ok(H.fastboot_backend() == "libusb", "libusb selectable")
        os.environ["HRPATCH_FASTBOOT"] = "something-else"
        ok(H.fastboot_backend() == "exe", "unknown falls back to the proven default")
        d = _scratch("hrtmp-")
        os.environ["HRPATCH_TOOLS_DIR"] = d
        H._path_applied = False
        H.apply_tools_path()
        ok(os.environ["PATH"].split(os.pathsep)[0] == d, "tools dir first on PATH")
        cands = H.libusb_candidates()
        ok(cands and all(os.path.dirname(c) == d and os.path.isabs(c) for c in cands),
           f"in the app only the bundled libusb is tried, by its full path: {cands}")
        os.environ["HRPATCH_LIBUSB"] = os.path.join(tempfile.gettempdir(), "another-libusb")
        ok(H.libusb_candidates() == cands, "and no setting points the app at another copy")
        os.environ.pop("HRPATCH_TOOLS_DIR")
        term = H.libusb_candidates()
        ok(term[0] == os.environ["HRPATCH_LIBUSB"] and any(not os.path.isabs(c) for c in term),
           f"the terminal tool still looks where it always did: {term}")
    finally:
        os.environ.clear(); os.environ.update(old); H._path_applied = False

def test_headrush_drive_detection_unchanged_for_folder_volumes():
    from hrpatch import sounds_backup as BK
    root = _scratch("hrtmp-")
    for vol, folders in (("HEADRUSH", BK.FOLDER_MARKERS), ("HeadRush 2", ("Rigs",)), ("USB", BK.FOLDER_MARKERS)):
        for f in folders:
            os.makedirs(os.path.join(root, vol, f))
    ok(BK.find_headrush_drives([root]) == [os.path.join(root, "HEADRUSH")], "name AND folders")


# --------------------------------------------------------------------------- libusb transport
class FakeMX5:
    """A simulated fastboot device speaking the wire protocol, recording every command."""
    def __init__(self, max_download=0x70000000, fail_flash=False, info=("unlocking",), *,
                 fail_oem=False, fail_reboot=False, serial="SER0001", locked=False, **vars_override):
        self.vars = {"version-bootloader": "0.4", "power-source": "ac",
                     "max-download-size": f"0x{max_download:08x}", "partition-type:rootfs": "ext4"}
        for k, v in vars_override.items():              # e.g. bootloader="0.3"; None = not implemented
            name = {"bootloader": "version-bootloader", "power": "power-source",
                    "ptype": "partition-type:rootfs", "maxdl": "max-download-size"}[k]
            if v is None: self.vars.pop(name)
            else: self.vars[name] = v
        self.cmds, self.replies, self.expect, self.data = [], [], 0, b""
        self.flashed, self.fail_flash, self.info = None, fail_flash, info
        self.fail_oem, self.fail_reboot, self.serial = fail_oem, fail_reboot, serial
        # locked: as the MX5's bootloader 0.4 is after power-on: download: and flash: are answered
        # with "permission denied" until the unlock (any accepted oem command) has been received.
        self.locked = locked
        # USB faults, for the download tests. stall = {n: times}: the n-th data write of a download
        # (1-based, counted per download) fails `times` times with LIBUSB_ERROR_PIPE; "command" fails
        # the download: command itself. stall_always: every data write fails. die_on_flash_reply:
        # the link breaks after flash:<part> was received. reset_works: a reset puts the device
        # back to waiting for a command (macOS, Linux); without it only finishing the download does.
        self.stall, self.stall_always, self.die_on_flash_reply = {}, False, False
        self.reset_works, self.n_data, self.halted, self.recover_calls = False, 0, False, []
        self.downloads = 0
        # the restart: silent_reboot = no answer to `reboot` (a device that restarts at once may
        # never send its OKAY); leaves_on_reboot = it then drops off USB, as a restarting MX5 does.
        self.silent_reboot, self.leaves_on_reboot, self.read_waits = False, False, []
        # hang_close: "always", or "after reboot": closing the device never comes back (as a libusb
        # call can do while the device is leaving). Set .let_go to end the stuck calls after a test.
        self.hang_close, self.let_go, self.stuck_closes = None, threading.Event(), 0
    def close(self):
        if self.hang_close == "always" or (self.hang_close == "after reboot" and "reboot" in self.cmds):
            self.stuck_closes += 1
            self.let_go.wait()
    def clear_halt(self):
        self.recover_calls.append("clear_halt"); self.halted = False
        return "clear_halt -> 0 (ok)"
    def reset(self):
        self.recover_calls.append("reset")
        if self.reset_works:
            self.expect, self.replies, self.halted = 0, [], False
        return "reset_device -> 0 (ok)"
    def verbs(self):
        """What reached the device, as fastboot verbs (getvar / oem / download / flash / reboot)."""
        return [c.split(":")[0].split(" ")[0] for c in self.cmds]
    def _pipe_error(self):
        self.halted = True
        return F.UsbError("USB write failed", -9, "LIBUSB_ERROR_PIPE")
    def write(self, data, timeout):
        if self.halted:
            raise self._pipe_error()
        if self.expect:
            is_filler = not any(data)                   # all zeros: a recovery, not counted as an image piece
            if self.stall_always:                       # a port that cannot send data at all
                raise self._pipe_error()
            if not is_filler:
                self.n_data += 1
                if self.stall.get(self.n_data, 0) > 0:
                    self.stall[self.n_data] = self.stall.get(self.n_data, 0) - 1
                    raise self._pipe_error()
            take = data[:self.expect]                   # what is left over is not part of this download
            self.data += take                           # a bytearray: a whole image arrives in ~1 MB pieces
            self.expect -= len(take)
            if self.expect == 0:
                self.data = bytes(self.data)
                self.replies.append(b"OKAY")
                if len(data) > len(take):               # the rest arrives as (empty) commands
                    self.cmds.append("<zeros>"); self.replies.append(b"FAILunrecognized command")
            return
        if not any(data):
            self.cmds.append("<zeros>"); self.replies.append(b"FAILunrecognized command"); return
        cmd = data.decode()
        if cmd.startswith("download:") and self.stall.get("command", 0) > 0:
            self.stall["command"] -= 1
            raise self._pipe_error()
        self.cmds.append(cmd)
        if cmd.startswith("getvar:"):
            v = cmd[7:]
            self.replies.append(b"OKAY" + self.vars[v].encode() if v in self.vars else b"FAILVariable not implemented")
        elif cmd.startswith(("download:", "flash:")) and self.locked:
            self.replies.append(b"FAILpermission denied")
        elif cmd.startswith("download:"):
            self.expect = int(cmd[9:], 16); self.data = bytearray(); self.n_data = 0; self.downloads += 1
            self.replies.append(b"DATA" + cmd[9:].encode())
        elif cmd.startswith("flash:"):
            if self.die_on_flash_reply:
                self.flashed = (cmd[6:], "unknown: the link broke after flash was received")
                self.halted = True
            elif self.fail_flash:
                self.replies.append(b"FAILwrite error")
            else:
                self.flashed = (cmd[6:], self.data)
                self.replies += [b"INFOwriting", b"OKAY"]
        elif cmd.startswith("oem "):
            if self.fail_oem:
                self.replies.append(b"FAILdenied")
            else:
                self.locked = False
                self.replies += [b"INFO" + i.encode() for i in self.info] + [b"OKAY"]
        elif cmd == "reboot":
            if self.leaves_on_reboot and self in _FakeUsb.plugged:
                _FakeUsb.plugged.remove(self)
            if not self.silent_reboot:
                self.replies.append(b"FAILunknown command" if self.fail_reboot else b"OKAY")
        else:
            self.replies.append(b"FAILunrecognized command")
    def read(self, n, timeout):
        self.read_waits.append((self.cmds[-1].split(":")[0].split(" ")[0] if self.cmds else "", timeout))
        if not self.replies:                            # a real device: nothing to read is a timeout
            raise F.UsbError("USB read failed", -7, "LIBUSB_ERROR_TIMEOUT")
        return self.replies.pop(0)

def _run(dev, *args):
    return F.run_on_session(F.Session(dev), list(args), 5)

def test_getvar_matches_fastboot_wording():
    dev = FakeMX5()
    rc, out = _run(dev, "getvar", "version-bootloader")
    ok(rc == 0 and R._getvar_value(out) == "0.4" and not R._step_failed(rc, out), "getvar parses")
    rc, out = _run(dev, "getvar", "max-download-size")
    ok(R._parse_fastboot_size(out) == 0x70000000, "size parses")
    rc, out = _run(dev, "getvar", "nope")
    ok(rc != 0 and R._step_failed(rc, out) and R._parse_fastboot_size(out) is None, "FAIL is a failure")

def test_flash_sends_exact_bytes_and_recon_accepts_it():
    payload = os.urandom(3 * F.CHUNK + 12345)
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(payload)
    _SCRATCH.append(f.name)
    dev = FakeMX5()
    rc, out = _run(dev, "flash", "rootfs", f.name)
    ok(rc == 0 and R._flash_succeeded(rc, out), "recon judges the flash OK: " + out)
    ok(dev.flashed == ("rootfs", payload), "device received exactly the image bytes")
    ok(dev.cmds == ["getvar:max-download-size", f"download:{len(payload):08x}", "flash:rootfs"], "only these commands")

def test_flash_failure_is_never_reported_as_success():
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"x" * 4096)
    _SCRATCH.append(f.name)
    rc, out = _run(FakeMX5(fail_flash=True), "flash", "rootfs", f.name)
    ok(rc != 0 and not R._flash_succeeded(rc, out) and "Sending 'rootfs'" in out, "write FAIL: " + out)
    # too big for the device: refuse BEFORE sending anything
    dev = FakeMX5(max_download=1024)
    rc, out = _run(dev, "flash", "rootfs", f.name)
    ok(rc != 0 and not R._flash_succeeded(rc, out) and dev.cmds == ["getvar:max-download-size"], "oversize refused, nothing sent")

def test_oem_and_reboot_and_unsupported():
    dev = FakeMX5()
    rc, out = _run(dev, "oem", "some-code")
    ok(rc == 0 and not R._step_failed(rc, out) and "(bootloader) unlocking" in out, "oem")
    rc, out = _run(dev, "reboot")
    ok(rc == 0 and not R._step_failed(rc, out), "reboot")
    for bad in (["erase", "rootfs"], ["flash", "rootfs"], ["boot", "x"], ["reboot", "bootloader"], ["format"]):
        n = len(dev.cmds)
        rc, out = F.run_on_session(F.Session(dev), bad, 5)
        ok(rc != 0 and len(dev.cmds) == n, f"transport refuses {bad} and sends nothing")

def test_allow_list_still_runs_first_with_libusb_backend():
    old = dict(os.environ)
    calls = []
    orig = F.run
    F.run = lambda args, serial=None, timeout=10: (calls.append(list(args)) or (0, "ok"))
    try:
        os.environ["HRPATCH_FASTBOOT"] = "libusb"
        for bad in (("erase", "rootfs"), ("flash", "uboot", "x.img"), ("oem", "anything"), ("getvar", "-w"),
                    ("reboot", "bootloader"), ("flash", "rootfs", "x.img", "extra")):
            try:
                R._fb_run(*bad); ok(False, f"{bad} should be refused")
            except RuntimeError:
                ok(True, "refused")
        ok(calls == [], "nothing reached the transport")
        ok(R._fb_run("getvar", "product") == (0, "ok") and calls == [["getvar", "product"]], "allowed command dispatched")
    finally:
        F.run = orig; os.environ.clear(); os.environ.update(old)


# --------------------------------------------------------------------------- the app's whole route
# The terminal tool's tests drive a stand-in for Google's fastboot PROGRAM (a shell script), which
# cannot run on Windows and which the app never uses. These run the same gates and the same flows
# the way the app does on every platform: HRPATCH_FASTBOOT=libusb, with a simulated MX5 on the USB
# side. Needs mke2fs + e2fsck (the bundled tools in CI); without them this FAILS, it does not skip.
class _FakeUsb:
    """Stands in for fastboot_usb._Usb: the devices 'plugged in' are whatever is in .plugged."""
    plugged = []
    made, closed = 0, 0                  # how many contexts were made / shut down (libusb_init / _exit)
    def __init__(self): _FakeUsb.made += 1
    def close(self): _FakeUsb.closed += 1
    def forget(self): pass
    def find(self): return list(_FakeUsb.plugged)
    def open(self, found): return found
    def version(self): return "1.0.0.0 (simulated)"
    def describe(self, found): return "device: simulated MX5"
    def capture_debug(self): pass
    def end_debug(self): pass

def _small_ext4(path, blocks="2048"):
    import subprocess
    for t in ("mke2fs", "e2fsck"):
        ok(shutil.which(t), f"{t} is needed for this test (in CI: the bundled tools)")
    subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", "-b", "1024", "-I", "128",
                    "-O", "^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                    "-L", "root", path, blocks], check=True, capture_output=True, text=True)

_TEST_UNLOCK = b"inmusic-unlock-magic-0123456789abcdef"        # made-up; a test-only pin

def _no_real_libusb(name, *a, **k):
    """Stands in for ctypes.CDLL while the MX5 is simulated: the library is simulated too, so
    nothing may be loaded from this computer. An attempt is a test failure on every machine, not
    only on one that happens to have no libusb installed."""
    if "usb" in str(name).lower():
        raise AssertionError(f"a simulated-MX5 test tried to load a real libusb: {name}")
    return _REAL_CDLL(name, *a, **k)

_REAL_CDLL = F.ctypes.CDLL

class _LibusbRoute:
    """with _LibusbRoute() as work: the engine is set up as the app sets it (libusb backend), the USB
    side is _FakeUsb, the libusb library itself is simulated as well (its load is a stand-in and
    any real load fails the test), and a made-up unlock code is the one verified code. Everything
    is put back."""
    def __enter__(self):
        import hashlib
        self.env = dict(os.environ)
        self.saved = (F._Usb, F.available, set(R._ACCEPTED_OEM_UNLOCK_SHA256), sys.stdin, sys.stdout)
        self.saved_shared = F._shared; F._shared = None; del F.left_behind[:]
        _FakeUsb.made = _FakeUsb.closed = 0
        self.saved_lib = (F._load_libusb, F._lib, F.ctypes.CDLL)
        os.environ["HRPATCH_FASTBOOT"] = "libusb"
        F._Usb = _FakeUsb; F.available = lambda: True
        F._lib = None; F._load_libusb = lambda: object(); F.ctypes.CDLL = _no_real_libusb
        _FakeUsb.plugged = []
        R.register_known_oem_unlock(hashlib.sha256(_TEST_UNLOCK).hexdigest())
        self.work = tempfile.mkdtemp(prefix="hr libusb route ")
        return self.work
    def __exit__(self, *exc):
        F._Usb, F.available, pins, sys.stdin, sys.stdout = self.saved
        F._shared = self.saved_shared; del F.left_behind[:]
        F._load_libusb, F._lib, F.ctypes.CDLL = self.saved_lib
        R._ACCEPTED_OEM_UNLOCK_SHA256.clear(); R._ACCEPTED_OEM_UNLOCK_SHA256.update(pins)
        R.clear_oem_unlock()
        _FakeUsb.plugged = []
        os.environ.clear(); os.environ.update(self.env)
        shutil.rmtree(self.work, ignore_errors=True)

def test_flash_gates_through_libusb_with_a_simulated_mx5():
    """recon.flash_rootfs, unchanged, over the libusb route: the happy path unlocks, writes exactly
    the image and reboots; every refusal happens BEFORE anything is written; a failed write is never
    followed by a reboot."""
    with _LibusbRoute() as work:
        img = os.path.join(work, "rootfs.img"); _small_ext4(img)
        sha = R.sha256_file(img); size = os.path.getsize(img)
        R._loaded_oem_unlock = _TEST_UNLOCK.decode()

        def run(*devs, serial="SER0001", ref=sha):
            _FakeUsb.plugged = list(devs)
            try:
                R.flash_rootfs(img, serial=serial, reference_sha256=ref, expected_size=size, do_reboot=True)
                return None
            except R.FlashError as e:
                return e

        dev = FakeMX5()
        ok(run(dev) is None, "happy path finishes")
        ok([v for v in dev.verbs() if v != "getvar"] == ["oem", "download", "flash", "reboot"],
           f"unlock, send, write, reboot, and nothing else but reads: {dev.verbs()}")
        ok(dev.flashed == ("rootfs", open(img, "rb").read()), "the MX5 received exactly the image bytes")
        ok(dev.cmds.count(f"oem {_TEST_UNLOCK.decode()}") == 1, "the one verified unlock, once")

        dev = FakeMX5(fail_flash=True)
        err = run(dev)
        ok(err is not None and not getattr(err, "flashed_ok", False), "a failed write is an error")
        ok("flash" in dev.verbs() and "reboot" not in dev.verbs(), "and is never followed by a reboot")

        dev = FakeMX5(fail_oem=True)
        ok(run(dev) is not None and "download" not in dev.verbs() and "flash" not in dev.verbs()
           and "reboot" not in dev.verbs(), "unlock refused: nothing sent, nothing written, no reboot")

        dev = FakeMX5(fail_reboot=True)
        err = run(dev)
        ok(err is not None and getattr(err, "flashed_ok", False) and dev.flashed is not None,
           "reboot not confirmed after a good write: reported as written, not as a failed flash")

        for label, dev in (("bootloader 0.3", FakeMX5(bootloader="0.3")), ("on battery", FakeMX5(power="battery")),
                           ("rootfs not ext4", FakeMX5(ptype="vfat")), ("no max-download-size", FakeMX5(maxdl=None)),
                           ("image larger than max-download-size", FakeMX5(max_download=1024))):
            err = run(dev)
            ok(err is not None and set(dev.verbs()) <= {"getvar"}, f"{label}: refused before any write ({dev.verbs()})")

        a, b = FakeMX5(serial="SER1"), FakeMX5(serial="SER2")
        err = run(a, b, serial=None)
        ok(err is not None and a.cmds == [] and b.cmds == [], "two devices: refused, neither touched")
        ok(run(serial=None) is not None, "no device: refused")

        dev = FakeMX5()
        ok(run(dev, ref="0" * 64) is not None and dev.cmds == [], "wrong image hash: the device is never contacted")

        saved = R.CONFIRMED_ROOTFS_SLOT_BYTES
        try:
            R.CONFIRMED_ROOTFS_SLOT_BYTES = 1024
            dev = FakeMX5()
            err = run(dev)
            ok(err is not None and "would not fit" in str(err) and set(dev.verbs()) <= {"getvar"}, "too big for the slot: refused")
        finally:
            R.CONFIRMED_ROOTFS_SLOT_BYTES = saved

        R.clear_oem_unlock()
        dev = FakeMX5()
        ok(run(dev) is not None and set(dev.verbs()) <= {"getvar"}, "no verified unlock code loaded: nothing sent")


# The answers of a whole Upgrade that leaves the storage step out: the HeadRush updater ran, skip
# the storage step (which installs Alongside), confirm that this skips the backup too, FLASH.
INSTALL_TERM = ["yes", "skip", "skip", "FLASH"]
INSTALL_APP = ["yes", "Skip, install Alongside", "Skip without a backup", "FLASH"]

def _run_app_flow(fn, args, answers):
    """Run app.install / app.restore the way the desktop app does (--json): answers go in as JSON
    lines, events come back. Each prompt is answered in order. Returns (exit code, events)."""
    out = io.StringIO()
    sys.stdin = io.StringIO("".join(json.dumps({"id": i + 1, "answer": a}) + "\n" for i, a in enumerate(answers)))
    sys.stdout = out
    try:
        rc = fn(["--json"] + args)
    finally:
        sys.stdout = sys.__stdout__
    return rc, [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]

def _tree(folder):
    """Every file and folder under `folder`, as sorted relative paths with / separators."""
    out = []
    for r, ds, fs in os.walk(folder):
        out += [os.path.relpath(os.path.join(r, n), folder).replace(os.sep, "/") for n in ds + fs]
    return sorted(out)

def test_install_and_restore_leave_nothing_behind():
    """The WHOLE Upgrade and the whole Revert, unchanged, on made-up updaters: the real build, the
    real flash gate (which builds a second, reference image), the real stock extraction and the
    real flash path against a simulated MX5. Afterwards the temp folder holds nothing new and the
    build folder holds only the finished firmware, one cached base image and the logs. The same
    after an error or a Stop in the middle of the gate, and in the terminal as in the app."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import test_roundtrip as T
    from hrpatch import build as B, stage1 as S1, tmpdirs
    with _LibusbRoute() as base:
        fx = os.path.join(base, "updaters"); os.makedirs(fx)
        flex, flex_sha, mx5, mx5_sha = T._synthetic_installer_pair(fx)
        systmp = os.path.join(base, "system temp"); os.makedirs(systmp)      # stands in for $TMPDIR
        receipts = os.path.join(base, "receipts")
        names = ("_get_both_installers", "_get_installer", "_check_free_space")
        saved = {k: getattr(A, k) for k in names}
        saved_pins = (S1.KNOWN_FLEX_ROOTFS_SHA256, set(R.KNOWN_STOCK_ROOTFS_SHA256))
        saved_tmp, saved_gate = tempfile.tempdir, B._assert_stage1_tree_matches
        try:
            # Stood in for: only the two file prompts (the made-up updaters are not the pinned
            # HeadRush ones, so their hashes are pinned for this test) and the size of this disk.
            S1.KNOWN_FLEX_ROOTFS_SHA256 = flex_sha
            R.register_known_stock_rootfs(mx5_sha)
            A._get_both_installers = lambda ui: (flex, mx5)
            A._get_installer = lambda ui, want, prompt: (mx5, None)
            A._check_free_space = lambda *a, **k: None
            os.environ["HRFLEX_RECEIPT_DIR"] = receipts
            tempfile.tempdir = systmp
            for k in ("TMPDIR", "TEMP", "TMP"): os.environ[k] = systmp

            def run(flow, bdir, answers, in_app):
                dev = FakeMX5(); _FakeUsb.plugged = [dev]
                if in_app:
                    rc, ev = _run_app_flow(flow, ["--build-dir", bdir], answers)
                    text = "\n".join(e.get("text", "") for e in ev)
                else:
                    out = io.StringIO()
                    sys.stdin = T._FakeIn("".join(a + "\n" for a in answers)); sys.stdout = out
                    try: rc = flow(["--build-dir", bdir])
                    finally: sys.stdout = sys.__stdout__
                    text = out.getvalue()
                return rc, dev, text

            def kept(bdir):
                """The build folder, with the log names and the cache key taken out."""
                t = [("logs/*" if p.startswith("logs/") else p) for p in _tree(bdir)]
                t = ["cache/base-*.img" + p[len(p) - 5:] * p.endswith(".json") if p.startswith("cache/base-") else p for p in t]
                return sorted(set(t)), len([p for p in _tree(bdir) if p.startswith("cache/")])

            EXPECTED = ["cache", "cache/base-*.img", "cache/base-*.img.json", "live.img.rootfs.img",
                        "live.img.rootfs.img.hrflash.json", "logs", "logs/*"]

            for in_app in (False, True):
                who = "in the app" if in_app else "in the terminal"
                bdir = os.path.join(base, "build " + ("app" if in_app else "term"))
                rc, dev, text = run(A.install, bdir, INSTALL_APP if in_app else INSTALL_TERM, in_app)
                ok(rc == 0 and dev.verbs().count("flash") == 1, f"Upgrade finishes {who}:\n" + text[-1500:])
                ok(os.listdir(systmp) == [], f"Upgrade {who}: nothing left in the temp folder: {os.listdir(systmp)}")
                ok(kept(bdir) == (EXPECTED, 2), f"Upgrade {who}: the build folder holds only {EXPECTED}: {_tree(bdir)}")

                rc, dev, text = run(A.restore, bdir, ["FLASH"], in_app)
                ok(rc == 0 and dev.verbs().count("flash") == 1, f"Revert finishes {who}:\n" + text[-1500:])
                ok(os.listdir(systmp) == [], f"Revert {who}: nothing left in the temp folder: {os.listdir(systmp)}")
                ok(kept(bdir) == (EXPECTED, 2), f"Revert {who}: the build folder is as before (no stock image kept): {_tree(bdir)}")

                # an error, then a Stop, deep inside the flash gate (a whole reference build is on disk)
                # (an error in the terminal and a Stop in the app: owned_work's own test covers both ways out)
                for boom, what in ((KeyboardInterrupt(), "a Stop"),) if in_app else ((RuntimeError("made to fail"), "an error"),):
                    seen = {}
                    def stop_here(*a, _boom=boom, **k):
                        seen["tmp"] = tempfile.gettempdir()
                        seen["held"] = len(_tree(seen["tmp"]))
                        raise _boom
                    B._assert_stage1_tree_matches = stop_here
                    fresh = os.path.join(base, f"build {what} {in_app}")
                    try:
                        rc, dev, text = run(A.install, fresh, INSTALL_APP if in_app else INSTALL_TERM, in_app)
                    finally:
                        B._assert_stage1_tree_matches = saved_gate
                    ok(rc != 0 and dev.flashed is None, f"{what} in the gate {who}: nothing written")
                    ok(seen.get("held", 0) > 3, f"{what} {who}: the gate really had work on disk ({seen.get('held')} entries)")
                    want_tmp = os.path.join(fresh, "tmp") if in_app else systmp
                    ok(os.path.realpath(seen["tmp"]) == os.path.realpath(want_tmp),
                       f"{who} the temp work was in {'the build folder' if in_app else 'the temp folder'}")
                    ok(os.listdir(systmp) == [], f"{what} {who}: nothing left in the temp folder: {os.listdir(systmp)}")
                    left = [p for p in _tree(fresh) if not p.startswith(("logs", "cache"))]
                    ok(left in ([], ["live.img.rootfs.img", "live.img.rootfs.img.hrflash.json"]),
                       f"{what} {who}: no work or temp folder left in the build folder: {left}")
                ok(tempfile.gettempdir() == systmp and os.environ["TMPDIR"] == systmp, f"{who}: the temp folder setting is put back")
        finally:
            tmpdirs.end_private_temp()
            tempfile.tempdir = saved_tmp
            B._assert_stage1_tree_matches = saved_gate
            S1.KNOWN_FLEX_ROOTFS_SHA256 = saved_pins[0]
            R.KNOWN_STOCK_ROOTFS_SHA256.clear(); R.KNOWN_STOCK_ROOTFS_SHA256.update(saved_pins[1])
            for k, v in saved.items(): setattr(A, k, v)

def test_owned_work_folder_is_removed_however_the_function_ends():
    from hrpatch import tmpdirs
    seen = []
    @tmpdirs.owned_work("hrtest-owned-")
    def job(a, out, work=None, *, how="ok"):
        seen.append(work)
        open(os.path.join(work, "big"), "wb").write(b"x" * 10)
        os.makedirs(os.path.join(work, "deep", "er"), exist_ok=True)
        if how == "error": raise RuntimeError("boom")
        if how == "stop": raise KeyboardInterrupt()
        if how == "abort": raise A.AppAbort()
        return a + out
    ok(job(1, 2) == 3 and not os.path.exists(seen[-1]), "removed after success")
    ok(os.path.basename(seen[-1]).startswith("hrtest-owned-"), "made with the function's own prefix")
    for how, exc in (("error", RuntimeError), ("stop", KeyboardInterrupt), ("abort", A.AppAbort)):
        try: job(1, 2, how=how); ok(False, how + " should have raised")
        except exc: ok(not os.path.exists(seen[-1]), f"removed after {how}")
    mine = tempfile.mkdtemp(prefix="hrtest-callers-")
    try:
        for call in (lambda: job(1, 2, mine), lambda: job(1, 2, work=mine)):
            ok(call() == 3 and seen[-1] == mine and os.path.isfile(os.path.join(mine, "big")), "the caller's folder is used and left alone")
    finally:
        shutil.rmtree(mine)

def test_remove_tree_takes_read_only_files_and_folders():
    import stat
    from hrpatch import tmpdirs
    base = tempfile.mkdtemp(prefix="hr read only ")
    deep = os.path.join(base, "tree", "usr", "bin"); os.makedirs(deep)
    f = os.path.join(deep, "busybox"); open(f, "wb").write(b"x")
    os.chmod(f, stat.S_IREAD)                                       # Windows will not delete this as it is
    if not WINDOWS:
        os.chmod(deep, 0o555); os.chmod(os.path.dirname(deep), 0o555)   # nor a Mac or Linux user these
    tmpdirs.remove_tree(os.path.join(base, "tree"))
    ok(os.listdir(base) == [], "a tree with read-only files and folders is removed")
    tmpdirs.remove_tree(os.path.join(base, "never made"))            # nothing there: no error
    tmpdirs.remove_tree(base)
    ok(not os.path.exists(base), "and the folder itself")

def test_every_work_folder_the_engine_makes_has_an_owner():
    """Scan the engine: mkdtemp may be called only by owned_work itself, or in a function that also
    removes what it made; and every function with an optional work folder is wrapped by owned_work
    or cleans up itself. A new one added later without either fails here."""
    import ast, glob
    from hrpatch import tmpdirs
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    SELF_CLEANING = {("recon.py", "load_oem_unlock"), ("installer.py", "identify")}   # try/finally of their own
    calls = 0
    for path in sorted(glob.glob(os.path.join(root, "hrpatch", "*.py"))):
        name = os.path.basename(path)
        tree = ast.parse(open(path, encoding="utf-8").read())
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            src = ast.unparse(fn)
            inner = [n for n in ast.walk(fn) if isinstance(n, ast.FunctionDef) and n is not fn]
            own = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") in ("mkdtemp", "mkstemp")
                   and not any(n in list(ast.walk(i)) for i in inner)]
            if own:
                calls += len(own)
                removes = any(w in src for w in ("rmtree", "os.unlink", "os.remove")) and "finally" in src
                in_given_folder = all(any(k.arg == "dir" for k in n.keywords) for n in own)
                ok(removes or in_given_folder or name == "tmpdirs.py",
                   f"{name}:{fn.name} makes a temp file or folder and removes it in a finally")
            args = fn.args.args + fn.args.kwonlyargs
            defaults = dict(zip([a.arg for a in fn.args.args][::-1], fn.args.defaults[::-1]))
            defaults.update({a.arg: d for a, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults) if d is not None})
            if "work" in defaults and isinstance(defaults["work"], ast.Constant) and defaults["work"].value is None:
                wrapped = any("owned_work" in ast.unparse(d) for d in fn.decorator_list)
                ok(wrapped or (name, fn.name) in SELF_CLEANING, f"{name}:{fn.name}(work=None) is wrapped by owned_work")
    ok(calls >= 10, f"the scan found the engine's temp calls ({calls})")

def test_app_temp_folder_is_inside_the_build_folder():
    from hrpatch import tmpdirs
    base = tempfile.mkdtemp(prefix="hr private temp ")
    before = (tempfile.tempdir, {k: os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")})
    try:
        tmp = os.path.join(base, "build", "tmp"); os.makedirs(os.path.join(tmp, "hrs1gate-left-by-a-killed-run"))
        open(os.path.join(tmp, "hrs1gate-left-by-a-killed-run", "big"), "wb").write(b"x")
        ok(tmpdirs.use_private_temp(tmp) == tmp and os.listdir(tmp) == [], "what a killed run left is cleared at the start")
        ok(tempfile.gettempdir() == tmp and all(os.environ[k] == tmp for k in ("TMPDIR", "TEMP", "TMP")),
           "it is the temp folder for this program and for the tools it starts")
        d = tempfile.mkdtemp(prefix="hrx-"); fd, f = tempfile.mkstemp(); os.close(fd)
        ok(os.path.dirname(d) == tmp and os.path.dirname(f) == tmp, "new temp files and folders land in it")
        tmpdirs.end_private_temp()
        ok(not os.path.exists(tmp), "removed at the end")
        ok((tempfile.tempdir, {k: os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")}) == before, "the system's setting is put back")
        tmpdirs.end_private_temp()                                   # twice is harmless
    finally:
        tmpdirs.end_private_temp()
        shutil.rmtree(base, ignore_errors=True)

def test_only_the_newest_cached_base_image_is_kept():
    cache = tempfile.mkdtemp(prefix="hr cache ")
    try:
        for i, key in enumerate(("aaa", "bbb", "ccc")):
            for suffix in (".img", ".img.json"):
                p = os.path.join(cache, f"base-{key}{suffix}"); open(p, "wb").write(b"x")
                os.utime(p, (1000 + i, 1000 + i))
        open(os.path.join(cache, "other.txt"), "wb").write(b"x")
        A._prune_cache(cache)
        ok(sorted(os.listdir(cache)) == ["base-ccc.img", "base-ccc.img.json", "other.txt"], f"newest kept: {os.listdir(cache)}")
        A._prune_cache(os.path.join(cache, "missing"))               # no cache yet: nothing to do
    finally:
        shutil.rmtree(cache, ignore_errors=True)

def test_free_space_message_says_where_and_how_much():
    import collections
    Usage = collections.namedtuple("Usage", "total used free")
    saved = (shutil.disk_usage, H.IS_WINDOWS, H.IS_MAC)
    MB = 1024 * 1024
    def message(path, free_mb, windows=False, mac=False, in_app=True):
        H.IS_WINDOWS, H.IS_MAC = windows, mac
        shutil.disk_usage = lambda p: Usage(0, 0, free_mb * MB)
        ui = A.UI(); ui.in_app = in_app
        try:
            A._check_free_space(ui, path); return None
        except A.AppError as e:
            return e.message + " | " + e.next_steps
    try:
        m = message("/Users/someone/Library/Application Support/mx5flex/build", 3641, mac=True)
        ok(m == "there isn't enough free space on this Mac's drive to build the firmware: 3641 MB free, "
                "about 6144 MB needed. | Free up about 2503 MB on this Mac's drive and choose Upgrade again.", m)
        ok('on the drive "Big Disk"' in message("/Volumes/Big Disk/build", 10, mac=True), "another Mac volume is named")
        ok("on drive C:" in message("C:\\Users\\Some One\\AppData\\Roaming\\mx5flex\\build", 10, windows=True), "Windows: the drive letter")
        ok("on drive D:" in message("d:\\MX5 flex\\build", 10, windows=True), "Windows: upper case")
        ok("on this computer's drive" in message("\\\\server\\share\\build", 10, windows=True), "a network path has no letter")
        ok("on this computer's drive" in message("/home/someone/build", 10), "Linux")
        ok("run this again" in message("/x", 10, in_app=False), "the terminal keeps its own wording for the retry")
        ok(message("/x", 6144) is None and message("/x", 6143) is not None, "enough space: no message")
    finally:
        shutil.disk_usage, H.IS_WINDOWS, H.IS_MAC = saved

TERMINAL_ONLY_WORDS = ("./mx5-flex", "mx5-flex ", "setup.sh", "Ctrl-C", "Ctrl+C", "press Enter", "pressing Enter",
                       "Homebrew", "brew ", "run this again", "run: ", "Type \"", "type \"", "[y/N]", "[use/rebuild]",
                       "(Mac .zip)", "Use the Mac versions", "README")

def _links_in(events):
    """[(the words shown, the address)] for every link in the events, in order."""
    return [(e["text"][sp[0]:sp[1]], sp[3]) for e in events for sp in e.get("spans", []) if sp[2] == "link"]

def test_links_are_only_headrush_downloads_page_and_the_sounds_guide():
    """The app shows two links and can open nothing else: HeadRush's downloads PAGE (never a file;
    the app downloads nothing) and the README section on GitHub. The engine's list, the window's
    permission list and the start screen must agree."""
    import re
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    urls = sorted(A.LINKS.values())
    ok(urls == ["https://github.com/japes98/mx5-flex#adding-your-own-sounds", "https://www.headrushfx.com/downloads"], str(urls))
    ok(not any(re.search(r"\.(zip|exe|dmg|img|pkg|msi)\b", u, re.I) for u in urls), "a page, never a file")
    # the engine: a link is a span with its address; the words stay plain text, and the terminal sees no change
    ui, out = _ui([])
    line = "Download both from headrushfx.com/downloads. For each one, the Mac .zip"
    ui.say(ui.linked(line)); ui.say(ui.bold("x " + ui.link("Adding your own sounds")) + " y")
    ev = _events(out)[-2:]
    ok(ev[0]["text"] == line and ev[0]["spans"] == [[19, 43, "link", A.LINKS["headrushfx.com/downloads"]]], str(ev[0]))
    ok(ev[1]["text"] == "x Adding your own sounds y" and [2, 24, "link", A.LINKS["Adding your own sounds"]] in ev[1]["spans"]
       and [0, 24, "bold"] in ev[1]["spans"], str(ev[1]))
    ok(not any(ch in json.dumps(ev, ensure_ascii=False) for ch in "\ue003\ue004\ue00f"), "no marker reaches the wire")
    tui = A.UI()
    ok(tui.linked(line) == line and tui.link("Adding your own sounds") == "Adding your own sounds", "terminal: the same words, no link")
    for intro in (A.INSTALL_INTRO, A.RESTORE_INTRO, A.APP_INSTALL_INTRO, A.APP_RESTORE_INTRO):
        ok("headrushfx.com/downloads" in intro, "every intro says where the updaters come from")
    # the README section the link points at exists under that name
    readme = open(os.path.join(root, "README.md"), encoding="utf-8").read()
    ok("\n## Adding your own sounds\n" in readme, "the README has the section the link names")
    # the window may open exactly these addresses
    cap = json.load(open(os.path.join(root, "desktop", "src-tauri", "capabilities", "default.json")))
    allowed = sorted(e["url"] for p in cap["permissions"] if isinstance(p, dict) and p["identifier"] == "opener:allow-open-url"
                     for e in p["allow"])
    ok(allowed == urls, f"the window's permission list is exactly the engine's list: {allowed}")
    ok("opener:allow-open-url" not in cap["permissions"] and "opener:default" not in cap["permissions"]
       and "opener:allow-default-urls" not in cap["permissions"], "no permission to open any other address")
    # the start screen: the same downloads address, and exactly what to download
    home = open(os.path.join(root, "desktop", "ui", "index.html"), encoding="utf-8").read()
    ok(re.findall(r'data-url="([^"]+)"', home) == [A.LINKS["headrushfx.com/downloads"]], "start screen links to HeadRush's downloads page")
    ok("<b>Flex Prime 5.2 Firmware Updater</b> (the file says 5.2.0)" in home and "Flex Prime 5.2 (5.2.0) for the HeadRush MX5" in home and "<b>MX5 2.7 Firmware Updater</b>" in home and "(Mac or Windows)" in home,
       "start screen names exactly what to download")
    js = open(os.path.join(root, "desktop", "ui", "app.js"), encoding="utf-8").read()
    ok("T.opener.openUrl(url)" in js and 'a[data-url]' in js, "links open in the browser through the opener plugin")
    conf = open(os.path.join(root, "desktop", "src-tauri", "tauri.conf.json"), encoding="utf-8").read()
    ok("default-src 'self'" in conf and "connect-src" not in conf and "http" not in json.loads(conf)["app"]["security"]["csp"],
       "the window itself still cannot fetch anything from the internet")

def _terminal_words_in(events):
    return sorted({w for e in events for w in TERMINAL_ONLY_WORDS if w in e.get("text", "")})

def test_app_install_and_revert_through_libusb_with_a_simulated_mx5():
    """A whole Upgrade and a whole Revert as the app runs them: JSON prompts, the real tools check,
    the real wait for the MX5, the real unlock-code read, the real flash gates, over the libusb
    route. Each writes exactly once; and nothing shown names a terminal command."""
    with _LibusbRoute() as work:
        img = os.path.join(work, "live.img.rootfs.img"); _small_ext4(img)
        sha = R.sha256_file(img); size = os.path.getsize(img)
        mx5file = os.path.join(work, "mx5.bin"); open(mx5file, "wb").write(b"pad" + _TEST_UNLOCK + b"pad")
        flexfile = os.path.join(work, "flex.bin"); open(flexfile, "wb").write(b"flex")
        names = ("_get_both_installers", "_get_installer", "_build_or_reuse", "_check_free_space",
                 "_stock_reference", "_stock_image_for")
        saved = {k: getattr(A, k) for k in names}
        try:
            # Only the HeadRush files and the long build are stood in for (the smoke test does those
            # for real). Tools check, device wait, unlock read and the flash itself stay REAL.
            A._check_free_space = lambda *a, **k: None
            A._get_both_installers = lambda ui: (flexfile, mx5file)
            A._get_installer = lambda ui, want, prompt: (mx5file, None)
            A._build_or_reuse = lambda ui, flex, mx5, bd, mode: (img, sha, size)
            A._stock_reference = lambda ui, mx5: (sha, size)
            A._stock_image_for = lambda mx5, bd: img

            dev = FakeMX5(); _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.install, ["--build-dir", work], INSTALL_APP)
            text = "\n".join(e.get("text", "") for e in ev)
            ok(rc == 0, "Upgrade finishes:\n" + text[-1500:])
            ok(dev.verbs().count("flash") == 1 and dev.flashed == ("rootfs", open(img, "rb").read()),
               "Upgrade wrote the image exactly once")
            ok(dev.verbs()[-1] == "reboot", "then restarted the MX5")
            ok({"v": 1, "event": "critical", "on": True} in ev, "the app was told the write had begun")
            ok(_TEST_UNLOCK.decode() not in json.dumps(ev), "the unlock code never appears on the wire")
            ok("Installing ... (usually takes about a minute)" in text and "Tools ready." in text, "same progress lines")
            ok("To go back to the original firmware, choose Revert." in text, "Upgrade ending: the app's wording")
            ok("the Mac .zip\nor .app, or the Windows version" in text, "Upgrade intro says what the app accepts")
            ok("The goal is to be as safe as possible: only the MX5's system is replaced." in text and "going back to the original firmware always works." in text,
               "Upgrade starts by saying the goal: as safe as possible, and going back always works")
            ok("2 of 4 - Storage and backup" in text and "Flex Prime's drive: Alongside. No backup was made." in text, "the storage step is always shown; skipped here, so Alongside")
            ok(_terminal_words_in(ev) == [], f"Upgrade shows no terminal-only wording: {_terminal_words_in(ev)}")
            ok(_links_in(ev) == [("headrushfx.com/downloads", A.LINKS["headrushfx.com/downloads"]),
                                 ("Adding your own sounds", A.LINKS["Adding your own sounds"])],
               f"Upgrade: the downloads page and the sounds guide are links: {_links_in(ev)}")
            ok('"Flex Prime 5.2 Firmware Updater" (Mac or Windows). HeadRush\'s page\n    calls it "5.2"; the file says 5.2.0' in text
               and "Run Flex Prime 5.2 (5.2.0) on your HeadRush MX5" in text and '"MX5 2.7 Firmware Updater" (Mac or Windows)' in text,
               "Upgrade intro names exactly what to download")

            dev = FakeMX5(); _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.restore, ["--build-dir", work], ["FLASH"])
            text = "\n".join(e.get("text", "") for e in ev)
            ok(rc == 0, "Revert finishes:\n" + text[-1500:])
            ok(dev.verbs().count("flash") == 1 and dev.flashed is not None, "Revert wrote exactly once")
            ok("To install Flex Prime again, choose Upgrade." in text, "Revert ending: the app's wording")
            ok("the Mac .zip or .app, or the Windows version" in text, "Revert intro says what the app accepts")
            ok(_terminal_words_in(ev) == [], f"Revert shows no terminal-only wording: {_terminal_words_in(ev)}")
            ok(_links_in(ev) == [("headrushfx.com/downloads", A.LINKS["headrushfx.com/downloads"])],
               f"Revert: the downloads page is a link: {_links_in(ev)}")
            ok('"MX5 2.7 Firmware Updater" (Mac or Windows)' in text and "Flex Prime 5.2.0 Firmware Updater" not in text,
               "Revert intro names exactly what to download")

            # the wrong word at the FLASH prompt writes nothing
            dev = FakeMX5(); _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.restore, ["--build-dir", work], ["flash"])
            ok(rc == 1 and "oem" not in dev.verbs() and dev.flashed is None, "not FLASH: nothing sent")
            # a write that fails: never reported as finished, never 'unchanged', app wording for the retry
            dev = FakeMX5(fail_flash=True); _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.install, ["--build-dir", work], INSTALL_APP)
            text = "\n".join(e.get("text", "") for e in ev)
            ok(rc == 1 and "may be incomplete" in text and "unchanged" not in text and "Finished!" not in text, "failed write")
            ok("choose Upgrade again." in text and _terminal_words_in(ev) == [], f"retry wording: {_terminal_words_in(ev)}")
            ok("reboot" not in dev.verbs(), "no restart after a failed write")
        finally:
            for k, v in saved.items(): setattr(A, k, v)


def test_app_wording_never_names_a_terminal_command():
    """Every other message the app can show where the terminal tool names a command, a key or a
    script: stopping, an unexpected error (before and after the write began), the answer 'no' to the first step,
    missing parts, a blank or wrong answer, a file that is not there, the reuse question, the
    backup prompts. The terminal wording itself must stay exactly as it was."""
    from hrpatch import sounds_backup as BK
    def shown(fn, answers=()):
        ui, out = _ui([{"id": i + 1, "answer": a} for i, a in enumerate(answers)])
        try:
            fn(ui)
        except (A.AppAbort, A.AppError) as e:
            if isinstance(e, A.AppError):
                ui.say(e.message); ui.say(e.next_steps or "")
        return _events(out)
    class _Log:
        path = "log.txt"
        def write(self, *_a): pass
    cases = {
        "stopped (Upgrade)": (lambda ui: A._on_abort(ui, "install"), (), "choose Upgrade again."),
        "stopped (Revert)": (lambda ui: A._on_abort(ui, "restore"), (), "choose Revert again."),
        "unexpected, before the write": (lambda ui: A._on_unexpected(ui, _Log(), ValueError("x"), "install"), (),
                                         "You can choose Upgrade again."),
        "unexpected, after the write began": (lambda ui: (setattr(ui, "_flashing_started", True),
                                              A._on_unexpected(ui, _Log(), ValueError("x"), "restore")), (),
                                              "in update mode, and choose Revert again."),
        "HeadRush's updater did not finish: no": (A._confirm_headrush_updater_ran, ("no",), "Updater first, then choose Upgrade again."),
        "blank answer": (lambda ui: ui.ask_word("Use it, or rebuild? ", ["use", "rebuild"]), ("", "use"),
                         "Please choose one of: use / rebuild."),
        "blank path": (lambda ui: ui.ask_path("Choose: ", "installer"), ("",), "Please choose a file."),
        "missing file": (lambda ui: ui.ask_path("Choose: ", "installer"), (os.path.join("no", "such", "file.zip"),),
                         "Drag the file into this window, or use Choose file."),
        "no disk space": (lambda ui: A._check_free_space(ui, os.getcwd(), need=1 << 62), (),
                          "and choose Upgrade again."),
        "manual backup": (lambda ui: BK._manual_steps(ui), ("stop",), "Continue to install without an automatic backup, or stop?"),
    }
    for label, (fn, answers, want) in cases.items():
        ev = shown(fn, answers)
        text = " ".join(e.get("text", "") for e in ev)
        ok(want in text, f"{label}: says {want!r} — got {text!r}")
        ok(_terminal_words_in(ev) == [], f"{label}: no terminal-only wording: {_terminal_words_in(ev)}")
    # missing parts in the app: no offer to run setup.sh, no Homebrew
    saved = A._required_tools_missing
    A._required_tools_missing = lambda: ["debugfs"]
    try:
        ev = shown(A._ensure_tools)
    finally:
        A._required_tools_missing = saved
    text = " ".join(e.get("text", "") for e in ev)
    ok("missing some of its parts: debugfs." in text and "Download the app again" in text, "missing parts: " + text)
    ok(not any(e.get("event") == "prompt" for e in ev) and _terminal_words_in(ev) == [], "and nothing to answer")
    # a part that is THERE but cannot be loaded or run: the real reason, never "missing" or "fastboot"
    tools = _scratch("hr tools ")
    old_env = dict(os.environ); saved = (A._required_tools_missing, H._path_applied, F._lib, F._lib_path, F._lib_refused)
    try:
        lib = os.path.join(tools, "libusb-1.0.dll" if H.IS_WINDOWS else "libusb-1.0.0.dylib" if H.IS_MAC else "libusb-1.0.so.0")
        open(lib, "w").write("this is not a library")
        os.environ.update(HRPATCH_TOOLS_DIR=tools, HRPATCH_FASTBOOT="libusb")
        os.environ["PATH"] = tools                       # nothing else to find
        A._required_tools_missing = lambda: []
        F._lib = None
        saved_cands = H.libusb_candidates
        H.libusb_candidates = lambda: [lib, "libusb-not-anywhere"]
        try:
            why = F.load_problem()
            ok(why and lib in why and "libusb-not-anywhere" not in why, f"the reason names the file that was refused: {why!r}")
            try:
                ctypes_said = None
                import ctypes; ctypes.CDLL(lib)
            except OSError as e:
                ctypes_said = str(e)
            ok(ctypes_said and ctypes_said in why, f"and carries the system's own error text {ctypes_said!r}: {why!r}")
            ev = shown(A._ensure_tools)
            text = " ".join(e.get("text", "") for e in ev)
            # what is shown goes through the sanitizer (a temp folder is inside the home folder on Windows)
            ok("the USB connection (libusb) couldn't be loaded: " in text and _as_shown(lib) in text and _as_shown(ctypes_said) in text,
               "the user sees the reason and the path: " + text)
            ok("fastboot" not in text.lower() and "missing some of its parts" not in text, "and is not told fastboot is missing: " + text)
            ok("Download the app again" in text and _terminal_words_in(ev) == [], "with the app's next step: " + text)
            H.libusb_candidates = lambda: ["libusb-not-anywhere", "libusb-nor-here"]
            why = F.load_problem()
            ok(why == "no libusb library was found (tried: libusb-not-anywhere, libusb-nor-here)", f"nothing there at all: {why!r}")
            # libusb loads but will not start: its own error code is the reason
            import types
            F._lib = types.SimpleNamespace(libusb_init=lambda ctx: -3, libusb_error_name=lambda rc: b"LIBUSB_ERROR_ACCESS")
            why = F.load_problem(start=True)
            ok(why == "libusb loaded but could not start (libusb_init returned -3, LIBUSB_ERROR_ACCESS)", f"start failure: {why!r}")
            ok(F.load_problem() is None, "loading alone is fine")
            ev = shown(A._ensure_tools)
            text = " ".join(e.get("text", "") for e in ev)
            ok("The USB connection (libusb) couldn't be started: libusb loaded but could not start "
               "(libusb_init returned -3, LIBUSB_ERROR_ACCESS)" in text and "Tools ready" not in text,
               "the first step of a flow starts libusb too, and stops there if it will not start: " + text)
            # the app never falls back to a libusb elsewhere on the computer: with the real
            # candidate list and a tools folder whose library is refused, nothing else is tried
            F._lib = None; H.libusb_candidates = saved_cands
            tried = []
            real_cdll = F.ctypes.CDLL
            def _watch(name, *a, **k):
                tried.append(name); return real_cdll(name, *a, **k)
            F.ctypes.CDLL = _watch
            try:
                why = F.load_problem(start=True)
            finally:
                F.ctypes.CDLL = real_cdll
            ok(why and lib in why and tried and all(os.path.dirname(t) == tools for t in tried),
               f"only the app's own copy was tried: {tried} -> {why!r}")
        finally:
            H.libusb_candidates = saved_cands; F._lib = None
        # a tool that is in the tools folder but is not a program this computer can run
        os.environ["HRPATCH_FASTBOOT"] = "exe"
        A._required_tools_missing = lambda: []
        bad = os.path.join(tools, "debugfs" + (".exe" if os.name == "nt" else ""))
        open(bad, "wb").write(b"\x00not a program\x00" * 8); os.chmod(bad, 0o755)
        got = A._tools_that_cannot_run()
        ok(len(got) == 1 and got[0][0] == "debugfs" and os.path.samefile(got[0][1], bad) and got[0][2],
           f"a tool that cannot be started is reported with its path and the system's reason: {got}")
        ev = shown(A._ensure_tools)
        text = " ".join(e.get("text", "") for e in ev)
        ok("debugfs is here but can't be run (" in text and _as_shown(got[0][2]) in text and "missing some of its parts" not in text,
           "and the user sees that: " + text)
        ok(_terminal_words_in(ev) == [], "in the app's words")
        # one that starts and dies at once (on Windows: a missing DLL) is reported with its status
        ok(A._run_problem([sys.executable, "-c", "import sys; sys.stderr.write('cannot open shared object\\n'); sys.exit(127)"])
           == "it stopped at once with status 127 (cannot open shared object)", "a tool that dies at once")
        ok(A._run_problem([sys.executable, "-c", "import sys; sys.exit(1)"]) is None, "status 1 (usage) still counts as running")
        # check-tools: exit status 1 and one BROKEN line per part, each with its reason
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = A.check_tools([])
        out = buf.getvalue()
        ok(rc == 1 and "BROKEN   debugfs is here but can't be run (" in out and "OK " not in out, "check-tools fails with the reason: " + out)
    finally:
        os.environ.clear(); os.environ.update(old_env)
        A._required_tools_missing, H._path_applied, F._lib, F._lib_path, F._lib_refused = saved
        shutil.rmtree(tools, ignore_errors=True)
    # and the terminal tool still says exactly what it said
    tui = A.UI()
    ok(tui.in_app is False and tui.t("terminal", "app") == "terminal", "terminal wording is the default")
    ok(A._again(tui, "restore", "run this again: ./mx5-flex restore") == "run this again: ./mx5-flex restore", "terminal resume line")
    ok("(Mac .zip)" in A.INSTALL_INTRO and "(Mac .zip)" in A.RESTORE_INTRO, "terminal intros untouched")
    for intro in (A.APP_INSTALL_INTRO, A.APP_RESTORE_INTRO):
        ok(not any(w in intro for w in TERMINAL_ONLY_WORDS) and ".app" in intro and "Windows version" in intro, "app intro")


# --------------------------------------------------------------------------- Windows updaters / 7-Zip
def _fake_7z(folder, name):
    p = os.path.join(folder, name + (".exe" if os.name == "nt" else ""))
    open(p, "w").write("#!/bin/sh\nexit 0\n"); os.chmod(p, 0o755)
    return p

def test_ci_publishes_an_installer_only_after_all_platforms_compare_equal():
    """The flash gate on one platform cannot see a mistake that platform makes in both the build and
    its reference; the workflow's compare job can. So: every build platform must be in the compare,
    the installers are held as "unverified" by the build job, become downloads only in a job that
    needs compare, and the held copies are deleted at the end of every run."""
    import re
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    wf = open(os.path.join(root, ".github", "workflows", "desktop.yml"), encoding="utf-8").read()
    build, rest = wf.split("\n  compare:\n", 1)
    compare, rest = rest.split("\n  publish:\n", 1)
    publish, discard = rest.split("\n  discard:\n", 1)
    rows = re.findall(r"- \{ name: ([\w-]+),", build)
    ok(len(rows) == 3 and "windows-x64" in rows, f"build platforms: {rows}")
    want = re.search(r'PLATFORMS: "([^"]+)"', compare).group(1).split()
    ok(sorted(want) == sorted(rows), f"compare requires every build platform, Windows included: {want}")
    ok("sorted(seen) != want" in compare and "!= 1" in compare and "sys.exit(" in compare, "compare fails unless all are present and identical")
    ok("needs: build" in compare and "if:" not in compare, "compare does not run (and so nothing is published) if any build failed")
    ok("MX5-flex-" not in build and 'name: "unverified-${{ matrix.name }}"' in build, "the build job only holds installers as unverified")
    ok("needs: [compare, suites-linux]" in publish and "if:" not in publish, "installers are published only after compare passed (and the Linux suites)")
    ok(sorted(re.findall(r"name: MX5-flex-([\w-]+),", publish)) == sorted(rows), "one download per platform")
    ok("if: always()" in discard and 'startswith("unverified-")' in discard and "-X DELETE" in discard,
       "unverified installers are deleted at the end of every run")
    # every bundled part is loaded or run right after the tools are built, on every platform, and
    # on Windows once more from where the installer put it, before anything is uploaded
    names = re.findall(r"- name: (.+)", build)
    first = "Every bundled tool loads and runs (native Python)"
    ok(first in names and names.index(first) == names.index("Build bundled tools (macOS)") + 1, f"tools are checked right after they are built: {names}")
    step = build.split("- name: " + first, 1)[1].split("- name:", 1)[0]
    ok("if:" not in step and "HRPATCH_FASTBOOT: libusb" in step and "HRPATCH_TOOLS_DIR:" in step and "python -m hrpatch check-tools" in step,
       "by the native Python, with the app's settings, on every platform")
    inst = "The installed app's tools load and run (Windows)"
    ok(inst in names and names.index(inst) > names.index("Build the app (unsigned)"), "the installed copy is checked after the app is built")
    step = build.split("- name: " + inst, 1)[1]
    ok(step.index("check-tools") < step.index("upload-artifact") and '"/S"' in step and "$LASTEXITCODE -ne 0" in step,
       "and before the installer is uploaded")
    tools_sh = open(os.path.join(root, "desktop", "tools", "build-tools.sh"), encoding="utf-8").read()
    ok('find "$out" -maxdepth 1 -type f -exec chmod 755 {} +' in tools_sh
       and tools_sh.index("-exec chmod 755") > tools_sh.index('cp 7zip-pkg/x64/7za.exe "$out/"'),
       "the tools build makes every shipped program and library executable, after the last one is copied in")

def test_bundled_7zip_is_preferred():
    from hrpatch import installer as I
    old = dict(os.environ)
    tools = _scratch("hr tools "); sysbin = _scratch("hrsys-")
    try:
        _fake_7z(sysbin, "7zz"); _fake_7z(sysbin, "7z")
        os.environ["PATH"] = sysbin
        os.environ.pop("HRPATCH_TOOLS_DIR", None)
        ok(I._find_7z() == "7zz", "terminal tool: the system 7-Zip, by name")
        os.environ["HRPATCH_TOOLS_DIR"] = tools                 # the app: an empty tools folder
        ok(I._find_7z() is None and not I.has_7z(), "the app never falls back to a system 7-Zip")
        bundled = _fake_7z(tools, "7za")                        # what the Windows app ships
        same = lambda a, b: a is not None and os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
        ok(same(I._find_7z(), bundled), f"the bundled 7za wins over a system 7zz/7z: {I._find_7z()!r} vs {bundled!r}")
        ok(I._find_7z() == bundled, f"and it is named exactly as the file is: {I._find_7z()!r}")
        ok(os.path.isabs(I._find_7z()) and " " in I._find_7z(), "full path, folder with a space")
        cwd = os.getcwd()
        try:                                                    # a 7-Zip in the current folder is never picked up
            os.chdir(sysbin)
            ok(same(I._find_7z(), bundled), "a 7zz in the current folder does not win")
        finally:
            os.chdir(cwd)
        os.environ["PATH"] = ""
        ok(I._find_7z() == bundled and I.has_7z(), "works with nothing on PATH at all")
        os.remove(bundled)
        os.environ["PATH"] = sysbin
        ok(I._find_7z() is None and not I.has_7z(), "no bundled 7-Zip: reported as missing, the system one is not used")
    finally:
        os.environ.clear(); os.environ.update(old)

def test_windows_updater_that_cannot_be_opened_says_use_mac_zips():
    """Whatever goes wrong with a Windows updater, the user is told to use the Mac .zip versions —
    never 'could not locate Update.img', never 'not a HeadRush installer'."""
    from hrpatch import installer as I
    old = dict(os.environ)
    saved = (I._find_7z, I.identify)
    work = _scratch("hrwin-")
    try:
        exe = os.path.join(work, "HeadRush MX5 2.7 Firmware Updater - Win.exe")
        open(exe, "wb").write(b"MZ" + b"\0" * 4096)             # a Windows program with no firmware
        ok(I.is_windows_updater(exe), "seen as a Windows file")

        def run(tools_dir):
            os.environ.pop("HRPATCH_TOOLS_DIR", None)
            if tools_dir:
                os.environ["HRPATCH_TOOLS_DIR"] = tools_dir
            ui, out = _ui([])
            got = A._identify_file(ui, exe)
            return got, " ".join(e.get("text", "") for e in _events(out))

        # 1. no 7-Zip at all, terminal tool
        I._find_7z = lambda: None
        got, text = run(None)
        ok(got is None and "Use the Mac .zip versions instead." in text, "no 7-Zip: use the Mac zips")
        ok("setup.sh" in text, "terminal tool also says how to get 7-Zip")
        ok("Update.img" not in text and "Checking the file" not in text, "stopped before the engine tried")
        # 2. no 7-Zip in the app (should be impossible, but must still be clear)
        got, text = run(work)
        ok(got is None and "Use the Mac .zip versions instead." in text and "setup.sh" not in text,
           "app: same sentence, no terminal advice")
        # 3. 7-Zip is there but nothing usable came out (it could not run, or not a HeadRush file)
        fake = _fake_7z(_scratch("hr7z-"), "7zz")
        I._find_7z = lambda: fake
        got, text = run(work)
        ok(got is None and "Use the Mac .zip versions instead." in text, "extraction failed: use the Mac zips")
        ok("Update.img" not in text and "not a HeadRush installer" not in text, "no cryptic wording")
        # 4. a 7-Zip that cannot even start (damaged, or blocked): same sentence, no crash
        os.chmod(fake, 0o644); open(fake, "w").write("not a program")
        got, text = run(work)
        ok(got is None and "Use the Mac .zip versions instead." in text, "7-Zip cannot start: use the Mac zips")
        # a good file is passed through untouched
        I.identify = lambda p, deep=False: I.Identity(product="mx5", label="MX5", version="2.7")
        got, text = run(work)
        ok(got is not None and got.product == "mx5" and "Mac .zip" not in text, "a good Windows updater passes")
    finally:
        I._find_7z, I.identify = saved
        os.environ.clear(); os.environ.update(old)


# --------------------------------------------------------------------------- unzipped Mac updater (.app)
def _make_app_folder(parent, name="HeadRush MX5 2.7 Firmware Updater.app", img=None):
    """A stand-in for what Safari leaves after unzipping the Mac updater: a ".app" FOLDER with the
    firmware at Contents/Resources/Update.img and the updater program in Contents/MacOS/."""
    from hrpatch import containers as C
    import lzma
    if img is None:
        img = C.build_mx5_image("inmusic,hg04", "0763301a", [
            C.Payload("splash", "Splash", "xz", lzma.compress(b"SPLASH" * 100, preset=1)),
            C.Payload("rootfs", "Root filesystem", "xz", lzma.compress(b"ROOTFS" * 5000, preset=1)),
        ], description="HG04 upgrade image")
    app = os.path.join(parent, name)
    os.makedirs(os.path.join(app, "Contents", "Resources")); os.makedirs(os.path.join(app, "Contents", "MacOS"))
    open(os.path.join(app, "Contents", "Resources", "Update.img"), "wb").write(img)
    open(os.path.join(app, "Contents", "MacOS", "Firmware Updater"), "wb").write(b"\xcf\xfa\xed\xfe" + b"PROGRAM-BYTES" * 50)
    open(os.path.join(app, "Contents", "Info.plist"), "w").write("<plist/>")
    return app, img

def _snapshot(folder):
    return sorted((os.path.relpath(os.path.join(r, f), folder), open(os.path.join(r, f), "rb").read())
                  for r, _d, fs in os.walk(folder) for f in fs)

def test_unzipped_mac_updater_folder_is_accepted():
    import shutil, zipfile
    from hrpatch import installer as I
    base = tempfile.mkdtemp(prefix="hr app test ")                 # a path with spaces, on purpose
    try:
        app, img = _make_app_folder(os.path.join(base, "My Downloads"))
        ok(" " in app and os.path.isdir(app), "the updater is a folder, in a path with spaces")
        before = _snapshot(app)

        # the firmware comes out as a COPY in the work folder, byte for byte
        got = I.extract_update_img(app, os.path.join(base, "w1"))
        ok(open(got, "rb").read() == img, "Update.img read from Contents/Resources")
        ok(not os.path.abspath(got).startswith(os.path.abspath(app)), "a copy, never a path inside the user's folder")
        # identified by content, exactly like the zip of the same folder
        ident = I.identify(app)
        ok(ident.product == "mx5" and ident.ok, "identified as an MX5 updater by its contents")
        ok(I.identify(app + os.sep).product == "mx5", "a trailing slash (dragged-in folder) is fine")
        zpath = os.path.join(base, "Updater - Mac.zip")
        with zipfile.ZipFile(zpath, "w") as z:                      # what Finder > Compress makes
            for rel, data in before:
                z.writestr(os.path.basename(app) + "/" + rel.replace(os.sep, "/"), data)
        zi = I.identify(zpath)
        ok((zi.product, zi.ok, zi.problem) == (ident.product, ident.ok, ident.problem), "same answer as the .zip")
        # the name is never trusted: a renamed folder still works, an empty ".app" does not
        plain = os.path.join(base, "some folder"); shutil.copytree(app, plain)
        ok(I.identify(plain).product == "mx5", "a renamed folder is still identified")
        fake = os.path.join(base, "HeadRush MX5 2.7 Firmware Updater 2.app"); os.makedirs(fake)
        ok(I.identify(fake).problem == "not_installer", "a .app with no firmware is not an installer")

        # every file is available for the unlock-code scan, as from the zip
        files = I.extract_installer_files(app, os.path.join(base, "w2"))
        rels = sorted(os.path.relpath(f, os.path.join(base, "w2")).replace(os.sep, "/") for f in files)
        ok("Contents/MacOS/Firmware Updater" in rels and "Contents/Resources/Update.img" in rels, "updater program copied for scanning")
        zfiles = I.extract_installer_files(zpath, os.path.join(base, "w3"))
        ok(sorted(os.path.basename(f) for f in zfiles) == sorted(os.path.basename(f) for f in files), "same files as from the zip")

        # a folder holding BOTH updaters is refused rather than guessed at
        both = os.path.join(base, "Downloads with both")
        _make_app_folder(both, "HeadRush MX5 2.7 Firmware Updater.app")
        _make_app_folder(both, "HeadRush Flex Prime 5.2.0 Firmware Updater.app")
        ok(I.identify(both).problem == "not_installer", "two updaters in one folder: refused")
        # links are never followed out of the folder
        if hasattr(os, "symlink"):
            outside = os.path.join(base, "outside.bin"); open(outside, "wb").write(b"SECRET")
            linked = os.path.join(base, "linked"); shutil.copytree(app, linked)
            try:
                os.symlink(outside, os.path.join(linked, "Contents", "MacOS", "link"))
                os.symlink(base, os.path.join(linked, "Contents", "loop"))
                got_files = I.extract_installer_files(linked, os.path.join(base, "w4"))
                ok(all(open(f, "rb").read() != b"SECRET" for f in got_files) and len(got_files) == len(files),
                   "symbolic links are skipped")
            except OSError:
                pass                                                # no permission to make links (Windows)

        # the digest used for the reuse receipt: stable, and sensitive to any change
        d1 = I.installer_digest(app)
        ok(d1 == I.installer_digest(app + os.sep) == I.installer_digest(plain), "digest depends on contents only")
        open(os.path.join(plain, "Contents", "MacOS", "Firmware Updater"), "ab").write(b"!")
        ok(I.installer_digest(plain) != d1, "digest changes when a file changes")
        import hashlib
        ok(I.installer_digest(zpath) == hashlib.sha256(open(zpath, "rb").read()).hexdigest(), "a file's digest is still its SHA-256")

        ok(_snapshot(app) == before, "the user's folder was only read")
    finally:
        shutil.rmtree(base, ignore_errors=True)

def test_path_prompt_accepts_a_folder_only_for_installers():
    import shutil
    base = tempfile.mkdtemp(prefix="hr app prompt ")
    old_in = sys.stdin
    try:
        app, _ = _make_app_folder(base)
        # the desktop app: the picker / drag-in hands over the literal path
        ui, out = _ui([{"id": 1, "answer": app}])
        ok(ui.ask_path("Choose: ", "installer") == app, "app: a .app folder is accepted as an installer")
        ui, out = _ui([{"id": 1, "answer": app}, {"id": 2, "answer": os.path.join(app, "Contents", "Info.plist")}])
        ok(ui.ask_path("Choose: ", "file").endswith("Info.plist"), "other prompts still want a file")
        ok(any("couldn't find" in e.get("text", "") for e in _events(out)), "and say so for a folder")
        # the terminal tool: dragged into Terminal = escaped spaces and a trailing slash; or quoted
        typed_forms = ['"%s/"' % app, "'%s'" % app]
        if not windows_only_skip("terminal_drag_in_forms"):
            typed_forms.insert(0, app.replace(" ", "\\ ") + "/")
        for typed in typed_forms:
            sys.stdin = io.StringIO(typed + "\n")
            tui = A.UI()
            _o, sys.stdout = sys.stdout, io.StringIO()
            try:
                got = tui.ask_path("Drag: ", "installer")
            finally:
                sys.stdout = _o
            ok(got == app, f"terminal: accepted {typed[:12]}...")
        missing = os.path.join(base, "nope.app")
        ui, out = _ui([{"id": 1, "answer": missing}, {"id": 2, "answer": app}])
        ok(ui.ask_path("Choose: ", "installer") == app, "a missing folder re-asks")
    finally:
        sys.stdin = old_in
        shutil.rmtree(base, ignore_errors=True)


# --------------------------------------------------------------------------- download: where it failed, retry, never-sent
def _flash_file(dev, payload, work=None):
    d = work or _scratch("hrtmp-")
    p = os.path.join(d, "img.bin"); open(p, "wb").write(payload)
    try:
        del F.last_details[:]
        return _run(dev, "flash", "rootfs", p)
    finally:
        if not work:
            shutil.rmtree(d, ignore_errors=True)

def test_download_failure_says_where_and_carries_libusbs_name():
    payload = os.urandom(3 * F.CHUNK + 777)
    dev = FakeMX5(); dev.stall_always = True
    rc, out = _flash_file(dev, payload)
    ok(rc == 1 and f"download failed in data chunk 1 of 4 (0 of {len(payload)} bytes sent): "
       "USB write failed (libusb error -9, LIBUSB_ERROR_PIPE)" in out, "the chunk, the bytes and libusb's own name: " + out)
    ok(F.never_sent("rootfs") in out and "flash" not in dev.verbs() and dev.flashed is None,
       "flash:rootfs was never sent, and the output says so")
    ok(dev.downloads == 1 and not R._flash_succeeded(rc, out) and R._never_sent("rootfs", out),
       "with a device that cannot be brought back there is no second try, and recon reads it as never sent")
    notes = "\n".join(F.last_details)
    ok("download attempt 1 of 3 FAILED" in notes and "recover: clear_halt" in notes and "recover: reset_device" in notes
       and "finishing the abandoned download with zeros" in notes, "every recovery step is in the details: " + notes)
    dev = FakeMX5(); dev.stall = {"command": 3}
    rc, out = _flash_file(dev, payload)
    ok("download failed writing the 'download:' command: USB write failed (libusb error -9, LIBUSB_ERROR_PIPE)" in out
       and F.never_sent("rootfs") in out, "a failure of the download: command itself is named as that: " + out)
    dev = FakeMX5(); dev.stall = {3: 9}
    rc, out = _flash_file(dev, payload)
    ok(f"in data chunk 3 of 4 ({2 * F.CHUNK} of {len(payload)} bytes sent)" in out, "a later chunk: " + out)

def test_failed_download_is_retried_whole_and_flash_is_sent_once():
    payload = os.urandom(3 * F.CHUNK + 12345)
    # the link fails once in the middle; the device keeps waiting for data (as on Windows, where a
    # reset is only a pipe reset): the abandoned download is finished with zeros, then sent again
    dev = FakeMX5(); dev.stall = {2: 1}
    rc, out = _flash_file(dev, payload)
    ok(rc == 0 and R._flash_succeeded(rc, out) and "(try 2 of 3)" in out, "second try succeeds: " + out)
    ok(dev.flashed == ("rootfs", payload), "what was flashed is exactly the image, from its first byte, not a continued download")
    ok(dev.verbs().count("flash") == 1 and dev.downloads == 2 and dev.verbs()[-1] == "flash",
       f"two downloads, ONE flash, and flash is the last thing sent: {dev.verbs()}")
    ok(F.never_sent("rootfs") not in out, "no never-sent line on success")
    ok(dev.recover_calls[:2] == ["clear_halt", "reset"], f"clear the halt, then reset, then the zeros: {dev.recover_calls}")
    # where a reset really re-enumerates the device (macOS, Linux), that is enough: no zeros
    dev = FakeMX5(); dev.stall = {2: 1}; dev.reset_works = True
    rc, out = _flash_file(dev, payload)
    ok(rc == 0 and dev.flashed == ("rootfs", payload) and "<zeros>" not in dev.cmds, "reset alone: " + out)
    # three failed tries: give up, nothing sent
    dev = FakeMX5(); dev.stall = {1: 1, 2: 1, 3: 1}
    dev2 = FakeMX5(); dev2.stall = {1: 1}; dev2.reset_works = True
    for d, want_downloads in ((dev2, 2),):
        rc, out = _flash_file(d, payload)
        ok(rc == 0 and d.downloads == want_downloads, "one failure, one retry")
    class Thrice(FakeMX5):
        def write(self, data, timeout):
            if self.expect and any(data[:64]) and self.downloads <= 3 and self.n_data == 0 and not self.halted:
                self.n_data += 1; raise self._pipe_error()
            return FakeMX5.write(self, data, timeout)
    dev = Thrice(); dev.reset_works = True
    rc, out = _flash_file(dev, payload)
    ok(rc == 1 and dev.downloads == F.DOWNLOAD_ATTEMPTS == 3 and "flash" not in dev.verbs() and F.never_sent("rootfs") in out,
       f"three whole tries, then stop with nothing written: {dev.downloads} downloads; {out}")
    # the device itself refusing the download is an answer, not a link fault: no retry
    class Refuses(FakeMX5):
        def write(self, data, timeout):
            if not self.expect and data.startswith(b"download:"):
                self.cmds.append(data.decode()); self.downloads += 1; self.replies.append(b"FAILnot allowed"); return
            return FakeMX5.write(self, data, timeout)
    dev = Refuses()
    rc, out = _flash_file(dev, payload)
    ok(rc == 1 and dev.downloads == 1 and "remote: 'not allowed'" in out and F.never_sent("rootfs") in out, "a FAIL from the device: " + out)

def test_flash_is_never_retried_and_never_called_unwritten_once_sent():
    payload = os.urandom(F.CHUNK + 5)
    dev = FakeMX5(); dev.die_on_flash_reply = True
    began = []
    saved = F.on_write_begins
    F.on_write_begins = lambda: began.append(list(dev.verbs()))
    try:
        rc, out = _flash_file(dev, payload)
    finally:
        F.on_write_begins = saved
    ok(rc == 1 and "Writing 'rootfs' FAILED (USB read failed (libusb error -7, LIBUSB_ERROR_TIMEOUT))" in out, "the failure is on the Writing line: " + out)
    ok(F.never_sent("rootfs") not in out and not R._never_sent("rootfs", out), "and nothing claims it was never sent")
    ok(dev.verbs().count("flash") == 1 and dev.downloads == 1, "flash was sent once and not again; no new download either")
    ok(began == [["getvar", "download"]], f"the front-end was told the write begins after the download and before flash: {began}")
    dev = FakeMX5(fail_flash=True)
    rc, out = _flash_file(dev, payload)
    ok(rc == 1 and "Writing 'rootfs' FAILED (remote: 'write error')" in out and F.never_sent("rootfs") not in out
       and dev.verbs().count("flash") == 1, "a FAIL reply to flash: not retried, not called unwritten")
    # if the front-end cannot be told, flash is not sent at all
    dev = FakeMX5()
    def boom(): raise RuntimeError("no lock")
    F.on_write_begins = boom
    try:
        rc, out = _flash_file(dev, payload)
    finally:
        F.on_write_begins = saved
    ok(rc == 1 and "flash" not in dev.verbs() and F.never_sent("rootfs") in out, "no lock, no write: " + out)

def test_successful_flash_puts_the_same_bytes_on_the_wire_as_before():
    """The path that works today (macOS) must not change: the same commands in the same order and
    the image in the same 1 MiB pieces, each passed with the caller's timeout."""
    payload = os.urandom(2 * F.CHUNK + 99)
    seen = []
    class Spy(FakeMX5):
        def write(self, data, timeout):
            seen.append((len(data), timeout, bytes(data[:9])))
            return FakeMX5.write(self, data, timeout)
    dev = Spy()
    rc, out = _flash_file(dev, payload)
    ok(rc == 0 and dev.flashed == ("rootfs", payload), out)
    ok(dev.cmds == ["getvar:max-download-size", f"download:{len(payload):08x}", "flash:rootfs"], f"commands: {dev.cmds}")
    ok([n for n, _t, _h in seen] == [24, 17, F.CHUNK, F.CHUNK, 99, 12] and {t for _n, t, _h in seen} == {5},
       f"sizes and timeouts of every write: {[(n, t) for n, t, _ in seen]}")
    ok(F.CHUNK == 1024 * 1024, "1 MiB pieces, as HeadRush's own updater sends")

# --------------------------------------------------------------------------- the USB test: unlock, then download only
def test_usb_test_can_only_send_getvar_the_unlock_and_download():
    import ast, inspect, subprocess
    # 1. the allow-list: exactly this one new shape
    for good in (("usb-test-download", "1"), ("usb-test-download", str(R.USB_TEST_BYTES)), ("usb-test-download", str(R.CONFIRMED_ROOTFS_SLOT_BYTES))):
        R._assert_safe_fastboot(good); ok(True, f"allowed: {good}")
    for bad in (("usb-test-download",), ("usb-test-download", "0"), ("usb-test-download", str(R.CONFIRMED_ROOTFS_SLOT_BYTES + 1)),
                ("usb-test-download", "12x"), ("usb-test-download", "-5"), ("usb-test-download", "١٢"), ("usb-test-download", 5),
                ("usb-test-download", "5", "rootfs"), ("usb-test-download", "5", "flash"), ("usb-test", "5"),
                ("stage", "x.img"), ("erase", "rootfs"), ("flash", "uboot", "x"), ("reboot", "bootloader"), ("oem", "unlock")):
        try:
            R._assert_safe_fastboot(bad); ok(False, f"{bad} should be refused")
        except RuntimeError:
            ok(True, "refused")
    from hrpatch import knowngood as KG
    ok(R.USB_TEST_BYTES == 448 * 1024 * 1024 == KG.KNOWN_GOOD["live"]["size"], "the test sends exactly as much as the real image")
    # 2. it is never handed to the fastboot program
    old = dict(os.environ); calls = []
    real_run = subprocess.run
    subprocess.run = lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError("fastboot program started"))
    try:
        os.environ["HRPATCH_FASTBOOT"] = "exe"
        rc, out = R._fb_run("usb-test-download", "4096")
        ok(rc != 0 and calls == [] and "libusb" in out, "with the fastboot program selected the test is refused, nothing runs: " + out)
        try:
            R.usb_test(); ok(False, "usb_test must refuse without libusb")
        except R.FlashError as e:
            ok(e.nothing_written and calls == [], "and recon.usb_test stops before anything")
    finally:
        subprocess.run = real_run; os.environ.clear(); os.environ.update(old)
    # 3. the session of the test's download cannot put anything else on the wire
    dev = FakeMX5()
    s = F.DownloadOnlySession(dev)
    for cmd in ("flash:rootfs", "erase:rootfs", "reboot", "reboot-bootloader", "oem x", "boot", "continue", "set_active:a", "upload"):
        try:
            s.simple(cmd, 5); ok(False, f"{cmd} went out")
        except F.TransportError:
            ok(True, "refused")
    ok(dev.cmds == [], "none of them reached the device")
    # 4. the order. The MX5's bootloader (0.4) answers a download with "permission denied" until
    #    it has had the unlock, so the unlock goes FIRST, then the download: the order of a flash.
    size = 2 * F.CHUNK + 4096
    unlock = f"oem {_TEST_UNLOCK.decode()}"
    with _LibusbRoute():
        # as it was sent before (no unlock): the device refuses, exactly as in the field
        dev = FakeMX5(locked=True)
        rc, out = F.run_on_session(F.Session(dev), ["usb-test-download", str(size)], 5)
        ok(rc != 0 and "FAILED (remote: 'permission denied')" in out and dev.data == b"", "a locked MX5 refuses a download that comes before the unlock: " + out.splitlines()[0])
        # without a loaded, verified code nothing at all is sent
        dev = FakeMX5(locked=True); _FakeUsb.plugged = [dev]
        R.clear_oem_unlock()
        try:
            R.usb_test(size=size); ok(False, "usb_test ran without an unlock code")
        except R.FlashError as e:
            ok(e.nothing_written and dev.cmds == [] and "no verified unlock code is loaded" in str(e), "no verified code loaded: nothing is sent, not even a query")
        # with it: queries, the unlock once, then the download, and nothing else
        R._loaded_oem_unlock = _TEST_UNLOCK.decode()
        dev = FakeMX5(locked=True); _FakeUsb.plugged = [dev]
        tr = R.usb_test(size=size)
        i_oem, i_dl = dev.cmds.index(unlock), next(i for i, c in enumerate(dev.cmds) if c.startswith("download:"))
        ok(dev.cmds.count(unlock) == 1 and i_oem < i_dl and all(c.startswith("getvar:") for c in dev.cmds[:i_oem]),
           f"the queries, then the one verified unlock, then the download: {dev.verbs()}")
        ok(len(dev.data) == size and dev.data[:17] == b"MX5-FLEX USB TEST" and dev.flashed is None and not dev.locked, "the locked MX5 took the whole test download, and nothing was written")
        labels = [l for l, _o in tr if not l.endswith("USB details")]
        ok(labels[-2:] == ["oem <unlock>", "usb-test download"] and _TEST_UNLOCK.decode() not in repr(tr), f"the transcript has the steps in that order, the code masked: {labels[-2:]}")
        # an unlock the MX5 refuses: no download after it
        dev = FakeMX5(locked=True, fail_oem=True); _FakeUsb.plugged = [dev]
        try:
            R.usb_test(size=size); ok(False, "a refused unlock was ignored")
        except R.FlashError as e:
            ok(e.nothing_written and "download" not in dev.verbs() and dev.cmds.count(unlock) == 1 and "the unlock step failed" in str(e)
               and _TEST_UNLOCK.decode() not in str(e) + repr(e.transcript), "a refused unlock: no download is sent, and the code is not shown")
    # 5. whatever happens during the test, the device only ever sees getvar, the one unlock and
    #    download (and zeros while a failed download is finished); never flash, erase or reboot
    def faults(d, kind):
        if kind == "stall once": d.stall = {2: 1}
        if kind == "stall once, reset works": d.stall = {1: 1}; d.reset_works = True
        if kind == "always": d.stall_always = True
        if kind == "command": d.stall = {"command": 1}; d.reset_works = True
        return d
    for kind in ("clean", "stall once", "stall once, reset works", "always", "command"):
        with _LibusbRoute():
            R._loaded_oem_unlock = _TEST_UNLOCK.decode()
            dev = faults(FakeMX5(locked=True), kind); _FakeUsb.plugged = [dev]
            try:
                tr = R.usb_test(size=size); failed = None
            except R.FlashError as e:
                tr, failed = e.transcript, e
            ok(set(dev.verbs()) <= {"getvar", "oem", "download", "<zeros>"}, f"{kind}: only getvar, the unlock and download reached the device: {sorted(set(dev.verbs()))}")
            ok(dev.flashed is None and not any(c.startswith(("flash", "erase", "reboot")) for c in dev.cmds)
               and [c for c in dev.cmds if c.startswith("oem")] == [unlock], f"{kind}: nothing written, no restart, the one unlock once")
            ok((failed is None) == (kind != "always"), f"{kind}: {'fails' if kind == 'always' else 'succeeds'}: {failed}")
            if failed is None:
                last = [o for l, o in tr if not l.endswith("USB details")][-1]
                ok("usb-test:" in last and "MB/s" in last and "(download only: no write command was sent)" in last, f"{kind}: speed reported: {last}")
                ok(dev.data[:17] == b"MX5-FLEX USB TEST" and len(dev.data) == size, f"{kind}: made-up pattern data of the asked size")
            else:
                ok(failed.nothing_written and any("LIBUSB_ERROR_PIPE" in o for _l, o in tr), "the error is in the transcript in full")
            ok(any(l.endswith("USB details") and "device: simulated MX5" in o for l, o in tr), f"{kind}: the USB details are in the transcript")
    # an MX5 that is not an MX5, or that cannot take the size: neither unlock nor download is sent
    with _LibusbRoute():
        R._loaded_oem_unlock = _TEST_UNLOCK.decode()
        dev = FakeMX5(bootloader="0.3"); _FakeUsb.plugged = [dev]
        try:
            R.usb_test(size=size); ok(False, "wrong bootloader accepted")
        except R.FlashError:
            ok(set(dev.verbs()) == {"getvar"}, "wrong bootloader: no unlock, no download")
        dev = FakeMX5(max_download=4096); _FakeUsb.plugged = [dev]
        try:
            R.usb_test(size=size); ok(False, "too large accepted")
        except R.FlashError:
            ok(set(dev.verbs()) == {"getvar"}, "larger than max-download-size: no unlock, no download")
    # 6. statically: recon.usb_test issues getvar, the loaded unlock and the test verb, in that
    #    order and nothing else; the app's test flow uses nothing of recon but usb_test, and reads
    #    the unlock code the one way an install does (no flash)
    tree = ast.parse(inspect.getsource(R.usb_test))
    verbs = []
    called = [getattr(n.func, "id", getattr(n.func, "attr", "")) for n in ast.walk(tree) if isinstance(n, ast.Call)]
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "step":
            verbs.append((n.lineno, ast.unparse(n.args[1]), ast.unparse(n.args[2]) if len(n.args) > 2 else ""))
    ok(not set(called) & {"flash_rootfs", "load_oem_unlock", "register_known_oem_unlock", "_fb"}, f"no flash and no reading of a code in usb_test: {sorted(set(called))}")
    ok([v for _l, v, _a in sorted(verbs)] == ["'getvar'", "'oem'", "USB_TEST_VERB"] and [a for _l, v, a in verbs if v == "'oem'"] == ["_loaded_oem_unlock"],
       f"usb_test issues getvar, then the loaded unlock, then the download: {sorted(verbs)}")
    src = inspect.getsource(A.usb_test)
    used = sorted(set(n.attr for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Attribute) and getattr(n.value, "id", "") == "R"))
    ok(used == ["FlashError", "usb_test"], f"the app's USB test uses only this of recon: {used}")
    ok(src.count("_load_unlock(ui, mx5)") == 1 and src.index("_wait_for_mx5(ui)") < src.index("_load_unlock(ui, mx5)") < src.index("R.usb_test()")
       and "_flash_with_timer" not in src, "the code is read and verified before the test starts; there is no flash")

def test_usb_test_flow_in_the_app_and_from_the_command_line():
    from hrpatch import cli
    saved_bytes = R.USB_TEST_BYTES
    saved_default = R.usb_test.__defaults__
    saved_get = A._get_installer
    R.usb_test.__defaults__ = (None, 2 * F.CHUNK + 4096, "0.4")          # a small one: the flow is the same
    try:
        with _LibusbRoute() as work:
            # the MX5 updater is stood in for by a file that holds the (made-up) verified code;
            # reading and verifying the code from it stays REAL
            mx5file = os.path.join(work, "mx5.bin"); open(mx5file, "wb").write(b"pad" + _TEST_UNLOCK + b"pad")
            asked = []
            A._get_installer = lambda ui, want, prompt: (asked.append((want, prompt)), (mx5file, None))[1]
            unlock = f"oem {_TEST_UNLOCK.decode()}"
            dev = FakeMX5(locked=True); _FakeUsb.plugged = [dev]
            out = io.StringIO(); sys.stdin = io.StringIO(""); sys.stdout = out
            try:
                rc = cli.main(["usb-test", "--json", "--build-dir", work])
            finally:
                sys.stdout = sys.__stdout__
            ev = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
            text = "\n".join(e.get("text", "") for e in ev)
            ok(rc == 0 and "The USB connection works" in text and "MB/s" in text, "`hrpatch usb-test --json` reports the speed on a locked MX5:\n" + text[-900:])
            ok("Nothing was written to your MX5." in text and "it starts as before" in text, "and says nothing was written")
            ok(len(asked) == 1 and asked[0][0] == "mx5" and "1 of 2 - Your MX5 updater" in text and "2 of 2 - USB test" in text
               and "You'll need the MX5 2.7 updater" in text and "unlock code, which is read from your own updater" in " ".join(text.split()),
               "it asks for the MX5 2.7 updater once, and says why")
            ok(not any(e.get("event") == "prompt" for e in ev) and not any(e.get("event") == "critical" for e in ev),
               "it asks for no word (no FLASH) and never locks Stop")
            ok(set(dev.verbs()) == {"getvar", "oem", "download"} and dev.cmds.count(unlock) == 1
               and dev.cmds.index(unlock) < next(i for i, c in enumerate(dev.cmds) if c.startswith("download:")) and _terminal_words_in(ev) == [],
               f"device saw the unlock, then the download: {dev.verbs()}")
            ok(_TEST_UNLOCK.decode() not in json.dumps(ev), "the unlock code is nowhere on the app's wire")
            logs = "".join(open(os.path.join(r, f), encoding="utf-8", errors="replace").read() for r, _d, fs in os.walk(os.path.join(work, "logs")) for f in fs)
            ok("$ fastboot oem <unlock>" in logs and _TEST_UNLOCK.decode() not in logs and logs.index("$ fastboot oem <unlock>") < logs.index("$ fastboot usb-test download"),
               "the log has the unlock step before the download, with the code masked")
            # an updater the code cannot be read from: said, and nothing is sent to the MX5
            badfile = os.path.join(work, "bad.bin"); open(badfile, "wb").write(b"no code in here")
            A._get_installer = lambda ui, want, prompt: (badfile, None)
            dev = FakeMX5(locked=True); _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.usb_test, ["--build-dir", work], [])
            text = "\n".join(e.get("text", "") for e in ev)
            ok(rc == 1 and "I couldn't read the unlock code from your MX5 installer." in text and not set(dev.verbs()) & {"oem", "download"},
               "no code: the test stops before the unlock and the download")
            A._get_installer = lambda ui, want, prompt: (mx5file, None)
            # an MX5 that refuses the unlock: said as the MX5's own refusal, no download
            dev = FakeMX5(locked=True, fail_oem=True); _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.usb_test, ["--build-dir", work], [])
            text = "\n".join(e.get("text", "") for e in ev)
            ok(rc == 1 and "the USB test failed: FAILED (remote: 'denied')" in text and "The MX5 itself refused this step." in text
               and "Nothing was written to your MX5. It will start as before." in text and "download" not in dev.verbs() and _TEST_UNLOCK.decode() not in json.dumps(ev),
               "a refused unlock:\n" + text[-700:])
            # a link that fails once: says so, and that the port is not reliable
            dev = FakeMX5(locked=True); dev.stall = {1: 1}; dev.reset_works = True; _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.usb_test, ["--build-dir", work], [])
            text = "\n".join(e.get("text", "") for e in ev)
            ok(rc == 0 and "download attempt 1 of 3 FAILED" in text and "LIBUSB_ERROR_PIPE" in text and "It needed 2 tries" in text,
               "a retry is shown with its error:\n" + text[-900:])
            # a link that never works: the error in full, nothing written, what to try
            for windows in (False, True):
                dev = FakeMX5(locked=True); dev.stall_always = True; _FakeUsb.plugged = [dev]
                saved_win = H.IS_WINDOWS; H.IS_WINDOWS = windows
                try:
                    rc, ev = _run_app_flow(A.usb_test, ["--build-dir", work], [])
                finally:
                    H.IS_WINDOWS = saved_win
                text = "\n".join(e.get("text", "") for e in ev)
                ok(rc == 1 and "the USB test failed: Sending 'usb-test'" in text and "in data chunk 1 of 3" in text
                   and "libusb error -9, LIBUSB_ERROR_PIPE" in text, "the error in full:\n" + text[-1200:])
                ok("Nothing was written to your MX5. It will start as before." in text and "MAY have been changed" not in text, "nothing written")
                ok(("USB 2.0 hub" in text) == windows and ("a USB port on the back of the computer, no hub, another cable" in text) != windows,
                   f"what to try next ({'Windows' if windows else 'elsewhere'})")
                ok(set(dev.verbs()) <= {"getvar", "oem", "download", "<zeros>"}, "still only getvar, the unlock and download")
                ok(_terminal_words_in(ev) == [], f"app wording: {_terminal_words_in(ev)}")
    finally:
        R.usb_test.__defaults__ = saved_default
        A._get_installer = saved_get
    ok(R.USB_TEST_BYTES == saved_bytes, "size untouched")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    html = open(os.path.join(root, "desktop", "ui", "index.html"), encoding="utf-8").read()
    js = open(os.path.join(root, "desktop", "ui", "app.js"), encoding="utf-8").read()
    rs = open(os.path.join(root, "desktop", "src-tauri", "src", "lib.rs"), encoding="utf-8").read()
    ok('data-flow="usb-test"' in html and 'querySelectorAll("[data-flow]")' in js and '"usb-test"]' in rs,
       "the start screen has the USB test and the shell will start it")

# --------------------------------------------------------------------------- honest messages, and when the lock begins
def test_download_failure_in_the_app_says_nothing_was_written_and_locks_only_for_the_write():
    with _LibusbRoute() as work:
        img = os.path.join(work, "live.img.rootfs.img"); _small_ext4(img, "4096")
        sha = R.sha256_file(img); size = os.path.getsize(img)
        mx5file = os.path.join(work, "mx5.bin"); open(mx5file, "wb").write(b"pad" + _TEST_UNLOCK + b"pad")
        names = ("_get_both_installers", "_get_installer", "_build_or_reuse", "_check_free_space", "_stock_reference", "_stock_image_for")
        saved = {k: getattr(A, k) for k in names}; saved_win = H.IS_WINDOWS
        try:
            A._check_free_space = lambda *a, **k: None
            A._get_both_installers = lambda ui: (mx5file, mx5file)
            A._get_installer = lambda ui, want, prompt: (mx5file, None)
            A._build_or_reuse = lambda ui, flex, mx5, bd, mode: (img, sha, size)
            A._stock_reference = lambda ui, mx5: (sha, size)
            A._stock_image_for = lambda mx5, bd: img
            for windows in (False, True):
                for flow, fn, answers, again in (("install", A.install, INSTALL_APP, "Upgrade"), ("restore", A.restore, ["FLASH"], "Revert")):
                    H.IS_WINDOWS = windows
                    dev = FakeMX5(); dev.stall_always = True; _FakeUsb.plugged = [dev]
                    rc, ev = _run_app_flow(fn, ["--build-dir", work], answers)
                    text = "\n".join(e.get("text", "") for e in ev)
                    where = f"{flow} on {'Windows' if windows else 'a Mac'}"
                    ok(rc == 1 and "Nothing was written to your MX5. It will start as before." in text, f"{where}: says nothing was written:\n" + text[-900:])
                    ok("MAY have been changed" not in text and "may be incomplete" not in text and "Finished!" not in text, f"{where}: and never that it may have changed")
                    ok(not any(e.get("event") == "critical" for e in ev), f"{where}: Stop and Quit were never locked")
                    ok("flash" not in dev.verbs() and "reboot" not in dev.verbs() and dev.flashed is None, f"{where}: nothing was written, no restart")
                    ok(f"choose {again} again" in text and _terminal_words_in(ev) == [], f"{where}: how to try again, in the app's words")
                    if windows:
                        ok("Some older Windows computers can't send firmware over their USB 3.0 ports" in text
                           and "(HeadRush's own updater has the same problem). Try a USB 2.0 hub between the" in text
                           and "computer and the MX5, or use a Mac or a newer PC." in text, "Windows: the USB 3.0 explanation and what to try")
                    else:
                        ok("Try a USB port on the back of the computer, no hub, another cable." in text and "USB 2.0 hub" not in text, "elsewhere: port, hub, cable")
                    log = open(sorted(os.path.join(work, "logs", f) for f in os.listdir(os.path.join(work, "logs")))[-1], encoding="utf-8").read()
                    ok("download attempt 1 of 3 FAILED" in log and "in data chunk 1 of" in log and "LIBUSB_ERROR_PIPE" in log
                       and "device: simulated MX5" in log and F.never_sent("rootfs") in log, f"{where}: the log has where it failed and the USB details")
                    ok(_TEST_UNLOCK.decode() not in log, "and not the unlock code")
            H.IS_WINDOWS = saved_win
            # the lock: begins when flash:rootfs is sent, not while the image is being sent
            order = []
            class Watch(FakeMX5):
                def write(self, data, timeout):
                    if not self.expect and data.startswith(b"flash:"):
                        order.append("flash sent")
                    return FakeMX5.write(self, data, timeout)
            dev = Watch(); _FakeUsb.plugged = [dev]
            real_emit = J.JsonUI._emit
            def emit(self, obj):
                if obj.get("event") == "critical":
                    order.append(f"lock (downloads so far: {dev.downloads}, bytes still expected: {dev.expect})")
                return real_emit(self, obj)
            J.JsonUI._emit = emit
            try:
                rc, ev = _run_app_flow(A.install, ["--build-dir", work], INSTALL_APP)
            finally:
                J.JsonUI._emit = real_emit
            ok(rc == 0 and order == ["lock (downloads so far: 1, bytes still expected: 0)", "flash sent"],
               f"locked after the whole image arrived and before flash went out: {order}")
            # a failure after flash was sent keeps the old, careful message and the lock
            dev = FakeMX5(); dev.die_on_flash_reply = True; _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.install, ["--build-dir", work], INSTALL_APP)
            text = "\n".join(e.get("text", "") for e in ev)
            ok(rc == 1 and "may be incomplete" in text and "MAY have been changed" in text and "Nothing was written" not in text,
               "after flash was sent: may have been changed:\n" + text[-600:])
            ok({"v": 1, "event": "critical", "on": True} in ev and dev.verbs().count("flash") == 1 and "reboot" not in dev.verbs(), "locked, one flash, no restart")
            # a retry that works: the user sees the try, the install finishes, one write
            dev = FakeMX5(); dev.stall = {1: 1}; dev.reset_works = True; _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.install, ["--build-dir", work], INSTALL_APP)
            ok(rc == 0 and dev.verbs().count("flash") == 1 and dev.downloads == 2 and dev.flashed == ("rootfs", open(img, "rb").read()),
               "a failed first try, a whole second one, then the one write")
        finally:
            H.IS_WINDOWS = saved_win
            for k, v in saved.items(): setattr(A, k, v)
    # with Google's fastboot program there is no signal for "flash is being sent": lock from the start, as before
    old = dict(os.environ)
    try:
        os.environ["HRPATCH_FASTBOOT"] = "exe"
        ok(H.fastboot_backend() == "exe", "terminal default")
    finally:
        os.environ.clear(); os.environ.update(old)
    # the waiting hint on Windows
    saved_win = H.IS_WINDOWS
    try:
        H.IS_WINDOWS = True
        ok(A._usb_port_words() == "a USB port on the back of the computer, not a hub", "Windows hint")
        H.IS_WINDOWS = False
        ok(A._usb_port_words() == "this computer", "unchanged elsewhere")
    finally:
        H.IS_WINDOWS = saved_win


# --------------------------------------------------------------------------- reuse a finished build by its content
def _debugfs_w(img, lines):
    """Run debugfs -w commands on an image from a script file (works the same on Windows)."""
    import subprocess
    d = _scratch("hrtmp-")
    try:
        script = os.path.join(d, "cmds"); open(script, "w", newline="\n").write("\n".join(lines) + "\n")
        r = subprocess.run(["debugfs", "-w", "-f", script, img], capture_output=True, text=True)
        ok(r.returncode == 0, f"debugfs -w: {r.stderr[-300:]}")
    finally:
        shutil.rmtree(d, ignore_errors=True)

def _local(d, name, data):
    from hrpatch import slim
    p = os.path.join(d, name); open(p, "wb").write(data)
    return slim.dq(p)

def test_finished_build_is_reused_only_if_identical_to_the_known_good_firmware():
    from hrpatch import knowngood as KG, stage1 as S1, build as B, receipt as RC
    real = KG.KNOWN_GOOD["live"]
    ok(real["tree_sha256"] == "a0b80bafb738f75c6715cb355761c750f73b7c159565d9c6b52a5bea1c0d0bc4" and real["entries"] == 7957
       and real["size"] == 448 * 1024 * 1024 and len(real["hardlinks_sha256"]) == 64,
       "the pin is the firmware this code builds from the official updaters (CI's compare job holds all three platforms to it)")
    work = tempfile.mkdtemp(prefix="hr known good ")
    saved_pins, saved_parity = dict(KG.KNOWN_GOOD), S1.assert_ext4_feature_parity
    names = ("build_one", "assert_stage1_matches_reference")
    saved_b = {k: getattr(B, k) for k in names}; saved_rc = (RC.check_receipt, RC.save_receipt)
    try:
        good = os.path.join(work, "good.img"); _small_ext4(good, "4096")
        _debugfs_w(good, ["mkdir /etc", "mkdir /bin",
                          f"write {_local(work, 'a', b'alpha alpha alpha')} /etc/a",
                          f"write {_local(work, 't', b'#!/bin/sh' + bytes(range(256)))} /bin/tool",
                          "ln /bin/tool /bin/tool2", "sif /bin/tool links_count 2",      # (debugfs ln does not count the link itself)
                          "symlink /bin/sh tool",
                          "sif /bin/tool mode 0100755", "sif /etc/a uid 3", "sif /etc/a gid 4"])
        # a made-up image has not the MX5's ext4 feature set; that check is switched off here
        # except where it is the thing under test
        S1.assert_ext4_feature_parity = lambda img: None
        KG.KNOWN_GOOD["live"] = KG.describe(good)
        def variant(name, cmds=(), after=None):
            p = os.path.join(work, name + ".img"); shutil.copyfile(good, p)
            if cmds: _debugfs_w(p, list(cmds))
            if after: after(p)
            return p
        same, why = KG.check(variant("copy"), "live")
        ok(same and why == "", f"an exact copy is the known-good firmware: {why}")
        cases = {
            "one byte changed in a file": [f"rm /etc/a", f"write {_local(work, 'a2', b'alpha alpha alphA')} /etc/a", "sif /etc/a uid 3", "sif /etc/a gid 4"],
            "a mode changed": ["sif /bin/tool mode 0100750"],
            "an owner changed": ["sif /etc/a uid 0"],
            "a group changed": ["sif /etc/a gid 0"],
            "an extra file": [f"write {_local(work, 'x', b'extra')} /etc/extra"],
            "a missing file": ["rm /etc/a"],
            "a symlink pointing elsewhere": ["rm /bin/sh", "symlink /bin/sh tool2"],
            "an extra empty folder": ["mkdir /etc/new"],
        }
        for label, cmds in cases.items():
            same, why = KG.check(variant("v-" + label.replace(" ", "-"), cmds), "live")
            ok(not same and "file tree" in why, f"{label}: not known-good ({why})")
        split = variant("split", ["unlink /bin/tool2", "sif /bin/tool links_count 1", f"write {_local(work, 't2', b'#!/bin/sh' + bytes(range(256)))} /bin/tool2", "sif /bin/tool2 mode 0100755"])
        ok(KG.tree_sha256(split)[0] == KG.KNOWN_GOOD["live"]["tree_sha256"], "(a hardlink split leaves every path, mode and content the same)")
        same, why = KG.check(split, "live")
        ok(not same and "hardlink structure" in why, f"a hardlink that became two files: not known-good ({why})")
        same, why = KG.check(variant("longer", after=lambda p: open(p, "ab").write(b"\0" * 1024)), "live")
        ok(not same and "bytes" in why, f"another size: {why}")
        def smash(p):
            with open(p, "r+b") as f:
                f.seek(1024); f.write(os.urandom(1024))            # the superblock
        same, why = KG.check(variant("broken", after=smash), "live")
        ok(not same, f"a damaged filesystem: {why}")
        def parity(img): raise RuntimeError("ext4 feature parity: feature set != stock")
        S1.assert_ext4_feature_parity = parity
        same, why = KG.check(variant("features"), "live")
        ok(not same and "feature" in why, f"another ext4 feature set: {why}")
        S1.assert_ext4_feature_parity = lambda img: None
        pin = dict(KG.KNOWN_GOOD["live"])
        for field, wrong in (("tree_sha256", "0" * 64), ("hardlinks_sha256", "0" * 64), ("entries", pin["entries"] + 1), ("size", pin["size"] + 1)):
            KG.KNOWN_GOOD["live"] = dict(pin, **{field: wrong})
            ok(not KG.check(variant("pin-" + field), "live")[0], f"a pin whose {field} is not this image's: not known-good")
        for field in ("tree_sha256", "hardlinks_sha256"):
            KG.KNOWN_GOOD["live"] = {k: v for k, v in pin.items() if k != field}
            ok(not KG.check(variant("nopin-" + field), "live")[0], f"a pin without {field}: not known-good")
        KG.KNOWN_GOOD["live"] = pin
        ok(not KG.check(variant("nopin"), "other")[0] and "pinned" in KG.check(good, "other")[1], "a mode with no pin: not known-good")
        ok(not KG.check(variant("diag"), "diag")[0], "the check image's pin is its own: the firmware is not the known-good check image")
        ok(not KG.check(os.path.join(work, "nothing.img"), "live")[0], "no image: not known-good")

        # ---- the app: an identical image is offered and used with NO build and NO gate; anything else rebuilds
        calls = []
        def build_one(flex, mx5, out_base, mode, **k):
            calls.append("build"); shutil.copyfile(good, out_base + ".rootfs.img")
        B.build_one = build_one
        B.assert_stage1_matches_reference = lambda *a, **k: calls.append("gate")
        RC.check_receipt = lambda *a, **k: (False, "no receipt for this version", None, None)
        RC.save_receipt = lambda *a, **k: calls.append("receipt")
        def attempt(prepare, answers, mode="live"):
            bd = tempfile.mkdtemp(prefix="hr bd ", dir=work); del calls[:]
            img = os.path.join(bd, f"{mode}.img.rootfs.img")
            prepare(img)
            ui, out = _ui([{"id": i + 1, "answer": a} for i, a in enumerate(answers)])
            got = A._build_or_reuse(ui, "flex", "mx5", bd, mode)
            return got, _events(out), list(calls), img
        got, ev, did, img = attempt(lambda p: shutil.copyfile(good, p), ["use"])
        text = " ".join(e.get("text", "") for e in ev)
        ok(did == [] and got == (img, R.sha256_file(good), os.path.getsize(good)), f"identical image: used as it is, no build, no gate: {did}")
        ok("identical to the known-good firmware (checked)" in text and "Using the firmware you already built (checked: identical to the known-good firmware)." in text,
           "and the app says what was checked: " + text)
        ok([e["accept"] for e in ev if e.get("event") == "prompt"] == [["use", "rebuild"]] and _terminal_words_in(ev) == [], "one question: use or rebuild")
        got, ev, did, img = attempt(lambda p: shutil.copyfile(good, p), ["rebuild"])
        ok(did == ["build", "gate", "receipt"], f"the user can still rebuild: {did}")
        got, ev, did, img = attempt(lambda p: shutil.copyfile(variant("app-changed", cases["one byte changed in a file"]), p), [])
        text = " ".join(e.get("text", "") for e in ev)
        ok(did == ["build", "gate", "receipt"] and not any(e.get("event") == "prompt" for e in ev) and "built again" in text,
           f"one byte different: no offer, a normal build and gate: {did}")
        got, ev, did, img = attempt(lambda p: None, [])
        ok(did == ["build", "gate", "receipt"], "no image: a normal build and gate")
        KG.KNOWN_GOOD.pop("live")
        got, ev, did, img = attempt(lambda p: shutil.copyfile(good, p), [])
        ok(did == ["build", "gate", "receipt"] and not any(e.get("event") == "prompt" for e in ev), "no pin: a normal build and gate")
        KG.KNOWN_GOOD["live"] = pin
        got, ev, did, img = attempt(lambda p: shutil.copyfile(good, p), [], mode="diag")
        ok(did == ["build", "gate", "receipt"], "another mode: a normal build and gate")
    finally:
        KG.KNOWN_GOOD.clear(); KG.KNOWN_GOOD.update(saved_pins); S1.assert_ext4_feature_parity = saved_parity
        for k, v in saved_b.items(): setattr(B, k, v)
        RC.check_receipt, RC.save_receipt = saved_rc
        shutil.rmtree(work, ignore_errors=True)
    # CI: the pin must be what every platform built, or the run fails
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    wf = open(os.path.join(root, ".github", "workflows", "desktop.yml"), encoding="utf-8").read()
    compare = wf.split("\n  compare:\n", 1)[1].split("\n  publish:\n", 1)[0]
    ok("actions/checkout@v4" in compare and "knowngood.KNOWN_GOOD[\"live\"]" in compare and "if m.get(k) != pin[k]" in compare
       and compare.index("m.get(k) != pin[k]") < compare.index("sys.exit(\"COMPARE FAILED"), "compare fails unless every platform built exactly the pinned firmware")
    smoke = open(os.path.join(root, "desktop", "ci", "smoke.py"), encoding="utf-8").read()
    ok("knowngood.KNOWN_GOOD[\"live\"]" in smoke and "knowngood.py pins" in smoke and "hardlinks_sha256" in smoke, "and each platform's own build is checked against the pin as well")
    conf = json.load(open(os.path.join(root, "desktop", "src-tauri", "tauri.conf.json"), encoding="utf-8"))
    ok("licenseFile" not in conf["bundle"] and conf["bundle"]["resources"].get("../../LICENSE") == "LICENSE",
       "the installer has no licence page to accept, and LICENSE is still shipped in the app")


# --------------------------------------------------------------------------- the restart after a written image
def test_restart_without_an_answer_is_fine_if_the_mx5_left_update_mode():
    ok(R.REBOOT_TIMEOUT == 15 and R.REBOOT_GONE_WAIT <= 5, "reboot waits 15 s for its answer, not 10 minutes")
    with _LibusbRoute() as work:
        img = os.path.join(work, "live.img.rootfs.img"); _small_ext4(img, "4096")
        sha = R.sha256_file(img); size = os.path.getsize(img)
        mx5file = os.path.join(work, "mx5.bin"); open(mx5file, "wb").write(b"pad" + _TEST_UNLOCK + b"pad")
        names = ("_get_both_installers", "_build_or_reuse", "_check_free_space")
        saved = {k: getattr(A, k) for k in names}
        real_status = J.JsonUI.status
        try:
            A._check_free_space = lambda *a, **k: None
            A._get_both_installers = lambda ui: (mx5file, mx5file)
            A._build_or_reuse = lambda ui, flex, mx5, bd, mode: (img, sha, size)
            def run(dev):
                _FakeUsb.plugged = [dev]
                seen = []
                def status(self, msg):
                    seen.append((msg.strip(), dev.verbs()[-1] if dev.cmds else ""))
                    return real_status(self, msg)
                J.JsonUI.status = status
                t0 = time.time()
                try:
                    rc, ev = _run_app_flow(A.install, ["--build-dir", work], INSTALL_APP)
                finally:
                    J.JsonUI.status = real_status
                took = time.time() - t0
                log = open(sorted(os.path.join(work, "logs", f) for f in os.listdir(os.path.join(work, "logs")))[-1], encoding="utf-8").read()
                return rc, ev, "\n".join(e.get("text", "") for e in ev), seen, took, log
            # 1. no answer to reboot, and the MX5 is gone from USB: it restarted. A normal end.
            dev = FakeMX5(); dev.silent_reboot = dev.leaves_on_reboot = True
            rc, ev, text, seen, took, log = run(dev)
            ok(rc == 0 and "Finished! Your MX5 is restarting into Flex Prime." in text and "didn't confirm" not in text and "Sorry" not in text,
               "no answer + gone from update mode: finished normally:\n" + text[-500:])
            ok(dev.flashed == ("rootfs", open(img, "rb").read()) and dev.verbs().count("reboot") == 1 and dev.verbs().count("flash") == 1,
               "one write, one reboot, nothing sent twice")
            ok(("reboot", 15) in dev.read_waits and max(t for c, t in dev.read_waits if c == "reboot") == 15,
               f"the reboot answer is waited for 15 s at most: {[w for w in dev.read_waits if w[0] == 'reboot']}")
            ok(took < 10, f"and with a device that is gone it ends at once: {took:.1f}s for the whole install")
            ok("reboot: is the device still in update mode?" in log and "no longer shows it" in log, "the log says how it was decided")
            # 2. what the screen says and when: "don't unplug" only while writing, then "Written. Restarting"
            ok(("Written. Restarting your MX5 ...", "flash") in seen, f"after flash returned OKAY and before reboot is sent: {seen}")
            i_w = [m for m, _c in seen].index("Written. Restarting your MX5 ...")
            ok(not any("unplug" in m for m, _c in seen[i_w:]), f"no 'don't unplug' once it is written: {seen}")
            # 3. no answer, and the MX5 is STILL in update mode: written, restart not confirmed
            saved_wait = R.REBOOT_GONE_WAIT; R.REBOOT_GONE_WAIT = 2
            try:
                dev = FakeMX5(); dev.silent_reboot = True
                rc, ev, text, seen, took, log = run(dev)
            finally:
                R.REBOOT_GONE_WAIT = saved_wait
            ok(rc == 1 and "the firmware was written, but the MX5 didn't confirm its restart." in text and "Do NOT re-install" in text,
               "no answer + still in update mode: the written-but-not-restarted message:\n" + text[-500:])
            ok("MAY have been changed" not in text or "was written" in text, "and it is not called a failed install")
            ok(dev.verbs().count("flash") == 1 and dev.verbs().count("reboot") == 1 and "still shows it" in log, "one write, one reboot, and the log says it was still there")
            ok(2 <= took < 12, f"it looks for the wait (2 s here, {saved_wait} s in the app), then says so: {took:.1f}s")
            ok(("Written. Restarting your MX5 ...", "flash") in seen, "the restart line is shown here too")
            # 4. the MX5 answers FAIL and stays: as before
            R.REBOOT_GONE_WAIT = 1
            try:
                dev = FakeMX5(fail_reboot=True)
                rc, ev, text, seen, took, log = run(dev)
            finally:
                R.REBOOT_GONE_WAIT = saved_wait
            ok(rc == 1 and "didn't confirm its restart" in text, "a FAIL answer from a device that stays: not confirmed")
            # 5. an answer and a normal restart: unchanged, and no extra look at the devices
            dev = FakeMX5(); dev.leaves_on_reboot = True
            rc, ev, text, seen, took, log = run(dev)
            ok(rc == 0 and "is the device still in update mode" not in log, "a confirmed reboot needs no second look")
        finally:
            for k, v in saved.items(): setattr(A, k, v)
    # the look itself: gone only if a listing WORKED and does not show the device
    saved_run, saved_wait = R._fb_run, R.REBOOT_GONE_WAIT
    try:
        R.REBOOT_GONE_WAIT = 1
        for reply, want in (((0, ""), True), ((0, "OTHER9\tfastboot"), True), ((0, "SER0001\tfastboot"), False),
                            ((255, "<error: no libusb>"), False), ((1, "fastboot: error"), False), ((0, "<error: x>"), False)):
            R._fb_run = lambda *a, _r=reply, **k: _r
            ok(R._left_update_mode("SER0001")[0] is want, f"devices -> {reply}: {'gone' if want else 'not known to be gone'}")
        calls = []
        def later(*a, **k):
            calls.append(a); return (0, "SER0001\tfastboot") if len(calls) < 2 else (0, "")
        R._fb_run = later
        ok(R._left_update_mode("SER0001")[0] is True and len(calls) == 2 and all(c == ("devices",) for c in calls),
           "a device that drops off a moment later is seen as gone; only `devices` is asked")
    finally:
        R._fb_run, R.REBOOT_GONE_WAIT = saved_run, saved_wait
    # with Google's fastboot program (the terminal tool): the same rule
    import inspect
    src = inspect.getsource(R.flash_rootfs)
    ok('step("reboot", "reboot", timeout=REBOOT_TIMEOUT)' in src and "timeout=600)   # only" not in src, "flash_rootfs uses the short reboot wait")


def test_reused_firmware_goes_to_the_flash_with_the_hash_of_the_file_that_was_checked():
    from hrpatch import knowngood as KG, stage1 as S1, build as B, receipt as RC
    work = tempfile.mkdtemp(prefix="hr checked hash ")
    saved_pins, saved_parity, saved_check = dict(KG.KNOWN_GOOD), S1.assert_ext4_feature_parity, KG.check
    saved_b = (B.build_one, B.assert_stage1_matches_reference); saved_rc = (RC.check_receipt, RC.save_receipt)
    try:
        good = os.path.join(work, "good.img"); _small_ext4(good, "4096")
        S1.assert_ext4_feature_parity = lambda img: None
        KG.KNOWN_GOOD["live"] = KG.describe(good)
        good_sha = R.sha256_file(good)
        calls = []
        def build_one(flex, mx5, out_base, mode, **k):
            calls.append("build"); shutil.copyfile(good, out_base + ".rootfs.img")
        B.build_one = build_one
        B.assert_stage1_matches_reference = lambda *a, **k: calls.append("gate")
        RC.check_receipt = lambda *a, **k: (False, "no receipt for this version", None, None)
        RC.save_receipt = lambda *a, **k: calls.append("receipt")
        def flip(p, at=3000):
            with open(p, "r+b") as f:
                f.seek(at); b = f.read(1); f.seek(at); f.write(bytes([b[0] ^ 1]))
        def attempt(during_check=None, at_prompt=None):
            bd = tempfile.mkdtemp(prefix="hr bd ", dir=work); del calls[:]
            img = os.path.join(bd, "live.img.rootfs.img"); shutil.copyfile(good, img)
            hashed = []
            real_sha = R.sha256_file
            def sha(p):
                hashed.append(os.path.basename(p)); return real_sha(p)
            def check(p, mode):
                calls.append(f"check after {len(hashed)} hash")
                r = saved_check(p, mode)
                if during_check: during_check(p)
                return r
            KG.check = check; R.sha256_file = sha
            ui, out = _ui([{"id": 1, "answer": "use"}])
            real_ask = ui.ask_word
            def ask(*a, **k):
                if at_prompt: at_prompt(img)
                return real_ask(*a, **k)
            ui.ask_word = ask
            try:
                got = A._build_or_reuse(ui, "flex", "mx5", bd, "live")
            finally:
                KG.check = saved_check; R.sha256_file = real_sha
            return got, _events(out), list(calls), img, hashed
        got, ev, did, img, hashed = attempt()
        ok(did == ["check after 1 hash"] and len(hashed) == 2 and got == (img, good_sha, os.path.getsize(good)),
           f"hashed, checked, hashed again; the hash handed on is the checked file's: {did}, {len(hashed)} hashes")
        # the file changes WHILE it is being checked (after the check read it): not reused
        got, ev, did, img, hashed = attempt(during_check=flip)
        text = " ".join(e.get("text", "") for e in ev)
        ok(did[0] == "check after 1 hash" and did[1:] == ["build", "gate", "receipt"] and not any(e.get("event") == "prompt" for e in ev) and "built again" in text,
           f"changed during the check: no offer, a normal build and gate: {did}")
        # the file changes AFTER the check, while the question is on the screen: the hash handed
        # to the flash is still the checked one, so the flash's own pre-write check refuses the file
        got, ev, did, img, hashed = attempt(at_prompt=flip)
        ok(did == ["check after 1 hash"] and got[1] == good_sha and R.sha256_file(img) != good_sha,
           "changed after the check: the flash gets the hash of what was checked, not of the changed file")
        try:
            R._validate_rootfs_image(img, got[1], got[2], True)
            ok(False, "the changed file passed the pre-write check")
        except Exception as e:
            ok("sha" in str(e).lower() or "match" in str(e).lower(), f"and the pre-write check refuses it: {str(e)[:120]}")
    finally:
        KG.KNOWN_GOOD.clear(); KG.KNOWN_GOOD.update(saved_pins); S1.assert_ext4_feature_parity = saved_parity; KG.check = saved_check
        B.build_one, B.assert_stage1_matches_reference = saved_b
        RC.check_receipt, RC.save_receipt = saved_rc
        shutil.rmtree(work, ignore_errors=True)

def test_libusb_debug_level_is_set_without_the_variadic_call_and_never_gets_in_the_way():
    import types, platform
    def usb(lib):
        u = F._Usb.__new__(F._Usb); u.lib, u.ctx = lib, F.c_void_p(); return u
    class Fn:
        """Stands in for a libusb function: records how it was called."""
        def __init__(self, ret=None, boom=None): self.calls, self.ret, self.boom = [], ret, boom
        def __call__(self, *a):
            if self.boom: raise self.boom
            self.calls.append(tuple(getattr(x, "value", x) for x in a[1:])); return self.ret
    # 1. libusb_set_debug exists (every libusb 1.0): it is used, the variadic one is not touched
    lib = types.SimpleNamespace(libusb_set_debug=Fn(), libusb_set_option=Fn(0))
    said = usb(lib)._set_log_level(4)
    ok(lib.libusb_set_debug.calls == [(4,)] and lib.libusb_set_option.calls == [] and lib.libusb_set_debug.argtypes == [F.c_void_p, F.c_int],
       f"fixed-argument call with (ctx, 4): {said}")
    ok("libusb_set_debug(4)" in said, "and the log says which call was made")
    # 2. without it: on an arm64 Mac nothing variadic is called; elsewhere it is, and the result is logged
    saved = (sys.platform, platform.machine)
    try:
        sys.platform, platform.machine = "darwin", (lambda: "arm64")
        lib = types.SimpleNamespace(libusb_set_option=Fn(0))
        said = usb(lib)._set_log_level(4)
        ok(lib.libusb_set_option.calls == [] and said.startswith("not set"), f"arm64 Mac without libusb_set_debug: left alone: {said}")
        sys.platform, platform.machine = "win32", (lambda: "AMD64")
        lib = types.SimpleNamespace(libusb_set_option=Fn(0))
        said = usb(lib)._set_log_level(4)
        ok(lib.libusb_set_option.calls == [(0, 4)] and said == "libusb_set_option(LOG_LEVEL, 4) returned 0", f"elsewhere: {said}")
        lib = types.SimpleNamespace(libusb_set_option=Fn(-5), libusb_error_name=lambda rc: b"LIBUSB_ERROR_NOT_FOUND")
        said = usb(lib)._set_log_level(4)
        ok(said == "libusb_set_option(LOG_LEVEL, 4) returned -5, LIBUSB_ERROR_NOT_FOUND", f"what libusb returned is logged: {said}")
    finally:
        sys.platform, platform.machine = saved
    # 3. best effort: nothing it does can raise
    for lib in (types.SimpleNamespace(), types.SimpleNamespace(libusb_set_debug=Fn(boom=OSError("nope"))),
                types.SimpleNamespace(libusb_set_option=Fn(boom=ValueError("bad")))):
        said = usb(lib)._set_log_level(4)
        ok(said.startswith("not set"), f"a failure is only a line in the log: {said}")
    del F.last_details[:]
    u = usb(types.SimpleNamespace(libusb_set_debug=Fn()))            # no libusb_set_log_cb at all
    u.capture_debug(); u.end_debug()
    ok(any("debug output not available" in l for l in F.last_details), "no log callback in this libusb: noted, nothing raised")
    del F.last_details[:]
    lib = types.SimpleNamespace(libusb_set_debug=Fn(), libusb_set_log_cb=Fn())
    u = usb(lib); u.capture_debug(); u.end_debug()
    ok(lib.libusb_set_debug.calls == [(4,), (0,)] and any(l == "libusb debug level 4: libusb_set_debug(4) called (it returns nothing)" for l in F.last_details),
       f"switched on for the step and off again after it: {lib.libusb_set_debug.calls}; {F.last_details}")
    import inspect
    src = inspect.getsource(F._Usb.capture_debug) + inspect.getsource(F._Usb.end_debug)
    ok("libusb_set_option" not in src, "capture_debug and end_debug no longer call libusb_set_option themselves")


# --------------------------------------------------------------------------- no libusb call may hang the flow
def test_one_libusb_context_per_process_and_no_libusb_call_can_hang_the_flow():
    """Found on a Mac: the MX5 was written and restarting, and libusb_exit deadlocked inside libusb
    against its own hotplug thread (the device was detaching). The engine hung for good."""
    import types, inspect
    # ---- 1. whole flows through the simulated MX5: ONE context, never shut down
    with _LibusbRoute() as work:
        img = os.path.join(work, "live.img.rootfs.img"); _small_ext4(img, "4096")
        sha = R.sha256_file(img); size = os.path.getsize(img)
        mx5file = os.path.join(work, "mx5.bin"); open(mx5file, "wb").write(b"pad" + _TEST_UNLOCK + b"pad")
        names = ("_get_both_installers", "_build_or_reuse", "_check_free_space")
        saved = {k: getattr(A, k) for k in names}
        saved_deadlines = (F.CLOSE_DEADLINE, F.EXIT_DEADLINE, F.RESET_DEADLINE, R.REBOOT_GONE_WAIT)
        stuck = []
        try:
            A._check_free_space = lambda *a, **k: None
            A._get_both_installers = lambda ui: (mx5file, mx5file)
            A._build_or_reuse = lambda ui, flex, mx5, bd, mode: (img, sha, size)
            def install(dev):
                _FakeUsb.plugged = [dev]; stuck.append(dev)
                t0 = time.time()
                rc, ev = _run_app_flow(A.install, ["--build-dir", work], INSTALL_APP)
                took = time.time() - t0
                hello = [e for e in ev if e.get("event") == "hello"][0]
                log = open(hello["log"], encoding="utf-8").read()
                return rc, "\n".join(e.get("text", "") for e in ev), took, log
            dev = FakeMX5()
            rc, text, took, log = install(dev)
            ok(rc == 0 and _FakeUsb.made == 1 and _FakeUsb.closed == 0,
               f"a whole install ({len(dev.cmds)} commands, the device search included): {_FakeUsb.made} libusb context made, {_FakeUsb.closed} shut down")
            # the tools check at step 1, the device search and the USB test use that same context
            ok(F.load_problem(start=True) is None and R.devices() == ["SER0001"] and _FakeUsb.made == 1 and _FakeUsb.closed == 0,
               "the tools check and the device search: still the one context, not shut down")
            saved_default = R.usb_test.__defaults__
            R.usb_test.__defaults__ = (None, F.CHUNK + 4096, "0.4")
            saved_get = A._get_installer
            A._get_installer = lambda ui, want, prompt: (mx5file, None)      # the USB test reads the unlock code from it
            try:
                dev = FakeMX5(locked=True); _FakeUsb.plugged = [dev]
                rc, ev = _run_app_flow(A.usb_test, ["--build-dir", work], [])
            finally:
                R.usb_test.__defaults__ = saved_default
                A._get_installer = saved_get
            ok(rc == 0 and _FakeUsb.made == 1 and _FakeUsb.closed == 0, "the USB test too")

            # ---- 2. closing the device never comes back once it restarts: the install still ends, with success
            F.CLOSE_DEADLINE = 0.5
            dev = FakeMX5(); dev.hang_close = "after reboot"; dev.leaves_on_reboot = True
            rc, text, took, log = install(dev)
            ok(rc == 0 and "Finished! Your MX5 is restarting into Flex Prime." in text and dev.flashed is not None,
               "a close that never returns after the restart: finished, with success:\n" + text[-300:])
            ok(dev.stuck_closes == 1 and took < 10, f"within the deadline: {took:.1f}s (deadline for one libusb call: 0.5 s here, 5 s in the app)")
            ok("closing the device" in F.left_behind and "libusb calls that did not come back" in log and "closing the device" in log,
               f"and the log says what was left behind: {F.left_behind}\n{log[-700:]}")
            # the same with no answer to reboot either (what a restarting MX5 can do)
            del F.left_behind[:]
            dev = FakeMX5(); dev.hang_close = "after reboot"; dev.leaves_on_reboot = dev.silent_reboot = True
            rc, text, took, log = install(dev)
            ok(rc == 0 and "Finished!" in text and took < 10, f"no answer, gone, and a close that hangs: success in {took:.1f}s")
            # no answer, close hangs, and the MX5 is STILL there: written, restart not confirmed
            R.REBOOT_GONE_WAIT = 1
            dev = FakeMX5(); dev.hang_close = "after reboot"; dev.silent_reboot = True
            rc, text, took, log = install(dev)
            ok(rc == 1 and "the firmware was written, but the MX5 didn't confirm its restart." in text and took < 12,
               f"still in update mode: the written-but-not-restarted message, in {took:.1f}s")
            # a close that NEVER returns, on every command: nothing hangs; one write at most
            dev = FakeMX5(); dev.hang_close = "always"; dev.leaves_on_reboot = True
            rc, text, took, log = install(dev)
            ok(took < 30 and dev.verbs().count("flash") <= 1 and (rc == 0 or "Sorry" in text),
               f"every close hangs: the flow still ends ({'finished' if rc == 0 else 'stopped with a message'}) in {took:.1f}s, {dev.stuck_closes} closes left behind")
        finally:
            for d in stuck: d.let_go.set()
            for k, v in saved.items(): setattr(A, k, v)
            F.CLOSE_DEADLINE, F.EXIT_DEADLINE, F.RESET_DEADLINE, R.REBOOT_GONE_WAIT = saved_deadlines

    # ---- 3. the real classes on a stand-in library whose calls never return
    never = threading.Event()
    hang = lambda *a: never.wait()
    saved = (F._load_libusb, F._shared, F.CLOSE_DEADLINE, F.EXIT_DEADLINE, F.RESET_DEADLINE, F._Usb)
    counts = {"init": 0, "exit": 0, "list": 0}
    def init(ctx): counts["init"] += 1; return 0
    def lst(ctx, out): counts["list"] += 1; return 0
    def exit_(ctx): counts["exit"] += 1; never.wait()
    lib = types.SimpleNamespace(libusb_init=init, libusb_exit=exit_, libusb_get_device_list=lst,
                                libusb_free_device_list=lambda l, u: None, libusb_unref_device=hang,
                                libusb_release_interface=hang, libusb_close=hang, libusb_reset_device=hang,
                                libusb_clear_halt=hang, libusb_error_name=lambda rc: b"LIBUSB_ERROR_X")
    try:
        F._load_libusb = lambda: lib; F._shared = None
        F.CLOSE_DEADLINE = F.EXIT_DEADLINE = F.RESET_DEADLINE = 0.3
        del F.left_behind[:]
        ok(F.load_problem(start=True) is None and F.run(["devices"]) == (0, "") and F.run(["devices"]) == (0, "")
           and F.run(["getvar", "version-bootloader"])[0] == 1,
           "the tools check, two device searches and a command with no device")
        ok(counts == {"init": 1, "exit": 0, "list": 3}, f"libusb_init once, libusb_exit never: {counts}")
        usb = F.shared_usb()
        ok(usb is F.shared_usb(), "the same context every time")
        t0 = time.time()
        link = F._Link(lib, F.c_void_p(), types.SimpleNamespace(iface=0, ep_in=0x81, ep_out=0x02))
        link.close()
        ok(F.left_behind == ["libusb_release_interface", "libusb_close"], f"release_interface and close that never return: each left behind, by name: {F.left_behind}")
        ok(any("libusb_close: libusb did not come back within 0.3s; left behind, going on" == l for l in F.last_details), "and that is what the log line says")
        ok("did not come back within" in link.reset() and "did not come back within" in link.clear_halt(), "reset_device and clear_halt too")
        usb._refs = [F.c_void_p()]
        usb.forget()
        ok(usb._refs == [] and "releasing device references" in F.left_behind, "and giving back device references")
        ok(usb.close() is False and counts["exit"] == 1, "libusb_exit itself, if anything ever asks for it: bounded as well")
        ok(time.time() - t0 < 5, f"five calls that never return took {time.time() - t0:.1f}s in all")
        ok("clear_halt" in F.left_behind and "reset_device" in F.left_behind and "libusb_exit" in F.left_behind,
           f"each is on record: {F.left_behind}")
        ok(F.bounded("x", lambda: 7) == 7 and F.bounded("x", lambda: 1 / 0) is None, "a call that returns or raises: its result, or None; never an exception")
        # a libusb that cannot start is not kept: the next call tries again
        F._shared = None
        bad = types.SimpleNamespace(libusb_init=lambda ctx: -99, libusb_error_name=lambda rc: b"LIBUSB_ERROR_OTHER")
        F._load_libusb = lambda: bad
        ok("libusb_init returned -99" in (F.load_problem(start=True) or "") and F._shared is None, "a failed start keeps nothing")
        F._load_libusb = lambda: lib
        ok(F.load_problem(start=True) is None and F._shared is not None, "and a later start works")
    finally:
        never.set()
        F._load_libusb, F._shared, F.CLOSE_DEADLINE, F.EXIT_DEADLINE, F.RESET_DEADLINE, F._Usb = saved
        del F.left_behind[:]
    # ---- 4. in the code: no flow shuts libusb down, and the blocking calls go through bounded()
    src = inspect.getsource(F)
    body = {n: inspect.getsource(getattr(F, n)) for n in ("run", "load_problem", "run_on_session", "shared_usb")}
    ok(all("usb.close()" not in b.split("# NOT usb.close()")[0] and "libusb_exit" not in b.replace("NOT stopped again", "") or n == "load_problem"
           for n, b in body.items()) and "_Usb().close()" not in src, "run(), load_problem() and shared_usb() never shut libusb down")
    ok(src.count("libusb_exit, self.ctx") == 1 and "self.lib.libusb_exit(self.ctx)" not in src, "libusb_exit is only ever called through bounded()")
    for call in ("libusb_reset_device(self.handle)", "libusb_clear_halt(self.handle, ep)"):
        ok(src.count(call) == 1, f"{call} appears once, inside its bounded() wrapper")
    ok("links[-1].close()" not in src and src.count('bounded("closing the device", links[-1].close') == 2 and "self.lib.libusb_close(self.handle)" not in src
       and "self.lib.libusb_release_interface(self.handle" not in src, "every close of a device in run() has a deadline")
    ok("atexit" not in src, "and nothing shuts libusb down at the end of the process either")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok  ", name)
    for key in _SKIPPED_PARTS:
        print(f"SKIP (Windows) {key}: {WINDOWS_PART_SKIPS[key]}")
    print(f"\n{PASSED} checks passed" + (f" ({len(_SKIPPED_PARTS)} named Windows part-skips)" if _SKIPPED_PARTS else ""))
