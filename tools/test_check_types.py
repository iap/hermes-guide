#!/usr/bin/env python3
"""Behavioral coverage for check_types.py's present/absent toolchains.

- Absent path: run under `python -S` (no site-packages, so mypy/PyYAML
  specs are unimportable) must exit 0 with an explicit SKIP line — the
  hermetic tier stays runnable on hosts without the pinned toolchain,
  and the SKIP is visible (check_gates counts it separately).
- Present path: a normal run must exit 0 reporting either the mypy-clean
  OK line or the same SKIP (when the host lacks the toolchain).
- Foreign cwd: invoking by absolute path from an unrelated directory
  must give the same verdict (project settings are passed explicitly).

Usage: python tools/test_check_types.py   (exit 0 clean, 1 a case failed)
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "tools" / "check_types.py"


def run(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        args, capture_output=True, text=True, cwd=cwd, timeout=300, check=False,
    )


def main() -> int:
    failures: list[str] = []

    # Absent toolchain: -S drops site-packages, so find_spec misses.
    r = run([sys.executable, "-S", str(SCRIPT)], cwd=REPO)
    if r.returncode != 0 or "SKIP:" not in r.stdout:
        failures.append(
            f"absent-toolchain path: rc={r.returncode} out={r.stdout[:200]!r} err={r.stderr[:200]!r}"
        )

    # Present (or SKIP on a bare host): either way exit 0 with a marker.
    r = run([sys.executable, str(SCRIPT)], cwd=REPO)
    if r.returncode != 0 or ("mypy clean" not in r.stdout and "SKIP:" not in r.stdout):
        failures.append(
            f"present-toolchain path: rc={r.returncode} out={r.stdout[:200]!r} err={r.stderr[:200]!r}"
        )

    # Foreign cwd: same verdict (config comes from --config-file, not cwd).
    with tempfile.TemporaryDirectory() as td:
        r = run([sys.executable, str(SCRIPT)], cwd=Path(td))
        if r.returncode != 0:
            failures.append(
                f"foreign-cwd path: rc={r.returncode} out={r.stdout[:200]!r} err={r.stderr[:200]!r}"
            )
        if (Path(td) / ".mypy_cache").exists():
            failures.append("foreign-cwd path: mypy cache leaked into the caller's directory")

    if failures:
        for f in failures:
            print(f"FAIL: {f}")
        return 1
    print("OK: check_types behavioral tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
