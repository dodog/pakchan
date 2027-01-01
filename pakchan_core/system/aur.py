"""The AUR index: reading and searching it, and building it from the AUR metadata file."""

import http.client
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

from ..config import APP_VERSION, CACHE_DIR
from ..net import MAX_AUR_GZ_BYTES, MAX_AUR_JSON_BYTES, gunzip_capped, read_capped
from ..util import run_group

log = logging.getLogger("pakchan.aur-meta")

# AUR's full metadata dump, cached locally
AUR_META_URL = "https://aur.archlinux.org/packages-meta-ext-v1.json.gz"

AUR_META_CACHE = CACHE_DIR / "aur_meta.json.gz"

AUR_META_MAX_AGE_S = 24 * 3600

AUR_INDEX_DB = CACHE_DIR / "aur_index.db"  # SQLite lookup built from the dump


def _parse_aur_meta(gz_bytes: bytes) -> dict[str, dict]:
    """Parse AUR's packages-meta-ext-v1.json.gz into a name-keyed lookup."""
    try:
        raw = gunzip_capped(gz_bytes, MAX_AUR_JSON_BYTES)
        data = json.loads(raw)
    except (zlib.error, EOFError, ValueError, RecursionError) as e:
        log.warning("decompress/parse failed: %s", e)
        return {}
    result: dict[str, dict] = {}
    if not isinstance(data, list):
        log.warning("unexpected top-level JSON type: %s (expected a list)", type(data).__name__)
        return result
    for entry in data:
        if not isinstance(entry, dict):
            continue
        name = entry.get("Name")
        if not name:
            continue
        result[name] = {
            "version": entry.get("Version") or "?",
            "desc": entry.get("Description") or "",
            "url": entry.get("URL") or "",
            "license": ", ".join(entry.get("License") or []),
            "depends": ", ".join(entry.get("Depends") or []),
            "conflicts": ", ".join(entry.get("Conflicts") or []),
            "provides": ", ".join(entry.get("Provides") or []),
        }
    log.info("parsed %d packages", len(result))
    return result


AUR_INDEX_VERSION = 1

_AUR_COLS = "name, version, desc, url, license, depends, conflicts, provides"

_AUR_SEARCH_SQL = """
    SELECT name FROM pkg
    WHERE instr(name_l, :q) > 0 OR instr(desc_l, :q) > 0
    ORDER BY CASE WHEN name_l = :q THEN 0
                  WHEN instr(name_l, :q) = 1 THEN 1
                  WHEN instr(name_l, :q) > 0 THEN 2
                  ELSE 3 END,
             length(name), name"""


def _aur_connect() -> sqlite3.Connection | None:
    con = None
    try:
        if not AUR_INDEX_DB.exists():
            return None
        con = sqlite3.connect(
            f"file:{urllib.parse.quote(str(AUR_INDEX_DB))}?mode=ro", uri=True, timeout=5
        )
        if con.execute("PRAGMA user_version").fetchone()[0] != AUR_INDEX_VERSION:
            raise sqlite3.Error("unsupported AUR index version")
        return con
    except (sqlite3.Error, OSError):
        if con is not None:
            con.close()
        return None


def aur_index_ok() -> bool:
    con = _aur_connect()
    if con is None:
        return False
    con.close()
    return True


def _aur_infos_on(con: sqlite3.Connection, names: list) -> dict:
    out: dict[str, dict] = {}
    for i in range(0, len(names), 500):
        chunk = names[i : i + 500]
        sql = f"SELECT {_AUR_COLS} FROM pkg WHERE name IN ({','.join('?' * len(chunk))})"
        for r in con.execute(sql, chunk):
            out[r[0]] = {
                "version": r[1],
                "desc": r[2],
                "url": r[3],
                "license": r[4],
                "depends": r[5],
                "conflicts": r[6],
                "provides": r[7],
            }
    return out


def _aur_infos(names) -> dict:
    """{name: info} for those of `names` that exist in the AUR."""
    names = list(dict.fromkeys(names))
    con = _aur_connect()
    if con is None or not names:
        if con is not None:
            con.close()
        return {}
    try:
        return _aur_infos_on(con, names)
    except sqlite3.Error as e:
        log.warning("lookup failed: %s", e)
        return {}
    finally:
        con.close()


def aur_info(name: str) -> dict | None:
    return _aur_infos([name]).get(name)


def aur_versions(names) -> dict:
    return {n: i["version"] for n, i in _aur_infos(names).items()}


def aur_search(q: str, exclude: set, limit: int = 150) -> list:
    if not q:
        return []
    con = _aur_connect()
    if con is None:
        return []
    try:
        picked: list[str] = []
        for (name,) in con.execute(_AUR_SEARCH_SQL, {"q": q}):
            if name in exclude:
                continue
            picked.append(name)
            if len(picked) >= limit:
                break
        infos = _aur_infos_on(con, picked)
        return [(n, infos[n]) for n in picked if n in infos]
    except sqlite3.Error as e:
        log.warning("search failed: %s", e)
        return []
    finally:
        con.close()


