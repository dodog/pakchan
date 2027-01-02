"""Installing, updating and removing: confirmation, review, terminal."""

import logging
import re
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gi
from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from ..config import get_setting, set_setting
from ..i18n import _, ngettext
from ..model import Package
from ..system.apply_plan import (
    askpass_env_prefix,
    build_commands,
    build_runner,
    group_selection,
    progress_verb,
    provider_command,
    reason_command,
    unsafe_packages,
)
from ..system.askpass import make_askpass_script
from ..system.conflicts import classify_batch_conflicts
from ..system.flatpak_remotes import flatpak_remote_scopes, resolve_install_scopes
from ..system.pkgbuild import (
    aur_pkgbuild_review,
    local_build_date,
    review_lines,
    security_lines,
)
from ..system.pkgscan import RED, worst_tier
from ..system.providers import provider_choices, provider_index, satisfied_names
from ..system.updates import (
    needed_lines,
    pacman_install_preview,
    pacman_removal_preview,
    pacman_selection,
)
from ..util import aur_helper, bullet_list
from .common import classify_selection

log = logging.getLogger("pakchan")
preview_log = logging.getLogger("pakchan.remove-preview")


def _run_preview(preview, names: list, what: str) -> tuple:
    """Run a pacman dry run on a worker thread; (None, None) if nothing to ask or it crashed."""
    if not names:
        return (None, None)
    try:
        return preview(names)
    except Exception:  # noqa: BLE001 - thread boundary: the dialog must get a result
        preview_log.exception("%s preview crashed", what)
        return (None, None)


# Vte gives us a real embedded terminal
try:
    gi.require_version("Vte", "3.91")
    from gi.repository import Vte
except (ImportError, ValueError):
    Vte = None


_HAVE_VTE = Vte is not None


def _name_list(names: list, shown: int) -> str:
    """The first `shown` names, and how many more there are."""
    head = ", ".join(names[:shown])
    rest = len(names) - shown
    return _("{names}, and {n} more").format(names=head, n=rest) if rest > 0 else head


def _progress_text(verb: str, count: int) -> str:
    """The progress line of an action. `verb` is the English id that progress_verb and the
    callers of _run_single pass."""
    texts = {
        "Removing": ngettext("Removing {n} package(s)…", "Removing {n} package(s)…", count),
        "Updating": ngettext("Updating {n} package(s)…", "Updating {n} package(s)…", count),
        "Installing": ngettext(
            "Installing {n} package(s)…", "Installing {n} package(s)…", count
        ),
        "Marking": ngettext("Marking {n} package(s)…", "Marking {n} package(s)…", count),
    }
    return texts.get(verb, f"{verb} {count} package(s)…").format(n=count)


# Strip ANSI codes from raw pty output for the no-Vte fallback view
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)


