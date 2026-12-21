"""
Tests for the desktop-app seams: the JSON-lines screen, the platform adapter, and the libusb
fastboot transport (against a simulated device — no hardware, no libusb needed).

Run:  python3 tests/test_desktop.py
"""
import io, json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from hrpatch import app as A, jsonui as J, hostos as H, fastboot_usb as F, recon as R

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
    for name in ("plain.zip", "with space.zip", "it's.zip", 'quo"te.zip', "back\\slash.zip", "both'\".zip"):
        p = os.path.join(d, name)
        open(p, "w").close()
        ui, _ = _ui([{"id": 1, "answer": p}])
        ok(ui.ask_path("Drag in: ", "installer") == p, f"path {name!r}")
    ok(A._clean_path(J._quote_for_clean_path("C:\\Users\\jp\\MX5 2.7.zip")) == "C:\\Users\\jp\\MX5 2.7.zip", "windows path")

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
    def __init__(self, max_download=0x70000000, fail_flash=False, info=("unlocking",)):
        self.vars = {"version-bootloader": "0.4", "power-source": "ac",
                     "max-download-size": f"0x{max_download:08x}", "partition-type:rootfs": "ext4"}
        self.cmds, self.replies, self.expect, self.data = [], [], 0, b""
        self.flashed, self.fail_flash, self.info = None, fail_flash, info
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
            self.replies += [b"INFO" + i.encode() for i in self.info] + [b"OKAY"]
        elif cmd == "reboot":
            self.replies.append(b"OKAY")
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


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok  ", name)
    print(f"\n{PASSED} checks passed")
