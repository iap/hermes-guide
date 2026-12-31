#!/usr/bin/env python3
"""Type-check the core modules with mypy, hermetically.

mypy rejects the hyphenated `hermes-guide` directory as a package name, so
the modules are copied under a valid package name (`hermes_guide`) in a
temp directory and type-checked there — the same workaround CI uses, now
shared by both callers so local and CI run identical logic. Project
settings are passed explicitly (`--config-file pyproject.toml`) so the
verdict does not depend on the caller's working directory, and the mypy
cache lives inside the temp directory so a run never writes `.mypy_cache`
into the checkout.

Preflight: mypy, PyYAML, and its `types-PyYAML` stubs must all be importable
by the running interpreter (checked code imports `yaml`). Anything missing
reports an explicit SKIP and exits 0: the hermetic tier must stay runnable
on any host, and CI installs the pins (`mypy==2.5.0`, `types-PyYAML`) before
invoking this script, so CI never skips. `check_gates.py` counts SKIP lines
separately in its summary, so a skipped gate is never reported as passed.
Install the pins locally for exact CI parity:
`pip install 'mypy==2.5.0' types-PyYAML`.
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
# Below check_gates.py's 300 s per-gate timeout so this script reaps mypy
# and cleans its temp copy itself instead of being killed mid-run.
MYPY_TIMEOUT_S = 270


def _missing_toolchain() -> list[str]:
    missing = []
    if importlib.util.find_spec("mypy") is None:
        missing.append("mypy")
    if importlib.util.find_spec("yaml") is None:
        missing.append("PyYAML")
    elif importlib.util.find_spec("yaml-stubs") is None:
        missing.append("types-PyYAML (yaml stubs)")
    return missing


def main() -> int:
    # Probe the running interpreter, not PATH: a foreign mypy the current
    # interpreter cannot import would fail instead of skipping.
    missing = _missing_toolchain()
    if missing:
        print(f"SKIP: missing {', '.join(missing)} — install locally for CI parity ({PIN_HINT})")
        return 0
    with tempfile.TemporaryDirectory(prefix="hermes_guide_") as td:
        pkg = Path(td) / "hermes_guide"
        pkg.mkdir()
        for name in CORE_MODULES:
            shutil.copy(REPO / name, pkg / name)
        try:
            proc = subprocess.run(
                [
                    sys.executable, "-m", "mypy",
                    "--config-file", str(REPO / "pyproject.toml"),
                    "--cache-dir", str(Path(td) / "mypy_cache"),
                    str(pkg),
                ],
                capture_output=True, text=True, timeout=MYPY_TIMEOUT_S, check=False,
            )
        except subprocess.TimeoutExpired:
            print(f"FAIL: mypy timed out after {MYPY_TIMEOUT_S} s (pin: {PIN_HINT})")
            return 1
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
