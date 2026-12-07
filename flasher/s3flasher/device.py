"""Talk to the board through esptool (in-process, esptool >= 5).

Everything here is blocking; the GUI runs it in a worker thread.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import esptool
from esptool import cmds
from esptool.logger import TemplateLogger, log

from . import binfo

ProgressCb = Callable[[str, int, int], None]   # stage, current, total
LogCb = Callable[[str], None]


class FlashError(Exception):
    def __init__(self, message: str, hint: str = "", kind: str = "error"):
        super().__init__(message)
        self.hint = hint
        self.kind = kind   # "connect" | "permission" | "busy" | "gone" | "mismatch" | "io" | "error"


@dataclass
class InstalledApp:
    partition: str
    kind: str
    offset: int
    app: binfo.AppDesc | None
    active: bool


@dataclass
class DeviceInfo:
    port: str
    chip: str
    description: str
    features: list[str]
    mac: str
    flash_mb: int | None
    psram_mb: int | None
    crystal_mhz: int | None
    usb_jtag: bool
    apps: list[InstalledApp] = field(default_factory=list)
    partitions: list[binfo.Partition] = field(default_factory=list)

    @property
    def running_app(self) -> InstalledApp | None:
        for a in self.apps:
            if a.active and a.app:
                return a
        for a in self.apps:
            if a.app:
                return a
        return None


class _Bridge(TemplateLogger):
    """Routes esptool's console output and progress bars to our callbacks."""

    def __init__(self, on_log: LogCb, on_progress: ProgressCb, stage: list):
        self.on_log, self.on_progress, self.stage_ref = on_log, on_progress, stage

    def print(self, *args, **kwargs):
        msg = kwargs.get("sep", " ").join(str(a) for a in args).rstrip()
        if msg:
            self.on_log(msg)

    def note(self, message):
        self.on_log(f"Note: {message}")

    def warning(self, message):
        self.on_log(f"Warning: {message}")

    def error(self, message):
        self.on_log(f"Error: {message}")

    def stage(self, finish=False):
        pass

    def progress_bar(self, cur_iter, total_iters, prefix="", suffix="", bar_length=30):
        self.on_progress(self.stage_ref[0], int(cur_iter), int(total_iters))

    def set_verbosity(self, verbosity):
        pass


def translate(e: BaseException, port: str) -> FlashError:
    s = str(e)
    low = s.lower()
    if isinstance(e, FlashError):
        return e
    if "permission denied" in low or "errno 13" in low:
        return FlashError(f"No permission to open {port}.", "Use the 'Fix permissions' button.", "permission")
    if "no such file" in low or "errno 2]" in low or "device not configured" in low or "errno 5]" in low or not os.path.exists(port):
        return FlashError(f"{port} disappeared.", "The board was unplugged or re-enumerated. Re-plug it and pick the port again.", "gone")
    if "errno 16" in low or "exclusively lock" in low or "resource busy" in low or "port is busy" in low:
        return FlashError(f"{port} is in use by another program.",
                          "Close serial monitors / Arduino IDE / PlatformIO monitor, then retry.", "busy")
    if "failed to connect" in low or "no serial data received" in low or "wrong boot mode" in low:
        return FlashError("Could not get the board into download mode.",
                          "Hold the BOOT button, tap RESET (RST/EN), release BOOT, then click Retry.\n"
                          "On the native USB port this is also needed if the running firmware crashed USB.", "connect")
    if "timed out" in low or "packet" in low or "serial exception" in low:
        return FlashError("The connection dropped while talking to the board.",
                          "Try a shorter/better USB cable, avoid unpowered hubs, or lower the baud rate.", "io")
    return FlashError(s or e.__class__.__name__)


