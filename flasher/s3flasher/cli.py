"""s3flasher-cli: the same engine without a GUI (scripting, SSH, headless benches)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import binfo, ports
from .catalog import Catalog
from .config import VERSION, Paths, load_settings
from .device import FlashError, Session, esptool_version
from .flow import flash_entry, read_history


def _bar(stage, cur, total):
    if total:
        pct = cur * 100 // total
        sys.stdout.write(f"\r  {stage:8} [{'#' * (pct // 4):25}] {pct:3d}%")
        sys.stdout.flush()
        if cur >= total:
            sys.stdout.write("\n")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="s3flasher-cli", description="ESP32-S3 firmware flasher (CLI)")
    p.add_argument("--offline", action="store_true", help="don't contact the repo")
    p.add_argument("--version", action="version", version=f"S3Flasher {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list firmware (repo + offline folder)")
    sub.add_parser("ports", help="list serial ports and diagnose problems")
    i = sub.add_parser("info", help="identify the board on a port and what firmware it runs")
    i.add_argument("--port", "-p")
    f = sub.add_parser("flash", help="flash firmware")
    f.add_argument("firmware", help="NAME[@VERSION] from the list, or a path to a .bin")
    f.add_argument("--port", "-p")
    f.add_argument("--board", "-b", help="pick firmware for this board when names clash")
    f.add_argument("--erase-all", action="store_true")
    f.add_argument("--backup", action="store_true")
    f.add_argument("--baud", type=int)
    f.add_argument("--yes", "-y", action="store_true", help="answer yes to warnings")
    f.add_argument("--force", action="store_true", help="ignore board/flash-size mismatches")
    d = sub.add_parser("download", help="download firmware into the offline folder")
    d.add_argument("firmware", nargs="*", help="NAME[@VERSION]; default: latest of everything")
    ins = sub.add_parser("inspect", help="show what is inside a .bin file")
    ins.add_argument("file")
    sub.add_parser("history", help="show recent flashes")
    ir = sub.add_parser("import-repo", help="load the catalogue + firmware from a local clone of the repo (works offline)")
    ir.add_argument("path", help="path to the esp32_s3_dev checkout")
    a = p.parse_args(argv)

    paths = Paths().ensure()
    settings = load_settings(paths)
    cat = Catalog(paths, settings)
    if a.cmd == "import-repo":
        try:
            n = cat.import_repo(Path(a.path))
        except (OSError, ValueError) as ex:
            print(f"ERROR: {ex}")
            return 2
        print(f"Imported catalogue ({len(cat.entries)} firmware) and {n} file(s) into {paths.firmware}")
        return 0
    if a.cmd not in ("ports", "inspect", "history", "info", "import-repo"):
        cat.fetch_manifest(online=not a.offline)
        print(f"[{cat.online_state}] {cat.state_detail}")
        for w in cat.warnings:
            print(f"warning: {w}")

    try:
        if a.cmd == "list":
            for e in cat.entries:
                mark = "*" if e.is_latest else " "
                print(f"{mark} {e.board:6} {e.name:20} {e.version:12} {e.channel:7} {e.status:8} {e.build_date[:10]}  {e.description[:50]}")
            return 0
        if a.cmd == "ports":
            return _ports()
        if a.cmd == "inspect":
            info = binfo.inspect_file(a.file)
            print(f"kind={info.kind} chip={info.chip} flash={info.flash_size}/{info.flash_mode} size={info.size} sha256={info.sha256}")
            if info.app:
                print(f"app: {info.app.project} v{info.app.version} built {info.app.date} {info.app.time} ({info.app.idf})")
            for pt in info.partitions:
                print(f"  {pt.label:12} {pt.kind:10} 0x{pt.offset:06x} {pt.size // 1024} KB")
            for w in info.warnings:
                print(f"note: {w}")
            return 0
        if a.cmd == "history":
            for h in read_history(paths, 30):
                print(f"{h['time']}  {h['result']:6} {h.get('firmware', '?')} v{h.get('version', '?')} on {h.get('port', '?')} {h.get('error', '')}")
            return 0
        if a.cmd == "info":
            port = a.port or _pick_port()
            with Session(port, settings.baud, lambda m: None) as s:
                dev = s.info()
            print(f"{dev.description} | flash {dev.flash_mb} MB | PSRAM {dev.psram_mb or 'none/external'} | MAC {dev.mac} | {'native USB' if dev.usb_jtag else 'USB-UART'}")
            for ap in dev.apps:
                lbl = ap.app.label if ap.app else "(empty)"
                print(f"  {'>' if ap.active else ' '} {ap.partition:10} {ap.kind:8} {lbl}")
            return 0
        if a.cmd == "download":
            targets = [_resolve(cat, x, None) for x in a.firmware] if a.firmware else [e for e in cat.entries if e.is_latest]
            for e in targets:
                print(f"{e.title} ({e.board}):")
                cat.download(e, progress=lambda c, t: _bar("download", c, t))
            return 0
        if a.cmd == "flash":
            if a.baud:
                settings.baud = a.baud
            settings.erase_all = a.erase_all
            settings.backup_before_flash = a.backup
            e = _resolve(cat, a.firmware, a.board)
            port = a.port or _pick_port()

            def confirm(title, lines):
                for ln in lines:
                    print(f"! {ln}")
                if a.yes:
                    return True
                return input("Continue? [y/N] ").strip().lower() == "y"

            r = flash_entry(cat, settings, paths, e, port, lambda m: print(m), _bar, confirm, force=a.force)
            print(r.message)
            return 0
    except FlashError as fe:
        print(f"\nERROR: {fe}")
        if fe.hint:
            print(fe.hint)
        return 2
    except KeyboardInterrupt:
        return 130
    return 1


def _resolve(cat: Catalog, spec: str, board: str | None):
    from pathlib import Path
    if spec.endswith(".bin") and Path(spec).exists():
        dest = cat.add_local_file(Path(spec))
        for e in cat.entries:
            if e.local_path and e.local_path.resolve() == dest.resolve():
                return e
    name, _, ver = spec.partition("@")
    cands = [e for e in cat.entries if e.name == name and (not board or e.board == board)]
    if ver:
        cands = [e for e in cands if e.version == ver]
    if not cands:
        raise FlashError(f"No firmware called '{spec}'.", "Run `s3flasher-cli list`.")
    boards = {e.board for e in cands}
    if len(boards) > 1:
        raise FlashError(f"'{name}' exists for several boards: {', '.join(sorted(boards))}.", "Add --board.")
    latest = [e for e in cands if e.is_latest]
    return latest[0] if (latest and not ver) else cands[-1]


def _pick_port() -> str:
    found = [p for p in ports.list_serial_ports() if p.likely_esp]
    if len(found) == 1:
        print(f"Using {found[0].label}")
        return found[0].device
    if not found:
        msg = "No ESP32 board found on USB."
        if ports.is_wsl():
            msg += "\n" + ports.wsl_advice()
        raise FlashError(msg, "Plug the board in (data cable, not charge-only) or pass --port.")
    raise FlashError("Several boards connected: " + ", ".join(p.device for p in found), "Pass --port.")


def _ports() -> int:
    lst = ports.list_serial_ports(include_all=False)
    if not lst:
        print("No USB serial ports found.")
        if ports.is_wsl():
            print(ports.wsl_advice())
        else:
            print("Check the cable is a data cable; try the other USB-C port on the board.")
    for p in lst:
        flag = "ESP " if p.likely_esp else "    "
        print(f"{flag}{p.device:14} {p.usb_id}  {p.adapter}  sn={p.serial_number or '-'}")
        if not p.accessible:
            print("     " + ports.permission_advice(p).replace("\n", "\n     "))
        users = ports.processes_using(p.device)
        if users:
            print("     in use by: " + ", ".join(f"{n} (pid {pid})" for pid, n in users))
    if ports.modemmanager_running():
        print("note: ModemManager is running; it can grab new serial ports for a few seconds after plug-in. "
              "The udev rule (Fix permissions) tells it to ignore ESP32 adapters.")
    print(f"esptool {esptool_version()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
