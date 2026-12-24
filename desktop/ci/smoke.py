#!/usr/bin/env python3
"""
End-to-end smoke test of the engine as the desktop app runs it — no MX5 needed.

    python3 desktop/ci/smoke.py --flex <Flex 5.2.0 updater> --mx5 <MX5 2.7 updater> \
        [--engine <frozen engine>] [--tools <bundled tools dir>] [--manifest out.json]

Drives `install --json` exactly like the app: gives it both updaters, skips the sounds backup, lets
it BUILD the firmware and run the UNCHANGED gate, and stops once it reaches "Waiting for your MX5".
Fails if the engine exits early, prints a non-JSON line, or reports an error. Nothing is flashed.

With --manifest it also writes the built image's file tree (path, type, mode, owner, content hash)
so builds from different platforms can be compared file by file (images are not byte-identical by
design — see docs/GATES.md).

With --check-manifest it then drives "Install Hardware Test" (`diagnose --json`) the same way: the
CHECK image is built and gated, must be the pinned known-good check image, and its file tree is
written out for the same cross-platform compare.
"""
import argparse, hashlib, json, os, subprocess, sys, tempfile, time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--flex", required=True); ap.add_argument("--mx5", required=True)
    ap.add_argument("--engine"); ap.add_argument("--tools"); ap.add_argument("--manifest")
    ap.add_argument("--check-manifest")
    ap.add_argument("--trial-manifest")      # also drive "Install the hardware test with the dual boot trial"
    ap.add_argument("--build-dir")
    a = ap.parse_args()

    # the space is deliberate: the app's real build folder has one ("Application Support")
    bdir = a.build_dir or tempfile.mkdtemp(prefix="mx5flex smoke ")
    env = dict(os.environ, HRPATCH_FASTBOOT="libusb", PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    if a.tools:
        env["HRPATCH_TOOLS_DIR"] = os.path.abspath(a.tools)
    if a.tools:
        # The app must never need a 7-Zip from the computer: the Windows HeadRush updaters are
        # 7-Zip archives, and people on Windows will pick those.
        import shutil
        if not any(shutil.which(n, path=os.path.abspath(a.tools)) for n in ("7zz", "7z", "7za")):
            print(f"\nSMOKE FAILED:\n  no 7-Zip (7zz / 7za) in the bundled tools folder {a.tools}"); return 1
    for label, f in (("flex", a.flex), ("mx5", a.mx5)):
        if os.path.isdir(f):
            kind = "unzipped Mac updater folder"
        else:
            with open(f, "rb") as fh:
                head = fh.read(2)
            kind = "Windows .exe" if head == b"MZ" else "zip" if head == b"PK" else "other"
        print(f"input {label}: {os.path.basename(os.path.normpath(f))} ({kind})")
    cmd = [os.path.abspath(a.engine)] if a.engine else [sys.executable, "-m", "hrpatch"]
    systmp = tempfile.gettempdir()
    tmp_before = set(os.listdir(systmp))
    peak = watch_size(bdir)
    paths = [os.path.abspath(a.flex), os.path.abspath(a.mx5)]
    t0 = time.time()
    p, reached, problems, _said = run_install(cmd, bdir, env, paths, "rebuild", t0)
    # The build and the gate are over and the engine is still alive, waiting for the MX5: everything
    # they made for themselves must be gone by now. Only the firmware, one cached base image, the
    # logs and the (empty) temp folder of this run may be in the build folder, and nothing of the
    # engine's may be in the computer's own temp folder.
    if reached:
        problems += leftovers(bdir)
    p.kill(); p.wait()
    peak["stop"] = True
    stray = sorted(n for n in set(os.listdir(systmp)) - tmp_before
                   if n.startswith("hr") and os.path.join(systmp, n) != bdir)
    if stray:
        problems.append(f"left in the temp folder {systmp}: {', '.join(stray)}")
    print(f"build folder at its largest: about {peak['bytes'] // (1024 * 1024)} MB")
    if not reached:
        problems.append("the engine never reached 'Waiting for your MX5'")
    img = os.path.join(bdir, "live.img.rootfs.img")
    if not os.path.isfile(img):
        problems.append("no firmware image was produced")
    if problems:
        print("\nSMOKE FAILED:\n  " + "\n  ".join(problems)); return 1
    print(f"\nSMOKE OK: built, gated and reached the MX5 wait in {time.time() - t0:.0f}s -> {img}")
    if a.manifest:
        wrong = write_manifest(img, a.manifest, a.tools)
        if wrong:
            print("\nSMOKE FAILED:\n  " + "\n  ".join(wrong)); return 1
    wrong = reuse_pass(cmd, bdir, env, paths, img)
    if wrong:
        print("\nSMOKE FAILED:\n  " + "\n  ".join(wrong)); return 1
    if a.check_manifest:
        wrong = check_pass(cmd, bdir, env, paths, a.check_manifest, a.tools)
        if wrong:
            print("\nSMOKE FAILED:\n  " + "\n  ".join(wrong)); return 1
    if a.trial_manifest:
        wrong = trial_pass(cmd, bdir, env, paths, a.trial_manifest, a.tools)
        if wrong:
            print("\nSMOKE FAILED:\n  " + "\n  ".join(wrong)); return 1
    return 0


def trial_pass(cmd, bdir, env, paths, manifest, tools):
    """"Install the hardware test with the dual boot trial" as the app runs it, up to the wait for
    the MX5: the trial image is built from the same two updaters and gated, and must be the pinned
    one. It asks nothing the hardware test does not ask."""
    print("\n--- the trial image (Install the hardware test with the dual boot trial)")
    t0 = time.time()
    p, reached, problems, said = run_install(cmd, bdir, env, paths, "rebuild", t0, flow="diagnose-trial")
    p.kill(); p.wait()
    if not reached:
        problems.append("trial: the engine never reached 'Waiting for your MX5'")
    if not any("WITH THE DUAL BOOT TRIAL" in s for s in said):
        problems.append("trial: the flow did not say that it is the dual boot trial")
    img = os.path.join(bdir, "trial.img.rootfs.img")
    if not os.path.isfile(img):
        problems.append("trial: no trial image was produced")
    if problems:
        return problems
    print(f"TRIAL IMAGE OK: built, gated and reached the MX5 wait in {time.time() - t0:.0f}s -> {img}")
    return write_manifest(img, manifest, tools, mode="trial")


def check_pass(cmd, bdir, env, paths, manifest, tools):
    """"Install Hardware Test" as the app runs it, up to the wait for the MX5: the check image is
    built from the same two updaters and gated, and must be the pinned known-good check image."""
    print("\n--- the check image (Install Hardware Test)")
    t0 = time.time()
    p, reached, problems, _said = run_install(cmd, bdir, env, paths, "rebuild", t0, flow="diagnose")
    p.kill(); p.wait()
    if not reached:
        problems.append("check: the engine never reached 'Waiting for your MX5'")
    img = os.path.join(bdir, "diag.img.rootfs.img")
    if not os.path.isfile(img):
        problems.append("check: no check image was produced")
    if problems:
        return problems
    print(f"CHECK IMAGE OK: built, gated and reached the MX5 wait in {time.time() - t0:.0f}s -> {img}")
    return write_manifest(img, manifest, tools, mode="diag")


def run_install(cmd, bdir, env, paths, on_reuse, t0, flow="install"):
    """Start `install --json` (or another flow) and answer its questions until it waits for the
    MX5. Returns the (still running) engine, whether it got there, the problems, and everything
    it said."""
    p = subprocess.Popen(cmd + [flow, "--json", "--build-dir", bdir], cwd=REPO, env=env, text=True,
                         encoding="utf-8", stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    paths = list(paths)
    reached, problems, said = False, [], []
    for line in p.stdout:
        try:
            ev = json.loads(line)
        except ValueError:
            problems.append(f"non-JSON line on stdout: {line!r}"); continue
        kind = ev.get("event")
        if kind == "say":
            print(f"[{time.time() - t0:6.1f}s] {ev['text']}")
            said.append(ev["text"])
            if "Sorry" in ev["text"]:
                problems.append(ev["text"].strip())
        elif kind == "status" and "Waiting for your MX5" in ev.get("text", ""):
            reached = True
            break
        elif kind == "prompt":
            said.append(ev.get("text", ""))
            if ev["kind"] == "path" and paths:
                ans = paths.pop(0)
            elif ev["kind"] == "word" and ev["accept"] == ["yes", "no"]:
                ans = "yes"                      # "Did HeadRush's updater finish ...?"
            elif ev["kind"] == "word" and "skip" in ev["accept"]:
                ans = "skip"
            elif ev["kind"] == "word" and any(a.startswith("Skip") for a in ev["accept"]):
                # the storage step: "Skip, install Alongside", then "Skip without a backup"
                ans = next(a for a in ev["accept"] if a.startswith("Skip"))
            elif ev["kind"] == "word" and "rebuild" in ev["accept"]:
                ans = on_reuse
            else:
                problems.append(f"unexpected prompt: {ev}"); break
            p.stdin.write(json.dumps({"id": ev["id"], "answer": ans}) + "\n"); p.stdin.flush()
    return p, reached, problems, said


def reuse_pass(cmd, bdir, env, paths, img):
    """What a NEW version of the app does with the firmware an older one built: there is no
    receipt for it, so the image's content is checked against the pinned known-good firmware,
    offered, and used without a build or a gate. Timed, because that is the point of it."""
    import shutil
    empty = tempfile.mkdtemp(prefix="mx5flex smoke receipts ")
    env = dict(env, HRFLEX_RECEIPT_DIR=empty)     # no receipt: as if another version of the app had built it
    before = open(img, "rb").read(1 << 20)
    print("\n--- second run, no receipt: the finished firmware must be reused by its content")
    t0 = time.time()
    p, reached, problems, said = run_install(cmd, bdir, env, paths, "use", t0)
    p.kill(); p.wait()
    shutil.rmtree(empty, ignore_errors=True)
    took = time.time() - t0
    text = "\n".join(said)
    if not reached:
        problems.append("second run: the engine never reached 'Waiting for your MX5'")
    if "identical to the known-good firmware (checked)" not in text:
        problems.append("second run: the finished firmware was not offered for reuse")
    if "Using the firmware you already built (checked: identical to the known-good firmware)." not in text:
        problems.append("second run: the finished firmware was not used")
    if "Building your firmware" not in text or "Building ..." in text or "Checking the firmware is correct" in text:
        problems.append("second run: it built or gated again")
    if open(img, "rb").read(1 << 20) != before:
        problems.append("second run: the image changed")
    if not problems:
        print(f"REUSE OK: checked against the known-good firmware and reached the MX5 wait in {took:.0f}s, no build, no gate")
    return problems


def leftovers(bdir):
    """What is in the build folder that should not be, as a list of problems."""
    out = []
    top = sorted(os.listdir(bdir))
    extra = [n for n in top if n not in ("live.img.rootfs.img", "live.img.rootfs.img.hrflash.json", "cache", "logs", "tmp")]
    if extra:
        out.append(f"left in the build folder: {', '.join(extra)}")
    tmp = os.path.join(bdir, "tmp")
    if not os.path.isdir(tmp):
        out.append("the engine is not keeping its temp work in the build folder (no tmp folder there)")
    elif os.listdir(tmp):
        out.append(f"temp work left after the build and the gate: {', '.join(sorted(os.listdir(tmp)))}")
    cache = sorted(os.listdir(os.path.join(bdir, "cache"))) if os.path.isdir(os.path.join(bdir, "cache")) else []
    if len(cache) != 2:
        out.append(f"the cache should hold one base image and its note, it holds: {', '.join(cache) or 'nothing'}")
    return out


def watch_size(folder):
    """Measure how big `folder` gets while the engine runs (a look every second). Returns a dict
    whose "bytes" is the largest size seen so far; set "stop" to end it."""
    import threading
    state = {"bytes": 0, "stop": False}

    def look():
        while not state["stop"]:
            total = 0
            for r, _d, fs in os.walk(folder):
                for f in fs:
                    try:
                        st = os.stat(os.path.join(r, f))
                        total += getattr(st, "st_blocks", 0) * 512 or st.st_size   # real space, where the system says
                    except OSError:
                        pass
            state["bytes"] = max(state["bytes"], total)
            time.sleep(1)
    threading.Thread(target=look, daemon=True).start()
    return state


def write_manifest(img, out, tools, mode="live"):
    """Write what the built image IS (the fields hrpatch/knowngood.py pins, plus the whole tree for
    the cross-platform compare). Returns the problems: the build must be the pinned known-good
    firmware, or the pin is wrong; either way this platform's job must fail."""
    sys.path.insert(0, REPO)
    if tools:
        os.environ["PATH"] = os.path.abspath(tools) + os.pathsep + os.environ["PATH"]
    from hrpatch import knowngood
    t0 = time.time()
    sha, entries, tree = knowngood.tree_sha256(img)
    took = time.time() - t0
    got = {"size": os.path.getsize(img), "entries": entries, "tree_sha256": sha,
           "hardlinks_sha256": knowngood.hardlinks_sha256(img)}
    with open(out, "w", encoding="utf-8") as f:
        json.dump(dict(got, tree=tree), f, sort_keys=True, default=str)
    print(f"manifest: {entries} entries, tree sha256 {sha} -> {out}")
    print(f"          hardlinks sha256 {got['hardlinks_sha256']}, image {got['size']} bytes; the tree walk took {took:.0f}s")
    pins = {"live": knowngood.KNOWN_GOOD["live"], "diag": knowngood.KNOWN_GOOD["diag"],
            "trial": knowngood.KNOWN_GOOD["trial"]}
    pin = pins[mode]
    what = {"live": "firmware", "diag": "check image", "trial": "trial image"}[mode]
    return [f"the built {what}'s {k} is {got[k]}, but hrpatch/knowngood.py pins {pin[k]}"
            for k in sorted(pin) if got[k] != pin[k]]


if __name__ == "__main__":
    sys.exit(main())