class Session:
    """One esptool connection. Use as a context manager."""

    def __init__(self, port: str, baud: int = 921600, on_log: LogCb = print, on_progress: ProgressCb | None = None):
        self.port, self.baud = port, baud
        self.on_log = on_log
        self.on_progress = on_progress or (lambda *_: None)
        self._stage = ["connect"]
        self.esp = None

    # ---------------------------------------------------------------- connect
    def __enter__(self):
        log.set_logger(_Bridge(self.on_log, self.on_progress, self._stage))
        last = None
        for mode in ("default-reset", "usb-reset", "no-reset"):
            self.on_log(f"Connecting to {self.port} ({mode})...")
            try:
                self.esp = cmds.detect_chip(self.port, 115200, mode, connect_attempts=3)
                break
            except Exception as e:  # noqa: BLE001
                last = translate(e, self.port)
                if last.kind in ("permission", "busy", "gone"):
                    raise last
        if self.esp is None:
            raise last or FlashError("Could not connect")
        if self.esp.CHIP_NAME != "ESP32-S3":
            chip = self.esp.CHIP_NAME
            self._close()
            raise FlashError(f"This board is an {chip}, not an ESP32-S3.",
                             "All firmware in this catalogue is built for ESP32-S3.", "mismatch")
        self.esp = cmds.run_stub(self.esp)
        if self.baud != 115200 and not self.esp.uses_usb_jtag_serial():
            try:
                self.esp.change_baud(self.baud)
            except Exception as e:  # noqa: BLE001
                self.on_log(f"Could not switch to {self.baud} baud ({e}); staying at 115200")
        return self

    def __exit__(self, *exc):
        self._close()
        return False

    def _close(self):
        try:
            if self.esp is not None:
                self.esp._port.close()
        except Exception:
            pass

    def _set_stage(self, s: str):
        self._stage[0] = s

    # ---------------------------------------------------------------- read
    def info(self, read_apps: bool = True) -> DeviceInfo:
        esp = self.esp
        self._set_stage("inspect")
        flash_mb = None
        try:
            size = cmds.detect_flash_size(esp)
            flash_mb = int(size.rstrip("MB")) if size and size.endswith("MB") else None
        except Exception:
            pass
        feats = []
        try:
            feats = esp.get_chip_features()
        except Exception:
            pass
        psram = None   # None = unknown (no in-package PSRAM reported; a module may still have external PSRAM)
        for f in feats:
            m = re.search(r"PSRAM\s*(\d+)\s*MB", f, re.I)
            if m:
                psram = int(m.group(1))
        mac = ":".join(f"{b:02x}" for b in esp.read_mac())
        try:
            xtal = esp.get_crystal_freq()
        except Exception:
            xtal = None
        info = DeviceInfo(port=self.port, chip=esp.CHIP_NAME, description=esp.get_chip_description(),
                          features=feats, mac=mac, flash_mb=flash_mb, psram_mb=psram,
                          crystal_mhz=xtal, usb_jtag=bool(esp.uses_usb_jtag_serial()))
        if read_apps:
            try:
                self._read_apps(info)
            except Exception as e:  # noqa: BLE001
                self.on_log(f"Could not read installed firmware: {e}")
        return info

    def _read(self, addr: int, size: int) -> bytes:
        return cmds.read_flash(self.esp, addr, size, None, no_progress=True)

    def _read_apps(self, info: DeviceInfo) -> None:
        pt = self._read(binfo.PART_TABLE_OFFSET, binfo.PART_TABLE_SIZE)
        parts = binfo.parse_partition_table(pt)
        info.partitions = parts
        if not parts:
            self.on_log("No partition table on the board (blank or erased flash).")
            return
        apps = [p for p in parts if p.is_app]
        otas = [p for p in apps if p.kind.startswith("ota_")]
        active_ota = None
        od = next((p for p in parts if p.kind == "otadata"), None)
        if od and otas:
            active_ota = binfo.active_ota_slot(self._read(od.offset, 0x2000), len(otas))
        for p in apps:
            head = self._read(p.offset, 0x200)
            desc = binfo.parse_app_desc(head)
            if p.kind == "factory":
                active = active_ota is None
            elif p.kind.startswith("ota_"):
                idx = int(p.kind[4:])
                active = (active_ota == idx) or (active_ota is None and idx == 0 and not any(a.kind == "factory" for a in apps))
            else:
                active = False
            info.apps.append(InstalledApp(p.label, p.kind, p.offset, desc, active))

    def backup(self, dest: Path, flash_mb: int) -> Path:
        self._set_stage("backup")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".part")
        cmds.read_flash(self.esp, 0, flash_mb * 1024 * 1024, str(tmp))
        os.replace(tmp, dest)
        return dest

    # ---------------------------------------------------------------- write
    def flash(self, image: Path, offset: int, erase_all: bool = False, skip_if_same: bool = False) -> bool:
        """Write `image` at `offset`. Returns False if skipped because identical."""
        if erase_all:
            self._set_stage("erase")
            self.on_log("Erasing entire flash (this also wipes saved settings/NVS)...")
            cmds.erase_flash(self.esp)
        self._set_stage("write")
        kwargs = dict(compress=True)
        if skip_if_same and not erase_all:
            kwargs["skip_flashed"] = True
        cmds.write_flash(self.esp, [(offset, str(image))], **kwargs)
        return True

    def reset(self):
        self._set_stage("reset")
        try:
            cmds.reset_chip(self.esp, "hard-reset")
        except Exception as e:  # noqa: BLE001
            self.on_log(f"Reset failed ({e}); press the RESET button on the board.")

    def erase(self):
        self._set_stage("erase")
        cmds.erase_flash(self.esp)


def esptool_version() -> str:
    return getattr(esptool, "__version__", "?")


def check_compat(entry_board: str, entry_min_flash: int, entry_psram: bool, dev: DeviceInfo,
                 known_board: str | None) -> tuple[list[str], list[str]]:
    """Return (blocking problems, warnings) for flashing an entry onto a detected device."""
    block, warn = [], []
    if dev.flash_mb and entry_min_flash and dev.flash_mb < entry_min_flash:
        block.append(f"Firmware needs {entry_min_flash} MB flash, this board has {dev.flash_mb} MB.")
    if entry_psram and not dev.psram_mb:
        warn.append("Firmware needs PSRAM and the chip reports no in-package PSRAM. "
                    "Only continue if the module has external PSRAM, otherwise it will crash at boot.")
    if known_board and entry_board not in ("unknown", known_board):
        warn.append(f"This board is registered as {known_board.upper()}, but the firmware is for {entry_board.upper()}.")
    return block, warn


def make_backup_name(dev: DeviceInfo) -> str:
    app = dev.running_app
    tag = f"_{app.app.project}-{app.app.version}" if app and app.app and app.app.project else ""
    return f"{dev.mac.replace(':', '')}{tag}_{time.strftime('%Y%m%d-%H%M%S')}_{dev.flash_mb or 0}MB.bin"
