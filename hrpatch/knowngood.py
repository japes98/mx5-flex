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
        # 7952 + the five entries of "Inside the MX5 drive": the map builder
        # (az01-hybrid-inside.sh), its screen message (az01-hybrid-screen.sh), the direct-I/O
        # helper (az01-loop-dio), the unit that runs the builder before the app, and the drop-in
        # that makes the app's unit wait for it. The tree also changes by one line in Flex's own
        # create_usb_img (it asks the builder first). The hardlinks are untouched.
        # The tree last changed with the builder itself (the Alongside drive is put back after a
        # failed format and before create_usb_img can meet a dangling link; the data partition's
        # free space and the scan time are logged): same entries, same size, same hardlinks.
        # Then three files changed and nothing else (same entries, size and hardlinks; checked
        # file by file against the build before): the builder (it saves its map and uses it
        # again while every byte it was read from is unchanged, and reads the FAT in whole
        # entries), the free-space guard (what Flex's own files already take counts as free;
        # new words on the screen) and one more line in Flex's create_usb_img (the same sum).
        # Measured on a Linux build from the official updaters (twice, the same). When this was
        # written no macOS or Windows build had made it yet (CI's compare job does that on the
        # next run) and it had not run on an MX5.
        "entries": 7957,
        "tree_sha256": "f07c3326239815d0c4327687b230fc200fa1800ab6091cc158631f2c6b0f5960",
        "hardlinks_sha256": "711caddcc9d8d289c429692ae394a74c79a8560d80b83d603ff581b52230cc3d",
    },
    # The TEST image of "Install Hardware Test" (stage1-diag-rootfs): the same base with the Flex
    # app held, the read-only backup gadget, the probe and the report disk's template. Pinned and
    # compared in CI exactly like the firmware.
    "diag": {
        "size": 469762048,                         # 448 MiB
        # 7957 + three: the same map builder, screen message and helper (no unit: the test image
        # never builds a writable map; its probe runs the builder's read-only `check`). The tree
        # also changes by the probe's new section and the same one line in create_usb_img.
        # Last changed with the builder (as above) and the probe's stock_usb_img_reserved line,
        # and then by the probe alone: its three read-only dual boot questions (kexec looked at,
        # the footswitch question, the system slot's room). The firmware image above did not
        # change with those.
        # Then four files changed and nothing else: the three of the firmware image above (the
        # test image carries the same builder, guard and create_usb_img) and the probe (the
        # guard's new sum, and what the saved map's lines mean).
        # Then the probe alone, for the dual boot trial: it calls the trial's script if one is
        # installed (in this image none is, so that is one failed file test) and reports what a
        # trial left in its log. Same entries, size and hardlinks; the firmware image did not change.
        "entries": 7960,
        "tree_sha256": "b3a70162f02035c0b61e9417541bfbbe3a6355ab845ed9442c49e190ace6cb8a",
        "hardlinks_sha256": "711caddcc9d8d289c429692ae394a74c79a8560d80b83d603ff581b52230cc3d",
    },
    # The hardware test WITH THE DUAL BOOT TRIAL (stage1-trial-rootfs, hrpatch/dualboot.py): the
    # test image above, less the drum kit (3 entries, 70 MB, only the app plays it and the app
    # never runs here), plus 6: the folders /usr/local/share/az01-dualboot with HeadRush's MX5 2.7
    # kernel, the ramdisk (HeadRush's MX5 2.7 system as it is in the 2.7 updater, HeadRush's
    # BusyBox and C library, /init) and their pins, and the hand-over script. Checked file by
    # file against the test image: nothing else differs but the build id.
    # Measured on a Linux build from the official Flex Prime 5.2.0 and MX5 2.7 updaters (twice,
    # the same). No macOS or Windows build had made it when this was written, and it had not run
    # on an MX5. There is no trial for Flex Prime 5.1.
    "trial": {
        "size": 469762048,                         # 448 MiB
        "entries": 7963,
        "tree_sha256": "076a41e1084a0c38dd7b30072e9651b69c0251e8f247c5f9d08bf14fa4092bfa",
        "hardlinks_sha256": "711caddcc9d8d289c429692ae394a74c79a8560d80b83d603ff581b52230cc3d",
    },
}


