"""
MX5-flex — the hardware test flow ("Install Hardware Test" in the app, `./mx5-flex diagnose` in a terminal).

It flashes a TEMPORARY test image (the Flex system with the Flex app held), which runs a
read-only probe and hands its report over on a small USB disk. We find that disk, read the report
ONCE, and tell the user in plain words whether Flex Prime will see the MX5's screen, graphics,
sound and controls, and which main board the MX5 has. Then we offer to install Flex Prime (only
if every part passed) or to go back to the original firmware (always).

Everything heavy (build, gate, flash) is the unchanged engine, called through hrpatch.app, with
the same rules as an install: only the 500 MiB rootfs is written, the bootloader and the data
are never touched, the user types TEST first (FLASH for the install or the way back afterwards), the image is built from the user's own HeadRush
updaters and its file tree is pinned (hrpatch/knowngood.py).

THE REPORT DISK is exactly 1 MiB and holds a FAT volume labelled MX5REPORT with one file,
REPORT.TXT (hrpatch/fatimg.py). macOS, Windows and Linux desktops mount such a volume read-only
by themselves, so reading the report needs NO administrator rights and nothing pops up. Detection
stays deliberately strict. We only read a disk that is
  * NEW since the flash,
  * on USB, external, on removable / read-only media,
  * EXACTLY 1048576 bytes,
  * whose volume is labelled MX5REPORT (where the system tells us the label), and
  * whose REPORT.TXT begins with the probe's own header.
Only if the computer did not mount the volume do we fall back to one raw read of that disk, which
needs elevation: the system's own prompt, once, for that read only, after saying why on screen.

NO REPORT within the deadline is a result too: the MX5 did not get far enough into the Flex system
to report, which points at the start-up core (kernel) or the hardware description, not the app.
The log then holds how long we waited and which disks came and went (VID/PID only), and the flow
goes straight to putting the original firmware back.

Everything shown or saved goes through the one sanitizer (hrpatch/sanitize.py).
"""
from __future__ import annotations
import os, sys, time, subprocess, re

from . import fatimg

REPORT_SIZE = 1048576                 # the report disk is exactly 1024 KiB
REPORT_MAGIC = b"=== az01 Stage 1"    # the probe's header (real report AND the timed-out placeholder)
REPORT_LABEL = fatimg.LABEL           # MX5REPORT
REPORT_FILE = fatimg.FILE_NAME        # REPORT.TXT
# The report disk only appears AFTER the on-device probe finishes (it can poll for late USB enum up
# to ~180 s) and the device re-enumerates, so the host must wait well beyond that. Five minutes.
POLL_DEADLINE_S = 300.0
REPORT_VOLUME_MIN, REPORT_VOLUME_MAX = 524288, 2097152   # a volume "about 1 MiB": the report disk's
MOUNT_WAIT_S = 20.0                   # how long to give the computer to mount the volume by itself

NO_REPORT_LINES = (
    "Your MX5 didn't start the Flex Prime system far enough to report: this points at the",
    "start-up core (kernel) or the hardware description, not the app.",
)
# ... but when a disk that looks like the report disk DID appear and this program didn't take it,
# the MX5 is fine and the fault is here: say so, and say how to get the report by hand.
SEEN_NOT_RECOGNISED_LINES = (
    "The MX5 did put its report disk on USB, but this program didn't recognise it.",
    "The test itself ran. On your computer, open the drive named MX5REPORT and copy the",
    "file REPORT.TXT from it: that file is the report. Please share it together with",
    "the saved report below, which says what this computer reported about the disk.",
)
BOARD_WORDS = {"az01": "az01 (original)", "az01b": "az01b (revised)"}      # board_name in the U-Boot environment
EMMC_DT_NODE = "/dwmmc@ff0f0000"
# What Flex Prime's first start needs free on the data drive, in MiB. Not measured on a device:
# it is the firmware's own rule (stage1.USB_CAP_MIB, USB_HEADROOM_MIB, USB_MIN_MIB,
# FREE_FLOOR_MIB; a test holds the numbers here to those). The installed firmware sizes Flex's
# USB drive as min(256, max(48, free - 128)) MiB: a small drive rather than none. Only below
# 48 + 96 = 144 MiB free does its guard (az01-hybrid-usb-guard) hold the Flex Prime app back, and
# it says so on the MX5's screen. The guard counts the space an old image would give back, and
# asks for nothing when the image and its flag are both there. What usually takes the space is
# the ORIGINAL firmware's own USB drive file (2600 MiB, fully allocated), which MX5-flex never
# changes: firmware 2.7 needs it after a Revert.
FIRST_BOOT_FREE_MIB = 144
USB_HEADROOM_MIB, USB_CAP_MIB, USB_MIN_MIB = 128, 256, 48

# The names of the U-Boot environment's variables on the unit MX5-flex was tested on (JP's az01
# on stock 2.7). HeadRush's updater rewrites only the system, so a variable an earlier firmware
# mod added or removed is still there after "back to stock"; the report says how the names differ.
TESTED_ENV_KEYS = frozenset("""
arch az01_bootcmd az01_recovercmd baudrate board board_name boot_a_script boot_extlinux boot_prefixes
boot_script_dhcp boot_scripts boot_targets bootargs bootcmd bootcmd_mmc0 bootcmd_mmc1 bootdelay cpu
distro_bootcmd fastboot.partition-type:data fastboot.partition-type:rootfs fdt_addr_r fdt_high
initrd_high kernel_addr_r loadaddr mmc_boot partitions pxefile_addr_r ramdisk_addr_r scan_dev_for_boot
scan_dev_for_boot_part scan_dev_for_extlinux scan_dev_for_scripts scriptaddr serial# soc splashpos
stderr stdin stdout vendor""".split())
# Two of them come and go (the tested unit's environment does not always show them), so they are
# neither "extra" when present nor "missing" when absent.
OPTIONAL_ENV_KEYS = frozenset(("fastboot.partition-type:data", "fastboot.partition-type:rootfs"))
ENV_KEY_RE = r"^[A-Za-z0-9_.:#+-]{1,64}$"              # names may hold '.', ':' and '#'
PREV_ENDS = ("Requested reboot to loader", "Requested Power Off", "Requested Factory Reset", "Requested reboot")    # the app's start script's own words
PARTS = (("screen", "Screen"), ("graphics", "Graphics"), ("sound", "Sound"), ("controls", "Controls"))


class ReportUnreadable(Exception):
    """The report disk appeared but couldn't be read or wasn't the report."""


class NoReport(ReportUnreadable):
    """No report disk appeared within the deadline. Carries how long we waited and what came and
    went on USB meanwhile (already free of names and serials: VID/PID and sizes only)."""
    def __init__(self, waited, events=(), seen=False):
        super().__init__("the diagnostic report disk didn't appear")
        self.waited, self.events = waited, list(events)
        self.seen = bool(seen)          # a disk that looks like the report disk appeared but was not taken


C_LOCALE_TOOLS = ("diskutil", "lsblk", "ioreg")


def _run(argv, timeout=30, text=False):
    """Run a system tool quietly (no console window on Windows). Returns its stdout, b''/'' on any
    failure: every caller treats "could not ask" as "nothing there"."""
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000          # CREATE_NO_WINDOW
    if str(argv[0]).replace("\\", "/").rsplit("/", 1)[-1] in C_LOCALE_TOOLS:   # their output is parsed: never translated
        from . import hostos
        kw["env"] = hostos.c_env()
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, **kw)
        out = p.stdout or b""
    except Exception:
        out = b""
    return out.decode("utf-8", "replace") if text else out


def _read_file(path, limit=REPORT_SIZE):
    try:
        with open(path, "rb") as f:
            return f.read(limit)
    except OSError:
        return None


def _vidpid(vid, pid):
    try:
        return f"{int(vid):04x}:{int(pid):04x}"
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- disk providers
# A provider answers three questions, the first two with NO elevated access:
#   candidates()                -> [{"id", "size", "external", "usb", "removable", "vidpid", "volumes"}]
#                                  volumes: [{"label", "mount", "dev"}], as far as the system says
#   read_report(disk_id)        -> REPORT.TXT's bytes from the mounted volume, or None if the
#                                  computer has not mounted it (never elevates)
#   read_report_elevated(id)    -> the first 1 MiB of the raw disk, through the system's own
#                                  elevation prompt (the fallback; asked for once)
# `gui` is True in the desktop app, where there is no terminal for sudo to ask in.

