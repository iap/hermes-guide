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

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "tools" / "check_types.py"


def run(
    args: list[str], cwd: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        args, capture_output=True, text=True, cwd=cwd, timeout=300, check=False, env=env,
    )


def main() -> int:
    failures: list[str] = []

    # Absent toolchain: -S drops site-packages so find_spec misses — but
    # -S preserves PYTHONPATH, which could leak a toolchain back in, so
    # clear it explicitly for this subprocess.
    absent_env = {**os.environ, "PYTHONPATH": ""}
    r = run([sys.executable, "-S", str(SCRIPT)], cwd=REPO, env=absent_env)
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
    repo_marker = "mypy clean" if "mypy clean" in r.stdout else "SKIP:"

    # Foreign cwd: same verdict marker as the repo run, not just rc 0 —
    # a foreign SKIP hiding a repo "mypy clean" (or vice versa) must fail.
    # Config comes from --config-file, not the caller's cwd.
    with tempfile.TemporaryDirectory() as td:
        r = run([sys.executable, str(SCRIPT)], cwd=Path(td))
        if r.returncode != 0 or repo_marker not in r.stdout:
            failures.append(
                f"foreign-cwd path: rc={r.returncode} marker={repo_marker!r} "
                f"out={r.stdout[:200]!r} err={r.stderr[:200]!r}"
            )
        if (Path(td) / ".mypy_cache").exists():
            failures.append("foreign-cwd path: mypy cache leaked into the caller's directory")

    # Type-error path: a broken copy must return nonzero. Runs the module
    # in-process against a temp repo tree so the real sources stay clean.
    # Skipped (not failed) when the pinned toolchain is absent locally.
    import importlib.util

    toolchain_present = (
        importlib.util.find_spec("mypy") is not None
        and importlib.util.find_spec("yaml") is not None
        and importlib.util.find_spec("yaml-stubs") is not None
    )
    if toolchain_present:
        import contextlib
        import io

        spec = importlib.util.spec_from_file_location("check_types_under_test", SCRIPT)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            troot = Path(td)
            for name in ("__init__.py", "constants.py", "pyproject.toml"):
                (troot / name).write_bytes((REPO / name).read_bytes())
            broken = (
                (REPO / "checks.py").read_text(encoding="utf-8")
                + '\n_bad_type: int = "not an int"\n'
            )
            (troot / "checks.py").write_text(broken, encoding="utf-8")
            mod.REPO = troot
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = mod.main()
            if rc != 1 or "error:" not in buf.getvalue():
                failures.append(
                    f"type-error path: rc={rc} out={buf.getvalue()[:200]!r}"
                )

    if failures:
        for f in failures:
            print(f"FAIL: {f}")
        return 1
    print("OK: check_types behavioral tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