# ---- Flex Prime 5.1: UNSUPPORTED ("tested once, your mileage may vary") --------------------------
# The same two images built from HeadRush's official Flex Prime 5.1 updater (stage1.py has its
# URLs and hashes). These pins are the ONLY way a 5.1 image is ever accepted: the flash gate has no
# reference rebuild for 5.1 (build._assert_unsupported_is_pinned), CI neither builds nor compares
# 5.1, and when a change to the build alters what comes out of the 5.1 updater these pins simply
# stop matching and 5.1 is refused until it has been tested on an MX5 again and re-pinned
# (tests/test_flex51.py says so, loudly).
#
# What each value is, measured on a Linux build of this code from the official 5.1 and MX5 2.7
# updaters (the 5.2.0 build made the same way on the same machine reproduces the 5.2.0 pins above):
#   size        448 MiB, as 5.2.0 (5.1's rootfs is the same 486400 blocks before the slim step)
#   entries     one fewer than 5.2.0 in each image: 5.1 has no ReleaseNotes/5.2.0.md (the web
#               page's script, its licence text and the web-server client library are there under
#               other names, one for one)
#   tree        differs from 5.2.0's: 5.1's own programs, kernel build and libraries, the notice in
#               5.1.0.md instead of 5.2.0.md, and a build id derived from the 5.1 rootfs
#   hardlinks   the SAME value as 5.2.0: the hash covers only which paths share an inode, and the
#               221 groups (712 paths) are the same paths in both versions. (That is why _pin()
#               tells two versions' pins apart by their tree, and check() also reads the image's
#               build id.)
# NOT YET PROVEN ON HARDWARE when this was written: the values are what the code builds, and they
# become "known-good" with the one test on an MX5. If that test fails, empty these pins: 5.1 is
# then refused, which is the state to be in.
# "made_with" ties the pins to the build they were measured on: the 5.2.0 tree this code built at
# the same time (CI proves that one on every platform) and a digest of what is 5.1's alone. When
# either moves, the 5.1 pins are stale (stale()).
KNOWN_GOOD_51 = {
    "live": {
        "size": 469762048,                         # 448 MiB
        "entries": 7956,                           # 5.2.0's 7957 less ReleaseNotes/5.2.0.md
        "tree_sha256": "daa94931be4369f8d2716a947220692617f0a3410bb04304b6f56f37e80365f1",
        "hardlinks_sha256": "711caddcc9d8d289c429692ae394a74c79a8560d80b83d603ff581b52230cc3d",
    },
    "diag": {
        "size": 469762048,                         # 448 MiB
        "entries": 7959,                           # 5.2.0's test image (7960) less ReleaseNotes/5.2.0.md
        "tree_sha256": "3e1d94983d7cfafde140582f2b0fc6c96d1bcff3930771a0bcbf040ccf47c94e",
        "hardlinks_sha256": "711caddcc9d8d289c429692ae394a74c79a8560d80b83d603ff581b52230cc3d",
    },
}
KNOWN_GOOD_51_MADE_WITH = {
    "live_5_2_0_tree_sha256": "f07c3326239815d0c4327687b230fc200fa1800ab6091cc158631f2c6b0f5960",
    "diag_5_2_0_tree_sha256": "b3a70162f02035c0b61e9417541bfbbe3a6355ab845ed9442c49e190ace6cb8a",
    "specifics_sha256": "caac052a53d52b7bf87df5c53aa609929cedeab2ac3645990d9ce3aaa081a1df",
}

