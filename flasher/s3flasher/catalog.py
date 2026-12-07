"""Firmware catalogue: repo manifest (online or cached) + the offline firmware folder."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import binfo
from .config import MANIFEST_SCHEMA_SUPPORTED, VERSION, Paths, Settings

UA = f"S3Flasher/{VERSION}"
_hash_cache: dict[tuple, str] = {}


def sha256_file(path: Path) -> str:
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    if key not in _hash_cache:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        _hash_cache[key] = h.hexdigest()
    return _hash_cache[key]


def semver_key(v: str):
    core, _, pre = (v or "0").partition("-")
    try:
        nums = tuple(int(x) for x in core.split("."))
    except ValueError:
        nums = (0,)
    return nums + ((1, "") if not pre else (0, pre))


@dataclass
class FirmwareEntry:
    name: str
    board: str
    version: str
    channel: str = "local"
    description: str = ""
    changelog: str = ""
    build_date: str = ""
    size: int = 0
    sha256: str = ""
    remote_path: str | None = None       # path inside the repo
    local_path: Path | None = None       # file on disk, if we have it
    origin: str = "repo"                 # "repo" | "local"
    status: str = "online"               # "online" | "cached" | "corrupt" | "local"
    flash_offset: int = 0
    min_flash_mb: int = 0
    psram_required: bool = False
    source_commit: str = ""
    is_latest: bool = False
    meta: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.board}/{self.name}/{self.version}/{self.origin}:{self.local_path or self.remote_path}"

    @property
    def available_offline(self) -> bool:
        return self.status in ("cached", "local")

    @property
    def title(self) -> str:
        return f"{self.name} v{self.version}"


class DownloadError(Exception):
    pass


class Catalog:
    def __init__(self, paths: Paths, settings: Settings):
        self.paths = paths
        self.settings = settings
        self.manifest: dict | None = None
        self.entries: list[FirmwareEntry] = []
        self.boards: dict = {}
        self.online_state = "unknown"       # "online" | "offline" | "unknown"
        self.state_detail = ""
        self.manifest_age: float | None = None
        self.warnings: list[str] = []

    # ------------------------------------------------------------------ manifest
    def fetch_manifest(self, online: bool = True, timeout: float = 8.0) -> None:
        self.warnings = []
        data = None
        if online:
            try:
                data = self._download_manifest(timeout)
                self.online_state = "online"
                self.state_detail = f"Connected to {self.settings.repo}"
            except Exception as e:  # network down, DNS, 404, proxy, bad JSON...
                self.online_state = "offline"
                if isinstance(e, urllib.error.HTTPError) and e.code == 404:
                    self.state_detail = (f"No manifest.json on {self.settings.repo} branch '{self.settings.branch}' "
                                         "(nothing published there yet); using cached catalogue")
                else:
                    self.state_detail = f"Repo unreachable ({_short_err(e)}); using cached catalogue"
        else:
            self.online_state = "offline"
            self.state_detail = "Offline mode"
        if data is None:
            try:
                data = json.loads(self.paths.manifest_cache.read_text())
                self.manifest_age = time.time() - self.paths.manifest_cache.stat().st_mtime
            except FileNotFoundError:
                self.state_detail += " - no cached catalogue yet, showing local files only"
            except Exception:
                self.warnings.append("Cached catalogue was corrupt and has been ignored.")
        else:
            self.manifest_age = 0
        if data is not None:
            schema = data.get("schema", 0)
            if schema > MANIFEST_SCHEMA_SUPPORTED:
                self.warnings.append(f"The repo uses catalogue format {schema}, newer than this flasher "
                                     f"understands ({MANIFEST_SCHEMA_SUPPORTED}). Update S3Flasher (git pull).")
        self.manifest = data
        self.boards = (data or {}).get("boards", {})
        self.rescan()

    def _download_manifest(self, timeout: float) -> dict:
        self.paths.cache.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(self.settings.manifest_url + f"?t={int(time.time()) // 60}", headers={"User-Agent": UA})
        etag = self.paths.manifest_etag.read_text().strip() if self.paths.manifest_etag.exists() else ""
        if etag and self.paths.manifest_cache.exists():
            req.add_header("If-None-Match", etag)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                new_etag = r.headers.get("ETag", "")
        except urllib.error.HTTPError as e:
            if e.code == 304:
                os.utime(self.paths.manifest_cache)
                return json.loads(self.paths.manifest_cache.read_text())
            raise
        data = json.loads(body)  # validate before replacing the cache
        if not isinstance(data, dict) or "firmware" not in data:
            raise ValueError("not a firmware manifest")
        tmp = self.paths.manifest_cache.with_suffix(".tmp")
        tmp.write_bytes(body)
        os.replace(tmp, self.paths.manifest_cache)
        if new_etag:
            self.paths.manifest_etag.write_text(new_etag)
        return data

    # ------------------------------------------------------------------ entries
    def local_path_for(self, repo_path: str) -> Path:
        rel = repo_path[len("firmware/"):] if repo_path.startswith("firmware/") else repo_path
        return self.paths.firmware / rel

    def rescan(self) -> None:
        entries: list[FirmwareEntry] = []
        known_files: set[Path] = set()
        latest = (self.manifest or {}).get("latest", {})
        for m in (self.manifest or {}).get("firmware", []):
            try:
                f = m["files"]["merged"]
                e = FirmwareEntry(
                    name=m["name"], board=m["board"], version=m["version"], channel=m.get("channel", "stable"),
                    description=m.get("description", ""), changelog=m.get("changelog", ""),
                    build_date=m.get("build_date", ""), size=f["size"], sha256=f["sha256"],
                    remote_path=f["path"], origin="repo", flash_offset=f.get("offset", 0),
                    min_flash_mb=m.get("flash", {}).get("min_size_mb", 0),
                    psram_required=m.get("flash", {}).get("psram_required", False),
                    source_commit=m.get("source", {}).get("commit", ""), meta=m,
                    is_latest=latest.get(f"{m['board']}/{m['name']}") == m["version"])
            except (KeyError, TypeError):
                self.warnings.append(f"Skipped a malformed catalogue entry: {m!r:.80}")
                continue
            lp = self.local_path_for(e.remote_path)
            known_files.add(lp.resolve())
            known_files.add(lp.with_name(lp.name.replace(".bin", ".app.bin")).resolve())
            if lp.exists():
                e.local_path = lp
                e.status = "cached" if lp.stat().st_size == e.size and sha256_file(lp) == e.sha256 else "corrupt"
            entries.append(e)

        # anything else in the offline folder
        if self.paths.firmware.exists():
            for p in sorted(self.paths.firmware.rglob("*.bin")):
                if p.resolve() in known_files or p.name.endswith(".part"):
                    continue
                if p.name.endswith(".app.bin") and p.with_name(p.name.replace(".app.bin", ".bin")).exists():
                    continue
                e = self._local_entry(p)
                if e:
                    entries.append(e)
        entries.sort(key=lambda e: (e.board, e.name, semver_key(e.version)), reverse=False)
        self.entries = entries

    def _local_entry(self, p: Path) -> FirmwareEntry | None:
        try:
            info = binfo.inspect_file(str(p))
        except OSError:
            return None
        meta = {}
        mp = p.parent / "meta.json"
        if mp.exists():
            try:
                meta = json.loads(mp.read_text())
            except Exception:
                meta = {}
        st = p.stat()
        name = meta.get("name") or (info.app.project if info.app and info.app.project else p.stem)
        version = meta.get("version") or (info.app.version if info.app else "?")
        desc = meta.get("description") or f"Local file ({info.kind} image)"
        return FirmwareEntry(
            name=name, board=meta.get("board", "unknown"), version=version, channel="local",
            description=desc, changelog=meta.get("changelog", ""),
            build_date=meta.get("build_date") or time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime)),
            size=st.st_size, sha256=sha256_file(p), local_path=p, origin="local", status="local",
            flash_offset=info.flash_offset, meta={"binfo": info})

    def add_local_file(self, src: Path) -> Path:
        """Copy a dropped/opened .bin into the offline folder (imported/), return new path."""
        dest_dir = self.paths.firmware / "imported"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / src.name
        if dest.exists() and sha256_file(dest) != sha256_file(src):
            dest = dest_dir / f"{src.stem}_{time.strftime('%Y%m%d-%H%M%S')}{src.suffix}"
        if not dest.exists():
            shutil.copy2(src, dest)
        self.rescan()
        return dest

    def import_repo(self, repo_root: Path) -> int:
        """Seed the cache + offline folder from a local checkout/clone of the firmware repo.

        Lets a fresh install work fully offline (and before anything is pushed to GitHub).
        Only copies files whose SHA-256 matches the manifest. Returns number of files imported.
        """
        repo_root = Path(repo_root)
        man_path = repo_root / "manifest.json"
        data = json.loads(man_path.read_text())
        if "firmware" not in data:
            raise ValueError(f"{man_path} is not a firmware manifest")
        self.paths.cache.mkdir(parents=True, exist_ok=True)
        # don't replace a newer cached catalogue (e.g. one already fetched from GitHub)
        try:
            cached = json.loads(self.paths.manifest_cache.read_text())
        except Exception:
            cached = None
        if not cached or cached.get("generated", "") <= data.get("generated", ""):
            tmp = self.paths.manifest_cache.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2))
            os.replace(tmp, self.paths.manifest_cache)
        n = 0
        for m in data["firmware"]:
            for f in m.get("files", {}).values():
                src = repo_root / f["path"]
                dest = self.local_path_for(f["path"])
                if not src.is_file() or sha256_file(src) != f["sha256"]:
                    continue
                if dest.exists() and sha256_file(dest) == f["sha256"]:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                (dest.parent / "meta.json").write_text(json.dumps(m, indent=2))
                n += 1
        self.manifest = data
        self.boards = data.get("boards", {})
        self.rescan()
        return n

    def boards_for_filter(self) -> list[str]:
        return sorted({e.board for e in self.entries})

    def installed_match(self, project: str, version: str) -> FirmwareEntry | None:
        for e in self.entries:
            if e.name == project and e.version == version:
                return e
        return None

    def newer_than(self, board: str, project: str, version: str) -> FirmwareEntry | None:
        best = None
        for e in self.entries:
            if e.name == project and e.origin == "repo" and (board in (e.board, "unknown")):
                if semver_key(e.version) > semver_key(version) and (best is None or semver_key(e.version) > semver_key(best.version)):
                    best = e
        return best

    # ------------------------------------------------------------------ download
    def download(self, e: FirmwareEntry, progress: Callable[[int, int], None] | None = None,
                 cancelled: Callable[[], bool] | None = None, timeout: float = 20.0) -> Path:
        if e.origin != "repo" or not e.remote_path:
            raise DownloadError("Only repo firmware can be downloaded")
        dest = self.local_path_for(e.remote_path)
        if dest.exists() and dest.stat().st_size == e.size and sha256_file(dest) == e.sha256:
            e.local_path, e.status = dest, "cached"
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(dest.parent).free
        if free < e.size * 2:
            raise DownloadError(f"Not enough disk space in {dest.parent} ({free // 1024} KB free)")
        part = dest.with_name(dest.name + ".part")
        url = self.settings.raw_base + e.remote_path
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                self._fetch(url, part, e.size, progress, cancelled, timeout)
                got = sha256_file(part)
                if got != e.sha256:
                    part.unlink(missing_ok=True)
                    raise DownloadError(f"Checksum mismatch (got {got[:12]}..., expected {e.sha256[:12]}...)")
                os.replace(part, dest)
                # keep meta next to the file so it stays described with no cached manifest
                (dest.parent / "meta.json").write_text(json.dumps(e.meta, indent=2))
                e.local_path, e.status = dest, "cached"
                return dest
            except DownloadError as ex:
                last_err = ex
                if "cancelled" in str(ex).lower():
                    raise
            except Exception as ex:
                last_err = ex
            time.sleep(min(2 ** attempt, 4))
        raise DownloadError(f"Download failed after 3 attempts: {_short_err(last_err)}")

    @staticmethod
    def _fetch(url, part: Path, total: int, progress, cancelled, timeout) -> None:
        have = part.stat().st_size if part.exists() else 0
        if have > total:
            part.unlink(); have = 0
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        if have:
            req.add_header("Range", f"bytes={have}-")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            mode = "ab" if (have and r.status == 206) else "wb"
            if mode == "wb":
                have = 0
            with open(part, mode) as f:
                while True:
                    if cancelled and cancelled():
                        raise DownloadError("Download cancelled")
                    chunk = r.read(32768)
                    if not chunk:
                        break
                    f.write(chunk)
                    have += len(chunk)
                    if progress:
                        progress(have, total)
        if have != total:
            raise DownloadError(f"Incomplete download ({have} of {total} bytes)")


def _short_err(e) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return str(e.reason)[:80]
    return str(e)[:100] or e.__class__.__name__
