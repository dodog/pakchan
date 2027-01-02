"""The SUDO_ASKPASS program that yay and paru use for their own sudo calls. Nothing here uses GTK."""

import logging
import os
import shlex
import shutil
import tempfile
from pathlib import Path

log = logging.getLogger("pakchan.askpass")

# The password window: a program of its own (ui/askpass_gtk.py), run in place from the install.
GTK_ASKPASS = Path(__file__).resolve().parents[1] / "ui" / "askpass_gtk.py"

# What a program started by sudo needs to find the screen and the session
_SESSION_VARS = (
    "DISPLAY",
    "XAUTHORITY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    # the language of the password window
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "LC_MESSAGES",
)


def make_askpass_script() -> str | None:
    """Write the SUDO_ASKPASS program into a folder of its own and return its path, or None if
    that is not possible. The caller removes the folder (the script's parent) when the action
    ends."""
    if not GTK_ASKPASS.is_file():
        log.warning("the password window %s is missing", GTK_ASKPASS)
        return None
    folder = None
    try:
        folder = tempfile.mkdtemp(prefix="pakchan-askpass-")
        env_lines = "\n".join(
            f"export {var}={shlex.quote(os.environ[var])}"
            for var in _SESSION_VARS
            if os.environ.get(var)
        )
        script = Path(folder) / "askpass"
        script.write_text(f"#!/bin/sh\n{env_lines}\nexec python3 {shlex.quote(str(GTK_ASKPASS))}\n")
        script.chmod(0o755)
        return str(script)
    except OSError:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
        return None
