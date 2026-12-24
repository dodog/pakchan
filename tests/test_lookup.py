"""The whole changelog lookup for one package (mappings, AppStream, package URL, homepage scan,
link fallback) with every network source stubbed. Each case says what must be found and which
requests may be made."""

import copy
import tempfile
import time

from helpers import Checks, load_pakchan

pk = load_pakchan()
check = Checks()
folder = tempfile.mkdtemp()
pk.CHANGELOG_DB, pk.CACHE_DIR = pk.Path(folder) / "cl.json", pk.Path(folder)
pk.run = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no external process expected"))

GH = "https://github.com/"
HOME = "https://foo.example/"
APP_OK = {
    "versions": [{"version": "1.2.3", "date": "", "changes": ["appstream notes here"]}],
    "source": "Local AppStream metadata — x.xml",
}
APP_STALE = {
    "versions": [{"version": "1.0.0", "date": "", "changes": ["old appstream notes"]}],
    "source": "Local AppStream metadata — x.xml",
}


def hit(label):
    return {
        "versions": [
            {"version": "1.2.3", "date": "2026-01-01", "changes": [f"{label} did something useful"]}
        ],
        "source": f"stub {label}",
    }


def page(*hrefs):
    return "<html><body>" + "".join(f'<a href="{h}">x</a>' for h in hrefs) + "</body></html>"


def lookup(
    repo="pacman",
    pkg="foo",
    url="",
    version="1.2.3-1",
    new_version="",
    app=None,
    gh=None,
    forges=None,
    pages=None,
    mappings=None,
    aur_url=None,
):
    """Returns (result, requests). Requests are written as 'gh owner/repo', 'gitlab host repo target',
    'get URL' or 'aur_info name'."""
    calls = []
    mappings = mappings or {}
    pk.CL_DB.clear()
    pk.MAPPINGS_LOADED = True
    pk.KNOWN_GITHUB_REPOS = mappings.get("github", {})
    pk.KNOWN_GITLAB_REPOS = mappings.get("gitlab", {})
    pk.KNOWN_FORGEJO_REPOS = mappings.get("forgejo", {})
    pk.KNOWN_RELEASE_PAGES = mappings.get("release_pages", {})
    pk.KNOWN_CUSTOM = {}
    pk.github_releases = lambda r, name="", *a, **k: (
        calls.append(f"gh {r}"),
        copy.deepcopy((gh or {}).get(r)),
    )[1]
    pk.forge_releases = lambda host, r, name="", target="", forge="gitlab": (
        calls.append(f"{forge} {host} {r} {target}"),
        copy.deepcopy((forges or {}).get((forge, host, r))),
    )[1]
    pk.local_appstream_releases = lambda name: copy.deepcopy(app)
    pk.generic_release_page_scraper = lambda u: None
    pk.http_get = lambda u, timeout=14: (calls.append(f"get {u}"), (pages or {}).get(u))[1]
    pk.http_get_json = lambda u, timeout=14: None
    pk.aur_info = lambda name: (
        calls.append(f"aur_info {name}"),
        {"url": aur_url} if aur_url else None,
    )[1]
    package = pk.Package(
        name=pkg, version=version, new_version=new_version, description="", repo=repo, url=url
    )
    result = pk.fetch_changelog(package)
    return result, calls


def kind(result):
    if result.get("_link_only"):
        return "link"
    if result.get("source") == "unavailable":
        return "unavailable"
    if result.get("_version_mismatch") and "AppStream" in result["source"]:
        return "stale appstream"
    if result["source"].startswith("Local AppStream"):
        return "appstream"
    return result["source"]


