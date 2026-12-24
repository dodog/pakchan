"""The mappings (package name -> upstream repository or page): data, host helpers, download."""

import json
import logging
import os
import re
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


# Page names under a project's own URL (gitlab.com/group/project/<page>): how an old GitLab link
# looks. Current GitLab puts "/-/" before them.
REPO_SUBPAGES = {
    "releases",
    "tags",
    "issues",
    "pulls",
    "merge_requests",
    "commits",
    "commit",
    "blob",
    "tree",
    "raw",
    "wikis",
    "pipelines",
    "work_items",
}


def project_path(path: str) -> list[str]:
    """The segments of a GitLab project path (group, subgroups, project) from the path of any link
    into it: everything before "/-/" or before a page name. Whole segments only, as a project
    may be called "rawstudio" or "treesitter". A project has a group, so a page name only counts
    from the third segment on (gitlab.com/group/tree is a project called tree)."""
    segs = [s for s in path.split("/") if s]
    for i, seg in enumerate(segs):
        if seg == "-" or (i >= 2 and seg in REPO_SUBPAGES):
            return segs[:i]
    return segs


def gitlab_in_url(url: str) -> tuple | None:
    try:
        p = urllib.parse.urlsplit(url or "")
    except ValueError:
        return None
    host = gitlab_canonical_host(p.hostname or "")
    if not host:
        return None
    segs = project_path(p.path)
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


# "owner/repo", as on github.com
_GITHUB_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _valid_mapping(section: str, value) -> bool:
    """Is one entry in the shape the lookups expect? The file is edited by many people, and a
    wrong type (a null host, a number) would otherwise fail on every lookup that reaches it."""
    if section == "github":
        return isinstance(value, str) and _GITHUB_REPO_RE.fullmatch(value) is not None
    if section == "release_pages":
        return isinstance(value, str) and value.startswith(("http://", "https://"))
    if section in ("gitlab", "forgejo"):
        return isinstance(value, dict) and all(
            isinstance(value.get(key), str) and value[key] for key in ("host", "repo")
        )
    return isinstance(value, dict) and all(isinstance(v, str) for v in value.values())  # custom


def _valid_entries(data: dict, section: str) -> dict:
    """The usable entries of one section of the file; the others are logged and left out."""
    raw = data.get(section) or {}
    if not isinstance(raw, dict):
        log.warning("mappings: section %r is not an object, ignored", section)
        return {}
    good = {pkg: v for pkg, v in raw.items() if isinstance(pkg, str) and _valid_mapping(section, v)}
    if len(good) < len(raw):
        bad = [str(pkg) for pkg in raw if pkg not in good]
        log.warning(
            "mappings: %d invalid %s entries ignored: %s", len(bad), section, ", ".join(bad[:5])
        )
    return good


def _apply_mappings(data: dict):
    global KNOWN_GITHUB_REPOS, KNOWN_GITLAB_REPOS, KNOWN_FORGEJO_REPOS
    global KNOWN_RELEASE_PAGES, KNOWN_CUSTOM
    # Everything is checked and built first, then replaced together: a bad file can neither
    # crash half-way nor leave some of the tables new and some old.
    github = _valid_entries(data, "github")
    pages = _valid_entries(data, "release_pages")
    gitlab = {p: (i["host"], i["repo"]) for p, i in _valid_entries(data, "gitlab").items()}
    forgejo = {p: (i["host"], i["repo"]) for p, i in _valid_entries(data, "forgejo").items()}
    # Custom mappings from the file are merged with the local defaults
    custom = {pkg: dict(entry) for pkg, entry in DEFAULT_CUSTOM.items()}
    for pkg, entry in _valid_entries(data, "custom").items():
        custom[pkg] = {**custom.get(pkg, {}), **entry}
    KNOWN_GITHUB_REPOS, KNOWN_RELEASE_PAGES = github, pages
    KNOWN_GITLAB_REPOS, KNOWN_FORGEJO_REPOS, KNOWN_CUSTOM = gitlab, forgejo, custom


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
