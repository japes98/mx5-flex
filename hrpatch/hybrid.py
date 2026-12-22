"""
Hybrid-specific build guards and transforms, derived from the author's read of the real
MX5 boot chain (U-Boot 2016.05-inmusic, the stock boot.scr.uimg, the Flex mount
units) and the v5.6 hybrid review. All run in place on an ext4 rootfs image via
debugfs, non-root.

Boot-layout facts (backup read, 2026-12-19):
  * The in-rootfs boot script loads /boot/zImage and /boot/${fdtfile}; ${prefix}
    is tried as "/" first, then "/boot/", and in each U-Boot looks for
    extlinux/extlinux.conf BEFORE boot.scr. A stray extlinux.conf or a loose boot
    file in "/" would silently change what boots — the hybrid must have none.
  * ${fdtfile} resolves to rk3288-az05-hg04.dtb.

Data-sharing facts (v5.6 hybrid review — the overlay-remap approach FAILED):
  * Flex's /etc and /var overlays put their upperdirs on the data partition, AND
    /data/Evil (evil.db, usb.img) is shared with stock too. Rewriting only the
    *.mount upperdir paths (v5.6 `remap_data_overlays`) missed /etc/az01/overlayfs.conf
    (which creates the dirs and clears stock's .work) and all of /data/Evil.
  * The fix (the author's recommendation): mount the data partition at a staging path, make a
    per-hybrid subfolder on it, and BIND that subfolder onto the stock data mountpoint.
    Then EVERY path under the data mountpoint — overlays, Evil, usb.img, evil.db,
    flags — lands in the hybrid subfolder, isolated from stock, with no per-consumer
    rewriting. `remap_data_overlays` is removed in favour of `isolate_data_partition`.
"""
from __future__ import annotations
import os, re, subprocess, tempfile
from . import hostos
from . import ipath
from . import slim

EXPECTED_DTB = "rk3288-az05-hg04.dtb"      # ${fdtfile} on this unit (HG04)
BOARD_OVERLAY = "rk3288-az01b.dtbo"       # applied by the boot script on the revised (az01b) board only

# The data partition is identified by its PARTUUID, NOT by a Type= line: the real
# stock/Flex data mount units have NO Type= (v5.7 review item 1). On the MX5 the unit is
# /etc/systemd/system/media-az01\x2dinternal.mount (Where=/media/az01-internal); on Flex
# it is data.mount (Where=/data); both carry this What=PARTUUID=.
DATA_PARTUUID = "931ad49d-ad59-0849-833a-9bf00af5b60e"

STAGE_MP = "/mnt/az01-data"                # where the raw data partition is mounted aside
HYBRID_NS = "hybrid"                        # subfolder on the data partition, bound onto DATA_MP
BIND_SERVICE = "az01-hybrid-data.service"
BIND_SCRIPT = "/usr/local/sbin/az01-hybrid-data.sh"

# systemd dependency keys that would pull a mount unit back in / order against it
_DEP_KEYS = ("Requires", "Requisite", "Wants", "BindsTo", "PartOf",
             "After", "Before", "RequiresMountsFor")


# ---------------------------------------------------------------- debugfs helpers
def _cat(img, path):
    return subprocess.run(["debugfs", "-R", f'cat "{path}"', img],
                          capture_output=True, text=True, env=hostos.c_env()).stdout

def _exists(img, path):
    out = subprocess.run(["debugfs", "-R", f'stat "{path}"', img],
                         capture_output=True, text=True, env=hostos.c_env()).stdout
    return "File not found" not in out and out.strip() != ""

def _write_file(img, path, text, mode=0o100644, uid=0, gid=0):
    parent = ipath.dirname(path)
    if parent and parent != "/" and not _exists(img, parent):
        _mkdir_p(img, parent)
    tf = tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8", newline="\n")
    try:
        tf.write(text); tf.close()
        lines = ([f'rm "{path}"'] if _exists(img, path) else []) + [
            f'write {slim.dq(tf.name)} "{path}"', f'sif "{path}" mode 0{mode:o}',
            f'sif "{path}" uid {uid}', f'sif "{path}" gid {gid}']
        slim._run_debugfs_script(img, lines)
    finally:
        os.unlink(tf.name)

def _mkdir_p(img, path, mode=0o040755):
    parts, cur = [p for p in path.split("/") if p], ""
    for p in parts:
        cur += "/" + p
        if not _exists(img, cur):
            slim._run_debugfs_script(img, [f'mkdir "{cur}"', f'sif "{cur}" mode 0{mode:o}',
                                           f'sif "{cur}" uid 0', f'sif "{cur}" gid 0'])

