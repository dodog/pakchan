"""fetch_changelog and the per-source lookups: native packages, Flatpak and Snap."""

import html
import json
import logging
import re
import time
import urllib.parse
import urllib.request

from ..config import APP_VERSION, max_versions
from ..i18n import _
from ..model import Package
from ..net import (
    FETCH_BUDGET_S,
    NET_ERRORS,
    FetchBudgetExceeded,
    budget_begin,
    budget_end,
    host_pause_info,
    http_get,
    http_get_json,
    incomplete_error,
    read_capped,
)
from ..system.aur import aur_info
from ..util import dbg, dbg_get, dbg_reset, run
from ..versions import sort_versions_newest_first, target_version_satisfied, versions_contain_target
from . import mappings
from .cache import cl_cache_get, cl_cache_set
from .mappings import wait_for_mappings
from .parsers import release_description_to_changes
from .sources.appstream import (
    appstream_releases_from_xml,
    local_appstream_releases,
    stale_appstream,
)
from .sources.forge import FORGES, forge_releases
from .sources.github import github_releases
from .sources.sites import generic_release_page_scraper, scrape_custom
from .upstream import upstream_changelog

log = logging.getLogger("pakchan.changelog")


def _link_only(version: str, source: str, url: str) -> dict:
    """A result that is only a pointer to the project's own release page."""
    if not url:
        return {
            "versions": [{"version": version, "date": "", "changes": ["Changelog not found."]}],
            "source": source,
        }
    return {
        "versions": [{"version": version, "date": "", "changes": [f"See {url} for details."]}],
        "source": source,
        "_link_only": True,
        "_link_url": url,
    }


def _note_unconfirmed(result: dict, target_version: str) -> dict:
    """Marks a result whose newest entry does not literally list the version being looked up."""
    if target_version and not versions_contain_target(result["versions"], target_version):
        result["_version_unconfirmed"] = True
    return result


def _check_mappings_first(pkg: Package) -> dict | None:
    """Always check every mapping type BEFORE any other source."""
    name = pkg.name.lower()
    target_version = pkg.new_version or pkg.version

    if name in mappings.KNOWN_GITHUB_REPOS:
        repo = mappings.KNOWN_GITHUB_REPOS[name]
        r = github_releases(repo, pkg.name)
        if r and r.get("versions"):
            return _note_unconfirmed(r, target_version)
        return _link_only(
            pkg.version, f"GitHub repo mapping — {repo}", f"https://github.com/{repo}/releases"
        )

    if name in mappings.KNOWN_GITLAB_REPOS:
        host, repo = mappings.KNOWN_GITLAB_REPOS[name]
        r = forge_releases(host, repo, pkg.name, target_version, forge="gitlab")
        if r and r.get("versions"):
            return r
        return _link_only(
            pkg.version, f"GitLab repo mapping — {host}/{repo}", f"https://{host}/{repo}/-/releases"
        )

    if name in mappings.KNOWN_FORGEJO_REPOS:
        host, repo = mappings.KNOWN_FORGEJO_REPOS[name]
        r = forge_releases(host, repo, pkg.name, target_version, forge="forgejo")
        if r and r.get("versions"):
            return r
        return _link_only(
            pkg.version,
            f"Forgejo repo mapping — {host}/{repo}",
            FORGES["forgejo"]["web_releases"].format(host=host, repo=repo),
        )

    # Custom parser (text_file, github_raw, mozilla, filezilla, …)
    if name in mappings.KNOWN_CUSTOM:
        entry = mappings.KNOWN_CUSTOM[name]
        url = entry.get("url", "")
        r = scrape_custom(pkg.name, entry, target_version)
        if r and r.get("versions") and target_version_satisfied(r["versions"], target_version):
            return _note_unconfirmed(r, target_version)
        # Mapping exists but scraping failed or failed the version check
        parser = entry.get("parser", "")
        if not (r and r.get("versions")):
            dbg(f"[1] custom parser ({parser}): nothing usable could be read — showing the link")
        else:
            newest = r["versions"][0]["version"]
            dbg(
                f"[1] custom parser ({parser}): the newest entry is {newest!r}, "
                f"older than {target_version!r} — showing the link"
            )
        return _link_only(pkg.version, f"Custom ({parser}) — {url}", url)

    # Dedicated release page: try the generic scraper before falling back to a link
    if name in mappings.KNOWN_RELEASE_PAGES:
        url = mappings.KNOWN_RELEASE_PAGES[name]
        r = generic_release_page_scraper(url)
        if r and r.get("versions") and target_version_satisfied(r["versions"], target_version):
            return _note_unconfirmed(r, target_version)
        return _link_only(pkg.version, f"Release page — {url}", url)

    return None


