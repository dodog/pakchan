"""Loading the package list, checking for updates, footer and counts."""

import logging
import threading
from datetime import datetime

from gi.repository import GLib

from ..changelog import mappings
from ..changelog.mappings import refresh_mappings_bg
from ..i18n import _, ngettext
from ..model import Package
from ..net import is_offline, reset_host_state, set_network_available
from ..system.aur import refresh_aur_meta_bg
from ..system.flatpak_index import flatpak_index_preload_bg
from ..system.packages import enrich_pkg, get_all_packages_fast
from ..system.updates import apply_updates, check_updates_online, updates_from_versions
from ..util import aur_helper

log = logging.getLogger("pakchan.loading")


class LoadingMixin:
    """Loading the package list, checking for updates, footer and counts."""

    def _local_db_has_pending(self) -> bool:
        installed = {
            p.name: p.version for p in self.all_packages if p.repo == "pacman" and p.installed
        }
        avail = {
            n: i.get("version", "") for n, i in self.pacman_sync_full.items() if n in installed
        }
        return bool(updates_from_versions(avail, installed, stop_at_first=True))

    def _update_counts_label(self):
        """Rebuild the "N packages · N selected" label under the list."""
        pool = self.filtered
        flt = self.current_filter
        q = self.search.get_text().lower().strip()
        n = len(pool)
        n_upd = sum(1 for p in pool if p.has_update and p.installed)
        checked = self._checked_count()
        parts = [ngettext("{n} package", "{n} packages", n).format(n=n)]
        if flt != "updates" and n_upd:
            parts.append(ngettext("{n} with updates", "{n} with updates", n_upd).format(n=n_upd))
        n_extra = len(self.search_extra_results)
        if q and n_extra:
            parts.append(
                ngettext("{n} available to install", "{n} available to install", n_extra).format(
                    n=n_extra
                )
            )
        elif q:
            parts.append(_("search results"))
        elif flt == "all" and n_extra:
            parts.append(ngettext("{n} popular pick", "{n} popular picks", n_extra).format(n=n_extra))
        if q and q in self._fp_searching:
            parts.append(_("searching Flatpak…"))
        if checked:
            parts.append(ngettext("{n} selected", "{n} selected", checked).format(n=checked))
        text = " · ".join(parts)
        self.count_lbl.set_text(text)
        self.count_lbl.set_tooltip_text(text)

    def _update_footer(self):
        pkgs = self.all_packages
        n_p = sum(1 for p in pkgs if p.repo == "pacman")
        n_a = sum(1 for p in pkgs if p.repo == "aur")
        n_f = sum(1 for p in pkgs if p.repo == "flatpak")
        n_s = sum(1 for p in pkgs if p.repo == "snap")
        n_upd = sum(1 for p in pkgs if p.has_update)
        flt = self.current_filter
        if flt == "installed":
            self.footer.set_text(
                " · ".join(
                    (
                        ngettext("{n} package total", "{n} packages total", len(pkgs)).format(
                            n=len(pkgs)
                        ),
                        ngettext("{n} update available", "{n} updates available", n_upd).format(
                            n=n_upd
                        ),
                        f"Pacman {n_p}  AUR {n_a}  Flatpak {n_f}  Snap {n_s}",
                    )
                )
            )
        elif flt == "all":
            n_extra = len(self.search_extra_results)
            text = ngettext("{n} installed", "{n} installed", len(pkgs)).format(n=len(pkgs))
            if n_extra:
                text += " · " + ngettext(
                    "{n} popular pick to explore", "{n} popular picks to explore", n_extra
                ).format(n=n_extra)
            self.footer.set_text(text)
        elif flt == "updates":
            self.footer.set_text(
                ngettext("{n} pending update", "{n} pending updates", n_upd).format(n=n_upd)
            )
        elif flt == "explicit":
            n_exp = sum(1 for p in pkgs if p.is_explicit)
            self.footer.set_text(
                ngettext(
                    "{n} explicitly installed (not installed as a dependency)",
                    "{n} explicitly installed (not installed as a dependency)",
                    n_exp,
                ).format(n=n_exp)
            )
        elif flt == "orphans":
            n_orph = sum(1 for p in pkgs if p.is_orphan)
            self.footer.set_text(
                ngettext(
                    "{n} orphan — dependencies that nothing needs any more",
                    "{n} orphans — dependencies that nothing needs any more",
                    n_orph,
                ).format(n=n_orph)
            )
        else:
            src_count = sum(1 for p in pkgs if p.repo == flt)
            src_upd = sum(1 for p in pkgs if p.repo == flt and p.has_update)
            text = ngettext("{source}: {n} installed", "{source}: {n} installed", src_count).format(
                source=flt.title(), n=src_count
            )
            if src_upd:
                text += " · " + ngettext(
                    "{n} with updates", "{n} with updates", src_upd
                ).format(n=src_upd)
            self.footer.set_text(text)
        if self._update_status:
            self.footer.set_text(f"{self.footer.get_text()} · {self._update_status}")

    def _load_packages(self):
        self.stack.set_visible_child_name("loading")
        self.status_page.set_title(_("Loading packages…"))
        self.status_page.set_description(_("Reading local package databases"))
        self.all_packages = []
        self.selected_pkg = None
        self._packages_loaded = False
        flatpak_index_preload_bg(reload=True)  # catalogs may have changed since the last load
        threading.Thread(target=self._fetch_all, daemon=True).start()

    def _fetch_all(self):
        try:
            pkgs, sync_full, sync_ok = get_all_packages_fast()
        except Exception:  # thread boundary: the spinner must end
            log.exception("loading the package list crashed")
            pkgs, sync_full, sync_ok = [], {}, False
        GLib.idle_add(self._on_loaded, pkgs, sync_full, sync_ok)

    def _on_loaded(self, pkgs: list, sync_full: dict, sync_ok: bool):
        self.all_packages = pkgs
        self.pacman_sync_full = (
            sync_full  # {name: info} for every repo package — powers search-for-installables
        )
        # Cached "available to install" results are now stale
        self._available_cache: dict = {}
        self.search_extra_results: list = []
        # Show the banner when the sync databases could not be read
        self.sync_banner.set_revealed(not sync_ok and bool(pkgs))
        self._packages_loaded = True

        if not pkgs:
            self.status_page.set_title(_("No packages found"))
            self.status_page.set_description(_("Could not read the local package database."))
            self._open_pending_file()
            return False

        self.stack.set_visible_child_name("main")
        try:
            self._populate_list()
        finally:
            if not mappings.MAPPINGS_LOADED:
                refresh_mappings_bg()
            refresh_aur_meta_bg()
            self._start_update_check()
            self._announce_refresh_result()
        self._open_pending_file()
        return False

    def _announce_refresh_result(self):
        """After "Refresh databases": what the new package lists show is waiting."""
        if not self._announce_refresh:
            return
        self._announce_refresh = False
        n = sum(1 for p in self.all_packages if p.has_update)
        if n:
            self._show_toast(
                ngettext(
                    "Databases refreshed — {n} update waiting.",
                    "Databases refreshed — {n} updates waiting.",
                    n,
                ).format(n=n),
                button_label=_("Show updates"),
                button_cb=lambda *_a: self._on_filter(None, "updates"),
            )
        else:
            self._show_toast(_("Databases refreshed — nothing to update."))

    def _start_update_check(self):
        """Update info from local data; online check (mirrors, AUR, Flathub) runs in the background and refines it."""
        if self._update_busy:
            self._update_pending = True
            return
        self._update_busy = True
        self._update_offline = False
        self._update_status = _("checking for newer updates…")
        self._update_footer()
        threading.Thread(target=self._bg_updates, args=(aur_helper(),), daemon=True).start()

    def _on_network_changed(self, _monitor, available):
        """When the connection returns: forget skipped hosts, drop lookups that failed
        only because we were offline, and retry what is on screen."""
        set_network_available(bool(available))
        if not available:
            return
        reset_host_state()
        if not mappings.MAPPINGS_LOADED:
            refresh_mappings_bg()
        for p in self.all_packages:
            if p.changelog and p.changelog.get("_incomplete"):
                p.changelog = None
        # What could not be looked up while offline may be found now
        for p in (*self.all_packages, *self._available_cache.values()):
            p.enrich_tried = False
        if self.selected_pkg is not None and self.current_tab == "changelog":
            self._render_detail()  # starts a fresh lookup for dropped results
        if self._update_offline:  # the last check could not reach the servers
            self._start_update_check()

    def _bg_updates(self, helper):
        try:
            results = check_updates_online(helper)
        except Exception:  # thread boundary: {} means "could not check"
            log.exception("the online update check crashed")
            results = {}
        GLib.idle_add(self._on_updates_checked, results)

    def _on_updates_checked(self, results: dict):
        self._update_busy = False
        changed, failed = apply_updates(self.all_packages, results)
        labels = {"pacman": "Pacman", "aur": "AUR", "flatpak": "Flatpak"}
        stamp = datetime.now().strftime("%H:%M")
        if not results or len(failed) == len(results):
            self._update_offline = True
            self._update_status = (
                _("offline — showing results from the last sync")
                if is_offline()
                else _("couldn't check online — showing results from the last sync")
            )
        elif failed:
            self._update_status = _("updates checked {time} ({sources} unavailable)").format(
                time=stamp, sources=", ".join(labels.get(f, f) for f in failed)
            )
        else:
            self._update_status = _("updates checked {time}").format(time=stamp)
        if changed and not self.search.get_text().strip():
            self._populate_list()  # also refreshes counts and footer
        else:
            self._update_footer()
        if self._update_pending:
            self._update_pending = False
            self._start_update_check()
        return False

    def _enrich_bg(self, pkg: Package):
        try:
            enrich_pkg(pkg)
        except Exception:  # thread boundary: the finally below still ends the busy state
            log.exception("enriching %s crashed", pkg.name)
        finally:
            GLib.idle_add(self._enrich_done, pkg)

    def _is_selected(self, pkg: Package) -> bool:
        sp = self.selected_pkg
        return sp is not None and sp.repo == pkg.repo and sp.name == pkg.name

    def _enrich_done(self, pkg: Package):
        self._enrich_inflight.discard(pkg.cl_key)
        if self._is_selected(pkg):
            self.d_name.set_markup(
                f"<b>{GLib.markup_escape_text(pkg.display_name or pkg.name)}</b>"
            )
            self.d_desc.set_text(pkg.description or _("No description available."))
            if self.current_tab == "info":
                self._render_detail()
        return False