def _symlink(img, link, target):
    if _exists(img, link):
        slim._run_debugfs_script(img, [f'rm "{link}"'])
    slim._run_debugfs_script(img, [f'symlink "{link}" "{target}"'])

def _mount_units(meta):
    return [p for p, (_u, _g, m) in meta.items()
            if p.endswith(".mount") and (m & 0o170000) == 0o100000]

# ---------------------------------------------------------------- boot layout gate
def assert_hybrid_boot_layout(img: str):
    """FAIL unless the hybrid rootfs boots the way the real MX5 U-Boot expects:
      * /boot/zImage, /boot/rk3288-az05-hg04.dtb, /boot/boot.scr.uimg AND the az01b board
        overlay /boot/rk3288-az01b.dtbo are present (the boot script applies the overlay on a
        revised MX5; if it is missing that MX5 starts the kernel with the wrong eMMC description);
      * NO extlinux dir/conf in / or /boot (U-Boot prefers it over boot.scr);
      * NO loose boot file (zImage, *.dtb, boot.scr[.uimg]) in / (U-Boot tries "/").

    boot.scr.uimg is required (the author's pre-Stage-1 review, 2026-12-19): with no
    extlinux.conf, U-Boot falls through to /boot/boot.scr.uimg — if the slim step dropped
    it, U-Boot would have nothing to run in /boot and would fail to load the kernel.
    """
    slim._need("debugfs")
    meta = slim.capture_metadata(img)
    paths = set(meta)

    need = ["/boot/zImage", "/boot/" + EXPECTED_DTB, "/boot/boot.scr.uimg", "/boot/" + BOARD_OVERLAY]
    missing = [p for p in need if p not in paths]
    if missing:
        raise RuntimeError(f"hybrid boot layout: missing {missing} — the kernel, the HG04 "
                           f"device tree and the boot script must be at those exact paths "
                           f"(U-Boot loads /boot/zImage + /boot/{EXPECTED_DTB} and, with no "
                           f"extlinux.conf, runs /boot/boot.scr.uimg, which applies /boot/{BOARD_OVERLAY} "
                           f"on a revised az01b board).")

    bad_extlinux = [p for p in paths
                    if p in ("/extlinux", "/boot/extlinux")
                    or (ipath.basename(p) == "extlinux.conf"
                        and ipath.dirname(p) in ("/", "/boot", "/extlinux", "/boot/extlinux"))]
    if bad_extlinux:
        raise RuntimeError(f"hybrid boot layout: an extlinux config/dir is present ({bad_extlinux}) "
                           f"— U-Boot would boot it instead of boot.scr. Remove all extlinux entries "
                           f"from / and /boot.")

    loose = [p for p in paths if ipath.dirname(p) == "/"
             and (ipath.basename(p) in ("zImage", "boot.scr", "boot.scr.uimg")
                  or ipath.basename(p).endswith((".dtb", ".dtbo")))]
    if loose:
        raise RuntimeError(f"hybrid boot layout: boot file(s) present in / ({loose}) — U-Boot tries "
                           f"the '/' prefix before '/boot/', so these would shadow /boot. Keep boot "
                           f"files only in /boot.")


# ---------------------------------------------------------------- data-partition discovery
def _unit_kv(body):
    kv = {}
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            kv.setdefault(k.strip(), []).append(v.strip())
    return kv

def find_data_mount_unit(img: str, partuuid: str = DATA_PARTUUID):
    """Locate the DATA-partition mount unit by its PARTUUID. Returns (unit_path, what,
    where). Matches on `What=PARTUUID=<partuuid>` — NOT on a Type= line, because the real
    stock/Flex data mount units have none (v5.7 review item 1). Fails if zero or more than
    one is found (a masked unit is a symlink with no body, so it won't match — call this
    BEFORE masking)."""
    slim._need("debugfs")
    meta = slim.capture_metadata(img)
    pu = partuuid.lower()
    hits = []
    for unit in _mount_units(meta):
        what = (_unit_kv(_cat(img, unit)).get("What") or [""])[0]
        where = (_unit_kv(_cat(img, unit)).get("Where") or [""])[0]
        if what.lower().replace("partuuid=", "") == pu or pu in what.lower():
            hits.append((unit, what, where))
    if len(hits) != 1:
        raise RuntimeError(f"expected exactly one data-partition mount unit with "
                           f"PARTUUID={partuuid}, found {len(hits)}: {[h[0] for h in hits]}. "
                           f"Confirm the real data mount unit before isolating the data partition.")
    return hits[0]


