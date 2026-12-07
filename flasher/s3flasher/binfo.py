"""Inspect ESP32 binaries: merged images, app images, partition tables, app descriptors.

No Qt and no esptool imports here so it is cheap to use from the CLI, GUI and tests.
"""
from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field

IMAGE_MAGIC = 0xE9
APP_DESC_MAGIC = 0xABCD5432
PART_MAGIC = 0x50AA
PART_TABLE_OFFSET = 0x8000
PART_TABLE_SIZE = 0xC00

# chip_id field of the extended image header
CHIP_IDS = {0: "ESP32", 2: "ESP32-S2", 5: "ESP32-C3", 9: "ESP32-S3", 12: "ESP32-C2", 13: "ESP32-C6", 16: "ESP32-H2", 18: "ESP32-P4"}
FLASH_SIZES = {0: "1MB", 1: "2MB", 2: "4MB", 3: "8MB", 4: "16MB", 5: "32MB", 6: "64MB", 7: "128MB"}
FLASH_MODES = {0: "qio", 1: "qout", 2: "dio", 3: "dout"}


@dataclass
class AppDesc:
    project: str
    version: str
    date: str
    time: str
    idf: str

    @property
    def label(self) -> str:
        return f"{self.project} v{self.version}" if self.project else "(unnamed app)"


@dataclass
class Partition:
    label: str
    type: int
    subtype: int
    offset: int
    size: int

    @property
    def is_app(self) -> bool:
        return self.type == 0

    @property
    def kind(self) -> str:
        if self.type == 0:
            if self.subtype == 0x00:
                return "factory"
            if 0x10 <= self.subtype <= 0x1F:
                return f"ota_{self.subtype - 0x10}"
            if self.subtype == 0x20:
                return "test"
        if self.type == 1:
            return {0x00: "otadata", 0x01: "phy", 0x02: "nvs", 0x03: "coredump", 0x04: "nvs_keys",
                    0x80: "esphttpd", 0x81: "fat", 0x82: "spiffs", 0x83: "littlefs"}.get(self.subtype, f"data:{self.subtype:#x}")
        return f"{self.type:#x}:{self.subtype:#x}"


@dataclass
class BinInfo:
    kind: str                     # "merged" | "app" | "bootloader" | "unknown"
    size: int
    sha256: str
    chip: str | None = None
    flash_size: str | None = None
    flash_mode: str | None = None
    app: AppDesc | None = None
    partitions: list[Partition] = field(default_factory=list)
    flash_offset: int = 0         # where this file should be written
    warnings: list[str] = field(default_factory=list)


def parse_app_desc(blob: bytes) -> AppDesc | None:
    """blob = the first >= 0x120 bytes of an app image (starting at its 0xE9 header)."""
    if len(blob) < 0x20 + 0x100 or blob[0] != IMAGE_MAGIC:
        return None
    d = blob[0x20:]
    if struct.unpack_from("<I", d, 0)[0] != APP_DESC_MAGIC:
        return None
    s = lambda a, n: d[a:a + n].split(b"\0")[0].decode(errors="replace").strip()
    return AppDesc(project=s(48, 32), version=s(16, 32), time=s(80, 16), date=s(96, 16), idf=s(112, 32))


def parse_partition_table(blob: bytes) -> list[Partition]:
    parts = []
    for i in range(0, min(len(blob), PART_TABLE_SIZE), 32):
        e = blob[i:i + 32]
        if len(e) < 32:
            break
        magic, ptype, sub, off, size = struct.unpack_from("<HBBII", e, 0)
        if magic != PART_MAGIC:
            break
        label = e[12:28].split(b"\0")[0].decode(errors="replace")
        parts.append(Partition(label, ptype, sub, off, size))
    return parts


def active_ota_slot(otadata: bytes, n_ota: int) -> int | None:
    """Return active ota_N index from an otadata dump, or None if blank.

    Uses the highest sequence number whose state is not INVALID/ABORTED (CRC not checked:
    this is only used to label which app is running)."""
    best = None
    for sector in (0, 0x1000):
        e = otadata[sector:sector + 32]
        if len(e) < 32:
            continue
        seq = struct.unpack_from("<I", e, 0)[0]
        state = struct.unpack_from("<I", e, 24)[0]
        if seq in (0, 0xFFFFFFFF) or state in (3, 4):  # 3=INVALID, 4=ABORTED
            continue
        if best is None or seq > best:
            best = seq
    if best is None or n_ota == 0:
        return None
    return (best - 1) % n_ota


def inspect_bytes(data: bytes) -> BinInfo:
    info = BinInfo(kind="unknown", size=len(data), sha256=hashlib.sha256(data).hexdigest())
    if len(data) < 24 or data[0] != IMAGE_MAGIC:
        info.warnings.append("Not an ESP image (no 0xE9 header at the start).")
        return info
    chip_id = struct.unpack_from("<H", data, 12)[0]
    info.chip = CHIP_IDS.get(chip_id, f"unknown chip id {chip_id}")
    info.flash_mode = FLASH_MODES.get(data[2], "?")
    info.flash_size = FLASH_SIZES.get(data[3] >> 4, "?")

    has_pt = len(data) > PART_TABLE_OFFSET + 2 and struct.unpack_from("<H", data, PART_TABLE_OFFSET)[0] == PART_MAGIC
    app_desc = parse_app_desc(data[:0x200])
    if has_pt:
        info.kind = "merged"
        info.flash_offset = 0
        info.partitions = parse_partition_table(data[PART_TABLE_OFFSET:PART_TABLE_OFFSET + PART_TABLE_SIZE])
        for p in info.partitions:
            if p.is_app and p.offset + 0x200 <= len(data) and data[p.offset] == IMAGE_MAGIC:
                info.app = parse_app_desc(data[p.offset:p.offset + 0x200])
                if info.app:
                    break
        if not info.app:
            info.warnings.append("Merged image without a readable app descriptor.")
    elif app_desc:
        info.kind = "app"
        info.app = app_desc
        info.flash_offset = 0x10000
        info.warnings.append("App-only image: it will be written at 0x10000 and relies on the bootloader "
                             "and partition table already on the board.")
    else:
        info.kind = "bootloader"
        info.flash_offset = 0x0
        info.warnings.append("Looks like a bootloader-only image.")
    return info


def inspect_file(path: str) -> BinInfo:
    with open(path, "rb") as f:
        return inspect_bytes(f.read())
