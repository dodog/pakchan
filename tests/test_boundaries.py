#!/usr/bin/env python3
"""Exception handling: what happens when something breaks that nobody planned for.

- thread entry points catch the crash, log a traceback and still tell the window the work is over
  (otherwise a spinner or a "Reading…" label would stay up for ever)
- the narrowed handlers still absorb the failures that really happen (a damaged cache or database,
  a malformed URL, a bad download) ...
- ... and no longer hide a plain bug: a RuntimeError or KeyError now reaches the boundary above
- a lookup that runs out of time is still treated like a failed request, not as an abort
"""

import gzip
import io
import logging
import tempfile
import threading
import types
from pathlib import Path

from helpers import Checks, load_pakchan

pk = load_pakchan()
check = Checks()
net = pk.core.net
folder = Path(tempfile.mkdtemp())


class Records(logging.Handler):
    """Collects the log records of the whole app."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def tracebacks(self, logger_name):
        return [
            r
            for r in self.records
            if r.name == logger_name and r.levelno >= logging.ERROR and r.exc_info
        ]


records = Records()
app_log = logging.getLogger("pakchan")
app_log.addHandler(records)
app_log.setLevel(logging.DEBUG)
app_log.propagate = False


def boom(*_a, **_k):
    raise RuntimeError("injected failure")


class FakeGLib:
    """Stands in for GLib: idle_add only records what the thread asked the window to do."""

    def __init__(self):
        self.calls = []

    def idle_add(self, fn, *args):
        self.calls.append((getattr(fn, "__name__", fn), args))

    def called(self, name):
        return [args for fn, args in self.calls if fn == name]


class Window:
    """Just enough of a window for the thread bodies, which only call back into it."""

    def __getattr__(self, name):
        if name.startswith("_"):
            fn = lambda *a, **k: None  # noqa: E731
            fn.__name__ = name
            return fn
        raise AttributeError(name)


class SyncThread:
    """threading.Thread that runs its target right away, in the caller's thread."""

    def __init__(self, target=None, args=(), daemon=None, **_k):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def patched(module, **names):
    """Context-free helper: set names on a module, return the old values for restoring."""
    old = {n: getattr(module, n) for n in names}
    for n, v in names.items():
        setattr(module, n, v)
    return old


def restore(module, old):
    for n, v in old.items():
        setattr(module, n, v)


def survives(function, *args):
    """(returned, raised) - True when the call did not raise."""
    try:
        function(*args)
        return True
    except BaseException:
        return False


# ======================================================================================
# 1. Thread entry points: crash -> log with traceback -> the window is still told
# ======================================================================================
pkg = types.SimpleNamespace(name="demo", changelog=None, repo="pacman")

# -- loading: the package list
mod = pk.core.loading
glib = FakeGLib()
old = patched(mod, GLib=glib, get_all_packages_fast=boom)
records.records.clear()
check(
    "loading: a crash while reading the package list does not escape the thread",
    survives(mod.LoadingMixin._fetch_all, Window()),
)
check(
    "loading: ... the window still gets a result (an empty list, so the spinner ends)",
    glib.called("_on_loaded") == [([], {}, False)],
)
check("loading: ... and the traceback is logged", len(records.tracebacks("pakchan.loading")) == 1)
restore(mod, old)

# -- loading: the online update check ({} means "could not check")
glib = FakeGLib()
old = patched(mod, GLib=glib, check_updates_online=boom)
records.records.clear()
check(
    "loading: a crash in the online update check does not escape",
    survives(mod.LoadingMixin._bg_updates, Window(), None),
)
check(
    "loading: ... the window gets {} (couldn't check) and the traceback is logged",
    glib.called("_on_updates_checked") == [({},)]
    and len(records.tracebacks("pakchan.loading")) == 1,
)
restore(mod, old)

