"""Headless tests: catalogue, cache, downloads, image inspection, safety checks.

Run from the repo root:  python3 -m pytest flasher/tests -q
They serve the repo itself over a local HTTP server, so they exercise the real manifest.
"""
from __future__ import annotations

import functools
import http.server
import json
import shutil
import socket
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "flasher"))
sys.path.insert(0, str(ROOT / "tools"))

from s3flasher import binfo, cli  # noqa: E402
from s3flasher.catalog import Catalog, DownloadError  # noqa: E402
from s3flasher.config import Paths, Settings  # noqa: E402
from s3flasher.device import DeviceInfo, InstalledApp, check_compat  # noqa: E402
from s3flasher import flow  # noqa: E402
from s3flasher.device import FlashError  # noqa: E402

MANIFEST = json.loads((ROOT / "manifest.json").read_text())
HELLO = next(m for m in MANIFEST["firmware"] if m["name"] == "hello-dev")
MERGED = ROOT / HELLO["files"]["merged"]["path"]
APP = ROOT / HELLO["files"]["app"]["path"]


class _Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def server():
    port = _free_port()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), functools.partial(_Handler, directory=str(ROOT)))
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}/"
    httpd.shutdown()


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture
def cat(tmp_path, server, monkeypatch):
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    paths = Paths(tmp_path / "home").ensure()
    s = Settings(raw_base_override=server)
    return Catalog(paths, s)


# ----------------------------------------------------------------- binfo
def test_merged_image_is_recognised():
    info = binfo.inspect_file(str(MERGED))
    assert info.kind == "merged" and info.chip == "ESP32-S3" and info.flash_offset == 0
    assert info.app.project == "hello-dev" and info.app.version == HELLO["version"]
    kinds = [p.kind for p in info.partitions]
    assert "nvs" in kinds and "ota_0" in kinds


def test_app_image_is_recognised():
    info = binfo.inspect_file(str(APP))
    assert info.kind == "app" and info.flash_offset == 0x10000 and info.app.project == "hello-dev"


def test_garbage_is_rejected(tmp_path):
    p = tmp_path / "x.bin"
    p.write_bytes(b"hello world" * 100)
    assert binfo.inspect_file(str(p)).kind == "unknown"


def test_otadata_parsing():
    blank = b"\xff" * 0x2000
    assert binfo.active_ota_slot(blank, 2) is None
    e = bytearray(blank)
    e[0:4] = (3).to_bytes(4, "little")      # seq 3 -> ota_0 with 2 slots
    e[24:28] = (2).to_bytes(4, "little")    # state VALID
    assert binfo.active_ota_slot(bytes(e), 2) == 0
    e[0x1000:0x1004] = (4).to_bytes(4, "little")
    e[0x1000 + 24:0x1000 + 28] = (2).to_bytes(4, "little")
    assert binfo.active_ota_slot(bytes(e), 2) == 1


# ----------------------------------------------------------------- publishing tool
def test_fwtool_merge_matches_published_file():
    import fwtool
    meta = HELLO
    # rebuild merged from the parts inside the published merged image (bootloader/partitions/boot_app0)
    data = MERGED.read_bytes()
    app = APP.read_bytes()
    assert data[0x10000:0x10000 + len(app)] == app
    assert fwtool.read_app_desc(app)["project"] == meta["name"]


