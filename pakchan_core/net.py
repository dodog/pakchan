"""HTTP access with size limits, per-host pauses, request budgets and the GitHub token."""

import errno
import http.client
import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Optional

from .i18n import _
from .util import cmd_exists, config_home, dbg, dbg_get, dbg_reset, run_group

_GIT_SAFE_OPTS = [
    "-c",
    "protocol.allow=never",
    "-c",
    "protocol.https.allow=always",
    "-c",
    "http.lowSpeedLimit=1000",
    "-c",
    "http.lowSpeedTime=10",
    "-c",
    "credential.helper=",
]


def run_git(cmd: list, timeout: float = 10) -> tuple:
    ctx = fetch_ctx()
    if ctx is not None:
        left = ctx.deadline - time.monotonic()
        if left <= 0:
            ctx.incomplete = True
            raise FetchBudgetExceeded()
        timeout = min(timeout, left)
    env = dict(
        os.environ,
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        LC_ALL="C",
    )
    return run_group([cmd[0], *_GIT_SAFE_OPTS, *cmd[1:]], timeout, env)


_MAX_HTTP_BYTES = 8 * 1024 * 1024


MAX_AUR_GZ_BYTES = 128 * 1024 * 1024


MAX_AUR_JSON_BYTES = 512 * 1024 * 1024


def is_http_url(url: str) -> bool:
    """True only for absolute http(s) URLs."""
    try:
        p = urllib.parse.urlsplit(url or "")
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.netloc)


def _host_is_blocked(host: str) -> bool:
    host = (host or "").strip("[]").lower().rstrip(".")
    if not host:
        return True
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        try:  # shorthand/octal/hex forms such as 127.1 or 0x7f000001
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return False
    return not ip.is_global


def _check_request_url(req) -> None:
    try:
        parts = urllib.parse.urlsplit(req.full_url)
        host = parts.hostname or ""
    except ValueError as e:
        raise urllib.error.URLError(f"bad URL: {e}") from e
    if parts.scheme not in ("http", "https") or _host_is_blocked(host):
        raise urllib.error.URLError(f"blocked URL: {req.full_url}")


# Failure budget: circuit breaker per host, lookup deadline
FETCH_BUDGET_S = 25.0  # limit for one changelog lookup


GIT_BUDGET_S = 20.0  # of which the git fallback may use at most this


_REQ_TIMEOUT_CAP = 10.0  # per-request ceiling while a lookup is running


_HOST_DOWN_S = 600  # how long a failing host is skipped afterwards


_HOST_FAIL_LIMIT = 2  # failures within the window before a host is skipped


_HOST_FAIL_WINDOW = 90


class FetchBudgetExceeded(Exception):
    """The per-lookup deadline has passed."""


# What a network call can raise: urlopen wraps socket and SSL errors in OSError, bad URLs raise
# ValueError (UnicodeError included) or InvalidURL, a broken reply raises HTTPException.
# FetchBudgetExceeded is listed on purpose: where a request is treated as failed (not as a
# reason to abort the whole lookup), running out of time counts as a failed request too.
NET_ERRORS = (OSError, ValueError, http.client.HTTPException, FetchBudgetExceeded)


class _FetchCtx:
    __slots__ = ("deadline", "failed", "incomplete")

    def __init__(self, seconds: float):
        self.deadline = time.monotonic() + seconds
        self.incomplete = False
        self.failed: dict[str, str] = {}


budget_local = threading.local()


def fetch_ctx() -> Optional["_FetchCtx"]:
    return getattr(budget_local, "ctx", None)


def budget_begin(seconds: float) -> "_FetchCtx":
    c = budget_local.ctx = _FetchCtx(seconds)
    return c


def budget_end() -> None:
    budget_local.ctx = None


def note_incomplete() -> None:
    c = fetch_ctx()
    if c is not None:
        c.incomplete = True


# What the OS reports (Gio.NetworkMonitor)
_NET_AVAILABLE: bool | None = None


_UNREACHABLE_ERRNOS = {errno.ENETUNREACH, errno.ENETDOWN, errno.EHOSTUNREACH}


def set_network_available(v: bool) -> None:
    global _NET_AVAILABLE
    _NET_AVAILABLE = v


