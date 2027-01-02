"""Package files (*.pkg.tar.*): what is inside one, and how to describe installing it.

Nothing here installs anything. pacman is only asked to read a file, and no GTK is used.
"""

import logging
import os
import re
import shutil
import tempfile

from ..i18n import N_, _
from ..util import bullet_list, run, run_group

log = logging.getLogger("pakchan.package-file")

# What pacman accepts: .pkg.tar, optionally with one compression suffix. A signature
# (.pkg.tar.zst.sig) is not a package.
_PKG_FILE_RE = re.compile(r"\.pkg\.tar(\.(zst|xz|gz|bz2|lz4|lrz|lzo|lz|Z))?$")

# `pacman -Qi` field name -> key of the dictionary pkg_file_info returns
_INFO_KEYS = {
    "Name": "name",
    "Version": "version",
    "Description": "desc",
    "Architecture": "arch",
    "URL": "url",
    "Licenses": "licenses",
    "Depends On": "depends",
    "Packager": "packager",
    "Installed Size": "size",
    "Install Script": "install_script",
}
_FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z ]*?)\s*:\s?(.*)$")

PENDING_UPDATES_NOTE = N_(  # shown with _()
    "There are updates waiting to be processed. It is recommended that you perform a full "
    "update before installing new packages to avoid a partial system update (Updates tab → "
    "Select all). You can still start the installation right now."
)


def is_pkg_file(path: str) -> bool:
    """A path that names a pacman package file and is safe to hand to a shell (quoted)."""
    return bool(path) and "\n" not in path and _PKG_FILE_RE.search(path) is not None


def stage_package_file(path: str) -> tuple:
    """Copy a package file (and its signature, if one lies beside it) into a private temporary
    folder: returns (path of the copy, the folder). pacman runs as root and cannot read every
    place the user can, such as a network folder opened in the file manager. Reading and
    installing the copy also means that what the dialog showed is what gets installed.
    The caller removes the folder. Raises OSError if the file cannot be copied."""
    folder = tempfile.mkdtemp(prefix="pakchan-pkg-")
    try:
        copy = os.path.join(folder, os.path.basename(path))
        shutil.copyfile(path, copy)
        if os.path.isfile(path + ".sig"):
            shutil.copyfile(path + ".sig", copy + ".sig")
    except OSError:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return copy, folder


def parse_pkg_info(text: str) -> dict:
    """The fields of `pacman -Qip` output that the confirm dialog shows. A value that goes on
    over several lines (a long list of dependencies) is joined with spaces."""
    info: dict[str, str] = {}
    key = None
    for line in text.splitlines():
        m = _FIELD_RE.match(line)
        if m:
            key = _INFO_KEYS.get(m.group(1).strip())
            if key:
                info[key] = m.group(2).strip()
        elif key and line.strip():
            info[key] = f"{info[key]} {line.strip()}".strip()
    return info


def pkg_file_info(path: str) -> tuple:
    """(info, error): what is in the package file (see parse_pkg_info), or None and the reason
    pacman gives when the file cannot be read."""
    env = dict(os.environ, LC_ALL="C")
    out, err, rc = run_group(["pacman", "-Qip", "--", path], timeout=20, env=env)
    info = parse_pkg_info(out) if rc == 0 else {}
    if info.get("name") and info.get("version"):
        return info, ""
    lines = [ln.strip() for ln in (err or out).splitlines() if ln.strip()]
    return None, lines[-1] if lines else _("pacman could not read the file")


def compare_versions(new: str, old: str) -> int | None:
    """Positive if `new` is a newer version than `old`, 0 if the same, negative if older;
    None when vercmp cannot say."""
    out, _err, rc = run(["vercmp", new, old], timeout=5)
    try:
        return int(out.strip()) if rc == 0 else None
    except ValueError:
        return None


def describe_file_install(
    info: dict, needed: list, installed: str | None, cmp: int | None, pending: bool
) -> str:
    """The text of the confirm dialog: the package, how it relates to an installed version, what
    pacman pulls in with it, and the cautions that apply to a file from outside the repositories.

    needed: lines for the other packages pacman installs or updates; installed: the installed
    version of the same package (None if it is not installed); cmp: compare_versions(file,
    installed); pending: updates are waiting."""
    head = f"{info['name']} {info['version']}"
    if info.get("desc"):
        head += f"\n{info['desc']}"
    blocks = [head]
    if installed:
        if cmp is None:
            blocks.append(_("Installed now: {version}.").format(version=installed))
        elif cmp > 0:
            blocks.append(
                _("This replaces the installed version {version} (the file is newer).").format(
                    version=installed
                )
            )
        elif cmp < 0:
            blocks.append(
                _("Downgrade: version {version} is installed, this file is older.").format(
                    version=installed
                )
            )
        else:
            blocks.append(
                _("The same version ({version}) is installed already; it is put in again.").format(
                    version=installed
                )
            )
    if needed:
        blocks.append(
            _("Pacman will also install or update these, because the file needs them:\n{packages}").format(
                packages=bullet_list(needed, 8)
            )
        )
    if info.get("install_script", "").lower() == "yes":
        blocks.append(_("This package has an install script, which runs as root."))
    blocks.append(
        _(
            "A package file is not checked by the repositories. "
            "Install only files from a source you trust."
        )
    )
    if pending and not installed:
        blocks.append(_(PENDING_UPDATES_NOTE))
    return "\n\n".join(blocks)
