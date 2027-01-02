"""Turning HTML, Markdown and plain-text changelogs that are already in memory into entries."""

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime

from ..config import max_lines, max_versions
from ..util import dbg
from ..versions import sort_versions_newest_first


def release_description_to_changes(desc_html: str) -> list[str]:
    """Lines of an AppStream release description"""
    desc_html = limit_html(desc_html)
    items = re.findall(r"<li[^>]*>(.*?)</li>", desc_html, re.DOTALL)
    changes = (
        [strip_html(i).strip() for i in items if i.strip()]
        if items
        else [s.strip() for s in strip_html(desc_html).split("\n") if s.strip()]
    )
    return changes[:8]


def strip_html(text: str) -> str:
    text = re.sub(r"<li[^>]*>", "• ", text)
    text = re.sub(r"<br\s*/?>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


_TAG_META_RE = re.compile(r"^(tag|tagger|release|signed-off-by|co-authored-by)\b", re.I)
_BARE_VERSION_RE = re.compile(r"^(version\b|v\b)\s*\d", re.I)
_BARE_NUMBER_RE = re.compile(r"^\d+(?:[.\-]\d+)+$")


def _is_metadata_line(line: str) -> bool:
    """PGP signature blobs, tag metadata and bare version lines: never a change."""
    return bool(
        is_pgp_garbage(line)
        or _TAG_META_RE.match(line)
        or _BARE_VERSION_RE.match(line)
        or _BARE_NUMBER_RE.match(line)
    )


def _is_md_noise(line: str) -> bool:
    """Blank lines and metadata lines."""
    return not line or _is_metadata_line(line)


_HEADER_DATE_RE = re.compile(
    r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
    r"|\d{1,2}[ .-]+[A-Za-z]{3,9}\.?,?[ .-]+\d{4}"
    r"|[A-Za-z]{3,9}\.? +\d{1,2}(?:st|nd|rd|th)?,? +\d{4}"
)


def _header_rest_ok(rest: str) -> bool:
    rest = rest.strip().strip("()[]").strip()
    return (
        not rest or rest.upper() in ("TBD", "UNRELEASED") or bool(_HEADER_DATE_RE.fullmatch(rest))
    )


# English month names by hand: strptime's %b and %B follow the locale of the process, and GTK
# switches that to the user's language, so "Jan" would stop being read on a Slovak desktop
_MONTHS = {
    name: number
    for number, full in enumerate(
        (
            "january february march april may june "
            "july august september october november december"
        ).split(),
        1,
    )
    for name in (full, full[:3])
}


def _ymd(year: int, month: int, day: int) -> str:
    try:
        return datetime(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _header_date(rest: str) -> str:
    """YYYY-MM-DD from "14 Jan 2026", "30-Dec-2025", "2026-01-14"; "" when unknown."""
    rest = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", rest.strip().strip("()[]").strip())
    rest = re.sub(r"[.,\- ]+", " ", rest)
    rest = re.sub(r"\bSept\b", "Sep", rest, flags=re.I)
    if re.match(r"\d{4} \d{1,2} \d{1,2}$", rest):
        y, mo, d = rest.split()
        return f"{y}-{int(mo):02d}-{int(d):02d}"
    if m := re.fullmatch(r"(\d{1,2}) ([A-Za-z]+) (\d{4})", rest):
        day, month, year = m.groups()
    elif m := re.fullmatch(r"([A-Za-z]+) (\d{1,2}) (\d{4})", rest):
        month, day, year = m.groups()
    else:
        return ""
    number = _MONTHS.get(month.lower())
    return _ymd(int(year), number, int(day)) if number else ""


_MD_SUBHEADING_RE = re.compile(r"#{2,6}[ \t]+(.+)")


def parse_md_changelog(body: str) -> list[str]:
    changes = []
    cont = None  # index of the bullet an indented plain line continues
    for raw in body.splitlines():
        line = raw.strip()
        if _is_md_noise(line):
            continue
        if line.startswith(("- ", "* ", "+ ", "• ")):
            text = line[2:].strip()
            cont = None
            if text and not text.startswith("http"):
                if text.endswith(":") and len(text) < 60:
                    changes.append(f"[{text[:-1].strip()}]")
                else:
                    changes.append(text)
                    cont = len(changes) - 1
        elif raw[:1].isspace() and cont is not None and not line.startswith("#"):
            changes[cont] = f"{changes[cont]} {line}"[:400]
        elif (head := _MD_SUBHEADING_RE.match(line)) and len(changes) < 15:
            changes.append(f"[{head.group(1).strip()}]")
    if not changes and body:
        for line in body.splitlines():
            line = line.strip()
            if _is_md_noise(line):
                continue
            if not line.startswith("#") and not line.startswith("http"):
                changes.append(line)
            if len(changes) >= 4:
                break
    return changes


# A page can come from anywhere, and a tag that is never closed makes a regex such as
# <li>(.*?)</li> read on to the end of the page, once for every such tag: a hostile page of
# thousands of them freezes the window for minutes. Real release notes are far smaller than
# these limits, and the newest release is at the top, so only the start of a page is read.
MAX_HTML_CHARS = 100_000
MAX_HTML_TAGS = 2000


def limit_html(text: str) -> str:
    """The start of a page: at most MAX_HTML_CHARS characters and MAX_HTML_TAGS tags."""
    text = text[:MAX_HTML_CHARS]
    for count, tag in enumerate(re.finditer(r"<[A-Za-z/]", text), 1):
        if count > MAX_HTML_TAGS:
            return text[: tag.start()]
    return text


def _cut_blocks(text: str, tag: str) -> str:
    """The text without its <tag>...</tag> blocks: each runs from an opening tag to the first
    closing tag after it, and is replaced by a space."""
    opening = re.compile(rf"<{tag}\b", re.IGNORECASE)
    closing = re.compile(rf"</{tag}\s*>", re.IGNORECASE)
    parts, pos = [], 0
    while start := opening.search(text, pos):
        end = closing.search(text, start.end())
        if end is None:  # nothing after this tag can be closed either
            break
        parts.append(text[pos : start.start()])
        pos = end.end()
    parts.append(text[pos:])
    return " ".join(parts)


def strip_noise_blocks(html: str) -> str:
    """Remove <head>, <nav>, <header>, <footer>, <script>, <style> blocks, and keep only the
    start of a very long page (limit_html)."""
    for tag in ("head", "nav", "header", "footer", "script", "style", "svg", "noscript"):
        html = _cut_blocks(html, tag)
    return limit_html(html)


def scrape_text_file(body: str) -> dict | None:
    """Parse a plain-text changelog/release-notes file (no HTML at all)."""
    versions: list[dict] = []
    lines = body.splitlines()

    ver_header = re.compile(
        r"^(?!\s)"  # headers start in column 0
        r"(?:(?:(?:major|notable|noteworthy|important)\s+)?(?:changes|news|updates)\s+(?:in|for)\s+"
        r"|overview\s+of\s+(?:[\w-]+\s+){0,2}changes\s+in\s+|what\W?s\s+new\s+in\s+|new\s+in\s+)?"  # "Major changes in 1.2.0"
        r"(?:[A-Za-z][\wÀ-ž_-]*\s+){0,2}"  # optional short app name prefix
        r"(?:version|release|ver(?:zia)?|v\.?)?\s*"  # EN/SK version keyword
        r"[v=\[\-#*_\s]*"
        r"([\d]+\.[\d]+(?:\.[\d]+)?(?:\s*[\w]+)?)"  # version number
        r"\s*[=\]\-_]*"
        r"(?:\s*,?\s*[\(\[]?([\d]{4}[-./][\d]{2}[-./][\d]{2})[\)\]]?)?"  # optional date, may follow a comma
        r"(?:\s*\([^)]{0,40}\))?"  # optional note: "(stable version)"
        r"\s*$",
        re.IGNORECASE,
    )

    verzia_inline = re.compile(r"\bverzia\s+([\d]+(?:\.[\d]+)+)", re.IGNORECASE)
    colon_header = re.compile(  # "3.27.5: 14 Jan 2026", "3.27.6~dev: TBD"
        r"^(?!\s)(?:[A-Za-z][\w.+-]*\s+)?v?"
        r"(\d+\.\d+(?:\.\d+)*(?:[~-][A-Za-z]\w*)?)\s*:\s*(.{0,40})$"
    )

    current_ver = None
    current_date = ""
    current_changes: list[str] = []

    def _flush():
        if current_ver and current_changes:
            versions.append(
                {
                    "version": current_ver,
                    "date": current_date,
                    "changes": current_changes[: max_lines(60)],
                }
            )

    for line in lines:
        m = ver_header.match(line)
        cm = colon_header.match(line)
        if cm and _header_rest_ok(cm.group(2)):
            _flush()
            current_ver = cm.group(1)
            current_date = _header_date(cm.group(2))
            current_changes = []
            if len(versions) >= max_versions():
                break
            continue
        if not m and len(line.strip()) < 80:
            vm = verzia_inline.search(line)
            if vm:
                date_m = re.search(r"(\d{4}[-./]\d{2}[-./]\d{2})", line)
                _flush()
                current_ver = vm.group(1)
                current_date = (date_m.group(1) if date_m else "")[:10]
                current_changes = []
                if len(versions) >= max_versions():
                    break
                continue
        if m and m.group(1):
            _flush()
            current_ver = m.group(1).strip()
            current_date = (m.group(2) or "")[:10]
            current_changes = []
            if len(versions) >= max_versions():
                break
            continue

        if current_ver is None:
            continue

        stripped = line.strip()
        if not stripped or re.match(r"^[=\-_]{3,}$", stripped):
            continue

        if stripped[0] in ("-", "*", "+", "•", "·") and stripped[1:2] in (" ", "\t"):
            text = stripped[1:].strip()
            if text and len(text) > 3:
                current_changes.append(text)
        elif (line.startswith(("    ", "\t")) and len(stripped) > 5) or len(stripped) > 10:
            current_changes.append(stripped)

    _flush()
    return {"versions": versions, "source": "Plain-text release notes"} if versions else None


def looks_like_markdown_changelog(body: str) -> bool:
    """True if the file uses Markdown-style headings."""
    return bool(re.search(r"(?m)^#{1,3}[ \t]", body[:2000]))


_MD_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+[^\n]*$", re.MULTILINE)
# The version number must appear within the first few words of the heading
_VERSION_IN_HEADING_RE = re.compile(
    r"^#{1,3}[ \t]+(?:[A-Za-z][\w.+-]{0,20}[ \t]+){0,3}\[?v?(\d+\.\d[\d.]*(?:-[\w.]+)?)\]?"
)


def scrape_github_raw_changelog(body: str) -> dict | None:
    """Parse a raw CHANGELOG/RELEASE-NOTES/NEWS file (Markdown headings)."""
    headings = [
        (len(m.group(1)), m.group(0), m.start(), m.end()) for m in _MD_HEADING_RE.finditer(body)
    ]
    matches = [
        _VERSION_IN_HEADING_RE.match(line) if level <= 3 else None for level, line, *_ in headings
    ]
    versions = []
    for i, (level, line, _start, end) in enumerate(headings):
        vm = matches[i]
        if not vm:
            continue
        # A release runs up to the next release heading, or the next heading that is not lower
        # than its own. Lower ones (the "### Added" and "### Fixed" of Keep a Changelog) are
        # part of the release.
        stop = len(body)
        for j in range(i + 1, len(headings)):
            if matches[j] or headings[j][0] <= level:
                stop = headings[j][2]
                break
        ver = vm.group(1)
        dm = GENERIC_DATE_RE.search(line)
        date = normalize_date_str(dm.group(0)) if dm else ""
        changes = parse_md_changelog(body[end:stop])
        versions.append(
            {
                "version": ver,
                "date": date,
                "changes": changes[: max_lines(60)] or [f"Release {ver}"],
            }
        )
        if len(versions) >= max_versions():
            break
    if versions:
        return {"versions": versions, "source": "GitHub raw changelog"}
    # Fall back to plain-text parser for non-Markdown changelog formats
    return scrape_text_file(body)


def parse_mozilla_notes(html_text: str) -> list[str]:
    """Extract actual change entries from a Mozilla/Thunderbird release notes page."""
    if not html_text:
        return []

    # Step 1: Remove obvious noise blocks before any parsing
    clean = strip_noise_blocks(html_text)

    # Step 2: Try to find the main content area
    main_match = re.search(
        r"<(?:main|article)[^>]*>(.*?)</(?:main|article)>", clean, re.DOTALL | re.IGNORECASE
    )
    if not main_match:
        main_match = re.search(
            r'<div[^>]*class="[^"]*(?:notes|content|main|release)[^"]*"[^>]*>(.*?)</div>',
            clean,
            re.DOTALL | re.IGNORECASE,
        )
    body = main_match.group(1) if main_match else clean

    def _mozilla_text_ok(text: str) -> bool:
        if not text or len(text) < 15 or len(text) > 500:
            return False
        if re.match(
            r"^(?:Windows|Mac|macOS|Linux|Android|iOS|GTK\+?|GTK|Requires|Supported|Release)\b",
            text,
            re.IGNORECASE,
        ):
            return False
        if re.search(
            r"\b(?:Windows|Mac|macOS|Linux|GTK\+?|Android|iOS)\b.*\b(?:later|higher|minimum|requires|supported)\b",
            text,
            re.IGNORECASE,
        ):
            return False
        if re.match(r"^[\d\.]+\s+\d{4}-\d{2}-\d{2}$", text):
            return False
        return "Mozilla Public License" not in text

    changes = []

    # Step 3: Prefer actual Thunderbird/Mozilla note blocks first.
    note_texts = re.findall(
        r'<div[^>]*class=["\"][^"\"]*note-text[^"\"]*["\"][^>]*>(.*?)</div>',
        body,
        re.DOTALL | re.IGNORECASE,
    )
    for note_html in note_texts:
        for p in re.findall(r"<p[^>]*>(.*?)</p>", note_html, re.DOTALL | re.IGNORECASE):
            text = strip_html(p).strip()
            if _mozilla_text_ok(text) and text not in changes:
                changes.append(text)
    if changes:
        return changes[: max_lines(12)]

    # Step 4: Look for section headings + their list items
    sections = re.findall(
        r'<(?:section|div)[^>]*class="[^"]*'
        r'(?:new|fixed|changed|security|developer|enterprise)[^"]*"[^>]*>'
        r"(.*?)</(?:section|div)>",
        body,
        re.DOTALL | re.IGNORECASE,
    )

    if not sections:
        # Fallback: heading followed by <ul>
        sections = re.findall(
            r"<h[2-4][^>]*>(?:New|Fixed|Changed|Security|Developer|What.s New)"
            r"[^<]*</h[2-4]>\s*(.*?)(?=<h[2-4]|$)",
            body,
            re.DOTALL | re.IGNORECASE,
        )

    for section in sections:
        items = re.findall(r"<li[^>]*>(.*?)</li>", section, re.DOTALL)
        for item in items:
            text = strip_html(item).strip()
            if _mozilla_text_ok(text) and not re.search(r"fill:|behavior:|url\(", text):
                changes.append(text)

    if not changes:
        # Last resort: all <li> in main body, same quality filter
        items = re.findall(r"<li[^>]*>(.*?)</li>", body, re.DOTALL)
        for item in items:
            text = strip_html(item).strip()
            if _mozilla_text_ok(text) and not re.search(r"fill:|behavior:|url\(", text):
                changes.append(text)

    return changes[: max_lines(12)]


def _feed_summary_changes(summary: str) -> list[str]:
    """The changes in a feed entry's summary (XHTML): each list item, else each line of its
    paragraphs, else each line of the text."""
    lis = re.findall(r"<li[^>]*>(.*?)</li>", summary, re.DOTALL | re.IGNORECASE)
    if lis:
        pieces = [strip_html(li) for li in lis[:10]]
    else:
        paras = re.findall(r"<p[^>]*>(.*?)</p>", summary, re.DOTALL | re.IGNORECASE)
        texts = [strip_html(p) for p in paras[:6]] if paras else [strip_html(summary)]
        pieces = [line for text in texts for line in text.splitlines()]
    return [piece.strip() for piece in pieces if piece.strip()]


def _xml_name(tag: str) -> str:
    """The tag name without its namespace: '{http://www.w3.org/2005/Atom}entry' -> 'entry'."""
    return tag.rsplit("}", 1)[-1].lower()


def _inner_markup(el) -> str:
    """The content of a feed element as markup: its text (an HTML summary arrives as escaped text,
    which the XML parser has turned back into tags) followed by its child elements (XHTML)."""
    inner = "".join(ET.tostring(child, encoding="unicode") for child in el)
    inner = re.sub(r"<(/?)[\w.-]+:", r"<\1", inner)  # drop namespace prefixes (ns0:li -> li)
    inner = re.sub(r"\sxmlns(?::\w+)?=\"[^\"]*\"", "", inner)
    return (el.text or "") + inner


def _feed_date(raw: str) -> str:
    """YYYY-MM-DD from an Atom date (2026-09-03T10:00:00Z) or an RSS one (Thu, 03 Sep 2026 ...)."""
    date = normalize_date_str(raw)
    if date:
        return date
    try:
        return parsedate_to_datetime(raw).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return ""


def parse_feed_entries(body: str) -> list[dict] | None:
    """The entries of an Atom or RSS feed as {title, date, markup}; None if it is not a feed."""
    if "<!DOCTYPE" in body or "<!ENTITY" in body:  # no entity tricks
        return None
    try:
        root = ET.fromstring(body.strip())
    except ET.ParseError:
        return None
    if _xml_name(root.tag) not in ("feed", "rss", "rdf"):  # well-formed, but not a feed
        return None
    entries = []
    for el in root.iter():
        if _xml_name(el.tag) not in ("entry", "item"):
            continue
        fields = {_xml_name(child.tag): child for child in el}
        title = " ".join("".join(fields["title"].itertext()).split()) if "title" in fields else ""
        stamp = next(
            (fields[k] for k in ("updated", "published", "pubdate", "date") if k in fields), None
        )
        content = next(
            (fields[k] for k in ("summary", "content", "encoded", "description") if k in fields),
            None,
        )
        entries.append(
            {
                "title": title,
                "date": _feed_date((stamp.text or "").strip()) if stamp is not None else "",
                "markup": _inner_markup(content) if content is not None else "",
            }
        )
    return entries


_FZ_VERSION_RE = re.compile(r"\b(\d+(?:\.\d+)+(?:-(?:alpha|beta|rc)\d*)?)", re.IGNORECASE)


def scrape_filezilla_changelog(body: str, url: str) -> dict | None:
    """FileZilla's news feed (Atom or RSS), or its version page, into versions of the Client.

    The news feed has the Server releases and other news in it too, and the Server has its own
    version numbers (1.x). Only the Client releases are kept, newest first, final releases only:
    otherwise the top entry could be a Server release and look older than the installed Client."""
    if not body:
        return None
    entries = parse_feed_entries(body)
    if entries is not None:
        versions, skipped = [], {"Server": 0, "pre-release": 0, "not a release": 0}
        for entry in entries:
            title = entry["title"]
            vm = _FZ_VERSION_RE.search(title)
            if not vm:
                skipped["not a release"] += 1
            elif "server" in title.lower():
                skipped["Server"] += 1
            elif re.search(r"-(?:alpha|beta|rc)", vm.group(1), re.IGNORECASE):
                skipped["pre-release"] += 1
            else:
                changes = _feed_summary_changes(entry["markup"])
                versions.append(
                    {
                        "version": vm.group(1),
                        "date": entry["date"],
                        "changes": changes[: max_lines()] or [f"Release {vm.group(1)}"],
                    }
                )
        dbg(
            f"[filezilla] feed: {len(entries)} entries, {len(versions)} Client releases kept "
            f"(skipped: {skipped['Server']} Server, {skipped['pre-release']} pre-release, "
            f"{skipped['not a release']} other news)"
        )
        if not versions:
            return None
        sort_versions_newest_first(versions)
        return {"versions": versions[: max_versions()], "source": f"FileZilla feed — {url}"}

    dbg("[filezilla] the answer is not an Atom or RSS feed — reading it as a page")
    # Otherwise fall back to site scraping: look for list items or paragraphs
    body = limit_html(body)
    lis = re.findall(r"<li[^>]*>(.*?)</li>", body, re.DOTALL | re.IGNORECASE)
    if lis:
        # Use the first group of list items as a loose changelog
        changes = [strip_html(li).strip() for li in lis[:12] if strip_html(li).strip()]
        if changes:
            return {
                "versions": [{"version": "latest", "date": "", "changes": changes[: max_lines()]}],
                "source": f"FileZilla changelog page — {url}",
            }

    return None


GENERIC_DATE_RE = re.compile(
    r"(\d{4}[-/]\d{1,2}[-/]\d{1,2}"
    r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4})",
    re.IGNORECASE,
)


