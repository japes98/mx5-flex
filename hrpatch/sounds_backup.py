"""
Read-only backup of the user's HeadRush drive (rigs, presets, drum kits, songs, IRs) before an
install. This NEVER writes, renames or deletes anything on the MX5 drive — it only reads. The copy
goes to a temporary folder on this computer and is renamed to its final name ONLY after every file's
contents have been verified byte-for-byte. An incomplete backup is never called "done".

The drive-finding layer (which mount points exist, which look like a HeadRush drive) is split out so
the flow can be driven deterministically in tests with a fake file tree.
"""
from __future__ import annotations
import os, sys, time, hashlib, shutil

# A HeadRush drive is recognised by BOTH its name AND the folders the MX5 puts on it. Name alone is
# too loose (a user could have anything called "HeadRush"); the folder set confirms it.
NAME_MARKER = "headrush"
FOLDER_MARKERS = ("Rigs", "Blocks", "Setlists")

# System/hidden files we never copy (and never count). Everything else on the drive is the user's.
SKIP_EXACT = {".Trashes", ".Spotlight-V100", ".fseventsd", ".DS_Store"}

HEADROOM_BYTES = 64 * 1024 * 1024   # keep a little free space beyond the copy itself

READ_CHUNK = 1024 * 1024


class BackupError(Exception):
    """A recoverable backup problem with a plain message (e.g. not enough space)."""


# --------------------------------------------------------------------------- environment
def is_wsl():
    """WSL can't see Mac/USB volumes the way we expect; we fall back to manual steps there."""
    try:
        if "microsoft" in open("/proc/version", encoding="utf-8", errors="ignore").read().lower():
            return True
    except Exception:
        pass
    return bool(os.environ.get("WSL_DISTRO_NAME"))


def mount_roots():
    """Directories that hold mounted removable volumes, per platform (see hostos)."""
    from . import hostos
    out = []
    for r in hostos.volume_parents():
        out.append(r)
        # /media/<user> and /run/media/<user> are common; include one level down too.
        if hostos.IS_MAC:
            continue
        try:
            for sub in sorted(os.listdir(r)):
                p = os.path.join(r, sub)
                if os.path.isdir(p):
                    out.append(p)
        except OSError:
            pass
    return out


def _looks_like_headrush(path):
    from . import hostos
    if NAME_MARKER not in hostos.volume_name(path).lower():
        return False
    try:
        return all(os.path.isdir(os.path.join(path, f)) for f in FOLDER_MARKERS)
    except OSError:
        return False


def find_headrush_drives(roots=None):
    """Return the list of mounted volumes that look like a HeadRush drive (name AND folders)."""
    direct = []
    if roots is None:
        from . import hostos
        roots, direct = mount_roots(), hostos.volume_paths()    # drive letters on Windows
    found = [p for p in direct if _looks_like_headrush(p)]
    for r in roots:
        try:
            entries = sorted(os.listdir(r))
        except OSError:
            continue
        for name in entries:
            p = os.path.join(r, name)
            if _looks_like_headrush(p) and p not in found:
                found.append(p)
    return found


# --------------------------------------------------------------------------- planning
def _should_skip(name):
    return name in SKIP_EXACT or name.startswith("._")


