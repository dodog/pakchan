#!/usr/bin/env python3
"""Details of a Flatpak app (name, summary, homepage) come from the index of the downloaded
catalogs, which is read once and kept. Selecting an app used to scan the catalog files (tens of
megabytes) every time, to look for one component."""

import gzip
import json
import platform
import tempfile
from pathlib import Path

from helpers import Checks, load_pakchan

check = Checks()
pk = load_pakchan()
root = Path(tempfile.mkdtemp(prefix="pakchan-catalog-"))
appstream = root / "data" / "flatpak" / "appstream"
pk.CACHE_DIR = root / "cache"
pk._flatpak_catalog_bases = lambda: [appstream]  # not the catalogs of the machine running this
arch = platform.machine()


def component(app_id, name=None, summary=None, urls=(), kind="desktop-application", ref="app"):
    parts = [f'<component type="{kind}"><id>{app_id}</id>']
    if name:
        parts.append(f'<name>{name}</name><name xml:lang="de">{name} (de)</name>')
    if summary:
        parts.append(f"<summary>{summary}</summary>")
    for url_type, url in urls:
        parts.append(f'<url type="{url_type}">{url}</url>')
    parts.append(f'<bundle type="flatpak">{ref}/{app_id}/{arch}/stable</bundle>')
    parts.append('<releases><release version="1.0"/></releases></component>')
    return "".join(parts)


def catalog(remote, *components):
    folder = appstream / remote / arch / "active"
    folder.mkdir(parents=True, exist_ok=True)
    xml = '<components version="0.16">' + "".join(components) + "</components>"
    with gzip.open(folder / "appstream.xml.gz", "wb") as f:
        f.write(xml.encode())


def fresh():
    """Forget the index held in memory, as a new start would."""
    pk._FP_INDEX = None
    pk._fp_by_id = None


catalog(
    "alpha",
    component(
        "org.example.Full",
        "Full App",
        "Does things",
        [("bugtracker", "https://bugs.example"), ("homepage", "https://full.example")],
    ),
    component(
        "org.example.NoHomepage",
        "No Homepage",
        "Has a tracker",
        [("bugtracker", "https://t.example")],
    ),
    component("org.example.NoUrl", None, "Has nothing else"),
    component("org.example.Runtime", "A Runtime", "Not an app", kind="runtime", ref="runtime"),
)
catalog(
    "beta",
    component("org.example.Full", "Other Full", "Other", [("homepage", "https://other.example")]),
)
fresh()

# ---- what an app's entry in the catalogs gives
check(
    "app info: name, summary and homepage (the homepage, not the first URL listed)",
    pk.flatpak_app_info("org.example.Full")
    == {"name": "Full App", "description": "Does things", "url": "https://full.example"},
)
check(
    "app info: without a homepage the first URL of any kind is used",
    pk.flatpak_app_info("org.example.NoHomepage")["url"] == "https://t.example",
)
check(
    "app info: what the catalog does not say is left out (the id is not a name)",
    pk.flatpak_app_info("org.example.NoUrl") == {"description": "Has nothing else"},
)
check(
    "app info: unknown apps and runtimes give nothing",
    pk.flatpak_app_info("org.example.Missing") == {}
    and pk.flatpak_app_info("org.example.Runtime") == {},
)
check(
    "app info: an app in two remotes comes from the first, as in the search",
    pk.flatpak_app_info("org.example.Full")["name"] == "Full App",
)
entry = pk._flatpak_index_search(pk._flatpak_index(), "full app")[0]
check("search entries carry the homepage too", entry["url"] == "https://full.example")

# ---- no catalog file is opened by a look-up
opened, real_open = [], gzip.open


def counting_open(*args, **kwargs):
    opened.append(args[0])
    return real_open(*args, **kwargs)


gzip.open = counting_open
try:
    for _ in range(5):
        pk.flatpak_app_info("org.example.Full")
        pk.flatpak_app_info("org.example.Missing")
    check("app info: look-ups read no catalog file (the index is in memory)", opened == [])
    fresh()
    pk.flatpak_app_info("org.example.Full")
    check(
        "app info: a new start loads the saved index, the catalogs are not read again",
        opened == [],
    )
finally:
    gzip.open = real_open

# ---- an index saved by an older version (no homepages in it) is rebuilt
cache_file = pk.CACHE_DIR / "flatpak_index.json"
saved = json.loads(cache_file.read_text())
check("the saved index records its format version", saved["version"] == 2)
for e in saved["entries"]:
    e.pop("url", None)
saved["version"] = 1
cache_file.write_text(json.dumps(saved))
fresh()
check(
    "an index saved by the older version is not used: the homepage is found after a rebuild",
    pk.flatpak_app_info("org.example.Full").get("url") == "https://full.example"
    and json.loads(cache_file.read_text())["version"] == 2,
)

# ---- enrich_pkg: the catalog first, flatpak info only for an installed app, once per package
runs, web = [], []
pk.run = lambda cmd, timeout=30: (runs.append(cmd), ("", "error: not installed", 1))[1]
pk.http_get_json = lambda url, timeout=14: (web.append(url), None)[1]
fresh()


def flatpak(name, installed=True):
    return pk.Package(
        name=name,
        version="1.0",
        new_version="",
        description="",
        repo="flatpak",
        installed=installed,
    )


installed = flatpak("org.example.Full")
pk.enrich_pkg(installed)
check(
    "enrich: an installed app gets name, summary and homepage from the catalog",
    (installed.display_name, installed.description, installed.url)
    == ("Full App", "Does things", "https://full.example"),
)
check(
    "enrich: ... flatpak info is asked about it (its size is still missing), the web is not",
    runs == [["flatpak", "info", "org.example.Full"]] and web == [],
)
check("enrich: ... and it is marked as looked up", installed.enrich_tried is True)

runs.clear()
found = flatpak("org.example.NoUrl", installed=False)
pk.enrich_pkg(found)
check(
    "enrich: an app that is not installed is not asked about with flatpak info",
    runs == [] and found.description == "Has nothing else" and found.url == "",
)
nowhere = flatpak("org.example.Missing", installed=False)
pk.enrich_pkg(nowhere)
check(
    "enrich: an app in no catalog goes to the Flathub API once, and is marked as looked up",
    len(web) == 1 and "org.example.Missing" in web[0] and nowhere.enrich_tried is True,
)

# ---- no catalog downloaded at all
appstream.rename(appstream.parent / "appstream.off")
fresh()
check(
    "app info: no catalog downloaded -> nothing, no error",
    pk.flatpak_app_info("org.example.Full") == {},
)

check.finish()
