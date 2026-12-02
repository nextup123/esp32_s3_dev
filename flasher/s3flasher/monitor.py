"""Serial monitor running in a background thread, with automatic reconnect.

Native-USB ESP32-S3 boards re-enumerate on every reset, so the port vanishes for
a moment; the monitor waits for it to come back instead of giving up.
"""
from __future__ import annotations

import threading
import time

import serial
from PySide6.QtCore import QObject, Signal


class SerialMonitor(QObject):
    data = Signal(str)
    status = Signal(str)
    stopped = Signal()

    def __init__(self):
        super().__init__()
        self._port = None
        self._ser = None
        self._thread = None
        self._stop = threading.Event()
        self.baud = 115200

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def port(self):
        return self._port

    def start(self, port: str, baud: int):
        self.stop()
        self._port, self.baud = port, baud
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self._thread = None
        self._close()

    def _close(self):
        try:
            if self._ser:
                self._ser.close()
        except Exception:
            pass
        self._ser = None

    def write(self, text: str):
        try:
            if self._ser:
                self._ser.write(text.encode())
        except Exception as e:  # noqa: BLE001
            self.status.emit(f"write failed: {e}")

    def reset_board(self):
        """Pulse EN via RTS (USB-UART bridges and USB-Serial/JTAG both honour this)."""
        try:
            if self._ser:
                self._ser.dtr = False
                self._ser.rts = True
                time.sleep(0.12)
                self._ser.rts = False
        except Exception as e:  # noqa: BLE001
            self.status.emit(f"reset failed: {e}")

    def _run(self):
        announced_wait = False
        while not self._stop.is_set():
            if self._ser is None:
                try:
                    s = serial.Serial()
                    s.port, s.baudrate, s.timeout = self._port, self.baud, 0.1
                    s.dtr = False      # don't hold the chip in reset / boot mode when opening
                    s.rts = False
                    s.exclusive = True
                    s.open()
                    self._ser = s
                    self.status.emit(f"Connected to {self._port} @ {self.baud}")
                    announced_wait = False
                except Exception as e:  # noqa: BLE001
                    if not announced_wait:
                        self.status.emit(f"Waiting for {self._port} ({e.__class__.__name__}) ...")
                        announced_wait = True
                    time.sleep(0.5)
                    continue
            try:
                chunk = self._ser.read(4096)
                if chunk:
                    self.data.emit(chunk.decode("utf-8", errors="replace"))
            except Exception:  # noqa: BLE001  (unplugged / reset re-enumeration)
                self._close()
                self.status.emit(f"{self._port} disconnected, waiting for it to come back ...")
                announced_wait = True
        self._close()
        self.stopped.emit()
