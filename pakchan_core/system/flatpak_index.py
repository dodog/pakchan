"""Flatpak search, and the local index built from the installed AppStream catalogs."""

import gzip
import json
import logging
import os
import platform
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from ..config import CACHE_DIR, get_setting
from ..util import cmd_exists, run

log = logging.getLogger("pakchan.flatpak")

FP_CACHE_TTL = 300

_FP_CACHE_MAX = 30  # queries remembered

_fp_search_cache: dict[str, tuple[float, list]] = {}


def flatpak_search(q: str) -> list[dict]:
    """Search the Flatpak remotes: in the local catalogs, else via `flatpak search`."""
    if not cmd_exists("flatpak"):
        return []
    entries = _flatpak_index()
    if entries is not None:
        return _flatpak_index_search(entries, q)
    hit = _fp_search_cache.get(q)
    if hit and time.monotonic() - hit[0] < FP_CACHE_TTL:
        return hit[1]
    out, _, rc = run(["flatpak", "search", q], timeout=8)
    if rc != 0:  # a failure or timeout: not cached
        return []
    results = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        name, desc, app_id, version, _branch, remotes = parts[:6]
        app_id = app_id.strip()
        # A real app ID is reverse-DNS-shaped (org.gimp.GIMP)
        if not app_id or app_id.count(".") < 2:
            continue
        remote = (remotes.split(";")[0].strip() if remotes else "") or "flathub"
        results.append(
            {
                "app_id": app_id,
                "name": name.strip() or app_id,
                "desc": desc.strip(),
                "version": version.strip(),
                "remote": remote,
            }
        )
    _fp_search_cache[q] = (time.monotonic(), results)
    while len(_fp_search_cache) > _FP_CACHE_MAX:
        _fp_search_cache.pop(next(iter(_fp_search_cache)))
    return results


def flatpak_search_cached(q: str) -> list | None:
    """Flatpak search result if it is fast, else None."""
    if _FP_INDEX is not None:  # catalogs already in memory
        return _flatpak_index_search(_FP_INDEX, q)
    hit = _fp_search_cache.get(q)
    if hit and time.monotonic() - hit[0] < FP_CACHE_TTL:
        return hit[1]
    return None


# Flatpak search from AppStream catalogs
_FP_INDEX: list | None = None  # the apps of all catalogs, once loaded

_FP_INDEX_LOCK = threading.Lock()

_fp_index_failed: list | None = None  # catalogs that could not be read (not tried again)

_FP_INDEX_VERSION = 2  # 2: entries carry the homepage

_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def _flatpak_catalog_bases() -> list:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return [Path("/var/lib/flatpak/appstream"), data / "flatpak" / "appstream"]


def _flatpak_catalog_files() -> list:
    """(remote, file) for every remote with a downloaded catalog for this architecture."""
    arch = platform.machine()
    found = []
    for base in _flatpak_catalog_bases():
        try:
            remotes = sorted(p for p in base.iterdir() if p.is_dir())
        except OSError:
            continue
        for rdir in remotes:
            for name in ("appstream.xml.gz", "appstream.xml"):
                f = rdir / arch / "active" / name
                if f.is_file():
                    found.append((rdir.name, f))
                    break
    return found


def _flatpak_catalog_signature(files: list) -> list:
    sig = []
    for remote, f in files:
        st = f.stat()
        sig.append([remote, str(f.resolve()), st.st_size, st.st_mtime_ns])
    return sig


def _catalog_entry(elem, remote: str) -> dict | None:
    """One component of a catalog as a search entry (None for runtimes, add-ons and so on)."""
    if elem.get("type") not in ("desktop-application", "desktop"):
        return None
    bundle = next(
        (b for b in elem.findall("bundle") if b.get("type") == "flatpak" and b.text), None
    )
    if bundle is None:
        return None
    parts = bundle.text.strip().split("/")
    if len(parts) < 4 or parts[0] != "app":
        return None
    app_id = parts[1]

    def plain(tag: str) -> str:  # the text without a language attribute
        for e in elem.findall(tag):
            if not e.get(_XML_LANG):
                return " ".join((e.text or "").split())
        return ""

    # The homepage, else the first URL of any kind
    urls = [(u.get("type"), " ".join((u.text or "").split())) for u in elem.findall("url")]
    url = next((t for kind, t in urls if kind == "homepage" and t), "") or next(
        (t for _kind, t in urls if t), ""
    )
    release = elem.find("releases/release")
    return {
        "app_id": app_id,
        "name": plain("name") or app_id,
        "desc": plain("summary"),
        "url": url,
        "version": (release.get("version") if release is not None else "") or "?",
        "remote": remote,
        "kw": " ".join(
            (k.text or "").strip()
            for k in elem.findall("keywords/keyword")
            if k.text and not k.get(_XML_LANG)
        ),
    }