GCR = "https://gitlab.gnome.org/GNOME/gcr"
GCR_KEY = ("gitlab", "gitlab.gnome.org", "GNOME/gcr")
GCR_CALL = "gitlab gitlab.gnome.org GNOME/gcr 1.2.3-1"
FOO_GH = {"owner/foo": hit("gh")}
HOME_PAGE = {HOME: page(GH + "owner/foo")}
CASES = [  # (what happens, arguments, kind of result, requests made)
    ("GitHub URL", {"url": GH + "owner/foo", "gh": FOO_GH}, "stub gh", ["gh owner/foo"]),
    (
        "GitHub URL ending in .git",
        {"url": GH + "owner/foo.git", "gh": FOO_GH},
        "stub gh",
        ["gh owner/foo"],
    ),
    (
        "GitHub URL without data: a link, and the repository is asked only once",
        {"url": GH + "owner/foo"},
        "link",
        ["gh owner/foo"],
    ),
    (
        "GitHub URL with an unrelated name and no data: nothing",
        {"url": GH + "other/bar"},
        "unavailable",
        ["gh other/bar"],
    ),
    (
        "GitHub URL with an unrelated name but data: used",
        {"url": GH + "other/bar", "gh": {"other/bar": hit("gh")}},
        "stub gh",
        ["gh other/bar"],
    ),
    (
        "gitlab.gnome.org URL",
        {"pkg": "gcr", "url": GCR, "forges": {GCR_KEY: hit("gl")}},
        "stub gl",
        [GCR_CALL],
    ),
    (
        "GitLab project in a subgroup",
        {
            "url": "https://gitlab.com/grp/sub/foo",
            "forges": {("gitlab", "gitlab.com", "grp/sub/foo"): hit("gl")},
        },
        "stub gl",
        ["gitlab gitlab.com grp/sub/foo 1.2.3-1"],
    ),
    (
        "GitLab project in a subgroup, linked to an old-style page of it",
        {
            "url": "https://gitlab.com/grp/sub/foo/issues",
            "forges": {("gitlab", "gitlab.com", "grp/sub/foo"): hit("gl")},
        },
        "stub gl",
        ["gitlab gitlab.com grp/sub/foo 1.2.3-1"],
    ),
    ("GitLab URL without data: a link", {"pkg": "gcr", "url": GCR}, "link", [GCR_CALL]),
    (
        "KDE GitLab URL",
        {
            "pkg": "dolphin",
            "url": "https://invent.kde.org/system/dolphin",
            "forges": {("gitlab", "invent.kde.org", "system/dolphin"): hit("kde")},
        },
        "stub kde",
        ["gitlab invent.kde.org system/dolphin 1.2.3-1"],
    ),
    (
        "Codeberg (Forgejo) URL",
        {
            "url": "https://codeberg.org/owner/foo",
            "forges": {("forgejo", "codeberg.org", "owner/foo"): hit("fj")},
        },
        "stub fj",
        ["forgejo codeberg.org owner/foo 1.2.3-1"],
    ),
    (
        "Codeberg URL without data: a link",
        {"url": "https://codeberg.org/owner/foo"},
        "link",
        ["forgejo codeberg.org owner/foo 1.2.3-1"],
    ),
    (
        "homepage links to GitHub",
        {"url": HOME, "pages": HOME_PAGE, "gh": FOO_GH},
        "stub gh",
        [f"get {HOME}", "gh owner/foo"],
    ),
    (
        "homepage links to GitHub, no data: a link",
        {"url": HOME, "pages": HOME_PAGE},
        "link",
        [f"get {HOME}", "gh owner/foo"],
    ),
    (
        "homepage links to a repository with an unrelated name",
        {"url": HOME, "pages": {HOME: page(GH + "x/unrelated")}, "gh": {"x/unrelated": hit("gh")}},
        "unavailable",
        [f"get {HOME}"],
    ),
    (
        "homepage links to GitLab (/-/issues stripped)",
        {
            "url": HOME,
            "pages": {HOME: page("https://gitlab.com/owner/foo/-/issues")},
            "forges": {("gitlab", "gitlab.com", "owner/foo"): hit("gl")},
        },
        "stub gl",
        [f"get {HOME}", "gitlab gitlab.com owner/foo 1.2.3-1"],
    ),
    (
        "homepage links to Codeberg",
        {
            "url": HOME,
            "pages": {HOME: page("https://codeberg.org/owner/foo")},
            "forges": {("forgejo", "codeberg.org", "owner/foo"): hit("fj")},
        },
        "stub fj",
        [f"get {HOME}", "forgejo codeberg.org owner/foo 1.2.3-1"],
    ),
    (
        "homepage with a protocol-relative link",
        {
            "url": HOME + "dir/",
            "pages": {HOME + "dir/": page("//github.com/owner/foo")},
            "gh": FOO_GH,
        },
        "stub gh",
        [f"get {HOME}dir/", "gh owner/foo"],
    ),
    (
        "homepage without a repository link",
        {"url": HOME, "pages": {HOME: page("https://example.org/x")}},
        "unavailable",
        [f"get {HOME}"],
    ),
    ("homepage unreachable", {"url": HOME}, "unavailable", [f"get {HOME}"]),
    (
        "SourceForge project page",
        {
            "url": "https://sourceforge.net/projects/foo/",
            "pages": {
                "https://sourceforge.net/projects/foo/": "<html></html>",
                "https://sourceforge.net/p/foo/code/": page(GH + "owner/foo"),
            },
            "gh": FOO_GH,
        },
        "stub gh",
        [
            "get https://sourceforge.net/projects/foo/",
            "get https://sourceforge.net/p/foo/code/",
            "gh owner/foo",
        ],
    ),
    ("no URL at all", {}, "unavailable", []),
    (
        "an update is pending: GitLab is asked for the NEW version",
        {
            "pkg": "gcr",
            "url": GCR,
            "version": "1.0-1",
            "new_version": "1.5-2",
            "forges": {GCR_KEY: hit("gl")},
        },
        "stub gl",
        ["gitlab gitlab.gnome.org GNOME/gcr 1.5-2"],
    ),
    (
        "AppStream notes that include the version: used, no network",
        {"url": GH + "owner/foo", "app": APP_OK},
        "appstream",
        [],
    ),
    (
        "AppStream notes too old: the upstream result wins",
        {"url": GH + "owner/foo", "app": APP_STALE, "gh": FOO_GH},
        "stub gh",
        ["gh owner/foo"],
    ),
    (
        "AppStream notes too old, nothing else: shown, marked as possibly outdated",
        {"app": APP_STALE},
        "stale appstream",
        [],
    ),
    (
        "AppStream notes too old beat a mere link",
        {"url": HOME, "app": APP_STALE, "pages": HOME_PAGE},
        "stale appstream",
        [f"get {HOME}", "gh owner/foo"],
    ),
    (
        "mapped to GitHub",
        {"mappings": {"github": {"foo": "owner/foo"}}, "gh": FOO_GH},
        "stub gh",
        ["gh owner/foo"],
    ),
    (
        "mapped to GitLab, no data: a link",
        {"mappings": {"gitlab": {"foo": ("gitlab.com", "o/foo")}}},
        "link",
        ["gitlab gitlab.com o/foo 1.2.3-1"],
    ),
    (
        "mapped to Forgejo",
        {
            "mappings": {"forgejo": {"foo": ("codeberg.org", "o/foo")}},
            "forges": {("forgejo", "codeberg.org", "o/foo"): hit("fj")},
        },
        "stub fj",
        ["forgejo codeberg.org o/foo 1.2.3-1"],
    ),
    (
        "mapped to a release page: a link",
        {"mappings": {"release_pages": {"foo": "https://r.example/notes"}}},
        "link",
        [],
    ),
]
for repo in ("pacman", "aur"):
    for name, args, expected_kind, expected_calls in CASES:
        result, calls = lookup(repo=repo, **args)
        calls = [
            c for c in calls if not c.startswith("aur_info")
        ]  # AUR: local index lookup when the URL is empty
        check(f"[{repo}] {name}", kind(result) == expected_kind and calls == expected_calls)

