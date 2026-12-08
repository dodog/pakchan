"""The mappings (package name -> upstream repository or page): data, host helpers, download."""

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ..config import CACHE_DIR, MAPPINGS_CACHE, MAPPINGS_URL
from ..net import http_get

log = logging.getLogger("pakchan.mappings")

KNOWN_GITHUB_REPOS: dict[str, str] = {}

KNOWN_GITLAB_REPOS: dict[str, tuple[str, str]] = {}

KNOWN_FORGEJO_REPOS: dict[str, tuple[str, str]] = {}

KNOWN_RELEASE_PAGES: dict[str, str] = {}


# Algorithm selection
DEFAULT_CUSTOM: dict[str, dict] = {
    "firefox": {"parser": "mozilla"},
    "thunderbird": {"parser": "mozilla"},
    "filezilla": {"parser": "filezilla"},
}

KNOWN_CUSTOM: dict[str, dict] = DEFAULT_CUSTOM.copy()  # custom parsers (merged with mappings)


# Known GitLab-like hosts
KNOWN_GITLAB_LIKE = {
    "gitlab.com",
    "gitlab.gnome.org",
    "invent.kde.org",
    "source.kde.org",
    "gitlab.winehq.org",
    "gitlab.archlinux.org",
    "www.opencode.net",
}


# Hosts that redirect
_GITLAB_HOST_ALIASES = {"opencode.net": "www.opencode.net"}


def gitlab_hosts() -> set:
    return (
        KNOWN_GITLAB_LIKE
        | set(_GITLAB_HOST_ALIASES)
        | {h.lower() for h, _ in KNOWN_GITLAB_REPOS.values()}
    )


def gitlab_canonical_host(host: str) -> str | None:
    host = (host or "").lower()
    host = _GITLAB_HOST_ALIASES.get(host, host)
    for cand in (host, host[4:] if host.startswith("www.") else ""):
        if cand and (cand.startswith("gitlab.") or cand in gitlab_hosts()):
            return cand
    return None


def gitlab_in_url(url: str) -> tuple | None:
    try:
        p = urllib.parse.urlsplit(url or "")
    except ValueError:
        return None
    host = gitlab_canonical_host(p.hostname or "")
    if not host:
        return None
    segs = [s for s in p.path.split("/") if s]
    segs = segs[: segs.index("-")] if "-" in segs else segs[:2]
    if len(segs) < 2:
        return None
    segs[-1] = segs[-1].removesuffix(".git")
    return host, "/".join(segs)


# Forgejo/Gitea hosts
KNOWN_FORGEJO_HOSTS = {"codeberg.org", "code.manjaro.org"}


def forgejo_hosts() -> set:
    return KNOWN_FORGEJO_HOSTS | {h.lower() for h, _ in KNOWN_FORGEJO_REPOS.values()}


def is_forgejo_host(host: str) -> bool:
    return (host or "").lower() in forgejo_hosts()


def forgejo_in_url(url: str) -> tuple | None:
    """(host, 'owner/repo') if the URL points into a known Forgejo/Gitea host."""
    try:
        p = urllib.parse.urlsplit(url or "")
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    if not is_forgejo_host(host):
        return None
    parts = [s for s in p.path.split("/") if s]
    if len(parts) < 2:
        return None
    return host, f"{parts[0]}/{parts[1].removesuffix('.git')}"


def _apply_mappings(data: dict):
    global KNOWN_GITHUB_REPOS, KNOWN_GITLAB_REPOS, KNOWN_FORGEJO_REPOS
    global KNOWN_RELEASE_PAGES, KNOWN_CUSTOM
    KNOWN_GITHUB_REPOS = data.get("github", {})
    KNOWN_RELEASE_PAGES = data.get("release_pages", {})
    # Merge any remotely-provided custom mappings with local defaults
    KNOWN_CUSTOM = {}
    for pkg, entry in DEFAULT_CUSTOM.items():
        KNOWN_CUSTOM[pkg] = dict(entry)
    for pkg, entry in (data.get("custom") or {}).items():
        if not isinstance(entry, dict):
            continue
        existing = KNOWN_CUSTOM.get(pkg, {})
        KNOWN_CUSTOM[pkg] = {**existing, **entry}
    raw_gl = data.get("gitlab", {})
    KNOWN_GITLAB_REPOS = {
        pkg: (info["host"], info["repo"])
        for pkg, info in raw_gl.items()
        if isinstance(info, dict) and "host" in info and "repo" in info
    }
    KNOWN_FORGEJO_REPOS = {
        pkg: (info["host"], info["repo"])
        for pkg, info in (data.get("forgejo") or {}).items()
        if isinstance(info, dict) and "host" in info and "repo" in info
    }


