"""Settings (the settings file and its values) and where the cache files live."""

import json
import re
from pathlib import Path

from .i18n import C_, N_, NC_
from .util import config_home, dbg, write_text_atomic

MAPPINGS_URL = "https://raw.githubusercontent.com/dodog/pakchan/refs/heads/main/data/mappings.json"

CACHE_DIR = Path.home() / ".cache" / "pakchan"

MAPPINGS_CACHE = CACHE_DIR / "mappings.json"

CHANGELOG_DB = CACHE_DIR / "changelogs.json"

# Shown in the About dialog and sent in the user agent.
APP_VERSION = "2.3.1"

_SETTINGS_FILE = config_home() / "pakchan" / "settings.json"

_THEMES = ("system", "light", "dark")

# The pages of the sidebar: (key, label, icon). The sidebar, the Start page setting and the check of
# that setting all read this one table. The labels are English ids: show them with page_label().
PAGES = (
    ("all", NC_("page", "All"), "view-app-grid-symbolic"),
    ("installed", NC_("page", "Installed"), "computer-symbolic"),
    ("updates", NC_("page", "Updates"), "software-update-available-symbolic"),
    ("pacman", "Pacman", "system-software-update-symbolic"),
    ("aur", "AUR", "applications-development-symbolic"),
    ("flatpak", "Flatpak", "application-x-executable-symbolic"),
    ("snap", "Snap", "package-x-generic-symbolic"),
    ("explicit", NC_("page", "Explicit"), "starred-symbolic"),  # installed on purpose, not as a dependency
    ("orphans", NC_("page", "Orphans"), "user-trash-symbolic"),  # dependencies nothing needs any more
)
_START_PAGES = tuple(key for key, _label, _icon in PAGES)


def page_label(label: str) -> str:
    """The label of a page (its entry in PAGES) in the language of the user."""
    return C_("page", label)


PAGE_GROUPS = (
    (N_("BROWSE"), ("all", "installed", "updates")),
    (N_("INSTALLED FROM"), ("pacman", "aur", "flatpak", "snap")),
    (N_("INSTALLED AS"), ("explicit", "orphans")),  # why a package is on the system
)
# The icon of each package source (beside its badge, and in place of an app icon)
SOURCE_ICONS = {
    key: icon for key, _label, icon in PAGES if key in ("pacman", "aur", "flatpak", "snap")
}

SOURCE_SETTINGS = {"aur": "source_aur", "flatpak": "source_flatpak", "snap": "source_snap"}

SETTING_DEFAULTS = {
    "theme": "system",
    "language": "",  # a language code such as "sk"; "" = the language of the system
    "start_page": "installed",
    "start_sort": "Relevance",
    "cache_days": 7,
    "win_width": 1180,
    "win_height": 760,
    "win_maximized": False,
    "max_versions": 0,
    "max_lines": 0,  # 0 = each source's own default
    "source_aur": True,
    "source_flatpak": True,
    "source_snap": True,
    "background": False,  # keep running in the tray when the window is closed
    "pkgbuild_diff": True,  # show what changed in the PKGBUILD before updating AUR packages
    "pkgbuild_review_install": False,  # always show the PKGBUILD review before installing a new AUR package
    "flatpak_install_scope": "ask",  # where new Flatpaks go when a remote is in both: ask|system|user
}

_settings_data: dict | None = None


def _valid_setting(key: str, value) -> bool:
    if key in ("win_width", "win_height"):
        return isinstance(value, int) and not isinstance(value, bool) and 300 <= value <= 10000
    if key == "theme":
        return value in _THEMES
    if key == "language":
        return isinstance(value, str) and (value == "" or bool(re.fullmatch(r"[a-z]{2,3}(_[A-Z]{2})?", value)))
    if key == "start_page":
        return value in _START_PAGES
    if key == "start_sort":
        return value in SORT_OPTIONS
    if key == "flatpak_install_scope":
        return value in ("ask", "system", "user")
    if key in ("cache_days", "max_versions", "max_lines"):
        low = 1 if key == "cache_days" else 0
        high = {"cache_days": 365, "max_versions": 50, "max_lines": 500}[key]
        return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
    return isinstance(value, bool)


def _settings() -> dict:
    global _settings_data
    if _settings_data is None:
        try:
            saved = json.loads(_SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        if "theme" not in saved:  # the first version kept the theme in its own file
            try:
                saved["theme"] = (_SETTINGS_FILE.parent / "theme").read_text()[:20].strip()
            except OSError:
                pass
        _settings_data = {
            k: (saved[k] if k in saved and _valid_setting(k, saved[k]) else d)
            for k, d in SETTING_DEFAULTS.items()
        }
    return _settings_data


def get_setting(key: str):
    return _settings()[key]


def set_setting(key: str, value) -> None:
    if key not in SETTING_DEFAULTS or not _valid_setting(key, value):
        return
    _settings()[key] = value
    try:
        _SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(_SETTINGS_FILE, json.dumps(_settings(), indent=2) + "\n")
    except OSError as e:
        dbg(f"[settings] could not save: {e}")


def start_page() -> str:
    """The page to open with; a page of a turned-off source falls back to Installed."""
    page = get_setting("start_page")
    off = SOURCE_SETTINGS.get(page)
    return "installed" if off and not get_setting(off) else page


def max_versions(default: int = 6) -> int:
    return get_setting("max_versions") or default


def max_lines(default: int = 10) -> int:
    return get_setting("max_lines") or default


def cl_max_age() -> float:
    return get_setting("cache_days") * 86400


# The saved value of the sort order is the English text: show it with _()
SORT_OPTIONS = [
    N_("Relevance"),
    N_("A → Z"),
    N_("Z → A"),
    N_("Size ↓"),
    N_("Size ↑"),
    N_("Updates first"),
]
