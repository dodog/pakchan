#!/usr/bin/env python3
"""The command that installs, updates or removes the selected packages.

system/apply_plan.py turns a selection into shell text (nothing is run there); _do_apply shows
it and starts it. These tests pin down the commands, their order, the quoting, which names are
refused, and what the window does with the result.
"""

import logging
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

from helpers import Checks, load_pakchan

check = Checks()
pk = load_pakchan()


def P(name, repo="pacman", installed=True, remove=False, remote=None, installation=""):
    return NS(
        name=name,
        repo=repo,
        installed=installed,
        marked_remove=remove,
        remote=remote,
        installation=installation,
    )


real_cmd_exists = pk.cmd_exists
real_pacman_apply_command = pk.pacman_apply_command
have = {"pkexec": True, "yay": True}
pk.cmd_exists = lambda cmd: have.get(cmd, False)
pk.pacman_apply_command = lambda root, sel, allp: (
    f"{root} pacman -S --noconfirm "
    + " ".join(p.name for p in sel if p.repo == "pacman" and not p.marked_remove)
)

# ---- names that must never reach a shell
bad = [P("ok-1"), P("a;b"), P("x y"), P("$(id)"), P("it's"), P("fine", "flatpak", remote="flathub")]
bad += [P("app", "flatpak", remote="evil remote"), P("app2", "aur", remote="not;used")]
check(
    "unsafe names and unsafe Flatpak remotes are refused; other remotes are not looked at",
    [p.name for p in pk.unsafe_packages(bad)] == ["a;b", "x y", "$(id)", "it's", "app"],
)

# ---- sorting the selection
sel = [
    P("pac1"),
    P("pac2", remove=True),
    P("aur1", "aur"),
    P("aur2", "aur", remove=True),
    P("snap1", "snap"),
    P("snap2", "snap", remove=True),
    P("fp-up", "flatpak"),
    P("fp-new", "flatpak", installed=False),
    P("fp-new2", "flatpak", installed=False, remote="fedora"),
    P("fp-gone", "flatpak", remove=True),
    P("odd", "other"),
]
g = pk.group_selection(sel, {"aur2"})
check(
    "groups: install, update and remove lists",
    (g.pacman, g.aur, g.snap, g.flatpak_update) == (["pac1"], ["aur1"], ["snap1"], ["fp-up"]),
)
check(
    "groups: removals, the conflict-settling ones first; unknown sources are ignored",
    (g.remove_early, g.remove_late, g.remove_flatpak, g.remove_snap)
    == (["aur2"], ["pac2"], ["fp-gone"], ["snap2"]),
)
check(
    "groups: new Flatpaks are grouped by remote (flathub by default), in selection order",
    list(g.flatpak_new.items()) == [("flathub", ["fp-new"]), ("fedora", ["fp-new2"])],
)
g2 = pk.group_selection([P("it's"), P("a b", "aur")], set())
check(
    "groups: names are shell-quoted even though unsafe ones are refused earlier",
    g2.pacman == ["'it'\"'\"'s'"] and g2.aur == ["'a b'"],
)

# ---- the commands and their order
cmds = pk.build_commands(g, sel, [])
check(
    "commands: removals that settle a conflict, installs, updates, then the rest, in this order",
    cmds
    == [
        "pkexec pacman -Rns --noconfirm aur2",
        "pkexec pacman -S --noconfirm pac1",
        "yay -S --noconfirm aur1",
        "flatpak update -y fp-up",
        "flatpak install -y flathub fp-new",
        "flatpak install -y fedora fp-new2",
        "pkexec snap refresh snap1",
        "pkexec pacman -Rns --noconfirm pac2",
        "flatpak uninstall -y fp-gone",
        "pkexec snap remove snap2",
    ],
)
have.update(pkexec=False, yay=False)
cmds = pk.build_commands(g, sel, [])
check(
    "commands: without pkexec sudo -A is used, without yay paru",
    cmds[0].startswith("sudo -A pacman -Rns")
    and "paru -S --noconfirm aur1" in cmds
    and "sudo -A snap refresh snap1" in cmds,
)
have.update(pkexec=True, yay=True)
check(
    "commands: nothing selected, nothing to run",
    pk.build_commands(pk.group_selection([], set()), [], []) == [],
)

