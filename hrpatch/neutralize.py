"""
Make the hybrid unable to touch the micro-controller, the bootloader, or the
MX5 data partition — in place, on the (already-trimmed) Flex rootfs image.

These are the brick risks the controller analysis found (see docs/GATES.md):

  * The NXP i.MX RT1011 control-surface firmware update. Evil only runs it if a
    `*.rbin` exists in /usr/Evil/Firmware with a version differing from the live
    controller. The Flex image ships NO `*.rbin`, which is the sufficient
    condition for safety — so we ASSERT there is none anywhere, and fail the build
    if one appears. We also strip the DFU-enter SysEx line and remove the
    production-test tool (handled in slim's trim list) as defence in depth.
  * `az01-update` — the on-device system updater whose library can write a
    bootloader. Stubbed to a no-op.
  * `az01-data-mkfs` — runs `tune2fs -O encrypt` + `fsck.ext4 -y` on the MX5 data
    partition on first boot. Stubbed so it can't alter the user's data partition.
  * `touch-fw-update` — its enable link is dropped. The MX5 touch chip is a
    Sitronix ST1633 (both device trees), not the Ilitek part this service flashes,
    so it can't flash anything here; Evil only orders after it, doesn't need it.

Everything is additive/surgical: we only stub or unlink the named components and
assert the rbin condition. All of it runs non-root via debugfs (brew e2fsprogs).
"""
from __future__ import annotations
import os, subprocess, tempfile
from . import hostos
from . import ipath
from . import slim

# Components whose executable must be neutered to a no-op if present. Each is
# REQUIRED: if none is found the build fails, so a rename can't silently bypass
# the neutralisation (the names come from static analysis of the real image).
STUB_COMPONENTS = {
    "az01-update":    True,    # writes a bootloader via the on-device updater (imports az01_apply_image)
    "az01-data-mkfs": True,    # tune2fs -O encrypt + fsck on the MX5 data partition
    # az01-image links libaz01-prog.so.0 but (per symbol analysis) imports only the
    # open/verify/inspect functions, NOT az01_apply_image — so it cannot write a
    # bootloader on its own. Stubbing it is cheap belt-and-suspenders, so we do it
    # when present, but it is NOT required (it may be absent on some builds).
    "az01-image":     False,
    # az01-reset-bootcount writes the RK3288 bootcount register (offset 0xa0). Only the
    # HG12 device tree has that node; under the MX5 (HG04) DTB the write fails at boot.
    # Stub it to a no-op so a hybrid on HG04 doesn't error there. Optional (absent on MX5
    # stock; present in Flex) — stubbed when found. (From the author's backup boot-facts read.)
    "az01-reset-bootcount": False,
    # az01config writes board config to an eMMC partition (11, 4 or 3). On the MX5, partition
    # 3 is U-Boot — writing it could brick the unit. Nothing calls it today, but stub it so a
    # rename/typo can't invoke it, and the Stage 1 gate refuses an image where it is unstubbed
    # (independent v7.0 review addition a). Optional (absent on MX5 stock; present in Flex).
    "az01config": False,
}
# Service stems whose systemd enable link we drop (keep the unit file itself).
# az01-reset-bootcount's enable link is dropped too, so it isn't pulled in at all.
DROP_ENABLE_LINKS = ["touch-fw-update", "az01-reset-bootcount"]
# Services to fully MASK (symlink unit -> /dev/null, plus drop enable links). Empty
# by default. az0x-webserver also links libaz01-prog but imports only open/verify/
# inspect — it cannot write a bootloader by its imports, and disabling it would
# remove the Flex web editor the author wants in the full system. So it is NOT masked by
# default; pass disable_services=["az0x-webserver"] to opt into that extra layer.
DISABLE_SERVICES_DEFAULT: list[str] = []
# The DFU-enter SysEx the controller QML sends; stripped as a second layer.
QML_ASSIGNMENT = "/usr/Evil/Assignments/HG04_Control_Surface_MIDI_1_Device.qml"
DFU_SYSEX_MARK = "1A 72"   # the F0 00 01 05 00 1A 72 00 00 F7 enter-DFU message

_STUB = "#!/bin/sh\n# neutralised by hrpatch: this component is disabled on the MX5 hybrid\nexit 0\n"

def _is(mode, typ):  # mode is full i_mode (octal int)
    return (mode & 0o170000) == typ

def _dbg_script(img, lines):
    slim._run_debugfs_script(img, lines)

def assert_no_rbin(img: str):
    """Fail if ANY *.rbin exists in the image — the controller-flash trigger."""
    meta = slim.capture_metadata(img)
    rbins = [p for p in meta if p.lower().endswith(".rbin")]
    if rbins:
        raise RuntimeError(f"controller firmware present ({len(rbins)} *.rbin) — refusing to "
                           f"build a hybrid that could flash the control surface: {rbins[:10]}")

def _stub_file(img, path, mode):
    tf = tempfile.NamedTemporaryFile("w", suffix=".stub", delete=False, encoding="utf-8", newline="\n")
    try:
        tf.write(_STUB); tf.close()
        # keep it a regular executable owned by root:0
        new_mode = 0o100000 | 0o755
        _dbg_script(img, [f'rm "{path}"', f'write {slim.dq(tf.name)} "{path}"',
                          f'sif "{path}" mode 0{new_mode:o}',
                          f'sif "{path}" uid 0', f'sif "{path}" gid 0'])
    finally:
        os.unlink(tf.name)

