"""Real windows (GTK + libadwaita): PKGBUILD tab, confirm dialogs, update note, removal preview,
All tab, refresh button and limit hints, About dialog and the GitHub token dialog.

Nothing real is touched: package loading, update checks and downloads are switched off, the
network is not used, and `pacman`/`vercmp`/`yay` are fake scripts."""

import os
import subprocess
import tempfile
import threading
import time
import traceback
import types
from pathlib import Path

from helpers import Checks, load_pakchan

pk = load_pakchan()
from gi.repository import Adw, Gio, GLib, Gtk

check = Checks()
folder = tempfile.mkdtemp()
pk.CHANGELOG_DB, pk.CACHE_DIR = pk.Path(folder) / "cl.json", pk.Path(folder)
pk.AUR_INDEX_DB = pk.Path(folder) / "no-such-index.db"
pk.PakchanWindow._load_packages = lambda self: None  # don't read the real package databases
pk.PakchanWindow._start_update_check = lambda self: None  # ...or start update checks
pk.refresh_mappings_bg = lambda: None
pk.refresh_aur_meta_bg = lambda: None
PAC_LOG = os.path.join(folder, "pacman-calls.log")
os.environ["FAKE_PAC_LOG"] = PAC_LOG
P = pk.Package


def pump(seconds):
    end = time.time() + seconds
    context = GLib.MainContext.default()
    while time.time() < end:
        while context.pending():
            context.iteration(False)
        time.sleep(0.01)


def walk(widget):
    found, child = [], widget.get_first_child()
    while child:
        found.append(child)
        found += walk(child)
        child = child.get_next_sibling()
    return found


class FakeDialog:
    """Stands in for Adw.AlertDialog and records what would have been shown."""

    last = None

    def __init__(self, heading="", body=""):
        self.heading, self.body, self.responses, self.extra = heading, body, [], None
        self.default = self.close = self.handler = None
        self.handler_args = ()
        self.appearance = {}
        FakeDialog.last = self

    def add_response(self, response_id, label):
        self.responses.append(response_id)

    def set_response_appearance(self, response_id, appearance):
        self.appearance[response_id] = appearance

    def set_default_response(self, response_id):
        self.default = response_id

    def set_close_response(self, response_id):
        self.close = response_id

    def set_extra_child(self, widget):
        self.extra = widget

    def connect(self, signal, handler, *extra):
        self.handler, self.handler_args = handler, extra

    def present(self, *args):
        pass


