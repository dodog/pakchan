# Pakchan tests

Run everything:

    python3 tests/run_tests.py

or only some files (any word in the file name):

    python3 tests/run_tests.py forge token

Needs Python 3 with PyGObject (GTK 4 + libadwaita), which Pakchan needs anyway. `test_gui.py`
opens real windows: it uses your display, or `xvfb-run` if there is none (`xvfb` package),
otherwise it is skipped.

The tests never use the network, the real pacman databases or your real GitHub token. Network
traffic is faked, `pacman`, `vercmp`, `yay` and `gh` are fake scripts created in a temporary
folder, and the config folder is a temporary one.

| File | What it covers |
| --- | --- |
| `test_net.py` | HTTP helpers (retry after 406, errors), pauses after rate limits and failures, debug-trace lines |
| `test_forge.py` | GitLab/Forgejo lookups: order of sources, parallel requests, NEWS files, repository detection |
| `test_parsers.py` | Changelog parsers, AppStream parsing, update detection, selection sorting, search-result packages |
| `test_github_feed.py` | GitHub releases feed (no API needed) and the API fallback |
| `test_github_token.py` | Optional GitHub token: sources and priority, saving, rejection, never sent to other hosts |
| `test_lookup.py` | Whole changelog lookup (mappings, AppStream, URL, homepage scan) with every source stubbed |
| `test_cache_files.py` | Saved changelogs and settings: atomic writes, saving while look-ups finish, unexpected file content |
| `test_flatpak_catalog.py` | Flatpak app details from the catalog index (no file scan per selection), looked up once per package |
| `test_pacman_db.py` | The local and sync pacman databases read directly (fake databases in a temporary folder) |
| `test_gui.py` | Real windows: PKGBUILD tab, confirm dialogs, dependency and removal previews, Install button, token dialog, hints |

Each `test_*.py` is a stand-alone script that prints `PASS ...` / `FAIL ...` lines and exits
with 1 if anything failed, so it can also be run on its own: `python3 tests/test_net.py`.