def _error_kind(exc) -> str:
    """dns | unreachable | refused | timeout | error"""
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, socket.gaierror):
        return "unreachable" if reason.errno == socket.EAI_AGAIN else "dns"
    if getattr(reason, "errno", None) in _UNREACHABLE_ERRNOS:
        return "unreachable"
    if isinstance(reason, ConnectionRefusedError):
        return "refused"
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "timeout"
    return "error"


def _note_failed(host: str, kind: str | None) -> None:
    c = fetch_ctx()
    if c is None:
        return
    c.incomplete = True
    if kind is None or kind == "skipped":
        c.failed.setdefault(host, kind or "error")  # never overwrite the real cause
    else:
        c.failed[host] = kind


def _looks_offline(failed: dict) -> bool:
    """Is the problem our connection rather than the sites?"""
    if _NET_AVAILABLE is False:
        return True
    kinds = {k for k in failed.values() if k != "skipped"}
    return (
        bool(kinds)
        and kinds <= {"dns", "unreachable"}
        and (len(failed) >= 2 or "unreachable" in kinds)
    )


def incomplete_error(failed: dict) -> dict:
    """Error result for a lookup that could not be completed, saying whether it looks
    like our connection or the sites."""
    offline = _looks_offline(failed)
    hosts = sorted(failed)
    shown = ", ".join(hosts[:3])
    if len(hosts) > 3:
        shown = _("{hosts} and {n} more").format(hosts=shown, n=len(hosts) - 3)
    if offline:
        msg = _("No network connection. Connect and press Retry.")
    elif failed and set(failed.values()) == {"ratelimit"}:
        msg = _("Request limit reached on {hosts}. Retry later.").format(hosts=shown)
        if "api.github.com" in failed:
            msg += " " + _("A GitHub token (Preferences → GitHub) raises the limit.")
    elif failed:
        msg = _(
            "Couldn't reach {hosts}, so no changelog could be confirmed. "
            "The site may be down or blocked; retry in a few minutes."
        ).format(hosts=shown)
    else:
        msg = _(
            "Some sources didn't answer in time, so no changelog could be "
            "confirmed. Retry in a few minutes."
        )
    return {
        "versions": [],
        "source": "error",
        "_incomplete": True,
        "_offline": offline,
        "error": msg,
    }


_host_lock = threading.Lock()


_host_down_until: dict[str, float] = {}


_host_down_kind: dict[str, str] = {}  # why a host is paused: "ratelimit", "error"


_host_fails: dict[str, tuple[int, float]] = {}


def host_is_down(host: str) -> bool:
    with _host_lock:
        until = _host_down_until.get(host)
        if until is None:
            return False
        if time.monotonic() < until:
            return True
        del _host_down_until[host]
        _host_down_kind.pop(host, None)
        return False


def host_pause_info(host: str) -> tuple | None:
    with _host_lock:
        until = _host_down_until.get(host)
        if until is None or time.monotonic() >= until:
            return None
        return int(until - time.monotonic()), _host_down_kind.get(host, "error")


def reset_host_state() -> None:
    with _host_lock:
        _host_down_until.clear()
        _host_down_kind.clear()
        _host_fails.clear()


def _mark_host_down(host: str, secs: float, why: str, kind: str | None = None) -> None:
    with _host_lock:
        _host_down_until[host] = time.monotonic() + secs
        _host_down_kind[host] = kind or "error"
        _host_fails.pop(host, None)
    _note_failed(host, kind)
    dbg(f"[net] {host}: {why} — skipping it for {int(secs)} s")


def _note_host_ok(host: str) -> None:
    with _host_lock:
        _host_fails.pop(host, None)


def note_net_failure(host: str, exc: BaseException) -> None:
    """Timeouts, resets, TLS errors, 502/503/504."""
    kind = _error_kind(exc)
    _note_failed(host, kind)
    weight = 2 if kind in ("dns", "unreachable", "refused") else 1
    now = time.monotonic()
    with _host_lock:
        n, last = _host_fails.get(host, (0, 0.0))
        if now - last > _HOST_FAIL_WINDOW:
            n = 0
        n += weight
        trip = n >= _HOST_FAIL_LIMIT
        if not trip:
            _host_fails[host] = (n, now)
    dbg(f"[net] {host}: {type(exc).__name__}: {str(exc)[:80]}")
    if trip:
        _mark_host_down(host, _HOST_DOWN_S, "repeated failures")


