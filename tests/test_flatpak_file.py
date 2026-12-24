#!/usr/bin/env python3
"""Installing a Flatpak file (.flatpakref or .flatpak bundle): recognising, reading and
describing the file, and the install command. Flatpak itself is never run."""

import tempfile
from pathlib import Path

from helpers import Checks, load_pakchan

check = Checks()
pk = load_pakchan()
folder = Path(tempfile.mkdtemp(prefix="pakchan-flatpak-file-"))

# ---- which files are Flatpak files
check(
    "flatpak file: .flatpakref is a ref and .flatpak a bundle, whatever the case",
    pk.flatpak_file_kind("/home/me/app.flatpakref") == "ref"
    and pk.flatpak_file_kind("/home/me/app.flatpak") == "bundle"
    and pk.flatpak_file_kind("/home/me/APP.FlatpakRef") == "ref"
    and pk.flatpak_file_kind("/home/me/APP.FLATPAK") == "bundle",
)
check(
    "flatpak file: other files, a repo description and nonsense are neither",
    pk.flatpak_file_kind("/home/me/app.flatpakrepo") is None
    and pk.flatpak_file_kind("/home/me/app.pkg.tar.zst") is None
    and pk.flatpak_file_kind("/home/me/notes.txt") is None
    and pk.flatpak_file_kind("") is None
    and pk.flatpak_file_kind("/home/me/a.flatpak\nrm -rf /") is None,
)

# ---- reading a .flatpakref
REF = """[Flatpak Ref]
Title=Example App
Name=org.example.App
Branch=stable
Url=https://dl.example.org/repo/
IsRuntime=false
SuggestRemoteName=example-origin
GPGKey=mQINBF9sAAEQAMvk+/7y0w==
RuntimeRepo=https://dl.flathub.org/repo/flathub.flatpakrepo
Comment=An example application
"""
info = pk.parse_flatpakref(REF)
check(
    "flatpakref: application ID, title, branch, address, remote name, runtime repo, comment",
    info["name"] == "org.example.App"
    and info["title"] == "Example App"
    and info["branch"] == "stable"
    and info["url"] == "https://dl.example.org/repo/"
    and info["remote"] == "example-origin"
    and info["runtime_repo"] == "https://dl.flathub.org/repo/flathub.flatpakrepo"
    and info["comment"] == "An example application"
    and info["runtime"] is False,
)
check(
    "flatpakref: IsRuntime=true is a runtime, and a file with only the ID is enough",
    pk.parse_flatpakref("[Flatpak Ref]\nName=org.x.Runtime\nIsRuntime=true\n")["runtime"] is True
    and pk.parse_flatpakref("[Flatpak Ref]\nName=org.x.App\n")["name"] == "org.x.App",
)
check(
    "flatpakref: no section, no ID, an ID that is not one, or broken text is not usable",
    pk.parse_flatpakref("Name=org.x.App\n") is None
    and pk.parse_flatpakref("[Flatpak Ref]\nTitle=Only a title\n") is None
    and pk.parse_flatpakref("[Flatpak Ref]\nName=notanid\n") is None
    and pk.parse_flatpakref("[Flatpak Ref]\nName=org.x.App; rm -rf /\n") is None
    and pk.parse_flatpakref("[[[broken\n") is None
    and pk.parse_flatpakref("") is None,
)

good = folder / "app.flatpakref"
good.write_text(REF)
huge = folder / "huge.flatpakref"
huge.write_text("[Flatpak Ref]\nName=org.x.App\n" + "#" * (pk.MAX_REF_BYTES + 10))
wrong = folder / "wrong.flatpakref"
wrong.write_text("not a flatpakref at all\n")
got, error = pk.read_flatpakref(str(good))
check(
    "read file: a good .flatpakref gives its info and no error",
    got["name"] == "org.example.App" and error == "",
)
got, error = pk.read_flatpakref(str(huge))
check(
    "read file: a file far larger than a .flatpakref is refused",
    got is None and "too large" in error,
)
got, error = pk.read_flatpakref(str(wrong))
check(
    "read file: text that is not a .flatpakref says so",
    got is None and "not a valid .flatpakref" in error,
)
got, error = pk.read_flatpakref(str(folder / "missing.flatpakref"))
check(
    "read file: a missing file says it could not be read",
    got is None and "could not be read" in error,
)