def fetch_changelog_native(pkg: Package) -> dict:
    # 1. Always check mappings first
    r = _check_mappings_first(pkg)
    if r:
        dbg(f"[1] mappings.json: hit ({r.get('source')})")
        return r
    dbg("[1] mappings.json: no entry for this package")

    # 2. Local AppStream metainfo (fast, on-disk, no network) — desktop apps only
    target_version = pkg.new_version or pkg.version
    local_stale = None
    r = local_appstream_releases(pkg.name)
    if r:
        sort_versions_newest_first(r["versions"])
        if target_version_satisfied(r["versions"], target_version):
            dbg(f"[2] local AppStream: hit ({r.get('source')})")
            return r
        dbg(
            f"[2] local AppStream: newest entry {r['versions'][0].get('version')!r} is older "
            f"than {target_version!r} — keeping it as a fallback, checking upstream"
        )
        local_stale = r
    else:
        dbg("[2] local AppStream: no usable file")

    # 3-4. The package's own URL, then its homepage (see _upstream_changelog)
    if not pkg.url and pkg.repo == "aur":
        pkg.url = (aur_info(pkg.name) or {}).get("url", "")  # local AUR index, no network
    dbg(f"[3] package URL: {pkg.url or '(none)'}")
    r = upstream_changelog(pkg.url, pkg.name, pkg.version, target_version)
    if r and not r.get("_link_only"):
        return r

    if local_stale:
        return stale_appstream(local_stale)

    if r:  # only a link to the repository's releases page
        return r

    # Nothing found
    return {
        "versions": [{"version": pkg.version, "date": "", "changes": ["Changelog not found."]}],
        "source": "unavailable",
        "_manual_check_url": pkg.url or None,
    }


def fetch_changelog_flatpak(pkg: Package) -> dict:
    # 1. Always check mappings first (custom / release_pages)
    r = _check_mappings_first(pkg)
    if r:
        return r

    versions = []
    app_id = pkg.name

    # 2. Flathub REST API
    data = http_get_json(f"https://flathub.org/api/v2/appstream/{urllib.parse.quote(app_id)}")
    if data and isinstance(data, dict):
        if not pkg.url:
            urls = data.get("project_urls") or {}
            pkg.url = urls.get("homepage") or urls.get("Homepage") or ""
        if not pkg.description:
            pkg.description = data.get("summary") or ""
        for rel in (data.get("releases") or [])[: max_versions()]:
            if not isinstance(rel, dict):
                continue
            ver = str(rel.get("version") or "")
            date = str(rel.get("date") or "")[:10]
            desc = str(rel.get("description") or "")
            versions.append(
                {
                    "version": ver,
                    "date": date,
                    "changes": release_description_to_changes(desc) or [f"Release {ver}"],
                }
            )

    # 3. Flathub AppStream XML CDN
    if not versions:
        xml = http_get(
            f"https://dl.flathub.org/repo/appstream/x86_64/{urllib.parse.quote(app_id)}.xml"
        )
        if xml:
            versions = appstream_releases_from_xml(xml)

    # 4. Upstream GitHub/GitLab via package URL
    if not versions and pkg.url:
        r = upstream_changelog(pkg.url, app_id, pkg.version)
        if r and r.get("versions"):
            return r

    if not versions:
        versions = [
            {
                "version": pkg.version,
                "date": "",
                "changes": ["Release notes not available on Flathub."],
            }
        ]
        return {
            "versions": versions,
            "source": "Flathub AppStream metadata",
            "_manual_check_url": pkg.url or None,
        }
    return {"versions": versions, "source": "Flathub AppStream metadata"}


