"""Guided terminal wizard: one command that walks a first-time user from a fresh
checkout to a flashed MX5, wrapping the existing subcommands. It NEVER reimplements
or relaxes a gate — every build/verify/flash goes through the same functions as the
individual commands, including the full flash gate and the explicit "FLASH" confirm
before any bytes are written. It only adds plain prompts and ordering.

Run:  python3 -m hrpatch wizard            # build + verify + guided flash
      python3 -m hrpatch wizard --revert   # guided return to stock 2.7
"""
from __future__ import annotations
import os, re, sys, shutil, subprocess
from . import hostos
from . import DISPLAY_NAME

# Plain 7-bit ASCII, within 80 columns, so it renders in any terminal. Heavy,
# slanted block caps echoing the MX5-FLEX wordmark. If you rename, regenerate it.
BANNER = r"""
    __  ____  __ ______      ________    _______  __
   /  |/  / |/ // ____/     / ____/ /   / ____/ |/ /
  / /|_/ /|   //___ \______/ /_  / /   / __/  |   /
 / /  / //   |____/ /_____/ __/ / /___/ /___ /   |
/_/  /_//_/|_/_____/     /_/   /_____/_____//_/|_|

      run HeadRush Flex Prime on the HeadRush MX5
unofficial  .  at your own risk  .  tested on several MX5s  .  no warranty
"""


def _ask(prompt: str, default: str = "") -> str:
    try:
        raw = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print("\naborted."); raise SystemExit(1)
    return raw or default


def _yesno(prompt: str, default_no: bool = True) -> bool:
    suffix = " [y/N] " if default_no else " [Y/n] "
    ans = _ask(prompt + suffix).lower()
    if not ans:
        return not default_no
    return ans in ("y", "yes")


def _clean_path(raw: str) -> str:
    """Normalise a path the way a shell would for a value typed or dragged into the
    terminal, so all the usual forms work:
      • dragged into Terminal      -> backslash-escaped spaces/punctuation (\\ x -> x)
      • quoted                     -> "a/b c" or 'a/b c' (surrounding quotes stripped)
      • home-relative              -> ~ and ~user expanded, $VARS expanded
    A fully quoted value is taken literally (no un-escaping) the way a shell does."""
    s = (raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1]                       # fully quoted: literal content, no un-escaping
    else:
        s = re.sub(r"\\(.)", r"\1", s)    # unquoted: un-escape "\<char>" (e.g. "\ " -> " ")
    return os.path.expanduser(os.path.expandvars(s))


def _prompt_path(prompt: str, what: str, kind: str = "file") -> str:
    """Ask for a path and keep asking until it exists; never exit on a bad path.
    Accepts dragged (escaped), quoted and ~ paths. kind is 'file' or 'dir'."""
    check = os.path.isdir if kind == "dir" else os.path.isfile
    noun = "folder" if kind == "dir" else "file"
    while True:
        p = _clean_path(_ask(prompt))
        if not p:
            print(f"  ! {what}: please enter a path (Ctrl-C to abort).")
        elif check(p):
            return p
        else:
            print(f"  ! {what}: {noun} not found: {p!r} — try again.")


def _prompt_build_dir(prompt: str, default: str = ".") -> str:
    """Ask for a build folder (need not exist yet); accepts dragged/quoted/~ paths."""
    p = _clean_path(_ask(prompt, default)) or default
    os.makedirs(p, exist_ok=True)
    return p


def _rule(title: str):
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)


def _update_mode(msg="put the MX5 into firmware-update mode"):
    print(
        f"\nNow {msg}:\n"
        "  1. power it off,\n"
        "  2. hold footswitches 1 + 2,\n"
        "  3. power it on while holding them,\n"
        "  4. connect the USB cable to this computer.")
    _ask("\nPress Enter when the MX5 is in update mode and connected... ")


