"""Changelog parsers, AppStream parsing, update detection, selection sorting and search-result packages."""

import os
import tempfile
import time
import types
from pathlib import Path
from typing import ClassVar

from helpers import Checks, load_pakchan

pk = load_pakchan()
check = Checks()

# ---- Markdown changelog parser
MD_CASES = [
    (
        "bullets with - * + •",
        "- fixed a crash on startup\n* added dark mode\n+ new option foo\n• bullet one",
        ["fixed a crash on startup", "added dark mode", "new option foo", "bullet one"],
    ),
    (
        "headings become [Heading]",
        "## Fixes\n### Added\n- thing one that was done\nPlain sentence about changes.",
        ["[Fixes]", "[Added]", "thing one that was done"],
    ),
    (
        "tag/version/release lines are noise",
        "Release v1.2.3\ntag v1.2.3\nTagger: Someone <a@b>\n1.2.3\nversion 3.1\n- real change here",
        ["real change here"],
    ),
    (
        "PGP signature blocks are noise",
        "-----BEGIN PGP SIGNATURE-----\n"
        + "A" * 50
        + "\nHash: SHA256\nPlain note after signature.",
        ["Plain note after signature."],
    ),
    (
        "no bullets: falls back to plain lines (not links or headings)",
        "- http://example.com\nsome plain line\nhttp://x.example\n# Title",
        ["- http://example.com", "some plain line"],
    ),
    ("empty", "", []),
]
for name, text, expected in MD_CASES:
    check(f"_parse_md_changelog: {name}", pk.parse_md_changelog(text) == expected)
NOISE = {
    "": True,
    "tag v1": True,
    "Release 2": True,
    "version 3.1": True,
    "1.2.3": True,
    "2.0-1": True,
    "Tagger: x": True,
    "-----BEGIN PGP SIGNATURE-----": True,
    "A" * 50: True,
    "release notes follow": True,
    "v2.0": False,
    "vim is nice": False,
    "- a change": False,
}
check(
    "_is_md_noise: " + ", ".join(f"{k[:12]!r}={v}" for k, v in NOISE.items()),
    all(pk._is_md_noise(k) is v for k, v in NOISE.items()),
)

# ---- plain-text NEWS (gpsd) and Markdown release notes with nested bullets (Electrum)
NEWS = (
    "3.27.6~dev: TBD\n\tAdd support for Oncore M12\n\t-l option added to gpsdctl\n\tAI bug reports from Mehtab\n\t   and more.\n\n"
    "3.27.5: 14 Jan 2026\n\tCorrectly bump API Version to 16.1\n\tcgps checks for matching API version.\n\n"
    "3.27.4: 30-Dec-2025\n\tBump API Version to 16.1\n\n"
    "3.27.3: 29-Dec-2025\n\tFix API major value.  3 not 0.\n"
)
got = {v["version"]: v for v in pk.scrape_text_file(NEWS)["versions"]}
check(
    "text NEWS: only the real headers start a version (not 'API Version to 16.1' lines)",
    list(got) == ["3.27.6~dev", "3.27.5", "3.27.4", "3.27.3"],
)
check(
    "text NEWS: dates like '14 Jan 2026' and '30-Dec-2025' are read, TBD gives none",
    got["3.27.5"]["date"] == "2026-01-14"
    and got["3.27.4"]["date"] == "2025-12-30"
    and got["3.27.6~dev"]["date"] == "",
)
check(
    "text NEWS: a line starting with '-l option' is kept whole, continuation lines stay",
    got["3.27.6~dev"]["changes"]
    == [
        "Add support for Oncore M12",
        "-l option added to gpsdctl",
        "AI bug reports from Mehtab",
        "and more.",
    ],
)
check(
    "text NEWS: every line of a version is kept (more than 10)",
    len(
        pk.scrape_text_file(
            "1.0: 2026-01-01\n" + "".join(f"\tchange number {i}\n" for i in range(30))
        )["versions"][0]["changes"]
    )
    == 30,
)
ELEC = (
    "# Release 4.7.2 (April 1, 2026)\n * General:\n   - changed: first thing (#1)\n   - changed: wrapped text that goes on\n"
    "     over a second line (#2)\n * Lightning:\n   - fix: a\n"
    "# Release 4.7.1 (Feb 26, 2026)\n * Qt GUI:\n   - fix: b\n"
)
ev = pk.scrape_github_raw_changelog(ELEC)["versions"]
check(
    "md release notes: section labels become [Heading], wrapped lines are joined",
    ev[0]["changes"]
    == [
        "[General]",
        "changed: first thing (#1)",
        "changed: wrapped text that goes on over a second line (#2)",
        "[Lightning]",
        "fix: a",
    ]
    and ev[1]["changes"] == ["[Qt GUI]", "fix: b"],
)
check(
    "md release notes: more than 10 lines per version are kept",
    len(
        pk.scrape_github_raw_changelog(
            "# Release 1.0 (May 1, 2026)\n" + "".join(f" * item {i}\n" for i in range(40))
        )["versions"][0]["changes"]
    )
    == 40,
)