# ---- the AUR helper
have.update(pkexec=True, yay=True, paru=True)
check("AUR helper: yay is preferred when both are installed", pk.aur_helper() == "yay")
have.update(yay=False)
check("AUR helper: paru when yay is missing", pk.aur_helper() == "paru")
check(
    "commands: AUR packages go to the helper that is installed",
    "paru -S --noconfirm aur1" in pk.build_commands(g, sel, []),
)
have.update(paru=False)
check("AUR helper: none installed -> None", pk.aur_helper() is None)
have.update(yay=True)


# ---- the pacman command: -Syu when every pending update is selected, otherwise just the selection
def U(name, installed=True, update=True, remove=False, repo="pacman"):
    return NS(name=name, repo=repo, installed=installed, has_update=update, marked_remove=remove)


cmd = real_pacman_apply_command
pending = [U("a"), U("b")]
new = U("n", False, False)
check(
    "pacman: every pending update selected -> -Syu, only the new installs are named",
    cmd("pkexec", pending, pending) == "pkexec pacman -Syu --noconfirm"
    and cmd("sudo -A", [*pending, new], pending) == "sudo -A pacman -Syu --noconfirm n",
)
check(
    "pacman: some of the pending updates -> -S for just those (the old, individual way)",
    cmd("pkexec", [U("a")], pending) == "pkexec pacman -S --noconfirm a",
)
check(
    "pacman: a new install on its own -> -S",
    cmd("pkexec", [new], pending) == "pkexec pacman -S --noconfirm n",
)
check(
    "pacman: names are shell-quoted",
    cmd("pkexec", [U("it's", False, False)], []).endswith(" 'it'\"'\"'s'"),
)
check(
    "pacman: removals, AUR and other packages do not start pacman",
    cmd("pkexec", [U("x", remove=True)], []) is None
    and cmd("pkexec", [U("y", repo="aur")], []) is None
    and cmd("pkexec", [], []) is None,
)
chosen, updating, full = pk.pacman_selection([U("a"), new], pending)
check(
    "pacman: pacman_selection tells chosen packages, updates and whether it is a full upgrade",
    [p.name for p in chosen] == ["a", "n"] and updating == {"a"} and full is False,
)

# ---- the dry run that says what pacman would pull in
real_run_group = pk.run_group
calls = []


def fake_run_group(answer):
    def run(cmd, timeout=30, env=None):
        calls.append((cmd, env))
        return answer

    return run


pk.run_group = fake_run_group(("a 2.0-1\nlibdep 1:3.1-2\na 2.0-1\nnoise", "", 0))
items, problem = pk.pacman_install_preview(["a"])
check(
    "install preview: the whole transaction as (name, version), each once, noise ignored",
    items == [("a", "2.0-1"), ("libdep", "1:3.1-2")] and problem is None,
)
check(
    "install preview: pacman is asked with -S --print, a fixed locale and -- before the names",
    calls[-1][0] == ["pacman", "-S", "--print", "--print-format", "%n %v", "--", "a"]
    and calls[-1][1]["LC_ALL"] == "C",
)
pk.run_group = fake_run_group(
    (
        "",
        "error: failed to prepare transaction (could not satisfy dependencies)\n"
        ":: installing libdep (2.0-1) breaks dependency 'libdep<2' required by other",
        1,
    )
)
check(
    "install preview: an update that breaks another package is reported as who needs what",
    pk.pacman_install_preview(["libdep"]) == (None, ["other needs libdep<2"]),
)
pk.run_group = fake_run_group(
    (
        "",
        "error: failed to prepare transaction (could not satisfy dependencies)\n"
        ":: unable to satisfy dependency 'libx>=3' required by app",
        1,
    )
)
check(
    "install preview: a dependency that no repository can satisfy is reported too",
    pk.pacman_install_preview(["app"])[1]
    == ["unable to satisfy dependency 'libx>=3' required by app"],
)
pk.run_group = fake_run_group(("", "error: target not found: x", 1))
check(
    "install preview: any other failure gives (None, None), the window then asks without it",
    pk.pacman_install_preview(["x"]) == (None, None),
)
pk.run_group = real_run_group

