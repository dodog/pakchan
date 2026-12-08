"""Packages that can be installed, shown among the search results."""

import logging
import threading
import time

from gi.repository import GLib

from ..config import get_setting
from ..model import Package
from ..system.aur import aur_index_ok, aur_search
from ..system.flatpak_index import FP_CACHE_TTL, flatpak_search, flatpak_search_cached
from ..util import cmd_exists

log = logging.getLogger("pakchan.aur-meta")

# Curated list of well-known apps to fill the "All" tab
POPULAR_PACMAN_NAMES = [
    "firefox",
    "thunderbird",
    "libreoffice-fresh",
    "gimp",
    "inkscape",
    "blender",
    "vlc",
    "mpv",
    "obs-studio",
    "kdenlive",
    "audacity",
    "krita",
    "shotcut",
    "handbrake",
    "gnome-boxes",
    "virtualbox",
    "wine",
    "htop",
    "neofetch",
    "keepassxc",
    "transmission-gtk",
    "qbittorrent",
    "filezilla",
    "gparted",
    "timeshift",
    "bleachbit",
    "steam",
    "lutris",
    "gedit",
    "kate",
    "geany",
    "flameshot",
    "peek",
    "deluge",
    "remmina",
    "digikam",
    "shotwell",
    "darktable",
    "rawtherapee",
    "musescore",
    "godot",
    "syncthing",
    "nextcloud-client",
]


class AvailableMixin:
    """Packages that can be installed, shown among the search results."""

    def _available_pkg(self, repo: str, name: str, **fields) -> Package:
        """Not installed Package for a search result. Kept in a cache"""
        key = f"{repo}:{name}"
        pkg = self._available_cache.get(key)
        if pkg is None:
            pkg = Package(name=name, version="", repo=repo, installed=False, **fields)
            self._available_cache[key] = pkg
        return pkg

    def _available_from_info(self, repo: str, name: str, info: dict) -> Package:
        """A pacman or AUR search result, from its database entry."""
        return self._available_pkg(
            repo,
            name,
            new_version=info.get("version", "?"),
            description=info.get("desc", ""),
            license=info.get("license", ""),
            url=info.get("url", ""),
            depends=info.get("depends", ""),
        )

    def _find_installable_matches(self, q: str, limit: int = 150) -> list:
        """Search the pacman sync db."""
        if not q or not self.pacman_sync_full:
            return []
        installed_names = {p.name for p in self.all_packages}
        scored = []
        for name, info in self.pacman_sync_full.items():
            if name in installed_names:
                continue
            name_l = name.lower()
            if name_l == q:
                rank = 0
            elif name_l.startswith(q):
                rank = 1
            elif q in name_l:
                rank = 2
            elif q in info.get("desc", "").lower():
                rank = 3
            else:
                continue
            scored.append((rank, len(name), name, info))
        scored.sort(key=lambda t: (t[0], t[1], t[2]))
        return [
            self._available_from_info("pacman", name, info) for _, _, name, info in scored[:limit]
        ]

    def _find_installable_flatpak_matches(self, q: str, limit: int = 60) -> list:
        if not q or not get_setting("source_flatpak"):
            return []
        raw = flatpak_search_cached(q)
        if raw is None:
            self._start_flatpak_search(q)
            return []
        installed_ids = {p.name for p in self.all_packages if p.repo == "flatpak"}
        scored = []
        for r in raw:
            app_id = r["app_id"]
            if app_id in installed_ids:
                continue
            name_l = r["name"].lower()
            id_l = app_id.lower()
            if name_l == q or id_l == q:
                rank = 0
            elif name_l.startswith(q) or id_l.startswith(q):
                rank = 1
            elif q in name_l or q in id_l:
                rank = 2
            elif q in r.get("desc", "").lower():
                rank = 3
            else:
                rank = 4  # flatpak search already filtered — keep, just ranked last
            scored.append((rank, len(app_id), app_id, r))
        scored.sort(key=lambda t: (t[0], t[1], t[2]))
        return [
            self._available_pkg(
                "flatpak",
                app_id,
                new_version=r.get("version", "?"),
                description=r.get("desc", ""),
                url=r.get("url", ""),
                remote=r.get("remote", "flathub"),
                icon_name=app_id,
                display_name=r.get("name", ""),
            )
            for _, _, app_id, r in scored[:limit]
        ]

    def _start_flatpak_search(self, q: str):
        if q in self._fp_searching or not cmd_exists("flatpak"):
            return
        if time.monotonic() - self._fp_done.get(q, -1e9) < FP_CACHE_TTL:
            return  # it already ran and found nothing usable (failed or timed out)
        self._fp_searching.add(q)

        def work():
            try:
                flatpak_search(q)
            except Exception:  # thread boundary: _fp_searching must be cleared
                log.exception("Flatpak search for %r crashed", q)
            GLib.idle_add(self._flatpak_search_done, q)

        threading.Thread(target=work, daemon=True).start()

    def _flatpak_search_done(self, q: str):
        self._fp_searching.discard(q)
        self._fp_done[q] = time.monotonic()
        if self.search.get_text().lower().strip() == q:  # still the search on screen
            self._populate_list()

    def _find_installable_aur_matches(self, q: str, limit: int = 150) -> list:
        if not q or not get_setting("source_aur"):
            return []
        installed_names = {p.name for p in self.all_packages}
        found = aur_search(q, installed_names, limit)
        if not found and not aur_index_ok():
            log.warning(
                "search ran but the AUR index is not built yet "
                "(background fetch not done, or it failed — check earlier "
                "[aur-meta] messages above)"
            )
        return [self._available_from_info("aur", name, info) for name, info in found]

    def _popular_candidates(self) -> list:
        """Popular not-currently-installed apps."""
        installed_names = {p.name for p in self.all_packages}
        out = []
        for name in POPULAR_PACMAN_NAMES:
            if name in installed_names:
                continue
            info = self.pacman_sync_full.get(name)
            if not info:
                continue
            out.append(self._available_from_info("pacman", name, info))
        return out

    def _install_one(self, pkg: Package):
        # The package is passed on directly, its checkbox is not touched: if the dialog is
        # cancelled nothing stays selected, and it will not be part of the next Apply
        self._confirm_and_apply([pkg])