# ---- version headings with a 'Release highlights' section (VS Code) / deprecation headings (Python what's new)
VSC = (
    "<h1>Visual Studio Code 1.143</h1><p>Welcome to the 1.143 release.</p>"
    '<p><strong>Update 1.143.1</strong>: The update addresses these <a href="y">issues</a>.</p>'
    "<h2>Release highlights</h2><p>This release makes the Copilot harness the default for new sessions.</p>"
    '<ul><li><a href="#a">Copilot harness by default</a>: The default for new sessions.</li>'
    '<li><a href="#b">Compare models (Preview)</a>: Run the same task with several models.</li></ul>'
    "<h2>Thank you</h2><ul><li>@someone: fix: a thing PR #1</li></ul>"
)
vs = pk.scrape_headings_for_versions(VSC)
check(
    "headings: 'Release highlights' after a version heading belong to it, with the Update line",
    len(vs) == 1
    and vs[0]["changes"][:3]
    == [
        "Update 1.143.1: The update addresses these issues.",
        "[Release highlights]",
        "This release makes the Copilot harness the default for new sessions.",
    ]
    and len(vs[0]["changes"]) == 5,
)
PYW = (
    "<h1>What's new in Python 3.15</h1><p>This article explains the new features in 3.15.</p>"
    "<h2>Summary &ndash; Release highlights</h2><p>Interpreter improvements:</p>"
    "<ul><li><p>PEP 661: Add sentinel built-in type</p></li></ul>"
    "<h3>Pending removal in Python 3.20</h3><ul><li>Something deprecated in this one.</li></ul>"
    "<h2>Porting to Python 3.15</h2><p>Changes that need porting here.</p>"
    "<h2>Notable changes in 3.15.2</h2><h3>ssl</h3><ul><li>Fixed a bug in the ssl handshake code.</li></ul>"
)
pv = {v["version"]: v for v in pk.scrape_headings_for_versions(PYW)}
check(
    "headings: 'Pending removal in 3.20' / 'Porting to 3.15' are not releases; sub-sections fill an empty version",
    sorted(pv) == ["3.15", "3.15.2"]
    and pv["3.15"]["changes"][1] == "[Interpreter improvements]"
    and pv["3.15.2"]["changes"] == ["Fixed a bug in the ssl handshake code."],
)

# ---- one series heading, releases in bold below it (VirtualBox changelog)
VB = (
    "<h1>Changelog for VirtualBox 7.2</h1><p>Intro text for this page.</p>"
    "<strong>VirtualBox 7.2.20</strong> (released September 22 2026)<br /><br />"
    "<ul><li>Linux Guest Additions: Fixed a regression with kernel 7.2 in vboxsf</li></ul>"
    "<strong>VirtualBox 7.2.18</strong> (released September 15 2026)<br /><br />"
    "<ul><li>GUI: Fixed the media selector dialog not showing all entries</li>"
    "<li><strong>Security</strong>: Updated OpenSSL to version 3.5.4 for security</li></ul>"
)
_real_http_get = pk.http_get
pk.http_get = lambda url, timeout=14: VB
vbr = pk.generic_release_page_scraper("https://x/y")["versions"]
pk.http_get = _real_http_get
check(
    "release page: releases in bold under one series heading are separate versions with dates",
    [(v["version"], v["date"], len(v["changes"])) for v in vbr]
    == [("7.2.20", "2026-09-22", 1), ("7.2.18", "2026-09-15", 2)],
)

# ---- settings, cache lifetime, limits
settings_mod = pk.core.config  # the settings file and its values live there now
_saved_db, _saved_settings = pk.CHANGELOG_DB, settings_mod._SETTINGS_FILE
pk.CHANGELOG_DB = pk.Path(tempfile.mkdtemp()) / "cl.json"
settings_mod._SETTINGS_FILE = pk.Path(tempfile.mkdtemp()) / "settings.json"


def fresh_settings():
    settings_mod._settings_data = None


fresh_settings()
check(
    "settings: defaults when there is no file",
    pk.get_setting("theme") == "system"
    and pk.get_setting("cache_days") == 7
    and pk.get_setting("source_aur") is True
    and pk.get_setting("max_versions") == 0,
)
pk.set_setting("theme", "dark")
pk.set_setting("cache_days", 14)
pk.set_setting("source_snap", False)
fresh_settings()
check(
    "settings: saved choices are loaded back",
    pk.get_setting("theme") == "dark"
    and pk.get_setting("cache_days") == 14
    and pk.get_setting("source_snap") is False,
)
pk.set_setting("theme", "purple")
pk.set_setting("cache_days", 0)
pk.set_setting("max_lines", True)
check(
    "settings: invalid values are ignored",
    pk.get_setting("theme") == "dark"
    and pk.get_setting("cache_days") == 14
    and pk.get_setting("max_lines") == 0,
)
settings_mod._SETTINGS_FILE.write_text(
    '{"theme": "purple", "cache_days": "x", "start_page": "snap", "bogus": 1}'
)
fresh_settings()
check(
    "settings: bad values in the file fall back to the defaults",
    pk.get_setting("theme") == "system"
    and pk.get_setting("cache_days") == 7
    and pk.get_setting("start_page") == "snap"
    and "bogus" not in pk._settings(),
)
check(
    "settings: a start page of a turned-off source falls back to Installed",
    (pk.set_setting("source_snap", False), pk.start_page())[1] == "installed",
)
pk.set_setting("source_snap", True)
check("settings: that start page is used again once the source is on", pk.start_page() == "snap")
settings_mod._SETTINGS_FILE.write_text("not json")
fresh_settings()
check("settings: a broken file gives the defaults", pk.get_setting("theme") == "system")

check(
    "limits: 0 means each source's own default",
    pk.max_versions() == 6
    and pk.max_versions(8) == 8
    and pk.max_lines() == 10
    and pk.max_lines(60) == 60,
)
pk.set_setting("max_versions", 3)
pk.set_setting("max_lines", 2)
check(
    "limits: a chosen number replaces every default",
    pk.max_versions(8) == 3 and pk.max_lines(60) == 2,
)
NOTES = "".join(
    f"# Release {i}.0\n * first thing {i}\n * second thing {i}\n * third thing {i}\n"
    for i in range(9, 3, -1)
)
got = pk.scrape_github_raw_changelog(NOTES)["versions"]
check(
    "limits: the scrapers stop at the chosen versions and lines",
    len(got) == 3 and all(len(v["changes"]) == 2 for v in got),
)
pk.set_setting("max_versions", 0)
pk.set_setting("max_lines", 0)

pk.cl_cache_set("pacman:aa", {"versions": []})
pk.CL_DB["pacman:old"] = {"versions": [], "_fetched_at": time.time() - 2 * 86400}
pk.set_setting("cache_days", 1)
check(
    "cache lifetime: an entry older than the setting is stale",
    pk.cl_cache_get("pacman:old").get("_stale") is True,
)
pk.CL_DB["pacman:old"].pop("_stale", None)
pk.set_setting("cache_days", 7)
check(
    "cache lifetime: ...and fresh when the setting is longer",
    not pk.cl_cache_get("pacman:old").get("_stale"),
)
pk.cl_db_flush(force=True)
check(
    "clear cache: returns the number dropped, empties memory and the file",
    pk.cl_cache_clear() == 2 and pk.CL_DB == {} and not pk.CHANGELOG_DB.exists(),
)
pk.CHANGELOG_DB = _saved_db
settings_mod._SETTINGS_FILE, settings_mod._settings_data = _saved_settings, None

