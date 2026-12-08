#!/usr/bin/env python3
"""The pacman databases read directly: the local one (installed packages) and the sync ones
(what the repositories offer). Fake databases in a temporary folder."""

import gzip
import io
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
    },
)
check(
    "local db: folders without a desc or without a name are skipped",
    sorted(db) == ["foo", "old"],
)
pk.PACMAN_LOCAL = folder / "nowhere"
check("local db: no database folder -> nothing", pk.read_local_db() == {})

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

check.finish()
