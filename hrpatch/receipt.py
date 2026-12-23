"""Local verification receipts for the Stage 1 flash gate (v7.2).

`flash-rootfs`/`verify-stage1` re-prove a Stage 1 image against a freshly rebuilt reference, which
takes minutes. A receipt lets a repeat flash of the SAME image skip that rebuild — but ONLY when
*everything* that the proof depended on is byte-for-byte the same: the image, its mode, BOTH
official installers, and the hrpatch code itself. Anything different or missing forces the full
check.

Trust model: a receipt is NEVER read from a zip or from next to the image — it lives in a fixed
per-user directory, keyed by the image's own SHA-256, and every field is recomputed and compared
on use. So a receipt an attacker ships alongside a tampered image is simply never consulted (the
image's SHA-256 wouldn't match a genuine receipt, and the file beside it is ignored). The final
pre-write SHA-256 check in flash_rootfs still runs regardless of any receipt.
"""
from __future__ import annotations
import os, json, hashlib, time
from . import installer as _installer

RECEIPT_VERSION = 3          # 3: records which Flex Prime version the image was built from


def receipt_dir() -> str:
    """The local per-user receipts directory (override with HRFLEX_RECEIPT_DIR, e.g. in tests).
    Deliberately a fixed user-owned path — never the cwd or the image's directory."""
    d = os.environ.get("HRFLEX_RECEIPT_DIR")
    if not d:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
        d = os.path.join(base, "hrpatch", "stage1-receipts")
    return d


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def code_fingerprint() -> str:
    """SHA-256 over every file in the hrpatch package (sorted relpath + bytes): *.py AND assets.
    Any change to the builder, the gate, or a shipped asset changes this, forcing a full check."""
    pkg = os.path.dirname(os.path.abspath(__file__))
    h = hashlib.sha256()
    paths = []
    for dp, _dn, fn in os.walk(pkg):
        for name in fn:
            full = os.path.join(dp, name)
            rel = os.path.relpath(full, pkg)
            # ignore caches / compiled files — they are derived, not source
            if "__pycache__" in rel.split(os.sep) or rel.endswith((".pyc", ".pyo")):
                continue
            paths.append((rel, full))
    for rel, full in sorted(paths):
        h.update(rel.encode()); h.update(b"\0")
        h.update(str(os.path.getsize(full)).encode()); h.update(b"\0")
        h.update(_sha256_file(full).encode()); h.update(b"\0")
    return h.hexdigest()


def compute_fields(image_path: str, mode: str, flex_installer: str, mx5_installer: str) -> dict:
    """The full set of things a receipt pins, recomputed from scratch."""
    return {
        "hrpatch_receipt_version": RECEIPT_VERSION,
        "image_sha256": _sha256_file(image_path),
        "image_size": os.path.getsize(image_path),
        "mode": mode,
        # which Flex Prime the image itself says it was built from (its build id): "5.2.0", "5.1",
        # or "" for an image that is neither
        "flex_version": _flex_version(image_path),
        # a file's own SHA-256, or for an unzipped updater folder a digest of everything in it
        "flex_installer_sha256": _installer.installer_digest(flex_installer),
        "mx5_installer_sha256": _installer.installer_digest(mx5_installer),
        "code_fingerprint": code_fingerprint(),
    }


def _flex_version(image_path: str) -> str:
    try:
        from . import stage1
        return stage1.flex_version_of_image(image_path) or ""
    except Exception:  # noqa: BLE001 - a receipt field, never a reason to fail
        return ""


def _receipt_path(image_sha256: str) -> str:
    return os.path.join(receipt_dir(), f"{image_sha256}.json")


def save_receipt(image_path: str, mode: str, flex_installer: str, mx5_installer: str) -> str:
    """Write a receipt for a PASSED full check. Returns its path. Keyed by the image's SHA-256."""
    fields = compute_fields(image_path, mode, flex_installer, mx5_installer)
    fields["created"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    os.makedirs(receipt_dir(), exist_ok=True)
    path = _receipt_path(fields["image_sha256"])
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(fields, f, indent=2, sort_keys=True)
    os.replace(tmp, path)
    return path


def check_receipt(image_path: str, mode: str, flex_installer: str, mx5_installer: str):
    """Return (ok: bool, reason: str, image_sha256: str, image_size: int). ok is True ONLY when a
    local receipt exists for this image AND every pinned field recomputes to the same value."""
    want = compute_fields(image_path, mode, flex_installer, mx5_installer)
    img_sha, img_size = want["image_sha256"], want["image_size"]
    path = _receipt_path(img_sha)
    if not os.path.exists(path):
        return False, f"no local receipt for image {img_sha[:16]}… (expected at {path})", img_sha, img_size
    try:
        with open(path) as f:
            have = json.load(f)
    except Exception as e:
        return False, f"receipt unreadable ({e}) — full check", img_sha, img_size
    for k in ("hrpatch_receipt_version", "image_sha256", "image_size", "mode", "flex_version",
              "flex_installer_sha256", "mx5_installer_sha256", "code_fingerprint"):
        if have.get(k) != want[k]:
            return (False, f"receipt field {k!r} differs (have {have.get(k)!r}, now {want[k]!r}) "
                           f"— full check", img_sha, img_size)
    return True, f"receipt valid (created {have.get('created','?')})", img_sha, img_size
