"""GitLab/Forgejo changelog lookups (order of sources, parallel requests, NEWS files) and how
the source repository is found from a package URL or homepage."""

import copy
import time

from helpers import Checks, load_pakchan

pk = load_pakchan()
check = Checks()

NEWS = (
    "# NEWS\n\n## 1.5.0 (2026-01-02)\n- fixed the thing that was broken before\n"
    "- added a brand new feature\n\n## 1.4.0 (2025-12-01)\n- older change that is not relevant now\n"
)


def release(tag, notes):
    return {"tag_name": tag, "released_at": "2026-01-02T00:00:00Z", "description": notes}


def tag(name, message):
    return {"name": name, "message": message, "commit": {"created_at": "2026-01-02T00:00:00Z"}}


NEW_RELEASE = [release("v1.5.0", "- fixed the thing that was broken\n- added a brand new feature")]
OLD_RELEASE = [release("v1.0.0", "- an old change that was made long ago")]
LATER_RELEASE = [release("v1.6.0", "- a later release with real notes here")]
NEW_TAG = [tag("v1.5.0", "- fixed something important here\n- another real change")]
GIT_RESULT = {
    "versions": [{"version": "1.5.0", "date": "", "changes": ["from git tags here ok"]}],
    "source": "GitLab git — x",
}


def lookup(world, host="gitlab.gnome.org", forge="gitlab", delay=0.0):
    """Run _forge_releases for GNOME/gcr (installed version 1.5.0-1) in a faked world.
    world: releases / tags / project (JSON answers; missing = the request failed),
    news {branch: NEWS file text}, files {file name: text}, git (what the git fallback finds).
    Returns (result, requests made, seconds taken)."""
    calls = []

    def get_json(url, timeout=14):
        calls.append(("json", url))
        time.sleep(delay)
        if "/releases" in url:
            return copy.deepcopy(world.get("releases"))
        if "/tags" in url:
            return copy.deepcopy(world.get("tags"))
        return copy.deepcopy(world.get("project"))

    def get(url, timeout=14):
        calls.append(("raw", url))
        for branch, text in world.get("news", {}).items():
            if url.endswith(f"/{branch}/NEWS"):
                return text
        for fname, text in world.get("files", {}).items():  # any file name, on any branch
            if url.endswith(f"/{fname}"):
                return text
        return None

    pk.http_get_json, pk.http_get = get_json, get
    pk._gitlab_git_fallback = lambda h, r, n, label="GitLab": (
        calls.append(("git", h)),
        copy.deepcopy(world.get("git")),
    )[1]
    pk.dbg_reset()
    pk.budget_begin(25)
    started = time.time()
    result = pk.forge_releases(host, "GNOME/gcr", "gcr", "1.5.0-1", forge=forge)
    pk.budget_end()
    return result, calls, time.time() - started


def source(prefix):
    return lambda r: r is not None and r["source"].startswith(prefix)


CASES = [
    (
        "releases that include the installed version",
        {"releases": NEW_RELEASE},
        source("GitLab Releases"),
    ),
    ("no releases: annotated tags", {"releases": [], "tags": NEW_TAG}, source("GitLab tags")),
    (
        "releases answer is an error object: tags",
        {"releases": {"message": "404"}, "tags": NEW_TAG},
        source("GitLab tags"),
    ),
    (
        "only old releases, the tags have the version",
        {"releases": OLD_RELEASE, "tags": NEW_TAG},
        source("GitLab tags"),
    ),
    (
        "NEWS file on the project's default branch",
        {"project": {"default_branch": "develop"}, "news": {"develop": NEWS}},
        source("GitLab NEWS"),
    ),
    ("project data missing: branch 'main'", {"news": {"main": NEWS}}, source("GitLab NEWS")),
    (
        "a bad branch name in the project data is ignored",
        {"project": {"default_branch": "bad branch;rm"}, "news": {"main": NEWS}},
        source("GitLab NEWS"),
    ),
    (
        "newer release without the version, NEWS has it",
        {"releases": LATER_RELEASE, "news": {"main": NEWS}},
        source("GitLab NEWS"),
    ),
    (
        "only a newer release: kept, marked unconfirmed",
        {"releases": LATER_RELEASE},
        lambda r: r["source"].startswith("GitLab Releases") and r.get("_version_unconfirmed"),
    ),
    (
        "only an older release: kept, marked as possibly stale",
        {"releases": OLD_RELEASE},
        lambda r: (
            r.get("_version_mismatch")
            and r["source"].endswith("[may not include the latest release]")
        ),
    ),
    ("git fallback", {"git": GIT_RESULT}, lambda r: r["source"] == "GitLab git — x"),
    ("nothing anywhere", {}, lambda r: r is None),
]
for name, world, expected in CASES:
    result, calls, _ = lookup(world)
    check(name, expected(result))