# ---------------------------------------------------------------- masking + dependency stripping
def mask_unit(img: str, unit_path: str, report: dict):
    """systemd-mask a unit (replace with a symlink to /dev/null so nothing can start or
    pull it) and drop every .wants enable link that references it."""
    meta = slim.capture_metadata(img)
    base = ipath.basename(unit_path)
    for p, (_u, _g, m) in meta.items():
        if ipath.basename(p) == base and (m & 0o170000) == 0o120000 and ".wants/" in p:
            slim._run_debugfs_script(img, [f'rm "{p}"'])
            report.setdefault("dropped_links", []).append(p)
    # Mask via /etc (overrides a copy in /lib); if it's already in /etc, replace it.
    etc_mask = f"/etc/systemd/system/{base}"
    _symlink(img, etc_mask, "/dev/null")
    report.setdefault("masked", []).append(etc_mask)

def _token_matches(tok: str, needles) -> bool:
    for n in needles:
        if tok == n or tok.startswith(n.rstrip("/") + "/"):
            return True
    return False

def strip_dep_references(img: str, needles, report: dict, add_after: str | None = None):
    """Remove references to the data mount from dependency lines in EVERY regular unit
    file. `needles` are the data mount unit basename and its mountpoint. A dependency key
    (Requires=, After=, RequiresMountsFor=, …) often lists SEVERAL values — e.g.
    `RequiresMountsFor=/tmp /media/az01-internal` — so we remove only the matching TOKENS
    and keep the rest (v5.7 review item 6: don't lose the /tmp dependency); a line is
    dropped only if nothing survives. This is what trap 1 requires: overlayfs-setup lists
    the data mount via RequiresMountsFor, so systemd would mount data anyway. Records the
    units that referenced the data mount so the caller can re-order them (add_after)."""
    meta = slim.capture_metadata(img)
    needles = [n for n in needles if n]
    changed, referenced = [], []
    for unit in [p for p in meta
                 if (meta[p][2] & 0o170000) == 0o100000
                 and p.endswith((".service", ".mount", ".target", ".timer", ".socket", ".path"))
                 and ("/systemd/system" in p or "/systemd/user" in p)]:
        body = _cat(img, unit)
        out, hit = [], False
        for line in body.splitlines():
            s = line.strip()
            key = s.split("=", 1)[0].strip() if "=" in s else ""
            if key in _DEP_KEYS and "=" in s and any(n in s for n in needles):
                val = s.split("=", 1)[1]
                kept = [t for t in val.split() if not _token_matches(t, needles)]
                hit = True
                if kept:
                    out.append(f"{key}={' '.join(kept)}")   # keep the survivors (e.g. /tmp)
                continue                                      # else drop the emptied line
            out.append(line)
        if hit:
            uid, gid, mode = meta[unit]
            _write_file(img, unit, "\n".join(out) + "\n", mode=mode, uid=uid, gid=gid)
            changed.append(unit); referenced.append(unit)
    report.setdefault("deps_stripped", []).extend(changed)
    if add_after and referenced:
        for unit in referenced:
            dropin = f"/etc/systemd/system/{ipath.basename(unit)}.d/10-az01-hybrid.conf"
            _mkdir_p(img, ipath.dirname(dropin))
            _write_file(img, dropin,
                        f"[Unit]\nAfter={add_after}\nRequires={add_after}\n")
            report.setdefault("dropins", []).append(dropin)
    return referenced


# ---------------------------------------------------------------- bind isolation (Stage 1 / 0b)
_BIND_SCRIPT_TMPL = """\
#!/bin/sh
# az01-hybrid-data.sh — isolate the hybrid's writable state from stock.
# Mount the raw data partition ASIDE at {stage}, make a per-hybrid subfolder on it,
# and bind that subfolder onto the stock data mountpoint {mp}. Then every path under
# {mp} (overlays, /data/Evil, usb.img, evil.db, flags) lives under {stage}/{ns}, so
# the hybrid can neither read nor corrupt stock's data. Idempotent.
set -eu
STAGE="{stage}"
MP="{mp}"
WHAT="{what}"
NS="{ns}"
mkdir -p "$STAGE"
mountpoint -q "$STAGE" || mount -t ext4 "$WHAT" "$STAGE"
mkdir -p "$STAGE/$NS"
mountpoint -q "$MP" || {{ mkdir -p "$MP"; mount --bind "$STAGE/$NS" "$MP"; }}
"""

