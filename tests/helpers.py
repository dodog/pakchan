"""Shared helpers for the Pakchan tests. Run everything with: python3 tests/run_tests.py

The tests never touch the network, the real package databases or your real GitHub token:
the network is faked (local servers, stubbed functions), `pacman`/`vercmp`/`yay`/`gh` are
small fake scripts created in a temporary folder, and XDG_CONFIG_HOME points at a temp folder.
"""

import importlib.util
import io
import os
import sys
import tempfile
import types
import urllib.error
import urllib.request
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
PAKCHAN = ROOT / "pakchan.py"

# Fake command line tools (shell scripts). Behaviour is chosen with environment variables.
FAKE_SCRIPTS = {
    # `vercmp A B`: 1 if A > B, 0 if equal, -1 otherwise (plain string comparison is enough here).
    # Every call is logged to $FAKE_VERCMP_LOG when that is set.
    "vercmp": r"""#!/bin/sh
[ -n "$FAKE_VERCMP_LOG" ] && echo x >> "$FAKE_VERCMP_LOG"
if [ "$1" = "$2" ]; then echo 0; elif [ "$1" \> "$2" ]; then echo 1; else echo -1; fi
""",
    "yay": "#!/bin/sh\nexit 0\n",
    # `pacman`: answers `-Rs --print ...` according to $FAKE_PAC and `-S --print ...` according
    # to $FAKE_PAC_S. Like the real one it refuses
    # -n (--nosave) together with --print.
    "pacman": r"""#!/bin/sh
[ -n "$FAKE_PAC_LOG" ] && echo "args: $*  LC_ALL=$LC_ALL" >> "$FAKE_PAC_LOG"
case "$1" in
  -Rns|-Rn*) echo "error: invalid option: '--nosave' and '--print' may not be used together" >&2; exit 1 ;;
  -S)  # `-S --print --print-format '%n %v' -- targets`; $FAKE_PAC_S: deps | breaks | broken
       if [ "$FAKE_PAC_S" = breaks ]; then
         echo "error: failed to prepare transaction (could not satisfy dependencies)" >&2
         echo ":: installing libdep (3.0-1) breaks dependency 'libdep<3' required by other" >&2; exit 1
       fi
       if [ "$FAKE_PAC_S" = broken ]; then echo "error: target not found: x" >&2; exit 1; fi
       for a in "$@"; do case "$a" in -*|*%*) ;; *) printf '%s 9.9-1\n' "$a" ;; esac; done
       [ "$FAKE_PAC_S" = deps ] && printf 'libdep 3.0-1\nlibold 2.0-1\n'
       exit 0 ;;
esac
case "$FAKE_PAC" in
  extra)  printf 'mousepad\nlibfoo\nlibbar\n' ;;
  none)   printf 'mousepad\n' ;;
  refuse) echo "error: failed to prepare transaction (could not satisfy dependencies)" >&2
          echo ":: gedit-dark-variant: requires gedit" >&2; exit 1 ;;
  root)   echo "error: you cannot perform this operation unless you are root." >&2; exit 1 ;;
  slow)   sleep 2; printf 'mousepad\n' ;;
esac
""",
    # `gh auth token` prints $FAKE_GH_OUT and exits with $FAKE_GH_RC (default 1 = not logged in).
    # Every call is logged to $FAKE_GH_LOG when that is set.
    "gh": r"""#!/bin/sh
[ -n "$FAKE_GH_LOG" ] && echo call >> "$FAKE_GH_LOG"
if [ "$1 $2" = "auth token" ]; then echo "$FAKE_GH_OUT"; exit ${FAKE_GH_RC:-1}; fi
exit 1
""",
}

_fake_bin = None


def _ensure_fake_bin():
    """Create the fake tools once per process and put them first on PATH."""
    global _fake_bin
    if _fake_bin is None:
        _fake_bin = Path(tempfile.mkdtemp(prefix="pakchan-fakebin-"))
        for name, text in FAKE_SCRIPTS.items():
            script = _fake_bin / name
            script.write_text(text)
            script.chmod(0o755)
        os.environ["PATH"] = f"{_fake_bin}{os.pathsep}{os.environ['PATH']}"
        os.environ.setdefault("FAKE_GH_RC", "1")
    return _fake_bin


def load_pakchan(config_home=None):
    """A fresh copy of pakchan.py as a module (the real file next to this tests folder)."""
    _ensure_fake_bin()
    os.environ["XDG_CONFIG_HOME"] = config_home or tempfile.mkdtemp(prefix="pakchan-config-")
    for var in ("GITHUB_TOKEN", "GH_TOKEN"):
        os.environ.pop(var, None)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    for name in [n for n in sys.modules if n == "pakchan_core" or n.startswith("pakchan_core.")]:
        del sys.modules[name]  # the helper modules keep state (host pauses, token): start fresh
    spec = importlib.util.spec_from_file_location(f"pakchan_under_test_{len(sys.modules)}", PAKCHAN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # module.core.net, module.core.versions, ...: the helper modules this copy imported
    module.core = types.SimpleNamespace(
        **{
            n.rsplit(".", 1)[-1]: m
            for n, m in sys.modules.items()
            if n.startswith("pakchan_core.") and not hasattr(m, "__path__")
        }
    )

    def moved_name(name):
        """pk.name also finds helpers that moved out of pakchan.py."""
        for helper in module.core.__dict__.values():
            if hasattr(helper, name):
                return getattr(helper, name)
        raise AttributeError(name)

    module.__dict__["__getattr__"] = moved_name
    module.__class__ = _PatchableModule
    return module


class _PatchableModule(types.ModuleType):
    """pakchan.py used to hold all the code, so a test could write pk.http_get = fake and every
    caller saw it. The code now lives in several modules, each with its own name for it:
    assigning on pk reaches every module that has that name, as before."""

    def __setattr__(self, name, value):
        core = self.__dict__.get("core")
        holders = [h for h in vars(core).values() if name in vars(h)] if core else []
        for helper in holders:
            setattr(helper, name, value)
        if name in self.__dict__ or not holders:
            super().__setattr__(name, value)


class Checks:
    """Collects results: check("what is checked", condition); check.finish() prints them all."""

    def __init__(self):
        self.results = []

    def __call__(self, name, condition):
        self.results.append((name, bool(condition)))

    def finish(self):
        for name, ok in self.results:
            print(("PASS " if ok else "FAIL ") + name)
        failed = sum(1 for _, ok in self.results if not ok)
        print(f"\n{len(self.results) - failed} passed, {failed} failed")
        sys.exit(1 if failed else 0)


class FakeNet:
    """Replaces urllib.request.urlopen in a loaded pakchan module and records the requests.

    net.seen       the urllib Request objects, in order
    net.behaviour  function(request, number_of_requests_so_far) -> (status, body_bytes);
                   status may also be an Exception, which is raised
    """

    def __init__(self, module):
        self.seen = []
        self.behaviour = lambda request, n: (200, b'{"ok": 1}')
        net = self

        class Response:
            def __init__(self, body):
                self.body, self.done = body, False

            def read(self, n=-1):
                if self.done:
                    return b""
                self.done = True
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            net.seen.append(request)
            status, body = net.behaviour(request, len(net.seen))
            if isinstance(status, Exception):
                raise status
            if status != 200:
                raise urllib.error.HTTPError(request.full_url, status, "x", {}, io.BytesIO(b""))
            return Response(body)

        urllib.request.urlopen = fake_urlopen


def authorization(request):
    """The Authorization header of a Request (the app adds it as an 'unredirected' header)."""
    return request.unredirected_hdrs.get("Authorization")
