"""HTTP helpers, pauses after rate limits and failures, and the debug-trace lines that explain them."""

import http.server
import threading
import time

from helpers import Checks, load_pakchan

pk = load_pakchan()
pk.core.net._host_is_blocked = lambda host: False  # the test server runs on 127.0.0.1
check = Checks()
requests = []  # (path, Accept-Language) of every request served
agents = []  # the User-Agent of every request served
# What Anubis (gitlab.archlinux.org) sends instead of the page, with HTTP 200
ANUBIS_PAGE = (
    b"<!doctype html><html><head><title>Making sure you're not a bot!</title></head>"
    b"<body>Protected by Anubis</body></html>"
)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        ua, accept = self.headers.get("User-Agent", ""), self.headers.get("Accept", "")
        requests.append((self.path, self.headers.get("Accept-Language")))
        agents.append(ua)
        code, headers, body = 200, {}, b'{"a": 1}'
        if self.path == "/404":
            code, body = 404, b"nope"
        elif self.path == "/500":
            code, body = 500, b"?"
        elif self.path == "/406always":
            code, body = 406, b"x"
        elif self.path == "/406browser":  # accepts only the second header set of http_get
            code, body = (
                (200, b"second") if ua == "Mozilla/5.0" and accept == "*/*" else (406, b"x")
            )
        elif self.path == "/406json":  # rejects "Accept: application/json"
            code, body = (200, b'{"b": 2}') if "Chrome" in ua else (406, b"x")
        elif self.path == "/badjson":
            body = b"not json"
        elif self.path == "/rate":  # a GitHub-style rate limit answer
            code, body = 403, b"{}"
            headers = {
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(time.time()) + 600),
            }
        elif self.path == "/anubis":  # challenges only what looks like a browser ("Mozilla")
            body = ANUBIS_PAGE if "Mozilla" in ua else b'{"real": true}'
        elif self.path == "/deny":  # challenges every client
            body = ANUBIS_PAGE
        elif self.path == "/mentions":  # a plain-text file that talks about captchas
            body = b"# Changelog\n- removed the captcha challenge from the login page\n"
        elif self.path == "/slow":
            time.sleep(2)
        self.send_response(code)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_address[1]}"


def served(function, path):
    """(result, number of requests it took)"""
    requests.clear()
    return function(BASE + path), len(requests)


def traced(function, *args):
    pk.dbg_reset()
    result = function(*args)
    return result, pk.dbg_get()


# ---- http_get / http_get_json: results and how many requests they take
EXPECTED = {  # path: (http_get result, requests, http_get_json result, requests)
    "/ok": ('{"a": 1}', 1, {"a": 1}, 1),
    "/404": (None, 1, None, 1),
    "/500": (None, 1, None, 1),
    "/406always": (None, 2, None, 2),  # one retry with other headers, then gives up
    "/406browser": ("second", 2, None, 2),
    "/406json": ('{"b": 2}', 1, {"b": 2}, 2),
    "/badjson": ("not json", 1, None, 1),
}
for path, (text, n_text, data, n_data) in EXPECTED.items():
    check(
        f"http_get {path}: {text!r} in {n_text} request(s)",
        served(pk.http_get, path) == (text, n_text),
    )
    check(
        f"http_get_json {path}: {data!r} in {n_data} request(s)",
        served(pk.http_get_json, path) == (data, n_data),
    )
requests.clear()
pk.http_get(BASE + "/ok")
check("every request sends Accept-Language", all(lang == "en-US,en;q=0.9" for _, lang in requests))

# ---- a rate-limit answer pauses the host, and the trace says so
pk.reset_host_state()
ctx = pk.budget_begin(25)
result, trace = traced(pk.http_get_json, BASE + "/rate")
check(
    "HTTP 403 with no requests left is recognised as a rate limit",
    result is None
    and any("rate limited (HTTP 403)" in line for line in trace)
    and any("HTTP 403" in line for line in trace),
)
result, trace = traced(pk.http_get_json, BASE + "/ok")
check(
    "next request to that host is skipped; the trace says why and for how long",
    result is None
    and any("skipped — paused for another ~10 min (request limit reached)" in ln for ln in trace),
)
pk.budget_end()
check(
    "the host counts as rate limited, not just 'skipped'", ctx.failed == {"127.0.0.1": "ratelimit"}
)
info = pk.host_pause_info("127.0.0.1")
check(
    "pause info: about 600 s, reason ratelimit",
    info is not None and 590 <= info[0] <= 600 and info[1] == "ratelimit",
)
pk.reset_host_state()
check(
    "resetting clears the pause",
    pk.host_pause_info("127.0.0.1") is None and pk.http_get_json(BASE + "/ok") == {"a": 1},
)

# ---- other traced failures
result, trace = traced(pk.http_get_json, BASE + "/404")
check("a 404 is traced", result is None and any("HTTP 404" in line for line in trace))
result, trace = traced(pk.http_get_json, BASE + "/badjson")
check(
    "an answer that is not JSON is traced",
    result is None and any("not valid JSON" in ln for ln in trace),
)

