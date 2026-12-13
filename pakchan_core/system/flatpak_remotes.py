"""Flatpak has two installations: for all users (system) and for one user. Remotes live in either.

`flatpak install flathub app` with no `--system`/`--user` asks "Which do you want to use?" when the
remote is set up in both, and `-y` does not answer that. So the installation is always named, and
the user is asked here (in the window) when it is really ambiguous.
"""

import re

from ..util import cmd_exists, run

SCOPES = ("system", "user")


def parse_flatpak_remotes(out: str) -> dict[str, set[str]]:
    """`flatpak remotes --columns=name,options` -> {remote: the installations it is set up in}."""
    remotes: dict[str, set[str]] = {}
    for line in out.splitlines():
        name, *options = re.split(r"[\s,]+", line.strip())
        if not name or (name == "Name" and "Options" in options):  # blank line, or the header
            continue
        scopes = {o for o in options if o in SCOPES}
        if scopes:
            remotes.setdefault(name, set()).update(scopes)
    return remotes


def flatpak_remote_scopes() -> dict[str, set[str]]:
    """Where each remote is set up; empty when Flatpak is missing or cannot be asked."""
    if not cmd_exists("flatpak"):
        return {}
    out, _, rc = run(["flatpak", "remotes", "--columns=name,options"], timeout=8)
    return parse_flatpak_remotes(out) if rc == 0 else {}


def parse_remote_urls(out: str) -> set[str]:
    """`flatpak remotes --columns=url` -> the addresses, without a trailing slash."""
    return {ln.strip().rstrip("/") for ln in out.splitlines() if ln.strip()}


def flatpak_remote_urls() -> set[str]:
    """The addresses of the remotes that are set up; empty when Flatpak cannot be asked."""
    if not cmd_exists("flatpak"):
        return set()
    out, _, rc = run(["flatpak", "remotes", "--columns=url"], timeout=8)
    return parse_remote_urls(out) if rc == 0 else set()


def resolve_install_scopes(
    remotes: list[str], known: dict[str, set[str]], preference: str
) -> tuple[dict[str, str], list[str]]:
    """Where new apps from each remote go, and which remotes still need an answer.

    A remote set up in one installation is not ambiguous. In both, the preference decides
    ("system" or "user"); "ask" leaves the remote for the window to ask about. A remote that is
    not found at all gets "" and the command is left as it was (Flatpak will say what is wrong).
    """
    chosen: dict[str, str] = {}
    ask: list[str] = []
    for remote in remotes:
        where = known.get(remote, set())
        if len(where) == 1:
            chosen[remote] = next(iter(where))
        elif len(where) > 1 and preference in SCOPES:
            chosen[remote] = preference
        elif len(where) > 1:
            ask.append(remote)
        else:
            chosen[remote] = ""
    return chosen, ask
