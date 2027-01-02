"""Small shared helpers: the debug trace, running commands, checking names before they reach one."""

import logging
import os
import re
import shutil
import signal
import subprocess
import threading
from pathlib import Path

from .i18n import _

_dbg_local = threading.local()


def config_home() -> Path:
    """The folder for settings and the like: $XDG_CONFIG_HOME, else ~/.config."""
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def bullet_list(items: list, limit: int = 12) -> str:
    """The first `limit` items as "• item" lines, and how many more there are."""
    text = "\n".join(f"• {n}" for n in items[:limit])
    if len(items) > limit:
        text += "\n" + _("…and {n} more").format(n=len(items) - limit)
    return text


def _dbg_trace() -> list[str]:
    t = getattr(_dbg_local, "trace", None)
    if t is None:
        t = _dbg_local.trace = []
    return t


def dbg(msg: str):
    _dbg_trace().append(msg)


def dbg_reset():
    _dbg_local.trace = []


def dbg_get() -> list[str]:
    return list(_dbg_trace())


def _english_env() -> dict:
    """The environment with messages in English. Output that is parsed ("Summary:", "Homepage:",
    column headers) must not depend on the user's language. Only the messages change: the
    character set stays the user's own, so names and descriptions keep their accents."""
    env = dict(os.environ, LC_MESSAGES="C")
    env.pop("LC_ALL", None)  # it would override LC_MESSAGES
    env.pop("LANGUAGE", None)  # gettext reads it before LC_MESSAGES
    return env


def run(cmd: list, timeout: int = 30) -> tuple:
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            errors="replace",  # a stray byte in the output must not raise
            timeout=timeout,
            env=_english_env(),
        )
        return r.stdout.strip(), r.stderr.strip(), r.returncode
    except FileNotFoundError:
        return "", f"not found: {cmd[0]}", 127
    except subprocess.TimeoutExpired:
        return "", "timeout", 1
    except OSError as e:  # for example: no permission to run it
        return "", str(e), 126


def run_group(cmd: list, timeout: float = 30, env: dict | None = None) -> tuple:
    try:
        p = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            env=env,
            start_new_session=True,
        )
    except FileNotFoundError:
        return "", f"not found: {cmd[0]}", 127
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.communicate(timeout=2)
        except (subprocess.SubprocessError, OSError) as e:
            dbg(f"[run] cleanup after timeout failed: {e}")
        return "", "timeout", 1
    return out.strip(), err.strip(), p.returncode


_SAFE_IDENT_RE = re.compile(r"[A-Za-z0-9@_+][A-Za-z0-9@._+-]*")


def is_safe_ident(s: str) -> bool:
    return bool(s) and _SAFE_IDENT_RE.fullmatch(s) is not None


# shutil.which() instead of spawning `which`
# Only a command that was found is remembered. A missing one is looked up again each time, so a
# tool the user installs while Pakchan is open (yay, flatpak, ...) is seen without a restart.
_CMD_CACHE: set[str] = set()


def cmd_exists(name: str) -> bool:
    if name in _CMD_CACHE:
        return True
    if shutil.which(name) is None:
        return False
    _CMD_CACHE.add(name)
    return True


def write_text_atomic(path, text: str) -> None:
    """Write a file so that it is either the old content or the new one, never half of it: write
    a temporary file next to it, flush that to disk, then rename it over the target. A crash or a
    full disk in the middle leaves the old file alone."""
    path = os.fspath(path)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


AUR_HELPERS = ("yay", "paru")


def aur_helper() -> str | None:
    """The installed AUR helper (yay is preferred over paru), or None."""
    return next((h for h in AUR_HELPERS if cmd_exists(h)), None)


class _TagFormatter(logging.Formatter):
    """Formats a record as "[tag] message": the tag is the logger name without "pakchan."."""

    def format(self, record: logging.LogRecord) -> str:
        record.tag = record.name.removeprefix("pakchan.")
        return super().format(record)


def setup_logging(level: str | None = None, stream=None) -> logging.Handler:
    """Send the app's log lines to stderr as "[tag] message".

    The level comes from `level`, else from the PAKCHAN_LOG environment variable (debug, info,
    warning or error); the default is info. At debug, time and level are added to each line.
    Calling it again replaces the handler, so lines never appear twice.
    """
    numeric = logging.getLevelName((level or os.environ.get("PAKCHAN_LOG") or "info").upper())
    if not isinstance(numeric, int):
        numeric = logging.INFO
    handler = logging.StreamHandler(stream)  # stderr when stream is None
    fmt = "[%(tag)s] %(message)s"
    if numeric <= logging.DEBUG:
        fmt = "%(asctime)s %(levelname)-7s " + fmt
    handler.setFormatter(_TagFormatter(fmt))
    app_log = logging.getLogger("pakchan")
    app_log.handlers[:] = [handler]
    app_log.setLevel(numeric)
    app_log.propagate = False
    return handler
