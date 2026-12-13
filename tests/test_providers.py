#!/usr/bin/env python3
"""Provider questions: which dependencies of an installation have more than one provider.
Fake repositories only; pacman is never run."""

import importlib

from helpers import Checks, load_pakchan

check = Checks()
load_pakchan()  # puts the project on the import path
# The module is not used by the application yet, so it is not part of the application's
# namespace: it is imported on its own.
pk = importlib.import_module("pakchan_core.system.providers")


def pkg(depends="", provides=""):
    return {"depends": depends, "provides": provides}


SYNC = {
    "app": pkg("java-runtime>=17, glibc, libfoo.so=1"),
    "app2": pkg("java-runtime"),
    "jre-a": pkg(provides="java-runtime=21"),
    "jre-b": pkg(provides="java-runtime=17, java-runtime-headless=17"),
    "jre-c": pkg(provides="java-runtime=11"),
    "glibc": pkg(),
    "foo-lib": pkg(provides="libfoo.so=1"),
    "editor": pkg("sh"),
    "bash": pkg(provides="sh"),
    "dash": pkg(provides="sh"),
    "tool": pkg("real-thing, nothing-provides-this"),
    "real-thing": pkg(),
    "imitation": pkg(provides="real-thing"),
    "imitation2": pkg(provides="real-thing"),
    "selfish": pkg(provides="selfish=1"),
    "wrapper": pkg("app"),
}
INDEX = pk.provider_index(SYNC)
NONE = set()

# ---- the index of providers
check(
    "index: a virtual name lists every package that provides it, version limits dropped",
    sorted(INDEX["java-runtime"]) == ["jre-a", "jre-b", "jre-c"]
    and INDEX["java-runtime-headless"] == ["jre-b"]
    and INDEX["libfoo.so"] == ["foo-lib"]
    and sorted(INDEX["sh"]) == ["bash", "dash"],
)
check(
    "index: a package that only provides its own name is not a provider of anything",
    "selfish" not in INDEX and all("selfish" not in v for v in INDEX.values()),
)
check("index: nothing to index, nothing indexed", pk.provider_index({}) == {})

# ---- what the installed packages already supply
have = pk.satisfied_names([("bash", "sh, bash-completion=1"), ("glibc", ""), ("x", None)])
check(
    "satisfied: installed names and what they provide, without version limits",
    have == {"bash", "sh", "bash-completion", "glibc", "x"},
)

# ---- the questions pacman would ask
got = pk.provider_choices(["app"], SYNC, NONE, INDEX)
check(
    "choices: a dependency with several providers and no package of that name is asked about",
    len(got) == 1
    and got[0]["dep"] == "java-runtime"
    and got[0]["needed_by"] == "app"
    and got[0]["providers"] == ["jre-a", "jre-b", "jre-c"]
    and got[0]["default"] is None,
)
check(
    "choices: one provider is no question, and neither is a dependency that is a package itself",
    all(c["dep"] not in ("libfoo.so", "glibc") for c in got),
)
got = pk.provider_choices(
    ["app"], SYNC, NONE, INDEX, [("app", "1"), ("jre-b", "17"), ("glibc", "2")]
)
check(
    "choices: with the dry run's transaction, the provider pacman takes is the default, listed first",
    got[0]["default"] == "jre-b" and got[0]["providers"] == ["jre-b", "jre-a", "jre-c"],
)
check(
    "choices: with a dry run that took none of the providers, nothing is asked about it",
    pk.provider_choices(["app"], SYNC, NONE, INDEX, [("app", "1"), ("glibc", "2")]) == [],
)
check(
    "choices: when the user selected one of the providers too, nothing is asked",
    pk.provider_choices(["app", "jre-c"], SYNC, NONE, INDEX) == [],
)
check(
    "choices: when an installed package already supplies the dependency, nothing is asked",
    pk.provider_choices(["app"], SYNC, {"java-runtime"}, INDEX) == []
    and pk.provider_choices(["editor"], SYNC, pk.satisfied_names([("bash", "sh")]), INDEX) == [],
)
got = pk.provider_choices(["editor"], SYNC, NONE, INDEX)
check(
    "choices: a plain virtual name such as sh lists its providers",
    len(got) == 1 and got[0]["dep"] == "sh" and got[0]["providers"] == ["bash", "dash"],
)
check(
    "choices: a name that is a package is taken unasked, even if others provide it too",
    pk.provider_choices(["tool"], SYNC, NONE, INDEX) == [],
)
got = pk.provider_choices(["app", "app2"], SYNC, NONE, INDEX)
check(
    "choices: a dependency needed by two packages is listed once, under the first",
    len(got) == 1 and got[0]["needed_by"] == "app",
)
got = pk.provider_choices(
    ["wrapper"], SYNC, NONE, INDEX, [("wrapper", "1"), ("app", "1"), ("jre-a", "21")]
)
check(
    "choices: dependencies of what pacman pulls in are looked at too",
    len(got) == 1 and got[0]["needed_by"] == "app" and got[0]["default"] == "jre-a",
)
check(
    "choices: an unknown package, or nothing, gives no questions",
    pk.provider_choices(["not-in-the-repositories"], SYNC, NONE, INDEX) == []
    and pk.provider_choices([], SYNC, NONE, INDEX) == [],
)

check.finish()
