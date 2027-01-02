#!/usr/bin/env python3
"""
Pakchan — PAMAC-like package manager for Manjaro/Arch
with real changelogs for Pacman, AUR, Flatpak, and Snap.

Requirements:
    sudo pacman -S python-gobject gtk4 libadwaita pacman-contrib

Optional:
    yay or paru, flatpak, snapd, git, vte4

Run:
    python3 pakchan.py
"""

import logging

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

import os
import sys

# The language chosen in the preferences must be in place before GTK starts: it reads it then
from pakchan_core.config import get_setting as _early_setting
from pakchan_core.i18n import apply_language

apply_language(_early_setting("language"))

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

# Force GTK's Cairo renderer to avoid Zink/Vulkan driver warnings
os.environ.setdefault("GSK_RENDERER", "cairo")

# The app's code lives in the pakchan_core package (see pakchan_core/__init__.py)
from pakchan_core.changelog.cache import cl_db_flush, cl_db_load
from pakchan_core.changelog.mappings import load_mappings_from_cache, refresh_mappings_bg
from pakchan_core.config import CACHE_DIR, get_setting, set_setting, start_page
from pakchan_core.i18n import _
from pakchan_core.model import Package
from pakchan_core.net import is_http_url, set_network_available
from pakchan_core.system import aur
from pakchan_core.system.aur import build_aur_index
from pakchan_core.ui.apply import ApplyMixin
from pakchan_core.ui.available import AvailableMixin
from pakchan_core.ui.common import apply_theme
from pakchan_core.ui.detail import DetailMixin
from pakchan_core.ui.loading import LoadingMixin
from pakchan_core.ui.package_list import ListMixin
from pakchan_core.ui.preferences import PrefsMixin
from pakchan_core.ui.system_actions import SystemActionsMixin
from pakchan_core.ui.tray import APP_ID, TrayIcon, activate_with_token
from pakchan_core.util import dbg, setup_logging

aur.set_app_script(__file__)

log = logging.getLogger("pakchan.tray")

# ─── GTK Application ──────────────────────────────────────────────────────────


class PakchanApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.win: PakchanWindow | None = None
        self.tray: TrayIcon | None = None
        self._held = False  # kept alive by the tray while the window is hidden
        self._after_activate = ""  # next activation should also do ("updates")
        self._hidden_start = False
        self.add_main_option(
            "background",
            0,
            GLib.OptionFlags.NONE,
            GLib.OptionArg.NONE,
            _("Start hidden in the tray (needs the tray setting)"),
            None,
        )
        self.connect("handle-local-options", self._on_local_options)
        self.connect("activate", self.on_activate)
        self.connect("open", self._on_open)

    def _on_open(self, app, files, _n_files, _hint):
        """Files given on the command line or by a file manager: same as Install from file."""
        paths = [p for p in (f.get_path() for f in files) if p]
        if self.win is None:
            self.on_activate(app)
        if self.win is None:
            return
        self.win.present()  # also when it started hidden in the tray
        if paths:
            self.win.open_file(paths[0], extra=len(paths) - 1)

    def _on_local_options(self, _app, options):
        self._hidden_start = options.contains("background")
        return -1  # carry on starting

    def on_activate(self, app):
        if self.win is not None:  # second launch or tray click: show the same window
            self.win.present()
            action, self._after_activate = self._after_activate, ""
            if action == "updates":
                self.win.show_updates()
            return
        apply_theme(get_setting("theme"))
        self.win = PakchanWindow(application=app)
        self.win.connect("destroy", lambda *_: setattr(self, "win", None))
        hidden = self._hidden_start and get_setting("background")
        self._hidden_start = False
        if get_setting("background"):
            self.set_tray(True)
        if hidden:
            GLib.timeout_add_seconds(
                15, self._show_if_no_tray
            )  # without a tray there is no way back in
        else:
            self.win.present()

    def set_tray(self, on: bool):
        if on and self.tray is None:
            self.tray = TrayIcon(self._tray_action, self._tray_host_changed)
            if not self.tray.start():
                self.tray = None
        elif not on and self.tray is not None:
            self.tray.stop()
            self.tray = None
            self._drop_tray()

    def _tray_host_changed(self, active: bool):
        # The tray is gone while the screen is locked, so a hidden window stays hidden
        # when it vanishes. Starting Pakchan again shows the window.
        if active and not self._held:
            self.hold()
            self._held = True

    def _drop_tray(self):
        """Stop being kept alive by the tray."""
        if self._held:
            self._held = False
            self.release()

    def _show_if_no_tray(self):
        if self.win is not None and not self.win.get_visible() and not self._held:
            self.win.present()
        return False

    def _tray_action(self, name: str):
        if name == "quit":
            self.quit_app()
        elif self.win is None:
            self.activate()
        else:
            # Real activation with focus token to raise window
            self._after_activate = name
            token = self.tray.take_token() if self.tray is not None else ""
            activate_with_token(self, token, self.activate)

    def quit_app(self, force: bool = False):
        """Quit for real (Ctrl+Q, the tray's Quit). While packages are being changed it asks first;
        force means it was asked and the answer was "Quit Anyway"."""
        if not force and self.win is not None and self.win.action_running:
            self.win.ask_quit_while_busy()
            return
        if self.win is not None:
            self.win._save_window_state()
        if self.tray is not None:
            self.tray.stop()
        self.quit()


