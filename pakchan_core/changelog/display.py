"""Texts of the changelog lookup that are translated when they are drawn.

The lookup stores them in English, in the results it keeps in the changelog cache, and some code
compares them (the cache checks a source that starts with "Local AppStream"). So they are marked
with N_() where they are made and translated here, by the detail panel, when they are shown.
Errors that are never cached are translated where they are made.
"""

import re

from ..i18n import N_, _

# Lines the lookup puts in "changes" when it has nothing better
_CHANGE_LINES = frozenset(
    {
        N_("Changelog not found."),
        N_("Release notes not available on Flathub."),
        N_("Snap Store doesn't provide release notes for this package."),
        N_("See GitHub for release notes."),
    }
)

# The first part of a "source" ("<head> — <where>")
_SOURCE_HEADS = frozenset(
    {
        N_("Upstream repo link"),
        N_("Release page"),
        N_("Release notes (auto-detected)"),
        N_("Release notes (auto-detected, followed index link)"),
        N_("Local AppStream metadata"),
        N_("Flathub AppStream metadata"),
        N_("unavailable"),
    }
)

# A note after the source, written as "  [note]"
_SOURCE_NOTES = frozenset(
    {
        N_("installed version — may not include the update"),
        N_("may not include the latest release"),
    }
)

_RELEASE_LINE = re.compile(r"Release (\S+)")
_REPO_MAPPING = re.compile(r"(GitHub|GitLab|Forgejo) repo mapping")
_CUSTOM = re.compile(r"Custom \((.*)\)")
_NOTE = re.compile(r"\s+\[(.+)\]$")


def change_text(line: str) -> str:
    """One line of a version's changes. A line of the project's own is shown as it is."""
    if line in _CHANGE_LINES:
        return _(line)
    m = _RELEASE_LINE.fullmatch(line)
    if m:
        return _("Release {version}").format(version=m.group(1))
    return line


def source_text(source: str) -> str:
    """The description of where a changelog came from, in the language of the user."""
    text = source.rstrip()
    note = ""
    m = _NOTE.search(text)
    if m and m.group(1) in _SOURCE_NOTES:
        note = "  [" + _(m.group(1)) + "]"
        text = text[: m.start()]
    head, sep, tail = text.partition(" — ")
    if head in _SOURCE_HEADS:
        head = _(head)
    elif m := _REPO_MAPPING.fullmatch(head):
        head = _("{forge} repo mapping").format(forge=m.group(1))
    elif m := _CUSTOM.fullmatch(head):
        head = _("Custom ({parser})").format(parser=m.group(1))
    return head + sep + tail + note
