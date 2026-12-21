"""
Paths INSIDE the firmware image.

A path inside the ext4 image is a Linux path whatever computer the build runs on: "/" separates
its parts and every other character is part of a name. That includes the backslash, which
systemd uses in unit names ("media-az01\\x2dinternal.mount"). os.path follows the rules of THIS
computer, and on Windows it treats a backslash as a separator, so
os.path.basename("/etc/systemd/system/media-az01\\x2dinternal.mount") is "x2dinternal.mount"
there. A build that named units that way would be wrong, and the flash gate's reference build,
made by the same code, would be wrong in the same way.

So: every path inside the image goes through this module, on every platform. os.path is only for
files and folders on this computer. tests/test_roundtrip.py checks both halves of that rule.
"""
from posixpath import basename, dirname, join, split, splitext, normpath, isabs   # noqa: F401