# ---- details
result, _ = lookup(url=HOME, pages=HOME_PAGE)
check(
    "the link-only result carries the releases page",
    result["_link_url"] == "https://github.com/owner/foo/releases"
    and result["source"] == "Upstream repo link",
)
result, _ = lookup(url=HOME)
check(
    "nothing found: 'Changelog not found' plus the homepage as the manual link",
    result["versions"][0]["changes"] == ["Changelog not found."]
    and result["_manual_check_url"] == HOME,
)
result, _ = lookup()
check("no URL: no manual link", result["_manual_check_url"] is None)
check(
    "mapping sources are named",
    lookup(mappings={"gitlab": {"foo": ("gitlab.com", "o/foo")}})[0]["source"]
    == "GitLab repo mapping — gitlab.com/o/foo"
    and lookup(mappings={"release_pages": {"foo": "https://r.example/notes"}})[0]["source"]
    == "Release page — https://r.example/notes",
)

# ---- AUR packages: the package URL comes from the local AUR index, never from the network
result, calls = lookup(repo="aur", aur_url=GH + "owner/foo", gh=FOO_GH)
check(
    "AUR package without a URL: taken from the local index",
    kind(result) == "stub gh" and calls == ["aur_info foo", "gh owner/foo"],
)
result, calls = lookup(repo="aur")
check(
    "AUR package unknown to the index: unavailable, and no commit-log request to aur.archlinux.org",
    kind(result) == "unavailable" and calls == ["aur_info foo"],
)
result, calls = lookup(repo="pacman")
check(
    "pacman package without a URL: no `pacman -Si` process and no request",
    kind(result) == "unavailable" and calls == [],
)

