"""Release notes from GitHub: the Atom feed first, then the API."""

import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from ...config import max_lines, max_versions
from ...net import http_get, http_get_json
from ...util import dbg
from ...versions import extract_version_from_tag, is_prerelease_version
from ..parsers import html_notes_to_changes, parse_md_changelog


def _github_feed_releases(repo: str, allow_pre: bool = False) -> dict | None:
    """Releases from the repository's public Atom feed (no api limit)"""
    body = http_get(f"https://github.com/{repo}/releases.atom", timeout=12)
    if not body or "<!DOCTYPE" in body or "<!ENTITY" in body:
        return None
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    ns = {"a": "http://www.w3.org/2005/Atom"}
    versions: list[dict] = []
    for entry in root.findall("a:entry", ns):
        link = entry.find("a:link", ns)
        m = re.search(r"/releases/tag/([^/?#]+)", link.get("href", "") if link is not None else "")
        if not m:
            continue
        ver = extract_version_from_tag(urllib.parse.unquote(m.group(1)))
        changes = html_notes_to_changes(entry.findtext("a:content", default="", namespaces=ns))
        versions.append(
            {
                "version": ver,
                "date": entry.findtext("a:updated", default="", namespaces=ns)[:10],
                "changes": changes or [f"Release {ver}"],
            }
        )
    raw_count = len(versions)
    if not allow_pre:
        versions = [v for v in versions if not is_prerelease_version(v["version"])]
    versions = versions[: max_versions()]
    if not versions:
        return None
    dbg(
        f"[github] {repo}: releases feed read ({len(versions)} of {raw_count} entries, no API request)"
    )
    # the feed holds at most ~10 releases: if it was full, older final releases may be missing
    return {
        "versions": versions,
        "source": f"GitHub Releases — {repo}",
        "_feed_full": raw_count >= 10,
    }


def github_releases(repo: str, _pkg_name: str) -> dict | None:
    """Releases of a GitHub repository. API is fallback if the feed can't be read."""
    feed = _github_feed_releases(repo)
    if feed:
        full = feed.pop("_feed_full", False)
        if not full or len(feed["versions"]) >= max_versions():
            return feed
        dbg(
            f"[github] {repo}: feed has only {len(feed['versions'])} final release(s) — asking the API for more"
        )
    else:
        dbg(f"[github] {repo}: no usable releases feed — trying the API")
    r = _github_api_releases(repo)
    if r and (not feed or len(r["versions"]) > len(feed["versions"])):
        return r
    if feed:
        return feed

    # Only pre-releases exist (or API unavailable): show them rather than nothing
    r = _github_feed_releases(repo, allow_pre=True)
    if r:
        r.pop("_feed_full", None)
        return r

    # Last resort: bare tags with no content
    data = http_get_json(f"https://api.github.com/repos/{repo}/tags?per_page=30")
    if data and isinstance(data, list) and data:
        names = [extract_version_from_tag(t.get("name") or "") for t in data]
        names = [n for n in names if not is_prerelease_version(n)] or names
        return {
            "versions": [
                {"version": n, "date": "", "changes": ["See GitHub for release notes."]}
                for n in names[: max_versions()]
            ],
            "source": f"GitHub tags — {repo}",
        }
    return None


def _github_api_releases(repo: str) -> dict | None:
    """Final (non-pre, non-draft) releases from the API, looking 30 releases deep."""
    data = http_get_json(f"https://api.github.com/repos/{repo}/releases?per_page=30")
    if data and isinstance(data, list) and data:
        versions = []
        for rel in data:
            if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
                continue
            ver = extract_version_from_tag(rel.get("tag_name") or "")
            if is_prerelease_version(ver):
                continue
            date = (rel.get("published_at") or "")[:10]
            body = rel.get("body") or ""
            versions.append(
                {
                    "version": ver,
                    "date": date,
                    "changes": parse_md_changelog(body)[: max_lines()] or [f"Release {ver}"],
                }
            )
            if len(versions) >= max_versions():
                break
        if versions:
            return {"versions": versions, "source": f"GitHub Releases — {repo}"}
    return None
