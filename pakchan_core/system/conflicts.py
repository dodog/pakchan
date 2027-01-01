"""Which packages in a batch conflict with what is installed. Nothing here uses GTK."""

from ..model import Package
from .aur import aur_info
from .local_db import dep_name


def package_conflicts(pkg: Package, sync_full: dict) -> set[str]:
    """Bare package names this package declares in Conflicts=, from the synced pacman
    databases or the AUR list."""
    info = None
    if pkg.repo == "pacman":
        info = sync_full.get(pkg.name)
    elif pkg.repo == "aur":
        info = aur_info(pkg.name)
    if not info:
        return set()
    return {dep_name(c) for c in info.get("conflicts", "").split(",") if c.strip()}


def classify_batch_conflicts(sel: list, all_packages: list, sync_full: dict) -> tuple[list, list]:
    """Check each package about to be installed against its declared conflicts.

    Returns (resolved, unresolved), lists of (package, conflicting name):
    resolved: the batch removes the conflicting package too, so the install can go ahead;
    unresolved: it conflicts with an installed package that stays, which pacman would stop at."""
    installs = [p for p in sel if not p.installed]
    removals = {p.name for p in sel if p.marked_remove}
    installed_names = {p.name for p in all_packages if p.installed}
    resolved, unresolved = [], []
    for p in installs:
        for c in package_conflicts(p, sync_full):
            if c == p.name:
                continue  # a package can't conflict with itself
            if c in removals:
                resolved.append((p, c))
            elif c in installed_names:
                unresolved.append((p, c))
    return resolved, unresolved
