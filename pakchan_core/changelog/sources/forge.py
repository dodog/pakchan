"""Release notes from GitLab, Forgejo and Gitea hosts, with a git fallback."""

import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from ...config import max_lines, max_versions
from ...net import (
    GIT_BUDGET_S,
    budget_local,
    fetch_ctx,
    host_is_down,
    http_get,
    http_get_json,
    is_bot_protection_page,
    note_incomplete,
    note_net_failure,
    run_git,
)
from ...util import cmd_exists, dbg, dbg_get, dbg_reset
from ...versions import (
    drop_prereleases,
    extract_version_from_tag,
    restates_version,
    sort_versions_newest_first,
    tag_selection_key,
    target_version_satisfied,
    versions_contain_target,
)
from ..parsers import (
    is_meaningful_changelog,
    is_noise_line,
    is_pgp_garbage,
    looks_like_markdown_changelog,
    parse_md_changelog,
    scrape_github_raw_changelog,
    scrape_text_file,
)


def fetch_parallel(
    urls: list[str], timeout: int = 12, as_json: bool = False, keep_trace: bool = False
) -> dict:
    """Fetch multiple URLs in parallel, return {url: body}."""
    if not urls:
        return {}
    results: dict = {}
    ctx = fetch_ctx()

    def _one(u: str):
        budget_local.ctx = ctx
        dbg_reset()
        got = (http_get_json if as_json else http_get)(u, timeout)
        return got, dbg_get()

    with ThreadPoolExecutor(max_workers=min(len(urls), 6)) as ex:
        futs = {ex.submit(_one, u): u for u in urls}
        for f in as_completed(futs):
            results[futs[f]], trace = f.result()
            if keep_trace:
                for line in trace:
                    dbg(line)
    return results


_GIT_FIRST_HOSTS = {"invent.kde.org", "source.kde.org"}


# GitLab and Forgejo (also Gitea, Codeberg)
FORGES: dict[str, dict[str, Any]] = {
    "gitlab": {
        "label": "GitLab",
        "releases": "https://{host}/api/v4/projects/{enc}/releases?per_page=20",
        "tags": "https://{host}/api/v4/projects/{enc}/repository/tags?per_page=20",
        "project": "https://{host}/api/v4/projects/{enc}",
        "raw": "https://{host}/{repo}/-/raw/{branch}/{fname}",
        "web_releases": "https://{host}/{repo}/-/releases",
        "rel_notes": "description",
        "rel_date": ("released_at", "created_at"),
        "tag_date": ("commit", "created_at"),
    },
    "forgejo": {
        "label": "Forgejo",
        "releases": "https://{host}/api/v1/repos/{repo}/releases?limit=20",
        "tags": "https://{host}/api/v1/repos/{repo}/tags?limit=20",
        "project": "https://{host}/api/v1/repos/{repo}",
        "raw": "https://{host}/{repo}/raw/branch/{branch}/{fname}",
        "web_releases": "https://{host}/{repo}/releases",
        "rel_notes": "body",
        "rel_date": ("published_at", "created_at"),
        "tag_date": ("commit", "created"),
    },
}


_FORGE_HOST_RE = re.compile(r"[A-Za-z0-9.-]+(:\d+)?")

_FORGE_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+")


def _forge_target_ok(host: str, repo: str) -> bool:
    return (
        bool(_FORGE_HOST_RE.fullmatch(host or ""))
        and bool(_FORGE_REPO_RE.fullmatch(repo or ""))
        and not any(seg in (".", "..") for seg in repo.split("/"))
    )


