#!/usr/bin/env python3
"""Links are only opened when they are http(s), and no class defines a method twice.

_open_uri used to be defined twice in PakchanWindow; the second definition replaced the first, so the
"only http(s)" check never ran and any URL from package metadata could be handed to the desktop.
"""

import ast
import types

from helpers import ROOT, Checks, load_pakchan

pk = load_pakchan()
check = Checks()


def open_link(url, fail=False):
    """Run PakchanWindow._open_uri with a fake desktop; returns (links opened, messages shown)."""
    opened, shown = [], []

    def launch(uri, _context):
        if fail:
            raise pk.GLib.Error("no handler")
        opened.append(uri)

    window = types.SimpleNamespace(
        footer=types.SimpleNamespace(set_text=shown.append), _show_toast=shown.append
    )
    old = pk.Gio
    pk.Gio = types.SimpleNamespace(AppInfo=types.SimpleNamespace(launch_default_for_uri=launch))
    try:
        pk.PakchanWindow._open_uri(window, url)
    finally:
        pk.Gio = old
    return opened, shown


opened, shown = open_link("https://example.org/page?q=1")
check("an https link is opened", opened == ["https://example.org/page?q=1"] and not shown)
opened, shown = open_link("http://example.org/")
check("an http link is opened", opened == ["http://example.org/"] and not shown)

for bad in (
    "file:///etc/passwd",
    "ftp://example.org/x",
    "javascript:alert(1)",
    "//example.org/x",
    "x",
):
    opened, shown = open_link(bad)
    check(
        f"{bad!r} is refused, with a message",
        opened == [] and shown == ["Refusing to open a non-http(s) link."],
    )
opened, shown = open_link("")
check("an empty link does nothing", opened == [] and shown == [])
opened, shown = open_link("https://example.org/", fail=True)
check(
    "no handler for the link: a message, no crash",
    opened == [] and shown == ["Could not open the browser."],
)


def duplicate_methods():
    found = []
    for path in [ROOT / "pakchan.py", *sorted((ROOT / "pakchan_core").rglob("*.py"))]:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ClassDef):
                seen = {}
                for item in node.body:
                    if isinstance(item, ast.FunctionDef):
                        decorated = bool(item.decorator_list)  # property setters, overloads
                        if item.name in seen and not decorated and not seen[item.name]:
                            found.append(f"{path.relative_to(ROOT)}: {node.name}.{item.name}")
                        seen[item.name] = decorated
    return found


leftover = duplicate_methods()
check(
    "no class defines the same method twice (the second would silently replace the first)"
    + (f": {', '.join(leftover)}" if leftover else ""),
    not leftover,
)

check.finish()
