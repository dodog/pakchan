#!/usr/bin/env python3
"""Explicit packages, orphans, "Required by" and the command that changes the install reason.
No window and no real package database: fake data only."""

import tempfile
from pathlib import Path

from helpers import Checks, load_pakchan

check = Checks()
pk = load_pakchan()
P = pk.Package
folder = Path(tempfile.mkdtemp(prefix="pakchan-orphans-"))
pk.PACMAN_LOCAL = folder / "nowhere"  # no .desktop files to read
pk.AUR_INDEX_DB = folder / "no-index.db"  # no AUR index: nothing is looked up


def pkg(name, is_dep=False, required_by=(), optional_for=(), repo="pacman", installed=True):
    return P(
        name=name,
        version="1",
        new_version="",
        description="",
        repo=repo,
        is_dep=is_dep,
        required_by=list(required_by),
        optional_for=list(optional_for),
        installed=installed,
    )


# ---- explicit packages
check(
    "explicit: a pacman or AUR package that was not installed as a dependency",
    pkg("a").is_explicit and pkg("b", repo="aur").is_explicit,
)
check(
    "explicit: not a dependency, not a Flatpak or Snap, not a package that is only on offer",
    not pkg("c", is_dep=True).is_explicit
    and not pkg("d", repo="flatpak").is_explicit
    and not pkg("e", repo="snap").is_explicit
    and not pkg("f", installed=False).is_explicit,
)

# ---- orphans
check("orphan: a dependency that nothing needs", pkg("o", is_dep=True).is_orphan)
check(
    "orphan: not when a package needs it, or lists it as an optional dependency",
    not pkg("p", True, ["x"]).is_orphan and not pkg("q", True, optional_for=["x"]).is_orphan,
)
check("orphan: an explicitly installed package is never one", not pkg("r").is_orphan)
check(
    "orphan: not a Flatpak, and not a package that is not installed",
    not pkg("s", True, repo="flatpak").is_orphan and not pkg("t", True, installed=False).is_orphan,
)


# ---- loading: the new fields reach the packages
def info(depends="", reason="0", **more):
    return {
        "version": "1-1",
        "desc": "",
        "url": "",
        "license": "",
        "size": "100",
        "reason": reason,
        "depends": depends,
        "installdate": "",
        "optdepends": "",
        "provides": "",
        "conflicts": "",
        "replaces": "",
        **more,
    }


local_db = {
    "app": info(
        "libfoo, sh",
        installdate="1700000000",
        optdepends="opt-lib: extra things, for some",
        provides="app-api=1",
        conflicts="app-git",
        replaces="old-app",
    ),
    "bash": info(provides="sh"),
    "libfoo": info(reason="1"),
    "opt-lib": info(reason="1"),
    "stale-lib": info(reason="1"),
    "aurpkg": info(installdate="not a number"),
}
packages = {
    p.name: p
    for p in pk._load_pacman_aur(local_db, {"app", "bash", "libfoo", "opt-lib", "stale-lib"}, {})
}
check(
    "loading: required-by comes from the dependencies, also through a `provides`",
    packages["libfoo"].required_by == ["app"] and packages["bash"].required_by == ["app"],
)
check(
    "loading: optional-for is kept apart",
    packages["opt-lib"].optional_for == ["app"] and packages["opt-lib"].required_by == [],
)
check(
    "loading: the orphans are the dependencies nothing needs, and only those",
    [n for n, p in sorted(packages.items()) if p.is_orphan] == ["stale-lib"],
)
check(
    "loading: explicit packages, AUR ones included",
    sorted(n for n, p in packages.items() if p.is_explicit) == ["app", "aurpkg", "bash"]
    and packages["aurpkg"].repo == "aur",
)
check(
    "loading: optional deps, provides, conflicts, replaces and the install date are kept",
    packages["app"].optdepends == "opt-lib: extra things, for some"
    and packages["app"].provides == "app-api=1"
    and packages["app"].conflicts == "app-git"
    and packages["app"].replaces == "old-app"
    and packages["app"].install_date == 1700000000,
)
check(
    "loading: an unreadable install date is 0, not an error", packages["aurpkg"].install_date == 0
)

# ---- the command that changes the install reason
real_cmd_exists = pk.cmd_exists
pk.cmd_exists = lambda cmd: cmd == "pkexec"
check(
    "reason command: explicit and dependency, with pkexec",
    pk.reason_command("foo", False) == "pkexec pacman -D --asexplicit foo"
    and pk.reason_command("foo", True) == "pkexec pacman -D --asdeps foo",
)
pk.cmd_exists = lambda cmd: False
check(
    "reason command: sudo -A when there is no pkexec",
    pk.reason_command("foo", True) == "sudo -A pacman -D --asdeps foo",
)
pk.cmd_exists = real_cmd_exists
check(
    "reason command: a name that must not reach a shell gives no command",
    pk.reason_command("a; rm -rf /", True) is None
    and pk.reason_command("--help", False) is None
    and pk.reason_command("", True) is None,
)

# ---- the pages
keys = [key for key, _label, _icon in pk.PAGES]
grouped = [key for _heading, group in pk.PAGE_GROUPS for key in group]
check(
    "sidebar groups: together they list every page once, in the order of the page table",
    grouped == keys,
)
check(
    "sidebar groups: Updates is a place to look, the four sources are together, "
    "Explicit and Orphans share a group that says how they are installed",
    dict(pk.PAGE_GROUPS)
    == {
        "BROWSE": ("all", "installed", "updates"),
        "INSTALLED FROM": ("pacman", "aur", "flatpak", "snap"),
        "INSTALLED AS": ("explicit", "orphans"),
    },
)

check.finish()
