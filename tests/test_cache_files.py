#!/usr/bin/env python3
"""Files Pakchan keeps (saved changelogs, settings) and the threads that touch them.

- a file is written whole or not at all: a failure in the middle leaves the old file alone
- the saved changelogs are changed under the same lock they are saved under (a look-up finishing
  while the file is being written used to be able to raise "dictionary changed size")
- a changelog file with unexpected content does not break the cache
"""

import json
import os
import tempfile
import threading
import time
from pathlib import Path

from helpers import Checks, load_pakchan

check = Checks()
pk = load_pakchan()
folder = Path(tempfile.mkdtemp(prefix="pakchan-cache-"))
pk.CHANGELOG_DB, pk.CACHE_DIR = folder / "changelogs.json", folder
db = pk.CHANGELOG_DB


def leftovers(directory):
    return sorted(p.name for p in directory.iterdir() if p.name.endswith(".tmp"))


def saved():
    return json.loads(db.read_text(encoding="utf-8"))


class Broken:
    """Makes os.<name> fail for a moment."""

    def __init__(self, name):
        self.name, self.real = name, getattr(os, name)

    def __enter__(self):
        def boom(*args, **kwargs):
            raise OSError(28, "No space left on device")

        setattr(os, self.name, boom)

    def __exit__(self, *exc):
        setattr(os, self.name, self.real)


# ---- write_text_atomic
target = folder / "a.json"
pk.write_text_atomic(target, "first")
check("atomic write: the content is there", target.read_text() == "first")
pk.write_text_atomic(target, "second")
check(
    "atomic write: replaces the old content and leaves no temporary file",
    target.read_text() == "second" and leftovers(folder) == [],
)
with Broken("replace"):
    try:
        pk.write_text_atomic(target, "third")
        error = None
    except OSError as e:
        error = e
check(
    "atomic write: when the final rename fails the old file is untouched, nothing is left over",
    error is not None and target.read_text() == "second" and leftovers(folder) == [],
)
with Broken("fsync"):
    try:
        pk.write_text_atomic(target, "fourth")
        error = None
    except OSError as e:
        error = e
check(
    "atomic write: when writing to disk fails the old file is untouched, nothing is left over",
    error is not None and target.read_text() == "second" and leftovers(folder) == [],
)

# ---- the saved changelogs
pk.cl_cache_clear()
pk.cl_cache_set("pacman:a", {"versions": [{"version": "1"}]})
pk.cl_db_flush(force=True)
check("cache: a saved changelog is written to the file", "pacman:a" in saved())

pk.cl_cache_set("pacman:b", {"versions": []})
with Broken("replace"):
    try:
        pk.cl_db_flush(force=True)
        error = None
    except Exception as e:
        error = e
check(
    "cache: a failed save does not raise, keeps the old file and stays pending",
    error is None and "pacman:b" not in saved() and pk._cl_dirty is True,
)
pk.cl_db_flush(force=True)
check("cache: ... and the next save writes it", "pacman:b" in saved() and pk._cl_dirty is False)


# A look-up that finishes while the file is being written. json.dumps asks `default` for the one
# value it cannot save, in the middle of walking the dict; there another thread stores a result.
class Probe:
    pass


pk.cl_cache_clear()
pk.CL_DB["probe"] = Probe()  # first, so more entries follow it when the walk is interrupted
pk.cl_cache_set("pacman:x", {"versions": []})
pk.cl_cache_set("pacman:y", {"versions": []})
late, real_dumps = [], json.dumps


def dumps_with_a_late_result(obj, **kwargs):
    def default(_value):
        worker = threading.Thread(target=lambda: pk.cl_cache_set("pacman:late", {"versions": []}))
        late.append(worker)
        worker.start()
        worker.join(0.3)  # if nothing stops it, it has changed the dict by now
        return "probe"

    return real_dumps(obj, default=default, **kwargs)


json.dumps = dumps_with_a_late_result
pk._cl_dirty = True
try:
    pk.cl_db_flush(force=True)
    error = None
except Exception as e:
    error = e
finally:
    json.dumps = real_dumps
for worker in late:
    worker.join(3)
check(
    "cache: a result stored while the file is being written does not break the save"
    + (f" - {error!r}" if error else ""),
    error is None and "pacman:x" in saved() and "pacman:y" in saved(),
)
check(
    "cache: ... and the late result is kept and saved by the next write",
    "pacman:late" in pk.CL_DB and pk._cl_dirty is True,
)
pk.CL_DB.pop("probe", None)
pk.cl_db_flush(force=True)
check("cache: ... which writes it", "pacman:late" in saved())

