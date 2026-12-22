"""
MX5-flex — the diagnose flow (plain-language front-end).

`./mx5-flex diagnose` flashes a TEMPORARY diagnostic image, which boots a read-only probe that
writes a small (exactly 1 MiB) report to a USB "disk". We find that disk, read it ONCE, and tell
the user in plain words whether Flex Prime will see the MX5's screen, graphics, sound and controls.
Then we offer to install Flex Prime or restore the original firmware.

Everything heavy (build, gate, flash) is the unchanged engine, called through hrpatch.app. This
module owns the SCREEN plus the report-disk detection, which is deliberately strict: we only read a
disk that is new since the flash, external, on USB, removable/read-only media, EXACTLY 1048576
bytes, and whose contents begin with the probe's own header. The size + bus + header checks need no
elevated access; only the single full read uses sudo (macOS), and only once.
"""
from __future__ import annotations
import os, sys, time, subprocess, re

REPORT_SIZE = 1048576                 # the probe LUN is exactly 1024 KiB
REPORT_MAGIC = b"=== az01 Stage 1"    # the probe's header (real report AND the timed-out placeholder)
# The report disk only appears AFTER the on-device probe finishes (it can poll for late USB enum up
# to ~180 s) and the device re-enumerates, so the host must wait well beyond that. Five minutes.
POLL_DEADLINE_S = 300.0


class ReportUnreadable(Exception):
    """The diagnostic report disk never appeared, or couldn't be read/identified."""


# --------------------------------------------------------------------------- disk providers
class MacDisks:
    """macOS disk provider. Candidate listing uses diskutil (no sudo); the single full read
    uses `sudo dd` on the raw device, once."""
    def candidates(self):
        import plistlib
        try:
            out = subprocess.run(["diskutil", "list", "-plist", "external", "physical"],
                                 capture_output=True, timeout=15).stdout
            ids = plistlib.loads(out).get("WholeDisks", []) if out else []
        except Exception:
            return []
        res = []
        for d in ids:
            try:
                info = subprocess.run(["diskutil", "info", "-plist", d],
                                      capture_output=True, timeout=15).stdout
                p = plistlib.loads(info) if info else {}
            except Exception:
                continue
            res.append({
                "id": "/dev/" + d,
                "size": p.get("Size") or p.get("TotalSize"),
                "external": not p.get("Internal", True),
                "usb": (p.get("BusProtocol") == "USB"),
                "removable": bool(p.get("RemovableMediaOrExternal") or p.get("Removable")
                                  or p.get("RemovableMedia") or p.get("MediaRemovable")),
            })
        return res

    def read_report(self, disk_id):
        raw = disk_id.replace("/dev/disk", "/dev/rdisk")
        p = subprocess.run(["sudo", "dd", f"if={raw}", "bs=1m", "count=1"],
                           capture_output=True, timeout=120)
        return p.stdout or b""


class LinuxDisks:
    """Linux disk provider (lsblk + `sudo dd`)."""
    def candidates(self):
        import json
        try:
            out = subprocess.run(["lsblk", "-J", "-b", "-o", "NAME,SIZE,TRAN,RM,RO,TYPE"],
                                 capture_output=True, text=True, timeout=15).stdout
            data = json.loads(out) if out else {}
        except Exception:
            return []
        res = []
        for d in data.get("blockdevices", []):
            if d.get("type") != "disk":
                continue
            res.append({
                "id": "/dev/" + d.get("name", ""),
                "size": int(d["size"]) if str(d.get("size", "")).isdigit() else d.get("size"),
                "external": True,                       # lsblk has no notion; TRAN=usb is the real tell
                "usb": (d.get("tran") == "usb"),
                "removable": bool(d.get("rm") in (1, "1", True) or d.get("ro") in (1, "1", True)),
            })
        return res

    def read_report(self, disk_id):
        p = subprocess.run(["sudo", "dd", f"if={disk_id}", "bs=1M", "count=1"],
                           capture_output=True, timeout=120)
        return p.stdout or b""


def _default_disks():
    return MacDisks() if sys.platform == "darwin" else LinuxDisks()


# --------------------------------------------------------------------------- pure detection
def _qualifies(c):
    """A candidate disk is a possible report disk only if it is external, on USB, on removable/RO
    media, and EXACTLY 1 MiB. (The header is checked later, on the single real read.)"""
    return bool(c.get("external") and c.get("usb") and c.get("removable")
                and c.get("size") == REPORT_SIZE)


def poll_for_report(disks, before_ids, *, deadline, now=time.time, sleep=time.sleep, status=None):
    """Wait until EXACTLY ONE new-since-flash disk qualifies as the report disk, and return its id.
    Raises ReportUnreadable on timeout. Never reads disk contents here (no sudo)."""
    before = set(before_ids)
    while True:
        qualifying = [c["id"] for c in disks.candidates()
                      if c.get("id") not in before and _qualifies(c)]
        if len(qualifying) == 1:
            return qualifying[0]
        if now() >= deadline:
            raise ReportUnreadable("the diagnostic report disk didn't appear")
        if status:
            status()
        sleep(1.0)