def _dig(d, *keys):
    for k in keys:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def forge_releases(
    host: str, repo: str, _pkg_name: str, target_version: str = "", forge: str = "gitlab"
) -> dict | None:
    """Try, in priority order: Releases API, Tags API, a NEWS/CHANGELOG file, then raw git
    tags. Works for GitLab-style and Forgejo/Gitea-style hosts (see _FORGES)."""
    spec = FORGES[forge]
    label = spec["label"]
    if not _forge_target_ok(host, repo):
        dbg(f"[{forge}] refusing suspicious host/repo: {host!r} {repo!r}")
        return None
    best_stale: dict | None = None  # newest entry looked older than target
    best_unconfirmed: dict | None = None  # satisfies target, but exact version not literally listed

    def _consider(result: dict | None) -> dict | None:
        """Sort a candidate result's versions newest-first."""
        nonlocal best_stale, best_unconfirmed
        if not result or not result.get("versions"):
            return None
        sort_versions_newest_first(result["versions"])
        if target_version_satisfied(result["versions"], target_version):
            if target_version and not versions_contain_target(result["versions"], target_version):
                # Newest entry is at least as new as the target
                result["_version_unconfirmed"] = True
                dbg(
                    f"[{forge}] {result.get('source')}: satisfies target "
                    f"{target_version!r} but it isn't literally listed — "
                    f"keeping as fallback, trying next source for a confirmed match"
                )
                if best_unconfirmed is None:
                    best_unconfirmed = result
                return None
            return result
        dbg(
            f"[{forge}] {result.get('source')}: newest found "
            f"{result['versions'][0].get('version')!r} looks older than "
            f"target {target_version!r} — trying next source"
        )
        if best_stale is None:
            best_stale = result
        return None

    # For known problematic hosts, try git access before API calls
    git_tried = host in _GIT_FIRST_HOSTS
    if git_tried:
        r = _consider(_gitlab_git_fallback(host, repo, _pkg_name, label))
        if r:
            return r

    fmt = {"host": host, "repo": repo, "enc": urllib.parse.quote(repo, safe="")}

    # 2-4. Releases API, Tags API and the project's default branch
    urls = {k: spec[k].format(**fmt) for k in ("releases", "tags", "project")}
    got = fetch_parallel(list(urls.values()), timeout=14, as_json=True, keep_trace=True)
    data, tags, project = (got.get(urls[k]) for k in ("releases", "tags", "project"))

    # 2. Releases API
    if data and isinstance(data, list) and data:
        versions: list[dict] = []
        for rel in data:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            ver = extract_version_from_tag(rel.get("tag_name") or "")
            date = next((rel[k] for k in spec["rel_date"] if rel.get(k)), "")[:10]
            desc = rel.get(spec["rel_notes"]) or ""
            changes = parse_md_changelog(desc)
            fallback = desc[:120].replace("\n", " ").strip() or f"Release {ver}"
            versions.append(
                {
                    "version": ver,
                    "date": date,
                    "changes": changes[: max_lines()] or [fallback],
                }
            )
        versions = drop_prereleases(versions)
        sort_versions_newest_first(versions)
        versions = versions[: max_versions()]
        if any(is_meaningful_changelog(v.get("changes", [])) for v in versions):
            r = _consider({"versions": versions, "source": f"{label} Releases — {host}/{repo}"})
            if r:
                return r

    # 3. Tags API
    if tags and isinstance(tags, list) and tags:
        candidates: list[dict] = []
        for tag in tags:
            if not isinstance(tag, dict):
                continue
            ver = extract_version_from_tag(tag.get("name") or "")
            msg = tag.get("message") or (tag.get("commit") or {}).get("message", "")
            if not msg or "no release notes" in msg.lower():
                continue
            changes = [
                ln.strip("- ").strip()
                for ln in msg.splitlines()
                if ln.strip()
                and not ln.strip().startswith("#")
                and not is_pgp_garbage(ln)
                # Drop the tag's generic "Release version X.Y.Z" line — no real content
                and not re.match(r"^release\s+version\s+[\d.]+\s*$", ln.strip(), re.I)
                # ...and lines that merely repeat the tag/version ("0.5.8", "v0.5.6")
                and not restates_version(ln, tag.get("name") or "", ver)
            ]
            if changes:
                candidates.append(
                    {
                        "version": ver,
                        "date": str(_dig(tag, *spec["tag_date"]) or "")[:10],
                        "changes": changes[:8],
                    }
                )
        candidates = drop_prereleases(candidates)
        sort_versions_newest_first(candidates)
        candidates = candidates[: max_versions()]
        if any(is_meaningful_changelog(v.get("changes", [])) for v in candidates):
            r = _consider({"versions": candidates, "source": f"{label} tags — {host}/{repo}"})
            if r:
                return r

    # 4. NEWS/CHANGELOG file in the repo root
    r = _consider(_fetch_forge_news_file(host, repo, forge, project))
    if r:
        return r

    # Last resort: raw git tags. Not for the hosts that were asked first: the same answer again
    # would only cost another network round trip (and part of the time budget).
    if git_tried:
        dbg(f"[git] {host}: already tried first — not asking again")
    else:
        r = _consider(_gitlab_git_fallback(host, repo, _pkg_name, label))
        if r:
            return r

    # Nothing produced a fully-confirmed match
    if best_unconfirmed:
        return best_unconfirmed
    if best_stale:
        best_stale["source"] += "  [may not include the latest release]"
        best_stale["_version_mismatch"] = True
        return best_stale
    return None


