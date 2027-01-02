"""The detail panel: info, changelog, files and PKGBUILD tabs."""

import logging
import re
import threading
import time
import urllib.parse
from pathlib import Path

from gi.repository import Adw, GLib, Gtk, Pango

from ..changelog.cache import cl_cache_forget
from ..changelog.display import change_text, source_text
from ..changelog.fetch import fetch_changelog
from ..changelog.links import (
    ISSUES_URL,
    SUBMIT_PAGE_URL,
    changelog_missing,
    report_changelog_url,
    resolve_source_url,
    submit_source_url,
)
from ..config import get_setting
from ..i18n import C_, _, ngettext
from ..model import Package
from ..net import is_http_url
from ..system.pkgbuild import fetch_aur_pkgbuild
from ..util import dbg, run

log = logging.getLogger("pakchan.pkgbuild")
bg_log = logging.getLogger("pakchan.detail")


def _on_activate_link(_label, uri: str) -> bool:
    return not is_http_url(uri)


def _bold(text: str) -> str:
    return f"<b>{GLib.markup_escape_text(text)}</b>"


class DetailMixin:
    """The detail panel: info, changelog, files and PKGBUILD tabs."""

    _PKGBUILD_TTL = 600  # seconds a downloaded PKGBUILD is reused

    _PKGBUILD_MAX_CHARS = 200_000  # longer scripts are cut for display

    _FILES_SHOWN = 80  # a label per path: more would make the tab slow (the rest is counted)

    def _build_detail_panel(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.set_size_request(320, -1)

        header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header_row.set_margin_start(12)
        header_row.set_margin_end(12)
        header_row.set_margin_top(10)

        self.d_icon = Gtk.Image()
        self.d_icon.set_pixel_size(48)
        self.d_icon.set_from_icon_name("package-x-generic-symbolic")
        header_row.append(self.d_icon)

        name_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        name_col.set_hexpand(True)

        self.d_name = Gtk.Label()
        self.d_name.set_markup(_bold(_("Select a package")))
        self.d_name.set_xalign(0)
        self.d_name.set_margin_bottom(2)
        self.d_name.set_ellipsize(Pango.EllipsizeMode.END)
        name_col.append(self.d_name)
        header_row.append(name_col)
        box.append(header_row)

        self.d_desc = Gtk.Label(label=_("Click a package to view details."))
        self.d_desc.set_xalign(0)
        self.d_desc.set_margin_start(12)
        self.d_desc.set_margin_end(12)
        self.d_desc.set_margin_bottom(8)
        self.d_desc.set_wrap(True)
        self.d_desc.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.d_desc.set_hexpand(True)
        box.append(self.d_desc)
        box.append(Gtk.Separator())

        self.tabs = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.tabs.set_homogeneous(True)
        self._tab_btns: dict[str, Gtk.ToggleButton] = {}
        for key, label in [
            ("changelog", _("Changelog")),
            ("info", _("Info")),
            ("files", _("Files")),
            ("pkgbuild", "PKGBUILD"),
        ]:
            btn = Gtk.ToggleButton(label=label)
            btn.add_css_class("flat")
            btn.connect("clicked", self._on_tab, key)
            self._tab_btns[key] = btn
            self.tabs.append(btn)
        self._tab_btns["changelog"].set_active(True)
        self._tab_btns["pkgbuild"].set_visible(False)  # shown for AUR packages only
        box.append(self.tabs)
        box.append(Gtk.Separator())

        sc = Gtk.ScrolledWindow()
        sc.set_vexpand(True)
        sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.d_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.d_box.set_margin_start(12)
        self.d_box.set_margin_end(12)
        self.d_box.set_margin_top(8)
        self.d_box.set_margin_bottom(8)
        sc.set_child(self.d_box)
        box.append(sc)
        return box

    def _on_tab(self, btn, key):
        self.current_tab = key
        for k, b in self._tab_btns.items():
            b.set_active(k == key)
        self._render_detail()

    def _clear(self):
        while child := self.d_box.get_first_child():
            self.d_box.remove(child)

    def _clear_detail(self):
        """Nothing selected: the panel goes back to how it looks at the start."""
        self.selected_pkg = None
        self.d_name.set_markup(_bold(_("Select a package")))
        self.d_desc.set_text(_("Click a package to view details."))
        self.d_icon.set_from_icon_name("package-x-generic-symbolic")
        self._clear()
        self._tab_btns["pkgbuild"].set_visible(False)
        if self.current_tab == "pkgbuild":
            self.current_tab = "changelog"
            for k, b in self._tab_btns.items():
                b.set_active(k == "changelog")

    def _render_detail(self):
        self._clear()
        pkg = self.selected_pkg
        if not pkg:
            return
        if self.current_tab == "info":
            self._render_info(pkg)
        elif self.current_tab == "changelog":
            self._render_changelog(pkg)
        elif self.current_tab == "files":
            self._render_files(pkg)
        elif self.current_tab == "pkgbuild":
            self._render_pkgbuild(pkg)

    _FOLD_AFTER = 10  # a list of package names longer than this starts folded

    def _info_key(self, label: str) -> Gtk.Label:
        lab = Gtk.Label(label=label)
        lab.add_css_class("dim-label")
        lab.set_size_request(112, -1)
        lab.set_xalign(0)
        lab.set_valign(Gtk.Align.START)
        # A very long name wraps instead of pushing every value to the right
        lab.set_wrap(True)
        lab.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        lab.set_max_width_chars(16)
        # All the names of one tab are as wide as the longest, so the values line up
        group = getattr(self, "_info_group", None)
        if group is not None:
            group.add_widget(lab)
        return lab

    def _info_names_row(self, label: str, names: list[str]):
        """A list of package names, shown in full. A long one starts folded behind an arrow:
        the count and the first names, and the whole list when it is opened."""
        if len(names) <= self._FOLD_AFTER:
            self._info_row(label, ", ".join(names) or _("none"))
            return
        count = ngettext("{n} package", "{n} packages", len(names)).format(n=len(names))
        everything = ", ".join(names)
        summary = Gtk.Label(label=f"{count}: {everything}")
        summary.set_xalign(0)
        summary.set_ellipsize(Pango.EllipsizeMode.END)
        full = Gtk.Label(label=everything)
        full.set_xalign(0)
        full.set_wrap(True)
        full.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        full.set_selectable(True)
        full.set_margin_top(4)
        expander = Gtk.Expander()
        expander.set_label_widget(summary)
        expander.set_child(full)
        expander.set_hexpand(True)
        expander.connect(
            "notify::expanded",
            lambda exp, _p: summary.set_label(
                count if exp.get_expanded() else f"{count}: {everything}"
            ),
        )
        hb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hb.append(self._info_key(label))
        hb.append(expander)
        self.d_box.append(hb)

    def _info_row(self, label: str, value: str, is_url: bool = False):
        hb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hb.append(self._info_key(label))
        if is_url and is_http_url(value):
            btn = Gtk.LinkButton(uri=value)
            btn.set_label(value)
            btn.add_css_class("pk-link")  # no padding of its own: it lines up with the other values
            btn.set_halign(Gtk.Align.START)
            inner = btn.get_child()
            if inner:
                inner.set_ellipsize(Pango.EllipsizeMode.END)  # only when the column is really narrow
            hb.append(btn)
        else:
            v = Gtk.Label(label=value or "—")
            v.set_xalign(0)
            v.set_wrap(True)
            v.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            v.set_hexpand(True)
            v.set_selectable(True)
            hb.append(v)
        self.d_box.append(hb)

    def _render_info(self, pkg: Package):
        self._info_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._info_row(_("Source"), pkg.repo.upper())
        # Show the raw technical identifier
        if pkg.display_name and pkg.display_name != pkg.name:
            label = _("Application ID") if pkg.repo == "flatpak" else _("Package name")
            self._info_row(label, pkg.name)
        if pkg.installed:
            self._info_row(C_("package info", "Installed"), pkg.version)
            if pkg.has_update:
                self._info_row(_("Update to"), pkg.update_label)
            if pkg.installed_size:
                self._info_row(_("On disk"), pkg.installed_size)
            if pkg.install_date:
                self._info_row(
                    _("Install date"),
                    time.strftime("%Y-%m-%d %H:%M", time.localtime(pkg.install_date)),
                )
        else:
            self._info_row(_("Available"), pkg.new_version)
        if pkg.is_pacman_family:
            self._info_row(
                _("Install reason"),
                _("Installed as a dependency") if pkg.is_dep else _("Explicitly installed"),
            )
        if pkg.license:
            self._info_row(_("License"), pkg.license)
        if pkg.url:
            self._info_row(_("URL"), pkg.url, is_url=True)
        if pkg.depends:
            self._info_row(_("Depends"), pkg.depends)
        if pkg.optdepends:
            self._info_row(_("Optional deps"), pkg.optdepends)
        if pkg.is_pacman_family:
            self._info_names_row(_("Required by"), pkg.required_by)
            if pkg.optional_for:
                self._info_names_row(_("Optional for"), pkg.optional_for)
        if pkg.provides:
            self._info_row(_("Provides"), pkg.provides)
        if pkg.conflicts:
            self._info_row(_("Conflicts with"), pkg.conflicts)
        if pkg.replaces:
            self._info_row(_("Replaces"), pkg.replaces)
        if pkg.is_orphan:
            note = Gtk.Label(
                label=_("ⓘ Nothing needs this package any more. It is listed under Orphans.")
            )
            note.add_css_class("dim-label")
            note.set_xalign(0)
            note.set_wrap(True)
            note.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            note.set_margin_top(6)
            self.d_box.append(note)
        if pkg.is_pacman_family:
            btn = Gtk.Button(
                label=_("Mark as explicitly installed") if pkg.is_dep else _("Mark as a dependency")
            )
            btn.set_halign(Gtk.Align.START)
            btn.set_margin_top(6)
            btn.set_tooltip_text(
                _("Keeps the package when unused dependencies are cleaned up")
                if pkg.is_dep
                else _("Lets it be listed as an orphan once nothing needs it")
            )
            btn.connect("clicked", lambda _: self._set_install_reason(pkg, not pkg.is_dep))
            self.d_box.append(btn)
        if not pkg.installed:
            btn = Gtk.Button(label=_("Install"))
            btn.add_css_class("suggested-action")
            btn.set_halign(Gtk.Align.START)
            btn.set_margin_top(10)
            btn.connect("clicked", lambda _: self._install_one(pkg))
            self.d_box.append(btn)

    def _append_rate_limit_hint(self, pkg: Package):
        """Show when limit, otherwise only a link shows."""
        info = (pkg.changelog or {}).get("_rate_limited")
        if not info:
            return
        host = info.get("host", "")
        github = host == "api.github.com"
        where = "GitHub" if github else host
        mins = round((info.get("until", 0) - time.time()) / 60)
        if mins >= 1:
            text = _(
                "⚠ {where}'s request limit is reached, so this lookup was cut short. "
                "It resets in about {mins} min."
            ).format(where=where, mins=mins)
        else:
            text = _(
                "⚠ {where}'s request limit was reached earlier, so this lookup was "
                "cut short. Press Refresh to try again."
            ).format(where=where)
        if github:
            text += " " + _("A free GitHub token (Preferences → GitHub) raises the limit.")
        lbl = Gtk.Label(label=text)
        lbl.add_css_class("stale-warn")
        lbl.set_xalign(0)
        lbl.set_wrap(True)
        lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        lbl.set_hexpand(True)
        lbl.set_margin_bottom(4)
        self.d_box.append(lbl)

    def _append_refresh_row(self, pkg: Package):
        ref_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        if (pkg.changelog or {}).get("_from_cache"):
            ref_row.append(self._make_cached_icon())
        ref_btn = Gtk.Button(label=_("↻ Refresh"))
        ref_btn.add_css_class("flat")
        ref_btn.set_halign(Gtk.Align.START)
        ref_btn.connect("clicked", lambda _: self._force_refresh_cl(pkg))
        ref_row.append(ref_btn)
        if changelog_missing(pkg.changelog or {}):
            sub_btn = Gtk.Button(label=_("Submit changelog source"))
            sub_btn.add_css_class("suggested-action")
            sub_btn.set_tooltip_text(_("Tell Pakchan where this package's changelog is"))
            sub_btn.connect("clicked", lambda _: self._open_uri(submit_source_url(pkg)))
            ref_row.append(sub_btn)
        else:
            ref_row.append(self._report_button(pkg))
        self.d_box.append(ref_row)

    def _render_changelog(self, pkg: Package):
        if pkg.changelog is None:
            sp = Gtk.Spinner()
            sp.start()
            sp.set_size_request(24, 24)
            sp.set_halign(Gtk.Align.CENTER)
            self.d_box.append(sp)
            lbl = Gtk.Label(label=_("Fetching changelog…"))
            lbl.add_css_class("dim-label")
            lbl.set_halign(Gtk.Align.CENTER)
            self.d_box.append(lbl)
            # One fetch per package
            if pkg.cl_key not in self._cl_inflight:
                self._cl_inflight.add(pkg.cl_key)
                threading.Thread(target=self._bg_cl, args=(pkg,), daemon=True).start()
            return

        if pkg.changelog.get("error") and not pkg.changelog.get("versions"):
            err = Gtk.Label(label=pkg.changelog["error"])
            err.add_css_class("error")
            err.set_wrap(True)
            self.d_box.append(err)
            rb = Gtk.Button(label=_("Retry"))
            rb.set_halign(Gtk.Align.CENTER)
            rb.connect("clicked", lambda _: self._force_refresh_cl(pkg))
            self.d_box.append(rb)
            self._append_debug_expander(pkg)
            return

        # If this package only has a release_pages mapping
        if pkg.changelog.get("_link_only"):
            url = pkg.changelog.get("_link_url", "")
            escaped_url = GLib.markup_escape_text(url)
            link_lbl = Gtk.Label()
            link_lbl.set_markup(
                _("See {link} for details.").format(link=f'<a href="{escaped_url}">{escaped_url}</a>')
            )
            link_lbl.connect("activate-link", _on_activate_link)
            link_lbl.set_xalign(0)
            link_lbl.set_wrap(True)
            link_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            link_lbl.set_hexpand(True)
            link_lbl.set_margin_bottom(4)
            self.d_box.append(link_lbl)

            self._append_rate_limit_hint(pkg)
            self._append_refresh_row(pkg)

            self._append_debug_expander(pkg)
            return

        # Source label: URL portion is a clickable link
        src_desc = pkg.changelog.get("source", "")
        src_url = resolve_source_url(pkg.changelog, pkg)
        src = Gtk.Label()
        src.set_xalign(0)
        src.set_wrap(True)
        src.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        src.set_hexpand(True)
        if src_url:
            desc_text = src_desc
            if src_url in desc_text:
                desc_text = desc_text.replace(src_url, "").rstrip(" —-")
            else:
                # Strip the repo path
                path_part = re.sub(r"^https?://[^/]+/?", "", src_url)
                if path_part and path_part in desc_text:
                    desc_text = desc_text.replace(path_part, "").rstrip(" —-")
            escaped_desc = GLib.markup_escape_text(
                _("Source: {description}").format(description=source_text(desc_text)).rstrip()
            )
            escaped_url = GLib.markup_escape_text(src_url)
            src.set_markup(f'{escaped_desc}  <a href="{escaped_url}">{escaped_url}</a>')
            src.connect("activate-link", _on_activate_link)
        else:
            src.set_text(_("Source: {description}").format(description=source_text(src_desc)))
        src.add_css_class("dim-label")
        src.set_margin_bottom(2)
        self.d_box.append(src)

        # adds a clickable link when automatic changelog detection found nothing
        manual_url = pkg.changelog.get("_manual_check_url")
        if manual_url and src_url and manual_url.rstrip("/") == src_url.rstrip("/"):
            manual_url = None  # the Source line already shows this link
        if manual_url:
            escaped_url = GLib.markup_escape_text(manual_url)
            manual_lbl = Gtk.Label()
            manual_lbl.set_markup(
                _("Please check manually at: {link}").format(
                    link=f'<a href="{escaped_url}">{escaped_url}</a>'
                )
            )
            manual_lbl.connect("activate-link", _on_activate_link)
            manual_lbl.set_xalign(0)
            manual_lbl.set_wrap(True)
            manual_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            manual_lbl.set_hexpand(True)
            manual_lbl.add_css_class("dim-label")
            manual_lbl.set_margin_bottom(2)
            self.d_box.append(manual_lbl)

        # Stale warning
        if pkg.changelog.get("_stale"):
            days = get_setting("cache_days")
            stale_lbl = Gtk.Label(
                label=ngettext(
                    "⚠ Cached data may be outdated (>{days} day)",
                    "⚠ Cached data may be outdated (>{days} days)",
                    days,
                ).format(days=days)
            )
            stale_lbl.add_css_class("stale-warn")
            stale_lbl.set_xalign(0)
            self.d_box.append(stale_lbl)

        # Newest version found didn't match the installed/pending version
        if pkg.changelog.get("_version_mismatch"):
            mismatch_lbl = Gtk.Label(
                label=_("⚠ This may not be the changelog for the current version")
            )
            mismatch_lbl.add_css_class("stale-warn")
            mismatch_lbl.set_xalign(0)
            self.d_box.append(mismatch_lbl)

        # Newest entry is new enough, but unconfirmed
        elif pkg.changelog.get("_version_unconfirmed"):
            unconfirmed_lbl = Gtk.Label(
                label=_(
                    "ℹ Exact update version not listed below — "
                    "check the source link above for details"
                )
            )
            unconfirmed_lbl.add_css_class("dim-label")
            unconfirmed_lbl.set_xalign(0)
            unconfirmed_lbl.set_wrap(True)
            unconfirmed_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            unconfirmed_lbl.set_hexpand(True)
            self.d_box.append(unconfirmed_lbl)

        self._append_rate_limit_hint(pkg)
        self._append_refresh_row(pkg)
        self.d_box.append(Gtk.Separator())

        shown = [v for v in pkg.changelog.get("versions", []) if isinstance(v, dict)]
        if get_setting("max_versions"):
            shown = shown[: get_setting("max_versions")]
        for v in shown:
            vb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            vl = Gtk.Label()
            vl.set_markup(f"<b>{GLib.markup_escape_text(str(v.get('version', '?')))}</b>")
            vl.set_xalign(0)
            vb.append(vl)
            if v.get("date"):
                dl = Gtk.Label(label=str(v["date"]))
                dl.add_css_class("dim-label")
                vb.append(dl)
            self.d_box.append(vb)
            lines = v.get("changes", [])
            if get_setting("max_lines"):
                lines = lines[: get_setting("max_lines")]
            for change in lines:
                if not isinstance(change, str):
                    continue
                rb2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                bul = Gtk.Label(label="•")
                bul.add_css_class("dim-label")
                bul.set_valign(Gtk.Align.START)
                rb2.append(bul)
                cl = Gtk.Label(label=change_text(change))
                cl.set_xalign(0)
                cl.set_wrap(True)
                cl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                cl.set_hexpand(True)
                cl.set_selectable(True)
                rb2.append(cl)
                self.d_box.append(rb2)
            self.d_box.append(Gtk.Separator())

        self._append_debug_expander(pkg)

    def _append_debug_expander(self, pkg: Package):
        """Show exactly which resolution steps were tried for this package."""
        trace = pkg.changelog.get("_debug") if pkg.changelog else None
        if not trace:
            return
        expander = Gtk.Expander(label=_("Debug: resolution steps"))
        expander.set_margin_top(6)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_start(8)
        box.set_margin_top(4)
        for line in trace:
            lbl = Gtk.Label(label=line)
            lbl.add_css_class("mono")
            lbl.add_css_class("dim-label")
            lbl.set_xalign(0)
            lbl.set_wrap(True)
            lbl.set_selectable(True)
            box.append(lbl)
        copy_btn = Gtk.Button(label=_("Copy trace"))
        copy_btn.add_css_class("flat")
        copy_btn.set_halign(Gtk.Align.START)
        copy_btn.set_margin_top(4)
        copy_btn.connect("clicked", lambda _: self._copy_debug_trace(trace))
        box.append(copy_btn)
        expander.set_child(box)
        self.d_box.append(expander)

    def _copy_debug_trace(self, trace: list[str]):
        clipboard = self.get_clipboard()
        clipboard.set(str("\n".join(trace)))
        self.footer.set_text(_("Debug trace copied to clipboard."))

    def _force_refresh_cl(self, pkg: Package):
        cl_cache_forget(pkg.cl_key)
        pkg.changelog = None
        if self._is_selected(pkg):
            self._render_detail()

    def _render_files(self, pkg: Package):
        """Walk the real Flatpak deploy directory; run pacman -Ql (repo and AUR packages) off the main thread."""
        if not pkg.installed:
            note = Gtk.Label(label=_("Not installed — nothing to list yet."))
            note.add_css_class("dim-label")
            note.set_halign(Gtk.Align.CENTER)
            note.set_margin_top(20)
            self.d_box.append(note)
            return

        if pkg.repo in ("pacman", "aur"):
            sp = Gtk.Spinner()
            sp.start()
            sp.set_size_request(24, 24)
            sp.set_halign(Gtk.Align.CENTER)
            self.d_box.append(sp)
            lbl = Gtk.Label(label=_("Reading file list…"))
            lbl.add_css_class("dim-label")
            lbl.set_halign(Gtk.Align.CENTER)
            self.d_box.append(lbl)
            threading.Thread(target=self._bg_files, args=(pkg,), daemon=True).start()
            return

        if pkg.repo == "flatpak":
            found_files = False
            for base in [Path("/var/lib/flatpak/app"), Path.home() / ".local/share/flatpak/app"]:
                app_dir = base / pkg.name
                if not app_dir.exists():
                    continue
                try:
                    for branch_dir in sorted(app_dir.iterdir()):
                        for arch_dir in sorted(branch_dir.iterdir()):
                            active = arch_dir / "active"
                            if active.exists():
                                for item in sorted(active.iterdir())[:40]:
                                    lbl = Gtk.Label(label=str(item))
                                    lbl.add_css_class("mono")
                                    lbl.set_xalign(0)
                                    self.d_box.append(lbl)
                                found_files = True
                                break
                        if found_files:
                            break
                except OSError as e:
                    dbg(f"[files] could not list the files: {e}")
                if found_files:
                    break
            if not found_files:
                note = Gtk.Label(label=f"/var/lib/flatpak/app/{pkg.name}/")
                note.add_css_class("mono")
                note.set_xalign(0)
                self.d_box.append(note)
            return

        if pkg.repo == "snap":
            lab = Gtk.Label(label=f"/snap/{pkg.name}/current/")
            lab.add_css_class("mono")
            lab.set_xalign(0)
            self.d_box.append(lab)
            return

        note = Gtk.Label(label=_("File list not available."))
        note.add_css_class("dim-label")
        note.set_wrap(True)
        self.d_box.append(note)

    def _sync_pkgbuild_tab(self, pkg: Package):
        """Show the PKGBUILD tab for AUR packages only"""
        is_aur = pkg.repo == "aur"
        self._tab_btns["pkgbuild"].set_visible(is_aur)
        if not is_aur and self.current_tab == "pkgbuild":
            self.current_tab = "changelog"
            for k, b in self._tab_btns.items():
                b.set_active(k == "changelog")

    def _render_pkgbuild(self, pkg: Package):
        if pkg.repo != "aur":
            return
        hit = self._pkgbuild_cache.get(pkg.name)
        if hit is not None and time.monotonic() - hit[0] > self._PKGBUILD_TTL:
            hit = None
        if hit is None:
            sp = Gtk.Spinner()
            sp.start()
            sp.set_size_request(24, 24)
            sp.set_halign(Gtk.Align.CENTER)
            self.d_box.append(sp)
            lbl = Gtk.Label(label=_("Downloading PKGBUILD…"))
            lbl.add_css_class("dim-label")
            lbl.set_halign(Gtk.Align.CENTER)
            self.d_box.append(lbl)
            if pkg.name not in self._pkgbuild_inflight:
                self._pkgbuild_inflight.add(pkg.name)
                threading.Thread(target=self._bg_pkgbuild, args=(pkg,), daemon=True).start()
            return

        text = hit[1]
        if text is None:
            detail = hit[2] if len(hit) > 2 else ""
            err = Gtk.Label(
                label=_("Could not get the PKGBUILD from the AUR.") + (f"\n{detail}" if detail else "")
            )
            err.add_css_class("error")
            err.set_wrap(True)
            err.set_xalign(0)
            err.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            err.set_selectable(True)
            self.d_box.append(err)
            rb = Gtk.Button(label=_("Retry"))
            rb.set_halign(Gtk.Align.START)
            rb.connect(
                "clicked",
                lambda _: (self._pkgbuild_cache.pop(pkg.name, None), self._render_detail()),
            )
            self.d_box.append(rb)
            return

        quoted = urllib.parse.quote(pkg.name)
        tree_url = GLib.markup_escape_text(
            f"https://aur.archlinux.org/cgit/aur.git/tree/?h={quoted}"
        )
        link = '<a href="{}">{}</a>'.format(
            tree_url, GLib.markup_escape_text(_("View all files of this package"))
        )
        note = Gtk.Label()
        note.set_markup(
            _(
                "AUR packages are not vetted. Read this script before installing: it runs on "
                "your machine during the build, and any install scripts run as root. {link}"
            ).format(link=link)
        )
        note.connect("activate-link", _on_activate_link)
        note.set_xalign(0)
        note.set_wrap(True)
        note.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        note.set_hexpand(True)
        note.add_css_class("dim-label")
        note.set_margin_bottom(6)
        self.d_box.append(note)

        shown = text
        if len(shown) > self._PKGBUILD_MAX_CHARS:
            shown = (
                shown[: self._PKGBUILD_MAX_CHARS]
                + "\n\n"
                + _("[… cut: the file is longer than shown here]")
            )
        tv = Gtk.TextView()
        tv.set_editable(False)
        tv.set_cursor_visible(False)
        tv.set_wrap_mode(Gtk.WrapMode.CHAR)
        tv.add_css_class("mono")
        tv.get_buffer().set_text(shown)
        self.d_box.append(tv)

    def _bg_pkgbuild(self, pkg: Package):
        try:
            text, err = fetch_aur_pkgbuild(pkg.name)
        except Exception as e:  # thread boundary: the tab must stop saying "loading"
            log.exception("%s: PKGBUILD fetch crashed", pkg.name)
            text, err = None, f"unexpected error: {e}"
        if text is None:
            log.warning("%s: %s", pkg.name, err)
        GLib.idle_add(self._pkgbuild_done, pkg, text, err)

    def _pkgbuild_done(self, pkg: Package, text, err: str = ""):
        self._pkgbuild_inflight.discard(pkg.name)
        self._pkgbuild_cache[pkg.name] = (time.monotonic(), text, err)
        if self._is_selected(pkg) and self.current_tab == "pkgbuild":
            self._render_detail()
        return False

    def _bg_files(self, pkg: Package):
        lines = []
        more = 0
        try:
            out, _err, rc = run(["pacman", "-Ql", pkg.name])
            if rc == 0:
                all_lines = out.splitlines()
                more = max(0, len(all_lines) - self._FILES_SHOWN)
                for line in all_lines[: self._FILES_SHOWN]:
                    parts = line.split(None, 1)
                    lines.append(parts[1] if len(parts) > 1 else line)
        except Exception:  # noqa: BLE001 - thread boundary: the tab must stop saying "Reading…"
            bg_log.exception("listing the files of %s crashed", pkg.name)
            lines = []
        GLib.idle_add(self._files_done, pkg, lines, more)

    def _files_done(self, pkg: Package, lines: list, more: int = 0):
        if self._is_selected(pkg) and self.current_tab == "files":
            self._clear()
            if lines:
                for path in lines:
                    lab = Gtk.Label(label=path)
                    lab.add_css_class("mono")
                    lab.set_xalign(0)
                    lab.set_selectable(True)
                    self.d_box.append(lab)
                if more:
                    rest = Gtk.Label(
                        label=ngettext("… and {n} more file", "… and {n} more files", more).format(
                            n=more
                        )
                    )
                    rest.add_css_class("dim-label")
                    rest.set_xalign(0)
                    self.d_box.append(rest)
            else:
                note = Gtk.Label(label=_("File list not available."))
                note.add_css_class("dim-label")
                note.set_wrap(True)
                self.d_box.append(note)
        return False

    def _bg_cl(self, pkg: Package):
        try:
            pkg.changelog = fetch_changelog(pkg)
        except Exception as e:  # noqa: BLE001 - thread boundary: fetch_changelog has its own, this is the last resort
            bg_log.exception("changelog of %s crashed", pkg.name)
            pkg.changelog = {"versions": [], "error": str(e), "source": "error"}
        GLib.idle_add(self._cl_done, pkg)

    def _cl_done(self, pkg: Package):
        self._cl_inflight.discard(pkg.cl_key)
        sel = self.selected_pkg
        if (
            sel is not None
            and sel is not pkg
            and sel.cl_key == pkg.cl_key
            and sel.changelog is None
        ):
            sel.changelog = pkg.changelog
        if self._is_selected(pkg) and self.current_tab == "changelog":
            self._render_detail()
        return False

    def _report_button(self, pkg) -> Gtk.MenuButton:
        """Report button"""
        btn = Gtk.MenuButton()
        btn.set_child(Adw.ButtonContent(icon_name="dialog-warning-symbolic", label=_("Report")))
        btn.add_css_class("flat")
        btn.set_tooltip_text(_("Report a wrong changelog"))
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)
        note = Gtk.Label(label=_("Sending a report needs a GitHub account."))
        note.add_css_class("dim-label")
        box.append(note)
        send = Gtk.Button(label=_("Report on GitHub"))
        send.add_css_class("flat")
        send.connect(
            "clicked",
            lambda _b: (pop.popdown(), self._open_uri(report_changelog_url(pkg, pkg.changelog))),
        )
        box.append(send)
        see = Gtk.Button(label=_("See reported problems"))
        see.add_css_class("flat")
        see.set_tooltip_text(_("Opens the list of issues; no login needed to read it"))
        see.connect("clicked", lambda _b: (pop.popdown(), self._open_uri(ISSUES_URL)))
        box.append(see)
        pop.set_child(box)
        btn.set_popover(pop)
        return btn

    def _on_submit_source(self, action, param):
        """Open the pakchan web submission page."""
        self._open_uri(SUBMIT_PAGE_URL)
