"""Version parsing and ordering: pure functions, no network and no GUI."""

import re
from datetime import datetime

_PRERELEASE_RE = re.compile(
    r"(?<![a-z])(alpha|beta|rc|pre|preview|dev|nightly|snapshot|canary|unstable)(?![a-z])",
    re.IGNORECASE,
)


def is_prerelease_version(ver: str) -> bool:
    """True for alpha/beta/rc/dev style versions"""
    return bool(_PRERELEASE_RE.search(ver or ""))


def drop_prereleases(versions: list) -> list:
    """Keep only final versions; if there are none, keep everything."""
    stable = [v for v in versions if not is_prerelease_version(v.get("version", ""))]
    return stable or versions


_NAME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._ -]*?[-_ ]v?(\d+(?:\.\d+)+.*)$")


def extract_version_from_tag(tag_name: str) -> str:
    """Normalise a tag name into a readable, comparison-friendly version."""
    t = (tag_name or "").strip()
    m = _NAME_PREFIX_RE.match(t)
    if m:
        t = m.group(1)
    t = t.removeprefix("v").removeprefix("V")

    for _ in range(3):
        if _looks_like_clean_version(t):
            break
        stripped = re.sub(r"^release[-_]", "", t, flags=re.I)
        if stripped == t:
            m = re.match(r"^[A-Za-z][A-Za-z0-9.]*-(.+)$", t)
            stripped = m.group(1) if m else t
        if stripped == t:
            break
        t = stripped

    # GNOME-style: PROJECT_NAME_X_Y_Z -> trailing numeric run with dots
    m = re.search(r"((?:\d+_)+\d+)$", t)
    if m:
        return m.group(1).replace("_", ".")
    return t


def _version_sort_key(ver: str) -> tuple:
    """Parse a version-ish string into a tuple that sorts in semantic-version order."""
    t = (ver or "").strip().removeprefix("v").removeprefix("V")
    parts = re.split(r"[._-]", t)
    key: list[tuple[int, object]] = []
    for part in parts:
        if part.isdigit():
            key.append((0, int(part)))
        elif part:
            key.append((1, part.lower()))
    return tuple(key)


_CLEAN_VERSION_RE = re.compile(
    r"^v?\d+(\.\d+){0,4}(?:[-.](?:alpha|beta|rc|pre|dev)\d*)?(?:-\d+)?$", re.IGNORECASE
)


def _looks_like_clean_version(tag: str) -> bool:
    """True if a tag looks like a straightforward version number."""
    return bool(_CLEAN_VERSION_RE.match((tag or "").strip()))


def tag_selection_key(ver: str) -> tuple:
    """Sort key for choosing the best (most likely genuinely newest) tag. A pre-release sorts
    just below the final version it leads up to: 2.0-rc1 < 2.0 < 2.0.1-beta2 < 2.0.1."""
    pre = _PRERELEASE_RE.search(ver or "")
    base, suffix = (ver[: pre.start()], ver[pre.start() :]) if pre else (ver, "")
    return (
        _looks_like_clean_version(ver),
        _version_sort_key(base),
        pre is None,  # False (older) for 2.0-rc1, True for 2.0
        _version_sort_key(suffix),
    )


def strip_pacman_epoch_pkgrel(v: str) -> str:
    """Pacman version strings are formatted [epoch:]pkgver-pkgrel."""
    v = (v or "").strip()
    if ":" in v:
        v = v.split(":", 1)[1]
    # pkgver itself cannot contain "-" per Arch packaging conventions
    if "-" in v:
        v = v.rsplit("-", 1)[0]
    return v


def _target_key(target_version: str) -> tuple:
    """The sort key of the version being looked up, without epoch and pkgrel; () if unknown."""
    return _version_sort_key(strip_pacman_epoch_pkgrel(target_version)) if target_version else ()


def target_version_satisfied(versions: list[dict], target_version: str) -> bool:
    """Sanity check: is the newest known version at least as new as the target?"""
    tgt_key = _target_key(target_version)
    if not versions or not tgt_key:
        return True
    top_key = _version_sort_key(versions[0].get("version", ""))
    if not top_key:
        return True
    n = min(len(tgt_key), len(top_key))
    return top_key[:n] >= tgt_key[:n]


def versions_contain_target(versions: list[dict], target_version: str) -> bool:
    """Whether the target version shows up verbatim in the changelog entries."""
    tgt_key = _target_key(target_version)
    if not versions or not tgt_key:
        return True  # can't judge — don't manufacture a false negative
    for v in versions:
        cand_key = _version_sort_key(v.get("version", ""))
        if not cand_key:
            continue
        n = min(len(tgt_key), len(cand_key))
        if n and cand_key[:n] == tgt_key[:n]:
            return True
    return False


def sort_versions_newest_first(versions: list) -> None:
    """Newest first. Normally by version number, but if that contradicts the dates, trust the dates."""
    versions.sort(key=lambda v: tag_selection_key(v.get("version", "")), reverse=True)
    dated = [v for v in versions if re.match(r"\d{4}-\d{2}-\d{2}", v.get("date") or "")]
    if len(dated) < 3 or len(dated) < 0.6 * len(versions):
        return
    top = versions[0]
    if top not in dated:
        return
    try:
        newest = max(datetime.strptime(v["date"][:10], "%Y-%m-%d") for v in dated)
        gap = (newest - datetime.strptime(top["date"][:10], "%Y-%m-%d")).days
    except ValueError:
        return
    if gap > 365:
        versions.sort(
            key=lambda v: ((v.get("date") or "")[:10], tag_selection_key(v.get("version", ""))),
            reverse=True,
        )


def restates_version(line: str, tag_name: str, version: str) -> bool:
    """A tag message that only repeats the tag/version show nothing about what changed."""
    core = re.sub(r"^[\s+*\-]*(?:release|version|ver\.?|v)?\s*", "", line.strip(), flags=re.I)
    core = core.strip(" .:-").lower()
    return core in {version.lower(), tag_name.lower(), tag_name.lower().lstrip("v")}