# ---- finding a command: a tool that is installed later is found without a restart
tool = "pakchan-test-tool-xyz"
before = real_cmd_exists(tool)
bindir = Path(tempfile.mkdtemp(prefix="pakchan-tool-"))
(bindir / tool).write_text("#!/bin/sh\n")
(bindir / tool).chmod(0o755)
os.environ["PATH"] = f"{bindir}{os.pathsep}{os.environ['PATH']}"
check(
    "cmd_exists: a missing tool is not remembered, so one installed later is found",
    before is False and real_cmd_exists(tool) is True,
)

# ---- the script that runs them
check("env: no AUR, no askpass -> empty", pk.askpass_env_prefix(None, False) == "")
check(
    "env: the askpass path is quoted",
    pk.askpass_env_prefix("/tmp/a b/ask.sh", False) == "export SUDO_ASKPASS='/tmp/a b/ask.sh'; ",
)
check(
    "env: AUR builds get no git prompts and no GPG terminal",
    pk.askpass_env_prefix("/tmp/x.sh", True)
    == "export SUDO_ASKPASS=/tmp/x.sh; export GIT_TERMINAL_PROMPT=0; unset GPG_TTY; ",
)
runner = pk.build_runner(["a --x", "b y"], "export K=1; ")
check(
    "runner: shows the command, sets up the environment, runs the commands with && and "
    "ends with their exit status",
    runner.startswith("printf '\\033[1m$ %s\\033[0m\\n' 'a --x && b y'; export K=1; a --x && b y;")
    and runner.endswith('status=$?; echo; echo "[pakchan] Done."; exit $status'),
)
check(
    "progress: only removals -> Removing, anything installed or updated -> Updating",
    pk.progress_verb(pk.group_selection([P("a", remove=True)], set())) == "Removing"
    and pk.progress_verb(pk.group_selection([P("a", remove=True), P("b")], set())) == "Updating"
    and pk.progress_verb(pk.group_selection([], set())) == "Updating",
)


# ---- the window: what _do_apply does with the result
def window(early=(), askpass="/tmp/pakchan-askpass/ask.sh"):
    events = []

    class Rec:
        def __init__(self, name):
            self._n = name

        def __getattr__(self, method):
            return lambda *a: events.append((self._n, method, a))

    class W(pk.ApplyMixin):
        footer = Rec("footer")
        apply_btn = Rec("apply_btn")
        update_spinner = Rec("spinner")
        update_close_btn = Rec("close_btn")
        update_status_lbl = Rec("status")
        update_revealer = Rec("revealer")
        textview_sc = Rec("textview")
        vte_term = Rec("vte")

        def _on_vte_spawned(self, *a):
            pass

        def get_application(self):
            return None  # no session to ask about logging out or suspending

        def _run_update_pty_fallback(self, runner):
            events.append(("fallback", runner))

        def _classify_batch_conflicts(self, sel):
            return [("incoming", n) for n in early], []

        def _make_askpass_script(self):
            events.append(("askpass",))
            return askpass

    w = W()
    w.vte_sc = Rec("vte_sc")
    w.all_packages = []
    return w, events


pk.Vte = NS(PtyFlags=NS(DEFAULT="DEFAULT"))
log_lines = []
handler = logging.Handler()
handler.emit = lambda record: log_lines.append(record.getMessage())
logging.getLogger("pakchan").addHandler(handler)

pk._HAVE_VTE = True
w, ev = window()
w._do_apply([P("a;b"), P("c d")])
check(
    "window: every name unsafe -> a message, nothing started",
    [e[0] for e in ev] == ["footer"]
    and ev[0][2][0].startswith("Skipped 2 package(s) with unsafe names:")
    and log_lines[-1] == ev[0][2][0],
)
check("window: ... and no askpass folder is remembered", not hasattr(w, "_askpass_dir"))

