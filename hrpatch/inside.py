"""
"Inside the MX5 drive": the computer's part.

Flex Prime keeps its own files in a drive of its own. That drive can live in two places:

  Alongside  an image file next to the original firmware's own USB drive, on the MX5's internal
             storage. Made by the MX5 at Flex's first start; 48 to 256 MB, whatever is free there.
  Inside     one file, FLEX/FLEX.IMG, INSIDE the original firmware's own USB drive. Made here, by
             the computer, through the original firmware's own USB Transfer. The MX5 then reads
             where that file's pieces are and uses them directly (hrpatch/assets/az01-hybrid-inside.sh),
             without ever mounting the original drive for writing.

What this module does to the MX5's own drive, and nothing else:
  * reads it (storage numbers, the backup), from a READ-ONLY mount where the computer can make one;
  * for Inside: makes the folder FLEX and the one file FLEX/FLEX.IMG, marks both hidden, removes
    the housekeeping files the computer's own system adds to any drive it mounts, and ejects;
  * renames FLEX.IMG <-> FLEX.OLD when the user switches mode (nothing is moved or erased);
  * deletes the FLEX folder only when the user chooses that after a Revert.
It never touches any other file or folder there. Nothing here is logged by name: counts and sizes
only (a list of files that could not be backed up is saved next to the backup, on this computer).

Every system command goes through one runner, so the tests drive all three platforms with fakes.
What was run on a real Mac, a real Windows PC and a real MX5 is said in the report, not here.
"""
from __future__ import annotations
import os, sys, json, time, struct, shutil, hashlib, subprocess

MIB = 1048576
FOLDER, FILE, OLD_FILE = "FLEX", "FLEX.IMG", "FLEX.OLD"       # capitals: plain 8.3 names on FAT
STOCK_VIDPID = "0763:5016"                # the original firmware's USB Transfer (stock 2.7)
STAMP = b"MX5FLEX\0"                      # each 512-byte sector of a new file: STAMP + its index
SECTOR = 512
MIN_MIB = 64                              # the MX5 refuses a smaller file (az01-hybrid-inside.sh)
SIZES_MIB = (256, 512, 1024, 1536, 2048)
SUGGEST_CAP_MIB = 1024                    # the size preselected, when it fits
KEEP_FREE_MIB = 200                       # always left free in the MX5's own drive, for the MX5
ALONGSIDE_MIN_MIB, ALONGSIDE_MAX_MIB = 48, 256        # diagnose.USB_MIN_MIB / USB_CAP_MIB (a test holds them equal)
ALONGSIDE_ENOUGH_MIB = 256                # Alongside is recommended when it gives this much
# Below this an Alongside drive is tight. Flex Prime 5.2.0's first start puts 26.5 MiB of factory
# content on a new drive (measured from its image: presets, the practice track, impulse responses,
# models), and exFAT takes 3 MiB: a 48 MB drive starts with about 18 MB free. One tester could not
# save a rig on such a drive until the demo song and models were deleted (about 12 to 15 MB more).
# From 80 MB up a new drive starts with 50 MB free. The number where saving starts to fail is not
# known exactly; this is a warning, not a limit.
ALONGSIDE_SMALL_MIB = 80
# ---- the data partition behind the MX5's own drive
# The MX5's own drive is an image file on the MX5's data partition. Most MX5s have that file
# fully allocated: writing into the drive then takes no new space on the partition. Older MX5s
# have it only partly allocated (sparse): every block the computer writes into the drive's empty
# space becomes a real block on the data partition, one for one. If the partition filled up
# while FLEX.IMG is written, the original firmware's write would fail half way, and Flex Prime
# also needs room there for its own files. So the size of a new Flex drive is limited by BOTH:
#
#     FAT limit   = empty space in the MX5's own drive - KEEP_FREE_MIB
#     data limit  = free space on the data partition
#                   - ALONGSIDE_MAX_MIB if no Alongside drive exists there yet (the MX5 may still make one)
#                   - DATA_KEEP_FREE_MIB (always left free there: Flex Prime's own files and a margin)
#     largest new Flex drive = min(FAT limit, data limit)
#
# The data limit does not apply when the drive's file is fully allocated, or when even filling
# every unallocated block of it would stay inside the data limit. The numbers come from a
# hardware test of the last 30 days (HINT_FILE). Without one the computer cannot see the
# partition, so the WORST case is assumed: a sparse file that holds just what the FAT uses, on a
# partition of DATA_PARTITION_MIB, with an Alongside drive still to come and DATA_OTHER_MIB for
# everything else there. The app then says that a hardware test gives the exact number.
DATA_KEEP_FREE_MIB = 600
DATA_PARTITION_MIB = 3168108 // 1024      # the MX5's data partition (KiB as the hardware test reports it)
DATA_OTHER_MIB = 480                      # worst-case allowance: about 180 MB the filesystem keeps back + 300 MB of other files
FULL_SLACK_MIB = 4                        # "fully allocated" within this much
SYNC_EVERY = 16 * MIB                     # the write is pushed to the MX5 this often, so the timing is real
HINT_FILE = "storage-hint.json"           # what the last hardware test said Alongside would get
HINT_MAX_AGE_S = 30 * 86400

# What a computer's own system adds to a drive it mounts. Never the MX5's, never the user's.
JUNK_EXACT = (".fseventsd", ".Spotlight-V100", ".Trashes", ".TemporaryItems", ".DS_Store",
              ".DocumentRevisions-V100", "System Volume Information", "$RECYCLE.BIN")
LEFT_BEHIND = {
    "darwin": "Left on the MX5's drive by macOS: nothing is expected to stay. The hidden\n"
              "folders macOS adds to every drive it opens (.fseventsd, .Spotlight-V100,\n"
              ".Trashes) were removed.",
    "win32": "Left on the MX5's drive by Windows: the hidden folder \"System Volume\n"
             "Information\" may stay. Windows makes it and does not let an app remove\n"
             "it. The MX5 ignores it.",
    "linux": "Left on the MX5's drive by Linux: nothing.",
}


class InsideError(Exception):
    """A problem with a plain message; the MX5's own files are as they were."""


def _is_junk(name):
    return name in JUNK_EXACT or name.startswith("._")


