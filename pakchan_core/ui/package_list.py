"""The sidebar and the package list: rows, filter, sort, search, selection."""

import logging
import threading
import time
from types import SimpleNamespace

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from ..config import (
    PAGE_GROUPS,
    PAGES,
    SORT_OPTIONS,
    SOURCE_ICONS,
    SOURCE_SETTINGS,
    get_setting,
    page_label,
)
from ..i18n import _
from ..model import Package
from .common import classify_selection

log = logging.getLogger("pakchan.search")


class PkgItem(GObject.Object):
    def __init__(self, pkg):
        super().__init__()
        self.pkg = pkg


class _PkgRow(Gtk.Box):
    """One row of the package list; keeps the widgets that _row_bind fills in."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.w = None  # SimpleNamespace with the child widgets
        self.pkg = None  # package shown now, None while the row is recycled
        self.item = None  # its Gtk.ListItem
        self.binding = False  # True while _row_bind sets the widget states
        self.badge_css = None


class ListMixin:
    """The sidebar and the package list: rows, filter, sort, search, selection."""

    _ACTION_ICON_CSS_CLASSES = ("action-install", "action-update", "action-remove")
    # Category picked while a search is active: the search then filters that category only.
    # None = the search covers every source.
    _search_scope: str | None = None

    def _build_sidebar(self):
        sb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sb.set_size_request(162, -1)

        self._filter_btns: dict[str, Gtk.Button] = {}
        pages = {key: (label, icon) for key, label, icon in PAGES}
        for heading, keys in PAGE_GROUPS:
            lbl = Gtk.Label(label=_(heading))
            lbl.add_css_class("sidebar-hdr")
            lbl.set_xalign(0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            sb.append(lbl)
            for key in keys:
                label, icon = pages[key]
                btn = self._mkbtn(page_label(label), icon)
                btn.connect("clicked", self._on_filter, key)
                self._filter_btns[key] = btn
                sb.append(btn)

        for name, key in SOURCE_SETTINGS.items():  # hide the sources that are turned off
            self._filter_btns[name].set_visible(get_setting(key))
        self._hl_sidebar()
        return sb

    def _mkbtn(self, label: str, icon: str) -> Gtk.Button:
        btn = Gtk.Button()
        btn.add_css_class("flat")
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_margin_start(8)
        row.set_margin_end(8)
        row.set_margin_top(4)
        row.set_margin_bottom(4)
        row.append(Gtk.Image.new_from_icon_name(icon))
        lw = Gtk.Label(label=label)
        lw.set_xalign(0)
        lw.set_hexpand(True)
        lw.set_ellipsize(Pango.EllipsizeMode.END)
        row.append(lw)
        btn.set_child(row)
        return btn

    def _hl_sidebar(self):
        for key, btn in self._filter_btns.items():
            lbl = self._btn_label(btn)
            if lbl:
                if key == self.current_filter:
                    lbl.add_css_class("active-filter")
                else:
                    lbl.remove_css_class("active-filter")

    def _btn_label(self, btn) -> Gtk.Label | None:
        row = btn.get_child()
        if not row:
            return None
        child = row.get_first_child()
        while child:
            if isinstance(child, Gtk.Label):
                return child
            child = child.get_next_sibling()
        return None

    def _build_pkg_panel(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        # Toolbar
        tb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tb.set_margin_start(10)
        tb.set_margin_end(10)
        tb.set_margin_top(8)
        tb.set_margin_bottom(8)

        self.search = Gtk.SearchEntry()
        self.search.set_placeholder_text(_("Search…"))
        self.search.set_hexpand(True)
        self.search.connect("activate", lambda _: self._do_search())
        self.search.connect("search-changed", self._on_search_changed)
        tb.append(self.search)

        sb = Gtk.Button(icon_name="system-search-symbolic")
        sb.set_tooltip_text(_("Search"))
        sb.connect("clicked", lambda _: self._do_search())
        tb.append(sb)

        # Sort order
        self.sort_drop = Gtk.DropDown.new_from_strings([_(s) for s in SORT_OPTIONS])
        self.sort_drop.set_selected(SORT_OPTIONS.index(self.current_sort))
        self.sort_drop.set_tooltip_text(_("Sort order"))
        self.sort_drop.connect("notify::selected", self._on_sort_changed)
        tb.append(self.sort_drop)

        # Select all is only shown in the Updates view
        self.sel_all = Gtk.CheckButton(label=_("Select all"))
        self.sel_all.connect("toggled", self._on_select_all)
        self.sel_all.set_visible(False)
        tb.append(self.sel_all)

        # Update button
        self.apply_btn = Gtk.Button(label=_("Update ({n})").format(n=0))
        self.apply_btn.add_css_class("suggested-action")
        self.apply_btn.set_sensitive(False)
        self.apply_btn.connect("clicked", self._apply_updates)
        # Apply button stays always visible now that any checkbox can mean removal
        tb.append(self.apply_btn)

        # The toolbar scrolls sideways when the pane is too narrow for it, instead of asking for
        # a wider pane (longer texts in another language would push the categories out)
        tb_scroll = Gtk.ScrolledWindow()
        tb_scroll.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
        tb_scroll.set_child(tb)
        box.append(tb_scroll)
        box.append(Gtk.Separator())

        sc = Gtk.ScrolledWindow()
        sc.set_vexpand(True)
        # Sideways scrolling when a row is wider than the pane (never widens the window)
        sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        # Virtualized list
        self.store = Gio.ListStore(item_type=PkgItem)
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._row_setup)
        factory.connect("bind", self._row_bind)
        factory.connect("unbind", self._row_unbind)
        self.selection = Gtk.SingleSelection(model=self.store)
        self.selection.set_autoselect(False)
        self.selection.set_can_unselect(True)
        self.selection.connect("notify::selected-item", self._on_item_selected)
        self.listview = Gtk.ListView(model=self.selection, factory=factory)
        self.listview.add_css_class("navigation-sidebar")
        kc = Gtk.EventControllerKey()
        kc.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        kc.connect("key-pressed", self._on_list_key)
        self.listview.add_controller(kc)
        sc.set_child(self.listview)

        self.empty_state = Adw.StatusPage()
        self.empty_state.set_icon_name("system-search-symbolic")
        self.empty_state.set_vexpand(True)

        self.list_stack = Gtk.Stack()
        self.list_stack.set_vexpand(True)
        self.list_stack.add_named(sc, "list")
        self.list_stack.add_named(self.empty_state, "empty")
        box.append(self.list_stack)

        self.count_lbl = Gtk.Label(label="")
        self.count_lbl.add_css_class("dim-label")
        self.count_lbl.set_margin_start(10)
        self.count_lbl.set_margin_top(4)
        self.count_lbl.set_margin_bottom(6)
        self.count_lbl.set_xalign(0)
        self.count_lbl.set_ellipsize(Pango.EllipsizeMode.END)  # long text must not widen the window
        box.append(self.count_lbl)
        return box

    def _set_row_icon(self, img: Gtk.Image, pkg: Package):
        """Real app icon (PAMAC-style) when one can be resolved."""
        name = pkg.icon_name or pkg.name
        if name and self.icon_theme.has_icon(name):
            img.set_from_icon_name(name)
        else:
            img.set_from_icon_name(SOURCE_ICONS.get(pkg.repo, "package-x-generic-symbolic"))

    def _row_setup(self, _factory, list_item):
        """Build the widgets of one row, once. _row_bind fills them in."""
        hb = _PkgRow(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hb.set_margin_start(8)
        hb.set_margin_end(8)
        hb.set_margin_top(5)
        hb.set_margin_bottom(5)

        cb = Gtk.CheckButton()
        cb.connect("toggled", self._on_row_check_toggled, hb)
        hb.append(cb)

        action_icon = Gtk.Image()
        action_icon.set_pixel_size(16)
        hb.append(action_icon)
        app_icon = Gtk.Image()
        app_icon.set_pixel_size(32)
        hb.append(app_icon)

        nb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        nb.set_hexpand(True)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        name = Gtk.Label()
        name.set_xalign(0)
        name.set_ellipsize(Pango.EllipsizeMode.END)
        name.add_css_class("heading")
        top.append(name)
        badge_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        badge_icon = Gtk.Image()
        badge_icon.set_pixel_size(12)
        badge_box.append(badge_icon)
        badge = Gtk.Label()
        badge_box.append(badge)
        top.append(badge_box)
        dep = Gtk.Label(label=_("dep"))
        dep.add_css_class("dep-tag")
        top.append(dep)
        not_inst = Gtk.Label(label=_("not installed"))
        not_inst.add_css_class("not-installed-tag")
        top.append(not_inst)
        nb.append(top)

        vb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        ver = Gtk.Label()
        ver.add_css_class("dim-label")
        ver.set_xalign(0)
        vb.append(ver)
        arrow = Gtk.Label(label="→")
        vb.append(arrow)
        new_ver = Gtk.Label()
        new_ver.add_css_class("has-update")
        vb.append(new_ver)
        nb.append(vb)
        hb.append(nb)

        size = Gtk.Label()
        size.add_css_class("dim-label")
        size.set_halign(Gtk.Align.END)
        hb.append(size)

        right_click = Gtk.GestureClick(button=3)
        right_click.connect("pressed", self._on_row_right_click, hb)
        hb.add_controller(right_click)

        hb.w = SimpleNamespace(
            cb=cb,
            action_icon=action_icon,
            app_icon=app_icon,
            name=name,
            badge=badge,
            badge_box=badge_box,
            badge_icon=badge_icon,
            dep=dep,
            not_inst=not_inst,
            ver=ver,
            arrow=arrow,
            new_ver=new_ver,
            size=size,
        )
        list_item.set_child(hb)

    def _row_bind(self, _factory, list_item):
        """Show one package in a (possibly recycled) row."""
        hb = list_item.get_child()
        pkg = list_item.get_item().pkg
        w = hb.w
        hb.pkg, hb.item = pkg, list_item
        hb.binding = True
        try:
            w.name.set_label(pkg.display_name or pkg.name)
            if hb.badge_css:
                w.badge_box.remove_css_class(hb.badge_css)
            hb.badge_css = f"badge-{pkg.repo}"
            w.badge_box.add_css_class(hb.badge_css)
            w.badge.set_label(pkg.repo)
            w.badge_icon.set_from_icon_name(
                SOURCE_ICONS.get(pkg.repo, "package-x-generic-symbolic")
            )
            w.dep.set_visible(bool(pkg.is_dep))
            w.not_inst.set_visible(not pkg.installed)
            self._set_row_icon(w.app_icon, pkg)

            # Checkbox: re-derive its state from the current filter
            if not pkg.installed:
                w.cb.set_active(pkg.checked)
                w.cb.set_sensitive(True)
                w.cb.set_tooltip_text(_("Select to install"))
            elif self.current_filter == "updates":
                w.cb.set_active(pkg.checked and not pkg.marked_remove)
                w.cb.set_sensitive(pkg.has_update)
                w.cb.set_tooltip_text(_("Select to update") if pkg.has_update else "")
            else:
                w.cb.set_active(pkg.checked and pkg.marked_remove)
                w.cb.set_sensitive(True)
                w.cb.set_tooltip_text(_("Select to uninstall"))
            self._refresh_action_icon(w.action_icon, pkg)

            if pkg.installed:
                w.ver.set_label(pkg.version)
                w.arrow.set_visible(bool(pkg.has_update))
                w.new_ver.set_visible(bool(pkg.has_update))
                w.new_ver.set_label(pkg.update_label if pkg.has_update else "")
            else:
                w.ver.set_label(_("Available: {version}").format(version=pkg.new_version))
                w.arrow.set_visible(False)
                w.new_ver.set_visible(False)

            w.size.set_label(pkg.installed_size or "")
            w.size.set_visible(bool(pkg.installed_size))
        finally:
            hb.binding = False

    def _row_unbind(self, _factory, list_item):
        hb = list_item.get_child()
        if hb is not None:
            hb.pkg = None
            hb.item = None

    def _on_row_check_toggled(self, cb, hb):
        pkg = hb.pkg
        if hb.binding or pkg is None:
            return
        self._on_pkg_check(cb, pkg)
        self._refresh_action_icon(hb.w.action_icon, pkg)

    def _on_row_right_click(self, _gesture, _n_press, x, y, hb):
        if hb.pkg is not None:
            self._show_row_context_menu(hb.pkg, hb, x, y)

    def _show_row_context_menu(self, pkg: Package, row: Gtk.Widget, x: float, y: float):
        """Right-click menu: copy name, open homepage, force-refresh changelog."""
        li = row.item
        if li is not None and li.get_position() != Gtk.INVALID_LIST_POSITION:
            self.selection.set_selected(li.get_position())

        popover = Gtk.Popover()
        popover.set_parent(row)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        popover.set_has_arrow(False)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_start(4)
        box.set_margin_end(4)
        box.set_margin_top(4)
        box.set_margin_bottom(4)

        def _add_item(label: str, callback, sensitive: bool = True):
            btn = Gtk.Button(label=label)
            btn.add_css_class("flat")
            child = btn.get_child()
            if child:
                child.set_xalign(0)
            btn.set_sensitive(sensitive)

            def _on_click(_btn):
                popover.popdown()
                callback()

            btn.connect("clicked", _on_click)
            box.append(btn)

        _add_item(_("Copy name"), lambda: self._copy_text_to_clipboard(pkg.name))
        _add_item(_("Open homepage"), lambda: self._open_uri(pkg.url), sensitive=bool(pkg.url))
        _add_item(_("Force-refresh changelog"), lambda: self._context_force_refresh(pkg))

        popover.set_child(box)
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def _context_force_refresh(self, pkg: Package):
        self._force_refresh_cl(pkg)
        self.footer.set_text(_("Changelog cache cleared for {name}.").format(name=pkg.name))

    def _relevance_score(self, p: Package) -> tuple:
        """Relevance sort key: query match quality first, then PAMAC-style defaults."""
        q = self.search.get_text().lower().strip()
        installed_rank = 0 if p.installed else 1
        if q:
            name = p.name.lower()
            if name == q:
                query_rank = 0
            elif name.startswith(q):
                query_rank = 1
            elif q in name:
                query_rank = 2
            else:
                query_rank = 3  # description-only match
            return (query_rank, installed_rank, p.name.lower())
        if self.current_filter == "all":
            installed_rank = 1 if p.installed else 0
        explicit_rank = 0 if not p.is_dep else 1
        gui_rank = 0 if p.has_desktop_entry else 1
        return (installed_rank, explicit_rank, gui_rank, p.name.lower())

    def _sorted(self, pool: list[Package]) -> list[Package]:
        s = self.current_sort
        if s == "Relevance":
            return sorted(pool, key=self._relevance_score)
        elif s == "A → Z":
            return sorted(pool, key=lambda p: p.name.lower())
        elif s == "Z → A":
            return sorted(pool, key=lambda p: p.name.lower(), reverse=True)
        elif s == "Size ↓":
            return sorted(pool, key=lambda p: p.size_bytes, reverse=True)
        elif s == "Size ↑":
            return sorted(pool, key=lambda p: (p.size_bytes == 0, p.size_bytes))
        elif s == "Updates first":
            return sorted(pool, key=lambda p: (not p.has_update, p.name.lower()))
        return pool

    def _populate_list(self):
        flt = self.current_filter
        q = self.search.get_text().lower().strip()

        # A search covers every source, until a category is picked: then it filters that category
        if q:
            scope = self._search_scope
            pool = [
                p for p in self.all_packages if q in p.name.lower() or q in p.description.lower()
            ]
            finders = {
                "pacman": self._find_installable_matches,
                "flatpak": self._find_installable_flatpak_matches,
                "aur": self._find_installable_aur_matches,
            }
            if scope in finders or scope == "snap":
                pool = [p for p in pool if p.repo == scope]
            elif scope == "updates":
                pool = [p for p in pool if p.has_update]
            elif scope == "explicit":
                pool = [p for p in pool if p.is_explicit]
            elif scope == "orphans":
                pool = [p for p in pool if p.is_orphan]
            # "installed" keeps the installed matches and adds nothing that is not installed yet
            wanted = list(finders) if scope in (None, "all") else [s for s in finders if s == scope]
            timing: dict[str, float] = {}

            def timed(label, fn):
                t0 = time.perf_counter()
                found = fn(q)
                timing[label] = time.perf_counter() - t0
                return found

            self.search_extra_results = [
                p for label in wanted for p in timed(label, finders[label])
            ]
            pool = pool + self.search_extra_results
            if sum(timing.values()) > 0.3:
                log.info(
                    "'%s' was slow: %s",
                    q,
                    ", ".join(f"{k} {v * 1000:.0f} ms" for k, v in timing.items()),
                )
        elif flt == "updates":
            pool = [p for p in self.all_packages if p.has_update]
            self.search_extra_results = []
        elif flt == "explicit":
            pool = [p for p in self.all_packages if p.is_explicit]
            self.search_extra_results = []
        elif flt == "orphans":
            pool = [p for p in self.all_packages if p.is_orphan]
            self.search_extra_results = []
        elif flt == "installed":
            pool = list(self.all_packages)
            self.search_extra_results = []
        elif flt == "all":
            # "All" tab: installed packages plus most popular apps
            extra = self._popular_candidates()
            pool = list(self.all_packages) + extra
            self.search_extra_results = extra
        else:
            pool = [p for p in self.all_packages if p.repo == flt]
            self.search_extra_results = []

        pool = self._sorted(pool)
        self.filtered = pool

        if pool:
            self.list_stack.set_visible_child_name("list")
        else:
            self.list_stack.set_visible_child_name("empty")
            if q:
                self.empty_state.set_title(_("No matching packages"))
                labels = {key: page_label(label) for key, label, _icon in PAGES}
                if self._search_scope not in (None, "all"):
                    place = labels.get(self._search_scope, self._search_scope)
                    text = _("Nothing matches “{query}” in {place}. Try a different search term.")
                    self.empty_state.set_description(text.format(query=q, place=place))
                else:
                    text = _("Nothing matches “{query}”. Try a different search term.")
                    self.empty_state.set_description(text.format(query=q))
            elif flt == "orphans":
                self.empty_state.set_title(_("No orphans"))
                self.empty_state.set_description(
                    _("Every package that was installed as a dependency is still needed.")
                )
            else:
                self.empty_state.set_title(_("No packages here"))
                self.empty_state.set_description(_("Nothing in this category right now."))

        # All items at once; GTK only creates widgets for the rows on screen
        self.store.splice(0, self.store.get_n_items(), [PkgItem(p) for p in pool])

        # 'Select all' is for the pages where a whole list is acted on at once
        is_upd = flt in ("updates", "orphans")
        self.sel_all.set_visible(is_upd)

        self._update_counts_label()
        self._update_footer()

        total = self._checked_count()
        self.apply_btn.set_sensitive(total > 0)
        self.apply_btn.set_label(self._apply_btn_label())

    def _selectable_pool(self) -> list:
        """All packages that can currently have `.checked` set."""
        return self.all_packages + self.search_extra_results

    def _checked_count(self) -> int:
        return sum(1 for p in self._selectable_pool() if p.checked)

    def _apply_btn_label(self) -> str:
        checked = [p for p in self._selectable_pool() if p.checked]
        n = len(checked)
        if not n:
            return _("Update ({n})").format(n=0)
        installs, removals, updates = classify_selection(checked)
        kinds = sum(bool(g) for g in (installs, removals, updates))
        if kinds > 1:
            return _("Apply ({n})").format(n=n)
        if removals:
            return _("Uninstall ({n})").format(n=n)
        if installs:
            return _("Install ({n})").format(n=n)
        return _("Update ({n})").format(n=n)

    def _on_filter(self, btn, key):
        self.current_filter = key
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)  # fold the categories away after a pick
        if self.search.get_text().strip():
            self._search_scope = key  # keep the search; the category now filters it
        else:
            self._search_scope = None
            self.search.set_text("")
        self._hl_sidebar()
        if key != "updates":
            # Only clear install/update selections
            for p in self.all_packages:
                if not p.marked_remove:
                    p.checked = False
            for p in self._available_cache.values():
                if not p.marked_remove:
                    p.checked = False
            self.sel_all.set_active(False)
        self._populate_list()

    def _on_search_changed(self, entry):
        """Typing waits for Enter; emptying the field (clear icon, Esc) restores the category view."""
        if not entry.get_text().strip() and self._searched:
            self._do_search()

    def _do_search(self):
        q = self.search.get_text().strip()
        self._searched = q
        if q:
            # Highlight the category the search is limited to, "All" when it covers everything
            shown = self._search_scope or "all"
            for key, btn in self._filter_btns.items():
                lbl = self._btn_label(btn)
                if lbl:
                    if key == shown:
                        lbl.add_css_class("active-filter")
                    else:
                        lbl.remove_css_class("active-filter")
        else:
            self._search_scope = None
            self._hl_sidebar()
        self._populate_list()

    def _on_sort_changed(self, drop, _param):
        self.current_sort = SORT_OPTIONS[drop.get_selected()]
        self._populate_list()

    def _on_select_all(self, btn):
        if self.current_filter == "orphans":
            # here a ticked box means "uninstall"
            for p in self.filtered:
                if p.is_orphan:
                    p.checked = btn.get_active()
                    p.marked_remove = btn.get_active()
            self._populate_list()
            return
        for p in self.filtered:
            if p.has_update:
                p.checked = btn.get_active()
                # Select-all only lives on the Updates tab
                p.marked_remove = False
        self._populate_list()

    def _checkbox_action_visual(self, pkg: Package) -> tuple | None:
        """Returns (icon_name, css_class, tooltip) describing what a checked box means."""
        if not pkg.installed:
            if pkg.checked:
                return ("list-add-symbolic", "action-install", _("Will be installed"))
            return None
        if self.current_filter == "updates":
            if pkg.checked and not pkg.marked_remove:
                return (
                    "software-update-available-symbolic",
                    "action-update",
                    _("Will be updated"),
                )
            return None
        if pkg.checked and pkg.marked_remove:
            return ("user-trash-symbolic", "action-remove", _("Will be uninstalled"))
        return None

    def _refresh_action_icon(self, img: Gtk.Image, pkg: Package):
        for cls in self._ACTION_ICON_CSS_CLASSES:
            img.remove_css_class(cls)
        visual = self._checkbox_action_visual(pkg)
        if visual:
            icon_name, css_class, tooltip = visual
            img.set_from_icon_name(icon_name)
            img.add_css_class(css_class)
            img.set_tooltip_text(tooltip)
            img.set_visible(True)
        else:
            img.set_visible(False)

    def _on_pkg_check(self, cb, pkg: Package):
        active = cb.get_active()
        pkg.checked = active
        # Resolve what this checkbox means at the moment it's toggled
        pkg.marked_remove = bool(active and pkg.installed and self.current_filter != "updates")
        total = self._checked_count()
        self.apply_btn.set_sensitive(total > 0)
        self.apply_btn.set_label(self._apply_btn_label())
        self._update_counts_label()
        self._update_footer()

    def _on_list_key(self, _controller, keyval, _keycode, state):
        if keyval not in (Gdk.KEY_Up, Gdk.KEY_Down):
            return False
        if state & (
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.ALT_MASK
        ):
            return False
        n = self.store.get_n_items()
        if n == 0:
            return False
        cur = self.selection.get_selected()
        if cur == Gtk.INVALID_LIST_POSITION:
            pos = 0
        else:
            pos = max(0, min(n - 1, cur + (1 if keyval == Gdk.KEY_Down else -1)))
        try:
            self.listview.scroll_to(
                pos, Gtk.ListScrollFlags.SELECT | Gtk.ListScrollFlags.FOCUS, None
            )
        except AttributeError:
            self.selection.set_selected(pos)
        return True

    def _on_item_selected(self, selection, _pspec):
        item = selection.get_selected_item()
        if item is None:
            return
        pkg = item.pkg
        self.selected_pkg = pkg
        self.d_name.set_markup(f"<b>{GLib.markup_escape_text(pkg.display_name or pkg.name)}</b>")
        self.d_desc.set_text(pkg.description or _("Loading…"))
        if pkg.icon_name and self.icon_theme.has_icon(pkg.icon_name):
            self.d_icon.set_from_icon_name(pkg.icon_name)
        else:
            self.d_icon.set_from_icon_name(SOURCE_ICONS.get(pkg.repo, "package-x-generic-symbolic"))
        if (
            pkg.repo in ("flatpak", "snap")
            and (
                not pkg.description
                or not pkg.url
                or (pkg.repo == "flatpak" and not pkg.display_name)
            )
            and not pkg.enrich_tried
            and pkg.cl_key not in self._enrich_inflight
        ):
            self._enrich_inflight.add(pkg.cl_key)
            threading.Thread(target=self._enrich_bg, args=(pkg,), daemon=True).start()
        self._sync_pkgbuild_tab(pkg)
        self._render_detail()

    def _make_cached_icon(self) -> Gtk.Image:
        icon = Gtk.Image.new_from_icon_name("document-open-recent-symbolic")
        icon.set_tooltip_text(_("Loaded from cache"))
        icon.add_css_class("dim-label")
        return icon
