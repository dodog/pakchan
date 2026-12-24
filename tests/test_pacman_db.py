#!/usr/bin/env python3
"""The pacman databases read directly: the local one (installed packages) and the sync ones
(what the repositories offer). Fake databases in a temporary folder."""

import gzip
import io
import lzma
import tarfile
import tempfile
from pathlib import Path

from helpers import Checks, load_pakchan

check = Checks()
pk = load_pakchan()
folder = Path(tempfile.mkdtemp(prefix="pakchan-db-"))

FOO = """%NAME%
foo

%VERSION%
1.0-1

%DESC%
A foo that does things

%URL%
https://foo.example

%LICENSE%
MIT

%SIZE%
2048

%REASON%
1

%DEPENDS%
bar>=1
baz
"""

# ---- parse_desc and pkg_name_from_dir
fields = pk.parse_desc(FOO)
check(
    "desc: every %FIELD% block becomes a list of its lines",
    fields["name"] == ["foo"]
    and fields["depends"] == ["bar>=1", "baz"]
    and fields["desc"] == ["A foo that does things"]
    and set(fields) == {"name", "version", "desc", "url", "license", "size", "reason", "depends"},
)
check(
    "desc: text before the first field and blank lines are ignored",
    pk.parse_desc("stray\n\n%NAME%\n  x  \n\n") == {"name": ["x"]},
)
check(
    "name from a database folder: name-version-release",
    pk.pkg_name_from_dir("foo-1.0-1") == "foo"
    and pk.pkg_name_from_dir("lib-foo-bar-2:1.0-3") == "lib-foo-bar"
    and pk.pkg_name_from_dir("odd-1") == "odd"
    and pk.pkg_name_from_dir("plain") == "plain",
)

# ---- the local database
local = folder / "local"
(local / "foo-1.0-1").mkdir(parents=True)
(local / "foo-1.0-1" / "desc").write_text(FOO)
(local / "old-1.0-1").mkdir()
(local / "old-1.0-1" / "desc").write_text("%NAME%\nold\n\n%VERSION%\n1.0-1\n\n%REASON%\n1\n")
(local / "old-1.0-1" / "REASON").write_text("0\n")  # the older format wins
(local / "empty-1-1").mkdir()  # no desc: skipped
(local / "nameless-1-1").mkdir()
(local / "nameless-1-1" / "desc").write_text("%VERSION%\n1\n")  # no name: skipped
(local / "ALPM_DB_VERSION").write_text("9\n")
pk.PACMAN_LOCAL = local
db = pk.read_local_db()
check(
    "local db: a package with all its fields",
    db["foo"]
    == {
        "version": "1.0-1",
        "desc": "A foo that does things",
        "url": "https://foo.example",
        "license": "MIT",
        "depends": "bar>=1, baz",
        "size": "2048",
        "reason": "1",
        "installdate": "",
        "optdepends": "",
        "provides": "",
        "conflicts": "",
        "replaces": "",
    },
)
check(
    "local db: missing fields get their defaults, the REASON file wins over the desc",
    db["old"]
    == {
        "version": "1.0-1",
        "desc": "",
        "url": "",
        "license": "",
        "depends": "",
        "size": "",
        "reason": "0",
        "installdate": "",
        "optdepends": "",
        "provides": "",
        "conflicts": "",
        "replaces": "",
    },
)
check(
    "local db: folders without a desc or without a name are skipped",
    sorted(db) == ["foo", "old"],
)
pk.PACMAN_LOCAL = folder / "nowhere"
check("local db: no database folder -> nothing", pk.read_local_db() == {})

# A package folder can be in an odd state (here: `desc` is a folder; in real life a package that
# is removed while the list is read). One bad entry must not stop the whole list from loading.
local_odd = folder / "local_odd"
(local_odd / "good-1.0-1").mkdir(parents=True)
(local_odd / "good-1.0-1" / "desc").write_text("%NAME%\ngood\n\n%VERSION%\n1.0-1\n")
(local_odd / "odd-1.0-1" / "desc").mkdir(parents=True)
pk.PACMAN_LOCAL = local_odd
check(
    "local db: an entry that cannot be read is skipped, the rest loads",
    sorted(pk.read_local_db()) == ["good"],
)

# ---- the extra fields of the local database
local2 = folder / "local2"
(local2 / "full-2.0-1").mkdir(parents=True)
(local2 / "full-2.0-1" / "desc").write_text(
    "%NAME%\nfull\n\n%VERSION%\n2.0-1\n\n%INSTALLDATE%\n1700000000\n\n%DEPENDS%\nglibc\n\n"
    "%OPTDEPENDS%\nbash: for scripts, and more\nzsh\n\n%PROVIDES%\nlibfull.so=2-64\nfull-api=2\n\n"
    "%CONFLICTS%\nfull-git\n\n%REPLACES%\nold-full\n"
)
pk.PACMAN_LOCAL = local2
full_db = pk.read_local_db()["full"]
check(
    "local db: install date, optional dependencies (one per line), provides, conflicts, replaces",
    full_db["installdate"] == "1700000000"
    and full_db["optdepends"] == "bash: for scripts, and more\nzsh"
    and full_db["provides"] == "libfull.so=2-64, full-api=2"
    and full_db["conflicts"] == "full-git"
    and full_db["replaces"] == "old-full",
)

# ---- who needs whom


def entry(depends="", optdepends="", provides=""):
    return {"depends": depends, "optdepends": optdepends, "provides": provides}