class MacDisks:
    """macOS: diskutil lists disks and volumes (no sudo); the volume mounts under /Volumes by
    itself and REPORT.TXT is read as a file. Fallback: one raw read, `sudo dd` in a terminal or the
    system's administrator prompt (osascript) in the app."""
    name = "macOS"
    elevation_words = "your Mac will ask for your password"

    def __init__(self, gui=False, run=_run):
        self.gui, self._run = gui, run
        self._vidpid = {}

    def _plist(self, argv):
        import plistlib
        out = self._run(argv, timeout=15)
        try:
            return plistlib.loads(out) if out else {}
        except Exception:
            return {}

    def candidates(self):
        listing = self._plist(["diskutil", "list", "-plist", "external", "physical"])
        parts = {d.get("DeviceIdentifier"): d for d in listing.get("AllDisksAndPartitions", []) or []}
        res = []
        for d in listing.get("WholeDisks", []) or []:
            p = self._plist(["diskutil", "info", "-plist", d])
            if not p:
                continue
            whole = parts.get(d, {})
            readonly = (p.get("WritableMedia") is False) or (p.get("Writable") is False)
            vols = []
            for v in ([whole] if whole.get("VolumeName") or whole.get("MountPoint") else []) + list(whole.get("Partitions", []) or []):
                vols.append({"label": v.get("VolumeName") or "", "mount": v.get("MountPoint") or None,
                             "dev": "/dev/" + str(v.get("DeviceIdentifier", ""))})
            res.append({
                "id": "/dev/" + d,
                "size": p.get("Size") or p.get("TotalSize"),
                "external": not p.get("Internal", True),
                "usb": (p.get("BusProtocol") == "USB"),
                # A real Mac reports NONE of the Removable* keys as true for the MX5's report disk;
                # what it does say is that the media cannot be written. Read-only counts as
                # removable media, as on Windows and Linux.
                "removable": bool(p.get("RemovableMediaOrExternal") or p.get("Removable")
                                  or p.get("RemovableMedia") or p.get("MediaRemovable") or readonly),
                "readonly": readonly,
                "vidpid": self.vidpid("/dev/" + d),
                "volumes": vols,
            })
        return res

    def vidpid(self, disk_id):
        """VID:PID of the USB device a disk belongs to, from the IORegistry (asked once per disk)."""
        if disk_id not in self._vidpid:
            self._vidpid[disk_id] = _mac_vidpid(self._plist(["ioreg", "-a", "-r", "-c", "IOUSBHostDevice", "-l"]),
                                                disk_id.rsplit("/", 1)[-1])
        return self._vidpid[disk_id]

    def read_report(self, disk_id):
        for c in self.candidates():
            if c["id"] != disk_id:
                continue
            for v in c.get("volumes", []):
                if v.get("label") != REPORT_LABEL:
                    continue
                if not v.get("mount") and re.match(r"^/dev/disk\d+(s\d+)?$", v.get("dev", "")):
                    self._run(["diskutil", "mount", "readOnly", v["dev"]], timeout=30)   # no admin needed
                    v = dict(v, mount=(self._plist(["diskutil", "info", "-plist", v["dev"]]).get("MountPoint") or None))
                if v.get("mount"):
                    data = _read_file(os.path.join(v["mount"], REPORT_FILE))
                    if data:
                        return data
        return None

    def read_report_elevated(self, disk_id):
        if not re.match(r"^/dev/disk\d+$", disk_id):
            return b""
        raw = disk_id.replace("/dev/disk", "/dev/rdisk")
        if not self.gui:
            return self._run(["sudo", "dd", f"if={raw}", "bs=1m", "count=1"], timeout=120)
        import tempfile
        fd, tmp = tempfile.mkstemp(prefix="hrreport-")
        os.close(fd)
        try:
            script = (f'do shell script "/bin/dd if={raw} of=" & quoted form of "{tmp}" & " bs=1m count=1 && '
                      f'/bin/chmod 644 " & quoted form of "{tmp}" with prompt '
                      f'"MX5-flex needs to read the hardware test report from your MX5 (one read; nothing is written)." '
                      f'with administrator privileges')
            self._run(["osascript", "-e", script], timeout=300)
            return _read_file(tmp) or b""
        finally:
            try: os.unlink(tmp)
            except OSError: pass


def _mac_vidpid(tree, bsd_name):
    """Find the USB device (idVendor/idProduct) above the disk `bsd_name` in an `ioreg -a` tree."""
    def walk(node, ids):
        if isinstance(node, list):
            for n in node:
                got = walk(n, ids)
                if got:
                    return got
            return None
        if not isinstance(node, dict):
            return None
        if "idVendor" in node and "idProduct" in node:
            ids = _vidpid(node.get("idVendor"), node.get("idProduct"))
        if node.get("BSD Name") == bsd_name and ids:
            return ids
        return walk(node.get("IORegistryEntryChildren", []), ids)
    return walk(tree, None)


class LinuxDisks:
    """Linux: lsblk lists disks, labels and mount points. A desktop mounts the volume by itself;
    otherwise the disk is read directly if this user may (group `disk`), then through udisks
    (no password on a desktop), and only then with `sudo dd` / `pkexec dd`."""
    name = "Linux"
    elevation_words = "you may be asked for your password"

    def __init__(self, gui=False, run=_run, sysfs="/sys"):
        self.gui, self._run, self._sysfs = gui, run, sysfs

    def candidates(self):
        import json
        out = self._run(["lsblk", "-J", "-b", "-o", "NAME,SIZE,TRAN,RM,RO,TYPE,LABEL,MOUNTPOINT"], timeout=15, text=True)
        try:
            data = json.loads(out) if out else {}
        except ValueError:
            data = {}
        res = []
        for d in data.get("blockdevices", []):
            if d.get("type") != "disk":
                continue
            vols = [{"label": v.get("label") or "", "mount": v.get("mountpoint") or None, "dev": "/dev/" + v.get("name", "")}
                    for v in [d] + list(d.get("children", []) or []) if v.get("label") or v.get("mountpoint")]
            res.append({
                "id": "/dev/" + d.get("name", ""),
                "size": int(d["size"]) if str(d.get("size", "")).isdigit() else d.get("size"),
                "external": True,                       # lsblk has no notion; TRAN=usb is the real tell
                "usb": (d.get("tran") == "usb"),
                "removable": bool(d.get("rm") in (1, "1", True) or d.get("ro") in (1, "1", True)),
                "readonly": d.get("ro") in (1, "1", True),
                "vidpid": self.vidpid("/dev/" + d.get("name", "")),
                "volumes": vols,
            })
        return res

    def vidpid(self, disk_id):
        """VID:PID from sysfs: walk up from the block device to the USB device that carries it."""
        try:
            p = os.path.realpath(os.path.join(self._sysfs, "block", disk_id.rsplit("/", 1)[-1], "device"))
            for _ in range(12):
                v, q = os.path.join(p, "idVendor"), os.path.join(p, "idProduct")
                if os.path.isfile(v) and os.path.isfile(q):
                    return f"{open(v).read().strip().lower()}:{open(q).read().strip().lower()}"
                parent = os.path.dirname(p)
                if parent == p:
                    break
                p = parent
        except OSError:
            pass
        return None

    def read_report(self, disk_id):
        for c in self.candidates():
            if c["id"] != disk_id:
                continue
            for v in c.get("volumes", []):
                if v.get("label") == REPORT_LABEL and v.get("mount"):
                    data = _read_file(os.path.join(v["mount"], REPORT_FILE))
                    if data:
                        return data
            data = _read_file(disk_id)                  # allowed for root and the `disk` group
            if data:
                return data
            for v in c.get("volumes", []):
                if v.get("label") == REPORT_LABEL and re.match(r"^/dev/[A-Za-z0-9]+$", v.get("dev", "")):
                    said = self._run(["udisksctl", "mount", "-b", v["dev"], "-o", "ro", "--no-user-interaction"],
                                     timeout=30, text=True)
                    m = re.search(r" at (/\S.*?)\.?\s*$", said or "")
                    if m:
                        data = _read_file(os.path.join(m.group(1), REPORT_FILE))
                        if data:
                            return data
        return None

    def read_report_elevated(self, disk_id):
        if not re.match(r"^/dev/[A-Za-z0-9]+$", disk_id):
            return b""
        return self._run((["pkexec"] if self.gui else ["sudo"]) + ["dd", f"if={disk_id}", "bs=1M", "count=1"], timeout=300)


