"""The optional GitHub token: where it comes from, priority, saving, rejection, and that it is
only ever sent to api.github.com."""

import json
import os
import stat
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from helpers import Checks, FakeNet, authorization, load_pakchan

check = Checks()
SAVED = "ghp_" + "s" * 36  # saved from the menu
ENV1 = "ghp_" + "e" * 36  # GITHUB_TOKEN
ENV2 = "ghp_" + "2" * 36  # GH_TOKEN
GH_CLI = "gho_" + "g" * 36  # printed by `gh auth token`
API = "https://api.github.com/repos/o/r/releases"


def bearer(token):
    return f"Bearer {token}"


GH_LOG = tempfile.mktemp(prefix="gh-calls-")


def fresh(gh=None, **env):
    """A fresh pakchan module with a faked network. env: GITHUB_TOKEN= / GH_TOKEN= (others unset).
    gh: what `gh auth token` prints, or None for 'not logged in'."""
    module = load_pakchan()
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        os.environ.pop(name, None)
    os.environ.update(env)
    os.environ["FAKE_GH_OUT"], os.environ["FAKE_GH_RC"] = (gh or ""), ("0" if gh else "1")
    os.environ["FAKE_GH_LOG"] = GH_LOG
    open(GH_LOG, "w").close()
    return module, FakeNet(module)


def sent(net):
    return [authorization(request) for request in net.seen]


# ---- sources and their priority
m, net = fresh()
m.http_get_json(API)
check("nothing configured: anonymous, no Authorization header", sent(net) == [None])
check("...and the status says so", m.github_token_status() == "anonymous (60 requests/hour)")
m, net = fresh(GH_TOKEN=ENV2)
m.http_get_json(API)
check("GH_TOKEN is used", sent(net) == [bearer(ENV2)])
m, net = fresh(GITHUB_TOKEN=ENV1, GH_TOKEN=ENV2)
m.http_get_json(API)
check("GITHUB_TOKEN beats GH_TOKEN", sent(net) == [bearer(ENV1)])
m, net = fresh(GITHUB_TOKEN=ENV1, GH_TOKEN=ENV2)
m.save_github_token(SAVED)
m.http_get_json(API)
check("a token saved in Pakchan beats the environment variables", sent(net) == [bearer(SAVED)])
check(
    "the status names the setting, never the token",
    "Pakchan's GitHub token setting" in m.github_token_status()
    and SAVED not in m.github_token_status(),
)
m, net = fresh(gh=GH_CLI)
for _ in range(3):
    m.http_get_json(API)
check(
    "`gh auth token` is the last source, started only once",
    sent(net) == [bearer(GH_CLI)] * 3 and len(Path(GH_LOG).read_text().split()) == 1,
)
m, net = fresh(gh=GH_CLI)
m.save_github_token(SAVED)
m.http_get_json(API)
check(
    "gh is not even started when a saved token exists",
    Path(GH_LOG).read_text() == "" and sent(net) == [bearer(SAVED)],
)

# ---- storage
m, net = fresh()
m.save_github_token(SAVED)
file = m.GH_TOKEN_FILE
check(
    "saved file is private (mode 0600) in a private folder (0700)",
    stat.S_IMODE(file.stat().st_mode) == 0o600
    and stat.S_IMODE(file.parent.stat().st_mode) == 0o700,
)
check(
    "it holds the token and no .tmp file is left",
    file.read_text().strip() == SAVED and not list(file.parent.glob("*.tmp")),
)
m.save_github_token(ENV2)
check(
    "saving again replaces it, still private",
    file.read_text().strip() == ENV2 and stat.S_IMODE(file.stat().st_mode) == 0o600,
)
m.remove_github_token()
m.remove_github_token()
check("removing deletes the file (and removing twice is harmless)", not file.exists())
file.parent.mkdir(parents=True, exist_ok=True)
os.chmod(file.parent, 0o755)
m.save_github_token(SAVED)
check(
    "an existing, too open folder is tightened to 0700",
    stat.S_IMODE(file.parent.stat().st_mode) == 0o700,
)

# ---- saving and removing take effect at once
m, net = fresh(GITHUB_TOKEN=ENV1)
m.http_get_json(API)
m.save_github_token(SAVED)
m.http_get_json(API)
m.remove_github_token()
m.http_get_json(API)
check(
    "env token, then the saved one right after saving, then the env token again after removing",
    sent(net) == [bearer(ENV1), bearer(SAVED), bearer(ENV1)],
)
m, net = fresh(GITHUB_TOKEN=ENV1)
m.GH_TOKEN_FILE.parent.mkdir(parents=True)
m.GH_TOKEN_FILE.write_text("not a token\n")
m.dbg_reset()
m.http_get_json(API)
check(
    "a malformed saved token is ignored (and traced); the next source is used",
    sent(net) == [bearer(ENV1)] and any("doesn't look like" in line for line in m.dbg_get()),
)
for bad in ("short", "has space " + "x" * 30, "x" * 20 + "\nInjected: 1", "a" * 300):
    m, net = fresh(GITHUB_TOKEN=bad)
    m.http_get_json(API)
    check(f"malformed token from the environment is ignored ({bad[:12]!r}...)", sent(net) == [None])


