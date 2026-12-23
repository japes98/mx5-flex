"""
az01-loop-dio: turn on direct I/O for one loop device on the MX5. 164 bytes.

Why it exists: "Inside the MX5 drive" puts a loop device on the stock drive's image file and a
device-mapper map on top of it. Without direct I/O every block Flex writes to its drive is held
twice more in memory on its way down (once for the mapped device, once for the image file), and
that memory is taken from an instrument that processes audio in real time. `losetup --direct-io`
is the usual way to ask for it, but Flex's losetup is BusyBox's, which has no such option, and
the Flex system has no other tool that can make the one ioctl call. So the call is made by this
program: open the device named by the first argument read-only, ioctl(fd, LOOP_SET_DIRECT_IO, 1),
exit 0 when the kernel said yes, 1 when it refused, 2 when there was no device to open.

It is a convenience, never a condition: the map script reads back /sys/block/loopN/loop/dio,
logs what it finds, and carries on either way.

Why BYTES and not a compiled file: there is no ARM compiler in the build, and a binary that is
compiled somewhere else cannot be reviewed here. These are 20 ARM (A32) instructions, each
spelled out below, behind a 52-byte ELF header and one 32-byte program header: a static program
with no libc and no interpreter. The same code makes the same bytes on every platform, so the
image's file tree stays the same everywhere and can be pinned. SHA256 is checked by the tests.

Tested: disassembled back with capstone, and run with qemu-arm on a real loop device on Linux
(dio went from 0 to 1; a regular file gave exit 1; no argument and a missing path gave exit 2).
Not yet run on an MX5.
"""
from __future__ import annotations
import hashlib, struct

DEVICE_PATH = "/usr/local/sbin/az01-loop-dio"
LOOP_SET_DIRECT_IO = 0x4C08
BASE = 0x10000

# On entry the stack holds argc, argv[0], argv[1], ...; system calls: number in r7, `svc 0`.
CODE = (
    0xE59D0008,  # ldr   r0, [sp, #8]      argv[1]: the loop device
    0xE3500000,  # cmp   r0, #0
    0x0A00000D,  # beq   fail              no argument
    0xE3A01000,  # mov   r1, #0            O_RDONLY
    0xE3A07005,  # mov   r7, #5            open
    0xEF000000,  # svc   0
    0xE3500000,  # cmp   r0, #0
    0xBA000008,  # blt   fail              could not be opened
    0xE3A01B13,  # mov   r1, #0x4C00
    0xE3811008,  # orr   r1, r1, #8        LOOP_SET_DIRECT_IO = 0x4C08
    0xE3A02001,  # mov   r2, #1            on
    0xE3A07036,  # mov   r7, #54           ioctl
    0xEF000000,  # svc   0
    0xE3500000,  # cmp   r0, #0
    0x13A00001,  # movne r0, #1            refused: exit 1
    0xE3A07001,  # mov   r7, #1            exit (r0 is 0 here when the kernel said yes)
    0xEF000000,  # svc   0
    0xE3A00002,  # fail: mov r0, #2
    0xE3A07001,  # mov   r7, #1            exit
    0xEF000000,  # svc   0
)
SHA256 = "19d551da6bc318a2b9170795cc33f87f271ea20a87429ff0ee65b42050393805"


def program() -> bytes:
    text = b"".join(struct.pack("<I", w) for w in CODE)
    ehsize, phsize = 52, 32
    size = ehsize + phsize + len(text)
    eh = struct.pack("<16sHHIIIIIHHHHHH", b"\x7fELF\x01\x01\x01\x00" + b"\x00" * 8,
                     2, 40, 1,                       # an executable, for ARM, version 1
                     BASE + ehsize + phsize,         # entry: the first instruction
                     ehsize, 0, 0x05000400,          # program header right after; no sections; EABI 5
                     ehsize, phsize, 1, 0, 0, 0)
    ph = struct.pack("<IIIIIIII", 1, 0, BASE, BASE, size, size, 5, 0x1000)      # one segment: all of it, read + execute
    blob = eh + ph + text
    if hashlib.sha256(blob).hexdigest() != SHA256:
        raise RuntimeError("az01-loop-dio: the program's bytes are not the ones that were tested.")
    return blob