# ---- source link for every kind of source, report / submit links
PK = types.SimpleNamespace
fp = PK(
    name="org.gimp.GIMP",
    url="https://www.gimp.org",
    repo="flatpak",
    version="3.0",
    new_version="3.2",
)
check(
    "source link: Flathub gets its store page",
    pk.resolve_source_url({"source": "Flathub AppStream metadata"}, fp)
    == "https://flathub.org/apps/org.gimp.GIMP",
)
check(
    "source link: Snap Store gets its store page",
    pk.resolve_source_url({"source": "Snap Store"}, PK(name="vlc", url="", repo="snap"))
    == "https://snapcraft.io/vlc",
)
check(
    "source link: a source without a link falls back to the homepage",
    pk.resolve_source_url({"source": "Plain-text release notes"}, fp) == "https://www.gimp.org",
)
check(
    "source link: unavailable has none, links already in the text are kept",
    pk.resolve_source_url({"source": "unavailable"}, fp) is None
    and pk.resolve_source_url({"source": "GitHub Releases — a/b"}, fp) == "https://github.com/a/b"
    and pk.resolve_source_url({"source": "Release page — https://x.org/n"}) == "https://x.org/n",
)
check(
    "missing changelog: placeholders and unavailable count, real notes and link-only pages do not",
    pk.changelog_missing(
        {"source": "unavailable", "versions": [{"changes": ["Changelog not found."]}]}
    )
    and pk.changelog_missing(
        {
            "source": "Flathub AppStream metadata",
            "versions": [{"changes": ["Release notes not available on Flathub."]}],
        }
    )
    and not pk.changelog_missing(
        {"source": "x", "versions": [{"changes": ["Fixed a crash when saving"]}]}
    )
    and not pk.changelog_missing({"source": "x", "_link_only": True, "versions": []}),
)
check(
    "submit link: the web form gets the package name only",
    pk.submit_source_url(fp) == "https://dodog.github.io/pakchan/web/?package=org.gimp.GIMP",
)
rep = pk.report_changelog_url(fp, {"source": "Flathub AppStream metadata"})
check(
    "report link: a pre-filled GitHub issue with package, versions and source",
    rep.startswith(
        "https://github.com/dodog/pakchan/issues/new?title=Wrong+changelog%3A+org.gimp.GIMP"
    )
    and "3.0+-%3E+3.2" in rep
    and "flathub.org%2Fapps%2Forg.gimp.GIMP" in rep,
)


# ---- release notes as HTML (GitHub feed)
HTML = "<h3>New feature:</h3><ul><li>One &amp; two</li><li><a href='http://x'>Link</a> text</li></ul><h3>Fixes</h3><ul><li>a fix</li></ul>"
check(
    "HTML notes: headings in [brackets], list items, entities and links cleaned",
    pk.html_notes_to_changes(HTML)
    == ["[New feature]", "One & two", "Link text", "[Fixes]", "a fix"],
)
check(
    "HTML notes without list items: the paragraphs",
    pk.html_notes_to_changes("<p>Only a paragraph here.</p><p>Second one.</p>")
    == ["Only a paragraph here.", "Second one."],
)
check(
    "HTML notes with only headings or nothing: empty",
    pk.html_notes_to_changes("<h2>Added:</h2>") == [] and pk.html_notes_to_changes("") == [],
)
check(
    "HTML notes: very long lines are cut at 300",
    len(pk.html_notes_to_changes("<ul><li>" + "y" * 400 + "</li></ul>")[0]) == 300,
)

# ---- update detection with a fake vercmp
log = tempfile.mktemp(prefix="vercmp-log-")
os.environ["FAKE_VERCMP_LOG"] = log
installed = {f"p{i}": "1.0" for i in range(40)}
available = {f"p{i}": ("2.0" if i % 2 == 0 else "1.0") for i in range(40)}
update_names = {f"p{i}" for i in range(0, 40, 2)}
check(
    "_updates_from_versions: the 20 packages that are newer",
    set(pk.updates_from_versions(available, installed)) == update_names,
)
open(log, "w").close()
first = pk.updates_from_versions(available, installed, stop_at_first=True)
check(
    "stop_at_first: one result after a single vercmp call",
    len(first) == 1 and len(Path(log).read_text().split()) == 1,
)
check(
    "equal versions are never an update (and never run vercmp)",
    pk.updates_from_versions({"a": "1.0"}, {"a": "1.0"}, stop_at_first=True) == {},
)
window = types.SimpleNamespace(
    all_packages=[
        types.SimpleNamespace(name="a", version="1.0", repo="pacman", installed=True),
        types.SimpleNamespace(name="aurpkg", version="1.0", repo="aur", installed=True),
    ],
    pacman_sync_full={"a": {"version": "2.0"}, "aurpkg": {"version": "9.0"}},
)


def has_pending():
    return pk.PakchanWindow._local_db_has_pending(window)


check("_local_db_has_pending: newer pacman version in the database", has_pending() is True)
window.pacman_sync_full = {"a": {"version": "1.0"}, "aurpkg": {"version": "9.0"}}
check("...not for equal versions, and AUR packages don't count", has_pending() is False)
window.pacman_sync_full = {}
check("...nor without database data", has_pending() is False)

