"""The saved changelogs: load, save with a pause between writes, clear."""

import json
import threading
import time

from ..config import CACHE_DIR, CHANGELOG_DB, cl_max_age
from ..util import dbg, write_text_atomic

CL_DB: dict = {}

_cl_dirty: bool = False

_cl_save_lock = threading.Lock()

_cl_last_save: float = 0.0

_SAVE_INTERVAL = 30.0  # seconds

_KEEP_S = 90 * 86400  # an entry not refreshed for this long is dropped when the file is read


def _too_old(entry: dict, now: float) -> bool:
    fetched = entry.get("_fetched_at")
    return isinstance(fetched, (int, float)) and now - fetched > _KEEP_S


def cl_db_load():
    global CL_DB
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if CHANGELOG_DB.exists():
        try:
            data = json.loads(CHANGELOG_DB.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        # Whatever is in the file, only entries that look like entries are kept. Very old ones
        # are dropped too: without that the file only ever grows (the next save shrinks it).
        if not isinstance(data, dict):
            data = {}
        now = time.time()
        CL_DB = {k: v for k, v in data.items() if isinstance(v, dict) and not _too_old(v, now)}


def cl_db_flush(force: bool = False):
    global _cl_dirty, _cl_last_save
    with _cl_save_lock:
        if not _cl_dirty:
            return
        now = time.monotonic()
        if not force and (now - _cl_last_save) < _SAVE_INTERVAL:
            return
        try:
            # Serialised and written under the lock: cl_cache_set and cl_cache_forget change CL_DB
            # under the same lock, so it cannot change size in the middle of json.dumps
            write_text_atomic(CHANGELOG_DB, json.dumps(CL_DB, ensure_ascii=False, indent=2))
            _cl_dirty = False
            _cl_last_save = now
        except (OSError, ValueError) as e:
            dbg(f"[cache] could not save the changelog cache: {e}")


def cl_cache_get(key: str) -> dict | None:
    """The cached entry, marked stale when it is older than the cache lifetime setting."""
    entry = CL_DB.get(key)
    if not entry:
        return None
    fetched_at = entry.get("_fetched_at", 0)
    age = time.time() - fetched_at
    if age > cl_max_age():
        # Stale but still returned for display. A copy: the stored entry is being saved by
        # another thread now and then, and must not gain keys while that happens.
        return {**entry, "_stale": True}
    return entry


def cl_cache_set(key: str, data: dict):
    global _cl_dirty
    data["_fetched_at"] = time.time()
    data.pop("_stale", None)
    data.pop("_from_cache", None)
    with _cl_save_lock:
        CL_DB[key] = data
        _cl_dirty = True
    cl_db_flush()


def cl_cache_forget(key: str) -> bool:
    """Drop one saved changelog (so the next look-up fetches it again); False if none was saved."""
    global _cl_dirty
    with _cl_save_lock:
        if CL_DB.pop(key, None) is None:
            return False
        _cl_dirty = True
    cl_db_flush(force=True)
    return True


def cl_cache_clear() -> int:
    """Forget every saved changelog; returns how many results were dropped."""
    global CL_DB, _cl_dirty
    with _cl_save_lock:
        count = len(CL_DB)
        CL_DB = {}
        _cl_dirty = False
        try:
            CHANGELOG_DB.unlink()
        except OSError:
            pass
    return count