# -- loading: enrich keeps the old guarantee (the busy state always ends) and now logs too
glib = FakeGLib()
old = patched(mod, GLib=glib, enrich_pkg=boom)
records.records.clear()
check(
    "loading: a crash while enriching does not escape the thread",
    survives(mod.LoadingMixin._enrich_bg, Window(), pkg),
)
check(
    "loading: ... the window is still told it is done, and the traceback is logged",
    len(glib.called("_enrich_done")) == 1 and len(records.tracebacks("pakchan.loading")) == 1,
)
restore(mod, old)

# -- detail: the Files tab
mod = pk.core.detail
glib = FakeGLib()
old = patched(mod, GLib=glib, run=boom)
records.records.clear()
check(
    "detail: a crash while listing the files does not escape the thread",
    survives(mod.DetailMixin._bg_files, Window(), pkg),
)
check(
    'detail: ... the tab is told there are no files (so "Reading…" goes away), traceback logged',
    glib.called("_files_done") == [(pkg, [], 0)] and len(records.tracebacks("pakchan.detail")) == 1,
)
restore(mod, old)

# -- detail: the Files tab cuts a long list, and says how many files are not shown
glib = FakeGLib()
listing = "\n".join(f"somepkg /usr/share/somepkg/file{i}" for i in range(85))
old = patched(mod, GLib=glib, run=lambda cmd, timeout=30: (listing, "", 0))
win = Window()
win._FILES_SHOWN = mod.DetailMixin._FILES_SHOWN
mod.DetailMixin._bg_files(win, pkg)
(_pkg, shown_paths, not_shown) = glib.called("_files_done")[0]
check(
    "detail: a long file list is cut at the limit, the paths are listed without the package name",
    len(shown_paths) == mod.DetailMixin._FILES_SHOWN
    and shown_paths[0] == "/usr/share/somepkg/file0",
)
check("detail: ... and the number of files that are not shown is passed on", not_shown == 85 - 80)
glib = FakeGLib()
restore(mod, old)
old = patched(mod, GLib=glib, run=lambda cmd, timeout=30: ("a /usr/bin/a\na /usr/bin/b", "", 0))
mod.DetailMixin._bg_files(win, pkg)
check(
    "detail: a short list has nothing left over",
    glib.called("_files_done") == [(pkg, ["/usr/bin/a", "/usr/bin/b"], 0)],
)
restore(mod, old)

# -- detail: the changelog (a last resort behind fetch_changelog's own handler)
glib = FakeGLib()
cl_pkg = types.SimpleNamespace(name="demo", changelog=None)
old = patched(mod, GLib=glib, fetch_changelog=boom)
records.records.clear()
check(
    "detail: a crash in the changelog lookup does not escape the thread",
    survives(mod.DetailMixin._bg_cl, Window(), cl_pkg),
)
check(
    "detail: ... the package gets an error result, the window is told, traceback logged",
    cl_pkg.changelog
    and cl_pkg.changelog.get("source") == "error"
    and len(glib.called("_cl_done")) == 1
    and len(records.tracebacks("pakchan.detail")) == 1,
)
restore(mod, old)

# -- detail: the PKGBUILD tab
glib = FakeGLib()
old = patched(mod, GLib=glib, fetch_aur_pkgbuild=boom)
records.records.clear()
check(
    "detail: a crash while fetching the PKGBUILD is reported to the tab with an error text",
    survives(mod.DetailMixin._bg_pkgbuild, Window(), pkg)
    and len(glib.called("_pkgbuild_done")) == 1
    and glib.called("_pkgbuild_done")[0][1] is None
    and "unexpected error" in glib.called("_pkgbuild_done")[0][2],
)
check("detail: ... and the traceback is logged", len(records.tracebacks("pakchan.pkgbuild")) == 1)
restore(mod, old)

