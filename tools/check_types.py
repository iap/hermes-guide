#!/usr/bin/env python3
"""Type-check the core modules with mypy, hermetically.

mypy rejects the hyphenated `hermes-guide` directory as a package name, so
the modules are copied under a valid package name (`hermes_guide`) in a
temp directory and type-checked there — the same workaround CI uses, now
shared by both callers so local and CI run identical logic.

When mypy is not installed the gate reports an explicit SKIP and exits 0:
the hermetic tier must stay runnable on any host, and CI installs the
pinned analyzer (`mypy==2.5.0`; an unpinned mypy once changed inference
and turned master red without a code change) before invoking this script,
so CI never skips. A local skip is visible in `check_gates.py` output;
install the pin locally (`pip install 'mypy==2.5.0' types-PyYAML`) to make
the local tier match CI exactly.
"""

import importlib.util
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CORE_MODULES = ("__init__.py", "checks.py", "constants.py")
PIN_HINT = "pip install 'mypy==2.5.0' types-PyYAML"


def main() -> int:
    # Probe the running interpreter, not PATH: a foreign mypy the current
    # interpreter cannot import would fail instead of skipping.
    if importlib.util.find_spec("mypy") is None:
        print(f"SKIP: mypy not installed — install the pin locally for CI parity ({PIN_HINT})")
        return 0
    with tempfile.TemporaryDirectory(prefix="hermes_guide_") as td:
        pkg = Path(td) / "hermes_guide"
        pkg.mkdir()
        for name in CORE_MODULES:
            shutil.copy(REPO / name, pkg / name)
        proc = subprocess.run(
            [sys.executable, "-m", "mypy", str(pkg)],
            capture_output=True, text=True, timeout=600, check=False,
        )
    out = (proc.stdout + proc.stderr).strip()
    if out:
        print(out)
    if proc.returncode != 0:
        print(f"FAIL: mypy exited {proc.returncode} (pin: {PIN_HINT})")
        return 1
    print("OK: mypy clean over __init__.py, checks.py, constants.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