# One PowerShell script, no administrator rights: every disk with its bus, size and volumes, and the
# VID:PID of the USB device it hangs off (taken from the parent device's ID INSIDE the script: the
# instance part of that ID, which is the device's serial, never leaves PowerShell).
# On JP's Windows (test15) the disk -> partition -> volume chain ended empty although Windows had
# mounted the volume (the report disk does have an MBR with one FAT12 partition, see fatimg.py; why
# the chain missed it is not known yet, and the log line below records what Windows said). So the
# volumes LABELLED MX5REPORT are also asked for directly.
_WINDOWS_DISKS_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$out = @()
foreach ($d in Get-Disk) {
  $vols = @()
  $np = 0
  foreach ($p in (Get-Partition -DiskNumber $d.Number)) {
    $np += 1
    $v = $p | Get-Volume
    if ($v) { $vols += [pscustomobject]@{ label = [string]$v.FileSystemLabel; fs = [string]$v.FileSystem; letter = [string]$v.DriveLetter; path = [string]$v.Path } }
  }
  $vp = ''
  try {
    $id = ([string]$d.Path) -replace '^\\\\\?\\', '' -replace '#\{[0-9A-Fa-f-]+\}$', '' -replace '#', '\'
    $par = (Get-PnpDeviceProperty -InstanceId $id -KeyName 'DEVPKEY_Device_Parent').Data
    if ($par -match 'VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})') { $vp = ($Matches[1] + ':' + $Matches[2]).ToLower() }
  } catch {}
  $out += [pscustomobject]@{ number = [int]$d.Number; size = [string]$d.Size; bus = [string]$d.BusType; readonly = [bool]$d.IsReadOnly; boot = [bool]$d.IsBoot; system = [bool]$d.IsSystem; vidpid = $vp; partitions = [int]$np; volumes = $vols }
}
$rv = @()
foreach ($v in (Get-Volume | Where-Object { $_.FileSystemLabel -eq 'MX5REPORT' })) {
  $rv += [pscustomobject]@{ label = [string]$v.FileSystemLabel; fs = [string]$v.FileSystem; letter = [string]$v.DriveLetter; path = [string]$v.Path; size = [string]$v.Size }
}
ConvertTo-Json -InputObject ([pscustomobject]@{ disks = @($out); report_volumes = @($rv) }) -Depth 6 -Compress
"""


class WindowsDisks:
    """Windows: PowerShell's storage commands list disks and volumes without administrator rights.
    The FAT volume gets a drive letter by itself (and is readable by its volume path even without
    one), so REPORT.TXT is read as a file. Fallback: one raw read of \\\\.\\PhysicalDriveN by this
    same program started through Windows' own "Do you want to allow..." prompt.

    Windows has no "removable" flag that fits a USB disk reporting itself as fixed, so here
    "external, removable" means: on the USB bus, and neither the boot disk nor the system disk;
    a read-only disk counts as removable media as on the other systems."""
    name = "Windows"
    elevation_words = "Windows will ask \"Do you want to allow this app to make changes?\""

    def __init__(self, gui=False, run=_run):
        self.gui, self._run = gui, run
        self.notes = []                                  # what Windows said about the report disk, for the log

    def _listing(self):
        """(disks, volumes labelled MX5REPORT) as PowerShell reported them."""
        import json
        out = self._run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                         "-Command", _WINDOWS_DISKS_PS], timeout=60, text=True)
        try:
            data = json.loads(out.strip()) if out and out.strip() else []
        except ValueError:
            data = []
        direct = []
        if isinstance(data, dict) and "disks" in data:
            direct = data.get("report_volumes") or []
            data = data.get("disks") or []
        if isinstance(data, dict):                     # PowerShell 5 unwraps a one-item list
            data = [data]
        if isinstance(direct, dict):
            direct = [direct]
        return ([d for d in data or [] if isinstance(d, dict)],
                [v for v in direct if isinstance(v, dict)])

    @staticmethod
    def _mount(v):
        letter = (v.get("letter") or "").strip("\x00 ")
        return f"{letter}:\\" if letter else (v.get("path") or None)

    def candidates(self):
        return self._candidates(self._listing()[0])

    def _candidates(self, data):
        res = []
        for d in data:
            if d.get("number") is None:
                continue
            vols = d.get("volumes") or []
            if isinstance(vols, dict):
                vols = [vols]
            volumes = []
            for v in vols:
                volumes.append({"label": v.get("label") or "", "mount": self._mount(v), "dev": v.get("path") or "",
                                "letter": bool((v.get("letter") or "").strip("\x00 "))})
            usb = str(d.get("bus", "")).upper() == "USB"
            external = usb and not d.get("boot") and not d.get("system")
            size = d.get("size")
            res.append({
                "id": f"\\\\.\\PhysicalDrive{int(d['number'])}",
                "size": int(size) if str(size).isdigit() else size,
                "external": external,
                "usb": usb,
                "removable": bool(external or d.get("readonly")),
                "readonly": bool(d.get("readonly")),
                "vidpid": (d.get("vidpid") or None),
                "partitions": d.get("partitions") if isinstance(d.get("partitions"), int) else None,
                "volumes": volumes,
            })
        return res

    def vidpid(self, disk_id):
        return next((c.get("vidpid") for c in self.candidates() if c["id"] == disk_id), None)

    def read_report(self, disk_id):
        """REPORT.TXT from the mounted volume: first the volumes Windows lists under this disk's
        partitions, then the volumes labelled MX5REPORT that Get-Volume gives directly (size about
        1 MiB), by drive letter or by volume path. A directly found volume is not tied to the disk
        by Windows, so what it holds must start like the report. What Windows said goes in `notes`
        for the log: counts, labels and yes/no only, never a path, a volume ID or a serial."""
        disks, direct = self._listing()
        tries, words = [], []
        mine = [c for c in self._candidates(disks) if c["id"] == disk_id]
        for c in mine:
            vols = c.get("volumes", [])
            words.append(f"partitions: {c['partitions'] if c.get('partitions') is not None else 'unknown'}, "
                         f"volumes through them: {len(vols)}, labels: {[_label_words(v.get('label')) for v in vols]}")
            for v in vols:
                if v.get("label") == REPORT_LABEL and v.get("mount"):
                    tries.append((v["mount"], "the disk's own volume", v.get("letter"), False))
        if not mine:
            words.append("the disk is not in the list any more")
        fits = []
        for v in direct:
            size = str(v.get("size") or "")
            if (v.get("label") or "") != REPORT_LABEL or (size.isdigit() and not REPORT_VOLUME_MIN <= int(size) <= REPORT_VOLUME_MAX):
                continue
            fits.append(v)
            if self._mount(v):
                tries.append((self._mount(v), f"the volume labelled {REPORT_LABEL}", bool((v.get("letter") or "").strip("\x00 ")), True))
        words.append(f"volumes labelled {REPORT_LABEL} found directly: {len(direct)}, of the report's size: {len(fits)}, "
                     f"drive letter: {'yes' if any((v.get('letter') or '').strip(chr(0) + ' ') for v in fits) else 'no'}")
        data, seen = None, set()
        for mount, what, letter, check in tries:
            if mount in seen:
                continue
            seen.add(mount)
            how = f"{what}, by its {'drive letter' if letter else 'volume path'}"
            try:
                with open(mount + ("" if mount.endswith("\\") else "\\") + REPORT_FILE, "rb") as f:
                    got = f.read(REPORT_SIZE)
            except OSError as e:                             # the message would hold the path: number only
                words.append(f"read of {how}: error {type(e).__name__} {getattr(e, 'winerror', None) or e.errno}")
                continue
            if not got:
                words.append(f"read of {how}: empty")
            elif check and not got.startswith(REPORT_MAGIC):
                words.append(f"read of {how}: {len(got)} bytes that are not the report")
            else:
                words.append(f"read of {how}: ok, {len(got)} bytes")
                data = got
                break
        if not tries:
            words.append("no mounted report volume to read")
        note = "Windows, report disk: " + "; ".join(words)
        if not self.notes or self.notes[-1] != note:         # asked once a second while waiting
            self.notes.append(note)
        return data

    def read_report_elevated(self, disk_id):
        if not re.match(r"^\\\\\.\\PhysicalDrive\d+$", disk_id):
            return b""
        import tempfile
        fd, tmp = tempfile.mkstemp(prefix="hrreport-")
        os.close(fd)
        try:
            _windows_run_elevated(_self_command() + ["read-report-disk", disk_id, tmp])
            return _read_file(tmp) or b""
        finally:
            try: os.unlink(tmp)
            except OSError: pass


def _label_words(label):
    """A volume's label for the log: the report's own label as it is, any other only as "other"
    (a label can be a person's name)."""
    return REPORT_LABEL if label == REPORT_LABEL else ("none" if not label else "other")


def _self_command():
    """How to start this same program again: the frozen engine, or python -m hrpatch."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "hrpatch"]


def _windows_run_elevated(argv, timeout_ms=300000):
    """Start `argv` through Windows' own elevation prompt (ShellExecute "runas") and wait for it."""
    import ctypes, subprocess as sp
    from ctypes import wintypes

    class SHELLEXECUTEINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]
    info = SHELLEXECUTEINFO()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x00000040                      # SEE_MASK_NOCLOSEPROCESS
    info.lpVerb, info.lpFile = "runas", argv[0]
    info.lpParameters = sp.list2cmdline(argv[1:])
    info.lpDirectory = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) if not getattr(sys, "frozen", False) else None
    info.nShow = 0                               # SW_HIDE
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)) or not info.hProcess:
        return False
    ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, timeout_ms)
    ctypes.windll.kernel32.CloseHandle(info.hProcess)
    return True


def read_report_disk(args):
    """`read-report-disk <disk> <out file>`: copy the first 1 MiB of a disk to a file. This is the
    ONE thing ever run elevated (Windows fallback), so it is as small and as strict as it can be:
    the disk must be named \\\\.\\PhysicalDriveN, it is opened read-only, exactly 1 MiB is read, and
    the copy is only kept if it holds the MX5 check's report volume."""
    if len(args) != 2 or not re.match(r"^\\\\\.\\PhysicalDrive\d+$", args[0]):
        return 2
    try:
        with open(args[0], "rb", buffering=0) as f:
            data = b""
            while len(data) < REPORT_SIZE:
                chunk = f.read(min(65536, REPORT_SIZE - len(data)))
                if not chunk:
                    break
                data += chunk
        text = fatimg.report_text(fatimg.read_report(data))
        if not text.startswith(REPORT_MAGIC):
            return 1
        with open(args[1], "wb") as f:
            f.write(data)
        return 0
    except Exception:
        return 1


def _default_disks(gui=False):
    from . import hostos
    if hostos.IS_WINDOWS:
        return WindowsDisks(gui=gui)
    return MacDisks(gui=gui) if sys.platform == "darwin" else LinuxDisks(gui=gui)


# --------------------------------------------------------------------------- pure detection
def _verdict(c):
    """(qualifies, the rule that decided) for a disk that is new since the flash. Two ways in:
      - EXACTLY 1 MiB and a volume labelled MX5REPORT: that is the report disk, whatever the
        system says (or fails to say) about external, removable or read-only;
      - EXACTLY 1 MiB, external, on USB and on removable or read-only media, while the system
        has not told us any label yet.
    A 1 MiB disk whose volumes are labelled something else is not it. (The report's header is
    checked later, on the single real read.)"""
    if c.get("size") != REPORT_SIZE:
        return False, "its size is not exactly 1 MiB"
    labels = [v.get("label") for v in (c.get("volumes") or []) if v.get("label")]
    if REPORT_LABEL in labels:
        return True, f"1 MiB and labelled {REPORT_LABEL}"
    if labels:
        return False, f"its volume label is not {REPORT_LABEL}"
    for key, words in (("external", "it is not reported as external"), ("usb", "it is not reported as on USB"),
                       ("removable", f"it is reported neither as removable nor as read-only, and has no {REPORT_LABEL} label (yet)")):
        if not c.get(key):
            return False, words
    return True, "1 MiB, external, on USB, removable or read-only, no label yet"


def _qualifies(c):
    return _verdict(c)[0]


def _looks_like_report(c):
    """A new disk that should have been the report disk: 1 MiB, or labelled MX5REPORT."""
    return c.get("size") == REPORT_SIZE or any(v.get("label") == REPORT_LABEL for v in (c.get("volumes") or []))


def describe_disk(c):
    """One disk for the log, with nothing that names a person or a device: VID:PID, size, bus,
    the flags the system reported, its volume labels (the report's own label, or "other"), and
    whether it counts as the report disk and by which rule."""
    size = c.get("size")
    words = f"{size} bytes" if isinstance(size, int) else "size unknown"
    def yn(key):
        return "unknown" if c.get(key) is None else ("yes" if c.get(key) else "no")
    labels = ", ".join(_label_words(v.get("label")) for v in (c.get("volumes") or [])) or "none"
    ok, rule = _verdict(c)
    return (f"{'USB' if c.get('usb') else 'non-USB'} disk, VID:PID {c.get('vidpid') or 'unknown'}, {words}"
            + (", read-only/removable" if c.get("removable") else "")
            + f"; external {yn('external')}, usb {yn('usb')}, removable {yn('removable')}, read-only {yn('readonly')}, labels: {labels}; "
            + (f"taken as the report disk ({rule})" if ok else f"not the report disk: {rule}"))


