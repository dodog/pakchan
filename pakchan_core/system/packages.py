"""Listing installed packages from every source, and filling in one package's details."""

import os
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..config import get_setting
from ..model import Package
from ..net import http_get_json
from ..util import cmd_exists, dbg, run
from .aur import aur_versions
from .flatpak_index import flatpak_app_info
from .local_db import (
    PACMAN_LOCAL,
    pkg_name_from_dir,
    read_local_db,
    read_sync_db,
    reverse_deps,
)
from .updates import (
    installed_flatpak_versions,
    pending_flatpak_updates_cached,
    updates_from_versions,
)


def _fmt_bytes(s: str) -> str:
    try:
        b = int(s)
        if b >= 1_073_741_824:
            return f"{b / 1_073_741_824:.1f} GiB"
        if b >= 1_048_576:
            return f"{b / 1_048_576:.1f} MiB"
        if b >= 1024:
            return f"{b / 1024:.1f} KiB"
        return f"{b} B"
    except (ValueError, TypeError):
        return s


def _preferred_lang_code() -> str:
    """Locale language codebto pick a localized .desktop Name."""
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        val = os.environ.get(var, "")
        if val and val not in ("C", "POSIX"):
            code = val.split(":")[0].split(".")[0].split("_")[0]
            if code:
                return code.lower()
    return ""


def _parse_desktop_meta(desktop_path: Path, lang: str = "") -> tuple[str | None, str | None, bool]:
    """Read Icon=, Name=, and NoDisplay= from a .desktop file's entry."""
    try:
        text = desktop_path.read_text(errors="replace")
    except OSError:
        return None, None, False
    in_section = False
    icon = None
    name_plain = None
    name_localized = None
    no_display = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            in_section = line == "[Desktop Entry]"
            continue
        if not in_section:
            continue
        if line.startswith("Icon="):
            icon = line.split("=", 1)[1].strip() or icon
        elif line.startswith("Name="):
            name_plain = line.split("=", 1)[1].strip() or name_plain
        elif lang and line.startswith(f"Name[{lang}]="):
            name_localized = line.split("=", 1)[1].strip() or name_localized
        elif line.startswith("NoDisplay="):
            no_display = line.split("=", 1)[1].strip().lower() == "true"
    return icon, (name_localized or name_plain), no_display


# Suffixes marking a .desktop file as a companion tool, not the main app
_AUXILIARY_DESKTOP_SUFFIXES = (
    "-settings",
    "-preferences",
    "-prefs",
    "-config",
    "-configuration",
    "-setup",
    "-properties",
    "-manager",
    "-uninstall",
    "-uninstaller",
    "-about",
    "-wizard",
    "-autostart",
    "-service",
    "-daemon",
    "-tray",
    "-background",
    "-kcm",
    "-mimeinfo",
    "-nautilus",
    "-thunar",
)


def _desktop_entries_info() -> dict[str, tuple[str, str]]:
    """For each installed package, resolve its .desktop icon and display name."""
    lang = _preferred_lang_code()
    result: dict[str, tuple[str, str]] = {}
    if not PACMAN_LOCAL.exists():
        return result
    for pkg_dir in PACMAN_LOCAL.iterdir():
        files_path = pkg_dir / "files"
        if not files_path.exists():
            continue
        try:
            text = files_path.read_text(errors="replace")
        except OSError:
            continue
        desktop_rel_paths = [
            line.strip()
            for line in text.splitlines()
            if "share/applications/" in line and line.strip().endswith(".desktop")
        ]
        if not desktop_rel_paths:
            continue
        pkg_name = pkg_name_from_dir(pkg_dir.name)
        # A package can own more than one .desktop file
        candidates = []
        for rel in desktop_rel_paths:
            path = Path("/" + rel.lstrip("/"))
            icon, dname, no_display = _parse_desktop_meta(path, lang)
            stem = path.stem.lower()
            is_auxiliary = stem.endswith(_AUXILIARY_DESKTOP_SUFFIXES)
            candidates.append((no_display, is_auxiliary, len(stem), icon, dname))
        candidates.sort(key=lambda c: c[:3])
        icon_name = ""
        display_name = ""
        for _no_display, _is_auxiliary, _stem_len, icon, dname in candidates:
            if icon and not icon_name:
                icon_name = icon
            if dname and not display_name:
                display_name = dname
            if icon_name and display_name:
                break
        result[pkg_name] = (icon_name, display_name)
    return result