# ---- AppStream release parsing
XMLS = [
    '<component><releases><release version="2.0" date="2026-03-04T10:00:00Z"><description><ul><li>One thing</li>'
    '<li>Two <b>things</b></li></ul></description></release><release version="1.9" date="2026-01-01"/></releases></component>',
    '<releases><release version="1.0"><description><p>Plain text only.</p><p>Second line.</p></description></release></releases>',
    '<releases><release date="2026-01-01"><description><p>no version</p></description></release><release version="0.5"/></releases>',
    "<releases>"
    + "".join(
        f'<release version="{i}.0" date="2026-0{i}-01"><description><ul><li>change {i}</li></ul>'
        "</description></release>"
        for i in range(1, 9)
    )
    + "</releases>",
    '<releases><release version="1.0"><description><ul>'
    + "".join(f"<li>item {i}</li>" for i in range(12))
    + "</ul></description></release></releases>",
]
parsed = [pk.appstream_releases_from_xml(x) for x in XMLS]
check(
    "AppStream: list items, release without notes -> 'Release x', date cut to 10 characters",
    parsed[0]
    == [
        {"version": "2.0", "date": "2026-03-04", "changes": ["One thing", "Two things"]},
        {"version": "1.9", "date": "2026-01-01", "changes": ["Release 1.9"]},
    ],
)
check(
    "AppStream: text lines when there are no list items",
    parsed[1] == [{"version": "1.0", "date": "", "changes": ["Plain text only.Second line."]}],
)
check(
    "AppStream: entries without a version are skipped",
    parsed[2] == [{"version": "0.5", "date": "", "changes": ["Release 0.5"]}],
)
check(
    "AppStream: at most 6 releases",
    [v["version"] for v in parsed[3]] == ["1.0", "2.0", "3.0", "4.0", "5.0", "6.0"],
)
check(
    "AppStream: at most 8 lines per release",
    parsed[4][0]["changes"] == [f"item {i}" for i in range(8)],
)
check(
    "AppStream: no <release> at all",
    pk.appstream_releases_from_xml("<components>none</components>") == []
    and pk.appstream_releases_from_xml("") == [],
)

folder = tempfile.mkdtemp()
os.makedirs(folder + "/metainfo")
os.makedirs(folder + "/appdata")
Path(folder + "/metainfo/org.example.foo.metainfo.xml").write_text(XMLS[0])
Path(folder + "/metainfo/org.example.nov.metainfo.xml").write_text(
    XMLS[2].replace('<release version="0.5"/>', "")
)
Path(folder + "/appdata/org.example.bar.appdata.xml").write_text(XMLS[1])


def local_appstream(name):
    real = pk.Path
    pk.Path = lambda *a: (
        real(folder + "/metainfo")
        if a == ("/usr/share/metainfo",)
        else real(folder + "/appdata")
        if a == ("/usr/share/appdata",)
        else real(*a)
    )
    try:
        return pk.local_appstream_releases(name)
    finally:
        pk.Path = real


check(
    "local metainfo: parsed and labelled with the file name",
    local_appstream("foo")
    == {"versions": parsed[0], "source": "Local AppStream metadata — org.example.foo.metainfo.xml"},
)
check("local appdata folder is searched too", local_appstream("bar")["versions"] == parsed[1])
check("a file with no usable release gives None", local_appstream("nov") is None)
check(
    "the package name must match a whole component of the file name",
    local_appstream("fo") is None and local_appstream("missing") is None,
)

# ---- Flatpak lookup: Flathub REST answer, then AppStream XML
REST = {
    "summary": "s",
    "project_urls": {"homepage": "https://h"},
    "releases": [
        {
            "version": "2.0",
            "date": "2026-03-04T10:00:00Z",
            "description": "<ul><li>a</li><li>b</li></ul>",
        },
        {"version": "1.0", "description": "plain text"},
        {"version": "0.9", "description": ""},
    ],
}
pk._check_mappings_first = lambda p: None
pk.upstream_changelog = lambda *a, **k: None


def flatpak(rest, xml):
    pk.http_get_json = lambda url, timeout=14: rest
    pk.http_get = lambda url, timeout=14: xml
    return pk.fetch_changelog_flatpak(
        pk.Package(name="org.x.Foo", version="1", new_version="", description="", repo="flatpak")
    )


SOURCE = "Flathub AppStream metadata"
check(
    "Flatpak: REST answer used (list items, plain text, empty -> 'Release x')",
    flatpak(REST, None)
    == {
        "versions": [
            {"version": "2.0", "date": "2026-03-04", "changes": ["a", "b"]},
            {"version": "1.0", "date": "", "changes": ["plain text"]},
            {"version": "0.9", "date": "", "changes": ["Release 0.9"]},
        ],
        "source": SOURCE,
    },
)
check(
    "Flatpak: empty REST answer -> the AppStream XML",
    flatpak({"releases": []}, XMLS[0]) == {"versions": parsed[0], "source": SOURCE},
)
check(
    "Flatpak: no REST answer -> the AppStream XML", flatpak(None, XMLS[3])["versions"] == parsed[3]
)
none = flatpak(None, None)
check(
    "Flatpak: nothing found -> says so",
    none["versions"][0]["changes"] == ["Release notes not available on Flathub."]
    and none["_manual_check_url"] is None,
)


