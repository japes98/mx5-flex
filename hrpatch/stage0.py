"""
Stage 0 image builder (v5.6 review item 6).

Stage 0 answers "does a kernel come up on this board at all?" with NOTHING of the
user's at risk. It is built on the BACKUP image (stock rootfs + the read-only backup
gadget), NOT on plain stock, because the backup service starts before and prevents the
HeadRush app (so no controller update can fire) and gives an app-independent pass
signal (the eMMC appears on the Mac as a read-only disk).

Two Stage 0 transforms, applied to a COPY of the backup image:

  * DATA PARTITION UNMOUNTED. The ext4 data mount unit is masked AND every dependency
    on it is stripped, so systemd cannot pull it back in (Stage-0a review trap 1:
    overlayfs-setup.service lists the data mount as a requirement). `assert_data_unmounted`
    proves nothing references it.
  * WRITABLE LAYERS ON tmpfs. The stock /etc and /var overlays put their upper/work dirs
    on the data partition; with data unmounted those dirs don't exist, so the overlay
    mounts would fail at boot. Stage 0 re-points the overlay upper/work dirs to a tmpfs
    root (/run/az01-ovl/...) and adds a prep service that creates them first. Boot-time
    writes land in RAM and vanish on power-off; the data partition is never touched.
  * az01-internal-mkfs (and az01-data-mkfs) are stubbed to no-ops as belt-and-braces
    against the "e2label fails -> mkfs.ext4 wipes data" hazard.

Mode "0a": the STOCK kernel is left in place (safest first step — the author's recommendation).
Mode "0b": additionally swaps /boot/zImage + adds the Flex modules (NOT built here yet).

Nothing is flash-ready: the sidecar is flash_ready=False and carries kind
"stage0a-recon-rootfs" / "stage0b-recon-rootfs". flash-rootfs requires --stock and
proves the image is EXACTLY the backup image plus this enumerated Stage 0 change set
(hrpatch.cli / assert_stage0_matches_stock) before it will even prompt.
"""
from __future__ import annotations
import os, re, shutil, subprocess, tempfile, lzma, hashlib
from . import hostos
from . import ipath
from . import slim, neutralize, recon, backup as BK, hybrid, installer, containers as C
from .tmpdirs import owned_work

TMPFS_ROOT = "/run/az01-ovl"
PREP_SERVICE = "az01-stage0-prep.service"
# scripts stubbed to no-ops (the data-formatting hazard on an untested kernel)
STAGE0_STUBS = ("az01-internal-mkfs", "az01-data-mkfs")

# Stage 0b ONLY (the author + their local assistant, 2026-12-19): once the Flex 6.1 kernel is swapped in,
# the HeadRush app must not auto-start on the untested kernel. The backup service already
# starts before and prevents the app, but as belt-and-braces 0b also removes the app's
# systemd enable link so nothing can pull it in. The exact link is
# multi-user.target.wants/evil.service. NOT applied in 0a (which is frozen + approved).
STAGE0B_APP_ENABLE_LINK = "evil.service"

# ---- Stage 0b: Flex kernel + modules + probe -------------------------------------
FLEX_KERNEL_VER = "6.1.139-inmusic-2025-05-19-rt51"
BOOT_ZIMAGE = "/boot/zImage"
# both the MX5 and Flex rootfs are usrmerged (/lib -> usr/lib), so the real module tree
# lives at /usr/lib/modules/<ver>; modules.dep uses relative paths, so the copy is clean.
MODULES_PARENT = "/usr/lib/modules"
FLEX_MODULES_DIR = f"{MODULES_PARENT}/{FLEX_KERNEL_VER}"
EXPECTED_HG04_DTB = f"/boot/{hybrid.EXPECTED_DTB}"       # /boot/rk3288-az05-hg04.dtb — KEPT
FLEX_HG12_DTB = "/boot/rk3288-az05-hg12.dtb"             # must NOT be shipped (HG04 only)

ASSETS = os.path.join(os.path.dirname(__file__), "assets")
PROBE_COLLECT_PATH = "/usr/local/sbin/az01-probe-collect.sh"
PROBE_COLLECT_ASSET = "az01-probe-collect.sh"
PROBE_DIR = "/run/az01-probe"
PROBE_LUN_FILE = f"{PROBE_DIR}/probe.img"
# the HG04 sound card = I2S + jp07 codec + rockchip-inmusic-jp07 machine driver (from
# modules.alias; v6.0 review item 2 — nh08 has no HG04 alias and was wrong).
AUDIO_MODS = ("snd_soc_rockchip_i2s", "snd_soc_inmusic_jp07", "snd_soc_rockchip_inmusic_jp07")
AUDIO_PROBE_PATH = "/usr/local/sbin/az01-audio-probe.sh"
AUDIO_PROBE_ASSET = "az01-audio-probe.sh"
AUDIO_PROBE_SERVICE = "az01-audio-probe.service"
AUDIO_PROBE_TIMER = "az01-audio-probe.timer"
# stock has NO /etc/modprobe.d, but /usr/lib/modprobe.d exists on the rootfs directly (not
# overlayed), so it is readable from the very start of boot — before udev coldplug — which
# is exactly when the autoload block must already be in force (v6.0 independent review (b)).
AUDIO_BLACKLIST = "/usr/lib/modprobe.d/az01-stage0b-audio.conf"
# v6.0 review item 4: drop the touch-fw-update enable link too (HG04 DTB has no touch
# controller, and a bad touch-fw write couldn't be undone by a stock restore).
STAGE0B_DROP_STEMS = ("touch-fw-update",)
_DROP_SUFFIXES = (".service", ".timer", ".socket", ".path")

BACKUP_SERVICE = "az01-backup.service"

_AUDIO_PROBE_SERVICE_BODY = (
    "[Unit]\n"
    "Description=Stage 0b: load HG04 audio modules late, in isolation (never blocks the disk)\n"
    "DefaultDependencies=no\n"
    # belt-and-braces ordering: even if it were ever pulled into the boot transaction, it
    # runs AFTER the backup gadget (v6.1 review item 4). It is still only timer-triggered.
    f"After={BACKUP_SERVICE}\n"
    # After= only ORDERS; it does not require the probe LUN to exist. Gate the load on the probe
    # file so audio never loads if the collector produced no disk (v6.1 independent-review addition 1).
    f"ConditionPathExists={PROBE_LUN_FILE}\n"
    "[Service]\n"
    "Type=oneshot\n"
    f"ExecStart={AUDIO_PROBE_PATH}\n"
    # systemd's OWN limits bound a userspace hang — stock BusyBox 1.33.2 has no `timeout`
    # applet and there is no /usr/bin/timeout, so the scripts must not call one (v6.1 item 1).
    "TimeoutStartSec=60\n"
    "TimeoutStopSec=5\n"
)
# a TIMER triggers it ~3 min after boot, so it is NOT in the boot transaction's critical path
# and nothing waits on it (v6.0 review item 1).
_AUDIO_PROBE_TIMER_BODY = (
    "[Unit]\n"
    "Description=Run the Stage 0b audio probe ~3 min after boot\n"
    "[Timer]\n"
    # 3 min (not 60 s): PANIC_TIMEOUT=1 means an audio oops reboots fast, so give the Mac a
    # long, reliable window to read the non-audio probe first (v6.0 independent review (c)).
    "OnBootSec=180\n"
    "AccuracySec=1s\n"
    "[Install]\n"
    "WantedBy=timers.target\n"
)
# modprobe.d: stop udev/coldplug auto-loading the audio modules early (a driver oops would
# reboot via PANIC_ON_OOPS). az01-audio-probe loads them later with --ignore-install.
_AUDIO_BLACKLIST_BODY = (
    "# Stage 0b: block early autoload of the HG04 audio modules (PANIC_ON_OOPS=y on 6.1).\n"
    "# az01-audio-probe loads them late with `modprobe --ignore-install`. Remove to restore.\n"
    + "".join(f"install {m} /bin/true\n" for m in AUDIO_MODS)
)