class Report:
    """Parsed probe results: four plain OK/not-found signs, plus the raw text for the log."""
    def __init__(self, raw: bytes):
        self.raw = raw
        text = raw.decode("utf-8", "replace")
        self.screen = _node_present(text, "/dev/fb0")       # framebuffer
        self.graphics = _node_present(text, "/dev/mali0")   # GPU
        card, seq = _card_seq(text)
        self.sound = card                                   # HG04 sound card
        self.controls = seq                                 # "HG04 Control Surface MIDI 1" port
        self.collected = (REPORT_MAGIC in raw)
        self.timed_out = b"collecting (if this persists" in raw

    def all_ok(self):
        return all((self.screen, self.graphics, self.sound, self.controls))


def _node_present(text, path):
    """True if `ls -l` in the probe shows the device node (a 'c'/'b' line), False if it reports
    'No such file'. The header echo line that merely names the path is ignored."""
    present = False
    for line in text.splitlines():
        if path not in line:
            continue
        low = line.lower()
        if "no such file" in low or "cannot access" in low:
            return False
        if re.match(r"\s*[bc][rwxsStT-]{9}\s", line):   # an ls -l device entry (type + 9 perm chars)
            present = True
    return present


def _card_seq(text):
    """Read the probe's own summary line: `card=yes|no seq=yes|no`."""
    m = re.search(r"card=(yes|no)\s+seq=(yes|no)", text)
    if not m:
        return (False, False)
    return (m.group(1) == "yes", m.group(2) == "yes")


def read_and_parse(disks, disk_id):
    """ONE read of the report disk (sudo on macOS), verify the header, and parse. Raises
    ReportUnreadable if the bytes aren't the probe report."""
    data = disks.read_report(disk_id)
    if not data.startswith(REPORT_MAGIC):
        raise ReportUnreadable("the disk that appeared wasn't the diagnostic report")
    return Report(data)


# --------------------------------------------------------------------------- flow
DIAGNOSE_INTRO = """Checks that Flex Prime will see your MX5's screen, graphics, sound
and controls, without changing your firmware for good. It flashes a
temporary diagnostic image, reads one small report, then offers to
install Flex Prime or restore the original.

While this runs, your MX5 stays on its loading screen the whole time.
That's expected.

Nothing on your MX5 changes until you type FLASH."""


def run(args):
    from . import app as A
    ui, logger = A._start("diagnose", args)
    try:
        A._intro(ui, "Diagnose your HeadRush MX5", DIAGNOSE_INTRO)
        if sys.platform == "darwin":
            ui.say("  Your Mac may pop up a few \"disk not readable\" messages. Click Ignore each time.")
            ui.say("")

        ui.say(ui.bold("1 of 3 - Your HeadRush updaters"))
        A._ensure_tools(ui)
        flex, mx5 = A._get_both_installers(ui)

        ui.say("")
        ui.say(ui.bold("2 of 3 - Building the diagnostic image"))
        ui.say("  This takes a few minutes. You don't need to do anything.")
        bdir = A._build_dir(args)
        A._check_free_space(ui, bdir)
        diag_img, ref_sha, exp_size = A._build_or_reuse(ui, flex, mx5, bdir, "diag")

        ui.say("")
        ui.say(ui.bold("3 of 3 - Run the check"))
        ui.say("  1. Unplug USB and turn the MX5 off.")
        ui.say("  2. Hold footswitches 1 and 2 while you turn it back on, until you")
        ui.say("     see the update screen.")
        ui.say("  3. Plug USB into this computer.")
        A._wait_for_mx5(ui)
        A._load_unlock(ui, mx5)
        ui.say("")
        ui.say("  " + ui.bold("Don't unplug or turn off the MX5 until this says it's finished."))
        if not ui.ask_exact(f"  Type {ui.bold('FLASH')} to run the check: ", "FLASH"):
            ui.say("\n  That wasn't FLASH, so nothing was changed. Run this again when you're ready.")
            return 1

        disks = _default_disks()
        before = {c.get("id") for c in disks.candidates()}
        A._flash_with_timer(ui, diag_img, ref_sha, exp_size, logger, flow="install")

        ui.say("")
        ui.say("  The MX5 is running the check and will stay on its loading screen.")
        ui.say("  This can take up to five minutes. Reading the report ...")
        report = _collect_report(ui, logger, disks, before)
        _show_report(ui, report)

        return _offer_next(ui, logger, args, flex, mx5)
    except A.AppAbort:
        return A._on_abort(ui, "diagnose")
    except A.AppError as e:
        return A._on_error(ui, logger, e)
    except ReportUnreadable as e:
        return _on_unreadable(ui, logger, e)
    except Exception as e:  # noqa: BLE001
        return A._on_unexpected(ui, logger, e, flow="diagnose")
    finally:
        A._finish(logger, args)


