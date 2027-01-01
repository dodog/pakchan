#!/usr/bin/env python3
"""The checks on a batch before it runs, none of which needs a window:

- dep_name: the name in a dependency such as 'glibc>=2.38'
- package_conflicts / classify_batch_conflicts: an install that conflicts with an installed package
- needed_lines: the packages pacman pulls in beyond the selection, and who needs them
"""

from helpers import Checks, load_pakchan

pk = load_pakchan()
check = Checks()


def pkg(name, repo="pacman", installed=True, version="1.0", marked_remove=False):
    p = pk.Package(
        name=name,
        version=version if installed else "",
        new_version="" if installed else version,
        description="",
        repo=repo,
        installed=installed,
    )
    p.marked_remove = marked_remove
    return p


# ---- dep_name
for entry, expected in [
    ("glibc>=2.38", "glibc"),
    ("libfoo.so=1-64", "libfoo.so"),
    ("plain", "plain"),
    ("a<b", "a"),
    ("  spaced >=1 ", "spaced"),
    ("", ""),
]:
    check(f"dep_name({entry!r}) is {expected!r}", pk.dep_name(entry) == expected)

# ---- package_conflicts
SYNC = {
    "foo": {"conflicts": "bar, baz>=2"},
    "noconflicts": {"conflicts": ""},
    "selfish": {"conflicts": "selfish"},
}
check(
    "a pacman package: the names in its Conflicts, without versions",
    pk.package_conflicts(pkg("foo", installed=False), SYNC) == {"bar", "baz"},
)
check(
    "a package with an empty Conflicts has none",
    pk.package_conflicts(pkg("noconflicts"), SYNC) == set(),
)
check(
    "a package the databases do not know has none",
    pk.package_conflicts(pkg("unknown"), SYNC) == set(),
)
real_aur_info = pk.aur_info
pk.aur_info = lambda name: {"conflicts": "old-thing=1.0, other"} if name == "aurpkg" else None
check(
    "an AUR package: from the AUR list",
    pk.package_conflicts(pkg("aurpkg", repo="aur", installed=False), SYNC)
    == {"old-thing", "other"},
)
check(
    "an AUR package that is not in the list has none",
    pk.package_conflicts(pkg("gone", repo="aur", installed=False), SYNC) == set(),
)
check(
    "a Flatpak has no conflicts to check",
    pk.package_conflicts(pkg("org.x.App", repo="flatpak", installed=False), SYNC) == set(),
)

# ---- classify_batch_conflicts
foo = pkg("foo", installed=False)
bar = pkg("bar")  # installed
everything = [bar, pkg("zzz")]
resolved, unresolved = pk.classify_batch_conflicts([foo], everything, SYNC)
check(
    "installing foo, which conflicts with the installed bar: unresolved",
    resolved == [] and unresolved == [(foo, "bar")],
)
bar_removed = pkg("bar", marked_remove=True)
resolved, unresolved = pk.classify_batch_conflicts([foo, bar_removed], [bar_removed], SYNC)
check(
    "... but when bar is removed in the same batch: resolved",
    resolved == [(foo, "bar")] and unresolved == [],
)
resolved, unresolved = pk.classify_batch_conflicts([foo], [pkg("zzz")], SYNC)
check(
    "a conflicting package that is not installed is no problem",
    resolved == [] and unresolved == [],
)
resolved, unresolved = pk.classify_batch_conflicts([pkg("selfish", installed=False)], [], SYNC)
check("a package cannot conflict with itself", resolved == [] and unresolved == [])
updating = pkg("foo")  # installed: an update, not an install
resolved, unresolved = pk.classify_batch_conflicts([updating], everything, SYNC)
check("an update is not checked for conflicts", resolved == [] and unresolved == [])
pk.aur_info = real_aur_info

# ---- needed_lines
SYNC_DEPS = {"foo": {"depends": "libx>=2.0, newdep, other"}}
installed = [pkg("libx", version="1.0")]
selection = [pkg("foo", installed=False)]
items = [("foo", "1.2"), ("libx", "2.0"), ("newdep", "3.1"), ("unrelated", "9")]
lines = pk.needed_lines(selection, items, installed, SYNC_DEPS)
check(
    "needed lines: the selection itself is left out, an update shows old and new version "
    "and who asks for it with which version",
    "libx 1.0 \u2192 2.0 \u2014 needed by foo: libx>=2.0" in lines
    and all(not text.startswith("foo ") for text in lines),
)
check(
    "needed lines: a new dependency says so; the version is left out of 'needed by' when it asks for none",
    "newdep 3.1 (new) \u2014 needed by foo" in lines,
)
check(
    "needed lines: a package nobody in the selection asks for has no 'needed by'",
    "unrelated 9 (new)" in lines,
)
check(
    "needed lines: no dry run result gives no lines",
    pk.needed_lines(selection, None, installed, SYNC_DEPS) == [],
)
removing = [pkg("foo", marked_remove=True)]
check(
    "needed lines: a package that is being removed does not count as asking for anything",
    all("needed by" not in text for text in pk.needed_lines(removing, items, installed, SYNC_DEPS)),
)

check.finish()
