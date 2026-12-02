#!/usr/bin/env python3
"""fwtool - manage the prebuilt firmware catalogue in this repo.

Commands
  publish   Package a PlatformIO build into firmware/<board>/<name>/<version>/
            (stamps name/version into the app image, merges to one .bin at 0x0,
            hashes, writes meta.json, regenerates manifest.json)
  manifest  Regenerate manifest.json from every firmware/**/meta.json
  verify    Check every file listed in manifest.json exists and matches its SHA-256
            (used by CI; exits non-zero on any problem)
  list      Print the catalogue as a table

Normally you do not call `publish` yourself: `pio run -t publish` does it
through tools/pio_publish.py.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FW_ROOT = REPO / "firmware"
MANIFEST = REPO / "manifest.json"
BOARDS = REPO / "boards" / "boards.json"

MANIFEST_SCHEMA = 1
APP_DESC_MAGIC = 0xABCD5432
SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
CHANNELS = ("stable", "beta", "test")
RAW_BASE = "https://raw.githubusercontent.com/nextup123/esp32_s3_dev/main/"


# --------------------------------------------------------------------------- helpers
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def load_boards() -> dict:
    return json.loads(BOARDS.read_text())["boards"]


def die(msg: str) -> None:
    print(f"fwtool: error: {msg}", file=sys.stderr)
    sys.exit(1)


def semver_key(v: str):
    core, _, pre = v.partition("-")
    nums = tuple(int(x) for x in core.split("."))
    # a release sorts after its pre-releases
    return nums + ((1, "") if not pre else (0, pre))


def git(*args: str, cwd: Path = REPO) -> str:
    try:
        return subprocess.check_output(["git", *args], cwd=cwd, stderr=subprocess.DEVNULL, text=True).strip()
    except Exception:
        return ""


# --------------------------------------------------------------------------- app-image stamping
def stamp_app_image(path: Path, project: str, version: str) -> bool:
    """Write project name + version into esp_app_desc_t of an ESP32 app image.

    The flasher reads this back from a connected board (flash 0x10020) to show
    what is installed. The image checksum and appended SHA-256 are fixed up so
    the bootloader still accepts it. Returns False if no app descriptor found.
    """
    data = bytearray(path.read_bytes())
    if data[0] != 0xE9:
        return False
    nseg = data[1]
    hash_appended = data[23] == 1
    off = 24
    segs = []
    for _ in range(nseg):
        _addr, length = struct.unpack_from("<II", data, off)
        segs.append((off + 8, length))
        off += 8 + length
    if not segs:
        return False
    seg_off, seg_len = segs[0]
    if seg_len < 256 or struct.unpack_from("<I", data, seg_off)[0] != APP_DESC_MAGIC:
        return False

    # checksum byte lives at the end of the 16-byte-aligned block after the segments
    chk_pos = (off + 16) & ~15
    chk_pos -= 1
    calc = 0xEF
    for s_off, s_len in segs:
        for b in data[s_off:s_off + s_len]:
            calc ^= b
    if data[chk_pos] != calc:
        return False  # unknown layout; refuse to touch it

    def put(field_off: int, text: str, size: int):
        raw = text.encode()[: size - 1]
        data[seg_off + field_off: seg_off + field_off + size] = raw + b"\0" * (size - len(raw))

    put(16, version, 32)   # version[32]
    put(48, project, 32)   # project_name[32]

    calc = 0xEF
    for s_off, s_len in segs:
        for b in data[s_off:s_off + s_len]:
            calc ^= b
    data[chk_pos] = calc
    if hash_appended:
        end = chk_pos + 1
        data[end:end + 32] = hashlib.sha256(bytes(data[:end])).digest()
    path.write_bytes(bytes(data))
    return True


def read_app_desc(blob: bytes) -> dict | None:
    """Parse esp_app_desc_t from the first bytes of an app image (header incl.)."""
    if len(blob) < 32 + 256 or blob[0] != 0xE9:
        return None
    d = blob[32:]
    if struct.unpack_from("<I", d, 0)[0] != APP_DESC_MAGIC:
        return None
    s = lambda a, n: d[a:a + n].split(b"\0")[0].decode(errors="replace")
    return {"version": s(16, 32), "project": s(48, 32), "time": s(80, 16), "date": s(96, 16), "idf": s(112, 32)}


# --------------------------------------------------------------------------- merging
# Pure-python equivalent of `esptool merge-bin` for ESP32-S3, so publishing works with
# whatever esptool version PlatformIO bundles (or none).
FLASH_MODES = {"qio": 0, "qout": 1, "dio": 2, "dout": 3}
FLASH_SIZES = {"1MB": 0, "2MB": 1, "4MB": 2, "8MB": 3, "16MB": 4, "32MB": 5, "64MB": 6, "128MB": 7}
FLASH_FREQS = {"80m": 0xF, "40m": 0x0, "26m": 0x1, "20m": 0x2}


def image_length(data: bytes) -> int:
    """Length of an ESP image (segments + checksum + optional SHA-256)."""
    off = 24
    for _ in range(data[1]):
        _a, ln = struct.unpack_from("<II", data, off)
        off += 8 + ln
    off = ((off + 16) & ~15)
    return off + (32 if data[23] == 1 else 0)


def merge_images(parts, mode: str, freq: str, size: str) -> bytes:
    for k, table in (("mode", FLASH_MODES), ("freq", FLASH_FREQS), ("size", FLASH_SIZES)):
        if {"mode": mode, "freq": freq, "size": size}[k] not in table:
            die(f"unsupported flash {k}")
    out = bytearray()
    for addr, path in parts:
        blob = bytearray(Path(path).read_bytes())
        if addr == 0x0 and blob[:1] == b"\xE9":  # bootloader: set flash params in header
            blob[2] = FLASH_MODES[mode]
            blob[3] = (FLASH_SIZES[size] << 4) | FLASH_FREQS[freq]
            if blob[23] == 1:
                end = image_length(blob) - 32
                blob[end:end + 32] = hashlib.sha256(bytes(blob[:end])).digest()
        if addr < len(out):
            die(f"image at {hex(addr)} overlaps previous image")
        out += b"\xFF" * (addr - len(out))
        out += blob
    return bytes(out)


# --------------------------------------------------------------------------- publish
def cmd_publish(a: argparse.Namespace) -> None:
    boards = load_boards()
    if a.board not in boards:
        die(f"unknown board '{a.board}'. Known: {', '.join(boards)} (edit boards/boards.json to add one)")
    if not NAME_RE.match(a.name):
        die(f"bad firmware name '{a.name}': use lowercase letters, digits and '-', max 31 chars")
    if not SEMVER.match(a.version):
        die(f"bad version '{a.version}': use semantic versioning like 1.2.0 or 1.3.0-beta.1")
    if a.channel not in CHANNELS:
        die(f"bad channel '{a.channel}': one of {CHANNELS}")
    if not a.description or len(a.description) > 200:
        die("description is required and must be at most 200 characters")

    app = Path(a.app)
    if not app.is_file():
        die(f"app image not found: {app}")
    images = [(int(x.split(":", 1)[0], 0), Path(x.split(":", 1)[1])) for x in a.image]
    for _, p in images:
        if not p.is_file():
            die(f"image not found: {p}")

    outdir = FW_ROOT / a.board / a.name / a.version
    if outdir.exists() and not a.force:
        die(f"{a.board}/{a.name} v{a.version} is already published. Bump custom_fw_version, "
            f"or pass --force to overwrite (not recommended once pushed).")
    if outdir.exists():
        shutil.rmtree(outdir)
    outdir.mkdir(parents=True)

    build_dt = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)
    stem = f"{a.name}_{a.board}_v{a.version}_{build_dt:%Y%m%d}"

    app_out = outdir / f"{stem}.app.bin"
    shutil.copyfile(app, app_out)
    stamped = stamp_app_image(app_out, a.name, a.version)
    if not stamped:
        print("fwtool: warning: no app descriptor found; flasher won't be able to identify this firmware on a board")

    merged = outdir / f"{stem}.bin"
    parts = sorted(images + [(a.app_offset, app_out)])
    merged.write_bytes(merge_images(parts, a.flash_mode, a.flash_freq, a.flash_size))

    src_dir = Path(a.project_dir).resolve()
    commit = git("rev-parse", "--short=10", "HEAD", cwd=src_dir)
    dirty = bool(git("status", "--porcelain", "--", ".", cwd=src_dir))
    rel_src = os.path.relpath(src_dir, REPO) if str(src_dir).startswith(str(REPO)) else str(src_dir)

    meta = {
        "name": a.name,
        "board": a.board,
        "version": a.version,
        "channel": a.channel,
        "description": a.description,
        "changelog": a.changelog or "",
        "build_date": build_dt.isoformat().replace("+00:00", "Z"),
        "chip": "ESP32-S3",
        "source": {"path": rel_src, "commit": commit + ("-dirty" if dirty else ""), "framework": a.framework},
        "flash": {
            "mode": a.flash_mode,
            "freq": a.flash_freq,
            "size": a.flash_size,
            "min_size_mb": int(a.flash_size.rstrip("MB")),
            "psram_required": a.psram_required,
        },
        "files": {
            "merged": {"file": merged.name, "offset": 0, "size": merged.stat().st_size, "sha256": sha256_file(merged)},
            "app": {"file": app_out.name, "offset": a.app_offset, "size": app_out.stat().st_size,
                    "sha256": sha256_file(app_out)},
        },
        "app_desc_stamped": stamped,
    }
    (outdir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    print(f"fwtool: published {merged.relative_to(REPO)} ({meta['files']['merged']['size']} bytes)")
    if dirty:
        print("fwtool: note: source tree has uncommitted changes; commit them so the build is reproducible")
    cmd_manifest(a)


# --------------------------------------------------------------------------- manifest / verify / list
def collect() -> list[dict]:
    items = []
    for mpath in sorted(FW_ROOT.glob("*/*/*/meta.json")):
        meta = json.loads(mpath.read_text())
        base = mpath.parent.relative_to(REPO).as_posix()
        for f in meta["files"].values():
            f["path"] = f"{base}/{f['file']}"
        items.append(meta)
    return items


def cmd_manifest(_a=None) -> None:
    boards = load_boards()
    items = collect()
    latest: dict = {}
    for m in items:
        if m["channel"] == "test" and any(x["name"] == m["name"] and x["channel"] != "test" for x in items):
            continue
        key = f"{m['board']}/{m['name']}"
        if key not in latest or semver_key(m["version"]) > semver_key(latest[key]):
            latest[key] = m["version"]
    items.sort(key=lambda m: (m["board"], m["name"], semver_key(m["version"])), reverse=False)
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "generated": _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "raw_base": RAW_BASE,
        "boards": boards,
        "latest": latest,
        "firmware": items,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"fwtool: manifest.json updated ({len(items)} firmware)")


def cmd_verify(_a) -> None:
    if not MANIFEST.exists():
        die("manifest.json missing; run `fwtool.py manifest`")
    man = json.loads(MANIFEST.read_text())
    bad = 0
    on_disk = {json.dumps(m, sort_keys=True) for m in collect()}
    for m in man["firmware"]:
        if json.dumps(m, sort_keys=True) not in on_disk:
            print(f"STALE   {m['board']}/{m['name']} v{m['version']}: manifest differs from meta.json")
            bad += 1
        for f in m["files"].values():
            p = REPO / f["path"]
            if not p.is_file():
                print(f"MISSING {f['path']}"); bad += 1
            elif sha256_file(p) != f["sha256"]:
                print(f"BADHASH {f['path']}"); bad += 1
    if len(on_disk) != len(man["firmware"]):
        print("STALE   manifest.json does not list every meta.json"); bad += 1
    if bad:
        die(f"{bad} problem(s). Run `python3 tools/fwtool.py manifest` and commit.")
    print(f"fwtool: OK, {len(man['firmware'])} firmware verified")


def cmd_list(_a) -> None:
    for m in collect():
        print(f"{m['board']:5} {m['name']:20} {m['version']:12} {m['channel']:7} {m['build_date'][:10]}  {m['description'][:60]}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pub = sub.add_parser("publish")
    pub.add_argument("--name", required=True)
    pub.add_argument("--board", required=True)
    pub.add_argument("--version", required=True)
    pub.add_argument("--channel", default="stable")
    pub.add_argument("--description", required=True)
    pub.add_argument("--changelog", default="")
    pub.add_argument("--app", required=True, help="firmware.bin from the build")
    pub.add_argument("--app-offset", type=lambda x: int(x, 0), default=0x10000)
    pub.add_argument("--image", action="append", default=[], help="OFFSET:PATH, e.g. 0x0:bootloader.bin")
    pub.add_argument("--flash-mode", default="dio")
    pub.add_argument("--flash-freq", default="80m")
    pub.add_argument("--flash-size", default="4MB")
    pub.add_argument("--psram-required", action="store_true")
    pub.add_argument("--project-dir", default=".")
    pub.add_argument("--framework", default="")
    pub.add_argument("--force", action="store_true")
    pub.set_defaults(func=cmd_publish)
    sub.add_parser("manifest").set_defaults(func=cmd_manifest)
    sub.add_parser("verify").set_defaults(func=cmd_verify)
    sub.add_parser("list").set_defaults(func=cmd_list)
    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