def _collect_report(ui, logger, disks, before):
    start = time.time()
    deadline = start + POLL_DEADLINE_S

    def status():
        if ui.out_tty:
            from .app import _mmss
            ui.status(f"  Reading the report ... {_mmss(time.time() - start)}")
    disk_id = poll_for_report(disks, before, deadline=deadline, status=status)
    ui._clear_status()
    if sys.platform == "darwin":
        ui.say("  Reading the report (your Mac may ask for your password) ...")
    report = read_and_parse(disks, disk_id)
    logger.write("=== diagnostic report ===\n" + report.raw.decode("utf-8", "replace"))
    return report


def _show_report(ui, report):
    # The probe writes a placeholder header first, then overwrites it with real results. If we read
    # the placeholder (it was still collecting), the four checks would ALL read "not found", which is
    # misleading. Say the check didn't finish instead (item 6).
    if report.timed_out or not report.collected:
        ui.say("")
        ui.say("  The check didn't finish in time, so I can't tell you the results yet.")
        ui.say("  Your MX5 is safe. You can run the check again, or just install and try it.")
        return

    def mark(ok):
        return ui.green("OK") if ok else ui.red("not found")
    ui.say("\n  Results:")
    ui.say(f"    Screen    {mark(report.screen)}")
    ui.say(f"    Graphics  {mark(report.graphics)}")
    ui.say(f"    Sound     {mark(report.sound)}")
    ui.say(f"    Controls  {mark(report.controls)}")
    ui.say("")
    if report.all_ok():
        ui.say("  Everything the MX5 needs for Flex Prime is there. You're good to install.")
    else:
        ui.say("  One or more things weren't found. Installing Flex Prime may not work fully on this")
        ui.say("  MX5. You can still install, or restore the original firmware.")


def _offer_next(ui, logger, args, flex, mx5):
    ui.say("")
    choice = ui.ask_word("  What next? [install/restore/quit] ", ["install", "restore", "quit"])
    if choice == "quit":
        ui.say("\n  Done. Your MX5 is on the temporary diagnostic image. To use it, run")
        ui.say("  ./mx5-flex (to install Flex Prime) or ./mx5-flex restore (to go back to stock).")
        return 0
    from . import app as A
    bdir = A._build_dir(args)
    # BUILD (install) or extract (restore) the image BEFORE asking the user to enter update mode, so
    # they don't sit in update mode through a multi-minute build (item 6).
    if choice == "install":
        img, ref_sha, exp_size = A._build_or_reuse(ui, flex, mx5, bdir, "live")
        verb, flow, done = "install", "install", "restarting into Flex Prime"
    else:
        ref_sha, exp_size = A._stock_reference(ui, mx5)
        img = A._stock_image_for(mx5, bdir)
        verb, flow, done = "restore", "restore", "restarting with the original firmware"
    ui.say("\n  Put the MX5 back into update mode:")
    ui.say("  1. Unplug USB and turn the MX5 off.")
    ui.say("  2. Hold footswitches 1 and 2 while you turn it back on, until you")
    ui.say("     see the update screen.")
    ui.say("  3. Plug USB into this computer.")
    A._wait_for_mx5(ui)
    A._load_unlock(ui, mx5)
    ui.say("")
    ui.say("  " + ui.bold("Don't unplug or turn off the MX5 until this says it's finished."))
    if not ui.ask_exact(f"  Type {ui.bold('FLASH')} to {verb}: ", "FLASH"):
        ui.say(f"\n  That wasn't FLASH, so nothing was {verb}d.")
        return 1
    A._flash_with_timer(ui, img, ref_sha, exp_size, logger, flow=flow)
    ui.say("")
    ui.say(ui.bold("Finished!") + f" Your MX5 is {done}.")
    if verb == "install":
        ui.say("  If it asks about loading your last saved state, either answer is fine.")
        ui.say(ui.t("  To add NAM files, songs and more, see 'Adding your own sounds' in the README.",
                    "  To add NAM files, songs and more, see " + ui.link("Adding your own sounds") +
                    " on the MX5-flex page on GitHub."))
        ui.say("  To go back to the original firmware: ./mx5-flex restore")
    else:
        ui.say("  Your rigs and presets should be just as you left them.")
    return 0


def _on_unreadable(ui, logger, e: ReportUnreadable):
    ui.say("")
    ui.say("  I flashed the diagnostic image, but I couldn't read its report automatically.")
    ui.say(f"  ({e})")
    ui.say("  Your MX5 is on the temporary diagnostic image and is safe. You can:")
    ui.say("    - run ./mx5-flex          to install Flex Prime, or")
    ui.say("    - run ./mx5-flex restore  to go back to the original firmware.")
    ui.say(f"  Details were saved to: {getattr(ui, '_logpath', logger.path)}")
    return 1
