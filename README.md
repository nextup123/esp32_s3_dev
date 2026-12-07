# esp32_s3_dev

Firmware, prebuilt binaries and our own Linux flasher for three ESP32-S3 boards.

| Short name | Board | Folder |
|---|---|---|
| **DEV** | WeAct Studio ESP32-S3-DevKitC-1 | `firmware/dev/` |
| **ETH** | Waveshare ESP32-S3-ETH (W5500 Ethernet) | `firmware/eth/` |
| **ETH8** | ThinkRobotics industrial ESP32-S3, 8-ch DI/DO | `firmware/eth8/` |

## Layout

```
boards/boards.json            board definitions (chip, flash, PSRAM, USB IDs)
projects/<name>/              PlatformIO source of each firmware
firmware/<board>/<name>/<version>/
    <name>_<board>_v<ver>_<yyyymmdd>.bin       merged image -> flash at 0x0 (what the flasher uses)
    <name>_<board>_v<ver>_<yyyymmdd>.app.bin   app only -> 0x10000 (for OTA / quick updates)
    meta.json                                   name, description, changelog, build date, SHA-256, ...
manifest.json                 generated index of everything above (the flasher reads this)
tools/fwtool.py               publish / manifest / verify / list
tools/pio_publish.py          adds `pio run -t publish` to PlatformIO projects
flasher/                      S3Flasher (PySide6 + esptool)
```

Rules: published versions are never overwritten (bump the version instead), every file is
SHA-256 checked by CI (`fwtool.py verify`), and `manifest.json` is always regenerated, never hand-edited.

## Publishing a firmware

1. In the project's `platformio.ini`, set the metadata and bump `custom_fw_version`:
   ```ini
   extra_scripts = post:../../tools/pio_publish.py
   custom_fw_name        = hello-dev
   custom_fw_board       = dev            ; dev | eth | eth8
   custom_fw_version     = 1.0.0          ; semver, 1.1.0-beta.1 allowed
   custom_fw_channel     = test           ; stable | beta | test
   custom_fw_description = One line, max 200 chars
   custom_fw_changelog   = What changed
   ```
2. Commit the source, then `pio run -t publish` (from the project folder).
   It builds, writes the name/version into the image (the flasher reads it back from the board),
   merges bootloader + partitions + app into one `.bin`, hashes it, writes `meta.json`
   and regenerates `manifest.json`.
3. Commit `firmware/` + `manifest.json` and push. The flasher sees it on its next refresh.

New project: copy `projects/hello-dev`, change the metadata, write code.

## S3Flasher (Linux)

```bash
./flasher/install.sh          # per-user install, adds it to the app menu
./flasher/install.sh --udev   # also fix serial permissions once (asks for sudo)
s3flasher                     # GUI
s3flasher-cli import-repo .   # after `git pull`: load new firmware from this checkout (no network needed)
s3flasher-cli list | ports | info | flash hello-dev | download | inspect file.bin | history
```

What it does:

- **Catalogue**: reads `manifest.json` from this repo, grouped by board, with a ★ on the latest version.
  It filters by board, channel or text, shows details and changelog, and links to the source commit.
- **Works offline**: `~/S3Flasher/firmware/` is the offline folder. Downloads land there with the same layout
  as the repo, the last catalogue is cached, and you can drop your own `.bin` files there or onto the window.
  *Download all latest* gets everything ready before you go somewhere with no network.
- **Downloads are safe**: SHA-256 is verified, interrupted downloads resume, and a corrupted cached file
  is detected and fetched again.
- **Knows the board**: *Identify* reads the chip, flash size, PSRAM, MAC and **which firmware and version is
  installed**, and tells you when an update exists. Pick *This board is: DEV/ETH/ETH8* once per board
  (keyed by MAC) to get warnings when you're about to flash another board's firmware.
- **Safety checks before writing**: it refuses non-ESP32-S3 images, refuses an image that needs more flash than
  the board has, and warns about PSRAM requirements, downgrades, reflashing the same version, and erase-all.
- **Port problems handled**: it finds ESP ports by USB ID and picks them up on hot-plug.
  - *Permissions*: a one-click udev rule (or the `dialout` command), and it spots the "added to the group
    but didn't log out yet" case.
  - *Busy port*: shows which program holds it and offers to close it.
  - *ModemManager*: the udev rule stops it grabbing the port.
  - *WSL*: gives `usbipd` instructions.
- **Connecting**: it tries auto-reset, then USB-reset, then manual. If all fail it shows the BOOT + RESET steps.
  A dropped connection is retried once at 115200 baud.
- **Extras**: optional full flash backup before writing (`~/S3Flasher/backups/`), erase-only, a serial monitor
  that opens after flashing and reconnects through resets (native USB re-enumerates), timestamps, a send box,
  saving the log, and a flash history.
- **Settings**: repo/branch are configurable, and you can point it at a LAN mirror (`raw_base_override` in
  `~/S3Flasher/settings.json`).

## Test firmware: hello-dev (DEV)

It cycles the onboard RGB LED (GPIO48; build with `-DLED_PIN=xx` if your board uses another pin), and prints
chip info plus a heartbeat on both USB ports. Type `help` in the monitor for the commands:
`info`, `led on|off|auto|<r> <g> <b>`, `scan` (WiFi), `reboot`.
