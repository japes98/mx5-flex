"""
Tests for the desktop-app seams: the JSON-lines screen, the platform adapter, and the libusb
fastboot transport (against a simulated device — no hardware, no libusb needed).

Run:  python3 tests/test_desktop.py
"""
import io, json, os, shutil, sys, tempfile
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
    d = tempfile.mkdtemp()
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
        d = tempfile.mkdtemp()
        os.environ["HRPATCH_TOOLS_DIR"] = d
        H._path_applied = False
        H.apply_tools_path()
        ok(os.environ["PATH"].split(os.pathsep)[0] == d, "tools dir first on PATH")
        ok(H.libusb_candidates()[0].startswith(d), "bundled libusb tried first")
    finally:
        os.environ.clear(); os.environ.update(old); H._path_applied = False

def test_headrush_drive_detection_unchanged_for_folder_volumes():
    from hrpatch import sounds_backup as BK
    root = tempfile.mkdtemp()
    for vol, folders in (("HEADRUSH", BK.FOLDER_MARKERS), ("HeadRush 2", ("Rigs",)), ("USB", BK.FOLDER_MARKERS)):
        for f in folders:
            os.makedirs(os.path.join(root, vol, f))
    ok(BK.find_headrush_drives([root]) == [os.path.join(root, "HEADRUSH")], "name AND folders")


# --------------------------------------------------------------------------- libusb transport
class FakeMX5:
    """A simulated fastboot device speaking the wire protocol, recording every command."""
    def __init__(self, max_download=0x70000000, fail_flash=False, info=("unlocking",), *,
                 fail_oem=False, fail_reboot=False, serial="SER0001", **vars_override):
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
    def close(self):
        pass
    def verbs(self):
        """What reached the device, as fastboot verbs (getvar / oem / download / flash / reboot)."""
        return [c.split(":")[0].split(" ")[0] for c in self.cmds]
    def write(self, data, timeout):
        if self.expect:
            self.data += data
            self.expect -= len(data)
            if self.expect == 0:
                self.replies.append(b"OKAY")
            return
        cmd = data.decode()
        self.cmds.append(cmd)
        if cmd.startswith("getvar:"):
            v = cmd[7:]
            self.replies.append(b"OKAY" + self.vars[v].encode() if v in self.vars else b"FAILVariable not implemented")
        elif cmd.startswith("download:"):
            self.expect = int(cmd[9:], 16); self.data = b""
            self.replies.append(b"DATA" + cmd[9:].encode())
        elif cmd.startswith("flash:"):
            if self.fail_flash:
                self.replies.append(b"FAILwrite error")
            else:
                self.flashed = (cmd[6:], self.data)
                self.replies += [b"INFOwriting", b"OKAY"]
        elif cmd.startswith("oem "):
            if self.fail_oem:
                self.replies.append(b"FAILdenied")
            else:
                self.replies += [b"INFO" + i.encode() for i in self.info] + [b"OKAY"]
        elif cmd == "reboot":
            self.replies.append(b"FAILunknown command" if self.fail_reboot else b"OKAY")
        else:
            self.replies.append(b"FAILunrecognized command")
    def read(self, n, timeout):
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
    dev = FakeMX5()
    rc, out = _run(dev, "flash", "rootfs", f.name)
    ok(rc == 0 and R._flash_succeeded(rc, out), "recon judges the flash OK: " + out)
    ok(dev.flashed == ("rootfs", payload), "device received exactly the image bytes")
    ok(dev.cmds == ["getvar:max-download-size", f"download:{len(payload):08x}", "flash:rootfs"], "only these commands")

def test_flash_failure_is_never_reported_as_success():
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"x" * 4096)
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
    def close(self): pass
    def find(self): return list(_FakeUsb.plugged)
    def open(self, found): return found

def _small_ext4(path, blocks="2048"):
    import subprocess
    for t in ("mke2fs", "e2fsck"):
        ok(shutil.which(t), f"{t} is needed for this test (in CI: the bundled tools)")
    subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", "-b", "1024", "-I", "128",
                    "-O", "^has_journal,^64bit,^metadata_csum_seed,^orphan_file",
                    "-L", "root", path, blocks], check=True, capture_output=True, text=True)

_TEST_UNLOCK = b"inmusic-unlock-magic-0123456789abcdef"        # made-up; a test-only pin

class _LibusbRoute:
    """with _LibusbRoute() as work: the engine is set up as the app sets it (libusb backend), the USB
    side is _FakeUsb, and a made-up unlock code is the one verified code. Everything is put back."""
    def __enter__(self):
        import hashlib
        self.env = dict(os.environ)
        self.saved = (F._Usb, F.available, set(R._ACCEPTED_OEM_UNLOCK_SHA256), sys.stdin, sys.stdout)
        os.environ["HRPATCH_FASTBOOT"] = "libusb"
        F._Usb = _FakeUsb; F.available = lambda: True
        _FakeUsb.plugged = []
        R.register_known_oem_unlock(hashlib.sha256(_TEST_UNLOCK).hexdigest())
        self.work = tempfile.mkdtemp(prefix="hr libusb route ")
        return self.work
    def __exit__(self, *exc):
        F._Usb, F.available, pins, sys.stdin, sys.stdout = self.saved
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