# ---- which requests are made
result, calls, _ = lookup({"project": {"default_branch": "develop"}, "news": {"develop": NEWS}})
check(
    "the NEWS file is fetched from the default branch (develop)",
    any(url.endswith("/develop/NEWS") for kind, url in calls if kind == "raw"),
)
api = sorted(url.split("?")[0].rsplit("/", 1)[-1] for kind, url in calls if kind == "json")
check(
    "exactly one request each for releases, tags and project",
    api == ["GNOME%2Fgcr", "releases", "tags"],
)

FJ_RELEASE = [
    {
        "tag_name": "v1.5.0",
        "published_at": "2026-01-02T00:00:00Z",
        "body": "- fixed the thing that was broken\n- added a brand new feature",
    }
]
result, calls, _ = lookup({"releases": FJ_RELEASE}, host="codeberg.org", forge="forgejo")
check(
    "Forgejo: release found", result is not None and result["source"].startswith("Forgejo Releases")
)
check(
    "Forgejo: its own API URLs are requested",
    any(
        url.endswith("/api/v1/repos/GNOME/gcr/tags?limit=20")
        for kind, url in calls
        if kind == "json"
    ),
)

result, calls, _ = lookup({"git": GIT_RESULT}, host="invent.kde.org")
check(
    "KDE (API blocked for bots): git first, no API request at all",
    result["source"] == "GitLab git — x" and [kind for kind, _ in calls] == ["git"],
)

# The hosts that are asked by git first are not asked by git a second time at the end
GIT_STALE = {
    "versions": [{"version": "1.0.0", "date": "", "changes": ["an old change from git tags"]}],
    "source": "GitLab git — x",
}
GIT_UNCONFIRMED = {
    "versions": [{"version": "1.6.0", "date": "", "changes": ["a later change from git tags"]}],
    "source": "GitLab git — x",
}


def git_calls(calls):
    return [c for c in calls if c[0] == "git"]


result, calls, _ = lookup({}, host="invent.kde.org")
check(
    "KDE: git finds nothing, the APIs find nothing -> git was asked once, not twice",
    result is None and len(git_calls(calls)) == 1,
)
check(
    "KDE: ... and the trace says why it was not asked again",
    any("already tried first" in line for line in pk.dbg_get()),
)
result, calls, _ = lookup({"git": GIT_STALE}, host="invent.kde.org")
check(
    "KDE: git only has an older release -> asked once, that result is returned as outdated",
    len(git_calls(calls)) == 1
    and result is not None
    and result.get("_version_mismatch") is True
    and result["source"].endswith("[may not include the latest release]"),
)
result, calls, _ = lookup({"git": GIT_UNCONFIRMED, "releases": NEW_RELEASE}, host="invent.kde.org")
check(
    "KDE: git is newer but unconfirmed, the Releases API confirms -> that one wins, git asked once",
    source("GitLab Releases")(result) and len(git_calls(calls)) == 1,
)
result, calls, _ = lookup({"git": GIT_UNCONFIRMED}, host="invent.kde.org")
check(
    "KDE: git is newer but unconfirmed and nothing confirms it -> kept, git asked once",
    result is not None
    and result.get("_version_unconfirmed") is True
    and len(git_calls(calls)) == 1,
)
result, calls, _ = lookup({"git": GIT_RESULT})
check(
    "other hosts: git is still the last resort, asked once after the other sources",
    result["source"] == "GitLab git — x" and len(git_calls(calls)) == 1 and calls[-1][0] == "git",
)
result, calls, _ = lookup({"releases": NEW_RELEASE})
check("other hosts: no git at all when the Releases API answers", git_calls(calls) == [])

