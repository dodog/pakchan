"""Reading release notes out of the HTML of arbitrary release pages."""

import re

from ..config import max_lines
from .parsers import GENERIC_DATE_RE, is_meaningful_changelog, normalize_date_str, strip_html

_GENERIC_HEADING_RE = re.compile(r"<(h[1-4])[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL)

_GENERIC_VERSION_IN_TEXT_RE = re.compile(
    r"\b(?:version\s+|release\s+|v\.?)?(\d{1,4}(?:\.\d{1,4}){1,3})\b", re.IGNORECASE
)


GENERIC_MIN_ENTRIES = 2  # need at least this many plausible sections to trust the result


def extract_generic_block_changes(block_html: str) -> list[str]:
    """Pull descriptive lines from the HTML between one version heading and the next."""
    items = re.findall(r"<li[^>]*>(.*?)</li>", block_html, re.DOTALL)
    if items:
        changes = [strip_html(i).strip() for i in items]
    else:
        paras = re.findall(r"<p[^>]*>(.*?)</p>", block_html, re.DOTALL)
        changes = [strip_html(p).strip() for p in paras]
    # Drop empty/junk fragments: CSS/JS leftovers, nav labels, etc.
    changes = [
        c
        for c in changes
        if 5 < len(c) < 400 and "{" not in c and "function(" not in c and len(c.split()) >= 2
    ]
    return changes[: max_lines()]


_HEADING_NOT_RELEASE_RE = re.compile(
    r"\b(?:pending\s+removal|porting\s+to|removals?\s+in|removed\s+in|deprecated\s+in)\b",
    re.IGNORECASE,
)

_HIGHLIGHTS_HEADING_RE = re.compile(r"highlights|^summary\b", re.IGNORECASE)


def _block_in_order(block_html: str) -> list[str]:
    """Paragraphs and list items of a section in page order"""
    lines = []
    for tag, inner in re.findall(
        r"<(p|li)\b[^>]*>(.*?)</\1>", block_html, re.DOTALL | re.IGNORECASE
    ):
        text = re.sub(r"\s+", " ", strip_html(inner)).strip()
        if not 5 < len(text) < 400 or "{" in text or "function(" in text:
            continue
        if tag.lower() == "p" and text.endswith(":") and len(text) < 60:
            text = f"[{text[:-1].strip()}]"
        lines.append(text)
    return lines[: max_lines(30)]


def scrape_headings_for_versions(html_text: str) -> list[dict]:
    matches = list(_GENERIC_HEADING_RE.finditer(html_text))
    texts = [strip_html(m.group(2)).strip(" \u00b6") for m in matches]
    versions: list[dict] = []
    for i, m in enumerate(matches):
        heading_text = texts[i]
        if _HEADING_NOT_RELEASE_RE.search(heading_text):
            continue
        vm = _GENERIC_VERSION_IN_TEXT_RE.search(heading_text)
        if not vm:
            continue
        ver = vm.group(1)
        if any(v["version"] == ver and is_meaningful_changelog(v["changes"]) for v in versions):
            continue
        dm = GENERIC_DATE_RE.search(heading_text)
        date = normalize_date_str(dm.group(0)) if dm else ""
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(html_text)
        changes = extract_generic_block_changes(html_text[start:end])
        nxt = i + 1
        if nxt < len(matches) and _HIGHLIGHTS_HEADING_RE.search(texts[nxt]):
            stop = matches[nxt + 1].start() if nxt + 1 < len(matches) else len(html_text)
            highlights = _block_in_order(html_text[matches[nxt].end() : stop])
            if highlights:
                upd = re.search(
                    r"\bUpdate\s+\d+(?:\.\d+)+\s*:[^\n]{0,200}", strip_html(html_text[start:end])
                )
                changes = ([upd.group(0).strip()] if upd else []) + [f"[{texts[nxt]}]"] + highlights
        elif not changes:
            level = int(m.group(1)[1])
            j = i + 1
            while (
                j < len(matches)
                and int(matches[j].group(1)[1]) > level
                and not _GENERIC_VERSION_IN_TEXT_RE.search(texts[j])
            ):
                j += 1
            if j > i + 1:
                stop = matches[j].start() if j < len(matches) else len(html_text)
                changes = _block_in_order(html_text[start:stop])
        versions.append({"version": ver, "date": date, "changes": changes or [f"Release {ver}"]})
    return versions


def scrape_bold_or_dt_for_versions(html_text: str) -> list[dict]:
    """Fallback: some changelog pages mark releases with bold text, not headings."""
    matches = list(
        re.finditer(r"<(b|strong|dt)[^>]*>(.*?)</\1>", html_text, re.IGNORECASE | re.DOTALL)
    )
    versions = []
    for i, m in enumerate(matches):
        text = strip_html(m.group(2))
        vm = _GENERIC_VERSION_IN_TEXT_RE.search(text)
        if not vm:
            continue
        ver = vm.group(1)
        dm = GENERIC_DATE_RE.search(text) or GENERIC_DATE_RE.search(
            strip_html(html_text[m.end() : m.end() + 120])
        )  # "(released September 22 2026)"
        date = normalize_date_str(dm.group(0)) if dm else ""
        start = m.end()
        nxt = next(
            (
                n
                for n in matches[i + 1 :]
                if _GENERIC_VERSION_IN_TEXT_RE.search(strip_html(n.group(2)))
            ),
            None,
        )
        end = nxt.start() if nxt else min(start + 4000, len(html_text))
        changes = extract_generic_block_changes(html_text[start:end])
        versions.append({"version": ver, "date": date, "changes": changes or [f"Release {ver}"]})
    return versions


def scrape_table_rows_for_versions(html_text: str) -> list[dict]:
    """Fallback: parse a simple table of releases (version/date/notes)."""
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, re.DOTALL | re.IGNORECASE)
    versions = []
    for row in rows:
        text = strip_html(row)
        vm = _GENERIC_VERSION_IN_TEXT_RE.search(text)
        if not vm:
            continue
        ver = vm.group(1)
        dm = GENERIC_DATE_RE.search(text)
        date = normalize_date_str(dm.group(0)) if dm else ""
        remainder = text.replace(vm.group(0), "", 1)
        if dm:
            remainder = remainder.replace(dm.group(0), "", 1)
        remainder = re.sub(r"\s+", " ", remainder).strip(" -–|\t")
        versions.append(
            {
                "version": ver,
                "date": date,
                "changes": [remainder] if len(remainder) > 3 else [f"Release {ver}"],
            }
        )
    return versions


def scrape_index_links_for_versions(html_text: str) -> list[tuple]:
    """Fallback: index pages that just link out to each version's own page."""
    hrefs = re.findall(
        r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html_text, re.DOTALL | re.IGNORECASE
    )
    candidates = []
    for href, text in hrefs:
        label = strip_html(text)
        vm = _GENERIC_VERSION_IN_TEXT_RE.search(label) or _GENERIC_VERSION_IN_TEXT_RE.search(href)
        if vm:
            candidates.append((vm.group(1), href))
    return candidates


def has_meaningful_entry(versions: list[dict]) -> bool:
    return any(is_meaningful_changelog(v.get("changes", [])) for v in versions)
