"""Finding the upstream repository of a package (homepage, URLs), trying it, and getting its changelog."""

import re
import urllib.error
import urllib.parse
import urllib.request

from ..net import http_get
from ..util import dbg
from .mappings import (
    forgejo_hosts,
    forgejo_in_url,
    gitlab_canonical_host,
    gitlab_hosts,
    gitlab_in_url,
    is_forgejo_host,
)
from .sources.forge import FORGES, forge_releases
from .sources.github import github_releases


def _repo_name_plausible(pkg_name: str, repo_path: str) -> bool:
    """Sanity check before trusting a repo discovered by scanning a homepage."""
    repo_name = repo_path.rstrip("/").split("/")[-1].lower()
    pkg_lower = pkg_name.lower()
    # Normalise common separators so "gnome-shell" ~ "gnomeshell" etc. match
    norm_repo = re.sub(r"[-_.]", "", repo_name)
    norm_pkg = re.sub(r"[-_.]", "", pkg_lower)
    if norm_pkg == norm_repo:
        return True
    # Allow the package name to be a prefix/suffix of the repo
    return bool(
        len(norm_pkg) >= 4 and (norm_repo.startswith(norm_pkg) or norm_pkg.startswith(norm_repo))
    )


def _repo_where(found: tuple) -> str:
    """'owner/repo' or 'host/repo', for messages."""
    return found[1] if found[0] == "github" else f"{found[1]}/{found[2]}"


def _repo_releases_url(found: tuple) -> str:
    if found[0] == "github":
        return f"https://github.com/{found[1]}/releases"
    if found[0] == "forgejo":
        return FORGES["forgejo"]["web_releases"].format(host=found[1], repo=found[2])
    return f"https://{found[1]}/{found[2]}/-/releases"


def _try_repo(found: tuple, pkg_name: str, target: str) -> dict | None:
    """Releases of a repository found by _repo_from_url or _find_repo_via_homepage."""
    if found[0] == "github":
        return github_releases(found[1], pkg_name)
    return forge_releases(found[1], found[2], pkg_name, target, forge=found[0])


def _find_repo_link_in_page(url: str) -> tuple | None:
    """Scan a homepage for the project's own source-code repository link."""
    body = http_get(url, timeout=8)
    if not body:
        dbg(f"[homepage scan] could not fetch {url}")
        return None

    # helper to normalize a repo URL/path: strip '/-/' and known resource suffixes
    def normalize_repo_from_href(href: str):
        # Remove query/fragment
        h = href.split("#", 1)[0].split("?", 1)[0]
        # If it contains '/-/', keep only the left side (repo root)
        if "/-/" in h:
            h = h.split("/-/", 1)[0]
        # Remove common trailing resource tokens
        for tok in (
            "/releases",
            "/tags",
            "/issues",
            "/pulls",
            "/commits",
            "/blob",
            "/tree",
            "/work_items",
            "/raw",
        ):
            idx = h.find(tok)
            if idx != -1:
                h = h[:idx]
        return h.rstrip("/")

    # Find all href attributes, including unquoted values.
    hrefs = re.findall(r'href\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', body)
    hrefs = [h for match in hrefs for h in match if h]
    seen = set()
    for raw in hrefs:
        if not raw or raw in seen:
            continue
        seen.add(raw)
        # Resolve protocol-relative and relative URLs
        if raw.startswith("//"):
            raw_full = "https:" + raw
        elif raw.startswith("http://") or raw.startswith("https://"):
            raw_full = raw
        else:
            # Make relative URLs absolute using the homepage base
            try:
                raw_full = urllib.parse.urljoin(url, raw)
            except ValueError:
                raw_full = raw
        low = raw_full.lower()
        # Filter only GitHub / GitLab-looking links
        if (
            "github.com" not in low
            and "gitlab" not in low
            and not any(h in low for h in gitlab_hosts())
            and not any(h in low for h in forgejo_hosts())
        ):
            continue

        dbg(f"[homepage scan] candidate href: {raw_full}")

        # Attempt to parse host+path
        try:
            p = urllib.parse.urlparse(raw_full)
        except ValueError:
            dbg(f"[homepage scan] parse failed for {raw_full}")
            continue
        host = (p.netloc or "").lower()
        path = p.path or ""
        path = path.lstrip("/")

        # If host is github
        if "github.com" in host:
            # require at least owner/repo
            parts = [s for s in path.split("/") if s and s != "-"]
            if len(parts) >= 2:
                repo = "/".join(parts[:2])
                repo = repo.removesuffix(".git").rstrip("/")
                dbg(f"[homepage scan] github candidate -> {repo}")
                return ("github", repo)
            else:
                dbg(f"[homepage scan] github candidate rejected (not owner/repo): {raw_full}")
                continue

        # If host looks like a GitLab instance
        if "gitlab" in host or gitlab_canonical_host(host.split(":")[0]):
            # Normalize and strip trailing pieces like /-/work_items
            base = normalize_repo_from_href(raw_full)
            # base may be something like https://gitlab.gnome.org/GNOME/gnome-calendar
            m = re.match(r"https?://([^/]+)/(.+)", base)
            if not m:
                dbg(f"[homepage scan] gitlab candidate parse fail: {base}")
                continue
            ghost, gpath = m.group(1), m.group(2)
            ghost = gitlab_canonical_host(ghost.split(":")[0]) or ghost
            parts = [s for s in gpath.split("/") if s and s != "-"]
            if len(parts) >= 2:
                repo = "/".join(parts)  # keep subgroup/project if present
                repo = repo.removesuffix(".git").rstrip("/")
                dbg(f"[homepage scan] gitlab candidate -> host={ghost} repo={repo}")
                return ("gitlab", ghost, repo)
            else:
                dbg(f"[homepage scan] gitlab candidate rejected (not group/project): {raw_full}")
                continue

        # If host is a known Forgejo/Gitea instance
        if is_forgejo_host(host):
            fj = forgejo_in_url(raw_full)
            if fj:
                dbg(f"[homepage scan] forgejo candidate -> host={fj[0]} repo={fj[1]}")
                return ("forgejo", fj[0], fj[1])
            dbg(f"[homepage scan] forgejo candidate rejected (not owner/repo): {raw_full}")
            continue

    dbg("[homepage scan] no repo link found")
    return None