def poll_for_report(disks, before_ids, *, deadline, now=time.time, sleep=time.sleep, status=None, events=None):
    """Wait until EXACTLY ONE new-since-flash disk qualifies as the report disk, and return its id.
    Raises NoReport (a ReportUnreadable) on timeout. Never reads disk contents here (no elevation).
    `events`, if given, collects what appeared and disappeared during the wait as
    (seconds since the start, "appeared"|"disappeared", description without names or serials)."""
    before = set(before_ids)
    start = now()
    known = {}                       # id -> description, of the disks that are new since the flash
    seen = False                     # did a disk that looks like the report disk show up at all?
    while True:
        cands = [c for c in disks.candidates() if c.get("id") not in before]
        here = {c.get("id"): describe_disk(c) for c in cands}
        if events is not None:
            for i in here:
                if i not in known:
                    events.append((now() - start, "appeared", here[i]))
                elif known[i] != here[i]:               # e.g. its label arrived once it was mounted
                    events.append((now() - start, "changed", here[i]))
            for i in known:
                if i not in here:
                    events.append((now() - start, "disappeared", known[i]))
        known = here
        qualifying = [c["id"] for c in cands if _qualifies(c)]
        if len(qualifying) == 1:
            return qualifying[0]
        seen = seen or any(_looks_like_report(c) for c in cands)
        if now() >= deadline:
            if events is not None and len(qualifying) > 1:
                events.append((now() - start, "undecided", f"{len(qualifying)} new disks count as the report disk; exactly one must"))
            raise NoReport(now() - start, events or [], seen=seen)
        if status:
            status()
        sleep(1.0)


# What the hardware test says about the dual boot trial, in plain words (hrpatch/dualboot.py;
# the reasons are the ones az01-dualboot-trial.sh and az01-dualboot-init.sh write).
TRIAL_THIS_START = {
    "normal:not-1-and-3": "not asked for at this start (footswitches 1 and 3 were not both held, or others were too)",
    "normal:no-answer": "not started: the controller did not say which footswitches were held",
    "normal:previous-hand-over-not-confirmed": "refused once: the last hand-over was not seen to reach the 2.7 app. The next try is allowed.",
    "normal:stock-drive-not-there": "refused: the 2.7 firmware's own drive is not on this MX5, and 2.7 would make a new one",
    "normal:too-little-memory": "refused: not enough memory",
    "normal:kernel-hash-wrong": "refused: the 2.7 kernel in the test system is damaged",
    "normal:ramdisk-hash-wrong": "refused: the 2.7 system in the test system is damaged",
    "normal:kexec-load-refused": "refused by the kernel when loading (kexec)",
    "normal:kexec-start-refused": "loaded, but the shutdown for the hand-over was refused",
    "normal:kexec-did-not-start": "loaded, but the hand-over did not happen within two minutes",
}
TRIAL_LAST = {
    "never": "no hand-over has been tried yet",
    "stock-app-seen": "the 2.7 app was running after the hand-over",
    "stock-started-app-not-seen": "the 2.7 system was started, but its app was not seen running",
    "stopped-in-ramdisk": "the 2.7 kernel started, then it stopped before the 2.7 system did",
    "no-sign-of-the-stock-kernel": "the hand-over was started, and the 2.7 kernel left no sign of having run",
}


