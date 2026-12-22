"""
The ONE sanitizer for everything a person might share: the log file, every line on the screen (it
can be copied), the fastboot transcript, the USB details, libusb's own debug output, error
messages, and the report of the MX5 check.

Logs are meant to be attached to public GitHub issues and forum posts, so before any text is
written or shown it loses:

  * the user's home folder. It becomes `~` (macOS / Linux) or `%USERPROFILE%` (Windows), whatever
    the slashes (`/`, `\\`, doubled as in a Python repr or JSON), with or without the `\\\\?\\`
    prefix, in any letter case on Windows and macOS, and in its 8.3 short form (`JOHNSM~1`) on
    Windows. A home folder of ANOTHER account in the standard place (`C:\\Users\\<name>`,
    `/Users/<name>`, `/home/<name>`) is replaced the same way, so a log never names a person.
  * the device-instance part of a Windows device ID: everything after the last separator in
    `USB\\VID_xxxx&PID_xxxx[&MI_xx]\\<instance>` becomes `<id>`. For a USB device that part is its
    serial number. VID and PID stay: they say what KIND of device it is, not whose.
    The `#` form Windows uses in device paths (`\\\\?\\USB#VID_..#<instance>#{class}`) is covered too.
  * the same on macOS (IORegistry paths, "USB Serial Number" and "Serial Number" fields) and on
    Linux (`/dev/.../by-id/` names, `iSerial`, `SerialNumber:`, `ID_SERIAL=`, `Uniq=`), and any
    `serial...=value` / `serial...: value` pair (which includes `androidboot.serialno=` in a
    kernel command line).

The MX5's own serial (`<serial>`) and the unlock code (`<unlock>`) are masked by app.Logger exactly
as before; this module runs after them and leaves `<...>` values alone.

Nothing here decides anything: text goes in, safer text comes out, and a line with nothing
personal in it comes out unchanged. It never raises.
"""
from __future__ import annotations
import os, re, sys

HOME_WINDOWS = "%USERPROFILE%"
HOME_POSIX = "~"
ID = "<id>"

_SEP = r"(?:\\|/)+"                                   # any run of slashes: / \ \\ (repr, JSON) ...
_LONG_PREFIX = r"(?:(?:\\|/){2,4}\?(?:\\|/){1,2})?"   # \\?\  (also doubled: \\\\?\\)
# what may NOT come right after a home folder for it to be that folder: more of a name
_NOT_MORE_NAME = r"(?![\w\-]|\.[\w\-]|~\d)"
_NOT_IN_NAME = r"(?<![\w.\-])"

# Accounts that are not a person.
_SHARED_ACCOUNTS = {"public", "default", "default user", "all users", "shared", "defaultapppool"}

_WORD = r"[^\s\\/:*?\"<>|']+"
_ACCOUNT = rf"(?:{_WORD}(?: {_WORD}){{0,3}}(?=\\|/)|{_WORD})"
_GENERIC_WINDOWS_HOME = re.compile(
    rf"{_LONG_PREFIX}(?<![A-Za-z])[A-Za-z]:{_SEP}Users{_SEP}({_ACCOUNT}){_NOT_MORE_NAME}", re.I)
_GENERIC_POSIX_HOME = re.compile(rf"{_NOT_IN_NAME}/(?:Users|home)/({_ACCOUNT}){_NOT_MORE_NAME}")

# ---- Windows device IDs ------------------------------------------------------------------------
# USB\VID_046D&PID_08E5\<instance>   HID\VID_046D&PID_C52B&MI_00\<instance>
# USBSTOR\DISK&VEN_X&PROD_Y&REV_1\<instance>   USB\ROOT_HUB30\<instance>
# and the device-path form:  \\?\USB#VID_046D&PID_08E5#<instance>#{a5dcbf10-...}
_DEVICE_ID = re.compile(
    r"(?<![A-Za-z0-9])((?:USBSTOR|USB4|USB|HID|BTHENUM|BTHLE|SWD|SCSI)"
    r"(?:(?:\\|/)+|#)"
    r"(?:[^\\/#\s'\"]*(?:VID|VEN_|ROOT_HUB|DISK|CDROM|PID)[^\\/#\s'\"]*)"
    r"(?:(?:\\|/)+|#))"
    r"([^\\/#\s'\",;)\]}]+)", re.I)