class PakchanWindow(
    ListMixin,
    AvailableMixin,
    LoadingMixin,
    DetailMixin,
    PrefsMixin,
    ApplyMixin,
    SystemActionsMixin,
    Adw.ApplicationWindow,
):
    def _on_start_maximized(self, *_a):
        if self._start_guard and self.is_maximized():
            self.unmaximize()

    def _end_start_guard(self):
        self._start_guard = False
        return False

    def _save_window_state(self, *_a):
        """Remember window size"""
        maximized = self.is_maximized()
        if not maximized:  # while maximized the default size still holds the normal size
            w, h = self.get_default_size()
            if w > 0 and h > 0:
                set_setting("win_width", w)
                set_setting("win_height", h)
        set_setting("win_maximized", maximized)
        return False  # let the window close

    def _on_close_request(self, *_a):
        self._save_window_state()
        app = self.get_application()
        tray = getattr(app, "tray", None)
        if (
            getattr(app, "_held", False)
            and get_setting("background")
            and getattr(tray, "registered", True)
        ):  # no tray to go to right now: just close
            self.set_visible(False)  # keep running in the tray
            return True
        if self.action_running and not self._quit_confirmed:
            self.ask_quit_while_busy()  # closing now ends the app, and the action with it
            return True
        if hasattr(app, "_drop_tray"):
            app._drop_tray()  # a real close: don't stay running without a window
        return False

    def _quit(self, force: bool = False):
        """Ctrl+Q: really quit, even when closing the window would only hide it in the tray."""
        app = self.get_application()
        if hasattr(app, "quit_app"):
            app.quit_app(force)
        else:
            self.close()

    def show_updates(self):
        """From the tray: show the Updates page and check again."""
        self._on_filter(None, "updates")
        self._start_update_check()

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.set_title("Pakchan")
        self.set_default_size(get_setting("win_width"), get_setting("win_height"))
        if get_setting("win_maximized"):
            self.maximize()
        self.connect("close-request", self._on_close_request)
        # keep saved size
        self._start_guard = not get_setting("win_maximized")
        self.connect("notify::maximized", self._on_start_maximized)
        self.connect("map", lambda *_a: GLib.timeout_add(1500, self._end_start_guard))

        self.all_packages: list[Package] = []
        self.filtered: list[Package] = []
        self.selected_pkg: Package | None = None
        self._cl_inflight: set[str] = set()
        self._enrich_inflight: set[str] = set()
        self._update_status = ""
        self._update_offline = False  # the last online update check could not reach the servers
        self._update_busy = False
        self._update_pending = False
        self.current_tab = "changelog"
        self.current_filter = start_page()
        self.current_sort = get_setting("start_sort")
        # Pacman-repo package browsing/search-to-install support
        self.pacman_sync_full: dict[str, dict] = {}
        self._available_cache: dict[str, Package] = {}
        self.search_extra_results: list[Package] = []
        self._pkgbuild_cache: dict[str, tuple] = {}
        self._pkgbuild_inflight: set[str] = set()
        self._preview_busy = False
        self._review_busy = False  # a PKGBUILD review is being fetched
        self._searched = ""  # the query the list currently shows
        self._fp_searching: set[str] = set()  # Flatpak searches running in the background
        self._fp_done: dict[str, float] = {}  # when a Flatpak search last finished, per query

        self._build_ui()
        # Network state
        try:
            _mon = Gio.NetworkMonitor.get_default()
            set_network_available(_mon.get_network_available())
            _mon.connect("network-changed", self._on_network_changed)
        except Exception as e:  # noqa: BLE001 - optional feature, any failure just means no online/offline events
            dbg(f"[net] no network monitor: {e}")
        self._load_packages()

    # ── CSS ───────────────────────────────────────────────────────────────────

    def _css(self):
        p = Gtk.CssProvider()
        css = b"""
        .badge-pacman  {background:#E3F2FD;color:#1565C0;border-radius:4px;padding:1px 6px;font-size:0.85em;}
        .badge-aur     {background:#F3E5F5;color:#6A1B9A;border-radius:4px;padding:1px 6px;font-size:0.85em;}
        .badge-flatpak {background:#E8F5E9;color:#2E7D32;border-radius:4px;padding:1px 6px;font-size:0.85em;}
        .badge-snap    {background:#FFF3E0;color:#E65100;border-radius:4px;padding:1px 6px;font-size:0.85em;}
        .pk-dark .badge-pacman  {background:#12304D;color:#90CAF9;}
        .pk-dark .badge-aur     {background:#34173F;color:#CE93D8;}
        .pk-dark .badge-flatpak {background:#16341A;color:#A5D6A7;}
        .pk-dark .badge-snap    {background:#47260A;color:#FFB74D;}
        .not-installed-tag {font-size:0.8em;font-weight:600;border-radius:4px;padding:0 5px;
                            border:1px solid alpha(currentColor,0.55);}
        .has-update    {color:@success_color;font-weight:bold;}
        .stale-warn    {color:@warning_color;font-style:italic;font-size:0.85em;}
        .mono          {font-family:monospace;font-size:0.95em;}
        .sidebar-hdr   {font-size:0.85em;font-weight:bold;
                        color:alpha(currentColor,0.45);padding:10px 12px 3px;}
        .active-filter {font-weight:bold;color:@accent_color;}
        .dep-tag       {font-size:0.8em;color:alpha(currentColor,0.4);}
        .update-panel  {background:alpha(currentColor,0.03);
                        border-top:1px solid alpha(currentColor,0.12);}
        .update-log    {font-family:monospace;font-size:0.9em;padding:6px 10px;}
        .pk-link       {padding:0;min-height:0;min-width:0;}
        .action-install{color:@success_color;}
        .action-update {color:@accent_color;}
        .action-remove {color:@error_color;}
        """
        p.load_from_bytes(GLib.Bytes.new(css))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), p, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self):
        self._css()
        self.icon_theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        # Wraps the window so toast notifications can float over anything on screen
        self.toast_overlay = Adw.ToastOverlay()
        self.toast_overlay.set_child(root)
        self.set_content(self.toast_overlay)

        # Header bar
        hb = Adw.HeaderBar()
        hb.set_title_widget(Gtk.Label(label="Pakchan"))

        ref = Gtk.Button(icon_name="view-refresh-symbolic")
        ref.set_tooltip_text(_("Refresh packages"))
        ref.connect("clicked", lambda _: self._load_packages())
        hb.pack_start(ref)

        # Shown only when the window is narrow and the categories fold away
        self.sidebar_toggle = Gtk.ToggleButton(icon_name="sidebar-show-symbolic")
        self.sidebar_toggle.set_tooltip_text(_("Show categories"))
        self.sidebar_toggle.set_visible(False)
        hb.pack_start(self.sidebar_toggle)

        # ── Hamburger menu ────────────────────────────────────────────────────
        menu_btn = Gtk.MenuButton()
        menu_btn.set_icon_name("open-menu-symbolic")
        menu_btn.set_tooltip_text(_("Menu"))

        menu = Gio.Menu()
        menu.append(_("Install from file…"), "win.install_file")
        menu.append(_("Refresh databases"), "win.refresh_databases")
        menu.append(_("Preferences"), "win.preferences")
        menu.append(_("Submit changelog source"), "win.submit_source")
        menu.append(_("About Pakchan"), "win.about")
        menu_btn.set_menu_model(menu)
        hb.pack_end(menu_btn)

        # Wire up actions
        submit_action = Gio.SimpleAction.new("submit_source", None)
        submit_action.connect("activate", self._on_submit_source)
        self.add_action(submit_action)

        about_action = Gio.SimpleAction.new("about", None)
        about_action.connect("activate", self._on_about)
        self.add_action(about_action)

        app = self.get_application()
        for name, handler, accels in (
            ("preferences", self._on_preferences, ["<Control>comma"]),
            ("install_file", self._on_install_file, []),
            ("refresh_databases", self._on_refresh_databases, []),
            ("shortcuts", self._on_shortcuts, ["<Control>question", "F1"]),
            ("refresh", lambda *_: self._load_packages(), ["<Control>r", "F5"]),
            ("close_window", lambda *_: self._quit(), ["<Control>q"]),
        ):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", handler)
            self.add_action(act)
            if app is not None:
                app.set_accels_for_action(f"win.{name}", accels)

        root.append(hb)

        # Warning banner for when the sync databases could not be read (hidden by default)
        self.sync_banner = Adw.Banner(
            title=_(
                "⚠ Official sync DB could not be read. "
                "All packages shown as AUR/foreign. Run: sudo pacman -Sy"
            )
        )
        self.sync_banner.set_revealed(False)
        root.append(self.sync_banner)

        # Loading page
        self.status_page = Adw.StatusPage()
        self.status_page.set_title(_("Loading packages…"))
        self.status_page.set_description(_("Reading local package databases"))
        self.status_page.set_icon_name("system-software-update-symbolic")
        self.status_page.set_vexpand(True)

        # Main layout: the categories, then the package list and the details side by side
        self.paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.paned.set_vexpand(True)
        pkg_panel = self._build_pkg_panel()
        pkg_panel.set_hexpand(True)
        self.paned.set_start_child(pkg_panel)
        self.paned.set_end_child(self._build_detail_panel())
        # Both grow and shrink with the window, so the list and the details keep the same share
        self.paned.set_resize_start_child(True)
        self.paned.set_shrink_start_child(True)
        self.paned.set_resize_end_child(True)
        self.paned.set_shrink_end_child(False)
        self._halve_paned_when_shown()

        # Categories sit in a side panel that folds into an overlay when there is little room
        left = Adw.OverlaySplitView()
        left.set_sidebar(self._build_sidebar())
        left.set_min_sidebar_width(162)
        left.set_max_sidebar_width(200)
        left.set_sidebar_width_fraction(0.2)
        left.set_content(self.paned)
        self.split = left
        left.bind_property(
            "show-sidebar",
            self.sidebar_toggle,
            "active",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )
        # The bin judges its own width and has a minimum size of its own, so what the columns ask
        # for (longer texts in another language) cannot push the categories out of the window.
        # 640 = the list (300) and the details (320).
        split_bin = Adw.BreakpointBin()
        split_bin.set_size_request(640, 200)
        split_bin.set_child(left)
        # Plain pixels, not sp: sp grows with the text size of the desktop and folded the
        # categories on a wide window. Room for the categories (up to 200) and both columns.
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 900px"))
        narrow.add_setter(left, "collapsed", True)
        split_bin.add_breakpoint(narrow)
        # The button that brings the folded categories back is shown exactly then
        left.connect(
            "notify::collapsed",
            lambda *_a: self.sidebar_toggle.set_visible(left.get_collapsed()),
        )
        self.split_bin = split_bin

        self.stack = Gtk.Stack()
        self.stack.set_vexpand(True)
        self.stack.add_named(self.status_page, "loading")
        self.stack.add_named(split_bin, "main")
        root.append(self.stack)

        # Integrated update panel
        self.update_revealer = Gtk.Revealer()
        self.update_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self.update_revealer.set_reveal_child(False)
        self.update_revealer.set_child(self._build_update_panel())
        root.append(self.update_revealer)

        self.footer = Gtk.Label(label=_("Ready"))
        self.footer.set_xalign(0)
        self.footer.set_ellipsize(
            Pango.EllipsizeMode.END
        )  # long status text must not widen the window
        self.footer.add_css_class("dim-label")
        self.footer.set_margin_start(12)
        self.footer.set_margin_top(3)
        self.footer.set_margin_bottom(5)
        root.append(self.footer)

        # Global shortcuts: Ctrl+F focuses search, Escape clears it or the focus
        key_controller = Gtk.EventControllerKey()
        key_controller.connect("key-pressed", self._on_window_key)
        self.add_controller(key_controller)

        # A package file dropped on the window offers to install it
        drop = Gtk.DropTarget.new(Gio.File, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_file_drop)
        self.add_controller(drop)

        # The badge colours have a dark variant, switched by this class
        style = Adw.StyleManager.get_default()
        style.connect("notify::dark", self._on_dark_changed)
        self._on_dark_changed(style, None)

    def _halve_paned_when_shown(self):
        """Give the list and the details the same width as soon as the paned has a size. After
        that both columns resize with the window, so they keep the same share."""

        def tick(paned, _clock):
            width = paned.get_width()
            if width < 2:
                return GLib.SOURCE_CONTINUE  # not shown yet (the loading page is)
            paned.set_position(width // 2)
            return GLib.SOURCE_REMOVE

        self.paned.add_tick_callback(tick)

    def _on_dark_changed(self, style, _pspec):
        if style.get_dark():
            self.add_css_class("pk-dark")
        else:
            self.remove_css_class("pk-dark")

    def _on_window_key(self, controller, keyval, keycode, state):
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl and keyval in (Gdk.KEY_f, Gdk.KEY_F):
            self.search.grab_focus()
            self.search.select_region(0, -1)
            return True
        if keyval == Gdk.KEY_Escape:
            if self.search.get_text():
                self.search.set_text("")
                self._do_search()
            else:
                self.listview.grab_focus()
            return True
        return False

    # ── Package rows ──────────────────────────────────────────────────────────

    def _copy_text_to_clipboard(self, text: str):
        self.get_clipboard().set(text)
        self.footer.set_text(_("Copied “{text}” to clipboard.").format(text=text))

    def _open_uri(self, url: str):
        if not url:
            return
        if not is_http_url(url):
            self.footer.set_text(_("Refusing to open a non-http(s) link."))
            return
        try:
            Gio.AppInfo.launch_default_for_uri(url, None)
        except GLib.Error:
            dbg(f"could not open {url}")
            self._show_toast(_("Could not open the browser."))

    def _show_toast(
        self, title: str, timeout: int = 8, button_label: str | None = None, button_cb=None
    ):
        toast = Adw.Toast(title=title, timeout=timeout)
        toast.set_use_markup(False)
        if button_label and button_cb:
            toast.set_button_label(button_label)
            toast.connect("button-clicked", button_cb)
        self.toast_overlay.add_toast(toast)


# ─── Entry point ──────────────────────────────────────────────────────────────


def _on_exit():
    """Save the changelog cache on a clean exit."""
    cl_db_flush(force=True)


if __name__ == "__main__":
    setup_logging()  # before anything logs, including the child process below
    if len(sys.argv) == 4 and sys.argv[1] == "--build-aur-index":
        # Child process - lookup database
        n = build_aur_index(sys.argv[2], sys.argv[3])
        print(n)  # noqa: T201 - the parent process reads this number from our stdout
        sys.exit(0 if n else 1)
    import atexit

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    load_mappings_from_cache()  # disk-only at startup, instant
    refresh_mappings_bg()  # starts in background
    cl_db_load()
    atexit.register(_on_exit)  # always flush on exit
    app = PakchanApp()
    sys.exit(app.run(sys.argv))