# ---- Flatpak and Snap share the upstream lookup
for app_id in ("org.example.Foo", "org.gimp.GIMP"):
    short = app_id.split(".")[-1].lower()
    result, calls = lookup(
        repo="flatpak", pkg=app_id, url=GH + f"owner/{short}", gh={f"owner/{short}": hit("gh")}
    )
    check(
        f"Flatpak {app_id}: GitHub URL (Flathub's AppStream feed is asked first)",
        kind(result) == "stub gh"
        and calls
        == [f"get https://dl.flathub.org/repo/appstream/x86_64/{app_id}.xml", f"gh owner/{short}"],
    )
    result, calls = lookup(
        repo="flatpak",
        pkg=app_id,
        url=f"https://gitlab.gnome.org/GNOME/{short}",
        forges={("gitlab", "gitlab.gnome.org", f"GNOME/{short}"): hit("gl")},
    )
    check(f"Flatpak {app_id}: GitLab URL", kind(result) == "stub gl")
    result, calls = lookup(
        repo="flatpak",
        pkg=app_id,
        mappings={"github": {app_id.lower(): "o/r"}},
        gh={"o/r": hit("gh")},
    )
    check(
        f"Flatpak {app_id}: the mapping is used and no other source is asked",
        kind(result) == "stub gh" and calls == ["gh o/r"],
    )

