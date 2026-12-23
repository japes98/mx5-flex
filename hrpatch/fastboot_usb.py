"""
A second TRANSPORT for the same five fastboot commands, over libusb.

Why it exists: HeadRush's own MX5 updater (Mac and Windows) ships libusb and speaks the standard
fastboot wire protocol directly; it does not use Google's `fastboot` program. On Windows, Google's
fastboot.exe only finds devices registered under Android's interface GUID, which the MX5 may not
use, whereas libusb opens any WinUSB device. So this module lets the toolkit reach the MX5 the way
the vendor does.

What it is NOT: a second flasher. recon._assert_safe_fastboot() (the allow-list) still runs first,
in recon._fb_run, for every command, whichever transport is selected. This module is only ever
called from there, takes the already-approved argument list, and returns `(returncode, text)` in
the same shape and wording as Google's fastboot so that every existing parser in recon
(_step_failed, _flash_succeeded, _getvar_value, devices) keeps working unchanged.

As a second line of defence it implements ONLY: devices, getvar, oem, flash, reboot. It has no
erase, format, boot, continue, upload, set_active or sparse support, so even a bug upstream of it
cannot make it send those.

Not yet proven on a real MX5. Default transport remains Google's fastboot (hostos.fastboot_backend).
"""
from __future__ import annotations
import ctypes, os, re, threading, time
from ctypes import (POINTER, Structure, byref, c_char_p, c_int, c_ssize_t, c_ubyte, c_uint,
                    c_uint8, c_uint16, c_void_p)

from . import hostos

# The fastboot USB interface, as in Google's fastboot (usb_*.cpp) and U-Boot's f_fastboot.
FB_CLASS, FB_SUBCLASS, FB_PROTOCOL = 0xFF, 0x42, 0x03
RESP_MAX = 512                      # responses are <= 64 bytes; read a full packet's worth
CHUNK = 1024 * 1024                 # bulk-out chunk for the image payload. HeadRush's own updater
                                    # (Windows, libusb 1.0.24) also sends 1 MiB per libusb_bulk_transfer.
RECOVER_TIMEOUT = 30.0              # seconds for one write while getting a device back after a FAILED
                                    # download. The download itself uses the caller's timeout, as before.
DOWNLOAD_ATTEMPTS = 3               # whole-download tries; only ever BEFORE flash:<part> is sent
USB_TEST_VERB = "usb-test-download" # download-only self-test (never followed by a write command)

# Set by the front-end. on_write_begins() is called once, immediately before flash:<part> is sent:
# from that moment the device may be changed. on_progress(sent, size, attempt) during a download.
on_write_begins = None
on_progress = None

# What the last flash / usb-test step found out about the USB link: one line per fact, in order.
# recon puts it in the transcript (and so in the log). Kept OUT of the command's own output, which
# existing parsers read for OKAY / FAILED.
last_details = []


def _note(line):
    last_details.append(str(line))


def never_sent(part):
    """The line this transport adds to a failed `flash` whenever it KNOWS flash:<part> was not
    sent. Its presence is the only thing that lets a front-end say "nothing was written"."""
    return f"(flash:{part} was never sent: nothing was written to the device)"


class TransportError(Exception):
    """The USB link failed (not a FAIL reply from the device)."""


class UsbError(TransportError):
    """A libusb call failed: keeps libusb's code and its own name for it."""
    def __init__(self, what, code, name="", transferred=0):
        self.code, self.name, self.transferred = code, name, transferred
        super().__init__(f"{what} (libusb error {code}{', ' + name if name else ''})")


class DownloadFailed(TransportError):
    """A download stopped. `stage` says where: "command" (the download: command itself could not
    be written), "data-request" (the device did not ask for the data), "data" (chunk `chunk` of
    `chunks`, `sent` bytes had gone), "confirm" (all data went, the device did not confirm)."""
    def __init__(self, stage, why, chunk=0, chunks=0, sent=0, size=0):
        self.stage, self.why, self.chunk, self.chunks, self.sent, self.size = stage, str(why), chunk, chunks, sent, size
        where = {"command": "writing the 'download:' command",
                 "data-request": "waiting for the device to ask for the data",
                 "data": f"in data chunk {chunk} of {chunks} ({sent} of {size} bytes sent)",
                 "confirm": f"waiting for the device to confirm the data (all {size} bytes sent)"}[stage]
        super().__init__(f"download failed {where}: {why}")


class RemoteFail(Exception):
    """The device answered FAIL<message>."""