rdb = {
    "glibc": entry(),
    "readline": entry("glibc"),
    "bash": entry("glibc>=2.38, readline", provides="sh"),
    "libfoo": entry(provides="libfoo.so=1-64"),
    "zsh": entry("glibc"),
    "app": entry("sh, libfoo.so=1-64", "zsh: a nicer shell, if you like\nbash-completion"),
    "selfish": entry("selfish-lib", provides="selfish-lib"),
    "lonely": entry(),
}
required, optional = pk.reverse_deps(rdb)
check(
    "who needs whom: dependencies, sorted, with version limits ignored",
    required["glibc"] == ["bash", "readline", "zsh"] and required["readline"] == ["bash"],
)
check(
    "who needs whom: a dependency met by a `provides` counts for the providing package",
    required["bash"] == ["app"] and required["libfoo"] == ["app"],
)
check(
    "who needs whom: optional dependencies are kept apart, the description is ignored",
    optional == {"zsh": ["app"]} and "zsh" not in required,
)
check(
    "who needs whom: a package never needs itself, and an unneeded one is in neither list",
    "selfish" not in required and "lonely" not in required and "lonely" not in optional,
)
check("who needs whom: an empty database gives empty answers", pk.reverse_deps({}) == ({}, {}))

# ---- the sync databases
sync = folder / "sync"
sync.mkdir()


def add(tar, name, text=None, directory=False):
    info = tarfile.TarInfo(name)
    if directory:
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        tar.addfile(info)
        return
    data = text.encode()
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


raw = io.BytesIO()
with tarfile.open(fileobj=raw, mode="w") as tar:
    add(
        tar,
        "foo-1.1-1/desc",
        "%NAME%\nfoo\n\n%VERSION%\n1.1-1\n\n%DESC%\nThe repo foo\n\n%URL%\nhttps://r.example\n\n"
        "%LICENSE%\nGPL\n\n%DEPENDS%\nglibc\n\n%CONFLICTS%\nfoo-git\nfoo-old<2\n\n"
        "%PROVIDES%\nlibfoo.so=1-64\n",
    )
    add(tar, "bar-2.0-1/desc", "%NAME%\nbar\n\n%VERSION%\n2.0-1\n")
    add(tar, "dironly-2.0-1", directory=True)  # only listed, no desc inside
    add(tar, "dironly-2.0-1/depends", "%DEPENDS%\nglibc\n")
    add(tar, "multi-part-name-1:2.0-3", directory=True)
(sync / "core.db").write_bytes(gzip.compress(raw.getvalue()))
pk.PACMAN_SYNC = sync
names, full, ok = pk.read_sync_db()
check(
    "sync db: names come from the desc files and from folders that only list a package",
    ok is True and names == {"foo", "bar", "dironly", "multi-part-name"},
)
check(
    "sync db: a package with all its fields, conflicts and provides as comma lists",
    full["foo"]
    == {
        "version": "1.1-1",
        "desc": "The repo foo",
        "url": "https://r.example",
        "license": "GPL",
        "depends": "glibc",
        "conflicts": "foo-git, foo-old<2",
        "provides": "libfoo.so=1-64",
    },
)
check(
    "sync db: only packages with a desc have full details",
    sorted(full) == ["bar", "foo"] and full["bar"]["conflicts"] == "",
)

# ---- several repositories: pacman.conf order, other compressions, a database we cannot read
# A package that is in two repositories comes from the first one in pacman.conf (as with pacman
# itself), whatever order the files are listed in. A repository whose database cannot be read
# must not make its packages look like AUR ones: pacman is asked for their names instead.
raw = io.BytesIO()
with tarfile.open(fileobj=raw, mode="w") as tar:
    add(tar, "foo-9.9-1/desc", "%NAME%\nfoo\n\n%VERSION%\n9.9-1\n")
    add(tar, "onlyextra-1.0-1/desc", "%NAME%\nonlyextra\n\n%VERSION%\n1.0-1\n")
(sync / "extra.db").write_bytes(lzma.compress(raw.getvalue()))  # xz, not gzip
(sync / "zstrepo.db").write_bytes(b"a database this Python cannot read")

real_run = pk.run
conf_order = "extra core zstrepo"
asked = []


def fake_run(cmd, timeout=30):
    asked.append(cmd)
    if cmd == ["pacman-conf", "--repo-list"]:
        return conf_order.replace(" ", "\n"), "", 0
    if cmd == ["pacman", "-Slq", "zstrepo"]:
        return "zstpkg\nzstpkg2", "", 0
    return real_run(cmd, timeout)


pk.run = fake_run
names, full, ok = pk.read_sync_db()
check(
    "sync db: an xz-compressed database is read too",
    "onlyextra" in names and full["onlyextra"]["version"] == "1.0-1",
)
check(
    "sync db: a package in two repositories comes from the first in pacman.conf (extra, not core)",
    full["foo"]["version"] == "9.9-1",
)
conf_order = "core extra zstrepo"
names, full, ok = pk.read_sync_db()
check("... and with the order the other way round, from core", full["foo"]["version"] == "1.1-1")
check(
    "sync db: the packages of a database that cannot be read are listed by pacman",
    {"zstpkg", "zstpkg2"} <= names and ok is True,
)
check(
    "... and the readable repositories are not asked again",
    ["pacman", "-Slq", "core"] not in asked and ["pacman", "-Slq", "extra"] not in asked,
)
real_conf = ["pacman-conf", "--repo-list"]


def no_conf(cmd, timeout=30):
    if cmd == real_conf:
        return "", "not found: pacman-conf", 127
    return fake_run(cmd, timeout)


pk.run = no_conf
names, full, ok = pk.read_sync_db()
check(
    "sync db: without pacman-conf every database is still read",
    {"foo", "bar", "onlyextra", "zstpkg"} <= names and ok is True,
)
pk.run = real_run

check.finish()
