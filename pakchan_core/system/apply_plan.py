"""Turning the selected packages into the shell command that installs, updates or removes them.

Everything here is plain data in, text out: nothing is run and there is no GTK. The window
(ui/apply.py) shows the result and runs it in a terminal.
"""

import shlex
from dataclasses import dataclass, field

from ..util import aur_helper, cmd_exists, is_safe_ident
from .flatpak_file import flatpak_file_kind
from .flatpak_remotes import SCOPES
from .local_file import is_pkg_file
from .updates import pacman_apply_command


def unsafe_packages(sel: list) -> list:
    """Packages whose name (or Flatpak remote) must never reach a shell command."""
    return [
        p
        for p in sel
        if not is_safe_ident(p.name)
        or (p.repo == "flatpak" and p.remote and not is_safe_ident(p.remote))
    ]


@dataclass
class Groups:
    """The selection sorted by what has to happen to each package. Names are shell-quoted."""

    pacman: list[str] = field(default_factory=list)
    aur: list[str] = field(default_factory=list)
    snap: list[str] = field(default_factory=list)
    flatpak_update: list[str] = field(default_factory=list)
    # quoted app id -> "system" or "user", for the installed Flatpaks that are updated or removed
    flatpak_installation: dict[str, str] = field(default_factory=dict)
    flatpak_new: dict[str, list[str]] = field(default_factory=dict)  # remote -> names
    remove_early: list[str] = field(default_factory=list)  # pacman/AUR, settles a conflict
    remove_late: list[str] = field(default_factory=list)  # pacman/AUR, everything else
    remove_flatpak: list[str] = field(default_factory=list)
    remove_snap: list[str] = field(default_factory=list)

    @property
    def installs(self) -> bool:
        """Anything is installed or updated (not only removed)."""
        return bool(self.pacman or self.aur or self.snap or self.flatpak_update or self.flatpak_new)

    @property
    def removes(self) -> bool:
        return bool(
            self.remove_early or self.remove_late or self.remove_flatpak or self.remove_snap
        )


def group_selection(sel: list, early_removal_names: set) -> Groups:
    """Sort the packages by what has to be done.

    `early_removal_names` are packages that must go before anything is installed, because they
    conflict with something that is being installed.
    """
    g = Groups()
    for p in sel:
        name = shlex.quote(p.name)
        if p.repo == "flatpak":
            if p.installation in SCOPES:
                g.flatpak_installation[name] = p.installation
            # Flatpak update vs. install use different commands
            if not p.installed:
                g.flatpak_new.setdefault(p.remote or "flathub", []).append(name)
            if p.marked_remove:
                g.remove_flatpak.append(name)
            elif p.installed:
                g.flatpak_update.append(name)
        elif p.repo in ("pacman", "aur"):
            if not p.marked_remove:
                (g.pacman if p.repo == "pacman" else g.aur).append(name)
            elif p.name in early_removal_names:
                g.remove_early.append(name)
            else:
                g.remove_late.append(name)
        elif p.repo == "snap":
            (g.remove_snap if p.marked_remove else g.snap).append(name)
    return g


def _flatpak_commands(verb: str, names: list[str], g: Groups) -> list[str]:
    """One command per installation the apps live in; apps of unknown installation come last."""
    cmds = []
    for scope in (*SCOPES, ""):
        group = [n for n in names if g.flatpak_installation.get(n, "") == scope]
        if group:
            flag = f" --{scope}" if scope else ""
            cmds.append(f"flatpak {verb} -y{flag} {' '.join(group)}")
    return cmds