# =========================================================================== protocol (pure)
class Session:
    """The fastboot wire protocol over any object with write(bytes) and read(n, timeout_s)->bytes.
    Kept free of USB so it can be tested against a simulated device."""

    def __init__(self, link):
        self.link = link

    def _command(self, cmd: str, timeout):
        raw = cmd.encode("utf-8")
        if len(raw) > 64:
            raise TransportError("fastboot command too long")
        self.link.write(raw, timeout)

    def _response(self, timeout):
        """Read until OKAY / FAIL / DATA. Returns (kind, payload_text, info_lines)."""
        info = []
        while True:
            pkt = self.link.read(RESP_MAX, timeout)
            if len(pkt) < 4:
                raise TransportError(f"short fastboot reply ({len(pkt)} bytes)")
            kind, body = pkt[:4], pkt[4:].decode("utf-8", "replace")
            if kind == b"INFO":
                info.append(body)
                continue
            if kind == b"OKAY":
                return "OKAY", body, info
            if kind == b"DATA":
                return "DATA", body, info
            if kind == b"FAIL":
                raise RemoteFail(body)
            raise TransportError(f"unrecognised fastboot reply {pkt[:4]!r}")

    def simple(self, cmd, timeout):
        kind, body, info = self._response_after(cmd, timeout)
        if kind != "OKAY":
            raise TransportError(f"unexpected {kind} reply to {cmd.split(':')[0]}")
        return body, info

    def _response_after(self, cmd, timeout):
        self._command(cmd, timeout)
        return self._response(timeout)

    def getvar(self, name, timeout):
        return self.simple(f"getvar:{name}", timeout)[0]

    def download(self, fileobj, size, timeout, attempt=1):
        """download:<size>, then the data in CHUNK pieces. Raises DownloadFailed saying exactly
        where it stopped (RemoteFail if the device itself said FAIL). Sends nothing else."""
        try:
            self._command(f"download:{size:08x}", timeout)
        except TransportError as e:
            raise DownloadFailed("command", e, size=size)
        try:
            kind, body, _ = self._response(timeout)
        except TransportError as e:
            raise DownloadFailed("data-request", e, size=size)
        if kind != "DATA":
            raise DownloadFailed("data-request", "device did not ask for data after download", size=size)
        try:
            want = int(body[:8], 16)
        except ValueError:
            raise DownloadFailed("data-request", f"malformed DATA reply {body!r}", size=size)
        if want != size:
            raise DownloadFailed("data-request", f"device asked for {want} bytes, image is {size}", size=size)
        chunks = -(-size // CHUNK)
        sent = n = 0
        while sent < size:
            n += 1
            chunk = fileobj.read(min(CHUNK, size - sent))
            if not chunk:
                raise DownloadFailed("data", "image file ended early", n, chunks, sent, size)
            try:
                self.link.write(chunk, timeout)
            except TransportError as e:
                raise DownloadFailed("data", e, n, chunks, sent + getattr(e, "transferred", 0), size)
            sent += len(chunk)
            if on_progress:
                on_progress(sent, size, attempt)
        try:
            kind, _body, _ = self._response(timeout)
        except TransportError as e:
            raise DownloadFailed("confirm", e, chunks, chunks, sent, size)
        if kind != "OKAY":
            raise DownloadFailed("confirm", "device did not confirm the download", chunks, chunks, sent, size)

    # ---- getting back to "waiting for a command" after a download that stopped part-way
    def _drain_replies(self, quiet=0.2, most=600):
        """Throw away replies that are still waiting to be read. Returns how many."""
        n = 0
        try:
            while n < most:
                self.link.read(RESP_MAX, quiet)
                n += 1
        except TransportError:
            pass                                  # nothing (more) to read
        return n

    def in_command_mode(self, timeout=2.0, rounds=3):
        """True if the device answers a harmless read-only query like a device that is waiting
        for a command. A device still swallowing download data does not answer at all."""
        for _ in range(rounds):
            self._drain_replies()
            try:
                self._command("getvar:version-bootloader", timeout)
                pkt = self.link.read(RESP_MAX, timeout)
            except TransportError:
                continue
            if pkt[:4] == b"OKAY" and len(pkt) > 4:
                return True
        return False

    def recover_after_failed_download(self, size):
        """Only ever called when a download failed and flash:<part> has NOT been sent, so the
        device holds at most some bytes in its memory and nothing on it has been written.
        Brings it back to waiting for a command so a WHOLE new download can start; a download is
        never continued, because a lost or repeated packet cannot be detected afterwards.
        Returns True when the device answers commands again. Every step goes to last_details."""
        link = self.link
        for step in ("clear_halt", "reset"):
            fn = getattr(link, step, None)
            if fn:
                _note(f"  recover: {fn()}")
            if self.in_command_mode():
                _note(f"  recover: the device answers commands again after {step}")
                return True
        # The device is still counting data for the download that stopped (no command reaches
        # it). Let that download run out with zeros, which only ever reach its memory, then
        # start again. Zeros cannot spell a command if it turns out to be listening after all.
        _note(f"  recover: the device does not answer; finishing the abandoned download with zeros (up to {size} bytes)")
        filler, sent, errors = bytes(CHUNK), 0, 0
        while sent < size + CHUNK:
            try:
                link.write(filler, RECOVER_TIMEOUT)
            except TransportError as e:
                errors += 1
                _note(f"  recover: writing zeros failed after {sent} bytes: {e}")
                if errors > 3 or getattr(e, "code", 0) in (-4, -5):     # gone (unplugged or re-enumerated)
                    return False
                fn = getattr(link, "clear_halt", None)
                if fn:
                    _note(f"  recover: {fn()}")
                continue
            sent += len(filler)
            try:
                pkt = link.read(RESP_MAX, 0.05)
            except TransportError:
                continue
            if pkt[:4] in (b"OKAY", b"FAIL"):
                _note(f"  recover: the device replied {pkt[:4].decode()} after {sent} bytes of zeros")
                break
        ok = self.in_command_mode()
        _note("  recover: the device answers commands again" if ok else "  recover: the device still does not answer")
        return ok


class DownloadOnlySession(Session):
    """The session of the USB test's download. It can put ONLY getvar: and download: on the wire,
    whatever the code above it does: there is no flash, erase, oem or reboot in this object. (The
    unlock that has to come before the download is its own command, sent by recon.usb_test through
    the allow-list before this session exists.)"""
    ALLOWED = ("getvar:", "download:")

    def _command(self, cmd, timeout):
        if not cmd.startswith(self.ALLOWED):
            raise TransportError(f"refused: the USB test may only send getvar and download, not {cmd.split(':')[0].split(' ')[0]!r}")
        super()._command(cmd, timeout)


class Pattern:
    """size bytes of made-up test data (a counter in every 4 KiB block; no firmware in it),
    read like a file."""
    def __init__(self, size):
        self.size, self.pos = size, 0

    def read(self, n):
        n = max(0, min(n, self.size - self.pos))
        if not n:
            return b""
        first, last = self.pos // 4096, (self.pos + n - 1) // 4096
        blob = b"".join((b"MX5-FLEX USB TEST %013d " % i) * 128 for i in range(first, last + 1))
        start = self.pos - first * 4096
        self.pos += n
        return blob[start:start + n]


def _download_with_retries(session, open_source, size, timeout, reopen=None):
    """One whole download, tried up to DOWNLOAD_ATTEMPTS times. Returns (session, attempts): the
    session may be a new one if the device had to be opened again. Raises DownloadFailed (or
    RemoteFail) when it could not be done. Nothing here can send flash, erase or reboot."""
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        t0 = time.time()
        try:
            src = open_source()
            try:
                session.download(src, size, timeout, attempt)
            finally:
                close = getattr(src, "close", None)
                if close:
                    close()
            _note(f"download attempt {attempt} of {DOWNLOAD_ATTEMPTS}: OK, {size} bytes in {time.time() - t0:.1f}s")
            return session, attempt
        except DownloadFailed as e:
            _note(f"download attempt {attempt} of {DOWNLOAD_ATTEMPTS} FAILED after {time.time() - t0:.1f}s: {e}")
            if attempt == DOWNLOAD_ATTEMPTS:
                raise
            ok = False
            try:
                ok = session.recover_after_failed_download(size)
            except TransportError as e2:
                _note(f"  recover: {e2}")
            if not ok and reopen:
                try:
                    session = reopen(session)
                    ok = session.in_command_mode()
                    _note("  recover: opened the device again; it " + ("answers commands" if ok else "does not answer"))
                except TransportError as e2:
                    _note(f"  recover: could not open the device again: {e2}")
            if not ok:
                raise DownloadFailed(e.stage, f"{e.why} [and the device could not be made ready for another try]",
                                     e.chunk, e.chunks, e.sent, e.size)


# =========================================================================== fastboot-shaped front
def _secs(t0):
    return f"[{time.time() - t0:7.3f}s]"


def run_on_session(session: Session, args, timeout, reopen=None):
    """Run ONE already-allow-listed command on an open session. Returns (rc, text) worded like
    Google's fastboot. `devices` is handled by the caller (it needs no session). reopen(session)
    -> a new session on the same device, for a download retry after the link was lost."""
    t0 = time.time()
    done = lambda: f"Finished. Total time: {time.time() - t0:.3f}s"
    fail = lambda prefix, e: (1, f"{prefix}FAILED (remote: '{e}')\nfastboot: error: Command failed")
    verb = args[0]
    try:
        if verb == "getvar" and len(args) == 2:
            try:
                val = session.getvar(args[1], timeout)
            except RemoteFail as e:
                return fail(f"getvar:{args[1]} ", e)
            return 0, f"{args[1]}: {val}\n{done()}"
        if verb == "oem" and len(args) == 2:
            try:
                _body, info = session.simple(f"oem {args[1]}", timeout)
            except RemoteFail as e:
                return fail("", e)
            lines = [f"(bootloader) {i}" for i in info]
            return 0, "\n".join(lines + [f"OKAY {_secs(t0)}", done()])
        if verb == "reboot" and len(args) == 1:
            try:
                session.simple("reboot", timeout)
            except RemoteFail as e:
                return fail("Rebooting ", e)
            return 0, f"Rebooting OKAY {_secs(t0)}\n{done()}"
        if verb == "flash" and len(args) == 3:
            part, path = args[1], args[2]
            size = os.path.getsize(path)
            not_sent = never_sent(part)
            # No sparse splitting here, on purpose: refuse (nothing sent) if the image would need it.
            try:
                mx = session.getvar("max-download-size", timeout)
                m = re.search(r"(0x[0-9a-fA-F]+|\d+)", mx or "")
                limit = int(m.group(1), 0) if m else None
            except RemoteFail:
                limit = None
            except TransportError as e:
                return 1, f"FAILED ({e})\n{not_sent}\nfastboot: error: Command failed"
            if limit is not None and size > limit:
                return 1, (f"Sending '{part}' FAILED (image is {size} bytes, larger than the device's "
                           f"max-download-size {limit}; this transport does not split images)\n"
                           f"{not_sent}\nfastboot: error: Command failed")
            kb = size // 1024
            ts = time.time()
            # The download only fills the device's memory, so a failed one may be tried again
            # (whole, from the first byte). flash:<part> is sent ONCE, after a download that went
            # through without any error, and is never repeated.
            try:
                session, tries = _download_with_retries(session, lambda: open(path, "rb"), size, timeout, reopen)
            except RemoteFail as e:
                rc, text = fail(f"Sending '{part}' ({kb} KB) ", e)
                return rc, text.replace("\nfastboot: error", f"\n{not_sent}\nfastboot: error")
            except TransportError as e:
                return 1, f"Sending '{part}' ({kb} KB) FAILED ({e})\n{not_sent}\nfastboot: error: Command failed"
            out = [f"Sending '{part}' ({kb} KB) OKAY {_secs(ts)}" + (f" (try {tries} of {DOWNLOAD_ATTEMPTS})" if tries > 1 else "")]
            if on_write_begins:
                try:
                    on_write_begins()
                except Exception as e:
                    return 1, "\n".join(out + [f"FAILED (could not start the write: {e})", not_sent,
                                               "fastboot: error: Command failed"])
            tw = time.time()
            _note(f"sending flash:{part} now (from here the device may be changed; never retried)")
            try:
                session.simple(f"flash:{part}", timeout)
            except RemoteFail as e:
                rc, text = fail(f"Writing '{part}' ", e)
                return rc, "\n".join(out + [text])
            except TransportError as e:
                # flash:<part> WAS sent (or may have been): never claim nothing was written
                return 1, "\n".join(out + [f"Writing '{part}' FAILED ({e})", "fastboot: error: Command failed"])
            out.append(f"Writing '{part}' OKAY {_secs(tw)}")
            return 0, "\n".join(out + [done()])
        if verb == USB_TEST_VERB and len(args) == 2:
            size = int(args[1])
            session = DownloadOnlySession(session.link)        # getvar and download only, by construction
            try:
                mx = session.getvar("max-download-size", timeout)
                m = re.search(r"(0x[0-9a-fA-F]+|\d+)", mx or "")
                limit = int(m.group(1), 0) if m else None
            except RemoteFail:
                limit = None
            if limit is not None and size > limit:
                return 1, (f"Sending 'usb-test' FAILED (the test data is {size} bytes, larger than the "
                           f"device's max-download-size {limit})\nfastboot: error: Command failed")
            kb = size // 1024
            ts = time.time()
            wrap = (lambda old: DownloadOnlySession(reopen(old).link)) if reopen else None
            try:
                session, tries = _download_with_retries(session, lambda: Pattern(size), size, timeout, wrap)
            except RemoteFail as e:
                return fail(f"Sending 'usb-test' ({kb} KB) ", e)
            except TransportError as e:
                return 1, f"Sending 'usb-test' ({kb} KB) FAILED ({e})\nfastboot: error: Command failed"
            secs = max(time.time() - ts, 1e-6)
            return 0, "\n".join([f"Sending 'usb-test' ({kb} KB) OKAY {_secs(ts)}"
                                 + (f" (try {tries} of {DOWNLOAD_ATTEMPTS})" if tries > 1 else ""),
                                 f"usb-test: {size} bytes in {secs:.1f}s = {size / secs / 1e6:.1f} MB/s, tries: {tries}",
                                 "(download only: no write command was sent)", done()])
    except TransportError as e:
        return 1, f"FAILED ({e})\nfastboot: error: Command failed"
    return 1, f"fastboot: error: unsupported command for the libusb transport: {verb}"


def run(args, serial=None, timeout=10):
    """Entry point used by recon._fb_run AFTER the allow-list has approved `args`."""
    args = list(args)
    if not args:
        return 0, ""
    big = args[0] in ("flash", USB_TEST_VERB)          # the steps that move the whole image
    not_sent = f"\n{never_sent(args[1])}" if args[0] == "flash" and len(args) == 3 else ""
    if big:
        del last_details[:]
    try:
        usb = shared_usb()
    except TransportError as e:
        return 255, f"<error: {e}>{not_sent}"
    try:
        usb.forget()                       # the device references of the command before this one
        if big:
            usb.capture_debug()
            _note(f"libusb {usb.version()} from {_lib_path}; chunk {CHUNK} bytes, timeout {timeout}s per transfer, "
                  f"up to {DOWNLOAD_ATTEMPTS} whole-download tries")
        found = usb.find()
        if args == ["devices"]:
            return 0, "\n".join(f"{d.serial}\tfastboot" for d in found)
        if serial:
            found = [d for d in found if d.serial == serial]
        if not found:
            return 1, f"< waiting for any device >\nfastboot: error: no fastboot device found{not_sent}"
        if len(found) > 1:
            return 1, f"fastboot: error: more than one device is connected{not_sent}"
        if big:
            _note(usb.describe(found[0]))
        try:
            link = usb.open(found[0])
        except TransportError as e:
            return 1, f"FAILED ({e}){not_sent}\nfastboot: error: Command failed"
        links = [link]
        def reopen(_old):
            """Close the link, wait for the same device to be there again, open it."""
            bounded("closing the device", links[-1].close, deadline=2 * CLOSE_DEADLINE + 1)
            want = found[0].serial
            end = time.time() + 15
            while True:
                again = [d for d in usb.find() if d.serial == want]
                if len(again) == 1:
                    _note("  recover: " + usb.describe(again[0]))
                    links.append(usb.open(again[0]))
                    return Session(links[-1])
                if time.time() > end:
                    raise TransportError("the device did not come back within 15 seconds")
                time.sleep(0.5)
        try:
            return run_on_session(Session(link), args, timeout, reopen if big else None)
        finally:
            bounded("closing the device", links[-1].close, deadline=2 * CLOSE_DEADLINE + 1)
    finally:
        if big:
            usb.end_debug()
        # NOT usb.close(): the libusb context lives as long as this process (see shared_usb).


# ---- one libusb context for the whole process, and no libusb call that can hold the flow up
#
# Found on a Mac (Apple silicon, libusb 1.0.29): the MX5 had been written and was restarting, and
# the engine hung for good. libusb_exit() was waiting for libusb's hotplug thread to stop, and
# that thread, handling the MX5's detach at that very moment, was waiting for a lock held by the
# exit: a deadlock inside libusb. It can happen whenever a device leaves while libusb_exit runs,
# and every fastboot command used to make and destroy its own context.
#
# So: ONE context per process, made when first needed and used for every command, and
# libusb_exit is never called by a flow (the system frees everything when the process ends).
# And the calls that can block with no timeout of their own (close, release_interface,
# reset_device, clear_halt, unref, exit) run through bounded(): on a daemon thread, with a
# deadline. A call that misses it is noted in the log and left behind; the flow goes on.
CLOSE_DEADLINE = 5.0       # seconds for release_interface + close of one device
RESET_DEADLINE = 10.0      # seconds for clear_halt / reset_device (recovery after a failed download)
EXIT_DEADLINE = 5.0        # seconds for libusb_exit, where something still asks for it

_shared = None
_shared_lock = threading.Lock()
left_behind = []           # what missed its deadline in this process, for the log and the tests


def shared_usb():
    """The one _Usb (libusb context) of this process. Raises TransportError if libusb cannot be
    loaded or started; nothing is kept then, so a later call tries again."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = _Usb()
        return _shared


SLOW_SPEEDS = (1, 2)       # libusb's codes for low speed and full speed (USB 1.1)


def link_speed():
    """libusb's speed code for the ONE device in update mode, or None when that cannot be told
    (libusb not usable, no device, more than one). Reads the device list only: nothing is opened,
    claimed or sent."""
    try:
        usb = shared_usb()
        usb.forget()
        found = usb.find()
        return usb.speed(found[0]) if len(found) == 1 else None
    except Exception:
        return None


_TIMED_OUT = object()

def bounded(what, fn, *args, deadline=CLOSE_DEADLINE):
    """Run fn(*args) where it cannot hold us up: on a daemon thread, waited for `deadline` seconds.
    Returns its result; an exception from it is noted and gives None. If it is still running at
    the deadline it is left behind (noted in the log, listed in left_behind) and _TIMED_OUT is
    returned. Never raises."""
    box = {}
    def call():
        try:
            box["result"] = fn(*args)
        except BaseException as e:      # noqa: BLE001 - reported, never raised into the flow
            box["error"] = e
    t = threading.Thread(target=call, name=f"libusb: {what}", daemon=True)
    t.start()
    t.join(deadline)
    if t.is_alive():
        left_behind.append(what)
        _note(f"{what}: libusb did not come back within {deadline:g}s; left behind, going on")
        return _TIMED_OUT
    if "error" in box:
        _note(f"{what}: {type(box['error']).__name__}: {box['error']}")
        return None
    return box.get("result")


def available() -> bool:
    """True if libusb can be loaded (so this transport can be used at all)."""
    return load_problem() is None


def load_problem(start=False):
    """None when libusb loads, else the real reason as text: the file that was tried and what the
    system said about it. A library that is there but cannot be loaded (no permission, a missing
    dependency, the wrong architecture) must never be reported as merely "missing".
    start=True also starts it (libusb_init), as the tools check at the beginning of every flow and
    `check-tools` do. It is NOT stopped again: what is started here is the one context this
    process goes on to use (see shared_usb), and libusb_exit is not something to call lightly."""
    try:
        if start:
            shared_usb()
        else:
            _load_libusb()
        return None
    except TransportError as e:
        return str(e)


# =========================================================================== libusb (ctypes)
class _DeviceDescriptor(Structure):
    _fields_ = [("bLength", c_uint8), ("bDescriptorType", c_uint8), ("bcdUSB", c_uint16),
                ("bDeviceClass", c_uint8), ("bDeviceSubClass", c_uint8), ("bDeviceProtocol", c_uint8),
                ("bMaxPacketSize0", c_uint8), ("idVendor", c_uint16), ("idProduct", c_uint16),
                ("bcdDevice", c_uint16), ("iManufacturer", c_uint8), ("iProduct", c_uint8),
                ("iSerialNumber", c_uint8), ("bNumConfigurations", c_uint8)]

class _EndpointDescriptor(Structure):
    _fields_ = [("bLength", c_uint8), ("bDescriptorType", c_uint8), ("bEndpointAddress", c_uint8),
                ("bmAttributes", c_uint8), ("wMaxPacketSize", c_uint16), ("bInterval", c_uint8),
                ("bRefresh", c_uint8), ("bSynchAddress", c_uint8),
                ("extra", c_void_p), ("extra_length", c_int)]

class _InterfaceDescriptor(Structure):
    _fields_ = [("bLength", c_uint8), ("bDescriptorType", c_uint8), ("bInterfaceNumber", c_uint8),
                ("bAlternateSetting", c_uint8), ("bNumEndpoints", c_uint8), ("bInterfaceClass", c_uint8),
                ("bInterfaceSubClass", c_uint8), ("bInterfaceProtocol", c_uint8), ("iInterface", c_uint8),
                ("endpoint", POINTER(_EndpointDescriptor)), ("extra", c_void_p), ("extra_length", c_int)]

class _Interface(Structure):
    _fields_ = [("altsetting", POINTER(_InterfaceDescriptor)), ("num_altsetting", c_int)]

class _ConfigDescriptor(Structure):
    _fields_ = [("bLength", c_uint8), ("bDescriptorType", c_uint8), ("wTotalLength", c_uint16),
                ("bNumInterfaces", c_uint8), ("bConfigurationValue", c_uint8), ("iConfiguration", c_uint8),
                ("bmAttributes", c_uint8), ("MaxPower", c_uint8),
                ("interface", POINTER(_Interface)), ("extra", c_void_p), ("extra_length", c_int)]


class _Version(Structure):
    _fields_ = [("major", c_uint16), ("minor", c_uint16), ("micro", c_uint16), ("nano", c_uint16),
                ("rc", c_char_p), ("describe", c_char_p)]

_LOG_CB = ctypes.CFUNCTYPE(None, c_void_p, c_int, c_char_p)


_lib = None
_lib_path = None
_lib_refused = []
def _load_libusb():
    global _lib, _lib_path, _lib_refused
    if _lib is not None:
        return _lib
    tried = []                                   # (what was tried, what the system said)
    for cand in hostos.libusb_candidates():
        try:
            lib = ctypes.CDLL(cand)
        except OSError as e:
            tried.append((cand, str(e) or type(e).__name__))
            continue
        lib.libusb_init.argtypes = [POINTER(c_void_p)]
        lib.libusb_exit.argtypes = [c_void_p]; lib.libusb_exit.restype = None
        lib.libusb_get_device_list.argtypes = [c_void_p, POINTER(POINTER(c_void_p))]
        lib.libusb_get_device_list.restype = c_ssize_t
        lib.libusb_free_device_list.argtypes = [POINTER(c_void_p), c_int]
        lib.libusb_free_device_list.restype = None
        lib.libusb_get_device_descriptor.argtypes = [c_void_p, POINTER(_DeviceDescriptor)]
        lib.libusb_get_active_config_descriptor.argtypes = [c_void_p, POINTER(POINTER(_ConfigDescriptor))]
        lib.libusb_get_config_descriptor.argtypes = [c_void_p, c_uint8, POINTER(POINTER(_ConfigDescriptor))]
        lib.libusb_free_config_descriptor.argtypes = [POINTER(_ConfigDescriptor)]
        lib.libusb_free_config_descriptor.restype = None
        lib.libusb_ref_device.argtypes = [c_void_p]; lib.libusb_ref_device.restype = c_void_p
        lib.libusb_unref_device.argtypes = [c_void_p]; lib.libusb_unref_device.restype = None
        lib.libusb_open.argtypes = [c_void_p, POINTER(c_void_p)]
        lib.libusb_close.argtypes = [c_void_p]; lib.libusb_close.restype = None
        lib.libusb_claim_interface.argtypes = [c_void_p, c_int]
        lib.libusb_release_interface.argtypes = [c_void_p, c_int]
        lib.libusb_set_auto_detach_kernel_driver.argtypes = [c_void_p, c_int]
        lib.libusb_get_string_descriptor_ascii.argtypes = [c_void_p, c_uint8, c_char_p, c_int]
        lib.libusb_bulk_transfer.argtypes = [c_void_p, c_ubyte, c_void_p, c_int, POINTER(c_int), c_uint]
        _lib, _lib_path, _lib_refused = lib, cand, tried
        return lib
    raise TransportError(_why_not_loaded(tried))


def loaded_from():
    """(the name or path libusb was loaded from, [(candidate tried before it, the system's error)]),
    or (None, []) before a successful load. `check-tools` uses it to make sure the library in use
    is the app's own copy and not one that happened to be on this computer."""
    return _lib_path, list(_lib_refused)


def _error_name(lib, rc):
    """libusb's own name for an error code (", LIBUSB_ERROR_ACCESS"), or "" if it will not say."""
    try:
        lib.libusb_error_name.argtypes = [c_int]; lib.libusb_error_name.restype = ctypes.c_char_p
        return ", " + lib.libusb_error_name(rc).decode("ascii", "replace")
    except Exception:
        return ""


def _why_not_loaded(tried):
    """The reason libusb could not be loaded, for the user and the log. A file that IS on this
    computer and was refused is the real story (the system's own error, with the path); only when
    there is no such file is the answer "not found", with everything that was tried."""
    there = [(c, why) for c, why in tried if os.path.isfile(c)]
    if there:
        return "; ".join(why if c in why else f"{c}: {why}" for c, why in there)   # some systems name the file themselves
    return "no libusb library was found (tried: " + ", ".join(c for c, _ in tried) + ")"


class _Found:
    def __init__(self, dev, serial, iface, ep_in, ep_out, endpoints=()):
        self.dev, self.serial, self.iface, self.ep_in, self.ep_out = dev, serial, iface, ep_in, ep_out
        self.endpoints = list(endpoints)        # (address, bmAttributes, wMaxPacketSize) of the interface


class _Link:
    def __init__(self, lib, handle, found):
        self.lib, self.handle, self.f = lib, handle, found

    def write(self, data, timeout):
        view = (c_ubyte * len(data)).from_buffer_copy(data)
        done, n = 0, c_int(0)
        while done < len(data):
            rc = self.lib.libusb_bulk_transfer(self.handle, self.f.ep_out,
                                               ctypes.byref(view, done), len(data) - done,
                                               byref(n), int(timeout * 1000))
            if rc != 0:
                raise UsbError("USB write failed", rc, _error_name(self.lib, rc)[2:], done + n.value)
            done += n.value

    def read(self, size, timeout):
        buf = (c_ubyte * size)()
        n = c_int(0)
        rc = self.lib.libusb_bulk_transfer(self.handle, self.f.ep_in, buf, size, byref(n),
                                           int(timeout * 1000))
        if rc != 0:
            raise UsbError("USB read failed", rc, _error_name(self.lib, rc)[2:])
        return bytes(buf[:n.value])

    def _rc(self, what, rc):
        return f"{what} -> {rc}{_error_name(self.lib, rc) if rc else ' (ok)'}"

    def clear_halt(self):
        """Clear a halted (stalled) endpoint on both ends. Returns what happened, as text."""
        def both():
            self.lib.libusb_clear_halt.argtypes = [c_void_p, c_ubyte]
            return "; ".join(self._rc(f"clear_halt(0x{ep:02x})", self.lib.libusb_clear_halt(self.handle, ep))
                             for ep in (self.f.ep_out, self.f.ep_in))
        r = bounded("clear_halt", both, deadline=RESET_DEADLINE)
        return (f"clear_halt did not come back within {RESET_DEADLINE:g}s" if r is _TIMED_OUT
                else r or "clear_halt not possible")

    def reset(self):
        """Ask the system to reset the device (a real re-enumeration on macOS and Linux; with
        WinUSB on Windows libusb can only reset the pipes)."""
        def reset():
            self.lib.libusb_reset_device.argtypes = [c_void_p]
            return self._rc("reset_device", self.lib.libusb_reset_device(self.handle))
        r = bounded("reset_device", reset, deadline=RESET_DEADLINE)
        return (f"reset_device did not come back within {RESET_DEADLINE:g}s" if r is _TIMED_OUT
                else r or "reset_device not possible")

    def close(self):
        """Release the interface and close the device. Each call has its own deadline and its
        own name in the log, so a stuck one is known by name; neither can hold the flow up."""
        bounded("libusb_release_interface", self.lib.libusb_release_interface, self.handle, self.f.iface,
                deadline=CLOSE_DEADLINE)
        bounded("libusb_close", self.lib.libusb_close, self.handle, deadline=CLOSE_DEADLINE)


class _Usb:
    def __init__(self):
        self.lib = _load_libusb()
        self.ctx = c_void_p()
        rc = self.lib.libusb_init(byref(self.ctx))
        if rc != 0:
            raise TransportError(f"libusb loaded but could not start (libusb_init returned {rc}"
                                 f"{_error_name(self.lib, rc)})")
        self._refs = []

    def forget(self):
        """Give back the device references of the last find(). Bounded: it takes libusb's device
        locks, which a device that is just leaving can keep busy."""
        refs, self._refs = self._refs, []
        if refs:
            def unref():
                for d in refs:
                    self.lib.libusb_unref_device(d)
            bounded("releasing device references", unref, deadline=CLOSE_DEADLINE)

    def close(self):
        """libusb_exit. No flow calls this (see shared_usb): it can deadlock inside libusb when a
        device detaches at the same moment. Kept for a caller that owns a context of its own, and
        even then it cannot hold anything up."""
        self.forget()
        return bounded("libusb_exit", self.lib.libusb_exit, self.ctx, deadline=EXIT_DEADLINE) is not _TIMED_OUT

    def version(self):
        try:
            self.lib.libusb_get_version.restype = POINTER(_Version)
            v = self.lib.libusb_get_version().contents
            return f"{v.major}.{v.minor}.{v.micro}.{v.nano}"
        except Exception as e:
            return f"(version unknown: {e})"

    SPEEDS = {1: "low (1.5 Mbit/s)", 2: "full (12 Mbit/s, USB 1.1)", 3: "high (480 Mbit/s, USB 2)",
              4: "super (5 Gbit/s, USB 3)", 5: "super+ (10 Gbit/s)"}

    def speed(self, found):
        """libusb's speed code for the device: 1 low, 2 full, 3 high, 4 super, 5 super+, 0 unknown."""
        self.lib.libusb_get_device_speed.argtypes = [c_void_p]
        return int(self.lib.libusb_get_device_speed(found.dev))

    def describe(self, found):
        """One line about the device for the log: speed, interface, endpoints (never the serial)."""
        try:
            sp = self.speed(found)
            speed = self.SPEEDS.get(sp, f"unknown ({sp})")
        except Exception as e:
            speed = f"unknown ({e})"
        eps = ", ".join(f"0x{a:02x} {'IN' if a & 0x80 else 'OUT'} {('control', 'iso', 'bulk', 'interrupt')[t & 3]} "
                        f"wMaxPacketSize {m}" for a, t, m in found.endpoints) or "(not read)"
        return (f"device: USB speed {speed}; fastboot interface {found.iface} claimed; endpoints: {eps}; "
                f"using OUT 0x{found.ep_out:02x}, IN 0x{found.ep_in:02x}")

    def capture_debug(self, head=150, tail=350):
        """libusb's own debug output for this context into last_details (first `head` and last
        `tail` lines), not onto the screen. Best effort: older libusb has no log callback."""
        self._dbg = {"head": [], "tail": [], "n": 0, "max": (head, tail), "cb": None}
        d = self._dbg
        def on_line(_ctx, _level, text):
            try:
                line = (text or b"").decode("utf-8", "replace").rstrip()
                d["n"] += 1
                if len(d["head"]) < head:
                    d["head"].append(line)
                else:
                    d["tail"].append(line)
                    if len(d["tail"]) > tail:
                        del d["tail"][0]
            except Exception:
                pass
        try:
            d["cb"] = _LOG_CB(on_line)
            self.lib.libusb_set_log_cb.argtypes = [c_void_p, _LOG_CB, c_int]
            self.lib.libusb_set_log_cb.restype = None
            self.lib.libusb_set_log_cb(self.ctx, d["cb"], 3)             # global + this context: nothing to stderr
        except Exception as e:
            _note(f"libusb debug output not available: {e}")
            d["cb"] = None
            return
        _note("libusb debug level 4: " + self._set_log_level(4))

    def _set_log_level(self, level):
        """Set libusb's log level for this context; returns what was done, in words, for the log.
        Best effort: it never raises, and a level that could not be set only means less in the log.

        libusb_set_option(ctx, LOG_LEVEL, level) is a VARIADIC C function: the level is passed
        the way variadic arguments are, which on macOS arm64 is the stack, while a plain ctypes
        call puts it in a register, so libusb would read garbage there. The older
        libusb_set_debug(ctx, level) does the same job with fixed arguments (deprecated, but
        still exported by every libusb 1.0), so that is used wherever it exists. Without it the
        variadic call is made only where a variadic int travels like a fixed one (not on arm64
        macOS), and its return value is logged."""
        try:
            fixed = getattr(self.lib, "libusb_set_debug", None)
        except Exception:
            fixed = None
        try:
            if fixed is not None:
                fixed.argtypes, fixed.restype = [c_void_p, c_int], None
                fixed(self.ctx, level)
                return f"libusb_set_debug({level}) called (it returns nothing)"
            import platform, sys
            if sys.platform == "darwin" and platform.machine().lower() in ("arm64", "aarch64"):
                return "not set (this libusb has no libusb_set_debug, and its variadic libusb_set_option cannot be called safely here)"
            opt = self.lib.libusb_set_option
            opt.argtypes, opt.restype = [c_void_p, c_int], c_int        # the fixed part; the level follows
            rc = opt(self.ctx, 0, c_int(level))                         # LIBUSB_OPTION_LOG_LEVEL = 0
            return f"libusb_set_option(LOG_LEVEL, {level}) returned {rc}{_error_name(self.lib, rc) if rc else ''}"
        except Exception as e:
            return f"not set ({type(e).__name__}: {e})"

    def end_debug(self):
        d = getattr(self, "_dbg", None)
        if not d:
            return
        try:
            if d["cb"] is not None:
                self._set_log_level(0)
                self.lib.libusb_set_log_cb(self.ctx, ctypes.cast(None, _LOG_CB), 3)
        except Exception:
            pass
        if d["n"]:
            _note(f"libusb debug output ({d['n']} lines" + (f", the first {len(d['head'])} and last {len(d['tail'])} kept" if d["n"] > len(d["head"]) + len(d["tail"]) else "") + "):")
            for line in d["head"]:
                _note("  | " + line)
            if d["n"] > len(d["head"]) + len(d["tail"]):
                _note("  | ...")
            for line in d["tail"]:
                _note("  | " + line)
        self._dbg = None

    def find(self):
        """Every attached device exposing the fastboot interface (class ff / 42 / 03)."""
        lib, out = self.lib, []
        lst = POINTER(c_void_p)()
        count = lib.libusb_get_device_list(self.ctx, byref(lst))
        if count < 0:
            raise TransportError("libusb could not list devices")
        try:
            for i in range(count):
                dev = lst[i]
                hit = self._fastboot_interface(dev)
                if not hit:
                    continue
                iface, ep_in, ep_out, iserial, eps = hit
                serial = self._serial(dev, iserial)
                dev = lib.libusb_ref_device(dev)
                self._refs.append(dev)
                out.append(_Found(dev, serial, iface, ep_in, ep_out, eps))
        finally:
            lib.libusb_free_device_list(lst, 1)
        return out

    def _fastboot_interface(self, dev):
        lib = self.lib
        dd = _DeviceDescriptor()
        if lib.libusb_get_device_descriptor(dev, byref(dd)) != 0:
            return None
        cfg = POINTER(_ConfigDescriptor)()
        if lib.libusb_get_active_config_descriptor(dev, byref(cfg)) != 0:
            # A device nothing has configured yet (common on macOS for a vendor-specific device)
            # has no ACTIVE configuration until it is opened; read its first one instead.
            if lib.libusb_get_config_descriptor(dev, 0, byref(cfg)) != 0:
                return None
        try:
            for i in range(cfg.contents.bNumInterfaces):
                itf = cfg.contents.interface[i]
                for a in range(itf.num_altsetting):
                    alt = itf.altsetting[a]
                    if (alt.bInterfaceClass, alt.bInterfaceSubClass, alt.bInterfaceProtocol) != \
                            (FB_CLASS, FB_SUBCLASS, FB_PROTOCOL):
                        continue
                    ep_in = ep_out = None
                    eps = []
                    for e in range(alt.bNumEndpoints):
                        ep = alt.endpoint[e]
                        eps.append((ep.bEndpointAddress, ep.bmAttributes, ep.wMaxPacketSize))
                        if ep.bmAttributes & 0x03 != 0x02:      # bulk only
                            continue
                        if ep.bEndpointAddress & 0x80:
                            ep_in = ep_in or ep.bEndpointAddress
                        else:
                            ep_out = ep_out or ep.bEndpointAddress
                    if ep_in and ep_out:
                        return alt.bInterfaceNumber, ep_in, ep_out, dd.iSerialNumber, eps
        finally:
            lib.libusb_free_config_descriptor(cfg)
        return None

    def _serial(self, dev, index):
        if not index:
            return "????????"
        h = c_void_p()
        if self.lib.libusb_open(dev, byref(h)) != 0:
            return "????????"           # visible but not openable (permissions / driver)
        try:
            buf = ctypes.create_string_buffer(256)
            n = self.lib.libusb_get_string_descriptor_ascii(h, index, buf, 256)
            return buf.value.decode("ascii", "replace") if n > 0 else "????????"
        finally:
            self.lib.libusb_close(h)

    def open(self, found):
        h = c_void_p()
        rc = self.lib.libusb_open(found.dev, byref(h))
        if rc != 0:
            raise TransportError(f"could not open the device (libusb error {rc})")
        self.lib.libusb_set_auto_detach_kernel_driver(h, 1)     # harmless where unsupported
        rc = self.lib.libusb_claim_interface(h, found.iface)
        if rc != 0:
            bounded("closing the device", self.lib.libusb_close, h, deadline=CLOSE_DEADLINE)
            raise TransportError(f"could not claim the fastboot interface (libusb error {rc})")
        return _Link(self.lib, h, found)