TERMINAL_ONLY_WORDS = ("./mx5-flex", "mx5-flex ", "setup.sh", "Ctrl-C", "Ctrl+C", "press Enter", "pressing Enter",
                       "Homebrew", "brew ", "run this again", "run: ", "Type \"", "type \"", "[y/N]", "[use/rebuild]",
                       "(Mac .zip)", "Use the Mac versions")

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
            rc, ev = _run_app_flow(A.install, ["--build-dir", work], ["yes", "skip", "FLASH"])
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
            ok(_terminal_words_in(ev) == [], f"Upgrade shows no terminal-only wording: {_terminal_words_in(ev)}")

            dev = FakeMX5(); _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.restore, ["--build-dir", work], ["FLASH"])
            text = "\n".join(e.get("text", "") for e in ev)
            ok(rc == 0, "Revert finishes:\n" + text[-1500:])
            ok(dev.verbs().count("flash") == 1 and dev.flashed is not None, "Revert wrote exactly once")
            ok("To install Flex Prime again, choose Upgrade." in text, "Revert ending: the app's wording")
            ok("the Mac .zip or .app, or the Windows version" in text, "Revert intro says what the app accepts")
            ok(_terminal_words_in(ev) == [], f"Revert shows no terminal-only wording: {_terminal_words_in(ev)}")

            # the wrong word at the FLASH prompt writes nothing
            dev = FakeMX5(); _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.restore, ["--build-dir", work], ["flash"])
            ok(rc == 1 and "oem" not in dev.verbs() and dev.flashed is None, "not FLASH: nothing sent")
            # a write that fails: never reported as finished, never 'unchanged', app wording for the retry
            dev = FakeMX5(fail_flash=True); _FakeUsb.plugged = [dev]
            rc, ev = _run_app_flow(A.install, ["--build-dir", work], ["yes", "skip", "FLASH"])
            text = "\n".join(e.get("text", "") for e in ev)
            ok(rc == 1 and "may be incomplete" in text and "unchanged" not in text and "Finished!" not in text, "failed write")
            ok("choose Upgrade again." in text and _terminal_words_in(ev) == [], f"retry wording: {_terminal_words_in(ev)}")
            ok("reboot" not in dev.verbs(), "no restart after a failed write")
        finally:
            for k, v in saved.items(): setattr(A, k, v)


def test_app_wording_never_names_a_terminal_command():
    """Every other message the app can show where the terminal tool names a command, a key or a
    script: stopping, an unexpected error (before and after the write began), the 2.7 answer 'no',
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
        "2.7: no": (A._confirm_firmware_27, ("no",), "updater first, then choose Upgrade again."),
        "blank answer": (lambda ui: ui.ask_word("Use it, or rebuild? ", ["use", "rebuild"]), ("", "use"),
                         "Please choose one of: use / rebuild."),
        "blank path": (lambda ui: ui.ask_path("Choose: ", "installer"), ("",), "Please choose a file."),
        "missing file": (lambda ui: ui.ask_path("Choose: ", "installer"), (os.path.join("no", "such", "file.zip"),),
                         "Drag the file into this window, or use Choose file."),
        "no disk space": (lambda ui: A._check_free_space(ui, os.getcwd(), need=1 << 62), (),
                          "Free up some space on this computer and choose Upgrade again."),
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

def test_bundled_7zip_is_preferred():
    from hrpatch import installer as I
    old = dict(os.environ)
    tools = tempfile.mkdtemp(prefix="hr tools "); sysbin = tempfile.mkdtemp(prefix="hrsys-")
    try:
        _fake_7z(sysbin, "7zz"); _fake_7z(sysbin, "7z")
        os.environ["PATH"] = sysbin
        os.environ.pop("HRPATCH_TOOLS_DIR", None)
        ok(I._find_7z() == "7zz", "terminal tool: the system 7-Zip, by name")
        os.environ["HRPATCH_TOOLS_DIR"] = tools                 # the app: an empty tools folder
        ok(I._find_7z() == "7zz", "no bundled 7-Zip: fall back to the system one")
        bundled = _fake_7z(tools, "7za")                        # what the Windows app ships
        ok(I._find_7z() == bundled, "the bundled 7za wins over a system 7zz/7z")
        ok(os.path.isabs(I._find_7z()) and " " in I._find_7z(), "full path, folder with a space")
        os.environ["PATH"] = ""
        ok(I._find_7z() == bundled and I.has_7z(), "works with nothing on PATH at all")
        os.remove(bundled)
        ok(I._find_7z() is None and not I.has_7z(), "nothing anywhere: reported as missing")
    finally:
        os.environ.clear(); os.environ.update(old)

def test_windows_updater_that_cannot_be_opened_says_use_mac_zips():
    """Whatever goes wrong with a Windows updater, the user is told to use the Mac .zip versions —
    never 'could not locate Update.img', never 'not a HeadRush installer'."""
    from hrpatch import installer as I
    old = dict(os.environ)
    saved = (I._find_7z, I.identify)
    work = tempfile.mkdtemp(prefix="hrwin-")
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
        fake = _fake_7z(tempfile.mkdtemp(prefix="hr7z-"), "7zz")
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


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok  ", name)
    for key in _SKIPPED_PARTS:
        print(f"SKIP (Windows) {key}: {WINDOWS_PART_SKIPS[key]}")
    print(f"\n{PASSED} checks passed" + (f" ({len(_SKIPPED_PARTS)} named Windows part-skips)" if _SKIPPED_PARTS else ""))
