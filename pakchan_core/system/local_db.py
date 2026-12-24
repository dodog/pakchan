"""Reading the pacman local and sync databases directly."""

import re
import tarfile
import zlib
from pathlib import Path

from ..util import dbg, run

PACMAN_LOCAL = Path("/var/lib/pacman/local")

PACMAN_SYNC = Path("/var/lib/pacman/sync")

# A damaged or truncated database file: bad tar, bad gzip, short read, unreadable file
_DB_ERRORS = (OSError, EOFError, tarfile.TarError, zlib.error)


def parse_desc(text: str) -> dict[str, list[str]]:
    """The %FIELD% blocks of a pacman desc file as {field: [lines]}."""
    fields: dict[str, list[str]] = {}
    cur = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("%") and line.endswith("%"):
            cur = line[1:-1].lower()
            fields[cur] = []
        elif line and cur is not None:
            fields[cur].append(line)
    return fields


def pkg_name_from_dir(dirname: str) -> str:
    """The package name from a database folder called name-version-release."""
    parts = dirname.rsplit("-", 2)
    return parts[0] if len(parts) >= 2 else dirname


def _basic_info(fields: dict[str, list[str]]) -> dict:
    """What a local and a sync database entry have in common."""
    return {
        "version": " ".join(fields.get("version", ["?"])),
        "desc": " ".join(fields.get("desc", [""])),
        "url": " ".join(fields.get("url", [""])),
        "license": " ".join(fields.get("license", [""])),
        "depends": ", ".join(fields.get("depends", [])),
    }


def read_local_db() -> dict:
    """Read /var/lib/pacman/local/*/desc — pure Python, no subprocess."""
    pkgs: dict = {}
    if not PACMAN_LOCAL.exists():
        return pkgs
    for pkg_dir in PACMAN_LOCAL.iterdir():
        try:
            text = (pkg_dir / "desc").read_text(errors="replace")
        except OSError:  # no desc file, not readable, or the package was removed just now
            continue
        fields = parse_desc(text)
        name = " ".join(fields.get("name", []))
        if not name:
            continue
        reason = " ".join(fields.get("reason", ["0"]))
        # Check REASON file (older pacman format)
        reason_file = pkg_dir / "REASON"
        if reason_file.exists():
            try:
                reason = reason_file.read_text().strip()
            except (OSError, ValueError) as e:
                dbg(f"[pacman] could not read {reason_file}: {e}")
        pkgs[name] = {
            **_basic_info(fields),
            "size": " ".join(fields.get("size", [""])),
            "reason": reason,
            "installdate": " ".join(fields.get("installdate", [""])),
            # an optional dependency is "name: reason", and the reason may hold commas
            "optdepends": "\n".join(fields.get("optdepends", [])),
            "provides": ", ".join(fields.get("provides", [])),
            "conflicts": ", ".join(fields.get("conflicts", [])),
            "replaces": ", ".join(fields.get("replaces", [])),
        }
    return pkgs


def _dep_name(entry: str) -> str:
    """The name in a dependency such as 'glibc>=2.38' or 'libfoo.so=1-64'."""
    return re.split(r"[<>=]", entry, maxsplit=1)[0].strip()


def reverse_deps(local_db: dict) -> tuple[dict, dict]:
    """Who needs whom among the installed packages, from what read_local_db returned.

    Returns ({package: [packages that depend on it]}, {package: [packages that list it as an
    optional dependency]}), each list sorted. A dependency can be met by a package that
    `provides` it, so the providers count as needed too. Version limits are not compared.
    """
    providers: dict[str, set[str]] = {}
    for name, info in local_db.items():
        providers.setdefault(name, set()).add(name)
        for entry in info.get("provides", "").split(","):
            if provided := _dep_name(entry):
                providers.setdefault(provided, set()).add(name)
    required: dict[str, set[str]] = {}
    optional: dict[str, set[str]] = {}
    for name, info in local_db.items():
        for entry in info.get("depends", "").split(","):
            for target in providers.get(_dep_name(entry), ()):
                if target != name:
                    required.setdefault(target, set()).add(name)
        for line in info.get("optdepends", "").splitlines():
            for target in providers.get(_dep_name(line.split(":", 1)[0]), ()):
                if target != name:
                    optional.setdefault(target, set()).add(name)
    return (
        {k: sorted(v) for k, v in required.items()},
        {k: sorted(v) for k, v in optional.items()},
    )


def _repo_order() -> list[str]:
    """The repositories in pacman.conf order. A package that is in more than one is taken from
    the first, as pacman does."""
    out, _, rc = run(["pacman-conf", "--repo-list"], timeout=5)
    return out.split() if rc == 0 else []


def _read_one_sync_db(db_path: Path, names: set, full: dict) -> None:
    """Add the packages of one sync database to `names` and `full` (a name already in `full`
    came from an earlier repository and stays). Raises _DB_ERRORS if the file cannot be read."""
    with tarfile.open(db_path, "r:*") as tf:  # gzip, bzip2, xz (and zstd on new Pythons)
        for member in tf.getmembers():
            if member.isfile() and member.name.endswith("/desc"):
                try:
                    member_file = tf.extractfile(member)
                    if member_file is None:
                        continue
                    text = member_file.read().decode("utf-8", "replace")
                except _DB_ERRORS:
                    continue
                fields = parse_desc(text)
                name = " ".join(fields.get("name", []))
                if not name:
                    continue
                names.add(name)
                full.setdefault(
                    name,
                    {
                        **_basic_info(fields),
                        "conflicts": ", ".join(fields.get("conflicts", [])),
                        "provides": ", ".join(fields.get("provides", [])),
                    },
                )
            else:
                # Directory-only db entries still get recorded for repo classification
                folder = member.name.split("/")[0]
                if folder:
                    names.add(pkg_name_from_dir(folder))


def read_sync_db() -> tuple[set, dict, bool]:
    """Read pacman's sync databases directly"""
    names: set[str] = set()
    full: dict[str, dict] = {}
    db_files = list(PACMAN_SYNC.glob("*.db")) if PACMAN_SYNC.exists() else []

    if db_files:
        order = _repo_order()
        db_files.sort(
            key=lambda p: (order.index(p.stem) if p.stem in order else len(order), p.stem)
        )
        unreadable = []
        for db_path in db_files:
            try:
                _read_one_sync_db(db_path, names, full)
            except _DB_ERRORS as e:
                dbg(f"[pacman] could not read the sync database {db_path.name}: {e}")
                unreadable.append(db_path.stem)
        # A repository we cannot read (say, a compression this Python lacks) must not make its
        # packages look like AUR ones: pacman itself can list their names.
        for repo in unreadable:
            out, _, rc = run(["pacman", "-Slq", repo], timeout=12)
            if rc == 0:
                names.update(out.splitlines())
        if names:
            return names, full, True

    # Fallback: subprocess (names only)
    out, _, rc = run(["pacman", "-Slq"], timeout=12)
    if rc == 0 and out:
        return set(out.splitlines()), {}, True
    return set(), {}, False
