"""Reading the pacman local and sync databases directly."""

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
        desc_file = pkg_dir / "desc"
        if not desc_file.exists():
            continue
        try:
            text = desc_file.read_text(errors="replace")
        except PermissionError:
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
        }
    return pkgs


def read_sync_db() -> tuple[set, dict, bool]:
    """Read pacman's sync databases directly"""
    names: set[str] = set()
    full: dict[str, dict] = {}
    db_files = list(PACMAN_SYNC.glob("*.db")) if PACMAN_SYNC.exists() else []

    if db_files:
        for db_path in db_files:
            try:
                with tarfile.open(db_path, "r:gz") as tf:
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
                            full[name] = {
                                **_basic_info(fields),
                                "conflicts": ", ".join(fields.get("conflicts", [])),
                                "provides": ", ".join(fields.get("provides", [])),
                            }
                        else:
                            # Directory-only db entries still get recorded for repo classification
                            folder = member.name.split("/")[0]
                            if folder:
                                names.add(pkg_name_from_dir(folder))
            except _DB_ERRORS as e:
                dbg(f"[pacman] could not read a sync database: {e}")
        if names:
            return names, full, True

    # Fallback: subprocess (names only)
    out, _, rc = run(["pacman", "-Slq"], timeout=12)
    if rc == 0 and out:
        return set(out.splitlines()), {}, True
    return set(), {}, False
