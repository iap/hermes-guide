"""Regression tests for pure helpers in check_upstream_drift.py.

Run: python3 tools/test_upstream_drift.py
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "tools" / "check_upstream_drift.py"

spec = importlib.util.spec_from_file_location("check_upstream_drift", SCRIPT)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

_tag_key = mod._tag_key
_cap_chars = mod._cap_chars
_fit_body = mod._fit_body
_uncapped = mod._uncapped
MAX_BODY_CHARS = mod.MAX_BODY_CHARS


def case_tag_key_basic():
    assert _tag_key("v2026.8.16") == (2026, 8, 16)


def case_tag_key_with_patch():
    assert _tag_key("v2026.8.16.2") == (2026, 8, 16, 2)


def case_tag_key_ordering():
    assert _tag_key("v2026.8.16") < _tag_key("v2026.8.17")
    assert _tag_key("v2026.8.16") < _tag_key("v2026.9.1")
    assert _tag_key("v2026.8.16.1") < _tag_key("v2026.8.16.2")


def case_tag_key_v_prefix():
    assert _tag_key("v1.2.3") == (1, 2, 3)


def case_tag_key_non_digit():
    assert _tag_key("v1.2.abc") == (1, 2, 0)


def case_tag_family_calver():
    assert mod.tag_family("v2026.8.16") == "calver"
    assert mod.tag_family("v2026.9.24") == "calver"
    assert mod.tag_family("v2026.8.16.2") == "calver"


def case_tag_family_semver():
    assert mod.tag_family("v0.23.4") == "semver"
    assert mod.tag_family("v1.1.0") == "semver"
    assert mod.tag_family("v1.2.0+canary.20261201T000000Z") == "semver"


def case_tag_key_across_families_is_not_an_order():
    # The legacy CalVer series outranks every SemVer tag numerically, which is
    # why tag_family gates the comparisons in verify_ci_pin.
    assert _tag_key("v2026.9.24") > _tag_key("v1.1.0")
    assert mod.tag_family("v2026.9.24") != mod.tag_family("v1.1.0")


def case_release_tags_skip_prerelease_and_peeled():
    stdout = (
        "a\trefs/tags/v1.1.0\n"
        "b\trefs/tags/v1.2.0+canary.20261224T000000Z\n"
        "c\trefs/tags/v0.0.1+channel.20261116T092601Z.43839687721\n"
        "d\trefs/tags/v2026.9.24^{}\n"
        "e\trefs/tags/v2026.9.24\n"
        "f\trefs/tags/not-a-tag\n"
    )
    assert mod._release_tags(stdout) == ["v1.1.0", "v2026.9.24"]


def case_latest_upstream_tag_per_family():
    tags = ["v0.23.4", "v1.1.0", "v2026.9.24"]
    assert mod.latest_upstream_tag("semver", tags) == "v1.1.0"
    assert mod.latest_upstream_tag("calver", tags) == "v2026.9.24"
    assert mod.latest_upstream_tag(None, tags) == "v2026.9.24"
    assert mod.latest_upstream_tag("semver", []) is None


def case_cap_chars_under_limit():
    saved = (os.environ.get("DRIFT_NO_CAP"), os.environ.get("DRIFT_DRY_RUN"))
    os.environ.pop("DRIFT_NO_CAP", None)
    os.environ.pop("DRIFT_DRY_RUN", None)
    try:
        entries = ["short entry", "another entry"]
        result = _cap_chars(entries, 1000, "omitted {omitted}")
        assert result == "short entry\nanother entry"
    finally:
        if saved[0] is not None:
            os.environ["DRIFT_NO_CAP"] = saved[0]
        if saved[1] is not None:
            os.environ["DRIFT_DRY_RUN"] = saved[1]


def case_cap_chars_over_limit():
    entries = ["a" * 50, "b" * 50, "c" * 50]
    result = _cap_chars(entries, 60, "omitted {omitted}")
    # Should keep first entry only
    assert "a" * 50 in result
    # Should NOT include second or third entry
    assert "b" * 50 not in result
    assert "c" * 50 not in result
    # Should report correct omission count (2 omitted)
    assert "omitted 2" in result


def case_cap_chars_empty():
    result = _cap_chars([], 1000, "omitted {omitted}")
    assert result == ""


def case_cap_chars_single_entry():
    result = _cap_chars(["hello"], 1000, "omitted {omitted}")
    assert result == "hello"


def case_fit_body_basic():
    sections = "a" * 100
    footer = "footer text"
    result = _fit_body(sections, footer)
    assert footer in result
    assert len(result) <= MAX_BODY_CHARS


def case_fit_body_preserves_multiline_content():
    # Multiline content that is below the budget should be preserved
    sections = "## Heading\n\nLine one.\nLine two.\n" * 5
    footer = "footer text"
    result = _fit_body(sections, footer)
    # All content should survive since it's below budget
    assert sections in result
    assert footer in result


def case_fit_body_footer_preserved():
    sections = "x" * (MAX_BODY_CHARS + 100)
    footer = "IMPORTANT FOOTER"
    result = _fit_body(sections, footer)
    assert "IMPORTANT FOOTER" in result


def case_fit_body_truncation_note():
    sections = "x" * (MAX_BODY_CHARS + 100)
    footer = "footer"
    result = _fit_body(sections, footer)
    assert "truncated" in result.lower() or "Body truncated" in result
    # Hard guarantee: result must not exceed MAX_BODY_CHARS
    assert len(result) <= MAX_BODY_CHARS


def case_uncapped_default_false():
    # Default (no env vars) should be False
    os.environ.pop("DRIFT_NO_CAP", None)
    os.environ.pop("DRIFT_DRY_RUN", None)
    assert _uncapped() is False


def case_uncapped_requires_both():
    saved_no_cap = os.environ.get("DRIFT_NO_CAP")
    saved_dry_run = os.environ.get("DRIFT_DRY_RUN")
    try:
        os.environ["DRIFT_NO_CAP"] = "1"
        os.environ.pop("DRIFT_DRY_RUN", None)
        assert _uncapped() is False
        os.environ["DRIFT_DRY_RUN"] = "1"
        assert _uncapped() is True
    finally:
        if saved_no_cap is None:
            os.environ.pop("DRIFT_NO_CAP", None)
        else:
            os.environ["DRIFT_NO_CAP"] = saved_no_cap
        if saved_dry_run is None:
            os.environ.pop("DRIFT_DRY_RUN", None)
        else:
            os.environ["DRIFT_DRY_RUN"] = saved_dry_run


def case_verify_facts_extracts_and_flags():
    """verify_facts reads each fact from the named source, not a stale path.

    A module split upstream moves a symbol to a new file; if DRIFT_FACTS keeps
    the old path, verify_facts must say the source cannot be read rather than
    passing silently. Uses a throwaway git repo so the real git() path runs.
    """
    import subprocess
    import tempfile
    from unittest import mock

    root = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "pkg").mkdir()
    (root / "pkg" / "leaf.py").write_text('VALUE = "42"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@example.com",
         "-c", "user.name=t", "commit", "-qm", "fixture"],
        check=True,
    )
    facts = [
        ("present", "pkg/leaf.py", r'VALUE\s*=\s*"([^"]+)"', "42"),
        ("wrong value", "pkg/leaf.py", r'VALUE\s*=\s*"([^"]+)"', "41"),
        ("missing source", "pkg/absent.py", r"X", "1"),
        ("pattern absent", "pkg/leaf.py", r"NEVER\s*=\s*(\d+)", "1"),
    ]
    with mock.patch.object(mod, "DRIFT_FACTS", facts):
        errors = mod.verify_facts(str(root), "HEAD")
    assert len(errors) == 3, errors
    assert any("upstream now `42`, hermes-guide asserts `41`" in e for e in errors), errors
    assert any("could not read upstream pkg/absent.py" in e for e in errors), errors
    assert any("pattern not found in upstream pkg/leaf.py" in e for e in errors), errors


def main() -> int:
    cases = [v for k, v in globals().items() if k.startswith("case_")]
    failures = []
    for case in cases:
        try:
            case()
            print(f"OK: {case.__name__}")
        except Exception as exc:
            failures.append(f"{case.__name__}: {exc}")
            print(f"FAIL: {case.__name__}: {exc}", file=sys.stderr)
    if failures:
        print(f"\n{len(failures)} failure(s)", file=sys.stderr)
        return 1
    print(f"\nOK: {len(cases)} case(s) passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
