"""Translations: gettext with the "pakchan" domain.

    from .i18n import _, N_, C_, ngettext

    _("Refresh packages")             # translated when it runs
    N_("Installed")                   # only marked: for a table that is translated on display
    C_("page", "All")                 # same English word, different meaning: the context tells
    NC_("page", "All")                # marked with its context, translated on display with C_
    ngettext("{n} update", "{n} updates", n).format(n=n)

Catalogs are looked up in `locale/` next to the app when it exists (a git checkout), else in
/usr/share/locale (an installed package). Never build a sentence from translated pieces and never
translate a value that is saved or compared (a setting, a source key): translate what is displayed.
"""

import gettext
import locale
import os
from pathlib import Path

DOMAIN = "pakchan"

# Native names of the languages with a translation. A language missing here is listed by its code.
LANGUAGE_NAMES = {"en": "English", "sk": "Slovenčina"}


def _locale_dir() -> str:
    local = Path(__file__).resolve().parent.parent / "locale"
    return str(local) if local.is_dir() else "/usr/share/locale"


def available_languages() -> list[str]:
    """The codes of the languages Pakchan can be shown in: English and every installed catalog."""
    found = {"en"}
    for mo in Path(_locale_dir()).glob("*/LC_MESSAGES/pakchan.mo"):
        found.add(mo.parent.parent.name)
    return sorted(found)


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code)


def apply_language(code: str) -> None:
    """Use this language instead of the one of the system ("" keeps the system's).
    Call it before GTK starts: gettext reads LANGUAGE, and so do the programs started later."""
    if code:
        os.environ["LANGUAGE"] = code


def setup() -> None:
    # No setlocale here: GTK sets the locale of the process when it starts, and gettext reads
    # LANGUAGE / LC_ALL / LC_MESSAGES / LANG from the environment by itself.
    localedir = _locale_dir()
    locale.bindtextdomain(DOMAIN, localedir)  # GTK's own strings and Gtk.Builder
    locale.textdomain(DOMAIN)
    gettext.bindtextdomain(DOMAIN, localedir)
    gettext.textdomain(DOMAIN)


setup()


def _(message: str) -> str:
    return gettext.dgettext(DOMAIN, message)


def N_(message: str) -> str:
    """Mark a string for translation without translating it now."""
    return message


def C_(context: str, message: str) -> str:
    return gettext.dpgettext(DOMAIN, context, message)


def NC_(context: str, message: str) -> str:
    """Mark a string that has a context, without translating it now (translate with C_)."""
    return message


def ngettext(singular: str, plural: str, n: int) -> str:
    return gettext.dngettext(DOMAIN, singular, plural, n)