# Many look-ups finishing while saves go on
pk.cl_cache_clear()
for i in range(3000):
    pk.CL_DB[f"pacman:p{i}"] = {"versions": [{"version": "1", "changes": ["x" * 40]}]}
problems, stop = [], threading.Event()


def storing(n):
    i = 0
    while not stop.is_set():
        try:
            pk.cl_cache_set(f"pacman:w{n}-{i}", {"versions": []})
        except Exception as e:
            problems.append(repr(e))
        i += 1


def saving():
    while not stop.is_set():
        try:
            pk._cl_dirty = True
            pk.cl_db_flush(force=True)
        except Exception as e:
            problems.append(repr(e))
        time.sleep(0.02)


threads = [threading.Thread(target=storing, args=(n,)) for n in range(3)]
threads.append(threading.Thread(target=saving))
for t in threads:
    t.start()
time.sleep(1.5)
stop.set()
for t in threads:
    t.join(5)
pk.cl_db_flush(force=True)
check(
    "cache: stores and saves in several threads at once raise nothing"
    + (f" - {problems[:2]}" if problems else ""),
    not problems and isinstance(saved(), dict) and leftovers(folder) == [],
)

# ---- a stale entry is reported stale without changing what is saved
pk.cl_cache_clear()
pk.CL_DB["pacman:old"] = {"versions": [], "_fetched_at": time.time() - 400 * 86400}
got = pk.cl_cache_get("pacman:old")
check(
    "cache: an old entry comes back marked stale, the stored one is not changed",
    got.get("_stale") is True and "_stale" not in pk.CL_DB["pacman:old"],
)

# ---- forgetting one changelog
pk.cl_cache_clear()
pk.cl_cache_set("pacman:a", {"versions": []})
pk.cl_cache_set("pacman:b", {"versions": []})
pk.cl_db_flush(force=True)
check(
    "cache: forgetting one changelog removes it from memory and from the file, keeps the rest",
    pk.cl_cache_forget("pacman:a") is True
    and "pacman:a" not in pk.CL_DB
    and "pacman:a" not in saved()
    and "pacman:b" in saved(),
)
before = db.stat().st_mtime_ns
check(
    "cache: forgetting one that was never saved is a no-op that writes nothing",
    pk.cl_cache_forget("pacman:zzz") is False and db.stat().st_mtime_ns == before,
)

# ---- a file with unexpected content
db.write_text(json.dumps(["not", "a", "dict"]))
pk.cl_db_load()
check("cache: a file holding a list is ignored", pk.CL_DB == {})
db.write_text(json.dumps({"pacman:ok": {"versions": []}, "pacman:bad": "text", "x": 3}))
pk.cl_db_load()
check(
    "cache: entries that are not entries are dropped, the rest is kept",
    list(pk.CL_DB) == ["pacman:ok"],
)
db.write_text('{"truncated": {"versions": [')
pk.cl_db_load()
check("cache: a half-written file is ignored", pk.CL_DB == {})

# ---- entries nobody has refreshed for months are dropped when the file is read
# (the file used to keep every package ever looked at, and was rewritten whole on each save)
now = time.time()
db.write_text(
    json.dumps(
        {
            "pacman:fresh": {"versions": [], "_fetched_at": now - 3600},
            "pacman:weeks": {"versions": [], "_fetched_at": now - 30 * 86400},
            "pacman:ancient": {"versions": [], "_fetched_at": now - 200 * 86400},
            "pacman:notime": {"versions": []},
            "pacman:oddtime": {"versions": [], "_fetched_at": "yesterday"},
        }
    )
)
pk.cl_db_load()
check(
    "cache: an entry older than 90 days is dropped on load; younger ones (even stale, which are "
    "still shown when offline) and ones with no usable time are kept",
    sorted(pk.CL_DB) == ["pacman:fresh", "pacman:notime", "pacman:oddtime", "pacman:weeks"],
)

# ---- settings are saved the same way
settings_dir = pk._SETTINGS_FILE.parent
pk.set_setting("max_lines", 7)
check(
    "settings: saved to the file, no temporary file left",
    json.loads(pk._SETTINGS_FILE.read_text())["max_lines"] == 7 and leftovers(settings_dir) == [],
)
with Broken("replace"):
    try:
        pk.set_setting("max_lines", 9)
        error = None
    except Exception as e:
        error = e
check(
    "settings: a failed save raises nothing and the file on disk keeps its last good content",
    error is None
    and json.loads(pk._SETTINGS_FILE.read_text())["max_lines"] == 7
    and leftovers(settings_dir) == [],
)

check.finish()