def plan_copy(src):
    """Walk src READ-ONLY and return (relpaths, total_bytes, scan_errors). scan_errors is the list
    of directories that could NOT be read (os.walk's onerror) — item 1: a folder we can't read is a
    failure, not a silent omission. Skips only system/hidden files."""
    rels, total, scan_errors = [], 0, []
    def on_err(err):
        p = getattr(err, "filename", None)
        scan_errors.append(os.path.relpath(p, src) if p else str(err))
    for dirpath, dirnames, filenames in os.walk(src, onerror=on_err):
        dirnames[:] = [d for d in dirnames if not _should_skip(d)]
        for fn in filenames:
            if _should_skip(fn):
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, src)
            try:
                total += os.path.getsize(full)
            except OSError:
                pass
            rels.append(rel)
    rels.sort()
    scan_errors.sort()
    return rels, total, scan_errors


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(READ_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_one(src_file, dst_file):
    """Copy one file's CONTENTS, writing only to dst. Preserves mtime on the destination."""
    os.makedirs(os.path.dirname(dst_file), exist_ok=True)
    with open(src_file, "rb") as r, open(dst_file, "wb") as w:
        for chunk in iter(lambda: r.read(READ_CHUNK), b""):
            w.write(chunk)
    try:
        st = os.stat(src_file)
        os.utime(dst_file, (st.st_atime, st.st_mtime))   # dst only
    except OSError:
        pass


def unique_backup_dir(dest_parent, when=None):
    """A folder name that does NOT already exist: 'MX5 Backup YYYY-MM-DD', then ' (2)', ' (3)' ...
    We never overwrite or merge into an existing backup."""
    when = when or time.strftime("%Y-%m-%d")
    base = os.path.join(dest_parent, f"MX5 Backup {when}")
    if not os.path.exists(base):
        return base
    n = 2
    while True:
        cand = f"{base} ({n})"
        if not os.path.exists(cand):
            return cand
        n += 1


# --------------------------------------------------------------------------- copy + verify
def copy_tree(src, dst_tmp, rels, *, progress=None):
    """Copy each file from src to dst_tmp (which must not be inside src). Writes ONLY under dst_tmp.
    Calls progress(done, total) as it goes. Returns the list of relpaths that failed to copy."""
    failed = []
    total = len(rels)
    for i, rel in enumerate(rels, 1):
        s = os.path.join(src, rel)
        d = os.path.join(dst_tmp, rel)
        try:
            _copy_one(s, d)
        except OSError:
            failed.append(rel)
        if progress:
            progress(i, total)
    return failed


def verify_tree(src, dst_tmp, rels, *, progress=None):
    """Compare the CONTENTS of every copied file against the source. Returns the list of relpaths
    whose contents don't match (or couldn't be read). Calls progress(done, total) as it goes."""
    bad = []
    total = len(rels)
    for i, rel in enumerate(rels, 1):
        s = os.path.join(src, rel)
        d = os.path.join(dst_tmp, rel)
        try:
            if not os.path.isfile(d) or _sha256(s) != _sha256(d):
                bad.append(rel)
        except OSError:
            bad.append(rel)
        if progress:
            progress(i, total)
    return bad


# --------------------------------------------------------------------------- the flow
def _wait_for_drive(ui, *, give_up_after=60.0, poll=2.0, sleep=time.sleep, now=time.time,
                    find=None):
    """Wait for exactly one HeadRush drive. Returns its path, or None if we should fall back to
    manual steps (no drive after a minute, or two+ drives the user won't reduce, or WSL)."""
    find = find or find_headrush_drives     # late-bound so a test/driver can swap the module fn
    if is_wsl():
        return None
    start = now()
    last_count = None
    while True:
        drives = find()
        if len(drives) == 1:
            ui._clear_status()
            ui.say("  Waiting for the HeadRush drive ... " + ui.green("found."))
            return drives[0]
        if len(drives) >= 2 and last_count != len(drives):
            ui.say("\n  I can see more than one HeadRush drive. Please connect ONLY the MX5"
                   "\n  (unplug any other HeadRush drive), and I'll carry on.")
        last_count = len(drives)
        el = now() - start
        if el > give_up_after:
            ui._clear_status()
            return None
        ui.status(f"  Waiting for the HeadRush drive ... {int(el)//60}:{int(el)%60:02d}")
        sleep(poll)


def _manual_steps(ui):
    """Show how to copy by hand, then let the user continue (skip the auto backup) or stop."""
    ui.say("\n  I couldn't find the HeadRush drive automatically.")
    ui.say("  To back up by hand:")
    ui.say("    1. Open USB Transfer on the MX5.")
    ui.say("    2. On this computer, open the HeadRush drive.")
    ui.say("    3. Copy everything on it into a folder somewhere safe.")
    ui.say("    4. Eject the HeadRush drive, then tap Sync on the MX5 and wait for it to finish.")
    ans = ui.ask_word(ui.t('  Type "continue" to install without an automatic backup, or "stop": ',
                           "  Continue to install without an automatic backup, or stop? "),
                      ["continue", "stop"])
    if ans == "stop":
        from .app import AppAbort
        raise AppAbort()
    return None


def _wait_eject_and_sync(ui, drive, *, sleep=time.sleep, now=time.time, exists=None):
    """After ANY backup attempt that found a drive (success, failure or skip): make the user eject
    the drive and tap Sync, so the build doesn't start while they're still looking at the eject
    message (item 2). The eject is detected by the drive's mount point going away; 'synced' is
    confirmed by the user. Bare Enter re-asks; Ctrl-C stops cleanly (ask_word raises AppAbort)."""
    exists = exists or os.path.exists
    ui.say("")
    ui.say("  Before you go on:")
    ui.say("  " + ui.bold("1. Eject the HeadRush drive on this computer."))
    start = now()
    while exists(drive):
        el = int(now() - start)
        ui.status(f"  Waiting for you to eject the HeadRush drive ... {el // 60}:{el % 60:02d}")
        sleep(1.0)
    ui._clear_status()
    ui.say("  Waiting for you to eject the HeadRush drive ... " + ui.green("done."))
    ui.say("  " + ui.bold("2. Tap Sync on the MX5 and wait for it to finish."))
    ui.ask_word(ui.t('  Type "synced" when it has finished: ',
                     '  Choose "synced" when it has finished: '), ["synced"])


def back_up(ui, *, dest_parent=None, find=None, sleep=time.sleep, now=time.time,
            wait_kwargs=None, exists=None):
    """Run the read-only backup. Returns the final backup path on success, or None if there was no
    complete automatic backup (manual fallback, empty drive, or a failed/skipped attempt). Raises
    AppAbort on Ctrl-C (via ui prompts).

    Writes ONLY under dest_parent; the MX5 drive is never written, renamed or deleted. Whenever a
    drive WAS found, the user is made to eject it and tap Sync before we return (item 2)."""
    dest_parent = dest_parent or os.path.expanduser("~")
    ui.say("  1. Connect the MX5 to this computer with USB.")
    ui.say("  2. Open USB Transfer on the MX5.")
    wk = dict(wait_kwargs or {})
    wk.setdefault("sleep", sleep)
    wk.setdefault("now", now)
    drive = _wait_for_drive(ui, find=find, **wk)
    if drive is None:
        return _manual_steps(ui)        # no drive found: by-hand steps, no eject/sync

    result = _do_backup(ui, drive, dest_parent, now)
    # EVERY attempt that found a drive ends with the eject + Sync step, even a failed or skipped one.
    _wait_eject_and_sync(ui, drive, sleep=sleep, now=now, exists=exists)
    return result


def _do_backup(ui, drive, dest_parent, now):
    """Scan, copy and verify. Returns the final path on full success, else None. A 'retry' rescans
    the whole drive; the final name is given ONLY when the whole scan AND every file succeeded."""
    while True:
        rels, total, scan_errors = plan_copy(drive)
        if not rels and not scan_errors:
            ui.say("  The HeadRush drive looks empty — there's nothing to back up.")
            return None

        # free space on the destination, with headroom
        try:
            free = shutil.disk_usage(dest_parent).free
        except OSError:
            free = None
        if free is not None and free < total + HEADROOM_BYTES:
            need_mb = (total + HEADROOM_BYTES) // (1024 * 1024)
            free_mb = free // (1024 * 1024)
            ui.say(f"  There isn't enough free space here to copy your files "
                   f"({free_mb} MB free, about {need_mb} MB needed).")
            ans = ui.ask_word(ui.t('  Free up some space, then type "retry", or "skip": ',
                                   "  Free up some space, then retry, or skip? "), ["retry", "skip"])
            if ans == "skip":
                return None
            continue        # retry -> rescan the drive

        final = unique_backup_dir(dest_parent)
        tmp = final + ".partial"
        if os.path.isdir(tmp):          # ours to manage; never the drive
            shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)

        n = len(rels)
        start_t = now()
        def cprogress(done, tot):
            if ui.out_tty:
                ui.status(f"  Copying your files ... {done} of {tot}")
        if not ui.out_tty:
            ui.say(f"  Copying your files ... {n} of {n}")
        failed = copy_tree(drive, tmp, rels, progress=cprogress)
        ui._clear_status()
        copy_el = int(now() - start_t)
        ui.say("  Copying your files ... " + ui.green(f"done ({copy_el // 60}:{copy_el % 60:02d})"))

        def vprogress(done, tot):
            if ui.out_tty:
                ui.status(f"  Checking the copy ... {done} of {tot}")       # item 4
        if not ui.out_tty:
            ui.say(f"  Checking the copy ... {n} of {n}")
        mismatched = verify_tree(drive, tmp, rels, progress=vprogress)
        ui._clear_status()
        ui.say("  Checking the copy ... " + ui.green("done"))

        # every kind of failure: an unreadable folder, a file that didn't copy, a file that didn't
        # verify. The backup is complete ONLY if all three are empty (item 1).
        bad = list(scan_errors)
        for r in failed + mismatched:
            if r not in bad:
                bad.append(r)
        if not bad:
            os.replace(tmp, final)      # give the final name only now
            ui.say("")
            ui.say(f"  Saved to: {final}")
            return final

        ui.say("  " + ui.red("Some files or folders could not be backed up:"))
        for b in bad[:20]:
            ui.say(f"    - {b}")
        if len(bad) > 20:
            ui.say(f"    ... and {len(bad) - 20} more.")
        shutil.rmtree(tmp, ignore_errors=True)   # not a complete backup — don't leave a .partial
        ans = ui.ask_word(ui.t('  Type "retry" to scan the drive and copy again, or "skip" to go on '
                               'without a complete backup: ',
                               "  Retry to scan the drive and copy again, or skip to go on "
                               "without a complete backup? "), ["retry", "skip"])
        if ans == "retry":
            continue        # rescan the whole drive
        ui.say("  No complete backup was saved.")
        return None


def find_latest_backup(dest_parent=None):
    """Return the path of the most recent finished 'MX5 Backup ...' folder under dest_parent, or
    None. Used by restore to tell the user where their files are if anything is missing."""
    dest_parent = dest_parent or os.path.expanduser("~")
    best, best_mtime = None, -1.0
    try:
        for name in os.listdir(dest_parent):
            if not name.startswith("MX5 Backup "):
                continue
            p = os.path.join(dest_parent, name)
            if not os.path.isdir(p) or p.endswith(".partial"):
                continue
            try:
                m = os.path.getmtime(p)
            except OSError:
                continue
            if m > best_mtime:
                best, best_mtime = p, m
    except OSError:
        pass
    return best