def _strip_qml_sysex(img, report):
    meta = slim.capture_metadata(img)
    if QML_ASSIGNMENT not in meta:
        report["qml_sysex"] = "absent (skipped)"
        return
    uid, gid, mode = meta[QML_ASSIGNMENT]
    cat = subprocess.run(["debugfs", "-R", f'cat "{QML_ASSIGNMENT}"', img],
                         capture_output=True, text=True, env=hostos.c_env()).stdout
    lines = cat.splitlines(keepends=True)
    kept = [l for l in lines if DFU_SYSEX_MARK not in l]
    if len(kept) == len(lines):
        report["qml_sysex"] = "no DFU SysEx line found (left unchanged)"
        return
    tf = tempfile.NamedTemporaryFile("w", suffix=".qml", delete=False, encoding="utf-8", newline="\n")
    try:
        tf.write("".join(kept)); tf.close()
        _dbg_script(img, [f'rm "{QML_ASSIGNMENT}"', f'write {slim.dq(tf.name)} "{QML_ASSIGNMENT}"',
                          f'sif "{QML_ASSIGNMENT}" mode 0{mode:o}',
                          f'sif "{QML_ASSIGNMENT}" uid {uid}', f'sif "{QML_ASSIGNMENT}" gid {gid}'])
        report["qml_sysex"] = f"stripped {len(lines)-len(kept)} DFU SysEx line(s)"
    finally:
        os.unlink(tf.name)

def _mask_service(img, unit_path, report):
    """systemd mask: replace the unit file with a symlink to /dev/null so it (and
    anything that pulls it, including socket activation) cannot start. Also drop
    its enable links."""
    meta = slim.capture_metadata(img)
    base = ipath.basename(unit_path)
    # drop any .wants enable links first
    for p, (_u, _g, m) in meta.items():
        if ipath.basename(p) == base and _is(m, 0o120000) and ".wants/" in p:
            _dbg_script(img, [f'rm "{p}"'])
            report["dropped_links"].append(p)
    # replace the unit with a symlink to /dev/null (mask)
    if unit_path in meta:
        _dbg_script(img, [f'rm "{unit_path}"', f'symlink "{unit_path}" /dev/null'])
        report.setdefault("masked", []).append(unit_path)

def neutralize(img: str, disable_services=None) -> dict:
    """Apply every neutralisation to the rootfs image in place. Fail-closed:
    the required stub components must be found, and no *.rbin may remain.
    `disable_services` (default none) masks extra systemd services, e.g.
    ["az0x-webserver"] — see DISABLE_SERVICES_DEFAULT for why that is off."""
    slim._need("debugfs")
    report = {"stubbed": [], "dropped_links": [], "qml_sysex": None,
              "not_stubbed": [], "masked": []}
    meta = slim.capture_metadata(img)

    # 1. stub the dangerous executables (match by basename, anywhere in the tree)
    for stem, required in STUB_COMPONENTS.items():
        hits = [p for p, (_u, _g, m) in meta.items()
                if ipath.basename(p) == stem and _is(m, 0o100000)]
        for p in hits:
            _stub_file(img, p, meta[p][2])
            report["stubbed"].append(p)
        if not hits:
            if required:
                raise RuntimeError(f"expected to neutralise {stem!r} but no such executable was "
                                   f"found in the rootfs — refusing (a rename must not silently "
                                   f"leave it active). Confirm the path and update STUB_COMPONENTS.")
            report["not_stubbed"].append(stem)   # optional + absent — fine

    # 2. drop systemd enable links for services that must not run. Flex may enable a
    #    stem as a .timer (or .socket), not only a .service — e.g. it ships
    #    az01-reset-bootcount.TIMER, which the .service-only match missed (v5.6 review
    #    item 3). Drop every enable link whose basename is this stem with any of the
    #    activation-unit suffixes.
    _DROP_SUFFIXES = (".service", ".timer", ".socket", ".path")
    for stem in DROP_ENABLE_LINKS:
        units = {stem + suf for suf in _DROP_SUFFIXES}
        links = [p for p, (_u, _g, m) in meta.items()
                 if ipath.basename(p) in units and _is(m, 0o120000) and ".wants/" in p]
        for p in links:
            _dbg_script(img, [f'rm "{p}"'])
            report["dropped_links"].append(p)

    # 2b. optionally MASK extra services (default none — see DISABLE_SERVICES_DEFAULT)
    for stem in (disable_services if disable_services is not None else DISABLE_SERVICES_DEFAULT):
        unit = stem if stem.endswith(".service") else stem + ".service"
        meta2 = slim.capture_metadata(img)
        unit_path = next((p for p in meta2 if ipath.basename(p) == unit
                          and not p.endswith(".wants/" + unit)), None)
        _mask_service(img, unit_path or f"/etc/systemd/system/{unit}", report)

    # 3. strip the DFU-enter SysEx line (second layer; best-effort, plain text)
    _strip_qml_sysex(img, report)

    # 4. HARD assertion: no controller firmware anywhere
    assert_no_rbin(img)
    return report
