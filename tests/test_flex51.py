"""
Flex Prime 5.1: is its pin still what this code builds?

Flex Prime 5.1 is UNSUPPORTED ("tested once, your mileage may vary"). The app accepts a 5.1 build
only when it is exactly the pinned known-good 5.1 image (hrpatch/knowngood.py, KNOWN_GOOD_51); there
is no other check for it. So every change to the build that alters the image makes the 5.1 pin
stale, and from then on the app refuses 5.1. That is the safe outcome, and it is silent. This file
is the noise: it FAILS, loudly, when the 5.1 pin no longer matches what the code builds.

It is a REMINDER, NOT A BLOCK. It is not one of the five suites, CI does not run it, and nothing
about 5.2.0 depends on it. A failure here means only: "5.1 is currently refused; re-test it on an
MX5 and re-pin it, or leave it refused".

    python3 tests/test_flex51.py
        Without the updater: compares what the pins were measured with (the 5.2.0 pins of that
        day, which CI proves on every platform, and 5.1's own part of the build) with today's.

    MX5FLEX_FLEX51=<Flex Prime 5.1 updater> MX5FLEX_MX5=<MX5 2.7 updater> python3 tests/test_flex51.py
        With HeadRush's official updaters: also builds both 5.1 images with this code, compares
        them with the pins and runs the flash gate on them. This is the real answer, and it
        prints the values to pin.

To re-pin after a change: run the second form, install the firmware it built on an MX5 and test it
(the report that came with the 5.1 change lists what only hardware can show), then copy the printed values into
KNOWN_GOOD_51 and KNOWN_GOOD_51_MADE_WITH in hrpatch/knowngood.py.
"""
import json, os, shutil, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from hrpatch import knowngood as KG, stage1 as S1

BAR = "!" * 100
PASSED = 0
def ok(cond, name):
    global PASSED
    if not cond:
        raise AssertionError(name)
    PASSED += 1


def loud(title, lines):
    return "\n".join(["", BAR, title] + ["  " + l for l in lines] + [
        "",
        "  This is a REMINDER, not a block: the app now refuses Flex Prime 5.1, which is safe, and",
        "  Flex Prime 5.2.0 is not affected. To accept 5.1 again: build it from HeadRush's official",
        "  5.1 updater with this code, test it on an MX5, and re-pin (see the top of this file).",
        BAR, ""])


def test_the_5_1_pins_were_measured_with_todays_build():
    why = KG.stale("5.1")
    ok(not why, loud("THE FLEX PRIME 5.1 PINS ARE STALE (hrpatch/knowngood.py, KNOWN_GOOD_51):", why))


def test_the_official_5_1_updater_builds_exactly_the_pinned_images():
    flex, mx5 = os.environ.get("MX5FLEX_FLEX51"), os.environ.get("MX5FLEX_MX5")
    if not (flex and mx5):
        print("SKIP the real build: set MX5FLEX_FLEX51 and MX5FLEX_MX5 to the official updaters to run it")
        return
    from hrpatch import build as B, installer as I
    ident = I.identify(flex, deep=True)
    ok(ident.ok and ident.version == "5.1" and ident.label == "Flex Prime 5.1" and ident.rootfs_sha256 == S1.KNOWN_FLEX_51_ROOTFS_SHA256,
       f"MX5FLEX_FLEX51 is HeadRush's official Flex Prime 5.1 updater: {ident}")
    work = tempfile.mkdtemp(prefix="hrtest-real51-")
    try:
        got, problems = {}, []
        for mode in ("live", "diag"):
            rep = B.build_one(flex, mx5, os.path.join(work, mode + ".img"), mode)
            img = rep["rootfs_img"]
            ok(rep["flex_version"] == "5.1" and S1.flex_version_of_image(img) == "5.1", f"{mode}: built from 5.1")
            got[mode] = KG.describe(img)
            pin = KG.KNOWN_GOOD_51[mode]
            problems += [f"{mode}: built {k} = {got[mode][k]}, pinned {pin[k]}" for k in pin if got[mode][k] != pin[k]]
            if got[mode] == pin:
                ok(B.assert_stage1_matches_reference(img, flex, mx5, mode, swap_logo=True) is True, f"{mode}: the flash gate accepts it")
                same, why = KG.check(img, mode)
                ok(not same and "built from Flex Prime 5.1" in why, f"{mode}: and it is never compared with 5.2.0's pins")
        made_with = {"live_5_2_0_tree_sha256": KG.KNOWN_GOOD["live"]["tree_sha256"],
                     "diag_5_2_0_tree_sha256": KG.KNOWN_GOOD["diag"]["tree_sha256"], "specifics_sha256": KG.specifics_sha256("5.1")}
        print("built from the official Flex Prime 5.1 updater by this code:")
        print("KNOWN_GOOD_51 = " + json.dumps(got, indent=4))
        print("KNOWN_GOOD_51_MADE_WITH = " + json.dumps(made_with, indent=4))
        ok(not problems, loud("THE FLEX PRIME 5.1 PINS ARE NOT WHAT THIS CODE BUILDS FROM THE OFFICIAL 5.1 UPDATER:", problems))
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("ok  ", name)
            except AssertionError as e:
                failed += 1; print("FAIL", name); print(e)
    print(f"\n{PASSED} checks passed" + (f", {failed} FAILED (a reminder, not a block: see above)" if failed else ""))
    sys.exit(1 if failed else 0)