class Report:
    """Parsed probe results: a pass/fail sign for each part, the main board, plus the raw text."""
    def trial_words(self):
        """Lines about the dual boot trial; none when no trial is installed and none was run."""
        r = self.results
        installed, last = r.get("dualboot_trial_installed"), r.get("dualboot_trial_last") or "never"
        if installed != "yes" and last == "never":
            return []
        out = []
        if installed == "yes":
            files = r.get("dualboot_trial_files", "")
            out.append("dual boot trial: installed, its 2.7 files are " + ("intact" if files == "ok" else f"NOT intact ({files})"))
            this = r.get("dualboot_trial_this_start", "")
            out.append("  this start: " + TRIAL_THIS_START.get(this, f"not started ({this})"))
        else:
            out.append("dual boot trial: not installed in this test system")
        if last.startswith("ramdisk-stopped:"):
            words = f"the 2.7 kernel started, then stopped and restarted the MX5 ({last.split(':', 1)[1]})"
        elif last.startswith("not-started:"):
            words = f"it was loaded but never started ({last.split(':', 1)[1]})"
        else:
            words = TRIAL_LAST.get(last, last)
        out.append("  last hand-over: " + words)
        names = (("ramdisk", "ramdisk"), ("unpacked", "2.7 system unpacked"), ("ready", "ready"),
                 ("switch", "2.7 start-up"), ("app_seen", "2.7 app seen"))
        times = [f"{words_} {r[f'dualboot_trial_last_{k}_up_s']}" for k, words_ in names
                 if r.get(f"dualboot_trial_last_{k}_up_s")]
        if times:
            out.append("  seconds after the 2.7 kernel started: " + ", ".join(times))
        return out

    def __init__(self, raw: bytes):
        self.raw = raw
        text = raw.decode("utf-8", "replace")
        self.text = text
        self.results = dict(re.findall(r"(?m)^result ([a-z0-9_]+)=(.*?)\s*$", text))
        self.collected = raw.startswith(REPORT_MAGIC) or (REPORT_MAGIC in raw[:4096])
        self.timed_out = b"collecting (if this persists" in raw[:4096]
        r = self.results
        if all(k in r for k, _ in PARTS):                    # the probe's own pass/fail lines
            self.screen, self.graphics = r["screen"] == "pass", r["graphics"] == "pass"
            self.sound, self.controls = r["sound"] == "pass", r["controls"] == "pass"
            self.has_results = True
        else:                                               # an older probe: read its listings
            self.screen = _node_present(text, "/dev/fb0")       # framebuffer
            self.graphics = _node_present(text, "/dev/mali0")   # GPU
            card, seq = _card_seq(text)
            self.sound = card                                   # HG04 sound card
            self.controls = seq                                 # "HG04 Control Surface MIDI 1" port
            self.has_results = bool(re.search(r"card=(yes|no)\s+seq=(yes|no)", text))
        # board_name as the MX5's boot script sees it (the probe reads it from the eMMC's "env"
        # partition). The device tree cannot tell the boards apart, so nothing is inferred from it.
        bn = r.get("board_name")
        self.board_name = bn if bn and re.match(r"^[A-Za-z0-9._-]{1,32}$", bn) and bn != "unreadable" else None
        self.board = self.board_name if self.board_name in BOARD_WORDS else None
        # the NAMES of the U-Boot environment's variables (never their values)
        names = (r.get("env_keys") or "").split()
        ok_names = [n for n in names if re.match(ENV_KEY_RE, n)]
        self.env_keys = sorted(set(ok_names)) if names and names != ["unreadable"] and len(ok_names) == len(names) else None
        # the data drive: size and free space in KiB, and Flex's USB transfer image in the hybrid folder
        def kb(key):
            v = r.get(key) or ""
            return int(v) if v.isdigit() and len(v) < 16 else None
        self.data_total_kb, self.data_free_kb = kb("data_total_kb"), kb("data_free_kb")
        self.usb_img_kb = kb("usb_img_kb") or 0
        self.usb_ready = r.get("usb_img") == "yes" and r.get("usb_flag") == "yes"
        # the board revision as HeadRush's own script words it: "AZ05<suffix> rev <rev>"
        self.pcb = r.get("pcb") if re.match(r"^AZ0[15][A-Za-z0-9._-]* rev [A-Za-z0-9._-]+$", r.get("pcb") or "") else None
        bv = r.get("brev") or ""
        self.brev = bv if re.match(r"^[A-Za-z0-9._-]{1,16}$", bv) and bv not in ("absent", "empty") else None
        self.hs200 = {"yes": True, "no": False}.get(r.get("emmc_hs200_1_8v"))
        self.emmc_timing = r.get("emmc_timing") or None
        self.failed_units = r.get("failed_units") or None

    def all_ok(self):
        return all((self.screen, self.graphics, self.sound, self.controls))

    @property
    def state(self):
        """"pass" (every part passed), "partial" (a real report, something failed), "timed_out"
        (the placeholder: the probe never finished), or "garbage" (not a report we can read)."""
        if not self.collected:
            return "garbage"
        if self.timed_out:
            return "timed_out"
        if not self.has_results:
            return "garbage"
        return "pass" if self.all_ok() else "partial"

    def board_words(self):
        """"az01 (original)", "az01b (revised)", "<other value> (unknown board)" or "unreadable"."""
        if self.board_name is None:
            return "unreadable"
        return BOARD_WORDS.get(self.board_name, f"{self.board_name} (unknown board)")

    def pcb_words(self):
        """The board revision. Leads with what users see on the MX5's info screen and in the Flex
        Prime app, "BRev. B" (inmusic,az01-pcb-rev), then what HeadRush's stock script reads
        (inmusic,az05-pcb-rev). A report from before both were read has the second only."""
        az05 = self.pcb or "AZ05 rev unknown"
        if "brev" not in self.results:
            return az05
        if self.brev is None:
            return f"BRev. not reported ({az05} from az05-pcb-rev)"
        return f"BRev. {self.brev} ({az05} from az05-pcb-rev)"

    def env_keys_words(self):
        """"env keys: same as the tested unit", or which names are extra / missing, or unreadable."""
        if self.env_keys is None:
            return "env keys: unreadable"
        have = set(self.env_keys)
        extra, missing = sorted(have - TESTED_ENV_KEYS), sorted(TESTED_ENV_KEYS - OPTIONAL_ENV_KEYS - have)
        if not extra and not missing:
            return "env keys: same as the tested unit"
        return "env keys: " + "; ".join(p for p in ("extra: " + " ".join(extra) if extra else "",
                                                    "missing: " + " ".join(missing) if missing else "") if p)

    def data_words(self):
        """"data drive: 3.1 GB, 480 MB free", or None when the report has no numbers."""
        if "data_total_kb" not in self.results:
            return None
        if self.data_total_kb is None or self.data_free_kb is None:
            return "data drive: unreadable"
        return f"data drive: {_size_words(self.data_total_kb)}, {_size_words(self.data_free_kb)} free"

    def prev_words(self):
        """What the journal of the earlier Flex starts says, in one line; None when the report
        has no such section (an older test system)."""
        r = self.results
        if "prev_boots" not in r:
            return None
        n, app = r.get("prev_boots") or "", r.get("prev_app") or "none"
        if not n.isdigit() or int(n) == 0 or app == "none":
            return "previous Flex starts: none found"
        def clean(v):
            return re.sub(r"[^\x20-\x7e]+", " ", v or "").strip()[:340]
        reason, last = clean(r.get("prev_reason")), clean(r.get("prev_last"))
        if app == "never":
            words = "app never started" + (f": {reason}" if reason else "")
        elif app == "started":
            # how the start ended, in the words of the app's own start script (runevil)
            end = clean(r.get("prev_end"))
            end = end if end in PREV_ENDS else ""
            words = ("app started" + (", finished loading" if r.get("prev_loaded") == "yes" else ", did not finish loading")
                     + (f", ended with: {end}" if end else ", end reason: none (the start never ended cleanly)")
                     + (f"; last lines: {last}" if last and not end else "")
                     + ("; a factory reset was asked for in this start" if r.get("prev_reset") == "yes" and end != "Requested Factory Reset" else "")
                     + ("; the journal was wiped while it ran, so its first part is missing" if r.get("prev_journal_wiped") == "yes" else ""))
        elif app == "exited":
            words = "app started then exited" + (f": {last}" if last else "")
        else:
            words = "app started and was still running at the last line" + (f": {last}" if last else "")
        return f"previous Flex starts: {int(n)} found, {words}"

    def space(self):
        """(verdict, free MiB as the guard counts it, USB drive MiB) for Flex Prime's first start:
        "ok", "reuse" (its USB drive is already there), "blocked", or None when the report says
        nothing usable. The probe does the guard's own sum on the MX5; a report without those
        lines gets the same sum from its free-space numbers."""
        r = self.results
        def num(key):
            v = r.get(key) or ""
            return int(v) if v.isdigit() and len(v) < 12 else None
        verdict = r.get("space_verdict")
        if verdict in ("ok", "reuse", "blocked"):
            free = num("space_effective_mib")
            if verdict == "reuse" or free is not None:
                return verdict, free, num("space_usb_mib") or 0
        if "space_verdict" in r or self.data_free_kb is None:
            return None, None, 0
        if self.usb_ready:
            return "reuse", self.data_free_kb // 1024, self.usb_img_kb // 1024
        free = (self.data_free_kb + self.usb_img_kb) // 1024
        if free < FIRST_BOOT_FREE_MIB:
            return "blocked", free, 0
        return "ok", free, min(USB_CAP_MIB, max(USB_MIN_MIB, free - USB_HEADROOM_MIB))

    def stock_drive_words(self):
        """"Stock MX5 drive: 412 MB used of 2600 MB": how full the ORIGINAL firmware's own USB
        drive is, from the hardware test's read-only look at its FAT. None when the report has no
        such lines (an older test system)."""
        r = self.results
        state = r.get("stock_fs")
        if state is None:
            return None
        def num(key):
            v = r.get(key) or ""
            return int(v) if v.isdigit() and len(v) < 14 else None
        if state == "missing":
            return "Stock MX5 drive: none on this MX5"
        used, total, size = num("stock_fs_used_kib"), num("stock_fs_total_kib"), num("stock_usb_img_bytes")
        if state != "ok" or used is None or total is None:
            why = {"not-parsed": "it is exFAT, which the test does not read", "no-fat": "no FAT filesystem was found in it",
                   "fat-unreadable": "its FAT could not be read whole"}.get(state, "it could not be read")
            return f"Stock MX5 drive: not measured ({why})"
        whole = size // 1048576 if size else total // 1024      # the drive as the MX5 shows it: the image file's size
        return f"Stock MX5 drive: {used // 1024} MB used of {whole} MB"

    # Why the MX5 would not use a Flex drive inside its own drive, in plain words. The codes are
    # the map builder's (hrpatch/assets/az01-hybrid-inside.sh); a test holds the two lists equal.
    INSIDE_REASONS = {
        "no-stock-image": "this MX5 has no drive of the original firmware",
        "unreadable": "the MX5's own drive could not be read",
        "no-fat32": "the MX5's own drive is not the FAT32 drive the original firmware makes",
        "fat-unreadable": "the MX5's own drive could not be read whole",
        "dirty-boot": "the MX5's own drive was not ejected before unplugging",
        "dirty-fat": "the MX5's own drive was not ejected before unplugging",
        "fat-error": "the MX5's own drive is marked as having had a read or write error",
        "fats-differ": "the two copies of the MX5's own drive's file table differ",
        "walk": "a folder of the MX5's own drive could not be followed",
        "no-folder": "there is no FLEX folder",
        "no-file": "there is no Flex drive file in the FLEX folder",
        "ambiguous": "there is more than one FLEX folder or Flex drive file",
        "size": "the Flex drive file is too small or not a whole number of MB",
        "chain-broken": "the Flex drive file is incomplete",
        "chain-size": "the Flex drive file's pieces do not add up to its size",
        "shared": "a piece of the Flex drive file also belongs to another file",
        "range": "a piece of the Flex drive file lies outside the space for files",
        "differs": "reading the map gave different contents than reading the file",
        "busy": "the devices the map needs were in use",
        "dm": "the MX5's system could not build the map",
        "format": "the Flex drive could not be formatted",
    }

    def dualboot_lines(self):
        """The read-only dual boot questions of the hardware test, in plain words: could this
        kernel hand over to another system (kexec: looked at, never tried), which footswitches the
        controller says were held at power-on, and the room in the system slot. [] for a report
        without those lines. Nothing is built on these answers yet."""
        r = self.results
        if "dualboot_kexec" not in r and "dualboot_fs_asked" not in r:
            return []
        lines = []
        def num(key):
            try:
                v = float(r.get(key) or "")
                return v if 0 <= v < 10 ** 9 else None
            except ValueError:
                return None
        if "dualboot_kexec" in r:
            tool = (r.get("dualboot_kexec_tool") or "none") != "none"
            if r["dualboot_kexec"] != "yes":
                words = "the kernel cannot hand over to another system (it has no kexec)"
            elif r.get("dualboot_cpu1_can_go_offline") == "no":
                words = "the kernel cannot hand over to another system (kexec is there, but its processor cores cannot be taken offline)"
            elif not tool:
                words = "the kernel can hand over to another system, but the kexec tool is missing from the system (looked at only, not tried)"
            else:
                words = "the kernel can hand over to another system (kexec and its tool are there; looked at only, not tried)"
            if r.get("dualboot_kexec_loaded") not in (None, "", "0", "absent"):
                words += ". UNEXPECTED: a kernel is already loaded for a hand-over"
            lines.append("Dual boot check: " + words)
        if "dualboot_fs_asked" in r:
            why = r.get("dualboot_fs_why") or ""
            value = r.get("dualboot_fs_value") or ""
            if why == "ok" and re.fullmatch(r"[0-9a-f]{2}", value):
                held = [x for x in (r.get("dualboot_fs_held") or "").split("+") if x and x != "none"]
                names = {"1": "1", "2": "2", "3": "3", "encoder": "the encoder", "toe": "the pedal's toe switch"}
                held = [names.get(x, x) for x in held]
                said = "nothing held" if not held else (held[0] if len(held) == 1 else ", ".join(held[:-1]) + " and " + held[-1]) + " held"
                ms, sent = num("dualboot_fs_reply_ms"), num("dualboot_fs_sent_up_s")
                took = f"in {ms / 1000:.2f} s" if ms is not None else "(time unknown)"
                when = f", asked {sent:.1f} s after the system started" if sent is not None else ""
                lines.append(f"Dual boot check: the footswitch question was answered {took}{when}: {said} ({value.upper()})")
            elif why == "no-reply":
                n = num("dualboot_fs_no_reply_s")
                lines.append("Dual boot check: the footswitch question got no reply" + (f" within {n:.0f} s" if n is not None else ""))
            elif why == "open-failed":
                lines.append("Dual boot check: the footswitch question was not asked (the controller's MIDI device could not be opened)")
            else:
                n = num("dualboot_fs_waited_s")
                lines.append("Dual boot check: the footswitch question was not asked (the controller did not appear"
                             + (f" within {n:.0f} s)" if n is not None else ")"))
        slot, free = num("rootfs_slot_kb"), num("rootfs_free_kb")
        if slot and free is not None:
            lines.append(f"Dual boot check: the system slot is {slot / 1024:.0f} MB; the test system's filesystem has {free / 1024:.0f} MB free")
        return lines

    def inside_lines(self):
        """The "Inside the MX5 drive" state as the hardware test saw it, read-only: is the Flex
        drive file there, would the map be built (and if not, why), how long the look took, and
        which place Flex Prime used at its last start. [] for a report without those lines."""
        r = self.results
        if "inside_map" not in r and "inside_flex_img" not in r:
            return []
        def num(key):
            v = r.get(key) or ""
            return int(v) if v.isdigit() and len(v) < 10 else None
        if r.get("inside_map") == "not-run":
            return ["Flex drive inside the MX5's drive: not checked (the check could not run)"]
        if r.get("inside_flex_img") != "yes":
            why = r.get("inside_reason") or ""
            none = why in ("no-folder", "no-file", "")
            lines = ["Flex drive inside the MX5's drive: none" if none else
                     "Flex drive inside the MX5's drive: could not look (" + self.INSIDE_REASONS.get(why, "unknown reason") + ")"]
        elif r.get("inside_map") == "yes":
            ms, pieces, mib = num("inside_scan_ms"), num("inside_pieces"), num("inside_mib")
            words = f"Flex drive inside the MX5's drive: {mib if mib is not None else '?'} MB, usable"
            if pieces is not None:
                words += f", in {pieces} piece{'s' if pieces != 1 else ''}"
            if ms is not None:
                words += f"; reading its map took {ms / 1000:.1f} s"
            lines = [words]
            cache, cms = r.get("inside_cache"), num("inside_cache_ms")
            if cache == "valid" and cms is not None:
                lines.append(f"Its saved map is current: the next Flex Prime start checks it in about {cms / 1000:.1f} s instead of reading everything")
            elif cache == "stale":
                lines.append("Its saved map is out of date (the MX5's drive changed since): the next Flex Prime start reads everything once more")
            elif cache == "WRONG":
                lines.append("PROBLEM: the saved map differs from a fresh read of an unchanged drive. Please share this report.")
        else:
            why = r.get("inside_reason") or ""
            lines = ["Flex drive inside the MX5's drive: there, but Flex Prime would NOT use it: "
                     + self.INSIDE_REASONS.get(why, "unknown reason") + f" ({why or 'no reason given'})"]
        last = r.get("inside_last_mode") or ""
        if last in ("inside", "alongside"):
            words = "Flex Prime's last start used its drive " + ("Inside" if last == "inside" else "Alongside")
            lr = r.get("inside_last_reason") or ""
            if last == "alongside" and lr and lr not in ("no-folder", "no-file", "none", "ok"):
                words += " (" + self.INSIDE_REASONS.get(lr, lr) + ")"
            ms, scan = num("inside_last_total_ms"), num("inside_last_scan_ms")
            if last == "inside" and ms is not None:
                words += f"; building the map took {ms / 1000:.1f} s"
            if scan:
                words += ("; " if last != "inside" or ms is None else ", of which ") + f"reading the drive's file table {scan / 1000:.1f} s"
                if r.get("inside_last_cache") == "hit":
                    words += " (from the saved map)"
            lines.append(words)
        return lines

    def stock_reserved_words(self):
        """Is the original firmware's drive file fully allocated on the internal storage? In plain
        words, or None when the report cannot tell. From the probe's own line, else from the
        file's size and what is really on disk (reports from before that line)."""
        r = self.results
        def num(key):
            v = r.get(key) or ""
            return int(v) if v.isdigit() and len(v) < 14 else None
        kb, size = num("stock_usb_img_kb"), num("stock_usb_img_bytes")
        state = r.get("stock_usb_img_reserved")
        if state not in ("full", "partial"):
            if r.get("stock_usb_img") != "yes" or kb is None or not size:
                return None
            state = "full" if kb + 4096 >= size // 1024 else "partial"
        if state == "full":
            return "The MX5 drive's space is fully reserved"
        part = f" ({kb // 1024} of {size // 1048576} MB)" if kb is not None and size else ""
        return f"The MX5 drive's space is only partly reserved{part}: Inside uses real free space on the MX5"

    def space_words(self):
        """One plain line: is there room for Flex Prime's first start? None when unknown."""
        verdict, free, usb = self.space()
        if verdict == "ok":
            if usb < USB_CAP_MIB:
                return (f"Space for Flex Prime: OK (USB drive {usb} MB, smaller than the usual {USB_CAP_MIB} MB: "
                        f"only {free} MB free on the internal storage)")
            return f"Space for Flex Prime: OK (USB drive {usb} MB)"
        if verdict == "reuse":
            if 0 < usb < USB_CAP_MIB:
                return (f"Space for Flex Prime: OK (its USB drive is already there, {usb} MB: made smaller than the usual "
                        f"{USB_CAP_MIB} MB because the internal storage had little free space)")
            return "Space for Flex Prime: OK (its USB drive is already there" + (f", {usb} MB)" if usb else ")")
        if verdict == "blocked":
            return f"Too little free space: {free} MB (needs {FIRST_BOOT_FREE_MIB} MB)"
        return None

    def data_low(self):
        """True when free space is below what Flex Prime's first start needs (the guard's sum)."""
        return self.space()[0] == "blocked"

    def data_warning(self):
        if not self.data_low():
            return []
        lines = [f"Flex Prime needs {FIRST_BOOT_FREE_MIB} MB free on the MX5's internal storage at its first start: {USB_MIN_MIB} MB for the",
                 f"smallest USB drive it can make, plus {FIRST_BOOT_FREE_MIB - USB_MIN_MIB} MB for its own files. With less, its app is not",
                 "started: the MX5 shows \"not enough free internal storage\" instead and goes no further."]
        r = self.results
        kb = r.get("stock_usb_img_kb") or ""
        if r.get("stock_usb_img") == "yes" and kb.isdigit() and self.data_total_kb:
            lines += [f"On this MX5 the original firmware's own USB drive file takes {_size_words(int(kb))} of the {_size_words(self.data_total_kb)}.",
                      "MX5-flex never changes that file, because the original firmware needs it."]
        lines.append("Please save the report and share it before you install Flex Prime.")
        return lines

    def board_lines(self):
        lines = [f"board_name: {self.board_words()}", f"board: {self.pcb_words()}"]
        if "env_keys" in self.results:                      # a probe that reports the names
            lines.append(self.env_keys_words())
        return lines

    def raw_lines(self):
        """Raw device-tree info for the saved report. It does not identify the board."""
        if self.hs200 is None:
            return []
        return [f"raw info: mmc-hs200-1_8v {'present' if self.hs200 else 'absent'} on {EMMC_DT_NODE} "
                "(in the base device tree of every MX5; it does not identify the board)"]