PROBE_COLLECT_SERVICE = "az01-probe-collect.service"
# The collector is its OWN oneshot unit, bounded by systemd's TimeoutStartSec (NOT a `timeout`
# command — stock BusyBox 1.33.2 has none, and there is no /usr/bin/timeout; v6.1 review item 1).
# If it fails or times out, the gadget still starts (the drop-in Wants= it, does NOT Require= it).
_PROBE_COLLECT_SERVICE_BODY = (
    "[Unit]\n"
    "Description=Stage 0b: collect boot diagnostics into the probe LUN (never blocks the disk)\n"
    "DefaultDependencies=no\n"
    # run after the overlays mount so /proc/mounts shows the real overlay state (v6.1 independent review
    # addition 2); it is still ordered Before the gadget by the backup drop-in's After=.
    "After=local-fs.target\n"
    "[Service]\n"
    "Type=oneshot\n"
    f"ExecStart={PROBE_COLLECT_PATH}\n"
    "TimeoutStartSec=20\n"
    "TimeoutStopSec=5\n"
)
# a 0b-only drop-in on the backup service: pull in + order after the collector oneshot (Wants=,
# NOT Requires= — a collector failure/timeout must not stop the gadget), then the gadget exposes
# the RAM file as the extra read-only LUN (guarded hook in az01-backup.sh). NO ExecStartPre and
# NO `timeout` command (v6.1 review item 1). NO audio load here — that is the delayed, isolated
# az01-audio-probe service.
PROBE_DROPIN = f"/etc/systemd/system/{BACKUP_SERVICE}.d/10-az01-probe.conf"
_PROBE_DROPIN_BODY = (
    "[Unit]\n"
    f"Wants={PROBE_COLLECT_SERVICE}\n"
    f"After={PROBE_COLLECT_SERVICE}\n"
    "[Service]\n"
    f"Environment=AZ01_EXTRA_LUN_FILE={PROBE_LUN_FILE}\n"
)


def drop_enable_links(img: str, report: dict, stem: str) -> list:
    """Drop every `.wants` enable link whose basename is <stem> + an activation suffix
    (.service/.timer/.socket/.path). Used for touch-fw-update (v6.0 review item 4)."""
    slim._need("debugfs")
    meta = slim.capture_metadata(img)
    units = {stem + suf for suf in _DROP_SUFFIXES}
    removed = []
    for p, (_u, _g, m) in meta.items():
        if ipath.basename(p) in units and (m & 0o170000) == 0o120000 and ".wants/" in p:
            slim._run_debugfs_script(img, [f'rm "{p}"'])
            removed.append(p)
    report.setdefault("dropped_links", []).extend(removed)
    if removed:
        report.setdefault("changes", []).append(f"enable link(s) dropped ({stem}): {removed}")
    return removed


@owned_work("hrflex-fx-")
def flex_rootfs_from_installer(flex_installer: str, out_img: str, work=None) -> str:
    """Carve the Flex rootfs ext4 image out of the official Flex installer, the same way
    the MX5 backup is carved from the MX5 installer — never running anything. The Flex
    image is an AZ0x container; the rootfs PART section is an xz blob. Writes <out_img>
    and returns it."""
    slim._ensure_tools_path()
    uimg = installer.extract_update_img(flex_installer, os.path.join(work, "fx"))
    data = open(uimg, "rb").read()
    if data[:4] != C.AZ0X_MAGIC:
        raise ValueError("the Flex installer did not yield an AZ0x container — refusing "
                         "(a Flex-family image is required to build Stage 0b).")
    pay = C.az0x_payloads(C.parse_az0x(data))
    if "rootfs" not in pay:
        raise ValueError("Flex AZ0x image has no rootfs payload")
    raw = lzma.decompress(pay["rootfs"])
    if raw[0x438:0x43a] != b"\x53\xef":
        raise ValueError("carved Flex rootfs is not an ext4 filesystem (bad magic)")
    with open(out_img, "wb") as f:
        f.write(raw)
    return out_img


def drop_app_enable_link(img: str, report: dict, unit: str = STAGE0B_APP_ENABLE_LINK) -> list:
    """Remove every .wants enable link for the HeadRush app unit (default evil.service),
    e.g. /etc/systemd/system/multi-user.target.wants/evil.service and the /lib copy, so the
    app cannot auto-start. Does NOT mask or delete evil.service itself — only its enable
    link. Returns the links removed (Stage 0b change list item)."""
    slim._need("debugfs")
    meta = slim.capture_metadata(img)
    removed = []
    for p, (_u, _g, m) in meta.items():
        if ipath.basename(p) == unit and (m & 0o170000) == 0o120000 and ".wants/" in p:
            slim._run_debugfs_script(img, [f'rm "{p}"'])
            removed.append(p)
    report.setdefault("dropped_links", []).extend(removed)
    if removed:
        report.setdefault("changes", []).append(f"app enable link dropped: {removed}")
    return removed

_PREP_SERVICE_TMPL = """\
[Unit]
Description=Stage 0: create tmpfs-backed overlay upper/work dirs (data stays unmounted)
DefaultDependencies=no
After=systemd-remount-fs.service
Before=local-fs.target
[Service]
Type=oneshot
RemainAfterExit=yes
{execs}
[Install]
WantedBy=local-fs.target
"""


def _cat(img, path):
    return hybrid._cat(img, path)


def _strip_sh_comments(text: str) -> str:
    """Drop shell/unit comments (`#` at line start or after whitespace) so a mention of the
    word 'timeout' in a comment can't be mistaken for a command invocation."""
    out = []
    for line in text.splitlines():
        # cut at the first unquoted '#' that begins a comment (start of line or after space/tab)
        m = re.search(r"(^|[ \t])#", line)
        out.append(line[:m.start()] if m else line)
    return "\n".join(out)


def _uses_timeout_command(text: str) -> bool:
    """True if a shell/unit body invokes a `timeout` command (bare or `busybox timeout`).
    Stock BusyBox 1.33.2 has no `timeout` applet and there is no /usr/bin/timeout, so any such
    call silently fails (exit 127) — v6.1 review item 1. Case-sensitive lowercase `timeout`, so
    systemd's `TimeoutStartSec=` / `TimeoutStopSec=` directives never match."""
    return re.search(r"\btimeout\b", _strip_sh_comments(text)) is not None


# commands that `sh` provides itself (POSIX special/regular built-ins + keywords) — they need
# NO file on disk, so they are never checked against the rootfs.
_SH_BUILTINS = frozenset("""
: . [ [[ ]] test true false echo printf read cd pwd exit return shift set unset export
local readonly eval exec trap wait times umask getopts hash type command source break continue
if then else elif fi for while until do done case esac in function { } ! time
""".split())


def busybox_applets(rootfs_img: str, busybox_path: str = "/usr/bin/busybox") -> set[str]:
    """Parse the applet-name table out of the stock BusyBox binary (v6.1 review item 2 — read
    the TABLE, not a string search). BusyBox stores its applet names as a single run of
    NUL-separated tokens, sorted, beginning with `[` and `[[`. Returns the applet set (empty if
    the binary or the table is not found)."""
    try:
        data = _dump_bytes(rootfs_img, busybox_path)
    except Exception:
        return set()
    anchor = data.find(b"[\x00[[\x00")
    if anchor < 0:
        return set()
    tokre = re.compile(rb"^[a-zA-Z0-9_.\[\]-]+$")
    applets, j = set(), anchor
    while j < len(data):
        nul = data.find(b"\x00", j)
        if nul < 0:
            break
        tok = data[j:nul]
        if not tok or len(tok) > 40 or not tokre.match(tok):
            break
        applets.add(tok.decode())
        j = nul + 1
    return applets