def _to_int(s: str) -> int:
    try:
        return int(s)
    except (ValueError, TypeError):
        return 0


def _load_pacman_aur(local_db: dict, sync_names: set, sync_full: dict | None = None) -> list:
    """The installed pacman and AUR packages, with the updates the local databases show."""
    installed = {n: i.get("version", "") for n, i in local_db.items()}
    pacman_pending = updates_from_versions(
        {n: i.get("version", "") for n, i in (sync_full or {}).items()},
        {n: v for n, v in installed.items() if n in sync_names},
    )
    foreign = {n: v for n, v in installed.items() if n not in sync_names}
    aur_pending = updates_from_versions(aur_versions(foreign), foreign)
    desktop_info = _desktop_entries_info()
    required_by, optional_for = reverse_deps(local_db)

    pkgs = []
    for name, info in sorted(local_db.items()):
        reason = info.get("reason", "0").strip()
        version = info["version"]
        if name in sync_names:
            repo = "pacman"
            new_ver = pacman_pending.get(name, "")
        else:
            repo = "aur"
            new_ver = aur_pending.get(name, "")
        raw_size = info.get("size", "")
        try:
            size_bytes = int(raw_size) if raw_size else 0
        except ValueError:
            size_bytes = 0
        icon_name, display_name = desktop_info.get(name, ("", ""))
        pkgs.append(
            Package(
                name=name,
                version=version,
                new_version=new_ver,
                description=info.get("desc", ""),
                repo=repo,
                installed_size=_fmt_bytes(raw_size),
                size_bytes=size_bytes,
                license=info.get("license", ""),
                url=info.get("url", ""),
                depends=info.get("depends", ""),
                is_dep=(reason == "1"),
                has_desktop_entry=(name in desktop_info),
                icon_name=icon_name,
                display_name=display_name,
                optdepends=info.get("optdepends", ""),
                provides=info.get("provides", ""),
                conflicts=info.get("conflicts", ""),
                replaces=info.get("replaces", ""),
                install_date=_to_int(info.get("installdate", "")),
                required_by=required_by.get(name, []),
                optional_for=optional_for.get(name, []),
            )
        )
    return pkgs


def _load_flatpak() -> list:
    if not cmd_exists("flatpak"):
        return []
    fp_pending = pending_flatpak_updates_cached()  # local cache only; online check follows
    fp_versions = installed_flatpak_versions()
    lang = _preferred_lang_code()
    flatpak_dirs = [
        (d, installation)
        for d, installation in [
            (Path("/var/lib/flatpak/app"), "system"),
            (Path.home() / ".local/share/flatpak/app", "user"),
        ]
        if d.exists()
    ]
    export_app_dirs = [
        Path("/var/lib/flatpak/exports/share/applications"),
        Path.home() / ".local/share/flatpak/exports/share/applications",
    ]
    seen: set[str] = set()
    pkgs = []
    for base, installation in flatpak_dirs:
        try:
            entries = sorted(base.iterdir())
        except PermissionError:
            continue
        for app_dir in entries:
            app_id = app_dir.name
            if app_id in seen or "." not in app_id:
                continue
            seen.add(app_id)
            ver = _flatpak_installed_version(app_dir, fp_versions.get(app_id, ""))
            display_name = ""
            for export_dir in export_app_dirs:
                desktop_path = export_dir / f"{app_id}.desktop"
                if desktop_path.exists():
                    _icon, dname, _no_display = _parse_desktop_meta(desktop_path, lang)
                    if dname:
                        display_name = dname
                        break
            pkgs.append(
                Package(
                    name=app_id,
                    version=ver,
                    new_version=fp_pending.get(app_id, ""),
                    description="",
                    repo="flatpak",
                    has_desktop_entry=True,  # Flatpak apps always ship a .desktop file
                    icon_name=app_id,  # Flatpak exports its icon under the app ID
                    display_name=display_name,
                    installation=installation,
                )
            )
    return pkgs


def _load_snap() -> list:
    if not cmd_exists("snap"):
        return []
    out, _, rc = run(["snap", "list"], timeout=15)
    if rc != 0 or not out:
        return []
    pkgs = []
    lines = out.splitlines()
    if lines and lines[0].startswith("Name"):
        lines = lines[1:]
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[0] not in ("snapd",):
            pkgs.append(
                Package(
                    name=parts[0],
                    version=parts[1],
                    new_version="",
                    description="",
                    repo="snap",
                    icon_name=parts[0],  # best-effort guess; falls back gracefully if unresolved
                )
            )
    return pkgs