# -- preferences: the GitHub token check ((None, None) means "could not check")
mod = pk.core.preferences
glib = FakeGLib()
old = patched(mod, GLib=glib, check_github_token=boom)
records.records.clear()
check(
    "preferences: a crash while checking the token does not escape the thread",
    survives(mod.PrefsMixin._bg_check_github_token, Window(), "ghp_x"),
)
check(
    "preferences: ... the dialog is told the check was inconclusive, traceback logged",
    glib.called("_github_token_checked") == [("ghp_x", None, None)]
    and len(records.tracebacks("pakchan.prefs")) == 1,
)
restore(mod, old)

# -- available: the Flatpak search (the "searching" marker must be cleared)
mod = pk.core.available
glib = FakeGLib()
win = Window()
win._fp_searching, win._fp_done = set(), {}
old = patched(
    mod,
    GLib=glib,
    flatpak_search=boom,
    cmd_exists=lambda c: True,
    threading=types.SimpleNamespace(Thread=SyncThread),
)
records.records.clear()
check(
    "available: a crash in the Flatpak search does not escape the thread",
    survives(mod.AvailableMixin._start_flatpak_search, win, "firefox"),
)
check(
    "available: ... the window is still told the search ended, traceback logged",
    glib.called("_flatpak_search_done") == [("firefox",)]
    and len(records.tracebacks("pakchan.aur-meta")) == 1,
)
restore(mod, old)

# -- apply: reading the output of a running update
mod = pk.core.apply


class BrokenOut:
    def __iter__(self):
        raise OSError("pipe broke")

    def close(self):
        pass


glib = FakeGLib()
old = patched(mod, GLib=glib)
records.records.clear()
check(
    "apply: a crash while reading the update output does not escape the thread",
    survives(
        mod.ApplyMixin._read_update_output,
        Window(),
        types.SimpleNamespace(stdout=BrokenOut(), wait=lambda: 0),
    ),
)
check(
    "apply: ... the dialog is still told the update ended (status -1), traceback logged",
    glib.called("_update_finished") == [(-1,)] and len(records.tracebacks("pakchan")) == 1,
)
restore(mod, old)
good = types.SimpleNamespace(stdout=io.StringIO("line 1\nline 2\n"), wait=lambda: 0)
glib = FakeGLib()
old = patched(mod, GLib=glib)
mod.ApplyMixin._read_update_output(Window(), good)
check(
    "apply: a normal update still streams its lines and reports its exit status",
    [a[0] for a in glib.called("_append_update_output")] == ["line 1\n", "line 2\n"]
    and glib.called("_update_finished") == [(0,)],
)
restore(mod, old)

# -- apply: the removal preview and one PKGBUILD review
glib = FakeGLib()
old = patched(mod, GLib=glib, pacman_removal_preview=boom)
records.records.clear()
check(
    "apply: a crash in the removal preview does not escape; the dialog gets (None, None)",
    survives(mod.ApplyMixin._bg_preview, Window(), [], ["x"], [])
    and glib.called("_preview_done") == [([], (None, None), (None, None))],
)
check(
    "apply: ... and the traceback is logged (it used to be one line)",
    len(records.tracebacks("pakchan.remove-preview")) == 1,
)
restore(mod, old)

# -- mappings: the lock must be released and the crash logged
mod = pk.core.mappings
old = patched(
    mod,
    _refresh_mappings_now=boom,
    threading=types.SimpleNamespace(
        Thread=SyncThread, Lock=threading.Lock, Event=threading.Event, RLock=threading.RLock
    ),
)
records.records.clear()
check(
    "mappings: a crash in the background refresh does not escape the thread",
    survives(mod.refresh_mappings_bg),
)
got = mod._mappings_lock.acquire(blocking=False)
check("mappings: ... the lock was released (a later refresh can start)", got)
if got:
    mod._mappings_lock.release()
check("mappings: ... and the traceback is logged", len(records.tracebacks("pakchan.mappings")) == 1)
restore(mod, old)

