"""Menu actions: install a package file, refresh the package databases."""

import logging
import os
import shutil
import threading
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from ..config import get_setting
from ..i18n import _
from ..system.apply_plan import (
    file_install_command,
    flatpak_file_command,
    refresh_command,
)
from ..system.aur import refresh_aur_meta_now
from ..system.flatpak_file import describe_flatpak_file, flatpak_file_kind, read_flatpakref
from ..system.flatpak_remotes import SCOPES, flatpak_remote_urls
from ..system.local_file import (
    compare_versions,
    describe_file_install,
    is_pkg_file,
    pkg_file_info,
    stage_package_file,
)
from ..system.updates import pacman_file_preview
from ..util import bullet_list, cmd_exists

log = logging.getLogger("pakchan.actions")


class SystemActionsMixin:
    """Menu actions: install a package file, refresh the package databases."""

    _file_check_busy = False  # a package file is being read
    _packages_loaded = False  # the package list is read (a file opened at startup waits)
    _pending_file = None  # file given at startup, offered once the list is loaded
    _announce_refresh = False  # after a refresh: LoadingMixin says what is waiting once loaded

    def _is_busy(self) -> bool:
        if self.action_running or self._file_check_busy:
            self._show_toast(_("Another action is still running."))
            return True
        return False

    def _alert(self, heading: str, body: str):
        dlg = Adw.AlertDialog(heading=heading, body=body)
        dlg.add_response("ok", _("OK"))
        dlg.present(self)

    def _failed_run(self, status: int, what: str):
        """A command of a menu action failed: say so, and offer the log."""
        detail = self._last_error_snippet()
        self.update_status_lbl.set_text(what)
        self._show_toast(
            self._failure_message(detail, status),
            timeout=0,
            button_label=_("View log"),
            button_cb=self._reveal_update_log,
        )

    def _panel_log(self, text: str):
        """A line in the progress panel's log, for a step Pakchan does itself (no command)."""
        if getattr(self, "_last_run_used_vte", False):
            try:
                self.vte_term.feed(f"\r\n{text}\r\n".encode())
            except (AttributeError, TypeError):
                log.debug("could not write to the terminal: %s", text)
        else:
            self._append_update_output(text + "\n")

    # ── Install a package file ────────────────────────────────────────────────

    def open_file(self, path: str, extra: int = 0):
        """A file given to the app (command line, file manager): the same as Install from file."""
        if extra:
            self._show_toast(_("Only one file is installed at a time; the others were skipped."))
        if not (is_pkg_file(path) or flatpak_file_kind(path)):
            self._show_toast(
                _(
                    "Only package files (*.pkg.tar.*) and Flatpak files "
                    "(*.flatpak, *.flatpakref) can be installed this way."
                )
            )
            return
        if not self._packages_loaded:  # installed versions are needed to describe the file
            self._pending_file = path
            return
        self._offer_file_install(path)

    def _open_pending_file(self):
        path, self._pending_file = self._pending_file, None
        if path:
            self._offer_file_install(path)

    def _on_install_file(self, *_a):
        if self._is_busy():
            return
        flt = Gtk.FileFilter()
        flt.set_name(_("Package and Flatpak files"))
        for pattern in ("*.pkg.tar", "*.pkg.tar.*", "*.flatpak", "*.flatpakref"):
            flt.add_pattern(pattern)
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dlg = Gtk.FileDialog()
        dlg.set_title(_("Install from a package file"))
        dlg.set_filters(filters)
        dlg.set_default_filter(flt)
        dlg.open(self, None, self._on_file_chosen)

    def _on_file_chosen(self, dlg, result):
        try:
            gfile = dlg.open_finish(result)
        except GLib.Error:  # closed without choosing a file
            return
        path = gfile.get_path() if gfile is not None else None
        if path:
            self._offer_file_install(path)

    def _on_file_drop(self, _target, value, _x, _y) -> bool:
        """A file dropped on the window."""
        path = value.get_path() if value is not None else None
        if not path or not (is_pkg_file(path) or flatpak_file_kind(path)):
            self._show_toast(
                _(
                    "Only package files (*.pkg.tar.*) and Flatpak files "
                    "(*.flatpak, *.flatpakref) can be installed this way."
                )
            )
            return False
        self._offer_file_install(path)
        return True

    def _drop_file_tmp(self):
        """Remove the private copy of the package file."""
        folder, self._file_tmp_dir = self._file_tmp_dir, None
        if folder:
            shutil.rmtree(folder, ignore_errors=True)

    def _offer_file_install(self, path: str):
        """Copy the file, read it and what installing it would do, then ask."""
        kind = flatpak_file_kind(path)
        if kind:
            self._offer_flatpak_file(path, kind)
            return
        if not is_pkg_file(path):
            self._show_toast(_("That is not a package file or a Flatpak file."))
            return
        if file_install_command(path) is None:
            self._show_toast(_("That file name cannot be used."))
            return
        if self._is_busy():
            return
        installed = {
            p.name: p.version
            for p in self.all_packages
            if p.repo in ("pacman", "aur") and p.installed
        }
        self._file_check_busy = True
        self.footer.set_text(_("Reading the package file…"))
        threading.Thread(target=self._bg_file_check, args=(path, installed), daemon=True).start()

    def _bg_file_check(self, path: str, installed: dict):
        copy, folder = None, None
        info, error, items, problem, cmp, old = None, "", None, None, None, None
        try:
            # pacman runs as root and may not reach where the user can (a network share
            # opened in the file manager): everything below works on a private copy
            copy, folder = stage_package_file(path)
            info, error = pkg_file_info(copy)
            if info:
                items, problem = pacman_file_preview(copy)
                old = installed.get(info["name"])
                if old:
                    cmp = compare_versions(info["version"], old)
        except OSError as e:
            error = _("the file could not be copied: {reason}").format(reason=e.strerror or e)
        except Exception:
            log.exception("reading %s crashed", path)
            info, error = None, _("reading the file failed unexpectedly")
        GLib.idle_add(
            self._file_check_done, path, copy, folder, info, error, items, problem, cmp, old
        )

    def _file_check_done(self, path, copy, folder, info, error, items, problem, cmp, old):
        self._file_check_busy = False
        self._update_footer()
        name = Path(path).name
        if info is None or problem:
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
            if info is None:
                self._alert(
                    _("This file cannot be read"),
                    _("{name}\n\npacman says: {error}").format(name=name, error=error),
                )
            else:
                self._alert(
                    _("This package cannot be installed"),
                    _("Pacman refuses it:\n{reasons}").format(reasons=bullet_list(problem, 6)),
                )
            return False
        self._drop_file_tmp()  # a copy that was never used must not be forgotten about
        self._file_tmp_dir = folder
        needed = [f"{n} {v}" for n, v in (items or []) if n != info["name"]]
        body = (
            _("File: {name}").format(name=name)
            + "\n\n"
            + describe_file_install(info, needed, old, cmp, self._local_db_has_pending())
        )
        if items is None:
            body += "\n\n" + _("What else pacman installs with it could not be previewed.")
        dlg = Adw.AlertDialog(heading=_("Install this package file?"), body=body)
        dlg.add_response("cancel", _("Cancel"))
        dlg.add_response("install", _("Install"))
        dlg.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("cancel")  # a file from outside: never one Enter away
        dlg.set_close_response("cancel")
        dlg.connect("response", lambda _d, response: self._install_file(copy, response))
        dlg.present(self)
        return False

    def _install_file(self, path: str, response: str = "install"):
        """Install the package file at `path` (the private copy) if the answer was Install."""
        if response != "install":
            self._drop_file_tmp()
            return
        cmd = file_install_command(path)
        if cmd is None:
            self._drop_file_tmp()
            self._show_toast(_("That file name cannot be used."))
            return
        if self._busy_toast():
            self._drop_file_tmp()  # the private copy made for this install is not needed now
            return
        # The folder is removed when the command ends, and the usual reload follows. A file can
        # need newer packages than the system has, hence the hint when it fails.
        self._run_single(
            cmd,
            "Installing",
            1,
            text=_("Installing {name}…").format(name=Path(path).name),
            failure_hint=True,
        )

    # ── Install a Flatpak file (.flatpakref or .flatpak bundle) ──────────────

    def _offer_flatpak_file(self, path: str, kind: str):
        """Copy the file, read it if it can be read, then ask whether (and where) to install."""
        if not cmd_exists("flatpak"):
            self._show_toast(_("Flatpak is not installed."))
            return
        if self._is_busy():
            return
        self._file_check_busy = True
        self.footer.set_text(_("Reading the file…"))
        threading.Thread(target=self._bg_flatpak_file_check, args=(path, kind), daemon=True).start()

    def _bg_flatpak_file_check(self, path: str, kind: str):
        copy, folder, info, error, known = None, None, None, "", False
        try:
            # Copied for the same reason as a package file: a network folder may not be
            # reachable by every process, and what is shown is what gets installed
            copy, folder = stage_package_file(path)
            if kind == "ref":
                info, error = read_flatpakref(copy)
                if info and info["url"]:
                    known = info["url"].rstrip("/") in flatpak_remote_urls()
            else:
                info = {"size": os.path.getsize(copy)}
        except OSError as e:
            error = _("The file could not be copied: {reason}").format(reason=e.strerror or e)
        except Exception:
            log.exception("reading %s crashed", path)
            info, error = None, _("Reading the file failed unexpectedly.")
        GLib.idle_add(self._flatpak_file_checked, path, copy, folder, kind, info, error, known)

    def _flatpak_file_checked(self, path, copy, folder, kind, info, error, known):
        self._file_check_busy = False
        self._update_footer()
        name = Path(path).name
        if info is None:
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
            self._alert(
                _("This file cannot be read"),
                _("{name}\n\n{error}").format(name=name, error=error),
            )
            return False
        self._drop_file_tmp()
        self._file_tmp_dir = folder
        preference = get_setting("flatpak_install_scope")
        body = _("File: {name}").format(name=name) + "\n\n" + describe_flatpak_file(kind, info, known)
        dlg = Adw.AlertDialog(heading=_("Install this Flatpak file?"))
        dlg.add_response("cancel", _("Cancel"))
        if preference in SCOPES:
            if preference == "system":
                body += "\n\n" + _("It is installed for all users (system).")
            else:
                body += "\n\n" + _("It is installed for you only (user).")
            dlg.add_response("install", _("Install"))
            dlg.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
        else:
            body += "\n\n" + _("Where should it be installed?")
            dlg.add_response("user", _("Only for me"))
            dlg.add_response("system", _("For all users"))
            dlg.set_response_appearance("system", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_body(body)
        dlg.set_default_response("cancel")  # a file from outside: never one Enter away
        dlg.set_close_response("cancel")
        dlg.connect(
            "response",
            lambda _d, response: self._on_flatpak_file_response(response, copy, kind, preference),
        )
        dlg.present(self)
        return False

    def _on_flatpak_file_response(self, response: str, copy: str, kind: str, preference: str):
        if response not in ("install", "user", "system"):  # Cancel, or the dialog was closed
            self._drop_file_tmp()
            return
        self._install_flatpak_file(copy, kind, response if response in SCOPES else preference)

    def _install_flatpak_file(self, copy: str, kind: str, scope: str):
        """Install the private copy of a Flatpak file for "system" or "user"."""
        cmd = flatpak_file_command(copy, kind, scope)
        if cmd is None:
            self._drop_file_tmp()
            self._show_toast(_("That file cannot be installed."))
            return
        if self._busy_toast():
            self._drop_file_tmp()
            return
        # The folder is removed when the command ends, and the usual reload follows
        self._run_single(
            cmd,
            "Installing",
            1,
            text=_("Installing {name}…").format(name=Path(copy).name),
        )

    # ── Refresh the package databases ─────────────────────────────────────────

    def _on_refresh_databases(self, *_a):
        if self._is_busy():
            return
        dlg = Adw.AlertDialog(heading=_("Refresh package databases?"))
        dlg.add_response("cancel", _("Cancel"))
        dlg.add_response("refresh", _("Refresh"))
        dlg.set_response_appearance("refresh", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("refresh")
        dlg.set_close_response("cancel")
        dlg.connect("response", self._on_refresh_response)
        dlg.present(self)

    def _on_refresh_response(self, _dlg, response):
        if response == "refresh":
            self._do_refresh_databases()

    def _do_refresh_databases(self):
        if self._busy_toast():
            return
        self._run_single(
            refresh_command(),
            "",
            0,
            text=_("Refreshing the package databases…"),
            done=self._refresh_pacman_done,
        )

    def _refresh_pacman_done(self, status: int):
        if status != 0:
            self._failed_run(status, _("The databases were not refreshed."))
            return
        if not get_setting("source_aur"):
            self._refresh_finished()
            return
        # The AUR list is downloaded by Pakchan itself, not by the command above, so it gets
        # its own line in the log. (The spinner was stopped when the command ended.)
        text = _("Refreshing the AUR list…")
        self._action_started()
        self.update_close_btn.set_sensitive(False)
        self.update_status_lbl.set_text(text)
        self.footer.set_text(text)
        self._panel_log(f":: {text}")
        threading.Thread(target=self._bg_refresh_aur, daemon=True).start()

    def _bg_refresh_aur(self):
        ok = False
        try:
            ok = bool(refresh_aur_meta_now(force=True))
        except Exception:
            log.exception("refreshing the AUR list crashed")
        GLib.idle_add(self._refresh_aur_done, ok)

    def _refresh_aur_done(self, ok: bool):
        self._action_stopped()
        self.update_close_btn.set_sensitive(True)
        if ok:
            self._panel_log(_(":: AUR list updated"))
        else:
            self._panel_log(
                _(":: The AUR list could not be downloaded; the old one stays in use")
            )
            self._show_toast(_("Could not download the AUR list. Check your connection."))
        self._refresh_finished()
        return False

    def _refresh_finished(self):
        """Everything is downloaded: read it, and say what is waiting once the list is up."""
        self._hide_update_panel()
        self._announce_refresh = True
        self._load_packages()