def run_checks(app):
    window = pk.PakchanWindow(application=app)
    pump(0.5)

    def labels():
        return [
            w.get_label() for w in walk(window.d_box) if isinstance(w, Gtk.Label) and w.get_label()
        ]

    def buttons(label):
        return [
            w for w in walk(window.d_box) if isinstance(w, Gtk.Button) and w.get_label() == label
        ]

    def icons():
        return [
            w
            for w in walk(window.d_box)
            if isinstance(w, Gtk.Image) and w.get_tooltip_text() == "Loaded from cache"
        ]

    def text_view():
        return next(
            (
                w.get_buffer().get_text(
                    w.get_buffer().get_start_iter(), w.get_buffer().get_end_iter(), True
                )
                for w in walk(window.d_box)
                if isinstance(w, Gtk.TextView)
            ),
            None,
        )

    def confirm(selection, wait=0.0):
        FakeDialog.last = None
        window._confirm_and_apply(selection)
        pump(wait)
        end = time.time() + 3
        while FakeDialog.last is None and window._preview_busy and time.time() < end:
            pump(0.02)  # a dry run (pacman --print) is still going in the background
        return FakeDialog.last

    # ---- the real Preferences dialog opens on the GitHub tab (before the dialogs are replaced by fakes)
    try:
        prefs = window._on_preferences(None, None, "github")
        pump(0.3)
        opened = True
    except Exception as error:
        print("error:", error)
        opened = False
    check(
        "the real Preferences window opens on the GitHub tab without error, and can be resized",
        opened and prefs.get_resizable(),
    )
    prefs.close()
    pk.Adw.AlertDialog = FakeDialog

    # ---- PKGBUILD tab
    fetched = []

    def fake_fetch(name):
        fetched.append(name)
        if name == "bad":
            return None, "git clone of bad failed: repository not found"
        return "pkgname=foo\nbuild() { make; }\n", ""

    pk.fetch_aur_pkgbuild = fake_fetch
    aur = P(name="foo", version="1", new_version="", description="", repo="aur")
    bad = P(name="bad", version="1", new_version="", description="", repo="aur")
    pacman = P(name="bar", version="1", new_version="", description="", repo="pacman")
    tab = window._tab_btns["pkgbuild"]
    check("PKGBUILD tab: hidden at start", not tab.get_visible())
    window.selected_pkg = aur
    window._sync_pkgbuild_tab(aur)
    check("PKGBUILD tab: visible for an AUR package", tab.get_visible())
    window._on_tab(tab, "pkgbuild")
    pump(0.5)
    check("PKGBUILD tab: the script is shown", (text_view() or "").startswith("pkgname=foo"))
    check(
        "PKGBUILD tab: a warning says AUR packages are not vetted",
        any("not vetted" in t for t in labels()),
    )
    window._render_detail()
    pump(0.2)
    check("PKGBUILD tab: downloaded once, then cached", fetched == ["foo"])
    window.selected_pkg = bad
    window._sync_pkgbuild_tab(bad)
    window._render_detail()
    pump(0.5)
    check(
        "PKGBUILD tab: a failed download shows the error with its reason",
        any("Could not get the PKGBUILD" in t for t in labels())
        and any("repository not found" in t for t in labels()),
    )
    window.selected_pkg = pacman
    window._sync_pkgbuild_tab(pacman)
    check(
        "PKGBUILD tab: hidden for a pacman package, view falls back to Changelog",
        not tab.get_visible() and window.current_tab == "changelog" and not tab.get_active(),
    )
    count = len(walk(window.d_box))
    window._pkgbuild_done(aur, "late answer")
    check(
        "PKGBUILD tab: a late answer for a package that is no longer selected changes nothing",
        len(walk(window.d_box)) == count,
    )

    # ---- confirm dialogs: note about pending updates
    new_pacman = P(
        name="n",
        version="",
        new_version="1",
        description="",
        repo="pacman",
        installed=False,
        checked=True,
    )
    new_aur = P(
        name="m",
        version="",
        new_version="1",
        description="",
        repo="aur",
        installed=False,
        checked=True,
    )
    new_flatpak = P(
        name="org.x.Y",
        version="",
        new_version="1",
        description="",
        repo="flatpak",
        installed=False,
        checked=True,
    )
    update = P(
        name="a", version="1.0", new_version="2.0", description="", repo="pacman", checked=True
    )
    window.all_packages = [
        P(name="a", version="1.0", new_version="", description="", repo="pacman"),
        P(name="b", version="1.0", new_version="", description="", repo="pacman"),
        P(name="c", version="1.0", new_version="", description="", repo="aur"),
    ]
    window.pacman_sync_full = {"a": {"version": "2.0"}, "b": {"version": "1.0"}}
    NOTE = "updates waiting to be processed"
    check(
        "pending updates are detected from the local database",
        window._local_db_has_pending() is True,
    )
    check(
        "install note: shown for a new pacman package, without a count",
        NOTE in confirm([new_pacman]).body and "1 update" not in confirm([new_pacman]).body,
    )
    check("install note: shown for a new AUR package", NOTE in confirm([new_aur]).body)
    check("install note: not for a Flatpak install", NOTE not in confirm([new_flatpak]).body)
    check("install note: not for a plain update", NOTE not in confirm([update]).body)
    window.pacman_sync_full = {"a": {"version": "3.0"}, "b": {"version": "2.0"}}
    check(
        "install note: same wording with several pending updates",
        NOTE in confirm([new_pacman]).body and "2 updates" not in confirm([new_pacman]).body,
    )
    window.pacman_sync_full = {"a": {"version": "1.0"}, "b": {"version": "1.0"}}
    check("install note: not when nothing is pending", NOTE not in confirm([new_pacman]).body)
    window.pacman_sync_full = {}
    check("install note: not without database data", NOTE not in confirm([new_pacman]).body)

    # ---- individual installs and updates: what pacman pulls in is stated before asking
    PREVIEW = "Pacman will also install or update these"
    libold = P(name="libold", version="1.0", new_version="", description="", repo="pacman")
    pending_a = P(name="a", version="1.0", new_version="2.0", description="", repo="pacman")
    pending_b = P(name="b", version="1.0", new_version="2.0", description="", repo="pacman")
    window.all_packages = [libold, pending_a, pending_b]
    window.pacman_sync_full = {
        "n": {"version": "1", "depends": "libdep>=3.0, libold>=2.0, glibc"},
        "a": {"version": "2.0", "depends": "libdep>=3.0"},
    }
    open(PAC_LOG, "w").close()
    os.environ["FAKE_PAC_S"] = "deps"
    dialog = confirm([new_pacman])
    check(
        "dependencies: a new package lists what pacman pulls in, with versions and the reason",
        dialog.heading == "Install selected packages?"
        and PREVIEW in dialog.body
        and "• libdep 3.0-1 (new) — needed by n: libdep>=3.0" in dialog.body
        and "• libold 1.0 → 2.0-1 — needed by n: libold>=2.0" in dialog.body,
    )
    check(
        "dependencies: the package itself is not listed as a dependency of itself",
        "• n " not in dialog.body,
    )
    check(
        "dependencies: pacman is asked with -S --print for exactly that package",
        "args: -S --print --print-format %n %v -- n  LC_ALL=C" in Path(PAC_LOG).read_text(),
    )
    pending_a.checked = True
    dialog = confirm([pending_a])
    check(
        "dependencies: updating one of several pending updates (the individual way) works too",
        dialog.heading == "Update selected packages?"
        and "• libdep 3.0-1 (new) — needed by a: libdep>=3.0" in dialog.body,
    )
    os.environ.pop("FAKE_PAC_S")
    check(
        "dependencies: nothing extra to say when the package needs nothing else",
        PREVIEW not in confirm([new_pacman]).body,
    )
    os.environ["FAKE_PAC_S"] = "breaks"
    dialog = confirm([pending_a])
    check(
        "dependencies: an update that breaks another package is refused, saying who needs what",
        dialog.heading == "Cannot install or update these packages"
        and "other needs libdep<3" in dialog.body
        and window._preview_busy is False,
    )
    os.environ["FAKE_PAC_S"] = "broken"
    check(
        "dependencies: when the dry run itself fails the usual question is asked without it",
        confirm([new_pacman]).heading == "Install selected packages?",
    )
    os.environ.pop("FAKE_PAC_S")
    open(PAC_LOG, "w").close()
    pending_b.checked = True
    dialog = confirm([pending_a, pending_b])
    check(
        "dependencies: every pending update selected -> -Syu, no dry run is needed",
        dialog.heading == "Update selected packages?" and Path(PAC_LOG).read_text() == "",
    )
    window.pacman_sync_full = {}

    # ---- AUR packages need a helper, for updates as well as installs (not for removals)
    aur_update = P(
        name="m2", version="1", new_version="2", description="", repo="aur", checked=True
    )
    aur_removal = P(
        name="m3",
        version="1",
        new_version="",
        description="",
        repo="aur",
        checked=True,
        marked_remove=True,
    )
    real_cmd_exists = pk.cmd_exists
    pk.cmd_exists = lambda cmd: False
    try:
        check(
            "AUR helper: installing from the AUR without yay or paru is refused",
            confirm([new_aur]).heading == "AUR helper required",
        )
        check(
            "AUR helper: so is updating an AUR package",
            confirm([aur_update]).heading == "AUR helper required",
        )
        check(
            "AUR helper: a pacman package is not held up",
            confirm([update]).heading != "AUR helper required",
        )
        check(
            "AUR helper: removing an AUR package needs none",
            confirm([aur_removal], 0.7).heading != "AUR helper required",
        )
    finally:
        pk.cmd_exists = real_cmd_exists
    check(
        "AUR helper: with one installed the AUR package goes ahead",
        confirm([aur_update]).heading != "AUR helper required",
    )

    # ---- the Install button of one package: asking, and then cancelling, selects nothing
    inst = P(
        name="inst", version="", new_version="1", description="", repo="pacman", installed=False
    )
    applied = []
    window._do_apply = lambda sel: applied.append(sel)
    FakeDialog.last = None
    window._install_one(inst)
    end = time.time() + 3
    while FakeDialog.last is None and time.time() < end:
        pump(0.02)
    dialog = FakeDialog.last
    check(
        "install one: asks first, and the package is not ticked in the list",
        dialog is not None and dialog.heading == "Install selected packages?" and not inst.checked,
    )
    dialog.handler(dialog, "cancel", *dialog.handler_args)
    check(
        "install one: after Cancel nothing stays selected and nothing was installed",
        not inst.checked and applied == [],
    )
    FakeDialog.last = None
    window._install_one(inst)
    end = time.time() + 3
    while FakeDialog.last is None and time.time() < end:
        pump(0.02)
    dialog = FakeDialog.last
    dialog.handler(dialog, "apply", *dialog.handler_args)
    check(
        "install one: Install applies that one package, still without ticking it",
        applied == [[inst]] and not inst.checked,
    )
    del window._do_apply

    # ---- selecting a Flatpak that no catalog knows: looked up once, not at every selection
    enrich_runs = []
    real_enrich, real_run, real_web = pk.enrich_pkg, pk.run, pk.http_get_json
    pk.enrich_pkg = lambda p: (enrich_runs.append(p.name), real_enrich(p))[1]
    pk.run = lambda cmd, timeout=30: ("", "", 1)
    pk.http_get_json = lambda url, timeout=14: None
    nowhere = P(
        name="org.example.Nowhere", version="1.0", new_version="", description="", repo="flatpak"
    )
    chooser = types.SimpleNamespace(get_selected_item=lambda: types.SimpleNamespace(pkg=nowhere))
    tab, window.current_tab = window.current_tab, "info"  # not the changelog: no look-up here
    packages, window.all_packages = window.all_packages, [*window.all_packages, nowhere]

    def choose():
        window._on_item_selected(chooser, None)
        end = time.time() + 3
        while window._enrich_inflight and time.time() < end:
            pump(0.02)

    try:
        choose()
        choose()
        choose()
        check(
            "enrich: an app nothing knows is looked up once, not at every selection",
            enrich_runs == ["org.example.Nowhere"] and nowhere.enrich_tried,
        )
        loaded, pk.MAPPINGS_LOADED = pk.MAPPINGS_LOADED, True
        try:
            window._on_network_changed(None, True)
        finally:
            pk.MAPPINGS_LOADED = loaded
        choose()
        check(
            "enrich: ... and once more when the connection is back (it may have failed offline)",
            len(enrich_runs) == 2,
        )
    finally:
        pk.enrich_pkg, pk.run, pk.http_get_json = real_enrich, real_run, real_web
        window.current_tab, window.all_packages = tab, packages

    # ---- the pages of the sidebar come from one table
    keys = [key for key, _label, _icon in pk.PAGES]
    check(
        "pages: the sidebar has one button per page of the table, in its order",
        list(window._filter_btns) == keys,
    )
    check(
        "pages: the Start page setting offers the same pages with the same labels",
        [(label, key) for key, label, _icon in pk.PAGES] == window._START_PAGE_LABELS,
    )
    saved_page = pk.get_setting("start_page")
    accepted = []
    for key in keys:
        pk.set_setting("start_page", key)
        accepted.append(pk.get_setting("start_page") == key)
    pk.set_setting("start_page", "nonsense")
    check(
        "pages: every page is accepted as the start page, a page that does not exist is not",
        all(accepted) and pk.get_setting("start_page") in keys,
    )
    pk.set_setting("start_page", saved_page)
    check(
        "pages: each package source has an icon, from the same table",
        set(pk.SOURCE_ICONS) == {"pacman", "aur", "flatpak", "snap"}
        and all(pk.SOURCE_ICONS[k] == icon for k, _l, icon in pk.PAGES if k in pk.SOURCE_ICONS),
    )
    opened = []
    window._open_uri = opened.append
    window._on_submit_source(None, None)
    del window._open_uri
    check(
        "Submit changelog source (menu): opens the submission page through the checked opener",
        opened == [pk.SUBMIT_PAGE_URL],
    )

    # ---- confirm dialogs: texts
    def removal(name, repo="pacman"):
        return P(
            name=name,
            version="1",
            new_version="",
            description="",
            repo=repo,
            checked=True,
            marked_remove=True,
        )

    os.environ["FAKE_PAC"] = "none"
    window.all_packages = [removal("mousepad"), removal("gedit"), update]
    texts = {
        "install": confirm([new_pacman]).body,
        "update": confirm([update]).body,
        "mixed": confirm([new_pacman, removal("mousepad")], 0.7).body,
    }
    check(
        "dialog texts: install / update / mixed",
        texts
        == {
            "install": "Install 1 package(s).",
            "update": "Update 1 package(s).",
            "mixed": "Apply 2 package(s), including 1 removal(s).",
        },
    )
    check(
        "a pure install is headed 'Install selected packages?'",
        confirm([new_pacman]).heading == "Install selected packages?",
    )
    check(
        "a mixed batch is headed 'Apply selected changes?'",
        confirm([new_pacman, removal("mousepad")], 0.7).heading == "Apply selected changes?",
    )

    # ---- removal preview (what pacman would remove along with the package)
    def uninstall(mode, selection, wait=0.7):
        os.environ["FAKE_PAC"] = mode
        return confirm(selection, wait)

    dialog = uninstall("extra", [removal("mousepad")])
    check(
        "removal preview: extra dependencies are listed",
        dialog.heading == "Uninstall selected packages?"
        and "mousepad and these unused" in dialog.body
        and "• libbar" in dialog.body
        and "• libfoo" in dialog.body
        and "• mousepad" not in dialog.body,
    )
    check(
        "removal preview: nothing extra -> 'Remove mousepad.'",
        uninstall("none", [removal("mousepad")]).body == "Remove mousepad.",
    )
    check(
        "removal preview: two packages without extras",
        uninstall("none", [removal("mousepad"), removal("gedit")]).body
        == "Remove mousepad, gedit.",
    )
    dialog = uninstall("refuse", [removal("gedit")])
    check(
        "removal preview: something still needs it -> 'Cannot uninstall' and no confirm dialog",
        dialog.heading == "Cannot uninstall"
        and "gedit-dark-variant needs gedit" in dialog.body
        and dialog.responses == ["ok"],
    )
    check(
        "removal preview: pacman can't run it -> generic text",
        uninstall("root", [removal("mousepad")]).body
        == "Remove mousepad and its unused dependencies.",
    )
    check(
        "removal preview: several packages, generic text says 'their'",
        uninstall("root", [removal("mousepad"), removal("gedit")]).body
        == "Remove mousepad, gedit and their unused dependencies.",
    )
    dialog = uninstall("extra", [new_pacman, removal("mousepad")])
    check(
        "removal preview: mixed batch lists the extras under the summary",
        dialog.heading == "Apply selected changes?"
        and "removed too" in dialog.body
        and "• libfoo" in dialog.body,
    )
    open(PAC_LOG, "w").close()
    flatpak = removal("org.x.Y", "flatpak")
    os.environ["FAKE_PAC"] = "extra"
    dialog = confirm([flatpak], 0.3)
    check(
        "removal preview: Flatpak removals don't involve pacman",
        Path(PAC_LOG).read_text() == "" and "its unused" in dialog.body,
    )
    os.environ["FAKE_PAC"] = "slow"
    FakeDialog.last = None
    started = time.time()
    window._confirm_and_apply([removal("mousepad")])
    window._confirm_and_apply([removal("mousepad")])
    check(
        "removal preview: runs in the background (the window is not blocked)",
        time.time() - started < 0.5,
    )
    pump(2.8)
    check(
        "removal preview: a second click while it runs gives no second dialog; busy flag cleared",
        FakeDialog.last is not None and window._preview_busy is False,
    )
    check(
        "removal preview: pacman is asked with -Rs --print and a fixed locale",
        "-Rs --print --print-format %n" in Path(PAC_LOG).read_text()
        and "LC_ALL=C" in Path(PAC_LOG).read_text(),
    )

    # ---- All tab: popular picks (pacman only)
    window.all_packages = [
        P(name="vlc", version="1", new_version="", description="", repo="pacman")
    ]
    window.pacman_sync_full = {
        n: {"version": "1", "desc": n} for n in ("firefox", "vlc", "gimp", "notpopular")
    }
    picks = window._popular_candidates()
    check(
        "All tab: popular picks skip installed and unlisted packages, all from pacman",
        [p.name for p in picks] == ["firefox", "gimp"] and all(p.repo == "pacman" for p in picks),
    )
    window.current_filter = "all"
    window.search.set_text("")
    window._populate_list()
    check(
        "All tab: installed packages plus the picks, counted in the footer label",
        [p.name for p in window.filtered if not p.installed] == ["firefox", "gimp"]
        and window.count_lbl.get_text().endswith("2 popular picks"),
    )

    # ---- a search stays when a category is picked, and the category then filters it
    window.all_packages = [
        P(name="local-a", version="1", new_version="2", description="", repo="pacman"),
        P(name="local-b", version="1", new_version="", description="", repo="aur"),
        P(name="other", version="1", new_version="", description="local tool", repo="pacman"),
        P(name="zzz", version="1", new_version="", description="", repo="pacman"),
    ]
    window.pacman_sync_full = {"localrepo": {"version": "1", "desc": "x"}}
    window._find_installable_flatpak_matches = lambda q: []
    window._find_installable_aur_matches = lambda q: [
        P(
            name="local-aur-new",
            version="",
            new_version="1",
            description="",
            repo="aur",
            installed=False,
        )
    ]

    def found():
        return sorted(p.name for p in window.filtered)

    window.current_filter = "installed"
    window.search.set_text("local")
    window._do_search()
    check(
        "search: without a category pick it covers every source",
        found() == ["local-a", "local-aur-new", "local-b", "localrepo", "other"],
    )
    window._on_filter(None, "aur")
    check(
        "search + AUR: the search text stays, only AUR matches are listed",
        window.search.get_text() == "local" and found() == ["local-aur-new", "local-b"],
    )
    check(
        "search + AUR: the AUR entry is the highlighted one",
        window._btn_label(window._filter_btns["aur"]).has_css_class("active-filter")
        and not window._btn_label(window._filter_btns["all"]).has_css_class("active-filter"),
    )
    window._on_filter(None, "installed")
    check(
        "search + Installed: only the installed matches",
        found() == ["local-a", "local-b", "other"],
    )
    window._on_filter(None, "pacman")
    check(
        "search + Pacman: installed and not installed pacman matches",
        found() == ["local-a", "localrepo", "other"],
    )
    window._on_filter(None, "updates")
    check("search + Updates: only matches with an update", found() == ["local-a"])
    window._on_filter(None, "all")
    check(
        "search + All: every source again",
        found() == ["local-a", "local-aur-new", "local-b", "localrepo", "other"],
    )
    window._on_filter(None, "aur")
    window.search.set_text("")
    pump(0.3)
    check(
        "search cleared: the picked category is listed whole, the scope is forgotten",
        window._search_scope is None and window.current_filter == "aur",
    )
    window._on_filter(None, "pacman")
    check(
        "a category picked without a search is a plain category view",
        window._search_scope is None and window.search.get_text() == "",
    )
    del window._find_installable_flatpak_matches, window._find_installable_aur_matches
    window.current_filter = "installed"

    # ---- Explicit and Orphans pages, and changing the install reason
    window.all_packages = [
        P(name="app", version="1", new_version="", description="", repo="pacman"),
        P(
            name="lib-used",
            version="1",
            new_version="",
            description="",
            repo="pacman",
            is_dep=True,
            required_by=["app"],
        ),
        P(
            name="lib-old",
            version="1",
            new_version="",
            description="",
            repo="pacman",
            is_dep=True,
        ),
        P(
            name="lib-old2",
            version="1",
            new_version="",
            description="",
            repo="aur",
            is_dep=True,
        ),
        P(name="flat", version="1", new_version="", description="", repo="flatpak"),
    ]
    window.search.set_text("")
    window._on_filter(None, "explicit")
    check(
        "Explicit page: only pacman and AUR packages that were not installed as dependencies",
        found() == ["app"],
    )
    window._on_filter(None, "orphans")
    check(
        "Orphans page: the dependencies nothing needs, with a Select all box",
        found() == ["lib-old", "lib-old2"] and window.sel_all.get_visible(),
    )
    window.sel_all.set_active(True)
    check(
        "Orphans page: Select all ticks them for uninstall and the button says so",
        all(p.checked and p.marked_remove for p in window.filtered)
        and window.apply_btn.get_label() == "Uninstall (2)",
    )
    window.sel_all.set_active(False)
    check(
        "Orphans page: unticking Select all clears them again",
        not any(p.checked or p.marked_remove for p in window.all_packages),
    )
    window._on_filter(None, "installed")
    window.search.set_text("old")
    window._on_filter(None, "orphans")  # picked while a search is active: no source is searched
    check(
        "search + Orphans: only the orphans that match",
        window.search.get_text() == "old" and found() == ["lib-old", "lib-old2"],
    )
    window.search.set_text("old2")
    window._do_search()
    check("search + Orphans: the search can be narrowed", found() == ["lib-old2"])
    window.search.set_text("")
    pump(0.3)

    started = []
    window._start_runner = lambda runner, uses_aur: started.append(runner)
    dep = window.all_packages[2]
    window._on_filter(None, "orphans")
    window._set_install_reason(dep, False)
    check(
        "install reason: the command is pacman -D --asexplicit for that package",
        len(started) == 1
        and "pacman -D --asexplicit lib-old" in started[0]
        and window._reason_change == (dep, False),
    )
    window._update_finished(1)  # as if the password prompt was cancelled
    check(
        "install reason: a failed change leaves the package as it was",
        dep.is_dep and window._reason_change is None and "lib-old" in found(),
    )
    window.selected_pkg = dep
    dep.checked = dep.marked_remove = True  # queued for uninstall earlier, e.g. by Select all
    window._set_install_reason(dep, False)
    window._update_finished(0)
    check(
        "install reason: after a good change the package is explicit and leaves Orphans",
        not dep.is_dep and dep.is_explicit and "lib-old" not in found(),
    )
    check(
        "install reason: it is no longer queued for uninstall, nothing is left selected",
        not dep.checked
        and not dep.marked_remove
        and window.apply_btn.get_label() == "Update (0)"
        and not window.apply_btn.get_sensitive(),
    )
    check(
        "install reason: a selected package that left the list is deselected, the panel is cleared",
        window.selected_pkg is None and "Select a package" in window.d_name.get_label(),
    )
    window.selected_pkg = dep
    window.current_tab = "info"
    window._render_detail()
    check(
        "Info tab: shows the install reason and a button for the other one",
        "Explicitly installed" in labels() and len(buttons("Mark as a dependency")) == 1,
    )
    window._set_install_reason(dep, True)
    window._update_finished(0)
    window._render_detail()
    check(
        "install reason: marked as a dependency again -> an orphan, with the matching button",
        dep.is_dep
        and dep.is_orphan
        and "lib-old" in found()
        and "Installed as a dependency" in labels()
        and len(buttons("Mark as explicitly installed")) == 1,
    )
    check(
        "Info tab: Required by says none for it, and names the package that needs another one",
        "Required by" in labels() and "none" in labels(),
    )
    many = [f"pkg{i:02d}" for i in range(25)]
    dep.required_by = ["a", "b", "c"]
    window._render_detail()
    check(
        "Info tab: a short Required by list is shown in full, with nothing to unfold",
        "a, b, c" in labels()
        and not [w for w in walk(window.d_box) if isinstance(w, Gtk.Expander)],
    )
    dep.required_by = many
    window._render_detail()
    expanders = [w for w in walk(window.d_box) if isinstance(w, Gtk.Expander)]
    check(
        "Info tab: a long Required by list starts folded and says how many packages it holds",
        len(expanders) == 1
        and not expanders[0].get_expanded()
        and expanders[0].get_label_widget().get_label().startswith("25 packages: pkg00, pkg01"),
    )
    expanders[0].set_expanded(True)
    pump(0.1)
    check(
        "Info tab: opening it shows every name, none cut off",
        expanders[0].get_child().get_label() == ", ".join(many)
        and expanders[0].get_label_widget().get_label() == "25 packages",
    )
    dep.required_by = []
    window._render_detail()
    count = len(started)
    window._action_started()
    window._set_install_reason(dep, False)
    check(
        "install reason: nothing starts while another action is running",
        len(started) == count and window._reason_change is None,
    )
    window._action_stopped()
    del window._start_runner
    window.current_tab = "changelog"
    window.current_filter = "installed"

    # ---- install from a package file, refresh the databases
    ran = []
    window._start_runner = lambda runner, uses_aur: ran.append(runner)
    toasts = []
    window._show_toast = lambda title, **kw: toasts.append(title)
    window._install_file("/tmp/my pkg/foo-1-1-x86_64.pkg.tar.zst")
    check(
        "install file: pacman -U with the quoted path runs in the panel",
        len(ran) == 1
        and "pacman -U --noconfirm -- '/tmp/my pkg/foo-1-1-x86_64.pkg.tar.zst'" in ran[0]
        and window.action_running
        and "Installing foo-1-1-x86_64.pkg.tar.zst" in window.update_status_lbl.get_text(),
    )
    window._action_stopped()
    window._install_file("/tmp/notes.txt")
    window._install_file("/tmp/foo-1-1-x86_64.pkg.tar.zst", "cancel")
    check(
        "install file: Cancel, or a file that is not a package, runs nothing",
        len(ran) == 1 and toasts == ["That file name cannot be used."],
    )
    toasts.clear()
    window._offer_file_install("/tmp/notes.txt")
    check(
        "install file: a file that is not a package file is refused before pacman is asked",
        toasts == ["That is not a package file or a Flatpak file."] and not window._file_check_busy,
    )
    toasts.clear()

    class Dropped:
        def __init__(self, path):
            self.path = path

        def get_path(self):
            return self.path

    check(
        "drop: a file that is not a package file is refused with a message",
        window._on_file_drop(None, Dropped("/tmp/photo.png"), 0, 0) is False and len(toasts) == 1,
    )
    window._action_started()
    toasts.clear()
    window._offer_file_install("/tmp/foo-1-1-x86_64.pkg.tar.zst")
    check(
        "install file: nothing starts while another action runs",
        toasts == ["Another action is still running."] and not window._file_check_busy,
    )
    window._action_stopped()

    real_aur_refresh = pk.refresh_aur_meta_now
    aur_calls = []
    pk.refresh_aur_meta_now = lambda force=False: aur_calls.append(force) or True
    pk.set_setting("source_aur", True)
    loads = []
    window._load_packages = lambda: loads.append(1)
    window._announce_refresh = False
    window._do_refresh_databases()
    check(
        "refresh: pacman -Sy runs in the panel and the follow-up is armed",
        len(ran) == 2
        and "pacman -Sy" in ran[1]
        and window._run_done is not None
        and window.action_running,
    )
    window._update_finished(0)
    pump(0.5)
    check(
        "refresh: the AUR list is fetched again (forced), then the packages are read again",
        aur_calls == [True]
        and loads == [1]
        and window._announce_refresh
        and not window.action_running
        and window._run_done is None,
    )
    window._announce_refresh = False
    window._do_refresh_databases()
    window._update_finished(1)
    pump(0.3)
    check(
        "refresh: a failed pacman -Sy reads nothing again and fetches no AUR list",
        loads == [1] and aur_calls == [True] and not window._announce_refresh,
    )
    pk.refresh_aur_meta_now = lambda force=False: aur_calls.append(force) and False
    toasts.clear()
    window._do_refresh_databases()
    window._update_finished(0)
    pump(0.5)
    check(
        "refresh: when the AUR list cannot be downloaded, it says so and still reads the packages",
        aur_calls == [True, True]
        and loads == [1, 1]
        and window._announce_refresh
        and toasts == ["Could not download the AUR list. Check your connection."],
    )
    window._announce_refresh = False
    pk.set_setting("source_aur", False)
    window._do_refresh_databases()
    window._update_finished(0)
    pump(0.3)
    check(
        "refresh: with the AUR turned off only the repositories are refreshed",
        aur_calls == [True, True] and loads == [1, 1, 1] and window._announce_refresh,
    )
    pk.set_setting("source_aur", True)
    pk.refresh_aur_meta_now = real_aur_refresh
    window._announce_refresh = False  # the refresh above left its message pending

    toasts.clear()
    window.all_packages = [P(name="u", version="1", new_version="2", description="", repo="pacman")]
    window._announce_refresh_result()  # nothing announced unless a refresh asked for it
    check("refresh: no message when no refresh was made", toasts == [])
    window._announce_refresh = True
    window._announce_refresh_result()
    check(
        "refresh: the message names the waiting updates, once",
        toasts == ["Databases refreshed \u2014 1 update waiting."] and not window._announce_refresh,
    )
    window.all_packages = []
    window._announce_refresh = True
    window._announce_refresh_result()
    check(
        "refresh: and says so when nothing is waiting",
        toasts[-1] == "Databases refreshed \u2014 nothing to update.",
    )
    # ---- a failed installation while updates are waiting is explained
    explained = []
    window._explain_pending_failure = lambda detail: explained.append(detail)
    pending = [True]
    window._local_db_has_pending = lambda: pending[0]
    new_pkg = P(
        name="foo", version="", new_version="1", description="", repo="pacman", installed=False
    )
    old_pkg = P(name="bar", version="1", new_version="2", description="", repo="pacman")
    window.all_packages = [old_pkg]
    toasts.clear()
    window._do_apply([new_pkg])
    check(
        "failure hint: installing a new pacman or AUR package arms it",
        window._failure_hint_possible,
    )
    window._do_apply([old_pkg])
    check(
        "failure hint: updating an installed package does not",
        not window._failure_hint_possible,
    )
    window._do_apply([new_pkg])
    window._update_finished(1)
    check(
        "failure hint: a failed new install with updates waiting is explained, not just toasted",
        len(explained) == 1 and toasts == [],
    )
    pending[0] = False
    window._do_apply([new_pkg])
    window._update_finished(1)
    check(
        "failure hint: without waiting updates the plain failure message stays",
        len(explained) == 1 and len(toasts) == 1 and toasts[0].startswith("Action failed"),
    )
    pending[0] = True
    toasts.clear()
    window._do_apply([old_pkg])
    window._update_finished(1)
    check(
        "failure hint: a failed update is not explained this way",
        len(explained) == 1 and len(toasts) == 1,
    )
    window._do_apply([new_pkg])
    window._update_finished(0)
    check("failure hint: nothing is explained when the install worked", len(explained) == 1)
    del window._explain_pending_failure, window._local_db_has_pending

    # ---- install a Flatpak file (.flatpakref, .flatpak): the runner is stubbed
    count = len(ran)
    window._install_flatpak_file("/tmp/x y/app.flatpakref", "ref", "user")
    check(
        "flatpak file: a .flatpakref is installed with --from for the chosen installation, no pkexec",
        len(ran) == count + 1
        and "flatpak install -y --user --from '/tmp/x y/app.flatpakref'" in ran[-1]
        and "pkexec" not in ran[-1]
        and window.action_running,
    )
    window._action_stopped()
    window._install_flatpak_file("/tmp/a.flatpak", "bundle", "system")
    check(
        "flatpak file: a bundle is installed with --bundle",
        "flatpak install -y --system --bundle /tmp/a.flatpak" in ran[-1],
    )
    window._action_stopped()
    count = len(ran)
    window._install_flatpak_file("/tmp/a.txt", "ref", "user")
    check(
        "flatpak file: a name that is not a Flatpak file starts nothing",
        len(ran) == count and toasts[-1] == "That file cannot be installed.",
    )
    tmp_dir = tempfile.mkdtemp(prefix="pakchan-pkg-")
    window._file_tmp_dir = tmp_dir
    window._on_flatpak_file_response("cancel", f"{tmp_dir}/a.flatpakref", "ref", "")
    check(
        "flatpak file: Cancel removes the private copy and starts nothing",
        len(ran) == count and not Path(tmp_dir).exists() and window._file_tmp_dir is None,
    )
    window._on_flatpak_file_response("system", "/tmp/a.flatpakref", "ref", "")
    check(
        "flatpak file: the answer in the dialog decides the installation",
        "--system --from" in ran[-1],
    )
    window._action_stopped()
    window._on_flatpak_file_response("install", "/tmp/a.flatpakref", "ref", "user")
    check(
        "flatpak file: a saved preference is used when the dialog does not ask",
        "--user --from" in ran[-1],
    )
    window._action_stopped()

    offered = []
    window._offer_flatpak_file = lambda path, kind: offered.append((path, kind))
    window._offer_file_install("/tmp/a.flatpakref")
    window._offer_file_install("/tmp/b.flatpak")
    check(
        "flatpak file: files are sent to the Flatpak route by their extension",
        offered == [("/tmp/a.flatpakref", "ref"), ("/tmp/b.flatpak", "bundle")],
    )
    check(
        "drop: a Flatpak file is accepted",
        window._on_file_drop(None, Dropped("/tmp/c.flatpak"), 0, 0) is True
        and offered[-1] == ("/tmp/c.flatpak", "bundle"),
    )
    del window._offer_flatpak_file
    real_exists = pk.cmd_exists
    pk.cmd_exists = lambda cmd: False
    toasts.clear()
    window._offer_flatpak_file("/tmp/a.flatpakref", "ref")
    pk.cmd_exists = real_exists
    check(
        "flatpak file: without Flatpak installed it says so and reads nothing",
        toasts == ["Flatpak is not installed."] and not window._file_check_busy,
    )

    # ---- provider choices in the install dialog (the dialog and the runner are stubbed)
    fake_sync = {
        "app": {"depends": "java-runtime-headless", "provides": "", "desc": "An app"},
        "jdk-a": {"depends": "", "provides": "java-runtime-headless=21", "desc": "The full JDK"},
        "jre-b": {
            "depends": "",
            "provides": "java-runtime-headless=21",
            "desc": "Only the runtime",
        },
    }
    window.pacman_sync_full = fake_sync
    window.all_packages = []
    prov_app = P(
        name="app", version="", new_version="1", description="", repo="pacman", installed=False
    )
    dry_run = [("app", "1"), ("jdk-a", "21")]
    choices = window._provider_choices_for([prov_app], dry_run)
    check(
        "provider dialog: the question and pacman's own choice come from the dry run",
        len(choices) == 1
        and choices[0]["dep"] == "java-runtime-headless"
        and choices[0]["default"] == "jdk-a"
        and choices[0]["providers"] == ["jdk-a", "jre-b"],
    )
    check(
        "provider dialog: without a dry run there is no question",
        window._provider_choices_for([prov_app], None) == []
        and window._provider_choices_for([prov_app], []) == [],
    )
    _widget, rows = window._provider_rows(choices)
    drop = rows[0][1]
    check(
        "provider dialog: one drop-down per question, on pacman's choice, with descriptions",
        len(rows) == 1
        and drop.get_selected() == 0
        and window._provider_label("jre-b") == "jre-b \u2014 Only the runtime"
        and window._provider_label("unknown") == "unknown",
    )
    check(
        "provider dialog: leaving the drop-downs alone adds nothing",
        window._chosen_providers(rows) == (),
    )
    drop.set_selected(1)
    check(
        "provider dialog: another provider picked is named",
        window._chosen_providers(rows) == ("jre-b",),
    )
    many = [
        {"dep": f"d{i}", "needed_by": "app", "providers": ["x", "y"], "default": "x"}
        for i in range(7)
    ]
    big, big_rows = window._provider_rows(many)
    texts = [w.get_label() for w in walk(big) if isinstance(w, Gtk.Label)]
    check(
        "provider dialog: only the first questions get a drop-down, the rest are counted",
        len(big_rows) == 5 and any("and 2 more" in t for t in texts),
    )

    reviewed = []
    window._review_then_apply = lambda s: reviewed.append(s)
    window._on_apply_dialog_response(None, "apply", [prov_app], rows)
    check(
        "provider dialog: Install remembers the provider picked and goes on",
        window._provider_extras == ("jre-b",) and reviewed == [[prov_app]],
    )
    window._on_apply_dialog_response(None, "cancel", [prov_app], rows)
    check("provider dialog: Cancel forgets it", window._provider_extras == ())
    window._on_apply_dialog_response(None, "apply", [prov_app])
    check(
        "provider dialog: a confirm without questions picks nothing",
        window._provider_extras == () and len(reviewed) == 2,
    )
    del window._review_then_apply

    window._provider_extras = ("jre-b",)
    window._do_apply([prov_app])
    check(
        "apply: the provider picked is installed first, as a dependency, then the package",
        "pacman -S --asdeps --noconfirm jre-b" in ran[-1]
        and ran[-1].index("--asdeps") < ran[-1].index("pacman -S --noconfirm app")
        and window._provider_extras == (),
    )
    window._action_stopped()
    window._do_apply([prov_app])
    check("apply: with nothing picked there is no extra command", "--asdeps" not in ran[-1])
    window._action_stopped()

    # ---- Quitting while packages are being changed
    window._save_window_state = lambda *a: False  # the test must not write the real settings

    class FakeSession:
        """What the application offers for "do not log out or suspend now"."""

        def __init__(self):
            self.calls = []

        def inhibit(self, win, flags, reason):
            self.calls.append(("inhibit", flags, reason))
            return 42

        def uninhibit(self, cookie):
            self.calls.append(("uninhibit", cookie))

    real_get_application = window.get_application
    session = FakeSession()
    window.get_application = lambda: session
    window._action_started()
    window._action_started()  # as in a refresh: the AUR step starts right after the pacman one
    no_logout_or_suspend = Gtk.ApplicationInhibitFlags.LOGOUT | Gtk.ApplicationInhibitFlags.SUSPEND
    check(
        "busy: the session is asked, once, not to log out or suspend",
        [c[0] for c in session.calls] == ["inhibit"]
        and session.calls[0][1] == no_logout_or_suspend
        and window.action_running,
    )
    window._action_stopped()
    window._action_stopped()
    check(
        "busy: ... and told once when the action is over",
        session.calls[1:] == [("uninhibit", 42)] and not window.action_running,
    )
    window.get_application = real_get_application

    asked_to_wait = []
    real_ask = window.ask_quit_while_busy
    window.ask_quit_while_busy = lambda: asked_to_wait.append(1)
    window.action_running = True
    check(
        "close: while an action runs the window stays open and the user is asked",
        window._on_close_request() is True and asked_to_wait == [1],
    )
    window.action_running = False
    check(
        "close: when nothing runs the window closes as usual",
        window._on_close_request() is False and asked_to_wait == [1],
    )
    window.action_running, window._quit_confirmed = True, True
    check(
        "close: after Quit Anyway it closes, even though the action still runs",
        window._on_close_request() is False,
    )
    window.action_running = window._quit_confirmed = False
    window.ask_quit_while_busy = real_ask

    class QuitApp:
        def quit_app(self, force=False):
            seen.append(force)

    seen = []
    window.get_application = lambda: QuitApp()
    window._quit()
    window._quit(force=True)
    check(
        "Ctrl+Q goes through the application's quit, which asks while busy", seen == [False, True]
    )
    window.get_application = real_get_application

    FakeDialog.last = None
    window.action_running = True
    window.ask_quit_while_busy()
    dialog = FakeDialog.last
    check(
        "quit dialog: waiting is the default, quitting is the marked (red) answer",
        dialog is not None
        and dialog.responses == ["wait", "quit"]
        and dialog.default == dialog.close == "wait"
        and dialog.appearance["quit"] == Adw.ResponseAppearance.DESTRUCTIVE,
    )
    FakeDialog.last = None
    window.ask_quit_while_busy()  # Ctrl+Q pressed again: no second dialog on top of the first
    check("quit dialog: asking again does not open another one", FakeDialog.last is None)
    quit_calls = []
    window._quit = lambda force=False: quit_calls.append(force)
    dialog.handler(dialog, "wait")
    check(
        "quit dialog: Keep Waiting changes nothing",
        quit_calls == [] and not window._quit_confirmed and not window._quit_dialog_open,
    )
    window.ask_quit_while_busy()
    dialog = FakeDialog.last
    dialog.handler(dialog, "quit")
    check(
        "quit dialog: Quit Anyway quits for real", quit_calls == [True] and window._quit_confirmed
    )
    del window._quit
    window._quit_confirmed = window.action_running = False

    class FakeWin:
        def __init__(self, busy):
            self.action_running, self.asked, self.saved = busy, 0, 0

        def ask_quit_while_busy(self):
            self.asked += 1

        def _save_window_state(self):
            self.saved += 1

    class FakeApp:
        tray = None
        quit_called = False

        def __init__(self, win):
            self.win = win

        def quit(self):
            self.quit_called = True

    busy_app = FakeApp(FakeWin(True))
    pk.PakchanApp.quit_app(busy_app)
    check(
        "app quit (Ctrl+Q, the tray): while an action runs it asks and does not quit",
        busy_app.win.asked == 1 and not busy_app.quit_called and busy_app.win.saved == 0,
    )
    pk.PakchanApp.quit_app(busy_app, True)
    check(
        "app quit: ... and it quits when the answer was Quit Anyway",
        busy_app.quit_called and busy_app.win.saved == 1,
    )
    idle_app = FakeApp(FakeWin(False))
    pk.PakchanApp.quit_app(idle_app)
    check(
        "app quit: with nothing running it quits at once",
        idle_app.quit_called and idle_app.win.asked == 0,
    )
    no_window = FakeApp(None)
    pk.PakchanApp.quit_app(no_window)
    check("app quit: with no window it quits at once", no_window.quit_called)

    # ---- The private copy of a package file does not stay behind when the install cannot start
    for label, start in (
        (
            "package file",
            lambda d: window._install_file(os.path.join(d, "foo-1-1-x86_64.pkg.tar.zst")),
        ),
        (
            "flatpak file",
            lambda d: window._install_flatpak_file(os.path.join(d, "a.flatpakref"), "ref", "user"),
        ),
    ):
        leftover = tempfile.mkdtemp(prefix="pakchan-pkg-")
        window._file_tmp_dir = leftover
        window._action_started()
        start(leftover)
        check(
            f"install {label}: while another action runs, its private copy is removed",
            not os.path.exists(leftover) and window._file_tmp_dir is None,
        )
        window._action_stopped()

    # ---- AUR installs run without a terminal and their output is read line by line. A byte that
    # is not valid UTF-8 in a build log used to end the reader with an error: the action was then
    # reported as failed (status -1) while the build was still running.
    finished = []
    window._update_finished = lambda status: finished.append(status)
    window._run_update_pty_fallback("printf 'caf\\351 ok\\n'; echo second line; exit 0")
    end = time.time() + 20
    while not finished and time.time() < end:
        pump(0.1)
    pump(0.2)
    buffer = window.update_textview.get_buffer()
    output = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
    check(
        "run without a terminal: a byte that is not UTF-8 neither fails the run nor loses lines",
        finished == [0] and "caf" in output and "second line" in output,
    )
    del window._update_finished

    # ---- The folders an action makes (the askpass script, the copy of a package file) are removed
    # when the action cannot start, not only when it ends: these paths used to leave them behind.
    def made_folders():
        return tempfile.mkdtemp(), tempfile.mkdtemp()

    real_popen = subprocess.Popen

    def no_popen(*args, **kwargs):
        raise OSError("cannot start")

    subprocess.Popen = no_popen
    window._askpass_dir, window._file_tmp_dir = folders = made_folders()
    window._action_started()
    window._run_update_pty_fallback("true")
    subprocess.Popen = real_popen
    check(
        "start failed (no terminal): both folders are removed and the action is over",
        not any(os.path.exists(d) for d in folders)
        and window._askpass_dir is None
        and not window.action_running,
    )
    window._askpass_dir, window._file_tmp_dir = folders = made_folders()
    window._action_started()
    window._on_vte_spawned(None, 0, "no terminal")
    check(
        "start failed (embedded terminal): both folders are removed and the action is over",
        not any(os.path.exists(d) for d in folders) and not window.action_running,
    )

    aur_pkg = P(
        name="somepkg", version="", new_version="1", description="", repo="aur", installed=False
    )
    real_build_commands = pk.build_commands
    pk.build_commands = lambda *args, **kwargs: []  # nothing to run
    before = set(Path(tempfile.gettempdir()).glob("pakchan-askpass-*"))
    window._do_apply([aur_pkg])
    pk.build_commands = real_build_commands
    check(
        "nothing to run: the askpass folder made for it is removed again",
        set(Path(tempfile.gettempdir()).glob("pakchan-askpass-*")) == before
        and window._askpass_dir is None
        and not window.action_running,
    )

    # ---- Opening a file with Pakchan ("pakchan file.flatpak", "Open With" in the file manager)
    offered = []
    window._offer_file_install = lambda path: offered.append(path)
    toasts.clear()
    pkg_file = "/tmp/foo-1-1-x86_64.pkg.tar.zst"
    window._packages_loaded = False
    window.open_file(pkg_file)
    check(
        "open file: before the package list has loaded it is kept, not offered yet",
        offered == [] and window._pending_file == pkg_file,
    )
    saved_state = (
        window.all_packages,
        window.pacman_sync_full,
        window._available_cache,
        window.search_extra_results,
    )
    window._on_loaded([], {}, True)  # the list has loaded (here: with nothing in it)
    (
        window.all_packages,
        window.pacman_sync_full,
        window._available_cache,
        window.search_extra_results,
    ) = saved_state
    window.sync_banner.set_revealed(False)
    check(
        "open file: ... and offered as soon as the list has loaded",
        offered == [pkg_file] and window._pending_file is None and window._packages_loaded,
    )
    offered.clear()
    window.open_file("/tmp/app.flatpak")
    check(
        "open file: once loaded it is offered at once (a Flatpak bundle too)",
        offered == ["/tmp/app.flatpak"] and window._pending_file is None,
    )
    offered.clear()
    toasts.clear()
    window.open_file("/tmp/notes.txt")
    check(
        "open file: another kind of file gives a message and nothing is offered",
        offered == []
        and window._pending_file is None
        and any("Only package files" in t for t in toasts),
    )
    toasts.clear()
    window.open_file(pkg_file, extra=2)
    check(
        "open file: with several files the first is offered and the rest are mentioned",
        offered == [pkg_file] and any("Only one file" in t for t in toasts),
    )
    del window._offer_file_install

    class FakeFile:
        def __init__(self, path):
            self.path = path

        def get_path(self):
            return self.path

    class OpenWin:
        def __init__(self):
            self.calls = []

        def present(self):
            self.calls.append("present")

        def open_file(self, path, extra=0):
            self.calls.append(("open", path, extra))

    class OpenApp:
        def __init__(self, win=None):
            self.win, self.activated = win, 0

        def on_activate(self, app):  # what the real one does: make the window
            self.activated += 1
            self.win = OpenWin()

    running = OpenApp(OpenWin())
    two_files = [FakeFile("/a.flatpak"), FakeFile("/b.flatpak"), FakeFile(None)]
    pk.PakchanApp._on_open(running, None, two_files, 3, "")
    check(
        "app open: a running app raises its window and opens the first file, the rest counted",
        running.activated == 0 and running.win.calls == ["present", ("open", "/a.flatpak", 1)],
    )
    fresh = OpenApp()
    pk.PakchanApp._on_open(fresh, None, [FakeFile("/a.flatpak")], 1, "")
    check(
        "app open: when not running yet, the window is made first",
        fresh.activated == 1 and fresh.win.calls == ["present", ("open", "/a.flatpak", 0)],
    )
    no_path = OpenApp(OpenWin())
    pk.PakchanApp._on_open(no_path, None, [FakeFile(None)], 1, "")
    check(
        "app open: a file with no local path only raises the window",
        no_path.win.calls == ["present"],
    )
    check(
        "app: it asks to be given files (HANDLES_OPEN), or the launcher's %F would do nothing",
        bool(pk.PakchanApp().get_flags() & Gio.ApplicationFlags.HANDLES_OPEN),
    )

    shown = []
    window._show_confirm = lambda sel, extra, needed=None, choices=None: shown.append(choices)
    window._preview_done([prov_app], (None, None), (dry_run, None))
    check(
        "provider dialog: the question reaches the confirm dialog",
        shown[-1] and shown[-1][0]["default"] == "jdk-a",
    )
    window._preview_done([prov_app], (None, None), ([("app", "1")], None))
    check(
        "provider dialog: when the dry run shows no provider taken, the dialog gets no questions",
        shown[-1] is None,
    )
    del window._show_confirm

    del window._start_runner, window._show_toast, window._load_packages

    # ---- the sidebar is grouped under headings
    entries = []
    child = window.split.get_sidebar().get_first_child()
    while child:
        if isinstance(child, Gtk.Label):
            entries.append(child.get_label())
        else:
            entries.append(window._btn_label(child).get_label())
        child = child.get_next_sibling()
    check(
        "sidebar: each heading is followed by its pages",
        entries
        == [
            "BROWSE",
            "All",
            "Installed",
            "Updates",
            "INSTALLED FROM",
            "Pacman",
            "AUR",
            "Flatpak",
            "Snap",
            "INSTALLED AS",
            "Explicit",
            "Orphans",
        ],
    )

    # ---- changelog panel: refresh button and request-limit hint
    def show(changelog):
        package = P(name="x", version="1", new_version="", description="", repo="aur")
        package.changelog = changelog
        window.selected_pkg = package
        window.current_tab = "changelog"
        window._render_detail()
        return package

    full = {
        "versions": [{"version": "1.0", "date": "", "changes": ["fixed things"]}],
        "source": "GitHub Releases — o/r",
    }
    link = {
        "versions": [
            {
                "version": "1",
                "date": "",
                "changes": ["See https://github.com/o/r/releases for details."],
            }
        ],
        "source": "Upstream repo link",
        "_link_only": True,
        "_link_url": "https://github.com/o/r/releases",
    }
    show(full)
    check(
        "changelog: one Refresh button, no cache icon",
        len(buttons("↻ Refresh")) == 1 and not icons(),
    )
    show(dict(full, _from_cache=True))
    check(
        "changelog from the cache: Refresh button and cache icon",
        len(buttons("↻ Refresh")) == 1 and len(icons()) == 1,
    )
    show(link)
    check("link-only view: Refresh button", len(buttons("↻ Refresh")) == 1)
    package = show(dict(link, _from_cache=True))
    check(
        "link-only view from the cache: Refresh button and cache icon",
        len(buttons("↻ Refresh")) == 1 and len(icons()) == 1,
    )
    pk.CL_DB["aur:x"] = {"v": 1}
    package.changelog = {
        "versions": [{"version": "1", "date": "", "changes": ["a b c"]}],
        "source": "s",
    }
    # The click starts a new lookup in the background. Hold it back until the check is done:
    # otherwise it can finish first and fill the cache and package.changelog again (and it
    # would go out to the real network).
    lookup_may_finish = threading.Event()

    def held_back_lookup(_pkg):
        lookup_may_finish.wait(10)
        return {"versions": [], "source": "test"}

    real_fetch_changelog, pk.fetch_changelog = pk.fetch_changelog, held_back_lookup
    buttons("↻ Refresh")[0].emit("clicked")
    check(
        "Refresh clears the cached changelog",
        package.changelog is None and "aur:x" not in pk.CL_DB,
    )
    lookup_may_finish.set()
    pump(0.5)  # let the held-back lookup finish before the real function is put back
    pk.fetch_changelog = real_fetch_changelog

    # ---- source link for every package type, report / submit buttons
    def show_pkg(package, changelog):
        package.changelog = changelog
        window.selected_pkg = package
        window.current_tab = "changelog"
        window._render_detail()

    gimp = P(name="org.gimp.GIMP", version="3", new_version="", description="", repo="flatpak")
    gimp.url = "https://www.gimp.org"
    show_pkg(
        gimp,
        {
            "versions": [
                {"version": "3.0", "date": "", "changes": ["Fixed a crash when saving files"]}
            ],
            "source": "Flathub AppStream metadata",
        },
    )
    check(
        "source line: a Flatpak package links to its Flathub page",
        any("flathub.org/apps/org.gimp.GIMP" in t for t in labels()),
    )

    def report_menus():
        return [
            w
            for w in walk(window.d_box)
            if isinstance(w, Gtk.MenuButton) and w.get_tooltip_text() == "Report a wrong changelog"
        ]

    check(
        "report button: a small Report button for a found changelog, no submit button",
        len(report_menus()) == 1 and not buttons("Submit changelog source"),
    )
    popup = {
        w.get_label(): w for w in walk(report_menus()[0].get_popover()) if isinstance(w, Gtk.Button)
    }
    check(
        "report button: offers the GitHub report and the public list of issues",
        sorted(popup) == ["Report on GitHub", "See reported problems"],
    )
    opened = []
    window._open_uri = opened.append
    popup["Report on GitHub"].emit("clicked")
    popup["See reported problems"].emit("clicked")
    check(
        "report button: opens the pre-filled issue, or the issues list (no login needed)",
        opened == [pk.report_changelog_url(gimp, gimp.changelog), pk.ISSUES_URL],
    )
    show_pkg(
        gimp,
        {
            "versions": [{"version": "3", "date": "", "changes": ["Changelog not found."]}],
            "source": "unavailable",
        },
    )
    check(
        "submit button: shown when no changelog was found, the report button is not",
        len(buttons("Submit changelog source")) == 1 and not report_menus(),
    )
    opened.clear()
    buttons("Submit changelog source")[0].emit("clicked")
    check(
        "submit button: opens the web form with the package filled in",
        opened == [pk.submit_source_url(gimp)],
    )
    del window._open_uri

    # ---- Files tab and list footer
    aur_installed = P(
        name="yay-bin", version="12", new_version="", description="", repo="aur", installed=True
    )
    window.selected_pkg = aur_installed
    window.current_tab = "files"
    window._render_detail()
    check(
        "Files tab: an installed AUR package reads its file list like a repo package",
        "Reading file list…" in labels() and "File list not available." not in labels(),
    )
    window._files_done(aur_installed, ["/usr/bin/yay", "/usr/share/yay/x"], 5)
    check(
        "Files tab: a long list says how many files are not shown",
        "/usr/bin/yay" in labels() and "… and 5 more files" in labels(),
    )
    window._files_done(aur_installed, ["/usr/bin/yay"], 1)
    check("Files tab: ... in the singular too", "… and 1 more file" in labels())
    window._files_done(aur_installed, ["/usr/bin/yay"], 0)
    check(
        "Files tab: a complete list says nothing about more",
        not any(text.startswith("… and") for text in labels()),
    )

    # ---- Info tab: only real http(s) addresses become links
    link_pkg = P(
        name="linky",
        version="1",
        new_version="",
        description="",
        repo="pacman",
        installed=True,
        url="https://example.org/linky",
    )
    window.selected_pkg, window.current_tab = link_pkg, "info"
    window._render_detail()
    check(
        "Info tab: an https address is shown as a link",
        any(isinstance(w, Gtk.LinkButton) for w in walk(window.d_box)),
    )
    link_pkg.url = "httpfoo://example.org/linky"  # starts with "http", is not http(s)
    window._render_detail()
    check(
        "Info tab: a value that merely starts with 'http' is not made a link",
        not any(isinstance(w, Gtk.LinkButton) for w in walk(window.d_box)),
    )
    window.current_tab = "changelog"
    check(
        "list footer: the count label is cut with … instead of widening the window",
        window.count_lbl.get_ellipsize() != 0,
    )
    window.footer.set_text("Ready")
    window.count_lbl.set_text("1 package")
    short_min = window.toast_overlay.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
    window.footer.set_text("long text " * 80)
    window.count_lbl.set_text("long text " * 80)
    long_min = window.toast_overlay.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
    check(
        "window: very long footer or count text does not raise the window's minimum width",
        long_min == short_min,
    )
    window.footer.set_text("Ready")
    window.count_lbl.set_text("")

    # ---- preferences, shortcuts, sources, cache, layout
    try:
        shortcut_texts = [
            w.get_label()
            for w in walk(window._shortcuts_group())
            if isinstance(w, Gtk.Label) and w.get_label()
        ]
        window._github_token_group()
        opened_ok = True
    except Exception as error:
        print("error:", error)
        opened_ok = False
    check(
        "the Shortcuts and GitHub tabs build without error, the shortcuts are listed",
        opened_ok and "Ctrl+F" in shortcut_texts and "Ctrl+R, F5" in shortcut_texts,
    )
    check(
        "layout: categories are in a split view, the toggle button is hidden at the normal width",
        isinstance(window.split, Adw.OverlaySplitView) and not window.sidebar_toggle.get_visible(),
    )
    window._on_source_toggled(types.SimpleNamespace(get_active=lambda: False), None, "source_snap")
    check(
        "sources: turning Snap off hides its sidebar entry and is saved",
        not window._filter_btns["snap"].get_visible() and pk.get_setting("source_snap") is False,
    )
    window._on_source_toggled(types.SimpleNamespace(get_active=lambda: True), None, "source_snap")
    check(
        "sources: turning it back on shows the entry again",
        window._filter_btns["snap"].get_visible(),
    )
    pk.CL_DB["aur:y"] = {"v": 1}
    held = P(name="y", version="1", new_version="", description="", repo="aur")
    held.changelog = {"versions": [], "source": "s"}
    window.all_packages = [held]
    window.current_tab = "pkgbuild"  # not the changelog tab, so no new lookup starts
    window._on_clear_cache(Gtk.Button())
    check(
        "clear cache: saved results and the loaded ones are forgotten",
        held.changelog is None and not pk.CL_DB,
    )

    in_11_minutes = {"host": "api.github.com", "until": time.time() + 11 * 60}
    shown = " | ".join(
        t for t in (show(dict(link, _rate_limited=in_11_minutes)) and labels()) if "limit" in t
    )
    check(
        "limit hint (link view): GitHub, minutes left, where the token goes",
        "GitHub's request limit is reached" in shown
        and "about 11 min" in shown
        and "Preferences → GitHub" in shown,
    )
    check(
        "limit hint: the link is still shown", any("github.com/o/r/releases" in t for t in labels())
    )
    show(dict(full, _rate_limited=in_11_minutes))
    check(
        "limit hint also appears on a full changelog",
        any("request limit is reached" in t for t in labels()),
    )
    show(dict(link, _rate_limited={"host": "api.github.com", "until": time.time() - 30}))
    check(
        "limit hint after the pause ended: press Refresh",
        any("reached earlier" in t and "Press Refresh" in t for t in labels()),
    )
    show(dict(link, _rate_limited={"host": "gitlab.com", "until": time.time() + 300}))
    shown = " ".join(t for t in labels() if "limit" in t)
    check(
        "limit hint for another host: names it, no GitHub advice",
        "gitlab.com's request limit" in shown and "GitHub token" not in shown,
    )
    show(link)
    check("no flag, no hint", not any("request limit" in t for t in labels()))

    # ---- About dialog
    captured = []

    class FakeAbout:
        def __getattr__(self, name):
            return lambda *args, **kw: (
                captured.append(args[0]) if name == "set_debug_info" else None
            )

    pk.Adw.AboutDialog = FakeAbout
    window._on_about(None, None)
    check(
        "About: GitHub API line says 'not used yet' at first",
        [ln for ln in captured[-1].splitlines() if ln.startswith("GitHub API")]
        == ["GitHub API: not used yet"],
    )
    pk._gh_token.update(resolved=True, token="x" * 30, source="the GITHUB_TOKEN variable")
    window._on_about(None, None)
    line = [ln for ln in captured[-1].splitlines() if ln.startswith("GitHub API")]
    check(
        "About: names the token source, never the token",
        line == ["GitHub API: authenticated (token from the GITHUB_TOKEN variable)"]
        and "x" * 30 not in captured[-1],
    )
    pk._github_token_changed()

    # ---- GitHub token tab
    GOOD = "ghp_" + "a" * 36
    toasts, resets, asked = [], [], []
    window._show_toast = lambda title, timeout=8, **kw: toasts.append(title)
    pk.reset_host_state = lambda: resets.append(1)

    def remove_buttons(g):
        return [w for w in walk(g) if isinstance(w, Gtk.Button) and w.get_label() == "Remove"]

    def token_texts(g):
        return " ".join(
            w.get_label() for w in walk(g) if isinstance(w, Gtk.Label) and w.get_label()
        )

    group = window._github_token_group()
    kids = walk(group)
    entry = next(w for w in kids if isinstance(w, Adw.PasswordEntryRow))
    link_button = next(w for w in kids if isinstance(w, Gtk.LinkButton))
    texts = token_texts(group)
    check("token tab, nothing saved: there is no Remove button", not remove_buttons(group))
    check(
        "token tab: password field with an apply button and a hint",
        entry.get_show_apply_button() and entry.get_title() == "Paste your token here",
    )
    check(
        "token tab: link to GitHub's token page",
        link_button.get_uri().startswith("https://github.com/settings/tokens/new"),
    )
    check(
        "token tab: steps and where the token is kept",
        "Generate token" in texts
        and "ghp_" in texts
        and str(pk.GH_TOKEN_FILE) in texts
        and "readable only by you" in texts,
    )
    intro = group.get_description()
    check(
        "token tab: the intro is short and says it is optional",
        "Usually not necessary" in intro
        and "60 requests per hour" in intro
        and "no permissions" in intro
        and len(intro) < 130,
    )

    def submit(text, answer=(None, None)):
        toasts.clear()
        resets.clear()
        asked.clear()
        entry.set_text(text)
        pk.check_github_token = lambda token: (asked.append(token), answer)[1]
        entry.emit("apply")
        pump(0.6)

    def saved():
        return pk.GH_TOKEN_FILE.read_text().strip() if pk.GH_TOKEN_FILE.exists() else None

    submit("")
    check(
        "token: empty field changes nothing and says so",
        saved() is None and "nothing was changed" in toasts[-1] and not asked,
    )
    submit("abc")
    check(
        "token: malformed -> not sent to GitHub, not saved, explained",
        saved() is None and not asked and "doesn't look like" in toasts[-1],
    )
    submit("ghp_ " + "x" * 40)
    check("token: a space inside is refused", saved() is None and not asked)
    submit(GOOD, (False, None))
    check(
        "token: rejected by GitHub -> not saved",
        asked == [GOOD] and saved() is None and "rejected" in toasts[-1] and not resets,
    )
    submit("  " + GOOD + "\n", (True, 5000))
    check(
        "token: accepted -> whitespace trimmed, saved, limit shown, pause cleared",
        asked == [GOOD] and saved() == GOOD and any("5000" in t for t in toasts) and resets,
    )
    check(
        "token: the saved file is private", oct(pk.GH_TOKEN_FILE.stat().st_mode & 0o777) == "0o600"
    )
    group = window._github_token_group()
    entry = next(w for w in walk(group) if isinstance(w, Adw.PasswordEntryRow))
    check(
        "token tab, token saved: a Remove button (destructive) is offered",
        len(remove_buttons(group)) == 1
        and remove_buttons(group)[0].has_css_class("destructive-action"),
    )
    check(
        "token tab: the saved token is never displayed",
        "replace it" in entry.get_title()
        and entry.get_text() == ""
        and GOOD not in token_texts(group),
    )
    NEW = "ghp_" + "n" * 36
    submit(NEW)
    check(
        "token: can't check (offline) -> saved anyway, says so",
        saved() == NEW and "could not be checked" in toasts[-1],
    )
    submit("ghp_" + "b" * 36, (False, None))
    check("token: a rejected replacement keeps the old token", saved() == NEW)
    toasts.clear()
    remove_buttons(group)[0].emit("clicked")
    check("token: Remove deletes the file", saved() is None and toasts == ["GitHub token removed."])

    def boom(token):
        raise OSError("disk full")

    pk.save_github_token = boom
    submit(GOOD, (True, 5000))
    check(
        "token: a save error is reported, not raised",
        "Could not save the token: disk full" in toasts[-1],
    )

    # ---- hiding the update panel with the terminal details open leaves no blank strip behind
    window.set_default_size(1100, 700)
    window.present()
    pump(1.0)
    panel_height = window.update_revealer.get_height
    window._show_apply_progress("Updating", 1)
    window._reveal_update_log()  # the user opens the terminal details
    pump(0.6)
    check("update panel: with the details open it takes room", panel_height() > 100)
    window.update_close_btn.emit("clicked")
    pump(1.0)
    check(
        "update panel: hidden with the details open, it gives all its room back",
        panel_height() == 0 and not window.update_log_box.get_visible(),
    )
    window._show_apply_progress("Updating", 1)
    pump(0.6)
    check("update panel: the next update starts with the details folded", 0 < panel_height() < 100)

    # ---- Flathub set up for all users and for the user: the window asks where to install
    ran, saved_settings = [], []
    window._start_runner = lambda runner, uses_aur: ran.append(runner)
    real_get_setting, real_set_setting = pk.get_setting, pk.set_setting
    pk.set_setting = lambda key, value: saved_settings.append((key, value))
    new_app = [
        P(
            name="org.example.App",
            version="",
            new_version="",
            description="",
            repo="flatpak",
            installed=False,
            remote="flathub",
        )
    ]

    def install_new_app(preference, known):
        pk.get_setting = lambda key: (
            preference if key == "flatpak_install_scope" else real_get_setting(key)
        )
        pk.flatpak_remote_scopes = lambda: known
        FakeDialog.last = None
        ran.clear()
        window._do_apply(new_app)
        return FakeDialog.last

    both = {"flathub": {"system", "user"}}
    asking = install_new_app("ask", both)
    check(
        "install scope: asks where to install, nothing runs yet",
        asking is not None
        and asking.heading == "Where should the app be installed?"
        and asking.responses == ["cancel", "user", "system"]
        and "flathub is set up both for all users (system)" in asking.body
        and ran == [],
    )
    remember = asking.extra
    check(
        "install scope: the dialog has a Remember my choice box",
        isinstance(remember, Gtk.CheckButton) and not remember.get_active(),
    )
    window._on_flatpak_scope_response(asking, "cancel", new_app, remember)
    check("install scope: Cancel installs nothing", ran == [] and saved_settings == [])
    window._on_flatpak_scope_response(asking, "user", new_app, remember)
    check(
        "install scope: the answer is named in the command and not remembered by default",
        len(ran) == 1
        and "flatpak install -y --user flathub org.example.App" in ran[0]
        and saved_settings == [],
    )
    ran.clear()
    remember.set_active(True)
    window._on_flatpak_scope_response(asking, "system", new_app, remember)
    check(
        "install scope: Remember my choice saves it as the preference",
        "flatpak install -y --system flathub org.example.App" in ran[0]
        and saved_settings == [("flatpak_install_scope", "system")],
    )
    check(
        "install scope: with a saved preference there is no question",
        install_new_app("user", both) is None
        and "flatpak install -y --user flathub org.example.App" in ran[0],
    )
    check(
        "install scope: a remote in one installation only is never asked about",
        install_new_app("ask", {"flathub": {"user"}}) is None
        and "flatpak install -y --user flathub org.example.App" in ran[0],
    )
    pk.get_setting, pk.set_setting = real_get_setting, real_set_setting
    app.quit()


def on_activate(app):
    try:
        run_checks(app)
    except Exception:
        traceback.print_exc()
        check("the GUI test ran to the end without an exception", False)
    finally:
        app.quit()


application = Adw.Application(application_id="sk.mayday.pakchan.tests")
application.connect("activate", on_activate)
application.run(None)
check.finish()
