"""Release notes from custom pages, Mozilla's release notes and generic release pages."""

import re
import urllib.error
import urllib.parse
import urllib.request

from ...config import max_lines, max_versions
from ...net import http_get, http_get_json
from ...util import dbg
from ...versions import strip_pacman_epoch_pkgrel, tag_selection_key
from ..parsers import (
    looks_like_markdown_changelog,
    parse_mozilla_notes,
    scrape_filezilla_changelog,
    scrape_github_raw_changelog,
    scrape_text_file,
    strip_noise_blocks,
)
from ..release_pages import (
    GENERIC_MIN_ENTRIES,
    extract_generic_block_changes,
    has_meaningful_entry,
    scrape_bold_or_dt_for_versions,
    scrape_headings_for_versions,
    scrape_index_links_for_versions,
    scrape_table_rows_for_versions,
)
from .forge import fetch_parallel, forge_releases


def scrape_custom(pkg_name: str, entry: dict, target_version: str = "") -> dict | None:
    """Dispatch to custom parser based on entry['parser'] field."""
    parser = entry.get("parser", "")
    if parser in ("gitlab", "forgejo"):
        host = entry.get("host", "")
        repo = entry.get("repo", "")
        if host and repo:
            return forge_releases(host, repo, pkg_name, target_version, forge=parser)
        return None

    url = entry.get("url", "")

    # Firefox/Thunderbird use Mozilla's JSON API instead of scraping `url`
    if parser == "mozilla":
        return _scrape_mozilla(url, pkg_name, target_version)

    if not url:
        return None

    body = http_get(url, timeout=16)
    if not body:
        dbg(f"[custom] {parser}: no answer from {url}")
        return None
    if parser == "text_file":
        # Detect markdown-formatted NEWS files even when mapped as plain text
        if looks_like_markdown_changelog(body):
            return scrape_github_raw_changelog(body)
        return scrape_text_file(body)
    if parser == "github_raw":
        return scrape_github_raw_changelog(body)
    if parser == "filezilla":
        return scrape_filezilla_changelog(body, url)
    # Unknown parser type
    return None


def _scrape_mozilla(index_url: str, pkg_name: str = "", target_version: str = "") -> dict | None:
    """Try the product-details JSON API first, then fall back to scraping the releases index."""
    # Determine Thunderbird-vs-Firefox from the package name, not the URL
    is_thunderbird = "thunderbird" in pkg_name.lower()
    prod = "thunderbird" if is_thunderbird else "firefox"
    base = "https://www.thunderbird.net" if is_thunderbird else "https://www.firefox.com"

    # The pacman/AUR "firefox" package tracks mainline releases
    is_esr = (not is_thunderbird) and "esr" in pkg_name.lower()

    # 1. Try product-details JSON
    pd = http_get_json(f"https://product-details.mozilla.org/1.0/{prod}.json")
    if not pd or not isinstance(pd, dict):
        dbg(f"[mozilla] product-details JSON: fetch/parse failed for {prod}")
    if pd and isinstance(pd, dict):
        releases = pd.get("releases", {})
        pool = [
            (k, v)
            for k, v in releases.items()
            if isinstance(v, dict)
            and v.get("date")
            and v.get("category") in ("major", "stability", "esr")
        ]
        pool = [(k, v) for k, v in pool if ("esr" in k.lower()) == is_esr]
        items = sorted(pool, key=lambda x: x[1].get("date", ""), reverse=True)[:5]
        # Prefer the exact target version's own entry when it's known
        stripped_target = strip_pacman_epoch_pkgrel(target_version) if target_version else ""
        target_key = f"{prod}-{stripped_target}" if stripped_target else ""
        if target_key and target_key in releases and not any(k == target_key for k, _ in items):
            dbg(
                f"[mozilla] target version {stripped_target!r} not in the "
                f"top-N-by-date window — adding it explicitly"
            )
            items = [(target_key, releases[target_key]), *items]
            items = items[: max_versions()]
        if not items:
            dbg(
                f"[mozilla] product-details JSON: fetched OK but 0 matching "
                f"releases (got {len(releases)} raw entries, is_esr={is_esr})"
            )
        if items:
            top_cat = releases.get(items[0][0], {}).get("category")
            dbg(
                f"[mozilla] product-details JSON: top candidate "
                f"{items[0][1].get('version')} ({items[0][1].get('date')}) "
                f"key={items[0][0]!r} category={top_cat!r} "
                f"pkg_name={pkg_name!r} target_version={target_version!r} "
                f"is_esr={is_esr}"
            )
            dbg(
                "[mozilla] full candidate pool: "
                + ", ".join(
                    f"{k}(cat={v.get('category')!r},date={v.get('date')})" for k, v in items
                )
            )
            if stripped_target:
                exact = releases.get(target_key)
                dbg(
                    f"[mozilla] exact key {target_key!r} in dataset: "
                    f"{exact if exact else 'NOT FOUND'}"
                )
            note_urls = [
                f"{base}/en-US/{prod}/{v.get('version', k)}/releasenotes/" for k, v in items
            ]
            pages = fetch_parallel(note_urls, timeout=12)
            fetched = sum(1 for u in note_urls if pages.get(u))
            dbg(f"[mozilla] release notes pages: fetched {fetched}/{len(note_urls)}")
            versions = []
            for (k, info), note_url in zip(items, note_urls, strict=False):
                ver = str(info.get("version", k))
                date = str(info.get("date", ""))[:10]
                notes = pages.get(note_url) or ""
                changes = parse_mozilla_notes(notes)
                if not changes:
                    dbg(
                        f"[mozilla] {ver}: page fetched but parser found "
                        f"0 change entries (page len={len(notes)})"
                    )
                versions.append(
                    {
                        "version": ver,
                        "date": date,
                        "changes": changes[: max_lines()] or [f"Release {ver}"],
                    }
                )
            if versions:
                return {"versions": versions, "source": "Mozilla product-details + release notes"}

    # 2. Scrape the releases index page (fetched only now: the JSON API did not work out)
    body = http_get(index_url, timeout=16) if index_url else ""
    dbg(f"[mozilla] falling back to index-page scrape (page length {len(body or '')})")
    clean = strip_noise_blocks(body or "")
    ver_links = list(
        dict.fromkeys(re.findall(rf"/{prod}/([\d]+\.[\d.]+(?:esr)?)/releasenotes/", clean))
    )[:5]

    if not ver_links:
        ver_links = list(dict.fromkeys(re.findall(r">([\d]+\.[\d]+(?:\.[\d]+)?(?:esr)?)<", clean)))[
            :5
        ]

    if not ver_links:
        dbg("[mozilla] index-page scrape: no version links found either — giving up")
        return None

    note_urls = [f"{base}/en-US/{prod}/{v}/releasenotes/" for v in ver_links]
    pages = fetch_parallel(note_urls, timeout=12)
    versions = []
    for ver, note_url in zip(ver_links, note_urls, strict=False):
        notes = pages.get(note_url) or ""
        changes = parse_mozilla_notes(notes)
        versions.append(
            {"version": ver, "date": "", "changes": changes[: max_lines()] or [f"Release {ver}"]}
        )
    return {"versions": versions, "source": "Mozilla release notes"} if versions else None