# ---- the NEWS/CHANGELOG step says what became of each file
NAMES = [
    "NEWS",
    "CHANGELOG",
    "NEWS.md",
    "CHANGELOG.md",
    "CHANGES",
    "CHANGES.md",
    "HISTORY",
    "HISTORY.md",
]
ANUBIS = (
    "<!doctype html><html><head><title>Making sure you're not a bot!</title></head>"
    "<body>Protected by Anubis</body></html>"
)
KEEP_A_CHANGELOG = """# Changelog
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.5.0] - 2026-01-02

### Added
- a new option to show the difference of all files before merging them

### Fixed
- the thing that was broken before is not broken any more

## [1.4.0] - 2025-06-01

### Changed
- sorting is faster for very large package lists
"""
result, calls, _ = lookup({"files": dict.fromkeys(NAMES, ANUBIS)})
trace = "\n".join(pk.dbg_get())
check(
    "NEWS step: bot-protection pages are named as such, not called 'a file'",
    result is None
    and "answered with a bot-protection page" in trace
    and "NEWS, CHANGELOG, NEWS.md" in trace
    and "couldn't parse" not in trace
    and "none of the common filenames" not in trace,
)
result, calls, _ = lookup({"files": {"CHANGES.md": "<html><body>" + "x" * 80 + "</body></html>"}})
check(
    "NEWS step: an ordinary HTML page is reported as such",
    "CHANGES.md: an HTML page, not a text file" in "\n".join(pk.dbg_get()),
)
result, calls, _ = lookup(
    {
        "files": {
            "CHANGES": "Some notes about the project\nwithout any version numbers in them at all"
        }
    }
)
check(
    "NEWS step: a text file without versions is reported, with how it starts",
    result is None
    and "CHANGES: a text file, but no versions found in it (starts: 'Some notes about"
    in "\n".join(pk.dbg_get()),
)
result, calls, _ = lookup({})
check(
    "NEWS step: no file under any common name says so, with the branch",
    "none of the common filenames exist on branch 'main'" in "\n".join(pk.dbg_get()),
)
result, calls, _ = lookup(
    {"project": {"default_branch": "master"}, "files": {"CHANGES.md": KEEP_A_CHANGELOG}}
)
check(
    "NEWS step: a Keep a Changelog file (CHANGES.md on master) gives the real changes",
    result is not None
    and result["source"].startswith("GitLab CHANGES.md")
    and result["versions"][0]["version"] == "1.5.0"
    and "a new option to show the difference of all files before merging them"
    in result["versions"][0]["changes"]
    and "[Fixed]" in result["versions"][0]["changes"],
)
result, calls, _ = lookup(
    {
        "files": {
            "NEWS": "# NEWS\n\n## 1.5.0 (2026-01-02)\n- fixed the captcha challenge shown on login\n"
        }
    }
)
check(
    "NEWS step: a file that merely mentions a captcha or a challenge is read, not skipped",
    result is not None and result["versions"][0]["version"] == "1.5.0",
)

pk.http_get_json = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no request expected"))
check(
    "a suspicious host name is refused without any request",
    pk.forge_releases("evil host", "a/b", "x", "1", forge="gitlab") is None,
)