# words that open a NEW command position when they appear as a command head
_SH_CMD_INTRODUCERS = frozenset(["then", "do", "else", "elif", "{", "!", "time", "(", "}",
                                 "if", "while", "until"])
# heads that consume their following word as a non-command (loop/case variable or subject)
_SH_WORD_CONSUMERS = frozenset(["for", "select", "case", "function"])
# command-prefix words: they run the REST of the line as a command, so the word after them is
# still a command head (v6.2 review item 2 / v6.3 gap 2 — `exec timeout`, `exec busybox timeout`).
_SH_CMD_PREFIXES = frozenset(["exec", "command", "nohup", "setsid", "nice", "ionice", "stdbuf"])


def _sh_command_subs(s: str):
    """Yield the inner text of every command substitution `$(...)` (balanced) and `` `...` `` in
    s, so each can be lexed as its own command context."""
    i, n = 0, len(s)
    sq = False
    while i < n:
        c = s[i]
        if c == "'" and not sq:
            j = s.find("'", i + 1); i = (n if j < 0 else j + 1); continue
        if c == "$" and i + 2 < n and s[i+1] == "(" and s[i+2] == "(":
            j = s.find("))", i + 3)        # arithmetic $((...)) — NOT a command context
            i = (n if j < 0 else j + 2); continue
        if c == "$" and i + 1 < n and s[i+1] == "(":
            depth, j = 1, i + 2
            while j < n and depth:
                if s[j] == "(":
                    depth += 1
                elif s[j] == ")":
                    depth -= 1
                j += 1
            yield s[i+2:j-1]
            i = j; continue
        if c == "`":
            j = s.find("`", i + 1); j = n if j < 0 else j
            yield s[i+1:j]
            i = j + 1; continue
        i += 1


def _sh_tokenize(s: str):
    """Tokenize shell text into ('op', text) / ('word', text, bare) tuples, tracking quotes.
    Operators emitted: ; | || & && ( ) and newline. Command substitutions and `$`-expansions are
    treated as opaque, non-bare word content (so a $-expanded head is not read as a command name
    — those are picked up separately by _sh_command_subs). `bare` is True iff the word's leading
    run is unquoted, non-$ text — i.e. it can be a static command name."""
    toks, i, n = [], 0, len(s)
    word, unq_head = [], None
    def flush():
        nonlocal word, unq_head
        if word or unq_head is not None:
            toks.append(("word", "".join(word), bool(unq_head)))
        word, unq_head = [], None
    while i < n:
        c = s[i]
        if c in "'\"":
            if unq_head is None:
                unq_head = False
            q = c; i += 1
            while i < n and s[i] != q:
                if q == '"' and s[i] == "\\" and i + 1 < n:
                    word.append(s[i+1]); i += 2; continue
                word.append(s[i]); i += 1
            i += 1
            continue
        if c == "$" and i + 2 < n and s[i+1] == "(" and s[i+2] == "(":
            if unq_head is None:
                unq_head = False
            j = s.find("))", i + 3)        # arithmetic $((...)) — opaque, not a command
            i = (n if j < 0 else j + 2); continue
        if c == "$" and i + 1 < n and s[i+1] == "(":
            if unq_head is None:
                unq_head = False
            depth, j = 1, i + 2
            while j < n and depth:
                if s[j] == "(":
                    depth += 1
                elif s[j] == ")":
                    depth -= 1
                j += 1
            i = j; continue
        if c == "`":
            if unq_head is None:
                unq_head = False
            j = s.find("`", i + 1); i = (n if j < 0 else j + 1); continue
        if c == "$":
            if unq_head is None:
                unq_head = False
            word.append(c); i += 1; continue
        if c in " \t":
            flush(); i += 1; continue
        if c == "\n":
            flush(); toks.append(("op", "\n")); i += 1; continue
        if c in ";&|":
            flush()
            two = s[i:i+2]
            if two in ("&&", "||"):
                toks.append(("op", two)); i += 2
            else:
                toks.append(("op", c)); i += 1
            continue
        if c in "()":
            flush(); toks.append(("op", c)); i += 1; continue
        if unq_head is None:
            unq_head = True
        word.append(c); i += 1
    flush()
    return toks


_SH_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
# one case label: plain words (letters, digits, - _ . * ?) joined by |, closed by ")". Where a label
# may stand: at the start of a line, after `in`, after `;;`.
_SH_CASE_LABEL_RE = re.compile(r"(^[ \t]*|\bin[ \t]+|;;[ \t]*)([A-Za-z0-9_.*?-]+(?:\|[A-Za-z0-9_.*?-]+)*)\)", re.M)


def _strip_sh_heredocs(s: str) -> str:
    """Drop the BODY of every here-document (`cmd << EOF` ... `EOF`): it is the command's input,
    not commands. The line that starts it stays, so `cmd` itself is still checked."""
    out, end = [], None
    for line in s.split("\n"):
        if end is not None:
            if line.strip() == end:
                end = None
            continue
        out.append(line)
        m = _SH_HEREDOC_RE.search(line)
        if m:
            end = m.group(2)
    return "\n".join(out)


def _strip_sh_case_labels(s: str) -> str:
    """Drop the labels of `case` branches (`a|b-c)`), which are patterns to compare with, not
    commands; what follows a label stays and is checked. Only inside case ... esac."""
    out, depth = [], 0
    for line in s.split("\n"):
        opens = len(re.findall(r"(?:^|[;&|({ \t])case[ \t]", line))
        if depth or opens:
            line = _SH_CASE_LABEL_RE.sub(lambda m: m.group(1), line)
        depth += opens - len(re.findall(r"(?:^|[; \t])esac\b", line))
        depth = max(depth, 0)
        out.append(line)
    return "\n".join(out)


