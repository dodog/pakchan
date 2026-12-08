"""Links for a package: its source page, the submit form and the pre-filled issue report."""

import re
import urllib.error
import urllib.parse
import urllib.request


def resolve_source_url(changelog: dict, pkg=None) -> str | None:
    """Best-effort extraction of a real URL for the "Source:" line."""
    if changelog.get("_link_url"):
        return changelog["_link_url"]
    source = changelog.get("source", "") or ""
    m = re.search(r"https?://\S+", source)
    if m:
        return m.group(0).rstrip(".,)]")
    m = re.search(r"GitHub[^—]*—\s*([\w.-]+/[\w.-]+)", source)
    if m:
        return f"https://github.com/{m.group(1)}"
    m = re.search(r"(?:GitLab|Forgejo)[^—]*—\s*([\w.\-]+)/([\w.\-]+/[\w.\-]+)", source)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    if pkg is not None and source not in ("unavailable", "error"):
        # Sources named without a link: the store page, else the project's homepage
        if source.startswith("Flathub"):
            return f"https://flathub.org/apps/{urllib.parse.quote(pkg.name)}"
        if source.startswith("Snap Store"):
            return f"https://snapcraft.io/{urllib.parse.quote(pkg.name)}"
        if pkg.url:
            return pkg.url
    return None


_PLACEHOLDER_RE = re.compile(
    r"^(changelog not found|release notes not available|see github for release notes|release\s+\S+$)",
    re.IGNORECASE,
)


def changelog_missing(changelog: dict) -> bool:
    """True when the lookup found no real release notes (only a placeholder line)."""
    if changelog.get("source") == "unavailable":
        return True
    if changelog.get("_link_only"):
        return False
    lines = [
        c.strip()
        for v in changelog.get("versions", [])
        if isinstance(v, dict)
        for c in v.get("changes", [])
        if isinstance(c, str)
    ]
    return all(_PLACEHOLDER_RE.match(c) for c in lines)


SUBMIT_PAGE_URL = "https://dodog.github.io/pakchan/web/"

ISSUES_NEW_URL = "https://github.com/dodog/pakchan/issues/new"

ISSUES_URL = "https://github.com/dodog/pakchan/issues"


def submit_source_url(pkg) -> str:
    """The web form with the package name filled in"""
    return SUBMIT_PAGE_URL + "?" + urllib.parse.urlencode({"package": pkg.name})


def report_changelog_url(pkg, changelog: dict) -> str:
    """A pre-filled GitHub issue about a changelog that looks wrong."""
    source = changelog.get("source", "") or "unknown"
    link = resolve_source_url(changelog, pkg) or "-"
    shown = pkg.version + (f" -> {pkg.new_version}" if pkg.new_version else "")
    body = "\n".join(
        [
            f"### Package: {pkg.name}",
            "",
            f"- Repository: {pkg.repo}",
            f"- Version: {shown}",
            f"- Pakchan used: {source}",
            f"- Source link: {link}",
            f"- Homepage: {pkg.url or '-'}",
            "",
            "**What is wrong?** (missing, cut off, wrong version, wrong project, ...)",
            "",
            "",
            "**Where is the correct changelog?** (repository, release page or NEWS file URL)",
            "",
            "",
        ]
    )
    return (
        ISSUES_NEW_URL
        + "?"
        + urllib.parse.urlencode({"title": f"Wrong changelog: {pkg.name}", "body": body})
    )