def _diagnostic_checkpoint():
    """Exact pass/fail signs to check after the diagnostic flash, before the live image.

    The diagnostic boot deliberately HOLDS the Flex app (its enable link is dropped) and
    hands the USB gadget to the read-only backup+probe instead, so there is nothing to
    'look sane' on screen. Judge it from the computer, not the pedal's display."""
    _rule("Diagnostic flashed — how to tell if it passed")
    print(
        "IMPORTANT: on this diagnostic boot the normal Flex screen will NOT appear. The app\n"
        "is held on purpose; the pedal exposes read-only USB disks to this computer instead.\n"
        "The tool already rebooted the MX5 into this diagnostic image, so leave USB connected\n"
        "and WAIT A FEW MINUTES — the on-device probe waits up to 120 s for the sound card and\n"
        "MIDI port before it finishes. (Power-cycle normally, NOT into update mode, only if it\n"
        "does not come back up.)\n"
        "\n"
        "PASS — both of these are true:\n"
        "  1. One or more READ-ONLY USB disks appear on this computer (the eMMC image disk,\n"
        "     plus a small ~1 MiB probe disk).\n"
        "  2. The probe text shows all FOUR of:\n"
        "       • /dev/mali0        (GPU device present)\n"
        "       • /dev/fb0          (framebuffer present)\n"
        "       • the HG04 sound card\n"
        "       • the \"HG04 Control Surface MIDI 1\" port\n"
        "     The quickest tell is the probe's summary line reading:  card=yes seq=yes\n"
        "\n"
        "FAIL — any of: no USB disk appears; the probe says \"No such file\" for /dev/mali0 or\n"
        "/dev/fb0; or the summary line shows card=no or seq=no.\n")
    if sys.platform == "darwin":
        print("macOS: if a dialog says a disk is unreadable, click **Ignore** or **Eject** —\n"
              "       NEVER **Initialize** (Initialize tries to write the disk).\n")
    print(
        "Reading the probe text: the probe disk is raw text (no filesystem), so the wizard\n"
        "can't safely auto-mount it (it can't tell which raw disk is yours without risking the\n"
        "wrong one). Read it yourself, READ-ONLY, from another terminal.\n")
    _list_new_disks(
        "Leave the MX5 running the diagnostic image with USB connected, WAIT a few minutes for\n"
        "the disks to appear, then press Enter to show only the new disk(s)... ")
    print(
        "\nPick the small (~1 MiB) read-only disk from the new disk(s) above and read its first MiB:\n"
        "  macOS:  sudo dd if=/dev/rdiskN bs=1m count=1 2>/dev/null | strings | less\n"
        "  Linux:  sudo dd if=/dev/sdX  bs=1M count=1 2>/dev/null | strings | less\n"
        "and look for the four signs above (and the `card=yes seq=yes` line).\n")


def _disk_raw():
    """Raw disk listing text for this platform, or '' on failure."""
    try:
        if sys.platform == "darwin":
            return subprocess.run(["diskutil", "list"], capture_output=True, text=True, timeout=10, env=hostos.c_env()).stdout
        return subprocess.run(["lsblk", "-o", "NAME,SIZE,MODEL,TRAN"],
                              capture_output=True, text=True, timeout=10, env=hostos.c_env()).stdout
    except Exception:
        return ""


def _disk_blocks(raw: str):
    """Parse a listing into an ordered {disk-id: block-text}. A 'block' is the disk's
    own line plus its indented/child lines, so a whole new disk can be shown on its own."""
    import collections
    blocks = collections.OrderedDict()
    cur = None
    for line in raw.splitlines():
        if sys.platform == "darwin":
            m = re.match(r"^(/dev/disk\d+)\b", line)
            if m:
                cur = m.group(1); blocks[cur] = [line]; continue
        else:
            m = re.match(r"^(sd[a-z]+|nvme\d+n\d+|mmcblk\d+|vd[a-z]+)\b", line)
            if m:
                cur = m.group(1); blocks[cur] = [line]; continue
        if cur is not None:
            blocks[cur].append(line)
    return collections.OrderedDict((k, "\n".join(v).rstrip()) for k, v in blocks.items())


def _list_disks():
    """Best-effort list of attached disks, to help the user pick the dd source."""
    raw = _disk_raw()
    if raw.strip():
        print(raw.rstrip())
    else:
        print("  (could not list disks automatically — use Disk Utility / lsblk)")


