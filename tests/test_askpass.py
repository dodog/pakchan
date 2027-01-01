#!/usr/bin/env python3
"""The SUDO_ASKPASS helper that yay and paru use for their own sudo calls.

- make_askpass_script writes a small wrapper into a folder of its own, which starts the password
  window (ui/askpass_gtk.py) with the session variables the window needs
- it leaves nothing behind when it cannot do that
- the password window is a program of its own: importing it opens nothing
"""

import ast
import importlib
import os
import stat
import subprocess
import tempfile
from pathlib import Path

from helpers import ROOT, Checks, load_pakchan

pk = load_pakchan()
check = Checks()

# The app never imports the password window (it runs as a program of its own), so it is not in pk.
# The import itself is part of the test: it must return, with no window opened.
askpass_gtk = importlib.import_module("pakchan_core.ui.askpass_gtk")

WINDOW = ROOT / "pakchan_core" / "ui" / "askpass_gtk.py"


def askpass_folders():
    return set(Path(tempfile.gettempdir()).glob("pakchan-askpass-*"))


SESSION = (
    "DISPLAY",
    "XAUTHORITY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
)
saved_env = {name: os.environ.get(name) for name in SESSION}


def set_session(**values):
    for name in SESSION:
        os.environ.pop(name, None)
    os.environ.update(values)


def restore_session():
    for name, value in saved_env.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


# ---- The wrapper
before = askpass_folders()
set_session(DISPLAY=":7", XDG_RUNTIME_DIR="/run/user/1000/with space")
script = pk.make_askpass_script()
folder = Path(script).parent if script else None
check("a script is made, in a folder of its own", script is not None and folder not in before)
check(
    "... named like the others the app cleans up",
    folder is not None and folder.name.startswith("pakchan-askpass-"),
)
check(
    "... and it can be run: executable, started with sh",
    stat.S_IMODE(os.stat(script).st_mode) & 0o111 == 0o111
    and Path(script).read_text().startswith("#!/bin/sh\n"),
)
text = Path(script).read_text()
check(
    "it exports the session variables that are set, quoted, and none of the others",
    "export DISPLAY=:7\n" in text
    and "export XDG_RUNTIME_DIR='/run/user/1000/with space'\n" in text
    and "WAYLAND_DISPLAY" not in text
    and "XAUTHORITY" not in text,
)
check(
    "it starts the password window of the app, in place",
    text.rstrip().endswith(f"exec python3 {WINDOW}") and WINDOW.is_file(),
)

# Run it for real, with a python3 that only reports what it was started with
fake_bin = Path(tempfile.mkdtemp(prefix="fake-bin-"))
fake_python = fake_bin / "python3"
fake_python.write_text('#!/bin/sh\necho "display=$DISPLAY program=$1"\n')
fake_python.chmod(0o755)
run_env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}")
for name in SESSION:
    run_env.pop(name, None)  # what sudo would hand on: the wrapper has to bring these itself
result = subprocess.run([script], capture_output=True, text=True, env=run_env)
check(
    "run: the wrapper gives the window its DISPLAY and its program",
    result.returncode == 0 and result.stdout.strip() == f"display=:7 program={WINDOW}",
)
restore_session()

# ---- Nothing is left behind when it cannot be made
set_session()
real_path = pk.GTK_ASKPASS
pk.GTK_ASKPASS = Path("/nonexistent/askpass_gtk.py")
before = askpass_folders()
check(
    "without the password window there is no script, and no folder",
    pk.make_askpass_script() is None and askpass_folders() == before,
)
pk.GTK_ASKPASS = real_path

real_tempdir = tempfile.tempdir
tempfile.tempdir = "/nonexistent-temp-folder"
check("when the temporary folder cannot be made: None", pk.make_askpass_script() is None)
tempfile.tempdir = real_tempdir

real_write_text = Path.write_text


def failing_write_text(self, *args, **kwargs):
    raise OSError("disk full")


before = askpass_folders()
Path.write_text = failing_write_text
result_script = pk.make_askpass_script()
Path.write_text = real_write_text
check(
    "when writing fails half-way: None, and the folder that was made is removed again",
    result_script is None and askpass_folders() == before,
)
restore_session()

# ---- The password window is a program of its own
tree = ast.parse(WINDOW.read_text())
names = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
check(
    "askpass_gtk: the window and its entry point are there",
    {"AskpassApp", "login_name", "user_picture", "main"} <= names,
)
main_guard = [n for n in tree.body if isinstance(n, ast.If)]
check(
    "askpass_gtk: it only starts when run as a program (importing it opens nothing)",
    len(main_guard) == 1 and "__main__" in ast.unparse(main_guard[0].test),
)
check(
    "askpass_gtk: the login name is a string, with a name or the USER fallback",
    isinstance(askpass_gtk.login_name(), str),
)

# Clean up what this test made
for leftover in (folder, fake_bin):
    if leftover:
        subprocess.run(["rm", "-rf", str(leftover)], check=False)

check.finish()