def _branch_from_project(data) -> str | None:
    """The default branch named in a forge's project data."""
    if data and isinstance(data, dict):
        db = data.get("default_branch")
        if isinstance(db, str) and re.fullmatch(r"[A-Za-z0-9_./-]+", db):
            return db
    return None


def _fetch_forge_news_file(
    host: str, repo: str, forge: str = "gitlab", project=None
) -> dict | None:
    """Try NEWS/CHANGELOG files via the forge's raw-file endpoint."""
    spec = FORGES[forge]
    filenames = [
        "NEWS",
        "CHANGELOG",
        "NEWS.md",
        "CHANGELOG.md",
        "CHANGES",
        "CHANGES.md",
        "HISTORY",
        "HISTORY.md",
    ]
    branch = _branch_from_project(project) or "main"
    urls = [
        spec["raw"].format(host=host, repo=repo, branch=branch, fname=fname) for fname in filenames
    ]
    pages = fetch_parallel(urls, timeout=10)
    missing, blocked, notes = [], [], []
    for url in urls:
        fname = url.rsplit("/", 1)[-1]
        body = pages.get(url)
        if not body or len(body) <= 50:
            missing.append(fname)
        elif is_bot_protection_page(body):
            blocked.append(fname)
        elif "<html" in body.lower():
            notes.append(f"{fname}: an HTML page, not a text file")
        else:
            result = (
                scrape_github_raw_changelog(body)
                if looks_like_markdown_changelog(body)
                else scrape_text_file(body)
            )
            if result and result.get("versions"):
                # Files aren't guaranteed to list entries newest-first — re-sort by version
                result["versions"].sort(
                    key=lambda v: tag_selection_key(v.get("version", "")), reverse=True
                )
                result["source"] = f"{spec['label']} {fname} — {host}/{repo}"
                dbg(f"[{forge}] NEWS/CHANGELOG file (HTTP): found and parsed {fname}")
                return result
            first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
            notes.append(
                f"{fname}: a text file, but no versions found in it (starts: {first[:50]!r})"
            )
    if blocked:
        dbg(
            f"[{forge}] NEWS/CHANGELOG file (HTTP): {host} answered with a bot-protection page "
            f"({', '.join(blocked)}) — it does not let Pakchan read files"
        )
    for note in notes:
        dbg(f"[{forge}] NEWS/CHANGELOG file (HTTP): {note}")
    if not blocked and not notes:
        dbg(
            f"[{forge}] NEWS/CHANGELOG file (HTTP): none of the common "
            f"filenames exist on branch {branch!r} at {host}/{repo}"
        )
    return None


