"""AUR PKGBUILDs: fetching them, their git history, and the review before installing."""

import difflib
import logging
import re
import shutil
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any

from ..i18n import _
from ..net import http_get_json, run_git
from ..util import cmd_exists, is_safe_ident
from . import pkgscan
from .local_db import PACMAN_LOCAL

log = logging.getLogger("pakchan")

_PKGBUILD_FILE_CAP = 200_000  # bytes read from any one file of an AUR package


def _aur_clone_url(base: str) -> str:
    return f"https://aur.archlinux.org/{urllib.parse.quote(base)}.git"


def _aur_package_base(name: str) -> str | None:
    data = http_get_json(f"https://aur.archlinux.org/rpc/v5/info/{urllib.parse.quote(name)}")
    try:
        return data["results"][0].get("PackageBase") or None
    except (TypeError, KeyError, IndexError, AttributeError):
        return None


def _read_small_text(path: Path) -> str:
    with open(path, "rb") as f:
        raw = f.read(_PKGBUILD_FILE_CAP + 1)
    text = raw[:_PKGBUILD_FILE_CAP].decode("utf-8", errors="replace")
    if len(raw) > _PKGBUILD_FILE_CAP:
        text += "\n" + _("[… cut: the file is longer than shown here]")
    return text


def _aur_clone_and_read(base: str) -> tuple:
    """PKGBUILD plus any install scripts, list other files."""
    with tempfile.TemporaryDirectory(prefix="pakchan-aur-") as tmp:
        dest = Path(tmp) / "repo"
        out, err, rc = run_git(
            ["git", "clone", "-q", "--depth=1", _aur_clone_url(base), str(dest)], timeout=25
        )
        if rc != 0:
            return None, _("git clone of {base} failed: {reason}").format(
                base=base, reason=(err or out or _("no output"))[-200:]
            )
        pkgbuild = dest / "PKGBUILD"
        if pkgbuild.is_symlink() or not pkgbuild.is_file():
            return None, _("the AUR repository {base} has no PKGBUILD").format(base=base)
        parts = [_read_small_text(pkgbuild)]
        others = []
        for f in sorted(dest.iterdir()):
            if f.name in ("PKGBUILD", ".SRCINFO") or f.is_symlink() or not f.is_file():
                continue
            if f.suffix == ".install":
                parts.append(
                    "\n\n"
                    + _(
                        "# ===== {name} (runs as root when the package is installed, "
                        "updated or removed) ====="
                    ).format(name=f.name)
                    + "\n\n"
                    + _read_small_text(f)
                )
            else:
                others.append(f.name)
        if others:
            parts.append(
                "\n\n"
                + _("# ===== Other files in this package (not shown): {files} =====").format(
                    files=", ".join(others)
                )
            )
        return "".join(parts), ""


def fetch_aur_pkgbuild(name: str) -> tuple:
    if not cmd_exists("git"):
        return None, _("git is not installed")
    if not is_safe_ident(name):
        return None, _("unsafe package name")
    text, err = _aur_clone_and_read(name)
    if text is not None:
        return text, ""
    base = _aur_package_base(name)
    if base and base != name and is_safe_ident(base):
        text2, err2 = _aur_clone_and_read(base)
        if text2 is not None:
            return text2, ""
        return None, err2
    return None, err


def _pkgbuild_version(text: str) -> str:
    """[epoch:]pkgver-pkgrel as a PKGBUILD states it ('' if it can't be read plainly)."""

    def field(name: str) -> str:
        m = re.search(rf"(?m)^[ \t]*{name}=['\"]?([^'\"\s#;]+)", text)
        return m.group(1) if m else ""

    ver, rel, epoch = field("pkgver"), field("pkgrel"), field("epoch")
    if not ver or not rel:
        return ""
    return f"{epoch}:{ver}-{rel}" if epoch and epoch != "0" else f"{ver}-{rel}"


def _pick_old_commit(commits: list, installed: str, build_date: int) -> tuple:
    """Which commit was the PKGBUILD you built the installed version from?
    commits: (hash, commit time, PKGBUILD text), newest first. Returns (hash or None, how)."""
    older = [c for c in commits if c[1] <= build_date + 3600] if build_date else []
    for h, _when, text in older or commits:
        if installed and _pkgbuild_version(text) == installed:
            return h, "same version"
    if older:  # e.g. -git packages: the version is computed while building
        return older[0][0], "last change before it was built"
    return None, ""