def _platform():
    if sys.platform == "darwin":
        return "darwin"
    return "win32" if (os.name == "nt" or sys.platform == "cygwin") else "linux"


def _call(argv, timeout=120):
    """Run a system tool quietly with untranslated output. Returns (exit code, stdout text);
    (None, "") when it could not be run at all."""
    from . import hostos
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000          # CREATE_NO_WINDOW
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                           env=hostos.c_env(), **kw)
        return p.returncode, (p.stdout or b"").decode("utf-8", "replace")
    except Exception:
        return None, ""


# --------------------------------------------------------------------------- the drive, per platform
class Drive:
    """One mounted volume of the MX5's own drive. `dev` is the volume's device (None when only the
    mount point is known), `disk` the whole disk."""
    def __init__(self, mount, dev=None, disk=None):
        self.mount, self.dev, self.disk = mount, dev, disk


class Volumes:
    """Finds the MX5's own drive and mounts, unmounts and ejects it with the system's own tools,
    with no administrator rights. `call` and `disks` are replaceable for the tests."""

    def __init__(self, platform=None, call=_call, disks=None, gui=False, exists=os.path.exists):
        self.platform = platform or _platform()
        self._call, self._disks, self._gui, self._exists = call, disks, gui, exists
        self.notes = []                   # plain facts for the log: which way a step went

    # ---- finding
    def _candidates(self):
        if self._disks is None:
            from . import diagnose
            self._disks = diagnose._default_disks(gui=self._gui)
        try:
            return self._disks.candidates()
        except Exception:
            return []

    def find(self):
        """Every mounted volume that is the MX5's own drive: by the USB identity of the original
        firmware's USB Transfer first, else by the drive's name and folders (sounds_backup)."""
        found = []
        for c in self._candidates():
            if (c.get("vidpid") or "").lower() != STOCK_VIDPID:
                continue
            for v in c.get("volumes") or []:
                if v.get("mount"):
                    found.append(Drive(v["mount"], v.get("dev") or None, c.get("id")))
        if found:
            return found
        from . import sounds_backup
        return [Drive(p) for p in sounds_backup.find_headrush_drives()]

    def _mount_of(self, drive):
        """Where the system has `drive` mounted now, or None."""
        if not drive.dev:
            return drive.mount if self._exists(drive.mount) else None
        for c in self._candidates():
            for v in c.get("volumes") or []:
                if v.get("dev") == drive.dev:
                    return v.get("mount") or None
        return None

    # ---- mounting
    def can_remount(self, drive):
        return bool(drive.dev) and self.platform in ("darwin", "linux")

    def unmount(self, drive):
        """Unmount the volume. True only when the system said it did AND it is no longer mounted:
        that is a clean unmount (the filesystem is marked clean as part of it)."""
        if not drive.dev:
            return False
        if self.platform == "darwin":
            rc, _ = self._call(["diskutil", "unmount", drive.dev])
        elif self.platform == "linux":
            rc, _ = self._call(["udisksctl", "unmount", "-b", drive.dev])
        else:
            return False
        ok = rc == 0 and self._mount_of(drive) is None
        self.notes.append(f"unmount: {'clean' if ok else 'failed'}")
        return ok

    def mount(self, drive, readonly):
        """Mount the (unmounted) volume, read-only or for writing. On macOS out of the Finder's
        sight (nobrowse), so that Spotlight and the Finder leave it alone. Returns the mount point
        or None."""
        if not drive.dev:
            return None
        if self.platform == "darwin":
            ro = ["readOnly"] if readonly else []
            rc, _ = self._call(["diskutil", "mount"] + ro + ["nobrowse", drive.dev])
            if rc != 0:                   # an older diskutil without "nobrowse"
                rc, _ = self._call(["diskutil", "mount"] + ro + [drive.dev])
                self.notes.append("mount: without nobrowse")
        elif self.platform == "linux":
            rc, _ = self._call(["udisksctl", "mount", "-b", drive.dev] + (["-o", "ro"] if readonly else []))
        else:
            return None
        where = self._mount_of(drive) if rc == 0 else None
        self.notes.append(f"mount {'read-only' if readonly else 'for writing'}: {'ok' if where else 'failed'}")
        if where:
            drive.mount = where
        return where

    def remount(self, drive, readonly):
        """Unmount and mount again in the wanted way. Returns the mount point, or None when this
        computer cannot do that without administrator rights (Windows) or a step failed; the
        volume is then mounted as the system had it, if it can be."""
        if not self.can_remount(drive):
            return None
        if not self.unmount(drive):
            return None
        where = self.mount(drive, readonly)
        if where is None and readonly:
            self.mount(drive, False)
        return where

    def eject(self, drive):
        """Unmount cleanly and let go of the disk. True when the volume is gone afterwards."""
        if self.platform == "darwin" and drive.dev:
            ok = self._mount_of(drive) is None or self.unmount(drive)
            if ok and drive.disk:
                self._call(["diskutil", "eject", drive.disk])
            return ok
        if self.platform == "linux" and drive.dev:
            return self._mount_of(drive) is None or self.unmount(drive)
        if self.platform == "win32" and drive.mount:
            letter = drive.mount[:2]
            if len(letter) == 2 and letter[1] == ":" and letter[0].isalpha():
                ps = ("$d=(New-Object -ComObject Shell.Application).Namespace(17).ParseName('%s');"
                      "if($d){$d.InvokeVerb('Eject')}" % letter)
                self._call(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=60)
                for _ in range(20):
                    if not self._exists(drive.mount):
                        self.notes.append("eject: clean")
                        return True
                    time.sleep(0.5)
            self.notes.append("eject: not confirmed")
        return False

    # ---- attributes
    def hide(self, path):
        """Mark a file or folder hidden (and system, where the computer can). True when it took."""
        try:
            if self.platform == "darwin":
                return self._call(["chflags", "hidden", path])[0] == 0
            if self.platform == "win32":
                return self._call(["attrib", "+h", "+s", path])[0] == 0
            return _linux_fat_attrs(path, add=0x02 | 0x04)
        except Exception:
            return False