def _snap_store_links(name: str) -> dict:
    """Source-code and website links from the snap's Snap Store page"""
    found: dict[str, list] = {"source": [], "website": []}
    body = http_get(f"https://snapcraft.io/{urllib.parse.quote(name)}", timeout=12)
    if not body:
        dbg("[snap] store page: could not be fetched")
        return found
    for key, title in (("source", "Source code"), ("website", "Websites?")):
        for m in re.finditer(
            rf"<h[2-5][^>]*>\s*{title}\s*</h[2-5]>(.*?)(?=<h[2-5]\b|<hr\b|\Z)",
            body,
            re.DOTALL | re.IGNORECASE,
        ):
            for href in re.findall(r'href="(https?://[^"]+)"', m.group(1)):
                href = html.unescape(href)
                host = (urllib.parse.urlsplit(href).hostname or "").lower()
                if host.endswith("snapcraft.io") or href in found[key]:
                    continue
                found[key].append(href)
    dbg(f"[snap] store page links: source={found['source']} website={found['website']}")
    return found


def fetch_changelog_snap(pkg: Package) -> dict:
    # 1. Always check mappings first
    r = _check_mappings_first(pkg)
    if r:
        return r

    # The Snap Store API has no changelog/release-notes field at all
    versions = []
    snap_info: dict = {}
    store_url = None
    headers = {
        "User-Agent": f"Pakchan/{APP_VERSION}",
        "Snap-Device-Series": "16",
        "Snap-Device-Architecture": "amd64",
    }
    try:
        req = urllib.request.Request(
            f"https://api.snapcraft.io/v2/snaps/info/{urllib.parse.quote(pkg.name)}",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=14) as resp:
            data = json.loads(read_capped(resp))
    except NET_ERRORS:
        data = None
    if data and isinstance(data, dict):
        # Check both possible nesting locations for per-snap metadata
        snap = data.get("snap")
        snap_info = snap if isinstance(snap, dict) else {}
        store_url = data.get("store-url") or snap_info.get("store-url")
        # Only the first channel entry is shown: the Store has no release notes to list
        for entry in data.get("channel-map") or []:
            if isinstance(entry, dict) and entry.get("version"):
                ver, rev = str(entry["version"]), str(entry.get("revision") or "")
                versions = [
                    {
                        "version": f"{ver} (rev {rev})" if rev else ver,
                        "date": str(entry.get("created-at") or "")[:10],
                        "changes": [],
                    }
                ]
                break
    store_url = store_url or f"https://snapcraft.io/{pkg.name}"

    # Candidate upstream URLs: source code first, then websites
    links: dict = {}
    if data and isinstance(data, dict):
        links = snap_info.get("links") or data.get("links") or {}
    store_links = _snap_store_links(pkg.name)
    candidates = []
    for u in store_links["source"]:
        if u not in candidates:
            candidates.append(u)
    for key in ("source-code", "issues", "website"):
        for u in links.get(key) or []:
            if u and u not in candidates:
                candidates.append(u)
    for u in store_links["website"]:
        if u not in candidates:
            candidates.append(u)
    if not pkg.url:
        # Fall back to `snap info`'s local website line if the API gave nothing
        out, _err, rc = run(["snap", "info", pkg.name])
        if rc == 0:
            for line in out.splitlines():
                if line.startswith("website:"):
                    pkg.url = line.split(":", 1)[1].strip()
                    break
    if pkg.url and pkg.url not in candidates:
        candidates.append(pkg.url)

    best_link_only = None
    for url in candidates[:6]:
        r = upstream_changelog(url, pkg.name, pkg.version)
        if r and r.get("versions"):
            if not r.get("_link_only"):
                return r
            elif best_link_only is None:
                best_link_only = r

    # No real changelog found anywhere
    fallback_url = (
        best_link_only.get("_link_url")
        if best_link_only
        else (candidates[0] if candidates else store_url)
    )
    if not versions:
        versions = [{"version": pkg.version, "date": "", "changes": []}]
    versions[0]["changes"] = ["Snap Store doesn't provide release notes for this package."]
    return {"versions": versions, "source": "Snap Store", "_manual_check_url": fallback_url}


