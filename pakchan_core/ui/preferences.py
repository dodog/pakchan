"""Preferences, the GitHub token, shortcuts and the About dialog."""

import logging
import sys
import threading
from typing import ClassVar

from gi.repository import Adw, Gdk, GLib, Gtk

from ..changelog import mappings
from ..changelog.cache import cl_cache_clear
from ..changelog.links import ISSUES_URL, SUBMIT_PAGE_URL
from ..config import (
    APP_VERSION,
    CACHE_DIR,
    CHANGELOG_DB,
    MAPPINGS_URL,
    PAGES,
    SORT_OPTIONS,
    SOURCE_SETTINGS,
    get_setting,
    page_label,
    set_setting,
)
from ..i18n import N_, _, available_languages, language_name, ngettext
from ..net import (
    GH_TOKEN_FILE,
    GH_TOKEN_RE,
    check_github_token,
    github_token_status,
    remove_github_token,
    reset_host_state,
    save_github_token,
)
from .common import apply_theme
from .tray import autostart_file, set_autostart, tray_host_available

log = logging.getLogger("pakchan.prefs")


class PrefsMixin:
    """Preferences, the GitHub token, shortcuts and the About dialog."""

    # What the Keyboard shortcuts page lists. The keys themselves are set up where the window is
    # built (pakchan.py) and in the key handlers of the search and the list.
    _SHORTCUTS: ClassVar = [
        (N_("Search"), "Ctrl+F"),
        (N_("Clear the search, or leave it"), "Esc"),
        (N_("Move through the package list"), "↑ ↓"),
        (N_("Refresh packages"), "Ctrl+R, F5"),
        (N_("Preferences"), "Ctrl+,"),
        (N_("Keyboard shortcuts"), "Ctrl+?, F1"),
        (N_("Quit"), "Ctrl+Q"),
    ]

    @property
    def _START_PAGE_LABELS(self) -> list:  # noqa: N802 - kept under the name the tests use
        return [(page_label(label), key) for key, label, _icon in PAGES]

    def _combo_pref(self, title: str, key: str, options: list, subtitle: str = "") -> Adw.ComboRow:
        """A drop-down row bound to one setting; options are (label, value) pairs."""
        options = list(options)
        values = [v for _label, v in options]
        current = get_setting(key)
        if current not in values:  # a value edited into the file by hand
            options.append((str(current), current))
            values.append(current)
        row = Adw.ComboRow(title=title)
        if subtitle:
            row.set_subtitle(subtitle)
        row.set_model(Gtk.StringList.new([label for label, _v in options]))
        row.set_selected(values.index(current))
        row.connect(
            "notify::selected", lambda r, _p: self._on_pref_changed(key, values[r.get_selected()])
        )
        return row

    def _on_preferences(self, action, param, page: str = ""):
        dlg = Adw.Window()
        dlg.set_title(_("Preferences"))
        dlg.set_transient_for(self)
        dlg.set_modal(True)
        dlg.set_default_size(760, 620)
        dlg.set_size_request(560, 360)
        esc = Gtk.EventControllerKey()
        esc.connect(
            "key-pressed",
            lambda _c, keyval, *_a: dlg.close() or True if keyval == Gdk.KEY_Escape else False,
        )
        dlg.add_controller(esc)
        stack = Adw.ViewStack()

        def new_page(name: str, title: str, icon: str) -> Adw.PreferencesPage:
            tab = Adw.PreferencesPage()
            stack.add_titled_with_icon(tab, name, title, icon)
            return tab

        look = new_page(
            "appearance", _("Appearance"), "preferences-desktop-appearance-symbolic"
        )
        theme = Adw.PreferencesGroup(title=_("Theme"))
        theme.add(
            self._combo_pref(
                _("Color scheme"),
                "theme",
                [(_("Follow system"), "system"), (_("Light"), "light"), (_("Dark"), "dark")],
            )
        )
        look.add(theme)
        language = Adw.PreferencesGroup(
            title=_("Language"), description=_("Restart Pakchan to apply this setting.")
        )
        languages = [(_("Follow system"), "")] + [
            (language_name(code), code) for code in available_languages()
        ]
        language.add(self._combo_pref(_("Interface language"), "language", languages))
        look.add(language)
        start = Adw.PreferencesGroup(
            title=_("Startup"), description=_("Restart Pakchan to apply these settings.")
        )
        start.add(self._combo_pref(_("Start page"), "start_page", self._START_PAGE_LABELS))
        start.add(
            self._combo_pref(_("Sort order"), "start_sort", [(_(s), s) for s in SORT_OPTIONS])
        )
        look.add(start)
        back = Adw.PreferencesGroup(title=_("Background"))
        tray_ok = tray_host_available()
        tray_row = Adw.SwitchRow(
            title=_("Minimize to tray"),
            subtitle=_(
                "Closing the window minimizes Pakchan to the tray. "
                "Quit from the tray menu or with Ctrl+Q."
            ),
        )
        tray_on = (
            get_setting("background") and tray_ok
        )  # a saved "on" does not count while no tray is there
        tray_row.set_active(tray_on)
        tray_row.set_sensitive(tray_ok)
        auto_row = Adw.SwitchRow(
            title=_("Start at login"), subtitle=_("Starts minimized to the tray.")
        )
        auto_row.set_active(tray_on and autostart_file().exists())
        auto_row.set_sensitive(tray_on)  # like the tray switch: off and greyed out without a tray
        tray_row.connect("notify::active", self._on_background_toggled, auto_row)
        self._autostart_handler = auto_row.connect("notify::active", self._on_autostart_toggled)
        back.add(tray_row)
        if not tray_ok:
            back.add(
                Adw.ActionRow(
                    title=_("No tray found"),
                    subtitle=_("On GNOME, install the {link}.").format(
                        link='<a href="https://extensions.gnome.org/extension/615/appindicator-support/">'
                        + GLib.markup_escape_text(_("AppIndicator extension"))
                        + "</a>"
                    ),
                )
            )
        back.add(auto_row)
        look.add(back)

        sources = new_page("sources", _("Sources"), "system-software-install-symbolic")
        group = Adw.PreferencesGroup(
            title=_("Sources"), description=_("Turn on/off package sources.")
        )
        for name, key in (
            ("AUR", "source_aur"),
            ("Flatpak", "source_flatpak"),
            ("Snap", "source_snap"),
        ):
            row = Adw.SwitchRow(title=name)
            row.set_active(get_setting(key))
            row.connect("notify::active", self._on_source_toggled, key)
            group.add(row)
        sources.add(group)

        flatpak = Adw.PreferencesGroup(title="Flatpak")
        flatpak.add(
            self._combo_pref(
                _("Install apps for"),
                "flatpak_install_scope",
                [
                    (_("Ask me"), "ask"),
                    (_("Everyone (system)"), "system"),
                    (_("Only me (user)"), "user"),
                ],
                _("Used when a remote such as Flathub is set up both system-wide and for your user."),
            )
        )
        sources.add(flatpak)

        review = Adw.PreferencesGroup(title=_("AUR safety"))
        review_row = Adw.SwitchRow(
            title=_("Review PKGBUILD changes before updating"),
            subtitle=_(
                "Shows what changed in the PKGBUILD and install scripts since the version you have "
                "installed, and asks before the update goes on."
            ),
        )
        review_row.set_active(get_setting("pkgbuild_diff"))
        review_row.connect(
            "notify::active", lambda r, _p: set_setting("pkgbuild_diff", r.get_active())
        )
        review.add(review_row)
        install_row = Adw.SwitchRow(
            title=_("Review PKGBUILD before installing"),
            subtitle=_(
                "Shows the PKGBUILD and install scripts of a new AUR package, with the security "
                "check, and asks before it is installed, even when nothing suspicious is found."
            ),
        )
        install_row.set_active(get_setting("pkgbuild_review_install"))
        install_row.connect(
            "notify::active", lambda r, _p: set_setting("pkgbuild_review_install", r.get_active())
        )
        review.add(install_row)
        sources.add(review)

        notes = new_page("changelogs", _("Changelogs"), "document-open-recent-symbolic")
        helps = Adw.PreferencesGroup(
            title=_("Help other users"),
            description=_(
                "Add a changelog source to the community database if Pakchan doesn't currently display it. "
                "This will help improve the shared database."
            ),
        )
        submit_row = Adw.ActionRow(
            title=_("Submit changelog source"), subtitle=_("Opens a short form in your browser.")
        )
        submit_btn = Gtk.Button(label=_("Open form"))
        submit_btn.set_valign(Gtk.Align.CENTER)
        submit_btn.connect("clicked", lambda _b: self._on_submit_source(None, None))
        submit_row.add_suffix(submit_btn)
        helps.add(submit_row)
        notes.add(helps)

        group = Adw.PreferencesGroup(title=_("Changelogs"))
        group.add(
            self._combo_pref(
                _("Keep results for"),
                "cache_days",
                [(ngettext("{n} day", "{n} days", d).format(n=d), d) for d in (1, 3, 7, 14, 30)],
            )
        )
        hint = _("Applies to lookups from now on; clear the cache to fetch again.")
        group.add(
            self._combo_pref(
                _("Versions per package"),
                "max_versions",
                [(_("Automatic"), 0), ("3", 3), ("6", 6), ("10", 10), ("15", 15), ("20", 20)],
                hint,
            )
        )
        group.add(
            self._combo_pref(
                _("Lines per version"),
                "max_lines",
                [(_("Automatic"), 0), ("10", 10), ("20", 20), ("40", 40), ("60", 60), ("100", 100)],
                hint,
            )
        )
        clear_row = Adw.ActionRow(
            title=_("Clear changelog cache"),
            subtitle=_("Forget every saved changelog so it is looked up again."),
        )
        clear_btn = Gtk.Button(label=_("Clear"))
        clear_btn.set_valign(Gtk.Align.CENTER)
        clear_btn.connect("clicked", self._on_clear_cache)
        clear_row.add_suffix(clear_btn)
        group.add(clear_row)
        notes.add(group)

        github = new_page("github", "GitHub", "dialog-password-symbolic")
        github.add(self._github_token_group())

        keys = new_page("shortcuts", _("Shortcuts"), "input-keyboard-symbolic")
        keys.add(self._shortcuts_group())

        if page:
            stack.set_visible_child_name(page)
        switcher = Adw.ViewSwitcher()
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        switcher.set_stack(stack)
        header = Adw.HeaderBar()
        header.set_title_widget(switcher)
        view = Adw.ToolbarView()
        view.add_top_bar(header)
        view.set_content(stack)
        dlg.set_content(view)
        dlg.present()
        return dlg

    def _shortcuts_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_("Keyboard shortcuts"))
        for title, label in self._SHORTCUTS:
            row = Adw.ActionRow(title=_(title))
            keys = Gtk.Label(label=label)
            keys.add_css_class("dim-label")
            keys.set_valign(Gtk.Align.CENTER)
            row.add_suffix(keys)
            group.add(row)
        return group

    def _on_pref_changed(self, key: str, value):
        set_setting(key, value)
        if key == "theme":
            apply_theme(value)
        elif key in ("max_versions", "max_lines") and self.selected_pkg is not None:
            self._render_detail()

    def _on_background_toggled(self, row, _pspec, auto_row):
        on = row.get_active()
        set_setting("background", on)
        app = self.get_application()
        if hasattr(app, "set_tray"):
            app.set_tray(on)
        auto_row.set_sensitive(on)
        if not on and auto_row.get_active():
            auto_row.set_active(False)  # also removes the start-at-login entry

    def _on_autostart_toggled(self, row, _pspec):
        want = row.get_active()
        if set_autostart(want):
            return
        self._show_toast(_("Could not change the start-at-login entry."))
        row.handler_block(self._autostart_handler)
        row.set_active(not want)
        row.handler_unblock(self._autostart_handler)

    def _on_source_toggled(self, row, _pspec, key: str):
        set_setting(key, row.get_active())
        for name, setting in SOURCE_SETTINGS.items():
            self._filter_btns[name].set_visible(get_setting(setting))
        off = SOURCE_SETTINGS.get(self.current_filter)
        if off and not get_setting(off):
            self.current_filter = "installed"
            self._hl_sidebar()
        self._load_packages()

    def _on_clear_cache(self, btn):
        count = cl_cache_clear()
        for p in list(self.all_packages) + list(self._available_cache.values()):
            p.changelog = None
        if self.selected_pkg is not None:
            self.selected_pkg.changelog = None
            if self.current_tab == "changelog":
                self._render_detail()
        btn.set_label(_("Cleared"))
        btn.set_sensitive(False)
        self._show_toast(
            ngettext(
                "Changelog cache cleared ({count} saved result).",
                "Changelog cache cleared ({count} saved results).",
                count,
            ).format(count=count)
        )

    def _on_shortcuts(self, action, param):
        self._on_preferences(action, param, "shortcuts")

    def _on_about(self, action, param):
        """Show About dialog."""
        dlg = Adw.AboutDialog()
        dlg.set_application_name("Pakchan")
        dlg.set_version(APP_VERSION)
        dlg.set_comments(
            _(
                "A PAMAC-like package manager for Manjaro/Arch Linux "
                "with real changelogs for Pacman, AUR, Flatpak, and Snap."
            )
        )
        dlg.set_website(SUBMIT_PAGE_URL)
        dlg.set_issue_url(ISSUES_URL)
        dlg.set_license_type(Gtk.License.MIT_X11)
        dlg.set_developers(
            [
                "Jozef Gaal",
                "Pakchan contributors https://github.com/dodog/pakchan/graphs/contributors",
            ]
        )
        dlg.set_copyright("© 2026 Jozef Gaal")
        # Translators: put your own name here (and your e-mail or web page if you like)
        dlg.set_translator_credits(_("translator-credits"))
        dlg.add_link(_("Donate"), "https://buymeacoffee.com/dodog")

        # Show package counts as extra info
        n_pkgs = len(self.all_packages)
        n_maps = (
            len(mappings.KNOWN_GITHUB_REPOS)
            + len(mappings.KNOWN_GITLAB_REPOS)
            + len(mappings.KNOWN_RELEASE_PAGES)
            + len(mappings.KNOWN_CUSTOM)
        )
        dlg.set_debug_info(
            f"Installed packages: {n_pkgs}\n"
            f"Changelog mappings: {n_maps}\n"
            f"GitHub API: {github_token_status()}\n"
            f"Mappings source: {MAPPINGS_URL}\n"
            f"Cache dir: {CACHE_DIR}\n"
            f"Changelog DB: {CHANGELOG_DB}\n"
            f"Python: {sys.version.split()[0]}\n"
        )
        dlg.present(self)

    def _github_token_group(self) -> Adw.PreferencesGroup:
        """Save, replace or remove the token used for GitHub lookups."""
        have = GH_TOKEN_FILE.exists()
        group = Adw.PreferencesGroup(
            title=_("GitHub token"),
            description=_(
                "Usually not necessary. The token increases GitHub's limit from 60 "
                "requests per hour to 5000. It needs no permissions."
            ),
        )
        steps = Gtk.Label(
            label=_(
                "How to get one:\n"
                "1. Open the link below and log in to GitHub.\n"
                "2. Leave all the boxes unticked and click “Generate token”.\n"
                "3. Copy the token (it starts with ghp_) and paste it here."
            )
        )
        steps.set_xalign(0)
        steps.set_wrap(True)
        steps.set_margin_bottom(6)
        group.add(steps)
        link = Gtk.LinkButton.new_with_label(
            "https://github.com/settings/tokens/new?description=Pakchan",
            _("Create a token on GitHub"),
        )
        link.set_halign(Gtk.Align.START)
        group.add(link)
        entry = Adw.PasswordEntryRow(
            title=_("A token is saved — paste a new one to replace it")
            if have
            else _("Paste your token here")
        )
        entry.set_show_apply_button(True)
        entry.connect("apply", lambda row: self._on_github_token_response("save", row))
        group.add(entry)
        if have:
            remove_row = Adw.ActionRow(title=_("Remove the saved token"))
            remove_btn = Gtk.Button(label=_("Remove"))
            remove_btn.add_css_class("destructive-action")
            remove_btn.set_valign(Gtk.Align.CENTER)

            def remove(_btn):
                self._on_github_token_response("remove", entry)
                remove_btn.set_sensitive(False)

            remove_btn.connect("clicked", remove)
            remove_row.add_suffix(remove_btn)
            group.add(remove_row)
        note = Gtk.Label(
            label=_("Saved in {path}, readable only by you. Pakchan sends it only to GitHub.").format(
                path=GH_TOKEN_FILE
            )
        )
        note.set_xalign(0)
        note.set_wrap(True)
        note.set_margin_top(6)
        note.add_css_class("dim-label")
        group.add(note)
        return group

    def _on_github_token_response(self, response: str, entry):
        if response == "remove":
            remove_github_token()
            self._show_toast(_("GitHub token removed."))
            return
        if response != "save":
            return
        token = entry.get_text().strip()
        if not token:
            self._show_toast(_("No token entered — nothing was changed."))
        elif not GH_TOKEN_RE.fullmatch(token):
            self._show_toast(
                _(
                    "That doesn't look like a GitHub token. Copy the whole token, "
                    "starting with ghp_ or github_pat_."
                ),
                timeout=10,
            )
        else:
            self._show_toast(_("Checking the token with GitHub…"), timeout=3)
            threading.Thread(target=self._bg_check_github_token, args=(token,), daemon=True).start()

    def _bg_check_github_token(self, token: str):
        try:
            ok, limit = check_github_token(token)
        except Exception:  # thread boundary: (None, None) means "could not check"
            log.exception("checking the GitHub token crashed")
            ok, limit = None, None
        GLib.idle_add(self._github_token_checked, token, ok, limit)

    def _github_token_checked(self, token: str, ok, limit):
        if ok is False:
            self._show_toast(
                _("GitHub rejected this token, so it was not saved. Check your token."), timeout=10
            )
            return False
        try:
            save_github_token(token)
        except OSError as e:
            self._show_toast(_("Could not save the token: {error}").format(error=e), timeout=10)
            return False
        reset_host_state()  # a rate-limit pause on api.github.com no longer applies
        if ok:
            self._show_toast(
                ngettext(
                    "GitHub token saved — {limit} lookup per hour.",
                    "GitHub token saved — {limit} lookups per hour.",
                    int(limit),
                ).format(limit=limit)
                if limit
                else _("GitHub token saved.")
            )
        else:
            self._show_toast(
                _("GitHub token saved, but it could not be checked right now (no connection?)."),
                timeout=10,
            )
        return False