def _size_words(kb):
    """KiB as people read it: "480 MB", "3.1 GB" (1 GB = 1024 MB)."""
    mb = kb / 1024.0
    return f"{mb / 1024.0:.1f} GB" if mb >= 1000 else f"{mb:.0f} MB"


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


def report_bytes(data):
    """The report's text out of whatever a read gave us: REPORT.TXT's bytes (the mounted volume),
    the whole disk or its partition (a raw read: the FAT volume is unpacked here), or the bare
    text of an older probe. Raises ReportUnreadable if it is none of these."""
    data = data or b""
    if data.startswith(REPORT_MAGIC):
        return fatimg.report_text(data)
    try:
        text = fatimg.report_text(fatimg.read_report(data))
    except fatimg.NotTheReportDisk as e:
        raise ReportUnreadable(f"the disk that appeared wasn't the diagnostic report ({e})")
    if not text.startswith(REPORT_MAGIC):
        raise ReportUnreadable("the disk that appeared wasn't the diagnostic report")
    return text


def read_and_parse(disks, disk_id, *, elevate=None, wait=0.0, now=time.time, sleep=time.sleep):
    """Read the report disk and parse it. First WITHOUT elevation (the mounted volume), giving
    the computer `wait` seconds to mount it; only if that gives nothing, ONE elevated raw read,
    announced by `elevate()` first. Raises ReportUnreadable if the bytes aren't the probe report."""
    end = now() + wait
    data = disks.read_report(disk_id)
    while not data and now() < end:
        sleep(1.0)
        data = disks.read_report(disk_id)
    if not data and hasattr(disks, "read_report_elevated"):
        if elevate:
            elevate()
        data = disks.read_report_elevated(disk_id)
    return Report(report_bytes(data))


# --------------------------------------------------------------------------- flow
# What the user must know BEFORE the write (JP's wording). Shown in the intro's place of honour and
# again right above the TEST prompt, in the app and in a terminal; the README, desktop/README and
# docs/INSTALL.md carry the same sentences.
TEST_WORD = "TEST"
HARDWARE_TEST_NOTICE = (
    "Install Hardware Test: this temporarily replaces your MX5's firmware",
    "with a test system. For about 10 minutes your MX5 can't be used as a pedal and",
    "stays on its loading screen; that's expected. When the test finishes, you",
    "choose: go back to the original firmware (about a minute), or install Flex",
    "Prime if every part passed. Your rigs, presets and settings are not changed.",
)

# ---- the dual boot trial (stage 1a): `diagnose --dual-boot-trial`, in the app "Install the
# hardware test with the dual boot trial". The same test system plus the trial (hrpatch/dualboot.py).
TRIAL_FLAG = "--dual-boot-trial"
TRIAL_INTRO = (
    "WITH THE DUAL BOOT TRIAL. This is the same hardware test, with one addition:",
    "when you turn the MX5 on while holding footswitches 1 and 3, the test system",
    "hands over to HeadRush's own MX5 2.7 firmware without installing it. The MX5's",
    "start-up program is not touched, and holding 1 and 2 at power-on still gives",
    "the update screen. It is a trial: it may simply not work on your MX5.",
)
TRIAL_STEPS = (
    "The dual boot trial, step by step:",
    "  The first start after the install does NOT count: you held 1 and 2 for it, and the",
    "  MX5 remembers that. That start was the normal test you just saw.",
    "  1. Unplug USB. Turn the MX5 off.",
    "  2. Hold footswitches 1 and 3 and turn it on. Keep holding for 5 seconds, then let go.",
    "  3. Within about half a minute the screen says DUAL BOOT TRIAL. Then it may go dark or",
    "     keep that text for a minute or two while the 2.7 firmware is unpacked.",
    "  4. If it works, the MX5 2.7 firmware starts as you know it, with your 2.7 rigs.",
    "  5. If nothing has changed 3 minutes after DUAL BOOT TRIAL appeared, it hung: turn the",
    "     MX5 off and on (no footswitches). The hardware test starts as usual.",
    "  If the screen never says DUAL BOOT TRIAL, the hand-over was refused and the normal",
    "  test is running; the next report says why.",
    "To get back from the 2.7 firmware: turn the MX5 off and on. It starts the test system",
    "again. Nothing was installed by the trial.",
    "To read how it went: install the hardware test again. Its report shows the last hand-over.",
    "While in the 2.7 firmware, do not use its factory reset and do not update from its menu.",
)
LATER_WORD = "Leave the test system on for the trial"


