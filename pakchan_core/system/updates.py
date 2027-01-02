"""Finding pending updates (pacman, AUR, Flatpak), applying them, and previewing a removal."""

import logging
import os
import re
import shlex
from concurrent.futures import ThreadPoolExecutor

from ..config import get_setting
from ..i18n import _
from ..util import cmd_exists, run, run_group
from .local_db import dep_name

log = logging.getLogger("pakchan.remove-preview")
upd_log = logging.getLogger("pakchan.updates")
install_log = logging.getLogger("pakchan.install-preview")


def updates_from_versions(avail: dict, installed: dict, stop_at_first: bool = False) -> dict:
    if not cmd_exists("vercmp"):
        return {}
    result: dict[str, str] = {}
    for name, cur in installed.items():
        new = avail.get(name)
        if not new or new == "?" or not cur or new == cur:
            continue  # identical strings can never be an update
        out, _, rc = run(["vercmp", new, cur], timeout=5)
        try:
            if rc == 0 and int(out.strip()) > 0:
                result[name] = new
                if stop_at_first:
                    break
        except ValueError:
            pass
    return result


def _parse_update_lines(out: str) -> dict:
    """'name old -> new' lines (checkupdates, yay/paru -Qua)."""
    result: dict[str, str] = {}
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 4:
            result[p[0]] = p[3]
    return result


def _parse_flatpak_updates(out: str) -> dict:
    result: dict[str, str] = {}
    for line in out.splitlines():
        p = line.split()
        if p and "." in p[0]:
            result[p[0]] = p[1] if len(p) > 1 else "latest"
    return result


_FLATPAK_LS_UPDATES = ["flatpak", "remote-ls", "--updates", "--columns=application,version"]
_FLATPAK_LS_UPDATES_CACHED = [*_FLATPAK_LS_UPDATES[:3], "--cached", *_FLATPAK_LS_UPDATES[3:]]


def pending_flatpak_updates_cached() -> dict:
    """Flatpak updates according to the local cache (no network, may be stale)."""
    out, _, rc = run_group(_FLATPAK_LS_UPDATES_CACHED, timeout=8)
    return _parse_flatpak_updates(out) if rc == 0 else {}


# Online checks
def _pending_pacman_updates_online() -> dict | None:
    """checkupdates syncs a private copy of the databases from the mirrors."""
    if not cmd_exists("checkupdates"):
        return None
    out, _, rc = run_group(["checkupdates"], timeout=40)
    if rc == 0 and out:
        return _parse_update_lines(out)
    if rc == 2 and not out:  # checkupdates: "no updates available"
        return {}
    return None


def _pending_aur_updates_online(helper: str) -> dict | None:
    """The AUR updates online; yay and paru need different flags."""
    cmd = ["yay", "-Qua", "--aur"] if helper == "yay" else [helper, "-Qua"]
    out, err, rc = run_group(cmd, timeout=45)
    if rc == 0:
        return _parse_update_lines(out)
    if rc == 1 and not out and not err:  # pacman convention: nothing to update
        return {}
    return None


def _pending_flatpak_updates_online() -> dict | None:
    if not cmd_exists("flatpak"):
        return None
    out, _, rc = run_group(_FLATPAK_LS_UPDATES, timeout=20)
    return _parse_flatpak_updates(out) if rc == 0 else None


def check_updates_online(aur_helper: str | None) -> dict:
    """Run the online checks in parallel. {"pacman"|"aur"|"flatpak": dict | None}."""
    jobs = {"pacman": _pending_pacman_updates_online}
    if aur_helper and get_setting("source_aur"):
        jobs["aur"] = lambda: _pending_aur_updates_online(aur_helper)
    if cmd_exists("flatpak") and get_setting("source_flatpak"):
        jobs["flatpak"] = _pending_flatpak_updates_online

    def _safe(fn):
        try:
            return fn()
        except Exception:  # noqa: BLE001 - pool job boundary: None means "check failed"
            upd_log.exception("an online update check crashed")
            return None

    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        futs = {k: ex.submit(_safe, fn) for k, fn in jobs.items()}
        return {k: f.result() for k, f in futs.items()}


def apply_updates(pkgs: list, results: dict) -> tuple:
    """Merge online results into the package list.
    Returns (number of packages whose update info changed, names of failed checks)."""
    changed, failed = 0, []
    for repo, mapping in results.items():
        if mapping is None:
            failed.append(repo)
            continue
        for p in pkgs:
            if p.repo != repo or not p.installed:
                continue
            new = mapping.get(p.name, "")
            if new != p.new_version:
                p.new_version = new
                changed += 1
    return changed, failed


def installed_flatpak_versions() -> dict:
    """{app id: version} of the installed Flatpak apps, from one `flatpak list`. An app that
    declares no version (many do not) shows its branch instead, for example "stable"."""
    out, _, rc = run(
        ["flatpak", "list", "--app", "--columns=application,version,branch"], timeout=20
    )
    result: dict[str, str] = {}
    if rc == 0 and out:
        for line in out.splitlines():
            # Tab separated when not on a terminal; an empty version is an empty field, so
            # splitting on any whitespace would shift the branch into the version column
            parts = [p.strip() for p in line.split("\t")]
            if len(parts) < 3 or "." not in parts[0]:
                continue
            app_id, version, branch = parts[:3]
            if version or branch:
                result.setdefault(app_id, version or branch)  # system installation comes first
    return result


# pacman: ":: removing A breaks dependency 'A' required by B" (or "installing A (2.0-1) breaks ...")
_BREAKS_RE = re.compile(
    r"^::\s*(?:(\S+):\s*)?(?:removing|installing)\s+\S+(?:\s+\([^)]*\))?\s+breaks dependency\s+"
    r"['\u2018\u2019](.+?)['\u2018\u2019]"
    r"(?:\s+required by\s+(\S+))?\s*$"
)