# Check for mappings database
MAPPINGS_LOADED = False

_MAPPINGS_RETRY_DELAY = 3.0

_mappings_lock = threading.Lock()

_mappings_attempt_done = threading.Event()
_mappings_attempt_done.set()


def _mappings_summary() -> str:
    return (
        f"{len(KNOWN_GITHUB_REPOS)} github, {len(KNOWN_GITLAB_REPOS)} gitlab, "
        f"{len(KNOWN_FORGEJO_REPOS)} forgejo, {len(KNOWN_RELEASE_PAGES)} release pages, "
        f"{len(KNOWN_CUSTOM)} custom"
    )


def load_mappings_from_cache():
    """Load from disk cache immediately (called at startup, no network)."""
    global MAPPINGS_LOADED
    if not MAPPINGS_CACHE.exists():
        log.info("no cache yet at %s", MAPPINGS_CACHE)
        return
    try:
        _apply_mappings(json.loads(MAPPINGS_CACHE.read_text()))
        MAPPINGS_LOADED = True
        log.info("loaded from cache: %s", _mappings_summary())
    except Exception as e:  # noqa: BLE001 - a cache with an unexpected shape is rebuilt, whatever the cause
        log.warning("cache unreadable (%s) — will download again", e)


def _fetch_mappings_once() -> bool:
    global MAPPINGS_LOADED
    raw = http_get(MAPPINGS_URL, timeout=10)
    if not raw:
        log.warning("download failed (no answer, or the host is temporarily skipped)")
        return False
    try:
        data = json.loads(raw)
    except ValueError as e:
        log.warning("the downloaded file is not valid JSON (%s) — keeping the old data", e)
        return False
    sections = ("github", "gitlab", "forgejo", "custom", "release_pages")
    if not isinstance(data, dict) or not any(
        isinstance(data.get(s), dict) and data[s] for s in sections
    ):
        log.warning("the downloaded file contains no mappings — keeping the old data")
        return False
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = MAPPINGS_CACHE.with_name(MAPPINGS_CACHE.name + ".tmp")
        tmp.write_text(raw, encoding="utf-8")
        os.replace(tmp, MAPPINGS_CACHE)
    except OSError as e:
        log.warning("could not write the cache (%s) — using the download anyway", e)
    _apply_mappings(data)
    MAPPINGS_LOADED = True
    log.info("downloaded: %s", _mappings_summary())
    return True


def _refresh_mappings_now() -> bool:
    """Download the mappings (first start or deleted cache)"""
    _mappings_attempt_done.clear()
    try:
        attempts = 1 if MAPPINGS_LOADED else 2
        for i in range(attempts):
            if _fetch_mappings_once():
                return True
            if i + 1 < attempts:
                time.sleep(_MAPPINGS_RETRY_DELAY)
        return False
    finally:
        _mappings_attempt_done.set()


def refresh_mappings_bg():
    """Download the mappings in the background."""
    if not _mappings_lock.acquire(blocking=False):
        return
    _mappings_attempt_done.clear()  # lookups made from now on wait for the result

    def _run():
        try:
            _refresh_mappings_now()
        except Exception:  # thread boundary: log it, the lock is released below
            log.exception("refresh crashed")
        finally:
            _mappings_lock.release()

    threading.Thread(target=_run, daemon=True).start()


def wait_for_mappings(timeout: float = 8.0) -> bool:
    if MAPPINGS_LOADED:
        return True
    _mappings_attempt_done.wait(timeout)
    return MAPPINGS_LOADED
