#!/usr/bin/env python3
"""Installing a package file and refreshing the databases: the logic behind the two menu
actions. pacman is replaced by stubs, nothing is installed."""

import shutil
import tempfile
from pathlib import Path

from helpers import Checks, load_pakchan

check = Checks()
pk = load_pakchan()

# ---- which files count as package files
check(
    "package file: .pkg.tar and its compressed forms",
    all(
        pk.is_pkg_file(f"/home/me/foo-1.0-1-x86_64.pkg.tar{ext}")
        for ext in ("", ".zst", ".xz", ".gz", ".bz2", ".lz4", ".lrz", ".lzo", ".lz", ".Z")
    ),
)
check(
    "package file: signatures, other files and nonsense are not",
    not pk.is_pkg_file("/home/me/foo-1.0-1-x86_64.pkg.tar.zst.sig")
    and not pk.is_pkg_file("/home/me/foo.tar.gz")
    and not pk.is_pkg_file("/home/me/notes.txt")
    and not pk.is_pkg_file("")
    and not pk.is_pkg_file("/home/me/a.pkg.tar.zst\nrm -rf /"),
)

# ---- the private copy that pacman (running as root) installs from
source = Path(tempfile.mkdtemp(prefix="pakchan-test-src-")) / "foo-1-1-any.pkg.tar.zst"
source.write_bytes(b"package")
Path(str(source) + ".sig").write_bytes(b"signature")
copy, folder = pk.stage_package_file(str(source))
check(
    "staging: the file and its signature are copied under the same name to another folder",
    Path(copy).name == source.name
    and Path(copy).parent != source.parent
    and Path(copy).read_bytes() == b"package"
    and Path(copy + ".sig").read_bytes() == b"signature"
    and Path(copy).parent == Path(folder),
)
check(
    "staging: the copy is an installable package path of its own",
    pk.is_pkg_file(copy) and pk.file_install_command(copy) is not None,
)
shutil.rmtree(folder)
lone = Path(tempfile.mkdtemp(prefix="pakchan-test-src-")) / "bar-1-1-any.pkg.tar.zst"
lone.write_bytes(b"x")
copy, folder = pk.stage_package_file(str(lone))
check(
    "staging: without a signature beside it, none is made up",
    Path(copy).exists() and not Path(copy + ".sig").exists(),
)
shutil.rmtree(folder)
before = set(Path(tempfile.gettempdir()).glob("pakchan-pkg-*"))
try:
    pk.stage_package_file(str(lone.with_name("missing.pkg.tar.zst")))
    failed = False
except OSError:
    failed = True
check(
    "staging: a file that cannot be read raises OSError and leaves no folder behind",
    failed and set(Path(tempfile.gettempdir()).glob("pakchan-pkg-*")) == before,
)

# ---- reading what is in the file
QIP = """Name            : foo
Version         : 1.2.3-1
Description     : A foo tool
Architecture    : x86_64
URL             : https://example.org/foo
Licenses        : GPL-3.0-or-later
Groups          : None
Provides        : None
Depends On      : glibc  libfoo.so=1-64  python
                  readline
Optional Deps   : bash: completion
                  zsh: other completion
Conflicts With  : None
Replaces        : None
Installed Size  : 1.50 MiB
Packager        : Someone <someone@example.org>
Build Date      : Tue 01 Jan 2030 12:00:00 CET
Install Date    : None
Install Reason  : Explicitly installed
Install Script  : Yes
Validated By    : None
"""
info = pk.parse_pkg_info(QIP)
check(
    "file info: name, version, description, licence, size, packager",
    info["name"] == "foo"
    and info["version"] == "1.2.3-1"
    and info["desc"] == "A foo tool"
    and info["licenses"] == "GPL-3.0-or-later"
    and info["size"] == "1.50 MiB"
    and info["packager"] == "Someone <someone@example.org>",
)
check(
    "file info: a list that goes on over several lines is read whole",
    info["depends"].split() == ["glibc", "libfoo.so=1-64", "python", "readline"],
)
check(
    "file info: the install script flag, and fields that are not shown are left out",
    info["install_script"] == "Yes" and "optdepends" not in info and "build date" not in info,
)

calls = []


def fake(out="", err="", rc=0):
    def run_group(cmd, timeout=30, env=None):
        calls.append((cmd, env))
        return out, err, rc

    return run_group


pk.run_group = fake(QIP)
got, error = pk.pkg_file_info("/tmp/foo.pkg.tar.zst")
cmd, env = calls[-1]
check(
    "file info: pacman -Qip with -- before the path and a fixed locale",
    got["name"] == "foo"
    and error == ""
    and cmd == ["pacman", "-Qip", "--", "/tmp/foo.pkg.tar.zst"]
    and env["LC_ALL"] == "C",
)
pk.run_group = fake("", "error: '/tmp/x.pkg.tar.zst': could not open file\n", 1)
got, error = pk.pkg_file_info("/tmp/x.pkg.tar.zst")
check(
    "file info: a file pacman cannot read gives no info and pacman's last line",
    got is None and "could not open file" in error,
)
pk.run_group = fake("garbage\n", "", 0)
got, error = pk.pkg_file_info("/tmp/x.pkg.tar.zst")
check("file info: output without a name and version is not a package", got is None and error)