def _list_new_disks(wait_prompt: str):
    """List disks BEFORE, let the user do the step and wait (Macs have long disk lists),
    then re-list and show ONLY the disks that are new — so the MX5's disk is easy to spot.
    Falls back to the full listing if the diff can't be computed."""
    before_raw = _disk_raw()
    before = _disk_blocks(before_raw)
    print("Disks attached now (BEFORE):")
    if before_raw.strip():
        print(before_raw.rstrip())
    else:
        print("  (could not list disks automatically — use Disk Utility / lsblk)")
    _ask("\n" + wait_prompt)
    after_raw = _disk_raw()
    after = _disk_blocks(after_raw)
    new_ids = [d for d in after if d not in before]
    if new_ids:
        print("\nNEW disk(s) that appeared — this is the MX5:")
        for d in new_ids:
            print(after[d])
    elif after_raw.strip():
        print("\nNo new disk was detected automatically. Full current list "
              "(find the MX5's disk yourself):")
        print(after_raw.rstrip())
    else:
        print("\n  (could not list disks automatically — use Disk Utility / lsblk)")


# ---------------------------------------------------------------- backup phase
def _backup_phase(mx5: str, flex: str, outdir: str) -> bool:
    """Guide the user through backing up BEFORE flashing. Returns True to proceed.

    Two layers, honestly scoped:
      1. Content backup over USB Transfer — proven, safe, and the one that matters
         for rigs/IRs/presets. Strongly recommended; we confirm they did it.
      2. Optional full raw eMMC image via the read-only backup gadget — a deeper
         safety net, but it needs an extra flash and a manual `dd`, and it can image
         but NOT be written back through this toolkit. Opt-in.
    """
    _rule("Backup — do this before flashing")
    print(
        "What a backup here does and does NOT cover:\n"
        "  • Your data partition (rigs, setlists, presets, loops, IRs, and on the\n"
        "    hybrid your NAM files) is NOT erased by installing the hybrid or by the\n"
        "    revert to stock — both write only the rootfs. So your content normally\n"
        "    survives the round trip on its own.\n"
        "  • The surest content backup is USB Transfer: copy your rigs/IRs/presets off\n"
        "    to this computer now. That is proven and is what you would restore from.\n")
    if not _yesno("Have you copied your content off over USB Transfer (or don't need to)?"):
        print("\nDo that first (Global Settings -> ... -> USB Transfer), then re-run. Nothing flashed.")
        return False

    if _yesno("\nAlso make a full raw image of the whole device? (advanced, optional)"):
        _rule("Full raw backup (optional, advanced)")
        print(
            "This flashes a read-only imaging mode (stock rootfs + a boot service that\n"
            "exposes the eMMC to this computer as a READ-ONLY USB disk), then you image it\n"
            "with `dd`. Notes, plainly:\n"
            "  • It is ANOTHER rootfs flash. The imaging mode has been run on the one tested\n"
            "    MX5; it is read-only, so if it fails it exposes nothing and writes nothing.\n"
            "  • It can IMAGE the device but, by design, this toolkit will not write an\n"
            "    image back (no low-level restore path — that is the main brick risk we\n"
            "    refuse to take). The raw image is forensic insurance, not a one-click undo.\n"
            "  • `dd` is run by YOU against the disk you pick — picking the wrong disk can\n"
            "    overwrite data on THIS computer, so the wizard will not run it for you.\n")
        if _yesno("Proceed with the full raw backup now?"):
            recon = os.path.join(outdir, "recon.img")
            print("\nBuilding the read-only imaging rootfs...")
            from . import cli
            from . import build as B  # noqa: F401  (backup lives in recon/backup via CLI)
            rc = cli.main(["backup", mx5, recon])
            if rc != 0:
                print("\nCould not build the imaging rootfs — skipping the full backup.")
            else:
                recon_img = recon + ".rootfs.img"
                _update_mode("put the MX5 into update mode to flash the imaging rootfs")
                print(">> Flashing the READ-ONLY imaging rootfs. You will type FLASH.")
                if cli.main(["flash-rootfs", recon_img, "--stock", mx5]) != 0:
                    print("\nImaging-rootfs flash did not complete. You can revert to stock and retry.")
                else:
                    print(
                        "\nThe tool already rebooted the MX5 into the imaging image; leave USB\n"
                        "connected and it should appear on this computer as a READ-ONLY USB disk\n"
                        "(power-cycle normally only if it does not come back). Then, in ANOTHER\n"
                        "terminal, image it with dd.\n")
                    _list_new_disks(
                        "Leave the MX5 running with USB connected, wait for the disk to appear, then\n"
                        "press Enter to show only the new disk(s)... ")
                    print(
                        "\nExample (replace DISK with the MX5's disk from the new disk(s) above — be sure!):\n"
                        "  macOS:  sudo dd if=/dev/rdiskN of=mx5-full-backup.img bs=4m\n"
                        "  Linux:  sudo dd if=/dev/sdX of=mx5-full-backup.img bs=4M status=progress\n")
                    _ask("Press Enter once you have captured mx5-full-backup.img and checked its size... ")
                    print("\nNow revert to stock before installing the hybrid. The device is booted in\n"
                          "read-only imaging mode, so put it back into update mode first:")
                    _update_mode("put the MX5 back into update mode to restore stock")
                    if _revert_flash(mx5) != 0:
                        print("\nThe stock restore did not complete, so the imaging rootfs may still be\n"
                              "installed. Re-enter update mode (footswitch 1 + 2 at power-on) and run\n"
                              "`python3 -m hrpatch wizard --revert` before flashing anything else. Stopping.")
                        return False
    print("\nRemember: you can always return to stock later with:  python3 -m hrpatch wizard --revert")
    return True


