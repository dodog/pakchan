"""GitHub changelogs from the public releases feed (no API, so no 60-requests-per-hour limit),
and the API as the fallback."""

import tempfile
from xml.sax.saxutils import escape

from helpers import Checks, load_pakchan

pk = load_pakchan()
check = Checks()


def entry(tag, notes_html, updated="2026-03-04T10:00:00Z"):
    """One <entry> of a releases.atom feed (the notes are HTML, escaped inside the XML)."""
    return (
        f"<entry><id>tag:github.com,2008:Repository/1/{tag}</id><updated>{updated}</updated>"
        f'<link rel="alternate" type="text/html" href="https://github.com/o/r/releases/tag/{tag}"/>'
        f'<title>{tag}</title><content type="html">{escape(notes_html)}</content></entry>'
    )


def feed(*entries):
    return (
        '<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom">'
        + "".join(entries)
        + "</feed>"
    )


def lookup(feed_body, api=None):
    """_github_releases('o/r') with the feed and the API faked. Returns (result, requests, trace)."""
    calls = []
    pk.http_get = lambda url, timeout=14: (calls.append(("feed", url)), feed_body)[1]
    pk.http_get_json = lambda url, timeout=14: (calls.append(("api", url)), api)[1]
    pk.dbg_reset()
    return pk.github_releases("o/r", "r"), calls, pk.dbg_get()


NOTES = "<h3>New feature:</h3><ul><li>Folders are now sorted by size</li></ul><h3>Fixes</h3><ul><li>Fixed a crash</li></ul>"
REAL = feed(*[entry(f"v2.0.{i}", NOTES, f"2026-0{i + 1}-26T10:00:00Z") for i in range(8, -1, -1)])

# ---- the feed is used, and the API is not
result, calls, trace = lookup(REAL)
check(
    "feed: six newest releases, in feed order, tags turned into versions",
    result is not None
    and [v["version"] for v in result["versions"]]
    == ["2.0.8", "2.0.7", "2.0.6", "2.0.5", "2.0.4", "2.0.3"],
)
check(
    "feed: date, source label and notes (headings in brackets)",
    result["versions"][0]["date"] == "2026-09-26"
    and result["source"] == "GitHub Releases — o/r"
    and result["versions"][0]["changes"]
    == ["[New feature]", "Folders are now sorted by size", "[Fixes]", "Fixed a crash"],
)
check(
    "feed: only the feed URL is requested, never the API",
    calls == [("feed", "https://github.com/o/r/releases.atom")],
)
check(
    "feed: the trace says so",
    any("releases feed read" in ln and "no API request" in ln for ln in trace),
)

result, calls, trace = lookup(feed(entry("v7.3", "<p>Linux 7.3</p>"), entry("v7.2", "")))
check(
    "repository with only tags: tag message as the note, empty note -> 'Release x'",
    result["versions"][0] == {"version": "7.3", "date": "2026-03-04", "changes": ["Linux 7.3"]}
    and result["versions"][1]["changes"] == ["Release 7.2"],
)


# ---- parsing details
def parsed(*entries):
    return lookup(feed(*entries))[0]["versions"]


check(
    "HTML entities are decoded",
    parsed(entry("v1.0", "<p>Fish &amp; chips &lt;3</p>"))[0]["changes"] == ["Fish & chips <3"],
)
check(
    "list items kept, links reduced to their text, 'release-' prefix removed from the version",
    parsed(
        entry("release-2.5.1", '<ul><li>one</li><li><a href="http://x">two</a> items</li></ul>')
    )[0]
    == {"version": "2.5.1", "date": "2026-03-04", "changes": ["one", "two items"]},
)
check(
    "only headings in the notes: 'Release x'",
    parsed(entry("v1.0", "<h2>Added:</h2>"))[0]["changes"] == ["Release 1.0"],
)
check(
    "at most 6 releases",
    len(parsed(*[entry(f"v1.{i}", "<p>notes here</p>") for i in range(12)])) == 6,
)
check(
    "entries that are not a /releases/tag/ link are skipped",
    [
        v["version"]
        for v in parsed(
            '<entry><link href="https://github.com/o/r/pull/1"/></entry>',
            entry("v2.0", "<p>ok text</p>"),
        )
    ]
    == ["2.0"],
)
check("URL-encoded tags are decoded", parsed(entry("v%C3%A9-1.0", "<p>x y z</p>")) != [])
check(
    "very long lines are cut",
    len(parsed(entry("v1.0", "<p>" + "x" * 2000 + "</p>"))[0]["changes"][0]) <= 300,
)