# Every pinned build, keyed by Flex Prime version. "5.2.0" IS the KNOWN_GOOD dict above (the same
# object), so there is one set of 5.2.0 pins. A build is only ever compared with the pins of the
# version it was built from (check()'s `version`), never with another version's.
KNOWN_GOOD_BY_VERSION = {"5.2.0": KNOWN_GOOD, "5.1": KNOWN_GOOD_51}
_PIN_FIELDS = ("size", "entries", "tree_sha256", "hardlinks_sha256")


def specifics_sha256(version="5.1"):
    """A digest of what the build does for `version` alone (which release-notes file carries the
    notice, and its words) plus that version's rootfs pin: part of what the pins were made with."""
    from . import stage1
    path, notice = stage1._relnotes(version)
    blob = json.dumps({"version": version, "rootfs_sha256": stage1.flex_rootfs_sha256_of(version),
                       "relnotes_path": path, "relnotes_notice": notice}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def stale(version="5.1"):
    """Reasons the pins of an unsupported version no longer describe what this code builds ([] when
    they still do, as far as can be told WITHOUT the updater): they were measured next to other
    5.2.0 pins than today's, or what is that version's alone has changed. A stale pin is safe (the
    image this code builds is then refused); this exists so that somebody notices."""
    if version != "5.1":
        return [f"no unsupported version {version!r} is pinned"]
    why = []
    for mode in ("live", "diag"):
        if KNOWN_GOOD_51_MADE_WITH.get(f"{mode}_5_2_0_tree_sha256") != KNOWN_GOOD.get(mode, {}).get("tree_sha256"):
            why.append(f"the 5.2.0 {mode} pin has changed since the 5.1 {mode} pin was measured")
    if KNOWN_GOOD_51_MADE_WITH.get("specifics_sha256") != specifics_sha256(version):
        why.append("what the build does for 5.1 alone (its rootfs pin or release-notes notice) has changed")
    return why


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


def _pin(mode, version):
    """(pin, "") for `mode` of `version`, or (None, why). Refuses pins that are mixed up: the same
    image description under two versions can only be a mistake, and then neither is trusted."""
    pins = KNOWN_GOOD_BY_VERSION.get(version)
    if pins is None:
        return None, f"no known-good firmware is pinned for Flex Prime {version!r}"
    pin = pins.get(mode)
    if not pin or any(not pin.get(k) for k in _PIN_FIELDS):
        return None, f"no known-good firmware is pinned for {mode!r}"
    for other, opins in KNOWN_GOOD_BY_VERSION.items():
        if other == version:
            continue
        o = (opins or {}).get(mode) or {}
        if opins is pins or o.get("tree_sha256") == pin["tree_sha256"]:
            return None, (f"the {mode!r} pins of Flex Prime {version} and {other} are the same image: "
                          f"the pins are mixed up, so neither is used")
    return pin, ""


def check(img, mode, version="5.2.0"):
    """(True, "") if `img` is identical to the known-good firmware for `mode` built from Flex
    Prime `version`, else (False, why). Never raises for a bad image: any problem is a "no".
    The image is compared with that version's pins ONLY, and an image that says itself (by its
    build id) that it was built from another known version is refused before any comparison."""
    pin, why = _pin(mode, version)
    if pin is None:
        return False, why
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
        built_from = stage1.flex_version_of_image(img)
        if built_from is not None and built_from != version:
            return False, (f"it was built from Flex Prime {built_from}, so it is not compared with the "
                           f"known-good Flex Prime {version} firmware")
        sha, entries, _tree = tree_sha256(img)
        if entries != pin["entries"] or sha != pin["tree_sha256"]:
            return False, f"its file tree is {sha} ({entries} entries), not the known-good {pin['tree_sha256']}"
        links = hardlinks_sha256(img)
        if links != pin["hardlinks_sha256"]:
            return False, f"its hardlink structure is {links}, not the known-good {pin['hardlinks_sha256']}"
        return True, ""
    except Exception as e:  # noqa: BLE001 - whatever went wrong, it is not proven identical
        return False, f"it could not be checked ({type(e).__name__}: {e})"