# ---- Markdown changelogs where a release has sub-headings (Keep a Changelog)
KEEP_A_CHANGELOG = """# Changelog
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.10.7] - 2025-06-18

### Added
- pacdiff: add a new option to show the diff of all files before merging
- paccache: support a custom cache directory in the configuration file

### Fixed
- checkupdates: handle a locked database more gracefully than before

## [1.10.6] - 2024-10-06

### Changed
- pacsort: faster sorting for very large package lists

[Unreleased]: https://example.org/compare/v1.10.7...master
[1.10.7]: https://example.org/compare/v1.10.6...v1.10.7
"""
kac = pk.scrape_github_raw_changelog(KEEP_A_CHANGELOG)["versions"]
check(
    "markdown: Keep a Changelog - each release keeps its Added/Fixed/Changed sections",
    [(v["version"], v["date"]) for v in kac] == [("1.10.7", "2025-06-18"), ("1.10.6", "2024-10-06")]
    and kac[0]["changes"]
    == [
        "[Added]",
        "pacdiff: add a new option to show the diff of all files before merging",
        "paccache: support a custom cache directory in the configuration file",
        "[Fixed]",
        "checkupdates: handle a locked database more gracefully than before",
    ]
    and kac[1]["changes"] == ["[Changed]", "pacsort: faster sorting for very large package lists"],
)
check(
    "markdown: ... [Unreleased] is not a release, the link references at the end are not changes",
    all("Unreleased" not in v["version"] for v in kac)
    and not any("example.org" in c for v in kac for c in v["changes"]),
)
deeper = pk.scrape_github_raw_changelog(
    "### 1.2.0\n#### Added\n- the first thing that was added\n#### Fixed\n- the second thing\n"
    "### 1.1.0\n- old\n"
)["versions"]
check(
    "markdown: sub-headings of any depth become labels inside the release",
    deeper[0]["changes"]
    == ["[Added]", "the first thing that was added", "[Fixed]", "the second thing"]
    and deeper[1]["changes"] == ["old"],
)
mixed = pk.scrape_github_raw_changelog(
    "# 2.0.0\nThe big release\n- a headline change\n## 2.0.1\n- a small fix\n# 1.0.0\n- the start\n"
)["versions"]
check(
    "markdown: a release heading above another one does not swallow the lower one",
    [(v["version"], v["changes"]) for v in mixed]
    == [("2.0.0", ["a headline change"]), ("2.0.1", ["a small fix"]), ("1.0.0", ["the start"])],
)
plain = pk.scrape_github_raw_changelog(
    "## 1.0.0\n- one\n- two\n## Older releases\n- hidden\n## 0.9\n- three\n"
)["versions"]
check(
    "markdown: plain files are read as before, a heading that is not a release ends the block",
    [(v["version"], v["changes"]) for v in plain]
    == [("1.0.0", ["one", "two"]), ("0.9", ["three"])],
)


# ---- FileZilla's news feed: the Client releases only (the Server and other news are in it too)
def fz_atom_entry(title, date, items):
    lis = "".join(f"<li>{i}</li>" for i in items)
    return (
        f"<entry><title>{title}</title><updated>{date}T10:00:00Z</updated>"
        f'<summary type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml"><ul>{lis}</ul></div>'
        "</summary></entry>"
    )


FZ_ATOM = (
    '<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">'
    "<title>FileZilla News</title>"
    + fz_atom_entry("FileZilla Server 1.13.0-beta1 released", "2026-10-26", ["Server option"])
    + fz_atom_entry("FileZilla Client 3.70.5 released", "2026-07-01", ["Updated libfilezilla"])
    + fz_atom_entry("Security Advisory", "2026-08-01", ["Not a release at all"])
    + fz_atom_entry("FileZilla Server 1.12.6 released", "2026-05-05", ["Server path fix"])
    + fz_atom_entry("FileZilla Client 3.70.6-rc1 released", "2026-08-20", ["Candidate"])
    + fz_atom_entry(
        "FileZilla Client 3.70.6 released", "2026-09-03", ["Fixed a crash", "Faster &amp; safer"]
    )
    + "</feed>"
)
pk.dbg_reset()
fz = pk.scrape_filezilla_changelog(FZ_ATOM, "https://filezilla-project.org/newsfeed.php")
check(
    "FileZilla feed: only Client releases, final ones, newest first, whatever the feed order",
    [(v["version"], v["date"]) for v in fz["versions"]]
    == [("3.70.6", "2026-09-03"), ("3.70.5", "2026-07-01")],
)
check(
    "FileZilla feed: the changes come from the entry's XHTML list",
    fz["versions"][0]["changes"] == ["Fixed a crash", "Faster & safer"]
    and fz["source"] == "FileZilla feed — https://filezilla-project.org/newsfeed.php",
)
check(
    "FileZilla feed: the top entry is a Client release, so the sanity check against the installed"
    " version passes (a Server 1.x on top used to make it fail)",
    pk.target_version_satisfied(fz["versions"], "3.70.6-1") is True,
)
check(
    "FileZilla feed: the trace counts what was kept and what was skipped",
    any(
        "6 entries, 2 Client releases kept (skipped: 2 Server, 1 pre-release, 1 other news)" in ln
        for ln in pk.dbg_get()
    ),
)
FZ_RSS = (
    '<?xml version="1.0"?><rss version="2.0"><channel><title>FileZilla News</title>'
    "<item><title>FileZilla Server 1.12.6 released</title>"
    "<pubDate>Tue, 05 May 2026 10:00:00 +0000</pubDate><description>Server</description></item>"
    "<item><title>FileZilla Client 3.70.6 released</title>"
    "<pubDate>Thu, 03 Sep 2026 10:00:00 +0000</pubDate>"
    "<description>&lt;ul&gt;&lt;li&gt;Fixed a crash&lt;/li&gt;&lt;li&gt;New icons&lt;/li&gt;&lt;/ul&gt;"
    "</description></item></channel></rss>"
)
fz = pk.scrape_filezilla_changelog(FZ_RSS, "u")
check(
    "FileZilla feed: an RSS feed works too (items, RFC 822 dates, HTML in the description)",
    [(v["version"], v["date"], v["changes"]) for v in fz["versions"]]
    == [("3.70.6", "2026-09-03", ["Fixed a crash", "New icons"])],
)
FZ_HTML = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>FileZilla Client 3.70.6 released'
    '</title><updated>2026-09-03T00:00:00Z</updated><content type="html"><![CDATA[<p>Fixed a crash'
    "</p><p>New icons</p>]]></content></entry></feed>"
)
check(
    "FileZilla feed: an HTML content element (CDATA) gives one change per paragraph line",
    pk.scrape_filezilla_changelog(FZ_HTML, "u")["versions"][0]["changes"]
    == ["Fixed a crash", "New icons"],
)
check(
    "FileZilla feed: a release without any text still shows as a release",
    pk.scrape_filezilla_changelog(
        '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>FileZilla Client 3.1.0 released'
        "</title></entry></feed>",
        "u",
    )["versions"][0]["changes"]
    == ["Release 3.1.0"],
)
check(
    "FileZilla feed: nothing that is a Client release -> nothing",
    pk.scrape_filezilla_changelog(
        fz_atom_entry("FileZilla Server 1.12.6 released", "2026-05-05", ["x"]).join(
            ['<feed xmlns="http://www.w3.org/2005/Atom">', "</feed>"]
        ),
        "u",
    )
    is None,
)
check(
    "FileZilla feed: entity declarations are refused, a bot-protection page gives nothing",
    pk.scrape_filezilla_changelog('<!DOCTYPE x [<!ENTITY a "b">]><feed></feed>', "u") is None
    and pk.scrape_filezilla_changelog(
        "<!doctype html><html><body>Making sure you're not a bot! Protected by Anubis</body></html>",
        "u",
    )
    is None,
)
page = pk.scrape_filezilla_changelog(
    "<html><ul><li>Fixed a crash</li><li>New icons</li></ul></html>", "u"
)
check(
    "FileZilla page (not a feed): its list items as one loose entry, as before",
    page["versions"][0]["changes"] == ["Fixed a crash", "New icons"]
    and page["source"] == "FileZilla changelog page — u",
)