w, ev = window()
w._do_apply([])
check(
    "window: empty selection -> nothing happens, no askpass folder",
    ev == [] and w._askpass_dir is None,
)

w, ev = window()
w._do_apply([P("htop"), P("bad name")])
spawn = [e for e in ev if e[:2] == ("vte", "spawn_async")]
check(
    "window: a pacman install runs in the embedded terminal, the unsafe name left out",
    len(spawn) == 1
    and spawn[0][2][2][:2] == ["/bin/bash", "-lc"]
    and "pkexec pacman -S --noconfirm htop" in spawn[0][2][2][2]
    and "bad name" not in spawn[0][2][2][2]
    and w._last_run_used_vte is True
    and ("status", "set_text", ("Updating 1 package(s)…",)) in ev
    and ("revealer", "set_reveal_child", (True,)) in ev,
)

w, ev = window()
w._do_apply([P("paru-pkg", "aur")])
fallback = [e for e in ev if e[0] == "fallback"]
check(
    "window: an AUR build never uses the embedded terminal and gets the askpass script",
    ("askpass",) in ev
    and w._last_run_used_vte is False
    and len(fallback) == 1
    and "export SUDO_ASKPASS=/tmp/pakchan-askpass/ask.sh; export GIT_TERMINAL_PROMPT=0;"
    in fallback[0][1]
    and "yay -S --noconfirm paru-pkg" in fallback[0][1]
    and w._askpass_dir == "/tmp/pakchan-askpass",
)

pk._HAVE_VTE = False
w, ev = window(early=["old"])
w._do_apply([P("old", remove=True), P("old2", "aur", remove=True)])
fallback = [e for e in ev if e[0] == "fallback"]
check(
    "window: removals say Removing; the conflicting package goes in the first command",
    ("footer", "set_text", ("Removing 2 package(s)…",)) in ev
    and len(fallback) == 1
    and "pkexec pacman -Rns --noconfirm old && pkexec pacman -Rns --noconfirm old2"
    in fallback[0][1],
)

# ---- Flatpak: which installation (system or user) the commands name
REMOTES_BOTH = (
    "Name      Options\nflathub   system\nappcenter user\nflathub   user\n"  # a real machine
)
REMOTES_SYSTEM = "Name    Options\nflathub system\n"  # another real machine
check(
    "remotes: set up in both installations, and a remote only for the user",
    pk.parse_flatpak_remotes(REMOTES_BOTH)
    == {"flathub": {"system", "user"}, "appcenter": {"user"}},
)
check(
    "remotes: only the system installation",
    pk.parse_flatpak_remotes(REMOTES_SYSTEM) == {"flathub": {"system"}},
)
check(
    "remotes: piped output (tabs, no header) and extra options are understood",
    pk.parse_flatpak_remotes("flathub\tsystem,disabled\nappcenter\tuser\n")
    == {"flathub": {"system"}, "appcenter": {"user"}},
)
check(
    "remotes: another system-wide installation, nothing, or a blank line gives nothing",
    pk.parse_flatpak_remotes("extra\textra-install\n\n") == {}
    and pk.parse_flatpak_remotes("") == {},
)
both = {"flathub": {"system", "user"}, "appcenter": {"user"}, "fedora": {"system"}}
asked = ["flathub", "appcenter", "fedora", "nowhere"]
check(
    "scopes: one installation is not ambiguous; unknown remotes are left to Flatpak; both must be asked",
    pk.resolve_install_scopes(asked, both, "ask")
    == ({"appcenter": "user", "fedora": "system", "nowhere": ""}, ["flathub"]),
)
check(
    "scopes: with a saved preference nothing is asked",
    pk.resolve_install_scopes(asked, both, "user")[1] == []
    and pk.resolve_install_scopes(asked, both, "user")[0]["flathub"] == "user"
    and pk.resolve_install_scopes(asked, both, "system")[0]["flathub"] == "system",
)
check(
    "scopes: the preference never moves a remote that is set up in one place only",
    pk.resolve_install_scopes(["appcenter"], both, "system")[0] == {"appcenter": "user"},
)

