#!/usr/bin/env python3
"""The pakchan_core modules on their own, and the parts that only work because of how they are wired.

- every module can be imported without pakchan.py having run first
- mappings: with no download running, lookups must not wait
- the AUR index is built by a child process that starts pakchan.py itself
"""

import gzip
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from helpers import ROOT, Checks, load_pakchan

check = Checks()

# ---- every module imports by itself (no hidden dependency on import order)
names = sorted(
    ".".join(p.relative_to(ROOT / "pakchan_core").with_suffix("").parts)
    for p in (ROOT / "pakchan_core").rglob("*.py")
    if p.stem != "__init__"
)
broken = []
for name in names:
    run = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", f"import pakchan_core.{name}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if run.returncode:
        last = run.stderr.strip().splitlines()[-1:] or [str(run.returncode)]
        broken.append(f"{name}: {last[0]}")
check(
    "each pakchan_core module imports on its own" + (f" - {broken}" if broken else ""), not broken
)

# ---- mappings: nothing is downloading at start, so a lookup must not wait for it
run = subprocess.run(
    [
        sys.executable,
        "-c",
        "import pakchan_core.changelog.mappings as m; print(m._mappings_attempt_done.is_set())",
    ],
    cwd=ROOT,
    capture_output=True,
    text=True,
)
check(
    "mappings: lookups do not wait when no download is running (the event starts set)",
    run.stdout.strip() == "True",
)

# ---- the AUR index is built by a child process that runs pakchan.py again
pk = load_pakchan()
folder = Path(tempfile.mkdtemp(prefix="pakchan-aur-"))
dump = folder / "packages-meta-ext-v1.json.gz"
dump.write_bytes(
    gzip.compress(
        json.dumps(
            [
                {
                    "Name": "foo",
                    "Version": "1.0-1",
                    "Description": "A foo",
                    "URL": "https://example.org/foo",
                    "License": ["MIT"],
                    "Depends": ["bar"],
                },
                {"Name": "bar-git", "Version": "r5-1", "Description": "Bar from git"},
            ]
        ).encode()
    )
)
pk.AUR_INDEX_DB = folder / "aur_index.db"
count = pk._build_aur_index_in_child(dump)
check("AUR index: the child process builds it from a dump (2 packages)", count == 2)
info = pk.aur_info("foo")
check(
    "AUR index: ... and the lookup finds a package in it",
    info is not None and info["version"] == "1.0-1" and info["desc"] == "A foo",
)
check("AUR index: ... and knows that it is complete", pk.aur_index_ok())

# without the path of the app file the child cannot start: the build must fail safely
pk.AUR_INDEX_DB = folder / "second.db"
pk.core.aur._app_script, real_script = None, pk.core.aur._app_script
check(
    "AUR index: no app file set -> the build fails safely (0 packages)",
    pk._build_aur_index_in_child(dump) == 0,
)
pk.core.aur._app_script = real_script
check(
    "AUR index: the app file was set by pakchan.py itself", Path(real_script).name == "pakchan.py"
)

check.finish()
