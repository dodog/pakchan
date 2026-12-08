#!/usr/bin/env python3
"""Logging: the app's messages go through the logging module, as "[tag] message" on stderr.

- print() is only left where the output is a result, not a message
- setup_logging: the line format, the level (PAKCHAN_LOG), no duplicate lines
- real messages from the code come out as they did when they were print() calls
- the AUR child process: its result on stdout, its log lines on stderr
"""

import ast
import gzip
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from helpers import ROOT, Checks, load_pakchan

check = Checks()
os.environ.pop("PAKCHAN_LOG", None)

# ---- print() is only left where the output is a result (the AUR child's count)
prints = [
    path.relative_to(ROOT).as_posix()
    for path in [ROOT / "pakchan.py", *sorted((ROOT / "pakchan_core").rglob("*.py"))]
    for node in ast.walk(ast.parse(path.read_text()))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print"
]
check(
    f"print() is only used for the AUR child's result (found in: {prints})",
    prints == ["pakchan.py"],
)

pk = load_pakchan()


def capture(level=None):
    stream = io.StringIO()
    pk.setup_logging(level, stream)
    return stream


# ---- the line format and the tag
out = capture()
logging.getLogger("pakchan.mappings").info("downloaded: %s", "3 repos")
logging.getLogger("pakchan").warning("%s", "Skipped 1 package(s)")
check(
    "format: the logger name is the tag, as in [mappings] message",
    out.getvalue() == "[mappings] downloaded: 3 repos\n[pakchan] Skipped 1 package(s)\n",
)

# ---- the level
out = capture("warning")
logging.getLogger("pakchan.flatpak").info("hidden")
logging.getLogger("pakchan.flatpak").warning("shown")
check("level warning: info is hidden, warning is shown", out.getvalue() == "[flatpak] shown\n")

os.environ["PAKCHAN_LOG"] = "error"
out = capture()
logging.getLogger("pakchan.flatpak").warning("hidden")
logging.getLogger("pakchan.flatpak").error("shown")
check("PAKCHAN_LOG=error is read from the environment", out.getvalue() == "[flatpak] shown\n")
os.environ["PAKCHAN_LOG"] = "nonsense"
out = capture()
logging.getLogger("pakchan.flatpak").info("shown")
check("an unknown level falls back to info", out.getvalue() == "[flatpak] shown\n")
os.environ.pop("PAKCHAN_LOG")

out = capture("debug")
logging.getLogger("pakchan.tray").debug("detail")
check(
    "level debug adds the time and the level",
    re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} DEBUG   \[tray\] detail\n", out.getvalue())
    is not None,
)

# ---- calling it again must not repeat lines
first = capture()
second = capture()
logging.getLogger("pakchan.tray").info("once")
check(
    "setup_logging twice: the line appears once, in the newest stream",
    first.getvalue() == "" and second.getvalue() == "[tray] once\n",
)

# ---- real messages from the code
out = capture()
folder = Path(tempfile.mkdtemp(prefix="pakchan-log-"))
pk.MAPPINGS_CACHE = folder / "none.json"
pk.load_mappings_from_cache()
check(
    "mappings: no cache file -> [mappings] no cache yet at <path>",
    out.getvalue() == f"[mappings] no cache yet at {pk.MAPPINGS_CACHE}\n",
)
out = capture()
pk.MAPPINGS_CACHE.write_text("not json")
pk.load_mappings_from_cache()
text = out.getvalue()
check(
    "mappings: unreadable cache -> one warning line with the reason",
    text.startswith("[mappings] cache unreadable (") and text.endswith(") — will download again\n"),
)

dump = folder / "packages-meta-ext-v1.json.gz"
dump.write_bytes(
    gzip.compress(
        json.dumps(
            [
                {"Name": "foo", "Version": "1", "Description": "x"},
                {"Name": "bar", "Version": "2", "Description": "y"},
            ]
        ).encode()
    )
)
out = capture()
pk.core.aur._app_script, real_script = None, pk.core.aur._app_script
pk.AUR_INDEX_DB = folder / "one.db"
pk._build_aur_index_in_child(dump)
pk.core.aur._app_script = real_script
check(
    "aur: no app file to start -> [aur-meta] index build failed (exit ...)",
    out.getvalue().startswith("[aur-meta] index build failed (exit "),
)

# ---- the AUR child process: the result on stdout, the log lines on stderr
run = subprocess.run(
    [
        sys.executable,
        str(ROOT / "pakchan.py"),
        "--build-aur-index",
        str(dump),
        str(folder / "two.db"),
    ],
    cwd=ROOT,
    capture_output=True,
    text=True,
    env={**os.environ, "PAKCHAN_LOG": "info"},
)
check(
    "AUR child: the package count is the last line on stdout",
    run.returncode == 0 and run.stdout.strip().splitlines()[-1] == "2",
)
check("AUR child: its log lines go to stderr", "[aur-meta] parsed 2 packages" in run.stderr)
check("AUR child: no log lines on stdout (the parent parses it)", "[aur-meta]" not in run.stdout)

check.finish()