def _say_trial_steps(ui):
    ui.say("")
    for line in TRIAL_STEPS:
        ui.say("  " + line)


DIAGNOSE_INTRO = "\n".join(HARDWARE_TEST_NOTICE) + """

The test tells you whether Flex Prime will see your MX5's screen, graphics,
sound and controls, and which main board it has. It reads one small report
from the MX5 over USB.

Nothing on your MX5 changes until you type TEST."""

APP_DIAGNOSE_INTRO = "\n".join(HARDWARE_TEST_NOTICE) + """

The test tells you in plain words whether Flex Prime will see your MX5's
screen, graphics, sound and controls, and if not, why. It reads one small
report from the MX5 over USB.

You'll need:
  - your MX5, its power supply and a USB cable
  - "Flex Prime 5.2 Firmware Updater" (Mac or Windows). HeadRush's page
    calls it "5.2"; the file says 5.2.0
  - "MX5 2.7 Firmware Updater" (Mac or Windows)
Download both from headrushfx.com/downloads.

Only the MX5's system is written, exactly as in an install; its start-up
program is never touched.
Nothing on your MX5 changes until you type TEST."""


def _popup_line(ui):
    from . import hostos
    if hostos.IS_WINDOWS:
        return "  If Windows shows a \"You need to format the disk\" message, click Cancel."
    if sys.platform == "darwin":
        return ui.t("  Your Mac may pop up a few \"disk not readable\" messages. Click Ignore each time.",
                    "  If your Mac shows a \"disk not readable\" message, click Ignore.")
    return ""


def run(args):
    from . import app as A
    ui, logger = A._start("diagnose", args)
    state = {"on_check_image": False}
    trial = TRIAL_FLAG in args
    mode = "trial" if trial else "diag"
    try:
        A._intro(ui, "Install Hardware Test",
                 ui.t(DIAGNOSE_INTRO, APP_DIAGNOSE_INTRO))
        if trial:
            for line in TRIAL_INTRO:
                ui.say("  " + line)
            ui.say("")
        if _popup_line(ui):
            ui.say(_popup_line(ui))
            ui.say("")

        ui.say(ui.bold("1 of 3 - Your HeadRush updaters"))
        A._ensure_tools(ui)
        flex, mx5 = A._get_both_installers(ui)

        ui.say("")
        ui.say(ui.bold("2 of 3 - Building the test system"))
        ui.say("  This takes a few minutes. You don't need to do anything.")
        bdir = A._build_dir(args)
        A._check_free_space(ui, bdir)
        if trial:
            from . import stage1 as S1, dualboot as DB
            if A._flex_version_hint(ui, flex) != S1.DEFAULT_FLEX_VERSION:
                ui.say("  " + ui.red(f"The dual boot trial is only made for Flex Prime {S1.DEFAULT_FLEX_VERSION}."))
                ui.say("  Nothing was built and nothing on your MX5 changed.")
                return 1
            try:
                diag_img, ref_sha, exp_size = A._build_or_reuse(ui, flex, mx5, bdir, mode)
            except DB.TrialNotPossible as e:
                ui.say("  " + ui.red(str(e)))
                ui.say("  Nothing on your MX5 changed.")
                return 1
        else:
            diag_img, ref_sha, exp_size = A._build_or_reuse(ui, flex, mx5, bdir, mode)

        ui.say("")
        ui.say(ui.bold("3 of 3 - Install the hardware test"))
        ui.say("  1. Unplug USB and turn the MX5 off.")
        ui.say("  2. Hold footswitches 1 and 2 while you turn it back on, until you")
        ui.say("     see the update screen.")
        ui.say("  3. Plug USB into " + ui.t("this computer", A._usb_port_words()) + ".")
        A._wait_for_mx5(ui)
        A._warn_slow_usb(ui, "installing the hardware test")
        A._load_unlock(ui, mx5)
        ui.say("")
        for line in HARDWARE_TEST_NOTICE:
            ui.say("  " + line)
        ui.say("")
        ui.say("  " + ui.bold("Don't unplug or turn off the MX5 until this says it's finished."))
        if not ui.ask_exact(f"  Type {ui.bold(TEST_WORD)} to install the hardware test: ", TEST_WORD):
            ui.say(f"\n  That wasn't {TEST_WORD}, so nothing was changed. " +
                   ui.t("Run this again", "Choose Install Hardware Test again") + " when you're ready.")
            return 1

        disks = _default_disks(gui=ui.in_app)
        before = {c.get("id") for c in disks.candidates()}
        try:
            A._flash_with_timer(ui, diag_img, ref_sha, exp_size, logger, flow="diagnose")
        except A.AppError as e:
            state["on_check_image"] = bool(e.device_written)
            raise
        state["on_check_image"] = True
        ui._flashing_started = False          # the write is over: Stop and Quit work again

        ui.say("")
        ui.say("  The MX5 is running the hardware test and will stay on its loading screen.")
        ui.say("  The report can take up to five minutes. Keep it plugged in.")
        if _popup_line(ui):
            ui.say(_popup_line(ui))
        report, seen = None, False
        try:
            report = _collect_report(ui, logger, disks, before)
            _show_report(ui, report)
            from . import inside
            inside.write_hint(bdir, report)         # the install's storage step shows this number
        except NoReport as e:
            _say_no_report(ui, logger, e)
            seen = e.seen
        except ReportUnreadable as e:
            _say_unreadable(ui, logger, e)
        if trial:
            _say_trial_steps(ui)
        return _offer_next(ui, logger, args, flex, mx5, report=report, checked=True, seen=seen, trial=trial)
    except (A.AppAbort, KeyboardInterrupt):
        if state["on_check_image"]:
            return _on_abort_after_flash(ui)
        return A._on_abort(ui, "diagnose")
    except A.AppError as e:
        rc = A._on_error(ui, logger, e)
        if state["on_check_image"]:
            _say_still_on_check(ui)
        return rc
    except Exception as e:  # noqa: BLE001
        if not state["on_check_image"] or getattr(ui, "_flashing_started", False):
            return A._on_unexpected(ui, logger, e, flow="diagnose")
        # after the test system was written and outside any write: say what is true
        import traceback
        logger.write("".join(traceback.format_exception(type(e), e, e.__traceback__)))
        ui.say("")
        ui.say("  " + ui.red("Sorry — something went wrong and I stopped."))
        _say_still_on_check(ui)
        ui.say(f"  Details were saved to: {getattr(ui, '_logpath', logger.path)}")
        if ui.debug:
            raise e
        return 1
    finally:
        A._finish(logger, args)


def _say_still_on_check(ui):
    ui.say("")
    ui.say("  " + ui.bold("Your MX5 is still on the temporary test system."))
    ui.say("  It can't be used as a pedal until you leave it. " +
           ui.t("Run ./mx5-flex restore to go back to the original firmware,",
                "Choose Revert to go back to the original firmware,"))
    ui.say("  " + ui.t("or ./mx5-flex to install Flex Prime.", "or Upgrade to install Flex Prime."))


def _on_abort_after_flash(ui):
    ui.say("\n  Stopped.")
    _say_still_on_check(ui)
    return 1


def _collect_report(ui, logger, disks, before):
    from .app import _mmss
    start = time.time()
    deadline = start + POLL_DEADLINE_S
    events = []

    def status():
        ui.status(f"  Waiting for the report ... {_mmss(time.time() - start)}")
    try:
        disk_id = poll_for_report(disks, before, deadline=deadline, status=status, events=events)
    finally:
        ui._clear_status()
        ui.status("")
        _log_wait(logger, time.time() - start, events)

    def why():
        ui.say("  This computer didn't open the report disk by itself, so reading the report")
        ui.say(f"  needs administrator rights, once, for this one read. Nothing is written ({disks.elevation_words}).")
    ui.say("  Reading the report ...")
    try:
        report = read_and_parse(disks, disk_id, elevate=why, wait=MOUNT_WAIT_S)
    finally:
        for note in getattr(disks, "notes", None) or []:        # what the system said about the report disk
            logger.write(note)
    logger.write(REPORT_LOG_BEGIN + "\n" + report.text.rstrip("\n") + "\n" + REPORT_LOG_END)
    ui.say("  " + ui.green("Reading the report ... done"))
    return report


# The run's log holds the MX5's report between these two lines. The file "Save report to share"
# writes has the report as a section of its own, so there the copy inside the log is left out.
REPORT_LOG_BEGIN, REPORT_LOG_END = "=== diagnostic report ===", "=== end of diagnostic report ==="


def _log_without_report(log_text):
    a, b = re.escape(REPORT_LOG_BEGIN), re.escape(REPORT_LOG_END)
    return re.sub(rf"(?ms)^{a}[ \t]*\n.*?^{b}[ \t]*$", "(the MX5's report: see the section above)", log_text)


def _log_wait(logger, waited, events):
    logger.write(f"report wait: {waited:.0f} s of at most {POLL_DEADLINE_S:.0f} s; "
                 f"{len(events)} disk change(s) since the flash (VID:PID only, no names or serials):")
    for t, what, desc in events:
        logger.write(f"  +{t:.0f} s  {what}: {desc}")
    if not events:
        logger.write("  (no disk appeared or disappeared)")


def _say_no_report(ui, logger, e: NoReport):
    ui.say("")
    ui.say("  " + ui.red("No report came back.") + f" I waited {int(e.waited // 60)} minutes.")
    for line in (SEEN_NOT_RECOGNISED_LINES if e.seen else NO_REPORT_LINES):
        ui.say("  " + line)
    if e.seen:
        logger.write("no report: a disk that looks like the report disk appeared but was not taken (see the disk changes above)")
        ui.say("  Then use " + ui.t("\"save\"", "Save report to share") + " below.")
        ui.say("")
        ui.say("  After that, put the original firmware back. Your MX5 is not damaged:")
        ui.say("  update mode (footswitches 1 and 2) still works.")
        return
    ui.say("  That is a result too, and it is worth sharing: use " +
           ui.t("\"save\"", "Save report to share") + " below.")
    ui.say("")
    ui.say("  The next step is to put the original firmware back. Your MX5 is not damaged:")
    ui.say("  update mode (footswitches 1 and 2) still works.")