def _shell_command_reqs(text: str, _funcs=frozenset()):
    """Requirements a /bin/sh script places on the rootfs, as a set of tuples:
      ('cmd', name)     — a bare command head; must resolve to a FILE/LINK on PATH (a busybox
                          symlink counts), NOT merely be an applet-table name (v6.2 review item 2);
      ('applet', name)  — the word after a `busybox` head, i.e. `busybox <applet>`; `name` must be
                          in the BusyBox applet TABLE (v6.2 review item 1 — v6.1's `busybox
                          timeout` read as the command `busybox`, so the bug slipped through).
    Quote-aware, recurses into $(...)/backticks, skips shell built-ins/keywords, `VAR=val`
    assignments, redirections, `$`-expanded/quoted heads, the for/case/select variable, and the
    script's own functions."""
    s = _strip_sh_case_labels(_strip_sh_heredocs(_strip_sh_comments(text)))
    # the script's own functions, also where they are called inside $( ... )
    funcs = set(re.findall(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(\)", s, re.M)) | set(_funcs)
    reqs = set()
    for inner in _sh_command_subs(s):
        reqs |= _shell_command_reqs(inner, frozenset(funcs))
    at_cmd, skip_word, expect_applet = True, False, False
    for kind, val, *rest in _sh_tokenize(s):
        if kind == "op":
            at_cmd, skip_word, expect_applet = True, False, False
            continue
        bare = rest[0] if rest else False
        if expect_applet:
            # the word right after a `busybox` head: its first non-option word is the applet
            expect_applet = False
            if bare and not val.startswith("-"):
                m = re.match(r"^([A-Za-z_][\w.-]*|\[\[?)$", val)
                if m:
                    reqs.add(("applet", val))
            continue
        if not at_cmd:
            continue
        if bare and re.match(r"^[A-Za-z_]\w*=", val):      # env assignment, still a cmd position
            continue
        if bare and re.match(r"^[0-9]*[<>]", val):          # redirection
            continue
        if skip_word:
            skip_word = False; at_cmd = False; continue
        at_cmd = False
        if not bare:
            continue
        if val in _SH_CMD_INTRODUCERS:
            at_cmd = True; continue
        if val in _SH_WORD_CONSUMERS:
            skip_word = True; continue
        if val in _SH_CMD_PREFIXES:   # exec/command/nohup/… — the next word is the real command
            at_cmd = True; continue
        base = ipath.basename(val)
        if not re.match(r"^[A-Za-z_][\w.-]*$", base):
            continue
        if base in _SH_BUILTINS or base in funcs:
            continue
        reqs.add(("cmd", base))
        if base == "busybox":        # the NEXT word is a busybox applet invocation
            expect_applet = True
    return reqs


def _script_commands(text: str) -> set[str]:
    """Just the bare command names a /bin/sh script invokes (the ('cmd', …) requirements). Kept
    for the extractor-hygiene test; the gate uses _shell_command_reqs for full checking."""
    return {n for k, n in _shell_command_reqs(text) if k == "cmd"}


def _unit_command_reqs(text: str):
    """Requirements an installed systemd unit places on the rootfs (v6.2 review item 1 — the
    v6.1 collector's `busybox timeout` lived in a unit `ExecStartPre=... sh -c '...'`, so units
    must be checked too). For each Exec*= line: strip the `-@+!:` prefixes; if it runs `sh -c
    <BODY>` recurse into BODY as shell; otherwise require the executable PATH to exist, and treat
    the rest as a possible `busybox <applet>`."""
    reqs = set()
    for m in re.finditer(r"^\s*(?:ExecStart|ExecStartPre|ExecStartPost|ExecStop|ExecStopPost|"
                         r"ExecReload|ExecCondition)\s*=\s*(.*)$", text, re.M):
        line = m.group(1).strip().lstrip("-@+!:").strip()
        if not line:
            continue
        # full word VALUES (quotes already stripped by the tokenizer), in order
        words = [v for k, v, *r in _sh_tokenize(line) if k == "word"]
        if not words:
            continue
        exe = words[0]
        base = ipath.basename(exe)
        # `/bin/sh -c <script>` (or sh -ec …): the argument after -c IS the shell body — the
        # tokenizer has already stripped its surrounding quotes, so recurse into it as shell.
        if base in ("sh", "bash", "dash"):
            ci = next((k for k, w in enumerate(words[1:], 1)
                       if w.startswith("-") and "c" in w), None)
            if ci is not None and ci + 1 < len(words):
                reqs |= _shell_command_reqs(words[ci + 1])
                continue
        if exe.startswith("/"):
            reqs.add(("path", exe))
        else:
            reqs.add(("cmd", base))
        if base == "busybox" and len(words) > 1 and not words[1].startswith("-"):
            reqs.add(("applet", words[1]))
    return reqs


def assert_scripts_use_only_stock_commands(rootfs_img: str, items, extra_applets=()):
    """v6.1/v6.2 review item 2 — the gate that would have caught the missing `timeout` applet.
    `items` is an iterable of (name, text, kind) with kind in {'shell','unit'} (a 2-tuple is
    taken as shell). Every requirement must be satisfiable from the stock rootfs:
      * a bare command must resolve to a FILE or LINK on PATH (/bin,/sbin,/usr/bin,/usr/sbin,
        /usr/local/sbin,/usr/local/bin) — a busybox symlink counts — NOT merely be an applet name;
      * a `busybox <applet>` invocation's applet must be in the BusyBox applet TABLE;
      * an absolute Exec path must exist.
    Raises, naming the offenders, if anything is missing."""
    slim._need("debugfs")
    meta = slim.capture_metadata(rootfs_img)
    paths = set(meta)
    applets = busybox_applets(rootfs_img) | set(extra_applets)
    if not applets:
        raise RuntimeError("command-existence gate: could not read the BusyBox applet table from "
                           f"{rootfs_img} — refusing to pass commands unchecked (v6.1 item 2).")

    def _resolve(p):
        """Resolve a leading usrmerge symlink so an absolute path through /bin,/sbin,/lib,/lib64
        matches its real /usr/... target (v6.3 gap 1 — `/bin/mkdir` is really `/usr/bin/mkdir`)."""
        cands = [p]
        for top in ("/bin/", "/sbin/", "/lib/", "/lib64/"):
            if p.startswith(top):
                cands.append("/usr" + p)
        return cands
    def _exists(p):
        return any(c in paths for c in _resolve(p))
    bindirs = ("/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/sbin", "/usr/local/bin")
    def _on_path(cmd):   # a real file OR a symlink (busybox link) at any PATH dir (usrmerge-aware)
        return any(_exists(f"{d}/{cmd}") for d in bindirs)
    missing = {}
    for item in items:
        name, text = item[0], item[1]
        kind = item[2] if len(item) > 2 else "shell"
        reqs = _unit_command_reqs(text) if kind == "unit" else _shell_command_reqs(text)
        for rk, rn in sorted(reqs):
            if rk == "cmd" and not _on_path(rn):
                missing.setdefault(name, []).append(f"{rn} (no file/link on PATH)")
            elif rk == "applet" and rn not in applets:
                missing.setdefault(name, []).append(f"busybox {rn} (not a BusyBox applet)")
            elif rk == "path" and not _exists(rn):
                missing.setdefault(name, []).append(f"{rn} (missing file)")
    if missing:
        raise RuntimeError("command-existence gate: these on-device commands are NOT satisfiable "
                           f"in the stock rootfs: {missing} (v6.1/v6.2 review item 2).")

def _overlay_mount_units(img, meta):
    """[(unit, Options-line, {upperdir,workdir})] for every Type=overlay mount unit."""
    out = []
    for unit in hybrid._mount_units(meta):
        if (meta[unit][2] & 0o170000) != 0o100000:
            continue
        body = _cat(img, unit)
        kv = hybrid._unit_kv(body)
        if (kv.get("Type") or [""])[0] != "overlay":
            continue
        opts = (kv.get("Options") or [""])[0]
        dirs = {}
        for tok in opts.split(","):
            tok = tok.strip()
            for key in ("upperdir", "workdir"):
                if tok.startswith(key + "="):
                    dirs[key] = tok.split("=", 1)[1]
        out.append((unit, opts, dirs))
    return out

def _rewrite_prefix_in_unit(img, meta, unit, old_prefix, new_prefix):
    body = _cat(img, unit)
    new = body.replace(old_prefix + "/", new_prefix + "/")
    if new == body:
        return False
    uid, gid, mode = meta[unit]
    hybrid._write_file(img, unit, new, mode=mode, uid=uid, gid=gid)
    return True


# ---- byte-for-byte copy between ext4 images (debugfs dump/write) ------------------
def _dump_bytes(src_img, path):
    fd, tmp = tempfile.mkstemp(prefix="hrcopy-"); os.close(fd)
    try:
        subprocess.run(["debugfs", "-R", f'dump "{path}" {slim.dq(tmp)}', src_img],
                       capture_output=True, text=True, env=hostos.c_env())
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        try: os.unlink(tmp)
        except OSError: pass

def _write_bytes(dst_img, path, data, mode, uid, gid):
    parent = ipath.dirname(path)
    if parent and parent != "/" and not hybrid._exists(dst_img, parent):
        hybrid._mkdir_p(dst_img, parent)
    fd, tmp = tempfile.mkstemp(prefix="hrcopy-"); os.close(fd)
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        lines = ([f'rm "{path}"'] if hybrid._exists(dst_img, path) else []) + [
            f'write {slim.dq(tmp)} "{path}"', f'sif "{path}" mode 0{mode:o}',
            f'sif "{path}" uid {uid}', f'sif "{path}" gid {gid}']
        slim._run_debugfs_script(dst_img, lines)
    finally:
        try: os.unlink(tmp)
        except OSError: pass

def _replace_file_from(src_img, dst_img, path):
    """Copy a single regular file byte-for-byte from src into dst, preserving mode/owner."""
    meta = slim.capture_metadata(src_img)
    if path not in meta:
        raise RuntimeError(f"source image has no {path} to copy.")
    uid, gid, mode = meta[path]
    _write_bytes(dst_img, path, _dump_bytes(src_img, path), mode, uid, gid)

def _copy_tree_from(src_img, dst_img, root, report=None, label=None):
    """Copy every entry under `root` from src into dst BYTE-FOR-BYTE (content, mode, owner,
    and symlink targets). Used for /lib/modules/<ver>: the 73 .ko carry appended signatures
    and the kernel enforces CONFIG_MODULE_SIG_FORCE, so nothing may be stripped, repacked
    or recompressed — dump/write preserves exact bytes. The modules.* index files come
    along too, so udev can auto-load by alias (stock kmod has no xz/zstd; the modules are
    uncompressed)."""
    meta = slim.capture_metadata(src_img)
    paths = sorted(p for p in meta if p == root or p.startswith(root.rstrip("/") + "/"))
    if not paths:
        raise RuntimeError(f"source image has nothing at {root} — cannot copy the Flex "
                           f"module tree (expected {root}).")
    n = {"dirs": 0, "files": 0, "links": 0}
    for p in paths:
        uid, gid, mode = meta[p]
        typ = mode & 0o170000
        if typ == 0o040000:
            hybrid._mkdir_p(dst_img, p, mode=mode)
            slim._run_debugfs_script(dst_img, [f'sif "{p}" mode 0{mode:o}',
                                               f'sif "{p}" uid {uid}', f'sif "{p}" gid {gid}'])
            n["dirs"] += 1
        elif typ == 0o100000:
            _write_bytes(dst_img, p, _dump_bytes(src_img, p), mode, uid, gid)
            n["files"] += 1
        elif typ == 0o120000:
            tgt = hybrid._readlink(src_img, p)
            if tgt:
                hybrid._symlink(dst_img, p, tgt)
                n["links"] += 1
    if report is not None and label:
        report.setdefault("changes", []).append(
            f"copied {label}: {n['files']} files, {n['dirs']} dirs, {n['links']} links")
    return n


@owned_work("hrstage0-")
def build_stage0(backup_img: str, out_img: str, mode: str = "0a", work=None,
                 flex_rootfs: str | None = None) -> dict:
    """Build a Stage 0 rootfs image from a recon BACKUP image. Returns a report incl.
    the enumerated change set.

    mode '0a' keeps the stock 5.10 kernel (the approved first step).
    mode '0b' is the SAME 0a change set PLUS, from the Flex rootfs (`flex_rootfs`,
    required): /boot/zImage replaced by the Flex 6.1 kernel; the whole
    /lib/modules/6.1.139-… tree copied byte-for-byte (signed modules, incl. modules.*);
    the app enable link multi-user.target.wants/evil.service removed; and the Stage 0b
    probe (a second READ-ONLY RAM-backed LUN) wired onto the backup gadget. The HG04 DTB
    is KEPT (the Flex HG12 DTB is never shipped)."""
    if mode not in ("0a", "0b"):
        raise ValueError(f"unknown Stage 0 mode {mode!r} (expected '0a' or '0b')")
    if mode == "0b" and not flex_rootfs:
        raise ValueError("Stage 0b requires flex_rootfs (the Flex rootfs ext4 image, carved "
                         "from the official Flex installer) to lift the 6.1 kernel + modules.")
    slim._need("debugfs")
    shutil.copyfile(backup_img, out_img)
    report = {"mode": mode, "changes": []}

    meta = slim.capture_metadata(out_img)
    # 0. sanity: this must be a backup image (the backup machinery present)
    if not any(ipath.basename(p) == "az01-backup.sh" for p in meta):
        raise RuntimeError("Stage 0 must be built on a recon BACKUP image (az01-backup.sh is "
                           "absent). Run `hrpatch backup` first, then build Stage 0 on that.")

    # 1. find the data mount; re-point overlays to tmpfs BEFORE masking/stripping so we
    #    can read the original upper/work dirs.
    unit, what, mp = hybrid.find_data_mount_unit(out_img)
    report["data_mount_unit"], report["data_what"], report["data_mp"] = unit, what, mp

    overlays = _overlay_mount_units(out_img, meta)
    tmpfs_dirs = []
    for ov_unit, opts, dirs in overlays:
        if any(mp in v for v in dirs.values()) or (mp + "/") in opts:
            _rewrite_prefix_in_unit(out_img, meta, ov_unit, mp, TMPFS_ROOT)
            report["changes"].append(f"overlay->tmpfs: {ov_unit}")
        # collect the (rewritten) upper/work dirs to pre-create on tmpfs
        for key in ("upperdir", "workdir"):
            v = dirs.get(key)
            if v and v.startswith(mp + "/"):
                tmpfs_dirs.append(TMPFS_ROOT + v[len(mp):])
    # also re-point any overlay-setup helper service that mkdir's under the data mount
    overlay_setup_units = []
    for p in list(meta):
        base = ipath.basename(p)
        if (meta[p][2] & 0o170000) == 0o100000 and base.startswith("overlayfs") \
           and p.endswith(".service"):
            overlay_setup_units.append(p)
            if (mp + "/") in _cat(out_img, p) and _rewrite_prefix_in_unit(out_img, meta, p, mp, TMPFS_ROOT):
                report["changes"].append(f"overlay-setup->tmpfs: {p}")

    # 1b. CRITICAL (v5.7 review item 2): overlayfs-setup runs systemd-tmpfiles on
    #     /etc/az01/overlayfs.conf, which points the overlay upper/work dirs at the DATA
    #     mountpoint. With data unmounted and / read-only that fails, taking etc.mount and
    #     var.mount (which Require it) down. Re-point overlayfs.conf at the tmpfs root.
    for cfg in ("/etc/az01/overlayfs.conf",):
        if cfg in meta and (mp + "/") in _cat(out_img, cfg):
            body = _cat(out_img, cfg)
            new = body.replace(mp + "/", TMPFS_ROOT + "/")
            uid, gid, fmode = meta[cfg]
            hybrid._write_file(out_img, cfg, new, mode=fmode, uid=uid, gid=gid)
            report["changes"].append(f"overlayfs.conf->tmpfs: {cfg}")
            report["overlayfs_conf"] = cfg

    # 2. prep service: create the tmpfs upper/work dirs before the overlay mounts
    tmpfs_dirs = sorted(set(tmpfs_dirs))
    execs = "\n".join(f"ExecStart=/bin/mkdir -p {d}" for d in tmpfs_dirs) or \
            "ExecStart=/bin/true"
    hybrid._write_file(out_img, f"/etc/systemd/system/{PREP_SERVICE}",
                       _PREP_SERVICE_TMPL.format(execs=execs))
    hybrid._mkdir_p(out_img, "/etc/systemd/system/local-fs.target.wants")
    hybrid._symlink(out_img, f"/etc/systemd/system/local-fs.target.wants/{PREP_SERVICE}",
                    f"../{PREP_SERVICE}")
    report["changes"].append(f"prep service: {PREP_SERVICE} (mkdir {len(tmpfs_dirs)} tmpfs dirs)")
    # order the overlay mounts AND the overlayfs-setup service AFTER the prep service
    # (item 2: overlayfs-setup must run after the tmpfs dirs exist).
    meta = slim.capture_metadata(out_img)
    order_after = [u for u, _o, _d in _overlay_mount_units(out_img, meta)] + overlay_setup_units
    for u in order_after:
        dropin = f"/etc/systemd/system/{ipath.basename(u)}.d/10-az01-stage0.conf"
        hybrid._mkdir_p(out_img, ipath.dirname(dropin))
        hybrid._write_file(out_img, dropin,
                           f"[Unit]\nAfter={PREP_SERVICE}\nRequires={PREP_SERVICE}\n")
        report["changes"].append(f"After {PREP_SERVICE}: {dropin}")

    # 3. stub the data-format scripts (belt-and-braces)
    meta = slim.capture_metadata(out_img)
    for stem in STAGE0_STUBS:
        for p, (_u, _g, m) in list(meta.items()):
            if ipath.basename(p) == stem and (m & 0o170000) == 0o100000:
                neutralize._stub_file(out_img, p, m)
                report["changes"].append(f"stubbed: {p}")

    # 4. UNMOUNT the data partition: mask its unit + strip every dependency on it so
    #    nothing pulls it back in (Stage-0a trap 1). No bind here — data stays unmounted.
    hybrid.mask_unit(out_img, unit, report)
    hybrid.strip_dep_references(out_img, [ipath.basename(unit), mp], report, add_after=None)
    report["changes"].append(f"data mount masked + deps stripped: {unit}")

    # 5. Stage 0b ONLY: swap the Flex kernel + modules, drop the app enable link, add the
    #    probe. The HG04 DTB is untouched (kept). Everything 0a did above still applies.
    if mode == "0b":
        _apply_stage0b(out_img, flex_rootfs, report)

    # final integrity + proofs
    rc = subprocess.run(["e2fsck", "-fy", out_img], capture_output=True, text=True, env=hostos.c_env()).returncode
    if rc != 0:
        raise RuntimeError(f"e2fsck not clean after Stage 0 edits (rc={rc})")
    assert_data_unmounted(out_img, mp, ipath.basename(unit))
    if mode == "0b":
        assert_stage0b_kernel_modules(out_img, flex_rootfs)

    recon.write_flash_sidecar(out_img, kind=f"stage{mode}-recon-rootfs", flash_ready=False)
    report["kind"] = f"stage{mode}-recon-rootfs"
    report["sha256"] = recon.sha256_file(out_img)
    report["tmpfs_dirs"] = tmpfs_dirs
    return report


def _apply_stage0b(out_img: str, flex_rootfs: str, report: dict):
    """The Stage 0b-only additions, on top of the 0a change set already applied to out_img.
    All byte-for-byte; the HG04 DTB is NOT touched and the Flex HG12 DTB is NOT shipped."""
    # a) swap the kernel: /boot/zImage <- Flex 6.1 zImage (byte-for-byte)
    _replace_file_from(flex_rootfs, out_img, BOOT_ZIMAGE)
    report["changes"].append(f"kernel swapped: {BOOT_ZIMAGE} <- Flex {FLEX_KERNEL_VER}")
    report["flex_kernel_sha256"] = hashlib.sha256(_dump_bytes(flex_rootfs, BOOT_ZIMAGE)).hexdigest()
    # b) add the whole Flex module tree byte-for-byte (signed .ko + modules.* indexes)
    if hybrid._exists(out_img, FLEX_MODULES_DIR):
        raise RuntimeError(f"{FLEX_MODULES_DIR} already present in the image — refusing to "
                           f"overwrite; Stage 0b expects to ADD the Flex module tree.")
    _copy_tree_from(flex_rootfs, out_img, FLEX_MODULES_DIR, report, label=f"modules {FLEX_KERNEL_VER}")
    # c) drop the HeadRush app enable link (multi-user.target.wants/evil.service)
    removed = drop_app_enable_link(out_img, report)
    if not removed:
        # not fatal, but record it: a stock image may not have had the link
        report["changes"].append("app enable link: none found to drop (evil.service was not enabled)")
    # c2) drop the touch-fw-update enable link too (v6.0 review item 4)
    for stem in STAGE0B_DROP_STEMS:
        if not drop_enable_links(out_img, report, stem):
            report["changes"].append(f"enable link: none found to drop ({stem})")
    # d) the probe (v6.0 review item 1 redesign): ship the collector + a 0b-only drop-in
    #    as its OWN oneshot unit bounded by systemd's TimeoutStartSec (NO `timeout` command —
    #    stock BusyBox has no such applet; v6.1 review item 1), THEN exposes its RAM file as the
    #    extra read-only LUN. The collector does NO audio load. Audio is loaded later and in
    #    isolation by az01-audio-probe (timer, ~3 min after boot, nothing waits on it), and a
    #    modprobe.d blacklist stops udev auto-loading the audio modules early. The probe
    #    output is tmpfs text only — no modules/firmware — so LoadPin is not implicated.
    collector = open(os.path.join(ASSETS, PROBE_COLLECT_ASSET)).read()
    hybrid._write_file(out_img, PROBE_COLLECT_PATH, collector, mode=0o100755)
    hybrid._write_file(out_img, f"/etc/systemd/system/{PROBE_COLLECT_SERVICE}", _PROBE_COLLECT_SERVICE_BODY)
    hybrid._write_file(out_img, PROBE_DROPIN, _PROBE_DROPIN_BODY)
    report["changes"].append(f"probe collector: {PROBE_COLLECT_PATH} (no audio load; no `timeout` command)")
    report["changes"].append(f"probe collector unit: {PROBE_COLLECT_SERVICE} (oneshot, TimeoutStartSec=20)")
    report["changes"].append(f"probe LUN drop-in: {PROBE_DROPIN} (Wants=/After= the collector; extra read-only RAM disk)")
    # e) the delayed, isolated audio probe + the udev autoload blacklist
    hybrid._write_file(out_img, AUDIO_BLACKLIST, _AUDIO_BLACKLIST_BODY)
    audio = open(os.path.join(ASSETS, AUDIO_PROBE_ASSET)).read()
    hybrid._write_file(out_img, AUDIO_PROBE_PATH, audio, mode=0o100755)
    hybrid._write_file(out_img, f"/etc/systemd/system/{AUDIO_PROBE_SERVICE}", _AUDIO_PROBE_SERVICE_BODY)
    hybrid._write_file(out_img, f"/etc/systemd/system/{AUDIO_PROBE_TIMER}", _AUDIO_PROBE_TIMER_BODY)
    hybrid._mkdir_p(out_img, "/etc/systemd/system/timers.target.wants")
    hybrid._symlink(out_img, f"/etc/systemd/system/timers.target.wants/{AUDIO_PROBE_TIMER}",
                    f"../{AUDIO_PROBE_TIMER}")
    report["changes"].append(f"audio autoload blacklist: {AUDIO_BLACKLIST} ({', '.join(AUDIO_MODS)})")
    report["changes"].append(f"delayed audio probe: {AUDIO_PROBE_TIMER} -> {AUDIO_PROBE_SERVICE} "
                             f"(OnBootSec=180, nothing waits on it)")


def assert_stage0b_kernel_modules(img: str, flex_rootfs: str):
    """FAIL unless Stage 0b carries the Flex kernel + modules EXACTLY and keeps HG04:
      * /boot/zImage is byte-identical to the Flex rootfs's /boot/zImage;
      * the HG04 DTB is still present and the Flex HG12 DTB is NOT shipped;
      * /lib/modules/<ver> is present and EVERY module file (and modules.* index) is
        byte-for-byte identical to the Flex rootfs's copy — same path set, same SHA-256
        (the .ko are signed and the kernel enforces MODULE_SIG_FORCE, so any strip/repack
        would be refused at load; this proves none happened);
      * the HeadRush app enable link multi-user.target.wants/evil.service is gone;
      * the probe collector + its LUN drop-in are present.
    """
    slim._need("debugfs")
    img_meta = slim.capture_metadata(img)
    fx_meta = slim.capture_metadata(flex_rootfs)
    img_paths, fx_paths = set(img_meta), set(fx_meta)

    # kernel
    if BOOT_ZIMAGE not in img_paths:
        raise RuntimeError(f"Stage 0b: {BOOT_ZIMAGE} is missing.")
    k_img = hashlib.sha256(_dump_bytes(img, BOOT_ZIMAGE)).hexdigest()
    k_fx = hashlib.sha256(_dump_bytes(flex_rootfs, BOOT_ZIMAGE)).hexdigest()
    if k_img != k_fx:
        raise RuntimeError(f"Stage 0b: {BOOT_ZIMAGE} is not the Flex kernel (sha {k_img} != "
                           f"Flex {k_fx}).")
    # DTB: HG04 kept, HG12 not shipped
    if EXPECTED_HG04_DTB not in img_paths:
        raise RuntimeError(f"Stage 0b: the HG04 device tree {EXPECTED_HG04_DTB} must be kept.")
    if FLEX_HG12_DTB in img_paths:
        raise RuntimeError(f"Stage 0b: the Flex HG12 device tree {FLEX_HG12_DTB} must NOT be "
                           f"shipped — Stage 0b keeps the HG04 DTB.")
    # module tree: exact path set + byte-for-byte
    def _tree(meta, paths):
        root = FLEX_MODULES_DIR
        return {p for p in paths if p == root or p.startswith(root + "/")}
    img_tree, fx_tree = _tree(img_meta, img_paths), _tree(fx_meta, fx_paths)
    if not fx_tree:
        raise RuntimeError(f"Flex rootfs has no {FLEX_MODULES_DIR} — cannot verify Stage 0b.")
    missing = sorted(fx_tree - img_tree)
    extra = sorted(img_tree - fx_tree)
    if missing or extra:
        raise RuntimeError(f"Stage 0b module tree differs from the Flex rootfs: "
                           f"MISSING={missing[:8]} EXTRA={extra[:8]} — every module file and "
                           f"index must be copied, none added.")
    ko = 0
    for p in sorted(fx_tree):
        if (fx_meta[p][2] & 0o170000) != 0o100000:
            continue
        if hashlib.sha256(_dump_bytes(img, p)).hexdigest() != \
           hashlib.sha256(_dump_bytes(flex_rootfs, p)).hexdigest():
            raise RuntimeError(f"Stage 0b: module file {p} is NOT byte-identical to the Flex "
                               f"rootfs — signed modules must be copied verbatim (no strip/repack).")
        if p.endswith(".ko"):
            ko += 1
    if ko == 0:
        raise RuntimeError(f"Stage 0b: no .ko modules found under {FLEX_MODULES_DIR}.")
    # app enable link gone (and touch-fw-update enable link gone — v6.0 review item 4)
    for p in img_paths:
        if ".wants/" in p and (img_meta[p][2] & 0o170000) == 0o120000:
            base = ipath.basename(p)
            if base == STAGE0B_APP_ENABLE_LINK:
                raise RuntimeError(f"Stage 0b: the app enable link {p} is still present — it must "
                                   f"be removed so the app can't auto-start on the untested kernel.")
            if any(base == stem + suf for stem in STAGE0B_DROP_STEMS for suf in _DROP_SUFFIXES):
                raise RuntimeError(f"Stage 0b: the enable link {p} must be removed (v6.0 review "
                                   f"item 4: touch-fw-update is unsafe and unused on HG04).")
    # probe present (collector script + its oneshot unit + drop-in), and the probe SAFETY
    # pieces (v6.0 review item 1, v6.1 review item 1 — systemd limits, NO `timeout` command):
    collect_unit = f"/etc/systemd/system/{PROBE_COLLECT_SERVICE}"
    if PROBE_COLLECT_PATH not in img_paths or collect_unit not in img_paths \
            or PROBE_DROPIN not in img_paths:
        raise RuntimeError("Stage 0b: the probe collector, its oneshot unit and the LUN drop-in "
                           f"must all be present ({PROBE_COLLECT_PATH}, {collect_unit}, {PROBE_DROPIN}).")
    collector = _cat(img, PROBE_COLLECT_PATH)
    if "modprobe" in collector:
        raise RuntimeError("Stage 0b: the pre-gadget probe collector must NOT modprobe audio — a "
                           "hang/oops there could block the disk (v6.0 review item 1).")
    # NO `timeout` command anywhere in the on-device SHELL scripts — stock BusyBox 1.33.2 has no
    # `timeout` applet and there is no /usr/bin/timeout, so one would silently never run / fail
    # with exit 127 (v6.1 review item 1). (Unit files legitimately carry TimeoutStartSec, which
    # is a systemd directive, not a command — they are checked separately below.)
    audio_script = _cat(img, AUDIO_PROBE_PATH)
    for label, body in (("probe collector", collector), ("audio probe", audio_script)):
        if _uses_timeout_command(body):
            raise RuntimeError(f"Stage 0b: the {label} script invokes a `timeout` command, but "
                               f"stock BusyBox has no `timeout` applet — use systemd's "
                               f"TimeoutStartSec instead (v6.1 review item 1).")
    # the collector is bounded by systemd's own TimeoutStartSec (not a command)
    collect_svc = _cat(img, collect_unit)
    if "TimeoutStartSec=" not in collect_svc:
        raise RuntimeError(f"Stage 0b: {PROBE_COLLECT_SERVICE} must bound the collector with "
                           f"TimeoutStartSec= (v6.1 review item 1 — there is no `timeout` command).")
    if "After=local-fs.target" not in collect_svc:
        raise RuntimeError(f"Stage 0b: {PROBE_COLLECT_SERVICE} must be After=local-fs.target so "
                           f"/proc/mounts is read after the overlays mount (v6.1 independent-review addition 2).")
    # the drop-in pulls in + orders after the collector (Wants=, NOT Requires=), and carries no
    # ExecStartPre / timeout command
    dropin = _cat(img, PROBE_DROPIN)
    if f"Wants={PROBE_COLLECT_SERVICE}" not in dropin or f"After={PROBE_COLLECT_SERVICE}" not in dropin:
        raise RuntimeError(f"Stage 0b: the backup drop-in must Wants=/After= {PROBE_COLLECT_SERVICE} "
                           f"(v6.1 review item 1 — Wants, not Requires, so a collector failure "
                           f"never stops the gadget).")
    if "Requires=" in dropin:
        raise RuntimeError("Stage 0b: the backup drop-in must NOT Require= the collector — a "
                           "collector failure/timeout must not stop the gadget (v6.1 review item 1).")
    if "ExecStartPre" in dropin or _uses_timeout_command(dropin):
        raise RuntimeError("Stage 0b: the backup drop-in must carry no ExecStartPre and no "
                           "`timeout` command (v6.1 review item 1).")
    for need in (AUDIO_BLACKLIST, AUDIO_PROBE_PATH,
                 f"/etc/systemd/system/{AUDIO_PROBE_SERVICE}",
                 f"/etc/systemd/system/{AUDIO_PROBE_TIMER}",
                 f"/etc/systemd/system/timers.target.wants/{AUDIO_PROBE_TIMER}"):
        if need not in img_paths:
            raise RuntimeError(f"Stage 0b: missing the delayed-audio-probe safety piece {need} "
                               f"(v6.0 review item 1).")
    bl = _cat(img, AUDIO_BLACKLIST)
    for m in AUDIO_MODS:
        if f"install {m} /bin/true" not in bl:
            raise RuntimeError(f"Stage 0b: {AUDIO_BLACKLIST} must block early autoload of {m} "
                               f"(`install {m} /bin/true`).")
    # the audio probe must NOT be ordered before / required by the gadget (nothing waits on it),
    # and it is bounded by systemd's own TimeoutStartSec (not a `timeout` command; v6.1 item 1)
    svc = _cat(img, f"/etc/systemd/system/{AUDIO_PROBE_SERVICE}")
    if "WantedBy" in svc or "Before=" in svc:
        raise RuntimeError("Stage 0b: the audio probe service must not be wanted-by/ordered-before "
                           "anything — it is timer-triggered and nothing may wait on it.")
    if "TimeoutStartSec=" not in svc:
        raise RuntimeError(f"Stage 0b: {AUDIO_PROBE_SERVICE} must bound the audio load with "
                           f"TimeoutStartSec= (v6.1 review item 1 — there is no `timeout` command).")
    if f"ConditionPathExists={PROBE_LUN_FILE}" not in svc:
        raise RuntimeError(f"Stage 0b: {AUDIO_PROBE_SERVICE} must gate on "
                           f"ConditionPathExists={PROBE_LUN_FILE} — After= only orders, it does "
                           f"not require the probe LUN to exist (v6.1 independent-review addition 1).")
    # command-existence gate ON THE REAL IMAGE (v6.2 review item 2): every command the on-device
    # scripts AND units invoke must be satisfiable from this image's stock userland — a file/link
    # on PATH, or a `busybox <applet>` in the applet table. A real stock-derived 0b image ALWAYS
    # carries busybox; if it is absent we REFUSE rather than skip silently (v6.3 gap 3). (The
    # dedicated unit test exercises the mechanism against a fake busybox.)
    if not ("/usr/bin/busybox" in img_paths or "/bin/busybox" in img_paths):
        raise RuntimeError("Stage 0b: no /usr/bin/busybox in the image — cannot run the command-"
                           "existence gate on a real 0b image; refusing (v6.3 review gap 3).")
    items = [(ipath.basename(p), _cat(img, p), "shell") for p in
             (PROBE_COLLECT_PATH, AUDIO_PROBE_PATH, "/usr/local/sbin/az01-backup.sh")
             if p in img_paths]
    for up in (collect_unit, f"/etc/systemd/system/{AUDIO_PROBE_SERVICE}",
               f"/etc/systemd/system/{AUDIO_PROBE_TIMER}", PROBE_DROPIN,
               f"/etc/systemd/system/{BACKUP_SERVICE}",
               f"/etc/systemd/system/{PREP_SERVICE}"):   # v6.3 gap 1: check the prep service too
        if up in img_paths:
            items.append((ipath.basename(up), _cat(img, up), "unit"))
    assert_scripts_use_only_stock_commands(img, items)


def assert_data_unmounted(img: str, data_mp: str, data_unit_base: str,
                          partuuid: str = hybrid.DATA_PARTUUID):
    """FAIL unless the data partition is genuinely out of reach in a Stage 0 image:
      * THE SPECIFIC data mount unit (by name) is masked (→ /dev/null), and NO regular
        .mount file still carries What=PARTUUID=<data> active (v5.7 review item 1 — don't
        accept "any masked .mount");
      * NO unit keeps a dependency on the data mount unit or its mountpoint (token-wise —
        trap 1);
      * NO overlay Options point an upper/work dir at the data mountpoint; and
      * /etc/az01/overlayfs.conf, if present, no longer references the data mountpoint
        (item 2 — it would otherwise fail systemd-tmpfiles and take the overlays down).
    """
    slim._need("debugfs")
    meta = slim.capture_metadata(img)
    paths = set(meta)
    pu = partuuid.lower()

    # the SPECIFIC data unit must be masked, not just any .mount
    mask = f"/etc/systemd/system/{data_unit_base}"
    if hybrid._readlink(img, mask) != "/dev/null":
        raise RuntimeError(f"Stage 0 data-unmounted: the data mount unit {data_unit_base} is not "
                           f"masked (→ /dev/null).")
    # and NO regular .mount may still be an ACTIVE data mount (match by PARTUUID)
    for unit in [p for p in paths if p.endswith(".mount")
                 and (meta[p][2] & 0o170000) == 0o100000]:
        if pu in _cat(img, unit).lower():
            raise RuntimeError(f"Stage 0 data-unmounted: {unit} still carries "
                               f"What=PARTUUID={partuuid} active — it must be masked.")

    for unit in hybrid._mount_units(meta):
        if (meta[unit][2] & 0o170000) != 0o100000:
            continue
        kv = hybrid._unit_kv(_cat(img, unit))
        if (kv.get("Type") or [""])[0] == "overlay":
            opts = (kv.get("Options") or [""])[0]
            if (data_mp + "/") in opts:
                raise RuntimeError(f"Stage 0 data-unmounted: {unit} overlay still points at "
                                   f"{data_mp} ({opts!r}); upper/work dirs must be on tmpfs.")

    # overlayfs.conf must not reference the data mountpoint anymore
    cfg = "/etc/az01/overlayfs.conf"
    if cfg in paths and (data_mp + "/") in _cat(img, cfg):
        raise RuntimeError(f"Stage 0 data-unmounted: {cfg} still points at {data_mp} — "
                           f"systemd-tmpfiles would fail with data unmounted and / read-only, "
                           f"taking the overlays down (v5.7 review item 2).")

    for unit in [p for p in paths
                 if (meta[p][2] & 0o170000) == 0o100000
                 and p.endswith((".service", ".mount", ".target", ".timer", ".socket"))
                 and "/systemd/system" in p]:
        for line in _cat(img, unit).splitlines():
            s = line.strip()
            key = s.split("=", 1)[0].strip() if "=" in s else ""
            if key in hybrid._DEP_KEYS and "=" in s:
                toks = s.split("=", 1)[1].split()
                if any(hybrid._token_matches(t, [data_mp]) or t == data_unit_base for t in toks):
                    raise RuntimeError(f"Stage 0 data-unmounted: {unit} still depends on the data "
                                       f"mount ({s!r}) — systemd would pull it in. Strip it.")


@owned_work("hrstage0-ref-")
def assert_stage0_matches_stock(stage0_img: str, mx5_installer: str, mode: str = "0a",
                                flex_installer: str | None = None, work=None):
    """Flash gate (item 6 / 0b item 9): prove the Stage 0 image is EXACTLY the recon backup
    image (stock + backup additions) PLUS this Stage 0 change set and nothing else. Rebuilds
    a reference backup from the official MX5 installer, applies the same Stage 0 transforms,
    and compares the two trees file-by-file — content (SHA-256), mode, owner, xattrs and
    symlink targets. For mode '0b' it ALSO carves the Flex rootfs from the official Flex
    installer and lifts the kernel + modules from it, so every one of the 73 signed module
    files is compared against the Flex installer's copy (0b item 9). Any difference => refuse."""
    slim._need("debugfs")
    if mode == "0b" and not flex_installer:
        raise ValueError("assert_stage0_matches_stock(mode='0b') requires flex_installer "
                         "(the official Flex installer) so the kernel + every module can be "
                         "checked against it.")
    # 1. rebuild the reference backup from the official installer (verifies the pinned
    #    stock rootfs too) and apply the same Stage 0 transforms.
    ref_backup = os.path.join(work, "ref-backup.img")
    BK.build_recon_backup(mx5_installer, ref_backup, work=os.path.join(work, "bk"))
    # build_recon_backup writes <out>.rootfs.img
    ref_rootfs = ref_backup + ".rootfs.img"
    ref_flex = None
    if mode == "0b":
        ref_flex = os.path.join(work, "ref-flex-rootfs.img")
        flex_rootfs_from_installer(flex_installer, ref_flex, work=os.path.join(work, "fx"))
    ref_stage0 = os.path.join(work, "ref-stage0.img")
    build_stage0(ref_rootfs, ref_stage0, mode=mode, work=os.path.join(work, "s0"),
                 flex_rootfs=ref_flex)
    # 2. compare trees
    want = BK._walk_ext4(ref_stage0)
    got = BK._walk_ext4(stage0_img)
    missing = sorted(set(want) - set(got))
    extra = sorted(set(got) - set(want))
    if missing or extra:
        raise RuntimeError("Stage 0 image is NOT backup + the Stage 0 change set — its file tree "
                           f"differs from the reference. MISSING={missing[:10]} EXTRA={extra[:10]}. "
                           "A tampered or hand-built image is refused.")
    diffs = [p for p in want if want[p] != got[p]]
    if diffs:
        raise RuntimeError(f"Stage 0 image content/metadata differs from the reference at "
                           f"{diffs[:10]} — refusing.")