# -- aur / flatpak index: the thread wrappers
mod = pk.core.aur
old = patched(mod, _refresh_aur_meta_now=boom)
records.records.clear()
check(
    "aur: a crash at the start of the index refresh does not escape the thread",
    survives(mod._refresh_aur_meta_thread) and len(records.tracebacks("pakchan.aur-meta")) == 1,
)
restore(mod, old)
mod = pk.core.flatpak_index
old = patched(mod, _flatpak_index=boom)
records.records.clear()
check(
    "flatpak: a crash while reading the catalogs in the background does not escape the thread",
    survives(mod._flatpak_index_thread) and len(records.tracebacks("pakchan.flatpak")) == 1,
)
restore(mod, old)

# -- updates: one crashing check is "failed" (None), the others still report
mod = pk.core.updates
old = patched(mod, _pending_pacman_updates_online=boom, cmd_exists=lambda c: False)
records.records.clear()
result = mod.check_updates_online(None)
check(
    "updates: a crashing online check comes back as None (failed), not as an exception",
    result == {"pacman": None} and len(records.tracebacks("pakchan.updates")) == 1,
)
restore(mod, old)

# ======================================================================================
# 2. A lookup that runs out of time is still a failed request, not an abort
# ======================================================================================
check(
    "net: NET_ERRORS lists FetchBudgetExceeded on purpose",
    issubclass(net.FetchBudgetExceeded, net.NET_ERRORS),
)
ctx = net.budget_begin(0)  # a deadline that has already passed
ctx.deadline = 0


class SlowReply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


old = patched(net, _host_is_blocked=lambda host: False)
real_urlopen = net.urllib.request.urlopen
net.urllib.request.urlopen = lambda req, timeout=None: SlowReply(b"x" * 10)
try:
    result, raised = net.http_get("http://example.invalid/page"), False
except net.FetchBudgetExceeded:
    result, raised = None, True
net.urllib.request.urlopen = real_urlopen
check(
    "net: a deadline that passes while reading a reply makes http_get return None, not raise",
    result is None and not raised,
)
check("net: ... and the lookup is marked incomplete (so the window says why)", ctx.incomplete)
net.budget_end()
restore(net, old)

# ======================================================================================
# 3. The narrowed handlers still absorb the failures that really happen
# ======================================================================================
# -- cache file damaged: not JSON, not text at all, or unreadable
cache = pk.core.cache
cache.CHANGELOG_DB = folder / "cl.json"
cache.CACHE_DIR = folder
for label, content in (("not JSON", b"{oops"), ("not UTF-8", b"\xff\xfe\x00bad"), ("empty", b"")):
    cache.CHANGELOG_DB.write_bytes(content)
    cache.CL_DB = {"stale": 1}
    ok = survives(cache.cl_db_load)
    check(
        f"cache: a changelog cache that is {label} is dropped, not a crash",
        ok and cache.CL_DB == {},
    )
cache.CHANGELOG_DB.unlink()
cache.CHANGELOG_DB.mkdir()  # a directory where the file should be: OSError on read
cache.CL_DB = {"stale": 1}
check(
    "cache: an unreadable cache file is dropped, not a crash",
    survives(cache.cl_db_load) and cache.CL_DB == {},
)
cache.CHANGELOG_DB.rmdir()

# -- AUR dump damaged
aur = pk.core.aur
check(
    "aur: garbage instead of gzip gives an empty result",
    aur._parse_aur_meta(b"not gzip at all") == {},
)
check(
    "aur: a truncated gzip gives an empty result",
    aur._parse_aur_meta(gzip.compress(b'[{"Name": "x"}]')[:-6]) == {},
)
check(
    "aur: gzip with invalid JSON gives an empty result",
    aur._parse_aur_meta(gzip.compress(b"{nope")) == {},
)
check(
    "aur: JSON nested absurdly deep gives an empty result, not a RecursionError",
    aur._parse_aur_meta(gzip.compress(b"[" * 200000)) == {},
)