def _linux_fat_attrs(path, add):
    """Linux: set FAT attribute bits (hidden 0x02, system 0x04) with the filesystem's own ioctl."""
    import fcntl
    GET, SET = 0x80047210, 0x40047211             # FAT_IOCTL_GET_ATTRIBUTES / FAT_IOCTL_SET_ATTRIBUTES
    fd = os.open(path, os.O_RDONLY)
    try:
        buf = bytearray(4)
        fcntl.ioctl(fd, GET, buf)
        cur = struct.unpack("<I", buf)[0]
        fcntl.ioctl(fd, SET, struct.pack("<I", cur | add))
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- storage numbers
def read_hint(build_dir, now=time.time):
    """What the last hardware test on this computer (at most 30 days ago) said, or None:
    {"alongside_mib": what Flex would get Alongside,
     "data_free_mib", "stock_alloc_mib", "stock_size_mib", "alongside_present": the data partition's
     free space, how much of the MX5's own drive file is really allocated and its full size, and
     whether an Alongside drive is already there; these four are None in a hint from before they
     were recorded}."""
    try:
        with open(os.path.join(build_dir, HINT_FILE), encoding="utf-8") as f:
            d = json.load(f)
        mib, when = int(d["alongside_mib"]), float(d["when"])
    except Exception:
        return None
    if not (0 <= mib <= ALONGSIDE_MAX_MIB) or not (0 <= now() - when <= HINT_MAX_AGE_S):
        return None
    out = {"alongside_mib": mib, "data_free_mib": None, "stock_alloc_mib": None, "stock_size_mib": None, "alongside_present": None}
    try:
        free, alloc, size = int(d["data_free_mib"]), int(d["stock_alloc_mib"]), int(d["stock_size_mib"])
        if 0 <= free < 10 ** 7 and 0 <= alloc < 10 ** 7 and 0 < size < 10 ** 7:
            out.update(data_free_mib=free, stock_alloc_mib=alloc, stock_size_mib=size, alongside_present=bool(d.get("alongside_present")))
    except Exception:
        pass
    return out


def write_hint(build_dir, report, now=time.time):
    """Remember, on this computer, what a hardware-test report says about space: what Flex would
    get Alongside, the data partition's free space, how much of the MX5's own drive file is
    allocated, and whether an Alongside drive exists. Numbers only; nothing that names the MX5
    or its owner."""
    try:
        verdict, _free, usb = report.space()
        if verdict not in ("ok", "reuse", "blocked"):
            return False
        d = {"alongside_mib": int(usb or 0), "when": int(now())}
        r = report.results
        def num(key):
            v = r.get(key) or ""
            return int(v) if v.isdigit() and len(v) < 14 else None
        free, alloc, size = num("data_free_kb"), num("stock_usb_img_kb"), num("stock_usb_img_bytes")
        if r.get("stock_usb_img") == "yes" and None not in (free, alloc, size) and size > 0:
            d.update(data_free_mib=free // 1024, stock_alloc_mib=alloc // 1024, stock_size_mib=size // MIB,
                     alongside_present=(r.get("usb_img") == "yes"))
        with open(os.path.join(build_dir, HINT_FILE), "w", encoding="utf-8") as f:
            json.dump(d, f)
        # the report also says whether a Flex drive is inside the MX5's drive
        fx, mib = r.get("inside_flex_img"), num("inside_mib")
        if fx == "yes":
            note_inside(build_dir, mib or known_inside(build_dir) or 1, now=now)
        elif fx in ("no-folder", "no-drive"):
            note_inside(build_dir, 0)
        return True
    except Exception:
        return False


# ---- does a Flex drive exist inside the MX5's drive? What this computer has reason to think.
# After a Revert the app asks about the FLEX folder only when it knows of one: from the install's
# own storage step (it made, kept or set one aside), or from a hardware test's report. The note
# is one number in the build folder; nothing that names the MX5 or its owner.
INSIDE_NOTE = "inside-drive.json"


def note_inside(build_dir, mib, now=time.time):
    """Remember that a Flex drive of `mib` MB is inside the MX5's drive; 0 or None forgets it."""
    try:
        path = os.path.join(build_dir, INSIDE_NOTE)
        if not mib or mib < 0:
            if os.path.exists(path):
                os.remove(path)
            return True
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"mib": int(mib), "when": int(now())}, f)
        return True
    except Exception:
        return False


def known_inside(build_dir):
    """The size in MB of the Flex drive this computer knows to be inside the MX5's drive, or None."""
    try:
        with open(os.path.join(build_dir, INSIDE_NOTE), encoding="utf-8") as f:
            mib = int(json.load(f)["mib"])
        return mib if 0 < mib < 10 ** 6 else None
    except Exception:
        return None


