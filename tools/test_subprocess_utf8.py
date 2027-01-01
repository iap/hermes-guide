#!/usr/bin/env python3
"""Contract: text-mode subprocess calls in the maintainer tools decode UTF-8.

Why this exists
---------------
On native Windows the default text decoding for
``subprocess.run(..., text=True)`` is the active ANSI codepage (cp1252 on the
review host).  ``gh``, ``git`` and our own gate scripts emit UTF-8, so a byte
such as ``0x9d`` inside a PR comment crashes the reader thread with
``UnicodeDecodeError`` and the tool exits 1 with a traceback instead of a
verdict.  This was observed in ``tools/review_state.py`` on 2026-12-31.

The house pattern, already used by the drift, citation and dogfood tools, is
explicit ``encoding="utf-8", errors="replace"``.  This is a source contract
over the real tool sources (same style as ``test_gate_status.py`` and
``test_finding_ids.py``): it fails if a covered text-mode call drops the
encoding.  The end-to-end crash was reproduced manually with the default
codepage and is fixed by the same keyword pair.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOLS = REPO / "tools"

# Maintainer tools whose child output is UTF-8 and which run on native
# Windows. Expand deliberately. check_cli_surface.py and check_types.py still
# have text-mode calls without an explicit encoding and are tracked separately
# (the former is touched by the in-flight providers PR).
COVERED = (
    "review_state.py",
    "check_gates.py",
    "check_release_readiness.py",
    "check_no_active_release.py",
    "release_gate_shared.py",
)

_SUBPROCESS_METHODS = {"run", "Popen", "check_output", "check_call"}


def _is_true_constant(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _text_mode_calls(tree: ast.AST) -> list[tuple[int, ast.Call]]:
    """Return (lineno, call) for subprocess.* calls opened in text mode."""
    found: list[tuple[int, ast.Call]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr in _SUBPROCESS_METHODS
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
        ):
            continue
        keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        if _is_true_constant(keywords.get("text")) or _is_true_constant(
            keywords.get("universal_newlines")
        ):
            found.append((node.lineno, node))
    return found


def _string_keyword(call: ast.Call, name: str) -> str | None:
    for kw in call.keywords:
        if kw.arg == name and isinstance(kw.value, ast.Constant):
            if isinstance(kw.value.value, str):
                return kw.value.value
    return None


def check_file(name: str) -> list[str]:
    path = TOOLS / name
    if not path.is_file():
        return [f"{name}: covered file is missing"]
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    calls = _text_mode_calls(tree)
    if not calls:
        return [f"{name}: expected at least one text-mode subprocess call"]

    problems: list[str] = []
    for lineno, call in calls:
        encoding = _string_keyword(call, "encoding")
        errors = _string_keyword(call, "errors")
        normalized = (encoding or "").replace("_", "-").lower()
        if "utf-8" not in normalized:
            problems.append(
                f"{name}:{lineno}: text-mode subprocess call lacks "
                f'encoding="utf-8" (got {encoding!r})'
            )
        if errors != "replace":
            problems.append(
                f"{name}:{lineno}: text-mode subprocess call should set "
                f'errors="replace" (got {errors!r})'
            )
    return problems


def main() -> int:
    problems: list[str] = []
    for name in COVERED:
        problems.extend(check_file(name))
    if problems:
        print("FAIL: subprocess UTF-8 contract violated:")
        for problem in problems:
            print(f"  {problem}")
        return 1
    print(
        f"OK: {len(COVERED)} maintainer tools decode text-mode subprocess "
        "output as UTF-8 with replacement"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