def build_commands(
    g: Groups, sel: list, all_packages: list, install_scope: dict[str, str] | None = None
) -> list[str]:
    """The commands to run, in order. build_runner joins them with &&.

    `install_scope` says where the new Flatpaks of each remote go ("system" or "user").
    """
    # A single pkexec call needs no separate SUDO_ASKPASS setup
    root = "pkexec" if cmd_exists("pkexec") else "sudo -A"
    cmds = []
    # Conflict-resolving removals run first (removals do not need an AUR helper)
    if g.remove_early:
        cmds.append(f"{root} pacman -Rns --noconfirm {' '.join(g.remove_early)}")
    if g.pacman:
        pacman_cmd = pacman_apply_command(root, sel, all_packages)
        if pacman_cmd:
            cmds.append(pacman_cmd)
    if g.aur:
        # The window refuses AUR packages when there is no helper; "paru" is only a placeholder
        helper = aur_helper() or "paru"
        cmds.append(f"{helper} -S --noconfirm {' '.join(g.aur)}")
    if g.flatpak_update:
        cmds += _flatpak_commands("update", g.flatpak_update, g)
    for remote, ids in g.flatpak_new.items():
        scope = (install_scope or {}).get(remote, "")
        flag = f" --{scope}" if scope in SCOPES else ""
        cmds.append(f"flatpak install -y{flag} {shlex.quote(remote)} {' '.join(ids)}")
    if g.snap:
        cmds.append(f"{root} snap refresh {' '.join(g.snap)}")
    # Everything else settles after installs/updates, same as pacman's own -Syu order
    if g.remove_late:
        cmds.append(f"{root} pacman -Rns --noconfirm {' '.join(g.remove_late)}")
    if g.remove_flatpak:
        cmds += _flatpak_commands("uninstall", g.remove_flatpak, g)
    if g.remove_snap:
        cmds.append(f"{root} snap remove {' '.join(g.remove_snap)}")
    return cmds


def askpass_env_prefix(askpass_path: str | None, uses_aur: bool) -> str:
    """Shell code that sets up privilege prompts for the command; AUR builds get no terminal."""
    prefix = f"export SUDO_ASKPASS={shlex.quote(askpass_path)}; " if askpass_path else ""
    if uses_aur:
        # Don't let a stray git fetch hang waiting for credentials
        prefix += "export GIT_TERMINAL_PROMPT=0; "
        prefix += "unset GPG_TTY; "
    return prefix


def build_runner(cmds: list[str], env_prefix: str) -> str:
    """The script that is run in the terminal: shows the command, runs it, reports the status."""
    full = " && ".join(cmds)
    # Capture the real exit status so it survives the echo/Done lines
    return (
        f"printf '\\033[1m$ %s\\033[0m\\n' {shlex.quote(full)}; "
        f"{env_prefix}{full}; status=$?; echo; "
        f'echo "[pakchan] Done."; exit $status'
    )


def reason_command(name: str, as_dep: bool) -> str | None:
    """The command that marks an installed package as a dependency or as explicitly installed
    (`pacman -D`); None if the name must not reach a shell."""
    if not is_safe_ident(name):
        return None
    root = "pkexec" if cmd_exists("pkexec") else "sudo -A"
    flag = "--asdeps" if as_dep else "--asexplicit"
    return f"{root} pacman -D {flag} {shlex.quote(name)}"


def _root_cmd() -> str:
    return "pkexec" if cmd_exists("pkexec") else "sudo -A"


def file_install_command(path: str) -> str | None:
    """`pacman -U` for one package file; None unless it is an absolute path to a *.pkg.tar.* file."""
    if not path.startswith("/") or not is_pkg_file(path):
        return None
    return f"{_root_cmd()} pacman -U --noconfirm -- {shlex.quote(path)}"


def flatpak_file_command(path: str, kind: str, scope: str) -> str | None:
    """Install a .flatpakref (kind "ref") or a .flatpak bundle (kind "bundle") for "system" or
    "user". None unless the path is absolute, really is that kind of file, and the scope is
    known. A system install runs through pkexec: when started from a program, Flatpak itself
    is refused the remote setup (ConfigureRemote) that installing from a file needs."""
    if (
        not path.startswith("/")
        or scope not in SCOPES
        or kind not in ("ref", "bundle")
        or flatpak_file_kind(path) != kind
    ):
        return None
    option = "--from" if kind == "ref" else "--bundle"
    root = f"{_root_cmd()} " if scope == "system" else ""
    return f"{root}flatpak install -y --{scope} {option} {shlex.quote(path)}"


def provider_command(names: list) -> str | None:
    """Install the providers the user picked, as dependencies, before the packages that need
    them: pacman then finds the dependency met and has nothing to ask. None if there are none
    or a name must not reach a shell."""
    if not names or not all(is_safe_ident(n) for n in names):
        return None
    quoted = " ".join(shlex.quote(n) for n in names)
    return f"{_root_cmd()} pacman -S --asdeps --noconfirm {quoted}"


def refresh_command() -> str:
    """Download the package databases. Nothing is installed or upgraded by this."""
    return f"{_root_cmd()} pacman -Sy"


def progress_verb(g: Groups) -> str:
    """What the progress line says: Removing if the selection only removes, else Updating."""
    return "Removing" if g.removes and not g.installs else "Updating"