class Storage:
    """The numbers of the storage step, all in MB (whole MiB)."""
    def __init__(self, total, free, flex=0, old=0, alongside=None, flex_bad=False, hint=None):
        if hint is not None and alongside is None:
            alongside = hint.get("alongside_mib")
        self.total, self.free, self.flex, self.old, self.alongside = total, free, flex, old, alongside
        self.hint = hint if hint and hint.get("data_free_mib") is not None else None      # the data partition's numbers, when known
        self.flex_bad = flex_bad          # a FLEX.IMG the MX5 would refuse: unfinished, or not whole MB
        self.mx5_files = max(0, total - free - flex - old)

    @property
    def fat_max(self):
        """The FAT limit: the largest new Flex drive that still leaves KEEP_FREE_MIB in the MX5's
        own drive. An existing one's space counts as free: a new one replaces it."""
        return max(0, self.free + self.flex + self.old - KEEP_FREE_MIB)

    def data_limit(self):
        """The data limit (see the formula at DATA_KEEP_FREE_MIB): (MB or None for "does not
        apply", how it is known: "full" = the drive's file is fully allocated, "exact" = from a
        hardware test, "estimate" = worst case, no hardware test)."""
        if self.hint:
            holes = self.hint["stock_size_mib"] - self.hint["stock_alloc_mib"]
            if holes <= FULL_SLACK_MIB:
                return None, "full"
            # files copied to the MX5 since that test took real blocks too: at least what the FAT
            # now uses beyond what was allocated then
            since = max(0, (self.total - self.free) - self.hint["stock_alloc_mib"])
            limit = (self.hint["data_free_mib"] - since - (0 if self.hint["alongside_present"] else ALONGSIDE_MAX_MIB)
                     - DATA_KEEP_FREE_MIB)
            if holes <= limit:                       # every unallocated block could fill and the margin would hold
                return None, "exact"
            return max(0, limit), "exact"
        fat_used = max(0, self.total - self.free)    # what a sparse drive file holds at least
        free = DATA_PARTITION_MIB - DATA_OTHER_MIB - fat_used - ALONGSIDE_MAX_MIB
        return max(0, free - DATA_KEEP_FREE_MIB), "estimate"

    @property
    def inside_max(self):
        """min(FAT limit, data limit): the largest new Flex drive offered."""
        limit, _how = self.data_limit()
        return self.fat_max if limit is None else min(self.fat_max, limit)

    def limited_by_data(self):
        """"exact" or "estimate" when the data limit takes a size away that the FAT limit allows."""
        limit, how = self.data_limit()
        if limit is None:
            return None
        fat = [x for x in SIZES_MIB if x <= self.fat_max] or ([self.fat_max] if self.fat_max >= MIN_MIB else [])
        return how if fat and (not self.sizes() or self.sizes()[-1] < fat[-1]) else None

    def sizes(self):
        fit = [s for s in SIZES_MIB if s <= self.inside_max]
        if not fit and self.inside_max >= MIN_MIB:
            fit = [self.inside_max]
        return fit

    def suggested(self):
        fit = [s for s in self.sizes() if s <= SUGGEST_CAP_MIB] or self.sizes()[:1]
        return fit[-1] if fit else None

    def recommend(self):
        """"alongside" when that is known to give enough; otherwise "inside" when a Flex drive
        fits there and is larger than what Alongside is known (or guaranteed) to give."""
        if self.flex and not self.flex_bad:
            return "inside"
        if self.alongside is not None and self.alongside >= ALONGSIDE_ENOUGH_MIB:
            return "alongside"
        best = self.suggested()
        floor = self.alongside if self.alongside is not None else ALONGSIDE_MIN_MIB
        return "inside" if best and best > floor else "alongside"


