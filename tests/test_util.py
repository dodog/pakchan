#!/usr/bin/env python3
"""util.run: the helper behind every `flatpak info`, `snap list` and `pacman -Ql` call.

- the output is read in English whatever the user's language (labels such as "Summary:" are parsed)
- but the character set stays the user's own, so accents in names and descriptions survive
- a stray byte in the output, or a program that cannot be run, must not raise
"""

import os
import sys
import tempfile
from pathlib import Path

from helpers import Checks, load_pakchan

pk = load_pakchan()
check = Checks()

SHOW_ENV = (
    "import os; print(os.environ.get('LC_MESSAGES'), os.environ.get('LC_ALL'), "
    "os.environ.get('LANGUAGE'), os.environ.get('LANG'))"
)

# ---- English messages, the user's character set
# A Slovak user has LANGUAGE/LC_ALL set. `flatpak info` then prints its labels in Slovak, which
# the parser (it looks for "Summary", "Homepage" ...) does not find.
USER_LOCALE = {
    "LC_ALL": "sk_SK.UTF-8",
    "LANGUAGE": "sk",
    "LANG": "sk_SK.UTF-8",
    "LC_MESSAGES": "sk_SK.UTF-8",
}
saved = {name: os.environ.get(name) for name in USER_LOCALE}
os.environ.update(USER_LOCALE)
out, err, rc = pk.run([sys.executable, "-c", SHOW_ENV])
own_environment_untouched = all(os.environ.get(k) == v for k, v in USER_LOCALE.items())
for name, value in saved.items():
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value

check(
    "run: messages in English (LC_MESSAGES=C), LC_ALL and LANGUAGE gone, LANG kept",
    out == "C None None sk_SK.UTF-8",
)
check("run: our own environment is not changed", own_environment_untouched)

# ---- Output that cannot be decoded, and programs that cannot be run
out, err, rc = pk.run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'caf\\xe9 ok')"])
check(
    "run: a byte that is not valid UTF-8 does not raise",
    rc == 0 and out.startswith("caf") and out.endswith("ok"),
)

out, err, rc = pk.run(["no-such-program-pakchan-test"])
check("run: a missing program gives 127 and says so", rc == 127 and "not found" in err)

with tempfile.TemporaryDirectory() as folder:
    script = Path(folder) / "not-executable"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o644)
    out, err, rc = pk.run([str(script)])
check("run: a file that cannot be executed gives 126, not an exception", rc == 126 and err)

out, err, rc = pk.run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=1)
check("run: a timeout gives (empty, 'timeout', 1)", (out, err, rc) == ("", "timeout", 1))

# ---- config_home: where the settings, the GitHub token and the autostart entry live
saved_home = os.environ.get("XDG_CONFIG_HOME")
os.environ["XDG_CONFIG_HOME"] = "/tmp/xdg-test"
check("config_home: $XDG_CONFIG_HOME when it is set", pk.config_home() == Path("/tmp/xdg-test"))
os.environ["XDG_CONFIG_HOME"] = ""
check(
    "config_home: an empty $XDG_CONFIG_HOME counts as not set",
    pk.config_home() == Path.home() / ".config",
)
os.environ.pop("XDG_CONFIG_HOME")
check("config_home: otherwise ~/.config", pk.config_home() == Path.home() / ".config")
if saved_home is not None:
    os.environ["XDG_CONFIG_HOME"] = saved_home

check.finish()