def _flatpak_installed_version(app_dir: Path, cli_version: str = "") -> str:
    """Prefer the version from `flatpak list`. Without it (flatpak did not answer), the branch
    from the deploy folder: app/<id>/<arch>/<branch>/..., with `current` pointing at
    <arch>/<branch>."""
    if cli_version:
        return cli_version
    try:
        current = os.readlink(app_dir / "current")
        if current.rstrip("/").rsplit("/", 1)[-1]:
            return current.rstrip("/").rsplit("/", 1)[-1]
    except OSError:
        pass  # no `current` link: look at the folders themselves
    try:
        for arch_dir in sorted(app_dir.iterdir()):
            if arch_dir.name == "current" or not arch_dir.is_dir():
                continue
            for branch_dir in sorted(arch_dir.iterdir()):
                if branch_dir.is_dir():
                    return branch_dir.name
    except OSError as e:
        dbg(f"[flatpak] could not read {app_dir}: {e}")
    return "installed"


def get_all_packages_fast() -> tuple[list, dict, bool]:
    """Parallel loading pacman/AUR, Flatpak/Snap"""
    local_db = read_local_db()
    sync_names, sync_full, sync_ok = read_sync_db()

    with ThreadPoolExecutor(max_workers=3) as ex:
        f_pacaur = ex.submit(_load_pacman_aur, local_db, sync_names, sync_full)
        f_flatpak = ex.submit(_load_flatpak if get_setting("source_flatpak") else list)
        f_snap = ex.submit(_load_snap if get_setting("source_snap") else list)
        pacaur_pkgs = f_pacaur.result()
        if not get_setting("source_aur"):
            pacaur_pkgs = [p for p in pacaur_pkgs if p.repo != "aur"]
        flatpak_pkgs = f_flatpak.result()
        snap_pkgs = f_snap.result()

    all_pkgs = sorted(pacaur_pkgs + flatpak_pkgs + snap_pkgs, key=lambda p: p.name.lower())
    return all_pkgs, sync_full, sync_ok


def enrich_pkg(pkg: Package):
    """Fill in missing fields when a package is selected. Tried once per package (enrich_tried):
    what could not be found is not looked for again at every selection."""
    pkg.enrich_tried = True
    if pkg.repo == "flatpak":
        # 1. The downloaded catalogs (a look-up in the index, no file is read)
        if not pkg.description or not pkg.url or not pkg.display_name:
            info = flatpak_app_info(pkg.name)
            if info.get("description") and not pkg.description:
                pkg.description = info["description"]
            if info.get("url") and not pkg.url:
                pkg.url = info["url"]
            if info.get("name") and not pkg.display_name:
                pkg.display_name = info["name"]

        # 2. flatpak info subprocess (only an installed app has anything to tell)
        if pkg.installed and (not pkg.description or not pkg.url or not pkg.installed_size):
            out, _, rc = run(["flatpak", "info", pkg.name])
            if rc == 0:
                for line in out.splitlines():
                    if ":" in line:
                        k, _, v = line.partition(":")
                        k, v = k.strip(), v.strip()
                        if k == "Summary" and not pkg.description:
                            pkg.description = v
                        elif k == "Homepage" and not pkg.url:
                            pkg.url = v
                        elif k == "Installed" and not pkg.installed_size:
                            pkg.installed_size = v
                        elif k == "Version" and not pkg.version:
                            pkg.version = v

        # 3. Flathub REST API last resort
        if not pkg.description:
            data = http_get_json(
                f"https://flathub.org/api/v2/appstream/{urllib.parse.quote(pkg.name)}"
            )
            if data and isinstance(data, dict):
                pkg.description = data.get("summary") or data.get("name") or ""
                if not pkg.url:
                    urls = data.get("project_urls") or {}
                    pkg.url = urls.get("homepage") or urls.get("Homepage") or ""

    elif pkg.repo == "snap" and (not pkg.description or not pkg.url):
        out, _, rc = run(["snap", "info", pkg.name])
        if rc == 0:
            for line in out.splitlines():
                if line.startswith("summary:"):
                    pkg.description = line.split(":", 1)[1].strip().strip("'\"")
                elif line.startswith("website:"):
                    pkg.url = line.split(":", 1)[1].strip()