def local_build_date(name: str) -> int:
    """When an installed package was built, from pacman's local database (0 = unknown)."""
    try:
        for d in PACMAN_LOCAL.iterdir():
            if not d.name.startswith(name + "-"):
                continue
            try:
                desc = (d / "desc").read_text(errors="replace")
            except OSError:
                continue
            who, when = re.search(r"%NAME%\n(.+)", desc), re.search(r"%BUILDDATE%\n(\d+)", desc)
            if who and when and who.group(1).strip() == name:
                return int(when.group(1))
    except OSError:
        pass
    return 0


def _unified(old: str, new: str, name: str) -> str:
    return "\n".join(
        difflib.unified_diff(
            old.splitlines(),
            new.splitlines(),
            f"{name} (installed)",
            f"{name} (new)",
            n=3,
            lineterm="",
        )
    )


def _aur_clone_history(base: str, dest: str) -> str:
    """Clone an AUR repository with its history, without checking files out. '' or the error."""
    out, err, rc = run_git(
        ["git", "clone", "-q", "--no-checkout", _aur_clone_url(base), dest], timeout=40
    )
    return "" if rc == 0 else _("git clone of {base} failed: {reason}").format(
        base=base, reason=(err or out or _("no output"))[-200:]
    )


def _git_show(repo: str, spec: str) -> str | None:
    out, _err, rc = run_git(["git", "-C", repo, "show", spec], timeout=15)
    return out[:_PKGBUILD_FILE_CAP] if rc == 0 else None


def _git_tree_files(repo: str, rev: str) -> list:
    out, _err, rc = run_git(["git", "-C", repo, "ls-tree", "-r", "--name-only", rev], timeout=10)
    return out.splitlines() if rc == 0 else []


def _scan(res: dict, files: list) -> None:
    """Add the security check (system/pkgscan.py) to a review. A bug in the check must never
    keep someone from updating, so a crash is logged and only noted in the review."""
    try:
        res["findings"] = pkgscan.scan_package(files)
    except Exception:
        log.exception("security check of %s crashed", res.get("name"))
        res["findings"] = []  # the review window then says that the check could not be run
        res["scan_failed"] = True


def aur_pkgbuild_review(name: str, installed: str, build_date: int) -> dict:
    """What changed in an AUR package's PKGBUILD and install scripts since the installed version.
    files: {name, kind: diff|added|removed|full, text}; other: changed files that are not shown.
    installed '' means a new install: the files are shown in full, and checked.
    findings: what the security check found (see system/pkgscan.py)."""
    res: dict[str, Any] = {
        "name": name,
        "installed": installed,
        "new_version": "",
        "how": "",
        "note": "",
        "error": "",
        "files": [],
        "other": [],
        "unchanged": False,
        "findings": [],
        "new_install": not installed,
    }
    if not cmd_exists("git"):
        res["error"] = _("git is not installed")
        return res
    if not is_safe_ident(name):
        res["error"] = _("unsafe package name")
        return res
    with tempfile.TemporaryDirectory(prefix="pakchan-aur-") as tmp:
        repo = str(Path(tmp) / "repo")
        err = _aur_clone_history(name, repo)
        if err:
            base = _aur_package_base(name)
            if base and base != name and is_safe_ident(base):
                shutil.rmtree(repo, ignore_errors=True)
                err = _aur_clone_history(base, repo)
        if err:
            res["error"] = err
            return res
        new_pkgbuild = _git_show(repo, "HEAD:PKGBUILD")
        if new_pkgbuild is None:
            res["error"] = _("the AUR repository has no PKGBUILD")
            return res
        res["new_version"] = _pkgbuild_version(new_pkgbuild)

        out, _err, _rc = run_git(
            ["git", "-C", repo, "log", "-n", "100", "--format=%H %ct", "--", "PKGBUILD"], timeout=15
        )
        commits = []
        for line in out.splitlines():
            h, _sep, when = line.partition(" ")
            if re.fullmatch(r"[0-9a-f]{40}", h) and when.isdigit():
                text = _git_show(repo, f"{h}:PKGBUILD")
                if text is not None:
                    commits.append((h, int(when), text))
        old, res["how"] = _pick_old_commit(commits, installed, build_date)
        scan_files: list = []  # what the security check reads: name, old text, new text

        head_files = _git_tree_files(repo, "HEAD")
        shown = [
            "PKGBUILD",
            *sorted(f for f in head_files if f.endswith(".install") and "/" not in f),
        ]
        if old is None:
            if installed:
                res["note"] = _(
                    "Could not find the version you have installed in the AUR history, "
                    "so the current files are shown in full."
                )
            else:
                res["note"] = _("New install: the current files are shown in full.")
            for fname in shown:
                text = _git_show(repo, f"HEAD:{fname}")
                if text is not None:
                    res["files"].append({"name": fname, "kind": "full", "text": text})
                    scan_files.append({"name": fname, "old": None, "new": text})
            _scan(res, scan_files)
            return res

        old_files = set(_git_tree_files(repo, old))
        names = sorted(
            {"PKGBUILD"}
            | {f for f in old_files | set(head_files) if f.endswith(".install") and "/" not in f}
        )
        for fname in names:
            before = _git_show(repo, f"{old}:{fname}") if fname in old_files else ""
            after = _git_show(repo, f"HEAD:{fname}") if fname in head_files else ""
            if before == after:
                continue
            scan_files.append(
                {"name": fname, "old": before or "", "new": after if fname in head_files else None}
            )
            kind = (
                "added"
                if fname not in old_files
                else "removed"
                if fname not in head_files
                else "diff"
            )
            res["files"].append(
                {"name": fname, "kind": kind, "text": _unified(before or "", after or "", fname)}
            )
        changed, _e, _r = run_git(
            ["git", "-C", repo, "diff", "--name-only", old, "HEAD"], timeout=15
        )
        res["other"] = [f for f in changed.splitlines() if f and f not in names and f != ".SRCINFO"]
        res["unchanged"] = not res["files"] and not res["other"]
        _scan(res, scan_files)
    return res