class ApplyMixin:
    """Installing, updating and removing: confirmation, review, terminal."""

    # (package, as_dep) while an install-reason change is running, else None
    _reason_change: tuple | None = None

    _run_done = None

    _file_tmp_dir: str | None = None

    _failure_hint_possible = False
    # A package action (install, update, remove, refresh) is in progress: quitting now would cut
    # it short. Set only by _action_started and _action_stopped.
    action_running = False
    _inhibit_cookie = 0  # the session's "do not log out or suspend" request, while one runs
    _quit_dialog_open = False
    _quit_confirmed = False  # "Quit Anyway" was chosen: closing the window now really closes it
    # The providers the user picked in the confirm dialog (not pacman's own choice): installed
    # first, as dependencies. Cleared when an action starts or the dialog is cancelled.
    _provider_extras: tuple = ()
    # (the sync data it was built from, provider_index of it): rebuilt when the data is replaced
    _provider_index: tuple | None = None
    _MAX_PROVIDER_ROWS = 5

    def _set_install_reason(self, pkg: Package, as_dep: bool):
        """Mark an installed pacman/AUR package as a dependency or as explicitly installed."""
        if self._busy_toast():
            return
        cmd = reason_command(pkg.name, as_dep)
        if cmd is None:
            self._show_toast(
                _("Skipped a package with an unsafe name: {name}").format(name=repr(pkg.name[:60]))
            )
            return
        self._run_single(cmd, "Marking", 1, reason_change=(pkg, as_dep))

    def _failure_message(self, detail: str, status: int) -> str:
        """What the toast says when a command failed."""
        if detail:
            return _("Action failed: {detail}").format(detail=detail)
        return _("Action failed (exit code {status})").format(status=status)

    def _finish_reason_change(self, pkg: Package, as_dep: bool, status: int):
        if status != 0:
            detail = self._last_error_snippet()
            self.update_status_lbl.set_text(_("The change was not made."))
            self._show_toast(
                self._failure_message(detail, status),
                timeout=0,
                button_label=_("View log"),
                button_cb=self._reveal_update_log,
            )
            return
        pkg.is_dep = as_dep
        # Whatever it was queued for (an uninstall from Select all, say) no longer applies
        pkg.checked = False
        pkg.marked_remove = False
        if as_dep:
            msg = _("{name} is now marked as a dependency.").format(name=pkg.name)
        else:
            msg = _("{name} is now marked as explicitly installed.").format(name=pkg.name)
        self.footer.set_text(msg)
        self._hide_update_panel()
        self._populate_list()  # the filters (Explicit, Orphans) and the dep tag follow
        if self._is_selected(pkg):
            if any(p is pkg for p in self.filtered):
                self._render_detail()
            else:  # it left this list (Orphans -> Explicit): nothing stays selected
                self._clear_detail()

    def _classify_batch_conflicts(self, sel: list):
        """(resolved, unresolved) conflicts of the packages about to be installed."""
        return classify_batch_conflicts(sel, self.all_packages, self.pacman_sync_full)

    def _build_update_panel(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.add_css_class("update-panel")

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.set_margin_start(10)
        header.set_margin_end(10)
        header.set_margin_top(6)
        header.set_margin_bottom(6)
        self.update_spinner = Gtk.Spinner()
        header.append(self.update_spinner)
        self.update_status_lbl = Gtk.Label(label=_("Updating…"))
        self.update_status_lbl.set_xalign(0)
        self.update_status_lbl.set_hexpand(True)
        self.update_status_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        header.append(self.update_status_lbl)
        # Collapsed by default
        self.update_expand_btn = Gtk.Button(icon_name="pan-down-symbolic")
        self.update_expand_btn.add_css_class("flat")
        self.update_expand_btn.set_tooltip_text(_("Show details"))
        self.update_expand_btn.connect("clicked", self._on_toggle_update_log)
        header.append(self.update_expand_btn)
        self.update_close_btn = Gtk.Button(icon_name="window-close-symbolic")
        self.update_close_btn.add_css_class("flat")
        self.update_close_btn.set_tooltip_text(_("Hide panel"))
        self.update_close_btn.connect("clicked", self._hide_update_panel)
        header.append(self.update_close_btn)
        box.append(header)

        # Plain show/hide
        self.update_log_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.update_log_box.set_visible(False)
        self.update_log_box.append(Gtk.Separator())

        # Terminal or plain-text fallback
        if _HAVE_VTE:
            self.vte_term = Vte.Terminal()
            self.vte_term.set_size_request(-1, 220)
            self.vte_term.set_hexpand(True)
            self.vte_term.connect("child-exited", self._on_update_child_exited)
            self.vte_sc = Gtk.ScrolledWindow()
            self.vte_sc.set_child(self.vte_term)
            self.update_log_box.append(self.vte_sc)
        else:
            self.vte_sc = None

        # Plain scrolling log used whenever there's no pty involved
        self.update_textview = Gtk.TextView()
        self.update_textview.set_editable(False)
        self.update_textview.set_cursor_visible(False)
        self.update_textview.set_wrap_mode(Gtk.WrapMode.CHAR)
        self.update_textview.add_css_class("update-log")
        self.textview_sc = Gtk.ScrolledWindow()
        self.textview_sc.set_child(self.update_textview)
        self.textview_sc.set_size_request(-1, 220)
        self.textview_sc.set_visible(not _HAVE_VTE)
        self.update_log_box.append(self.textview_sc)

        box.append(self.update_log_box)
        return box

    def _hide_update_panel(self, *_a):
        """Hide the panel. The details are folded first: hiding the panel while the terminal is
        showing leaves a blank strip behind (the revealer keeps its old height)."""
        self.update_log_box.set_visible(False)
        self.update_expand_btn.set_icon_name("pan-down-symbolic")
        self.update_expand_btn.set_tooltip_text(_("Show details"))
        self.update_revealer.set_reveal_child(False)

    def _on_toggle_update_log(self, btn):
        expanded = self.update_log_box.get_visible()
        self.update_log_box.set_visible(not expanded)
        btn.set_icon_name("pan-up-symbolic" if not expanded else "pan-down-symbolic")
        btn.set_tooltip_text(_("Hide details") if not expanded else _("Show details"))

    def _apply_updates(self, btn):
        sel = [p for p in self._selectable_pool() if p.checked]
        if not sel:
            return
        self._confirm_and_apply(sel)

    def _confirm_and_apply(self, sel: list):
        # AUR installs and updates need an AUR helper (yay/paru) to actually run; removals do not
        aur_needs_helper = [p for p in sel if p.repo == "aur" and not p.marked_remove]
        if aur_needs_helper and not aur_helper():
            names = _name_list([p.name for p in aur_needs_helper], 3)
            dlg = Adw.AlertDialog(
                heading=_("AUR helper required"),
                body=_(
                    "Installing or updating {names} from the AUR needs a helper like "
                    "yay or paru, which isn't installed. Install one first, "
                    "then try again."
                ).format(names=names),
            )
            dlg.add_response("ok", _("OK"))
            dlg.present(self)
            return

        # Conflict check (see _classify_batch_conflicts)
        _resolved, unresolved = self._classify_batch_conflicts(sel)
        if unresolved:
            lines = "\n".join(
                _("• {package} conflicts with {other}").format(package=p.name, other=c)
                for p, c in unresolved[:5]
            )
            if len(unresolved) > 5:
                lines += "\n" + _("…and {n} more").format(n=len(unresolved) - 5)
            dlg = Adw.AlertDialog(
                heading=_("Conflicting packages selected"),
                body=_(
                    "{lines}\n\nInstalling these while the conflicting "
                    "package stays installed can leave pacman/the AUR "
                    "helper stuck trying to resolve it. Either uncheck "
                    "the install, or also check the conflicting package "
                    "so it's removed as part of the same batch."
                ).format(lines=lines),
            )
            dlg.add_response("ok", _("OK"))
            dlg.present(self)
            return

        pacman_rm = [p.name for p in sel if p.marked_remove and p.repo in ("pacman", "aur")]
        pacman_inst = self._pacman_preview_names(sel)
        if not pacman_rm and not pacman_inst:
            self._show_confirm(sel, None)
            return
        if self._preview_busy:
            return
        self._preview_busy = True
        self.apply_btn.set_sensitive(False)
        threading.Thread(
            target=self._bg_preview, args=(sel, pacman_rm, pacman_inst), daemon=True
        ).start()

    def _pacman_preview_names(self, sel: list) -> list:
        """The pacman packages to dry-run before asking: all of them, unless the command is a
        full upgrade (-Syu), which has no short list of what it pulls in."""
        chosen, _updating, full = pacman_selection(sel, self.all_packages)
        return [] if full else [p.name for p in chosen]

    def _bg_preview(self, sel: list, rm_names: list, inst_names: list):
        rm_res = _run_preview(pacman_removal_preview, rm_names, "removal")
        inst_res = _run_preview(pacman_install_preview, inst_names, "install")
        GLib.idle_add(self._preview_done, sel, rm_res, inst_res)

    def _preview_done(self, sel: list, rm_res: tuple, inst_res: tuple):
        self._preview_busy = False
        self.apply_btn.set_sensitive(self._checked_count() > 0)
        extra, rm_problem = rm_res
        if rm_problem:
            dlg = Adw.AlertDialog(
                heading=_("Cannot uninstall"),
                body=_(
                    "Other packages still need what you are removing:\n"
                    "{packages}\n\n"
                    "Also select the packages that need it, or uncheck this one."
                ).format(packages=bullet_list(rm_problem, 6)),
            )
            dlg.add_response("ok", _("OK"))
            dlg.present(self)
            return False
        items, inst_problem = inst_res
        if inst_problem:
            dlg = Adw.AlertDialog(
                heading=_("Cannot install or update these packages"),
                body=_(
                    "Pacman refuses this selection:\n"
                    "{problems}\n\n"
                    "Also select the packages that need them (Updates tab → Select all), "
                    "or uncheck this one."
                ).format(problems=bullet_list(inst_problem, 6)),
            )
            dlg.add_response("ok", _("OK"))
            dlg.present(self)
            return False
        choices = self._provider_choices_for(sel, items)
        needed = needed_lines(sel, items, self.all_packages, self.pacman_sync_full)
        if choices:
            self._show_confirm(sel, extra, needed, choices)
        else:
            self._show_confirm(sel, extra, needed)
        return False

    def _provider_choices_for(self, sel: list, items: list | None) -> list:
        """The dependencies pacman would have to choose a provider for, from the dry run: only
        when there is one, because it tells which provider pacman takes by default."""
        if not items:
            return []
        cached = self._provider_index
        if cached is None or cached[0] is not self.pacman_sync_full:
            cached = (self.pacman_sync_full, provider_index(self.pacman_sync_full))
            self._provider_index = cached
        satisfied = satisfied_names(
            [(p.name, p.provides) for p in self.all_packages if p.is_pacman_family]
        )
        return provider_choices(
            self._pacman_preview_names(sel), self.pacman_sync_full, satisfied, cached[1], items
        )

    def _provider_label(self, name: str) -> str:
        desc = self.pacman_sync_full.get(name, {}).get("desc", "")
        return f"{name} — {desc[:60]}" if desc else name

    def _provider_rows(self, choices: list) -> tuple:
        """The part of the confirm dialog where a provider can be picked: (widget, rows), rows
        being [(choice, drop-down)]. Each starts on pacman's own choice, so leaving them alone
        changes nothing. Only the first few questions are shown; the rest keep pacman's choice."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(6)
        hint = Gtk.Label(
            label=_(
                "A dependency can be met by several packages. Pacman's own choice is "
                "selected; pick another one if you prefer it."
            )
        )
        hint.set_wrap(True)
        hint.set_xalign(0)
        hint.add_css_class("dim-label")
        box.append(hint)
        rows = []
        for choice in choices[: self._MAX_PROVIDER_ROWS]:
            title = Gtk.Label()
            title.set_xalign(0)
            title.set_margin_top(4)
            needed_by = GLib.markup_escape_text(
                _("needed by {package}").format(package=choice["needed_by"])
            )
            title.set_markup(f"<b>{GLib.markup_escape_text(choice['dep'])}</b>  <small>{needed_by}</small>")
            drop = Gtk.DropDown.new_from_strings(
                [self._provider_label(n) for n in choice["providers"]]
            )
            drop.set_selected(0)  # the providers are listed with pacman's own choice first
            box.append(title)
            box.append(drop)
            rows.append((choice, drop))
        hidden = len(choices) - len(rows)
        if hidden > 0:
            more = Gtk.Label(
                label=ngettext(
                    "…and {n} more, which use pacman's choice.",
                    "…and {n} more, which use pacman's choice.",
                    hidden,
                ).format(n=hidden)
            )
            more.set_xalign(0)
            more.add_css_class("dim-label")
            box.append(more)
        return box, rows

    def _chosen_providers(self, rows) -> tuple:
        """The providers picked that differ from pacman's own choice."""
        extras: list[str] = []
        for choice, drop in rows:
            index = drop.get_selected()
            if 0 <= index < len(choice["providers"]):
                pick = choice["providers"][index]
                if pick != choice["default"] and pick not in extras:
                    extras.append(pick)
        return tuple(extras)

    def _show_confirm(
        self,
        sel: list,
        extra: list | None,
        needed: list | None = None,
        choices: list | None = None,
    ):
        installs, removals, _updates = classify_selection(sel)
        all_installs = len(installs) == len(sel)
        any_installs = bool(installs)
        removal_only = bool(removals) and len(removals) == len(sel)
        if removal_only:
            names = _name_list([p.name for p in removals], 5)
            heading, verb = _("Uninstall selected packages?"), _("Uninstall")
            if extra is None:
                body = ngettext(
                    "Remove {names} and its unused dependencies.",
                    "Remove {names} and their unused dependencies.",
                    len(removals),
                ).format(names=names)
            elif extra:
                body = _("Remove {names} and these unused dependencies:\n{dependencies}").format(
                    names=names, dependencies=bullet_list(extra)
                )
            else:
                body = _("Remove {names}.").format(names=names)
        elif removals or (any_installs and not all_installs):
            heading, verb = _("Apply selected changes?"), _("Apply")
            if removals:
                body = ngettext(
                    "Apply {n} package(s), including {removals} removal(s).",
                    "Apply {n} package(s), including {removals} removal(s).",
                    len(sel),
                ).format(n=len(sel), removals=len(removals))
            else:
                body = ngettext(
                    "Apply {n} package(s).", "Apply {n} package(s).", len(sel)
                ).format(n=len(sel))
        elif all_installs:
            heading, verb = _("Install selected packages?"), _("Install")
            body = ngettext(
                "Install {n} package(s).", "Install {n} package(s).", len(sel)
            ).format(n=len(sel))
        else:
            heading, verb = _("Update selected packages?"), _("Update")
            body = ngettext("Update {n} package(s).", "Update {n} package(s).", len(sel)).format(
                n=len(sel)
            )
        if extra and not removal_only:
            body += "\n\n" + _("These unused dependencies will be removed too:\n{dependencies}").format(
                dependencies=bullet_list(extra)
            )
        if needed and not removal_only:
            body += "\n\n" + _(
                "Pacman will also install or update these, because the selection "
                "needs them:\n{packages}"
            ).format(packages=bullet_list(needed, 8))
        # Partial upgrade risk warning
        if (
            any(not p.installed and p.repo in ("pacman", "aur") for p in sel)
            and self._local_db_has_pending()
        ):
            body += "\n\n" + _(
                "There are updates waiting to be processed. It is recommended "
                "that you perform a full update before installing new packages to "
                "avoid a partial system update (Updates tab → Select all). "
                "You can still start the installation right now."
            )
        dlg = Adw.AlertDialog(heading=heading, body=body)
        dlg.add_response("cancel", _("Cancel"))
        dlg.add_response("apply", verb)
        # A pure removal batch gets the destructive (red) styling instead
        appearance = (
            Adw.ResponseAppearance.DESTRUCTIVE if removal_only else Adw.ResponseAppearance.SUGGESTED
        )
        dlg.set_response_appearance("apply", appearance)
        dlg.set_default_response("apply")
        dlg.set_close_response("cancel")
        rows: list = []
        if choices:
            widget, rows = self._provider_rows(choices)
            dlg.set_extra_child(widget)
        dlg.connect("response", self._on_apply_dialog_response, sel, rows)
        dlg.present(self)

    def _on_apply_dialog_response(self, dlg, response, sel: list, rows=()):
        if response == "apply":
            self._provider_extras = self._chosen_providers(rows)
            self._review_then_apply(sel)
        else:
            self._provider_extras = ()

    def _review_then_apply(self, sel: list):
        """AUR updates: first look at what changed in their PKGBUILDs. New AUR installs get the
        security check too, and are only interrupted when it finds something dangerous, or
        always when "review before installing" is on."""
        review_updates = get_setting("pkgbuild_diff")
        review_installs = get_setting("pkgbuild_review_install")
        aur = [
            p
            for p in sel
            if p.repo == "aur"
            and not p.marked_remove
            and (
                (p.installed and p.has_update and review_updates)
                or (not p.installed and (review_updates or review_installs))
            )
        ]
        if not aur:
            self._do_apply(sel)
            return
        if self._review_busy:
            return
        self._review_busy = True
        self.apply_btn.set_sensitive(False)
        self.footer.set_text(_("Checking PKGBUILD changes…"))
        threading.Thread(target=self._bg_pkgbuild_review, args=(sel, aur), daemon=True).start()

    def _bg_pkgbuild_review(self, sel: list, pkgs: list):
        def one(p) -> dict:
            installed = p.version if p.installed else ""  # '' = a new install
            try:
                return aur_pkgbuild_review(p.name, installed, local_build_date(p.name))
            except Exception as e:  # one broken review must not sink the others
                log.exception("PKGBUILD review of %s crashed", p.name)
                return {
                    "name": p.name,
                    "installed": installed,
                    "new_install": not installed,
                    "error": str(e),
                }

        with ThreadPoolExecutor(max_workers=4) as ex:
            reviews = list(ex.map(one, pkgs))
        GLib.idle_add(self._pkgbuild_review_done, sel, reviews)

    def _pkgbuild_review_done(self, sel: list, reviews: list):
        self._review_busy = False
        self.apply_btn.set_sensitive(True)
        self._update_footer()
        # Updates always show their diff. A new install only interrupts when the check found
        # something dangerous or could not be run, unless "review before installing" is on: a
        # quiet check should not slow down every AUR install for someone who did not ask for the
        # review, but a check that did not happen must never look like one that found nothing.
        always = get_setting("pkgbuild_review_install")

        def must_show(r: dict) -> bool:
            if not r.get("new_install") or always:
                return True
            could_not_check = r.get("error") or r.get("scan_failed")
            return bool(could_not_check) or worst_tier(r.get("findings", [])) == RED

        shown = [r for r in reviews if must_show(r)]
        if not shown:
            self._toast_new_install_check(reviews)
            self._do_apply(sel)
        elif all(r.get("unchanged") for r in shown):
            self._show_toast(_("No PKGBUILD changes since the installed versions."))
            self._do_apply(sel)
        else:
            self._show_pkgbuild_review(sel, shown)

    def _toast_new_install_check(self, reviews: list):
        """Say that new AUR installs were checked, so that a quiet check does not look like no
        check at all. (A check that failed is never quiet: its review window is shown instead.)"""
        checked = [r for r in reviews if r.get("new_install")]
        if not checked:
            return
        names = ", ".join(r["name"] for r in checked[:3]) + ("…" if len(checked) > 3 else "")
        self._show_toast(
            _("Checked the PKGBUILD of {names}: no suspicious patterns found.").format(names=names)
        )

    def _security_strip(self, reviews: list):
        """The result of the security check, above the diff and apart from it: it is not part of
        any PKGBUILD. None when there is nothing to say."""
        rows = security_lines(reviews)
        if not rows:
            return None
        styles = {
            "ok": ["success"],
            "alert-title": ["error", "heading"],
            "alert": ["error"],
            "caution-title": ["warning", "heading"],
            "caution": ["warning"],
            "code": ["monospace", "dim-label"],
            "heading": ["heading"],
            "note": ["dim-label"],
        }
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        for m in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{m}")(12)
        for text, kind in rows:
            label = Gtk.Label(label=text, xalign=0, wrap=True)
            label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            for css in styles.get(kind, []):
                label.add_css_class(css)
            box.append(label)
        strip = Gtk.ScrolledWindow(propagate_natural_height=True, max_content_height=200)
        strip.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        strip.set_child(box)
        return strip

    def _show_pkgbuild_review(self, sel: list, reviews: list) -> Adw.Window:
        """Read-only diff of the PKGBUILDs; Continue starts the update, Cancel leaves it."""
        installing = all(r.get("new_install") for r in reviews)
        title = (
            _("Review PKGBUILD before installing") if installing else _("Review PKGBUILD changes")
        )
        win = Adw.Window(transient_for=self, modal=True, title=title)
        win.set_default_size(920, 660)
        buf = Gtk.TextBuffer()

        def tint(r, g, b, a=0.22):
            c = Gdk.RGBA()
            c.red, c.green, c.blue, c.alpha = r, g, b, a
            return c

        buf.create_tag("heading", weight=Pango.Weight.BOLD, scale=1.2, pixels_above_lines=10)
        buf.create_tag("file", weight=Pango.Weight.BOLD, pixels_above_lines=8)
        buf.create_tag("note", style=Pango.Style.ITALIC)
        buf.create_tag("error", foreground_rgba=tint(0.88, 0.11, 0.14, 1.0))
        buf.create_tag("meta", foreground_rgba=tint(0.54, 0.54, 0.54, 1.0))
        buf.create_tag("hunk", foreground_rgba=tint(0.21, 0.52, 0.89, 1.0))
        for kind, rgb in (("added", (0.18, 0.76, 0.49)), ("removed", (0.88, 0.11, 0.14))):
            try:  # tint the whole line where GTK can, else only the text
                buf.create_tag(kind, paragraph_background_rgba=tint(*rgb))
            except TypeError:
                buf.create_tag(kind, background_rgba=tint(*rgb))
        for line, kind in review_lines(reviews):
            if kind == "plain":
                buf.insert(buf.get_end_iter(), line + "\n")
            else:
                buf.insert_with_tags_by_name(buf.get_end_iter(), line + "\n", kind)

        view = Gtk.TextView.new_with_buffer(buf)
        view.set_editable(False)
        view.set_cursor_visible(False)
        view.set_monospace(True)
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        for side in ("left", "right", "top", "bottom"):
            getattr(view, f"set_{side}_margin")(12)
        scroller = Gtk.ScrolledWindow()
        scroller.set_child(view)
        scroller.set_vexpand(True)

        dangerous = any(worst_tier(r.get("findings", [])) == RED for r in reviews)
        cancel = Gtk.Button(label=_("Cancel"))
        if dangerous:
            go_label = _("Install anyway")
        else:
            go_label = _("Continue install") if installing else _("Continue update")
        go = Gtk.Button(label=go_label)
        go.add_css_class("destructive-action" if dangerous else "suggested-action")
        cancel.connect("clicked", lambda _b: win.close())
        go.connect("clicked", lambda _b: (win.close(), self._do_apply(sel)))
        bar = Gtk.Box(spacing=8)
        bar.set_halign(Gtk.Align.END)
        for m in ("top", "bottom", "start", "end"):
            getattr(bar, f"set_margin_{m}")(10)
        bar.append(cancel)
        bar.append(go)

        n_reviews = len(reviews)
        if dangerous:
            subtitle = ngettext(
                "{n} AUR package to review — something looks dangerous",
                "{n} AUR packages to review — something looks dangerous",
                n_reviews,
            ).format(n=n_reviews)
        else:
            subtitle = ngettext(
                "{n} AUR package to review", "{n} AUR packages to review", n_reviews
            ).format(n=n_reviews)
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title=title, subtitle=subtitle))
        content = Adw.ToolbarView()
        content.add_top_bar(header)
        # The security result gets its own strip: inside the text it looked like part of the diff
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        strip = self._security_strip(reviews)
        if strip is not None:
            body.append(strip)
            body.append(Gtk.Separator())
        body.append(scroller)
        content.set_content(body)
        content.add_bottom_bar(bar)
        win.set_content(content)

        keys = Gtk.EventControllerKey()
        keys.connect(
            "key-pressed",
            lambda _c, keyval, *_a: win.close() or True if keyval == Gdk.KEY_Escape else False,
        )
        win.add_controller(keys)
        win.present()
        return win

    def _make_askpass_script(self) -> str | None:
        """The graphical password prompt for the sudo calls of yay and paru."""
        return make_askpass_script()

    def _drop_unsafe_packages(self, sel: list) -> list:
        """Leave out packages whose name must not reach a shell command, and say so."""
        rejected = unsafe_packages(sel)
        if not rejected:
            return sel
        rej_ids = {id(p) for p in rejected}
        msg = ngettext(
            "Skipped {n} package(s) with unsafe names: {names}",
            "Skipped {n} package(s) with unsafe names: {names}",
            len(rejected),
        ).format(n=len(rejected), names=", ".join(repr(p.name)[:60] for p in rejected[:3]))
        log.warning("%s", msg)
        self.footer.set_text(msg)
        return [p for p in sel if id(p) not in rej_ids]

    def _flatpak_install_scopes(self, sel: list, chosen: str) -> dict | None:
        """Where each new Flatpak goes ("system"/"user"; "" = leave it to Flatpak).

        None means the user is being asked and the apply starts again with the answer."""
        remotes = list(
            dict.fromkeys(
                p.remote or "flathub" for p in sel if p.repo == "flatpak" and not p.installed
            )
        )
        if not remotes:
            return {}
        preference = chosen or get_setting("flatpak_install_scope")
        scopes, ask = resolve_install_scopes(remotes, flatpak_remote_scopes(), preference)
        if ask:
            self._ask_flatpak_scope(sel, ask)
            return None
        return scopes

    def _ask_flatpak_scope(self, sel: list, remotes: list):
        dlg = Adw.AlertDialog(
            heading=_("Where should the app be installed?"),
            body=_(
                "{remotes} is set up both for all users (system) and for you only (user)."
            ).format(remotes=", ".join(remotes)),
        )
        dlg.add_response("cancel", _("Cancel"))
        dlg.add_response("user", _("Only for me"))
        dlg.add_response("system", _("For all users"))
        dlg.set_close_response("cancel")
        remember = Gtk.CheckButton(label=_("Remember my choice"))
        dlg.set_extra_child(remember)
        dlg.connect("response", self._on_flatpak_scope_response, sel, remember)
        dlg.present(self)

    def _on_flatpak_scope_response(self, dlg, response, sel: list, remember):
        if response not in ("system", "user"):
            return
        if remember.get_active():
            set_setting("flatpak_install_scope", response)
        self._do_apply(sel, flatpak_scope=response)

    def _do_apply(self, sel: list, flatpak_scope: str = ""):
        safe = self._drop_unsafe_packages(sel)
        if sel and not safe:  # every package was rejected
            return
        sel = safe
        install_scope = self._flatpak_install_scopes(sel, flatpak_scope)
        if install_scope is None:  # asking where to install first
            return
        resolved_conflicts, _unresolved = self._classify_batch_conflicts(sel)
        groups = group_selection(sel, {c for _incoming, c in resolved_conflicts})

        # Privilege escalation differs by what's being installed
        askpass_path = self._make_askpass_script() if groups.aur else None
        self._askpass_dir = str(Path(askpass_path).parent) if askpass_path else None

        cmds = build_commands(groups, sel, self.all_packages, install_scope)
        if not cmds:
            self._drop_action_files()  # the askpass folder above was made for nothing
            return
        extra_cmd = provider_command(list(self._provider_extras))
        if extra_cmd:  # the providers picked go in first, so pacman has nothing to ask later
            cmds.insert(0, extra_cmd)
        runner = build_runner(cmds, askpass_env_prefix(askpass_path, bool(groups.aur)))
        self._show_apply_progress(progress_verb(groups), len(sel))
        self._failure_hint_possible = any(
            not p.installed and p.repo in ("pacman", "aur") for p in sel
        )
        self._start_runner(runner, uses_aur=bool(groups.aur))

    def _drop_action_files(self):
        """Remove what an action leaves on disk: the folder of the askpass script and the private
        copy of a package file. Called whenever an action ends or could not start."""
        for attr in ("_askpass_dir", "_file_tmp_dir"):
            folder = getattr(self, attr, None)
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
                setattr(self, attr, None)

    def _action_started(self):
        """A package action begins: show it, and do not let it be quit or suspended meanwhile."""
        self.action_running = True
        self.update_spinner.start()
        self._inhibit_session(True)

    def _action_stopped(self):
        self.action_running = False
        self.update_spinner.stop()
        self._inhibit_session(False)

    def _inhibit_session(self, on: bool):
        """Ask the session not to log out or suspend while packages are being changed (it shows
        the reason to the user). Nothing happens when there is no session to ask."""
        app = self.get_application()
        if app is None:
            return
        if on and not self._inhibit_cookie:
            flags = Gtk.ApplicationInhibitFlags.LOGOUT | Gtk.ApplicationInhibitFlags.SUSPEND
            self._inhibit_cookie = app.inhibit(
                self, flags, _("Pakchan is installing, updating or removing packages")
            )
        elif not on and self._inhibit_cookie:
            app.uninhibit(self._inhibit_cookie)
            self._inhibit_cookie = 0

    def ask_quit_while_busy(self):
        """Quitting would cut the action short (a package half-installed, the package database
        left inconsistent), so ask first. Waiting is the default."""
        self.present()
        if self._quit_dialog_open:
            return
        self._quit_dialog_open = True
        dlg = Adw.AlertDialog(
            heading=_("Packages are still being changed"),
            body=_(
                "Pakchan is installing, updating or removing packages. Quitting now can "
                "leave them half-installed and the package database inconsistent. Please wait "
                "until it has finished."
            ),
        )
        dlg.add_response("wait", _("Keep Waiting"))
        dlg.add_response("quit", _("Quit Anyway"))
        dlg.set_response_appearance("quit", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("wait")
        dlg.set_close_response("wait")
        dlg.connect("response", self._on_quit_while_busy_response)
        dlg.present(self)

    def _on_quit_while_busy_response(self, _dlg, response: str):
        self._quit_dialog_open = False
        if response == "quit":
            self._quit_confirmed = True
            self._quit(force=True)

    def _busy_toast(self) -> bool:
        """True, after telling the user, when an action is already running."""
        if self.action_running:
            self._show_toast(_("Another action is still running."))
        return self.action_running

    def _run_single(
        self,
        cmd: str,
        verb: str,
        count: int,
        text: str | None = None,
        *,
        done=None,
        reason_change=None,
        failure_hint: bool = False,
    ):
        """Run one command as an action of its own, in the progress panel. The settings that
        follow are what only some actions need: _show_apply_progress has just cleared them."""
        self._show_apply_progress(verb, count, text=text)
        self._run_done = done  # called with the exit status when the command ends
        self._reason_change = reason_change  # (package, as_dep) of a change of install reason
        self._failure_hint_possible = failure_hint  # explain a failure caused by outdated packages
        self._start_runner(build_runner([cmd], ""), uses_aur=False)

    def _show_apply_progress(self, verb: str, count: int, text: str | None = None):
        self._reason_change = None  # a new action starts: nothing is left over from an old one
        self._run_done = None
        self._failure_hint_possible = False
        self._provider_extras = ()  # the action takes them from here on; nothing is left over
        self.apply_btn.set_sensitive(False)
        self._action_started()
        self.update_close_btn.set_sensitive(False)
        text = text or _progress_text(verb, count)
        self.update_status_lbl.set_text(text)
        self.footer.set_text(text)
        self.update_revealer.set_reveal_child(True)

    def _start_runner(self, runner: str, uses_aur: bool):
        # AUR installs need to run with no controlling terminal at all
        use_vte = _HAVE_VTE and not uses_aur
        self._last_run_used_vte = use_vte
        if self.vte_sc:
            self.vte_sc.set_visible(use_vte)
        self.textview_sc.set_visible(not use_vte)

        if use_vte:
            self.vte_term.reset(True, True)
            self.vte_term.spawn_async(
                Vte.PtyFlags.DEFAULT,
                str(Path.home()),
                ["/bin/bash", "-lc", runner],
                None,  # inherit the current environment
                GLib.SpawnFlags.DEFAULT,
                None,
                None,
                -1,
                None,
                self._on_vte_spawned,
            )
        else:
            self._run_update_pty_fallback(runner)

    def _on_vte_spawned(self, terminal, pid, error):
        if error:
            self.update_status_lbl.set_text(_("Failed to start update: {error}").format(error=error))
            self._action_stopped()
            self._drop_action_files()
            self.update_close_btn.set_sensitive(True)
            self.apply_btn.set_sensitive(True)
            return
        # Mirror the terminal's last line onto the always-visible status footer
        self._vte_poll_id = GLib.timeout_add(400, self._poll_vte_status)

    def _vte_text(self) -> str:
        """The text in the terminal. get_text() is deprecated, so the newer call is used when
        this Vte has it."""
        term = self.vte_term
        if hasattr(term, "get_text_format") and hasattr(Vte, "Format"):
            return term.get_text_format(Vte.Format.TEXT) or ""
        res = term.get_text()
        return (res[0] if isinstance(res, tuple) else res) or ""

    def _poll_vte_status(self):
        try:
            text = self._vte_text()
            last = next((ln.strip() for ln in reversed(text.split("\n")) if ln.strip()), None)
        except Exception:  # GLib timeout callback: stop polling on any failure
            log.exception("reading the terminal text failed")
            self._vte_poll_id = None
            return False
        if last and "assword" not in last:
            snippet = last[:100]
            self.update_status_lbl.set_text(snippet)
            self.footer.set_text(snippet)
        return True

    def _on_update_child_exited(self, terminal, status):
        poll_id = getattr(self, "_vte_poll_id", None)
        if poll_id:
            GLib.source_remove(poll_id)
            self._vte_poll_id = None
        self._update_finished(status)

    def _run_update_pty_fallback(self, runner: str):
        buf = self.update_textview.get_buffer()
        buf.set_text("")
        try:
            proc = subprocess.Popen(
                ["/bin/bash", "-lc", runner],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                errors="replace",  # a byte that is not UTF-8 in a build log must not end the reader
                bufsize=1,
                start_new_session=True,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            self.update_status_lbl.set_text(_("Failed to start update: {error}").format(error=e))
            self._action_stopped()
            self._drop_action_files()
            self.update_close_btn.set_sensitive(True)
            self.apply_btn.set_sensitive(True)
            return
        threading.Thread(target=self._read_update_output, args=(proc,), daemon=True).start()

    def _read_update_output(self, proc):
        try:
            for line in proc.stdout:
                GLib.idle_add(self._append_update_output, line)
            proc.stdout.close()
            status = proc.wait()
        except Exception:  # thread boundary: the dialog must learn the update ended
            log.exception("reading the update output failed")
            status = -1
        GLib.idle_add(self._update_finished, status)

    def _append_update_output(self, line: str):
        # Strip ANSI codes even without a pty
        line = _ANSI_ESCAPE_RE.sub("", line).rstrip("\n")
        if line.strip():
            tb = self.update_textview.get_buffer()
            tb.insert(tb.get_end_iter(), line + "\n")
            self.update_textview.scroll_mark_onscreen(tb.get_insert())

            # Surface the current line as the visible status
            if "assword" not in line:
                snippet = line.strip()[:100]
                self.update_status_lbl.set_text(snippet)
                self.footer.set_text(snippet)
        return False

    def _last_error_snippet(self) -> str:
        """Pull the most useful line from the log for the failure toast."""
        text = ""
        if getattr(self, "_last_run_used_vte", False):
            try:
                text = self._vte_text()
            except Exception:  # the log text only makes the toast more helpful
                log.exception("reading the terminal text failed")
                text = ""
        else:
            buf = self.update_textview.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        lines = [_ANSI_ESCAPE_RE.sub("", ln).strip() for ln in text.splitlines()]
        lines = [ln for ln in lines if ln and "assword" not in ln]
        for ln in reversed(lines):
            if "error:" in ln.lower() or ln.lower().startswith("==> error"):
                return ln
        for ln in reversed(lines):
            if ln != "[pakchan] Done.":
                return ln
        return ""

    def _reveal_update_log(self, *_a):
        self.update_revealer.set_reveal_child(True)
        self.update_log_box.set_visible(True)
        self.update_expand_btn.set_icon_name("pan-up-symbolic")
        self.update_expand_btn.set_tooltip_text(_("Hide details"))

    def _update_finished(self, status: int):
        self._action_stopped()
        self.update_close_btn.set_sensitive(True)
        self.apply_btn.set_sensitive(True)
        self._drop_action_files()
        change, self._reason_change = self._reason_change, None
        if change is not None:  # only a flag was changed: no package list reload needed
            self._finish_reason_change(change[0], change[1], status)
            return False
        done, self._run_done = self._run_done, None
        if done is not None:  # the action decides what happens next
            done(status)
            return False
        ok = status == 0
        msg = (
            _("Update finished — refreshing package list…")
            if ok
            else _("Update process exited with an error (code {status}) — refreshing package list anyway…").format(
                status=status
            )
        )
        self.update_status_lbl.set_text(msg)
        self.footer.set_text(msg)
        if not ok:
            detail = self._last_error_snippet()
            if self._failure_hint_possible and self._local_db_has_pending():
                self._explain_pending_failure(detail)
            else:
                # A toast survives the status label getting overwritten
                self._show_toast(
                    self._failure_message(detail, status),
                    timeout=0,
                    button_label=_("View log"),
                    button_cb=self._reveal_update_log,
                )
        # Re-read real package state instead of trusting stale UI flags
        self._load_packages()
        return False

    def _explain_pending_failure(self, detail: str):
        """An installation failed while updates are waiting: say what that usually means."""
        body = _(
            "Updates are waiting for your system, and the package you chose probably needs "
            "newer packages than your system has. Installing it on its own would leave the "
            "system partly upgraded, so it was refused. Update the system first, then try again."
        )
        if detail:
            body += "\n\n" + _("Last message: {detail}").format(detail=detail)
        dlg = Adw.AlertDialog(heading=_("The installation failed"), body=body)
        dlg.add_response("close", _("Close"))
        dlg.add_response("log", _("View log"))
        dlg.add_response("updates", _("Show updates"))
        dlg.set_response_appearance("updates", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("updates")
        dlg.set_close_response("close")
        dlg.connect("response", self._on_failure_hint_response)
        dlg.present(self)

    def _on_failure_hint_response(self, _dlg, response: str):
        if response == "log":
            self._reveal_update_log()
        elif response == "updates":
            self._on_filter(None, "updates")
