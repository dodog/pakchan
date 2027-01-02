#!/usr/bin/env python3
"""Run the Pakchan tests.

    python3 tests/run_tests.py            # everything
    python3 tests/run_tests.py token gui  # only files whose name contains one of these words
    python3 tests/run_tests.py types      # only the type check (mypy)

Each tests/test_*.py file is a stand-alone script that prints PASS/FAIL lines. The GUI test
needs a display; without one it is run under `xvfb-run` if that is installed, else skipped.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent
GUI_TESTS = {"test_gui.py"}


def type_check() -> int:
    """mypy, configured in pyproject.toml. Returns 1 when it finds something."""
    if importlib.util.find_spec("mypy") is None:
        print("SKIP  mypy (not installed)")
        return 0
    run = subprocess.run(
        [sys.executable, "-m", "mypy"],
        capture_output=True,
        text=True,
        cwd=TESTS.parent,
        timeout=600,
    )
    summary = (run.stdout.strip().splitlines() or ["no output"])[-1]
    print(f"{'ok  ' if run.returncode == 0 else 'FAIL'}  mypy: {summary}")
    if run.returncode != 0:
        print(run.stdout[-3000:] + run.stderr[-1000:])
    return 0 if run.returncode == 0 else 1


def main():
    wanted = sys.argv[1:]
    problems = 0
    for script in sorted(TESTS.glob("test_*.py")):
        if wanted and not any(word in script.name for word in wanted):
            continue
        env = dict(
            os.environ,
            GSK_RENDERER="cairo",
            GTK_A11Y="none",
            NO_AT_BRIDGE="1",
            LIBGL_ALWAYS_SOFTWARE="1",
            LANGUAGE="C",  # the tests read English texts, whatever language the desktop has
        )
        command = [sys.executable, str(script)]
        if script.name in GUI_TESTS and not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
            if not shutil.which("xvfb-run"):
                print(f"SKIP  {script.name} (needs a display, or xvfb-run to make one)")
                continue
            command = ["xvfb-run", "-a", *command]
            env["GDK_BACKEND"] = "x11"
        run = subprocess.run(command, capture_output=True, text=True, env=env, timeout=600)
        lines = run.stdout.splitlines()
        failed = [line for line in lines if line.startswith("FAIL")]
        passed = sum(1 for line in lines if line.startswith("PASS"))
        ok = run.returncode == 0 and not failed
        print(f"{'ok  ' if ok else 'FAIL'}  {script.name}: {passed} passed, {len(failed)} failed")
        for line in failed:
            print("        " + line)
        if not ok and not failed:  # crashed before reporting
            print((run.stdout + run.stderr)[-2000:])
        problems += 0 if ok else 1
    if not wanted or "types" in wanted:
        problems += type_check()
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