# ---- the three first requests run at the same time
result, calls, seconds = lookup({}, delay=0.3)
check(f"three requests of 0.3 s take about 0.3 s, not 0.9 s ({seconds:.2f} s)", seconds < 0.6)
pk.http_get_json = lambda url, timeout=14: (pk.dbg("[http] HTTP 404 for " + url[-12:]), None)[1]
pk.http_get = lambda *a, **k: None
pk._gitlab_git_fallback = lambda *a, **k: None
pk.dbg_reset()
pk.budget_begin(25)
pk.forge_releases("gitlab.gnome.org", "GNOME/gcr", "gcr", "1.5.0", forge="gitlab")
pk.budget_end()
check(
    "trace lines written by the parallel workers reach the lookup trace",
    sum("HTTP 404" in line for line in pk.dbg_get()) == 3,
)

pk.http_get = lambda url, timeout=12: (pk.dbg("noise"), "body:" + url)[1]
pk.dbg_reset()
check(
    "_fetch_parallel (text): {url: body}, worker trace not copied by default",
    pk.fetch_parallel(["u1", "u2"], timeout=5) == {"u1": "body:u1", "u2": "body:u2"}
    and "noise" not in pk.dbg_get(),
)
pk.dbg_reset()
pk.fetch_parallel(["u1"], timeout=5, keep_trace=True)
check("_fetch_parallel(keep_trace=True) copies the worker trace", "noise" in pk.dbg_get())
pk.http_get_json = lambda url, timeout=14: {"url": url}
check(
    "_fetch_parallel (JSON mode)",
    pk.fetch_parallel(["a", "b"], as_json=True) == {"a": {"url": "a"}, "b": {"url": "b"}},
)
check("_fetch_parallel with no URLs", pk.fetch_parallel([]) == {})

# ---- repository detection
URLS = {
    "https://github.com/owner/foo": ("github", "owner/foo"),
    "https://github.com/owner/foo.git": ("github", "owner/foo"),
    "https://github.com/owner/foo/releases": ("github", "owner/foo"),
    "https://gitlab.gnome.org/GNOME/gcr": ("gitlab", "gitlab.gnome.org", "GNOME/gcr"),
    "https://invent.kde.org/system/dolphin": ("gitlab", "invent.kde.org", "system/dolphin"),
    "https://codeberg.org/owner/foo": ("forgejo", "codeberg.org", "owner/foo"),
    "https://gitlab.com/grp/sub/foo": ("gitlab", "gitlab.com", "grp/sub/foo"),  # subgroups
    "https://gitlab.gnome.org/World/Phosh/phosh": (
        "gitlab",
        "gitlab.gnome.org",
        "World/Phosh/phosh",
    ),
    "https://gitlab.com/grp/foo/-/issues": ("gitlab", "gitlab.com", "grp/foo"),
    "https://gitlab.com/grp/sub/foo/-/tags/v1": ("gitlab", "gitlab.com", "grp/sub/foo"),
    "https://gitlab.com/grp/foo/issues": ("gitlab", "gitlab.com", "grp/foo"),  # old-style link
    "https://gitlab.com/grp/foo/tags/v1.0": ("gitlab", "gitlab.com", "grp/foo"),
    "https://gitlab.com/grp/foo.git": ("gitlab", "gitlab.com", "grp/foo"),
    # Page names count as whole path segments only: these are projects, not pages
    "https://gitlab.com/rawtherapee/rawtherapee": (
        "gitlab",
        "gitlab.com",
        "rawtherapee/rawtherapee",
    ),
    "https://gitlab.com/grp/sub/rawstudio": ("gitlab", "gitlab.com", "grp/sub/rawstudio"),
    "https://gitlab.com/grp/treesitter-foo": ("gitlab", "gitlab.com", "grp/treesitter-foo"),
    "https://gitlab.com/grp/tree": ("gitlab", "gitlab.com", "grp/tree"),  # a project named tree
    "https://gitlab.com/grp": None,
    "https://foo.example/": None,
    "https://github.com/owner": None,
    "": None,
}
for url, expected in URLS.items():
    check(f"_repo_from_url({url!r})", pk._repo_from_url(url) == expected)