# ---- the dialog text
text = pk.describe_flatpak_file("ref", info, remote_known=False)
check(
    "dialog: title, ID and branch, the address, that its remote is added, the runtime repo, trust",
    text.startswith("Example App\norg.example.App · stable")
    and "An example application" in text
    and "installed from https://dl.example.org/repo/" in text
    and "remote is added to Flatpak too" in text
    and "https://dl.flathub.org/repo/flathub.flatpakrepo" in text
    and "Install only files from a source you trust." in text,
)
check(
    "dialog: when the remote is set up already, nothing is said about adding it",
    "a remote you already have" in pk.describe_flatpak_file("ref", info, remote_known=True)
    and "added to Flatpak too" not in pk.describe_flatpak_file("ref", info, remote_known=True),
)
plain = dict(info, title="", branch="", runtime_repo="", comment="", url="http://x.example/repo")
text = pk.describe_flatpak_file("ref", plain)
check(
    "dialog: without a title the ID is the heading, and an address without encryption is flagged",
    text.startswith("org.example.App\n\nIt is installed from http://x.example/repo")
    and "not encrypted" in text
    and "runtimes it needs" not in text,
)
check(
    "dialog: a runtime is called one",
    "runtime" in pk.describe_flatpak_file("ref", dict(info, runtime=True)).splitlines()[1],
)
text = pk.describe_flatpak_file("bundle", {"size": 1572864})
check(
    "dialog: a bundle shows its size and says its contents are only shown while installing",
    "Flatpak bundle (1.5 MiB)" in text
    and "only be shown by Flatpak while it installs" in text
    and "Install only files from a source you trust." in text,
)

# ---- the commands
check(
    "command: .flatpakref uses --from, bundle uses --bundle, for the installation asked for",
    pk.flatpak_file_command("/tmp/my app/a.flatpakref", "ref", "user")
    == "flatpak install -y --user --from '/tmp/my app/a.flatpakref'"
    and pk.flatpak_file_command("/tmp/a.flatpak", "bundle", "system")
    in (
        "pkexec flatpak install -y --system --bundle /tmp/a.flatpak",
        "sudo -A flatpak install -y --system --bundle /tmp/a.flatpak",
    ),
)
check(
    "command: a wrong kind, a relative path, an unknown installation or a bad name gives none",
    pk.flatpak_file_command("/tmp/a.flatpak", "ref", "user") is None
    and pk.flatpak_file_command("/tmp/a.flatpakref", "bundle", "user") is None
    and pk.flatpak_file_command("a.flatpakref", "ref", "user") is None
    and pk.flatpak_file_command("/tmp/a.flatpakref", "ref", "") is None
    and pk.flatpak_file_command("/tmp/a.flatpakref", "ref", "both") is None
    and pk.flatpak_file_command("/tmp/a.flatpakref", "other", "user") is None
    and pk.flatpak_file_command("/tmp/a.txt", "ref", "user") is None
    and pk.flatpak_file_command("/tmp/a.flatpak\n/bin/sh", "bundle", "user") is None,
)

# ---- which remotes are set up already
check(
    "remote addresses: one per line, a trailing slash ignored, blank lines skipped",
    pk.parse_remote_urls("https://dl.flathub.org/repo/\n\nhttps://x.example/r\n")
    == {"https://dl.flathub.org/repo", "https://x.example/r"},
)
real_cmd_exists, real_run = pk.cmd_exists, pk.run
pk.cmd_exists = lambda cmd: False
without_flatpak = pk.flatpak_remote_urls()
pk.cmd_exists = lambda cmd: True
pk.run = lambda cmd, timeout=30: ("https://a.example/b/\n", "", 0)
asked = pk.flatpak_remote_urls()
pk.run = lambda cmd, timeout=30: ("", "error", 1)
failed = pk.flatpak_remote_urls()
pk.cmd_exists, pk.run = real_cmd_exists, real_run
check(
    "remote addresses: none without Flatpak, the answer when it works, none when it fails",
    without_flatpak == set() and asked == {"https://a.example/b"} and failed == set(),
)

check.finish()