# ---- dates found in headings, tables and feeds
dates = {
    "2026-01-14": "2026-01-14",
    "2026/1/4": "2026-01-04",
    "2025-06-18T10:00:00Z": "2025-06-18",  # a time after the date is ignored
    "14 Jan 2026": "2026-01-14",
    "30-Dec-2025": "2025-12-30",
    "Jan 14, 2026": "2026-01-14",
    "September 22, 2026": "2026-09-22",
    "Sep. 22, 2026": "2026-09-22",  # used to come out as "Sep. 22, 2"
    "Sept. 3rd, 2026": "2026-09-03",
    "sometime in spring": "",  # not a date: nothing, not its first ten characters
    "": "",
}
wrong = {raw: got for raw, want in dates.items() if (got := pk.normalize_date_str(raw)) != want}
check(
    "dates: every shape gives YYYY-MM-DD, anything else gives nothing"
    + (f" - {wrong}" if wrong else ""),
    not wrong,
)

# ---- lines that are never a change: signatures, tag metadata, bare versions
check(
    "metadata lines: tag headers, sign-offs, signatures, bare versions are noise, real text is not",
    all(
        pk.is_noise_line(t)
        for t in (
            "Signed-off-by: A <a@b.c>",
            "Co-authored-by: B",
            "tagger Joe Doe <joe@example.org>",
            "Release 1.2.3",
            "v2",
            "1.2.3",
            "-----BEGIN PGP SIGNATURE-----",
        )
    )
    and not pk.is_noise_line("Fix the crash on startup of the application"),
)
check(
    "markdown fallback lines: sign-offs and tag headers are skipped like the other metadata",
    pk.parse_md_changelog(
        "Signed-off-by: A <a@b.c>\nCo-authored-by: B\ntagger Joe\nFixed the crash on startup\n"
    )
    == ["Fixed the crash on startup"],
)

# ---- the lines of a feed entry's summary
check(
    "feed summary: list items, one change each",
    pk._feed_summary_changes("<ul><li>One thing</li><li>Two <b>things</b></li></ul>")
    == ["One thing", "Two things"],
)
check(
    "feed summary: without a list, the lines of the paragraphs",
    pk._feed_summary_changes("<p>First line\nsecond line</p><p>Third</p>")
    == ["First line", "second line", "Third"],
)
check(
    "feed summary: without either, the lines of the text; nothing -> nothing",
    pk._feed_summary_changes("Plain\n\nlines here") == ["Plain", "lines here"]
    and pk._feed_summary_changes("  ") == [],
)

# ---- installed Flatpak versions: the version, or the branch when an app declares none
real_run = pk.run
asked = []


def fake_flatpak_list(out, rc=0):
    def run(cmd, timeout=30):
        asked.append(cmd)
        return out, "", rc

    return run


pk.run = fake_flatpak_list(
    "com.github.tchx84.Flatseal\t2.4.1\tstable\n"
    "org.localsend.localsend_app\t1.18.2\tstable\n"
    "com.example.NoVersion\t\tbeta\n"  # an app that declares no version
    "com.github.tchx84.Flatseal\t9.9\tstable\n"  # the same app in a second installation
    "not-an-id\t1\tstable\n"
)
check(
    "flatpak versions: the version column, or the branch for an app without a version",
    pk.installed_flatpak_versions()
    == {
        "com.github.tchx84.Flatseal": "2.4.1",
        "org.localsend.localsend_app": "1.18.2",
        "com.example.NoVersion": "beta",
    },
)
check(
    "flatpak versions: only apps are asked for (no runtimes), with the branch column",
    asked[-1] == ["flatpak", "list", "--app", "--columns=application,version,branch"],
)
pk.run = fake_flatpak_list("", rc=1)
check("flatpak versions: flatpak failing gives no versions", pk.installed_flatpak_versions() == {})
pk.run = real_run

deploy = Path(tempfile.mkdtemp(prefix="pakchan-flatpak-"))
(deploy / "x86_64" / "stable" / "abc123").mkdir(parents=True)
(deploy / "current").symlink_to("x86_64/stable")
check(
    "flatpak fallback: the branch comes from the current link, not the first folder name",
    pk._flatpak_installed_version(deploy) == "stable",
)
(deploy / "current").unlink()
check(
    "flatpak fallback: without the link the branch is found under the architecture folder",
    pk._flatpak_installed_version(deploy) == "stable",
)
check(
    "flatpak fallback: the version flatpak reported wins",
    pk._flatpak_installed_version(deploy, "2.4.1") == "2.4.1",
)
empty = Path(tempfile.mkdtemp(prefix="pakchan-flatpak-"))
check(
    "flatpak fallback: nothing readable -> 'installed'",
    pk._flatpak_installed_version(empty) == "installed",
)


# ---- sorting the checked packages
def P(**k):
    return types.SimpleNamespace(
        **{**{"installed": True, "marked_remove": False, "checked": True, "name": "p"}, **k}
    )


