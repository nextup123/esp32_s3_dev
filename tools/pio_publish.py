# PlatformIO extra script: adds `pio run -t publish` and stamps FW_NAME / FW_VERSION.
#
# In platformio.ini:
#   extra_scripts = post:../../tools/pio_publish.py
#   custom_fw_name, custom_fw_board, custom_fw_version, custom_fw_channel,
#   custom_fw_description, custom_fw_changelog, custom_fw_psram_required (optional)
import os
import subprocess
import sys

Import("env")  # noqa: F821  (provided by SCons)

def _find_fwtool():
    d = env.subst("$PROJECT_DIR")  # noqa: F821
    while True:
        cand = os.path.join(d, "tools", "fwtool.py")
        if os.path.isfile(cand):
            return cand
        parent = os.path.dirname(d)
        if parent == d:
            sys.stderr.write("publish: tools/fwtool.py not found above project dir\n")
            return None
        d = parent


FWTOOL = _find_fwtool()


def opt(name, default=None):
    return env.GetProjectOption("custom_fw_" + name, default)  # noqa: F821


name = opt("name", env.subst("$PIOENV"))  # noqa: F821
version = opt("version", "0.0.0-local")
env.Append(CPPDEFINES=[("FW_NAME", '\\"%s\\"' % name), ("FW_VERSION", '\\"%s\\"' % version)])  # noqa: F821


def publish(target, source, env):
    board_cfg = env.BoardConfig()
    flash_size = env.GetProjectOption("board_upload.flash_size", board_cfg.get("upload.flash_size", "4MB"))
    images = []
    for off, path in env.get("FLASH_EXTRA_IMAGES", []):
        images += ["--image", "%s:%s" % (env.subst(off), env.subst(path))]
    psram = str(opt("psram_required", "no")).lower() in ("1", "yes", "true")
    missing = [k for k in ("board", "version", "description") if not opt(k)]
    if missing:
        sys.stderr.write("publish: set custom_fw_%s in platformio.ini\n" % ", custom_fw_".join(missing))
        env.Exit(1)
    cmd = [
        env.subst("$PYTHONEXE"), FWTOOL, "publish",
        "--name", name,
        "--board", opt("board"),
        "--version", version,
        "--channel", opt("channel", "stable"),
        "--description", opt("description"),
        "--changelog", opt("changelog", ""),
        "--app", env.subst("$BUILD_DIR/${PROGNAME}.bin"),
        "--app-offset", env.subst(env.get("ESP32_APP_OFFSET", "0x10000")),
        "--flash-mode", "dio",  # most compatible; bootloader switches to faster mode itself
        "--flash-freq", "80m",
        "--flash-size", flash_size,
        "--project-dir", env.subst("$PROJECT_DIR"),
        "--framework", ",".join(env.GetProjectOption("framework", [])) if isinstance(env.GetProjectOption("framework", ""), list) else str(env.GetProjectOption("framework", "")),
    ] + images + (["--psram-required"] if psram else [])
    if os.environ.get("FW_FORCE") == "1":
        cmd.append("--force")
    rc = subprocess.call(cmd)
    if rc:
        env.Exit(rc)


env.AddCustomTarget(  # noqa: F821
    name="publish",
    dependencies="$BUILD_DIR/${PROGNAME}.bin",
    actions=publish,
    title="Publish firmware",
    description="Build, merge and add this firmware to the repo catalogue (manifest.json)",
)