# ---------------------------------------------------------------- revert
def _writable_dir(preferred: str) -> str:
    return preferred if (preferred and os.access(preferred, os.W_OK)) else os.getcwd()


def _revert_flash(mx5: str) -> int:
    """Flash the stock MX5 2.7 rootfs (extracted from the official installer) — the
    proven return-to-stock path. Rootfs only; the data partition is not touched."""
    from . import cli, backup as BK, recon as R
    outdir = _writable_dir(os.path.dirname(os.path.abspath(mx5)))
    stock = os.path.join(outdir, "stock-rootfs.img")
    try:
        sha, _size = BK.extract_stock_rootfs(mx5, stock)
    except Exception as e:
        print(f"*** could not prepare the stock rootfs from the installer: {e} ***")
        return 2
    if not R.is_known_stock_rootfs(sha):
        print("*** That MX5 installer is not a recognised stock 2.7 image — cannot revert from it. ***")
        return 2
    print(">> Flashing STOCK 2.7. You will be asked to type FLASH.")
    return cli.main(["flash-rootfs", stock, "--stock", mx5])


def revert(argv=None) -> int:
    print(BANNER)
    _rule("Return to stock 2.7")
    print(
        "This rebuilds HeadRush's stock MX5 2.7 rootfs from YOUR official installer and\n"
        "flashes it (rootfs only). Your data partition — rigs, IRs, presets, NAM — is\n"
        "left untouched. You will be asked to type FLASH before anything is written.\n")
    mx5 = _prompt_path("  Path to the MX5 2.7 installer: ", "MX5 installer")
    if not _yesno("Revert to stock now?"):
        print("ok — nothing was flashed."); return 1
    _update_mode()
    rc = _revert_flash(mx5)
    if rc == 0:
        print("\nBack to stock 2.7. Power-cycle normally; your content should be as you left it.")
    else:
        print("\nRevert did not complete. You can retry; footswitch 1+2 re-enters update mode.")
    return rc