def _transaction_problems(text: str) -> list:
    """Who needs what, why pacman refuses a removal or an installation."""
    problems = []
    for ln in text.splitlines():
        line = ln.strip()
        m = _BREAKS_RE.match(line)
        if m:
            who, dep = m.group(3) or m.group(1), m.group(2)
            if who:
                problems.append(_("{who} needs {dependency}").format(who=who, dependency=dep))
            else:
                problems.append(_("something installed needs {dependency}").format(dependency=dep))
            continue
        m = re.match(r"^::\s*(\S+): requires (.+)$", line)
        if m:
            problems.append(
                _("{who} needs {dependency}").format(who=m.group(1), dependency=m.group(2))
            )
        elif line.startswith("::") and "proceed" not in line.lower():
            problems.append(line[2:].strip())
    return list(dict.fromkeys(problems))


def pacman_selection(sel: list, all_packages: list) -> tuple:
    """(chosen, updating, full): the pacman packages in sel, the names of those that are updates,
    and whether the command will be a full upgrade (every pending update is selected)."""
    chosen = [p for p in sel if p.repo == "pacman" and not p.marked_remove]

    def is_update(p) -> bool:
        return p.installed and p.has_update

    pending = {p.name for p in all_packages if p.repo == "pacman" and is_update(p)}
    updating = {p.name for p in chosen if is_update(p)}
    return chosen, updating, bool(updating) and updating >= pending


def pacman_apply_command(root_cmd: str, sel: list, all_packages: list) -> str | None:
    """The pacman command for the selected packages: -Syu when every pending update is selected,
    otherwise -S for just the selected packages (the window shows what that pulls in first)."""
    chosen, updating, full = pacman_selection(sel, all_packages)
    if not chosen:
        return None
    if full:
        extra = [shlex.quote(p.name) for p in chosen if p.name not in updating]  # new installs
        return f"{root_cmd} pacman -Syu --noconfirm {' '.join(extra)}".rstrip()
    return f"{root_cmd} pacman -S --noconfirm {' '.join(shlex.quote(p.name) for p in chosen)}"


def _transaction_preview(cmd: list) -> tuple:
    """Run a `pacman ... --print --print-format '%n %v'` dry run.

    Returns (items, problem) as pacman_install_preview describes them."""
    env = dict(os.environ, LC_ALL="C")
    out, err, rc = run_group(cmd, timeout=20, env=env)
    if rc == 0:
        items = [(p[0], p[1]) for p in (ln.split() for ln in out.splitlines()) if len(p) == 2]
        return list(dict.fromkeys(items)), None
    text = err + "\n" + out
    low = text.lower()
    if "could not satisfy dependencies" in low or "conflicting dependencies" in low:
        return None, _transaction_problems(text) or [_("pacman cannot resolve the dependencies")]
    install_log.warning("could not run (exit %s): %s", rc, err[-200:])
    return None, None


def pacman_install_preview(names: list) -> tuple:
    """What `pacman -S names` would install or upgrade, without doing it. It reads the same sync
    databases as the real command, so it names the dependencies pacman pulls in and their versions.

    Returns (items, problem): items is [(name, version), ...] for the whole transaction (the named
    packages too); problem lists why pacman refuses (for example an update that breaks another
    package's requirement); (None, None) when the preview could not run."""
    return _transaction_preview(
        ["pacman", "-S", "--print", "--print-format", "%n %v", "--", *names]
    )


def pacman_file_preview(path: str) -> tuple:
    """The same for `pacman -U path`: the file's own package and the repository packages it
    needs, or why pacman refuses it. (None, None) when the preview could not run."""
    return _transaction_preview(["pacman", "-U", "--print", "--print-format", "%n %v", "--", path])


def pacman_removal_preview(names: list) -> tuple:
    env = dict(os.environ, LC_ALL="C")
    out, err, rc = run_group(
        ["pacman", "-Rs", "--print", "--print-format", "%n", *names], timeout=15, env=env
    )
    if rc == 0:
        extra = [ln.strip() for ln in out.splitlines() if ln.strip() and ln.strip() not in names]
        return sorted(dict.fromkeys(extra)), None
    if "could not satisfy dependencies" in err.lower():
        problem = _transaction_problems(err + "\n" + out)
        return None, problem or [_("other installed packages still need them")]
    log.warning("could not run (exit %s): %s", rc, err[-200:])
    return None, None


def needed_lines(sel: list, items: list | None, all_packages: list, sync_full: dict) -> list:
    """The packages pacman pulls in beyond the selection, one line each: old and new version,
    and which selected package needs it (with the version it asks for) when that is known.
    items: the (name, version) pairs that the dry run of the install listed."""
    if not items:
        return []
    chosen = {p.name for p in sel if p.repo == "pacman" and not p.marked_remove}
    installed = {p.name: p.version for p in all_packages if p.repo == "pacman"}
    wanted: dict[str, list] = {}
    for name in sorted(chosen):
        for dep in sync_full.get(name, {}).get("depends", "").split(","):
            dep = dep.strip()
            if needed := dep_name(dep):
                wanted.setdefault(needed, []).append((name, dep))
    lines = []
    for name, version in items:
        if name in chosen:
            continue
        old = installed.get(name)
        if old:
            text = f"{name} {old} → {version}"
        else:
            text = _("{name} {version} (new)").format(name=name, version=version)
        if name in wanted:
            who, req = wanted[name][0]
            if req != name:
                text = _("{text} — needed by {who}: {requirement}").format(
                    text=text, who=who, requirement=req
                )
            else:
                text = _("{text} — needed by {who}").format(text=text, who=who)
        lines.append(text)
    return lines