_BIND_SERVICE_TMPL = """\
[Unit]
Description=Isolate hybrid data (mount data aside, bind hybrid subfolder onto {mp})
DefaultDependencies=no
Conflicts=umount.target
After=systemd-remount-fs.service {devunit}
Requires={devunit}
Before=local-fs.target umount.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={script}
[Install]
WantedBy=local-fs.target
"""

def _sd_escape_path(path: str) -> str:
    """systemd unit-name escaping for an absolute path (for a .device/.mount unit name)."""
    p = path.strip("/")
    if p == "":
        return "-"
    out = []
    for i, c in enumerate(p):
        if c == "/":
            out.append("-")
        elif c.isalnum() or c == "_":
            out.append(c)
        elif c == "." and i != 0:
            out.append(".")
        else:
            out.append("\\x%02x" % ord(c))
    return "".join(out)

def _partuuid_device_unit(what: str) -> str:
    """The systemd .device unit for a What=PARTUUID=… (so the bind service can wait for
    the kernel to enumerate the partition — v5.7 review item 4)."""
    pu = what.split("=", 1)[1] if "=" in what and what.lower().startswith("partuuid=") else None
    dev = f"/dev/disk/by-partuuid/{pu}" if pu else what
    return _sd_escape_path(dev) + ".device"

def isolate_data_partition(img: str, report: dict | None = None) -> dict:
    """Replace stock's shared data layout with a hybrid-private one (items 1+2):
      1. find the ext4 data mount unit -> (unit, What, Where=DATA_MP);
      2. install az01-hybrid-data.{sh,service}: mount the partition at STAGE_MP, make
         STAGE_MP/hybrid, bind it onto DATA_MP;
      3. MASK the stock data mount unit and STRIP every dependency on it/DATA_MP, so
         nothing pulls the raw partition back onto DATA_MP, and re-point those units to
         run After the bind service.
    After this, all of DATA_MP (overlays + Evil + everything) is the hybrid subfolder."""
    slim._need("debugfs")
    report = report if report is not None else {}
    unit, what, mp = find_data_mount_unit(img)
    report["data_mount_unit"] = unit
    report["data_what"], report["data_mp"] = what, mp

    devunit = _partuuid_device_unit(what)
    report["device_unit"] = devunit
    _write_file(img, BIND_SCRIPT,
                _BIND_SCRIPT_TMPL.format(stage=STAGE_MP, mp=mp, what=what, ns=HYBRID_NS),
                mode=0o100755)
    _write_file(img, f"/etc/systemd/system/{BIND_SERVICE}",
                _BIND_SERVICE_TMPL.format(mp=mp, script=BIND_SCRIPT, devunit=devunit))
    _mkdir_p(img, "/etc/systemd/system/local-fs.target.wants")
    _symlink(img, f"/etc/systemd/system/local-fs.target.wants/{BIND_SERVICE}",
             f"../{BIND_SERVICE}")
    _mkdir_p(img, STAGE_MP)

    mask_unit(img, unit, report)
    # strip deps on the stock data mount unit + its mountpoint, re-point consumers after
    # the bind service (so overlays/Evil start only once DATA_MP is the hybrid subfolder).
    strip_dep_references(img, [ipath.basename(unit), mp], report, add_after=BIND_SERVICE)
    # v5.7 review item 5: a unit that BIND-mounts the data path (What=<DATA_MP>, e.g. Flex's
    # media-az01\\x2dinternal.mount) must run AFTER our bind, or it binds the empty folder.
    meta = slim.capture_metadata(img)
    for u in _mount_units(meta):
        if (meta[u][2] & 0o170000) != 0o100000:
            continue
        if (_unit_kv(_cat(img, u)).get("What") or [""])[0] == mp:
            dropin = f"/etc/systemd/system/{ipath.basename(u)}.d/10-az01-hybrid.conf"
            _mkdir_p(img, ipath.dirname(dropin))
            _write_file(img, dropin, f"[Unit]\nAfter={BIND_SERVICE}\nRequires={BIND_SERVICE}\n")
            report.setdefault("dropins", []).append(dropin)
    return report