# ---------------------------------------------------------------- main wizard
def run(argv=None) -> int:
    argv = list(argv or [])
    if "--revert" in argv or "revert" in argv:
        return revert(argv)

    from . import cli, build as B, preflight

    print(BANNER)
    _rule(f"{DISPLAY_NAME} — guided install wizard")
    print(
        "This walks you through building and flashing a Flex Prime hybrid for your\n"
        "HeadRush MX5, one step at a time. It wraps the normal commands and will ask\n"
        "you to type FLASH before anything is written. Nothing is flashed until you do.\n\n"
        "Ctrl-C aborts at any prompt. To undo later:  python3 -m hrpatch wizard --revert")
    if not _yesno("\nContinue?", default_no=False):
        print("ok — nothing done."); return 1

    # 1. preflight
    _rule("Step 1 of 6 - checking your tools")
    if preflight.run() != 0:
        print("\nFix the missing tools (run ./setup.sh) and start the wizard again.")
        return 1

    # 2. installers
    _rule("Step 2 of 6 - your official HeadRush installers")
    print("You supply both installers yourself (this toolkit ships no firmware).")
    print("Tip: you can drag a file from Finder into this window, or paste a quoted or ~ path.")
    flex = _prompt_path("  Path to the Flex Prime 5.2.0 installer: ", "Flex installer")
    mx5 = _prompt_path("  Path to the MX5 2.7 installer: ", "MX5 installer")
    outdir = _prompt_build_dir("  Folder to build into [current dir]: ")
    diag = os.path.join(outdir, "diag.img")
    live = os.path.join(outdir, "live.img")

    # 3. build
    _rule("Step 3 of 6 - building the diagnostic + live images (a few minutes)")
    # v7.7 item 20: the mx5-flex logo + release-notes notice are ALWAYS included — not optional.
    r = B.build_stage1(flex, mx5, diag, live, make_update_img=False, swap_logo=True,
                       cache_dir=os.path.join(outdir, "cache"), print_timings=False)
    diag_img = r["diag"]["rootfs_img"]
    live_img = r["live"]["rootfs_img"]
    print(f"  built diagnostic: {diag_img}")
    print(f"  built live:       {live_img}")

    # 4. verify (full gate + receipt, no flash)
    _rule("Step 4 of 6 - proving each image (official Flex rootfs + only the listed changes)")
    for name, img in (("diagnostic", diag_img), ("live", live_img)):
        print(f"\n-- verifying the {name} image --")
        if cli.main(["verify-stage1", img, "--stock", mx5, "--flex", flex]) != 0:
            print(f"\n*** the {name} image did NOT verify - stopping. Nothing was flashed. ***")
            return 1

    # 5. backup
    _rule("Step 5 of 6 - backup")
    if not _backup_phase(mx5, flex, outdir):
        return 1

    # 6. guided flash
    _rule("Step 6 of 6 - flashing (this is the point of no quick undo)")
    if not _yesno("Ready to flash the hybrid now?"):
        print("ok - nothing was flashed. Re-run the wizard when you're ready."); return 1
    _update_mode()

    print("\n>> Flashing the DIAGNOSTIC image first. You will be asked to type FLASH.")
    if cli.main(["flash-rootfs", diag_img, "--stock", mx5, "--flex", flex]) != 0:
        print("\nThe diagnostic flash did not complete. Stopping before the live image.\n"
              "Return to stock any time with:  python3 -m hrpatch wizard --revert")
        return 1

    _diagnostic_checkpoint()
    if not _yesno("Did the diagnostic pass (read-only disks appeared and the probe shows the four signs)?",
                  default_no=True):
        print("\nDiagnostic did NOT pass. Do not flash the live image. Capture the probe text if you\n"
              "can, then return to stock:  python3 -m hrpatch wizard --revert")
        return 1
    if not _yesno("Flash the LIVE image over it now?", default_no=False):
        print("Stopped after the diagnostic. Re-run the wizard (or flash-rootfs) for the live image later.")
        return 0

    _update_mode("put the MX5 back into update mode for the live image")
    print(">> Flashing the LIVE image. You will be asked to type FLASH.")
    if cli.main(["flash-rootfs", live_img, "--stock", mx5, "--flex", flex]) != 0:
        print("\nThe live flash did not complete. Return to stock with:\n"
              "  python3 -m hrpatch wizard --revert")
        return 1

    _rule("Done - first boot")
    print(
        "The tool already rebooted the MX5 after flashing, so just let it restart on its own —\n"
        "power-cycle it yourself ONLY if it does not come back up. Flex Prime should come up.\n"
        "Check: screen + touch, knobs,\n"
        "footswitches + lights, load a NAM model, PLUG IN A GUITAR to confirm sound, try\n"
        "the looper, save a preset and restart to confirm it persisted.\n\n"
        "Load your own NAM files over USB Transfer. Do NOT run updates from the device.\n"
        "To go back to stock at any time:  python3 -m hrpatch wizard --revert")
    return 0