# ---- a paused host: the lookup says why it is incomplete, and does not cache that
real = load_pakchan()
real.CHANGELOG_DB, real.CACHE_DIR = real.Path(folder) / "cl2.json", real.Path(folder)
real.MAPPINGS_LOADED = True
real.local_appstream_releases = lambda name: None
real.http_get = lambda u, timeout=14: None  # the releases feed can't be read
real.reset_host_state()
real._mark_host_down("api.github.com", 600, "rate limited (HTTP 403)", kind="ratelimit")
package = real.Package(
    name="orphycleaner",
    version="1.0-1",
    new_version="",
    description="",
    repo="aur",
    url="https://github.com/dodog/orphycleaner",
)
result = real.fetch_changelog(package)
check(
    "feed unreadable and GitHub API paused: still a link (as before)",
    result.get("_link_only") and result["source"] == "Upstream repo link",
)
check(
    "...flagged as cut short by GitHub's limit, with the end time about 10 minutes away",
    result.get("_rate_limited", {}).get("host") == "api.github.com"
    and 540 <= result["_rate_limited"]["until"] - time.time() <= 600,
)
check(
    "...the trace says why and for how long",
    any(
        "api.github.com: skipped — paused for another ~10 min (request limit reached)" in ln
        for ln in result["_debug"]
    ),
)
check("...and the incomplete result is not cached", not real.CL_DB)
result = real.fetch_changelog(
    real.Package(name="x", version="1", new_version="", description="", repo="aur", url="")
)
check("a package without any URL is not flagged", "_rate_limited" not in result)
real.reset_host_state()
real.github_releases = lambda r, n="": hit("gh")
result = real.fetch_changelog(package)
check(
    "without a pause: normal result, no flag, cached without a flag",
    result["source"] == "stub gh"
    and "_rate_limited" not in result
    and "_rate_limited" not in real.CL_DB["aur:orphycleaner"],
)

# ---- mappings with a custom parser: when the page cannot be read, the result is a link
pk.KNOWN_CUSTOM = {"foo": {"parser": "text_file", "url": "https://x.example/NEWS"}}
pk.http_get = lambda u, timeout=14: None
custom = pk._check_mappings_first(
    pk.Package(name="foo", version="1.0-1", new_version="", description="", repo="pacman")
)
check(
    "custom mapping, page unreadable: a link-only result (so it is not kept as a real one)",
    custom["_link_only"] is True
    and custom["_link_url"] == "https://x.example/NEWS"
    and custom["source"] == "Custom (text_file) — https://x.example/NEWS"
    and custom["versions"][0]["changes"] == ["See https://x.example/NEWS for details."],
)
pk.KNOWN_CUSTOM = {"firefox": {"parser": "mozilla"}}
pk.http_get_json = lambda u, timeout=14: None
custom = pk._check_mappings_first(
    pk.Package(name="firefox", version="130.0-1", new_version="", description="", repo="pacman")
)
check(
    "custom mapping without a URL and nothing readable: says so instead of 'See  for details'",
    "_link_only" not in custom
    and custom["versions"][0]["changes"] == ["Changelog not found."]
    and custom["source"].startswith("Custom (mozilla)"),
)

# ---- FileZilla through its mapping: the Client releases, whatever else is in the news feed
FZ_URL = "https://filezilla-project.org/newsfeed.php"
FZ_FEED = (
    '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
    "<entry><title>FileZilla Server 1.13.0-beta1 released</title>"
    "<updated>2026-10-26T10:00:00Z</updated><summary>Server</summary></entry>"
    "<entry><title>FileZilla Client 3.70.6 released</title><updated>2026-09-03T10:00:00Z</updated>"
    '<summary type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml"><ul><li>Fixed a crash</li>'
    "</ul></div></summary></entry>"
    "<entry><title>FileZilla Client 3.70.5 released</title><updated>2026-07-01T10:00:00Z</updated>"
    "<summary>Updated libfilezilla</summary></entry></feed>"
)
pk.KNOWN_CUSTOM = {"filezilla": {"parser": "filezilla", "url": FZ_URL}}


def filezilla(version, feed):
    pk.http_get = lambda u, timeout=14: feed
    pk.dbg_reset()
    return pk._check_mappings_first(
        pk.Package(name="filezilla", version=version, new_version="", description="", repo="pacman")
    )


result = filezilla("3.70.6-1", FZ_FEED)
check(
    "filezilla mapping: a Server release on top of the feed does not hide the Client's changelog",
    "_link_only" not in result
    and result["source"] == f"FileZilla feed — {FZ_URL}"
    and [v["version"] for v in result["versions"]] == ["3.70.6", "3.70.5"]
    and result["versions"][0]["changes"] == ["Fixed a crash"],
)
result = filezilla("3.71.0-1", FZ_FEED)
check(
    "filezilla mapping: installed newer than the feed knows -> the link, and the trace says why",
    result["_link_only"] is True
    and any("newest entry is '3.70.6'" in ln and "3.71.0-1" in ln for ln in pk.dbg_get()),
)
result = filezilla("3.70.6-1", None)
check(
    "filezilla mapping: the feed cannot be fetched -> the link, and the trace says so",
    result["_link_only"] is True
    and any("no answer from" in ln for ln in pk.dbg_get())
    and any("nothing usable could be read" in ln for ln in pk.dbg_get()),
)