# -- pacman sync database damaged
db = pk.core.local_db
db.PACMAN_SYNC = folder / "sync"
db.PACMAN_SYNC.mkdir()
(db.PACMAN_SYNC / "core.db").write_bytes(b"this is not a tar.gz")
(db.PACMAN_SYNC / "extra.db").write_bytes(gzip.compress(b"not a tar inside gzip"))
check(
    "local_db: damaged sync databases are skipped, not a crash",
    survives(db.read_sync_db) and db.read_sync_db()[:2] == (set(), {}),
)

# -- malformed URLs (homepages are scraped, so these do turn up)
old = patched(net, _host_is_blocked=lambda host: False)
bad_urls = [
    "http://127.0.0.1:99999999/",
    "http://[::1/",
    "http://exa mple.com/",
    "http://127.0.0.1:abc/",
    "http://" + "a" * 70 + ".invalid/",
    "http://a..b/",
    "http://127.0.0.1:1/\x00",
    "ftp://127.0.0.1:1/",
]
check(
    "net: malformed URLs make http_get return None, never raise",
    all(survives(net.http_get, u, 2) and net.http_get(u, 2) is None for u in bad_urls),
)
restore(net, old)
old = patched(net, _http_text=lambda *a, **k: "this is not json")
check("net: a reply that is not JSON gives None", net.http_get_json("http://x/") is None)
restore(net, old)
old = patched(net, _http_text=lambda *a, **k: "[" * 200000)
check(
    "net: JSON nested absurdly deep gives None, not a RecursionError",
    net.http_get_json("http://x/") is None,
)
restore(net, old)

# ======================================================================================
# 4. ... and no longer hide a plain bug
# ======================================================================================
cache.CHANGELOG_DB.write_text("{}")
old = patched(cache, json=types.SimpleNamespace(loads=lambda s: {}["missing"], dumps=boom))
check(
    "cache: a bug (KeyError) while loading is no longer swallowed", not survives(cache.cl_db_load)
)
restore(cache, old)

old = patched(aur, gunzip_capped=boom)
check(
    "aur: a bug (RuntimeError) while parsing the dump is no longer swallowed",
    not survives(aur._parse_aur_meta, b"x"),
)
restore(aur, old)

old = patched(net, _host_is_blocked=lambda host: False)
net.urllib.request.urlopen = boom
check(
    "net: a bug (RuntimeError) inside a request is no longer swallowed by http_get",
    not survives(net.http_get, "http://example.invalid/"),
)
net.urllib.request.urlopen = real_urlopen
restore(net, old)

# ======================================================================================
# 5. Every broad handler that is left logs a traceback, re-raises, or says why it is there
# ======================================================================================
import ast

from helpers import ROOT


def broad_handlers_without_reason():
    found = []
    for path in [ROOT / "pakchan.py", *sorted((ROOT / "pakchan_core").rglob("*.py"))]:
        source = path.read_text()
        lines = source.splitlines()
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.ExceptHandler):
                continue
            names = (
                []
                if node.type is None
                else (node.type.elts if isinstance(node.type, ast.Tuple) else [node.type])
            )
            broad = node.type is None or any(
                isinstance(n, ast.Name) and n.id in ("Exception", "BaseException") for n in names
            )
            if not broad:
                continue
            body = list(ast.walk(ast.Module(body=node.body, type_ignores=[])))
            logs = any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "exception"
                for n in body
            ) or any(isinstance(n, ast.keyword) and n.arg == "exc_info" for n in body)
            reraises = any(isinstance(n, ast.Raise) for n in body)
            says_why = "noqa: BLE001" in lines[node.lineno - 1]
            if not (logs or reraises or says_why):
                found.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    return found


leftover = broad_handlers_without_reason()
check(
    "no broad `except Exception` is left that neither logs a traceback, re-raises nor says why"
    + (f" ({', '.join(leftover)})" if leftover else ""),
    not leftover,
)

check.finish()
