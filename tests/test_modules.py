#!/usr/bin/env python3
"""The pakchan_core modules on their own, and the parts that only work because of how they are wired.

- every module can be imported without pakchan.py having run first
- mappings: with no download running, lookups must not wait
- the AUR index is built by a child process that starts pakchan.py itself
"""

import contextlib
import gzip
import json
import subprocess
import sys
import tempfile
import threading
import time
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

# Without set_app_script() the path still points at the real pakchan.py (never at "None")
default_script = Path(pk.core.aur.__file__).resolve().parents[2] / "pakchan.py"
check(
    "AUR index: the default app file is the pakchan.py next to the package",
    default_script.exists() and default_script == Path(real_script).resolve(),
)

# ---- Two refreshes at once would write the same ".new" file and rebuild the same index (a reload
# of the package list during a download starts a second one): they must run one after the other.


def most_at_once(use_lock: bool) -> int:
    aur = pk.core.aur
    state = {"now": 0, "most": 0}

    def slow_refresh(force=False):
        state["now"] += 1
        state["most"] = max(state["most"], state["now"])
        time.sleep(0.15)
        state["now"] -= 1

    real_inner, real_lock = aur._refresh_aur_meta_locked, aur._refresh_lock
    aur._refresh_aur_meta_locked = slow_refresh
    if not use_lock:
        aur._refresh_lock = contextlib.nullcontext()  # a "lock" that never blocks
    threads = [threading.Thread(target=aur._refresh_aur_meta_now) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    aur._refresh_aur_meta_locked, aur._refresh_lock = real_inner, real_lock
    return state["most"]


check("AUR refresh: three at once run one after the other", most_at_once(use_lock=True) == 1)
check(
    "AUR refresh: (the test can fail: without the lock they overlap)",
    most_at_once(use_lock=False) > 1,
)

# ---- The mappings file is edited by many people: a wrong entry must not break the others
# (a null host used to make gitlab_hosts() raise on every lookup), and a file that fails half-way
# must not leave some tables new and some old.
mappings = pk.core.mappings
saved_tables = (
    mappings.KNOWN_GITHUB_REPOS,
    mappings.KNOWN_GITLAB_REPOS,
    mappings.KNOWN_FORGEJO_REPOS,
    mappings.KNOWN_RELEASE_PAGES,
    mappings.KNOWN_CUSTOM,
)
mappings._apply_mappings(
    {
        "github": {"good": "owner/repo", "nonstr": 5, "noslash": "justname", "query": "o/r?x=1"},
        "gitlab": {
            "good": {"host": "gitlab.com", "repo": "g/p"},
            "nullhost": {"host": None, "repo": "g/p"},
            "emptyrepo": {"host": "gitlab.com", "repo": ""},
            "nodict": "gitlab.com/g/p",
        },
        "forgejo": {"good": {"host": "codeberg.org", "repo": "o/r"}, "missing": {"host": "x"}},
        "release_pages": {"good": "https://x.example/notes", "ftp": "ftp://x.example/", "n": 3},
        "custom": {
            "good": {"parser": "text_file", "url": "https://x.example/NEWS"},
            "badvalue": {"parser": "text_file", "url": None},
            "firefox": {"url": "https://x.example/ff"},  # extends the built-in default
        },
    }
)
check(
    "mappings: only well-formed entries are kept, in every section",
    list(mappings.KNOWN_GITHUB_REPOS) == ["good"]
    and list(mappings.KNOWN_GITLAB_REPOS) == ["good"]
    and list(mappings.KNOWN_FORGEJO_REPOS) == ["good"]
    and list(mappings.KNOWN_RELEASE_PAGES) == ["good"],
)
check(
    "mappings: gitlab and forgejo entries become (host, repo)",
    mappings.KNOWN_GITLAB_REPOS["good"] == ("gitlab.com", "g/p")
    and mappings.KNOWN_FORGEJO_REPOS["good"] == ("codeberg.org", "o/r"),
)
check(
    "mappings: custom entries are merged with the built-in defaults, bad ones left out",
    "badvalue" not in mappings.KNOWN_CUSTOM
    and mappings.KNOWN_CUSTOM["good"]["parser"] == "text_file"
    and mappings.KNOWN_CUSTOM["firefox"] == {"parser": "mozilla", "url": "https://x.example/ff"}
    and "thunderbird" in mappings.KNOWN_CUSTOM,
)
check(
    "mappings: after a bad entry, the host helpers still work",
    "gitlab.com" in mappings.gitlab_hosts() and mappings.forgejo_hosts() >= {"codeberg.org"},
)

# A file that is not an object at all, or a section of the wrong kind, changes nothing
mappings._apply_mappings({"github": {"a": "o/r"}})
tables_before = (dict(mappings.KNOWN_GITHUB_REPOS), dict(mappings.KNOWN_CUSTOM))
try:
    mappings._apply_mappings(["not", "an", "object"])
except AttributeError:
    pass
check(
    "mappings: a file that is not an object leaves the current tables as they were",
    (dict(mappings.KNOWN_GITHUB_REPOS), dict(mappings.KNOWN_CUSTOM)) == tables_before,
)
mappings._apply_mappings({"github": ["a list, not an object"], "gitlab": None})
check(
    "mappings: a section of the wrong kind is ignored",
    mappings.KNOWN_GITHUB_REPOS == {} and mappings.KNOWN_GITLAB_REPOS == {},
)
(
    mappings.KNOWN_GITHUB_REPOS,
    mappings.KNOWN_GITLAB_REPOS,
    mappings.KNOWN_FORGEJO_REPOS,
    mappings.KNOWN_RELEASE_PAGES,
    mappings.KNOWN_CUSTOM,
) = saved_tables

# ---- The launcher hands the files it is given to the app, and lists the types the app opens
desktop = (ROOT / "sk.mayday.pakchan.desktop").read_text().splitlines()
entry = dict(line.split("=", 1) for line in desktop if "=" in line)
check(
    "desktop file: Exec passes the files from the file manager (%F)",
    entry.get("Exec") == "pakchan %F",
)
check(
    "desktop file: it lists the Flatpak and package file types the app can open",
    {"application/vnd.flatpak", "application/vnd.flatpak.ref", "application/x-alpm-package"}
    <= set(filter(None, entry.get("MimeType", "").split(";"))),
)

# ---- One version: the About dialog and the user agent use APP_VERSION, which is the package's
pkgver = next(
    line.split("=", 1)[1]
    for line in (ROOT / "PKGBUILD").read_text().splitlines()
    if line.startswith("pkgver=")
)
check(
    f"APP_VERSION ({pk.APP_VERSION}) is the PKGBUILD's pkgver ({pkgver})",
    pkgver == pk.APP_VERSION,
)

check.finish()