# ---- Mozilla: the index page is fetched only when the JSON API did not work
requested = []
INDEX = "https://www.firefox.com/en-US/firefox/releases/"
pk.http_get = lambda u, timeout=14: (
    requested.append(u),
    '<a href="/firefox/130.0/releasenotes/">130.0</a>' if u == INDEX else None,
)[1]
pk.http_get_json = lambda u, timeout=14: {
    "releases": {
        "firefox-130.0": {"version": "130.0", "date": "2026-01-01", "category": "major"},
    }
}
result = pk.scrape_custom("firefox", {"parser": "mozilla", "url": INDEX}, "130.0-1")
check(
    "mozilla: the JSON API answers -> its release is used and the index page is never fetched",
    result["versions"][0]["version"] == "130.0" and INDEX not in requested,
)
requested.clear()
pk.http_get_json = lambda u, timeout=14: None
result = pk.scrape_custom("firefox", {"parser": "mozilla", "url": INDEX}, "130.0-1")
check(
    "mozilla: no JSON -> the index page is fetched once and its links are used",
    requested.count(INDEX) == 1 and result["versions"][0]["version"] == "130.0",
)
requested.clear()
result = pk.scrape_custom("firefox", {"parser": "mozilla"}, "130.0-1")
check(
    "mozilla: no JSON and no index URL -> nothing, and no request for an empty URL",
    result is None and "" not in requested,
)


# ---- Snap: the first channel entry is shown, with a note that the Store has no release notes
class Answer:
    def __init__(self, payload):
        self.chunks = [payload.encode()]

    def read(self, n=-1):
        return self.chunks.pop(0) if self.chunks else b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def snap_lookup(payload):
    real_urlopen = pk.urllib.request.urlopen

    def urlopen(req, timeout=14):
        if payload is None:
            raise pk.urllib.error.URLError("offline")
        return Answer(payload)

    pk.urllib.request.urlopen = urlopen
    pk._check_mappings_first = lambda pkg: None
    pk.upstream_changelog = lambda *a, **k: None
    pk.run = lambda cmd, timeout=30: ("", "", 1)
    try:
        return pk.fetch_changelog_snap(
            pk.Package(name="hello", version="2.10", new_version="", description="", repo="snap")
        )
    finally:
        pk.urllib.request.urlopen = real_urlopen


result = snap_lookup(
    '{"channel-map": [{"channel": {}}, {"version": "2.12", "revision": 7, '
    '"created-at": "2026-03-04T10:00:00Z"}, {"version": "2.11", "revision": 6}]}'
)
check(
    "snap: the first channel entry that has a version is the one shown, with its revision",
    len(result["versions"]) == 1
    and result["versions"][0]["version"] == "2.12 (rev 7)"
    and result["versions"][0]["date"] == "2026-03-04"
    and result["versions"][0]["changes"]
    == ["Snap Store doesn't provide release notes for this package."]
    and result["source"] == "Snap Store"
    and result["_manual_check_url"] == "https://snapcraft.io/hello",
)
result = snap_lookup('{"channel-map": []}')
check(
    "snap: no channel entries -> the installed version is shown",
    [v["version"] for v in result["versions"]] == ["2.10"],
)
result = snap_lookup(None)
check(
    "snap: the Store not answering -> the installed version is shown, with the store link",
    [v["version"] for v in result["versions"]] == ["2.10"]
    and result["_manual_check_url"] == "https://snapcraft.io/hello",
)

check.finish()
