#!/usr/bin/env python3
"""Behavioral coverage for render_docs.py's --check and --write modes.

render_docs.py regenerates generated doc blocks in README.md, AGENTS.md, and
docs/findings.md. The --check mode verifies they're in sync without writing.
A regression in the renderer or its --check flag would silently ship stale
docs. These tests exercise the shipped entry point.

Stdlib only — no PyYAML, no Hermes, no network. Safe for the fast tier.

Usage:
    python tools/test_render_docs.py

Exit codes: 0 clean, 1 a case failed.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "render_docs.py"


def run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TOOL), *args],
        capture_output=True, text=True, cwd=REPO, timeout=300,
    )


def main() -> int:
    failures: list[str] = []

    # default (no args) is check mode — should exit 0 when docs are in sync
    r = run([])
    if r.returncode != 0:
        failures.append(f"default exited {r.returncode}: {(r.stdout + r.stderr)[:300]}")

    # --write should exit 0
    r = run(["--write"])
    if r.returncode != 0:
        failures.append(f"--write exited {r.returncode}: {(r.stdout + r.stderr)[:300]}")

    # verify --write actually fixes stale content: perturb the generated block
    # itself, so the probe cannot silently no-op when the inventory text changes
    target = REPO / "README.md"
    original_bytes = target.read_bytes()
    original = original_bytes.decode("utf-8")
    begin = "<!-- BEGIN GENERATED: intro-inventory -->"
    end = "<!-- END GENERATED: intro-inventory -->"
    start = original.find(begin)
    stop = original.find(end, start + 1) if start != -1 else -1
    if start == -1 or stop == -1:
        failures.append("README.md has no generated inventory block to perturb")
    else:
        drifted = original[:stop] + "drift-probe\n" + original[stop:]
        try:
            # newline="\n": no native translation, or a Windows run rewrites the
            # tracked LF file to CRLF and the text comparison hides it.
            target.write_text(drifted, encoding="utf-8", newline="\n")
            # default should now detect drift
            r = run([])
            if r.returncode == 0:
                failures.append("default did not detect introduced drift")
            # --write should fix it
            r = run(["--write"])
            if r.returncode != 0:
                failures.append(f"--write failed to fix drift: {(r.stdout + r.stderr)[:300]}")
            if target.read_bytes() != original_bytes:
                failures.append("--write did not restore original bytes")
        finally:
            # Never leave the tracked file modified, even on a crash.
            if target.read_bytes() != original_bytes:
                target.write_text(original, encoding="utf-8", newline="\n")

    if failures:
        for f in failures:
            print(f"FAIL: {f}")
        return 1
    print("OK: render_docs behavioral tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