def _parse_flatpak_catalog(path: Path, remote: str) -> list:
    opener = gzip.open if path.suffix == ".gz" else open
    entries = []
    with opener(path, "rb") as fh:
        for _event, elem in ET.iterparse(fh, events=("end",)):
            if elem.tag != "component":
                continue
            entry = _catalog_entry(elem, remote)
            if entry:
                entries.append(entry)
            elem.clear()  # the catalogs are large: don't keep the tree
    return entries


def _flatpak_index_file() -> Path:
    return CACHE_DIR / "flatpak_index.json"


def _flatpak_index_load_cache(sig: list) -> list | None:
    try:
        data = json.loads(_flatpak_index_file().read_text(encoding="utf-8"))
        if (
            data.get("version") == _FP_INDEX_VERSION
            and data.get("sig") == sig
            and isinstance(data.get("entries"), list)
        ):
            return data["entries"]
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _flatpak_index_save_cache(sig: list, entries: list):
    path = _flatpak_index_file()
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(
                {"version": _FP_INDEX_VERSION, "sig": sig, "entries": entries}, ensure_ascii=False
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError as e:
        log.warning("could not save the catalog index: %s", e)


def _flatpak_index() -> list | None:
    """Apps of the downloaded Flatpak catalogs, or None when there is no usable catalog,then `flatpak search` is used instead."""
    global _FP_INDEX, _fp_index_failed
    if _FP_INDEX is not None:
        return _FP_INDEX
    with _FP_INDEX_LOCK:
        if _FP_INDEX is not None:
            return _FP_INDEX
        files = _flatpak_catalog_files()
        if not files:
            return None
        sig = None
        try:
            sig = _flatpak_catalog_signature(files)
            if sig == _fp_index_failed:
                return None
            entries = _flatpak_index_load_cache(sig)
            if entries is None:
                t0 = time.perf_counter()
                entries, seen = [], set()
                for remote, f in files:
                    for entry in _parse_flatpak_catalog(f, remote):
                        if entry["app_id"] not in seen:
                            seen.add(entry["app_id"])
                            entries.append(entry)
                _flatpak_index_save_cache(sig, entries)
                log.info(
                    "read %d apps from the catalogs in %.1f s",
                    len(entries),
                    time.perf_counter() - t0,
                )
        except Exception as e:  # any failure in third-party catalogs falls back to `flatpak search`
            log.warning("could not read the catalogs, using `flatpak search`: %s", e, exc_info=True)
            _fp_index_failed = sig
            return None
        for entry in entries:
            entry["hay"] = " ".join(
                (entry["name"], entry["app_id"], entry["desc"], entry.get("kw", ""))
            ).lower()
        _FP_INDEX = entries
        return entries


_fp_by_id: tuple | None = None  # (the index it was made from, {app id: entry})


def flatpak_app_info(app_id: str) -> dict:
    """{"name", "description", "url"} of an app, whichever of them the downloaded catalogs have;
    {} if the app is in none of them. A look-up in the index that is read once and kept, not a
    scan of the catalog files (those are tens of megabytes). The first call may have to wait for
    the index to be built, so call it from a background thread."""
    global _fp_by_id
    entries = _flatpak_index()
    if not entries:
        return {}
    cached = _fp_by_id
    if cached is None or cached[0] is not entries:
        cached = _fp_by_id = (entries, {e["app_id"]: e for e in entries})
    entry = cached[1].get(app_id)
    if entry is None:
        return {}
    info = {
        "name": entry["name"] if entry["name"] != app_id else "",
        "description": entry["desc"],
        "url": entry.get("url", ""),
    }
    return {k: v for k, v in info.items() if v}


def _flatpak_index_search(entries: list, q: str) -> list:
    tokens = q.lower().split()
    if not tokens:
        return []
    return [e for e in entries if all(t in e["hay"] for t in tokens)]


def _flatpak_index_thread():
    """Thread entry point for the preload."""
    try:
        _flatpak_index()
    except Exception:  # thread boundary
        log.exception("reading the Flatpak catalogs crashed")


def flatpak_index_preload_bg(reload: bool = False):
    """Read the catalogs in the background"""
    global _FP_INDEX
    if reload:
        _FP_INDEX = None
    if get_setting("source_flatpak") and cmd_exists("flatpak"):
        threading.Thread(target=_flatpak_index_thread, daemon=True).start()