def assert_data_isolated(img: str, data_mp: str | None = None, data_unit_base: str | None = None,
                         partuuid: str = DATA_PARTUUID):
    """FAIL unless the data partition is fully isolated into the hybrid subfolder:
      * the specific stock data mount unit (by PARTUUID) is masked (→ /dev/null), and NO
        regular .mount file anywhere still carries `What=PARTUUID=<data>` active (v5.7
        review item 1: don't accept "any masked .mount");
      * the bind service + script are present, bind STAGE/hybrid onto DATA_MP, and wait
        on the partition's .device unit (item 4); the bind service is enabled;
      * NO unit keeps a hard dependency (Requires/BindsTo/RequiresMountsFor) on the data
        mount unit or DATA_MP.
    Because DATA_MP is a bind onto the hybrid subfolder, proving this single choke point
    covers EVERY /data reference, not just the mount units (v5.6 items 1+2)."""
    slim._need("debugfs")
    meta = slim.capture_metadata(img)
    paths = set(meta)
    pu = partuuid.lower()

    if BIND_SCRIPT not in paths or f"/etc/systemd/system/{BIND_SERVICE}" not in paths:
        raise RuntimeError("data isolation: the bind service/script is missing "
                           f"({BIND_SCRIPT}, {BIND_SERVICE}).")
    if f"/etc/systemd/system/local-fs.target.wants/{BIND_SERVICE}" not in paths:
        raise RuntimeError("data isolation: the bind service is not enabled "
                           f"(no local-fs.target.wants/{BIND_SERVICE}).")

    script = _cat(img, BIND_SCRIPT)
    m = re.search(r'MP="([^"]+)"', script)
    mp = data_mp or (m.group(1) if m else None)
    if not mp or "mount --bind" not in script or '"$STAGE/$NS" "$MP"' not in script:
        raise RuntimeError("data isolation: the bind script does not bind STAGE/hybrid onto "
                           "the data mountpoint as expected.")
    # the bind service must wait on the partition's .device unit (item 4)
    svc = _cat(img, f"/etc/systemd/system/{BIND_SERVICE}")
    if ".device" not in svc or "Requires=" not in svc:
        raise RuntimeError("data isolation: the bind service does not Require/After the data "
                           "partition's .device unit — it could mount before the kernel "
                           "enumerates the partition (v5.7 review item 4).")

    # NO regular .mount file may still be an ACTIVE data mount (match by PARTUUID, item 1)
    for unit in [p for p in paths if p.endswith(".mount")
                 and (meta[p][2] & 0o170000) == 0o100000]:
        if pu in _cat(img, unit).lower():
            raise RuntimeError(f"data isolation: {unit} still carries What=PARTUUID={partuuid} "
                               f"active — the real data mount must be masked, not left mountable.")
    # and the SPECIFIC data unit must be masked (not just any .mount)
    if data_unit_base:
        mask = f"/etc/systemd/system/{data_unit_base}"
        if _readlink(img, mask) != "/dev/null":
            raise RuntimeError(f"data isolation: the data mount unit {data_unit_base} is not "
                               f"masked (→ /dev/null).")
    elif not any(p.endswith(".mount") and (meta[p][2] & 0o170000) == 0o120000
                 and _readlink(img, p) == "/dev/null" for p in paths
                 if p.startswith("/etc/systemd/system/")):
        raise RuntimeError("data isolation: no masked data .mount unit found.")

    # no remaining HARD dependency on the data mountpoint path in any unit body
    hard = ("Requires", "Requisite", "BindsTo", "RequiresMountsFor")
    for unit in [p for p in paths
                 if (meta[p][2] & 0o170000) == 0o100000
                 and p.endswith((".service", ".mount", ".target"))
                 and "/systemd/system" in p]:
        for line in _cat(img, unit).splitlines():
            s = line.strip()
            key = s.split("=", 1)[0].strip() if "=" in s else ""
            if key in hard and "=" in s and BIND_SERVICE not in s:
                toks = s.split("=", 1)[1].split()
                if any(_token_matches(t, [mp]) for t in toks):
                    raise RuntimeError(f"data isolation: {unit} still has a hard dependency on the "
                                       f"data mountpoint ({s!r}) — it would pull the raw data mount "
                                       f"back in. Strip it (strip_dep_references).")

def _readlink(img, path):
    out = subprocess.run(["debugfs", "-R", f'stat "{path}"', img],
                         capture_output=True, text=True, env=hostos.c_env()).stdout
    m = re.search(r"Fast link dest:\s*\"([^\"]+)\"", out)
    if m:
        return m.group(1)
    m = re.search(r"Fast link dest:\s*(\S+)", out)
    return m.group(1) if m else None
