"""S3Flasher main window (PySide6)."""
from __future__ import annotations

import html
import os
import signal
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QSettings, Qt, QThread, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QAction, QDesktopServices, QFont, QIcon, QKeySequence, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QSizePolicy, QSplitter, QTabWidget, QTextBrowser, QToolBar,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from . import binfo, ports
from .catalog import Catalog, FirmwareEntry
from .config import APP_NAME, VERSION, Paths, load_settings, save_settings
from .device import DeviceInfo, FlashError, Session, esptool_version
from .flow import flash_entry, read_history
from .monitor import SerialMonitor

ICON_SVG = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect x='12' y='12' width='40' height='40' rx='6' fill='#1f6feb'/>
<g stroke='#1f6feb' stroke-width='4'><path d='M20 4v8M32 4v8M44 4v8M20 52v8M32 52v8M44 52v8M4 20h8M4 32h8M4 44h8M52 20h8M52 32h8M52 44h8'/></g>
<path d='M34 18 L24 34 h8 l-2 12 l10 -16 h-8z' fill='#fff'/></svg>"""

STATUS_BADGE = {"cached": "Offline ready", "online": "Online", "corrupt": "Corrupt - will re-download", "local": "Local file"}
STAGE_NAMES = {"download": "Downloading", "connect": "Connecting", "inspect": "Reading board", "backup": "Backing up flash",
               "erase": "Erasing", "write": "Writing", "reset": "Resetting"}


# ----------------------------------------------------------------------------- worker plumbing
class Worker(QObject):
    log = Signal(str)
    progress = Signal(str, int, int)
    done = Signal(object)
    failed = Signal(object)
    ask = Signal(str, list, object)   # title, lines, reply box

    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.cancel = threading.Event()

    @Slot()
    def run(self):
        try:
            self.done.emit(self.fn(self))
        except BaseException as e:  # noqa: BLE001
            self.failed.emit(e)

    def confirm(self, title: str, lines: list[str]) -> bool:
        box = {"ev": threading.Event(), "ok": False}
        self.ask.emit(title, lines, box)
        box["ev"].wait()
        return box["ok"]


# ----------------------------------------------------------------------------- dialogs
class SettingsDialog(QDialog):
    def __init__(self, parent, settings, paths):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.s = settings
        f = QFormLayout(self)
        self.repo = QLineEdit(settings.repo)
        self.branch = QLineEdit(settings.branch)
        self.auto = QCheckBox("Check the repo for new firmware on start")
        self.auto.setChecked(settings.auto_check_online)
        f.addRow("GitHub repo (owner/name)", self.repo)
        f.addRow("Branch", self.branch)
        f.addRow("", self.auto)
        lbl = QLabel(f"Data folder: <a href='file://{paths.root}'>{paths.root}</a><br>"
                     f"Set S3FLASHER_HOME to move it. esptool {esptool_version()}")
        lbl.setOpenExternalLinks(True)
        f.addRow(lbl)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)

    def apply(self):
        self.s.repo = self.repo.text().strip() or self.s.repo
        self.s.branch = self.branch.text().strip() or "main"
        self.s.auto_check_online = self.auto.isChecked()


class PermissionDialog(QDialog):
    def __init__(self, parent, port: ports.PortInfo):
        super().__init__(parent)
        self.setWindowTitle("Serial port permission")
        v = QVBoxLayout(self)
        t = QLabel(ports.permission_advice(port))
        t.setWordWrap(True)
        v.addWidget(t)
        cmd = QPlainTextEdit(ports.udev_manual_command())
        cmd.setReadOnly(True)
        cmd.setFont(QFont("monospace"))
        cmd.setMinimumHeight(140)
        v.addWidget(QLabel("Or run this in a terminal:"))
        v.addWidget(cmd)
        h = QHBoxLayout()
        self.install = QPushButton("Install udev rule (asks for your password)")
        self.install.setEnabled(ports.udev_install_command() is not None)
        self.install.clicked.connect(self._install)
        copy = QPushButton("Copy commands")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(cmd.toPlainText()))
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        h.addWidget(self.install)
        h.addWidget(copy)
        h.addStretch()
        h.addWidget(close)
        v.addLayout(h)
        self.result_lbl = QLabel("")
        v.addWidget(self.result_lbl)

    def _install(self):
        c = ports.udev_install_command()
        p = QProcess(self)
        p.finished.connect(lambda code, _s: self.result_lbl.setText(
            "Rule installed. Unplug and re-plug the board." if code == 0 else
            "Not installed (cancelled or failed). Use the terminal commands instead."))
        p.start(c[0], c[1:])


# ----------------------------------------------------------------------------- main window
class MainWindow(QMainWindow):
    def __init__(self, paths: Paths, offline: bool = False):
        super().__init__()
        self.paths = paths.ensure()
        self.settings = load_settings(self.paths)
        self.catalog = Catalog(self.paths, self.settings)
        self.offline = offline
        self.device: DeviceInfo | None = None
        self._ports: list[ports.PortInfo] | None = None   # None = never scanned
        self._thread: QThread | None = None
        self._worker: Worker | None = None
        self.monitor = SerialMonitor()
        self.qs = QSettings(APP_NAME, APP_NAME)

        self.setWindowTitle(f"{APP_NAME} {VERSION} - ESP32-S3 firmware flasher")
        self.setAcceptDrops(True)
        self._build_ui()
        self._wire()
        geo = self.qs.value("geometry")
        if geo:
            self.restoreGeometry(geo)
        else:
            self.resize(1180, 760)

        self.port_timer = QTimer(self, interval=1000, timeout=self.poll_ports)
        self.port_timer.start()
        self.poll_ports()
        QTimer.singleShot(50, lambda: self.refresh_catalog(online=self.settings.auto_check_online and not offline))
        if ports.is_wsl():
            self.banner(ports.wsl_advice().split("\n")[0] + " See Help > Board not found.", "warn")

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        tb = QToolBar("Main")
        tb.setMovable(False)
        self.addToolBar(tb)
        self.act_refresh = QAction("Refresh", self, shortcut=QKeySequence("F5"))
        self.act_offline = QAction("Offline mode", self, checkable=True)
        self.act_offline.setChecked(self.offline)
        self.act_folder = QAction("Open firmware folder", self)
        self.act_add = QAction("Add .bin...", self, shortcut=QKeySequence.Open)
        self.act_dl_all = QAction("Download all latest", self)
        self.act_settings = QAction("Settings", self)
        for a in (self.act_refresh, self.act_offline, self.act_dl_all, self.act_add, self.act_folder, self.act_settings):
            tb.addAction(a)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)
        self.net_lbl = QLabel("…")
        self.net_lbl.setStyleSheet("padding:2px 8px;border-radius:8px;")
        tb.addWidget(self.net_lbl)

        help_menu = self.menuBar().addMenu("Help")
        help_menu.addAction("Board not found?", self.help_not_found)
        help_menu.addAction("Board won't enter download mode?", self.help_boot_mode)
        help_menu.addAction("Fix serial port permissions...", self.fix_permissions)
        help_menu.addAction(f"About {APP_NAME}", lambda: QMessageBox.about(
            self, APP_NAME, f"{APP_NAME} {VERSION}\nesptool {esptool_version()}\nCatalogue: {self.settings.repo}"))

        central = QWidget()
        root = QVBoxLayout(central)
        self.banner_lbl = QLabel()
        self.banner_lbl.setWordWrap(True)
        self.banner_lbl.hide()
        root.addWidget(self.banner_lbl)

        split = QSplitter(Qt.Horizontal)
        root.addWidget(split, 1)

        # --- left: catalogue
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        fl = QHBoxLayout()
        self.board_filter = QComboBox()
        self.board_filter.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.search = QLineEdit(placeholderText="Search firmware…")
        self.search.setClearButtonEnabled(True)
        fl.addWidget(QLabel("Board"))
        fl.addWidget(self.board_filter)
        fl.addWidget(self.search, 1)
        lv.addLayout(fl)
        ch = QHBoxLayout()
        self.chan_boxes = {}
        for c in ("stable", "beta", "test", "local"):
            cb = QCheckBox(c)
            cb.setChecked(c == "local" or c in self.settings.show_channels)
            self.chan_boxes[c] = cb
            ch.addWidget(cb)
        self.only_latest = QCheckBox("latest only")
        ch.addWidget(self.only_latest)
        ch.addStretch()
        lv.addLayout(ch)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Firmware", "Version", "Channel", "Built", "Status"])
        self.tree.setRootIsDecorated(True)
        self.tree.setUniformRowHeights(True)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        lv.addWidget(self.tree, 1)
        self.details = QTextBrowser()
        self.details.setOpenExternalLinks(True)
        lv.addWidget(self.details, 1)
        dl = QHBoxLayout()
        self.btn_download = QPushButton("Download for offline")
        self.btn_reveal = QPushButton("Show file")
        dl.addWidget(self.btn_download)
        dl.addWidget(self.btn_reveal)
        dl.addStretch()
        lv.addLayout(dl)
        split.addWidget(left)

        # --- right: device + flash + tabs
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)

        dev_box = QGroupBox("Board")
        g = QGridLayout(dev_box)
        self.port_combo = QComboBox()
        self.port_combo.setMinimumWidth(320)
        self.btn_identify = QPushButton("Identify")
        self.btn_perm = QPushButton("Fix permissions")
        self.btn_perm.hide()
        g.addWidget(QLabel("Port"), 0, 0)
        g.addWidget(self.port_combo, 0, 1)
        g.addWidget(self.btn_identify, 0, 2)
        g.addWidget(self.btn_perm, 0, 3)
        self.dev_lbl = QLabel("Plug in a board and click Identify to see its chip, flash size and installed firmware.")
        self.dev_lbl.setWordWrap(True)
        self.dev_lbl.setTextFormat(Qt.RichText)
        g.addWidget(self.dev_lbl, 1, 0, 1, 4)
        self.board_is = QComboBox()
        self.board_is.setEnabled(False)
        g.addWidget(QLabel("This board is"), 2, 0)
        g.addWidget(self.board_is, 2, 1)
        rv.addWidget(dev_box)

        opt_box = QGroupBox("Flash")
        og = QGridLayout(opt_box)
        self.baud = QComboBox()
        for b in (115200, 230400, 460800, 921600, 1500000):
            self.baud.addItem(str(b), b)
        self.baud.setCurrentText(str(self.settings.baud))
        self.chk_erase = QCheckBox("Erase all first (wipes saved data)")
        self.chk_erase.setChecked(self.settings.erase_all)
        self.chk_backup = QCheckBox("Back up current flash first")
        self.chk_backup.setChecked(self.settings.backup_before_flash)
        self.chk_monitor = QCheckBox("Open serial monitor afterwards")
        self.chk_monitor.setChecked(self.settings.open_monitor_after_flash)
        og.addWidget(QLabel("Baud"), 0, 0)
        og.addWidget(self.baud, 0, 1)
        og.addWidget(self.chk_erase, 1, 0, 1, 2)
        og.addWidget(self.chk_backup, 2, 0, 1, 2)
        og.addWidget(self.chk_monitor, 3, 0, 1, 2)
        self.btn_flash = QPushButton("Flash")
        self.btn_flash.setMinimumHeight(44)
        f = self.btn_flash.font()
        f.setPointSize(f.pointSize() + 3)
        f.setBold(True)
        self.btn_flash.setFont(f)
        self.btn_flash.setStyleSheet("QPushButton{background:#1f6feb;color:white;border-radius:6px;}"
                                     "QPushButton:disabled{background:#8aa8d8;}")
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setEnabled(False)
        self.btn_erase = QPushButton("Erase flash only")
        og.addWidget(self.btn_flash, 0, 2, 3, 1)
        og.addWidget(self.btn_cancel, 3, 2)
        og.addWidget(self.btn_erase, 4, 2)
        og.setColumnStretch(2, 1)
        self.stage_lbl = QLabel("Ready")
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        og.addWidget(self.stage_lbl, 5, 0, 1, 3)
        og.addWidget(self.progress, 6, 0, 1, 3)
        rv.addWidget(opt_box)

        self.tabs = QTabWidget()
        self.log_view = QPlainTextEdit(readOnly=True)
        self.log_view.setFont(QFont("monospace"))
        self.log_view.setMaximumBlockCount(5000)
        self.tabs.addTab(self.log_view, "Log")

        mon = QWidget()
        mv = QVBoxLayout(mon)
        mh = QHBoxLayout()
        self.btn_mon = QPushButton("Open monitor")
        self.mon_baud = QComboBox()
        for b in (9600, 57600, 115200, 230400, 460800, 921600):
            self.mon_baud.addItem(str(b), b)
        self.mon_baud.setCurrentText(str(self.settings.monitor_baud))
        self.btn_mon_reset = QPushButton("Reset board")
        self.chk_ts = QCheckBox("timestamps")
        self.btn_mon_clear = QPushButton("Clear")
        self.btn_mon_save = QPushButton("Save…")
        for w in (self.btn_mon, self.mon_baud, self.btn_mon_reset, self.chk_ts, self.btn_mon_clear, self.btn_mon_save):
            mh.addWidget(w)
        mh.addStretch()
        mv.addLayout(mh)
        self.mon_view = QPlainTextEdit(readOnly=True)
        self.mon_view.setFont(QFont("monospace"))
        self.mon_view.setMaximumBlockCount(20000)
        mv.addWidget(self.mon_view, 1)
        sh = QHBoxLayout()
        self.mon_input = QLineEdit(placeholderText="Send a line (Enter)… e.g. help")
        self.mon_eol = QComboBox()
        self.mon_eol.addItems(["\\r\\n", "\\n", "none"])
        sh.addWidget(self.mon_input, 1)
        sh.addWidget(self.mon_eol)
        mv.addLayout(sh)
        self.tabs.addTab(mon, "Serial monitor")

        self.hist = QTreeWidget()
        self.hist.setHeaderLabels(["When", "Result", "Firmware", "Board", "Port / MAC", "Details"])
        self.hist.setRootIsDecorated(False)
        self.tabs.addTab(self.hist, "History")
        rv.addWidget(self.tabs, 1)
        split.addWidget(right)
        split.setSizes([520, 660])

        self.setCentralWidget(central)
        self.statusBar().showMessage(f"Offline folder: {self.paths.firmware}")
        icon_path = self.paths.cache / "icon.svg"
        if not icon_path.exists():
            icon_path.write_text(ICON_SVG)
        self.setWindowIcon(QIcon(str(icon_path)))

    def _wire(self):
        self.act_refresh.triggered.connect(lambda: self.refresh_catalog(online=not self.act_offline.isChecked()))
        self.act_offline.toggled.connect(lambda on: self.refresh_catalog(online=not on))
        self.act_folder.triggered.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.paths.firmware))))
        self.act_add.triggered.connect(self.add_bin_dialog)
        self.act_dl_all.triggered.connect(self.download_all_latest)
        self.act_settings.triggered.connect(self.open_settings)
        self.board_filter.currentIndexChanged.connect(self.populate_tree)
        self.search.textChanged.connect(self.populate_tree)
        self.only_latest.toggled.connect(self.populate_tree)
        for cb in self.chan_boxes.values():
            cb.toggled.connect(self.populate_tree)
        self.tree.currentItemChanged.connect(self.on_select)
        self.tree.itemDoubleClicked.connect(lambda *_: self.start_flash())
        self.btn_download.clicked.connect(self.download_selected)
        self.btn_reveal.clicked.connect(self.reveal_selected)
        self.btn_identify.clicked.connect(self.identify)
        self.btn_perm.clicked.connect(self.fix_permissions)
        self.port_combo.currentIndexChanged.connect(self.on_port_changed)
        self.board_is.currentIndexChanged.connect(self.on_board_is_changed)
        self.btn_flash.clicked.connect(self.start_flash)
        self.btn_cancel.clicked.connect(self.cancel_job)
        self.btn_erase.clicked.connect(self.erase_only)
        self.btn_mon.clicked.connect(self.toggle_monitor)
        self.btn_mon_reset.clicked.connect(self.monitor.reset_board)
        self.btn_mon_clear.clicked.connect(self.mon_view.clear)
        self.btn_mon_save.clicked.connect(self.save_monitor)
        self.mon_input.returnPressed.connect(self.send_monitor)
        self.monitor.data.connect(self.on_monitor_data)
        self.monitor.status.connect(lambda s: self.mon_append(f"\n-- {s} --\n"))
        self.tabs.currentChanged.connect(lambda i: self.load_history() if self.tabs.widget(i) is self.hist else None)

    # ------------------------------------------------------------------ helpers
    def log(self, msg: str):
        self.log_view.appendPlainText(f"{time.strftime('%H:%M:%S')}  {msg}")

    def banner(self, text: str, level: str = "info"):
        if not text:
            self.banner_lbl.hide()
            return
        colors = {"info": ("#ddf4ff", "#0969da"), "warn": ("#fff8c5", "#9a6700"), "error": ("#ffebe9", "#cf222e"),
                  "ok": ("#dafbe1", "#1a7f37")}
        bg, fg = colors.get(level, colors["info"])
        self.banner_lbl.setStyleSheet(f"background:{bg};color:{fg};padding:8px;border-radius:6px;")
        self.banner_lbl.setText(text)
        self.banner_lbl.show()

    def current_entry(self) -> FirmwareEntry | None:
        it = self.tree.currentItem()
        return it.data(0, Qt.UserRole) if it else None

    def current_port(self) -> ports.PortInfo | None:
        i = self.port_combo.currentIndex()
        dev = self.port_combo.itemData(i)
        return next((p for p in (self._ports or []) if p.device == dev), None)

    def busy(self) -> bool:
        return self._thread is not None

    def save_settings(self):
        self.settings.baud = int(self.baud.currentData())
        self.settings.erase_all = self.chk_erase.isChecked()
        self.settings.backup_before_flash = self.chk_backup.isChecked()
        self.settings.open_monitor_after_flash = self.chk_monitor.isChecked()
        self.settings.monitor_baud = int(self.mon_baud.currentData())
        self.settings.show_channels = [c for c, cb in self.chan_boxes.items() if cb.isChecked() and c != "local"]
        save_settings(self.paths, self.settings)

    # ------------------------------------------------------------------ catalogue
    def refresh_catalog(self, online: bool = True):
        if self.busy():
            return
        self.net_lbl.setText("Checking repo…" if online else "Offline")

        def job(w):
            self.catalog.fetch_manifest(online=online)
            return None

        self.run_job(job, self._catalog_loaded, quiet=True)

    def _catalog_loaded(self, _):
        c = self.catalog
        if c.online_state == "online":
            self.net_lbl.setText("● Online")
            self.net_lbl.setStyleSheet("padding:2px 8px;border-radius:8px;background:#dafbe1;color:#1a7f37;")
        else:
            age = ""
            if c.manifest_age is not None:
                mins = int(c.manifest_age // 60)
                age = f" (catalogue {mins // 1440}d old)" if mins >= 1440 else f" (catalogue {mins // 60}h old)" if mins >= 60 else f" (catalogue {mins}m old)"
            self.net_lbl.setText("● Offline" + age)
            self.net_lbl.setStyleSheet("padding:2px 8px;border-radius:8px;background:#fff8c5;color:#9a6700;")
        self.net_lbl.setToolTip(c.state_detail)
        self.log(c.state_detail)
        for w in c.warnings:
            self.log("Warning: " + w)
        if c.warnings:
            self.banner(" ".join(c.warnings), "warn")
        cur = self.board_filter.currentData()
        self.board_filter.blockSignals(True)
        self.board_filter.clear()
        self.board_filter.addItem("All boards", None)
        for b in sorted(set(c.boards) | set(c.boards_for_filter())):
            name = c.boards.get(b, {}).get("name", b.upper())
            self.board_filter.addItem(name, b)
        idx = self.board_filter.findData(cur)
        self.board_filter.setCurrentIndex(max(idx, 0))
        self.board_filter.blockSignals(False)
        self.board_is.blockSignals(True)
        self.board_is.clear()
        self.board_is.addItem("(not set)", None)
        for b, meta in sorted(c.boards.items()):
            self.board_is.addItem(f"{meta.get('name', b.upper())} - {meta.get('full_name', '')}", b)
        self.board_is.blockSignals(False)
        self.populate_tree()
        self.update_device_label()

    def populate_tree(self):
        prev = self.current_entry()
        prev_key = prev.key if prev else None
        board = self.board_filter.currentData()
        q = self.search.text().strip().lower()
        chans = {c for c, cb in self.chan_boxes.items() if cb.isChecked()}
        self.tree.clear()
        groups: dict[str, QTreeWidgetItem] = {}
        select = None
        n = 0
        for e in reversed(self.catalog.entries):   # newest first inside each group
            if board and e.board != board:
                continue
            if e.channel not in chans:
                continue
            if self.only_latest.isChecked() and e.origin == "repo" and not e.is_latest:
                continue
            if q and q not in f"{e.name} {e.description} {e.version} {e.board}".lower():
                continue
            g = groups.get(e.board)
            if g is None:
                meta = self.catalog.boards.get(e.board, {})
                g = QTreeWidgetItem([f"{meta.get('name', e.board.upper())}  ·  {meta.get('full_name', 'local / unknown board')}"])
                g.setFlags(Qt.ItemIsEnabled)
                f = g.font(0)
                f.setBold(True)
                g.setFont(0, f)
                self.tree.addTopLevelItem(g)
                groups[e.board] = g
            it = QTreeWidgetItem([("★ " if e.is_latest else "") + e.name, e.version, e.channel, e.build_date[:10],
                                  STATUS_BADGE.get(e.status, e.status)])
            it.setData(0, Qt.UserRole, e)
            it.setToolTip(0, e.description)
            if e.status == "corrupt":
                it.setForeground(4, Qt.red)
            elif e.status in ("cached", "local"):
                it.setForeground(4, Qt.darkGreen)
            g.addChild(it)
            n += 1
            if e.key == prev_key:
                select = it
        self.tree.expandAll()
        for i in range(5):
            if i:
                self.tree.resizeColumnToContents(i)
        if select is None and groups:
            first = next(iter(groups.values()))
            select = first.child(0) if first.childCount() else None
        if select:
            self.tree.setCurrentItem(select)
        else:
            self.on_select(None, None)
        if n == 0:
            self.details.setHtml("<p><b>No firmware to show.</b></p><p>Check the filters, connect to the internet and press "
                                 "Refresh, or drop a <code>.bin</code> file onto this window.</p>")

    def on_select(self, cur, _prev):
        e = self.current_entry()
        self.btn_download.setEnabled(bool(e and e.origin == "repo" and e.status != "cached"))
        self.btn_reveal.setEnabled(bool(e and e.local_path))
        self.update_flash_button()
        if not e:
            return
        esc = html.escape
        rows = [("Board", self.catalog.boards.get(e.board, {}).get("full_name", e.board)),
                ("Version", e.version + ("  (latest)" if e.is_latest else "")), ("Channel", e.channel),
                ("Built", e.build_date.replace("T", " ").replace("Z", " UTC")), ("Size", f"{e.size / 1024:.0f} KB"),
                ("SHA-256", f"<code>{e.sha256[:16]}…</code>" if e.sha256 else "-"),
                ("Writes at", f"0x{e.flash_offset:x}"), ("Needs", f"{e.min_flash_mb or '?'} MB flash" + (", PSRAM" if e.psram_required else "")),
                ("Status", STATUS_BADGE.get(e.status, e.status))]
        if e.source_commit:
            url = f"https://github.com/{self.settings.repo}/tree/{e.source_commit.replace('-dirty', '')}/{e.meta.get('source', {}).get('path', '')}"
            rows.append(("Source", f"<a href='{url}'>{esc(e.source_commit)}</a>"))
        if e.local_path:
            rows.append(("File", esc(str(e.local_path))))
        bi = e.meta.get("binfo") if isinstance(e.meta, dict) else None
        warn = ""
        if bi is not None and bi.warnings:
            warn = "<p style='color:#9a6700'>" + "<br>".join(esc(w) for w in bi.warnings) + "</p>"
        table = "".join(f"<tr><td style='color:gray;padding-right:12px'>{k}</td><td>{v if k in ('SHA-256', 'Source') else esc(str(v))}</td></tr>" for k, v in rows)
        ch = f"<p><b>Changes</b><br>{esc(e.changelog)}</p>" if e.changelog else ""
        self.details.setHtml(f"<h3 style='margin:0'>{esc(e.name)} <span style='color:gray'>v{esc(e.version)}</span></h3>"
                             f"<p>{esc(e.description)}</p>{warn}<table>{table}</table>{ch}")

    def download_selected(self):
        e = self.current_entry()
        if not e or e.origin != "repo":
            return

        def job(w):
            return self.catalog.download(e, progress=lambda c, t: w.progress.emit("download", c, t),
                                         cancelled=w.cancel.is_set)

        self.run_job(job, lambda p: (self.log(f"Saved {p}"), self.populate_tree()), cancellable=True)

    def download_all_latest(self):
        todo = [e for e in self.catalog.entries if e.is_latest and e.status != "cached"]
        if not todo:
            self.log("All latest firmware is already available offline.")
            return

        def job(w):
            for e in todo:
                if w.cancel.is_set():
                    break
                w.log.emit(f"Downloading {e.board}/{e.title} …")
                self.catalog.download(e, progress=lambda c, t: w.progress.emit("download", c, t), cancelled=w.cancel.is_set)
            return len(todo)

        self.run_job(job, lambda n: (self.log(f"Downloaded {n} firmware for offline use."), self.populate_tree()), cancellable=True)

    def reveal_selected(self):
        e = self.current_entry()
        if e and e.local_path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(e.local_path.parent)))

    def add_bin_dialog(self):
        fn, _ = QFileDialog.getOpenFileName(self, "Add firmware", str(Path.home()), "Firmware (*.bin);;All files (*)")
        if fn:
            self.import_bin(Path(fn))

    def import_bin(self, p: Path):
        try:
            info = binfo.inspect_file(str(p))
        except OSError as e:
            QMessageBox.warning(self, "Can't read file", str(e))
            return
        if info.kind == "unknown":
            QMessageBox.warning(self, "Not firmware", f"{p.name} doesn't look like an ESP32 image.\n\n" + "\n".join(info.warnings))
            return
        if info.chip and info.chip != "ESP32-S3":
            QMessageBox.warning(self, "Wrong chip", f"{p.name} is built for {info.chip}. This flasher is for ESP32-S3 boards.")
            return
        dest = self.catalog.add_local_file(p)
        self.log(f"Added {p.name} to the offline folder ({info.kind} image{', ' + info.app.label if info.app else ''}).")
        self.chan_boxes["local"].setChecked(True)
        self.populate_tree()
        for i in range(self.tree.topLevelItemCount()):
            g = self.tree.topLevelItem(i)
            for j in range(g.childCount()):
                e = g.child(j).data(0, Qt.UserRole)
                if e.local_path and e.local_path.resolve() == dest.resolve():
                    self.tree.setCurrentItem(g.child(j))

    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls() and any(u.toLocalFile().endswith(".bin") for u in ev.mimeData().urls()):
            ev.acceptProposedAction()

    def dropEvent(self, ev):
        for u in ev.mimeData().urls():
            if u.toLocalFile().endswith(".bin"):
                self.import_bin(Path(u.toLocalFile()))

    def open_settings(self):
        d = SettingsDialog(self, self.settings, self.paths)
        if d.exec():
            old = (self.settings.repo, self.settings.branch)
            d.apply()
            self.save_settings()
            if old != (self.settings.repo, self.settings.branch):
                self.refresh_catalog(online=not self.act_offline.isChecked())

    # ------------------------------------------------------------------ ports
    def poll_ports(self):
        if self.busy() and self._worker and getattr(self._worker, "uses_port", False):
            return   # don't disturb the combo while esptool owns the port
        try:
            new = ports.list_serial_ports()
        except Exception as e:  # noqa: BLE001
            self.statusBar().showMessage(f"Port scan failed: {e}")
            return
        first = self._ports is None
        if not first and [(p.device, p.accessible) for p in new] == [(p.device, p.accessible) for p in self._ports]:
            return
        old_devs = {p.device for p in (self._ports or [])}
        added = [] if first else [p for p in new if p.device not in old_devs and p.likely_esp]
        self._ports = new
        cur = self.port_combo.currentData()
        self.port_combo.blockSignals(True)
        self.port_combo.clear()
        if not new:
            self.port_combo.addItem("No board connected", None)
        for p in new:
            self.port_combo.addItem(p.label, p.device)
            self.port_combo.setItemData(self.port_combo.count() - 1,
                                        f"{p.usb_id}  {p.description}  serial {p.serial_number or '-'}", Qt.ToolTipRole)
        target = added[0].device if added else cur
        idx = self.port_combo.findData(target)
        self.port_combo.setCurrentIndex(max(idx, 0))
        self.port_combo.blockSignals(False)
        for p in added:
            self.log(f"Board plugged in: {p.device} ({p.adapter})")
            self.statusBar().showMessage(f"Board plugged in on {p.device}", 5000)
        if cur and cur not in {p.device for p in new}:
            self.log(f"{cur} disappeared (unplugged or resetting).")
            if not self.monitor.running:
                self.device = None
        self.on_port_changed()

    def on_port_changed(self, *_):
        p = self.current_port()
        self.btn_perm.setVisible(bool(p and not p.accessible))
        if p and self.device and self.device.port != p.device:
            self.device = None
        self.update_device_label()
        self.update_flash_button()

    def update_flash_button(self):
        e = self.current_entry()
        p = self.current_port()
        ok = bool(e and p) and not self.busy()
        self.btn_flash.setEnabled(ok)
        self.btn_identify.setEnabled(bool(p) and not self.busy())
        self.btn_erase.setEnabled(bool(p) and not self.busy())
        if e and p:
            self.btn_flash.setText(f"Flash {e.name} v{e.version}")
        elif not p:
            self.btn_flash.setText("Flash (no board)")
        else:
            self.btn_flash.setText("Flash (pick firmware)")

    def identify(self):
        p = self.current_port()
        if not p:
            return
        if not p.accessible:
            self.fix_permissions()
            return
        reopen = self._release_port_for(p.device)
        baud = int(self.baud.currentData())

        def job(w):
            with Session(p.device, baud, w.log.emit, w.progress.emit) as s:
                return s.info()

        self.run_job(job, lambda d: self._identified(d, reopen), uses_port=True, on_fail_extra=lambda: self._reopen(reopen))

    def _identified(self, dev: DeviceInfo, reopen):
        self.device = dev
        self.update_device_label()
        self._reopen(reopen)

    def update_device_label(self):
        d = self.device
        self.board_is.setEnabled(bool(d))
        if not d:
            p = self.current_port()
            if p and not p.accessible:
                self.dev_lbl.setText(f"<span style='color:#cf222e'>No permission to use {p.device}.</span> Click <b>Fix permissions</b>.")
            elif p:
                self.dev_lbl.setText(f"{html.escape(p.adapter)} on {p.device}. Click <b>Identify</b> to read the board.")
            else:
                hint = " (WSL: attach the USB device with usbipd)" if ports.is_wsl() else ""
                self.dev_lbl.setText("No board detected. Plug it in with a data USB cable." + hint)
            return
        run = d.running_app
        if run and run.app:
            inst = f"<b>{html.escape(run.app.label)}</b> <span style='color:gray'>({run.partition}, built {html.escape(run.app.date)})</span>"
            newer = self.catalog.newer_than(self.settings.known_devices.get(d.mac, {}).get("board", "unknown"),
                                            run.app.project, run.app.version)
            if newer:
                inst += f" &nbsp;<span style='background:#dafbe1;color:#1a7f37;padding:1px 6px'>update: v{html.escape(newer.version)}</span>"
        elif d.partitions:
            inst = "unrecognised firmware"
        else:
            inst = "<i>flash is empty</i>"
        known = self.settings.known_devices.get(d.mac, {})
        nick = f" “{html.escape(known['nickname'])}”" if known.get("nickname") else ""
        psram = f"{d.psram_mb} MB" if d.psram_mb else "none in package"
        self.dev_lbl.setText(
            f"<b>{html.escape(d.description)}</b>{nick}<br>"
            f"Flash {d.flash_mb or '?'} MB · PSRAM {psram} · MAC {d.mac} · {'native USB' if d.usb_jtag else 'USB-UART'}<br>"
            f"Installed: {inst}")
        self.board_is.blockSignals(True)
        idx = self.board_is.findData(known.get("board"))
        self.board_is.setCurrentIndex(max(idx, 0))
        self.board_is.blockSignals(False)

    def on_board_is_changed(self, *_):
        if not self.device:
            return
        b = self.board_is.currentData()
        if b:
            self.settings.known_devices[self.device.mac] = {**self.settings.known_devices.get(self.device.mac, {}), "board": b, "auto": False}
        else:
            self.settings.known_devices.pop(self.device.mac, None)
        self.save_settings()
        self.log(f"Board {self.device.mac} registered as {b or 'unset'}.")
        if b:
            i = self.board_filter.findData(b)
            if i >= 0:
                self.board_filter.setCurrentIndex(i)
        self.update_device_label()

    def fix_permissions(self):
        p = self.current_port() or next((x for x in (self._ports or []) if not x.accessible), None)
        if not p:
            QMessageBox.information(self, "Permissions", "No serial port is connected right now. Plug the board in first.")
            return
        PermissionDialog(self, p).exec()

    # ------------------------------------------------------------------ flashing
    def start_flash(self):
        e = self.current_entry()
        p = self.current_port()
        if not e or not p or self.busy():
            return
        if not p.accessible:
            self.fix_permissions()
            return
        users = [u for u in ports.processes_using(p.device)]
        if users and not self._handle_busy(p.device, users):
            return
        self.save_settings()
        reopen = self._release_port_for(p.device)
        if reopen:
            time.sleep(0.2)
        settings = self.settings

        def job(w):
            return flash_entry(self.catalog, settings, self.paths, e, p.device, w.log.emit, w.progress.emit, w.confirm)

        def ok(r):
            self.banner(f"✔ {r.message}" + (f". Backup saved to {r.backup}" if r.backup else ""), "ok")
            self.device = r.device
            self.populate_tree()
            self.update_device_label()
            if self.chk_monitor.isChecked() or reopen:
                self.tabs.setCurrentIndex(1)
                self.mon_view.appendPlainText(f"\n===== flashed {e.title} at {time.strftime('%H:%M:%S')} =====")
                QTimer.singleShot(300, lambda: self.monitor.start(p.device, int(self.mon_baud.currentData())))
                self.btn_mon.setText("Close monitor")
            QApplication.beep()

        self.banner("")
        self.run_job(job, ok, uses_port=True, on_fail_extra=lambda: self._reopen(reopen))

    def erase_only(self):
        p = self.current_port()
        if not p or self.busy():
            return
        if QMessageBox.question(self, "Erase flash", f"Erase the ENTIRE flash of the board on {p.device}?\n"
                                "Firmware and all saved data will be gone.") != QMessageBox.Yes:
            return
        reopen = self._release_port_for(p.device)

        def job(w):
            with Session(p.device, int(self.baud.currentData()), w.log.emit, w.progress.emit) as s:
                s.erase()
                s.reset()
            return None

        self.run_job(job, lambda _: (self.log("Flash erased."), setattr(self, "device", None), self.update_device_label()),
                     uses_port=True, on_fail_extra=lambda: self._reopen(reopen))

    def _handle_busy(self, dev, users) -> bool:
        names = ", ".join(f"{n} (pid {pid})" for pid, n in users)
        mb = QMessageBox(self)
        mb.setWindowTitle("Port in use")
        mb.setText(f"{dev} is open in: {names}.\nFlashing will fail while it is in use.")
        close_btn = mb.addButton("Close them", QMessageBox.AcceptRole)
        mb.addButton("Try anyway", QMessageBox.DestructiveRole)
        cancel = mb.addButton(QMessageBox.Cancel)
        mb.exec()
        if mb.clickedButton() is cancel:
            return False
        if mb.clickedButton() is close_btn:
            for pid, n in users:
                try:
                    os.kill(pid, signal.SIGTERM)
                    self.log(f"Asked {n} (pid {pid}) to quit.")
                except OSError as e:
                    self.log(f"Could not stop {n}: {e}")
            time.sleep(0.5)
        return True

    def _release_port_for(self, device: str) -> bool:
        if self.monitor.running and self.monitor.port == device:
            self.monitor.stop()
            self.mon_append("\n-- monitor paused for flashing --\n")
            return True
        return False

    def _reopen(self, reopen: bool):
        p = self.current_port()
        if reopen and p:
            self.monitor.start(p.device, int(self.mon_baud.currentData()))

    # ------------------------------------------------------------------ job runner
    def run_job(self, fn, on_done, cancellable=False, uses_port=False, quiet=False, on_fail_extra=None):
        if self.busy():
            return
        self._thread = QThread(self)
        w = Worker(fn)
        w.uses_port = uses_port
        self._worker = w
        w.moveToThread(self._thread)
        self._thread.started.connect(w.run)
        w.log.connect(self.log)
        w.progress.connect(self.on_progress)
        w.ask.connect(self.on_ask)
        self._job_cb = (on_done, on_fail_extra)
        self._job_quiet = quiet
        # bound methods of this QObject => queued to the GUI thread (lambdas would run in the worker thread)
        w.done.connect(self._job_done)
        w.failed.connect(self._job_failed)
        self.btn_cancel.setEnabled(cancellable)
        if not quiet:
            self.stage_lbl.setText("Working…")
            self.progress.setRange(0, 0)
        self.update_flash_button()
        self._thread.start()

    @Slot(object)
    def _job_done(self, result):
        self._finish(result, self._job_cb[0], None)

    @Slot(object)
    def _job_failed(self, err):
        self._finish(None, None, err, self._job_cb[1])

    def _finish(self, result, on_done, err, on_fail_extra=None):
        th = self._thread
        self._thread = None
        self._worker = None
        if th:
            th.quit()
            th.wait(3000)
        self.btn_cancel.setEnabled(False)
        self.progress.setRange(0, 100)
        if err is None:
            if not self._job_quiet:
                self.progress.setValue(100)
                self.stage_lbl.setText("Done")
            if on_done:
                on_done(result)
        else:
            self.progress.setValue(0)
            if on_fail_extra:
                on_fail_extra()
            self.show_error(err)
        self.update_flash_button()

    def show_error(self, err):
        if isinstance(err, FlashError):
            if err.kind == "cancelled":
                self.stage_lbl.setText("Cancelled")
                self.log("Cancelled.")
                return
            self.stage_lbl.setText("Failed")
            self.log(f"ERROR: {err}")
            if err.hint:
                self.log(err.hint)
            self.banner(f"✖ {err}" + (f"<br><small>{html.escape(err.hint)}</small>".replace("\n", "<br>") if err.hint else ""), "error")
            if err.kind == "permission":
                self.fix_permissions()
            elif err.kind == "busy":
                p = self.current_port()
                if p:
                    users = ports.processes_using(p.device)
                    if users:
                        self._handle_busy(p.device, users)
            elif err.kind == "connect":
                self.help_boot_mode()
        else:
            self.stage_lbl.setText("Failed")
            self.log(f"ERROR: {err.__class__.__name__}: {err}")
            self.banner(f"✖ {html.escape(str(err))}", "error")

    def on_progress(self, stage, cur, total):
        self.stage_lbl.setText(STAGE_NAMES.get(stage, stage) + (f"  {cur * 100 // total}%" if total else ""))
        if total:
            if self.progress.maximum() == 0:
                self.progress.setRange(0, 100)
            self.progress.setValue(cur * 100 // total)

    def on_ask(self, title, lines, box):
        r = QMessageBox.question(self, title, "\n\n".join(lines) + "\n\nContinue?")
        box["ok"] = r == QMessageBox.Yes
        box["ev"].set()

    def cancel_job(self):
        if self._worker:
            self._worker.cancel.set()
            self.stage_lbl.setText("Cancelling…")

    # ------------------------------------------------------------------ monitor
    def toggle_monitor(self):
        if self.monitor.running:
            self.monitor.stop()
            self.btn_mon.setText("Open monitor")
            self.mon_append("\n-- closed --\n")
            return
        p = self.current_port()
        if not p:
            return
        if not p.accessible:
            self.fix_permissions()
            return
        self.monitor.start(p.device, int(self.mon_baud.currentData()))
        self.btn_mon.setText("Close monitor")

    def mon_append(self, text: str):
        cur = self.mon_view.textCursor()
        cur.movePosition(QTextCursor.End)
        cur.insertText(text)
        self.mon_view.setTextCursor(cur)
        self.mon_view.ensureCursorVisible()

    def on_monitor_data(self, text: str):
        if self.chk_ts.isChecked():
            ts = time.strftime("%H:%M:%S ")
            text = text.replace("\n", "\n" + ts)
        self.mon_append(text.replace("\r\n", "\n").replace("\r", ""))

    def send_monitor(self):
        eol = {"\\r\\n": "\r\n", "\\n": "\n", "none": ""}[self.mon_eol.currentText()]
        t = self.mon_input.text()
        if not self.monitor.running:
            self.toggle_monitor()
        self.monitor.write(t + eol)
        self.mon_input.clear()

    def save_monitor(self):
        fn, _ = QFileDialog.getSaveFileName(self, "Save monitor log", str(self.paths.logs / f"monitor_{time.strftime('%Y%m%d-%H%M%S')}.txt"))
        if fn:
            Path(fn).write_text(self.mon_view.toPlainText())

    # ------------------------------------------------------------------ history / help
    def load_history(self):
        self.hist.clear()
        for h in read_history(self.paths):
            it = QTreeWidgetItem([h.get("time", ""), h.get("result", ""), f"{h.get('firmware', '?')} v{h.get('version', '?')}",
                                  h.get("board", ""), f"{h.get('port', '')} {h.get('mac', '')}",
                                  h.get("error", f"{h.get('seconds', '')} s")])
            if h.get("result") != "ok":
                it.setForeground(1, Qt.red)
            self.hist.addTopLevelItem(it)
        for i in range(6):
            self.hist.resizeColumnToContents(i)

    def help_not_found(self):
        txt = ("If no port shows up:\n\n"
               "• Use a DATA USB cable (many USB-C cables are charge-only).\n"
               "• The DEV board has two USB-C ports. Either works; the 'USB' (native) one appears as /dev/ttyACM*, "
               "the 'UART'/'COM' one as /dev/ttyUSB* or /dev/ttyACM*.\n"
               "• Run `dmesg -w` and re-plug to see if Linux detects anything.\n"
               "• If the running firmware crashed the native USB, put the board in download mode (Help > download mode).")
        if ports.is_wsl():
            txt += "\n\n" + ports.wsl_advice()
        QMessageBox.information(self, "Board not found", txt)

    def help_boot_mode(self):
        QMessageBox.information(self, "Download mode",
                                "To force the ESP32-S3 into download mode:\n\n"
                                "1. Hold the BOOT (IO0) button\n2. Tap RESET (RST / EN)\n3. Release BOOT\n4. Click Flash again\n\n"
                                "On native USB the port may change name after this; S3Flasher picks it up automatically.\n"
                                "After flashing in this mode, tap RESET once to start the new firmware.")

    def closeEvent(self, ev):
        if self.busy() and self._worker and getattr(self._worker, "uses_port", False):
            if QMessageBox.question(self, "Flashing in progress",
                                    "A board is being written. Closing now can leave it without working firmware "
                                    "(it can always be recovered via download mode). Quit anyway?") != QMessageBox.Yes:
                ev.ignore()
                return
        self.monitor.stop()
        self.save_settings()
        self.qs.setValue("geometry", self.saveGeometry())
        super().closeEvent(ev)


def install_desktop_entry(paths: Paths) -> Path:
    paths.ensure()
    icon = paths.cache / "icon.svg"
    icon.write_text(ICON_SVG)
    apps = Path.home() / ".local/share/applications"
    apps.mkdir(parents=True, exist_ok=True)
    exe = sys.argv[0] if os.path.isabs(sys.argv[0]) else (os.path.abspath(sys.argv[0]))
    f = apps / "s3flasher.desktop"
    f.write_text(f"[Desktop Entry]\nType=Application\nName={APP_NAME}\nComment=ESP32-S3 firmware flasher\n"
                 f"Exec={exe}\nIcon={icon}\nTerminal=false\nCategories=Development;Electronics;\n")
    return f


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="s3flasher")
    ap.add_argument("--offline", action="store_true", help="start without contacting the repo")
    ap.add_argument("--install-desktop", action="store_true", help="add S3Flasher to the application menu")
    ap.add_argument("--screenshot", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    paths = Paths()
    if a.install_desktop:
        print(f"Installed {install_desktop_entry(paths)}")
        return 0
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    w = MainWindow(paths, offline=a.offline)
    w.show()
    if a.screenshot:
        def snap():
            w.grab().save(a.screenshot)
            app.quit()
        QTimer.singleShot(2500, snap)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