def _note_http_status(host: str, resp) -> None:
    status = getattr(resp, "status", None) or getattr(resp, "code", 200)
    hdrs = getattr(resp, "headers", None)

    def hdr(name: str):
        return hdrs.get(name) if hdrs is not None else None

    if status == 429 or (status == 403 and hdr("X-RateLimit-Remaining") == "0"):
        secs = _HOST_DOWN_S
        retry, reset = hdr("Retry-After"), hdr("X-RateLimit-Reset")
        if retry and retry.isdigit():
            secs = int(retry)
        elif reset and reset.isdigit():
            secs = int(reset) - int(time.time())
        _mark_host_down(
            host, max(60, min(secs, 3600)), f"rate limited (HTTP {status})", kind="ratelimit"
        )
    elif status in (502, 503, 504):
        note_net_failure(host, OSError(f"HTTP {status}"))
    else:
        _note_host_ok(host)


def _guard_request(req) -> str:
    _check_request_url(req)
    host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
    if host_is_down(host):
        info = host_pause_info(host)
        limited = info is not None and info[1] == "ratelimit"
        _note_failed(host, "ratelimit" if limited else "skipped")
        mins = max(1, round(info[0] / 60)) if info else 1
        dbg(
            f"[net] {host}: skipped — paused for another ~{mins} min "
            f"({'request limit reached' if limited else 'earlier failures'})"
        )
        raise urllib.error.URLError(f"{host} is temporarily marked unavailable")
    ctx = fetch_ctx()
    req._pk_clamped = False
    if ctx is not None:
        left = ctx.deadline - time.monotonic()
        if left <= 0:
            ctx.incomplete = True
            dbg(f"[budget] {host}: lookup time limit reached, request not sent")
            raise FetchBudgetExceeded()
        t = req.timeout if isinstance(req.timeout, (int, float)) else _REQ_TIMEOUT_CAP
        t = min(t, _REQ_TIMEOUT_CAP)
        req._pk_clamped = left < t
        req.timeout = max(1.0, min(t, left))
    return host


def _track(host: str, fn, req):
    try:
        resp = fn(req)
    except (OSError, http.client.HTTPException) as e:
        if not getattr(req, "_pk_clamped", False):
            note_net_failure(host, e)
        else:
            dbg(f"[net] {host}: request cut short by the lookup time limit")
            note_incomplete()
        raise
    _note_http_status(host, resp)
    return resp


class _SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return _track(_guard_request(req), super().http_open, req)


class _SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return _track(_guard_request(req), super().https_open, req)