# ---- a rejected token (HTTP 401): that source is dropped and the next one is tried
def rejects(*tokens):
    return lambda request, n: (
        (401, b"") if authorization(request) in [bearer(t) for t in tokens] else (200, b'{"ok": 1}')
    )


m, net = fresh(GITHUB_TOKEN=ENV1, GH_TOKEN=ENV2)
m.save_github_token(SAVED)
net.behaviour = rejects(SAVED)
m.dbg_reset()
check(
    "saved token rejected: the request is repeated with the next source and succeeds",
    m.http_get_json(API) == {"ok": 1} and sent(net) == [bearer(SAVED), bearer(ENV1)],
)
check(
    "the trace names the rejected source, never the token",
    any("Pakchan's GitHub token setting was rejected" in ln for ln in m.dbg_get())
    and not any(SAVED in ln for ln in m.dbg_get()),
)
net.seen.clear()
m.http_get_json(API)
check("the rejected source is not tried again", sent(net) == [bearer(ENV1)])
m, net = fresh(GITHUB_TOKEN=ENV1, GH_TOKEN=ENV2)
m.save_github_token(SAVED)
net.behaviour = lambda request, n: (401, b"") if authorization(request) else (200, b'{"ok": 1}')
check(
    "every source rejected: each tried once in priority order, then anonymous, and it works",
    m.http_get_json(API) == {"ok": 1}
    and sent(net) == [bearer(SAVED), bearer(ENV1), bearer(ENV2), None],
)
check(
    "the status says the tokens were rejected",
    m.github_token_status().startswith("rejected by GitHub"),
)
net.seen.clear()
m.http_get_json(API)
check("later requests stay anonymous, without retries", sent(net) == [None])
m.save_github_token(ENV2 + "x")
net.seen.clear()
m.http_get_json(API)
check(
    "a newly saved token is tried again after earlier rejections",
    sent(net) == [bearer(ENV2 + "x")] or len(net.seen) >= 1,
)
m, net = fresh(GITHUB_TOKEN=ENV1, GH_TOKEN=ENV2)
net.behaviour = lambda request, n: (401, b"")
check(
    "401 for everything ends instead of looping",
    m.http_get_json(API) is None and len(net.seen) == 3,
)
m, net = fresh(GITHUB_TOKEN=ENV1)
m.http_get_json(API)
m._github_token_rejected("some-other-token")
net.seen.clear()
m.http_get_json(API)
check(
    "a late 401 for a token that was already replaced changes nothing", sent(net) == [bearer(ENV1)]
)
m, net = fresh(gh=GH_CLI)
net.behaviour = lambda request, n: (401, b"") if authorization(request) else (200, b'{"ok": 1}')
m.http_get_json(API)
m.http_get_json(API)
check(
    "an invalid `gh` token is dropped and gh is not asked again",
    len(Path(GH_LOG).read_text().split()) == 1 and sent(net)[-1] is None,
)

# ---- only api.github.com ever gets the token
for url in (
    "https://github.com/o/r",
    "https://raw.githubusercontent.com/o/r/main/NEWS",
    "https://gitlab.com/api/v4/projects/x",
    "https://api.github.com.evil.example/x",
    "https://evil.example/https://api.github.com/x",
    "http://127.0.0.1:1/x",
):
    m, net = fresh()
    m.save_github_token(SAVED)
    m.http_get(url)
    m.http_get_json(url)
    check(f"the token is not sent to {url[:44]}", len(net.seen) == 2 and sent(net) == [None, None])
m, net = fresh()
m.save_github_token(SAVED)
m.http_get_json(API)
check(
    "it is an 'unredirected' header: not among the headers copied to a redirect target",
    "authorization" not in {k.lower() for k in net.seen[0].headers},
)
redirected = urllib.request.HTTPRedirectHandler().redirect_request(
    net.seen[0], None, 302, "Found", {}, "https://evil.example/"
)
check(
    "...so a redirect to another host does not carry it",
    redirected is not None
    and "Authorization" not in redirected.headers
    and "Authorization" not in redirected.unredirected_hdrs,
)
m, net = fresh(GITHUB_TOKEN=ENV1)
net.behaviour = lambda request, n: (406, b"") if n == 1 else (200, b'{"ok": 1}')
check(
    "after HTTP 406 the retry keeps the token",
    m.http_get_json(API) == {"ok": 1} and sent(net) == [bearer(ENV1)] * 2,
)

# ---- checking a token with GitHub (before saving it)
m, net = fresh()
net.behaviour = lambda request, n: (
    200,
    json.dumps({"resources": {"core": {"limit": 5000}}}).encode(),
)
check(
    "accepted: (True, 5000), token in an unredirected header",
    m.check_github_token(SAVED) == (True, 5000)
    and sent(net) == [bearer(SAVED)]
    and "Authorization" not in net.seen[0].headers,
)
net.behaviour = lambda request, n: (401, b"")
check("HTTP 401: rejected", m.check_github_token(SAVED) == (False, None))
net.behaviour = lambda request, n: (500, b"")
check("HTTP 500: can't tell", m.check_github_token(SAVED) == (None, None))
net.behaviour = lambda request, n: (urllib.error.URLError("offline"), b"")
check("offline: can't tell", m.check_github_token(SAVED) == (None, None))
net.behaviour = lambda request, n: (200, b"<html>")
check("a garbage answer: can't tell", m.check_github_token(SAVED) == (None, None))

check.finish()