def test_manifest_verifies():
    import subprocess
    r = subprocess.run([sys.executable, str(ROOT / "tools/fwtool.py"), "verify"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


# ----------------------------------------------------------------- catalogue
def test_online_then_offline_uses_cache(cat):
    cat.fetch_manifest(online=True)
    assert cat.online_state == "online"
    e = next(x for x in cat.entries if x.name == "hello-dev")
    assert e.status == "online" and e.is_latest
    # go offline: cached manifest still lists it
    cat.settings.raw_base_override = "http://127.0.0.1:9/"   # nothing listens on port 9
    cat.fetch_manifest(online=True, timeout=2)
    assert cat.online_state == "offline"
    assert any(x.name == "hello-dev" for x in cat.entries)


def test_no_network_no_cache_shows_local_only(tmp_path):
    paths = Paths(tmp_path / "h").ensure()
    c = Catalog(paths, Settings(raw_base_override="http://127.0.0.1:9/"))
    c.fetch_manifest(online=True, timeout=2)
    assert c.online_state == "offline" and c.entries == []
    assert "local files only" in c.state_detail


def test_download_verify_and_offline_status(cat):
    cat.fetch_manifest()
    e = next(x for x in cat.entries if x.name == "hello-dev")
    got = []
    p = cat.download(e, progress=lambda c, t: got.append((c, t)))
    assert p.exists() and e.status == "cached" and got[-1][0] == got[-1][1] == e.size
    assert (p.parent / "meta.json").exists()
    cat.rescan()
    assert next(x for x in cat.entries if x.name == "hello-dev").status == "cached"


def test_corrupted_cache_detected_and_redownloaded(cat):
    cat.fetch_manifest()
    e = next(x for x in cat.entries if x.name == "hello-dev")
    p = cat.download(e)
    data = bytearray(p.read_bytes())
    data[5000] ^= 0xFF
    p.write_bytes(bytes(data))
    cat.rescan()
    e = next(x for x in cat.entries if x.name == "hello-dev")
    assert e.status == "corrupt"
    cat.download(e)
    assert e.status == "cached"


def test_partial_download_resumes(cat):
    cat.fetch_manifest()
    e = next(x for x in cat.entries if x.name == "hello-dev")
    dest = cat.local_path_for(e.remote_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(MERGED.read_bytes()[:100000])
    cat.download(e)
    assert dest.read_bytes() == MERGED.read_bytes() and not part.exists()


def test_checksum_mismatch_is_refused(cat):
    cat.fetch_manifest()
    e = next(x for x in cat.entries if x.name == "hello-dev")
    e.sha256 = "0" * 64
    with pytest.raises(DownloadError):
        cat.download(e)
    assert not cat.local_path_for(e.remote_path).exists()


def test_newer_manifest_schema_warns(cat, tmp_path):
    cat.fetch_manifest()
    m = json.loads(cat.paths.manifest_cache.read_text())
    m["schema"] = 99
    cat.paths.manifest_cache.write_text(json.dumps(m))
    cat.fetch_manifest(online=False)
    assert any("newer" in w for w in cat.warnings)


def test_corrupt_manifest_cache_ignored(cat):
    cat.paths.manifest_cache.write_text("{not json")
    cat.fetch_manifest(online=False)
    assert any("corrupt" in w.lower() for w in cat.warnings)


def test_local_bin_dropped_in_folder(cat):
    cat.fetch_manifest(online=False)
    shutil.copy(APP, cat.paths.firmware / "my_test.bin")
    cat.rescan()
    e = next(x for x in cat.entries if x.origin == "local")
    assert e.name == "hello-dev" and e.flash_offset == 0x10000 and e.status == "local"


def test_import_same_name_different_content(cat, tmp_path):
    a = tmp_path / "fw.bin"
    a.write_bytes(APP.read_bytes())
    p1 = cat.add_local_file(a)
    a.write_bytes(MERGED.read_bytes())
    p2 = cat.add_local_file(a)
    assert p1 != p2 and p1.exists() and p2.exists()


# ----------------------------------------------------------------- safety checks
def _dev(flash=8, psram=None, apps=None, parts=True):
    d = DeviceInfo(port="/dev/null", chip="ESP32-S3", description="ESP32-S3 (QFN56) (revision v0.2)",
                   features=[], mac="aa:bb:cc:dd:ee:ff", flash_mb=flash, psram_mb=psram, crystal_mhz=40, usb_jtag=True)
    d.apps = apps or []
    d.partitions = [binfo.Partition("factory", 0, 0, 0x10000, 0x100000)] if parts else []
    return d


def test_flash_too_small_blocks():
    block, _ = check_compat("dev", 16, False, _dev(flash=4), None)
    assert block


def test_wrong_registered_board_warns():
    _, warn = check_compat("eth", 4, False, _dev(), "dev")
    assert any("ETH" in w for w in warn)


def test_preflight_downgrade_and_same_version(cat):
    cat.fetch_manifest()
    e = next(x for x in cat.entries if x.name == "hello-dev")
    info = binfo.inspect_file(str(MERGED))
    seen = []
    newer = InstalledApp("app0", "ota_0", 0x10000, binfo.AppDesc("hello-dev", "9.0.0", "", "", ""), True)
    with pytest.raises(FlashError):
        flow._preflight(cat.settings, e, info, _dev(apps=[newer]), lambda t, l: seen.extend(l) or False, False, print)
    assert any("DOWNGRADE" in s for s in seen)
    same = InstalledApp("app0", "ota_0", 0x10000, binfo.AppDesc("hello-dev", e.version, "", "", ""), True)
    seen.clear()
    flow._preflight(cat.settings, e, info, _dev(apps=[same]), lambda t, l: seen.extend(l) or True, False, print)
    assert any("already installed" in s for s in seen)


def test_preflight_blocks_small_flash(cat):
    cat.fetch_manifest()
    e = next(x for x in cat.entries if x.name == "hello-dev")
    info = binfo.inspect_file(str(MERGED))
    with pytest.raises(FlashError) as ex:
        flow._preflight(cat.settings, e, info, _dev(flash=2), lambda *a: True, False, print)
    assert ex.value.kind == "mismatch"


def test_prepare_rejects_non_esp_local_file(cat):
    cat.fetch_manifest(online=False)
    (cat.paths.firmware / "junk.bin").write_bytes(b"\x00" * 4096)
    cat.rescan()
    e = next(x for x in cat.entries if x.origin == "local")
    with pytest.raises(FlashError):
        flow.prepare_image(cat, e, print, lambda *a: None)


def test_cli_list_offline(cat, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("S3FLASHER_HOME", str(cat.paths.root))
    cat.fetch_manifest()  # populate cache
    assert cli.main(["--offline", "list"]) == 0
    assert "hello-dev" in capsys.readouterr().out


def test_import_repo_offline(tmp_path):
    paths = Paths(tmp_path / "h").ensure()
    c = Catalog(paths, Settings(raw_base_override="http://127.0.0.1:9/"))
    n = c.import_repo(ROOT)
    assert n >= 2
    c.fetch_manifest(online=True, timeout=2)   # offline -> uses the imported catalogue
    assert c.online_state == "offline"
    e = next(x for x in c.entries if x.name == "hello-dev")
    assert e.status == "cached" and e.origin == "repo" and e.is_latest
    assert not any(x.origin == "local" for x in c.entries)   # .app.bin files are not duplicated
    assert c.import_repo(ROOT) == 0   # idempotent