def _install_safe_opener() -> None:
    opener = urllib.request.OpenerDirector()
    for h in (
        urllib.request.ProxyHandler(),
        urllib.request.UnknownHandler(),
        _SafeHTTPHandler(),
        _SafeHTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPRedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(h)
    urllib.request.install_opener(opener)


_install_safe_opener()


def read_capped(resp, limit: int = _MAX_HTTP_BYTES) -> bytes:
    chunks, total = [], 0
    ctx = fetch_ctx()
    while True:
        if ctx is not None and time.monotonic() > ctx.deadline:
            ctx.incomplete = True
            raise FetchBudgetExceeded()
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError(f"response larger than {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def gunzip_capped(data: bytes, limit: int) -> bytes:
    out = b""
    while data:
        d = zlib.decompressobj(wbits=31)
        out += d.decompress(data, limit + 1 - len(out))
        if len(out) > limit:
            raise ValueError(f"decompressed data larger than {limit} bytes")
        if not d.eof:
            raise EOFError("truncated gzip stream")
        data = d.unused_data
    return out


_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


_BROWSER_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

# What Pakchan calls itself. Bot-protection proxies such as Anubis (gitlab.archlinux.org) challenge
# every request whose User-Agent contains "Mozilla" and let other clients through, so the
# browser-like headers above are what gets a page blocked there. No "bot" or "Mozilla" in it.
PAKCHAN_UA = "Pakchan (+https://github.com/dodog/pakchan)"
_HONEST_HEADERS = {"User-Agent": PAKCHAN_UA, "Accept": "*/*"}
# Hosts that challenged a browser-like request and answered Pakchan properly: from then on they
# are asked as Pakchan straight away (one request, not two)
_honest_hosts: set[str] = set()


def fetch_parallel(
    urls: list[str], timeout: int = 12, as_json: bool = False, keep_trace: bool = False
) -> dict:
    """Fetch multiple URLs in parallel, return {url: body}."""
    if not urls:
        return {}
    results: dict = {}
    ctx = fetch_ctx()

    def _one(u: str):
        budget_local.ctx = ctx
        dbg_reset()
        got = (http_get_json if as_json else http_get)(u, timeout)
        return got, dbg_get()

    with ThreadPoolExecutor(max_workers=min(len(urls), 6)) as ex:
        futs = {ex.submit(_one, u): u for u in urls}
        for f in as_completed(futs):
            results[futs[f]], trace = f.result()
            if keep_trace:
                for line in trace:
                    dbg(line)
    return results


# Optional GitHub API token
GH_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-]{20,255}")


GH_TOKEN_FILE = config_home() / "pakchan" / "github_token"


_GH_SAVED = "Pakchan's GitHub token setting"


_gh_lock = threading.Lock()


_gh_token: dict[str, Any] = {"resolved": False, "token": None, "source": "", "rejected": set()}


def _github_token_candidates(rejected: set):
    try:
        yield _GH_SAVED, GH_TOKEN_FILE.read_text()[:300].strip()
    except OSError:
        pass
    for var in ("GITHUB_TOKEN", "GH_TOKEN"):
        yield f"the {var} variable", os.environ.get(var, "").strip()
    if "gh auth token" not in rejected and cmd_exists("gh"):
        out, _err, rc = run_group(["gh", "auth", "token"], timeout=5)
        yield "gh auth token", out.strip() if rc == 0 else ""


def _github_token(url: str) -> str | None:
    """The API token to use for this URL: only for api.github.com"""
    try:
        host = urllib.parse.urlsplit(url).hostname
    except ValueError:
        return None
    if host != "api.github.com":
        return None
    with _gh_lock:
        if not _gh_token["resolved"]:
            rejected = _gh_token["rejected"]
            token, source = None, ""
            for src, tok in _github_token_candidates(rejected):
                if not tok or src in rejected:
                    continue
                if not GH_TOKEN_RE.fullmatch(tok):
                    dbg(
                        f"[github] ignoring the token from {src}: it doesn't look like a GitHub token"
                    )
                    continue
                token, source = tok, src
                break
            _gh_token.update(resolved=True, token=token, source=source)
            dbg(
                f"[github] API token: {'from ' + source if token else 'none (60 requests per hour)'}"
            )
        return _gh_token["token"]


def _github_token_rejected(token: str) -> None:
    """GitHub answered 401 for this token: don't use that source again, try the next one."""
    with _gh_lock:
        if _gh_token["token"] != token:
            return  # another thread already dealt with it
        source = _gh_token["source"]
        _gh_token["rejected"].add(source)
        _gh_token.update(resolved=False, token=None)
    dbg(f"[github] the API token from {source} was rejected (HTTP 401) — trying the next source")


def _github_token_changed() -> None:
    """The saved token was replaced or removed."""
    with _gh_lock:
        _gh_token["rejected"].discard(_GH_SAVED)
        _gh_token.update(resolved=False, token=None, source="")


def save_github_token(token: str) -> None:
    """Keep the token in ~/.config/pakchan/github_token, readable only by the user."""
    folder = GH_TOKEN_FILE.parent
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    tmp = GH_TOKEN_FILE.with_name(GH_TOKEN_FILE.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    os.replace(tmp, GH_TOKEN_FILE)
    _github_token_changed()


def remove_github_token() -> None:
    GH_TOKEN_FILE.unlink(missing_ok=True)
    _github_token_changed()


def check_github_token(token: str) -> tuple:
    req = urllib.request.Request(
        "https://api.github.com/rate_limit",
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(read_capped(r))
        return True, (data.get("resources", {}).get("core", {}).get("limit"))
    except urllib.error.HTTPError as e:
        return (False, None) if e.code == 401 else (None, None)
    except NET_ERRORS:
        return None, None


def github_token_status() -> str:
    """For the About dialog"""
    with _gh_lock:
        if _gh_token["token"]:
            return f"authenticated (token from {_gh_token['source']})"
        if _gh_token["rejected"]:
            return (
                f"rejected by GitHub ({', '.join(sorted(_gh_token['rejected']))}) "
                "— anonymous (60 requests/hour)"
            )
        if not _gh_token["resolved"]:
            return "not used yet"
        return "anonymous (60 requests/hour)"


def _http_text(url: str, timeout: int, header_sets: list) -> str | None:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:  # a malformed URL: the request below fails and says so
        host = ""
    if host in _honest_hosts and header_sets[:1] != [_HONEST_HEADERS]:
        header_sets = [_HONEST_HEADERS, *header_sets]
    for headers in header_sets:
        token = _github_token(url)
        try:
            req = urllib.request.Request(
                url, headers={**headers, "Accept-Language": "en-US,en;q=0.9"}
            )
            if token:  # an unredirected header: never forwarded if GitHub redirects elsewhere
                req.add_unredirected_header("Authorization", f"Bearer {token}")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = read_capped(r).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code == 401 and token:
                _github_token_rejected(token)
                return _http_text(url, timeout, header_sets)
            if e.code != 406:
                dbg(f"[http] HTTP {e.code} for {url[:90]}")
                return None
        except NET_ERRORS:
            return None
        else:
            return _unless_challenged(url, timeout, host, headers, body)
    return None


def _unless_challenged(url: str, timeout: int, host: str, headers: dict, body: str) -> str:
    """A browser-like request that is answered with a bot-protection page is asked again as
    Pakchan. Anubis (and similar) answer such pages with HTTP 200, so only the body tells."""
    if "Mozilla" not in headers.get("User-Agent", "") or not is_bot_protection_page(body):
        return body
    dbg(f"[http] {host} sent a bot-protection page to a browser-like request — asking as Pakchan")
    again = _http_text(url, timeout, [_HONEST_HEADERS])  # no "Mozilla" in it: cannot loop
    if again is None or is_bot_protection_page(again):
        dbg(f"[http] {host} does not let Pakchan through either (bot-protection page)")
        return body
    _honest_hosts.add(host)
    dbg(f"[http] {host} answered Pakchan properly — it is asked as Pakchan from now on")
    return again


def http_get(url: str, timeout: int = 14) -> str | None:
    """Send realistic browser headers so release-note sites don't reject requests."""
    return _http_text(
        url,
        timeout,
        [
            {"User-Agent": _BROWSER_UA, "Accept": _BROWSER_ACCEPT},
            {"User-Agent": "Mozilla/5.0", "Accept": "*/*"},
        ],
    )


def http_get_json(url: str, timeout: int = 14):
    """Fetch and parse a JSON API endpoint"""
    body = _http_text(
        url,
        timeout,
        [
            {"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            {"User-Agent": _BROWSER_UA, "Accept": _BROWSER_ACCEPT},
        ],
    )
    if body is None:
        return None
    try:
        return json.loads(body)
    except (ValueError, RecursionError):  # RecursionError: absurdly nested JSON
        if is_bot_protection_page(body):
            host = urllib.parse.urlsplit(url).hostname
            dbg(f"[http] {host} answered {url[:90]} with a bot-protection page, not JSON")
        else:
            dbg(f"[http] the answer from {url[:90]} was not valid JSON")
        return None


_BOT_PAGE_MARKERS = (
    "anubis",  # "Making sure you're not a bot!", "Protected by Anubis"
    "making sure you",
    "just a moment",  # Cloudflare
    "checking your browser",
    "cf-chl",
    "challenge-platform",
    "captcha",
)


def is_bot_protection_page(body: str) -> bool:
    """True for the page a bot-protection service (Anubis, Cloudflare, ...) sends instead of the
    real answer: an HTML page with one of its markers. A plain-text file that only mentions a
    captcha or a challenge is not one."""
    if not body:
        return False
    head = body[:30000].lower()
    if "<html" not in head and "<!doctype" not in head:
        return False
    return any(m in head for m in _BOT_PAGE_MARKERS) or ("cloudflare" in head and "ray id" in head)


def is_offline() -> bool:
    """True once a request failed because there is no network at all (not one site)."""
    return _NET_AVAILABLE is False