def _cache_usable(cached: dict, target: str) -> bool:
    if cached.get("_stale"):
        return False  # older than the cache lifetime
    looked_up_for = cached.get("_target")
    if looked_up_for is not None:
        return looked_up_for == target  # package updated or a new update appeared
    if str(cached.get("source", "")).startswith("Local AppStream") and not cached.get(
        "_version_mismatch"
    ):
        return target_version_satisfied(cached.get("versions") or [], target)
    return True


def fetch_changelog(pkg: Package) -> dict:
    """The changelog of a package: from the cache while that is good, else looked up."""
    key = pkg.cl_key
    target = pkg.new_version or pkg.version
    entry = cl_cache_get(key)
    cached = dict(entry) if entry else None
    if cached and _cache_usable(cached, target):
        cached["_from_cache"] = True
        return cached
    if cached and not cached.get("_stale"):
        cached["_version_mismatch"] = True

    dbg_reset()
    mappings_ready = wait_for_mappings()
    if not mappings_ready:
        dbg("[mappings] not available (download pending or failed) — this result is not cached")
    ctx = budget_begin(FETCH_BUDGET_S)
    dbg(f"Resolving changelog for package={pkg.name!r} repo={pkg.repo!r} url={pkg.url!r}")
    try:
        if pkg.repo in ("pacman", "aur"):
            result = fetch_changelog_native(pkg)
        elif pkg.repo == "flatpak":
            result = fetch_changelog_flatpak(pkg)
        elif pkg.repo == "snap":
            result = fetch_changelog_snap(pkg)
        else:
            dbg(f"Unknown repo type: {pkg.repo!r}")
            return {
                "versions": [],
                "error": _("Unknown repo."),
                "source": "error",
                "_debug": dbg_get(),
            }
    except FetchBudgetExceeded:
        dbg(f"[budget] gave up after {FETCH_BUDGET_S:.0f} s")
        if cached:  # return stale rather than nothing
            cached["_from_cache"] = True
            cached["_debug"] = dbg_get()
            return cached
        return {
            "versions": [],
            "source": "error",
            "_incomplete": True,
            "_debug": dbg_get(),
            "error": _(
                "Lookup took longer than {seconds} s and was stopped. "
                "Retry, or check the project's page manually."
            ).format(seconds=f"{FETCH_BUDGET_S:.0f}"),
        }
    except Exception as e:  # last line of defence: a bug in one source must not break the lookup
        log.exception("changelog lookup for %s crashed", pkg.name)
        dbg(f"EXCEPTION: {e}")
        if cached:  # return stale on error
            cached["_from_cache"] = True
            cached["_debug"] = dbg_get()
            return cached
        return {"versions": [], "error": str(e), "source": "error", "_debug": dbg_get()}
    finally:
        budget_end()

    debug_trace = dbg_get()
    if ctx.incomplete:
        # A source timed out, was rate-limited or was skipped.
        result["_incomplete"] = True
        if result.get("source") == "unavailable":
            result = incomplete_error(ctx.failed)
    if cached and not result.get("versions"):
        # Offline or the sites are down
        cached["_from_cache"] = True
        cached["_debug"] = debug_trace
        return cached
    real = (
        bool(result.get("versions"))
        and not result.get("_link_only")
        and result.get("source") != "unavailable"
        and not result.get("_version_mismatch")
    )
    if result.get("versions") and mappings_ready and (real or not ctx.incomplete):
        entry = dict(result)
        entry["_target"] = target
        cl_cache_set(key, entry)
    limited = [h for h, kind in ctx.failed.items() if kind == "ratelimit"]
    if limited:
        left = max((host_pause_info(h) or (0, ""))[0] for h in limited)
        result["_rate_limited"] = {"host": limited[0], "until": time.time() + left}
    result["_debug"] = debug_trace
    return result
