#!/usr/bin/env python3
"""
Folders with a space in their name must not break anything.

debugfs splits a command on whitespace, so a LOCAL file named in a debugfs command (`dump`, `write`,
`rdump`) must be quoted with `slim.dq`. Before that, a toolkit unzipped into "My Stuff/mx5-flex", a
build folder such as "~/Library/Application Support/...", or a temp folder under a Windows user
name with a space made boot files silently go missing from the image.

Three checks, no MX5 and no HeadRush files needed:
  1. slim.dq against the real debugfs: names with spaces and quotes survive `write` and `dump`.
  2. No debugfs command in hrpatch/ names a local file without slim.dq (a source scan, so a new
     unquoted path fails here even if no test happens to walk through it).
  3. The existing suite (tests/test_roundtrip.py — the synthetic firmware builds and every gate)
     passes again from a copy of the toolkit that lives in a folder with spaces, with the temp
     folder in a folder with spaces too. That covers the toolkit's own files (assets), the
     build/work folders and every temp file at once. Three tests of on-device scripts are left out
     (see DEVICE_SCRIPT_TESTS).

    python3 tests/test_spaces.py
"""
import os, re, shutil, subprocess, sys, tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO); sys.path.insert(0, os.path.join(REPO, "tests"))
from hrpatch import slim

E2FS = ("mke2fs", "debugfs", "e2fsck", "resize2fs", "dumpe2fs")


def _have_tools():
    return all(shutil.which(t) for t in E2FS)


def test_dq_unit():
    assert slim.dq("/a/b") == '"/a/b"'
    assert slim.dq("/a b/c d") == '"/a b/c d"'
    assert slim.dq('/a "b"') == '"/a ""b"""'
    assert slim.dq("C:\\Users\\First Last\\x") == '"C:\\Users\\First Last\\x"'   # backslash untouched
    for bad in ("/a\nb", "/a\rb"):
        try:
            slim.dq(bad); raise AssertionError("a line break must be refused")
        except ValueError:
            pass
    print("OK dq_unit: spaces and quotes are quoted, backslashes pass through, line breaks are refused")


def test_dq_against_real_debugfs():
    if not _have_tools():
        print("SKIP dq_against_real_debugfs: e2fsprogs not found"); return
    work = tempfile.mkdtemp(prefix="hr space ")
    try:
        img = os.path.join(work, "t.img")
        subprocess.run(["mke2fs", "-q", "-F", img, "4096"], check=True, capture_output=True)
        # Names for files ON THIS COMPUTER. Windows forbids a double quote in a file name, so there
        # the quote case is tested where it can exist: in a name INSIDE the image (below), on every
        # platform. Everything Windows does allow is tested on Windows too.
        local = ["plain.bin", "with space.bin", "it's (a) name & more, 100%.bin"]
        if os.name != "nt":
            local.append('with "quotes" too.bin')
        for i, name in enumerate(local):
            src = os.path.join(work, name); body = (name * 50).encode()
            open(src, "wb").write(body)
            slim._run_debugfs_script(img, [f'write {slim.dq(src)} "/f{i}"'])       # -f script form
            out = os.path.join(work, "out " + name)
            subprocess.run(["debugfs", "-R", f'dump "/f{i}" {slim.dq(out)}', img],  # -R form
                           capture_output=True, text=True)
            assert os.path.exists(out) and open(out, "rb").read() == body, name
        # A name INSIDE the image may hold a double quote on any computer: write it and read it back.
        inside = '/with "quotes" too.bin'
        body = b"quoted " * 40
        src = os.path.join(work, "plain.bin"); open(src, "wb").write(body)
        slim._run_debugfs_script(img, [f"write {slim.dq(src)} {slim.dq(inside)}"])
        listing = subprocess.run(["debugfs", "-R", "ls -p /", img], capture_output=True, text=True).stdout
        assert '/with "quotes" too.bin/' in listing, listing
        out = os.path.join(work, "out quoted.bin")
        slim.debugfs_script(img, f"dump {slim.dq(inside)} {slim.dq(out)}\nquit\n")
        assert open(out, "rb").read() == body, "a name with a double quote inside the image round-trips"
        assert sorted(os.listdir(work)) == sorted(
            ["t.img", "out quoted.bin"] + [p + n for n in local for p in ("", "out ")]), os.listdir(work)   # no stray half-named files
        print("OK dq_against_real_debugfs: write and dump round-trip local names with spaces, an apostrophe "
              "and brackets (and a double quote where this computer allows one), and a double quote in a name "
              "inside the image")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# A debugfs command that takes a local file: `write <local> <in-image>`, `dump <in-image> <local>`,
# `rdump <in-image> <local dir>`, `lcd <local dir>`, `dump_inode`/`logdump -f`/`undel` likewise.
_CMD = re.compile(r"""(?<![\w.])(write|dump|rdump|dump_inode|lcd|undel|logdump)\s+[^'"\n]*["{/]""")
_STRING = re.compile(r"""f?(?:'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*")""")