def build_aur_index(gz_path, db_path) -> int:
    """Convert the AUR dump into the lookup database"""
    try:
        gz_bytes = Path(gz_path).read_bytes()
    except OSError as e:
        log.warning("cannot read %s: %s", gz_path, e)
        return 0
    meta = _parse_aur_meta(gz_bytes)
    del gz_bytes
    if not meta:
        return 0
    tmp = f"{db_path}.tmp-{os.getpid()}"
    con = None
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
        con = sqlite3.connect(tmp)
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute(
            "CREATE TABLE pkg(name TEXT PRIMARY KEY, version TEXT, desc TEXT, url TEXT, "
            "license TEXT, depends TEXT, conflicts TEXT, provides TEXT, "
            "name_l TEXT, desc_l TEXT) WITHOUT ROWID"
        )
        con.executemany(
            "INSERT INTO pkg VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                (
                    n,
                    i["version"],
                    i["desc"],
                    i["url"],
                    i["license"],
                    i["depends"],
                    i["conflicts"],
                    i["provides"],
                    n.lower(),
                    i["desc"].lower(),
                )
                for n, i in meta.items()
            ),
        )
        con.execute(f"PRAGMA user_version = {AUR_INDEX_VERSION}")
        con.commit()
        con.close()
        con = None
        os.replace(tmp, db_path)
        return len(meta)
    except (sqlite3.Error, OSError) as e:
        log.warning("building the index failed: %s", e)
        return 0
    finally:
        if con is not None:
            con.close()
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# The app file that starts the index builder as a child process ("<app> --build-aur-index ...").
# It sits two folders above this file; pakchan.py also sets it at start-up with set_app_script().
_app_script: Path = Path(__file__).resolve().parents[2] / "pakchan.py"


def set_app_script(path) -> None:
    global _app_script
    _app_script = Path(path).resolve()


def _build_aur_index_in_child(gz_path) -> int:
    """Run _build_aur_index in a separate process"""
    cmd = [
        sys.executable,
        str(_app_script),
        "--build-aur-index",
        str(gz_path),
        str(AUR_INDEX_DB),
    ]
    out, err, rc = run_group(cmd, timeout=600)
    if rc != 0:
        log.warning("index build failed (exit %s): %s", rc, err[-300:])
        return 0
    try:
        return int(out.splitlines()[-1])
    except (ValueError, IndexError):
        return 0


# Only one refresh at a time
_refresh_lock = threading.Lock()


def _refresh_aur_meta_now(force: bool = False):
    """Refresh the AUR lookup database (see _refresh_aur_meta_locked). A second caller waits for
    the first, and then usually finds the list fresh."""
    with _refresh_lock:
        _refresh_aur_meta_locked(force)


def _refresh_aur_meta_locked(force: bool = False):
    """Make sure the AUR lookup database exists and is at most a day old (force: download again
    even when it is newer than that)."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if AUR_META_CACHE.exists() and not aur_index_ok():
        # First start after an upgrade (or the index was deleted): build from the cached
        # dump so AUR search works at once, even offline.
        n = _build_aur_index_in_child(AUR_META_CACHE)
        log.info("built the index from the cached dump: %s packages", n)
    if (
        not force
        and AUR_META_CACHE.exists()
        and aur_index_ok()
        and time.time() - AUR_META_CACHE.stat().st_mtime <= AUR_META_MAX_AGE_S
    ):
        log.info("index is fresh enough, skipping re-fetch")
        return
    log.info("fetching %s …", AUR_META_URL)
    new_gz = AUR_META_CACHE.with_name(AUR_META_CACHE.name + ".new")
    try:
        req = urllib.request.Request(AUR_META_URL, headers={"User-Agent": f"Pakchan/{APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            gz_bytes = read_capped(r, MAX_AUR_GZ_BYTES)
        if not gz_bytes:
            log.warning("fetch returned no data")
            return
        new_gz.write_bytes(gz_bytes)
        del gz_bytes
        n = _build_aur_index_in_child(new_gz)
        if not n:
            log.warning("the new dump produced no packages — keeping the old data")
            return
        os.replace(new_gz, AUR_META_CACHE)
        log.info("ready: %s packages available for search", n)
    except (
        OSError,
        EOFError,
        ValueError,
        zlib.error,
        sqlite3.Error,
        http.client.HTTPException,
    ) as e:
        log.warning("refresh failed: %s", e)
    except Exception:  # background thread: a bug must be logged, not lost
        log.exception("refresh failed unexpectedly")
    finally:
        try:
            if new_gz.exists():
                new_gz.unlink()
        except OSError:
            pass


def refresh_aur_meta_now(force: bool = False) -> bool:
    """Download the AUR metadata and rebuild the index, and wait for it (call from a thread).
    True when a new list was downloaded and indexed, False when the old one is still in use
    (no connection, the download failed, or force was off and the list is fresh)."""

    def stamp() -> float:
        try:
            return AUR_META_CACHE.stat().st_mtime
        except OSError:
            return 0.0

    before = stamp()
    _refresh_aur_meta_now(force)
    return stamp() > before


def _refresh_aur_meta_thread():
    """Thread entry point: the first steps of the refresh run before its own handlers."""
    try:
        _refresh_aur_meta_now()
    except Exception:  # thread boundary
        log.exception("AUR index refresh crashed")


def refresh_aur_meta_bg():
    """Refresh the AUR lookup database in the background."""
    threading.Thread(target=_refresh_aur_meta_thread, daemon=True).start()