def _gitlab_git_fallback(
    host: str, repo: str, _pkg_name: str, label: str = "GitLab"
) -> dict | None:
    if not cmd_exists("git"):
        dbg("[git] skipped: git is not installed")
        return None
    if host_is_down(host):
        dbg(f"[git] skipped: {host} is temporarily marked unavailable")
        note_incomplete()
        return None
    repo_url = f"https://{host}/{repo}.git"
    git_deadline = time.monotonic() + GIT_BUDGET_S  # whole git phase, not per call

    def _t(cap: float) -> float:
        return max(1.0, min(cap, git_deadline - time.monotonic()))

    out, err, rc = run_git(["git", "ls-remote", "--tags", "--refs", repo_url], timeout=_t(10))
    if rc != 0 or not out:
        dbg(f"[git] ls-remote {host}/{repo}: {err or 'no tags'}")
        if err == "timeout":
            note_net_failure(host, TimeoutError("git ls-remote timed out"))
        return None

    tags: list[tuple[str, str]] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        sha, ref = parts
        if not ref.startswith("refs/tags/"):
            continue
        if ref.endswith("^{}"):
            continue
        tag = ref[len("refs/tags/") :]
        tags.append((tag, sha))
    if not tags:
        return None

    # Reuse the shared version-sort key instead of a separate local copy
    tags.sort(key=lambda tr: tag_selection_key(tr[0]), reverse=True)
    tags = tags[: max_versions()]
    versions = []
    with tempfile.TemporaryDirectory(prefix="pakchan-git-") as tmpdir:
        if run_git(["git", "init", "--bare", "--quiet", tmpdir], timeout=_t(5))[2] != 0:
            return None
        git = ["git", "-C", tmpdir]
        if run_git([*git, "remote", "add", "origin", repo_url], timeout=_t(5))[2] != 0:
            return None

        # ONE fetch for all tags
        refspecs = [f"refs/tags/{t}:refs/tags/{t}" for t, _ in tags]
        _, ferr, frc = run_git(
            [
                *git,
                "fetch",
                "--quiet",
                "--depth",
                "1",
                "--no-tags",
                "--filter=blob:none",
                "origin",
                *refspecs,
            ],
            timeout=_t(15),
        )
        if frc != 0:
            dbg(f"[git] fetch {host}/{repo}: {ferr[:120]}")
            if ferr == "timeout":
                note_net_failure(host, TimeoutError("git fetch timed out"))
            return None

        for tag, _sha in tags:
            if time.monotonic() > git_deadline:
                dbg("[git] time budget used up")
                note_incomplete()
                break
            date_out, _, date_rc = run_git(
                [*git, "show", "-s", "--format=%cI", f"refs/tags/{tag}"], timeout=_t(5)
            )
            body_out, _, body_rc = run_git(
                [*git, "show", "-s", "--format=%B", f"refs/tags/{tag}"], timeout=_t(5)
            )
            if date_rc != 0 or body_rc != 0:
                continue
            date = date_out.strip().splitlines()[0] if date_out.strip() else ""
            raw_changes = parse_md_changelog(body_out)[: max_lines()]
            # Filter out noisy lines from parsed changes
            if raw_changes:
                raw_changes = [c for c in raw_changes if not is_noise_line(c)]
            # If parsed changes are empty or noisy, try to pick a non-noise line
            if not raw_changes:
                lines = [line.strip() for line in body_out.splitlines() if line.strip()]
                picked = None
                for ln in lines:
                    if is_noise_line(ln):
                        continue
                    picked = ln
                    break
                if picked:
                    raw_changes = [picked]
            # Only include this tag if it contains meaningful changelog lines
            if raw_changes and is_meaningful_changelog(raw_changes):
                versions.append(
                    {
                        "version": extract_version_from_tag(tag),
                        "date": date,
                        "changes": raw_changes,
                    }
                )
            if len(versions) >= max_versions():
                break
    if versions:
        return {"versions": versions, "source": f"{label} git — {host}/{repo}"}
    dbg(f"[git] {host}/{repo}: the newest tags carry no release notes (bare names only)")
    return None
