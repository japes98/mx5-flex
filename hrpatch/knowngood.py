"""
The KNOWN-GOOD firmware, pinned by content.

A finished image in the build folder used to be reused only with a receipt, and a receipt is only
honoured while the whole hrpatch package is unchanged, so every new version of the app rebuilt and
re-gated the firmware (50 minutes on an old PC) even though it would build the very same thing.

This module lets a finished image be recognised by WHAT IS IN IT instead. The pins below are the
description of the firmware ("live") and of the check image ("diag") that the flash gate passed;
CI fails if the macOS (Apple Silicon and Intel) or Windows build produces something else, or if
these values are not what the platforms built (.github/workflows/desktop.yml, `compare`).

What "identical" means here, and all of it must hold:
  * the image file has the pinned size and is a consistent ext4 (`e2fsck -fn` is clean);
  * its ext4 feature set is exactly stock's (the same check the build and the gate run);
  * its file tree hashes to the pinned value: every entry's path, type, mode, owner, xattrs and
    content hash or link target, computed exactly as CI's manifest computes it;
  * its hardlink structure (which paths share one inode) hashes to the pinned value.
The gate proves the same things against a reference it rebuilds from the installers; the pins are
that proof's result written down. Anything else (no pin for the mode, any difference, any error)
means: not known-good, build and gate as usual.

This only decides whether a BUILD can be skipped. recon.flash_rootfs still validates the image and
checks its SHA-256 immediately before the write, as always.
"""
from __future__ import annotations
import hashlib, json, os, shutil, subprocess
from . import hostos

KNOWN_GOOD = {
    "live": {
        "size": 469762048,                         # 448 MiB
        "entries": 7952,                           # 7951 + /boot/rk3288-az01b.dtbo
        "tree_sha256": "074476aeaf73c4c6ae8461d026ebe74eaf1976761fd3f73a72274b2659b147a4",
        "hardlinks_sha256": "711caddcc9d8d289c429692ae394a74c79a8560d80b83d603ff581b52230cc3d",
    },
    # The TEST image of "Install Hardware Test" (stage1-diag-rootfs): the same base with the Flex
    # app held, the read-only backup gadget, the probe and the report disk's template. Pinned and
    # compared in CI exactly like the firmware.
    "diag": {
        "size": 469762048,                         # 448 MiB
        "entries": 7957,
        "tree_sha256": "06b9adbb0c0f83cb5f713390bf22aa8100c7b7ecc743aab76c368696d7b095cf",
        "hardlinks_sha256": "711caddcc9d8d289c429692ae394a74c79a8560d80b83d603ff581b52230cc3d",
    },
}


def tree_sha256(img):
    """(sha256, entries, tree) of the image's file tree: the value CI compares between platforms."""
    from . import backup
    tree = backup._walk_ext4(img)
    blob = json.dumps(tree, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest(), len(tree), tree


def hardlinks_sha256(img):
    """sha256 of the image's hardlink structure: the sorted groups of paths that share an inode
    (inode numbers themselves differ from build to build and are left out)."""
    from . import build
    groups = sorted(build._hardlink_groups(img).values())
    return hashlib.sha256(json.dumps(groups, sort_keys=True).encode()).hexdigest()


def describe(img):
    """Everything the pins cover, measured on `img` (the same fields as a KNOWN_GOOD entry)."""
    sha, entries, _tree = tree_sha256(img)
    return {"size": os.path.getsize(img), "entries": entries, "tree_sha256": sha,
            "hardlinks_sha256": hardlinks_sha256(img)}


def check(img, mode):
    """(True, "") if `img` is identical to the known-good firmware for `mode`, else (False, why).
    Never raises for a bad image: any problem is a "no"."""
    pin = KNOWN_GOOD.get(mode)
    if not pin or any(not pin.get(k) for k in ("size", "entries", "tree_sha256", "hardlinks_sha256")):
        return False, f"no known-good firmware is pinned for {mode!r}"
    try:
        if not os.path.isfile(img):
            return False, "there is no finished image"
        size = os.path.getsize(img)
        if size != pin["size"]:
            return False, f"the image is {size} bytes, the known-good firmware is {pin['size']}"
        from . import slim, stage1
        slim._ensure_tools_path()
        if not shutil.which("e2fsck"):
            return False, "e2fsck is not available"
        r = subprocess.run(["e2fsck", "-fn", img], capture_output=True, text=True, env=hostos.c_env())
        if r.returncode != 0:
            return False, f"e2fsck is not clean (rc={r.returncode})"
        stage1.assert_ext4_feature_parity(img)
        sha, entries, _tree = tree_sha256(img)
        if entries != pin["entries"] or sha != pin["tree_sha256"]:
            return False, f"its file tree is {sha} ({entries} entries), not the known-good {pin['tree_sha256']}"
        links = hardlinks_sha256(img)
        if links != pin["hardlinks_sha256"]:
            return False, f"its hardlink structure is {links}, not the known-good {pin['hardlinks_sha256']}"
        return True, ""
    except Exception as e:  # noqa: BLE001 - whatever went wrong, it is not proven identical
        return False, f"it could not be checked ({type(e).__name__}: {e})"
