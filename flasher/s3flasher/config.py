"""Paths and persistent settings (plain JSON so CLI and GUI share them)."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

APP_NAME = "S3Flasher"
VERSION = "1.0.0"
MANIFEST_SCHEMA_SUPPORTED = 1
DEFAULT_REPO = "nextup123/esp32_s3_dev"
DEFAULT_BRANCH = "main"


def home_dir() -> Path:
    return Path(os.environ.get("S3FLASHER_HOME", Path.home() / "S3Flasher"))


@dataclass
class Settings:
    repo: str = DEFAULT_REPO
    branch: str = DEFAULT_BRANCH
    baud: int = 921600
    verify: bool = True
    erase_all: bool = False
    backup_before_flash: bool = False
    open_monitor_after_flash: bool = True
    monitor_baud: int = 115200
    show_channels: list[str] = field(default_factory=lambda: ["stable", "beta", "test"])
    auto_check_online: bool = True
    # MAC -> {"board": "dev", "nickname": "My DEV"}; lets us warn about wrong-board flashes
    known_devices: dict = field(default_factory=dict)
    # optional mirror (e.g. a LAN web server or file share served over http); empty = GitHub
    raw_base_override: str = ""

    @property
    def raw_base(self) -> str:
        if self.raw_base_override:
            return self.raw_base_override.rstrip("/") + "/"
        return f"https://raw.githubusercontent.com/{self.repo}/{self.branch}/"

    @property
    def manifest_url(self) -> str:
        return self.raw_base + "manifest.json"


class Paths:
    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else home_dir()
        self.firmware = self.root / "firmware"      # offline folder: downloads + your own .bin files
        self.backups = self.root / "backups"
        self.logs = self.root / "logs"
        self.cache = self.root / ".cache"
        self.manifest_cache = self.cache / "manifest.json"
        self.manifest_etag = self.cache / "manifest.etag"
        self.settings = self.root / "settings.json"
        self.history = self.root / "history.jsonl"

    def ensure(self) -> "Paths":
        for d in (self.firmware, self.backups, self.logs, self.cache):
            d.mkdir(parents=True, exist_ok=True)
        readme = self.firmware / "README.txt"
        if not readme.exists():
            readme.write_text(
                "S3Flasher offline firmware folder\n\n"
                "- Firmware downloaded from the repo is kept here (same layout as the repo), so it\n"
                "  stays available with no network.\n"
                "- Drop your own .bin files anywhere in this folder. A merged image (bootloader +\n"
                "  partitions + app) is flashed at 0x0, an app-only image at 0x10000.\n"
                "- Optional: put a meta.json next to a .bin (same format as the repo) to give it a\n"
                "  name, board and description.\n")
        return self


def load_settings(paths: Paths) -> Settings:
    s = Settings()
    try:
        data = json.loads(paths.settings.read_text())
        for k, v in data.items():
            if hasattr(s, k):
                setattr(s, k, v)
    except FileNotFoundError:
        pass
    except Exception:
        # corrupt settings file: keep a copy and start fresh rather than crash
        try:
            paths.settings.rename(paths.settings.with_suffix(".json.corrupt"))
        except OSError:
            pass
    return s


def save_settings(paths: Paths, s: Settings) -> None:
    paths.root.mkdir(parents=True, exist_ok=True)
    tmp = paths.settings.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(s), indent=2))
    os.replace(tmp, paths.settings)