pk._mark_host_down("x.example", 300, "repeated failures")
pk.dbg_reset()
ctx = pk.budget_begin(25)
pk.http_get_json("http://x.example/")
pk.budget_end()
check(
    "a pause after failures says 'earlier failures' and is not a rate limit",
    any("earlier failures" in line for line in pk.dbg_get())
    and ctx.failed == {"x.example": "skipped"},
)
pk.reset_host_state()

pk.budget_begin(0.0)
time.sleep(0.01)
result, trace = traced(pk.http_get_json, BASE + "/ok")
pk.budget_end()
check(
    "an expired lookup time limit is traced",
    result is None and any("[budget]" in ln and "time limit" in ln for ln in trace),
)
pk.budget_begin(0.5)
result, trace = traced(pk.http_get_json, BASE + "/slow")
pk.budget_end()
check(
    "a request cut short by the time limit is traced",
    result is None and any("cut short" in line for line in trace),
)

# ---- error texts shown to the user
text = pk.incomplete_error({"api.github.com": "ratelimit"})["error"]
check(
    "GitHub limit: names the host and the token menu",
    "Request limit reached on api.github.com" in text and "GitHub token" in text,
)
check(
    "other host limit: no GitHub advice",
    "GitHub token" not in pk.incomplete_error({"gitlab.com": "ratelimit"})["error"],
)
check(
    "two unreachable names look like our connection",
    pk.incomplete_error({"a.example": "dns", "b.example": "dns"})["error"].startswith(
        "No network connection"
    ),
)
check(
    "a timeout names the site",
    "Couldn't reach x.example" in pk.incomplete_error({"x.example": "timeout"})["error"],
)

# ---- connection refused trips the circuit breaker at once (do this last: it pauses 127.0.0.1)
pk.reset_host_state()
result, trace = traced(pk.http_get_json, "http://127.0.0.1:1/x")
info = pk.host_pause_info("127.0.0.1")
check(
    "connection refused: None, host paused for failures",
    result is None and info is not None and info[1] == "error",
)
check("...and the trace says so", any("repeated failures" in line for line in trace))
pk.reset_host_state()

# ---- bot protection: Anubis challenges "Mozilla" clients, and lets other clients through
net = pk.core.net
net._honest_hosts.clear()
HOST = "127.0.0.1"
agents.clear()
result, trace = traced(pk.http_get, BASE + "/anubis")
check(
    "anubis: a challenged browser-like request is asked again as Pakchan, and answered",
    result == '{"real": true}' and len(agents) == 2 and agents[-1] == net.PAKCHAN_UA,
)
check(
    "anubis: ... and the trace says what happened",
    any("bot-protection page to a browser-like request" in line for line in trace)
    and any("answered Pakchan properly" in line for line in trace),
)
check("anubis: the host is remembered", HOST in net._honest_hosts)
check(
    "anubis: from then on one request is enough, sent as Pakchan",
    served(pk.http_get, "/anubis") == ('{"real": true}', 1) and agents[-1] == net.PAKCHAN_UA,
)
check(
    "anubis: JSON look-ups of that host work the same way",
    served(pk.http_get_json, "/anubis") == ({"real": True}, 1),
)
check(
    "anubis: other pages of the host are asked as Pakchan first too",
    served(pk.http_get, "/ok") == ('{"a": 1}', 1) and agents[-1] == net.PAKCHAN_UA,
)
net._honest_hosts.clear()
check(
    "anubis: the first JSON look-up of a challenged host takes two requests and works",
    served(pk.http_get_json, "/anubis") == ({"real": True}, 2),
)

net._honest_hosts.clear()
check(
    "blocked: a host that challenges Pakchan too -> the page comes back after two requests",
    served(pk.http_get, "/deny") == (ANUBIS_PAGE.decode(), 2),
)
check("blocked: ... and the host is not remembered as friendly", HOST not in net._honest_hosts)
result, trace = traced(pk.http_get_json, BASE + "/deny")
check(
    "blocked: JSON look-up gives None, and the trace names the bot-protection page",
    result is None
    and any("does not let Pakchan through" in line for line in trace)
    and any("bot-protection page, not JSON" in line for line in trace),
)
net._honest_hosts.clear()
check(
    "a plain-text file that mentions captcha and challenge is not taken for a bot page",
    served(pk.http_get, "/mentions")[1] == 1 and HOST not in net._honest_hosts,
)

page = pk.is_bot_protection_page
check(
    "bot page: Anubis challenge, Anubis refusal, Cloudflare challenge and block page",
    page(ANUBIS_PAGE.decode())
    and page("<html><body><h1>Oh noes!</h1>Protected by Anubis. Access Denied</body></html>")
    and page("<!DOCTYPE html><html><title>Just a moment...</title></html>")
    and page("<html>Attention Required! | Cloudflare ... Cloudflare Ray ID: 8a1b</html>"),
)
check(
    "bot page: text files and ordinary pages are not",
    not page("")
    and not page("Changelog\n- removed the captcha challenge, thanks to Cloudflare and Anubis")
    and not page("<html><body><h1>Release notes</h1><p>New features</p></body></html>")
    and not page('{"error": "challenge"}'),
)

server.shutdown()
check.finish()
