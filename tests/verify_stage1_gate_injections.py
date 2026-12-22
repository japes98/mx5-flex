#!/usr/bin/env python3
"""v7.1.1 — REAL-INSTALLER refusal checks for the FULL Stage 1 flash gate
(`build.assert_stage1_matches_reference`, which needs --stock + --flex). Not part of the
synthetic CI suite: it rebuilds a reference from the official installers. Run it with the
official installers present:

  HRFLEX_FLEX=<flex-installer> HRFLEX_MX5=<mx5-installer> HRFLEX_DIAG=<diag.img.rootfs.img> \
      python3 tests/verify_stage1_gate_injections.py

It injects, into a copy of a GENUINE diagnostic image, (1) a one-byte-altered kernel module and
(2) an added */usr/x.rbin*, and asserts the full gate REFUSES each. Changes no builder/gate/asset
code — verification only.
"""
import os, sys, shutil, subprocess, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from hrpatch import build as B
from hrpatch.slim import dq

FLEX = os.environ.get("HRFLEX_FLEX"); MX5 = os.environ.get("HRFLEX_MX5")
DIAG = os.environ.get("HRFLEX_DIAG")
MODULE = ("/usr/lib/modules/6.1.139-inmusic-2025-05-19-rt51/kernel/sound/soc/rockchip/"
          "snd-soc-rockchip-i2s.ko")
if not (FLEX and MX5 and DIAG and os.path.exists(FLEX) and os.path.exists(MX5) and os.path.exists(DIAG)):
    print("SKIP gate injections: set HRFLEX_FLEX / HRFLEX_MX5 / HRFLEX_DIAG to existing files"); sys.exit(0)

work = tempfile.mkdtemp(prefix="hrgateinj-")
def _refused(label, mutate):
    cand = os.path.join(work, label + ".img"); shutil.copyfile(DIAG, cand)
    mutate(cand)
    subprocess.run(["e2fsck", "-fy", cand], capture_output=True, text=True)
    try:
        B.assert_stage1_matches_reference(cand, FLEX, MX5, "diag", work=os.path.join(work, label+"-w"))
        print(f"  *** FAIL: full gate ACCEPTED a tampered image ({label})"); return False
    except RuntimeError as e:
        print(f"  REFUSED as expected ({label}): {str(e)[:110]}"); return True
    finally:
        try: os.unlink(cand)
        except OSError: pass

def alter_module(cand):
    # pull the module out, flip one byte, write it back at the same path
    out = os.path.join(work, "mod.ko")
    subprocess.run(["debugfs", "-R", f'dump "{MODULE}" {dq(out)}', cand], capture_output=True, text=True)
    b = bytearray(open(out, "rb").read()); b[len(b)//2] ^= 0x01; open(out, "wb").write(b)
    subprocess.run(["debugfs", "-w", "-R", f'rm "{MODULE}"', cand], capture_output=True, text=True)
    subprocess.run(["debugfs", "-w", "-R", f'write {dq(out)} "{MODULE}"', cand], capture_output=True, text=True)

def add_rbin(cand):
    rb = os.path.join(work, "x.rbin"); open(rb, "wb").write(b"\x00rbin-payload")
    subprocess.run(["debugfs", "-w", "-R", f"write {dq(rb)} /usr/x.rbin", cand], capture_output=True, text=True)

print("[A] full gate refuses a one-byte-altered kernel module ...", flush=True)
okA = _refused("altered-module", alter_module)
print("[B] full gate refuses an added /usr/x.rbin ...", flush=True)
okB = _refused("added-rbin", add_rbin)
shutil.rmtree(work, ignore_errors=True)
print("GATE INJECTION CHECK:", "PASS" if (okA and okB) else "FAIL")
sys.exit(0 if (okA and okB) else 1)