# The homepage scan: links into a repository, however deep, lead to the repository itself
# (it used to cut at the text "/raw", "/tree", "/tags" anywhere in the link: a project whose
# name starts like that became its group, or the host alone)
SCAN_PAGES = {
    "https://gitlab.com/rawtherapee/rawtherapee/-/issues": (
        "gitlab",
        "gitlab.com",
        "rawtherapee/rawtherapee",
    ),
    "https://gitlab.com/grp/sub/rawstudio": ("gitlab", "gitlab.com", "grp/sub/rawstudio"),
    "https://gitlab.gnome.org/World/Phosh/phosh/-/releases": (
        "gitlab",
        "gitlab.gnome.org",
        "World/Phosh/phosh",
    ),
    "https://gitlab.com/grp/foo/issues": ("gitlab", "gitlab.com", "grp/foo"),
    "https://gitlab.com/grp": None,  # only a group: not a repository
}
real_http_get = pk.http_get
for link, expected in SCAN_PAGES.items():
    pk.http_get = lambda url, timeout=8, link=link: f'<a href="{link}">source</a>'
    check(
        f"homepage scan: {link} -> {expected}",
        pk._find_repo_link_in_page("https://foo.example/") == expected,
    )
pk.http_get = real_http_get
check(
    "_repo_where: github / other",
    pk._repo_where(("github", "o/r")) == "o/r"
    and pk._repo_where(("gitlab", "gitlab.com", "g/p")) == "gitlab.com/g/p",
)
check(
    "_repo_releases_url for each forge",
    [
        pk._repo_releases_url(f)
        for f in (
            ("github", "o/r"),
            ("gitlab", "gitlab.com", "g/p"),
            ("forgejo", "codeberg.org", "o/r"),
        )
    ]
    == [
        "https://github.com/o/r/releases",
        "https://gitlab.com/g/p/-/releases",
        "https://codeberg.org/o/r/releases",
    ],
)

pk._find_repo_link_in_page = lambda url: None
check(
    "homepage that is a repository of the same name: accepted",
    pk._find_repo_via_homepage("https://github.com/owner/foo", "foo") == ("github", "owner/foo"),
)
check(
    "...with .git suffix",
    pk._find_repo_via_homepage("https://github.com/owner/foo.git", "foo")
    == ("github", "owner/foo"),
)
check(
    "...but a repository with an unrelated name is rejected",
    pk._find_repo_via_homepage("https://github.com/other/bar", "foo") is None,
)
pk._find_repo_link_in_page = lambda url: ("github", "owner/foo")
check(
    "repository link found on a page: accepted",
    pk._find_repo_via_homepage("https://foo.example/", "foo") == ("github", "owner/foo"),
)
pk._find_repo_link_in_page = lambda url: ("github", "x/unrelated")
check(
    "...unless its name is unrelated",
    pk._find_repo_via_homepage("https://foo.example/", "foo") is None,
)
check("no URL, no repository", pk._find_repo_via_homepage("", "foo") is None)

# ---- a release without notes shows "Release X", not an empty bullet
result, _, _ = lookup(
    {"releases": [*NEW_RELEASE, release("v1.4.0", "")]},
)
changes = {v["version"]: v["changes"] for v in result["versions"]}
check(
    "a release without notes gets a 'Release X.Y.Z' line, not an empty bullet",
    changes.get("1.4.0") == ["Release 1.4.0"],
)
check(
    "...and the releases that have notes are unchanged",
    changes.get("1.5.0") == ["fixed the thing that was broken", "added a brand new feature"],
)

check.finish()