# ---- macOS -------------------------------------------------------------------------------------
_IOREG_PATH = re.compile(r"\b(IOService|IOUSB|IODeviceTree|IOPower|IOACPIPlane):/[^\r\n\"']*")

# ---- Linux -------------------------------------------------------------------------------------
_BY_ID = re.compile(r"(/dev/(?:disk|serial|input|v4l|snd)/by-id/)[^\s\"']+")
_LSUSB_ISERIAL = re.compile(r"(\biSerial(?:Number)?\s+\d+[ \t]+)(\S[^\r\n]*)")

# ---- any "serial ... = value" pair -------------------------------------------------------------
# "USB Serial Number" = "C02ABC"   Serial Number: C02ABC   SerialNumber: 0123   ID_SERIAL_SHORT=x
# ATTRS{serial}=="x"   serial_num": "x"   androidboot.serialno=x   serial=x   Uniq=x
_SERIAL_PAIR = re.compile(
    r"(?<![A-Za-z])("
    r"(?:(?:usb|id|k?usb)[ _]?)?(?:serial|uniq)(?:[ _]?(?:number|num|no|short))?(?:string)?"
    r"[\"'}\]]*\s*(?:===?|=|:)\s*)"
    r"(?:\"([^\"\r\n]*)\"|'([^'\r\n]*)'|([^\s\"',;<>]+))", re.I)
_NOT_A_SERIAL = re.compile(r"^(?:tty\w*|8250\S*|16550\S*|\d{1,2}|none|null|n/a|\(null\)|unknown|yes|no|true|false|0x0+|0+)$", re.I)

_TRIGGER = re.compile(r"users|home|serial|uniq|vid|ven_|root_hub|usbstor|ioservice|iousb|iodevicetree|by-id|[\\/]", re.I)


def _components(path):
    return [c for c in re.split(r"[\\/]+", path.strip()) if c]


def _is_windows_path(path):
    return bool(re.match(r"^(?:[\\/]{2}\?[\\/])?[A-Za-z]:", path)) or ("\\" in path and not path.startswith("/"))


def _home_regex(home, ignore_case):
    """A pattern for one known home folder, in every way it can be written."""
    comps = _components(re.sub(r"^[\\/]{2}\?[\\/]", "", home))
    if not comps:
        return None
    body = _SEP.join(re.escape(c) for c in comps)
    if _is_windows_path(home):
        if len(comps) < 2:                       # a bare drive is not a home folder
            return None
        return re.compile(rf"{_LONG_PREFIX}(?<![A-Za-z]){body}{_NOT_MORE_NAME}", re.I), HOME_WINDOWS
    if len(comps) < 1 or home.strip() in ("/", ""):
        return None
    flags = re.I if ignore_case else 0
    return re.compile(rf"{_NOT_IN_NAME}{_SEP}{body}{_NOT_MORE_NAME}", flags), HOME_POSIX


def _windows_short_and_long(path):
    """The 8.3 short form and the long form of a path, on Windows; nothing elsewhere. Cheap: two
    calls into kernel32, no process started."""
    out = []
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        for fn in (k32.GetShortPathNameW, k32.GetLongPathNameW):
            buf = ctypes.create_unicode_buffer(1024)
            n = fn(path, buf, len(buf))
            if 0 < n < len(buf) and buf.value:
                out.append(buf.value)
    except Exception:
        pass
    return out


def detect_homes(environ=None, platform=None):
    """Every way this computer names the current user's home folder."""
    environ = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    found = []
    def add(p):
        p = (p or "").strip()
        if p and p not in found and len(_components(p)) >= 1 and p not in ("/", "\\"):
            found.append(p)
    try:
        add(os.path.expanduser("~") if environ is os.environ else "")
    except Exception:
        pass
    add(environ.get("HOME"))
    add(environ.get("USERPROFILE"))
    if environ.get("HOMEDRIVE") and environ.get("HOMEPATH"):
        add(environ["HOMEDRIVE"] + environ["HOMEPATH"])
    for p in list(found):
        if environ is os.environ:
            try:
                add(os.path.realpath(p))
            except Exception:
                pass
            if platform.startswith("win") or platform == "cygwin":
                for q in _windows_short_and_long(p):
                    add(q)
    # "~" itself, or a path that failed to expand, is not a folder to look for
    return [p for p in found if not p.startswith("~") and "%" not in p]


