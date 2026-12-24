"""
Tests for "Install Hardware Test" (hrpatch/diagnose.py), its report disk (hrpatch/fatimg.py), the
on-device probe, and the az01b board overlay (rk3288-az01b.dtbo) in the live and test images.

No hardware: the MX5 is test_desktop's simulated fastboot device, the disks are fakes, and the
three disk providers (macOS, Linux, Windows) are driven with the text their system tools print,
so every provider is tested on every platform.

Run:  python3 tests/test_check.py
"""
import hashlib, io, json, os, plistlib, re, shutil, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)
from hrpatch import app as A, diagnose as D, fatimg, jsonui as J, knowngood as KG, recon as R, sanitize as S
import test_desktop as TD

NOTICE = ("Install Hardware Test: this temporarily replaces your MX5's firmware with a test system. For about 10 minutes your MX5 "
          "can't be used as a pedal and stays on its loading screen; that's expected. When the test finishes, you choose: go back "
          "to the original firmware (about a minute), or install Flex Prime if every part passed. Your rigs, presets and settings "
          "are not changed.")

PASSED = 0
def ok(cond, name):
    global PASSED
    if not cond:
        raise AssertionError(name)
    PASSED += 1


def _report(screen="pass", graphics="pass", sound="pass", controls="pass", board="az01", hs200="yes",
            pcb="AZ05B rev 2", extra="", env_keys="same", data=(7340032, 5242880), usb=("no", "no", 0)):
    return ("=== az01 Stage 1 first-boot probe v2 (collected Tue Dec 22 12:00:00 UTC 2026) ===\n\n"
            "=== RESULT: pass/fail for each part (the app reads these lines) ===\n"
            f"result screen={screen}\nresult graphics={graphics}\nresult sound={sound}\nresult controls={controls}\n" +
            (f"result board_name={board}\nresult board={board}\nresult env_partition=found\n" if board else "") +
            (f"result env_keys={' '.join(sorted(D.TESTED_ENV_KEYS)) if env_keys == 'same' else env_keys}\n" if env_keys is not None else "") +
            (f"result pcb={pcb}\n" if pcb else "") +
            (f"result data_staged=yes\nresult hybrid_bind=yes\nresult data_total_kb={data[0]}\nresult data_used_kb=1\nresult data_free_kb={data[1]}\n"
             f"result usb_img={usb[0]}\nresult usb_flag={usb[1]}\nresult usb_img_kb={usb[2]}\n" if data else "") +
            f"result emmc_hs200_1_8v={hs200}\nresult emmc_timing=9 (mmc HS200)\nresult board_overlay_file=yes\n"
            "result failed_units=0\nresult waited=0s\n\n" + extra + "\n=== end of Stage 1 probe ===\n").encode()

VIDPID = "0763:5017"
def _disk(i="/dev/disk9", **over):
    c = {"id": i, "size": D.REPORT_SIZE, "external": True, "usb": True, "removable": True, "vidpid": VIDPID,
         "volumes": [{"label": "MX5REPORT", "mount": None, "dev": i + "s1"}]}
    c.update(over)
    return c


# --------------------------------------------------------------------------- the report disk
def test_report_disk_template_is_a_valid_fixed_fat_volume():
    t = fatimg.template()
    ok(len(t) == fatimg.DISK_BYTES == D.REPORT_SIZE == 1048576, "the disk is exactly 1 MiB (the size the app looks for)")
    ok(t == fatimg.template(), "the template is the same bytes every time (it is part of the pinned check image)")
    ok(fatimg.DATA_OFFSET == fatimg.DATA_SEEK_512 * 512 and fatimg.DATA_OFFSET + fatimg.REPORT_BYTES <= len(t),
       "REPORT.TXT is one run that starts on a sector and fits on the disk")
    ok(t[fatimg.DATA_OFFSET:].startswith(fatimg.PLACEHOLDER), "it starts out holding the 'collecting' placeholder")
    ok(fatimg.report_text(fatimg.read_report(t)) == fatimg.PLACEHOLDER.rstrip(b"\n"), "read back from the whole disk")
    part = t[8 * 512:]
    ok(fatimg.report_text(fatimg.read_report(part)) == fatimg.PLACEHOLDER.rstrip(b"\n"), "and from the partition alone")
    # what the probe does on the MX5: overwrite the file's data in place, nothing else
    text = _report()
    disk = bytearray(t); disk[fatimg.DATA_OFFSET:fatimg.DATA_OFFSET + len(text)] = text
    ok(fatimg.report_text(fatimg.read_report(bytes(disk))) == text.rstrip(b"\n"), "a report written in place reads back")
    ok(disk[:fatimg.DATA_OFFSET] == t[:fatimg.DATA_OFFSET], "the FAT and the directory were not touched")
    full = b"x" * fatimg.REPORT_BYTES
    ok(fatimg.read_report(fatimg.template(full)) == full, "a report that fills the file completely")
    try:
        fatimg.template(full + b"x"); ok(False, "too large must be refused")
    except ValueError:
        ok(True, "a text larger than the file is refused")
    for bad, what in ((b"", "nothing"), (b"\x00" * 1048576, "an empty disk"), (os.urandom(4096), "noise"),
                      (t.replace(b"MX5REPORT", b"OTHERDISK"), "another label"),
                      (t.replace(b"REPORT  TXT", b"OTHER   TXT"), "no REPORT.TXT")):
        try:
            fatimg.read_report(bad); ok(False, f"{what} must not read as the report disk")
        except fatimg.NotTheReportDisk:
            ok(True, f"{what} is refused")
    if shutil.which("fsck.fat") and shutil.which("mdir"):       # the system's own FAT tools agree (Linux CI)
        d = tempfile.mkdtemp(prefix="hrtest-fat-")
        try:
            img = os.path.join(d, "disk.img"); open(img, "wb").write(bytes(disk))
            pimg = os.path.join(d, "part.img"); open(pimg, "wb").write(bytes(disk[8 * 512:]))
            r = subprocess.run(["fsck.fat", "-n", pimg], capture_output=True, text=True)
            ok(r.returncode == 0, "fsck.fat finds nothing wrong: " + r.stdout[-300:])
            r = subprocess.run(["mdir", "-i", pimg, "::"], capture_output=True, text=True)
            ok("MX5REPORT" in r.stdout and re.search(r"REPORT\s+TXT\s+983040", r.stdout), "mtools lists the label and the file: " + r.stdout)
            r = subprocess.run(["mtype", "-i", pimg, "::REPORT.TXT"], capture_output=True)
            ok(r.stdout.rstrip(b"\n") == text.rstrip(b"\n"), "mtools reads the report as an ordinary file")
        finally:
            shutil.rmtree(d, ignore_errors=True)
    else:
        print("     (fsck.fat / mtools not here: the cross-check with the system's FAT tools was not run)")


def test_check_image_carries_the_template_and_the_probe_agrees_with_it():
    from hrpatch import stage1 as S1
    probe = open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh"), encoding="utf-8").read()
    ok(f'REPORT_SEEK="${{AZ01_REPORT_SEEK:-{fatimg.DATA_SEEK_512}}}"' in probe
       and f'REPORT_BYTES="${{AZ01_REPORT_BYTES:-{fatimg.REPORT_BYTES}}}"' in probe
       and f'TEMPLATE="${{AZ01_REPORT_TEMPLATE:-{S1.REPORT_TEMPLATE_PATH}}}"' in probe,
       "the probe's seek, size and template path are the ones the template was made with")
    ok('head -c "$REPORT_BYTES"' in probe and 'bs=512 seek="$REPORT_SEEK" conv=notrunc' in probe,
       "the probe never writes more than the file's size and never truncates the disk")
    ok("mkfs" not in probe.replace("no mkfs", "") and "timeout " not in re.sub(r"(?m)^\s*#.*$", "", probe).replace("timeout|timed out", ""),
       "no mkfs and no timeout command (stock BusyBox has neither)")
    ok("serial-number" not in probe, "the device tree's serial-number is never read")
    for path in ("inmusic,az01-pcb-rev", "inmusic,az01-pcb-suffix", "inmusic,$pcb_key-pcb-rev", "inmusic,$pcb_key-pcb-suffix", "$SYS/firmware/devicetree/base",
                 "$DT/$EMMC_NODE/mmc-hs200-1_8v", '"$SYS"/kernel/debug/mmc*/ios', "$DT/model", "$DT/compatible",
                 "^PARTNAME=env$", "$DEV/disk/by-partlabel/env"):
        ok(path in probe, f"the probe reads {path}")
    code = re.sub(r"(?m)^\s*#.*$", "", probe)
    ok(code.count("$env_node") >= 1 and re.findall(r"\S*=\"\$env_node\"", code) == ['if="$env_node"'],
       "the env partition is only ever an INPUT file of dd (read-only), found by name")
    ok(not re.search(r"seek=\d|skip=\d{2,}|\b98304\b|0x18000", code.replace('seek="$REPORT_SEEK"', "")), "no hard-coded offset anywhere")
    pipe = code[code.index("env_all=$("):code.index("env_all=\n")]
    ok("PROBE" not in pipe and ">" not in pipe.replace("2>/dev/null", "") and code.count("$env_all") == pipe.count("$env_all") == 4,
       "the environment is held in a variable only, never written to a file, and dropped at once")
    wanted = re.findall(r"-e '\^([a-z0-9_]+)='", pipe)
    ok(wanted == ["bootcmd", "bootargs", "boot_targets", "boot_scripts", "boot_prefixes", "fdtfile", "az01_bootcmd"],
       f"values are taken of exactly the seven boot variables: {wanted}")
    ok(re.findall(r"grep '\^([a-z_]+)='", pipe) == ["board", "board_name"] and "s/^\\([A-Za-z0-9_.:#+-]\\{1,64\\}\\)=.*/\\1/p" in pipe,
       "plus board and board_name, and the names (cut at the = sign) of the rest")
    from hrpatch import hybrid
    ok(f"DATA_STAGE={hybrid.STAGE_MP}" in probe and f"DATA_NS={hybrid.HYBRID_NS}" in probe and 'BIND_SCRIPT="${AZ01_BIND_SCRIPT:-' + hybrid.BIND_SCRIPT + '}"' in probe
       and hybrid.BIND_SERVICE in probe, "the data paths come from the bind script, with hybrid.py's own values as the fallback")
    look = code[code.index('publish "$PROBE_HEAD" "$PROBE_PREV" "$PROBE_TAIL"'):]
    ok('"$DATA_STAGE" "$DATA_STAGE/Evil" "$DATA_MP/Evil" "$DATA_STAGE/$DATA_NS"; do' in look, "four folders are listed, and no other")
    cmds = set(re.findall(r"(?m)^\s+(?:\| )?([a-z]+) ", look[:look.index('> "$PROBE_DATA"')]))
    ok(cmds <= {"echo", "df", "ls", "for", "sed", "head", "done"} and "ls -lA" in look and "-R" not in look and "cat " not in look.split('> "$PROBE_DATA"')[0]
       and "du " not in look and "find " not in look, f"the look at the data partition is df and ls of one level only: {cmds}")
    ok(code.index('publish "$PROBE_HEAD" "$PROBE_TAIL"') < code.index('df -k "$DATA_STAGE"'),
       "a complete report is on the disk BEFORE the data partition is looked at")
    for w in ("mount ", "umount", "rm -rf", "mkfs", "fw_setenv", "> /dev", "of=\"$env_node\"", "of=$DEV"):
        ok(w not in look and (w not in code or w in ("mount ",)), f"nothing here can change the MX5: {w!r}")
    ok("overlay was applied" not in probe and "board=az01b; hs200" not in probe and "does not identify the board" in probe,
       "mmc-hs200-1_8v is raw info: nothing about the board is inferred from the device tree")


def _uboot_env(pairs, *, redundant=False, crc=b"\x8a\x42\x0a\x31", size=32768, tail=b"\xff"):
    """A U-Boot environment as it sits in the "env" partition: a 4-byte CRC (5 bytes with the
    "active" flag of a redundant environment), NUL-separated key=value pairs, a second NUL at the
    end, then whatever the flash held before."""
    body = b"".join(p + b"\x00" for p in pairs) + b"\x00"
    head = crc + (b"\x01" if redundant else b"")
    return head + body + tail * (size - len(head) - len(body))

ENV_OTHER = [b"bootdelay=1", b"ethaddr=00:11:22:33:44:55", b"serial#=HR0123456789", b"xboard=wrong", b"myboard_name=wrong",
             b"bootcmd=if test ${board_name} = az01b; then echo board_name=fooled; fi"]
SECRET_VALUES = ("00:11:22", "SECRETVALUE", "leftover-from-a-mod", "0x61000000", "HR0123456789", "HRSER999")

def _full_env(extra=(), drop=(), **over):
    """An environment with exactly the tested unit's variable names (plus `extra`, minus `drop`).
    Every value that must NOT be reported carries SECRETVALUE."""
    vals = {k: "SECRETVALUE-" + k for k in D.TESTED_ENV_KEYS}
    vals.update(board="az01", board_name="az01", bootcmd="run az01_bootcmd; setenv serial# HRSER999; run distro_bootcmd",
                bootargs="console=ttyS2,115200 androidboot.serialno=HR0123456789 rootwait", boot_targets="mmc1 mmc0",
                boot_scripts="boot.scr.uimg boot.scr", boot_prefixes="/ /boot/", az01_bootcmd="mmc dev 1; run mmc_boot")
    vals.update(over)
    for k in drop: vals.pop(k, None)
    pairs = [f"{k}={v}".encode() for k, v in vals.items()] + list(extra)
    return _uboot_env(pairs)



DATA_TREE = {
    "Evil/evil.db": b"SQLITE-CONTENTS-PRIVATE" * 10,
    "Evil/Rigs/PRIVATE Rig Name.rig": b"RIG-CONTENTS-PRIVATE",
    "Evil/Impulses/PRIVATE IR Name.wav": b"IR-CONTENTS-PRIVATE",
    "Evil/mx5bridge/state/PRIVATE-bridge-state.json": b"{}",
    "Evil/mx5bridge/evil.db.bak-PRIVATE": b"BACKUP-CONTENTS-PRIVATE",
    "Evil/.Trash/PRIVATE deleted rig.rig": b"x",
    "lolgab-leftover.sh": b"#!/bin/sh\nMOD-SCRIPT-CONTENTS-PRIVATE\n",
    "forge/SECONDLEVEL/DEEP-PRIVATE-NAME.json": b"{}",
    ".hidden-flag": b"",
    "hybrid/Evil/evil.db": b"HYBRID-DB-CONTENTS-PRIVATE",
    "hybrid/Evil/usb.img": b"\x00" * 4096,
    "hybrid/Evil/Rigs/HYBRID PRIVATE Rig.rig": b"x",
    "hybrid/overlay/THIRDLEVEL/DEEP-PRIVATE-ETC": b"x",
}


FAKE_JOURNALCTL = r"""#!/bin/sh
# Stands in for journalctl in the probe tests: answers from the files in the -D folder, the way
# the real one would for these options. Any other option is an error; every call is noted.
echo "$*" >> "$FAKE_JOURNALCTL_CALLS"
dir=; boot=; units=; list=no; onlymsg=no; host=yes; match=
while [ $# -gt 0 ]; do
    case "$1" in
        -D) dir=$2; shift ;;
        -b) boot=$2; shift ;;
        -u) units="$units $2"; shift ;;
        -p) [ "$2" = 4 ] || exit 1; shift ;;
        -o) [ "$2" = cat ] || exit 1; onlymsg=yes; shift ;;
        --list-boots) list=yes ;;
        --no-hostname) host=no ;;
        --no-pager) ;;
        _PID=1) match=pid1 ;;
        _TRANSPORT=kernel) match=kernel ;;
        *) echo "journalctl: unknown option $1" >&2; exit 1 ;;
    esac
    shift
done
[ -d "$dir" ] || { echo "No journal files were found." >&2; exit 1; }
if [ "$list" = yes ]; then cat "$dir/BOOTS"; exit 0; fi
[ -n "$boot" ] || { echo "journalctl: the probe must name the boot" >&2; exit 1; }
files=
for u in $units; do files="$files $dir/$boot.$u"; done
[ -n "$match" ] && files="$dir/$boot.$match"
[ -z "$units" ] && [ -z "$match" ] && files=$(ls "$dir/$boot".* 2>/dev/null)      # the whole start
for f in $files; do [ -f "$f" ] && cat "$f"; done | if [ "$onlymsg" = yes ]; then sed -e 's/^[^|]*|[^|]*|//'
    elif [ "$host" = yes ]; then sed -e 's/|/ PRIVATEHOSTNAME /' -e 's/|/: /'
    else sed -e 's/|/ /' -e 's/|/: /'; fi
exit 0
"""

def _prev_journal(folder, boots):
    """A made-up journal folder for FAKE_JOURNALCTL. `boots` is oldest first: (boot id, {source:
    [(ident, message), ...]}), the sources being unit names, "pid1" and "kernel"."""
    os.makedirs(folder)
    lines = ["IDX BOOT ID                          FIRST ENTRY                 LAST ENTRY"]
    for i, (bid, src) in enumerate(boots):
        lines.append(f"{i - len(boots) + 1:>3} {bid} Mon 2026-12-2{i} 10:00:00 UTC Mon 2026-12-2{i} 10:09:00 UTC")
        for name, entries in src.items():
            with open(os.path.join(folder, f"{bid}.{name}"), "w") as f:
                for n, (ident, msg) in enumerate(entries):
                    f.write(f"Dec 2{i} 10:00:{n % 60:02d}|{ident}|{msg}\n")
    open(os.path.join(folder, "BOOTS"), "w").write("\n".join(lines) + "\n")


def _run_probe(work, *, overlay=True, rev=b"2\x00", suffix=b"B\x00", card=True, env=b"default", env_by="sysfs", data=True, bound=True,
               prev=None, probe_env=None, brev=None, brev_suffix=None, free_mib=None, stock_usb=None, hybrid_usb=None, stock_build=None,
               midi=None, files=None):
    """Run the real probe script with sh against a made-up /proc, /sys and /dev."""
    proc, sysd, dev, out = (os.path.join(work, n) for n in ("proc", "sys", "dev", "out"))
    shutil.rmtree(work, ignore_errors=True)
    def put(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").write(data if isinstance(data, bytes) else data.encode())
    put(os.path.join(proc, "asound/cards"), " 0 [HG04           ]: HG04 - HG04\n" if card else "--- no soundcards ---\n")
    if midi:                                                # the control surface's raw MIDI device (a pty stands in for it)
        put(os.path.join(proc, "asound/cards"), " 0 [HG04           ]: HG04 - HG04\n                      HG04\n"
            " 1 [Surface        ]: USB-Audio - HG04 Control Surface\n                      inMusic HG04 Control Surface at usb-ff540000.usb-1, full speed\n")
        os.makedirs(os.path.join(dev, "snd")); os.symlink(midi, os.path.join(dev, "snd", "midiC1D0"))
    for rel, content in (files or {}).items():
        put(os.path.join(work, rel), content)
    put(os.path.join(proc, "asound/seq/clients"), 'Client  20 : "HG04"\n  Port   0 : "HG04 Control Surface MIDI 1" (RWeX)\n')
    put(os.path.join(proc, "device-tree/model"), b"inMusic AZ05 HG04\x00")
    put(os.path.join(proc, "device-tree/compatible"), b"inmusic,hg04\x00inmusic,az05\x00rockchip,rk3288\x00")
    put(os.path.join(proc, "device-tree/dwmmc@ff0f0000/compatible"), b"rockchip,rk3288-dw-mshc\x00")
    if overlay:
        put(os.path.join(proc, "device-tree/dwmmc@ff0f0000/mmc-hs200-1_8v"), b"")
    put(os.path.join(proc, "cmdline"), "console=ttyS2 androidboot.serialno=HR0123456789 root=/dev/mmcblk1p7 ro\n")
    put(os.path.join(proc, "bus/input/devices"), "I: Bus=0003 Vendor=0763 Product=301a\nN: Name=\"HG04\"\nU: Uniq=ABCDEF012345\n")
    put(os.path.join(proc, "mounts"), "/dev/root / ext4 ro 0 0\n")
    put(os.path.join(proc, "asound/pcm"), "00-00: HG04 PCM\n")
    put(os.path.join(sysd, "kernel/debug/mmc0/ios"), "clock:\t\t150000000 Hz\ntiming spec:\t9 (mmc HS200)\nsignal voltage:\t1 (1.80 V)\n")
    put(os.path.join(sysd, "block/mmcblk0/device/cid"), "150100" + "4d4b32363432" + "01" + "DEADBEEF" + "a123\n")
    put(os.path.join(sysd, "block/mmcblk0/device/name"), "MK2642\n")
    put(os.path.join(sysd, "block/mmcblk0/device/type"), "MMC\n")
    put(os.path.join(sysd, "block/mmcblk0/size"), "15269888\n")
    put(os.path.join(sysd, "class/drm/card0-DSI-1/status"), "connected\n")
    if rev is not None:
        put(os.path.join(sysd, "firmware/devicetree/base/inmusic,az05-pcb-rev"), rev)
    if suffix is not None:
        put(os.path.join(sysd, "firmware/devicetree/base/inmusic,az05-pcb-suffix"), suffix)
    if brev is not None:                                    # what the app and the MX5's info screen show as "BRev."
        put(os.path.join(sysd, "firmware/devicetree/base/inmusic,az01-pcb-rev"), brev)
    if brev_suffix is not None:
        put(os.path.join(sysd, "firmware/devicetree/base/inmusic,az01-pcb-suffix"), brev_suffix)
    put(os.path.join(dev, "fb0"), b""); put(os.path.join(dev, "mali0"), b"")
    # the eMMC's partitions as sysfs names them; "env" is not the first, and has no fixed place
    for n, name in ((1, "uboot_spl"), (2, "env"), (3, "uboot"), (7, "rootfs")):
        if name == "env" and (env is None or env_by != "sysfs"):
            continue
        put(os.path.join(sysd, f"block/mmcblk0/mmcblk0p{n}/uevent"), f"MAJOR=179\nMINOR={n}\nDEVNAME=mmcblk0p{n}\nDEVTYPE=partition\nPARTN={n}\nPARTNAME={name}\n")
        put(os.path.join(dev, f"mmcblk0p{n}"), b"board_name=decoy\x00board=decoy\x00\x00" if name != "env" else b"")
    if env == b"default":
        env = _uboot_env(ENV_OTHER[:3] + [b"board=az01", b"board_name=az01"] + ENV_OTHER[3:])
    if env is not None:
        put(os.path.join(dev, "mmcblk0p2") if env_by == "sysfs" else os.path.join(dev, "disk/by-partlabel/env"), env)
    env_file = os.path.join(dev, "mmcblk0p2") if env_by == "sysfs" else os.path.join(dev, "disk/by-partlabel/env")
    before = open(env_file, "rb").read() if env is not None else None
    # the data partition mounted aside, with what stock and earlier mods left on it, and the hybrid folder
    stage, mp = os.path.join(work, "mnt", "az01-data"), os.path.join(work, "data")
    if data:
        for rel, content in DATA_TREE.items():
            put(os.path.join(stage, rel), content)
        os.makedirs(os.path.join(stage, "empty-folder"))
        os.symlink("Evil/Rigs/PRIVATE Rig Name.rig", os.path.join(stage, "link-to-a-rig"))
        if bound:
            os.symlink(os.path.join(stage, "hybrid"), mp)          # stands in for the bind mount
    bind = os.path.join(work, "az01-hybrid-data.sh")
    put(bind, f'#!/bin/sh\nset -eu\nSTAGE="{stage}"\nMP="{mp}"\nWHAT="PARTUUID=x"\nNS="hybrid"\n')
    put(os.path.join(proc, "mounts"), "/dev/root / ext4 ro 0 0\n" + (f"/dev/mmcblk0p8 {stage} ext4 rw 0 0\n" if data else "")
        + (f"/dev/mmcblk0p8 {mp} ext4 rw 0 0\n" if data and bound else ""))
    os.makedirs(out)
    tpl = os.path.join(work, "template.img"); open(tpl, "wb").write(fatimg.template())
    had_env = env is not None
    extra_env = dict(probe_env or {})
    if stock_usb is not None and data:                      # the ORIGINAL firmware's USB drive file: (size as a file, bytes really written)
        with open(os.path.join(stage, "Evil", "usb.img"), "wb") as f:
            f.write(b"\x55" * stock_usb[1]); f.truncate(stock_usb[0])
    if stock_build is not None and data:                    # the ORIGINAL firmware's USB drive file, made by the caller
        stock_build(os.path.join(stage, "Evil", "usb.img"))
    if hybrid_usb is not None and data:                     # Flex's own: (size or None for no file, flag there?)
        os.remove(os.path.join(stage, "hybrid", "Evil", "usb.img"))
        if hybrid_usb[0] is not None:
            with open(os.path.join(stage, "hybrid", "Evil", "usb.img"), "wb") as f:
                f.write(b"\x55" * 8192); f.truncate(hybrid_usb[0])
        if hybrid_usb[1]:
            put(os.path.join(stage, "hybrid", "Evil", "new_usb_flag"), "exfat\n")
    if free_mib is not None:                                # df as an MX5 answers: 3.1 GB, a root reserve, this much free
        put(os.path.join(work, "bin", "df"), "#!/bin/sh\nunit=1024\ncase \"$*\" in *-m*) unit=1048576;; esac\n"
            f"free={free_mib}\n" 'echo "Filesystem blocks Used Available Capacity Mounted on"\n'
            '[ -n "$free" ] && echo "/dev/mmcblk0p8 $((3168108 * 1024 / unit)) $(((3168108 - 181248 - free * 1024) * 1024 / unit)) $((free * 1048576 / unit)) 90% /mnt/az01-data"\n')
        os.chmod(os.path.join(work, "bin", "df"), 0o755)
        extra_env.update(PATH=os.path.join(work, "bin") + os.pathsep + os.environ.get("PATH", ""))
    if prev is not None:                                    # the journal of the earlier Flex starts, where the freshener puts it
        if prev != "none":
            _prev_journal(os.path.join(stage, "hybrid", "system", "prev-journal"), prev)
        put(os.path.join(work, "bin", "journalctl"), FAKE_JOURNALCTL)
        os.chmod(os.path.join(work, "bin", "journalctl"), 0o755)
        extra_env.update(PATH=os.path.join(work, "bin") + os.pathsep + os.environ.get("PATH", ""),
                         FAKE_JOURNALCTL_CALLS=os.path.join(work, "journalctl.calls"))
    env = dict(os.environ, AZ01_BIND_SCRIPT=bind, AZ01_PROC=proc, AZ01_SYS=sysd, AZ01_DEV=dev, AZ01_PROBE_DIR=out, AZ01_REPORT_TEMPLATE=tpl,
               AZ01_PROBE_WAIT_TRIES="1", AZ01_PROBE_WAIT_SLEEP="0", AZ01_FS_WAIT_S="0", AZ01_KEXEC_PATHS="/nonexistent/kexec")
    env.update(extra_env)
    env.pop("AZ01_EXTRA_LUN_FILE", None)
    r = subprocess.run(["sh", os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh")], env=env,
                       capture_output=True, text=True, timeout=120)
    if had_env:
        assert open(env_file, "rb").read() == before, "the probe changed the env partition"
    return r, open(os.path.join(out, "probe.img"), "rb").read()


def test_probe_writes_a_report_the_app_can_read():
    if not sys.platform.startswith("linux"):
        print("     SKIP: the probe is a Linux shell script (it runs on the MX5); it is run on the Linux leg only")
        return
    work = tempfile.mkdtemp(prefix="hrtest-probe-")
    try:
        r, disk = _run_probe(os.path.join(work, "a"))
        ok(r.returncode == 0 and len(disk) == D.REPORT_SIZE, f"the probe always exits 0 and the disk keeps its size: {r.stderr[-300:]}")
        ok(disk[:fatimg.DATA_OFFSET] == fatimg.template()[:fatimg.DATA_OFFSET], "only the file's data area was written")
        rep = D.Report(D.report_bytes(disk))
        ok(rep.state == "pass" and rep.all_ok(), f"every part passes on the made-up MX5: {rep.results}")
        ok(rep.board_name == "az01" and rep.results["board"] == "az01" and rep.results["env_partition"] == "found",
           f"board_name comes from the env partition, found by its name: {rep.results}")
        ok(rep.hs200 is True and rep.results["emmc_hs200_1_8v"] == "yes" and rep.board_words() == "az01 (original)",
           "mmc-hs200-1_8v is there (as in the base device tree of every MX5) and the board is still az01")
        ok(rep.pcb == "AZ05B rev 2" and rep.results["pcb_rev"] == "2" and rep.results["pcb_suffix"] == "B", f"board revision: {rep.pcb!r}")
        ok(rep.emmc_timing == "9 (mmc HS200)", f"eMMC timing from debugfs: {rep.emmc_timing!r}")
        t = rep.text
        ok("model: inMusic AZ05 HG04" in t and "inmusic,hg04\ninmusic,az05\nrockchip,rk3288" in t, "model and compatible are recorded")
        ok("board, as HeadRush's stock script reads it: AZ05B rev 2" in t and "board_name: az01 (original)" in t, "the board lines are in the report")
        ok(rep.results["brev"] == "absent" and "board: BRev. not reported" in t and rep.board_lines()[1] == "board: BRev. not reported (AZ05B rev 2 from az05-pcb-rev)",
           f"no inmusic,az01-pcb-rev: said so, and the az05 one is not put in its place: {rep.board_lines()[1]}")
        for other in ("ethaddr=", "00:11:22", "bootdelay=", "decoy", "xboard=", "myboard_name=", "=wrong", "HR0123456789"):
            ok(other not in t, f"no other value of the U-Boot environment is in the report: {other}")
        ok("HR0123456789" not in t and "androidboot.serialno=<masked>" in t, "the serial on the kernel command line is masked")
        ok("DEADBEEF" not in t and "cid: 1501004d4b3236343201XXXXXXXXa123" in t, "the eMMC CID's serial field is masked")
        ok("ABCDEF012345" not in t and "U: Uniq=<masked>" in t, "an input device's unique ID is masked")
        ok(t.index("result screen=") < t.index("=== BOARD") < t.index("=== kernel command line") < t.index("=== failed systemd units")
           < t.index("errors and warnings only") < t.index("=== SCREEN + GRAPHICS") < t.index("=== SOUND + CONTROLS")
           < t.index("=== input devices") < t.index("=== kernel log (FULL"), "results first, errors before listings, the whole kernel log last")
        # the original board: no overlay property; revision properties absent, one at a time
        r, disk = _run_probe(os.path.join(work, "b"), overlay=False, rev=b"1\x00", suffix=None, card=False)
        rep = D.Report(D.report_bytes(disk))
        ok(rep.hs200 is False and rep.pcb == "AZ05 rev 1" and rep.results["pcb_suffix"] == "absent" and rep.board_name == "az01",
           f"no suffix; and a device tree without the property changes nothing about the board: {rep.results}")
        ok(rep.state == "partial" and not rep.sound and rep.screen, "a missing sound card is a fail for sound only")
        r, disk = _run_probe(os.path.join(work, "c"), rev=None, suffix=b"B\x00")
        rep = D.Report(D.report_bytes(disk))
        ok(rep.pcb == "AZ05B rev unknown" and rep.results["pcb_rev"] == "absent", f"no revision property: {rep.results.get('pcb')!r}")
        r, disk = _run_probe(os.path.join(work, "d"), rev=None, suffix=None)
        ok(D.Report(D.report_bytes(disk)).pcb == "AZ05 rev unknown", "neither property: still a line, saying unknown")
        # JP's MX5: the info screen and the Flex app say "B" (inmusic,az01-pcb-rev), the stock script's property says A
        r, disk = _run_probe(os.path.join(work, "brev"), rev=b"A\x00", suffix=None, brev=b"B\x00")
        rep = D.Report(D.report_bytes(disk))
        ok(rep.brev == "B" and rep.results["brev"] == "B" and rep.results["brev_suffix"] == "absent" and rep.pcb == "AZ05 rev A" and rep.results["pcb_rev"] == "A",
           f"both revisions are read, each from its own property: {rep.results.get('brev')!r} {rep.pcb!r}")
        ok(rep.board_lines()[1] == "board: BRev. B (AZ05 rev A from az05-pcb-rev)", f"the summary leads with what users see: {rep.board_lines()[1]}")
        ok("board: BRev. B   (inmusic,az01-pcb-rev: B; inmusic,az01-pcb-suffix: absent; this is what the MX5's info screen shows)" in rep.text
           and "board, as HeadRush's stock script reads it: AZ05 rev A   (inmusic,az05-pcb-rev: A; inmusic,az05-pcb-suffix: absent)" in rep.text, "and the report has both lines")
        ok(rep.text.index("board: BRev. B") < rep.text.index("board, as HeadRush's stock script"), "BRev. first")
        r, disk = _run_probe(os.path.join(work, "brev2"), rev=None, suffix=None, brev=b"C\x00", brev_suffix=b"x\x00")
        rep = D.Report(D.report_bytes(disk))
        ok(rep.board_lines()[1] == "board: BRev. C (AZ05 rev unknown from az05-pcb-rev)" and rep.results["brev_suffix"] == "x", f"only the az01 one: {rep.board_lines()[1]}")
        for bad in ("absent", "empty", "", "B; rm -rf /", "x" * 17):
            ok(D.Report(_report(extra=f"result brev={bad}\n")).board_lines()[1] == "board: BRev. not reported (AZ05B rev 2 from az05-pcb-rev)", f"not a revision: {bad!r}")
        ok(D.Report(_report()).board_lines()[1] == "board: AZ05B rev 2", "a report from before BRev. was read keeps its line")
        # ---- board_name from the U-Boot environment: az01b, another value, missing, garbage
        def board(tag, **k):
            r, disk = _run_probe(os.path.join(work, tag), **k)
            rep = D.Report(D.report_bytes(disk))
            ok(r.returncode == 0 and rep.state == "pass", f"{tag}: the probe still finishes and every part passes")
            return rep
        rep = board("e1", env=_uboot_env([b"board=az01b", b"board_name=az01b"] + ENV_OTHER), overlay=False)
        ok(rep.board_name == "az01b" and rep.board_words() == "az01b (revised)" and "board_name: az01b (revised)" in rep.text,
           "az01b, with board first in the environment (right behind the CRC) and no overlay property in the device tree")
        rep = board("e2", env=_uboot_env(ENV_OTHER + [b"board_name=az01b", b"board=az01b"], redundant=True))
        ok(rep.board_name == "az01b", "a redundant environment (a 5-byte header) reads the same")
        rep = board("e3", env=_uboot_env([b"board_name=az01", b"board=az01"], redundant=True, crc=b"boar"))
        ok(rep.board_name == "az01" and rep.results["board"] == "az01", "a CRC of printable bytes, and board_name right behind the header")
        rep = board("e4", env=_uboot_env([b"board=az02", b"board_name=az02-x"] + ENV_OTHER))
        ok(rep.board_words() == "az02-x (unknown board)" and "board_name: az02-x (unknown board)" in rep.text, "another value is shown as an unknown board")
        rep = board("e5", env=_uboot_env(ENV_OTHER))
        ok(rep.board_name is None and rep.results["board_name"] == "unreadable" and rep.results["env_partition"] == "found"
           and "board_name: unreadable" in rep.text, "the two variables are not in the environment: unreadable")
        rep = board("e6", env=_uboot_env(ENV_OTHER[:2], tail=b"\x00old=1\x00board_name=az01b\x00board=az01b\x00"))
        ok(rep.results["board_name"] == "unreadable", "what lies behind the environment's end (older data) is not read")
        for tag, junk in (("g1", os.urandom(32768)), ("g2", b"\xff" * 32768), ("g3", b"\x00" * 32768), ("g4", b""), ("g5", b"\x01\x02"),
                          ("g6", _uboot_env([b"board_name=" + b"A" * 80 + b";rm -rf /", b"board=$(reboot)"]))):
            rep = board(tag, env=junk)
            if tag == "g6":
                ok(rep.results["board_name"] == "A" * 32 and rep.results["board"] == "reboot" and rep.board_words() == "A" * 32 + " (unknown board)",
                   "a hostile value is cut to 32 plain characters and never run")
            elif tag == "g1":
                ok(rep.board_name not in ("az01", "az01b"), "noise in the env partition is never read as a known board")
            else:
                ok(rep.results["board_name"] == "unreadable" and rep.board_words() == "unreadable", f"garbage in the env partition ({tag}): unreadable")
        rep = board("m1", env=None)
        ok(rep.results["env_partition"] == "missing" and rep.results["board_name"] == "unreadable" and "board_name: unreadable" in rep.text,
           "no partition named env (the decoys in the other partitions are not read): unreadable")
        rep = board("m2", env=_uboot_env([b"board=az01b", b"board_name=az01b"]), env_by="partlabel")
        ok(rep.board_name == "az01b" and rep.results["env_partition"] == "found", "found by /dev/disk/by-partlabel/env when sysfs does not name it")
    finally:
        shutil.rmtree(work, ignore_errors=True)



def test_probe_asks_the_dual_boot_questions_read_only():
    """Groundwork for dual boot, questions only. The hardware test (1) looks whether the kernel
    could hand over to another system, without loading anything and without running the kexec
    program; (2) asks the controller ONCE, with the ten bytes both HeadRush apps send at every
    start, which footswitches were held at power-on, and reports the raw reply, the switches and
    the times; (3) reports the room in the system slot. The app shows it in plain words."""
    code = open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh"), encoding="utf-8").read()
    ASK = bytes.fromhex("f000010500" "1a41" "0000f7")
    sends = re.findall(r"^[^#\n]*>&3.*$", code, re.M)
    ok(len(sends) == 1 and r"printf '\360\000\001\005\000\032\101\000\000\367' >&3" in sends[0], f"one write to the controller in the whole script, the constant question: {sends}")
    ok("".join(chr(int(o, 8)) for o in re.findall(r"\\(\d{3})", sends[0])).encode("latin-1") == ASK, "and those are the bytes F0 00 01 05 00 1A 41 00 00 F7")
    body = "\n".join(l for l in code.splitlines() if not l.lstrip().startswith("#"))
    ok(r"\162" not in body and "1A 72" not in body and "1a 72" not in body and "midiC" in body and body.count("midiC") == 2,
       "the controller's update-mode message (1A 72) is nowhere in what runs, and its device is named only where the question is asked")
    ok(not re.search(r"(?:^|[;&|(])[ \t]*(?:/\S*/)?(kexec|reboot|halt|poweroff)(\s|$)", body, re.M) and not re.search(r"systemctl[^|\n]*(kexec|reboot|poweroff|halt|isolate)", body)
       and '"$p" -' not in body and '"$p";' not in body and "$kx_tool " not in body
       and re.findall(r"kexec_(?!loaded|crash_loaded|tool)\w*", body) == [] and '[ -f "$p" ] && [ -x "$p" ]' in body,
       "the kexec program is never run and nothing is loaded: the script only tests that the file exists")
    # the app's words
    def words(**kv):
        return D.Report(_report(extra="".join(f"result {k}={v}\n" for k, v in kv.items()))).dualboot_lines()
    ok(D.Report(_report()).dualboot_lines() == [], "an older report says nothing about it")
    ok(words(dualboot_kexec="yes", dualboot_kexec_loaded="0", dualboot_kexec_tool="/usr/sbin/kexec", dualboot_cpu1_can_go_offline="yes", dualboot_fs_asked="yes", dualboot_fs_why="ok",
             dualboot_fs_sent_up_s="9.41", dualboot_fs_reply_ms="20", dualboot_fs_value="05", dualboot_fs_held="1+3", rootfs_slot_kb="512000", rootfs_free_kb="51200")
       == ["Dual boot check: the kernel can hand over to another system (kexec and its tool are there; looked at only, not tried)",
           "Dual boot check: the footswitch question was answered in 0.02 s, asked 9.4 s after the system started: 1 and 3 held (05)",
           "Dual boot check: the system slot is 500 MB; the test system's filesystem has 50 MB free"], "JP's sentences")
    ok(words(dualboot_kexec="no", dualboot_kexec_loaded="absent", dualboot_fs_asked="yes", dualboot_fs_why="no-reply", dualboot_fs_no_reply_s="3")
       == ["Dual boot check: the kernel cannot hand over to another system (it has no kexec)", "Dual boot check: the footswitch question got no reply within 3 s"], "cannot, and no reply within N s")
    ok(words(dualboot_fs_asked="yes", dualboot_fs_why="ok", dualboot_fs_value="00", dualboot_fs_held="none", dualboot_fs_reply_ms="7")[0].endswith("answered in 0.01 s: nothing held (00)")
       and words(dualboot_fs_asked="no", dualboot_fs_why="no-controller", dualboot_fs_waited_s="20") == ["Dual boot check: the footswitch question was not asked (the controller did not appear within 20 s)"]
       and "tool is missing" in words(dualboot_kexec="yes", dualboot_kexec_tool="none")[0]
       and words(dualboot_fs_asked="yes", dualboot_fs_why="ok", dualboot_fs_value="16", dualboot_fs_held="2+3+encoder")[0].endswith("2, 3 and the encoder held (16)"), "the other cases")
    class Ui:
        def __init__(self): self.lines = []
        def say(self, text=""): self.lines.append(text)
        green = red = staticmethod(lambda t: t)
        def t(self, a, b): return b
    ui = Ui()
    D._show_report(ui, D.Report(_report(extra="result dualboot_kexec=yes\nresult dualboot_kexec_tool=/usr/sbin/kexec\nresult dualboot_cpu1_can_go_offline=yes\n")))
    ok("Dual boot check: the kernel can hand over to another system (kexec and its tool are there; looked at only, not tried)" in [l.strip() for l in ui.lines], "the summary shows it")
    if not sys.platform.startswith("linux"):
        print("     SKIP: the probe is a Linux shell script (it runs on the MX5); it is run on the Linux leg only")
        return
    import pty, tty, threading, gzip, select, time
    work = tempfile.mkdtemp(prefix="hrtest-dual-")
    try:
        def controller(reply, noise=b""):
            """A pty stands in for the controller's MIDI device: it records everything written to
            it and answers the question once (or never, when reply is None)."""
            master, slave = pty.openpty(); tty.setraw(slave); tty.setraw(master)
            got = bytearray(); stop = threading.Event()
            def run():
                answered = False
                while not stop.is_set():
                    if select.select([master], [], [], 0.05)[0]:
                        try:
                            got.extend(os.read(master, 256))
                        except OSError:
                            return
                    if not answered and ASK in bytes(got) and reply is not None:
                        os.write(master, noise + reply); answered = True
            th = threading.Thread(target=run, daemon=True); th.start()
            def end():
                time.sleep(0.3); stop.set(); th.join(2); os.close(master); os.close(slave)
                return bytes(got)
            return os.ttyname(slave), end
        tool = os.path.join(work, "kexec"); open(tool, "w").write(f'#!/bin/sh\necho ran >> "{work}/kexec-was-run"\n'); os.chmod(tool, 0o755)
        cfg = gzip.compress(b"CONFIG_SMP=y\nCONFIG_HOTPLUG_CPU=y\nCONFIG_KEXEC=y\nCONFIG_KEXEC_CORE=y\nCONFIG_KEXEC_FILE=y\n# CONFIG_ATAGS is not set\nCONFIG_ARM_ATAG_DTB_COMPAT=y\nCONFIG_KEXEC_SIG=n\n")
        files = {"proc/uptime": "9.41 30.00\n", "sys/kernel/kexec_loaded": "0\n", "sys/kernel/kexec_crash_loaded": "0\n", "sys/devices/system/cpu/cpu1/online": "1\n",
                 "sys/firmware/fdt": b"\xd0\x0d\xfe\xed", "proc/config.gz": cfg,
                 "proc/self/mountinfo": "20 1 179:7 / / ro,relatime shared:1 - ext4 /dev/root ro\n", "sys/dev/block/179:7/size": "1024000\n"}
        # 1 and 3 held; other MIDI bytes arrive before the answer
        path, end = controller(bytes.fromhex("f000010500" "1a41" "000105f7"), noise=bytes.fromhex("b0107f"))
        r, disk = _run_probe(os.path.join(work, "a"), midi=path, files=files, probe_env={"AZ01_KEXEC_PATHS": "/nonexistent/kexec " + tool})
        wrote = end(); res = D.Report(D.report_bytes(disk)).results
        ok(r.returncode == 0 and wrote == ASK, f"the controller got exactly the ten bytes, once, and nothing else: {wrote.hex()} {r.stderr[-200:]}")
        ok(res["dualboot_fs_asked"] == "yes" and res["dualboot_fs_why"] == "ok" and res["dualboot_fs_reply_hex"] == "f0 00 01 05 00 1a 41 00 01 05 f7" and res["dualboot_fs_value"] == "05"
           and res["dualboot_fs_held"] == "1+3" and res["dualboot_fs_sent_up_s"] == "9.41" and res["dualboot_fs_reply_up_s"] == "9.41" and res["dualboot_fs_reply_ms"] == "0"
           and res["dualboot_fs_controller_up_s"] == "9.41" and res["dualboot_fs_bytes_received"] == "14" and res["dualboot_fs_no_reply_s"] == "",
           f"the raw reply, the switches and the times since boot: { {k: v for k, v in res.items() if k.startswith('dualboot_fs')} }")
        ok(res["dualboot_kexec"] == "yes" and res["dualboot_kexec_loaded"] == "0" and res["dualboot_kexec_tool"] == tool and res["dualboot_cpu1_can_go_offline"] == "yes" and res["dualboot_fdt"] == "yes"
           and res["dualboot_config"] == "present" and res["dualboot_config_kexec"] == "y" and res["dualboot_config_kexec_file"] == "y" and res["dualboot_config_atags"] == "not-set"
           and res["dualboot_config_arm_atag_dtb_compat"] == "y" and res["dualboot_config_hotplug_cpu"] == "y" and res["dualboot_config_pm_sleep_smp"] == "not-set",
           f"kexec: the files in /sys, the kernel's configuration and the tool: { {k: v for k, v in res.items() if k.startswith('dualboot_k') or k.startswith('dualboot_c')} }")
        ok(not os.path.exists(os.path.join(work, "kexec-was-run")) and open(os.path.join(work, "a", "sys", "kernel", "kexec_loaded")).read() == "0\n", "the kexec program was not run and nothing in /sys was written")
        ok(res["rootfs_slot_kb"] == "512000" and res["rootfs_fs_kb"].isdigit() and res["rootfs_free_kb"].isdigit(), f"the system slot's size and the filesystem's free space: {res['rootfs_slot_kb']} {res['rootfs_free_kb']}")
        lines = D.Report(D.report_bytes(disk)).dualboot_lines()
        ok(lines[0].startswith("Dual boot check: the kernel can hand over to another system") and lines[1] == "Dual boot check: the footswitch question was answered in 0.00 s, asked 9.4 s after the system started: 1 and 3 held (05)"
           and lines[2].startswith("Dual boot check: the system slot is 500 MB;"), f"in plain words: {lines}")
        # nothing held
        path, end = controller(bytes.fromhex("f000010500" "1a41" "000100f7"))
        r, disk = _run_probe(os.path.join(work, "b"), midi=path)
        wrote = end(); res = D.Report(D.report_bytes(disk)).results
        ok(wrote == ASK and res["dualboot_fs_value"] == "00" and res["dualboot_fs_held"] == "none" and res["dualboot_kexec"] == "no" and res["dualboot_kexec_loaded"] == "absent"
           and res["dualboot_kexec_tool"] == "none" and res["dualboot_config"] == "absent", f"nothing held; no kexec, no configuration, no tool: says so: {res}")
        # the controller never answers
        path, end = controller(None)
        r, disk = _run_probe(os.path.join(work, "c"), midi=path, probe_env={"AZ01_FS_REPLY_S": "1"})
        wrote = end(); rep3 = D.Report(D.report_bytes(disk)); res = rep3.results
        ok(wrote == ASK and res["dualboot_fs_asked"] == "yes" and res["dualboot_fs_why"] == "no-reply" and res["dualboot_fs_no_reply_s"] == "1" and res["dualboot_fs_value"] == ""
           and rep3.state == "pass", f"no reply within 1 s: asked once, said so, and the rest of the test is unaffected: {res['dualboot_fs_why']} {wrote.hex()}")
        # no controller at all
        r, disk = _run_probe(os.path.join(work, "d"))
        rep4 = D.Report(D.report_bytes(disk))
        ok(rep4.results["dualboot_fs_asked"] == "no" and rep4.results["dualboot_fs_why"] == "no-controller" and rep4.state == "pass"
           and rep4.dualboot_lines()[1] == "Dual boot check: the footswitch question was not asked (the controller did not appear within 0 s)", "no controller: not asked")
        ok(not any(n.startswith("fs.") for n in os.listdir(os.path.join(work, "a", "out"))), "the question's scratch files are gone")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_probe_reports_leftovers_on_the_data_partition_and_in_the_uboot_env():
    """What an earlier firmware mod may have left behind: the report shows the data partition's
    space and its names ONE level deep, whether the hybrid folder was bound, the NAMES of the
    U-Boot variables and the values of exactly seven of them. Never a file's contents, a deeper
    path or any other value."""
    if not sys.platform.startswith("linux"):
        print("     SKIP: the probe is a Linux shell script (it runs on the MX5); it is run on the Linux leg only")
        return
    work = tempfile.mkdtemp(prefix="hrtest-left-")
    try:
        w = os.path.join(work, "a")
        r, disk = _run_probe(w, env=_full_env())
        rep = D.Report(D.report_bytes(disk)); t = rep.text
        ok(r.returncode == 0 and rep.state == "pass" and rep.board_name == "az01", f"the probe finishes and the parts pass: {r.stderr[-300:]}")
        # ---- the U-Boot environment
        ok(rep.env_keys == sorted(D.TESTED_ENV_KEYS) and rep.env_keys_words() == "env keys: same as the tested unit",
           f"the names are the tested unit's: {rep.env_keys_words()}")
        ok("names: " + " ".join(sorted(D.TESTED_ENV_KEYS)) in t, "the names are listed, sorted, in the report")
        for line in ("bootcmd=run az01_bootcmd; setenv serial# <masked>; run distro_bootcmd",
                     "bootargs=console=ttyS2,115200 androidboot.serialno=<masked> rootwait", "boot_targets=mmc1 mmc0",
                     "boot_scripts=boot.scr.uimg boot.scr", "boot_prefixes=/ /boot/", "az01_bootcmd=mmc dev 1; run mmc_boot"):
            ok(("\n" + line + "\n") in t, f"reported: {line}")
        ok("fdtfile=" not in t and "bootcmd_mmc0=" not in t and "bootdelay=" not in t, "a variable that is not there, or not one of the seven, has no value line")
        for secret in SECRET_VALUES:
            ok(secret not in t, f"no other value, and nothing serial-like, is in the report: {secret}")
        ok(len(re.findall(r"(?m)^[A-Za-z0-9_.#+-]+=.*SECRETVALUE", t)) == 0 and "SECRETVALUE" not in t, "not one of the other 31 values")
        ok(t.index("=== BOARD") < t.index("=== U-Boot environment") < t.index("=== DATA PARTITION: was the hybrid folder bound")
           < t.index("=== kernel command line") < t.index("errors and warnings only") < t.index("=== DATA PARTITION: space")
           < t.index("=== kernel log (FULL"), "the order is unchanged: results and errors first, the listings before the whole kernel log")
        # ---- the data partition
        stage, mp = os.path.join(w, "mnt", "az01-data"), os.path.join(w, "data")
        ok(rep.results["data_staged"] == "yes" and rep.results["hybrid_bind"] == "yes" and "result hybrid_service=" in t,
           f"mounted aside and bound: {rep.results}")
        ok(f"hybrid folder {stage}/hybrid bound onto {mp}: yes" in t and "az01-hybrid-data.service journal" in t, "the bind and its service are reported")
        def section(title):
            i = t.index(title); j = t.index("\n===", i + 5)
            return t[i:j]
        space = section("=== DATA PARTITION: space")
        ok(len(re.findall(r"(?m)^\S+\s+\d+\s+\d+\s+\d+\s+\d+%", space)) == 2, "total, used and free for the partition and for the hybrid folder:\n" + space)
        top = section(f"=== DATA PARTITION: {stage}, one level")
        names = sorted(l.split()[-1] for l in top.splitlines()[1:] if re.match(r"^[-dl]", l))
        ok(names == [".hidden-flag", "Evil", "empty-folder", "forge", "hybrid", "link-to-a-rig", "lolgab-leftover.sh"], f"the top level, hidden files too: {names}")
        ok(re.search(r"(?m)^d\S+ .* forge$", top) and re.search(r"(?m)^-\S+ .* 38 .* lolgab-leftover\.sh$", top) and re.search(r"(?m)^l\S+ .* link-to-a-rig$", top),
           "each with its type and size; a link without its target:\n" + top)
        stock_evil = section(f"=== DATA PARTITION: {stage}/Evil, one level")
        ok(sorted(l.split()[-1] for l in stock_evil.splitlines()[1:] if re.match(r"^[-dl]", l)) == [".Trash", "Impulses", "Rigs", "evil.db", "mx5bridge"],
           "the stock firmware's Evil folder, where earlier mods keep their leftovers: folder names only, nothing inside them:\n" + stock_evil)
        ok(rep.data_total_kb > 0 and rep.data_free_kb > 0 and rep.results["data_used_kb"].isdigit() and rep.results["usb_img"] == "yes"
           and rep.results["usb_flag"] == "no" and rep.usb_img_kb >= 4 and re.fullmatch(r"data drive: [\d.]+ (GB|MB), [\d.]+ (GB|MB) free", rep.data_words()),
           f"size and free space as numbers, and Flex's USB image: {rep.data_words()} {rep.results}")
        evil = section(f"=== DATA PARTITION: {mp}/Evil, one level")
        ok(sorted(l.split()[-1] for l in evil.splitlines()[1:] if re.match(r"^[-dl]", l)) == ["Rigs", "evil.db", "usb.img"] and " 4096 " in evil,
           "/data/Evil as the test system sees it (the hybrid's own):\n" + evil)
        hyb = section(f"=== DATA PARTITION: {stage}/hybrid, one level")
        ok(sorted(l.split()[-1] for l in hyb.splitlines()[1:] if re.match(r"^[-dl]", l)) == ["Evil", "overlay"], "the hybrid folder:\n" + hyb)
        for private in ("PRIVATE", "CONTENTS", "DEEP", "SECONDLEVEL", "THIRDLEVEL", "SQLITE", "Rig Name", "IR Name", "bridge-state", "evil.db.bak", "deleted"):
            ok(private not in t, f"no file contents and no deeper path: {private}")
        ok(t.count("=== DATA PARTITION: ") == 6, "exactly these sections, nothing else of the partition")
        for rel, content in DATA_TREE.items():
            ok(open(os.path.join(stage, rel), "rb").read() == content, f"nothing on the data partition was changed: {rel}")
        ok(sorted(os.listdir(os.path.join(w, "out"))) == ["probe.img", "probe.txt"], f"the probe leaves no working files: {os.listdir(os.path.join(w, 'out'))}")
        # ---- leftovers in the environment: extra and missing names; odd names; nothing readable
        r, disk = _run_probe(os.path.join(work, "b"), env=_full_env(extra=[b"lolgab_boot=leftover-from-a-mod", b"forge_dtb=leftover-from-a-mod", b"fdtfile=rk3288-az05-hg04.dtb"],
                                                                 drop=("splashpos", "az01_recovercmd"), bootcmd="run lolgab_boot"))
        rep = D.Report(D.report_bytes(disk))
        ok(rep.env_keys_words() == "env keys: extra: fdtfile forge_dtb lolgab_boot; missing: az01_recovercmd splashpos", f"extra and missing names: {rep.env_keys_words()}")
        ok("\nbootcmd=run lolgab_boot\n" in rep.text and "\nfdtfile=rk3288-az05-hg04.dtb\n" in rep.text and "leftover-from-a-mod" not in rep.text,
           "a changed bootcmd is shown; the value of a mod's own variable is not")
        r, disk = _run_probe(os.path.join(work, "c"), env=_full_env(bootcmd="x" * 5000))
        rep = D.Report(D.report_bytes(disk))
        ok("\nbootcmd=" + "x" * 1992 + " [cut]\n" in rep.text and "x" * 1993 not in rep.text, "a very long value is cut")
        r, disk = _run_probe(os.path.join(work, "d"), env=os.urandom(4096) + b"\x00\x00")
        rep = D.Report(D.report_bytes(disk))
        ok(rep.state == "pass" and rep.env_keys_words() != "env keys: same as the tested unit", "noise is never 'the same as the tested unit'")
        r, disk = _run_probe(os.path.join(work, "e"), env=None)
        rep = D.Report(D.report_bytes(disk))
        ok(rep.results["env_keys"] == "unreadable" and rep.env_keys_words() == "env keys: unreadable" and "names: unreadable" in rep.text
           and "(none of bootcmd bootargs" in rep.text, "no env partition: unreadable, said once")
        # ---- the data partition not mounted, or the bind failed: said, and the report is still whole
        r, disk = _run_probe(os.path.join(work, "f"), env=_full_env(), bound=False)
        rep = D.Report(D.report_bytes(disk))
        ok(rep.state == "pass" and rep.results["data_staged"] == "yes" and rep.results["hybrid_bind"] == "no" and "bound onto" in rep.text
           and "PRIVATE" not in rep.text, f"the bind failed: {rep.results['hybrid_bind']}")
        r, disk = _run_probe(os.path.join(work, "g"), env=_full_env(), data=False)
        rep = D.Report(D.report_bytes(disk))
        ok(rep.state == "pass" and rep.results["data_staged"] == "no" and rep.results["hybrid_bind"] == "no" and "=== end of Stage 1 probe ===" in rep.text
           and rep.text.count("=== DATA PARTITION: ") == 6 and rep.data_words() == "data drive: unreadable" and not rep.data_low()
           and rep.results["data_free_kb"] == "unknown", "no data partition: the sections say so, no numbers are made up, and the report is complete")
    finally:
        shutil.rmtree(work, ignore_errors=True)


B1, B2, B3, B4 = ("1" * 32, "2" * 31 + "a", "3" * 31 + "b", "4" * 31 + "c")
GUARD_REFUSED = ("az01-hybrid-usb-guard.sh", "az01-hybrid-usb-guard: only 112 MiB effective free on /data (112 free + 0 released by the old image) and "
                 "create_usb_img will (re)create usb.img (floor 144 MiB) — refusing to start the app so it does not spin in the losetup retry loop.")
GUARD_OK = ("az01-hybrid-usb-guard.sh", "az01-hybrid-usb-guard: allowed: 2900 MiB effective free on /data (>= 144); the app may (re)create usb.img (256 MiB).")
GUARD_SMALL = ("az01-hybrid-usb-guard.sh", "az01-hybrid-usb-guard: allowed: 280 MiB effective free on /data (>= 144); the app may (re)create usb.img (152 MiB). "
               "Smaller than 256 MiB: only 280 MiB free.")
# as the firmware before the space fix wrote them (test16 and earlier): still read
GUARD_REFUSED_OLD = ("az01-hybrid-usb-guard.sh", "az01-hybrid-usb-guard: only 280 MiB effective free on /data (280 free + 0 released by the old image) and "
                     "create_usb_img will (re)create usb.img (floor 756 MiB) — refusing to start the app so create_usb_img does not spin in the losetup retry loop.")
GUARD_OK_OLD = ("az01-hybrid-usb-guard.sh", "az01-hybrid-usb-guard: 2900 MiB effective free on /data (>= 756); the app may (re)create usb.img.")

def _boot(evil=(), guard=(GUARD_OK,), pid1=(), kernel=(), tag=""):
    return {"evil.service": list(evil), "az01-hybrid-usb-guard.service": list(guard),
            "az01-hybrid-data.service": [("az01-hybrid-data.sh", f"az01-hybrid-data: bound the hybrid folder {tag}")],
            "az01-hybrid-overlay-fresh.service": [("az01-hybrid-overlay-fresh.sh", f"az01-hybrid-overlay-fresh: build-id unchanged {tag}")],
            "pid1": list(pid1), "kernel": list(kernel)}

class _Scrub:
    """A logger for shareable_text: the one sanitizer, as Logger.scrub applies it."""
    scrub = staticmethod(S.sanitize)


def _tree_sum(folder):
    import hashlib
    h = hashlib.sha256()
    for d, _, fs in sorted(os.walk(folder)):
        for f in sorted(fs):
            p = os.path.join(d, f); st = os.stat(p)
            h.update(f"{os.path.relpath(p, folder)} {st.st_mtime_ns} {st.st_size}\n".encode()); h.update(open(p, "rb").read())
    return h.hexdigest()


def test_probe_reports_the_previous_flex_starts_from_the_kept_journal():
    """The journal az01-hybrid-overlay-fresh kept in system/prev-journal is read with
    journalctl -D, read-only, for the last three starts; one summary line says whether the app
    started. No host name, serials masked, and the section is cut (oldest start first) to fit."""
    if not sys.platform.startswith("linux"):
        print("     SKIP: the probe is a Linux shell script (it runs on the MX5); it is run on the Linux leg only")
        return
    work = tempfile.mkdtemp(prefix="hrtest-prev-")
    try:
        # ---- four starts; in the newest the usb guard held the app back
        starting = ("systemd[1]", "Starting evil.service - HeadRush app...")
        started = ("systemd[1]", "Started evil.service - HeadRush app.")
        dep = ("systemd[1]", "Dependency failed for evil.service - HeadRush app.")
        boots = [
            (B1, _boot(evil=[starting, started, ("Evil[400]", "OLDESTBOOT-LINE")], tag="one")),
            (B2, _boot(evil=[starting, started, ("Evil[410]", "SECONDBOOT-LINE")], tag="two", kernel=[("kernel", "SECONDBOOT-KERNEL-WARNING")])),
            (B3, _boot(evil=[dep], guard=[GUARD_REFUSED], tag="three", pid1=[("systemd[1]", "Failed to start az01-hybrid-usb-guard.service - guard."),
                                                                           ("systemd[1]", "Reached target something unrelated.")])),
            (B4, _boot(evil=[dep, ("systemd[1]", "evil.service: Job evil.service/start failed with result 'dependency'.")], guard=[GUARD_REFUSED], tag="four",
                       pid1=[("systemd[1]", "az01-hybrid-usb-guard.service: Failed with result 'exit-code'."), ("systemd[1]", "UNRELATED-PID1 line")],
                       kernel=[("kernel", "dwmmc_rockchip ff0f0000.dwmmc: NEWESTBOOT-KERNEL-WARNING"), ("kernel", "usb 1-1: SerialNumber: USBSER12345"),
                               ("kernel", "Kernel command line: console=ttyS2 androidboot.serialno=HR0123456789 rootwait")])),
        ]
        w = os.path.join(work, "a")
        r, disk = _run_probe(w, prev=boots)
        pj = os.path.join(w, "mnt", "az01-data", "hybrid", "system", "prev-journal")
        rep = D.Report(D.report_bytes(disk)); t = rep.text
        ok(r.returncode == 0 and rep.state == "pass", f"the probe finishes: {r.stderr[-300:]}")
        ok(rep.results["prev_boots"] == "4" and rep.results["prev_app"] == "never", f"four starts, app never started: {rep.results.get('prev_boots')} {rep.results.get('prev_app')}")
        ok(rep.prev_words() == "previous Flex starts: 4 found, app never started: usb guard refused (112 MiB free)", f"the summary line: {rep.prev_words()}")
        sec = t[t.index("=== previous Flex starts"):t.index("=== STOCK USB DRIVE")]
        ok(t.index("=== evil.service journal") < t.index("=== previous Flex starts") < t.index("=== DATA PARTITION: space") < t.index("=== kernel log (FULL"),
           "the section sits after the results and before the data listing and the full kernel log")
        ok(all(b in sec.split("=== previous Flex start, boot")[0] for b in (B1, B2, B3, B4)), "the list of starts has all four")
        heads = re.findall(r"=== previous Flex start, boot ([0-9a-f]{32}) ===", sec)
        ok(heads == [B4, B3, B2], f"the last three, the newest first: {heads}")
        ok("OLDESTBOOT-LINE" not in t, "a fourth, older start is not read")
        newest = sec.split(f"=== previous Flex start, boot {B4} ===")[1].split("=== previous Flex start, boot")[0]
        ok("reached the start of evil.service (the app): no" in newest and "refusing to start the app" in newest and "Dependency failed for evil.service" in newest,
           "evil.service and the usb guard's lines, and that the app was never started")
        ok("bound the hybrid folder four" in newest and "build-id unchanged four" in newest, "the data bind's and the freshener's lines")
        fails = newest.split("--- failed units")[1].split("--- kernel warnings")[0]
        ok("Failed with result 'exit-code'" in fails and "UNRELATED-PID1" not in fails, "failed units: only the lines that say so")
        ok("NEWESTBOOT-KERNEL-WARNING" in newest.split("--- kernel warnings")[1] and "SECONDBOOT-KERNEL-WARNING" not in newest, "this start's kernel warnings, not another's")
        second = sec.split(f"=== previous Flex start, boot {B2} ===")[1]
        ok("reached the start of evil.service (the app): yes" in second and "SECONDBOOT-LINE" in second and "SECONDBOOT-KERNEL-WARNING" in second, "an older start that did reach the app")
        # privacy: no host name, serials masked
        ok("PRIVATEHOSTNAME" not in t, "no host name (journalctl --no-hostname)")
        ok("USBSER12345" not in t and "HR0123456789" not in t and "SerialNumber: <masked>" in sec and "androidboot.serialno=<masked>" in sec, "serial-like values are masked on the MX5")
        shown = D.shareable_text(_Scrub(), rep, "")
        ok("USBSER12345" not in shown and "HR0123456789" not in shown and "previous Flex starts: 4 found, app never started: usb guard refused (112 MiB free)" in shown,
           "the saved report has the line and went through the sanitizer")
        # read-only
        calls = open(os.path.join(w, "journalctl.calls")).read().splitlines()
        seen = os.path.join(w, "data", "system", "prev-journal")           # the same folder, through the bind onto /data
        mine = [c for c in calls if "prev-journal" in c]
        ok(len(mine) > 8 and all(c.startswith(f"-D {seen} ") and "--no-pager" in c for c in mine) and not [c for c in calls if c.startswith("-D") and c not in mine],
           "every journalctl call for it reads that folder with -D")
        ok(not any(o in c for c in calls for o in ("--rotate", "--vacuum", "--flush", "--sync", "--update-catalog", "--setup-keys", "--relinquish")),
           "no journalctl call that writes")
        code = open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh")).read()
        part = code[code.index("# ---- THEN the journal of the earlier Flex starts"):code.index("# ---- THEN the data partition")]
        ok('"$PREV_JOURNAL' not in part.replace('-D "$PREV_JOURNAL"', "").replace('[ -d "$PREV_JOURNAL" ]', "").replace('[ ! -d "$PREV_JOURNAL" ]', "")
           .replace('PREV_JOURNAL="${AZ01_PREV_JOURNAL:-$DATA_MP/system/prev-journal}"', "").replace('at $PREV_JOURNAL:', ""),
           "the script only tests for the folder and hands it to journalctl -D")
        from hrpatch import stage1
        fresh = open(os.path.join(ROOT, "hrpatch", "assets", stage1.OVL_FRESH_ASSET)).read()
        ok('PREV_JOURNAL="$DATA_MP/system/prev-journal"' in fresh and "${AZ01_PREV_JOURNAL:-$DATA_MP/system/prev-journal}" in code,
           "the probe reads where the freshener puts it")
        ok(not [f for f in os.listdir(os.path.join(w, "out")) if f not in ("probe.img", "probe.txt")], f"no working files stay behind: {os.listdir(os.path.join(w, 'out'))}")

        # ---- the app started, then exited
        exited = [starting, started, ("Evil[412]", "Evil: could not open the display"), ("systemd[1]", "evil.service: Main process exited, code=exited, status=1/FAILURE"),
                  ("systemd[1]", "evil.service: Failed with result 'exit-code'.")]
        w = os.path.join(work, "b")
        r, disk = _run_probe(w, prev=[(B1, _boot(evil=[dep], guard=[GUARD_REFUSED])), (B2, _boot(evil=exited))])
        pj = os.path.join(w, "mnt", "az01-data", "hybrid", "system", "prev-journal")
        rep = D.Report(D.report_bytes(disk))
        ok(rep.prev_words() == "previous Flex starts: 2 found, app started, did not finish loading, end reason: none (the start never ended cleanly); last lines: "
           "evil.service: Main process exited, code=exited, status=1/FAILURE | evil.service: Failed with result 'exit-code'.", f"started, no clean end, with its last lines: {rep.prev_words()}")
        ok("could not open the display" in rep.text and "reached the start of evil.service (the app): yes" in rep.text, "and the app's own lines are in the section")

        # ---- the app started and was still running (the MX5 was switched off on its logo)
        w = os.path.join(work, "c")
        r, disk = _run_probe(w, prev=[(B3, _boot(evil=[starting, started, ("Evil[412]", "Evil: waiting for the control surface")]))])
        pj = os.path.join(w, "mnt", "az01-data", "hybrid", "system", "prev-journal")
        before = _tree_sum(pj)
        rep = D.Report(D.report_bytes(disk))
        ok(rep.prev_words() == "previous Flex starts: 1 found, app started, did not finish loading, end reason: none (the start never ended cleanly); last lines: "
           "Started evil.service - HeadRush app. | Evil: waiting for the control surface", f"still running at the last line: {rep.prev_words()}")
        r2, disk2 = None, None
        ok(_tree_sum(pj) == before, "the kept journal is not changed by a read")

        # ---- JP's MX5 with test16: the app logs tens of thousands of lines. "Starting" is the very
        # first, the lines that matter sit in the middle, and one Qt line repeats hundreds of times.
        noise = ("Evil[500]", "QCoreApplication::postEvent: Unexpected null receiver")
        chatter = lambda n, tag: [("Evil[500]", f"{tag} chatter line {i}") for i in range(n)]
        busy = ([starting, started] + chatter(300, "early") + [("Evil[500]", "Got versions: from json: 1.2.3 from device: 1.2.0"), ("Evil[500]", "Set for DFU update")]
                + [noise] * 300 + chatter(300, "mid") + [("Evil[500]", "EvilGUI: _checkDFUUpdates() FW ver 1.2.0"), ("Evil[500]", "DFU Update is not required"),
                                                           ("Evil[500]", "Finish App Load!")]
                + chatter(600, "late") + [noise] * 50 + [("runevil[499]", "Close app requested, exitCode 3"), ("runevil[499]", "Requested reboot to loader")] + [noise] * 20)
        w = os.path.join(work, "busy")
        r, disk = _run_probe(w, prev=[(B1, _boot(evil=[dep])), (B2, _boot(evil=busy, kernel=[("kernel", "mmc1: error -110 whilst initialising"), ("kernel", "plain kernel warning")],
                                                                        pid1=[("systemd[1]", "Failed to start something.service.")]))])
        rep = D.Report(D.report_bytes(disk)); t = rep.text
        ok(rep.results["prev_app"] == "started" and rep.results["prev_loaded"] == "yes" and rep.results["prev_end"] == "Requested reboot to loader",
           f"the summary is taken from the whole start, not its tail: {rep.results.get('prev_app')} {rep.results.get('prev_loaded')} {rep.results.get('prev_end')}")
        ok(rep.prev_words() == "previous Flex starts: 2 found, app started, finished loading, ended with: Requested reboot to loader", f"the line: {rep.prev_words()}")
        sec = t[t.index(f"=== previous Flex start, boot {B2} ==="):t.index(f"=== previous Flex start, boot {B1} ===")]
        ok("reached the start of evil.service (the app): yes" in sec, "the per-start line and the summary agree (same test)")
        key = sec.split("--- key lines of the whole start")[1].split("--- evil.service and az01-hybrid-usb-guard.service")[0].splitlines()[1:]
        want = ["Got versions: from json: 1.2.3 from device: 1.2.0", "Set for DFU update", "EvilGUI: _checkDFUUpdates() FW ver 1.2.0", "DFU Update is not required", "Finish App Load!",
                "Close app requested, exitCode 3", "Requested reboot to loader", "mmc1: error -110 whilst initialising", "Failed to start something.service."]
        ok(all(any(x in l for l in key) for x in want), f"the key lines are found wherever they are in the start: {[x for x in want if not any(x in l for l in key)]}")
        ok(len(key) <= 120 and not any("chatter" in l or "plain kernel warning" in l for l in key), f"only key lines, at most 120: {len(key)}")
        ok("QCoreApplication" not in t and "Unexpected null receiver" not in t, "the repeated Qt line is nowhere in the report")
        tail = sec.split("--- evil.service and az01-hybrid-usb-guard.service (the last lines) ---")[1].split("--- az01-hybrid-data.service")[0]
        ok(len(tail.strip().splitlines()) == 150 and "Requested reboot to loader" in tail and "late chatter line 599" in tail, "and the last lines are real lines, not the Qt one")
        # the cap on key lines: the first occurrences are kept
        many = [starting, started] + [("Evil[500]", f"error number {i}") for i in range(400)] + [("runevil[499]", "Requested Power Off")]
        r, disk = _run_probe(os.path.join(work, "many"), prev=[(B1, _boot(evil=many))])
        rep = D.Report(D.report_bytes(disk))
        key = rep.text.split("--- key lines of the whole start")[1].split("--- evil.service and az01-hybrid-usb-guard.service")[0].splitlines()[1:]
        ok(len(key) == 120 and "error number 0" in key[0] + key[1] + key[2] and not any("error number 399" in l for l in key), f"capped at 120, first occurrences first: {len(key)}")
        ok(rep.prev_words() == "previous Flex starts: 1 found, app started, did not finish loading, ended with: Requested Power Off", f"another end reason: {rep.prev_words()}")
        code0 = open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh")).read()
        ok('PREV_KEY="Got versions|DFU|FW ver|Finish App Load|Requested|reboot|loader|exitCode|Close app requested|usb-guard|refusing|Failed|error"' in code0
           and 'grep -E "$PREV_KEY" | head -n 120' in code0, "the key-line pattern is JP's, and the cap is 120")
        ok(code0.index('PREV_NOISE="QCoreApplication::postEvent: Unexpected null receiver"') < code0.index('grep -v -F "$PREV_NOISE"')
           and code0.count('grep -v -F "$PREV_NOISE"') >= 6, "the Qt line is dropped from every journal listing")
        ok("tail -n 400" not in code0 and re.search(r'-u evil\.service -o cat --no-pager 2>/dev/null \| grep -v -F "\$PREV_NOISE" > "\$PROBE_PREV\.evil"', code0),
           "the summary reads the whole start")

        # ---- a start whose journal says nothing about the app
        w = os.path.join(work, "d")
        r, disk = _run_probe(w, prev=[(B1, _boot(guard=[]))])
        ok(D.Report(D.report_bytes(disk)).prev_words() == "previous Flex starts: 1 found, app never started: the start never got as far as the app",
           f"nothing about the app: {D.Report(D.report_bytes(disk)).prev_words()}")

        # ---- no kept journal, and a journal with no start in it
        for name, prev in (("e", "none"), ("f", [])):
            r, disk = _run_probe(os.path.join(work, name), prev=prev)
            rep = D.Report(D.report_bytes(disk))
            ok(r.returncode == 0 and rep.state == "pass" and rep.results["prev_boots"] == "0" and rep.prev_words() == "previous Flex starts: none found",
               f"none found ({'no folder' if prev == 'none' else 'empty journal'}): {rep.prev_words()}")
            ok("=== previous Flex starts" in rep.text and "=== previous Flex start, boot" not in rep.text, "the section says so and lists nothing")
        # no journalctl on the system at all (not the MX5's case, but the probe must still finish)
        r, disk = _run_probe(os.path.join(work, "g"))
        ok(r.returncode == 0 and D.Report(D.report_bytes(disk)).prev_words() == "previous Flex starts: none found", "without journalctl: none found, and the probe finishes")

        # ---- the cap: the newest start is whole, the oldest is the one that is cut
        long = lambda tag: [("kernel", f"{tag} " + "w" * 80) for _ in range(150)]          # about 15 kB a start
        boots = [(B1, _boot(kernel=long("OLDEST"), evil=[dep])), (B2, _boot(kernel=long("MIDDLE"), evil=[dep])), (B3, _boot(kernel=long("NEWEST"), evil=[dep]))]
        r, disk = _run_probe(os.path.join(work, "h"), prev=boots, probe_env={"AZ01_PREV_BYTES": "40000", "AZ01_PREV_BOOT_BYTES": "20000"})
        rep = D.Report(D.report_bytes(disk)); t = rep.text
        sec = t[t.index("=== previous Flex starts"):t.index("=== STOCK USB DRIVE")]
        ok(len(sec) <= 40000 + 2 and sec.count("NEWEST w") == 150 and sec.count("MIDDLE w") == 150 and 0 < sec.count("OLDEST w") < 150,
           f"cut to the cap, oldest first: {len(sec)} bytes, {sec.count('NEWEST w')}/{sec.count('MIDDLE w')}/{sec.count('OLDEST w')} lines")
        ok(rep.state == "pass" and rep.results["prev_boots"] == "3" and "=== end of Stage 1 probe ===" in t and "=== DATA PARTITION: space" in t,
           "and the rest of the report is whole")
        code_caps = re.findall(r'PREV_(?:BOOT_)?BYTES="\$\{AZ01_PREV_(?:BOOT_)?BYTES:-(\d+)\}"', code)
        ok(code_caps == ["240000", "120000"] and 240000 < fatimg.REPORT_BYTES // 3, f"on the MX5 the section is at most 240 kB of the report's {fatimg.REPORT_BYTES}: {code_caps}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_previous_flex_starts_line_in_words():
    def words(**kv):
        return D.Report(_report(extra="".join(f"result {k}={v}\n" for k, v in kv.items()))).prev_words()
    ok(D.Report(_report()).prev_words() is None, "a report from before this section existed shows no such line")
    ok(words(prev_boots="0", prev_app="none") == "previous Flex starts: none found", "none found")
    ok(words(prev_boots="x", prev_app="never") == "previous Flex starts: none found" and words(prev_boots="2", prev_app="none") == "previous Flex starts: none found",
       "a count that is not a number, or no verdict: none found")
    ok(words(prev_boots="3", prev_app="never", prev_reason="usb guard refused (112 MiB free)") ==
       "previous Flex starts: 3 found, app never started: usb guard refused (112 MiB free)", "JP's example")
    ok(words(prev_boots="3", prev_app="never", prev_reason="") == "previous Flex starts: 3 found, app never started", "no reason given")
    ok(words(prev_boots="2", prev_app="started", prev_loaded="yes", prev_end="Requested reboot to loader", prev_last="x") ==
       "previous Flex starts: 2 found, app started, finished loading, ended with: Requested reboot to loader", "started, loaded, and how it ended")
    ok(words(prev_boots="2", prev_app="started", prev_loaded="no", prev_end="Requested reboot", prev_last="x") ==
       "previous Flex starts: 2 found, app started, did not finish loading, ended with: Requested reboot", "started, not loaded")
    ok(words(prev_boots="2", prev_app="started", prev_loaded="yes", prev_end="none", prev_last="a | b") ==
       "previous Flex starts: 2 found, app started, finished loading, end reason: none (the start never ended cleanly); last lines: a | b", "no end reason: none, with the last lines")
    ok("$(reboot)" not in words(prev_boots="2", prev_app="started", prev_loaded="yes", prev_end="$(reboot)", prev_last=""), "an end reason that is not one of the start script's four is not shown")
    ok(D.PREV_ENDS == ("Requested reboot to loader", "Requested Power Off", "Requested Factory Reset", "Requested reboot"), "the four end reasons of the app's start script")
    ok(words(prev_boots="1", prev_app="exited", prev_last="a | b") == "previous Flex starts: 1 found, app started then exited: a | b", "exited, with the last lines")
    ok(words(prev_boots="1", prev_app="running", prev_last="") == "previous Flex starts: 1 found, app started and was still running at the last line", "still running")
    class Ui:
        def __init__(self): self.lines = []
        def say(self, text=""): self.lines.append(text)
        green = red = staticmethod(lambda t: t)
        def t(self, a, b): return b
    ui = Ui()
    rep = D.Report(_report(extra="result prev_boots=3\nresult prev_app=never\nresult prev_reason=usb guard refused (112 MiB free)\nresult prev_last=\n"))
    D._show_report(ui, rep)
    shown = [l.strip() for l in ui.lines]
    ok("previous Flex starts: 3 found, app never started: usb guard refused (112 MiB free)" in shown
       and shown.index("previous Flex starts: 3 found, app never started: usb guard refused (112 MiB free)") == shown.index(rep.space_words()) + 1 == shown.index(rep.data_words()) + 2,
       "the results on screen have the line, right after the data drive line")
    saved = D.shareable_text(_Scrub(), rep, "the log")
    ok("  previous Flex starts: 3 found, app never started: usb guard refused (112 MiB free)" in saved.split("=== the MX5's report ===")[0], "and so does the saved report's summary")
    long = words(prev_boots="1", prev_app="exited", prev_last="z" * 2000 + "\x1b[31m")
    ok(len(long) < 420 and "\x1b" not in long, "a long or odd last line is cut and cleaned")


def test_data_drive_line_and_the_free_space_warning():
    from hrpatch import stage1 as S1
    ok(D.FIRST_BOOT_FREE_MIB == S1.FREE_FLOOR_MIB == S1.USB_MIN_MIB + S1.USB_RESERVE_MIB == 144 and D.USB_CAP_MIB == S1.USB_CAP_MIB == 256
       and D.USB_HEADROOM_MIB == S1.USB_HEADROOM_MIB == 128 and D.USB_MIN_MIB == S1.USB_MIN_MIB == 48,
       "the need is the firmware's own: the smallest USB drive (48 MiB) + the 96 MiB Flex keeps for itself")
    guard = open(os.path.join(ROOT, "hrpatch", "assets", "az01-hybrid-usb-guard.sh"), encoding="utf-8").read()
    probe = open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh"), encoding="utf-8").read()
    ok('FLOOR_MIB="${AZ01_FREE_FLOOR_MIB:-144}"' in guard and 'MIN_MIB="${AZ01_USB_MIN_MIB:-48}"' in guard and 'HEADROOM_MIB="${AZ01_USB_HEADROOM_MIB:-128}"' in guard
       and 'CAP_MIB="${AZ01_USB_CAP_MIB:-256}"' in guard and "effective_mib=$((free_mib + release_mib + own_mib))" in guard, "the guard counts as the summary does")
    ok('CREDIT_CAP_MIB="${AZ01_USB_CREDIT_CAP_MIB:-48}"' in guard and "SPACE_OWN_CAP_MIB=48 " in probe and S1.USB_CREDIT_CAP_MIB == 48
       and "space_effective_mib=$((v + space_own_mib))" in probe and "space_effective_mib=$((v + space_own_mib + usb_img_kb / 1024))" in probe,
       "what Flex's own files already take counts as free, up to 48 MiB: the same in the guard, in create_usb_img and in the hardware test")
    ok('SPACE_FLOOR_MIB="${AZ01_FREE_FLOOR_MIB:-144}"' in probe and "SPACE_MIN_MIB=48\n" in probe and "SPACE_HEADROOM_MIB=128\n" in probe and "SPACE_CAP_MIB=256\n" in probe,
       "and so does the hardware test")
    MB = 1024
    rep = D.Report(_report(data=(3250586, 112 * MB)))
    ok(rep.data_words() == "data drive: 3.1 GB, 112 MB free", f"the plain line: {rep.data_words()}")
    ok(rep.space_words() == "Too little free space: 112 MB (needs 144 MB)", f"too little, in one plain line: {rep.space_words()}")
    warn = " ".join(rep.data_warning())
    ok(rep.data_low() and "Flex Prime needs 144 MB free on the MX5's internal storage at its first start: 48 MB for the smallest USB drive it can make, plus 96 MB for its own files." in warn
       and "its app is not started" in warn and "not enough free internal storage" in warn, f"with a short explanation: {warn}")
    # a report without the hardware test's own verdict: the same sum from its free-space numbers
    for free, usb, want, why in (
            (100 * MB, ("no", "no", 0), "Too little free space: 100 MB (needs 144 MB)", "100"),
            (128 * MB, ("no", "no", 0), "Too little free space: 128 MB (needs 144 MB)", "128: only 80 MB would be left"),
            (144 * MB - 1, ("no", "no", 0), "Too little free space: 143 MB (needs 144 MB)", "one KiB short"),
            (144 * MB, ("no", "no", 0), "Space for Flex Prime: OK (USB drive 48 MB, smaller than the usual 256 MB: only 144 MB free on the internal storage)", "exactly enough"),
            (150 * MB, ("no", "no", 0), "Space for Flex Prime: OK (USB drive 48 MB, smaller than the usual 256 MB: only 150 MB free on the internal storage)", "150"),
            (200 * MB, ("no", "no", 0), "Space for Flex Prime: OK (USB drive 72 MB, smaller than the usual 256 MB: only 200 MB free on the internal storage)", "200"),
            (280 * MB, ("no", "no", 0), "Space for Flex Prime: OK (USB drive 152 MB, smaller than the usual 256 MB: only 280 MB free on the internal storage)", "280: the stock USB drive file fills the rest"),
            (400 * MB, ("no", "no", 0), "Space for Flex Prime: OK (USB drive 256 MB)", "400"),
            (756 * MB, ("no", "no", 0), "Space for Flex Prime: OK (USB drive 256 MB)", "756"),
            (2000 * MB, ("no", "no", 0), "Space for Flex Prime: OK (USB drive 256 MB)", "2000"),
            (100 * MB, ("yes", "no", 100 * MB), "Space for Flex Prime: OK (USB drive 72 MB, smaller than the usual 256 MB: only 200 MB free on the internal storage)", "an old image gives its space back"),
            (30 * MB, ("yes", "no", 100 * MB), "Too little free space: 130 MB (needs 144 MB)", "even with the old image's space"),
            (10 * MB, ("yes", "yes", 256 * MB), "Space for Flex Prime: OK (its USB drive is already there, 256 MB)", "the image and its flag are there: nothing is needed"),
            (10 * MB, ("yes", "yes", 72 * MB), "Space for Flex Prime: OK (its USB drive is already there, 72 MB: made smaller than the usual 256 MB because the internal storage had little free space)",
             "a small drive that is already there"),
            (10 * MB, ("no", "yes", 0), "Too little free space: 10 MB (needs 144 MB)", "a flag without the image does not count")):
        rep = D.Report(_report(data=(3250586, free), usb=usb))
        low = want.startswith("Too little")
        ok(rep.space_words() == want and rep.data_low() is low and bool(rep.data_warning()) is low, f"{why}: {rep.space_words()}")
    # the hardware test's own verdict (its guard sum, done on the MX5) is what counts when it is there
    def verdict(v, eff, usbmib, **kw):
        return D.Report(_report(extra=f"result space_verdict={v}\nresult space_effective_mib={eff}\nresult space_usb_mib={usbmib}\nresult space_floor_mib=144\n", **kw))
    ok(verdict("ok", 280, 152).space_words() == "Space for Flex Prime: OK (USB drive 152 MB, smaller than the usual 256 MB: only 280 MB free on the internal storage)"
       and verdict("ok", 2000, 256).space_words() == "Space for Flex Prime: OK (USB drive 256 MB)"
       and verdict("blocked", 120, 0).space_words() == "Too little free space: 120 MB (needs 144 MB)" and verdict("blocked", 120, 0).data_low()
       and verdict("reuse", 12, 256).space_words() == "Space for Flex Prime: OK (its USB drive is already there, 256 MB)", "the four verdicts in words")
    ok(verdict("blocked", 120, 0, data=(3250586, 2000 * MB)).data_low() and not verdict("ok", 280, 152, data=(3250586, 1 * MB)).data_low(),
       "the MX5's own sum wins over the app's (it reads what only root may use)")
    for bad in ("unknown", "", "-5", "9" * 20, "1e3", "12 34"):
        rep = verdict("ok", bad, 152)
        ok(rep.space_words() is None and not rep.data_low() and rep.data_warning() == [], f"a number that is none: nothing is made up: {bad!r}")
    ok(verdict("unknown", "unknown", 0).space_words() is None and verdict("HACKED\x1b[31m", 5, 5).space_words() is None, "an unknown verdict: no line")
    # the stock USB drive file is named when it is what takes the space
    rep = D.Report(_report(data=(3168108, 100 * MB), extra="result stock_usb_img=yes\nresult stock_usb_img_bytes=2726297600\nresult stock_usb_img_kb=2662400\n"))
    warn = " ".join(rep.data_warning())
    ok("the original firmware's own USB drive file takes 2.5 GB of the 3.0 GB" in warn and "MX5-flex never changes that file, because the original firmware needs it." in warn,
       f"what takes the space, and that it is left alone: {warn}")
    ok("Please save the report and share it before you install Flex Prime." in warn, "and what to do")
    ok(D.Report(_report(data=(7168 * MB, 5 * 1024 * MB))).data_words() == "data drive: 7.0 GB, 5.0 GB free" and D._size_words(999 * MB) == "999 MB"
       and D._size_words(1000 * MB) == "1.0 GB" and D._size_words(0) == "0 MB", "sizes in words")
    rep = D.Report(_report(data=None))
    ok(rep.data_words() is None and rep.space_words() is None and not rep.data_low() and rep.data_warning() == [], "an older report: no line, no warning")
    rep = D.Report(_report(data=("unknown", "unknown")))
    ok(rep.data_words() == "data drive: unreadable" and rep.space_words() is None and not rep.data_low(), "unreadable numbers: said, and no warning is made up")
    for bad in ("-5", "1e9", "12 34", "9" * 20, ""):
        ok(D.Report(_report(data=(7168 * MB, bad))).data_words() == "data drive: unreadable", f"not a number: {bad!r}")
    # in the flow: the line in the summary; the explanation in place of "good to install"
    with _Flow() as f:
        rc, ev, text = f.run(["TEST", D.SAVE_WORD, D.RESTORE_WORD, "FLASH"], report=_report(data=(3250586, 112 * MB)))
        flat = " ".join(text.split())
        ok(rc == 0 and "data drive: 3.1 GB, 112 MB free" in text and "Too little free space: 112 MB (needs 144 MB)" in text
           and "Flex Prime needs 144 MB free on the MX5's internal storage at its first start" in flat, "the lines and the explanation on screen")
        ok(text.index("data drive: 3.1 GB") < text.index("Too little free space: 112 MB"), "the space line follows the data drive line")
        ok("Everything the MX5 needs for Flex Prime is there." in text and "You're good to install." not in text, "and it no longer says good to install")
        saved = open(f.saved_reports()[0], encoding="utf-8").read()
        ok("  data drive: 3.1 GB, 112 MB free" in saved and "  Too little free space: 112 MB (needs 144 MB)" in saved and "Flex Prime needs 144 MB free" in saved, "all of it is in the saved report")
        rc, ev, text = f.run(["TEST", D.RESTORE_WORD, "FLASH"], report=_report(data=(3250586, 280 * MB)))
        ok("Space for Flex Prime: OK (USB drive 152 MB, smaller than the usual 256 MB: only 280 MB free on the internal storage)" in " ".join(text.split())
           and "You're good to install." in text and "Too little" not in text, "280 MB free: a smaller USB drive, said with why, and good to install")
        rc, ev, text = f.run(["TEST", D.RESTORE_WORD, "FLASH"], report=_report(data=(7168 * MB, 5 * 1024 * MB)))
        ok("data drive: 7.0 GB, 5.0 GB free" in text and "Space for Flex Prime: OK (USB drive 256 MB)" in text and "Too little" not in text and "You're good to install." in text,
           "enough space: the lines, no warning")


def test_probe_reports_the_space_for_flex_and_the_stock_usb_drive_file():
    """The hardware test on a made-up MX5 whose df says what JP's estimate says (3.1 GB, a root
    reserve, N MiB free): the stock usb.img's size against what it occupies, the hybrid one, the
    reserve, and the guard's verdict for a first start, at each of the sizes asked for."""
    if not sys.platform.startswith("linux"):
        print("     SKIP: the probe is a Linux shell script (it runs on the MX5); it is run on the Linux leg only")
        return
    work = tempfile.mkdtemp(prefix="hrtest-space-")
    try:
        STOCK = (2600 * 1048576, 3 * 1048576)               # 2600 MiB as a file; the test writes 3 MiB of it
        want = {100: ("blocked", 0, "blocked: 100 MiB < 144"), 128: ("blocked", 0, "blocked: 128 MiB < 144"),
                150: ("ok", 48, "Flex would get a 48 MiB USB drive (smaller than 256 MiB: only 150 MB free on the internal storage)"),
                200: ("ok", 72, "Flex would get a 72 MiB USB drive (smaller than 256 MiB: only 200 MB free on the internal storage)"),
                280: ("ok", 152, "Flex would get a 152 MiB USB drive (smaller than 256 MiB: only 280 MB free on the internal storage)"),
                400: ("ok", 256, "Flex would get a 256 MiB USB drive"), 756: ("ok", 256, "Flex would get a 256 MiB USB drive"),
                2000: ("ok", 256, "Flex would get a 256 MiB USB drive")}
        stock_file = None
        for free, (verdict, usb, words) in want.items():
            # ---- no hybrid usb.img yet: the first start after an install
            w = os.path.join(work, f"n{free}")
            r, disk = _run_probe(w, free_mib=free, stock_usb=STOCK, hybrid_usb=(None, False))
            rep = D.Report(D.report_bytes(disk)); res = rep.results; t = rep.text
            ok(r.returncode == 0 and rep.state == "pass", f"{free} MiB: the probe finishes: {r.stderr[-300:]}")
            ok((res["space_verdict"], res["space_usb_mib"], res["space_free_mib"], res["space_effective_mib"], res["space_floor_mib"]) == (verdict, str(usb), str(free), str(free), "144"),
               f"{free} MiB free, no hybrid image: {verdict}, {usb} MiB: {[res.get(k) for k in ('space_verdict', 'space_usb_mib', 'space_free_mib', 'space_effective_mib')]}")
            ok(f"): {words}\n" in t and "first start of Flex Prime (the guard's sum; floor 144 MiB = 48 smallest USB drive + 96 for Flex itself" in t, f"and in words: {words}")
            ok(rep.space()[0] == verdict and rep.data_low() is (verdict == "blocked")
               and (rep.space_words() == f"Too little free space: {free} MB (needs 144 MB)" if verdict == "blocked" else f"USB drive {usb} MB" in rep.space_words())
               and (("smaller than the usual 256 MB: only %d MB free on the internal storage" % free) in rep.space_words()) is (verdict == "ok" and usb < 256),
               f"the app's line: {rep.space_words()}")
            stock_file = os.path.join(w, "mnt", "az01-data", "Evil", "usb.img")
            # ---- a hybrid usb.img with its flag: reused, whatever is free
            r, disk = _run_probe(os.path.join(work, f"r{free}"), free_mib=free, stock_usb=STOCK, hybrid_usb=(256 * 1048576, True))
            rep = D.Report(D.report_bytes(disk)); res = rep.results
            ok(res["space_verdict"] == "reuse" and res["space_usb_mib"] == "256" and res["usb_img_bytes"] == str(256 * 1048576) and not rep.data_low()
               and "Flex already has its USB drive (256 MiB) and reuses it; no space check" in rep.text
               and rep.space_words() == "Space for Flex Prime: OK (its USB drive is already there, 256 MB)", f"{free} MiB free, image and flag: reused: {rep.space_words()}")
        # ---- a hybrid usb.img without its flag gives back what it really occupies (8 KiB here: nothing)
        r, disk = _run_probe(os.path.join(work, "noflag"), free_mib=130, stock_usb=STOCK, hybrid_usb=(256 * 1048576, False))
        res = D.Report(D.report_bytes(disk)).results
        ok(res["space_verdict"] == "blocked" and res["space_effective_mib"] == "130" and res["usb_flag"] == "no", "an image without its flag: its real space counts, not its size as a file")
        # ---- what Flex's own files under system/ already take counts as free, as in the guard: 136 free + 8 of journal = 144
        own = {"mnt/az01-data/hybrid/system/var/overlay/log/journal/a.journal": os.urandom(4 * 1048576), "mnt/az01-data/hybrid/system/prev-journal/b.journal": os.urandom(4 * 1048576)}
        r, disk = _run_probe(os.path.join(work, "own"), free_mib=136, stock_usb=STOCK, hybrid_usb=(None, False), files=own)
        rep = D.Report(D.report_bytes(disk)); res = rep.results
        ok((res["space_verdict"], res["space_free_mib"], res["space_own_mib"], res["space_effective_mib"], res["space_usb_mib"]) == ("ok", "136", "8", "144", "48")
           and "counted as free up to 48 MiB: 8 MiB" in rep.text and rep.space()[:1] == ("ok",),
           f"136 MiB free and 8 MiB of Flex's own journals: 144, allowed: {[res.get(k) for k in ('space_verdict', 'space_free_mib', 'space_own_mib', 'space_effective_mib')]}")
        r, disk = _run_probe(os.path.join(work, "own2"), free_mib=135, stock_usb=STOCK, hybrid_usb=(None, False), files=own)
        res = D.Report(D.report_bytes(disk)).results
        ok((res["space_verdict"], res["space_effective_mib"]) == ("blocked", "143"), "one less: blocked at 143")
        # ---- the stock usb.img: size as a file against what it occupies; the root reserve; never touched
        w = os.path.join(work, "n280")
        rep = D.Report(D.report_bytes(open(os.path.join(w, "out", "probe.img"), "rb").read())); res = rep.results; t = rep.text
        ok(res["stock_usb_img"] == "yes" and res["stock_usb_img_bytes"] == str(2600 * 1048576) and 3 * 1024 <= int(res["stock_usb_img_kb"]) < 4 * 1024,
           f"the stock USB drive file: 2600 MiB as a file, about 3 MiB really there: {res.get('stock_usb_img_bytes')} {res.get('stock_usb_img_kb')}")
        ok(res["usb_img"] == "no" and res["usb_img_bytes"] == "0" and res["data_reserved_kb"] == "181248" and res["data_total_kb"] == "3168108" and res["data_free_kb"] == str(280 * 1024),
           f"the hybrid one is not there; the root reserve is total - used - free: {res.get('data_reserved_kb')}")
        ok("the STOCK firmware's usb.img (" in t and "never touched" in t and "kept for root only: 181248 KiB" in t and "free for a non-root user (df -m, as the guard reads it): 280 MiB" in t,
           "all of it is in the report's text too")
        st = os.stat(os.path.join(w, "mnt", "az01-data", "Evil", "usb.img"))
        ok(st.st_size == STOCK[0] and 3 * 2048 <= st.st_blocks < 4 * 2048, "the stock USB drive file is as it was: same size, same allocation")
        # ---- no stock image at all (a unit that never ran 2.1+), and df that says nothing
        r, disk = _run_probe(os.path.join(work, "nostock"), free_mib=2000)
        res = D.Report(D.report_bytes(disk)).results
        ok(res["stock_usb_img"] == "no" and res["stock_usb_img_bytes"] == "0" and res["stock_usb_img_kb"] == "0", "no stock USB drive file: said")
        r, disk = _run_probe(os.path.join(work, "nodf"), free_mib="", stock_usb=STOCK)
        rep = D.Report(D.report_bytes(disk))
        ok(r.returncode == 0 and rep.results["space_verdict"] == "unknown" and rep.results["space_free_mib"] == "unknown" and rep.space_words() is None and not rep.data_low()
           and "unknown: the free space could not be read" in rep.text, "df unreadable: unknown, and nothing is made up")
        # the probe changes nothing on the data partition: no command of it writes there
        code = "\n".join(l for l in open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh"), encoding="utf-8").read().splitlines() if not l.lstrip().startswith("#"))
        ok(not re.search(r">>?\s*\"?\$(DATA_STAGE|DATA_MP|PREV_JOURNAL)", code) and not re.search(r"\b(rm|mv|cp|truncate|fallocate|touch|mkdir)\b[^\n|]*\$(DATA_STAGE|DATA_MP)", code),
           "nothing is written, moved or removed under the data partition")
        # the screen's format is reported, for the guard's on-screen message
        ok("fb0 format (" in t and "bits_per_pixel=" in t and "stride=" in t, "the framebuffer's format is in the report")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_previous_start_after_a_flex_reset_that_wiped_the_journal():
    """A Flex reset (footswitches 2+3) restarts the app in the same start and deletes the journal
    files. What is left of that start: no "Starting" / "Started" entry of systemd for the app, the
    app's own later lines, and the end reasons its start script writes with `logger` (which the
    journal does not always file under evil.service). The summary must still say the app started,
    finished loading and how it ended, and that the journal was wiped."""
    if not sys.platform.startswith("linux"):
        print("     SKIP: the probe is a Linux shell script (it runs on the MX5); it is run on the Linux leg only")
        return
    work = tempfile.mkdtemp(prefix="hrtest-reset-")
    try:
        starting, started = ("systemd[1]", "Starting evil.service - HeadRush app..."), ("systemd[1]", "Started evil.service - HeadRush app.")
        def run(name, boots):
            r, disk = _run_probe(os.path.join(work, name), prev=boots)
            rep = D.Report(D.report_bytes(disk))
            ok(r.returncode == 0 and rep.state == "pass", f"{name}: the probe finishes: {r.stderr[-300:]}")
            return rep
        # the pattern from the field: the one start in the journal, its first part gone
        wiped = _boot(evil=[("Evil[900]", "EvilGUI: _checkDFUUpdates() FW ver 1.2.0"), ("Evil[900]", "Finish App Load!"), ("Evil[900]", "some chatter after the reset")], guard=[])
        wiped["no-unit"] = [("evil[880]", "Requested Factory Reset"), ("evil[880]", "Requested Power Off")]      # logger lines, filed under no unit
        rep = run("a", [(B1, wiped)]); res = rep.results; t = rep.text
        ok((res["prev_boots"], res["prev_app"], res["prev_loaded"], res["prev_end"], res["prev_reset"], res["prev_journal_wiped"])
           == ("1", "started", "yes", "Requested Power Off", "yes", "yes"),
           f"started, loaded, ended with Power Off, reset seen, journal wiped: {[res.get(k) for k in ('prev_app', 'prev_loaded', 'prev_end', 'prev_reset', 'prev_journal_wiped')]}")
        ok(rep.prev_words() == "previous Flex starts: 1 found, app started, finished loading, ended with: Requested Power Off; a factory reset was asked for in this start; "
           "the journal was wiped while it ran, so its first part is missing", f"the summary line: {rep.prev_words()}")
        sec = t.split(f"=== previous Flex start, boot {B1} ===")[1]
        ok("reached the start of evil.service (the app): yes" in sec
           and "the app said it finished loading: yes; end reason (the last one): Requested Power Off; factory reset asked for in this start: yes" in sec
           and "NOTE: the journal was wiped while this start ran" in sec and "A Flex reset (footswitches 2+3) does that" in sec, "the start's own lines agree, and the report notes the wiped journal")
        key = sec.split("--- key lines of the whole start")[1].split("--- evil.service and az01-hybrid-usb-guard.service")[0]
        ok(all(x in key for x in ("Finish App Load!", "Requested Factory Reset", "Requested Power Off")), "the key lines are the ones the summary is made from")
        ok(res["prev_guard"] == "not-run", "the usb guard's lines went with the wiped part: not-run, not a made-up verdict")
        # the reset as the last thing in the start: it is the end reason, said once
        only_reset = _boot(evil=[("Evil[900]", "Finish App Load!")], guard=[])
        only_reset["no-unit"] = [("evil[880]", "Requested Factory Reset")]
        rep = run("b", [(B1, only_reset)])
        ok(rep.results["prev_end"] == "Requested Factory Reset" and rep.results["prev_reset"] == "yes"
           and rep.prev_words() == "previous Flex starts: 1 found, app started, finished loading, ended with: Requested Factory Reset; "
           "the journal was wiped while it ran, so its first part is missing", f"Factory Reset as the end reason: {rep.prev_words()}")
        # an end reason filed under no unit in a start whose journal is whole: found, and no wipe is claimed
        whole = _boot(evil=[starting, started, ("Evil[400]", "Finish App Load!")])
        whole["no-unit"] = [("evil[380]", "Requested Power Off")]
        rep = run("c", [(B1, wiped), (B2, whole)])
        ok((rep.results["prev_app"], rep.results["prev_end"], rep.results["prev_reset"], rep.results["prev_journal_wiped"]) == ("started", "Requested Power Off", "no", "no")
           and rep.prev_words() == "previous Flex starts: 2 found, app started, finished loading, ended with: Requested Power Off",
           f"a whole journal: the end reason from outside the unit, no wipe, no reset: {rep.prev_words()}")
        ok("NOTE: the journal was wiped" not in rep.text.split(f"=== previous Flex start, boot {B2} ===")[1].split("=== previous Flex start, boot")[0]
           and "NOTE: the journal was wiped" in rep.text.split(f"=== previous Flex start, boot {B1} ===")[1], "the note is on the wiped start only")
        # nothing of the app at all: still "never", with its reason, and no wipe is claimed
        dep = ("systemd[1]", "Dependency failed for evil.service - HeadRush app.")
        rep = run("d", [(B1, _boot(evil=[dep], guard=[GUARD_REFUSED]))])
        ok((rep.results["prev_app"], rep.results["prev_end"], rep.results["prev_journal_wiped"], rep.results["prev_reset"]) == ("never", "none", "no", "no")
           and rep.prev_words() == "previous Flex starts: 1 found, app never started: usb guard refused (112 MiB free)", f"never started stays never started: {rep.prev_words()}")
        # the app's own lines alone (no end reason): started, did not end cleanly, wiped
        rep = run("e", [(B1, _boot(evil=[("Evil[900]", "Got versions: from json: 1.2.3 from device: 1.2.0")], guard=[]))])
        ok((rep.results["prev_app"], rep.results["prev_loaded"], rep.results["prev_end"], rep.results["prev_journal_wiped"]) == ("started", "no", "none", "yes")
           and rep.prev_words().startswith("previous Flex starts: 1 found, app started, did not finish loading, end reason: none (the start never ended cleanly)")
           and rep.prev_words().endswith("; the journal was wiped while it ran, so its first part is missing"), f"the app's own lines count as started: {rep.prev_words()}")
        # the words in the app: only known values are shown
        def words(**kw):
            return D.Report(_report(extra="".join(f"result {k}={v}\n" for k, v in kw.items()))).prev_words()
        ok(words(prev_boots="1", prev_app="started", prev_loaded="yes", prev_end="Requested Factory Reset", prev_reset="yes", prev_journal_wiped="no")
           == "previous Flex starts: 1 found, app started, finished loading, ended with: Requested Factory Reset", "the reset is not said twice")
        ok(words(prev_boots="1", prev_app="started", prev_loaded="yes", prev_end="Requested Power Off", prev_reset="maybe", prev_journal_wiped="\x1b[31myes")
           == "previous Flex starts: 1 found, app started, finished loading, ended with: Requested Power Off", "anything but a plain yes adds nothing")
        ok("Requested Factory Reset" in D.PREV_ENDS and "Requested Power Off" in D.PREV_ENDS, "both are end reasons the app shows")
        code = open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh"), encoding="utf-8").read()
        ok('PREV_END="Requested reboot to loader|Requested Power Off|Requested Factory Reset|Requested reboot"' in code and code.count('prev_scan "$') == 2,
           "one rule for the summary and for each start")
    finally:
        shutil.rmtree(work, ignore_errors=True)


class _Fat:
    """A small synthetic FAT16 / FAT32 volume for the stock-drive test, laid out the way the
    original firmware's create_usb_img makes its own (an MBR with one partition at 1 MiB, FAT32),
    or bare. Files are only cluster chains and directory entries: no file data is written, so a
    2600 MiB image stays a sparse file of a few MiB. Every name in it holds the word PRIVATE."""
    def __init__(self, drive_sectors, *, part_start=2048, bits=32, spc=8):
        self.start, self.bits, self.spc = part_start, bits, spc
        self.drive_sectors = drive_sectors
        self.tot = drive_sectors - part_start
        self.rsvd, self.nfats = (32, 2) if bits == 32 else (1, 2)
        self.rootent = 0 if bits == 32 else 512
        self.rootsec = self.rootent * 32 // 512
        per = 4 if bits == 32 else 2
        self.fatsz = -(-(((self.tot - self.rsvd - self.rootsec) // spc + 2) * per) // 512)
        self.first_data = self.rsvd + self.nfats * self.fatsz + self.rootsec
        self.nclus = (self.tot - self.first_data) // spc
        assert (self.nclus >= 65525) == (bits == 32) and self.nclus >= 4085, self.nclus
        self.fat = {0: 0x0FFFFFF8, 1: 0x0FFFFFFF}
        self.eoc = 0x0FFFFFFF if bits == 32 else 0xFFFF
        self.dirs = {}                                       # first cluster (0 = the FAT16 root) -> bytearray
        self.root = 2 if bits == 32 else 0
        self.dirs[self.root] = bytearray()
        if bits == 32:
            self.fat[2] = self.eoc
        self.data512 = self.start + self.first_data          # first data sector, from the start of the drive
        self.state = 0                                       # the boot sector's state byte: bit 0 = dirty
        self.fat2 = {}                                       # entries that differ in the second FAT only
    def cluster_at_mib(self, mib):
        """The cluster that holds the byte `mib` MiB from the start of the DRIVE."""
        return 2 + (mib * 2048 - self.data512) // self.spc
    def end_sector(self, c):
        return self.data512 + (c - 1) * self.spc
    def chain(self, clusters):
        for a, b in zip(clusters, clusters[1:] + [None]):
            assert a not in self.fat, a
            self.fat[a] = self.eoc if b is None else b
    def entry(self, parent, name, attr, first=0, size=0):
        e = bytearray(32); e[0:11] = name.ljust(11)[:11].encode("ascii") if isinstance(name, str) else name
        e[11] = attr; e[20:22] = ((first >> 16) & 0xFFFF).to_bytes(2, "little"); e[26:28] = (first & 0xFFFF).to_bytes(2, "little")
        e[28:32] = size.to_bytes(4, "little")
        self.dirs[parent] += e
    def file(self, parent, clusters, size=None, name="PRIVATEFILE"):
        if clusters:
            self.chain(list(clusters))
        self.entry(parent, name, 0x20, clusters[0] if clusters else 0, (len(clusters) * self.spc * 512 - 100 if clusters else 0) if size is None else size)
    def long_name(self, parent):
        self.entry(parent, b"\x41P\x00R\x00I\x00V\x00A\x00", 0x0F)       # a long-name entry: never a file
    def folder(self, parent, cluster, name="PRIVATEDIR"):
        self.chain([cluster])
        self.entry(parent, name, 0x10, cluster)
        self.dirs[cluster] = bytearray()
        self.entry(cluster, ".", 0x10, cluster); self.entry(cluster, "..", 0x10, parent)
        return cluster
    def write(self, path):
        bs = bytearray(512)
        bs[0:3] = b"\xeb\x58\x90"; bs[3:11] = b"mkfs.fat"; bs[11:13] = (512).to_bytes(2, "little"); bs[13] = self.spc
        bs[14:16] = self.rsvd.to_bytes(2, "little"); bs[16] = self.nfats; bs[17:19] = self.rootent.to_bytes(2, "little")
        if self.tot < 65536 and self.bits != 32: bs[19:21] = self.tot.to_bytes(2, "little")
        else: bs[32:36] = self.tot.to_bytes(4, "little")
        bs[21] = 0xF8
        if self.bits == 32:
            bs[36:40] = self.fatsz.to_bytes(4, "little"); bs[44:48] = (2).to_bytes(4, "little")
        else:
            bs[22:24] = self.fatsz.to_bytes(2, "little")
        bs[65 if self.bits == 32 else 37] = self.state
        bs[510:512] = b"\x55\xaa"
        per = 4 if self.bits == 32 else 2
        fat = bytearray(self.fatsz * 512)
        for c, v in self.fat.items():
            fat[c * per:c * per + per] = (v & (0xFFFFFFFF if per == 4 else 0xFFFF)).to_bytes(per, "little")
        fats = [fat, bytearray(fat)]
        for c, v in self.fat2.items():
            fats[1][c * per:c * per + per] = (v & (0xFFFFFFFF if per == 4 else 0xFFFF)).to_bytes(per, "little")
        with open(path, "wb") as f:
            f.truncate(self.drive_sectors * 512)
            if self.start:
                mbr = bytearray(512); mbr[0:2] = b"\xfa\x31"            # boot code, not a FAT jump
                mbr[446 + 4] = 0x0C; mbr[446 + 8:446 + 12] = self.start.to_bytes(4, "little"); mbr[446 + 12:446 + 16] = self.tot.to_bytes(4, "little")
                mbr[510:512] = b"\x55\xaa"
                f.seek(0); f.write(mbr)
            f.seek(self.start * 512); f.write(bs)
            for i in range(self.nfats):
                f.seek((self.start + self.rsvd + i * self.fatsz) * 512); f.write(fats[i])
            for c, body in self.dirs.items():
                if c == 0:
                    assert len(body) <= self.rootent * 32
                    f.seek((self.start + self.rsvd + self.nfats * self.fatsz) * 512)
                else:
                    assert len(body) <= self.spc * 512
                    f.seek((self.data512 + (c - 2) * self.spc) * 512)
                f.write(body)


def _stock_like_fat():
    """2600 MiB, an MBR, FAT32 with 4 KiB clusters at 1 MiB: what create_usb_img of the original
    firmware makes. 5 files, 2 folders, 11 clusters in use, some of them far into the drive."""
    v = _Fat(2600 * 2048)
    at = v.cluster_at_mib
    v.entry(v.root, "PRIVATELABL", 0x08)                    # the volume label: not a file
    v.long_name(v.root)
    v.file(v.root, [3, 4, 5])                               # A: three clusters at the start
    d1 = v.folder(v.root, 6)
    v.entry(v.root, b"\xe5RIVATEDEL ", 0x20, 9, 5000)       # a deleted entry: not counted, and its clusters are free
    v.file(v.root, [])                                      # B: empty
    v.file(d1, [at(100), at(600), at(1100)])                # C: fragmented, reaching past 512 and past 1024 MiB
    v.file(d1, [at(1600)])                                  # E: past 1536 MiB
    d2 = v.folder(d1, at(700))                              # a folder whose own cluster lies past 512 MiB
    v.file(d2, [at(20)])                                    # F
    return v


def test_probe_reports_how_full_the_stock_usb_drive_is_from_its_fat():
    """The hardware test reads the ORIGINAL firmware's USB drive file (Evil/usb.img) straight from
    its FAT, read-only: layout, FAT type, total / used / free, files and folders (counts only),
    the highest used cluster, what a shrink to 512 / 1024 / 1536 MiB would have to move, what
    punching holes could free, the dirty marks, whether both FATs match, and whether there is a
    FLEX/flex.img (its size and in how many pieces it lies). On synthetic images; never a name in
    the report."""
    if not sys.platform.startswith("linux"):
        print("     SKIP: the probe is a Linux shell script (it runs on the MX5); it is run on the Linux leg only")
        return
    import hashlib
    work = tempfile.mkdtemp(prefix="hrtest-fat-")
    try:
        def run(name, build):
            w = os.path.join(work, name)
            r, disk = _run_probe(w, stock_build=build)
            rep = D.Report(D.report_bytes(disk))
            ok(r.returncode == 0 and rep.state == "pass", f"{name}: the probe finishes and the rest of the report is there: {r.stderr[-300:]}")
            return rep, os.path.join(w, "mnt", "az01-data", "Evil", "usb.img")
        def fs(rep):
            return {k[len("stock_fs_"):]: v for k, v in rep.results.items() if k.startswith("stock_fs_")}
        def digest(path, n=16 * 1048576):
            st = os.stat(path)
            return hashlib.sha256(open(path, "rb").read(n)).hexdigest(), st.st_size, st.st_blocks, st.st_mtime_ns

        # ---- 1. as the original firmware makes it: 2600 MiB, MBR, FAT32
        v = _stock_like_fat()
        before = {}
        def build(path):
            v.write(path); before["d"] = digest(path)
        rep, img = run("stock", build); res = rep.results; g = fs(rep); t = rep.text
        ok(res["stock_fs"] == "ok" and (g["layout"], g["part_type"], g["part_start_kib"], g["type"], g["cluster_bytes"]) == ("mbr", "0c", "1024", "FAT32", "4096"),
           f"a partition table, FAT32 LBA at 1 MiB, 4 KiB clusters: {[g.get(k) for k in ('layout', 'part_type', 'part_start_kib', 'type', 'cluster_bytes')]}")
        ok(int(g["clusters"]) == v.nclus and int(g["total_kib"]) == v.nclus * 4 and int(g["used_kib"]) == 11 * 4 and int(g["free_kib"]) == (v.nclus - 11) * 4
           and g["bad_clusters"] == "0", f"total, used and free from the FAT itself: {g.get('total_kib')} {g.get('used_kib')} {g.get('free_kib')}")
        ok((g["files"], g["folders"], g["walk"]) == ("5", "2", "complete"), f"5 files and 2 folders (label, long-name, deleted, '.' and '..' not counted): {g.get('files')} {g.get('folders')} {g.get('walk')}")
        high = -(-v.end_sector(v.cluster_at_mib(1600)) // 2048)
        ok(int(g["high_mib"]) == high == 1601, f"the highest used cluster ends {g.get('high_mib')} MiB into the drive")
        ok((g["move_512_mib"], g["move_512_files"], g["move_1024_mib"], g["move_1024_files"], g["move_1536_mib"], g["move_1536_files"]) == ("1", "2", "1", "2", "1", "1"),
           f"what a shrink would move: {[g.get(k) for k in ('move_512_mib', 'move_512_files', 'move_1024_mib', 'move_1024_files', 'move_1536_mib', 'move_1536_files')]}")
        ok(int(g["meta_kib"]) == v.data512 // 2 and int(g["punch_kib"]) == max(0, int(res["stock_usb_img_kb"]) - 44 - v.data512 // 2),
           f"punching holes: on disk {res['stock_usb_img_kb']} KiB - used 44 - meta {g.get('meta_kib')}: {g.get('punch_kib')}")
        ok(res["stock_usb_img_bytes"] == str(2600 * 1048576) and rep.stock_drive_words() == "Stock MX5 drive: 0 MB used of 2600 MB", f"the app's line: {rep.stock_drive_words()}")
        ok("=== STOCK USB DRIVE: how full it is, read from its FAT (read-only; counts and sizes, never a name) ===" in t and "result stock_fs_type=FAT32\n" in t
           and t.index("=== previous Flex starts") < t.index("=== STOCK USB DRIVE") < t.index("=== DATA PARTITION: space") < t.index("=== kernel log (FULL")
           and "--- what the lines mean ---" in t and "high_mib: where the highest used cluster ends" in t, "its own section, with what the lines mean, before the data listing")
        ok("PRIVATE" not in t.replace("PRIVATEHOSTNAME", "") and "RIVATEDEL" not in t, "no file or folder name is in the report")
        ok(digest(img) == before["d"], "the image is exactly as it was: same bytes, same size, same allocation, same time")
        ok((g["dirty"], g["dirty_boot"], g["dirty_fat"], g["fat_hard_error"], g["fats"], g["fats_match"]) == ("no", "no", "no", "no", "2", "yes"),
           f"a clean drive whose two FATs match: {[g.get(k) for k in ('dirty', 'dirty_boot', 'dirty_fat', 'fat_hard_error', 'fats', 'fats_match')]}")
        ok(g["flex_img"] == "no-folder" and not [k for k in g if k.startswith("flex_img_")], f"no FLEX folder: {g.get('flex_img')}")
        ok("dirty: yes when the boot sector's dirty bit is set" in t and "fats / fats_match:" in t and "flex_img: is there a file flex.img in a folder FLEX" in t, "the new lines are explained in the report")

        # ---- 1b. the same drive with FLEX/flex.img on it, in three pieces; mounted (dirty); the FATs differ
        v = _stock_like_fat()
        at = v.cluster_at_mib
        fd = v.folder(v.root, 20, name="FLEX")
        pieces = list(range(at(200), at(200) + 300)) + list(range(at(900), at(900) + 500)) + list(range(at(40), at(40) + 224))
        v.file(fd, pieces, size=1024 * 4096 - 5, name="FLEX    IMG")
        v.file(fd, [30], name="FLEX    IMX")                 # another file beside it
        v.file(v.root, [31], name="FLEX    IMG")              # a flex.img that is NOT in the folder FLEX
        v.state = 1
        v.fat2[at(2000)] = v.eoc                             # one entry, far into the second FAT only
        rep, img = run("fleximg", v.write); g = fs(rep); t = rep.text
        ok(rep.results["stock_fs"] == "ok" and (g["flex_img"], g["flex_img_bytes"], g["flex_img_clusters"], g["flex_img_pieces"], g["flex_img_chain"]) == ("yes", str(1024 * 4096 - 5), "1024", "3", "ok"),
           f"FLEX/flex.img: {[g.get(k) for k in ('flex_img', 'flex_img_bytes', 'flex_img_clusters', 'flex_img_pieces', 'flex_img_chain')]}")
        ok((g["files"], g["folders"], int(g["used_kib"])) == ("8", "3", (11 + 1 + 1024 + 2) * 4), f"it is counted like any other file: {g.get('files')} files, {g.get('folders')} folders, {g.get('used_kib')} KiB")
        ok((g["dirty"], g["dirty_boot"], g["dirty_fat"], g["fats_match"]) == ("yes", "yes", "no", "no"), f"dirty in the boot sector, and the FATs differ: {[g.get(k) for k in ('dirty', 'dirty_boot', 'dirty_fat', 'fats_match')]}")
        ok("FLEX    IMG" not in t and "flex.img in a folder FLEX" in t and "PRIVATE" not in t.replace("PRIVATEHOSTNAME", ""), "still no name from the drive in the report (only the two fixed names in the explanation)")
        ok(rep.stock_drive_words() == "Stock MX5 drive: 4 MB used of 2600 MB", f"the app's line: {rep.stock_drive_words()}")

        # ---- 1c. a FLEX folder without the file; a flex.img whose chain is too short; FAT entry 1 without its clean bit
        v = _stock_like_fat()
        v.folder(v.root, 20, name="FLEX")
        rep, img = run("flexempty", v.write); g = fs(rep)
        ok(g["flex_img"] == "no" and "flex_img_bytes" not in g, f"the folder without the file: {g.get('flex_img')}")
        v = _stock_like_fat()
        fd = v.folder(v.root, 20, name="FLEX")
        v.file(fd, list(range(100, 110)), size=20 * 4096, name="FLEX    IMG")
        v.fat[1] = 0x07FFFFFF                                # clean-shutdown bit (27) cleared
        rep, img = run("flexshort", v.write); g = fs(rep)
        ok((g["flex_img"], g["flex_img_clusters"], g["flex_img_pieces"], g["flex_img_chain"]) == ("yes", "10", "1", "broken"), f"a chain shorter than the size: {[g.get(k) for k in ('flex_img_clusters', 'flex_img_pieces', 'flex_img_chain')]}")
        ok((g["dirty"], g["dirty_boot"], g["dirty_fat"], g["fat_hard_error"], g["fats_match"]) == ("yes", "no", "yes", "no", "yes"), f"dirty by FAT entry 1: {[g.get(k) for k in ('dirty', 'dirty_boot', 'dirty_fat', 'fat_hard_error')]}")

        # ---- 2. a bare FAT16 (no partition table), fully written, with a broken folder
        v16 = _Fat(40000, part_start=0, bits=16, spc=4)
        v16.file(v16.root, [2, 3]); v16.file(v16.root, [9000])
        d = v16.folder(v16.root, 5)
        v16.file(d, [6, 7, 8], size=3 * 2048)
        def build16(path):
            v16.write(path)
            with open(path, "r+b") as f:                    # every block really on disk, as after fallocate
                data = f.read(); f.seek(0); f.write(data); f.flush(); os.fsync(f.fileno())
            before["d16"] = digest(path, 1 << 30)
        rep, img = run("fat16", build16); res = rep.results; g = fs(rep)
        ok(res["stock_fs"] == "ok" and (g["layout"], g["type"], g["cluster_bytes"]) == ("bare", "FAT16", "2048") and "part_type" not in g and int(g["clusters"]) == v16.nclus,
           f"a bare FAT16: {g.get('layout')} {g.get('type')} {g.get('clusters')}")
        ok((g["files"], g["folders"], g["walk"], int(g["used_kib"])) == ("3", "1", "complete", 7 * 2), f"3 files, 1 folder, 7 clusters: {g.get('files')} {g.get('folders')} {g.get('used_kib')}")
        ok(int(g["high_mib"]) == -(-v16.end_sector(9000) // 2048) and (g["move_512_mib"], g["move_512_files"]) == ("0", "0"), f"highest used cluster and nothing beyond 512 MiB: {g.get('high_mib')}")
        alloc = int(res["stock_usb_img_kb"])
        ok(alloc >= 19000 and int(g["punch_kib"]) == alloc - 14 - v16.data512 // 2 > 18000, f"a fully allocated image: punching holes would free {g.get('punch_kib')} of {alloc} KiB")
        ok(rep.stock_drive_words() == "Stock MX5 drive: 0 MB used of 19 MB" and digest(img, 1 << 30) == before["d16"], "the app's line, and the image untouched")
        ok((g["dirty"], g["fats"], g["fats_match"], g["flex_img"]) == ("no", "2", "yes", "no-folder"), f"FAT16: clean, two matching FATs, no FLEX folder: {[g.get(k) for k in ('dirty', 'fats', 'fats_match', 'flex_img')]}")

        # ---- 3. broken chains: counted as far as they go, and said to be partial
        vb = _Fat(40000, part_start=0, bits=16, spc=4)
        vb.file(vb.root, [2])
        vb.entry(vb.root, "PRIVATEDIR", 0x10, 50)           # a folder whose cluster is marked free
        vb.fat[60] = 61; vb.fat[61] = 60                    # a folder whose chain loops
        vb.entry(vb.root, "PRIVATELOOP", 0x10, 60)
        vb.dirs[60] = bytearray(); vb.entry(60, ".", 0x10, 60); vb.entry(60, "PRIVATEFILE", 0x20, 70, 10); vb.fat[70] = vb.eoc
        rep, img = run("broken", vb.write); g = fs(rep)
        ok(rep.results["stock_fs"] == "ok" and g["walk"] == "partial" and g["files"] == "2" and g["folders"] == "2", f"broken chains: {g.get('walk')}, {g.get('files')} files, {g.get('folders')} folders")

        # ---- 4. what is not a FAT: said, and the probe carries on
        def raw(data, size=4 * 1048576):
            def build(path):
                with open(path, "wb") as f:
                    f.write(data); f.truncate(size)
            return build
        exfat = bytearray(512); exfat[0:3] = b"\xeb\x76\x90"; exfat[3:11] = b"EXFAT   "; exfat[510:512] = b"\x55\xaa"
        mbr_exfat = bytearray(1048576 + 512); mbr_exfat[450] = 0x07; mbr_exfat[454:458] = (2048).to_bytes(4, "little"); mbr_exfat[510:512] = b"\x55\xaa"; mbr_exfat[1048576:] = exfat
        mbr_ext4 = bytearray(512); mbr_ext4[450] = 0x83; mbr_ext4[454:458] = (2048).to_bytes(4, "little"); mbr_ext4[510:512] = b"\x55\xaa"
        short_fat = bytearray(open(os.path.join(work, "fat16", "mnt", "az01-data", "Evil", "usb.img"), "rb").read(512 * 20))
        for name, build, state, words in (
                ("zeros", raw(b""), "no-fat", "Stock MX5 drive: not measured (no FAT filesystem was found in it)"),
                ("noise", raw(bytes(range(256)) * 4096), "no-fat", "Stock MX5 drive: not measured (no FAT filesystem was found in it)"),
                ("exfat", raw(bytes(exfat)), "not-parsed", "Stock MX5 drive: not measured (it is exFAT, which the test does not read)"),
                ("mbr-exfat", raw(bytes(mbr_exfat)), "not-parsed", "Stock MX5 drive: not measured (it is exFAT, which the test does not read)"),
                ("mbr-ext4", raw(bytes(mbr_ext4)), "no-fat", "Stock MX5 drive: not measured (no FAT filesystem was found in it)"),
                ("cut-short", raw(bytes(short_fat), size=512 * 20), "fat-unreadable", "Stock MX5 drive: not measured (its FAT could not be read whole)"),
                ("empty", raw(b"", size=0), "unreadable", "Stock MX5 drive: not measured (it could not be read)")):
            rep, img = run(name, build)
            ok(rep.results["stock_fs"] == state and rep.stock_drive_words() == words and rep.all_ok(), f"{name}: {rep.results.get('stock_fs')}; {rep.stock_drive_words()}")
            ok("files" not in fs(rep) and "used_kib" not in fs(rep), f"{name}: no made-up numbers")
        r, disk = _run_probe(os.path.join(work, "missing"))
        rep = D.Report(D.report_bytes(disk))
        ok(rep.results["stock_fs"] == "missing" and rep.results["stock_usb_img"] == "no" and rep.stock_drive_words() == "Stock MX5 drive: none on this MX5"
           and "(there is no stock usb.img on this MX5)" in rep.text and rep.all_ok(), "no stock image: said, and the test carries on")

        # ---- 5. read-only by construction: the image is only ever a dd input; nothing mounts, checks or writes it
        code = open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh"), encoding="utf-8").read()
        scan = code[code.index("stock_drive_scan() {"):code.index("SPACE_FLOOR_MIB=")]
        ok(scan.count("AZ01_FATIMG") == 2 and 'dd if=\\"$AZ01_FATIMG\\" bs=512 skip=' in scan and "of=" not in scan and "LC_ALL=C awk" in scan,
           "the scan opens the image in one place only: dd if=, for reading")
        live = "\n".join(l for l in code.splitlines() if not l.lstrip().startswith("#"))
        ok(not re.search(r"\b(mount|losetup|fsck[.\w]*|dosfsck|mkfs[.\w]*|fallocate|truncate)\b[^\n]*usb\.img", live) and not re.search(r"(>|of=)\s*\"?[^\n\"]*usb\.img", live),
           "no mount, no fsck, no write of any usb.img anywhere in the hardware test")

        # ---- 6. the app's line, from a report's numbers alone
        def words(**kw):
            return D.Report(_report(extra="".join(f"result {k}={v}\n" for k, v in kw.items()))).stock_drive_words()
        ok(words(stock_fs="ok", stock_fs_used_kib=421888, stock_fs_total_kib=2657280, stock_usb_img_bytes=2726297600) == "Stock MX5 drive: 412 MB used of 2600 MB", "JP's line")
        ok(words(stock_fs="ok", stock_fs_used_kib=421888, stock_fs_total_kib=2657280) == "Stock MX5 drive: 412 MB used of 2595 MB", "without the file's size: the filesystem's own")
        ok(words(stock_fs="ok", stock_fs_used_kib="12x", stock_fs_total_kib=5) == "Stock MX5 drive: not measured (it could not be read)"
           and words(stock_fs="\x1b[31mok") == "Stock MX5 drive: not measured (it could not be read)", "numbers that are none, or a state that is none: nothing is made up")
        ok(D.Report(_report()).stock_drive_words() is None, "an older report: no line")
        with _Flow() as f:
            rc, ev, text = f.run(["TEST", D.SAVE_WORD, D.RESTORE_WORD, "FLASH"],
                                 report=_report(extra="result stock_fs=ok\nresult stock_fs_used_kib=421888\nresult stock_fs_total_kib=2657280\nresult stock_usb_img_bytes=2726297600\n"))
            ok(rc == 0 and "Stock MX5 drive: 412 MB used of 2600 MB" in text and text.index("Space for Flex Prime:") < text.index("Stock MX5 drive:"), "the line is in the app's report view, after the space line")
            ok("  Stock MX5 drive: 412 MB used of 2600 MB" in open(f.saved_reports()[0], encoding="utf-8").read(), "and in the saved report")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_probe_reports_what_the_usb_guard_did_in_each_previous_start():
    if not sys.platform.startswith("linux"):
        print("     SKIP: the probe is a Linux shell script (it runs on the MX5); it is run on the Linux leg only")
        return
    work = tempfile.mkdtemp(prefix="hrtest-pguard-")
    try:
        starting, started = ("systemd[1]", "Starting evil.service - HeadRush app..."), ("systemd[1]", "Started evil.service - HeadRush app.")
        dep = ("systemd[1]", "Dependency failed for evil.service - HeadRush app.")
        def run(name, boots):
            r, disk = _run_probe(os.path.join(work, name), prev=boots)
            rep = D.Report(D.report_bytes(disk))
            ok(r.returncode == 0 and rep.state == "pass", f"{name}: the probe finishes: {r.stderr[-300:]}")
            return rep
        def guard_part(rep, boot):
            sec = rep.text.split(f"=== previous Flex start, boot {boot} ===")[1]
            return sec.split("--- key lines: the usb guard in this start")[1].split("--- key lines: the drive inside the MX5 drive in this start")[0].splitlines()[1:]
        def inside_part(rep, boot):
            sec = rep.text.split(f"=== previous Flex start, boot {boot} ===")[1]
            return sec.split("--- key lines: the drive inside the MX5 drive in this start")[1].split("--- key lines of the whole start")[0].splitlines()[1:]
        # the newest start decides the result lines; every start shows its own guard lines
        rep = run("a", [(B1, _boot(evil=[starting, started], guard=[GUARD_OK])), (B2, _boot(evil=[starting, started], guard=[GUARD_SMALL])),
                        (B3, _boot(evil=[dep], guard=[GUARD_REFUSED]))])
        ok(rep.results["prev_guard"] == "refused" and rep.results["prev_guard_free_mib"] == "112", f"newest start: refused at 112 MiB: {rep.results.get('prev_guard')} {rep.results.get('prev_guard_free_mib')}")
        g1, g2, g3 = (guard_part(rep, b) for b in (B1, B2, B3))
        ok(len(g1) == 1 and "allowed: 2900 MiB effective free" in g1[0] and len(g2) == 1 and "usb.img (152 MiB). Smaller than 256 MiB: only 280 MiB free." in g2[0]
           and len(g3) == 1 and "only 112 MiB effective free" in g3[0] and "refusing to start the app" in g3[0], f"each start's guard line, in its key lines: {g1} {g2} {g3}")
        ok(inside_part(rep, B1) == ["(nothing logged: a firmware from before this step, or the step did not run)"],
           f"each start also has the lines of the drive inside the MX5 drive (its use, the map's time, memory); none in a journal from before it: {inside_part(rep, B1)}")
        code = open(INSIDE_SH, encoding="utf-8").read()
        ok('mem_say "before the app starts"' in code and code.index('mem_say "at shutdown"') < code.index('[ -e "$RUN/active" ] || return 0')
           and 'say "memory $1 (kB): ' in code, "the map step logs memory before the app starts and at shutdown, with the drive Inside or Alongside")
        rep = run("b", [(B1, _boot(evil=[dep], guard=[GUARD_REFUSED])), (B2, _boot(evil=[starting, started], guard=[GUARD_SMALL]))])
        ok(rep.results["prev_guard"] == "allowed" and rep.results["prev_guard_free_mib"] == "280", f"newest start: allowed at 280 MiB: {rep.results.get('prev_guard_free_mib')}")
        # the guard did not run at all (the start never got that far): said, per start and in the result
        rep = run("c", [(B1, _boot(evil=[starting, started], guard=[GUARD_OK])), (B2, _boot(evil=[], guard=[]))])
        ok(rep.results["prev_guard"] == "not-run" and rep.results["prev_guard_free_mib"] == "unknown", f"not run: {rep.results.get('prev_guard')}")
        ok(guard_part(rep, B2) == ["(the usb guard logged nothing in this start: it did not run)"] and "allowed: 2900" in guard_part(rep, B1)[0], "and said in that start's key lines")
        # the lines of the firmware before the space fix are read too
        rep = run("d", [(B1, _boot(evil=[starting, started], guard=[GUARD_OK_OLD])), (B2, _boot(evil=[dep], guard=[GUARD_REFUSED_OLD]))])
        ok(rep.results["prev_guard"] == "refused" and rep.results["prev_guard_free_mib"] == "280" and rep.results["prev_reason"] == "usb guard refused (280 MiB free)",
           f"an older firmware's refusal (floor 756): {rep.results.get('prev_guard')} {rep.results.get('prev_guard_free_mib')}")
        rep = run("e", [(B1, _boot(evil=[starting, started], guard=[GUARD_OK_OLD]))])
        ok(rep.results["prev_guard"] == "allowed" and rep.results["prev_guard_free_mib"] == "2900", "and its go-ahead")
        # the guard could not read the free space
        rep = run("f", [(B1, _boot(evil=[dep], guard=[("az01-hybrid-usb-guard.sh", "az01-hybrid-usb-guard: could not read free space on /data (got '') — refusing to start the app.")]))])
        ok(rep.results["prev_guard"] == "refused" and rep.results["prev_guard_free_mib"] == "unknown", "refused without a number: unknown, not a made-up one")
        # no kept journal: not-run
        r, disk = _run_probe(os.path.join(work, "g"), prev="none")
        rep = D.Report(D.report_bytes(disk))
        ok(rep.results["prev_guard"] == "not-run" and rep.results["prev_guard_free_mib"] == "unknown", "no earlier start: not-run")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_test_suites_leave_no_scratch_folders_in_the_temp_folder():
    import test_roundtrip as T
    for mod, name in ((TD, "tests/test_desktop.py"), (T, "tests/test_roundtrip.py")):
        src = open(os.path.join(ROOT, *name.split("/")), encoding="utf-8").read()
        for pre in ("hr tools ", "hr7z-", "hrd-", "hrsys-", "hrux-", "hrw-", "hrwin-"):
            ok(f'tempfile.mkdtemp(prefix="{pre}")' not in src, f"{name}: no '{pre}*' folder is made without being removed")
        d = mod._scratch("hrscratchtest-")
        ok(os.path.isdir(d) and d in mod._SCRATCH, f"{name}: a scratch folder is registered for removal at the end of the run")
        os.rmdir(d); mod._SCRATCH.remove(d)


def test_env_key_names_are_compared_with_the_tested_unit():
    want = """arch az01_bootcmd az01_recovercmd baudrate board board_name boot_a_script boot_extlinux boot_prefixes boot_script_dhcp
        boot_scripts boot_targets bootargs bootcmd bootcmd_mmc0 bootcmd_mmc1 bootdelay cpu distro_bootcmd fastboot.partition-type:data
        fastboot.partition-type:rootfs fdt_addr_r fdt_high initrd_high kernel_addr_r loadaddr mmc_boot partitions pxefile_addr_r
        ramdisk_addr_r scan_dev_for_boot scan_dev_for_boot_part scan_dev_for_extlinux scan_dev_for_scripts scriptaddr serial# soc
        splashpos stderr stdin stdout vendor""".split()
    ok(len(want) == 42 and D.TESTED_ENV_KEYS == frozenset(want), "the tested unit's 42 names, exactly")
    optional = {"fastboot.partition-type:data", "fastboot.partition-type:rootfs"}
    ok(D.OPTIONAL_ENV_KEYS == optional and optional < D.TESTED_ENV_KEYS, "two of them are optional")
    rep = D.Report(_report())
    ok(rep.env_keys_words() == "env keys: same as the tested unit" and rep.board_lines()[-1] == "env keys: same as the tested unit", "the same names")
    # the tested unit as it is now: 40 names, without the two fastboot.partition-type ones
    now = sorted(D.TESTED_ENV_KEYS - optional)
    ok(len(now) == 40 and D.Report(_report(env_keys=" ".join(now))).env_keys_words() == "env keys: same as the tested unit",
       "without the two optional names it is still the same")
    for one in sorted(optional):
        ok(D.Report(_report(env_keys=" ".join(now + [one]))).env_keys_words() == "env keys: same as the tested unit", f"with only {one} too")
    ok(D.Report(_report(env_keys=" ".join(sorted(D.TESTED_ENV_KEYS)))).env_keys == sorted(D.TESTED_ENV_KEYS),
       "names with '.', ':' and '#' are kept as names")
    some = sorted(D.TESTED_ENV_KEYS - {"vendor", "soc"})
    rep = D.Report(_report(env_keys=" ".join(some + ["zz_mod", "fastboot.partition-type:extra"])))
    ok(rep.env_keys_words() == "env keys: extra: fastboot.partition-type:extra zz_mod; missing: soc vendor", f"extra and missing: {rep.env_keys_words()}")
    ok(D.Report(_report(env_keys=" ".join(some))).env_keys_words() == "env keys: missing: soc vendor", "missing only")
    ok(D.Report(_report(env_keys=" ".join(sorted(D.TESTED_ENV_KEYS - {"serial#", "arch"})))).env_keys_words() == "env keys: missing: arch serial#",
       "the four names the first list lacked are compared like the rest")
    ok(D.Report(_report(env_keys=" ".join(sorted(D.TESTED_ENV_KEYS) + ["extra_one"]))).env_keys_words() == "env keys: extra: extra_one", "extra only")
    for bad in ("unreadable", "", "a b $(reboot)", "name=value other", "x" * 65, "a;b", "a/b"):
        ok(D.Report(_report(env_keys=bad)).env_keys_words() == "env keys: unreadable", f"not a list of names: {bad!r}")
    ok(D.Report(_report(env_keys=None)).board_lines() == ["board_name: az01 (original)", "board: AZ05B rev 2"],
       "a report from before this line existed shows no env line at all")
    ok(D.Report(_report(env_keys=" ".join(reversed(sorted(D.TESTED_ENV_KEYS))) + " board")).env_keys_words() == "env keys: same as the tested unit",
       "order and repeats do not matter")


# --------------------------------------------------------------------------- reading the report
def test_report_parsing_pass_partial_garbage_and_timed_out():
    rep = D.Report(_report())
    ok(rep.state == "pass" and rep.all_ok() and rep.board_words() == "az01 (original)", "a pass")
    ok(rep.board_lines() == ["board_name: az01 (original)", "board: AZ05B rev 2", "env keys: same as the tested unit"], f"the summary's board lines: {rep.board_lines()}")
    ok(rep.hs200 is True and rep.board == "az01" and "does not identify the board" in rep.raw_lines()[0] and "present" in rep.raw_lines()[0],
       "mmc-hs200-1_8v present does NOT make it an az01b: it is raw info only")
    rep = D.Report(_report(board="az01b", hs200="no", pcb="AZ05 rev 1"))
    ok(rep.board_lines()[:2] == ["board_name: az01b (revised)", "board: AZ05 rev 1"] and "absent" in rep.raw_lines()[0],
       f"the revised board, whatever the device tree says: {rep.board_lines()}")
    rep = D.Report(_report(pcb=None, board="something", hs200="maybe"))
    ok(rep.board_lines()[:2] == ["board_name: something (unknown board)", "board: AZ05 rev unknown"] and rep.raw_lines() == [] and rep.board is None,
       f"another value: {rep.board_lines()}")
    for bad in ("unreadable", None, "az01 (original)", "a/b", "x" * 33, "$(reboot)"):
        ok(D.Report(_report(board=bad)).board_lines()[0] == "board_name: unreadable", f"unreadable: {bad!r}")
    ok("overlay" not in " ".join(rep.board_lines() + D.Report(_report()).raw_lines()), "nothing claims the overlay was applied")
    ok(D.Report(_report(pcb="AZ05 rev 1; rm -rf /")).pcb is None, "a revision line that is not a revision is not shown")
    rep = D.Report(_report(sound="fail", controls="fail"))
    ok(rep.state == "partial" and rep.screen and rep.graphics and not rep.sound and not rep.controls, "a partial result")
    rep = D.Report(fatimg.PLACEHOLDER)
    ok(rep.state == "timed_out" and rep.collected, "the placeholder: the probe never finished")
    ok(D.Report(D.report_bytes(fatimg.template())).state == "timed_out", "the untouched template reads as timed out")
    for junk in (b"", b"hello", os.urandom(512), b"=== az01 Stage 1 first-boot probe v2 ===\nresult screen=pass\n"):
        ok(D.Report(junk).state == "garbage", f"garbage: {junk[:20]!r}")
    cut = _report()[:120]                                        # a report cut off inside the result lines
    ok(D.Report(cut).state == "garbage", "a report cut off before all four results is not a pass")
    old = (b"=== az01 Stage 1 first-boot probe (collected x) ===\ncrw-rw---- 1 root video 29, 0 Jan 1 00:00 /dev/fb0\n"
           b"ls: /dev/mali0: No such file or directory\n=== card/seq bounded wait: card=yes seq=no after 5s ===\n")
    rep = D.Report(old)
    ok(rep.state == "partial" and rep.screen and not rep.graphics and rep.sound and not rep.controls and rep.board is None,
       "an older probe's report is still read from its listings")
    # what a read can hand over: the file, the whole disk, the partition; anything else is refused
    text = _report()
    disk = fatimg.template(text)
    for data, what in ((text, "REPORT.TXT's bytes"), (fatimg.read_report(disk), "the padded file"), (disk, "the whole disk"),
                       (disk[8 * 512:], "the partition")):
        ok(D.Report(D.report_bytes(data)).state == "pass", f"report from {what}")
    for bad in (b"", None, b"\x00" * D.REPORT_SIZE, fatimg.template(b"some other text\n"), os.urandom(2048)):
        try:
            D.report_bytes(bad); ok(False, "must be refused")
        except D.ReportUnreadable as e:
            ok("wasn't the diagnostic report" in str(e), "a disk without the report header is refused, not parsed")


def test_only_one_new_usb_removable_disk_of_the_exact_size_and_label_qualifies():
    ok(D._qualifies(_disk()), "the report disk qualifies")
    ok(D._qualifies(_disk(volumes=[])), "also before the system has read its label (the header is checked on the read)")
    for over, why in (({"size": D.REPORT_SIZE + 512}, "one sector too large"), ({"size": None}, "size unknown"), ({"size": "1048576"}, "size not a number"),
                      ({"volumes": [{"label": "NO NAME", "mount": None, "dev": "x"}]}, "another label")):
        ok(not D._qualifies(_disk(**over)), f"refused: {why}")
    # no label known yet: the flags decide, and each one that is missing refuses it, with the rule named
    for over, why, rule in (({"usb": False}, "not on USB", "it is not reported as on USB"), ({"external": False}, "internal", "it is not reported as external"),
                            ({"removable": False}, "not removable", "it is reported neither as removable nor as read-only, and has no MX5REPORT label (yet)")):
        c = _disk(volumes=[], **over)
        ok(not D._qualifies(c) and D._verdict(c) == (False, rule) and D.describe_disk(c).endswith("not the report disk: " + rule), f"no label yet, refused: {why}")
    # the label decides: 1 MiB and MX5REPORT is the report disk even when the system reports no
    # removable / read-only flag at all (a real Mac does not), or nothing useful about the bus
    for over in ({"removable": False}, {"removable": False, "readonly": None}, {"removable": None, "readonly": False}, {"usb": False}, {"external": False},
                 {"removable": False, "usb": False, "external": False}):
        c = _disk(**over)
        ok(D._qualifies(c) and D._verdict(c) == (True, "1 MiB and labelled MX5REPORT"), f"1 MiB and labelled MX5REPORT qualifies whatever the flags: {over}")
    ok(not D._qualifies(_disk(size=2 * D.REPORT_SIZE)) and D._verdict(_disk(size=2 * D.REPORT_SIZE))[1] == "its size is not exactly 1 MiB", "but never another size")
    d = D.describe_disk(_disk(removable=False, readonly=True))
    ok(d == "USB disk, VID:PID 0763:5017, 1048576 bytes; external yes, usb yes, removable no, read-only yes, labels: MX5REPORT; taken as the report disk (1 MiB and labelled MX5REPORT)",
       f"the log line has every flag and the rule: {d}")
    d = D.describe_disk(_disk("/dev/disk4", size=32 * 10**9, removable=True, volumes=[{"label": "Some One's Stick", "mount": "/Volumes/x", "dev": "/dev/disk4s1"}]))
    ok(d.endswith("external yes, usb yes, removable yes, read-only unknown, labels: other; not the report disk: its size is not exactly 1 MiB") and "Some One" not in d,
       f"another disk's label is only \"other\": {d}")

    class Seq:
        def __init__(self, steps): self.steps, self.n = steps, 0
        def candidates(self):
            s = self.steps[min(self.n, len(self.steps) - 1)]; self.n += 1
            return s
    clock = {"t": 0.0}
    now = lambda: clock["t"]
    def sleep(s): clock["t"] += s
    stick = _disk("/dev/disk4", size=32 * 10**9, vidpid="0781:5581", volumes=[{"label": "My Stick", "mount": "/Volumes/My Stick", "dev": "/dev/disk4s1"}])
    emmc = _disk("/dev/disk5", size=7818182656, volumes=[])
    old = _disk("/dev/disk2")                                    # a qualifying disk that was ALREADY there before the flash
    events = []
    got = D.poll_for_report(Seq([[old], [old, emmc], [old, emmc, stick], [old, emmc, stick, _disk()]]), {"/dev/disk2"},
                            deadline=300, now=now, sleep=sleep, events=events)
    ok(got == "/dev/disk9" and clock["t"] == 3.0, "the one NEW qualifying disk is found; the one from before the flash is ignored")
    ok([(int(t), w) for t, w, _ in events] == [(1, "appeared"), (2, "appeared"), (3, "appeared")], f"what appeared, and when: {events}")
    said = " | ".join(d for _, _, d in events)
    ok("VID:PID 0781:5581" in said and "VID:PID 0763:5017" in said and "My Stick" not in said and "/dev/" not in said and "disk4" not in said,
       f"disks are described by VID:PID, size and bus only: {said}")
    # two new disks qualify: that is not "exactly one", so nothing is read
    clock["t"] = 0.0
    try:
        D.poll_for_report(Seq([[_disk("/dev/disk8"), _disk("/dev/disk9")]]), set(), deadline=5, now=now, sleep=sleep)
        ok(False, "two qualifying disks must not be accepted")
    except D.NoReport as e:
        ok(e.waited >= 5 and e.seen, "two candidates: waits, then gives up without reading either (and says the report disk was seen)")
    # nothing ever qualifies: NoReport with how long, and what came and went
    clock["t"] = 0.0; events = []; ticks = []
    try:
        D.poll_for_report(Seq([[], [emmc], [emmc], []]), set(), deadline=300, now=now, sleep=sleep, events=events, status=lambda: ticks.append(1))
        ok(False, "must time out")
    except D.NoReport as e:
        ok(isinstance(e, D.ReportUnreadable) and 300 <= e.waited <= 301 and len(ticks) >= 299, f"waited the whole deadline: {e.waited}")
        ok([(int(t), w) for t, w, _ in e.events] == [(1, "appeared"), (3, "disappeared")] and e.events == events,
           f"what appeared and disappeared: {e.events}")
        ok(e.seen is False and "not the report disk: its size is not exactly 1 MiB" in e.events[0][2], "no disk that looks like the report disk was seen, and the log says why the one that came was not it")
    # JP's Mac with test16: the 1 MiB disk appears with no flag and no label that this program
    # accepts -> it is never taken, but the timeout knows the report disk WAS there
    bare = _disk(removable=False, readonly=None, volumes=[])
    clock["t"] = 0.0; events = []
    try:
        D.poll_for_report(Seq([[], [emmc, bare]]), set(), deadline=300, now=now, sleep=sleep, events=events)
        ok(False, "must time out")
    except D.NoReport as e:
        ok(e.seen is True, "a 1 MiB disk appeared and was not taken: seen, not recognised")
        ok(any("1048576 bytes" in d and "removable no, read-only unknown, labels: none; not the report disk: it is reported neither as removable nor as read-only" in d for _, _, d in events),
           f"and the log has its flags and the rule that rejected it: {events}")
    # the same disk, once its label arrives (the Mac mounted it): taken, and the change is logged
    clock["t"] = 0.0; events = []
    got = D.poll_for_report(Seq([[], [bare], [bare], [_disk(removable=False, readonly=None)]]), set(), deadline=300, now=now, sleep=sleep, events=events)
    ok(got == "/dev/disk9" and [(int(t), w) for t, w, _ in events] == [(1, "appeared"), (3, "changed")] and "taken as the report disk (1 MiB and labelled MX5REPORT)" in events[-1][2],
       f"the label arriving later is enough: {events}")
    ok(D.POLL_DEADLINE_S == 300.0, "the deadline is five minutes")


class _FakeDisks:
    """The computer's disks for a flow test: an internal disk always; after the simulated MX5 was
    flashed, the report disk (if `report` is not None)."""
    name, elevation_words = "Test", "the system will ask for your password"
    def __init__(self, dev=None, report=None, mounted=True, extra=()):
        self.dev, self.report, self.mounted, self.extra = dev, report, mounted, list(extra)
        self.plain_reads = self.elevated_reads = 0
        self.notes = ["the report disk as this computer saw it: one volume"]
    def candidates(self):
        res = [{"id": "/dev/disk0", "size": 500 * 10**9, "external": False, "usb": False, "removable": False, "vidpid": None, "volumes": []}]
        if self.dev is None or self.dev.flashed is not None:
            res += self.extra
            if self.report is not None:
                res.append(_disk())
        return res
    def vidpid(self, i): return VIDPID
    def read_report(self, i):
        self.plain_reads += 1
        return fatimg.read_report(fatimg.template(self.report)) if self.mounted and i == "/dev/disk9" else None
    def read_report_elevated(self, i):
        self.elevated_reads += 1
        return fatimg.template(self.report)


def test_report_is_read_without_administrator_rights_and_elevation_is_asked_once_with_a_reason():
    d = _FakeDisks(report=_report())
    asked = []
    rep = D.read_and_parse(d, "/dev/disk9", elevate=lambda: asked.append(1))
    ok(rep.state == "pass" and d.plain_reads == 1 and d.elevated_reads == 0 and asked == [], "mounted: an ordinary file read, no prompt")
    # not mounted yet: wait for the computer to mount it, still no prompt
    clock = {"t": 0.0}
    class Late(_FakeDisks):
        def read_report(self, i):
            self.mounted = self.plain_reads >= 3
            return super().read_report(i)
    d = Late(report=_report())
    rep = D.read_and_parse(d, "/dev/disk9", elevate=lambda: asked.append(1), wait=20.0, now=lambda: clock["t"],
                           sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
    ok(rep.state == "pass" and d.elevated_reads == 0 and asked == [] and clock["t"] == 3.0, "mounted a little later: waited for, no prompt")
    # never mounted: ONE elevated read, announced first
    clock["t"] = 0.0
    d = _FakeDisks(report=_report(sound="fail"), mounted=False)
    rep = D.read_and_parse(d, "/dev/disk9", elevate=lambda: asked.append(d.elevated_reads), wait=20.0, now=lambda: clock["t"],
                           sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
    ok(rep.state == "partial" and d.elevated_reads == 1 and asked == [0], "not mounted: the reason is given BEFORE the one elevated read")
    ok(clock["t"] >= 20.0 and D.MOUNT_WAIT_S == 20.0, "and only after giving the computer time to mount it")
    class Wrong(_FakeDisks):
        def read_report_elevated(self, i):
            self.elevated_reads += 1; return b"\x00" * D.REPORT_SIZE
    d = Wrong(report=_report(), mounted=False)
    try:
        D.read_and_parse(d, "/dev/disk9"); ok(False, "must be refused")
    except D.ReportUnreadable:
        ok(d.elevated_reads == 1, "a disk without the header is refused, and not read a second time")


# --------------------------------------------------------------------------- the three providers
class _Runner:
    """Stands in for diagnose._run: answers by the command's first words, records every call."""
    def __init__(self, answers): self.answers, self.calls = answers, []
    def __call__(self, argv, timeout=30, text=False):
        self.calls.append(list(argv))
        for key, val in self.answers:
            if list(argv[:len(key)]) == list(key):
                out = val(argv) if callable(val) else val
                return out.decode("utf-8", "replace") if text and isinstance(out, bytes) else out
        return "" if text else b""


def _mounted_volume(work, text, name="MX5REPORT"):
    vol = os.path.join(work, name); os.makedirs(vol, exist_ok=True)
    open(os.path.join(vol, "REPORT.TXT"), "wb").write(fatimg.read_report(fatimg.template(text)))
    return vol


def test_macos_disks():
    work = tempfile.mkdtemp(prefix="hrtest-mac-")
    try:
        vol = _mounted_volume(work, _report())
        state = {"mount": vol}
        listing = lambda a: plistlib.dumps({
            "WholeDisks": ["disk4", "disk9"],
            "AllDisksAndPartitions": [
                {"DeviceIdentifier": "disk4", "Size": 32000000000, "Partitions": [{"DeviceIdentifier": "disk4s1", "VolumeName": "My Stick", "MountPoint": "/Volumes/My Stick"}]},
                {"DeviceIdentifier": "disk9", "Size": 1048576, "Partitions": [dict({"DeviceIdentifier": "disk9s1", "VolumeName": "MX5REPORT"},
                                                                                    **({"MountPoint": state["mount"]} if state["mount"] else {}))]}]})
        info = {"disk4": {"Size": 32000000000, "Internal": False, "BusProtocol": "USB", "RemovableMediaOrExternal": True},
                "disk9": {"Size": 1048576, "Internal": False, "BusProtocol": "USB", "RemovableMediaOrExternal": True},
                "disk9s1": {"MountPoint": vol}}
        ioreg = plistlib.dumps([{"idVendor": 0x0781, "idProduct": 0x5581, "USB Serial Number": "4C530001230412345678", "IORegistryEntryChildren": [
                                    {"IORegistryEntryChildren": [{"BSD Name": "disk4"}]}]},
                                {"idVendor": 0x0763, "idProduct": 0x5017, "USB Serial Number": "HR0123456789", "IORegistryEntryChildren": [
                                    {"IORegistryEntryChildren": [{"BSD Name": "disk5"}, {"BSD Name": "disk9"}]}]}])
        run = _Runner([(("diskutil", "list"), listing), (("diskutil", "info"), lambda a: plistlib.dumps(info.get(a[-1].replace("/dev/", ""), {}))),
                       (("ioreg",), ioreg), (("diskutil", "mount"), lambda a: state.__setitem__("mount", vol) or b"")])
        m = D.MacDisks(run=run)
        c = {x["id"]: x for x in m.candidates()}
        ok(set(c) == {"/dev/disk4", "/dev/disk9"}, f"both external disks are listed: {set(c)}")
        ok(D._qualifies(c["/dev/disk9"]) and not D._qualifies(c["/dev/disk4"]), "only the 1 MiB MX5REPORT disk qualifies")
        ok(c["/dev/disk9"]["vidpid"] == "0763:5017" and c["/dev/disk4"]["vidpid"] == "0781:5581", "VID:PID from the IORegistry")
        ok("HR0123456789" not in json.dumps(c) and "4C53" not in json.dumps(c) and "serial" not in D.describe_disk(c["/dev/disk9"]).lower(),
           "no serial number is carried along")
        ok(D.Report(D.report_bytes(m.read_report("/dev/disk9"))).state == "pass", "the mounted volume is read as a file")
        ok(not any(a[0] in ("sudo", "osascript") for a in run.calls), "with no administrator prompt")
        ok(m.read_report("/dev/disk4") is None, "a disk that is not the report disk gives nothing")
        # not mounted: diskutil mounts it read-only (no admin), then it is read
        state["mount"] = None; del run.calls[:]
        ok(D.Report(D.report_bytes(m.read_report("/dev/disk9"))).state == "pass", "not mounted yet: mounted read-only, then read")
        ok(["diskutil", "mount", "readOnly", "/dev/disk9s1"] in run.calls and not any(a[0] in ("sudo", "osascript") for a in run.calls),
           "by diskutil, which needs no administrator rights")
        # the fallback: one raw read, in the terminal with sudo, in the app with the Mac's own prompt
        img = fatimg.template(_report())
        run = _Runner([(("sudo", "dd"), img)])
        ok(D.MacDisks(run=run).read_report_elevated("/dev/disk9") == img and run.calls == [["sudo", "dd", "if=/dev/rdisk9", "bs=1m", "count=1"]],
           f"terminal fallback: one sudo dd of the first 1 MiB: {run.calls}")
        def osa(argv):
            script = argv[-1]
            open(re.findall(r'quoted form of "([^"]+)"', script)[0], "wb").write(img)
            return b""
        run = _Runner([(("osascript",), osa)])
        ok(D.MacDisks(gui=True, run=run).read_report_elevated("/dev/disk9") == img, "app fallback: read through the administrator prompt")
        script = run.calls[0][-1]
        ok(len(run.calls) == 1 and "with administrator privileges" in script and "if=/dev/rdisk9" in script and "count=1" in script
           and "one read; nothing is written" in script, f"one prompt, which says why: {script}")
        for bad in ("/dev/disk9; rm -rf /", "/dev/disk9s1", "disk9", "/dev/sda", ""):
            run = _Runner([])
            ok(D.MacDisks(gui=True, run=run).read_report_elevated(bad) == b"" and run.calls == [], f"an odd disk name is never run elevated: {bad!r}")

        # ---- what a real Mac says (JP's MacBook Air, macOS 26, test16): the report disk has no
        # partition table, so the volume IS the whole disk; Internal is false, the bus is USB, the
        # media cannot be written, and NOT ONE of the Removable* keys is true.
        real_info = {"BusProtocol": "USB", "Internal": False, "Ejectable": True, "Removable": False, "RemovableMedia": False, "RemovableMediaOrExternal": False,
                     "Writable": False, "WritableMedia": False, "WritableVolume": False, "WholeDisk": True, "Size": 1048576, "TotalSize": 1048576,
                     "DeviceIdentifier": "disk9", "DeviceNode": "/dev/disk9", "Content": "", "FilesystemName": "MS-DOS FAT12", "FilesystemType": "msdos",
                     "MediaName": "HeadRush MX5", "VolumeName": "MX5REPORT", "MountPoint": vol}
        def real_run(mounted=True, labelled=True, info=real_info):
            whole = {"DeviceIdentifier": "disk9", "Size": 1048576, "Content": ""}
            if labelled:
                whole["VolumeName"] = "MX5REPORT"
            if mounted:
                whole["MountPoint"] = vol
            return _Runner([(("diskutil", "list"), lambda a: plistlib.dumps({"WholeDisks": ["disk9"], "AllDisksAndPartitions": [whole]})),
                            (("diskutil", "info"), lambda a: plistlib.dumps(info if a[-1].replace("/dev/", "") == "disk9" else {})),
                            (("ioreg",), ioreg)])
        run = real_run()
        m = D.MacDisks(run=run)
        c = m.candidates()[0]
        ok(c["external"] and c["usb"] and c["readonly"] is True and c["removable"] is True, f"read-only media counts as removable on a Mac too: {c}")
        ok(D._qualifies(c) and c["volumes"] == [{"label": "MX5REPORT", "mount": vol, "dev": "/dev/disk9"}], "the real shape qualifies, and its volume is the whole disk")
        ok(D.poll_for_report(m, set(), deadline=5, now=lambda: 0.0, sleep=lambda s: None) == "/dev/disk9", "so the wait finds it")
        ok(D.Report(D.report_bytes(m.read_report("/dev/disk9"))).state == "pass" and not any(a[0] in ("sudo", "osascript") for a in run.calls),
           "and REPORT.TXT is read from where Finder mounted it, with no prompt")
        d = D.describe_disk(c)
        ok("external yes, usb yes, removable yes, read-only yes, labels: MX5REPORT; taken as the report disk" in d and "HeadRush" not in d and vol not in d, f"the log line: {d}")
        # before the label is known: read-only alone is enough
        c = D.MacDisks(run=real_run(mounted=False, labelled=False)).candidates()[0]
        ok(c["volumes"] == [] and D._verdict(c) == (True, "1 MiB, external, on USB, removable or read-only, no label yet"), "read-only, no label yet: qualifies")
        # each way of saying read-only, and none at all
        for over, want in (({"Writable": False, "WritableMedia": True}, True), ({"Writable": True, "WritableMedia": False}, True), ({"Writable": True, "WritableMedia": True}, False)):
            c = D.MacDisks(run=real_run(labelled=False, mounted=False, info=dict(real_info, **over))).candidates()[0]
            ok(c["readonly"] is want and D._qualifies(c) is want, f"{over}: read-only {want}")
        bare = {k: v for k, v in real_info.items() if k not in ("Writable", "WritableMedia", "WritableVolume")}
        c = D.MacDisks(run=real_run(labelled=False, mounted=False, info=bare)).candidates()[0]
        ok(c["readonly"] is False and not D._qualifies(c), "no read-only key at all and no label: not taken on flags alone ...")
        c = D.MacDisks(run=real_run(info=bare)).candidates()[0]
        ok(D._verdict(c) == (True, "1 MiB and labelled MX5REPORT"), "... but with the MX5REPORT label it is, whatever the flags")
        ok(D.MacDisks(run=_Runner([])).candidates() == [], "diskutil says nothing: no disks, no error")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_linux_disks():
    if sys.platform == "win32":
        # The fake sysfs has real Linux names such as "pci0000:00", and Windows does not allow
        # ":" in a file name. The Linux disk provider never runs on Windows; the macOS and Linux
        # legs run this test.
        print("     SKIP (Windows): the fake Linux sysfs uses names with ':', which Windows does not allow")
        return
    work = tempfile.mkdtemp(prefix="hrtest-linux-")
    try:
        vol = _mounted_volume(work, _report(sound="fail"))
        sysfs = os.path.join(work, "sys")
        usbdev = os.path.join(sysfs, "devices/pci0000:00/usb1/1-2")
        blk = os.path.join(usbdev, "1-2:1.0/host6/target6:0:0/6:0:0:1")
        os.makedirs(os.path.join(blk, "block/sdz")); os.makedirs(os.path.join(sysfs, "block/sdz"))
        os.symlink(blk, os.path.join(sysfs, "block/sdz/device")) if os.name != "nt" else None
        open(os.path.join(usbdev, "idVendor"), "w").write("0763\n"); open(os.path.join(usbdev, "idProduct"), "w").write("5017\n")
        open(os.path.join(usbdev, "serial"), "w").write("HR0123456789\n")
        state = {"mount": vol}
        def lsblk(argv):
            return json.dumps({"blockdevices": [
                {"name": "nvme0n1", "size": "512110190592", "tran": "nvme", "rm": False, "ro": False, "type": "disk", "label": None, "mountpoint": None,
                 "children": [{"name": "nvme0n1p2", "size": "511000000000", "type": "part", "label": None, "mountpoint": "/"}]},
                {"name": "sdy", "size": 7818182656, "tran": "usb", "rm": True, "ro": True, "type": "disk", "label": None, "mountpoint": None},
                {"name": "sdz", "size": 1048576, "tran": "usb", "rm": True, "ro": True, "type": "disk", "label": None, "mountpoint": None,
                 "children": [{"name": "sdz1", "size": 1044480, "type": "part", "label": "MX5REPORT", "mountpoint": state["mount"]}]},
                {"name": "loop0", "size": 1048576, "tran": None, "rm": False, "ro": True, "type": "loop", "label": None, "mountpoint": None}]}).encode()
        run = _Runner([(("lsblk",), lsblk)])
        l = D.LinuxDisks(run=run, sysfs=sysfs)
        c = {x["id"]: x for x in l.candidates()}
        ok(set(c) == {"/dev/nvme0n1", "/dev/sdy", "/dev/sdz"}, f"disks only: {set(c)}")
        ok([i for i in c if D._qualifies(c[i])] == ["/dev/sdz"], "only the 1 MiB USB disk labelled MX5REPORT qualifies")
        if os.name != "nt":
            ok(c["/dev/sdz"]["vidpid"] == "0763:5017" and c["/dev/sdy"]["vidpid"] is None, f"VID:PID from sysfs: {c['/dev/sdz']['vidpid']}")
        ok("HR0123456789" not in json.dumps(c), "the serial next to it in sysfs is not read")
        ok(D.Report(D.report_bytes(l.read_report("/dev/sdz"))).state == "partial", "a desktop mounted it: read as a file")
        ok(all(a[0] == "lsblk" for a in run.calls), "nothing but lsblk was run")
        # not mounted, and the disk itself may not be read by this user: udisks mounts it (no password on a desktop)
        state["mount"] = None
        run = _Runner([(("lsblk",), lsblk), (("udisksctl", "mount", "-b", "/dev/sdz1"), f"Mounted /dev/sdz1 at {vol}\n".encode())])
        l = D.LinuxDisks(run=run, sysfs=sysfs)
        if not os.path.exists("/dev/sdz"):
            ok(D.Report(D.report_bytes(l.read_report("/dev/sdz"))).state == "partial", "not mounted: udisks mounts it read-only, then it is read")
            u = [a for a in run.calls if a[0] == "udisksctl"]
            ok(u == [["udisksctl", "mount", "-b", "/dev/sdz1", "-o", "ro", "--no-user-interaction"]], f"read-only, and never asking: {u}")
            ok(D.LinuxDisks(run=_Runner([(("lsblk",), lsblk)]), sysfs=sysfs).read_report("/dev/sdz") is None, "no udisks: nothing, without elevation")
        img = fatimg.template(_report())
        for gui, tool in ((False, "sudo"), (True, "pkexec")):
            run = _Runner([((tool, "dd"), img)])
            ok(D.LinuxDisks(gui=gui, run=run).read_report_elevated("/dev/sdz") == img and run.calls == [[tool, "dd", "if=/dev/sdz", "bs=1M", "count=1"]],
               f"the fallback {'in the app' if gui else 'in a terminal'}: one {tool} dd of the first 1 MiB")
        for bad in ("/dev/sdz; reboot", "/dev/disk/by-id/x", "sdz", "/dev/../etc/shadow", ""):
            run = _Runner([])
            ok(D.LinuxDisks(run=run).read_report_elevated(bad) == b"" and run.calls == [], f"an odd disk name is never run elevated: {bad!r}")
        ok(D.LinuxDisks(run=_Runner([(("lsblk",), b"not json")])).candidates() == [], "lsblk output that cannot be read: no disks, no error")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_windows_disks():
    work = tempfile.mkdtemp(prefix="hrtest-win-")
    saved = D._windows_run_elevated
    try:
        # a volume with no drive letter is read by its volume path; here that path is a folder
        vol = os.path.join(work, "Volume{1234}")
        if os.name == "nt":
            _mounted_volume(work, _report(), name="Volume{1234}")
        else:                                                   # the provider joins with a back slash, as Windows needs
            open(vol + "\\REPORT.TXT", "wb").write(fatimg.read_report(fatimg.template(_report())))
        disks = [
            {"number": 0, "size": "512110190592", "bus": "NVMe", "readonly": False, "boot": True, "system": True, "vidpid": "",
             "volumes": [{"label": "Windows", "fs": "NTFS", "letter": "C", "path": "\\\\?\\Volume{aaaa}\\"}]},
            {"number": 1, "size": "32000000000", "bus": "USB", "readonly": False, "boot": False, "system": False, "vidpid": "0781:5581",
             "volumes": {"label": "My Stick", "fs": "exFAT", "letter": "E", "path": "\\\\?\\Volume{bbbb}\\"}},      # one volume: PowerShell 5 unwraps the list
            {"number": 2, "size": "7818182656", "bus": "USB", "readonly": True, "boot": False, "system": False, "vidpid": "0763:5017", "volumes": []},
            {"number": 3, "size": "1048576", "bus": "USB", "readonly": True, "boot": False, "system": False, "vidpid": "0763:5017",
             "volumes": [{"label": "MX5REPORT", "fs": "FAT", "letter": "", "path": vol}]},
            {"number": 4, "size": "1048576", "bus": "SATA", "readonly": True, "boot": False, "system": False, "vidpid": "", "volumes": []},
            {"number": 5, "size": "1048576", "bus": "USB", "readonly": False, "boot": False, "system": True, "vidpid": "", "volumes": []},
        ]
        run = _Runner([(("powershell.exe",), lambda a: json.dumps(disks).encode())])
        w = D.WindowsDisks(run=run)
        c = {x["id"]: x for x in w.candidates()}
        ok(set(c) == {f"\\\\.\\PhysicalDrive{n}" for n in range(6)}, f"every disk is listed: {sorted(c)}")
        ok([i for i in c if D._qualifies(c[i])] == ["\\\\.\\PhysicalDrive3"],
           "only the 1 MiB USB disk labelled MX5REPORT qualifies (not the SATA one, not a system disk)")
        ok(c["\\\\.\\PhysicalDrive3"]["vidpid"] == "0763:5017" and c["\\\\.\\PhysicalDrive1"]["volumes"][0]["mount"] == "E:\\", "VID:PID and drive letters")
        ps = run.calls[0]
        ok(ps[:5] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"] and "Get-Disk" in ps[-1]
           and "RunAs" not in ps[-1] and "Set-" not in ps[-1] and "Format" not in ps[-1] and "Clear-" not in ps[-1] and "Initialize" not in ps[-1],
           "one PowerShell listing, without administrator rights, that changes nothing")
        ok("VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})" in D._WINDOWS_DISKS_PS and "vidpid = $vp" in D._WINDOWS_DISKS_PS and "$par" not in
           D._WINDOWS_DISKS_PS.split("$out +=")[1], "only VID:PID leaves PowerShell, never the device's instance ID")
        ok(D.Report(D.report_bytes(w.read_report("\\\\.\\PhysicalDrive3"))).state == "pass", "the volume is read as a file, by its volume path")
        ok(w.read_report("\\\\.\\PhysicalDrive2") is None and w.read_report("\\\\.\\PhysicalDrive1") is None, "other disks give nothing")
        one = D.WindowsDisks(run=_Runner([(("powershell.exe",), json.dumps(disks[3]).encode())])).candidates()
        ok(len(one) == 1 and D._qualifies(one[0]), "a single disk (PowerShell 5 unwraps the list) is still read")
        ok(D.WindowsDisks(run=_Runner([(("powershell.exe",), b"Get-Disk : not recognized")])).candidates() == [], "unreadable output: no disks, no error")
        # the fallback: this same program, started once through Windows' own prompt, for one read
        img = fatimg.template(_report())
        started = []
        def fake_elevated(argv, timeout_ms=300000):
            started.append(list(argv)); open(argv[-1], "wb").write(img); return True
        D._windows_run_elevated = fake_elevated
        ok(w.read_report_elevated("\\\\.\\PhysicalDrive3") == img and len(started) == 1, "one elevated start")
        ok(started[0][:-1] == D._self_command() + ["read-report-disk", "\\\\.\\PhysicalDrive3"] and not os.path.exists(started[0][-1]),
           f"of this program's own read-report-disk, and its temp file is removed: {started[0][:-1]}")
        for bad in ("\\\\.\\PhysicalDrive3 & format c:", "\\\\.\\C:", "C:\\", "PhysicalDrive3", ""):
            n = len(started)
            ok(w.read_report_elevated(bad) == b"" and len(started) == n, f"an odd disk name is never run elevated: {bad!r}")
        ok("Do you want to allow" in w.elevation_words, "the words say which Windows prompt to expect")
        ok(w.notes and all(n.startswith("Windows, report disk: ") for n in w.notes) and "read of the disk's own volume, by its volume path: ok" in " ".join(w.notes),
           f"what Windows said is kept for the log: {w.notes[:1]}")

        # ---- JP's Windows: the partition chain came back
        # empty, but Windows mounted the volume and Get-Volume has it (here with a drive letter
        # that is really a folder, and once with a volume path only)
        def listing(report_volumes, chain=()):
            d = [dict(x) for x in disks]
            d[3] = dict(d[3], volumes=list(chain), partitions=0)
            return json.dumps({"disks": d, "report_volumes": report_volumes}).encode()
        good = {"label": "MX5REPORT", "fs": "FAT", "letter": "", "path": vol, "size": "1009152"}
        for shape, rv in (("a list", [good]), ("one volume, unwrapped by PowerShell 5", good)):
            w2 = D.WindowsDisks(run=_Runner([(("powershell.exe",), listing(rv))]))
            c2 = {x["id"]: x for x in w2.candidates()}
            ok(D._qualifies(c2["\\\\.\\PhysicalDrive3"]) and c2["\\\\.\\PhysicalDrive3"]["volumes"] == [] and c2["\\\\.\\PhysicalDrive3"]["partitions"] == 0,
               f"{shape}: the disk still qualifies, with no partition and no volume in the chain")
            data = w2.read_report("\\\\.\\PhysicalDrive3")
            ok(data is not None and D.Report(D.report_bytes(data)).state == "pass", f"{shape}: the report is read from the volume Get-Volume gave, without elevation")
            note = w2.notes[-1]
            ok(note == "Windows, report disk: partitions: 0, volumes through them: 0, labels: []; volumes labelled MX5REPORT found directly: 1, of the report's size: 1, "
               f"drive letter: no; read of the volume labelled MX5REPORT, by its volume path: ok, {len(data)} bytes", f"and the log line says how: {note}")
            ok("Volume{" not in note and work not in note and "1234" not in note, "the log line has no path and no volume ID")
        ok("Get-Volume | Where-Object { $_.FileSystemLabel -eq 'MX5REPORT' }" in D._WINDOWS_DISKS_PS and "report_volumes = @($rv)" in D._WINDOWS_DISKS_PS
           and "partitions = [int]$np" in D._WINDOWS_DISKS_PS, "the same one PowerShell listing asks Get-Volume for the label directly")
        ok(D.REPORT_VOLUME_MIN <= 1009152 <= D.REPORT_VOLUME_MAX and D.REPORT_VOLUME_MAX == 2 * D.REPORT_SIZE, "\"about 1 MiB\" is half to twice the report disk's size")
        # by its drive letter
        if os.name != "nt":
            letter_dir = "Q:"                                       # on this system "Q:\\REPORT.TXT" is just a file name in the current folder
            cwd = os.getcwd(); os.chdir(work)
            try:
                open("Q:\\REPORT.TXT", "wb").write(fatimg.read_report(fatimg.template(_report())))
                w3 = D.WindowsDisks(run=_Runner([(("powershell.exe",), listing([dict(good, letter="Q", path="\\\\?\\Volume{cccc}\\")]))]))
                ok(D.Report(D.report_bytes(w3.read_report("\\\\.\\PhysicalDrive3"))).state == "pass" and "drive letter: yes; read of the volume labelled MX5REPORT, by its drive letter: ok" in w3.notes[-1],
                   f"with a drive letter it is read by the letter: {w3.notes[-1]}")
                ok("cccc" not in w3.notes[-1] and "Q:" not in w3.notes[-1], "and neither the letter nor the volume ID is logged")
            finally:
                os.chdir(cwd)
        # a volume that only has the label: wrong size, or not the report inside, or unreadable
        big = dict(good, size="32000000000")
        w4 = D.WindowsDisks(run=_Runner([(("powershell.exe",), listing([big]))]))
        ok(w4.read_report("\\\\.\\PhysicalDrive3") is None and "found directly: 1, of the report's size: 0" in w4.notes[-1] and "no mounted report volume to read" in w4.notes[-1],
           f"a big volume that merely has the label is not read: {w4.notes[-1]}")
        other = os.path.join(work, "Volume{9999}")
        open(other + "\\REPORT.TXT", "wb").write(b"my own notes, not the report\n") if os.name != "nt" else _mounted_volume(work, b"my own notes, not the report\n", name="Volume{9999}")
        w5 = D.WindowsDisks(run=_Runner([(("powershell.exe",), listing([dict(good, path=other)]))]))
        ok(w5.read_report("\\\\.\\PhysicalDrive3") is None and "bytes that are not the report" in w5.notes[-1], f"a REPORT.TXT that is not the report is not taken: {w5.notes[-1]}")
        gone = dict(good, path=os.path.join(work, "Volume{no-such}"))
        w6 = D.WindowsDisks(run=_Runner([(("powershell.exe",), listing([gone]))]))
        ok(w6.read_report("\\\\.\\PhysicalDrive3") is None and re.search(r"by its volume path: error (FileNotFoundError|NotADirectoryError|OSError) \d+$", w6.notes[-1]),
           f"a read error explains itself, by kind and number only: {w6.notes[-1]}")
        ok("no-such" not in w6.notes[-1] and work not in w6.notes[-1], "without the path")
        for _ in range(5):
            w6.read_report("\\\\.\\PhysicalDrive3")
        ok(len(w6.notes) == 1, "asked again while waiting, the same answer is noted once")
        # nothing at all from Get-Volume either: says so, and the flow falls back to the elevated read
        w7 = D.WindowsDisks(run=_Runner([(("powershell.exe",), listing([]))]))
        ok(w7.read_report("\\\\.\\PhysicalDrive3") is None and w7.notes[-1] == "Windows, report disk: partitions: 0, volumes through them: 0, labels: []; "
           "volumes labelled MX5REPORT found directly: 0, of the report's size: 0, drive letter: no; no mounted report volume to read", f"nothing mounted: {w7.notes[-1]}")
        # another disk's volume labels are never written out
        w8 = D.WindowsDisks(run=_Runner([(("powershell.exe",), listing([good]))]))
        w8.read_report("\\\\.\\PhysicalDrive1")
        ok("My Stick" not in " ".join(w8.notes) and "labels: ['other']" in w8.notes[-1], f"a label that is not the report's is logged as \"other\": {w8.notes[-1]}")
    finally:
        D._windows_run_elevated = saved
        shutil.rmtree(work, ignore_errors=True)


def test_the_one_elevated_command_reads_one_mebibyte_of_a_report_disk_and_nothing_else():
    work = tempfile.mkdtemp(prefix="hrtest-rrd-")
    real_open = open
    try:
        good = os.path.join(work, "good.bin"); real_open(good, "wb").write(fatimg.template(_report()) + b"MORE" * 1000)
        other = os.path.join(work, "other.bin"); real_open(other, "wb").write(os.urandom(2 * 1048576))
        opened = []
        def fake_open(path, mode="r", *a, **k):
            if isinstance(path, str) and path.startswith("\\\\.\\PhysicalDrive"):
                opened.append((path, mode))
                path = {"7": good, "8": other}.get(path[-1], os.path.join(work, "missing"))
            return real_open(path, mode, *a, **k)
        D.open = fake_open
        out = os.path.join(work, "out.bin")
        ok(D.read_report_disk(["\\\\.\\PhysicalDrive7", out]) == 0 and real_open(out, "rb").read() == fatimg.template(_report()),
           "the report disk: exactly its first 1 MiB is copied")
        ok(opened == [("\\\\.\\PhysicalDrive7", "rb")], f"opened read-only: {opened}")
        out2 = os.path.join(work, "out2.bin")
        ok(D.read_report_disk(["\\\\.\\PhysicalDrive8", out2]) == 1 and not os.path.exists(out2), "any other disk: nothing is kept")
        ok(D.read_report_disk(["\\\\.\\PhysicalDrive9", out2]) == 1 and not os.path.exists(out2), "a disk that cannot be opened: an error code, no file")
        n = len(opened)
        for bad in (["C:\\Users\\x\\file", out2], ["\\\\.\\PhysicalDrive7\\..\\x", out2], ["/dev/sda", out2], ["\\\\.\\PhysicalDrive7"], [],
                    ["\\\\.\\PhysicalDrive7", out2, "extra"]):
            ok(D.read_report_disk(bad) == 2 and len(opened) == n and not os.path.exists(out2), f"refused without opening anything: {bad}")
        from hrpatch import cli
        ok(cli.main(["read-report-disk", "/dev/sda", out2]) == 2, "reachable from the command line, with the same rules")
    finally:
        if "open" in D.__dict__:
            del D.open
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- the whole flow
class _Home:
    def __init__(self, *homes): self.homes = homes
    def __enter__(self):
        self.saved = S._default; S._default = S.Sanitizer(homes=list(self.homes))
    def __exit__(self, *exc):
        S._default = self.saved


class _Flow:
    """with _Flow() as f: the check as the app (or a terminal) runs it, with test_desktop's simulated
    MX5 over the libusb route. Stood in for: the two HeadRush files, the long builds (the smoke test
    and the build tests do those for real) and the computer's disks. The tools check, the wait for
    the MX5, the unlock-code read, FLASH and the flash gates stay real."""
    NAMES = ("_get_both_installers", "_get_installer", "_build_or_reuse", "_check_free_space", "_stock_reference", "_stock_image_for")
    def __enter__(self):
        self.route = TD._LibusbRoute(); self.work = self.route.__enter__()
        self.saved = {k: getattr(A, k) for k in self.NAMES}
        self.saved_d = (D._default_disks, D.POLL_DEADLINE_S, D.MOUNT_WAIT_S)
        w = self.work
        self.img = os.path.join(w, "diag.img.rootfs.img"); TD._small_ext4(self.img)
        self.live = os.path.join(w, "live.img.rootfs.img"); TD._small_ext4(self.live, blocks="3072")
        self.stock = os.path.join(w, "stock.img"); TD._small_ext4(self.stock, blocks="4096")
        mx5file = os.path.join(w, "mx5.bin"); open(mx5file, "wb").write(b"pad" + TD._TEST_UNLOCK + b"pad")
        flexfile = os.path.join(w, "flex.bin"); open(flexfile, "wb").write(b"flex")
        self.built = []
        def build(ui, flex, mx5, bd, mode):
            self.built.append(mode)
            p = self.img if mode == "diag" else self.live
            return p, R.sha256_file(p), os.path.getsize(p)
        A._check_free_space = lambda *a, **k: None
        A._get_both_installers = lambda ui: (flexfile, mx5file)
        A._get_installer = lambda ui, want, prompt: (mx5file, None)
        A._build_or_reuse = build
        A._stock_reference = lambda ui, mx5: (R.sha256_file(self.stock), os.path.getsize(self.stock))
        A._stock_image_for = lambda mx5, bd: self.stock
        D.MOUNT_WAIT_S = 0.0
        self.reports = os.path.join(w, "Desktop"); os.makedirs(self.reports)
        return self
    def __exit__(self, *exc):
        for k, v in self.saved.items(): setattr(A, k, v)
        D._default_disks, D.POLL_DEADLINE_S, D.MOUNT_WAIT_S = self.saved_d
        return self.route.__exit__(*exc)

    def run(self, answers, *, report=_report(), mounted=True, in_app=True, deadline=300.0, extra=(), dev=None, disks=None):
        self.dev = dev or TD.FakeMX5(); TD._FakeUsb.plugged = [self.dev]
        self.disks = disks or _FakeDisks(self.dev, report, mounted, extra)
        D._default_disks = lambda gui=False: self.disks
        D.POLL_DEADLINE_S = deadline
        del self.built[:]
        bdir = os.path.join(self.work, "build"); args = ["--build-dir", bdir, "--report-dir", self.reports]
        for n in os.listdir(self.reports): os.unlink(os.path.join(self.reports, n))
        if in_app:
            rc, ev = TD._run_app_flow(A.diagnose, args, answers)
            text = "\n".join(e.get("text", "") for e in ev if e["event"] in ("say", "prompt"))
        else:
            import test_roundtrip as T
            out = io.StringIO(); ev = []
            sys.stdin = T._FakeIn("".join(a + "\n" for a in answers)); sys.stdout = out
            try: rc = A.diagnose(args)
            finally: sys.stdout = sys.__stdout__; sys.stdin = sys.__stdin__
            text = out.getvalue()
        logs = os.path.join(bdir, "logs")
        self.log = open(os.path.join(logs, sorted(os.listdir(logs))[-1]), encoding="utf-8").read()
        return rc, ev, text

    def saved_reports(self):
        return [os.path.join(self.reports, n) for n in sorted(os.listdir(self.reports))]


def _prompts(ev):
    return [e for e in ev if e["event"] == "prompt"]

def _sequence(ev):
    """The screen sequence, reduced to what the window acts on."""
    seq = []
    for e in ev:
        if e["event"] == "prompt":
            seq.append(("prompt", e.get("kind"), tuple(e.get("accept") or ()) or e.get("word")))
        elif e["event"] == "critical":
            seq.append(("critical", e["on"]))
        elif e["event"] in ("hello", "file"):
            seq.append((e["event"],))
    return seq


def test_app_check_that_passes_then_save_and_go_back():
    """The JSON-lines sequence of the whole new flow in the app."""
    with _Flow() as f, _Home(r"C:\Users\Some One"):
        personal = ("\n=== kernel command line (serials masked) ===\nconsole=ttyS2 androidboot.serialno=HR0123456789\n"
                    "loaded from C:\\Users\\Some One\\AppData\\x and USB\\VID_046D&PID_08E5\\5A3B2C1D\n")
        rc, ev, text = f.run(["TEST", D.SAVE_WORD, D.RESTORE_WORD, "FLASH"], report=_report(extra=personal))
        ok(rc == 0, "the check, a save and the way back all finish:\n" + text[-2500:])
        ok(_sequence(ev) == [
            ("hello",),
            ("prompt", "exact", "TEST"), ("critical", True), ("critical", False),
            ("prompt", "word", (D.INSTALL_WORD, D.RESTORE_WORD, D.SAVE_WORD)),
            ("file",),
            ("prompt", "word", (D.INSTALL_WORD, D.RESTORE_WORD)),
            ("prompt", "exact", "FLASH"), ("critical", True)], f"the screen sequence: {_sequence(ev)}")
        ok(ev[0]["flow"] == "diagnose", "hello names the flow")
        ok(f.built == ["diag"], f"only the check system was built: {f.built}")
        ok(f.dev.verbs().count("flash") == 2 and f.dev.flashed == ("rootfs", open(f.stock, "rb").read()),
           "two writes, each to rootfs only: the check system, then the original firmware")
        ok(f.disks.plain_reads == 1 and f.disks.elevated_reads == 0 and "administrator" not in text, "the report was read with no administrator prompt")
        # what the screen said, in order
        want = ["Install Hardware Test", NOTICE, "1 of 3 - Your HeadRush updaters", "2 of 3 - Building the test system",
                "3 of 3 - Install the hardware test", NOTICE,
                "Type TEST to install the hardware test: ", "The MX5 is running the hardware test and will stay on its loading screen.",
                "The report can take up to five minutes. Keep it plugged in.", "Reading the report ... done", "Results:",
                "Screen    OK", "Graphics  OK", "Sound     OK", "Controls  OK",
                "board_name: az01 (original)", "board: AZ05B rev 2", "env keys: same as the tested unit",
                "internal storage running as: 9 (mmc HS200)", "data drive: 7.0 GB, 5.0 GB free",
                "Everything the MX5 needs for Flex Prime is there. You're good to install.", "What next? ", "Report saved.",
                "with your user name and any serial numbers removed", "What next? ", "Put the MX5 back into update mode:",
                "Type FLASH to restore: ", "Finished! Your MX5 is restarting with the original firmware."]
        text_flat = text
        text = " ".join(text.split())
        at = 0
        for w in want:
            w = " ".join(w.split())
            i = text.find(w, at)
            ok(i >= 0, f"the screen says, in this order: {w!r}\n" + text[at:at + 1200])
            at = i + len(w)
        text = text_flat
        ok("FLASH" not in text[:text.index("What next?")] and "check" not in text.lower().replace("checking", ""),
           "before the write the word is TEST, never FLASH; and it is never called a check")
        ok(TD._terminal_words_in(ev) == [], f"no terminal-only wording: {TD._terminal_words_in(ev)}")
        ok(TD._TEST_UNLOCK.decode() not in json.dumps(ev), "the unlock code never appears on the wire")
        ok("format" not in text.lower() or "click Cancel" in text, "no talk of formatting except the Windows pop-up advice")
        # the saved file: the sanitized report plus the log, and the app is told where it is
        files = f.saved_reports()
        fe = [e for e in ev if e["event"] == "file"]
        ok(len(files) == 1 and re.fullmatch(r"MX5-flex hardware test report \d{4}-\d\d-\d\d \d{6}\.txt", os.path.basename(files[0])), f"one report file: {files}")
        ok(fe == [{"v": 1, "event": "file", "path": files[0], "what": "report"}], f"the file event carries its real path, for the window to reveal: {fe}")
        ok(os.path.basename(files[0]) in text, "and the screen says where it is")
        saved = open(files[0], encoding="utf-8").read()
        ok(saved.startswith("MX5-flex hardware test report\n") and "Result: pass" in saved and "  board: AZ05B rev 2" in saved
           and "  board_name: az01 (original)" in saved and "  env keys: same as the tested unit" in saved and "  raw info: mmc-hs200-1_8v present on /dwmmc@ff0f0000" in saved, "it opens with the summary")
        ok("=== the MX5's report ===" in saved and "result screen=pass" in saved and "=== the log of this run ===" in saved
           and "$ fastboot" in saved and "report wait:" in saved, "then the MX5's report and the log of this run")
        for where, t in (("the saved file", saved), ("the log", f.log), ("the screen", text)):
            ok("HR0123456789" not in t and "Some One" not in t and "5A3B2C1D" not in t and TD._TEST_UNLOCK.decode() not in t,
               f"{where}: no serial, no user name, no other device's ID")
        ok("androidboot.serialno=<id>" in saved and "%USERPROFILE%\\AppData\\x" in saved and "USB\\VID_046D&PID_08E5\\<id>" in saved,
           "the report went through the sanitizer (VID and PID kept)")
        ok("=== diagnostic report ===" in f.log and "=== end of diagnostic report ===" in f.log and "androidboot.serialno=<id>" in f.log, "the report in the log did too")
        ok(f.log.count("result screen=pass") == 1 and saved.count("result screen=pass") == 1 and saved.count("=== end of Stage 1 probe ===") == 1,
           "the saved file holds the MX5's report ONCE (the log's copy is left out there)")
        ok("=== diagnostic report ===" not in saved and "(the MX5's report: see the section above)" in saved.split("=== the log of this run ===")[1]
           and saved.index("=== the MX5's report ===") < saved.index("result screen=pass") < saved.index("=== the log of this run ==="),
           "the log section points at the report's own section")
        ok("$ fastboot" in saved.split("=== the log of this run ===")[1] and "report wait:" in saved.split("(the MX5's report: see the section above)")[0],
           "and the log lines before and after the report are all still there")
        ok("the report disk as this computer saw it: one volume" in f.log and "the report disk as this computer saw it" in saved, "what the system said about the report disk is logged")
        ok(re.search(r"report wait: \d+ s of at most 300 s; 1 disk change\(s\)", f.log) and "appeared: USB disk, VID:PID 0763:5017, 1048576 bytes" in f.log,
           "the log holds how long the wait was and which disk appeared, by VID:PID")


def test_app_check_that_passes_then_install():
    with _Flow() as f:
        rc, ev, text = f.run(["TEST", D.INSTALL_WORD, "FLASH"])
        ok(rc == 0 and f.built == ["diag", "live"], f"Install Flex Prime builds the firmware and installs it: {f.built}\n" + text[-800:])
        ok(f.dev.verbs().count("flash") == 2 and f.dev.flashed == ("rootfs", open(f.live, "rb").read()), "the second write is the Flex Prime firmware")
        ok("Type FLASH to install: " in text and "Finished! Your MX5 is restarting into Flex Prime." in text
           and "To go back to the original firmware, choose Revert." in text, "the install's own ending")
        ok(text.index("Put the MX5 back into update mode:") > text.index("What next? "), "update mode is asked for after the choice")
        # not FLASH at the second prompt: nothing more is written, and the user is told where the MX5 is
        rc, ev, text = f.run(["TEST", D.RESTORE_WORD, "flash"])
        ok(rc == 1 and f.dev.verbs().count("flash") == 1, "not FLASH: no second write")
        ok("That wasn't FLASH, so nothing was restored." in text and "Your MX5 is still on the temporary test system." in text
           and "Choose Revert to go back to the original firmware," in text, "and the MX5 is not left there without saying how to leave")
        # not FLASH at the first prompt: nothing at all
        for wrong in ("nope", "FLASH", "test", "TEST "[:5] + "x"):
            rc, ev, text = f.run([wrong])
            ok(rc == 1 and f.dev.flashed is None and "oem" not in f.dev.verbs() and "That wasn't TEST, so nothing was changed." in text
               and "Choose Install Hardware Test again" in text and "still on the temporary" not in text,
               f"the confirmation word is TEST, exactly; {wrong!r} writes nothing")


def test_app_check_that_fails_a_part_never_offers_the_install():
    with _Flow() as f:
        rc, ev, text = f.run(["TEST", D.RESTORE_WORD, "FLASH"], report=_report(sound="fail", controls="fail", board="az01b", hs200="no", pcb="AZ05 rev 1"))
        ok(rc == 0, "ends with the original firmware back:\n" + text[-800:])
        nxt = [p for p in _prompts(ev) if p.get("kind") == "word"]
        ok([p["accept"] for p in nxt] == [[D.RESTORE_WORD, D.SAVE_WORD]], f"only Go back and Save are offered: {[p['accept'] for p in nxt]}")
        ok("Sound     not found" in text and "Controls  not found" in text and "Screen    OK" in text, "pass/fail for each part")
        ok("board: AZ05 rev 1" in text and "board_name: az01b (revised)" in text and "overlay" not in text, "the board lines")
        ok("Flex Prime did not find this MX5's sound and controls, so it would not work properly on it." in text
           and "Please save the report and share it, then go back to the original firmware." in text, "a plain-language verdict")
        ok("good to install" not in text and D.INSTALL_WORD not in text, "Install Flex Prime is not mentioned")
        ok(f.built == ["diag"], "nothing else was built")
        # the placeholder came back (the probe never finished): not shown as four failures
        rc, ev, text = f.run(["TEST", D.RESTORE_WORD, "FLASH"], report=fatimg.PLACEHOLDER)
        ok("The test didn't finish in time, so I can't tell you the results yet." in text and "not found" not in text and "Results:" not in text,
           "a timed-out report is said to be that")
        ok([p["accept"] for p in _prompts(ev) if p.get("kind") == "word"] == [[D.RESTORE_WORD, D.SAVE_WORD]], "and the install is not offered")
        # a disk that qualified but does not hold the report
        class Bad(_FakeDisks):
            def read_report(self, i): return b"\x00" * 4096
        dev = TD.FakeMX5()
        rc, ev, text = f.run(["TEST", D.RESTORE_WORD, "FLASH"], dev=dev, disks=Bad(dev, _report()))
        ok(rc == 0 and "A report disk appeared, but I couldn't read the report from it." in text and "Results:" not in text
           and [p["accept"] for p in _prompts(ev) if p.get("kind") == "word"] == [[D.RESTORE_WORD, D.SAVE_WORD]],
           "a disk without the header is never shown as a result")


def test_no_report_is_a_result_and_goes_straight_to_revert():
    with _Flow() as f:
        emmc = _disk("/dev/disk5", size=7818182656, volumes=[])
        rc, ev, text = f.run(["TEST", D.SAVE_WORD, D.RESTORE_WORD, "FLASH"], report=None, deadline=0.0, extra=[emmc])
        ok(rc == 0, "the flow still ends with the original firmware back:\n" + text[-1500:])
        ok("Your MX5 didn't start the Flex Prime system far enough to report: this points at the start-up core (kernel) or the hardware "
           "description, not the app." in " ".join(text.split()), "the sentence, word for word")
        ok("No report came back." in text and "That is a result too" in text and "The next step is to put the original firmware back." in text
           and "Your MX5 is not damaged" in text, "said as a result, with the next step")
        ok(_sequence(ev) == [("hello",), ("prompt", "exact", "TEST"), ("critical", True), ("critical", False),
                             ("prompt", "word", (D.RESTORE_WORD, D.SAVE_WORD)), ("file",), ("prompt", "word", (D.RESTORE_WORD,)),
                             ("prompt", "exact", "FLASH"), ("critical", True)], f"straight to Go back (and Save): {_sequence(ev)}")
        ok(f.disks.plain_reads == 0 and f.disks.elevated_reads == 0, "no disk was read")
        ok(re.search(r"report wait: \d+ s of at most 0 s; 1 disk change\(s\) since the flash \(VID:PID only, no names or serials\):", f.log)
           and re.search(r"\+\d+ s  appeared: USB disk, VID:PID 0763:5017, 7818182656 bytes, read-only/removable", f.log),
           "the log holds how long it waited and which disks appeared, by VID:PID only:\n" + f.log[-600:])
        ok("/dev/disk5" not in f.log, "no disk name in the log")
        saved = open(f.saved_reports()[0], encoding="utf-8").read()
        ok("Result: NO REPORT came back from the MX5." in saved and "start-up core (kernel)" in saved and "report wait:" in saved,
           "the saved file says so and carries the log")
        ok(f.dev.flashed == ("rootfs", open(f.stock, "rb").read()), "and the original firmware went back")
        # no disks at all during the wait
        rc, ev, text = f.run(["TEST", D.RESTORE_WORD, "FLASH"], report=None, deadline=0.0)
        ok(rc == 0 and "(no disk appeared or disappeared)" in f.log, "nothing appeared: the log says that")


def test_report_disk_seen_but_not_recognised_does_not_blame_the_mx5():
    """JP's Mac with test16: the report disk came, this program did not take it. The timeout must
    then not say the MX5 failed to start; it says the disk was seen, and how to get REPORT.TXT."""
    with _Flow() as f:
        emmc = _disk("/dev/disk5", size=7818182656, volumes=[])
        bare = _disk("/dev/disk7", removable=False, readonly=False, volumes=[])     # 1 MiB, but nothing this program accepts
        rc, ev, text = f.run(["TEST", D.SAVE_WORD, D.RESTORE_WORD, "FLASH"], report=None, deadline=0.0, extra=[emmc, bare])
        flat = " ".join(text.split())
        ok(rc == 0, "the flow still ends with the original firmware back:\n" + text[-1500:])
        ok("No report came back." in text and "The MX5 did put its report disk on USB, but this program didn't recognise it." in flat, "it says the disk was seen but not recognised")
        ok("open the drive named MX5REPORT and copy the file REPORT.TXT from it" in flat, "and tells the user to copy REPORT.TXT from the MX5REPORT drive")
        ok("kernel" not in text and "didn't start the Flex Prime system" not in flat and "hardware description" not in flat, "it does not blame the MX5's start-up")
        ok("put the original firmware back" in text and "Your MX5 is not damaged" in text, "the next step is still to go back")
        ok(_sequence(ev)[:5] == [("hello",), ("prompt", "exact", "TEST"), ("critical", True), ("critical", False), ("prompt", "word", (D.RESTORE_WORD, D.SAVE_WORD))],
           f"no install is offered, Go back and Save are: {_sequence(ev)}")
        ok(re.search(r"appeared: USB disk, VID:PID 0763:5017, 1048576 bytes; external yes, usb yes, removable no, read-only no, labels: none; "
                     r"not the report disk: it is reported neither as removable nor as read-only", f.log), "the log has the disk's flags and the rule that rejected it:\n" + f.log[-700:])
        ok("no report: a disk that looks like the report disk appeared but was not taken" in f.log and "/dev/disk7" not in f.log, "and says so in one line, without a disk name")
        saved = open(f.saved_reports()[0], encoding="utf-8").read()
        ok("Result: the report disk was SEEN BUT NOT RECOGNISED by this program." in saved and "copy the" in saved and "NO REPORT came back" not in saved
           and "kernel" not in saved.split("=== the log of this run ===")[0], "the saved file says the same")
    ok("kernel" not in " ".join(D.SEEN_NOT_RECOGNISED_LINES) and "REPORT.TXT" in " ".join(D.SEEN_NOT_RECOGNISED_LINES) and "MX5REPORT" in " ".join(D.SEEN_NOT_RECOGNISED_LINES),
       "the words name the drive and the file")


def test_stopping_after_the_check_was_written_says_to_revert():
    with _Flow() as f:
        # the app's Stop (the answers end) at "What next?"
        rc, ev, text = f.run(["TEST"])
        ok(rc == 1 and f.dev.verbs().count("flash") == 1, "stopped after the one write")
        ok("Stopped." in text and "Your MX5 is still on the temporary test system." in text
           and "Choose Revert to go back to the original firmware," in text and "or Upgrade to install Flex Prime." in text,
           "a Stop after the write says where the MX5 is and how to leave:\n" + text[-600:])
        ok("Nothing was changed on your MX5" not in text, "and never says nothing was changed")
        ok({"v": 1, "event": "critical", "on": False} in ev, "the window was told the write is over, so Stop and Quit work during the wait")
        # the write itself fails: the usual words for a failed write, plus where the MX5 may be
        rc, ev, text = f.run(["TEST"], dev=TD.FakeMX5(fail_flash=True))
        ok(rc == 1 and "may be incomplete" in text and "Results:" not in text and "Finished!" not in text, "a failed write is never a result")
        ok(TD._terminal_words_in(ev) == [], f"app wording: {TD._terminal_words_in(ev)}")
        # something unexpected while reading: the truth about the MX5, not "nothing was changed"
        class Boom(_FakeDisks):
            def read_report(self, i): raise OSError("made to fail")
        dev = TD.FakeMX5()
        rc, ev, text = f.run(["TEST"], dev=dev, disks=Boom(dev, _report()))
        ok(rc == 1 and "something went wrong and I stopped" in text and "Your MX5 is still on the temporary test system." in text,
           "an unexpected error after the write says where the MX5 is")
        ok("made to fail" in f.log, "and the details are in the log")


def test_elevation_in_the_flow_is_asked_once_and_says_why():
    with _Flow() as f:
        rc, ev, text = f.run(["TEST", D.RESTORE_WORD, "FLASH"], mounted=False)
        ok(rc == 0 and f.disks.elevated_reads == 1, "one elevated read")
        flat = " ".join(text.split())
        ok("This computer didn't open the report disk by itself, so reading the report needs administrator rights, once, for this one read. "
           "Nothing is written (the system will ask for your password)." in flat, "the reason, before the prompt")
        ok(text.index("needs administrator rights") < text.index("Reading the report ... done") and "Results:" in text, "then the results as usual")


def test_terminal_check_keeps_working():
    with _Flow() as f:
        rc, ev, text = f.run(["TEST", "save", "restore", "FLASH"], in_app=False)
        ok(rc == 0 and f.dev.verbs().count("flash") == 2, "check, save, restore in a terminal:\n" + text[-800:])
        flat = " ".join(text.split())
        ok("Install Hardware Test" in text and flat.count(NOTICE) == 2 and "Type TEST to install the hardware test: " in text
           and "Nothing on your MX5 changes until you type TEST." in text, "the same name, notice and word in a terminal")
        ok("What next? [install/restore/save/quit]" in text and "What next? [install/restore/quit]" in text, "save is offered once")
        ok("board: AZ05B rev 2" in text and "Report saved." in text and len(f.saved_reports()) == 1, "results and the saved file")
        rc, ev, text = f.run(["TEST", "quit"], in_app=False, report=_report(screen="fail"))
        ok(rc == 0 and "What next? [restore/save/quit]" in text and "Screen    not found" in text, "a failed part: no install offered")
        ok("Your MX5 is on the temporary test system and can't be used as a pedal." in text and "./mx5-flex restore (to go back to stock)" in text,
           "quitting says the MX5 is on the check system and how to leave it")
        rc, ev, text = f.run(["TEST", "restore", "FLASH"], in_app=False, report=None, deadline=0.0)
        ok(rc == 0 and "No report came back." in text and "What next? [restore/save/quit]" in text and 'use "save" below' in text,
           "no report in a terminal: the same result, the same way out")


def test_screen_copy_is_plain_and_says_what_to_click():
    from hrpatch import hostos
    saved = (hostos.IS_WINDOWS, sys.platform)
    ui = A.UI(); app_ui = J.JsonUI(flow="diagnose", stdin=io.StringIO(""), stdout=io.StringIO())
    try:
        hostos.IS_WINDOWS, sys.platform = True, "win32"
        ok(D._popup_line(app_ui) == '  If Windows shows a "You need to format the disk" message, click Cancel.', "Windows: click Cancel")
        hostos.IS_WINDOWS, sys.platform = False, "darwin"
        ok(D._popup_line(app_ui) == '  If your Mac shows a "disk not readable" message, click Ignore.', "Mac: click Ignore")
        ok("Click Ignore each time." in D._popup_line(ui), "Mac, in a terminal")
        hostos.IS_WINDOWS, sys.platform = False, "linux"
        ok(D._popup_line(app_ui) == "", "Linux: no pop-up to mention")
    finally:
        hostos.IS_WINDOWS, sys.platform = saved
    intro = D.APP_DIAGNOSE_INTRO
    ok(" ".join(D.HARDWARE_TEST_NOTICE) == NOTICE and D.TEST_WORD == "TEST", "the notice is JP's wording, and the word is TEST")
    for name, text in (("the app's intro", intro), ("the terminal's intro", D.DIAGNOSE_INTRO)):
        ok(" ".join(text.split()).startswith(NOTICE) and "until you type TEST." in text and "FLASH" not in text, f"{name} opens with it")
    for doc in ("README.md", os.path.join("desktop", "README.md"), os.path.join("docs", "INSTALL.md")):
        t = " ".join(open(os.path.join(ROOT, doc), encoding="utf-8").read().replace("\n> ", "\n").split())
        ok(NOTICE in t and "TEST" in t and "Install Hardware Test" in t and "Check my MX5 first" not in t, f"{doc} has the same wording")
    for jargon in ("rootfs", "LUN", "gadget", "FAT", "dmesg", "device tree", "sudo", "kernel"):
        ok(jargon not in intro, f"the intro has no jargon: {jargon}")
    ok(A.APP_FLOW_BUTTON["diagnose"] == "Install Hardware Test", "the button's name is the one the engine uses in its messages")
    html = open(os.path.join(ROOT, "desktop", "ui", "index.html"), encoding="utf-8").read()
    # the start screen: two cards (Upgrade, Revert); the hardware test is a text link below the downloads line
    cards = html[html.index('<div class="cards">'):html.index('<p class="needs">')]
    ok(re.findall(r'<button class="card[^"]*" data-flow="([a-z-]+)"', html) == ["install", "restore"] and re.findall(r'data-flow="([a-z-]+)"', cards) == ["install", "restore"],
       "Upgrade and Revert are the two cards, and there is no third")
    ok("Install Hardware Test" not in html and "Temporarily replaces" not in html, "the third card and its words are gone")
    css = open(os.path.join(ROOT, "desktop", "ui", "style.css"), encoding="utf-8").read()
    ok(".cards { display: grid; grid-template-columns: repeat(2, 1fr); gap: 18px; width: min(700px, 100%); }" in css, "the cards are a two-column grid again")
    flat = " ".join(html.split())
    link = ('<p class="fineprint">Hangs on the logo, or want to check your MX5 first? <button class="link" data-flow="diagnose">Install the hardware test</button>: '
            'about 10 minutes, then go back to the original firmware or install Flex Prime.</p>')
    ok(link in flat, "the hardware test is a text link with JP's sentence, styled like the USB test line")
    ok(flat.index('<p class="needs">') < flat.index(link) < flat.index('<div class="backup-row">') < flat.index('data-flow="usb-test"'),
       "it sits right below the downloads line")
    ok(len(re.findall(r'data-flow="diagnose"', html)) == 1 and len(re.findall(r'<p class="fineprint">', html)) == 3 and "writes nothing" in flat[flat.index('data-flow="usb-test"'):],
       "one link to it, next to the USB test line's own and the dual boot trial's")
    trial = ('<p class="fineprint">Experimental: <button class="link" data-flow="diagnose-trial">Install the hardware test with the dual boot trial</button>: '
             'the same test, and holding footswitches 1 and 3 at power-on then tries to start the MX5 2.7 firmware without installing it.</p>')
    ok(trial in flat and flat.index(link) < flat.index(trial) < flat.index('<div class="backup-row">') and len(re.findall(r'data-flow="diagnose-trial"', html)) == 1,
       "the dual boot trial is one more text link right below it, marked experimental")
    ok('<p class="risk">Unofficial, and at your own risk. Nothing on your MX5 changes until you confirm.</p>' in html and "FLASH" not in html and "TEST for" not in html,
       "the footer names no word to type")
    # the full notice and the word TEST stay on the hardware test's own screen
    ok(D.TEST_WORD == "TEST" and " ".join("\n".join(D.HARDWARE_TEST_NOTICE).split()) == NOTICE and intro.startswith("\n".join(D.HARDWARE_TEST_NOTICE))
       and "until you type TEST." in intro, "the notice and the TEST confirmation are unchanged on its own screen")
    for doc, words in (("README.md", "the link **Install the hardware test** on the start screen, below Upgrade and Revert"),
                       (os.path.join("desktop", "README.md"), "is a text link on the start screen, below the two cards (Upgrade and Revert)"),
                       ("CHANGELOG.md", "is a text link on the app's start screen, below the two cards Upgrade and Revert")):
        t = " ".join(open(os.path.join(ROOT, doc), encoding="utf-8").read().split())
        ok(words in t and "next to Upgrade and Revert" not in t and "start screen with Upgrade and Revert" not in t and "TEST for the hardware test" not in t,
           f"{doc} describes the link, not a card")
    for src in ("hrpatch/diagnose.py", "hrpatch/app.py", "desktop/ui/index.html", "desktop/ui/app.js", "README.md", "desktop/README.md", "docs/INSTALL.md"):
        ok("Check my MX5 first" not in open(os.path.join(ROOT, *src.split("/")), encoding="utf-8").read(), f"the old name is gone from {src}")
    ok("command-line tool" not in html, "and no longer sends people to the command line for it")
    js = open(os.path.join(ROOT, "desktop", "ui", "app.js"), encoding="utf-8").read()
    ok('case "file"' in js and "Show the report file" in js and "bridge.reveal" in js, "the window can show the saved report file")
    rust = open(os.path.join(ROOT, "desktop", "src-tauri", "src", "lib.rs"), encoding="utf-8").read()
    ok('"diagnose"' in rust, "the app's shell allows the diagnose flow")


# --------------------------------------------------------------------------- pins, CI
def test_check_image_is_pinned_and_compared_like_the_firmware():
    pin = KG.KNOWN_GOOD
    ok(set(pin) == {"live", "diag", "trial"}, f"the firmware, the test image and the test image with the dual boot trial are pinned: {set(pin)}")
    for mode in ("live", "diag", "trial"):
        p = pin[mode]
        ok(set(p) == {"size", "entries", "tree_sha256", "hardlinks_sha256"} and re.fullmatch(r"[0-9a-f]{64}", p["tree_sha256"])
           and re.fullmatch(r"[0-9a-f]{64}", p["hardlinks_sha256"]) and p["size"] == 469762048 and p["entries"] > 7000, f"{mode} pin is complete: {p}")
    ok(pin["diag"]["tree_sha256"] != pin["live"]["tree_sha256"] and pin["diag"]["entries"] > pin["live"]["entries"],
       "the check image is its own image (it adds the probe and the report template)")
    wf = open(os.path.join(ROOT, ".github", "workflows", "desktop.yml"), encoding="utf-8").read()
    ok("--check-manifest" in wf and "checkmanifest-" in wf, "CI runs the check on every platform and keeps its manifest")
    compare = wf.split("  compare:", 1)[1]
    ok("checkmanifest-" in compare and "manifest-" in compare and "diag" in compare and "live" in compare,
       "the compare job checks the check image on all three platforms as it does the firmware")
    ok("tests/test_check.py" in wf and "tests/test_privacy.py" in wf, "CI runs these tests")
    smoke = open(os.path.join(ROOT, "desktop", "ci", "smoke.py"), encoding="utf-8").read()
    ok('knowngood.KNOWN_GOOD["diag"]' in smoke and "def check_pass" in smoke and '"diagnose"' in smoke, "the smoke test drives the check through the real engine")


# --------------------------------------------------------------------------- the az01b board overlay
def _overlay_in(img, work):
    from hrpatch import build as B, slim
    p = "/boot/rk3288-az01b.dtbo"
    out = os.path.join(work, "dtbo.out")
    if os.path.exists(out): os.unlink(out)
    subprocess.run(["debugfs", "-R", f'dump "{p}" {slim.dq(out)}', img], capture_output=True, text=True)
    data = open(out, "rb").read() if os.path.exists(out) and B._dbg_exists(img, p) else None
    return data, slim.capture_metadata(img).get(p)


def test_live_and_check_images_carry_the_stock_board_overlay_byte_for_byte():
    """Real builds (made-up updaters of the real shape, the unchanged pipeline): both images hold
    /boot/rk3288-az01b.dtbo exactly as the MX5 2.7 rootfs has it, same mode and owner; the flash
    gate accepts them; an image whose overlay was changed or removed is refused; and a build from
    an MX5 rootfs WITHOUT the overlay stops with a clear message."""
    for t in ("mke2fs", "debugfs", "e2fsck", "tune2fs"):
        ok(shutil.which(t), f"{t} is needed for this test (in CI: the bundled tools)")
    import test_roundtrip as T
    from hrpatch import build as B, hybrid, stage1 as S1
    work = tempfile.mkdtemp(prefix="hrtest-dtbo-")
    saved = (S1.KNOWN_FLEX_ROOTFS_SHA256, set(R.KNOWN_STOCK_ROOTFS_SHA256), T.WITH_BOARD_OVERLAY)
    try:
        ok("rk3288-az01b.dtbo" in B.MX5_BOOT_FILES and B.MX5_BOARD_OVERLAY == "rk3288-az01b.dtbo" == hybrid.BOARD_OVERLAY,
           "the overlay is one of the MX5 boot files")
        fx = os.path.join(work, "updaters"); os.makedirs(fx)
        flex, flex_sha, mx5, mx5_sha = T._synthetic_installer_pair(fx)
        S1.KNOWN_FLEX_ROOTFS_SHA256 = flex_sha
        R.register_known_stock_rootfs(mx5_sha)
        os.makedirs(os.path.join(work, "stockwork"))
        stock_img = B._parse_mx5(mx5, os.path.join(work, "stockwork"))["mx5_rootfs_img"]
        stock, stock_meta = _overlay_in(stock_img, work)
        ok(stock == T.STOCK_BOARD_OVERLAY and len(stock) == 301 and stock_meta is not None, "the stock rootfs has the overlay (301 bytes, as the real one)")
        imgs = {}
        for mode in ("live", "diag"):
            base = os.path.join(work, mode + ".img")
            B.build_one(flex, mx5, base, mode)
            img = imgs[mode] = base + ".rootfs.img"
            data, meta = _overlay_in(img, work)
            ok(data == stock, f"{mode}: /boot/rk3288-az01b.dtbo is byte-identical to the stock one")
            ok(meta == stock_meta, f"{mode}: with the stock mode and owner: {meta} vs {stock_meta}")
            B.assert_board_overlay_is_stock(img, stock_img, work); ok(True, f"{mode}: the overlay gate passes")
            hybrid.assert_hybrid_boot_layout(img); ok(True, f"{mode}: the boot layout gate passes")
            B.assert_stage1_matches_reference(img, flex, mx5, mode, swap_logo=True); ok(True, f"{mode}: the flash gate accepts it")
        # the check image carries the report template; the firmware must not
        out = os.path.join(work, "tpl.out")
        subprocess.run(["debugfs", "-R", f'dump "{S1.REPORT_TEMPLATE_PATH}" "{out}"', imgs["diag"]], capture_output=True, text=True)
        ok(open(out, "rb").read() == fatimg.template(), "the check image carries the report disk template, byte for byte")
        S1.assert_report_template(imgs["diag"]); ok(True, "and its gate passes")
        ok(not B._dbg_exists(imgs["live"], S1.REPORT_TEMPLATE_PATH), "the firmware has no report template")
        # a changed overlay, then a missing one: refused by the gates
        bad = os.path.join(work, "bad.img"); shutil.copyfile(imgs["live"], bad)
        other = os.path.join(work, "other.dtbo"); open(other, "wb").write(stock[:-1] + b"\x01")
        TD._debugfs_w(bad, ["rm /boot/rk3288-az01b.dtbo", f'write "{other}" /boot/rk3288-az01b.dtbo'])
        try:
            B.assert_board_overlay_is_stock(bad, stock_img, work); ok(False, "a changed overlay must be refused")
        except RuntimeError as e:
            ok("is not the MX5 2.7 rootfs's own" in str(e), f"a changed overlay is refused: {e}")
        try:
            B.assert_stage1_matches_reference(bad, flex, mx5, "live", swap_logo=True); ok(False, "the flash gate must refuse it")
        except Exception as e:                                # noqa: BLE001
            ok("rk3288-az01b.dtbo" in str(e) or "differ" in str(e).lower() or "match" in str(e).lower(), f"the flash gate refuses a changed overlay: {str(e)[:200]}")
        TD._debugfs_w(bad, ["rm /boot/rk3288-az01b.dtbo"])
        try:
            hybrid.assert_hybrid_boot_layout(bad); ok(False, "a missing overlay must be refused")
        except Exception as e:                                # noqa: BLE001
            ok("rk3288-az01b.dtbo" in str(e), f"an image without the overlay is refused: {str(e)[:200]}")
        # an MX5 rootfs without the overlay: the build stops, and says why
        T.WITH_BOARD_OVERLAY = False
        fx2 = os.path.join(work, "updaters without"); os.makedirs(fx2)
        flex2, flex2_sha, mx5b, mx5b_sha = T._synthetic_installer_pair(fx2)
        S1.KNOWN_FLEX_ROOTFS_SHA256 = flex2_sha
        R.register_known_stock_rootfs(mx5b_sha)
        for mode in ("live", "diag"):
            base = os.path.join(work, f"without-{mode}.img")
            try:
                B.build_one(flex2, mx5b, base, mode); ok(False, f"{mode}: the build must fail without the overlay")
            except RuntimeError as e:
                ok("the MX5 2.7 rootfs has no /boot/rk3288-az01b.dtbo" in str(e), f"{mode}: the build fails clearly: {e}")
            ok(not os.path.exists(base + ".rootfs.img"), f"{mode}: and leaves no image behind")
    finally:
        T.WITH_BOARD_OVERLAY = saved[2]
        S1.KNOWN_FLEX_ROOTFS_SHA256 = saved[0]
        R.KNOWN_STOCK_ROOTFS_SHA256.clear(); R.KNOWN_STOCK_ROOTFS_SHA256.update(saved[1])
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- Flex Prime 5.1 (accepted, unsupported)
PINS_5_2_0 = {
    "live": {"size": 469762048, "entries": 7957,
             "tree_sha256": "f07c3326239815d0c4327687b230fc200fa1800ab6091cc158631f2c6b0f5960",
             "hardlinks_sha256": "711caddcc9d8d289c429692ae394a74c79a8560d80b83d603ff581b52230cc3d"},
    "diag": {"size": 469762048, "entries": 7960,
             "tree_sha256": "b3a70162f02035c0b61e9417541bfbbe3a6355ab845ed9442c49e190ace6cb8a",
             "hardlinks_sha256": "711caddcc9d8d289c429692ae394a74c79a8560d80b83d603ff581b52230cc3d"},
    # the hardware test with the dual boot trial (5.2.0 only)
    "trial": {"size": 469762048, "entries": 7963,
              "tree_sha256": "076a41e1084a0c38dd7b30072e9651b69c0251e8f247c5f9d08bf14fa4092bfa",
              "hardlinks_sha256": "711caddcc9d8d289c429692ae394a74c79a8560d80b83d603ff581b52230cc3d"},
}


def test_flex_5_2_0_is_unchanged_by_the_5_1_support():
    """The 5.2.0 pins, its rootfs hash, its notes file and its notice are exactly what they were,
    5.2.0 is the default everywhere, and its pins are ONE object under both names."""
    import hashlib, inspect
    from hrpatch import build as B, stage1 as S1
    ok(KG.KNOWN_GOOD == PINS_5_2_0, f"the 5.2.0 pins are identical: {KG.KNOWN_GOOD}")
    ok(KG.KNOWN_GOOD_BY_VERSION["5.2.0"] is KG.KNOWN_GOOD and set(KG.KNOWN_GOOD_BY_VERSION) == {"5.2.0", "5.1"},
       "the pins are keyed by version, and 5.2.0's are the same object as before")
    ok(S1.KNOWN_FLEX_ROOTFS_SHA256 == "4190eafbbdbc7b72cd2e013a927c474ae2324b380bd7909a6dc16c26bebbafa7", "the 5.2.0 rootfs pin is unchanged")
    ok(S1.DEFAULT_FLEX_VERSION == "5.2.0" and S1.UNSUPPORTED_FLEX_VERSIONS == ("5.1",), "5.2.0 is the default; 5.1 is the one unsupported version")
    ok(S1.RELNOTES_PATH == "/usr/Evil/ReleaseNotes/5.2.0.md" and S1._relnotes() == S1._relnotes("5.2.0") == (S1.RELNOTES_PATH, S1.RELNOTES_NOTICE),
       "5.2.0's notice goes into 5.2.0.md, as before")
    ok(hashlib.sha256(S1.RELNOTES_NOTICE.encode()).hexdigest() == "7c714a241ac74d3a36209c7864e8840e77fd58336ab0098861b6a99135c8da3e"
       and "modified to run Flex Prime 5.2.0. It is not made or" in S1.RELNOTES_NOTICE, "the 5.2.0 notice is byte for byte what it was")
    ok(inspect.signature(KG.check).parameters["version"].default == "5.2.0"
       and inspect.signature(S1.assert_stage1).parameters["flex_version"].default is None, "every check is a 5.2.0 check unless a version is given")
    ok(S1.build_id_for("live", S1.KNOWN_FLEX_ROOTFS_SHA256) != S1.build_id_for("live", S1.KNOWN_FLEX_51_ROOTFS_SHA256), "each version has its own build id")
    # the 5.1 pins: complete, its own trees, never 5.2.0's
    p51 = KG.KNOWN_GOOD_BY_VERSION["5.1"]
    ok(p51 is KG.KNOWN_GOOD_51 and set(p51) == {"live", "diag"}, "5.1 has its own pins for both images")
    for mode in ("live", "diag"):
        p = p51[mode]
        ok(set(p) == {"size", "entries", "tree_sha256", "hardlinks_sha256"} and re.fullmatch(r"[0-9a-f]{64}", p["tree_sha256"])
           and re.fullmatch(r"[0-9a-f]{64}", p["hardlinks_sha256"]) and p["size"] == 469762048, f"5.1 {mode} pin is complete: {p}")
        ok(p["tree_sha256"] != KG.KNOWN_GOOD[mode]["tree_sha256"] and p["entries"] == KG.KNOWN_GOOD[mode]["entries"] - 1,
           f"5.1 {mode}: its own tree, one entry fewer than 5.2.0 (no ReleaseNotes/5.2.0.md)")
        ok(KG._pin(mode, "5.1")[0] is p and KG._pin(mode, "5.2.0")[0] is KG.KNOWN_GOOD[mode], f"{mode}: each version is looked up in its own pins")
    ok(KG._pin("live", "4.1.1") == (None, "no known-good firmware is pinned for Flex Prime '4.1.1'"), "a version without pins has none")
    ok(S1.KNOWN_FLEX_51_ROOTFS_SHA256 == "b199770cf4abd947114c5932bdbbe49045d07144a6f5be1e4ec6bca3092884a2"
       and S1.flex_version_of(S1.KNOWN_FLEX_51_ROOTFS_SHA256) == "5.1" and S1.flex_version_of(S1.KNOWN_FLEX_ROOTFS_SHA256) == "5.2.0"
       and S1.flex_version_of("0" * 64) is None and S1.flex_version_of("") is None, "the two exact rootfs images are known; nothing else is")
    ok(S1._relnotes("5.1") == ("/usr/Evil/ReleaseNotes/5.1.0.md", S1.RELNOTES_NOTICE.replace("Flex Prime 5.2.0", "Flex Prime 5.1"))
       and "Flex Prime 5.1. It is not made" in S1._relnotes("5.1")[1], "5.1's notice goes into 5.1.0.md and names 5.1")
    try:
        S1._relnotes("4.1.1"); ok(False, "an unknown version has no notes file")
    except RuntimeError as e:
        ok("no notes file is known" in str(e), "an unknown version is an error, never a silent 5.2.0")
    ok("unsupported" in B.unsupported_message("5.1") and "could not be verified with this version of the app" in B.unsupported_message("5.1")
       and "5.2.0" in B.unsupported_message("5.1"), "the refusal is one plain sentence")


def test_flex_5_1_is_not_advertised_and_not_in_ci():
    """Nothing a user reads before choosing a file names 5.1, and CI neither downloads, builds nor
    compares it."""
    read = lambda *parts: open(os.path.join(ROOT, *parts), encoding="utf-8").read()
    for name, text in (("the terminal intro", A.INSTALL_INTRO), ("the app intro", A.APP_INSTALL_INTRO),
                       ("the app's start page", read("desktop", "ui", "index.html")), ("README.md", read("README.md"))):
        ok(not re.search(r"5\.1(?!\d)", text) and "5.2.0" in text, f"{name} names 5.2.0 and never 5.1")
    ok(not re.search(r"5\.1(?!\d)", read("desktop", "README.md")), "desktop/README.md does not mention 5.1")
    for doc in sorted(os.listdir(os.path.join(ROOT, "docs"))):
        if doc.endswith(".md"):
            ok(not re.search(r"Flex(?: Prime)? 5\.1(?!\d)", read("docs", doc)), f"docs/{doc} does not mention Flex Prime 5.1")
    src = read("hrpatch", "app.py")
    ok('"Flex Prime 5.2.0" if want == "flex"' in src and "Now drag in the Flex Prime 5.2.0 updater" in src, "the prompts ask for 5.2.0")
    for name, text in ((".github/workflows/desktop.yml", read(".github", "workflows", "desktop.yml")), ("desktop/ci/smoke.py", read("desktop", "ci", "smoke.py"))):
        ok(not re.search(r"5\.1(?!\d)|SGEE/51|KNOWN_GOOD_51|KNOWN_GOOD_BY_VERSION|test_flex51", text), f"{name}: no 5.1 build, compare or test")


def _debugfs_cat(img, path):
    from hrpatch import backup
    return backup._dump_bytes(img, path)


def test_flex_5_1_is_identified_built_and_accepted_only_as_its_own_pinned_image():
    """Real builds from made-up updaters of the real shape. A 5.1-shaped rootfs pinned as 5.1 is
    identified as "Flex Prime 5.1" and built with 5.1's own notice; the flash gate accepts it ONLY
    when it is exactly 5.1's pinned image, without ever building a reference; a stale pin, a changed
    image, the other version's pins and an unknown rootfs are all refused; 5.2.0 goes through the
    reference gate as always."""
    for t in ("mke2fs", "debugfs", "e2fsck", "tune2fs"):
        ok(shutil.which(t), f"{t} is needed for this test (in CI: the bundled tools)")
    import test_roundtrip as T
    from hrpatch import build as B, installer as I, receipt as RC, stage1 as S1
    work = tempfile.mkdtemp(prefix="hrtest-flex51-")
    saved = (S1.KNOWN_FLEX_ROOTFS_SHA256, S1.KNOWN_FLEX_51_ROOTFS_SHA256, set(R.KNOWN_STOCK_ROOTFS_SHA256),
             {m: dict(v) for m, v in KG.KNOWN_GOOD.items()}, {m: dict(v) for m, v in KG.KNOWN_GOOD_51.items()}, B._build_base)
    try:
        d51 = os.path.join(work, "u51"); d52 = os.path.join(work, "u52"); dxx = os.path.join(work, "uxx")
        for d in (d51, d52, dxx): os.makedirs(d)
        flex51, sha51, mx5, mx5_sha = T._synthetic_installer_pair(d51, flex_version="5.1")
        flex52, sha52, _mx5b, mx5b_sha = T._synthetic_installer_pair(d52)
        # a third Flex-shaped updater that is neither known rootfs
        tree, _ = T._mk_stage1_flex_tree(dxx, "flexsrc")
        os.makedirs(os.path.join(tree, "usr/Evil/ReleaseNotes")); os.makedirs(os.path.join(tree, "usr/Evil/Resources"), exist_ok=True)
        open(os.path.join(tree, "usr/Evil/ReleaseNotes/5.0.1.md"), "wb").write(b"Firmware v5.0.1\n\nolder\n")
        ximg = os.path.join(dxx, "x.img"); T._mk_ext4(tree, ximg, blocks="32768")
        import lzma, struct, hashlib
        raw = open(ximg, "rb").read(); payload = lzma.compress(raw, preset=1); off = 0x400
        buf = bytearray(off + len(payload)); buf[0:4] = b"AZ0x"; buf[0x38:0x3e] = b"rootfs"; buf[0xa0:0xa4] = b"PART"
        buf[0xa4:0xc0] = struct.pack("<IQQQ", 1, off, len(payload), 0); buf[0xc0:0xe0] = hashlib.sha256(payload).digest(); buf[off:] = payload
        flexxx = os.path.join(dxx, "flex-other.img"); open(flexxx, "wb").write(bytes(buf))
        ok(len({sha51, sha52, hashlib.sha256(raw).hexdigest()}) == 3, "three different Flex rootfs images")
        for f in (flex51, flex52, flexxx):                   # name the product in the header, as the real updaters do ("HG12")
            with open(f, "r+b") as fh:
                fh.seek(0x50); fh.write(b"HG12")

        S1.KNOWN_FLEX_ROOTFS_SHA256, S1.KNOWN_FLEX_51_ROOTFS_SHA256 = sha52, sha51
        R.register_known_stock_rootfs(mx5_sha); R.register_known_stock_rootfs(mx5b_sha)

        # ---- identified by content
        i51, i52, ixx = I.identify(flex51, deep=True), I.identify(flex52, deep=True), I.identify(flexxx, deep=True)
        ok((i51.product, i51.version, i51.label, i51.ok, i51.problem) == ("flex", "5.1", "Flex Prime 5.1", True, None), f"5.1 is identified as Flex Prime 5.1: {i51}")
        ok((i52.product, i52.version, i52.label, i52.ok) == ("flex", "5.2.0", "Flex Prime 5.2.0", True), f"5.2.0 is identified as before: {i52}")
        ok(ixx.problem == "unknown_version" and not ixx.ok and "5.2.0" in ixx.detail and "5.1" not in ixx.detail,
           f"any other Flex rootfs is still refused, and the message names 5.2.0 only: {ixx.detail}")
        ok(A._problem_line(ixx, "Flex Prime 5.2.0") == ixx.detail and A._problem_line(i51, "Flex Prime 5.2.0") is None, "the app refuses the unknown one and takes 5.1")

        # ---- built, with 5.1's own notice and build id
        imgs = {}
        for version, flex, sha in (("5.1", flex51, sha51), ("5.2.0", flex52, sha52)):
            for mode in ("live", "diag"):
                base = os.path.join(work, f"{version}-{mode}.img")
                rep = B.build_one(flex, mx5, base, mode)
                img = imgs[version, mode] = base + ".rootfs.img"
                ok(rep["flex_version"] == version and rep["report"]["flex_version"] == version, f"{version} {mode}: the build reports its version")
                ok(S1.flex_version_of_image(img) == version and _debugfs_cat(img, S1.BUILD_ID_PATH).decode().strip() == S1.build_id_for(mode, sha),
                   f"{version} {mode}: the image's build id says which version it was built from")
                side = json.load(open(img + R.FLASH_SIDECAR_SUFFIX))
                ok(side.get("flex_version") == ("5.1" if version == "5.1" else None), f"{version} {mode}: the sidecar notes 5.1 (and is unchanged for 5.2.0)")
                ok(RC.compute_fields(img, mode, flex, mx5)["flex_version"] == version, f"{version} {mode}: the receipt records the version")
        n51 = _debugfs_cat(imgs["5.1", "live"], "/usr/Evil/ReleaseNotes/5.1.0.md")
        ok(n51.startswith(b"Firmware v5.1.0\n\n### This MX5 is running MX5-flex, an UNOFFICIAL firmware\nThis pedal has been modified to run Flex Prime 5.1. It is")
           and n51.count(b"UNOFFICIAL") == 1 and b"5.2.0" not in n51, "5.1: the notice is in 5.1.0.md and names 5.1")
        ok(not B._dbg_exists(imgs["5.1", "live"], "/usr/Evil/ReleaseNotes/5.2.0.md"), "5.1: no 5.2.0.md is made up")
        n52 = _debugfs_cat(imgs["5.2.0", "live"], "/usr/Evil/ReleaseNotes/5.2.0.md")
        ok(n52.startswith(b"Firmware v5.2.0\n\n### This MX5 is running MX5-flex") and b"modified to run Flex Prime 5.2.0." in n52
           and b"UNOFFICIAL" not in _debugfs_cat(imgs["5.2.0", "live"], "/usr/Evil/ReleaseNotes/5.1.0.md"), "5.2.0: the notice is in 5.2.0.md only, as before")
        for mode in ("live", "diag"):
            S1.assert_stage1(imgs["5.1", mode], mode, swap_logo=True, flex_version="5.1"); ok(True, f"5.1 {mode}: every Stage 1 gate passes")
            S1.assert_stage1(imgs["5.2.0", mode], mode, swap_logo=True); ok(True, f"5.2.0 {mode}: every Stage 1 gate passes, called as before")
            try:
                S1.assert_stage1(imgs["5.1", mode], mode, swap_logo=True); ok(False, "a 5.1 image is not a 5.2.0 image")
            except RuntimeError as e:
                ok("release-notes notice" in str(e), f"5.1 {mode}: checked as 5.2.0 it fails")

        # ---- the flash gate. 5.1: its own pins and NOTHING else
        refs = []
        def counting_base(*a, **k):
            refs.append(1); return saved[5](*a, **k)
        B._build_base = counting_base
        for mode in ("live", "diag"):
            img = imgs["5.1", mode]
            # (1) the pins are not this image's (as after any change to the build: a stale pin)
            try:
                B.assert_stage1_matches_reference(img, flex51, mx5, mode, swap_logo=True); ok(False, "a 5.1 image that is not the pinned one must be refused")
            except B.UnsupportedVersionNotVerified as e:
                ok(str(e) == "Flex Prime 5.1 is unsupported, and this firmware could not be verified with this version of the app. "
                             "Nothing was installed. Use the official Flex Prime 5.2.0 updater instead." and e.version == "5.1" and "file tree" in e.why,
                   f"5.1 {mode}: not the pinned image: refused in plain words ({e.why[:60]})")
            # (2) pinned exactly: accepted
            KG.KNOWN_GOOD_51[mode] = KG.describe(img)
            ok(B.assert_stage1_matches_reference(img, flex51, mx5, mode, swap_logo=True) is True, f"5.1 {mode}: exactly its own pinned image is accepted")
            ok(KG.check(img, mode, version="5.1") == (True, ""), f"5.1 {mode}: known-good against 5.1's pins")
            # (3) never against 5.2.0's pins, even if those were this very image's description
            same, why = KG.check(img, mode)
            ok(not same and "built from Flex Prime 5.1" in why, f"5.1 {mode}: never compared with 5.2.0's pins: {why}")
            KG.KNOWN_GOOD[mode] = KG.describe(img)
            ok(not KG.check(img, mode)[0] and not KG.check(img, mode, version="5.1")[0] and "mixed up" in KG.check(img, mode, version="5.1")[1],
               f"5.1 {mode}: the same description under both versions is refused for both")
            try:
                B.assert_stage1_matches_reference(img, flex51, mx5, mode, swap_logo=True); ok(False, "mixed pins must be refused")
            except B.UnsupportedVersionNotVerified as e:
                ok("mixed up" in e.why, f"5.1 {mode}: the gate refuses mixed pins")
            KG.KNOWN_GOOD[mode] = dict(saved[3][mode])
            # (4) one changed file: refused
            bad = os.path.join(work, f"bad-{mode}.img"); shutil.copyfile(img, bad)
            extra = os.path.join(work, "extra.txt"); open(extra, "w").write("x")
            TD._debugfs_w(bad, [f'write "{extra}" /usr/extra.txt'])
            try:
                B.assert_stage1_matches_reference(bad, flex51, mx5, mode, swap_logo=True); ok(False, "a changed 5.1 image must be refused")
            except B.UnsupportedVersionNotVerified as e:
                ok("file tree" in e.why, f"5.1 {mode}: a changed image is refused")
            # (5) a 5.2.0 image offered with the 5.1 updater: refused, and not by a 5.2.0 rule
            try:
                B.assert_stage1_matches_reference(imgs["5.2.0", mode], flex51, mx5, mode, swap_logo=True); ok(False, "a 5.2.0 image is not a 5.1 image")
            except B.UnsupportedVersionNotVerified as e:
                ok("built from Flex Prime 5.2.0" in e.why, f"{mode}: a 5.2.0 image is never compared with 5.1's pins: {e.why}")
        ok(refs == [], "for 5.1 the gate never builds a reference: there is no fallback to the reference gate")

        # ---- 5.2.0: the reference gate, as always; and never 5.1's pins
        for mode in ("live", "diag"):
            n = len(refs)
            ok(B.assert_stage1_matches_reference(imgs["5.2.0", mode], flex52, mx5, mode, swap_logo=True) is True and len(refs) == n + 1,
               f"5.2.0 {mode}: proven against a rebuilt reference, as before")
            same, why = KG.check(imgs["5.2.0", mode], mode, version="5.1")
            ok(not same and "built from Flex Prime 5.2.0" in why, f"5.2.0 {mode}: never compared with 5.1's pins")
            try:
                B.assert_stage1_matches_reference(imgs["5.1", mode], flex52, mx5, mode, swap_logo=True); ok(False, "a 5.1 image must not pass as 5.2.0")
            except B.UnsupportedVersionNotVerified:
                ok(False, "the 5.2.0 gate is the reference gate")
            except RuntimeError as e:
                ok("differ" in str(e) or "file set" in str(e), f"{mode}: a 5.1 image offered as 5.2.0 fails the reference gate")

        # ---- an unknown Flex rootfs: refused by the gate before anything is compared
        n = len(refs)
        try:
            B.assert_stage1_matches_reference(imgs["5.2.0", "live"], flexxx, mx5, "live", swap_logo=True); ok(False, "an unknown rootfs must be refused")
        except B.UnsupportedVersionNotVerified:
            ok(False, "an unknown version is not 'unsupported': it is unknown")
        except RuntimeError as e:
            ok("NOT the known-good official Flex" in str(e) and len(refs) == n, f"an unknown Flex rootfs is refused outright: {str(e)[:90]}")
        # the two rootfs pins set to ONE value: nothing is known any more
        S1.KNOWN_FLEX_51_ROOTFS_SHA256 = sha52
        ok(S1.flex_version_of(sha52) is None and S1.flex_version_of(sha51) is None, "one rootfs pinned as both versions: neither is known")
        try:
            B.assert_stage1_matches_reference(imgs["5.2.0", "live"], flex52, mx5, "live", swap_logo=True); ok(False, "mixed rootfs pins must be refused")
        except RuntimeError as e:
            ok("NOT the known-good official Flex" in str(e), "and the gate refuses")
    finally:
        B._build_base = saved[5]
        S1.KNOWN_FLEX_ROOTFS_SHA256, S1.KNOWN_FLEX_51_ROOTFS_SHA256 = saved[0], saved[1]
        R.KNOWN_STOCK_ROOTFS_SHA256.clear(); R.KNOWN_STOCK_ROOTFS_SHA256.update(saved[2])
        KG.KNOWN_GOOD.clear(); KG.KNOWN_GOOD.update(saved[3]); KG.KNOWN_GOOD_51.clear(); KG.KNOWN_GOOD_51.update(saved[4])
        shutil.rmtree(work, ignore_errors=True)
    ok(KG.KNOWN_GOOD == PINS_5_2_0, "the real pins are back")


def test_choosing_flex_5_1_asks_once_and_a_refused_build_says_so_plainly():
    """The app's one-time question (Continue / Use 5.2.0), in the terminal and in the window; the
    log records the version; and a 5.1 build that is not the pinned image ends in one plain
    sentence, with the image removed and no other check tried."""
    from hrpatch import build as B, installer as I, receipt as RC, stage1 as S1
    work = tempfile.mkdtemp(prefix="hrtest-ask51-")
    saved = (A._identify_file, B.build_one, B.assert_stage1_matches_reference, RC.check_receipt, RC.save_receipt, KG.check, A.Stage)
    class Quiet:                                   # the spinner is not what is tested here
        def __init__(self, ui, label): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
    class Log:
        def __init__(self): self.lines = []; self.path = os.path.join(work, "x.log")
        def write(self, t): self.lines.append(str(t))
        def scrub(self, t): return t
        def register_secret(self, v): pass
    try:
        f51, f52, mx5 = (os.path.join(work, n) for n in ("five-one.zip", "five-two.zip", "mx5.zip"))
        for f in (f51, f52, mx5): open(f, "w").write(f)
        ids = {f51: I.Identity(product="flex", label="Flex Prime 5.1", version="5.1", ok=True),
               f52: I.Identity(product="flex", label="Flex Prime 5.2.0", version="5.2.0", ok=True),
               mx5: I.Identity(product="mx5", label="MX5 2.7", version="2.7", ok=True)}
        A._identify_file = lambda ui, path: ids[os.path.abspath(path)]
        A.Stage = Quiet

        def run(picks, words):
            """Drive _get_both_installers through the app's screen: `picks` answer the file
            prompts in order, `words` the questions."""
            picks, words, answers = list(picks), list(words), []
            ui, out = TD._ui([]); ui.logger = Log()
            asked = []
            def raw(prompt):
                meta = ui._meta or {}
                asked.append((meta.get("kind"), J._split_spans(str(prompt))[0], meta.get("accept")))
                return ('"' + picks.pop(0) + '"') if meta.get("kind") == "path" else words.pop(0)
            ui._raw_input = raw
            says = []
            real_say = ui.say
            ui.say = lambda m="": (says.append(J._split_spans(str(m))[0]), real_say(m))[1]
            flex, m = A._get_both_installers(ui)
            return flex, m, asked, says, ui

        # 5.1 then MX5, Continue
        flex, m, asked, says, ui = run([f51, mx5], ["Continue"])
        qs = [a for a in asked if a[0] == "word"]
        ok(os.path.abspath(flex) == f51 and os.path.abspath(m) == mx5, "5.1 is taken after Continue")
        ok(len(qs) == 1 and qs[0][2] == ["Continue", "Use 5.2.0"] and qs[0][1] == "  Continue with 5.1, or use 5.2.0? ", f"one question, two buttons: {qs}")
        text = "\n".join(says)
        ok("Flex Prime 5.1 - OK" in text and "Flex Prime 5.1 is unsupported here: it has been tested once, on one MX5." in text
           and "Use Flex Prime 5.2.0 unless you have a reason to use 5.1." in text, f"it says what 5.1 is: {text}")
        ok(text.index("Flex Prime 5.1 - OK") < text.index("unsupported here"), "after the file was identified")
        ok(any("Flex Prime version of the chosen updater: 5.1 (UNSUPPORTED" in l for l in ui.logger.lines), "the log records the version")
        ok(A._flex_version_hint(ui, f51) == "5.1" and A._flex_version_hint(ui, f52) == "5.2.0", "and the run remembers it for the build")
        # asked once per run: the same updater chosen again (the hardware test, then the install) does not ask again
        ident = ids[f51]
        ok(A._accept_flex_version(ui, f51, ident) is True and len([a for a in asked if a[0] == "word"]) == 1, "the question is asked once")

        # MX5 first, then 5.1 -> "Use 5.2.0" -> 5.2.0: no 5.1 is used, and 5.2.0 asks nothing
        flex, m, asked, says, ui = run([mx5, f51, f52], ["Use 5.2.0"])
        ok(os.path.abspath(flex) == f52, "Use 5.2.0: the 5.1 updater is put aside and 5.2.0 is taken")
        ok(len([a for a in asked if a[0] == "word"]) == 1 and [a[0] for a in asked].count("path") == 3, "one question, then the Flex updater is asked for again")
        ok(all("5.2.0" in a[1] and "5.1" not in a[1] for a in asked if a[0] == "path" and "Flex" in a[1]), "the prompts name 5.2.0 only")
        ok("OK. Choose the Flex Prime 5.2.0 updater instead." in "\n".join(says) and A._flex_version_hint(ui, f52) == "5.2.0"
           and f51 not in getattr(ui, "_flex_versions", {}), "and says so")
        ok(any("chose to use 5.2.0 instead" in l for l in ui.logger.lines) and any(l == "Flex Prime version of the chosen updater: 5.2.0" for l in ui.logger.lines),
           "the log records both")

        # 5.2.0 only: nothing new on the screen
        flex, m, asked, says, ui = run([f52, mx5], [])
        ok(not [a for a in asked if a[0] == "word"] and "unsupported" not in "\n".join(says), "5.2.0: no question, no notice")

        # the terminal asks the same thing in words
        import test_roundtrip as T
        old_stdin = sys.stdin
        try:
            tui = T._ui_nontty(T._typed(f51) + "continue\n" + T._typed(mx5)); tui.logger = Log()
            prompts = []
            real_raw = tui._raw_input
            tui._raw_input = lambda p: (prompts.append(p), real_raw(p))[1]
            flex, m = A._get_both_installers(tui)
            ok(os.path.abspath(flex) == f51 and any('Type "continue" to go on with 5.1, or "use 5.2.0": ' in p for p in prompts), f"terminal: {prompts}")
        finally:
            sys.stdin = old_stdin

        # ---- a 5.1 build that is not the pinned image: one plain sentence, image removed
        bdir = os.path.join(work, "build"); os.makedirs(bdir)
        img = os.path.join(bdir, "live.img.rootfs.img")
        calls = []
        def fake_build(flex, mx5_, out_base, mode, **k):
            open(out_base + ".rootfs.img", "wb").write(b"image"); open(out_base + ".rootfs.img" + R.FLASH_SIDECAR_SUFFIX, "w").write("{}")
            calls.append("build")
        def refuse(*a, **k):
            calls.append("gate"); raise B.UnsupportedVersionNotVerified("5.1", "its file tree is abc (1 entries), not the known-good def")
        B.build_one, B.assert_stage1_matches_reference = fake_build, refuse
        RC.check_receipt = lambda *a, **k: (False, "none", None, None)
        RC.save_receipt = lambda *a, **k: calls.append("receipt")
        _f, _m, _a, _s, ui = run([f51, mx5], ["Continue"])
        try:
            A._build_or_reuse(ui, f51, mx5, bdir, "live"); ok(False, "a 5.1 image that is not the pinned one must stop the install")
        except A.AppError as e:
            ok(e.message == "Flex Prime 5.1 is unsupported, and the firmware built from it could not be verified with this version of the app. It was not installed."
               and e.next_steps == "Use the official Flex Prime 5.2.0 updater instead." and not e.device_written, f"plain words: {e.message} / {e.next_steps}")
        ok(calls == ["build", "gate"] and not os.path.exists(img) and not os.path.exists(img + R.FLASH_SIDECAR_SUFFIX), f"no receipt, and the refused image is removed: {calls}")
        ok(any("Flex Prime 5.1 live image refused: its file tree is abc" in l for l in ui.logger.lines), "the reason is in the log")

        # a finished image in the folder is compared with the pins of the CHOSEN version only
        seen = []
        def check(img_, mode, version="5.2.0"):
            seen.append(version); return False, "not it"
        KG.check = check
        open(img, "wb").write(b"old image")
        try:
            A._build_or_reuse(ui, f51, mx5, bdir, "live")
        except A.AppError:
            pass
        ok(seen == ["5.1"], f"with the 5.1 updater an existing image is checked against 5.1's pins only: {seen}")
        B.assert_stage1_matches_reference = lambda *a, **k: calls.append("gate ok")
        _f, _m, _a, _s, ui2 = run([f52, mx5], [])
        open(img, "wb").write(b"old image"); seen.clear()
        A._build_or_reuse(ui2, f52, mx5, bdir, "live")
        ok(seen == ["5.2.0"], f"and with the 5.2.0 updater against 5.2.0's only: {seen}")
        ok(any("live image built and verified: built from Flex Prime" in l for l in ui2.logger.lines), "the log records what the installed image was built from")
    finally:
        (A._identify_file, B.build_one, B.assert_stage1_matches_reference, RC.check_receipt, RC.save_receipt, KG.check, A.Stage) = saved
        shutil.rmtree(work, ignore_errors=True)


def test_flex_5_1_pin_goes_stale_with_the_build_and_says_so():
    """The 5.1 pins record what they were measured with. When the 5.2.0 pins move (every change to
    the build that alters the image moves them, and CI makes sure they are right) or 5.1's own
    part changes, the 5.1 pins are stale. Here that is a loud REMINDER, not a failure: a stale pin
    is safe, 5.1 is simply refused. tests/test_flex51.py is the test that fails."""
    from hrpatch import stage1 as S1
    saved = (dict(KG.KNOWN_GOOD["live"]), dict(KG.KNOWN_GOOD_51_MADE_WITH), S1.RELNOTES_BY_VERSION["5.1"])
    try:
        ok(set(KG.KNOWN_GOOD_51_MADE_WITH) == {"live_5_2_0_tree_sha256", "diag_5_2_0_tree_sha256", "specifics_sha256"}, "the pins say what they were made with")
        KG.KNOWN_GOOD_51_MADE_WITH.update(live_5_2_0_tree_sha256=KG.KNOWN_GOOD["live"]["tree_sha256"],
                                          diag_5_2_0_tree_sha256=KG.KNOWN_GOOD["diag"]["tree_sha256"], specifics_sha256=KG.specifics_sha256("5.1"))
        ok(KG.stale("5.1") == [], "made with today's build: current")
        KG.KNOWN_GOOD["live"] = dict(saved[0], tree_sha256="1" * 64)
        ok(KG.stale("5.1") == ["the 5.2.0 live pin has changed since the 5.1 live pin was measured"], f"a new 5.2.0 pin makes the 5.1 pin stale: {KG.stale('5.1')}")
        KG.KNOWN_GOOD["live"] = dict(saved[0])
        S1.RELNOTES_BY_VERSION["5.1"] = (saved[2][0], saved[2][1] + "one more line\n")
        ok(KG.stale("5.1") == ["what the build does for 5.1 alone (its rootfs pin or release-notes notice) has changed"], "so does a change to 5.1's own notice")
        S1.RELNOTES_BY_VERSION["5.1"] = saved[2]
        ok(KG.stale("9.9") != [], "an unknown version is never 'current'")
    finally:
        KG.KNOWN_GOOD["live"] = dict(saved[0]); KG.KNOWN_GOOD_51_MADE_WITH.clear(); KG.KNOWN_GOOD_51_MADE_WITH.update(saved[1])
        S1.RELNOTES_BY_VERSION["5.1"] = saved[2]
    why = KG.stale("5.1")
    if why:
        print("\n" + "!" * 100 + "\nREMINDER (not a failure): the Flex Prime 5.1 pins in hrpatch/knowngood.py are STALE:\n  - " + "\n  - ".join(why) +
              "\nThe app now refuses Flex Prime 5.1 (that is the safe outcome). To accept it again: build it from the official 5.1\n"
              "updater, test it on an MX5, and re-pin (python3 tests/test_flex51.py says how).\n" + "!" * 100 + "\n")
    ok(True, "the reminder is printed when the pins are stale")



# =========================================================================== Inside the MX5 drive
INSIDE_SH = os.path.join(ROOT, "hrpatch", "assets", "az01-hybrid-inside.sh")
SHELL_SKIP = "     SKIP: the map builder is a Linux shell script (it runs on the MX5); it is run on the Linux leg only"


def _inside_fat(pieces=((300, 6000), (100, 10000), (450, 384)), mib=64, *, size=None, name="FLEX    IMG", folder="FLEX", build=None):
    """A 600 MiB stock-like FAT32 drive with a FLEX folder and a FLEX.IMG whose chain lies in
    `pieces` ((MiB from the start of the drive, clusters), in file order) and other files around it."""
    v = _Fat(600 * 2048)
    at = v.cluster_at_mib
    v.entry(v.root, "PRIVATELABL", 0x08)
    v.long_name(v.root)
    v.file(v.root, [3, 4, 5])
    d1 = v.folder(v.root, 7)
    v.file(d1, [at(50), at(550)])
    chain = [c for m, n in pieces for c in range(at(m), at(m) + n)]
    d = v.folder(v.root, 6, name=folder) if folder else None
    if d is not None and name:
        v.file(d, chain, size=mib * 1048576 if size is None else size, name=name)
    v.fat[1] = 0x0FFFFFFF                                    # clean shutdown, no I/O error
    if build:
        build(v, chain, d)
    return v, chain


def _inside_scan(img, awk_dir=None):
    env = dict(os.environ, LC_ALL="C")
    if awk_dir:
        env["PATH"] = awk_dir + os.pathsep + env.get("PATH", "")
    r = subprocess.run(["sh", INSIDE_SH, "scan", img], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=300)
    kv = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l and not l.startswith("map "))
    return kv, [tuple(int(x) for x in l.split()[1:]) for l in r.stdout.splitlines() if l.startswith("map ")]


def test_inside_map_is_read_from_the_fat_chain_and_every_unsafe_drive_is_refused():
    """The MX5 side of "Inside the MX5 drive": the map of FLEX/FLEX.IMG is read from the stock
    drive's FAT (the image is only ever a dd input), and it is refused, with the reason, unless
    the drive is marked clean in both places, the chain is complete and covers exactly the file's
    size, and no piece lies outside the file area or belongs to another file. With the system's
    awk, and with BusyBox's (what the MX5 has) when it is installed."""
    if not sys.platform.startswith("linux"):
        print(SHELL_SKIP)
        return
    import hashlib
    work = tempfile.mkdtemp(prefix="hrtest-inside-")
    try:
        awks = [None]
        bb = shutil.which("busybox")
        if bb:
            os.makedirs(os.path.join(work, "bb"))
            for tool in ("awk", "dd", "od"):
                os.symlink(bb, os.path.join(work, "bb", tool))
            awks.append(os.path.join(work, "bb"))
        else:
            print("     (busybox is not installed here: the map reader ran with the system's awk only)")
        def scan(label, **kw):
            v, chain = _inside_fat(**kw)
            img = os.path.join(work, label + ".img")
            v.write(img)
            res = [_inside_scan(img, a) for a in awks]
            ok(all(r == res[0] for r in res), f"{label}: every awk gives the same answer")
            os.remove(img)
            return v, chain, res[0][0], res[0][1]

        # ---- a good drive: three pieces, out of order
        v, chain, kv, table = scan("good")
        phys = lambda c: v.data512 + (c - 2) * v.spc
        at = v.cluster_at_mib
        want = [(0, 6000 * 8, phys(at(300))), (6000 * 8, 10000 * 8, phys(at(100))), (16000 * 8, 384 * 8, phys(at(450)))]
        ok(kv["status"] == "ok" and table == want and kv["pieces"] == "3" and kv["flex_img_bytes"] == str(64 * 1048576) and kv["sectors"] == "131072",
           f"the map is the chain, piece by piece: {kv.get('status')} {table}")
        ok(sum(n for _o, n, _p in table) * 512 == 64 * 1048576 and all(p >= v.data512 for _o, _n, p in table), "it covers exactly the file, inside the file area")
        img = os.path.join(work, "ro.img"); v.write(img)
        before = (hashlib.sha256(open(img, "rb").read()).hexdigest(), os.stat(img).st_mtime_ns)
        _inside_scan(img)
        ok((hashlib.sha256(open(img, "rb").read()).hexdigest(), os.stat(img).st_mtime_ns) == before, "reading the map changes nothing in the drive")
        os.remove(img)
        _v, _c, kv, table = scan("one-piece", pieces=((200, 16384),))
        ok(kv["status"] == "ok" and len(table) == 1 and table[0][1] == 131072, "an unfragmented file is one piece")

        # ---- each unsafe drive: refused, with its own reason, and no map
        def refused(label, why, **kw):
            _v, _c, kv, table = scan(label, **kw)
            ok(kv.get("status") == why and table == [], f"{label}: refused as {why} (got {kv.get('status')}, {len(table)} map lines)")
        refused("dirty-boot", "dirty-boot", build=lambda v, ch, d: setattr(v, "state", 1))
        refused("dirty-fat", "dirty-fat", build=lambda v, ch, d: v.fat.__setitem__(1, 0x07FFFFFF))
        refused("fat-error", "fat-error", build=lambda v, ch, d: v.fat.__setitem__(1, 0x0BFFFFFF))
        refused("no-folder", "no-folder", folder=None)
        refused("no-file", "no-file", name=None)
        refused("small", "size", pieces=((300, 8192),), mib=32)
        refused("not-whole-mib", "size", size=64 * 1048576 + 4096)
        refused("chain-short", "chain-size", pieces=((300, 6000), (100, 10000), (450, 383)))
        refused("chain-long", "chain-size", pieces=((300, 6000), (100, 10000), (450, 385)))
        refused("chain-free", "chain-broken", build=lambda v, ch, d: v.fat.pop(ch[9000]))
        refused("chain-loop", "chain-broken", build=lambda v, ch, d: v.fat.__setitem__(ch[9000], ch[10]))
        refused("chain-bad-mark", "chain-broken", build=lambda v, ch, d: v.fat.__setitem__(ch[-1], 0x0FFFFFF7))
        def cross(v, ch, d):                                 # another file's chain runs into ours
            v.fat[v.cluster_at_mib(20)] = ch[5]; v.entry(v.root, "PRIVATEX", 0x20, v.cluster_at_mib(20), 8000)
        refused("cross-link", "shared", build=cross)
        refused("two-names-one-chain", "shared", build=lambda v, ch, d: v.entry(v.root, "PRIVATEY", 0x20, ch[0], 4096))
        refused("starts-inside", "shared", build=lambda v, ch, d: v.entry(v.root, "PRIVATEZ", 0x20, ch[77], 4096))
        def two_folders(v, ch, d):
            v.folder(v.root, v.cluster_at_mib(30), name="FLEX")
        refused("two-flex-folders", "ambiguous", build=two_folders)
        refused("two-flex-files", "ambiguous", build=lambda v, ch, d: v.file(d, [v.cluster_at_mib(31)], size=4096, name="FLEX    IMG"))
        img = os.path.join(work, "nofat.img"); open(img, "wb").write(b"\0" * 4 * 1048576)
        ok(_inside_scan(img)[0].get("status") == "no-fat32" and _inside_scan(os.path.join(work, "missing.img"))[0].get("status") == "unreadable",
           "not a FAT32 drive, or no image: refused")

        # ---- read-only by construction, and every reason has words in the app
        code = open(INSIDE_SH, encoding="utf-8").read()
        scan_code = code[code.index("inside_scan() {"):code.index("why_words() {")]
        ok(scan_code.count("AZ01_FATIMG") == 2 and 'dd if=\\"$AZ01_FATIMG\\" bs=512 skip=' in scan_code and "of=" not in scan_code and "LC_ALL=C awk" in scan_code,
           "the reader opens the stock image in one place only: dd if=, for reading")
        live = "\n".join(l for l in code.splitlines() if not l.lstrip().startswith("#"))
        ok(not re.search(r"\b(fsck[.\w]*|dosfsck|mkfs\.(v?fat|msdos)|fallocate|truncate)\b", live), "nothing checks, repairs or formats the stock drive")
        mounts = [l for l in live.splitlines() if re.search(r"\bmount\b", l) and "umount" not in l and "vfat" in l]
        ok(mounts and all(re.search(r"-o\s+ro\b|-o\s+\S*\bro\b", l) for l in mounts), f"the stock drive is only ever mounted read-only: {mounts}")
        reasons = set(re.findall(r'stop\("([a-z0-9-]+)"\)', code)) | (set(re.findall(r"REASON=([a-z0-9-]+)", code)) - {"ok"})
        ok(reasons <= set(D.Report.INSIDE_REASONS) and len(reasons) >= 20, f"every reason of the map builder has plain words in the app: {sorted(reasons - set(D.Report.INSIDE_REASONS))}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_inside_check_for_the_hardware_test_is_read_only_and_says_why():
    """What the hardware test runs (`check`): key=value lines only, nothing written to the stock
    drive or to Flex's folder, and a drive whose two FATs differ or that is dirty is reported with
    its reason. The map itself needs the MX5's kernel (loop + device-mapper, root): without them
    the answer is "not built" with the reason, never an error."""
    if not sys.platform.startswith("linux"):
        print(SHELL_SKIP)
        return
    work = tempfile.mkdtemp(prefix="hrtest-insidechk-")
    try:
        def check(name, build=None):
            w = os.path.join(work, name); os.makedirs(os.path.join(w, "stage", "Evil")); os.makedirs(os.path.join(w, "data", "Evil"))
            v, _c = _inside_fat(build=build)
            img = os.path.join(w, "stage", "Evil", "usb.img"); v.write(img)
            before = (os.stat(img).st_mtime_ns, os.stat(img).st_size, sorted(os.listdir(os.path.join(w, "data", "Evil"))))
            env = dict(os.environ, LC_ALL="C", AZ01_STAGE_MP=os.path.join(w, "stage"), AZ01_STOCK_IMG=img, AZ01_DATA_MP=os.path.join(w, "data"),
                       AZ01_INSIDE_RUN=os.path.join(w, "run"), AZ01_INSIDE_MAP="hrtest-never", AZ01_INSIDE_DIO="/nonexistent", AZ01_SCREEN="/nonexistent",
                       AZ01_INSIDE_LOOP_MAP=os.path.join(w, "no-loop7"), AZ01_INSIDE_LOOP_RO=os.path.join(w, "no-loop6"), AZ01_INSIDE_LOOP_FMT=os.path.join(w, "no-loop1"))
            r = subprocess.run(["sh", INSIDE_SH, "check"], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=300)
            ok(r.returncode == 0 and all(re.match(r"^[a-z_]+=[A-Za-z0-9-]+$", l) for l in r.stdout.splitlines()), f"{name}: key=value lines only: {r.stdout!r} {r.stderr[-300:]!r}")
            ok((os.stat(img).st_mtime_ns, os.stat(img).st_size, sorted(os.listdir(os.path.join(w, "data", "Evil")))) == before, f"{name}: nothing written")
            shutil.rmtree(w)
            return dict(l.split("=", 1) for l in r.stdout.splitlines())
        kv = check("good")
        ok(kv["flex_img"] == "yes" and kv["mib"] == "64" and kv["pieces"] == "3" and kv["map"] == "no" and kv["reason"] in ("dm", "busy") and kv["last_mode"] == "none",
           f"a good drive without the MX5's kernel: the file is seen, the map is not built, and the reason is the map step: {kv}")
        kv = check("fats-differ", build=lambda v, ch, d: v.fat2.__setitem__(ch[100], 0))
        ok(kv["map"] == "no" and kv["reason"] == "fats-differ", f"two FATs that differ: {kv}")
        kv = check("dirty", build=lambda v, ch, d: setattr(v, "state", 1))
        ok(kv["map"] == "no" and kv["reason"] == "dirty-boot" and kv["flex_img"] == "unknown", f"a dirty drive: {kv}")

        # the probe runs it with the stock image as input and prefixes each line; its own code still never loops or mounts a usb.img
        probe = open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh"), encoding="utf-8").read()
        ok('"$INSIDE_SCRIPT" check' in probe and "sed -e 's/^/result inside_/'" in probe and 'echo "result inside_map=not-run"' in probe, "the hardware test runs the check and reports it")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_inside_state_in_the_report_in_words():
    """The app's lines for the Inside state, from a report's numbers alone."""
    def lines(**kw):
        return D.Report(_report(extra="".join(f"result inside_{k}={v}\n" for k, v in kw.items()))).inside_lines()
    ok(D.Report(_report()).inside_lines() == [], "an older report: no line")
    ok(lines(map="not-run") == ["Flex drive inside the MX5's drive: not checked (the check could not run)"], "not run")
    ok(lines(flex_img="no-folder", map="no", reason="no-folder", last_mode="none") == ["Flex drive inside the MX5's drive: none"], "none")
    ok(lines(flex_img="yes", map="yes", reason="ok", scan_ms=1240, map_ms=300, mib=1024, pieces=23, last_mode="inside", last_reason="ok", last_total_ms=2600) ==
       ["Flex drive inside the MX5's drive: 1024 MB, usable, in 23 pieces; reading its map took 1.2 s",
        "Flex Prime's last start used its drive Inside; building the map took 2.6 s"], "usable, and the last start")
    ok(lines(flex_img="yes", map="yes", mib=64, last_mode="inside", last_total_ms=9000, last_scan_ms=7400)[1]
       == "Flex Prime's last start used its drive Inside; building the map took 9.0 s, of which reading the drive's file table 7.4 s", "the scan time of the last start is shown")
    got = lines(flex_img="unknown", map="no", reason="dirty-boot", last_mode="alongside", last_reason="dirty-boot")
    ok(got == ["Flex drive inside the MX5's drive: could not look (the MX5's own drive was not ejected before unplugging)",
               "Flex Prime's last start used its drive Alongside (the MX5's own drive was not ejected before unplugging)"], f"dirty: {got}")
    got = lines(flex_img="yes", map="no", reason="shared", last_mode="alongside", last_reason="no-file")
    ok(got == ["Flex drive inside the MX5's drive: there, but Flex Prime would NOT use it: a piece of the Flex drive file also belongs to another file (shared)",
               "Flex Prime's last start used its drive Alongside"], f"refused: {got}")
    ok(lines(flex_img="yes", map="yes", mib="9" * 40, pieces="x") == ["Flex drive inside the MX5's drive: ? MB, usable"], "nonsense numbers are not shown")
    # the saved map (the start-up speed-up): what the hardware test found, and what the last start did
    base = dict(flex_img="yes", map="yes", reason="ok", scan_ms=30700, mib=512, pieces=23412)
    ok(lines(**base, cache="valid", cache_ms=1180, last_mode="inside", last_total_ms=1900, last_scan_ms=1200, last_cache="hit") ==
       ["Flex drive inside the MX5's drive: 512 MB, usable, in 23412 pieces; reading its map took 30.7 s",
        "Its saved map is current: the next Flex Prime start checks it in about 1.2 s instead of reading everything",
        "Flex Prime's last start used its drive Inside; building the map took 1.9 s, of which reading the drive's file table 1.2 s (from the saved map)"], "saved map valid")
    ok(lines(**base, cache="stale", cache_ms=900)[1] == "Its saved map is out of date (the MX5's drive changed since): the next Flex Prime start reads everything once more", "stale")
    ok(lines(**base, cache="WRONG", cache_ms=900)[1] == "PROBLEM: the saved map differs from a fresh read of an unchanged drive. Please share this report.", "the case that must never happen is loud")
    ok(len(lines(**base, cache="none", cache_ms=0)) == 1 and len(lines(**base)) == 1 and len(lines(**base, cache="valid", cache_ms="x")) == 1, "none, an older test system, or nonsense: no line")
    ok("(from the saved map)" not in lines(**base, last_mode="inside", last_total_ms=58000, last_scan_ms=30700, last_cache="miss")[1], "a full read is not called a saved one")


class _FakeVols:
    """The MX5's drive as a folder on this computer, with the mounts and the eject recorded."""
    def __init__(self, mount, platform="darwin", can=True, eject_ok=True):
        from hrpatch import inside as IN
        self.platform, self.can, self.eject_ok, self.calls, self.notes = platform, can, eject_ok, [], []
        self.drive = IN.Drive(mount, "/dev/disk9s1", "/dev/disk9")
        self.gone = False
    def find(self):
        return [] if self.gone else [self.drive]
    def can_remount(self, drive):
        return self.can
    def remount(self, drive, readonly):
        if not self.can:
            return None
        self.calls.append("remount ro" if readonly else "remount rw")
        return drive.mount
    def hide(self, path):
        self.calls.append("hide " + os.path.basename(path)); return True
    def eject(self, drive):
        self.calls.append("eject"); self.gone = self.eject_ok
        return self.eject_ok
    def _exists(self, path):
        return not self.gone


def _mx5_drive(work, files=None):
    drive = os.path.join(work, "HEADRUSH")
    for rel, data in (files or {"Rigs/PRIVATE a.rig": b"aaa", "Setlists/x/PRIVATE y.set": b"bbbb", "Blocks/PRIVATE b.blk": b"c"}).items():
        p = os.path.join(drive, *rel.split("/")); os.makedirs(os.path.dirname(p), exist_ok=True); open(p, "wb").write(data)
    return drive


def _tree(root):
    out = {}
    for dp, _dn, fns in os.walk(root):
        for fn in fns:
            p = os.path.join(dp, fn); out[os.path.relpath(p, root).replace(os.sep, "/")] = open(p, "rb").read()
    return out


def _run_storage(answers, drive, *, usage, hint=None, vols=None, platform="darwin", can=True):
    """Run the storage step in the terminal wording against a folder standing in for the drive."""
    from hrpatch import inside as IN
    import shutil as sh
    work = os.path.dirname(drive)
    lines = []
    class Log:
        def write(self, t): lines.append(str(t))
        def scrub(self, t): return str(t)
        def register_secret(self, v): pass
    ui = A.UI(logger=Log()); ui.in_tty = ui.out_tty = ui.color = False
    said = []
    real_say = ui.say
    def say(m=""):                                           # as UI.say: the screen, and the log when there is one
        said.append(m)
        if ui.logger:
            ui.logger.write(m)
    ui.say = say
    ui._raw_input = lambda prompt, it=iter(answers): (said.append(prompt), next(it))[1]
    vols = vols or _FakeVols(drive, platform, can)
    bdir = os.path.join(work, "build"); os.makedirs(bdir, exist_ok=True)
    if hint is not None:
        json.dump({"alongside_mib": hint, "when": 1000}, open(os.path.join(bdir, IN.HINT_FILE), "w"))
    saved = (sh.disk_usage, IN.SYNC_EVERY)
    real_usage = sh.disk_usage
    class U:
        def __init__(self, total, free): self.total, self.free, self.used = total * IN.MIB, free * IN.MIB, (total - free) * IN.MIB
    sh.disk_usage = lambda p: U(*usage) if os.path.abspath(p).startswith(os.path.abspath(drive)) else real_usage(p)
    try:
        out = IN.storage_step(ui, build_dir=bdir, backup_dir=os.path.join(work, "dest"), vols=vols, sleep=lambda s: None, now=lambda: 1000.0)
    finally:
        sh.disk_usage = saved[0]
    return out, said, lines, vols


def test_storage_step_recommends_and_skip_installs_alongside_with_a_warning():
    """The storage step is always shown. Skipping it installs Alongside and says, before it lets
    go, that this skips the backup too. With the drive open it shows the numbers and recommends:
    Alongside when the last hardware test says that gives 256 MB, Inside otherwise."""
    from hrpatch import inside as IN
    work = tempfile.mkdtemp(prefix="hrtest-stor-")
    try:
        drive = _mx5_drive(work); os.makedirs(os.path.join(work, "dest"))
        before = _tree(drive)
        out, said, _l, vols = _run_storage(["skip", "back", "skip", "skip"], drive, usage=(2600, 2188))
        text = "\n".join(said)
        ok(out == {"mode": "alongside", "mib": None, "backup": None} and vols.calls == [] and _tree(drive) == before, f"skip: Alongside, the drive is not touched: {out} {vols.calls}")
        ok("Skipping also skips the backup:" in text and text.count('Type "back" or "skip": ') == 2 and "No backup was made." in text, "the skip is warned about, and 'back' returns to the step")
        ok(all(line in text for line in ("  Alongside  next to the MX5's own drive.", "  Inside     in the empty space of the MX5's own drive, as one hidden file.")), "both places are explained first")

        FULL = {"alongside_mib": None, "data_free_mib": 300, "stock_alloc_mib": 2600, "stock_size_mib": 2600, "alongside_present": False}   # the usual MX5: the drive's file fully allocated
        st = IN.Storage(2600, 2188, hint=FULL)
        ok(st.mx5_files == 412 and st.fat_max == st.inside_max == 1988 and st.sizes() == [256, 512, 1024, 1536] and st.suggested() == 1024 and st.recommend() == "inside",
           f"unknown Alongside size: Inside, 1024 MB suggested: {st.sizes()} {st.suggested()} {st.recommend()}")
        ok(IN.Storage(2600, 2188, alongside=256).recommend() == "alongside" and IN.Storage(2600, 2188, alongside=48).recommend() == "inside"
           and IN.Storage(2600, 2188, alongside=0).recommend() == "inside", "256 MB Alongside is enough; 48 MB or none is not")
        ok(IN.Storage(2600, 230, hint=FULL).sizes() == [] and IN.Storage(2600, 230, hint=FULL).recommend() == "alongside" and IN.Storage(2600, 300, hint=FULL).sizes() == [100]
           and IN.Storage(2600, 300, hint=FULL).recommend() == "inside", "a nearly full MX5 drive: Inside only if at least 64 MB fit beside the 200 MB kept free")
        ok(IN.Storage(2600, 1000, flex=512, alongside=256).recommend() == "inside", "a Flex drive that is already inside is kept by default")
        ind = IN.indicator(IN.Storage(2600, 2188, hint=dict(FULL, alongside_mib=256)))
        ok(ind[0] == "MX5's own drive, 2600 MB:" and ind[1] == "[" + "#" * 6 + "." * 34 + "]" and "  # MX5 files      412 MB" in ind and "  . empty space    2188 MB" in ind
           and "  Alongside  256 MB (from your last hardware test)" in ind and "  Inside     up to 1536 MB, you choose (1024 MB suggested)" in ind, f"the indicator: {ind}")
        ok(any("48 to 256 MB. It depends on free space this computer" in l for l in IN.indicator(st)), "without a hardware test the Alongside size is a range, and says why")
        ok((IN.ALONGSIDE_MIN_MIB, IN.ALONGSIDE_MAX_MIB) == (D.USB_MIN_MIB, D.USB_CAP_MIB), "the Alongside range is the firmware's own")

        # the hardware test's answer is remembered (two numbers) and goes stale after 30 days
        bdir = os.path.join(work, "b2"); os.makedirs(bdir)
        rep = D.Report(_report(extra="result space_verdict=ok\nresult space_effective_mib=200\nresult space_usb_mib=72\n"))
        ok(IN.write_hint(bdir, rep, now=lambda: 5000) and json.load(open(os.path.join(bdir, IN.HINT_FILE))) == {"alongside_mib": 72, "when": 5000}, "the hint file holds the size and the time, nothing else")
        got = IN.read_hint(bdir, now=lambda: 5000 + 86400)
        ok(got["alongside_mib"] == 72 and got["data_free_mib"] is None and IN.read_hint(bdir, now=lambda: 5000 + 31 * 86400) is None and IN.read_hint(work) is None, "read back; too old or missing: unknown")
    finally:
        shutil.rmtree(work, ignore_errors=True)



def test_inside_sizes_are_limited_by_the_real_free_space_when_the_mx5_drive_is_only_partly_reserved():
    """Older MX5s do not fully allocate the original firmware's drive file. Writing FLEX.IMG
    through USB Transfer then takes real blocks on the data partition, one for one, so the sizes
    offered are min(FAT free - 200, data free - an Alongside drive still to come - 600). With a
    hardware test the numbers are exact; without one the worst case is assumed and the app says
    that a hardware test gives the exact number. A fully allocated drive is limited by its FAT only."""
    from hrpatch import inside as IN
    work = tempfile.mkdtemp(prefix="hrtest-sparse-")
    try:
        # JP's MX5, from its hardware test: the file is 2600 MiB, 879 MiB of it really on disk; the data
        # partition has 1787792 KiB free of 3168108; the drive's FAT has about 1.8 GB empty.
        extra = ("result stock_usb_img=yes\nresult stock_usb_img_bytes=2726297600\nresult stock_usb_img_kb=899860\n"
                 "result space_verdict=ok\nresult space_effective_mib=1745\nresult space_usb_mib=256\n")
        rep = D.Report(_report(data=(3168108, 1787792), extra=extra))
        ok(IN.write_hint(work, rep, now=lambda: 9000), "the hardware test's numbers are remembered")
        hint = IN.read_hint(work, now=lambda: 9000)
        ok(hint == {"alongside_mib": 256, "data_free_mib": 1745, "stock_alloc_mib": 878, "stock_size_mib": 2600, "alongside_present": False}, f"numbers only: {hint}")
        st = IN.Storage(2600, 1800, hint=hint)
        ok(st.fat_max == 1600 and st.data_limit() == (1745 - 256 - 600, "exact") and st.inside_max == 889 and st.sizes() == [256, 512] and 1536 not in st.sizes() and st.limited_by_data() == "exact",
           f"JP's MX5: the FAT would allow 1536 MB, the data partition allows 889: {st.sizes()} {st.data_limit()}")
        ok(st.recommend() == "alongside", "and Alongside is known to give 256 MB there, so it is recommended")
        ind = "\n".join(IN.indicator(st))
        ok("Inside     up to 512 MB, you choose (512 MB suggested)" in ind and "The MX5 drive's space is only partly reserved (from your last hardware" in ind
           and "Inside uses real free space on the MX5, and 600 MB stay free there." in ind, f"the indicator says why: {ind}")
        st2 = IN.Storage(2600, 1800, hint=dict(hint, alongside_present=True))
        ok(st2.sizes() == [256, 512, 1024] and 1536 not in st2.sizes(), f"with the Alongside drive already there its 256 MB are not counted twice: {st2.sizes()}")
        ok(rep.stock_reserved_words() == "The MX5 drive's space is only partly reserved (878 of 2600 MB): Inside uses real free space on the MX5", f"the hardware test says it in plain words: {rep.stock_reserved_words()}")

        later = IN.Storage(2600, 1500, hint=hint)            # 1100 MB used now, 878 were allocated at the test: 222 MB more are gone
        ok(later.data_limit() == (889 - 222, "exact") and later.sizes() == [256, 512], f"files copied to the MX5 since the hardware test are counted: {later.data_limit()}")

        # no hardware test: the worst case, from what the computer sees (the FAT's used space), and it says so
        st = IN.Storage(2600, 1800)
        ok(st.data_limit() == (3093 - 480 - 800 - 256 - 600, "estimate") and st.sizes() == [256, 512] and 1536 not in st.sizes() and st.limited_by_data() == "estimate",
           f"unknown: sparse is assumed: {st.data_limit()} {st.sizes()}")
        ind = "\n".join(IN.indicator(st))
        ok("On older MX5s the drive's space is only partly reserved" in ind and "The hardware test gives the exact number." in ind, "and the app says a hardware test gives the exact number")
        ok(all(IN.Storage(2600, free).sizes()[-1] + (2600 - free) + 480 + 256 + 600 <= 3093 for free in range(0, 2601, 25) if IN.Storage(2600, free).sizes())
           and IN.Storage(2600, 700).sizes() == [],
           "without a hardware test, whatever is offered leaves 600 MB on the partition even if the drive's file is sparse and an Alongside drive is still made")
        ok(1536 not in IN.Storage(2600, 2188).sizes() and IN.Storage(2600, 2188).sizes() == [256, 512, 1024], "412 MB of MX5 files and no hardware test: up to 1024 MB")
        ok((IN.DATA_KEEP_FREE_MIB, IN.DATA_PARTITION_MIB) == (600, 3093), "600 MB always stay free on the data partition; the partition is 3168108 KiB")

        # fully allocated (the usual MX5): as before, the FAT alone decides, with or without free space on the partition
        full = D.Report(_report(data=(3168108, 250000), extra="result stock_usb_img=yes\nresult stock_usb_img_bytes=2726297600\nresult stock_usb_img_kb=2662404\n"
                                                              "result space_verdict=ok\nresult space_effective_mib=244\nresult space_usb_mib=116\n"))
        IN.write_hint(work, full, now=lambda: 9000)
        st = IN.Storage(2600, 2188, hint=IN.read_hint(work, now=lambda: 9000))
        ok(st.data_limit() == (None, "full") and st.sizes() == [256, 512, 1024, 1536] and st.limited_by_data() is None and st.alongside == 116 and st.recommend() == "inside",
           f"fully allocated: offered as today: {st.sizes()}")
        ok(full.stock_reserved_words() == "The MX5 drive's space is fully reserved", "and the hardware test says so")
        ok(D.Report(_report(extra="result stock_usb_img=yes\nresult stock_usb_img_bytes=2726297600\nresult stock_usb_img_kb=899860\nresult stock_usb_img_reserved=full\n")).stock_reserved_words()
           == "The MX5 drive's space is fully reserved" and D.Report(_report()).stock_reserved_words() is None, "the MX5's own line wins over the app's sum; a report without the numbers says nothing")
        # partly allocated but with room for every unallocated block: no limit either
        roomy = dict(hint, data_free_mib=3000, stock_alloc_mib=2000)
        ok(IN.Storage(2600, 2188, hint=roomy).data_limit() == (None, "exact") and IN.Storage(2600, 2188, hint=roomy).sizes() == [256, 512, 1024, 1536], "holes that all fit beside the margin: no limit")
        probe = open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh"), encoding="utf-8").read()
        ok('echo "result stock_usb_img_reserved=$stock_usb_img_reserved"' in probe and '"$((stock_usb_img_kb + 4096))" -ge "$((stock_usb_img_bytes / 1024))"' in probe, "the MX5 reports full or partial itself")
    finally:
        shutil.rmtree(work, ignore_errors=True)



def test_inside_saved_map_is_used_only_while_every_byte_it_was_read_from_is_unchanged():
    """The start-up speed-up. After a start in which every check held, the FAT reader's result is
    saved with a SHA-256 over everything it had read (sector 0, the boot sector, the first FAT,
    every folder sector) and over the script itself. The next start hashes the same bytes again,
    which takes about a second on an MX5 instead of about thirty, and uses the saved lines only
    when the hash is the same: then the reader would have printed exactly those lines. Any change
    to a dirty bit, a FAT, the boot sector or a folder runs the whole reader again. Flex's own
    writes (the data of FLEX.IMG) change none of those bytes."""
    code = open(INSIDE_SH, encoding="utf-8").read()
    ok('1536, "u4")' in code and "if (fat0 != 268435200 + bs[21]) stop(\"fat-unreadable\")" in code, "the FAT is read as whole entries, and entry 0 proves the byte order")
    ok(code.count("examine save") == 1 and code[code.index("do_check() {"):].count("examine;") == 1 and "cache_save" not in code[code.index("do_check() {"):],
       "only a start uses and saves the map; the hardware test reads everything and saves nothing")
    if not sys.platform.startswith("linux"):
        print(SHELL_SKIP)
        return
    import hashlib
    work = tempfile.mkdtemp(prefix="hrtest-saved-")
    try:
        img = os.path.join(work, "stage", "Evil", "usb.img"); os.makedirs(os.path.dirname(img))
        v, chain = _inside_fat()
        v.write(img)
        evil = os.path.join(work, "data", "Evil"); os.makedirs(evil)
        saved = os.path.join(evil, "az01-inside.map")
        env = dict(os.environ, LC_ALL="C", AZ01_STAGE_MP=os.path.join(work, "stage"), AZ01_STOCK_IMG=img, AZ01_DATA_MP=os.path.join(work, "data"),
                   AZ01_INSIDE_RUN=os.path.join(work, "run"), AZ01_INSIDE_MAP="hrtest-never", AZ01_INSIDE_DIO="/nonexistent", AZ01_SCREEN="/nonexistent", AZ01_INSIDE_TELL_S="0",
                   AZ01_INSIDE_LOOP_MAP=os.path.join(work, "no-loop7"), AZ01_INSIDE_LOOP_RO=os.path.join(work, "no-loop6"), AZ01_INSIDE_LOOP_FMT=os.path.join(work, "no-loop1"))
        def start(**over):
            r = subprocess.run(["sh", INSIDE_SH, "start"], capture_output=True, text=True, env=dict(env, **over), stdin=subprocess.DEVNULL, timeout=300)
            m = re.search(r"NOT in use \(([a-z0-9-]+)\).*Reading the FAT took (\d+) ms \(saved map: ([a-z]+)\)", r.stdout)
            assert r.returncode == 0 and m, r.stdout + r.stderr
            return m.group(1), m.group(3)
        def poke(offset, data):
            with open(img, "r+b") as f:
                f.seek(offset); old = f.read(len(data)); f.seek(offset); f.write(data)
            return old
        scan = subprocess.run(["sh", INSIDE_SH, "scan", img], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=300).stdout
        ok(scan.rstrip().endswith("status=ok"), "the drive passes every check")
        # no loop devices here (not root): the map itself cannot be built ("dm"), which is after everything this test is about
        ok(start(AZ01_INSIDE_CACHE="no") == ("dm", "off") and not os.path.exists(saved), "turned off: nothing is saved")
        ok(start() == ("dm", "miss") and os.path.isfile(saved), "first start: the whole reader runs and its result is saved")
        text = open(saved).read().split("\n")
        n = int(text[2].split("=")[1])
        ok(text[0].startswith("key=") and len(text[0]) == 68 and text[1] == "sum=" + hashlib.sha256("\n".join(text[2:]).encode()).hexdigest() and n >= 3
           and all(re.fullmatch(r"dir \d+ \d+", l) for l in text[3:3 + n]) and "\n".join(text[3 + n:]) == scan,
           f"the saved file: a key, its own checksum, the folder sectors that were read ({n}), and the reader's lines exactly")
        ok("PRIVATE" not in open(saved).read() and "FLEX" not in open(saved).read().replace("FLEX/flex.img", ""), "numbers only: no file or folder name")
        ok(start() == ("dm", "hit") and start() == ("dm", "hit"), "nothing changed: the saved map is used")
        state = open(os.path.join(evil, "az01-inside.state")).read()
        ok("cache=hit" in state, "the state file says so, for the hardware test")
        # Flex writing into its own drive changes none of the bytes the reader reads
        data0 = (v.data512 + (chain[0] - 2) * v.spc) * 512
        poke(data0, b"FLEX WROTE HERE" * 100)
        ok(start() == ("dm", "hit"), "Flex's own data changed: still the saved map")
        boot = v.start * 512; fat1 = (v.start + v.rsvd) * 512; fat2 = fat1 + v.fatsz * 512
        # 1. the dirty bit
        old = poke(boot + 65, b"\x01")
        ok(start() == ("dirty-boot", "miss"), "the dirty bit in the boot sector: the saved map is not used, and the drive is refused")
        poke(boot + 65, old)
        ok(start() == ("dm", "hit"), "clean again, byte for byte as before: used again")
        # 2. the clean-shutdown bit in FAT entry 1 (both FATs)
        olds = [poke(f + 4, (0x07FFFFFF).to_bytes(4, "little")) for f in (fat1, fat2)]
        ok(start() == ("dirty-fat", "miss"), "the clean-shutdown bit in the FAT: refused")
        [poke(f + 4, o) for f, o in zip((fat1, fat2), olds)]
        # 3. another file's chain grows (what the original firmware does when it writes a file): same map, but read again
        free = v.cluster_at_mib(590)
        [poke(f + free * 4, (0x0FFFFFFF).to_bytes(4, "little")) for f in (fat1, fat2)]
        ok(start() == ("dm", "miss") and start() == ("dm", "hit"), "a FAT entry elsewhere changed: the whole reader runs once, saves, and the next start uses it")
        # 4. the second FAT alone differs
        old = poke(fat2 + free * 4, b"\x00\x00\x00\x00")
        ok(start() == ("fats-differ", "miss"), "the two FATs differ: refused, saved map or not")
        poke(fat2 + free * 4, old)
        ok(start() == ("dm", "hit"), "FATs the same again: used again")
        # 5. a folder changes: an entry in a SUBFOLDER (a file size), which is in no FAT
        sub = (v.data512 + (7 - 2) * v.spc) * 512
        old = poke(sub + 2 * 32 + 28, (4096).to_bytes(4, "little"))
        ok(start() == ("dm", "miss"), "one byte in a subfolder changed: the whole reader runs")
        ok(start() == ("dm", "hit"), "and its new result is saved")
        # 6. a file in the top folder now STARTS inside FLEX.IMG (a cross-link only a folder shows): refused
        root = (v.data512 + (v.root - 2) * v.spc) * 512
        ent = root + 2 * 32                                  # the first file in the top folder
        old = poke(ent + 26, (chain[5] & 0xFFFF).to_bytes(2, "little")); old_hi = poke(ent + 20, (chain[5] >> 16).to_bytes(2, "little"))
        ok(start() == ("shared", "miss"), "another file now starts inside FLEX.IMG: caught, because folders are part of the hash")
        poke(ent + 26, old); poke(ent + 20, old_hi)
        ok(start() == ("dm", "hit"), "undone: used again")
        # 7. the saved file itself is damaged, cut short, or from another version of the script
        body = open(saved).read()
        open(saved, "w").write(body.replace("map 0 ", "map 8 ", 1))
        ok(start() == ("dm", "miss") and open(saved).read() == body, "a changed line in the saved file: its checksum fails, it is not used, and it is written again")
        open(saved, "w").write(body[:len(body) // 2])
        ok(start() == ("dm", "miss"), "half a file: not used")
        other = os.path.join(work, "inside-other.sh"); open(other, "w").write(code + "\n# another version\n")
        r = subprocess.run(["sh", other, "start"], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=300)
        ok("saved map: miss" in r.stdout, "a different script does not trust a map saved by another one")
        ok(start() == ("dm", "miss") and start() == ("dm", "hit"), "and back")
        # 8. the image's size
        with open(img, "r+b") as f:
            f.truncate(os.path.getsize(img) + 512)
        ok(start()[1] == "miss", "the image file's size changed: read again")
        # the hardware test: reads everything, says whether the saved map is valid and the same as what it just read, writes nothing
        before = open(saved, "rb").read(); start()
        before = open(saved, "rb").read()
        r = subprocess.run(["sh", INSIDE_SH, "check"], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=300)
        kv = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
        ok(kv.get("cache") == "valid" and kv.get("cache_ms", "").isdigit() and kv.get("last_cache") == "hit" and open(saved, "rb").read() == before
           and len(r.stdout.splitlines()) <= 20 and all(re.fullmatch(r"[a-z_]+=[A-Za-z0-9-]+", l) for l in r.stdout.splitlines()),
           f"check: cache=valid, its time, the last start's use; nothing written; at most 20 plain lines: {r.stdout}")
        poke(boot + 65, b"\x01")
        r = subprocess.run(["sh", INSIDE_SH, "check"], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=300)
        ok("reason=dirty-boot" in r.stdout and "cache=none" in r.stdout, "check on a refused drive: the saved map is not looked at")
        ok(not [n for n in os.listdir(os.path.join(work, "run")) if n not in ("state",)], f"no scratch files stay behind: {os.listdir(os.path.join(work, 'run'))}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_a_failed_format_or_a_dangling_link_always_ends_with_the_alongside_drive_back():
    """If the map is built but the inner drive cannot be made usable, or the map is gone while
    Flex's fixed path still points at it, the Alongside image, its flag and its notes come back
    BEFORE Flex's create_usb_img looks: it must never create its image through a dangling link
    (that would be a 256 MiB file in /dev, which is memory). The start case needs the MX5's
    kernel and is run in the emulator; the hook and the half-done case run here."""
    code = open(INSIDE_SH, encoding="utf-8").read()
    fail = code[code.index("elif ! use_inside; then"):code.index(': > "$RUN/active"')]
    ok(fail.index("REASON=format") < fail.index("map_remove") < fail.index("use_alongside"), "start: a failed format removes the map and then puts Alongside back")
    hook = code[code.index("do_create_hook() {"):code.index("do_check() {")]
    ok(hook.index('[ -L "$USB_IMG" ] && [ ! -b "$USB_IMG" ]') < hook.index("use_alongside") < hook.index('[ -e "$RUN/active" ] && [ -b "$MAPDEV" ] || return 0'),
       "create-hook: a link that does not lead to a block device is undone first of all")
    if not sys.platform.startswith("linux"):
        print(SHELL_SKIP)
        return
    work = tempfile.mkdtemp(prefix="hrtest-fallback-")
    try:
        def scene(name, link):
            w = os.path.join(work, name); evil = os.path.join(w, "data", "Evil"); os.makedirs(evil); os.makedirs(os.path.join(w, "stage", "Evil"))
            put = lambda n, d: open(os.path.join(evil, n), "wb").write(d)
            put("usb.alongside.img", b"ALONGSIDE IMAGE"); put("new_usb_flag.alongside", b"alongside flag\n")
            put("unpacked_presets.alongside", b"alongside note\n"); put("az01-inside.setaside", b"")
            if link == "dangling":
                os.symlink(os.path.join(w, "no-such-map"), os.path.join(evil, "usb.img")); put("new_usb_flag", b"exfat\n"); put("unpacked_presets", b"inside note\n")
            elif link == "file":                             # the worst case after the bug: a regular file where the map was
                open(os.path.join(w, "was-map"), "wb").write(b"x"); os.symlink(os.path.join(w, "was-map"), os.path.join(evil, "usb.img")); put("new_usb_flag", b"exfat\n")
            env = dict(os.environ, LC_ALL="C", AZ01_STAGE_MP=os.path.join(w, "stage"), AZ01_STOCK_IMG=os.path.join(w, "stage", "Evil", "usb.img"), AZ01_DATA_MP=os.path.join(w, "data"),
                       AZ01_INSIDE_RUN=os.path.join(w, "run"), AZ01_INSIDE_MAP="hrtest-never", AZ01_INSIDE_DIO="/nonexistent", AZ01_SCREEN="/nonexistent", AZ01_INSIDE_TELL_S="0",
                       AZ01_INSIDE_LOOP_MAP=os.path.join(w, "no-loop7"), AZ01_INSIDE_LOOP_RO=os.path.join(w, "no-loop6"), AZ01_INSIDE_LOOP_FMT=os.path.join(w, "no-loop1"))
            return w, evil, env
        def back(evil):
            img = os.path.join(evil, "usb.img")
            return (not os.path.islink(img) and os.path.isfile(img) and open(img, "rb").read() == b"ALONGSIDE IMAGE"
                    and open(os.path.join(evil, "new_usb_flag"), "rb").read() == b"alongside flag\n" and open(os.path.join(evil, "unpacked_presets"), "rb").read() == b"alongside note\n"
                    and not any(os.path.exists(os.path.join(evil, n)) for n in ("usb.alongside.img", "new_usb_flag.alongside", "unpacked_presets.alongside", "az01-inside.setaside")))
        for link in ("dangling", "file"):
            w, evil, env = scene("hook-" + link, link)
            r = subprocess.run(["sh", INSIDE_SH, "create-hook"], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=60)
            ok(r.returncode == 0 and back(evil), f"create-hook, link {link}: Alongside is back, so create_usb_img finds its image: {sorted(os.listdir(evil))} {r.stdout} {r.stderr[-200:]}")
            ok("back to the Alongside drive before Flex looks at it" in r.stdout and "mode=alongside" in open(os.path.join(evil, "az01-inside.state")).read(), "and it is logged and recorded")
            if link == "dangling":
                ok(open(os.path.join(evil, "unpacked_presets.inside"), "rb").read() == b"inside note\n" and not os.path.exists(os.path.join(w, "no-such-map")), "the inner drive's note is kept apart; nothing was created through the link")
            else:
                ok(open(os.path.join(w, "was-map"), "rb").read() == b"x", "the file the link led to is not written")
        # a start after a half-done switch (set aside, but the link never made): put back first of all, whatever the start then finds
        w, evil, env = scene("start-half", None)
        r = subprocess.run(["sh", INSIDE_SH, "start"], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=60)
        ok(r.returncode == 0 and back(evil), f"start after a half-done switch: Alongside is back: {sorted(os.listdir(evil))} {r.stderr[-200:]}")
        ok(re.search(r"NOT in use \(no-stock-image\).*Reading the FAT took \d+ ms \(saved map: off\), all of it \d+ ms\.", r.stdout) and re.search(r"memory before the app starts \(kB\): MemTotal:\d+", r.stdout)
           and re.search(r"data partition before the app starts \(kB\): total:\d+ used:\d+ free:\d+", r.stdout), f"the start's lines hold the scan time, memory and the data partition's free space: {r.stdout}")
        # nothing set aside and a real Alongside image: a hook call changes nothing
        w, evil, env = scene("plain", None)
        for n in ("usb.alongside.img", "new_usb_flag.alongside", "unpacked_presets.alongside", "az01-inside.setaside"):
            os.remove(os.path.join(evil, n))
        open(os.path.join(evil, "usb.img"), "wb").write(b"REAL"); before = sorted(os.listdir(evil))
        r = subprocess.run(["sh", INSIDE_SH, "create-hook"], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=60)
        ok(r.returncode == 0 and sorted(os.listdir(evil)) == before and r.stdout == "", "an ordinary Alongside drive: the hook does nothing")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_storage_step_backs_up_read_only_writes_the_flex_drive_and_ejects():
    """Inside, end to end against a folder: the backup is read from a read-only mount and checked
    (count, sizes, checksums); FLEX/FLEX.IMG is written stamped, at the chosen size, and hidden;
    what the computer's own system added is removed and nothing else changes; the drive is read
    back after a re-mount; the app ejects it and only then sends the user to Sync. No file or
    folder name of the user's reaches the log."""
    from hrpatch import inside as IN
    work = tempfile.mkdtemp(prefix="hrtest-stor2-")
    saved_min, saved_sizes = IN.MIN_MIB, IN.SIZES_MIB
    try:
        IN.MIN_MIB, IN.SIZES_MIB = 1, (2, 4, 8)             # MB-sized, so the test writes little
        drive = _mx5_drive(work); os.makedirs(os.path.join(work, "dest"))
        os.makedirs(os.path.join(drive, ".fseventsd")); open(os.path.join(drive, ".fseventsd", "fseventsd-uuid"), "wb").write(b"x")
        open(os.path.join(drive, "._PRIVATE thing"), "wb").write(b"x")
        mine = {k: v for k, v in _tree(drive).items() if not k.startswith(".")}
        out, said, lines, vols = _run_storage(["continue", "backup", "inside", "4", "synced"], drive, usage=(2600, 2188))
        text, log = "\n".join(said), "\n".join(lines)
        ok(out["mode"] == "inside" and out["mib"] == 4 and out["file_ok"] and out["others_unchanged"] and out["hidden"] and out["junk_left"] == 0 and out["backup_readonly"],
           f"the result: {out}")
        ok(vols.calls == ["remount ro", "remount rw", "hide FLEX.IMG", "hide FLEX", "remount ro", "eject"], f"read-only for the backup, for writing only to write, read back read-only, then ejected: {vols.calls}")
        img = os.path.join(drive, "FLEX", "FLEX.IMG")
        data = open(img, "rb").read()
        ok(len(data) == 4 * IN.MIB and all(data[i * 512:i * 512 + 16] == b"MX5FLEX\0" + i.to_bytes(8, "little") and not any(data[i * 512 + 16:i * 512 + 512]) for i in (0, 1, 2047, 2048, 8191)),
           "FLEX/FLEX.IMG: the chosen size, every sector stamped with its own index")
        now = _tree(drive)
        ok({k: v for k, v in now.items() if not k.startswith("FLEX/")} == mine and sorted(os.listdir(drive)) == sorted(["Blocks", "FLEX", "Rigs", "Setlists"]),
           "the MX5's own files are as they were, and the computer's housekeeping files are gone")
        ok(out["backup"] and _tree(out["backup"]) == mine and "Backed up 3 files, 1 MB" in text and "The number of files, the sizes and the checksums all match." in text,
           "the backup holds exactly the MX5's files (not the Flex drive, not housekeeping files), and says what was checked")
        ok("Reading the MX5's drive read-only." in text and "Writing ... done: 4 MB in 0:00 (too quick to time)" in text, "it says how it read, and how long writing took")
        i_eject, i_sync = text.index("Ejecting the MX5's drive ... done, it was closed cleanly."), text.index("tap Sync and wait until it has finished.")
        ok(text.index("Don't touch the MX5 or the cable yet.") < text.index("Why wait: if the cable is pulled before the eject has finished") < i_eject < i_sync
           and "Then turn the MX5 off." in text and "Flex Prime's drive: Inside, 4 MB." in text, "eject first, confirmed; then Sync; what an early unplug does and how to fix it")
        ok(all(l in text for l in IN.LEFT_BEHIND["darwin"].split("\n")) and all(k in IN.LEFT_BEHIND and max(map(len, IN.LEFT_BEHIND[k].split("\n"))) < 78 for k in ("darwin", "win32", "linux")),
           "what stays behind is said for this platform")
        clock = iter([0.0] + [i * 8.0 for i in range(1, 50)])
        took = IN.write_file(os.path.join(work, "t"), 2, now=lambda: next(clock), fsync=lambda fd: None) if os.makedirs(os.path.join(work, "t")) is None else 0
        ok(took == 8.0 and IN.time_words(took * 1024 / 2) == "68:16", "the time is measured around the whole write, pushes to the MX5 included; per GB follows from it")
        ok("PRIVATE" not in log and work not in log and "Saved to the backup folder." in log, "no file name, folder name or path of the user's in the log")
        ok("If Flex Prime was on this MX5 before with its drive Alongside, that drive" in text, "switching to Inside: the old drive stays, nothing is moved, and how to copy across")

        # ---- a second install: the drive is there. Keep it (nothing written), or switch to Alongside (renamed, not erased)
        out, said, _l, vols = _run_storage(["continue", "no", "keep", "synced"], drive, usage=(2600, 2184))
        text = "\n".join(said)
        ok(out["mode"] == "inside" and out["mib"] == 4 and out["backup"] is None and vols.calls == ["eject"] and open(img, "rb").read() == data
           and "No backup will be made." in text and "  F Flex drive     4 MB (already inside)" in text, f"keep: nothing is written, and the refused backup is warned about: {vols.calls}")
        out, said, _l, vols = _run_storage(["continue", "no", "alongside", "switch", "synced"], drive, usage=(2600, 2184))
        text = "\n".join(said)
        ok(out["mode"] == "alongside" and not os.path.exists(img) and open(os.path.join(drive, "FLEX", "FLEX.OLD"), "rb").read() == data
           and "renamed" in text and "Nothing is moved for you." in text and "Flex Prime's drive: Alongside." in text, "switch to Alongside: the Flex drive is set aside with its files, and it says so plainly")
        out, said, _l, vols = _run_storage(["continue", "no", "old", "synced"], drive, usage=(2600, 2184))
        ok(out["mode"] == "inside" and out["mib"] == 4 and open(img, "rb").read() == data and not os.path.exists(os.path.join(drive, "FLEX", "FLEX.OLD")), "and it can be used again later")
        out, said, _l, vols = _run_storage(["continue", "no", "new", "keep", "synced"], drive, usage=(2600, 2184))
        ok(out["mode"] == "inside" and open(img, "rb").read() == data and "the files in it are erased" in "\n".join(said), "a new drive over an old one is asked about first; 'keep' keeps it")

        # ---- an unfinished file (the cable was pulled while writing): never offered as it is
        open(img, "wb").write(data[:IN.MIB + 512])
        st = IN.measure(drive)
        ok(st.flex_bad and st.recommend() != "keep", "an unfinished Flex drive file is recognised")
        out, said, _l, vols = _run_storage(["continue", "no", "inside", "2", "synced"], drive, usage=(2600, 2184))
        ok(out["mode"] == "inside" and out["mib"] == 2 and os.path.getsize(img) == 2 * IN.MIB and "unfinished: it has to be made again" in "\n".join(said), "it is made again")

        # ---- Windows: no read-only mount without administrator rights; said, and the eject falls back to the user
        shutil.rmtree(os.path.join(drive, "FLEX"))
        v = _FakeVols(drive, "win32", can=False, eject_ok=False)
        real_exists, state = v._exists, {"n": 0}
        def exists(path):
            state["n"] += 1
            return state["n"] < 3
        v._exists = exists
        out, said, _l, _v = _run_storage(["continue", "backup", "inside", "2", "synced"], drive, usage=(2600, 2188), vols=v)
        text = "\n".join(said)
        ok(out["mode"] == "inside" and not out["backup_readonly"] and not out["reread"] and "can't mount it read-only without administrator rights; the backup only reads" in text
           and "I couldn't eject it from here." in text and "Waiting for the HeadRush drive to be ejected ... done." in text and all(l in text for l in IN.LEFT_BEHIND["win32"].split("\n")),
           "Windows: said plainly, and the app waits until the user has ejected")
    finally:
        IN.MIN_MIB, IN.SIZES_MIB = saved_min, saved_sizes
        shutil.rmtree(work, ignore_errors=True)


def test_storage_system_commands_per_platform():
    """The exact system commands: read-only and out of the Finder's sight on macOS, udisks on
    Linux, the Explorer's own Eject on Windows; none needs administrator rights, and an unmount
    only counts when the volume is really gone."""
    from hrpatch import inside as IN
    class Disks:
        def __init__(self): self.mount = "/Volumes/HEADRUSH"
        def candidates(self):
            return [{"id": "/dev/disk9", "vidpid": "0763:5016", "volumes": [{"label": "HeadRush", "mount": self.mount, "dev": "/dev/disk9s1"}]},
                    {"id": "/dev/disk8", "vidpid": "0763:5017", "volumes": [{"label": "MX5REPORT", "mount": "/Volumes/MX5REPORT", "dev": "/dev/disk8s1"}]}]
    def make(platform, fail=()):
        disks, calls = Disks(), []
        def call(argv, timeout=120):
            calls.append(" ".join(argv))
            if any(f in " ".join(argv) for f in fail):
                return 1, ""
            if "unmount" in argv: disks.mount = None
            elif "mount" in argv: disks.mount = "/Volumes/HEADRUSH 1"
            return 0, ""
        return IN.Volumes(platform=platform, call=call, disks=disks), calls, disks
    v, calls, _d = make("darwin")
    found = v.find()
    ok(len(found) == 1 and (found[0].mount, found[0].dev, found[0].disk) == ("/Volumes/HEADRUSH", "/dev/disk9s1", "/dev/disk9"), "the MX5's drive is found by the USB identity of the original firmware's USB Transfer")
    ok(v.remount(found[0], readonly=True) == "/Volumes/HEADRUSH 1" and calls == ["diskutil unmount /dev/disk9s1", "diskutil mount readOnly nobrowse /dev/disk9s1"], f"macOS, read-only: {calls}")
    del calls[:]
    ok(v.remount(found[0], readonly=False) and calls == ["diskutil unmount /dev/disk9s1", "diskutil mount nobrowse /dev/disk9s1"], f"macOS, for writing: {calls}")
    del calls[:]
    ok(v.eject(found[0]) is True and calls == ["diskutil unmount /dev/disk9s1", "diskutil eject /dev/disk9"] and v.hide("/x/FLEX") and calls[-1] == "chflags hidden /x/FLEX", f"macOS, eject and hide: {calls}")
    v, calls, _d = make("darwin", fail=("nobrowse",))
    ok(v.remount(v.find()[0], readonly=True) and calls[-1] == "diskutil mount readOnly /dev/disk9s1" and "mount: without nobrowse" in v.notes, "an older diskutil: the same without nobrowse, noted")
    v, calls, _d = make("darwin", fail=("unmount",))
    d = v.find()[0]
    ok(v.remount(d, readonly=True) is None and v.eject(d) is False, "a refused unmount is not a clean unmount")
    v, calls, _d = make("linux")
    d = v.find()[0]
    ok(v.remount(d, readonly=True) and calls == ["udisksctl unmount -b /dev/disk9s1", "udisksctl mount -b /dev/disk9s1 -o ro"] and v.eject(d) and calls[-1] == "udisksctl unmount -b /dev/disk9s1", f"Linux: {calls}")
    gone = {"n": 0}
    def exists(p):
        gone["n"] += 1; return gone["n"] < 2
    calls = []
    w = IN.Volumes(platform="win32", call=lambda argv, timeout=120: (calls.append(argv), (0, ""))[1], disks=Disks(), exists=exists)
    d = IN.Drive("E:\\", None, "\\\\.\\PhysicalDrive3")
    ok(not w.can_remount(d) and w.remount(d, True) is None and w.eject(d) is True and calls[0][0] == "powershell.exe" and "ParseName('E:')" in calls[0][-1] and "InvokeVerb('Eject')" in calls[0][-1],
       "Windows: no re-mount; the eject is the Explorer's own, confirmed by the drive letter going away")
    ok(w.hide("E:\\FLEX") and calls[-1] == ["attrib", "+h", "+s", "E:\\FLEX"], "Windows: hidden and system")
    ok(IN._call.__defaults__ == (120,) and "c_env()" in open(os.path.join(ROOT, "hrpatch", "inside.py"), encoding="utf-8").read(), "system tools run with untranslated output")



def test_a_small_alongside_drive_is_said_at_install_time_in_one_short_line():
    """A tester's 48 MB Alongside drive could not save a rig until the demo song and models were
    deleted: Flex Prime's first start fills 26.5 MiB of it, exFAT takes 3. The minimum stays at
    48 MB (a small drive is still better than an MX5 that does not start), but the storage step
    says so when the hardware test has shown that Alongside would be small: in the reason for
    recommending Inside, and in one line when Alongside is chosen anyway. Nothing when the size
    is unknown or 80 MB and more."""
    from hrpatch import inside as IN
    ok(IN.ALONGSIDE_MIN_MIB < IN.ALONGSIDE_SMALL_MIB == 80 < IN.ALONGSIDE_ENOUGH_MIB, "tight below 80 MB: about 50 MB free on a new drive from there")
    work = tempfile.mkdtemp(prefix="hrtest-small-")
    saved_min = (IN.MIN_MIB, IN.SIZES_MIB)
    try:
        IN.MIN_MIB, IN.SIZES_MIB = 1, (2, 4, 96)          # 96 MB is suggested; the test writes the 4 MB one
        tight = "tight: if saving a rig fails, delete the demo song or models."
        def run(name, answers, hint, usage=(2600, 2188)):
            d = _mx5_drive(os.path.join(work, name, "drive"))
            out, said, _lines, _v = _run_storage(answers, d, usage=usage, hint=hint)
            return out, "\n".join(str(x) for x in said)
        out, text = run("a", ["continue", "no", "alongside", "synced"], 48)
        ok(out["mode"] == "alongside" and "Recommended: Inside (Alongside's 48 MB is too small to save rigs reliably)" in text and f"  A 48 MB drive is {tight}" in text,
           "48 MB known, Alongside chosen anyway: the reason for Inside, and one line about the tight drive")
        ok(all(len(l) <= 86 for l in text.split("\n") if "48 MB" in l), "both lines fit the window")
        out, text = run("b", ["continue", "no", "inside", "4", "synced"], 48)
        ok(out["mode"] == "inside" and "too small to save rigs reliably" in text and tight not in text, "Inside chosen: the reason only")
        out, text = run("c", ["continue", "no", "alongside", "synced"], 79)
        ok(f"A 79 MB drive is {tight}" in text, "79 MB: still said")
        for name, hint in (("d", 80), ("e", 152), ("f", None)):
            out, text = run(name, ["continue", "no", "alongside", "synced"], hint)
            ok(tight not in text and "too small" not in text, f"{hint} MB: nothing more is said")
        out, text = run("h", ["skip", "skip"], 48)
        ok(out["mode"] == "alongside" and f"A 48 MB drive is {tight}" in text, "the storage step skipped: the one line all the same")
        out, text = run("i", ["skip", "skip"], 200)
        ok(tight not in text, "skipped with a roomy Alongside: nothing")
        out, text = run("g", ["continue", "no", "alongside", "synced"], 48, usage=(2600, 150))
        ok("Recommended: Alongside (Inside would not give more)" in text and f"A 48 MB drive is {tight}" in text, "no room Inside either: Alongside, with the one line")
    finally:
        IN.MIN_MIB, IN.SIZES_MIB = saved_min
        shutil.rmtree(work, ignore_errors=True)


def test_revert_asks_about_the_flex_drive_only_when_it_knows_of_one():
    """After a Revert the app says nothing about a FLEX folder unless it knows of a Flex drive
    inside the MX5's drive: from the install's storage step or from a hardware test's report.
    Then it states it (size, ready for the next install) and offers Keep it / Delete it now."""
    from hrpatch import inside as IN
    work = tempfile.mkdtemp(prefix="hrtest-del-")
    try:
        def run(answers, with_flex=True, extra=None, known=512):
            base = os.path.join(work, str(len(os.listdir(work)))); bdir = os.path.join(base, "build"); os.makedirs(bdir)
            drive = _mx5_drive(os.path.join(base, "drive"))
            if with_flex:
                os.makedirs(os.path.join(drive, "FLEX")); open(os.path.join(drive, "FLEX", "FLEX.IMG"), "wb").write(b"\0" * IN.MIB)
                if extra: open(os.path.join(drive, "FLEX", extra), "wb").write(b"mine")
            if known:
                IN.note_inside(bdir, known)
            mine = {k: v for k, v in _tree(drive).items() if not k.startswith("FLEX/")}
            ui = A.UI(); ui.in_tty = ui.out_tty = ui.color = False
            said = []; ui.say = lambda m="": said.append(m)
            ui._raw_input = lambda prompt, it=iter(answers): (said.append(prompt), next(it))[1]
            vols = _FakeVols(drive)
            res = IN.offer_delete(ui, build_dir=bdir, vols=vols, sleep=lambda s: None, now=lambda: 0.0)
            ok({k: v for k, v in _tree(drive).items() if not k.startswith("FLEX/")} == mine, "the MX5's own files are never touched")
            return res, drive, "\n".join(said), vols, bdir
        res, drive, text, vols, bdir = run([], known=None)
        ok(res == "none" and text == "" and vols.calls == [], f"nothing known: nothing is said or asked, although a folder is there: {text!r}")
        res, drive, text, vols, bdir = run(["keep"])
        ok(res == "kept" and vols.calls == [] and os.path.isdir(os.path.join(drive, "FLEX")) and IN.known_inside(bdir) == 512
           and "Flex Prime's 512 MB drive is still inside the MX5's drive, ready for your next install." in text and "Look for" not in text and "look" not in text,
           f"known: stated, and Keep it changes and looks at nothing: {text}")
        res, drive, text, vols, bdir = run(["delete", "synced"])
        ok(res == "deleted" and not os.path.exists(os.path.join(drive, "FLEX")) and vols.calls == ["eject"] and "start the MX5 and open USB Transfer" in text
           and IN.known_inside(bdir) is None, "Delete it now: USB Transfer, the folder is gone, eject and Sync, and it is forgotten")
        res, drive, text, vols, bdir = run(["delete", "synced"], extra="PRIVATE note.txt")
        ok(res == "kept" and os.path.isfile(os.path.join(drive, "FLEX", "PRIVATE note.txt")) and "could not be deleted" in text, "a FLEX folder holding anything else is not removed")
        res, drive, text, vols, bdir = run(["delete", "synced"], with_flex=False)
        ok(res == "none" and "There is no FLEX folder" in text and IN.known_inside(bdir) is None, "known but gone: said, and forgotten")
        # where the knowledge comes from: a hardware test's report ...
        bdir = os.path.join(work, "b2"); os.makedirs(bdir)
        space = "result space_verdict=ok\nresult space_effective_mib=300\nresult space_usb_mib=172\n"
        IN.write_hint(bdir, D.Report(_report(extra=space + "result inside_flex_img=yes\nresult inside_map=yes\nresult inside_mib=512\n")))
        ok(IN.known_inside(bdir) == 512, "a hardware test that found a 512 MB Flex drive: known")
        IN.write_hint(bdir, D.Report(_report(extra=space + "result inside_flex_img=no-folder\nresult inside_map=no\n")))
        ok(IN.known_inside(bdir) is None, "a hardware test that found none: forgotten (JP's case: no question after the Revert)")
        IN.note_inside(bdir, 256); IN.write_hint(bdir, D.Report(_report(extra=space + "result inside_flex_img=unknown\n")))
        ok(IN.known_inside(bdir) == 256, "a hardware test that could not look changes nothing")
        # ... and the install's storage step
        saved_min = IN.MIN_MIB, IN.SIZES_MIB
        IN.MIN_MIB, IN.SIZES_MIB = 1, (2, 4)                 # small sizes, so the test writes megabytes, not gigabytes
        try:
            d3 = _mx5_drive(os.path.join(work, "s1", "drive")); b3 = os.path.join(os.path.dirname(d3), "build")
            _run_storage(["continue", "no", "inside", "4", "synced"], d3, usage=(2600, 2188))
            ok(IN.known_inside(b3) == 4, f"the storage step made a Flex drive Inside: known, with its size: {IN.known_inside(b3)}")
            _run_storage(["continue", "no", "alongside", "switch", "synced"], d3, usage=(2600, 2184))
            ok(IN.known_inside(b3) == 4, "switched to Alongside: the drive is set aside, still inside, still known")
            d4 = _mx5_drive(os.path.join(work, "s2", "drive")); b4 = os.path.join(os.path.dirname(d4), "build"); os.makedirs(b4)
            IN.note_inside(b4, 64)
            _run_storage(["continue", "no", "alongside", "synced"], d4, usage=(2600, 2188))
            ok(IN.known_inside(b4) is None, "the storage step saw the drive without any: an old note is forgotten")
        finally:
            IN.MIN_MIB, IN.SIZES_MIB = saved_min
        src = open(os.path.join(ROOT, "hrpatch", "app.py"), encoding="utf-8").read()
        ok("IN.offer_delete(ui, build_dir=_build_dir(args))" in src and "If Flex Prime's drive was Inside" not in src + open(os.path.join(ROOT, "hrpatch", "inside.py"), encoding="utf-8").read(),
           "the Revert passes its build folder, and the old paragraph is gone")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_slow_usb_is_named_before_an_install_and_after_a_usb_test():
    """libusb reports the MX5 at full speed (USB 1.1): the install says so before anything is
    sent, with the likely cause and the fix, and lets the user check again or go on; the USB test
    says "works, but slow". A high-speed link, or a speed that cannot be told, says nothing."""
    from hrpatch import fastboot_usb as FU
    def run(speeds, answers):
        ui = A.UI(); ui.in_tty = ui.out_tty = ui.color = False
        said = []; ui.say = lambda m="": said.append(m)
        ui._raw_input = lambda prompt, it=iter(answers): (said.append(prompt), next(it))[1]
        it, waits = iter(speeds), []
        went_slow = A._warn_slow_usb(ui, "an install", slow=lambda: next(it) in FU.SLOW_SPEEDS, wait=lambda u: waits.append(1))
        return went_slow, "\n".join(said), waits
    slow, text, waits = run([3], [])
    ok(slow is False and text == "" and waits == [], "high speed: nothing is said")
    slow, text, waits = run([None], [])
    ok(slow is False and text == "", "a speed that cannot be told: nothing is said")
    slow, text, waits = run([2, 3], ["check"])
    ok(slow is False and waits == [1] and "This USB connection is slow. The MX5 has connected at the old USB 1.1 speed," in text
       and "about 12 times slower than normal: an install takes 8 to 9 minutes instead" in text
       and "the cable was plugged in while the MX5 restarted into" in text and "wait until the MX5 shows the update screen" in text, f"full speed: named, with cause and fix; after re-plugging it is checked again: {text}")
    slow, text, waits = run([2], ["continue"])
    ok(slow is True and waits == [] and "Going on over the slow connection." in text, "or the user goes on slowly")
    slow, text, waits = run([1, 2, 3], ["check", "check"])
    ok(slow is False and waits == [1, 1] and text.count("This USB connection is slow.") == 2, "low speed counts as slow too, and it asks as often as needed")
    ok(FU.SLOW_SPEEDS == (1, 2) and FU._Usb.SPEEDS[2].startswith("full") and FU._Usb.SPEEDS[3].startswith("high"), "libusb's codes: 1 low, 2 full are slow; 3 high is not")
    saved = FU.shared_usb
    try:
        class Usb:
            def __init__(self, n, sp): self.n, self.sp = n, sp
            def forget(self): pass
            def find(self): return [object()] * self.n
            def speed(self, found): return self.sp
        FU.shared_usb = lambda: Usb(1, 2)
        ok(FU.link_speed() == 2, "one device: its speed")
        FU.shared_usb = lambda: Usb(2, 2)
        ok(FU.link_speed() is None, "two devices: not told")
        def broken(): raise FU.TransportError("no libusb")
        FU.shared_usb = broken
        ok(FU.link_speed() is None, "no libusb: not told, never an error")
    finally:
        FU.shared_usb = saved
    code = open(os.path.join(ROOT, "hrpatch", "app.py"), encoding="utf-8").read()
    inst = code[code.index("def install(args):"):code.index("def restore(args):")]
    ok(inst.index("_warn_slow_usb(ui") < inst.index("_load_unlock(ui, mx5)") < inst.index("_flash_with_timer("), "the install warns before the unlock and before anything is sent")
    usb = code[code.index("def usb_test(args):"):]
    ok('"The USB connection works, but slow (' in usb and "_say_slow_usb(ui" in usb, "the USB test: works, but slow, with the same explanation")



def test_ci_runs_the_suites_on_linux_next_to_the_platform_builds():
    """The shell scripts made for the MX5 are only RUN by the tests on Linux. CI has a small job
    for that: every suite, test_check first, with BusyBox for the MX5's awk, no SKIP allowed,
    needing no platform build, and no installer is published unless it passed."""
    wf = open(os.path.join(ROOT, ".github", "workflows", "desktop.yml"), encoding="utf-8").read()
    job = wf[wf.index("\n  suites-linux:\n"):wf.index("\n  publish:\n")]
    ok("runs-on: ubuntu-" in job and "needs:" not in job, "a Linux job that waits for no other job")
    ok(job.index("python tests/test_check.py") < job.index("for t in roundtrip desktop spaces privacy; do") and 'python "tests/test_$t.py"' in job, "all five suites, test_check first")
    ok("busybox-static" in job and "LC_ALL: C" in job and job.count('grep -n') == 2 and "SKIP" in job, "BusyBox's awk, untranslated tool output, and a SKIP fails it")
    ok("needs: [compare, suites-linux]" in wf, "publishing waits for it")


# ---------------------------------------------------------------- dual boot trial (stage 1a)
def _trial_world(work, *, reply_ok=True):
    """A made-up MX5 for az01-dualboot-trial.sh: the data partition, the trial's files with true
    pins, /sys and /proc, and stand-ins for kexec and systemctl that only write down what they
    were asked."""
    shutil.rmtree(work, ignore_errors=True)
    def put(rel, data, mode=None):
        p = os.path.join(work, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "wb").write(data if isinstance(data, bytes) else data.encode())
        if mode: os.chmod(p, mode)
        return p
    z, i = b"KERNEL" * 100, b"070701" + b"RAMDISK" * 100
    put("share/zImage", z); put("share/initrd", i)
    put("share/pins", f"stock=2.7\nzimage_sha256={hashlib.sha256(z).hexdigest()}\ninitrd_sha256={hashlib.sha256(i).hexdigest()}\n")
    put("data/hybrid/keep", ""); put("data/Evil/usb.img", b"\0" * 64); put("data/Evil/new_usb_flag", "fat32\n")
    put("sys/kernel/kexec_loaded", "0\n"); put("sys/firmware/fdt", b"\xd0\x0d\xfe\xed")
    put("proc/cmdline", "console=ttyS2 root=PARTUUID=aaaa rootwait ro\n"); put("proc/uptime", "9.42 17.0\n")
    put("proc/meminfo", "MemTotal:        2048000 kB\nMemAvailable:    1900000 kB\n")
    put("bin/kexec", '#!/bin/sh\necho "$@" >> "$W/kexec.calls"\ncase "$1" in\n'
        '  -l) [ -n "${FAKE_KEXEC_FAILS:-}" ] && { echo "kexec_load failed: Operation not permitted" >&2; exit 1; }\n'
        '      [ -n "${FAKE_KEXEC_NO_FLAG:-}" ] || echo 1 > "$W/sys/kernel/kexec_loaded" ;;\n'
        '  -u) echo 0 > "$W/sys/kernel/kexec_loaded" ;;\nesac\nexit 0\n', 0o755)
    # a shutdown stops the script: the stand-in does the same, unless told to refuse or to do nothing
    put("bin/systemctl", '#!/bin/sh\necho "$@" >> "$W/systemctl.calls"\n[ -n "${FAKE_SYSTEMCTL_FAILS:-}" ] && exit 1\n'
        '[ -n "${FAKE_SYSTEMCTL_IDLE:-}" ] || kill -9 $PPID\nexit 0\n', 0o755)
    put("bin/screen", '#!/bin/sh\nprintf "%s\\n" "$@" > "$W/screen.said"\n', 0o755)
    return work


def _trial_run(work, reply, **env):
    script = os.path.join(ROOT, "hrpatch", "assets", "az01-dualboot-trial.sh")
    e = dict(os.environ, W=work, AZ01_DB_SHARE=os.path.join(work, "share"), AZ01_DB_DATA=os.path.join(work, "data"),
             AZ01_DB_RUN=os.path.join(work, "run"), AZ01_DB_SYS=os.path.join(work, "sys"), AZ01_DB_PROC=os.path.join(work, "proc"),
             AZ01_DB_KEXEC=os.path.join(work, "bin", "kexec"), AZ01_DB_SYSTEMCTL=os.path.join(work, "bin", "systemctl"),
             AZ01_DB_SCREEN=os.path.join(work, "bin", "screen"), AZ01_DB_DATA_WAIT_S="0", AZ01_DB_GONE_WAIT_S="0", LC_ALL="C")
    e.update(env)
    for f in ("kexec.calls", "systemctl.calls", "screen.said"):
        try: os.remove(os.path.join(work, f))
        except OSError: pass
    shutil.rmtree(os.path.join(work, "run"), ignore_errors=True)
    r = subprocess.run(["sh", script, "handover", reply], env=e, capture_output=True, text=True)
    def read(rel):
        p = os.path.join(work, rel)
        return open(p).read() if os.path.isfile(p) else None
    this = read("run/this-start") or ""
    said = ":".join(re.findall(r"(?m)^(?:decision|reason)=(.*)$", this))
    return r, said, read


TRIAL_13 = "f0 00 01 05 00 1a 41 00 01 05 f7"


def test_dualboot_trial_hands_over_only_on_1_and_3_and_fails_safe():
    """The trial's hand-over script on a made-up MX5: only the exact answer "1 and 3" loads and
    starts HeadRush's kernel, with exactly the files, device tree and command line it should;
    everything else, and every failed check, ends in the normal test with the reason; a hand-over
    that was not seen to reach the stock app is never followed by another at the next start."""
    from hrpatch import dualboot as DB
    code = open(os.path.join(ROOT, "hrpatch", "assets", "az01-dualboot-trial.sh"), encoding="utf-8").read()
    body = "\n".join(l for l in code.splitlines() if not l.lstrip().startswith("#"))
    ok(f'WANT="{DB.HANDOVER_REPLY}"' in body and DB.HANDOVER_REPLY == TRIAL_13, "the one answer that starts a hand-over is footswitches 1 and 3, nothing else")
    ok(">&3" not in body and "midiC" not in body and "/dev/snd" not in body and "printf '\\3" not in body and r"\162" not in body and "1A 72" not in body
       and "1a 72" not in body, "the script sends nothing to the controller and never opens its device")
    for w in ("fw_setenv", "fw_printenv", "mkfs", "dd ", "of=", "losetup", "mount ", "umount", "reboot", "boot.scr", "/boot/", "mmcblk", "rm -rf"):
        ok(w not in body, f"nothing in it touches the start-up program, its settings, the boot script or a disk: {w!r}")
    ok(re.findall(r'"\$KEXEC" (-\S+)', body).count("-l") == 1 and set(re.findall(r'"\$KEXEC" (-\S+)', body)) == {"-l", "-u"} and body.count('"$KEXEC"') == len(re.findall(r'"\$KEXEC" -[lu] ', body)) + 1
       and re.findall(r'"\$SYSTEMCTL" ([^>\n]*?) >', body) == ["--no-block kexec"],
       "kexec is run to load once and to unload; the hand-over itself is the system's own clean shutdown (systemctl kexec)")
    ok(body.index('"$KEXEC" -l') > max(body.index(w) for w in ("not-1-and-3", "previous-hand-over-not-confirmed", "kernel-hash-wrong", "ramdisk-hash-wrong",
       "stock-drive-not-there", "too-little-memory", "no-device-tree")), "every check comes before anything is loaded")
    from hrpatch import hybrid
    ok(f'DATA="${{AZ01_DB_DATA:-{hybrid.STAGE_MP}}}"' in code and 'D="$DATA/' + DB.STATE_DIR_IN_DATA + '"' in code and DB.STATE_DIR_IN_DATA.startswith(hybrid.HYBRID_NS + "/"),
       "the marker and the log live inside Flex's own folder on the data partition")
    if not sys.platform.startswith("linux"):
        print("     SKIP: the hand-over script is a Linux shell script (it runs on the MX5); it is run on the Linux leg only")
        return
    work = tempfile.mkdtemp(prefix="hrtest-trial-")
    try:
        w = _trial_world(os.path.join(work, "a"))
        # ---- not 1 and 3: the normal test, nothing loaded, nothing written but the reason
        for reply, why in (("f0 00 01 05 00 1a 41 00 01 03 f7", "normal:not-1-and-3"), ("f0 00 01 05 00 1a 41 00 01 00 f7", "normal:not-1-and-3"),
                           ("f0 00 01 05 00 1a 41 00 01 07 f7", "normal:not-1-and-3"), ("f0 00 01 05 00 1a 41 00 01 15 f7", "normal:not-1-and-3"),
                           ("f0 00 01 05 00 1a 41 00 01 05 05 f7", "normal:not-1-and-3"), ("", "normal:no-answer")):
            r, said, read = _trial_run(w, reply)
            ok(r.returncode == 0 and said == why and read("kexec.calls") is None and read("systemctl.calls") is None and read("screen.said") is None
               and not os.path.exists(os.path.join(w, "data", "hybrid", "dualboot", "attempt")), f"{reply or 'no answer'}: {why}, kexec not run: {said} {r.stderr[-200:]}")
        # ---- 1 and 3: loaded with exactly these, the marker and the log on the disk, then the shutdown
        r, said, read = _trial_run(w, TRIAL_13)
        calls = (read("kexec.calls") or "").splitlines()
        ok(calls == [f"-l {w}/share/zImage --initrd={w}/share/initrd --dtb={w}/sys/firmware/fdt --command-line=console=ttyS2 root=PARTUUID=aaaa rootwait ro"],
           f"the kernel, the ramdisk, this start's own device tree and this start's own command line, unchanged: {calls}")
        ok(read("systemctl.calls") == "--no-block kexec\n" and said == "handover:started" and r.returncode != 0, f"then the clean shutdown, which ends the script: {said}")
        ok(read("data/hybrid/dualboot/attempt").startswith("id=1\nflex_up=9.42\n") and read("data/hybrid/dualboot/count") == "1\n"
           and re.fullmatch(r"id=1 who=flex stage=loaded up=9\.42 kexec_loaded=1\nid=1 who=flex stage=starting up=9\.42\n", read("data/hybrid/dualboot/log")),
           "the marker and two log lines were written before it started")
        ok("DUAL BOOT TRIAL" in read("screen.said") and "3 MINUTES, TURN THE MX5 OFF" in read("screen.said") and read("screen.said") == read("screen.said").upper(),
           "the screen says what is happening and what to do if nothing changes")
        # ---- the next start, 1 and 3 again, the stock app was never seen: refused once, then allowed
        open(os.path.join(w, "sys", "kernel", "kexec_loaded"), "w").write("0\n")
        r, said, read = _trial_run(w, TRIAL_13)
        ok(said == "normal:previous-hand-over-not-confirmed" and read("kexec.calls") is None and read("systemctl.calls") is None
           and read("data/hybrid/dualboot/attempt") is None and read("data/hybrid/dualboot/last").endswith("confirmed=no\n"),
           f"a hand-over that was not seen to reach the stock app is not followed by another at the next start: {said}")
        r, said, read = _trial_run(w, TRIAL_13)
        ok(said == "handover:started" and read("data/hybrid/dualboot/attempt").startswith("id=2\n"), "the start after that may try again (hand-over 2)")
        # ---- the stock app WAS seen after hand-over 2: the next one is allowed at once
        open(os.path.join(w, "data/hybrid/dualboot/log"), "a").write("id=2 who=ramdisk stage=switch-root up=40.1\nid=2 who=stock stage=app-seen up=61.0\n")
        open(os.path.join(w, "sys", "kernel", "kexec_loaded"), "w").write("0\n")
        r, said, read = _trial_run(w, TRIAL_13)
        ok(said == "handover:started" and read("data/hybrid/dualboot/attempt").startswith("id=3\n") and read("data/hybrid/dualboot/last").endswith("confirmed=yes\n"),
           f"a confirmed hand-over does not block the next: {said}")
        # ---- a start without 1 and 3 settles the last one too, and stays the normal test
        open(os.path.join(w, "sys", "kernel", "kexec_loaded"), "w").write("0\n")
        r, said, read = _trial_run(w, "f0 00 01 05 00 1a 41 00 01 00 f7")
        ok(said == "normal:not-1-and-3" and read("data/hybrid/dualboot/attempt") is None and read("data/hybrid/dualboot/last").startswith("id=3\n")
           and read("data/hybrid/dualboot/last").endswith("confirmed=no\n"), "a normal start in between settles the last hand-over")
        # ---- every check that fails: the normal test, with its reason, and nothing left loaded
        def broken(name, why, change, **env):
            ww = _trial_world(os.path.join(work, name)); change(ww)
            r, said, read = _trial_run(ww, TRIAL_13, **env)
            loaded = open(os.path.join(ww, "sys", "kernel", "kexec_loaded")).read().strip() if os.path.exists(os.path.join(ww, "sys", "kernel", "kexec_loaded")) else "0"
            # ("al": something else had a kernel loaded already; the script refuses and leaves that alone)
            ok(r.returncode == 0 and said == why and (loaded != "1" or name == "al") and read("data/hybrid/dualboot/attempt") is None, f"{name}: {why}: {said} {r.stderr[-200:]}")
            return read
        rm = lambda rel: (lambda ww: os.remove(os.path.join(ww, rel)))
        app = lambda rel, data: (lambda ww: open(os.path.join(ww, rel), "ab").write(data))
        for name, why, change in (
                ("z", "normal:kernel-hash-wrong", app("share/zImage", b"x")), ("i", "normal:ramdisk-hash-wrong", app("share/initrd", b"x")),
                ("nz", "normal:missing-file", rm("share/zImage")), ("np", "normal:missing-file", rm("share/pins")),
                ("bp", "normal:bad-pins", lambda ww: open(os.path.join(ww, "share/pins"), "w").write("zimage_sha256=12\n")),
                ("nk", "normal:no-kexec-program", rm("bin/kexec")), ("nl", "normal:kexec-not-available", rm("sys/kernel/kexec_loaded")),
                ("al", "normal:kexec-not-available", lambda ww: open(os.path.join(ww, "sys/kernel/kexec_loaded"), "w").write("1\n")),
                ("nf", "normal:no-device-tree", rm("sys/firmware/fdt")), ("nc", "normal:no-command-line", rm("proc/cmdline")),
                ("mem", "normal:too-little-memory", lambda ww: open(os.path.join(ww, "proc/meminfo"), "w").write("MemTotal:  700000 kB\n")),
                ("nu", "normal:stock-drive-not-there", rm("data/Evil/usb.img")), ("nflag", "normal:stock-drive-not-there", rm("data/Evil/new_usb_flag")),
                ("nd", "normal:no-data-folder", lambda ww: shutil.rmtree(os.path.join(ww, "data", "hybrid")))):
            read = broken(name, why, change)
            ok(read("kexec.calls") is None and read("systemctl.calls") is None, f"{name}: refused before anything was loaded")
        read = broken("lf", "normal:kexec-load-refused", lambda ww: None, FAKE_KEXEC_FAILS="1")
        ok(read("kexec.calls").splitlines()[-1] == "-u" and read("systemctl.calls") is None and "Operation not permitted" in read("run/kexec-said"),
           "the kernel refuses the load: unloaded, never started, and what it said is kept for the report")
        read = broken("lnf", "normal:kexec-did-not-load", lambda ww: None, FAKE_KEXEC_NO_FLAG="1")
        ok(read("kexec.calls").splitlines()[-1] == "-u" and read("systemctl.calls") is None, "loaded but the kernel does not say so: unloaded, never started")
        read = broken("sf", "normal:kexec-start-refused", lambda ww: None, FAKE_SYSTEMCTL_FAILS="1")
        ok(read("kexec.calls").splitlines()[-1] == "-u" and "stage=not-started" in read("data/hybrid/dualboot/log"), "the shutdown is refused: unloaded, marker removed, the normal test goes on")
        read = broken("idle", "normal:kexec-did-not-start", lambda ww: None, FAKE_SYSTEMCTL_IDLE="1")
        ok(read("kexec.calls").splitlines()[-1] == "-u" and "why=still-running" in read("data/hybrid/dualboot/log"), "the shutdown never comes: unloaded, marker removed, the normal test goes on")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_dualboot_trial_ramdisk_and_build_rules():
    """What the build puts into the trial: a ramdisk that is the same bytes everywhere, stock's
    controller script without its update-mode line, an /init that makes a controller update
    impossible in three ways and writes nothing but its log; and the trial is its own build
    variant, pinned for Flex Prime 5.2.0 only."""
    from hrpatch import dualboot as DB, stage1 as S1, build as B, knowngood as KG, hybrid, neutralize
    # ---- the cpio writer
    entries = [("bin", 0o040755, b"", None), ("dev/console", 0o020600, b"", (5, 1)), ("init", 0o100755, b"#!/bin/sh\n", None),
               ("bin/sh", 0o120777, b"busybox", None), ("stock/data", 0o100644, b"abcde", None)]
    a = DB.cpio_newc(entries)
    ok(a == DB.cpio_newc(entries) and len(a) % 512 == 0 and a.startswith(b"070701") and a.count(b"TRAILER!!!") == 1, "the same entries give the same archive, padded to 512")
    pos, seen = 0, []
    while True:
        f = [int(a[pos + 6 + 8 * k: pos + 14 + 8 * k], 16) for k in range(13)]
        name = a[pos + 110: pos + 110 + f[11] - 1].decode(); pos = (pos + 110 + f[11] + 3) & ~3
        data = a[pos: pos + f[6]]; pos = (pos + f[6] + 3) & ~3
        if name == "TRAILER!!!": break
        seen.append((name, f[1], data, (f[9], f[10]), f[5], f[2], f[3]))
    ok([(n, m, d) for n, m, d, _r, _t, _u, _g in seen] == [(n, m, d) for n, m, d, _r in entries] and seen[1][3] == (5, 1)
       and all(t == 0 and u == 0 and g == 0 for *_x, t, u, g in seen), "names, modes, contents and the console node are as given; times 0, owner root")
    # ---- stock's controller script without the update-mode line
    qml = ('Item {\n\tonEnterDFUModeChanged: {\n\t\tif (enterDFUMode)\n\t\t{\n\t\t\tconsole.log("MIDI: Entering DFU Mode");\n'
           '\t\t\tMidi.sendSysEx("F0 00 01 05 00 1A 72 00 00 F7");\n\t\t}\n\t}\n\tfunction ask() { Midi.sendSysEx("F0 00 01 05 00 1A 41 00 00 F7"); }\n}\n')
    out = DB.strip_update_message(qml)
    ok("1A 72" not in out and "F0 00 01 05 00 1A 41 00 00 F7" in out and len(out.splitlines()) == len(qml.splitlines()) - 1 and DB.DFU_MARK == neutralize.DFU_SYSEX_MARK,
       "exactly the one line with the update-mode message goes; the power-on question stays")
    for bad in (qml.replace("1A 72", "1A 73"), qml + qml, qml.replace("1A 41", "1A 40")):
        try: DB.strip_update_message(bad); ok(False, "a controller script that is not the expected one is refused")
        except DB.TrialNotPossible: pass
    # ---- /init
    init = DB.init_script()
    body = "\n".join(l for l in init.splitlines() if not l.lstrip().startswith("#"))
    ok(f'DATA_PARTUUID="{hybrid.DATA_PARTUUID}"' in body and f"ROOT_BYTES={DB.PINS['rootfs_size']}" in body, "the data partition's id and the system's size are the pinned ones")
    ok(body.index("sha256sum /sr/rootfs.img") < body.index("losetup -r /dev/loop7") < body.index("exec switch_root /newroot /sbin/init")
       and "fail system-hash-wrong" in body and "/dev/loop1" not in body and "/dev/loop0" not in body,
       "the unpacked system is checked against HeadRush's 2.7 before it is mounted, read-only, on a loop device stock's scripts do not use")
    for check in ("fail controller-a-check", "fail controller-b-check", "fail controller-c-check", "grep -q '1A 72' \"/newroot$QML\" && fail", "cmp -s /stock/stub \"/newroot$UPDATER\" || fail"):
        ok(check in body and body.index(check) < body.index("exec switch_root"), f"no hand-over to stock's start-up unless a controller update is impossible: {check}")
    ok(f"QML={neutralize.QML_ASSIGNMENT}" in body and "UPDATER=/usr/sbin/midifirmup" in body and "FW=/usr/Evil/Firmware" in body, "the three things that are covered")
    for w in ("fw_setenv", "fw_printenv", "mkfs", " of=", "boot.scr", "kexec", ">&3", "midiC", "/dev/snd", "1A 72\" >", "rm -rf", "e2label", "resize"):
        ok(w not in body, f"/init never writes a disk, the start-up program's settings or the controller: {w!r}")
    ok(re.findall(r">>? ?\"?(\$DD/log|/dev/console|/sr/rootfs\.img|\$L)\"?", body) and set(re.findall(r">>?\s*\"?([^\s\"&;]+)", body)) <= {"$DD/log", "/dev/console", "/sr/rootfs.img", "$L", "/dev/null", "/dev/null;"},
       f"what it writes: its log, the console, and the system in memory: {sorted(set(re.findall(chr(62) + chr(62) + '?' + chr(92) + 's*' + chr(34) + '?([^' + chr(92) + 's' + chr(34) + '&;]+)', body)))}")
    ok(body.count("reboot -f") == 2 and "fail() {" in body, "every failure restarts the MX5; the controller then says nothing was held, and the test starts as usual")
    # ---- a build variant of its own
    ok(S1.MODES == ("diag", "live", "trial") and S1.DIAG_MODES == ("diag", "trial") and B.STAGE1_KIND["trial"] == "stage1-trial-rootfs"
       and len(set(B.STAGE1_KIND.values())) == 3, "the trial is a third kind of image, never mistaken for the test or the firmware")
    ok({S1.build_id_for(m, "x") for m in S1.MODES}.__len__() == 3, "and it has its own build id")
    pin = KG.KNOWN_GOOD.get("trial") or {}
    ok(pin.get("size") == 469762048 and len(pin.get("tree_sha256", "")) == 64 and pin["tree_sha256"] not in (KG.KNOWN_GOOD["diag"]["tree_sha256"], KG.KNOWN_GOOD["live"]["tree_sha256"])
       and "trial" not in KG.KNOWN_GOOD_51 and KG.check(os.devnull, "trial", version="5.1")[0] is False,
       "pinned for Flex Prime 5.2.0; there is no trial for 5.1, and a 5.1 trial image is refused")
    ok(DB.PINS["rootfs_sha256"] in {h.lower() for h in __import__("hrpatch.recon", fromlist=["x"]).KNOWN_STOCK_ROOTFS_SHA256}, "the stock system it carries is a pinned official MX5 system")
    probe = open(os.path.join(ROOT, "hrpatch", "assets", "az01-stage1-probe.sh"), encoding="utf-8").read()
    ok(f'DB_TRIAL="${{AZ01_DB_TRIAL:-{DB.SCRIPT_PATH}}}"' in probe and f'DB_SHARE="${{AZ01_DB_SHARE:-{DB.SHARE}}}"' in probe
       and f'DB_STATE="${{AZ01_DB_STATE:-{hybrid.STAGE_MP}/{DB.STATE_DIR_IN_DATA}}}"' in probe
       and probe.count('"$DB_TRIAL" handover "$fs_reply_hex"') == 1 and probe.index('"$DB_TRIAL" handover') > probe.index("fs_held=none"),
       "the hardware test calls the trial once, with the controller's answer, and only if the trial is installed")


def test_dualboot_trial_in_the_hardware_test_report():
    """The hardware test's report about the trial: installed or not, its files' hashes, what this
    start did, and how the last hand-over went with its times. The app says it in plain words."""
    def words(**kv):
        return D.Report(_report(extra="".join(f"result {k}={v}\n" for k, v in kv.items()))).trial_words()
    ok(D.Report(_report()).trial_words() == [] and words(dualboot_trial_installed="no", dualboot_trial_last="never") == [], "no trial installed and none run: not a word")
    w = words(dualboot_trial_installed="yes", dualboot_trial_files="ok", dualboot_trial_this_start="normal:not-1-and-3", dualboot_trial_last="never")
    ok(w == ["dual boot trial: installed, its 2.7 files are intact",
             "  this start: not asked for at this start (footswitches 1 and 3 were not both held, or others were too)",
             "  last hand-over: no hand-over has been tried yet"], f"installed, nothing tried: {w}")
    w = words(dualboot_trial_installed="yes", dualboot_trial_files="ramdisk-hash-wrong", dualboot_trial_this_start="normal:ramdisk-hash-wrong", dualboot_trial_last="stock-app-seen",
              dualboot_trial_last_ramdisk_up_s="2.31", dualboot_trial_last_unpacked_up_s="31.0", dualboot_trial_last_ready_up_s="31.9",
              dualboot_trial_last_switch_up_s="32.0", dualboot_trial_last_app_seen_up_s="55.5")
    ok(w[0].endswith("NOT intact (ramdisk-hash-wrong)") and "refused: the 2.7 system in the test system is damaged" in w[1]
       and w[2] == "  last hand-over: the 2.7 app was running after the hand-over"
       and w[3] == "  seconds after the 2.7 kernel started: ramdisk 2.31, 2.7 system unpacked 31.0, ready 31.9, 2.7 start-up 32.0, 2.7 app seen 55.5", f"a result with times: {w}")
    w = words(dualboot_trial_installed="no", dualboot_trial_last="ramdisk-stopped:too-little-memory")
    ok(w == ["dual boot trial: not installed in this test system", "  last hand-over: the 2.7 kernel started, then stopped and restarted the MX5 (too-little-memory)"],
       f"the normal test still reports what a trial left: {w}")
    ok(D.TRIAL_FLAG == "--dual-boot-trial" and any("1 and 3" in l for l in D.TRIAL_STEPS) and any("does NOT count" in l for l in D.TRIAL_STEPS)
       and any("3 minutes" in l for l in D.TRIAL_STEPS) and any("factory reset" in l for l in D.TRIAL_STEPS), "the steps say when to hold 1 and 3, how long to wait and how to get back")
    if not sys.platform.startswith("linux"):
        print("     SKIP: the probe is a Linux shell script (it runs on the MX5); it is run on the Linux leg only")
        return
    work = tempfile.mkdtemp(prefix="hrtest-trialrep-")
    try:
        # ---- the normal hardware test: no trial, and a log an earlier trial left is reported and left alone
        log = ("id=4 who=flex stage=loaded up=9.1 kexec_loaded=1\nid=4 who=flex stage=starting up=9.2\n"
               "id=4 who=ramdisk stage=ramdisk-started up=2.50 kernel=5.10.96 data=mmcblk1p8 waited_s=0 avail_kb=1900000\n"
               "id=4 who=ramdisk stage=system-unpacked up=30.25 avail_kb=1600000\nid=4 who=ramdisk stage=system-ready up=31.00 avail_kb=1600000\n"
               "id=4 who=ramdisk stage=switch-root up=31.10\nid=3 who=stock stage=app-seen up=1.0\n")
        state = os.path.join(work, "state")
        def run(name, log, marker="attempt", **env):
            shutil.rmtree(state, ignore_errors=True); os.makedirs(state)
            if log is not None:
                open(os.path.join(state, "log"), "w").write(log); open(os.path.join(state, marker), "w").write("id=4\nflex_up=9.2\nkernel=6.1.139\n")
            r, disk = _run_probe(os.path.join(work, name), probe_env=dict({"AZ01_DB_TRIAL": os.path.join(work, "no-such-script"), "AZ01_DB_STATE": state,
                                 "AZ01_DB_RUN": os.path.join(work, "run-" + name), "AZ01_DB_SHARE": os.path.join(work, "share")}, **env))
            rep = D.Report(D.report_bytes(disk))
            ok(r.returncode == 0 and rep.state == "pass", f"{name}: the probe finishes: {r.stderr[-300:]}")
            return rep
        rep = run("none", None); res = rep.results
        ok(res["dualboot_trial_installed"] == "no" and res["dualboot_trial_files"] == "not-installed" and res["dualboot_trial_last"] == "never"
           and res["dualboot_trial_this_start"] == "" and rep.trial_words() == [], "the normal test, no trial ever: installed=no, never, and the app says nothing")
        rep = run("left", log); res = rep.results
        ok(res["dualboot_trial_installed"] == "no" and res["dualboot_trial_last"] == "stock-started-app-not-seen" and res["dualboot_trial_last_id"] == "4"
           and res["dualboot_trial_last_stock_app_seen"] == "no" and res["dualboot_trial_last_flex_up_s"] == "9.2" and res["dualboot_trial_last_ramdisk_up_s"] == "2.50"
           and res["dualboot_trial_last_unpacked_up_s"] == "30.25" and res["dualboot_trial_last_switch_up_s"] == "31.10" and res["dualboot_trial_last_app_seen_up_s"] == ""
           and "result dualboot_trial_log=id=4 who=ramdisk stage=switch-root up=31.10\n" in rep.text and "id=3 who=stock" not in rep.text,
           f"an earlier hand-over, by its own lines only: started stock, app not seen: {res.get('dualboot_trial_last')}")
        ok(open(os.path.join(state, "log")).read() == log and os.path.isfile(os.path.join(state, "attempt")), "the test only reads the log")
        for more, want in (("id=4 who=stock stage=app-seen up=52.0\nid=4 who=stock stage=app-still-running up=82.5\n", "stock-app-seen"),
                           ("id=4 who=ramdisk stage=failed up=33.0 reason=controller-b-check\n", "ramdisk-stopped:controller-b-check")):
            rep = run("more", log + more, marker="last")
            ok(rep.results["dualboot_trial_last"] == want and (rep.results["dualboot_trial_last_stock_app_seen"] == "yes") is (want == "stock-app-seen"), f"{want}: {rep.results['dualboot_trial_last']}")
        rep = run("early", "id=4 who=flex stage=loaded up=9.1 kexec_loaded=1\nid=4 who=flex stage=starting up=9.2\n")
        ok(rep.results["dualboot_trial_last"] == "no-sign-of-the-stock-kernel", "started, and the stock kernel never wrote a line")
        rep = run("ns", "id=4 who=flex stage=starting up=9.2\nid=4 who=flex stage=not-started up=130.0 why=still-running\n", marker="last")
        ok(rep.results["dualboot_trial_last"] == "not-started:still-running", "loaded and never started")
        # ---- the trial variant: the script is called once with the controller's answer, and its files are checked
        share = os.path.join(work, "share"); os.makedirs(share)
        z, i = b"Z" * 1000, b"I" * 1000
        open(os.path.join(share, "zImage"), "wb").write(z); open(os.path.join(share, "initrd"), "wb").write(i)
        open(os.path.join(share, "pins"), "w").write(f"zimage_sha256={hashlib.sha256(z).hexdigest()}\ninitrd_sha256={hashlib.sha256(i).hexdigest()}\n")
        fake = os.path.join(work, "trial.sh")
        open(fake, "w").write('#!/bin/sh\necho "$#|$1|$2" >> "$CALLS"\nmkdir -p "$AZ01_DB_RUN"\nprintf "decision=normal\\nreason=not-1-and-3\\n" > "$AZ01_DB_RUN/this-start"\n')
        os.chmod(fake, 0o755)
        calls = os.path.join(work, "calls")
        rep = run("inst", None, AZ01_DB_TRIAL=fake, CALLS=calls); res = rep.results
        ok(open(calls).read() == "2|handover|\n", f"called once; no controller in this made-up MX5, so no answer to pass on: {open(calls).read()!r}")
        ok(res["dualboot_trial_installed"] == "yes" and res["dualboot_trial_files"] == "ok" and res["dualboot_trial_this_start"] == "normal:not-1-and-3"
           and rep.trial_words()[0] == "dual boot trial: installed, its 2.7 files are intact", f"installed, files intact, this start: {res.get('dualboot_trial_this_start')}")
        open(os.path.join(share, "initrd"), "ab").write(b"x")
        ok(run("bad", None, AZ01_DB_TRIAL=fake, CALLS=calls).results["dualboot_trial_files"] == "ramdisk-hash-wrong", "a damaged ramdisk is said")
        os.remove(os.path.join(share, "zImage"))
        ok(run("gone", None, AZ01_DB_TRIAL=fake, CALLS=calls).results["dualboot_trial_files"] == "missing", "a missing kernel is said")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok  ", name)
    print(f"\n{PASSED} checks passed")
