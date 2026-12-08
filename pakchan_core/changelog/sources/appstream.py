"""Release notes from AppStream metadata (local files and the installed version)."""

import re
from pathlib import Path

from ...util import dbg
from ..parsers import release_description_to_changes


def appstream_releases_from_xml(xml_text: str, limit: int = 6) -> list[dict]:
    """The <release> entries of an AppStream XML document, as version/date/changes dicts."""
    versions = []
    for attrs, self_closing, body_xml in re.findall(
        r"<release\b([^>]*?)(/?)>(.*?)(?:</release>|(?=<release|\Z))", xml_text, re.DOTALL
    )[:limit]:
        ver_m = re.search(r'version="([^"]+)"', attrs)
        if not ver_m:
            continue
        date_m = re.search(r'date="([^"]+)"', attrs)
        ver = ver_m.group(1)
        versions.append(
            {
                "version": ver,
                "date": date_m.group(1)[:10] if date_m else "",
                "changes": (
                    release_description_to_changes("" if self_closing else body_xml)
                    or [f"Release {ver}"]
                ),
            }
        )
    return versions


def local_appstream_releases(pkg_name: str) -> dict | None:
    """Read release history from a package's local AppStream metainfo XML."""
    search_dirs = [
        Path("/usr/share/metainfo"),
        Path("/usr/share/appdata"),
    ]

    pkg_lower = pkg_name.lower()
    candidates: list[Path] = []
    for base in search_dirs:
        if not base.exists():
            continue
        try:
            for xml_path in base.glob("*.xml"):
                stem = xml_path.stem  # strips ".xml"
                for suffix in (".appdata", ".metainfo"):
                    if stem.endswith(suffix):
                        stem = stem[: -len(suffix)]
                        break
                components = [c.lower() for c in stem.split(".")]
                if pkg_lower in components:
                    candidates.append(xml_path)
        except OSError:
            continue

    if candidates:
        dbg(
            f"[AppStream] matched {len(candidates)} local file(s): "
            f"{', '.join(p.name for p in candidates)}"
        )
    else:
        dbg("[AppStream] no local metainfo/appdata file matched")

    for xml_path in candidates:
        try:
            text = xml_path.read_text(errors="replace")
        except OSError:
            continue

        versions = appstream_releases_from_xml(text)
        if not versions:
            dbg(f"[AppStream] {xml_path.name}: no <release> entries with a version found")
            continue
        dbg(f"[AppStream] {xml_path.name}: extracted {len(versions)} version(s) ✓")
        return {"versions": versions, "source": f"Local AppStream metadata — {xml_path.name}"}

    return None


def stale_appstream(r: dict) -> dict:
    """The installed version's AppStream notes, used when nothing newer could be found."""
    r["_version_mismatch"] = True
    r["source"] = (
        f"{r.get('source') or 'Local AppStream metadata'}"
        "  [installed version — may not include the update]"
    )
    return r