class Sanitizer:
    """Removes the home folder and device serials from text. `homes` is the list of home folders
    to look for (default: this computer's); the standard places are covered for any account."""

    def __init__(self, homes=None, *, ignore_case=None):
        if ignore_case is None:                  # macOS file names ignore case; so do Windows's
            ignore_case = sys.platform == "darwin"
        self._homes = []
        for h in (detect_homes() if homes is None else homes):
            self.add_home(h, ignore_case=ignore_case)

    def add_home(self, home, *, ignore_case=False):
        try:
            made = _home_regex(home, ignore_case)
        except re.error:
            made = None
        if made:
            self._homes.append(made)
            # longest first, so a home inside another (a short form, a symlinked copy) wins
            self._homes.sort(key=lambda m: -len(m[0].pattern))

    def __call__(self, text):
        try:
            return self._clean(text)
        except Exception:                        # never lose a log line to its own cleaning
            return str(text)

    def _clean(self, text):
        s = str(text)
        if not s or not _TRIGGER.search(s):
            return s
        # device IDs first: an instance ID must not be read as part of a path
        s = _DEVICE_ID.sub(lambda m: m.group(1) + ID, s)
        s = _IOREG_PATH.sub(lambda m: m.group(1) + ":/" + ID, s)
        s = _BY_ID.sub(lambda m: m.group(1) + ID, s)
        if "Mfr=" not in s:                      # "Mfr=1, Product=2, SerialNumber=3" are indexes
            s = _LSUSB_ISERIAL.sub(lambda m: m.group(1) + ID, s)
            s = _SERIAL_PAIR.sub(_mask_pair, s)
        else:
            s = "\n".join(l if "Mfr=" in l else _SERIAL_PAIR.sub(_mask_pair, _LSUSB_ISERIAL.sub(lambda m: m.group(1) + ID, l))
                          for l in s.split("\n"))
        for rx, word in self._homes:
            s = rx.sub(lambda m, w=word: w, s)
        s = _GENERIC_WINDOWS_HOME.sub(lambda m: m.group(0) if _shared(m.group(1)) else HOME_WINDOWS, s)
        s = _GENERIC_POSIX_HOME.sub(lambda m: m.group(0) if _shared(m.group(1)) else HOME_POSIX, s)
        return s


def _shared(account):
    return account.strip().lower() in _SHARED_ACCOUNTS


def _mask_pair(m):
    key, dq, sq, bare = m.group(1), m.group(2), m.group(3), m.group(4)
    value = dq if dq is not None else sq if sq is not None else bare
    if value is None or not value.strip() or value.startswith("<") or _NOT_A_SERIAL.match(value.strip()):
        return m.group(0)
    if dq is not None:
        return f'{key}"{ID}"'
    if sq is not None:
        return f"{key}'{ID}'"
    return key + ID


_default = None


def default():
    """The sanitizer for this computer (made once)."""
    global _default
    if _default is None:
        _default = Sanitizer()
    return _default


def reset_default():
    """Forget the cached sanitizer (tests change HOME / USERPROFILE)."""
    global _default
    _default = None


def sanitize(text):
    """`text` with the home folder and device serials removed. Never raises."""
    return default()(text)


def find_personal(text, homes=()):
    """What is still personal in `text`, as a list of findings (empty = clean). Used by the tests
    and by `Save report to share` as a last check: a home folder in any spelling, or a device
    instance ID that is not `<id>`."""
    out = []
    low = str(text).lower().replace("\\\\", "\\").replace("/", "\\")
    for h in homes:
        hl = h.lower().replace("\\\\", "\\").replace("/", "\\").rstrip("\\")
        if hl and hl in low:
            out.append(f"home folder {h!r}")
    for m in _DEVICE_ID.finditer(str(text)):
        if m.group(2) != ID:
            out.append(f"device instance ID in {m.group(0)!r}")
    return out