def normalize_date_str(raw: str) -> str:
    """YYYY-MM-DD from a date found in a heading, a table or a feed: "2026-01-14" (a time after it
    is ignored), "14 Jan 2026", "30-Dec-2025", "Jan 14, 2026", "Sept. 3rd, 2026"; "" if it is
    none of these."""
    raw = raw.strip()
    m = re.match(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", raw)
    if m:
        y, mo, d = m.groups()
        return f"{y}-{int(mo):02d}-{int(d):02d}"
    return _header_date(raw)


def html_notes_to_changes(html_text: str) -> list[str]:
    """Release notes as HTML"""
    html_text = limit_html(html_text)
    out: list[str] = []
    for m in re.finditer(
        r"<h[2-4][^>]*>(.*?)</h[2-4]>|<li[^>]*>(.*?)</li>", html_text, re.DOTALL | re.IGNORECASE
    ):
        if m.group(1) is not None:
            text = strip_html(m.group(1)).strip().rstrip(":")
            if text and len(out) < 15:
                out.append(f"[{text}]")
        else:
            text = strip_html(m.group(2)).strip()
            if text and not text.startswith("http"):
                out.append(text[:300])
    if all(c.startswith("[") for c in out):
        out = []
        for p in re.findall(r"<p[^>]*>(.*?)</p>", html_text, re.DOTALL | re.IGNORECASE):
            text = strip_html(p).strip()
            if text and not text.startswith("http"):
                out.append(text[:300])
            if len(out) >= 4:
                break
    return out[: max_lines()]


def is_meaningful_changelog(changes: list[str]) -> bool:
    """Detect if changelog content is actually meaningful or just boilerplate."""
    if not changes:
        return False
    # Consider a changelog meaningful only if at least one line looks descriptive
    for change in changes:
        if not change:
            continue
        # Skip URLs and obvious 'see X' fallbacks
        low = change.strip().lower()
        if low.startswith("http://") or low.startswith("https://"):
            continue
        if re.match(r"^see\s+https?://\S+\s+for\s+details\.?$", low):
            continue
        if is_noise_line(change):
            continue
        # Require a reasonably descriptive line (length + words)
        if len(change.strip()) >= 20 and len(change.split()) >= 3:
            return True
    return False


def is_pgp_garbage(text: str) -> bool:
    """Return True if a line looks like PGP signature noise or base64 blob."""
    t = text.strip()
    if not t:
        return False
    # Explicit PGP markers
    if re.search(r"BEGIN PGP|END PGP|Hash: SHA|Comment: ", t):
        return True
    # Long base64-only lines (PGP signature body — 60+ chars, only base64 chars)
    if len(t) > 40 and re.match(r"^[A-Za-z0-9+/=]{40,}$", t):
        return True
    # Common PGP base64 line prefixes (iQIZ, iHUE, iIQI, iQEz, etc.)
    return bool(re.match(r"^i[A-Z0-9]{3}[A-Z]", t) and len(t) > 30)


def is_noise_line(text: str) -> bool:
    """Return True if a single changelog line looks like noise (PGP, tag metadata, base64 blobs, or very short tokens)."""
    if not text:
        return True
    t = text.strip()
    if _is_metadata_line(t):
        return True
    # Lines that mention GnuPG/GPG or signatures are noise
    if re.search(r"\bgnupg\b|\bgpg\b|\bpgp\b|\bsignature\b", t, re.I):
        return True
    # Short base64-like fragments (6-40 chars) are usually noise
    if 6 <= len(t) <= 40 and re.match(r"^[A-Za-z0-9+/=]+$", t):
        return True
    # Very short single-word items are likely navigation/labels
    return bool(len(t.split()) < 2 or len(t) < 10)