def review_lines(reviews: list) -> list:
    """The text of the review window as (line, kind) pairs; the kind decides the colour."""
    lines: list = []
    for r in reviews:
        if lines:
            lines.append(("", "plain"))
        arrow = (
            f"{r['installed']} \u2192 {r['new_version']}"
            if r.get("new_version")
            else r.get("installed", "")
        )
        if r.get("new_install"):
            arrow = _("new install {version}").format(version=r.get("new_version", "")).rstrip()
        lines.append((f"{r['name']}   {arrow}", "heading"))
        if r.get("error"):
            lines.append((_("Could not check the PKGBUILD: {error}").format(error=r["error"]), "error"))
            continue
        if r.get("note"):
            lines.append((r["note"], "note"))
        elif r.get("how") == "last change before it was built":
            lines.append(
                (
                    _("Compared with the last PKGBUILD from before the installed version was built."),
                    "note",
                )
            )
        if r.get("unchanged"):
            lines.append((_("No changes to the PKGBUILD or the install scripts."), "note"))
        for f in r.get("files", []):
            titles = {
                "added": _("added"),
                "removed": _("removed"),
                "full": _("shown in full"),
            }
            title = titles.get(f["kind"], _("changed"))
            if f["name"].endswith(".install"):
                heading = _(
                    "\u2500\u2500 {name}: {title} (runs as root when the package is installed, "
                    "updated or removed)"
                )
            else:
                heading = _("\u2500\u2500 {name}: {title}")
            lines.append((heading.format(name=f["name"], title=title), "file"))
            for pos, ln in enumerate(f["text"].splitlines()):
                if f["kind"] == "full":
                    kind = "plain"
                elif pos < 2:  # the two header lines of a unified diff
                    kind = "meta"
                elif ln.startswith("@@"):
                    kind = "hunk"
                elif ln.startswith("+"):
                    kind = "added"
                elif ln.startswith("-"):
                    kind = "removed"
                else:
                    kind = "plain"
                lines.append((ln, kind))
        if r.get("other"):
            lines.append(
                (
                    _("Other files that changed (not shown): {files}").format(
                        files=", ".join(r["other"][:12])
                    )
                    + (" \u2026" if len(r["other"]) > 12 else ""),
                    "note",
                )
            )
    return lines


def security_lines(reviews: list) -> list:
    """The result of the security check as (text, kind) pairs for the strip above the diff in the
    review window. It is kept out of review_lines so that it cannot be mistaken for part of a
    PKGBUILD. Nothing at all when no review was checked."""
    checked = [
        r for r in reviews if "findings" in r and not r.get("error") and not r.get("unchanged")
    ]
    lines: list = []
    for r in checked:
        if r.get("scan_failed"):
            rows = [(_("The security check could not be run."), "note")]
        else:
            rows = pkgscan.summary_lines(r["findings"]) if r["findings"] else []
        if rows:
            if len(checked) > 1:
                lines.append((r["name"], "heading"))
            lines.extend(rows)
    if checked and not lines:
        return pkgscan.summary_lines([])
    return lines