def generic_release_page_scraper(url: str) -> dict | None:
    """Best-effort, site-agnostic scraper for arbitrary "release notes" pages."""
    body = http_get(url, timeout=14)
    if not body:
        return None
    clean = strip_noise_blocks(body)

    versions = scrape_headings_for_versions(clean)
    # One heading for the whole series
    refine = []
    if versions:
        alt = scrape_bold_or_dt_for_versions(clean)
        if (
            len(alt) > len(versions)
            and has_meaningful_entry(alt)
            and any(a["version"].startswith(h["version"] + ".") for h in versions for a in alt)
        ):
            refine = alt
    if refine:
        versions = refine
    if not has_meaningful_entry(versions):
        alt = scrape_bold_or_dt_for_versions(clean)
        if has_meaningful_entry(alt):
            versions = alt
    if not has_meaningful_entry(versions):
        alt = scrape_table_rows_for_versions(clean)
        if has_meaningful_entry(alt):
            versions = alt

    if has_meaningful_entry(versions):
        versions.sort(key=lambda v: tag_selection_key(v.get("version", "")), reverse=True)
        return {
            "versions": versions[: max_versions(8)],
            "source": f"Release notes (auto-detected) — {url}",
        }

    # index of links to per-version pages
    index_links = scrape_index_links_for_versions(clean)
    if len(index_links) < GENERIC_MIN_ENTRIES:
        return None

    # Try two candidates for "the newest"
    by_doc_order = index_links[0]
    by_version = max(index_links, key=lambda t: tag_selection_key(t[0]))
    for newest_ver, newest_href in dict.fromkeys([by_doc_order, by_version]):
        sub_url = urllib.parse.urljoin(url, newest_href)
        if sub_url == url:
            continue
        sub_body = http_get(sub_url, timeout=14)
        if not sub_body:
            continue
        sub_clean = strip_noise_blocks(sub_body)
        sub_versions = scrape_headings_for_versions(sub_clean)
        if not has_meaningful_entry(sub_versions):
            # The whole subpage IS the notes for this one version
            changes = extract_generic_block_changes(sub_clean)
            if changes:
                sub_versions = [{"version": newest_ver, "date": "", "changes": changes}]
        if has_meaningful_entry(sub_versions):
            sub_versions.sort(key=lambda v: tag_selection_key(v.get("version", "")), reverse=True)
            return {
                "versions": sub_versions[: max_versions(8)],
                "source": f"Release notes (auto-detected, followed index link) — {sub_url}",
            }
    return None
