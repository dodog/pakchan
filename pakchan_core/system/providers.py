"""Which dependencies pacman would have to ask about: "provider" questions.

A dependency such as `java-runtime` is not a package. Several packages can provide it, and when
nothing installed does and no package carries that very name, pacman has to choose one. With
`--noconfirm` it takes the first without saying so. This finds those cases beforehand from the
synced databases, so the window can show them. Nothing here runs pacman or uses GTK.

Version limits (`foo>=2`) are ignored, as in the "Required by" calculation, and so are
dependencies of packages that pacman reaches only through an earlier provider.
"""

import re


def _dep_name(entry: str) -> str:
    """The name in a dependency such as 'glibc>=2.38' or 'libfoo.so=1-64'."""
    return re.split(r"[<>=]", entry, maxsplit=1)[0].strip()


def provider_index(sync_full: dict) -> dict[str, list[str]]:
    """{virtual name: the repository packages that provide it}, not counting a package that is
    merely providing its own name. Build it once per package list and reuse it."""
    index: dict[str, list[str]] = {}
    for name, info in sync_full.items():
        for entry in info.get("provides", "").split(","):
            provided = _dep_name(entry)
            if provided and provided != name:
                index.setdefault(provided, []).append(name)
    return index


def satisfied_names(installed: list) -> set[str]:
    """Everything the installed packages already supply: their names and what they provide.

    installed: pairs (name, provides) where provides is the comma separated `provides` text."""
    have: set[str] = set()
    for name, provides in installed:
        have.add(name)
        have.update(p for p in (_dep_name(e) for e in (provides or "").split(",")) if p)
    return have


def provider_choices(
    names: list, sync_full: dict, satisfied: set, index: dict, items: list | None = None
) -> list[dict]:
    """The dependencies of what is about to be installed that have more than one provider.

    names: the packages chosen for installation. items: [(name, version), ...], the whole
    transaction from the dry run, if there is one; it tells which provider pacman would take.
    satisfied: satisfied_names of the installed packages. index: provider_index(sync_full).

    Returns [{"dep", "needed_by", "providers", "default"}]: the providers are the repository
    packages, the default one first (None when there was no dry run to tell; with a dry run,
    a dependency none of whose providers is in the transaction is left out, as something else
    met it); a dependency asked about once is listed once, under the first package that needs it.
    """
    chosen = set(names)
    in_transaction = {n for n, _v in items or ()}
    wanted = list(dict.fromkeys([*names, *(n for n, _v in items or ())]))
    found: list[dict] = []
    seen: set[str] = set()
    for name in wanted:
        for entry in sync_full.get(name, {}).get("depends", "").split(","):
            dep = _dep_name(entry)
            if not dep or dep in seen or dep in satisfied or dep in sync_full:
                continue  # met already, or a package of that name: pacman takes it unasked
            providers = index.get(dep, [])
            if len(providers) < 2 or chosen & set(providers):
                continue  # one possible provider, or the user chose one of them already
            default = next((p for p in providers if p in in_transaction), None)
            if items is not None and default is None:
                continue  # the dry run took none of them: something else met the dependency
            seen.add(dep)
            ordered = sorted(providers)
            if default:
                ordered.remove(default)
                ordered.insert(0, default)
            found.append({"dep": dep, "needed_by": name, "providers": ordered, "default": default})
    return found
