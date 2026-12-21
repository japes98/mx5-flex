"""
Temp folders: whoever makes one removes it.

The build and the checks unpack whole root filesystems, several hundred MB at a time. A folder
that is made and never removed therefore fills the user's disk within a few runs, until the tool
itself refuses to build for lack of space. Two rules, both kept here:

  * A function that makes its own work folder removes it when it returns: on success, on an
    error, and on Stop (Ctrl-C / AppAbort). `owned_work` does that for the functions that take an
    optional `work` folder. A folder the CALLER passes in belongs to the caller and is left alone.
    Nothing these functions return may live inside the folder (they write to the `out` paths).

  * The desktop app keeps ALL temp work inside its build folder (`use_private_temp`), so
    everything the app writes is in one place, on one drive, counted by the one free-space check,
    and cleared at the start of every run even if the last run was killed.
"""
from __future__ import annotations
import functools, inspect, os, shutil, stat, sys, tempfile

_private = None          # the app's private temp folder while a flow runs, else None
_saved = None            # (tempfile.tempdir, {env name: old value}) to put back


def remove_tree(folder):
    """Remove a folder and everything in it; never raises. Unlike a plain rmtree it also removes
    read-only files and the contents of read-only folders (Windows refuses to delete a read-only
    file, and an unpacked firmware tree has folders without write permission)."""
    def unlock_and_retry(fn, path, _exc):
        try:
            for p in (os.path.dirname(path), path):
                os.chmod(p, stat.S_IRWXU)
            fn(path)
        except OSError:
            pass
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(folder, onexc=unlock_and_retry)
        else:
            shutil.rmtree(folder, onerror=unlock_and_retry)
    except OSError:
        pass


def owned_work(prefix):
    """Decorator for a function with an optional `work` folder argument. If the caller gives none,
    a fresh temp folder is made for this one call and removed afterwards, whatever happens."""
    def deco(fn):
        sig = inspect.signature(fn)
        assert "work" in sig.parameters, fn.__name__

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            bound = sig.bind(*args, **kwargs)
            if bound.arguments.get("work"):
                return fn(*args, **kwargs)                 # the caller's folder: the caller's to remove
            made = tempfile.mkdtemp(prefix=prefix)
            try:
                bound.arguments["work"] = made
                return fn(*bound.args, **bound.kwargs)
            finally:
                remove_tree(made)
        return wrapper
    return deco


def use_private_temp(folder):
    """Make `folder` THE temp folder for this process and the tools it starts, empty. Anything a
    killed earlier run left in it is removed first. Returns the folder."""
    global _private, _saved
    remove_tree(folder)
    os.makedirs(folder, exist_ok=True)
    if _saved is None:
        _saved = (tempfile.tempdir, {k: os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")})
    tempfile.tempdir = folder
    for k in ("TMPDIR", "TEMP", "TMP"):
        os.environ[k] = folder
    _private = folder
    return folder


def end_private_temp():
    """Remove the private temp folder (if one is in use) and go back to the system's."""
    global _private, _saved
    if _private is None:
        return
    folder, _private = _private, None
    if _saved is not None:
        tempfile.tempdir, env = _saved
        for k, v in env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        _saved = None
    remove_tree(folder)