def _say_unreadable(ui, logger, e: ReportUnreadable):
    ui.say("")
    ui.say("  A report disk appeared, but I couldn't read the report from it.")
    ui.say(f"  ({e})")
    logger.write(f"report unreadable: {e}")
    ui.say("  Your MX5 is on the temporary test system and is safe.")


def _show_report(ui, report):
    # The probe's disk holds a placeholder until the real results overwrite it. If we read the
    # placeholder (the probe never finished), the four checks would ALL read "not found", which is
    # misleading. Say the test didn't finish instead (item 6).
    if report.timed_out or not report.collected or report.state == "garbage":
        ui.say("")
        ui.say("  The test didn't finish in time, so I can't tell you the results yet.")
        ui.say("  Your MX5 is safe. " + ui.t("You can run the test again, or just install and try it.",
                                             "You can run the test again."))
        return

    def mark(ok):
        return ui.green("OK") if ok else ui.red("not found")
    ui.say("\n  Results:")
    ui.say(f"    Screen    {mark(report.screen)}")
    ui.say(f"    Graphics  {mark(report.graphics)}")
    ui.say(f"    Sound     {mark(report.sound)}")
    ui.say(f"    Controls  {mark(report.controls)}")
    if report.results:
        for line in report.board_lines():
            ui.say(f"    {line}")
        if report.emmc_timing and report.emmc_timing != "unknown":
            ui.say(f"    internal storage running as: {report.emmc_timing}")
        if report.data_words():
            ui.say(f"    {report.data_words()}")
        if report.space_words():
            ui.say("    " + (ui.red(report.space_words()) if report.data_low() else report.space_words()))
        if report.stock_drive_words():
            ui.say(f"    {report.stock_drive_words()}")
        if report.stock_reserved_words():
            ui.say(f"    {report.stock_reserved_words()}")
        for line in report.trial_words():
            ui.say(f"    {line}")
        for line in report.inside_lines():
            ui.say(f"    {line}")
        for line in report.dualboot_lines():
            ui.say(f"    {line}")
        if report.prev_words():
            ui.say(f"    {report.prev_words()}")
        if report.failed_units not in (None, "0", "unknown"):
            ui.say(f"    {report.failed_units} system service(s) didn't start (details are in the report)")
    ui.say("")
    for line in report.data_warning():
        ui.say("  " + line)
    if report.data_warning():
        ui.say("")
    if report.all_ok():
        ui.say("  Everything the MX5 needs for Flex Prime is there." + ("" if report.data_low() else " You're good to install."))
    else:
        missing = [label.lower() for key, label in PARTS if not getattr(report, key)]
        ui.say(f"  Flex Prime did not find this MX5's {_and(missing)}, so it would not work properly on it.")
        ui.say("  Please save the report and share it, then go back to the original firmware.")


def _and(words):
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


INSTALL_WORD, RESTORE_WORD, SAVE_WORD = "Install Flex Prime", "Go back to the original firmware", "Save report to share"


def _offer_next(ui, logger, args, flex, mx5, report=None, checked=False, seen=False, trial=False):
    """The end of the flow, always: install Flex Prime (only when every part passed), go back to
    the original firmware (always), or save the report to share. It never ends with the MX5 on
    the test system without saying how to leave it."""
    from . import app as A
    # A check that ran and did not pass everything (or gave no report) never offers the install.
    can_install = (report is not None and report.state == "pass") if checked else True
    saved = False
    while True:
        ui.say("")
        if ui.in_app:
            accept = ([INSTALL_WORD] if can_install else []) + [RESTORE_WORD] + ([] if saved else [SAVE_WORD])
            if trial:                       # only with the dual boot trial: the app has no "quit"
                accept = [LATER_WORD] + accept
            choice = ui.ask_word("  What next? ", accept)
            choice = {INSTALL_WORD: "install", RESTORE_WORD: "restore", SAVE_WORD: "save", LATER_WORD: "quit"}[choice]
        else:
            accept = (["install"] if can_install else []) + ["restore"] + ([] if saved else ["save"]) + ["quit"]
            choice = ui.ask_word(f"  What next? [{'/'.join(accept)}] ", accept)
        if choice != "save":
            break
        save_report(ui, logger, args, report, seen=seen)
        saved = True
    if choice == "quit":
        ui.say("\n  Done. Your MX5 is on the temporary test system and can't be used as a pedal. " + ui.t("Run", "Choose"))
        ui.say("  " + ui.t("./mx5-flex (to install Flex Prime) or ./mx5-flex restore (to go back to stock).",
                           "Upgrade (to install Flex Prime) or Revert (to go back to the original firmware)."))
        return 0
    bdir = A._build_dir(args)
    # BUILD (install) or extract (restore) the image BEFORE asking the user to enter update mode, so
    # they don't sit in update mode through a multi-minute build (item 6).
    if choice == "install":
        ui.say("\n  Installing from here skips the storage step: Flex Prime's drive will be Alongside,")
        ui.say("  or Inside if you already made a Flex drive there. To choose (and to back up")
        ui.say("  first), go back to the original firmware and " + ui.t("run ./mx5-flex", "choose Upgrade") + " instead.")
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
    A._warn_slow_usb(ui, "this")
    A._load_unlock(ui, mx5)
    ui.say("")
    ui.say("  " + ui.bold("Don't unplug or turn off the MX5 until this says it's finished."))
    if not ui.ask_exact(f"  Type {ui.bold('FLASH')} to {verb}: ", "FLASH"):
        ui.say(f"\n  That wasn't FLASH, so nothing was {verb}d.")
        if checked:
            _say_still_on_check(ui)
        return 1
    try:
        A._flash_with_timer(ui, img, ref_sha, exp_size, logger, flow=flow)
    except A.AppError as e:
        if checked and not e.device_written:
            A._on_error(ui, logger, e)
            _say_still_on_check(ui)
            return 1
        raise
    ui.say("")
    ui.say(ui.bold("Finished!") + f" Your MX5 is {done}.")
    if verb == "install":
        ui.say("  If it asks about loading your last saved state, either answer is fine.")
        ui.say(ui.t("  To add NAM files, songs and more, see 'Adding your own sounds' in the README.",
                    "  To add NAM files, songs and more, see " + ui.link("Adding your own sounds") +
                    " on the MX5-flex page on GitHub."))
        ui.say(ui.t("  To go back to the original firmware: ./mx5-flex restore",
                    "  To go back to the original firmware, choose Revert."))
    else:
        ui.say("  Your rigs and presets should be just as you left them.")
    return 0


# --------------------------------------------------------------------------- save report to share
def _report_dir(args):
    """Where "Save report to share" writes: --report-dir <folder>, else the Desktop, else home."""
    if "--report-dir" in args:
        i = args.index("--report-dir")
        if i + 1 < len(args) and os.path.isdir(args[i + 1]):
            return args[i + 1]
    home = os.path.expanduser("~")
    desktop = os.path.join(home, "Desktop")
    return desktop if os.path.isdir(desktop) else home


def shareable_text(logger, report, log_text, seen=False):
    """The file "Save report to share" writes: a summary, the report and the log, ALL through the
    sanitizer (the log already was when it was written; it costs nothing to do it again)."""
    out = ["MX5-flex hardware test report", "=============================", ""]
    if report is None:
        if seen:
            out += ["Result: the report disk was SEEN BUT NOT RECOGNISED by this program.", *SEEN_NOT_RECOGNISED_LINES, ""]
        else:
            out += ["Result: NO REPORT came back from the MX5.", *NO_REPORT_LINES, ""]
    else:
        out.append(f"Result: {report.state}")
        if report.state in ("pass", "partial"):
            for key, label in PARTS:
                out.append(f"  {label:<9} {'OK' if getattr(report, key) else 'not found'}")
            out += [f"  {line}" for line in report.board_lines() + ([report.data_words()] if report.data_words() else [])
                    + ([report.space_words()] if report.space_words() else [])
                    + ([report.stock_drive_words()] if report.stock_drive_words() else [])
                    + ([report.prev_words()] if report.prev_words() else []) + report.raw_lines()]
            out += report.data_warning()
            if report.emmc_timing:
                out.append(f"  internal storage running as: {report.emmc_timing}")
        out.append("")
        out += ["=== the MX5's report ===", report.text.rstrip(), ""]
        log_text = _log_without_report(log_text)
    out += ["=== the log of this run ===", log_text.rstrip(), ""]
    return logger.scrub("\n".join(out))


def save_report(ui, logger, args, report, seen=False):
    """Write the sanitized report plus the log of this run to one file, and say where it is."""
    try:
        logger._fh.flush()
    except Exception:
        pass
    try:
        log_text = open(logger.path, encoding="utf-8", errors="replace").read()
    except OSError:
        log_text = "(the log could not be read)"
    text = shareable_text(logger, report, log_text, seen=seen)
    path = os.path.join(_report_dir(args), f"MX5-flex hardware test report {time.strftime('%Y-%m-%d %H%M%S')}.txt")
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    except OSError as e:
        ui.say(f"  I couldn't save the report ({e.strerror or e}). The log is here instead:")
        ui.say(f"  {getattr(ui, '_logpath', logger.path)}")
        return None
    ui.say("  " + ui.green("Report saved.") + " It holds the MX5's report and the log of this run,")
    ui.say("  with your user name and any serial numbers removed. It is here:")
    ui.say(f"  {path}")
    ui.say("  Attach that file when you ask for help" + ui.t(".", " (GitHub issue or Reddit post)."))
    ui.saved_file(path, "report")
    return path
