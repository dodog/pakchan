"""Flatpak files: a .flatpakref (a pointer to an app on a remote) or a .flatpak bundle.

Nothing here installs anything and there is no GTK. A .flatpakref is a small text file Pakchan
can read and describe; a bundle is a binary that only Flatpak itself can open.
"""

import configparser
import re

from ..i18n import _

MAX_REF_BYTES = 256 * 1024  # a .flatpakref is a few lines (and maybe a key)

# An application ID such as org.gimp.GIMP
_APP_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)+")


def flatpak_file_kind(path: str) -> str | None:
    """ "ref" for a .flatpakref, "bundle" for a .flatpak, None for anything else."""
    if not path or "\n" in path:
        return None
    low = path.lower()
    if low.endswith(".flatpakref"):
        return "ref"
    if low.endswith(".flatpak"):
        return "bundle"
    return None


class _CaseSensitiveParser(configparser.ConfigParser):
    """A .flatpakref has keys such as Name and Url; the parser must not lower-case them."""

    def optionxform(self, optionstr: str) -> str:
        return optionstr


def parse_flatpakref(text: str) -> dict | None:
    """The fields of a .flatpakref that the dialog shows; None if it is not a usable one (no
    "Flatpak Ref" section, or no valid application ID in Name)."""
    cp = _CaseSensitiveParser(interpolation=None, strict=False)
    try:
        cp.read_string(text)
    except configparser.Error:
        return None
    if not cp.has_section("Flatpak Ref"):
        return None
    sec = cp["Flatpak Ref"]
    name = sec.get("Name", "").strip()
    if not _APP_ID_RE.fullmatch(name):
        return None
    return {
        "name": name,
        "title": sec.get("Title", "").strip(),
        "branch": sec.get("Branch", "").strip(),
        "url": sec.get("Url", "").strip(),
        "runtime": sec.get("IsRuntime", "").strip().lower() == "true",
        "remote": sec.get("SuggestRemoteName", "").strip(),
        "runtime_repo": sec.get("RuntimeRepo", "").strip(),
        "comment": sec.get("Comment", "").strip(),
    }


def read_flatpakref(path: str) -> tuple:
    """(info, error): what is in a .flatpakref file, or None and the reason it cannot be used."""
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_REF_BYTES + 1)
    except OSError as e:
        return None, _("the file could not be read: {reason}").format(reason=e.strerror or e)
    if len(data) > MAX_REF_BYTES:
        return None, _("the file is too large for a .flatpakref")
    info = parse_flatpakref(data.decode("utf-8", errors="replace"))
    if info is None:
        return None, _(
            "it is not a valid .flatpakref (no [Flatpak Ref] with an application ID)"
        )
    return info, ""


def _size(n: int) -> str:
    for unit, step in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if n >= step:
            return f"{n / step:.1f} {unit}"
    return f"{n} B"


def describe_flatpak_file(kind: str, info: dict, remote_known: bool = False) -> str:
    """The text of the confirm dialog.

    info: for a .flatpakref what parse_flatpakref returns; for a bundle {"size": bytes}.
    remote_known: the file's repository is already set up in Flatpak."""
    trust = _("Install only files from a source you trust.")
    if kind == "bundle":
        return (
            _("A Flatpak bundle ({size}).").format(size=_size(info.get("size", 0)))
            + "\n\n"
            + _(
                "Its contents can only be shown by Flatpak while it installs; the log will "
                "have the details. It may fetch the runtime it needs from a remote you "
                "already have."
            )
            + f"\n\n{trust}"
        )
    first = info["title"] or info["name"]
    details = [
        info["name"] if info["title"] else "",
        info["branch"],
        _("runtime") if info["runtime"] else "",
    ]
    details_line = " · ".join(d for d in details if d)
    blocks = [first + (f"\n{details_line}" if details_line else "")]
    if info["comment"]:
        blocks.append(info["comment"])
    if info["url"]:
        if remote_known:
            source = _("It is installed from {url}, a remote you already have.")
        else:
            source = _("It is installed from {url}. That remote is added to Flatpak too.")
        source = source.format(url=info["url"])
        if info["url"].lower().startswith("http://"):
            source += "\n" + _("This address is not encrypted.")
        blocks.append(source)
    if info["runtime_repo"]:
        blocks.append(
            _("It may also add this remote for the runtimes it needs:\n{url}").format(
                url=info["runtime_repo"]
            )
        )
    blocks.append(trust)
    return "\n\n".join(blocks)