COMBOS = {  # name: (packages, installs, removals, updates, button label)
    "nothing": ([], 0, 0, 0, "Update (0)"),
    "install": ([P(installed=False)], 1, 0, 0, "Install (1)"),
    "update": ([P()], 0, 0, 1, "Update (1)"),
    "remove": ([P(marked_remove=True)], 0, 1, 0, "Uninstall (1)"),
    "two removes": ([P(marked_remove=True), P(marked_remove=True)], 0, 2, 0, "Uninstall (2)"),
    "install + update": ([P(installed=False), P()], 1, 0, 1, "Apply (2)"),
    "install + remove": ([P(installed=False), P(marked_remove=True)], 1, 1, 0, "Apply (2)"),
    "update + remove": ([P(), P(marked_remove=True)], 0, 1, 1, "Apply (2)"),
    "all three": ([P(installed=False), P(), P(marked_remove=True)], 1, 1, 1, "Apply (3)"),
}
for name, (packages, n_install, n_remove, n_update, label) in COMBOS.items():
    sizes = tuple(len(group) for group in pk.classify_selection(packages))
    shown = pk.PakchanWindow._apply_btn_label(
        types.SimpleNamespace(_selectable_pool=lambda p=packages: p)
    )
    check(
        f"selection '{name}': {sizes} and button '{label}'",
        sizes == (n_install, n_remove, n_update) and shown == label,
    )

# ---- search-result packages ("available to install")
SYNC = {
    "foo": {
        "version": "1.0",
        "desc": "Foo tool",
        "license": "MIT",
        "url": "https://foo.example",
        "depends": "bar",
    },
    "foobar": {"version": "2.0", "desc": "foo bar"},
}
FLATPAK = [
    {"app_id": "org.x.Foo", "name": "Foo App", "desc": "d", "version": "3.1", "remote": "flathub"},
    {"app_id": "org.y.Foo", "name": "Foo Two", "desc": "", "version": "", "remote": "other"},
]
shop = types.SimpleNamespace(all_packages=[], pacman_sync_full=SYNC, _available_cache={})
for name in ("_available_pkg", "_available_from_info"):
    setattr(shop, name, types.MethodType(getattr(pk.PakchanWindow, name), shop))
pk.flatpak_search_cached = lambda q: FLATPAK  # the result is already in memory
pk.aur_search = lambda q, exclude, limit: [
    ("aurpkg", {"version": "9", "desc": "d", "license": "GPL", "url": "u", "depends": "x"})
]
pk._aur_infos = lambda names: {}
pacman_hits = pk.PakchanWindow._find_installable_matches(shop, "foo")
flatpak_hits = pk.PakchanWindow._find_installable_flatpak_matches(shop, "foo")
aur_hits = pk.PakchanWindow._find_installable_aur_matches(shop, "aur")
check(
    "pacman search: exact/prefix matches first, built from the database entry",
    [p.name for p in pacman_hits] == ["foo", "foobar"]
    and (
        pacman_hits[0].repo,
        pacman_hits[0].version,
        pacman_hits[0].new_version,
        pacman_hits[0].installed,
    )
    == ("pacman", "", "1.0", False)
    and (
        pacman_hits[0].description,
        pacman_hits[0].license,
        pacman_hits[0].url,
        pacman_hits[0].depends,
    )
    == ("Foo tool", "MIT", "https://foo.example", "bar"),
)
check(
    "flatpak search: remote, icon, display name and version kept",
    [(p.name, p.remote, p.icon_name, p.display_name, p.new_version) for p in flatpak_hits]
    == [
        ("org.x.Foo", "flathub", "org.x.Foo", "Foo App", "3.1"),
        ("org.y.Foo", "other", "org.y.Foo", "Foo Two", ""),
    ],
)
# Flatpak search results that are not in memory yet: no rows now, one background search
started = []
shop._start_flatpak_search = started.append
pk.flatpak_search_cached = lambda q: None
check(
    "flatpak search: nothing in memory yet -> no rows now, a background search is started",
    pk.PakchanWindow._find_installable_flatpak_matches(shop, "foo") == [] and started == ["foo"],
)
pk.flatpak_search_cached = lambda q: FLATPAK
started.clear()
check(
    "flatpak search: result in memory -> rows, no background search",
    len(pk.PakchanWindow._find_installable_flatpak_matches(shop, "foo")) == 2 and started == [],
)
_real_settings = pk.get_setting
pk.get_setting = lambda key: False if key == "source_flatpak" else _real_settings(key)
check(
    "flatpak search: the Flatpak source is turned off -> nothing, no search",
    pk.PakchanWindow._find_installable_flatpak_matches(shop, "foo") == [] and started == [],
)
pk.get_setting = _real_settings


class FakeThread:
    made: ClassVar[list] = []

    def __init__(self, target=None, daemon=None, **kw):
        FakeThread.made.append(target)

    def start(self):
        pass


_real_thread, _real_exists = pk.threading.Thread, pk.cmd_exists
pk.threading.Thread, pk.cmd_exists = FakeThread, lambda cmd: True
try:
    win = types.SimpleNamespace(_fp_searching=set(), _fp_done={})
    pk.PakchanWindow._start_flatpak_search(win, "foo")
    pk.PakchanWindow._start_flatpak_search(win, "foo")
    check(
        "background Flatpak search: the same query is not started twice at once",
        len(FakeThread.made) == 1 and win._fp_searching == {"foo"},
    )
    win._fp_searching.clear()
    win._fp_done["foo"] = pk.time.monotonic()
    pk.PakchanWindow._start_flatpak_search(win, "foo")
    check(
        "background Flatpak search: not repeated right after it found nothing usable",
        len(FakeThread.made) == 1,
    )
    win._fp_done["foo"] = pk.time.monotonic() - pk.FP_CACHE_TTL - 1
    pk.PakchanWindow._start_flatpak_search(win, "foo")
    check("background Flatpak search: tried again once the wait is over", len(FakeThread.made) == 2)
    pk.cmd_exists = lambda cmd: False
    pk.PakchanWindow._start_flatpak_search(win, "bar")
    check(
        "background Flatpak search: no flatpak command -> nothing started",
        len(FakeThread.made) == 2,
    )
finally:
    pk.threading.Thread, pk.cmd_exists = _real_thread, _real_exists

