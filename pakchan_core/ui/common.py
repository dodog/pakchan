"""Small GTK helpers used by more than one part of the window."""

from gi.repository import Adw

from ..util import dbg


def classify_selection(sel: list) -> tuple:
    """(installs, removals, updates) among the checked packages."""
    return (
        [p for p in sel if not p.installed],
        [p for p in sel if p.marked_remove],
        [p for p in sel if p.installed and not p.marked_remove],
    )


def apply_theme(theme: str) -> bool:
    """Follow the desktop (system) or force the light / dark colour scheme.
    Returns False when the desktop kept a different scheme than the one asked for."""
    scheme = {"light": Adw.ColorScheme.FORCE_LIGHT, "dark": Adw.ColorScheme.FORCE_DARK}.get(
        theme, Adw.ColorScheme.DEFAULT
    )
    style = Adw.StyleManager.get_default()
    style.set_color_scheme(scheme)
    wanted = {"light": False, "dark": True}.get(theme)
    applied = wanted is None or style.get_dark() == wanted
    dbg(
        f"[theme] asked for {theme}: the app is now {'dark' if style.get_dark() else 'light'}"
        f"{'' if applied else ' (the desktop overrides it)'}"
    )
    return applied
