"""Serial port discovery and the Linux problems around it (permissions, busy ports, ModemManager, WSL)."""
from __future__ import annotations

import grp
import os
import pwd
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from serial.tools import list_ports

KNOWN_USB = {
    (0x303A, 0x1001): ("ESP32-S3 native USB (USB-Serial/JTAG)", True),
    (0x303A, 0x0002): ("ESP32-S2/S3 USB-OTG (TinyUSB CDC)", True),
    (0x1A86, 0x55D3): ("WCH CH343 USB-UART", True),
    (0x1A86, 0x55D4): ("WCH CH9102 USB-UART", True),
    (0x1A86, 0x7523): ("WCH CH340 USB-UART", True),
    (0x10C4, 0xEA60): ("Silicon Labs CP210x USB-UART", True),
    (0x0403, 0x6001): ("FTDI FT232 USB-UART", True),
    (0x0403, 0x6010): ("FTDI FT2232 (JTAG+UART)", True),
}

UDEV_RULE_PATH = "/etc/udev/rules.d/99-s3flasher.rules"
UDEV_RULES = """# Installed by S3Flasher: give the logged-in user access to ESP32 USB serial adapters
# and stop ModemManager from probing them (it grabs the port right after plug-in).
SUBSYSTEMS=="usb", ATTRS{idVendor}=="303a", MODE="0666", TAG+="uaccess", ENV{ID_MM_DEVICE_IGNORE}="1"
SUBSYSTEMS=="usb", ATTRS{idVendor}=="1a86", MODE="0666", TAG+="uaccess", ENV{ID_MM_DEVICE_IGNORE}="1"
SUBSYSTEMS=="usb", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", MODE="0666", TAG+="uaccess", ENV{ID_MM_DEVICE_IGNORE}="1"
SUBSYSTEMS=="usb", ATTRS{idVendor}=="0403", MODE="0666", TAG+="uaccess", ENV{ID_MM_DEVICE_IGNORE}="1"
"""


@dataclass
class PortInfo:
    device: str
    description: str
    vid: int | None
    pid: int | None
    serial_number: str | None
    location: str | None
    likely_esp: bool
    adapter: str
    native_usb: bool
    accessible: bool
    owner_group: str | None

    @property
    def usb_id(self) -> str:
        return f"{self.vid:04x}:{self.pid:04x}" if self.vid is not None else "-"

    @property
    def label(self) -> str:
        tag = "" if self.accessible else "  [no permission]"
        return f"{self.device}  -  {self.adapter}{tag}"


def list_serial_ports(include_all: bool = False) -> list[PortInfo]:
    out = []
    for p in list_ports.comports():
        vid, pid = p.vid, p.pid
        known = KNOWN_USB.get((vid, pid)) if vid is not None else None
        if vid is None and not include_all:
            continue  # /dev/ttyS* legacy ports: noise
        adapter = known[0] if known else (p.product or p.description or "USB serial")
        try:
            st = os.stat(p.device)
            group = grp.getgrgid(st.st_gid).gr_name
        except (OSError, KeyError):
            group = None
        out.append(PortInfo(
            device=p.device, description=p.description or "", vid=vid, pid=pid,
            serial_number=p.serial_number, location=p.location,
            likely_esp=bool(known), adapter=adapter, native_usb=(vid == 0x303A),
            accessible=os.access(p.device, os.R_OK | os.W_OK), owner_group=group))
    out.sort(key=lambda x: (not x.likely_esp, x.device))
    return out


def processes_using(device: str) -> list[tuple[int, str]]:
    """Find processes holding the tty open (reads /proc; only sees our own user's processes
    unless run as root, which is the case that matters: a leftover monitor/IDE)."""
    target = os.path.realpath(device)
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) == os.getpid():
            continue
        fd_dir = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    if os.path.realpath(os.path.join(fd_dir, fd)) == target:
                        with open(f"/proc/{pid}/comm") as f:
                            found.append((int(pid), f.read().strip()))
                        break
                except OSError:
                    continue
        except OSError:
            continue
    return found


def modemmanager_running() -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        r = subprocess.run(["systemctl", "is-active", "ModemManager"], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() == "active"
    except Exception:
        return False


def is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def current_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def user_in_group(group: str) -> tuple[bool, bool]:
    """(member in /etc/group, active in this login session)."""
    try:
        g = grp.getgrnam(group)
    except KeyError:
        return False, False
    user = current_user()
    member = user in g.gr_mem or pwd.getpwnam(user).pw_gid == g.gr_gid
    active = g.gr_gid in os.getgroups()
    return member, active


def permission_advice(port: PortInfo) -> str:
    group = port.owner_group or "dialout"
    member, active = user_in_group(group)
    lines = [f"You don't have read/write access to {port.device} (owned by group '{group}')."]
    if member and not active:
        lines.append(f"You ARE in '{group}', but this login session started before that. "
                     "Log out and back in (or reboot) and it will work.")
    else:
        lines.append("Fix it once, either way:")
        lines.append(f"  A) sudo usermod -aG {group} {current_user()}   (then log out and back in)")
        lines.append("  B) Click 'Install udev rule' (works immediately, also stops ModemManager grabbing the port)")
    return "\n".join(lines)


def udev_install_command() -> list[str] | None:
    """Command that installs the udev rule with a graphical password prompt (pkexec), or None."""
    script = (f"cat > {UDEV_RULE_PATH} <<'EOF'\n{UDEV_RULES}EOF\n"
              "udevadm control --reload-rules && udevadm trigger --subsystem-match=tty")
    if shutil.which("pkexec"):
        return ["pkexec", "sh", "-c", script]
    return None


def udev_manual_command() -> str:
    return (f"sudo tee {UDEV_RULE_PATH} >/dev/null <<'EOF'\n{UDEV_RULES}EOF\n"
            "sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=tty")


def wsl_advice() -> str:
    return ("You are running inside WSL. USB devices are not visible here until you attach them from Windows:\n"
            "  1) In Windows PowerShell (admin):  winget install usbipd\n"
            "  2) usbipd list            (find the ESP32's BUSID)\n"
            "  3) usbipd bind --busid <BUSID>\n"
            "  4) usbipd attach --wsl --busid <BUSID>\n"
            "Re-run step 4 after every unplug or board reset into download mode.")


def kill_command(pid: int) -> str:
    return f"kill {shlex.quote(str(pid))}"