def _repo_from_url(url: str) -> tuple | None:
    """The source repository a URL points into, or None: ("github", "owner/repo"),
    ("gitlab", host, "group/project") or ("forgejo", host, "owner/repo")."""
    gh = re.search(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", url)
    if gh:
        return ("github", gh.group(1).rstrip("/").removesuffix(".git"))
    gl = re.search(r"(gitlab\.[^/\s]+)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", url)
    if gl:
        return ("gitlab", gl.group(1), gl.group(2).removesuffix(".git"))
    gl2 = gitlab_in_url(url)  # a known GitLab whose host isn't named gitlab.*
    if gl2:
        return ("gitlab", gl2[0], gl2[1])
    fj = forgejo_in_url(url)
    if fj:
        return ("forgejo", fj[0], fj[1])
    return None


def _find_repo_via_homepage(url: str, pkg_name: str = "") -> tuple | None:
    """Resolve a package's source repo by following its homepage URL."""
    if not url:
        return None

    def plausible(f: tuple) -> bool:
        return not pkg_name or _repo_name_plausible(pkg_name, f[-1])

    found = _repo_from_url(url)
    if found:
        return found if plausible(found) else None

    found = _find_repo_link_in_page(url)
    if found:
        repo = found[1] if found[0] == "github" else found[2]
        if not pkg_name or _repo_name_plausible(pkg_name, repo):
            return found
        return None

    if "sourceforge.net" in url:
        sf = re.search(r"sourceforge\.net/projects?/([^/\s]+)", url)
        if sf:
            found = _find_repo_link_in_page(f"https://sourceforge.net/p/{sf.group(1)}/code/")
            if found:
                repo = found[1] if found[0] == "github" else found[2]
                if not pkg_name or _repo_name_plausible(pkg_name, repo):
                    return found

    return None


def upstream_changelog(url: str, pkg_name: str, version: str, target: str = "") -> dict | None:
    # Mappings were already checked
    target = target or version
    if not url:
        dbg("[3] no package URL to check")
        return None
    tried = _repo_from_url(url)
    if tried:
        r = _try_repo(tried, pkg_name, target)
        if r and r.get("versions"):
            dbg(f"[3] direct repository URL: hit ({_repo_where(tried)})")
            return r
        dbg(f"[3] direct repository URL {_repo_where(tried)}: no usable data")
    else:
        dbg("[3] package URL is not a direct GitHub/GitLab/Forgejo link")

    # Homepage scan: GitHub, GitLab or Forgejo, whichever the homepage links to
    found = _find_repo_via_homepage(url, pkg_name)
    if not found:
        dbg("[4] homepage scan: no repo link found (or rejected by plausibility check)")
        return None
    dbg(f"[4] homepage scan found {found[0]} repo: {_repo_where(found)}")
    if found != tried:  # don't ask the same repository twice
        r = _try_repo(found, pkg_name, target)
        if r and r.get("versions"):
            dbg("[4] homepage-discovered repo: hit")
            return r
    else:
        dbg("[4] the same repository as in step 3 — not asked again")
    dbg("[4] homepage-discovered repo: no usable data")
    link = _repo_releases_url(found)
    return {
        "versions": [
            {"version": version or "", "date": "", "changes": [f"See {link} for details."]}
        ],
        "source": "Upstream repo link",
        "_link_only": True,
        "_link_url": link,
    }