fsel = [
    P("fp-sys", "flatpak", installation="system"),
    P("fp-usr", "flatpak", installation="user"),
    P("fp-usr2", "flatpak", installation="user"),
    P("fp-unk", "flatpak"),
    P("fp-new", "flatpak", installed=False),
    P("fp-new2", "flatpak", installed=False, remote="appcenter"),
    P("fp-new3", "flatpak", installed=False, remote="elsewhere"),
    P("rm-sys", "flatpak", remove=True, installation="system"),
    P("rm-usr", "flatpak", remove=True, installation="user"),
]
fg = pk.group_selection(fsel, set())
check(
    "groups: an installed Flatpak remembers its installation",
    fg.flatpak_installation
    == {
        "fp-sys": "system",
        "fp-usr": "user",
        "fp-usr2": "user",
        "rm-sys": "system",
        "rm-usr": "user",
    },
)
fcmds = pk.build_commands(fg, fsel, [], {"flathub": "system", "appcenter": "user", "elsewhere": ""})
check(
    "commands: updates, installs and removals each name the installation they mean",
    [c for c in fcmds if c.startswith("flatpak")]
    == [
        "flatpak update -y --system fp-sys",
        "flatpak update -y --user fp-usr fp-usr2",
        "flatpak update -y fp-unk",
        "flatpak install -y --system flathub fp-new",
        "flatpak install -y --user appcenter fp-new2",
        "flatpak install -y elsewhere fp-new3",
        "flatpak uninstall -y --system rm-sys",
        "flatpak uninstall -y --user rm-usr",
    ],
)
check(
    "commands: nothing known about the installations gives the plain commands as before",
    [c for c in pk.build_commands(fg, [], [], None) if "flathub" in c]
    == ["flatpak install -y flathub fp-new"],
)

check(
    "setting: flatpak_install_scope accepts ask, system and user, nothing else",
    all(pk._valid_setting("flatpak_install_scope", v) for v in ("ask", "system", "user"))
    and not any(pk._valid_setting("flatpak_install_scope", v) for v in ("everyone", "", True, None))
    and pk.SETTING_DEFAULTS["flatpak_install_scope"] == "ask",
)

# ---- _do_apply asks only when a remote really is in both installations
asked_about = []


def apply_flatpak(preference, known, scope=""):
    pk.get_setting = lambda key: preference
    pk.flatpak_remote_scopes = lambda: known
    w, ev = window()
    w._ask_flatpak_scope = lambda sel, remotes: asked_about.append(remotes)
    asked_about.clear()
    w._do_apply([P("org.x.App", "flatpak", installed=False)], flatpak_scope=scope)
    runner = [e[1] for e in ev if e[0] == "fallback"]
    return runner[0] if runner else None


runner = apply_flatpak("ask", {"flathub": {"system", "user"}})
check(
    "window: Flathub in both installations and no preference -> asks, runs nothing yet",
    asked_about == [["flathub"]] and runner is None,
)
runner = apply_flatpak("ask", {"flathub": {"system", "user"}}, scope="user")
check(
    "window: the answer from the dialog is used without asking again",
    asked_about == [] and runner and "flatpak install -y --user flathub org.x.App" in runner,
)
runner = apply_flatpak("system", {"flathub": {"system", "user"}})
check(
    "window: a saved preference is used without asking",
    asked_about == [] and runner and "flatpak install -y --system flathub org.x.App" in runner,
)
runner = apply_flatpak("ask", {"flathub": {"system"}})
check(
    "window: Flathub in one installation only -> no question, that installation is named",
    asked_about == [] and runner and "flatpak install -y --system flathub org.x.App" in runner,
)
runner = apply_flatpak("ask", {})
check(
    "window: Flatpak could not be asked -> the command is left plain, as before",
    asked_about == [] and runner and "flatpak install -y flathub org.x.App" in runner,
)

check.finish()