# ---- the feed can't be used: the API (unchanged) is the fallback
API_RELEASES = [
    {
        "tag_name": "v1.2.3",
        "published_at": "2026-01-02T00:00:00Z",
        "body": "- fixed a crash on startup\n- added dark mode",
    }
]
API_RESULT = {
    "versions": [
        {
            "version": "1.2.3",
            "date": "2026-01-02",
            "changes": ["fixed a crash on startup", "added dark mode"],
        }
    ],
    "source": "GitHub Releases — o/r",
}
BAD_FEEDS = {
    "feed unreachable": None,
    "empty answer": "",
    "not XML": "<html>nope</html>",
    "DOCTYPE (refused)": '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><feed xmlns="http://www.w3.org/2005/Atom">'
    '<entry><link href="https://github.com/o/r/releases/tag/v9"/></entry></feed>',
    "feed without usable entries": '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>x</title></entry></feed>',
}
for name, body in BAD_FEEDS.items():
    result, calls, trace = lookup(body, API_RELEASES)
    check(
        f"{name}: falls back to the API",
        result == API_RESULT
        and calls[-1][0] == "api"
        and any("trying the API" in line for line in trace),
    )

pk.http_get = lambda url, timeout=14: None
answers = iter([[], [{"name": "v1.0"}, {"name": "v0.9"}]])
pk.http_get_json = lambda url, timeout=14: next(answers)
check(
    "API without releases: tags, as before",
    pk.github_releases("o/r", "r")
    == {
        "versions": [
            {"version": "1.0", "date": "", "changes": ["See GitHub for release notes."]},
            {"version": "0.9", "date": "", "changes": ["See GitHub for release notes."]},
        ],
        "source": "GitHub tags — o/r",
    },
)

# ---- only pre-releases: the feed is downloaded once and its entries are reused
# (it used to be downloaded again, for the same data, after the API had nothing either)
PRE_ONLY = feed(
    entry("v2.0.0-rc1", NOTES, "2026-03-02T10:00:00Z"),
    entry("v2.0.0-beta2", NOTES, "2026-02-02T10:00:00Z"),
)
result, calls, trace = lookup(PRE_ONLY, [])
check(
    "only pre-releases: they are shown, newest first, rather than nothing",
    result is not None
    and [v["version"] for v in result["versions"]] == ["2.0.0-rc1", "2.0.0-beta2"]
    and result["source"] == "GitHub Releases — o/r"
    and "_feed_full" not in result,
)
check(
    "only pre-releases: the feed is downloaded once, not twice",
    [kind for kind, _url in calls].count("feed") == 1,
)

# ---- the tags fallback is sorted: GitHub documents no order for that list
pk.http_get = lambda url, timeout=14: None
answers = iter([[], [{"name": "v0.9"}, {"name": "v1.10"}, {"name": "v2.0-rc1"}, {"name": "v1.9"}]])
pk.http_get_json = lambda url, timeout=14: next(answers)
result = pk.github_releases("o/r", "r")
check(
    "tags fallback: newest version first (1.10 above 1.9), a pre-release left out",
    [v["version"] for v in result["versions"]] == ["1.10", "1.9", "0.9"],
)

# ---- the whole lookup while api.github.com is paused after a rate limit
folder = tempfile.mkdtemp()
pk.CHANGELOG_DB, pk.CACHE_DIR = pk.Path(folder) / "cl.json", pk.Path(folder)
pk.MAPPINGS_LOADED = True
pk.local_appstream_releases = lambda name: None
pk.http_get = lambda url, timeout=14: REAL if url.endswith("/releases.atom") else None
pk.http_get_json = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the API must not be used"))
pk.reset_host_state()
pk._mark_host_down("api.github.com", 600, "rate limited (HTTP 403)", kind="ratelimit")
pk.CL_DB.clear()
package = pk.Package(
    name="orphycleaner",
    version="2.0.8-1",
    new_version="",
    description="",
    repo="aur",
    url="https://github.com/dodog/orphycleaner",
)
result = pk.fetch_changelog(package)
check(
    "package with a GitHub URL while the API is paused: real changelog",
    result["source"] == "GitHub Releases — dodog/orphycleaner"
    and result["versions"][0]["version"] == "2.0.8"
    and not result.get("_link_only"),
)
check(
    "...no 'request limit' note, nothing skipped, result cached",
    "_rate_limited" not in result
    and not any("skipped" in line for line in result["_debug"])
    and "aur:orphycleaner" in pk.CL_DB,
)
pk.KNOWN_GITHUB_REPOS = {"doublecmd-qt5": "doublecmd/doublecmd"}
pk.CL_DB.clear()
mapped = pk.fetch_changelog(
    pk.Package(
        name="doublecmd-qt5",
        version="1.2.9-1",
        new_version="",
        description="",
        repo="pacman",
        url="http://doublecmd.sourceforge.net/",
    )
)
check(
    "package from the GitHub mapping works without the API too",
    mapped["source"].startswith("GitHub Releases") and "_rate_limited" not in mapped,
)

check.finish()
