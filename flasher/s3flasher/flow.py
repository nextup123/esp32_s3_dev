"""The flash procedure shared by the GUI and the CLI, with every safety check in one place."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import binfo
from .catalog import Catalog, FirmwareEntry, semver_key, sha256_file
from .config import Paths, Settings, save_settings
from .device import DeviceInfo, FlashError, Session, check_compat, make_backup_name, translate

Confirm = Callable[[str, list[str]], bool]   # (title, lines) -> proceed?


@dataclass
class FlashResult:
    ok: bool
    skipped_same: bool = False
    device: DeviceInfo | None = None
    backup: Path | None = None
    seconds: float = 0.0
    message: str = ""


def append_history(paths: Paths, record: dict) -> None:
    paths.root.mkdir(parents=True, exist_ok=True)
    record = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), **record}
    with open(paths.history, "a") as f:
        f.write(json.dumps(record) + "\n")


def read_history(paths: Paths, limit: int = 200) -> list[dict]:
    try:
        lines = paths.history.read_text().splitlines()[-limit:]
    except FileNotFoundError:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


def prepare_image(cat: Catalog, e: FirmwareEntry, log, progress) -> tuple[Path, binfo.BinInfo]:
    """Make sure we have a good local copy and that it is an ESP32-S3 image."""
    if e.origin == "repo" and e.status != "cached":
        log(f"Downloading {e.title} ...")
        cat.download(e, progress=lambda c, t: progress("download", c, t))
    path = e.local_path
    if not path or not path.exists():
        raise FlashError("Firmware file is missing from the offline folder.", "Refresh the catalogue.", "io")
    if e.sha256 and sha256_file(path) != e.sha256:
        if e.origin == "repo":
            log("Cached file is corrupt; downloading it again...")
            path.unlink(missing_ok=True)
            e.status = "online"
            cat.download(e, progress=lambda c, t: progress("download", c, t))
        else:
            raise FlashError("The local file changed since it was scanned.", "Refresh and try again.", "io")
    info = binfo.inspect_file(str(path))
    if info.kind == "unknown":
        raise FlashError(f"{path.name} is not an ESP firmware image.", "; ".join(info.warnings), "mismatch")
    if info.chip and info.chip != "ESP32-S3":
        raise FlashError(f"{path.name} is built for {info.chip}, not ESP32-S3.", "", "mismatch")
    return path, info


def flash_entry(cat: Catalog, settings: Settings, paths: Paths, e: FirmwareEntry, port: str,
                log: Callable[[str], None], progress: Callable[[str, int, int], None],
                confirm: Confirm, force: bool = False) -> FlashResult:
    t0 = time.time()
    path, info = prepare_image(cat, e, log, progress)
    offset = e.flash_offset if e.origin == "repo" else info.flash_offset
    log(f"Image: {path.name} ({info.kind}, {info.size} bytes) -> 0x{offset:x}")

    baud = settings.baud
    for attempt in (1, 2):
        try:
            with Session(port, baud, log, progress) as s:
                dev = s.info()
                log(f"Board: {dev.description}, flash {dev.flash_mb or '?'} MB, "
                    f"PSRAM {str(dev.psram_mb) + ' MB' if dev.psram_mb else 'none/external'}, MAC {dev.mac}")
                if attempt == 1:
                    _preflight(settings, e, info, dev, confirm, force, log)
                backup = None
                if settings.backup_before_flash and dev.flash_mb and attempt == 1:
                    backup = s.backup(paths.backups / make_backup_name(dev), dev.flash_mb)
                    log(f"Backup saved: {backup}")
                s.flash(path, offset, erase_all=settings.erase_all)
                s.reset()
            _remember_board(settings, paths, dev, e)
            dt = time.time() - t0
            append_history(paths, {"result": "ok", "port": port, "mac": dev.mac, "firmware": e.name,
                                   "version": e.version, "board": e.board, "file": path.name,
                                   "sha256": e.sha256 or info.sha256, "seconds": round(dt, 1)})
            return FlashResult(True, device=dev, backup=backup, seconds=dt,
                               message=f"Flashed {e.title} in {dt:.0f} s")
        except FlashError as fe:
            if fe.kind == "io" and attempt == 1 and baud > 115200:
                log(f"Connection dropped at {baud} baud; retrying once at 115200 ...")
                baud = 115200
                time.sleep(1.0)
                continue
            append_history(paths, {"result": "failed", "port": port, "firmware": e.name, "version": e.version,
                                   "error": str(fe)})
            raise
        except Exception as ex:  # noqa: BLE001
            fe = translate(ex, port)
            if fe.kind == "io" and attempt == 1 and baud > 115200:
                log(f"Connection dropped ({ex}); retrying once at 115200 ...")
                baud = 115200
                time.sleep(1.0)
                continue
            append_history(paths, {"result": "failed", "port": port, "firmware": e.name, "version": e.version,
                                   "error": str(fe)})
            raise fe from ex
    raise FlashError("Flashing failed")


def _preflight(settings, e, info, dev: DeviceInfo, confirm: Confirm, force: bool, log) -> None:
    known = settings.known_devices.get(dev.mac, {}).get("board")
    min_flash = e.min_flash_mb or (int(info.flash_size.rstrip("MB")) if info.flash_size and info.kind == "merged" and info.flash_size.endswith("MB") else 0)
    block, warn = check_compat(e.board, min_flash, e.psram_required, dev, known)
    if info.kind == "app" and not dev.partitions:
        block.append("This is an app-only image but the board has no partition table. Use a merged image.")
    run = dev.running_app
    if run and run.app and run.app.project == e.name:
        if run.app.version == e.version:
            warn.append(f"{e.title} is already installed on this board (reflashing anyway is fine).")
        elif semver_key(e.version) < semver_key(run.app.version):
            warn.append(f"This is a DOWNGRADE: board has v{run.app.version}, you picked v{e.version}.")
    if settings.erase_all:
        warn.append("'Erase all' is on: saved settings and data (NVS, filesystems) on the board will be wiped.")
    if block and not force:
        raise FlashError("This firmware can't go on this board:\n- " + "\n- ".join(block),
                         "Pick firmware built for this board.", "mismatch")
    for b in block:
        log(f"FORCED past: {b}")
    if warn and not force:
        if not confirm("Please confirm", warn):
            raise FlashError("Cancelled.", "", "cancelled")


def _remember_board(settings: Settings, paths: Paths, dev: DeviceInfo, e: FirmwareEntry) -> None:
    if e.board in ("unknown", "") or dev.mac in settings.known_devices:
        return
    settings.known_devices[dev.mac] = {"board": e.board, "nickname": "", "auto": True}
    save_settings(paths, settings)
