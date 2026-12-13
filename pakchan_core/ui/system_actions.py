"""Menu actions: install a package file, refresh the package databases."""

import logging
import shutil
import threading
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from ..config import get_setting
from ..system.apply_plan import build_runner, file_install_command, refresh_command
from ..system.aur import refresh_aur_meta_now
from ..system.local_file import (
    compare_versions,
    describe_file_install,
    is_pkg_file,
    pkg_file_info,
    stage_package_file,
)
from ..system.pkgbuild import bullet_list
from ..system.updates import pacman_file_preview

log = logging.getLogger("pakchan.actions")


class SystemActionsMixin:
    """Menu actions: install a package file, refresh the package databases."""

    _file_check_busy = False  # a package file is being read
    _announce_refresh = False  # after a refresh: LoadingMixin says what is waiting once loaded

    def _is_busy(self) -> bool:
        if self.update_spinner.get_spinning() or self._file_check_busy:
            self._show_toast("Another action is still running.")
            return True
        return False

    def _alert(self, heading: str, body: str):
        dlg = Adw.AlertDialog(heading=heading, body=body)
        dlg.add_response("ok", "OK")
        dlg.present(self)

    def _failed_run(self, status: int, what: str):
        """A command of a menu action failed: say so, and offer the log."""
        detail = self._last_error_snippet()
        self.update_status_lbl.set_text(what)
        self._show_toast(
            f"Action failed: {detail}" if detail else f"Action failed (exit code {status})",
            timeout=0,
            button_label="View log",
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

    def _on_install_file(self, *_a):
        if self._is_busy():
            return
        flt = Gtk.FileFilter()
        flt.set_name("Package files (*.pkg.tar.*)")
        flt.add_pattern("*.pkg.tar")
        flt.add_pattern("*.pkg.tar.*")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dlg = Gtk.FileDialog()
        dlg.set_title("Install from a package file")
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
        if not path or not is_pkg_file(path):
            self._show_toast("Only package files (*.pkg.tar.*) can be installed this way.")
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
        if not is_pkg_file(path):
            self._show_toast("That is not a package file (*.pkg.tar.*).")
            return
        if file_install_command(path) is None:
            self._show_toast("That file name cannot be used.")
            return
        if self._is_busy():
            return
        installed = {
            p.name: p.version
            for p in self.all_packages
            if p.repo in ("pacman", "aur") and p.installed
        }
        self._file_check_busy = True
        self.footer.set_text("Reading the package file…")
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
            error = f"the file could not be copied: {e.strerror or e}"
        except Exception:
            log.exception("reading %s crashed", path)
            info, error = None, "reading the file failed unexpectedly"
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
                self._alert("This file cannot be read", f"{name}\n\npacman says: {error}")
            else:
                self._alert(
                    "This package cannot be installed",
                    f"Pacman refuses it:\n{bullet_list(problem, 6)}",
                )
            return False
        self._file_tmp_dir = folder
        needed = [f"{n} {v}" for n, v in (items or []) if n != info["name"]]
        body = f"File: {name}\n\n" + describe_file_install(
            info, needed, old, cmp, self._local_db_has_pending()
        )
        if items is None:
            body += "\n\nWhat else pacman installs with it could not be previewed."
        dlg = Adw.AlertDialog(heading="Install this package file?", body=body)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("install", "Install")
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
            self._show_toast("That file name cannot be used.")
            return
        if self.update_spinner.get_spinning():
            self._show_toast("Another action is still running.")
            return
        self._show_apply_progress("Installing", 1, text=f"Installing {Path(path).name}…")
        self._failure_hint_possible = True  # a file can need newer packages than the system has
        # The folder is removed when the command ends, and the usual reload follows
        self._start_runner(build_runner([cmd], ""), uses_aur=False)

    # ── Refresh the package databases ─────────────────────────────────────────

    def _on_refresh_databases(self, *_a):
        if self._is_busy():
            return
        dlg = Adw.AlertDialog(heading="Refresh package databases?")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("refresh", "Refresh")
        dlg.set_response_appearance("refresh", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("refresh")
        dlg.set_close_response("cancel")
        dlg.connect("response", self._on_refresh_response)
        dlg.present(self)

    def _on_refresh_response(self, _dlg, response):
        if response == "refresh":
            self._do_refresh_databases()

    def _do_refresh_databases(self):
        if self.update_spinner.get_spinning():
            self._show_toast("Another action is still running.")
            return
        self._show_apply_progress("", 0, text="Refreshing the package databases…")
        self._run_done = self._refresh_pacman_done
        self._start_runner(build_runner([refresh_command()], ""), uses_aur=False)

    def _refresh_pacman_done(self, status: int):
        if status != 0:
            self._failed_run(status, "The databases were not refreshed.")
            return
        if not get_setting("source_aur"):
            self._refresh_finished()
            return
        # The AUR list is downloaded by Pakchan itself, not by the command above, so it gets
        # its own line in the log. (The spinner was stopped when the command ended.)
        text = "Refreshing the AUR list…"
        self.update_spinner.start()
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
        self.update_spinner.stop()
        self.update_close_btn.set_sensitive(True)
        if ok:
            self._panel_log(":: AUR list updated")
        else:
            self._panel_log(":: The AUR list could not be downloaded; the old one stays in use")
            self._show_toast("Could not download the AUR list. Check your connection.")
        self._refresh_finished()
        return False

    def _refresh_finished(self):
        """Everything is downloaded: read it, and say what is waiting once the list is up."""
        self._hide_update_panel()
        self._announce_refresh = True
        self._load_packages()