# ---- the dry run
pk.run_group = fake("foo 1.2.3-1\nlibbar 2.0-1\nfoo 1.2.3-1\n")
items, problem = pk.pacman_file_preview("/tmp/foo.pkg.tar.zst")
cmd, env = calls[-1]
check(
    "file preview: pacman -U --print, a fixed locale, -- before the path",
    cmd == ["pacman", "-U", "--print", "--print-format", "%n %v", "--", "/tmp/foo.pkg.tar.zst"]
    and env["LC_ALL"] == "C",
)
check(
    "file preview: every package of the transaction once, with its version",
    items == [("foo", "1.2.3-1"), ("libbar", "2.0-1")] and problem is None,
)
pk.run_group = fake(
    "",
    "error: failed to prepare transaction (could not satisfy dependencies)\n"
    ":: foo: requires libmissing\n",
    1,
)
items, problem = pk.pacman_file_preview("/tmp/foo.pkg.tar.zst")
check(
    "file preview: an unmet dependency is reported as who needs what",
    items is None and problem == ["foo needs libmissing"],
)
pk.run_group = fake("", "error: something else\n", 1)
check(
    "file preview: any other failure gives (None, None), the window then asks without it",
    pk.pacman_file_preview("/tmp/foo.pkg.tar.zst") == (None, None),
)
pk.run_group = fake("foo 1-1\n")
check(
    "package preview: the same helper still serves `pacman -S` as before",
    pk.pacman_install_preview(["foo", "bar"]) == ([("foo", "1-1")], None)
    and calls[-1][0] == ["pacman", "-S", "--print", "--print-format", "%n %v", "--", "foo", "bar"],
)

# ---- comparing with what is installed
real_run = pk.run
pk.run = lambda cmd, timeout=30: ("1", "", 0)
newer = pk.compare_versions("2-1", "1-1")
pk.run = lambda cmd, timeout=30: ("-1\n", "", 0)
older = pk.compare_versions("1-1", "2-1")
pk.run = lambda cmd, timeout=30: ("", "not found: vercmp", 127)
unknown = pk.compare_versions("1-1", "2-1")
pk.run = real_run
check(
    "versions: newer, older, and unknown when vercmp is missing",
    newer == 1 and older == -1 and unknown is None,
)

# ---- the text of the confirm dialog
text = pk.describe_file_install(info, ["libbar 2.0-1 (new)"], None, None, False)
check(
    "dialog text: the package, what else is pulled in, the install script, the trust warning",
    text.startswith("foo 1.2.3-1\nA foo tool")
    and "• libbar 2.0-1 (new)" in text
    and "install script, which runs as root" in text
    and "Install only files from a source you trust" in text,
)
check(
    "dialog text: an installed version is called a replacement, a downgrade or the same",
    "replaces the installed version 1.0-1" in pk.describe_file_install(info, [], "1.0-1", 1, False)
    and "Downgrade: version 9-1 is installed"
    in pk.describe_file_install(info, [], "9-1", -1, False)
    and "same version (1.2.3-1)" in pk.describe_file_install(info, [], "1.2.3-1", 0, False)
    and "Installed now: 1.0-1." in pk.describe_file_install(info, [], "1.0-1", None, False),
)
quiet = dict(info, install_script="No")
check(
    "dialog text: no install script note when there is none",
    "install script" not in pk.describe_file_install(quiet, [], None, None, False),
)
check(
    "dialog text: the waiting-updates note only for a package that is not installed yet",
    "updates waiting" in pk.describe_file_install(info, [], None, None, True)
    and "updates waiting" not in pk.describe_file_install(info, [], "1.0-1", 1, True)
    and "updates waiting" not in pk.describe_file_install(info, [], None, None, False),
)

# ---- the commands
real_cmd_exists = pk.cmd_exists
pk.cmd_exists = lambda cmd: cmd == "pkexec"
check(
    "install command: pacman -U --noconfirm with -- and the quoted path",
    pk.file_install_command("/home/me/my pkgs/foo-1-1-x86_64.pkg.tar.zst")
    == "pkexec pacman -U --noconfirm -- '/home/me/my pkgs/foo-1-1-x86_64.pkg.tar.zst'",
)
check(
    "install command: only an absolute path to a package file gets one",
    pk.file_install_command("foo-1-1-x86_64.pkg.tar.zst") is None
    and pk.file_install_command("/home/me/notes.txt") is None
    and pk.file_install_command("/home/me/a.pkg.tar.zst\n/bin/sh") is None,
)
check("refresh command: pacman -Sy with pkexec", pk.refresh_command() == "pkexec pacman -Sy")
check(
    "provider command: the providers picked are installed as dependencies, names quoted",
    pk.provider_command(["jre-openjdk-headless", "lib32-x"])
    == "pkexec pacman -S --asdeps --noconfirm jre-openjdk-headless lib32-x",
)
check(
    "provider command: nothing picked, or a name that must not reach a shell, gives none",
    pk.provider_command([]) is None
    and pk.provider_command(["ok", "bad; rm -rf /"]) is None
    and pk.provider_command(["--noconfirm"]) is None,
)
pk.cmd_exists = lambda cmd: False
check(
    "commands: sudo -A when there is no pkexec",
    pk.refresh_command() == "sudo -A pacman -Sy"
    and pk.file_install_command("/tmp/a.pkg.tar.zst")
    == "sudo -A pacman -U --noconfirm -- /tmp/a.pkg.tar.zst",
)
pk.cmd_exists = real_cmd_exists

check.finish()
