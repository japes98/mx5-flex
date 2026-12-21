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
import ctypes, os, re, time
from ctypes import (POINTER, Structure, byref, c_char_p, c_int, c_ssize_t, c_ubyte, c_uint,
                    c_uint8, c_uint16, c_void_p)

from . import hostos

# The fastboot USB interface, as in Google's fastboot (usb_*.cpp) and U-Boot's f_fastboot.
FB_CLASS, FB_SUBCLASS, FB_PROTOCOL = 0xFF, 0x42, 0x03
RESP_MAX = 512                      # responses are <= 64 bytes; read a full packet's worth
CHUNK = 1024 * 1024                 # bulk-out chunk for the image payload


class TransportError(Exception):
    """The USB link failed (not a FAIL reply from the device)."""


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

    def download(self, fileobj, size, timeout):
        kind, body, _ = self._response_after(f"download:{size:08x}", timeout)
        if kind != "DATA":
            raise TransportError("device did not ask for data after download")
        try:
            want = int(body[:8], 16)
        except ValueError:
            raise TransportError(f"malformed DATA reply {body!r}")
        if want != size:
            raise TransportError(f"device asked for {want} bytes, image is {size}")
        sent = 0
        while sent < size:
            chunk = fileobj.read(min(CHUNK, size - sent))
            if not chunk:
                raise TransportError("image file ended early")
            self.link.write(chunk, timeout)
            sent += len(chunk)
        kind, _body, _ = self._response(timeout)
        if kind != "OKAY":
            raise TransportError("device did not confirm the download")


# =========================================================================== fastboot-shaped front
def _secs(t0):
    return f"[{time.time() - t0:7.3f}s]"


def run_on_session(session: Session, args, timeout):
    """Run ONE already-allow-listed command on an open session. Returns (rc, text) worded like
    Google's fastboot. `devices` is handled by the caller (it needs no session)."""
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
            # No sparse splitting here, on purpose: refuse (nothing sent) if the image would need it.
            try:
                mx = session.getvar("max-download-size", timeout)
                m = re.search(r"(0x[0-9a-fA-F]+|\d+)", mx or "")
                limit = int(m.group(1), 0) if m else None
            except RemoteFail:
                limit = None
            if limit is not None and size > limit:
                return 1, (f"Sending '{part}' FAILED (image is {size} bytes, larger than the device's "
                           f"max-download-size {limit}; this transport does not split images)\n"
                           f"fastboot: error: Command failed")
            kb = size // 1024
            ts = time.time()
            try:
                with open(path, "rb") as f:
                    session.download(f, size, timeout)
            except RemoteFail as e:
                return fail(f"Sending '{part}' ({kb} KB) ", e)
            out = [f"Sending '{part}' ({kb} KB) OKAY {_secs(ts)}"]
            tw = time.time()
            try:
                session.simple(f"flash:{part}", timeout)
            except RemoteFail as e:
                rc, text = fail(f"Writing '{part}' ", e)
                return rc, "\n".join(out + [text])
            out.append(f"Writing '{part}' OKAY {_secs(tw)}")
            return 0, "\n".join(out + [done()])
    except TransportError as e:
        return 1, f"FAILED ({e})\nfastboot: error: Command failed"
    return 1, f"fastboot: error: unsupported command for the libusb transport: {verb}"


def run(args, serial=None, timeout=10):
    """Entry point used by recon._fb_run AFTER the allow-list has approved `args`."""
    args = list(args)
    if not args:
        return 0, ""
    try:
        usb = _Usb()
    except TransportError as e:
        return 255, f"<error: {e}>"
    try:
        found = usb.find()
        if args == ["devices"]:
            return 0, "\n".join(f"{d.serial}\tfastboot" for d in found)
        if serial:
            found = [d for d in found if d.serial == serial]
        if not found:
            return 1, "< waiting for any device >\nfastboot: error: no fastboot device found"
        if len(found) > 1:
            return 1, "fastboot: error: more than one device is connected"
        try:
            link = usb.open(found[0])
        except TransportError as e:
            return 1, f"FAILED ({e})\nfastboot: error: Command failed"
        try:
            return run_on_session(Session(link), args, timeout)
        finally:
            link.close()
    finally:
        usb.close()


def available() -> bool:
    """True if libusb can be loaded (so this transport can be used at all)."""
    return load_problem() is None


def load_problem(start=False):
    """None when libusb loads, else the real reason as text: the file that was tried and what the
    system said about it. A library that is there but cannot be loaded (no permission, a missing
    dependency, the wrong architecture) must never be reported as merely "missing".
    start=True also starts and stops it (libusb_init / libusb_exit), as the tools check at the
    beginning of every flow and `check-tools` do."""
    try:
        if start:
            _Usb().close()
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
    def __init__(self, dev, serial, iface, ep_in, ep_out):
        self.dev, self.serial, self.iface, self.ep_in, self.ep_out = dev, serial, iface, ep_in, ep_out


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
                raise TransportError(f"USB write failed (libusb error {rc})")
            done += n.value

    def read(self, size, timeout):
        buf = (c_ubyte * size)()
        n = c_int(0)
        rc = self.lib.libusb_bulk_transfer(self.handle, self.f.ep_in, buf, size, byref(n),
                                           int(timeout * 1000))
        if rc != 0:
            raise TransportError(f"USB read failed (libusb error {rc})")
        return bytes(buf[:n.value])

    def close(self):
        try:
            self.lib.libusb_release_interface(self.handle, self.f.iface)
        finally:
            self.lib.libusb_close(self.handle)


class _Usb:
    def __init__(self):
        self.lib = _load_libusb()
        self.ctx = c_void_p()
        rc = self.lib.libusb_init(byref(self.ctx))
        if rc != 0:
            raise TransportError(f"libusb loaded but could not start (libusb_init returned {rc}"
                                 f"{_error_name(self.lib, rc)})")
        self._refs = []

    def close(self):
        for d in self._refs:
            self.lib.libusb_unref_device(d)
        self._refs = []
        self.lib.libusb_exit(self.ctx)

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
                iface, ep_in, ep_out, iserial = hit
                serial = self._serial(dev, iserial)
                dev = lib.libusb_ref_device(dev)
                self._refs.append(dev)
                out.append(_Found(dev, serial, iface, ep_in, ep_out))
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
                    for e in range(alt.bNumEndpoints):
                        ep = alt.endpoint[e]
                        if ep.bmAttributes & 0x03 != 0x02:      # bulk only
                            continue
                        if ep.bEndpointAddress & 0x80:
                            ep_in = ep_in or ep.bEndpointAddress
                        else:
                            ep_out = ep_out or ep.bEndpointAddress
                    if ep_in and ep_out:
                        return alt.bInterfaceNumber, ep_in, ep_out, dd.iSerialNumber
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
            self.lib.libusb_close(h)
            raise TransportError(f"could not claim the fastboot interface (libusb error {rc})")
        return _Link(self.lib, h, found)