repopulated = []
win = types.SimpleNamespace(
    _fp_searching={"foo"},
    _fp_done={},
    search=types.SimpleNamespace(get_text=lambda: "Foo "),
    _populate_list=lambda: repopulated.append(1),
)
pk.PakchanWindow._flatpak_search_done(win, "foo")
check(
    "Flatpak search finished: bookkeeping updated and the list rebuilt while the query is on screen",
    win._fp_searching == set() and "foo" in win._fp_done and repopulated == [1],
)
win.search = types.SimpleNamespace(get_text=lambda: "something else")
pk.PakchanWindow._flatpak_search_done(win, "foo")
check(
    "Flatpak search finished: no rebuild when the user searched for something else",
    repopulated == [1],
)
check(
    "aur search: package from the index entry",
    [(p.name, p.repo, p.new_version, p.installed) for p in aur_hits]
    == [("aurpkg", "aur", "9", False)],
)
again = pk.PakchanWindow._find_installable_matches(shop, "foo")
check(
    "the same objects come back on the next search",
    all(a is b for a, b in zip(pacman_hits, again, strict=False)),
)
pacman_hits[0].checked = True
check(
    "...so a ticked checkbox survives rebuilding the list",
    pk.PakchanWindow._find_installable_matches(shop, "foo")[0].checked,
)
shop.all_packages = [types.SimpleNamespace(name="gimp")]
shop.pacman_sync_full = {"firefox": SYNC["foo"], "gimp": SYNC["foo"], "notpopular": SYNC["foo"]}
check(
    "popular picks: only listed, not installed, all from pacman",
    [(p.name, p.repo) for p in pk.PakchanWindow._popular_candidates(shop)]
    == [("firefox", "pacman")],
)

# ---- Hostile pages: unclosed tags must not make the scrapers slow
# A tag that is never closed used to make each <li>(.*?)</li> style regex read to the end of the
# page, once per tag: 12,000 unclosed tags took 2 to 11 seconds in each of 13 functions (and the
# window is frozen meanwhile). Pages are now cut to MAX_HTML_CHARS / MAX_HTML_TAGS first.


def on_cleaned_page(scraper):
    """The page goes through strip_noise_blocks first, as in the app."""
    return lambda text: scraper(pk.strip_noise_blocks(text))


HOSTILE = {
    "h3": "<h3 class=x>",
    "li": "<li>",
    "strong": "<strong>",
    "a": '<a href="x">',
    "script": "<script>",
    "note div": '<div class="note-text">',
}
SCRAPERS = {
    "html_notes_to_changes": pk.html_notes_to_changes,
    "parse_mozilla_notes": pk.parse_mozilla_notes,
    "release_description_to_changes": pk.release_description_to_changes,
    "strip_noise_blocks": pk.strip_noise_blocks,
    "scrape_headings_for_versions": on_cleaned_page(pk.scrape_headings_for_versions),
    "scrape_bold_or_dt_for_versions": on_cleaned_page(pk.scrape_bold_or_dt_for_versions),
    "scrape_index_links_for_versions": on_cleaned_page(pk.scrape_index_links_for_versions),
}
slowest = (0.0, "")
for page_name, tag in HOSTILE.items():
    page = tag * (1_000_000 // len(tag))
    for fn_name, fn in SCRAPERS.items():
        started = time.monotonic()
        fn(page)
        slowest = max(slowest, (time.monotonic() - started, f"{fn_name} on {page_name}"))
check(
    f"a 1 MB page of unclosed tags is read in under 3 s by every scraper (slowest: "
    f"{slowest[1]} {slowest[0]:.2f}s)",
    slowest[0] < 3,
)

long_page = "<li>first</li>" + "<li>x</li>" * 50_000
check(
    "limit_html: a long page is cut at the tag limit, and the start is kept",
    pk.limit_html(long_page).startswith("<li>first</li><li>x</li>")
    and pk.limit_html(long_page).count("<li>") <= pk.MAX_HTML_TAGS,
)
check(
    "limit_html: a normal page is untouched",
    pk.limit_html("<h2>1.0</h2><li>a</li>") == "<h2>1.0</h2><li>a</li>",
)
check(
    "limit_html: cut at the character limit too",
    len(pk.limit_html("x" * (pk.MAX_HTML_CHARS + 50))) == pk.MAX_HTML_CHARS,
)
page = (
    "<html><head><title>t</title><script>if(a<b){}</script></head>"
    "<body><nav>menu</nav><h2>1.0</h2></body></html>"
)
check(
    "strip_noise_blocks: removes head, script and nav, keeps the notes",
    "<h2>1.0</h2>" in pk.strip_noise_blocks(page)
    and not any(w in pk.strip_noise_blocks(page) for w in ("title", "if(a", "menu")),
)
check(
    "strip_noise_blocks: an unclosed block is left alone",
    pk.strip_noise_blocks("<nav>a<h2>1.0</h2>") == "<nav>a<h2>1.0</h2>",
)

# ---- Pre-releases sort just below the final version they lead up to
# 2.0-rc1 used to come out above 2.0 (its key was longer, so it compared as bigger), which put
# a release candidate on top of the changelog of the real release.


def newest_first(*versions):
    entries = [{"version": v, "date": ""} for v in versions]
    pk.sort_versions_newest_first(entries)
    return [e["version"] for e in entries]


check(
    "2.0-rc1 is older than 2.0",
    newest_first("2.0-rc1", "2.0", "1.9") == ["2.0", "2.0-rc1", "1.9"],
)
check(
    "... whatever order they come in",
    newest_first("1.9", "2.0", "2.0-rc1") == ["2.0", "2.0-rc1", "1.9"],
)
check(
    "a pre-release of the next version is newer than the last final one",
    newest_first("2.0", "2.0.1-beta2", "1.9") == ["2.0.1-beta2", "2.0", "1.9"],
)
check(
    "alpha < beta < rc < final",
    newest_first("2.0-alpha1", "2.0-rc1", "2.0", "2.0-beta2")
    == ["2.0", "2.0-rc1", "2.0-beta2", "2.0-alpha1"],
)
check(
    "final versions keep their normal order",
    newest_first("1.9", "1.10", "1.2", "2.0") == ["2.0", "1.10", "1.9", "1.2"],
)

check.finish()