def measure(mount, hint=None):
    """Read the drive's numbers from its mounted volume. Reads only."""
    u = shutil.disk_usage(mount)
    def size(name):
        try:
            return os.path.getsize(os.path.join(mount, FOLDER, name))
        except OSError:
            return 0
    flex = size(FILE)
    bad = bool(flex) and (flex % MIB != 0 or flex < MIN_MIB * MIB)
    if not flex and os.path.exists(os.path.join(mount, FOLDER, FILE)):
        flex, bad = 1, True                         # an empty file: counted as 1 MB, and refused
    return Storage(u.total // MIB, u.free // MIB, -(-flex // MIB), -(-size(OLD_FILE) // MIB), flex_bad=bad, hint=hint)


def indicator(st, width=40):
    """The storage indicator as plain lines: a bar and what each part is."""
    total = max(1, st.total)
    a = min(width, round(width * st.mx5_files / total))
    b = min(width - a, round(width * (st.flex + st.old) / total))
    lines = [f"MX5's own drive, {st.total} MB:",
             "[" + "#" * a + "F" * b + "." * (width - a - b) + "]",
             f"  # MX5 files      {st.mx5_files} MB"]
    if st.flex:
        lines.append(f"  F Flex drive     {st.flex} MB (" + ("unfinished: it has to be made again)" if st.flex_bad else "already inside)"))
    if st.old:
        lines.append(f"  F old Flex drive {st.old} MB (inside, not in use)")
    lines.append(f"  . empty space    {st.free} MB")
    lines.append("What Flex Prime would get for its own files:")
    if st.alongside is None:
        lines.append(f"  Alongside  {ALONGSIDE_MIN_MIB} to {ALONGSIDE_MAX_MIB} MB. It depends on free space this computer")
        lines.append("             can't see from here; the hardware test tells you exactly.")
    elif st.alongside <= 0:
        lines.append("  Alongside  not enough room (from your last hardware test)")
    else:
        lines.append(f"  Alongside  {st.alongside} MB (from your last hardware test)")
    if st.flex and not st.flex_bad:
        lines.append(f"  Inside     {st.flex} MB (the Flex drive that is already there)")
    elif st.sizes():
        lines.append(f"  Inside     up to {st.sizes()[-1]} MB, you choose ({st.suggested()} MB suggested)")
    elif st.fat_max < MIN_MIB:
        lines.append(f"  Inside     not possible: the MX5's own drive has too little empty space "
                     f"(needs {MIN_MIB + KEEP_FREE_MIB} MB)")
    else:
        lines.append("  Inside     not possible: too little free space on the MX5's internal storage")
    how = st.limited_by_data()
    if how == "exact":
        lines.append("  The MX5 drive's space is only partly reserved (from your last hardware")
        lines.append(f"  test): Inside uses real free space on the MX5, and {DATA_KEEP_FREE_MIB} MB stay free there.")
    elif how == "estimate":
        lines.append("  On older MX5s the drive's space is only partly reserved, and Inside then")
        lines.append("  uses real free space on the MX5. This computer can't see which it is, so")
        lines.append("  the sizes assume that case. The hardware test gives the exact number.")
    return lines


# --------------------------------------------------------------------------- backup (reads only)
def back_up(ui, mount, dest_parent, *, now=time.time):
    """Copy every file of the MX5's own drive (not the Flex drive file, not the computer's own
    housekeeping files) to a new folder on this computer, then check the copy: the number of
    files, the total size, and every file's checksum against the drive. Returns (path, count, MB)
    or None when no complete backup was saved. Names are never shown or logged: a list of what
    failed is saved on this computer, beside the backup."""
    from . import sounds_backup as SB
    dest_parent = dest_parent or os.path.expanduser("~")
    while True:
        rels, total, scan_errors = SB.plan_copy(mount)
        rels = [r for r in rels if r.replace("\\", "/").split("/")[0] != FOLDER]
        total = 0
        for r in rels:
            try:
                total += os.path.getsize(os.path.join(mount, r))
            except OSError:
                pass
        if not rels and not scan_errors:
            ui.say("  The MX5's drive has no files, so there is nothing to back up.")
            return None
        try:
            free = shutil.disk_usage(dest_parent).free
        except OSError:
            free = None
        if free is not None and free < total + SB.HEADROOM_BYTES:
            ui.say(f"  There isn't enough free space on this computer for the backup "
                   f"({free // MIB} MB free, about {(total + SB.HEADROOM_BYTES) // MIB} MB needed).")
            if ui.ask_word(ui.t('  Free up some space, then type "retry", or "skip": ',
                                "  Free up some space, then retry, or skip? "), ["retry", "skip"]) == "skip":
                return None
            continue
        final = SB.unique_backup_dir(dest_parent)
        tmp = final + ".partial"
        if os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        n, start = len(rels), now()
        def progress(word):
            def show(done, tot):
                ui.status(f"  {word} ... {done} of {tot}")
            return show
        failed = SB.copy_tree(mount, tmp, rels, progress=progress("Copying your files"))
        mismatched = SB.verify_tree(mount, tmp, rels, progress=progress("Checking the copy"))
        ui._clear_status()
        copied, copied_bytes = 0, 0
        for dirpath, _dirs, files in os.walk(tmp):
            for fn in files:
                copied += 1
                try:
                    copied_bytes += os.path.getsize(os.path.join(dirpath, fn))
                except OSError:
                    pass
        bad = sorted(set(scan_errors) | set(failed) | set(mismatched))
        el = int(now() - start)
        if not bad and copied == n and copied_bytes == total:
            os.replace(tmp, final)
            ui.say(f"  Backed up {n} files, {-(-total // MIB)} MB, in {el // 60}:{el % 60:02d}. "
                   + ui.green("The number of files, the sizes and the checksums all match."))
            _say_private(ui, f"  Saved to: {final}", "  Saved to the backup folder.")
            return final, n, -(-total // MIB)
        listing = os.path.join(dest_parent, "MX5 Backup - not copied.txt")
        try:
            with open(listing, "w", encoding="utf-8") as f:
                f.write("\n".join(bad) + "\n")
        except OSError:
            listing = None
        shutil.rmtree(tmp, ignore_errors=True)
        ui.say("  " + ui.red(f"The backup is not complete: {len(bad) or abs(n - copied)} of {n} files or folders "
                             "could not be copied or did not match."))
        if listing:
            _say_private(ui, f"  Which ones: {listing}", "  A list of them was saved on this computer.")
        if ui.ask_word(ui.t('  Type "retry" to copy again, or "skip" to go on without a backup: ',
                            "  Retry, or go on without a backup? "), ["retry", "skip"]) == "skip":
            ui.say("  No backup was saved.")
            return None


def _say_private(ui, shown, logged):
    """Say a line that holds a path on this computer: the screen gets it, the log gets `logged`."""
    logger, ui.logger = getattr(ui, "logger", None), None
    try:
        ui.say(shown)
    finally:
        ui.logger = logger
    if logger:
        logger.write(logged)


# --------------------------------------------------------------------------- the Flex drive file
def stamped(first_sector, sectors):
    """`sectors` new sectors, each STAMP + its own index (little-endian u64) + zeros. A new file
    full of zeros would hash the same wherever its pieces were read from; with this, the MX5's
    comparison of the file against its map (hrpatch/assets/az01-hybrid-inside.sh) means something
    from the first start on."""
    b = bytearray(sectors * SECTOR)
    for s in range(sectors):
        struct.pack_into("<8sQ", b, s * SECTOR, STAMP, first_sector + s)
    return bytes(b)


def clean_junk(mount):
    """Remove the computer's own housekeeping files from the top folder of the MX5's drive and
    from FLEX. Returns (removed, left): two counts. Nothing else is looked at or touched."""
    removed = left = 0
    for folder in (mount, os.path.join(mount, FOLDER)):
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if not _is_junk(name):
                continue
            p = os.path.join(folder, name)
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
                removed += 1
            except OSError:
                left += 1
    return removed, left


def top_names(mount):
    """The names in the drive's top folder, without the computer's housekeeping files and without
    FLEX. Compared before and after; never shown or logged."""
    try:
        return sorted(n for n in os.listdir(mount) if not _is_junk(n) and n != FOLDER)
    except OSError:
        return None


def write_file(mount, mib, *, progress=None, now=time.time, fsync=os.fsync):
    """Make FLEX/FLEX.IMG, `mib` MB, stamped. Pushed to the MX5 every SYNC_EVERY bytes, so the
    time is the real time. progress(done bytes, total bytes, seconds so far). Returns the seconds
    it took. An unfinished file is removed."""
    if mib < MIN_MIB:
        raise InsideError(f"a Flex drive must be at least {MIN_MIB} MB.")
    folder = os.path.join(mount, FOLDER)
    path = os.path.join(folder, FILE)
    os.makedirs(folder, exist_ok=True)
    total, done, start = mib * MIB, 0, now()
    try:
        with open(path, "wb", buffering=0) as f:
            if sys.platform == "darwin":
                try:
                    import fcntl
                    fcntl.fcntl(f.fileno(), 48, 1)            # F_NOCACHE: straight to the drive
                except Exception:
                    pass
            while done < total:
                f.write(stamped(done // SECTOR, MIB // SECTOR))
                done += MIB
                if done % SYNC_EVERY == 0 or done == total:
                    fsync(f.fileno())
                    if progress:
                        progress(done, total, now() - start)
    except BaseException:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    return now() - start


def check_file(mount, mib):
    """The file as the computer reads it back: its size, and the stamps of its first and last MB."""
    path = os.path.join(mount, FOLDER, FILE)
    try:
        if os.path.getsize(path) != mib * MIB:
            return False
        with open(path, "rb") as f:
            first = f.read(MIB)
            f.seek((mib - 1) * MIB)
            last = f.read(MIB)
    except OSError:
        return False
    per = MIB // SECTOR
    return first == stamped(0, per) and last == stamped((mib - 1) * per, per)


def time_words(seconds):
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


# --------------------------------------------------------------------------- the storage step
SKIP_WORD = "Skip, install Alongside"
EXPLAIN = (
    "Flex Prime keeps its own files (NAM captures, IRs, songs) in a drive of its",
    "own. There are two places for it. Neither changes your MX5's own files:",
    "",
    "  Alongside  next to the MX5's own drive. Nothing to do now: the MX5 makes it",
    f"             at Flex Prime's first start, {ALONGSIDE_MIN_MIB} to {ALONGSIDE_MAX_MIB} MB, as much as is free.",
    "  Inside     in the empty space of the MX5's own drive, as one hidden file.",
    "             You choose the size. Made now, over the MX5's USB Transfer.",
    "",
    "To look at the space on your MX5 and back up its files:",
    "  1. Start the MX5 normally (the original firmware) and connect USB.",
    "  2. Open USB Transfer on the MX5.",
)
UNPLUG_EARLY = (
    "Why wait: if the cable is pulled before the eject has finished, the MX5's",
    "drive is left marked \"not closed properly\" and the Flex drive file may be",
    "incomplete. Flex Prime never uses a Flex drive it can't fully trust: at its",
    "start it says why on the MX5's screen and uses Alongside instead. To fix",
    "it: tap Sync (the original firmware then checks its drive), and do this",
    "storage step again before you install. If Flex Prime is already installed:",
    "Revert, then Upgrade again.",
)
SWITCH_TO_INSIDE = (
    "If Flex Prime was on this MX5 before with its drive Alongside, that drive",
    "stays where it is, with its files, but is not used while Inside is. Nothing",
    "is moved for you. To take files across: in Flex Prime, connect USB and copy",
    "them to this computer first; after the install, copy them back.",
)
SWITCH_TO_ALONGSIDE = (
    "The Flex drive inside the MX5's drive stays there, with its files, renamed",
    "to FLEX/FLEX.OLD so Flex Prime no longer uses it. Nothing is moved for you.",
    "To take files across: in Flex Prime, connect USB and copy them to this",
    "computer BEFORE you switch; after the install, copy them back. To get the",
    "space back later, delete the FLEX folder (Revert offers that).",
)


def _find_one(ui, vols, *, give_up_after=60.0, poll=2.0, sleep=time.sleep, now=time.time):
    """Wait for exactly one MX5 drive. Returns it, or None after a minute."""
    start, told = now(), False
    while True:
        found = vols.find()
        if len(found) == 1:
            ui._clear_status()
            ui.say("  Looking for the MX5's drive ... " + ui.green("found."))
            return found[0]
        if len(found) > 1 and not told:
            told = True
            ui.say("  I can see more than one HeadRush drive. Please connect only the MX5.")
        el = now() - start
        if el > give_up_after:
            ui._clear_status()
            return None
        ui.status(f"  Looking for the MX5's drive ... {int(el) // 60}:{int(el) % 60:02d}")
        sleep(poll)


def _eject_and_sync(ui, vols, drive, *, sleep=time.sleep, now=time.time, wrote=False):
    """Eject the drive from here, confirm it is gone, and only then send the user to the MX5."""
    ui.say("")
    ui.say("  Ejecting the MX5's drive. " + ui.bold("Don't touch the MX5 or the cable yet."))
    if wrote:
        for line in UNPLUG_EARLY:
            ui.say("  " + line)
    if vols.eject(drive):
        ui.say("  Ejecting the MX5's drive ... " + ui.green("done, it was closed cleanly."))
    else:
        ui.say("  I couldn't eject it from here. " + ui.bold("Please eject the HeadRush drive on this computer."))
        start = now()
        while vols._exists(drive.mount):
            el = int(now() - start)
            ui.status(f"  Waiting for the HeadRush drive to be ejected ... {el // 60}:{el % 60:02d}")
            sleep(1.0)
        ui._clear_status()
        ui.say("  Waiting for the HeadRush drive to be ejected ... " + ui.green("done."))
    ui.say("  Now, on the MX5: " + ui.bold("tap Sync and wait until it has finished."))
    ui.ask_word(ui.t('  Type "synced" when it has finished: ', "  Has Sync finished? "),
                ["synced"])


def _size_choice(ui, st):
    """The size of a new Flex drive: the suggested one is first and marked."""
    sizes, best = st.sizes(), st.suggested()
    if len(sizes) == 1:
        return sizes[0]
    words = {(f"{s} MB (suggested)" if s == best else f"{s} MB"): s for s in [best] + [s for s in sizes if s != best]}
    if ui.in_app:
        return words[ui.ask_word("  How large should the Flex drive be? ", list(words))]
    ui.say("  Sizes: " + ", ".join(words))
    accept = [str(s) for s in [best] + [s for s in sizes if s != best]]
    return int(ui.ask_word(f"  Type a size in MB ({' / '.join(accept)}): ", accept))


def _do_write(ui, vols, drive, mib, *, now=time.time):
    """Write the new Flex drive file, hide it, tidy up after the computer. Returns facts for the log."""
    before = top_names(drive.mount)
    clean_junk(drive.mount)
    ui.say(f"  Writing a {mib} MB Flex drive into the MX5's drive. The first seconds show how")
    ui.say("  long it takes on this connection. " + ui.bold("Leave the MX5 on USB Transfer."))
    def progress(done, total, el):
        left = (total - done) * el / done if done else 0
        ui.status(f"  Writing ... {done * 100 // total}%   {time_words(el)} so far, about {time_words(left)} left")
    try:
        secs = write_file(drive.mount, mib, progress=progress, now=now)
    except OSError as e:
        ui._clear_status()
        raise InsideError("the Flex drive file could not be written to the MX5's drive "
                          f"({e.__class__.__name__}). Nothing else on it was changed.")
    ui._clear_status()
    per_gb = secs * 1024 / mib
    ui.say("  Writing ... " + ui.green(f"done: {mib} MB in {time_words(secs)}") +
           (f" ({mib / secs:.1f} MB/s, {per_gb:.0f} seconds per GB)" if secs >= 1 else " (too quick to time)"))
    hidden = vols.hide(os.path.join(drive.mount, FOLDER, FILE)) and vols.hide(os.path.join(drive.mount, FOLDER))
    removed, left = clean_junk(drive.mount)
    # Read it back from the MX5, not from this computer's memory: close the drive and open it
    # again read-only, where this computer can. That also proves the unmount after writing was clean.
    reread = bool(vols.remount(drive, readonly=True))
    ui.say("  Checking it ... " + ("(the drive was closed and opened again, read-only)" if reread else ""))
    same = (top_names(drive.mount) == before)
    ok = check_file(drive.mount, mib)
    try:
        left = sum(1 for f in (drive.mount, os.path.join(drive.mount, FOLDER)) for n in os.listdir(f) if _is_junk(n))
    except OSError:
        pass
    return {"seconds": secs, "per_gb": per_gb, "hidden": bool(hidden), "junk_removed": removed,
            "junk_left": left, "others_unchanged": same, "file_ok": ok, "reread": reread}


def storage_step(ui, *, build_dir, backup_dir=None, vols=None, sleep=time.sleep, now=time.time,
                 find_kwargs=None):
    """The storage step of an install. Returns {"mode": "alongside" | "inside", "mib": size or
    None, "backup": path or None, ...}. Raises AppAbort when the user stops."""
    vols = vols or Volumes(gui=ui.in_app)
    out = {"mode": "alongside", "mib": None, "backup": None}
    for line in EXPLAIN:
        ui.say("  " + line)
    ui.say("")
    go = ui.t("continue", "Continue")
    skip = ui.t("skip", SKIP_WORD)
    while True:
        ans = ui.ask_word(ui.t('  Type "continue" when USB Transfer is open, or "skip" to install Alongside: ',
                               "  Continue when USB Transfer is open. "), [go, skip])
        if ans == go:
            drive = _find_one(ui, vols, sleep=sleep, now=now, **(find_kwargs or {}))
            if drive is not None:
                break
            ui.say("  I couldn't find the MX5's drive. Check that USB Transfer is open on the MX5")
            ui.say("  and that the cable goes straight into this computer.")
            continue
        ui.say("  " + ui.bold("Skipping also skips the backup:") + " no copy of your MX5's files is made.")
        ui.say("  An install does not touch them, but a backup is the only way back if")
        ui.say("  anything else ever goes wrong with them.")
        back, sure = ui.t("back", "Go back"), ui.t("skip", "Skip without a backup")
        if ui.ask_word(ui.t('  Type "back" or "skip": ', "  Go back, or skip? "), [back, sure]) == sure:
            ui.say("  Flex Prime's drive: Alongside. No backup was made.")
            known = (read_hint(build_dir, now=now) or {}).get("alongside_mib") or 0
            if 0 < known < ALONGSIDE_SMALL_MIB:
                ui.say(f"  A {known} MB drive is tight: if saving a rig fails, delete the demo song or models.")
            return out

    try:
        st = measure(drive.mount, read_hint(build_dir, now=now))
    except OSError:
        raise InsideError("the MX5's drive could not be read.")
    ui.say("")
    for line in indicator(st):
        ui.say("  " + line)
    rec = st.recommend()
    why = ""
    small = st.alongside is not None and 0 < st.alongside < ALONGSIDE_SMALL_MIB
    if rec == "alongside" and (st.alongside or 0) >= ALONGSIDE_ENOUGH_MIB:
        why = " (it gives enough, and there is nothing to do)"
    elif rec == "alongside":
        why = " (Inside would not give more)"
    elif small:
        why = f" (Alongside's {st.alongside} MB is too small to save rigs reliably)"
    ui.say("  " + ui.bold("Recommended: " + ("Inside" if rec == "inside" else "Alongside")) + why)
    if st.alongside is None and rec == "inside":
        ui.say("  Why: the size of Inside is certain from here; Alongside's is not. If the")
        ui.say("  MX5 ever can't use the Flex drive inside, it says why on its screen and")
        ui.say("  uses Alongside by itself.")
    ui.say("")

    # ---- one question for the backup (on unless refused), one for the place
    ui.say("  A copy of your MX5's files is saved on this computer first. It only reads.")
    yes, no = ui.t("backup", "Back up (recommended)"), ui.t("no", "No backup")
    want_backup = ui.ask_word(ui.t('  Type "backup" (recommended) or "no": ', "  Back up your MX5's files? "),
                              [yes, no]) == yes
    if not want_backup:
        ui.say("  " + ui.red("No backup will be made.") + " If files on the MX5's drive are ever lost,")
        ui.say("  this app has no copy to give back.")

    choice, new_mib = _mode_choice(ui, st, rec)
    out["mode"] = "inside" if choice in ("keep", "new", "old") else "alongside"
    if out["mode"] == "alongside" and small:
        ui.say(f"  A {st.alongside} MB drive is tight: if saving a rig fails, delete the demo song or models.")

    # ---- backup, from a read-only mount where this computer can make one
    readonly = False
    if want_backup:
        if vols.remount(drive, readonly=True):
            readonly = True
        elif not vols._exists(drive.mount):
            raise InsideError("the MX5's drive went away. Open USB Transfer again and start over.")
        ui.say("  Reading the MX5's drive " + ("read-only." if readonly else
               "(this computer can't mount it read-only without administrator rights; the backup only reads)."))
        res = back_up(ui, drive.mount, backup_dir, now=now)
        out["backup"] = res[0] if res else None
        out["backup_readonly"] = readonly

    # ---- the place
    wrote = False
    if choice in ("new", "old", "to-alongside"):
        if (readonly or vols.can_remount(drive)) and not vols.remount(drive, readonly=False):
            raise InsideError("the MX5's drive could not be opened for writing. Nothing on it was changed.")
        folder = os.path.join(drive.mount, FOLDER)
        if choice == "to-alongside" and st.flex_bad:
            os.remove(os.path.join(folder, FILE))           # unfinished: nothing in it to keep
            clean_junk(drive.mount)
            wrote = True
        elif choice == "to-alongside":
            os.replace(os.path.join(folder, FILE), os.path.join(folder, OLD_FILE))
            clean_junk(drive.mount)
            wrote = True
        elif choice == "old":
            os.replace(os.path.join(folder, OLD_FILE), os.path.join(folder, FILE))
            clean_junk(drive.mount)
            out["mib"], wrote = st.old, True
        else:
            for name in (FILE, OLD_FILE):
                try:
                    os.remove(os.path.join(folder, name))
                except OSError:
                    pass
            out["mib"] = new_mib
            out.update(_do_write(ui, vols, drive, out["mib"], now=now))
            wrote = True
            if not out["file_ok"]:
                raise InsideError("the Flex drive file did not read back as written. Use Alongside for now "
                                  "and please share the log.")
            if not out["others_unchanged"]:
                ui.say("  " + ui.red("The top folder of the MX5's drive changed while the file was written."))
            for line in LEFT_BEHIND[vols.platform].split("\n"):
                ui.say("  " + line)
            if out["junk_left"]:
                ui.say(f"  {out['junk_left']} housekeeping item(s) of this computer could not be removed.")
            if not out["hidden"]:
                ui.say("  The FLEX folder could not be marked hidden. It works the same; just leave it alone.")
    elif choice == "keep":
        out["mib"] = st.flex
    # what is inside the MX5's drive now: the drive in use, or one that was set aside or left
    left = out["mib"] if out["mode"] == "inside" else (st.flex if choice == "to-alongside" and not st.flex_bad else st.old)
    note_inside(build_dir, left or 0, now=now)
    if out["mode"] == "inside":
        for line in SWITCH_TO_INSIDE:
            ui.say("  " + line)
    _eject_and_sync(ui, vols, drive, sleep=sleep, now=now, wrote=wrote)
    ui.say("  Then turn the MX5 off. The install continues below.")
    ui.say("  Flex Prime's drive: " + (f"Inside, {out['mib']} MB." if out["mode"] == "inside" else "Alongside."))
    return out


def _mode_choice(ui, st, rec):
    """Ask for the place. Returns (choice, size of a new drive or None). The choice: "alongside",
    "to-alongside" (an Inside drive is set aside), "keep" (the Inside drive that is there), "old"
    (use a set-aside one again) or "new" (write one)."""
    opts = []                                       # (terminal word, app word, result)
    if st.flex and st.flex_bad:
        if st.sizes():
            opts.append(("inside", "Inside: make the Flex drive again", "new"))
        opts.append(("alongside", "Alongside", "to-alongside"))
    elif st.flex:
        opts.append(("keep", f"Inside: keep the {st.flex} MB Flex drive", "keep"))
        opts.append(("alongside", "Switch to Alongside", "to-alongside"))
        if st.sizes():
            opts.append(("new", "Inside: make a new Flex drive", "new"))
    else:
        inside = [("inside", "Inside", "new")] if st.sizes() else []
        along = [("alongside", "Alongside", "alongside")]
        opts += (inside + along) if rec == "inside" else (along + inside)
        if st.old:
            opts.append(("old", f"Inside: use the old {st.old} MB Flex drive again", "old"))
    pick = {ui.t(t, a): r for t, a, r in opts}
    ans = pick[ui.ask_word(ui.t("  Type " + " or ".join(f'"{t}"' for t, _a, _r in opts) + ": ",
                                "  Where should Flex Prime's drive be? "), list(pick))]
    if ans == "to-alongside" and not st.flex_bad:
        for line in SWITCH_TO_ALONGSIDE:
            ui.say("  " + line)
        sw, keep = ui.t("switch", "Switch to Alongside"), ui.t("keep", "Keep Inside")
        if ui.ask_word(ui.t('  Type "switch" or "keep": ', "  Switch, or keep Inside? "), [keep, sw]) == keep:
            return "keep", None
    if ans == "new":
        if (st.flex and not st.flex_bad) or st.old:
            ui.say("  " + ui.red("A new Flex drive replaces the one that is there: the files in it are erased."))
            er, keep = ui.t("erase", "Erase and make new"), ui.t("keep", "Keep what is there")
            if ui.ask_word(ui.t('  Type "erase" or "keep": ', "  Erase it? "), [keep, er]) == keep:
                return ("keep" if st.flex else "old"), None
        return "new", _size_choice(ui, st)
    return ans, None


# --------------------------------------------------------------------------- after a Revert
def offer_delete(ui, *, build_dir=None, known=None, vols=None, sleep=time.sleep, now=time.time, find_kwargs=None):
    """After a Revert, and only when this computer knows of a Flex drive inside the MX5's drive
    (known_inside): say so, and keep it or delete it. Says and asks nothing otherwise.
    Returns "none" (nothing known, or nothing there), "kept" or "deleted"."""
    if known is None and build_dir:
        known = known_inside(build_dir)
    if not known:
        return "none"
    vols = vols or Volumes(gui=ui.in_app)
    ui.say("")
    size = f"{known} MB drive" if known > 1 else "drive"
    ui.say(f"  Flex Prime's {size} is still inside the MX5's drive, ready for your next install.")
    dele, keep = ui.t("delete", "Delete it now"), ui.t("keep", "Keep it")
    if ui.ask_word(ui.t('  Type "keep" or "delete": ', "  Keep it, or delete it? "), [keep, dele]) == keep:
        return "kept"
    ui.say("  To delete it: start the MX5 and open USB Transfer.")
    drive = _find_one(ui, vols, sleep=sleep, now=now, **(find_kwargs or {}))
    if drive is None:
        ui.say("  I couldn't find the MX5's drive, so nothing was changed.")
        return "none"
    st = measure(drive.mount)
    folder = os.path.join(drive.mount, FOLDER)
    if not os.path.isdir(folder):
        ui.say("  There is no FLEX folder on the MX5's drive. Nothing to do.")
        if build_dir:
            note_inside(build_dir, 0)
        _eject_and_sync(ui, vols, drive, sleep=sleep, now=now)
        return "none"
    result = "kept"
    if True:
        try:
            for name in os.listdir(folder):
                if name in (FILE, OLD_FILE) or _is_junk(name):
                    p = os.path.join(folder, name)
                    shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
            os.rmdir(folder)
            clean_junk(drive.mount)
            result = "deleted"
            if build_dir:
                note_inside(build_dir, 0)
            ui.say(f"  Deleted. That frees {st.flex + st.old} MB on the MX5's drive.")
        except OSError:
            ui.say("  The FLEX folder could not be deleted (it holds something else, or the drive")
            ui.say("  is read-only). Nothing else was changed.")
    _eject_and_sync(ui, vols, drive, sleep=sleep, now=now, wrote=(result == "deleted"))
    return result
