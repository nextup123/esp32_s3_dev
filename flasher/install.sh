#!/usr/bin/env bash
# Install S3Flasher for the current user (no sudo needed, except the optional udev rule).
#   ./flasher/install.sh            install / update
#   ./flasher/install.sh --udev     also install the udev rule (serial permissions + ModemManager ignore)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
VENV="${S3FLASHER_VENV:-$HOME/.local/share/s3flasher/venv}"
BIN="$HOME/.local/bin"

command -v python3 >/dev/null || { echo "python3 is required (sudo apt install python3 python3-venv)"; exit 1; }
if ! python3 -c "import venv, ensurepip" 2>/dev/null; then
  echo "python3-venv is missing. Install it with:  sudo apt install python3-venv"; exit 1
fi

echo "==> Creating virtualenv in $VENV"
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
echo "==> Installing S3Flasher + PySide6 + esptool (first time takes a minute)"
"$VENV/bin/pip" install -q --upgrade "$HERE"

mkdir -p "$BIN"
ln -sf "$VENV/bin/s3flasher" "$BIN/s3flasher"
ln -sf "$VENV/bin/s3flasher-cli" "$BIN/s3flasher-cli"
"$VENV/bin/s3flasher" --install-desktop

# Seed the offline catalogue from this checkout, so firmware shows up even with no network
# (or before it is pushed to GitHub). Run again after `git pull` to pick up new builds.
if [[ -f "$HERE/../manifest.json" ]]; then
  echo "==> Importing firmware from this checkout into ~/S3Flasher/firmware"
  "$VENV/bin/s3flasher-cli" import-repo "$HERE/.."
fi

# Qt needs a few system libraries that minimal installs lack
if ! "$VENV/bin/python" -c "from PySide6.QtGui import QGuiApplication" 2>/dev/null; then
  echo "!! Qt libraries missing. Run:  sudo apt install libegl1 libgl1 libxkbcommon-x11-0 libxcb-cursor0"
fi

if [[ "${1:-}" == "--udev" ]]; then
  "$VENV/bin/python" - <<'EOF'
from s3flasher import ports
print(ports.udev_manual_command())
EOF
  "$VENV/bin/python" -c "from s3flasher import ports; import subprocess; subprocess.run(['sudo','sh','-c', \"cat > \" + ports.UDEV_RULE_PATH + \" <<'EOF'\n\" + ports.UDEV_RULES + \"EOF\nudevadm control --reload-rules && udevadm trigger --subsystem-match=tty\"], check=True)"
  echo "==> udev rule installed; re-plug the board"
fi

case ":$PATH:" in *":$BIN:"*) ;; *) echo "Note: add $BIN to your PATH to run 's3flasher' from a terminal";; esac
echo "==> Done. Start it from the app menu (S3Flasher) or run: s3flasher"