def test_no_unquoted_local_path_in_engine():
    hits, seen = [], 0
    pkg = os.path.join(REPO, "hrpatch")
    for fn in sorted(os.listdir(pkg)):
        if not fn.endswith(".py"):
            continue
        for n, line in enumerate(open(os.path.join(pkg, fn), encoding="utf-8"), 1):
            code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
            for m in _STRING.finditer(code):
                lit = m.group(0)
                if not lit.startswith("f") or not _CMD.search(lit[2:-1]):
                    continue
                if not re.match(r"""f['"](rm "[^"]*"\\n)?(write|dump|rdump|lcd|dump_inode|undel|logdump) """, lit) \
                        and "write {" not in lit:
                    continue
                seen += 1
                if "dq(" not in lit:
                    hits.append(f"hrpatch/{fn}:{n}: {lit}")
    assert seen >= 15, f"the scan found only {seen} debugfs file commands — it no longer sees them"
    assert not hits, "debugfs command names a local file without slim.dq:\n  " + "\n  ".join(hits)
    print(f"OK no_unquoted_local_path_in_engine: all {seen} debugfs dump/write/rdump commands use slim.dq")


# Three tests in the suite hand the test's own temp paths to shell scripts that run ON THE MX5 (the
# backup gadget script takes a space-separated list of files; the other reads a mount table). On
# the MX5 those paths are fixed and have no spaces, and the scripts are firmware content that must
# not change, so these three are left out of the spaced run. Everything else must pass.
DEVICE_SCRIPT_TESTS = ("test_stage0b_probe_cannot_block_disk", "test_az01_backup_data_unmounted",
                       "test_gadget_names_for_the_hardware_test")

_INNER = r"""
import sys
sys.path.insert(0, "tests"); sys.path.insert(0, ".")
import test_roundtrip as T
skip = set(sys.argv[1:]) | set(T.skips_here())      # plus the named Windows skips, on Windows
for t in T.TESTS:
    if t.__name__ in skip:
        continue
    try:
        t()
        print("\nRAN " + t.__name__)
    except BaseException as e:
        print("\nFAIL " + t.__name__ + " :: " + repr(e)[:400])
"""


def test_suite_passes_from_folders_with_spaces():
    if not _have_tools():
        print("SKIP suite_passes_from_folders_with_spaces: e2fsprogs not found"); return
    base = tempfile.mkdtemp(prefix="hrspaces-")
    try:
        repo = os.path.join(base, "My Stuff", "mx5 flex (copy)")
        tmp = os.path.join(base, "First Last", "Temp Folder")
        os.makedirs(repo); os.makedirs(tmp)
        for d in ("hrpatch", "tests"):
            shutil.copytree(os.path.join(REPO, d), os.path.join(repo, d),
                            ignore=shutil.ignore_patterns("__pycache__"))
        env = dict(os.environ, TMPDIR=tmp, TEMP=tmp, TMP=tmp)
        p = subprocess.run([sys.executable, "-c", _INNER, *DEVICE_SCRIPT_TESTS], cwd=repo, env=env,
                           capture_output=True, text=True)
        lines = p.stdout.splitlines()
        failed = [l for l in lines if l.startswith("FAIL ")]
        ran = [l for l in lines if l.startswith("RAN ")]
        # a test that quietly turned into a SKIP because of the space must not look like a pass
        skipped = [l for l in lines if l.startswith("SKIP ") and "running as root" not in l]
        assert p.returncode == 0, (p.stdout + p.stderr)[-2000:]
        assert not failed, "failed in folders with spaces:\n  " + "\n  ".join(failed)
        assert not skipped, "skipped in folders with spaces:\n  " + "\n  ".join(skipped)
        import test_roundtrip as T
        want = len(T.TESTS) - len(set(DEVICE_SCRIPT_TESTS) | set(T.skips_here()))
        assert len(ran) == want, (len(ran), want)
        assert all(n in [t.__name__ for t in T.TESTS] for n in DEVICE_SCRIPT_TESTS)
        leftovers = [n for n in os.listdir(base) if n not in ("My Stuff", "First Last")] + \
                    [n for n in os.listdir(os.path.dirname(repo)) if n != os.path.basename(repo)] + \
                    [n for n in os.listdir(os.path.dirname(tmp)) if n != os.path.basename(tmp)]
        assert not leftovers, f"files landed beside the spaced folders (a split path): {leftovers}"
        print(f"OK suite_passes_from_folders_with_spaces: {len(ran)} of the suite's {len(T.TESTS)} tests "
              f"(synthetic builds and every gate) pass with the toolkit and the temp folder both in "
              f"folders with spaces; {len(DEVICE_SCRIPT_TESTS)} on-device script tests are left out")
    finally:
        shutil.rmtree(base, ignore_errors=True)


TESTS = [test_dq_unit, test_dq_against_real_debugfs, test_no_unquoted_local_path_in_engine,
         test_suite_passes_from_folders_with_spaces]

if __name__ == "__main__":
    import io
    skipped = 0
    for t in TESTS:
        buf = io.StringIO(); _out = sys.stdout; sys.stdout = buf
        try:
            t()
        finally:
            sys.stdout = _out
        out = buf.getvalue().strip(); print(out)
        skipped += "SKIP" in out
    print("-" * 60)
    if skipped:
        print(f"{len(TESTS) - skipped} passed, {skipped} SKIPPED (install e2fsprogs) — NOT a full pass")
        raise SystemExit(1)
    print(f"ALL {len(TESTS)} SPACE TESTS PASSED")
