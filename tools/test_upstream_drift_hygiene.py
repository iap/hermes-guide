#!/usr/bin/env python3
"""Regression coverage for the hardened check_upstream_drift.py.

The weekly drift watch was hardened to (a) scan upstream git history at
commit granularity, (b) use exact-title dedup so a substring-matching issue
cannot suppress a real alert, (c) fail the run on transport failures, and
(d) block filing when the CI-pin freshness check cannot run, and (e) cap
the report sections without losing the footer, and (f) retry transient
ls-remote failures — exit codes and transport exceptions — in the pin check,
and (g) find the install pin wherever the workflow files keep it,
ignoring unrelated or commented-out clones, and (h) require every pinned
plugin sub-category to be a real upstream directory, treating a failed
lookup as a transport error rather than a finding, and (i) read every
workflow's install pin (including a quoted, backslash-continued clone line),
compare each pin with the newest release in its tag family (a legacy CalVer
pin is reported once SemVer releases exist), honor an explicit
`# drift-pin-hold: <reason>` marker, ignore canary tags, and fail closed
when the listing is empty or a pin's family has no tag. Each case below pins
one of those behaviors.

No network, no `gh` CLI, no upstream clone: git/gh are monkeypatched.

Run: python3 tools/test_upstream_drift_hygiene.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent


def _load_module():
    """Import the drift script as a module.

    The script does `sys.path.insert(0, REPO_ROOT); import constants`, so we need
    constants.py and checks.py importable from the same dir as the script.
    """
    import importlib
    td = Path(tempfile.mkdtemp())
    # Copy the three plugin sources to the temp root (so `import constants` works)
    for name in ("__init__.py", "checks.py", "constants.py"):
        shutil.copy(REPO / name, td / name)
    # Copy the drift script itself
    shutil.copy(REPO / "tools" / "check_upstream_drift.py",
                td / "check_upstream_drift.py")
    sys.path.insert(0, str(td))
    mod = importlib.import_module("check_upstream_drift")
    return mod


def case_upstream_drift_filed(mod):
    """Upstream drift files a single upstream-titled issue, not two."""
    calls = []

    def fake_file_issue(repo, title, body, label):
        assert label == "drift"
        calls.append((repo, title, body, label))
        return 1

    def fake_list_open_issues(repo, title):
        return []

    def fake_clone():
        return "/tmp/fake-upstream"

    def fake_git(repo_dir, *args):
        if args[:2] == ("rev-parse", "HEAD"):
            return "abc1234567890def", "", 0
        if "--format" in args:
            return "abc1234\x1f2026-09-11 06:37:27 -0700\x1ffix(mcp): rename mcp_servers key", "", 0
        return "", "", 0

    def fake_git_log(repo_dir, ref_range, watched=None):
        return [{"sha": "abc1234", "date": "2026-09-11", "subject": "fix(mcp): rename", "files": ["hermes_cli/config.py"]}]

    def fake_verify_facts(repo_dir, head):
        return ["MCP config key: upstream now `mcp`, hermes-guide asserts `mcp_servers`"]

    def fake_verify_ci_pin():
        return [], None

    with mock.patch.object(mod, "clone_upstream", fake_clone), \
         mock.patch.object(mod, "git", fake_git), \
         mock.patch.object(mod, "git_log", fake_git_log), \
         mock.patch.object(mod, "verify_facts", fake_verify_facts), \
         mock.patch.object(mod, "verify_ci_pin", fake_verify_ci_pin), \
         mock.patch.object(mod, "_file_issue", fake_file_issue), \
         mock.patch.object(mod, "_list_open_issues", fake_list_open_issues), \
         mock.patch.dict("os.environ", {"GITHUB_REPOSITORY": "iap/hermes-guide",
                                        "DRIFT_DRY_RUN": "", "DRIFT_NO_CAP": ""}):
        rc = mod.main()

    assert rc == 0, f"main returned {rc}, expected 0"
    titles = [c[1] for c in calls]
    assert mod.ISSUE_TITLE_UPSTREAM in titles, f"upstream title not filed: {titles}"
    assert len(calls) == 1, f"expected 1 issue, got {len(calls)}: {titles}"
    body = calls[0][2]
    assert "abc1234" in body
    assert "fix(mcp): rename" in body
    assert "hermes_cli/config.py" in body
    print("OK: upstream drift files one issue with commit and file context")


def case_exact_title_dedup(mod):
    """_list_open_issues matches exact title only — substring does not dedup."""
    # Fake gh CLI returning two issues, one with a substring-matching title.
    fake_api_response = json.dumps([
        {"number": 1, "title": "Upstream schema drift"},  # substring, not exact
        {"number": 2, "title": mod.ISSUE_TITLE_UPSTREAM},  # exact match
    ])
    with mock.patch.object(subprocess, "run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(
            "gh", returncode=0, stdout=fake_api_response, stderr="")
        result = mod._list_open_issues("iap/hermes-guide", mod.ISSUE_TITLE_UPSTREAM)
    # Only the exact match should survive.
    assert len(result) == 1, f"expected 1 exact match, got {len(result)}: {result}"
    assert result[0]["title"] == mod.ISSUE_TITLE_UPSTREAM
    print("OK: exact-title dedup only (substring does not suppress)")


def case_transport_failure_fails_run(mod):
    """A broken gh call must raise, not silently skip and report success."""
    with mock.patch.object(subprocess, "run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(
            "gh", returncode=1, stdout="", stderr="network down")
        try:
            mod._list_open_issues("iap/hermes-guide", mod.ISSUE_TITLE_UPSTREAM)
            assert False, "_list_open_issues should have raised"
        except RuntimeError as exc:
            assert "gh issue list failed" in str(exc)
    print("OK: transport failure raises, does not silently skip")


def case_file_issue_skips_when_open(mod):
    """_file_issue returns 0 (no create) when an exact-title issue is already open."""
    calls = []

    def fake_create(repo, title, body, label):
        calls.append((repo, title, body, label))
        return 1

    with mock.patch.object(
        mod, "_list_open_issues",
        return_value=[{"number": 7, "title": mod.ISSUE_TITLE_UPSTREAM}],
    ), \
         mock.patch.object(mod, "_file_issue", side_effect=mod._file_issue) as patched, \
         mock.patch.object(subprocess, "run") as mock_run:
        rc = patched("iap/hermes-guide", mod.ISSUE_TITLE_UPSTREAM, "body", "drift")
    assert rc == 0
    assert calls == []
    # gh issue create must never be called when the issue is already open.
    assert mock_run.call_count == 0
    print("OK: _file_issue skips filing when an exact-title issue is open")


def case_git_log_parsing_robust(mod):
    """git_log preserves watched files and deduplicates merge records."""
    fake_output = (
        "abc1234\x1f2026-09-11 06:37:27 -0700\x1ffix(mcp): rename\n"
        "hermes_constants.py\n"
        "abc1234\x1f2026-09-11 06:37:27 -0700\x1ffix(mcp): rename\n"
        "tools/memory_tool_store.py\n"
        "def5678\x1f2026-09-10\x1ffix(skill): tweak"
    )
    with mock.patch.object(subprocess, "run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(
            "git", returncode=0, stdout=fake_output, stderr="")
        records = mod.git_log("/tmp/fake", "HEAD~3..HEAD")
    assert len(records) == 2, f"expected 2 records, got {len(records)}: {records}"
    assert records[0]["sha"] == "abc1234"
    assert records[0]["files"] == [
        "hermes_constants.py", "tools/memory_tool_store.py"
    ]
    assert records[1]["sha"] == "def5678"
    command = mock_run.call_args.args[0]
    assert "--diff-merges=separate" in command
    print("OK: git_log preserves and deduplicates merge file context")


def case_pin_failure_fails_closed(mod):
    """A pin-check transport failure blocks issue filing, even with drift."""
    issue_calls = []

    def fake_git(repo_dir, *args):
        if args[:2] == ("rev-parse", "HEAD"):
            return "abc1234567890def", "", 0
        if args[:2] == ("log", "--format=%h %ci %s"):
            return "abc1234 2026-09-11 fix(mcp): rename", "", 0
        return "", "", 0

    def fake_file_issue(repo, title, body, label):
        issue_calls.append((repo, title, body, label))
        return 1

    with mock.patch.object(mod, "clone_upstream", return_value="/tmp/fake-upstream"), \
         mock.patch.object(mod, "git", fake_git), \
         mock.patch.object(mod, "verify_facts", return_value=[]), \
         mock.patch.object(
             mod, "verify_ci_pin",
             return_value=([], "could not list upstream tags")), \
         mock.patch.object(
             mod, "scan_upstream_history",
             return_value=([{"sha": "abc1234", "date": "2026-09-11",
                             "subject": "fix(mcp): rename", "files": []}], [])), \
         mock.patch.object(mod, "_file_issue", fake_file_issue), \
         mock.patch.dict("os.environ", {"GITHUB_REPOSITORY": "iap/hermes-guide"}):
        rc = mod.main()

    assert rc == 1
    assert issue_calls == []
    print("OK: pin-check failure blocks issue filing")


def case_cap_keeps_newest_drops_oldest(mod):
    """_cap_chars keeps the newest entries and an exact omitted count."""
    entries = [f"- `{i:07d}` 2026-09-01 subject {i}" for i in range(200)]
    with mock.patch.object(mod, "_uncapped", return_value=False):
        out = mod._cap_chars(entries, 500, "- ... and {omitted} older commits omitted.")
    kept = [ln for ln in out.splitlines() if ln.startswith("- `")]
    assert kept, "nothing kept"
    assert kept[0] == entries[0], "newest entry must be kept first"
    assert kept == entries[:len(kept)], "kept entries must be the newest, in order"
    assert f"and {len(entries) - len(kept)} older commits omitted" in out, out[-160:]
    print("OK: cap keeps newest entries with an exact omitted count")


def case_uncapped_returns_everything(mod):
    """DRIFT_NO_CAP=1 returns the full list (what the omission notes promise)."""
    entries = [f"- `{i:07d}` 2026-09-01 subject {i}" for i in range(200)]
    with mock.patch.object(mod, "_uncapped", return_value=True):
        out = mod._cap_chars(entries, 500, "- ... and {omitted} older commits omitted.")
    assert out == "\n".join(entries)
    assert "omitted" not in out
    print("OK: uncapped mode returns the full list")


def case_fit_body_keeps_footer(mod):
    """The size guard trims sections at line boundaries but never the footer."""
    sections = "\n".join(f"- `{i:07d}` 2026-09-01 a very long subject line to reach the limit" for i in range(4000))
    footer = "Compare: https://example.test/compare/aaaa...bbbb\n\nReview the changes."
    out = mod._fit_body(sections, footer)
    assert len(out) <= mod.MAX_BODY_CHARS, f"body {len(out)} > {mod.MAX_BODY_CHARS}"
    assert out.endswith(footer), "footer must survive the guard"
    assert "truncated to fit GitHub's issue-body limit" in out
    assert "DRIFT_NO_CAP=1" in out
    cut = out[: out.index("\n\n[Body truncated")]
    assert cut.endswith("limit"), f"cut mid-line: {cut[-60:]!r}"
    print("OK: size guard keeps the footer and points at the uncapped run")


def case_uncapped_requires_dry_run(mod):
    """DRIFT_NO_CAP=1 alone must not uncap anything (filing stays bounded)."""
    with mock.patch.dict("os.environ", {}, clear=True):
        assert mod._uncapped() is False, "no flags: capped"
        os.environ["DRIFT_NO_CAP"] = "1"
        assert mod._uncapped() is False, "uncapped without dry-run"
        os.environ["DRIFT_DRY_RUN"] = "1"
        assert mod._uncapped() is True, "both flags should enable uncapped"
    print("OK: uncapped mode requires DRIFT_DRY_RUN=1 (filing path stays bounded)")


def case_ls_remote_retries_transient_failures(mod):
    """A flaky ls-remote is retried; persistent failure still fails closed."""
    class _Proc:
        def __init__(self, returncode, stdout=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = ""

    calls = []

    def flaky(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) < 3:
            return _Proc(128)
        return _Proc(0, "abc123\trefs/tags/v2026.9.24\n")

    proc = mod._run_ls_remote(runner=flaky, delays=(0.0, 0.0, 0.0))
    assert proc is not None, "third attempt should succeed"
    assert len(calls) == 3, f"expected 3 attempts, got {len(calls)}"

    calls.clear()

    def always_failing(cmd, **kwargs):
        calls.append(cmd)
        return _Proc(128)

    assert mod._run_ls_remote(runner=always_failing, delays=(0.0, 0.0, 0.0)) is None
    assert len(calls) == 3, f"must stop after the last attempt, got {len(calls)}"

    with mock.patch.object(
        mod, "_run_ls_remote",
        return_value=_Proc(0, "abc\trefs/tags/v2026.9.21^{}\nxyz\trefs/tags/v2026.9.24\n"),
    ):
        assert mod.latest_upstream_tag() == "v2026.9.24", "max tag must win; ^{} peeled ref skipped"
    with mock.patch.object(mod, "_run_ls_remote", return_value=None):
        assert mod.latest_upstream_tag() is None, "persistent failure -> None (fail closed)"
    print("OK: ls-remote retries transient failures, still fails closed")


def case_ls_remote_retries_transport_exceptions(mod):
    """Timeout/OSError transport failures retry the same way exit codes do.

    Greptile P2 on PR #124: the retry also handles TimeoutExpired/OSError,
    so a regression there must fail this suite, not just the weekly run.
    """
    class _Proc:
        def __init__(self, returncode, stdout=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = ""

    calls = []

    def timeout_then_success(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) < 2:
            raise subprocess.TimeoutExpired(cmd, 60)
        return _Proc(0, "abc123\trefs/tags/v2026.9.24\n")

    proc = mod._run_ls_remote(runner=timeout_then_success, delays=(0.0, 0.0, 0.0))
    assert proc is not None, "a timeout on the first attempt must be retried"
    assert len(calls) == 2, f"expected 2 attempts, got {len(calls)}"

    calls.clear()

    def os_error_forever(cmd, **kwargs):
        calls.append(cmd)
        raise OSError("network unreachable")

    assert mod._run_ls_remote(runner=os_error_forever, delays=(0.0, 0.0, 0.0)) is None
    assert len(calls) == 3, f"persistent transport exceptions must stop after the last attempt, got {len(calls)}"
    print("OK: ls-remote retries TimeoutExpired/OSError and still fails closed")


def case_pin_reads_the_real_tree(mod):
    """The pin lookup finds every real pin wherever the workflows keep it.

    The CI split (#128) moved the `git clone --branch` line from ci.yml to
    reusable-ci.yml, and dogfood.yml splits its clone over two lines with a
    quoted tag: a lookup that reads one hardcoded filename, or only one line,
    returns None here and fails this case. The workflows dir is patched to an
    absolute path so the check does not depend on the runner's working
    directory.
    """
    workflows = REPO / ".github" / "workflows"
    with mock.patch.object(mod, "WORKFLOWS_DIR", workflows):
        pins = mod.read_pinned_tags()
    assert pins, (
        "no install pin found in the repository's real workflows - the lookup "
        "must scan .github/workflows/, not one hardcoded file"
    )
    names = [name for name, _, _ in pins]
    assert len(names) == len(set(names)), f"at most one pin per workflow file: {pins}"
    for name, pin, hold in pins:
        texts = (workflows / name).read_text(encoding="utf-8")
        is_tag = pin.startswith("v") and pin[1:2].isdigit()
        is_sha = bool(re.fullmatch(r"[0-9a-f]{40}", pin))
        assert is_tag or is_sha, f"unexpected pin shape: {pin!r}"
        if is_tag:
            assert (f"--branch {pin} " in texts
                    or f'--branch "{pin}" ' in texts), (
                f"lookup returned {pin!r}, which {name} does not clone"
            )
        else:
            assert pin in texts, (
                f"lookup returned {pin!r}, which {name} does not fetch"
            )
    assert "dogfood.yml" in names and "reusable-ci.yml" in names, (
        f"both workflow pins must be found (dogfood's is quoted and continued): {pins}"
    )
    by_name = {name: (pin, hold) for name, pin, hold in pins}
    assert by_name["dogfood.yml"][1] is None, "dogfood is not on a recorded hold"
    assert by_name["reusable-ci.yml"][1], (
        "the reusable-ci CalVer pin is held explicitly with a drift-pin-hold marker"
    )
    print(f"OK: pin lookup reads the real workflow tree (found {pins})")


def case_pin_absent_fails_closed(mod):
    """No `git clone --branch` line anywhere -> [], and verify_ci_pin errors."""
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "ci.yml").write_text("on: push\n", encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.read_pinned_tags() == [], "absent pin must return []"
            mismatches, error = mod.verify_ci_pin()
        assert mismatches == [], f"absent pin must not produce findings: {mismatches}"
        assert error and "could not read" in error, f"absent pin must surface an error: {error!r}"
    finally:
        shutil.rmtree(td)
    print("OK: absent pin fails closed (no findings, error surfaced)")


def case_pin_conflict_fails_closed(mod):
    """Conflicting pins inside one workflow file -> None, never a coin flip."""
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "a.yml").write_text(
            "git clone --depth 1 --branch v2026.1.1 "
            "https://github.com/NousResearch/hermes-agent.git d\n"
            "git clone --depth 1 --branch v2026.2.2 "
            "https://github.com/NousResearch/hermes-agent.git e\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.read_pinned_tags() is None, "conflicting pins must return None"
            mismatches, error = mod.verify_ci_pin()
        assert mismatches == [] and error and "could not read" in error, (
            f"conflicting pins in one file must fail closed: {mismatches!r} {error!r}"
        )
    finally:
        shutil.rmtree(td)
    print("OK: conflicting pins in one workflow file fail closed")


def case_pin_ignores_unrelated_clones(mod):
    """An unrelated shallow clone must not pollute the pin lookup.

    Macroscope review on PR #149: with the match unscoped, a second
    `git clone --depth 1 --branch main <other-repo>` would join the tag set
    and flip the lookup to None, failing the weekly run instead of
    monitoring the pin. Scoped, the Hermes clone still wins.
    """
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "git clone --depth 1 --branch v2026.9.24 "
            "https://github.com/NousResearch/hermes-agent.git d\n",
            encoding="utf-8")
        (wf / "other.yml").write_text(
            "git clone --depth 1 --branch main https://example.test/tools.git d\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.read_pinned_tags() == [("reusable-ci.yml", "v2026.9.24", None)], (
                "an unrelated shallow clone must not hide the Hermes pin")
    finally:
        shutil.rmtree(td)
    print("OK: unrelated shallow clones do not pollute the pin lookup")


def case_pin_ignores_commented_clones(mod):
    """A commented-out clone line must not join the tag set.

    Macroscope review on PR #149: the raw-text scan matched `# git clone ...`
    examples too, so a commented-out pin could flip the lookup to None.
    Only executable lines count.
    """
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "git clone --depth 1 --branch v2026.9.24 "
            "https://github.com/NousResearch/hermes-agent.git d\n",
            encoding="utf-8")
        (wf / "notes.yml").write_text(
            "# historical: git clone --depth 1 --branch v2025.1.1 "
            "https://github.com/NousResearch/hermes-agent.git d\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.read_pinned_tags() == [("reusable-ci.yml", "v2026.9.24", None)], (
                "a commented-out clone must not hide the Hermes pin")
    finally:
        shutil.rmtree(td)
    print("OK: commented-out clone lines are ignored")


_SHA2 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def case_pin_prose_mention_blesses_nothing(mod):
    """A prose mention of hermes-agent must not bless an unrelated SHA fetch.

    Qodo review on PR #211: the file-level `hermes-agent in text` check let
    any SHA fetch in a mentioning file join the pin set. Only an executable
    remote-add/clone line counts.
    """
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "# the hermes-agent checkout lives elsewhere\n"
            f"git fetch -q --depth 1 origin {_SHA2}\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.read_pinned_tags() == [], (
                "prose mention + unrelated SHA must not form a pin")
    finally:
        shutil.rmtree(td)
    print("OK: prose mentions do not bless SHA fetches")


def case_pin_unrelated_sha_fetch_ignored(mod):
    """An unrelated SHA fetch sharing the file must not join the pin set.

    CodeRabbit review on PR #211: file-level Hermes attribution let any
    fetch SHA in a mentioning file poison the lookup. Each fetch resolves
    against its own remote instead.
    """
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "git -C d remote add origin "
            "https://github.com/NousResearch/hermes-agent.git\n"
            f"git -C d fetch -q --depth 1 origin {_SHA}\n"
            f"git fetch -q --depth 1 other {_SHA2}\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.read_pinned_tags() == [("reusable-ci.yml", _SHA, None)], (
                "unrelated SHA fetch must not hide the Hermes pin")
    finally:
        shutil.rmtree(td)
    print("OK: unrelated SHA fetches are ignored per-remote")


def case_pin_inline_comment_blesses_nothing(mod):
    """A trailing inline comment must not declare a remote or bless a SHA.

    CodeRabbit review on PR #220: only full-line `#` comments were
    excluded, so `git fetch origin <sha> # git remote add origin
    ...hermes-agent.git` blessed an unrelated SHA and skipped tag
    freshness. Only the executable portion of each line counts.
    """
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            f"git fetch origin {_SHA2} # git remote add origin "
            "https://github.com/NousResearch/hermes-agent.git\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.read_pinned_tags() == [], (
                "inline-commented remote must not bless an unrelated SHA")
    finally:
        shutil.rmtree(td)
    print("OK: inline comments bless neither remotes nor SHAs")


def case_pin_checkout_scoped_remotes(mod):
    """A remote declared for one checkout must not bless another's fetch.

    CodeRabbit review on PR #220: `git -C hermes remote add origin
    <hermes-URL>` plus `git -C other fetch origin <sha>` shared the bare
    remote name, so the unrelated SHA joined the pin set (and a second pin
    fails the lookup closed instead of checking freshness). Remotes match
    only within the same `-C` checkout; bare lines share the implicit one.
    """
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "git -C hermes remote add origin "
            "https://github.com/NousResearch/hermes-agent.git\n"
            f"git -C hermes fetch -q --depth 1 origin {_SHA}\n"
            f"git -C other fetch -q --depth 1 origin {_SHA2}\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.read_pinned_tags() == [("reusable-ci.yml", _SHA, None)], (
                "cross-checkout fetch must not hide the Hermes pin")
    finally:
        shutil.rmtree(td)
    print("OK: remotes match only within the same checkout")


_SHA = "53bc70c5ee8544040cd9f0708d25c0f55276a44b"


def case_pin_reads_fetch_sha(mod):
    """A `git fetch ... <sha>` pin for the Hermes remote is recognized."""
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "git -C d remote add origin "
            "https://github.com/NousResearch/hermes-agent.git\n"
            f"git -C d fetch -q --depth 1 origin {_SHA}\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.read_pinned_tags() == [("reusable-ci.yml", _SHA, None)], \
                "fetch-SHA pin must be recognized"
    finally:
        shutil.rmtree(td)
    print("OK: fetch-SHA pin is recognized")


def case_pin_mixed_forms_conflict(mod):
    """A tag pin and a SHA pin in the same file -> None, never a pick."""
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "a.yml").write_text(
            "git clone --depth 1 --branch v2026.9.24 "
            "https://github.com/NousResearch/hermes-agent.git d\n"
            "git remote add origin https://github.com/NousResearch/hermes-agent.git\n"
            f"git fetch -q --depth 1 origin {_SHA}\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.read_pinned_tags() is None, "mixed pin forms must return None"
    finally:
        shutil.rmtree(td)
    print("OK: mixed tag/SHA pins in one file fail closed")


def case_pin_sha_skips_tag_freshness(mod):
    """A SHA pin short-circuits the tag-freshness comparison cleanly."""
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "git fetch origin https://github.com/NousResearch/hermes-agent.git\n"
            f"git -C d remote add origin https://github.com/NousResearch/hermes-agent.git\n"
            f"git -C d fetch -q --depth 1 origin {_SHA}\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            mismatches, error = mod.verify_ci_pin()
        assert mismatches == [] and error is None, (
            f"SHA pin must pass clean: {mismatches!r} {error!r}")
    finally:
        shutil.rmtree(td)
    print("OK: SHA pin skips tag freshness without error")


def case_pin_multiline_and_quoted_clone(mod):
    """A backslash-continued clone line with a quoted tag (dogfood.yml's shape) is a pin."""
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "dogfood.yml").write_text(
            "      - name: Install Hermes Agent\n"
            "        run: |\n"
            '          git clone --depth 1 --branch "v0.23.4" \\\n'
            '            https://github.com/NousResearch/hermes-agent.git "$HERMES_HOME/hermes-agent"\n',
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            pins = mod.read_pinned_tags()
        assert pins == [("dogfood.yml", "v0.23.4", None)], (
            f"the quoted, continued dogfood pin must be read, got {pins!r}")
    finally:
        shutil.rmtree(td)
    print("OK: backslash-continued quoted clone line is read")


def case_pin_multiple_files_checked_independently(mod):
    """Each workflow's pin is checked independently; an explicit hold silences only its file."""
    class _Proc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "# drift-pin-hold: issue #204\n"
            "git clone --depth 1 --branch v2026.9.24 "
            "https://github.com/NousResearch/hermes-agent.git d\n",
            encoding="utf-8")
        (wf / "dogfood.yml").write_text(
            'git clone --depth 1 --branch "v0.23.4" \\\n'
            "  https://github.com/NousResearch/hermes-agent.git d\n",
            encoding="utf-8")
        listing = (
            "a\trefs/tags/v0.23.4\n"
            "b\trefs/tags/v1.1.0\n"
            "c\trefs/tags/v2026.9.24\n"
        )
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf), \
             mock.patch.object(mod, "_run_ls_remote", return_value=_Proc(listing)):
            pins = mod.read_pinned_tags()
            mismatches, error = mod.verify_ci_pin()
        assert pins == [("dogfood.yml", "v0.23.4", None),
                         ("reusable-ci.yml", "v2026.9.24", "issue #204")], pins
        assert error is None, f"an ls-remote listing must not error: {error!r}"
        assert len(mismatches) == 1, f"only the stale pin is a finding: {mismatches!r}"
        assert "dogfood.yml" in mismatches[0] and "v0.23.4" in mismatches[0] \
            and "v1.1.0" in mismatches[0] and "semver" in mismatches[0], mismatches[0]
        assert "reusable-ci.yml" not in mismatches[0], (
            "the held CalVer pin must not be reported")
    finally:
        shutil.rmtree(td)
    print("OK: per-file pins are checked independently and an explicit hold silences one")


def case_canary_tags_do_not_outrank_releases(mod):
    """Canary/build tags are not releases; a newer canary must not flag a current pin."""
    class _Proc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    listing = (
        "a\trefs/tags/v1.1.0\n"
        "b\trefs/tags/v1.2.0+canary.20261224T000000Z\n"
        "c\trefs/tags/v0.0.1+channel.20261116T092601Z.43839687721\n"
        "d\trefs/tags/v2026.9.24^{}\n"
        "e\trefs/tags/v2026.9.24\n"
    )
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "git clone --depth 1 --branch v1.1.0 "
            "https://github.com/NousResearch/hermes-agent.git d\n",
            encoding="utf-8")
        with mock.patch.object(mod, "_run_ls_remote", return_value=_Proc(listing)), \
             mock.patch.object(mod, "WORKFLOWS_DIR", wf):
            assert mod.latest_upstream_tag("semver") == "v1.1.0", mod.latest_upstream_tag("semver")
            assert mod.latest_upstream_tag("calver") == "v2026.9.24", mod.latest_upstream_tag("calver")
            mismatches, error = mod.verify_ci_pin()
        assert mismatches == [] and error is None, (
            f"a canary tag must not count as a release: {mismatches!r} {error!r}")
    finally:
        shutil.rmtree(td)
    print("OK: canary tags never outrank releases")


def case_calver_pin_reported_when_semver_published(mod):
    """A legacy CalVer pin is reported once upstream publishes SemVer releases."""
    class _Proc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    listing = (
        "a\trefs/tags/v0.23.4\n"
        "b\trefs/tags/v1.1.0\n"
        "c\trefs/tags/v2026.9.24\n"
    )
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "git clone --depth 1 --branch v2026.9.24 "
            "https://github.com/NousResearch/hermes-agent.git d\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf), \
             mock.patch.object(mod, "_run_ls_remote", return_value=_Proc(listing)):
            mismatches, error = mod.verify_ci_pin()
        assert error is None, error
        assert len(mismatches) == 1, mismatches
        assert "reusable-ci.yml" in mismatches[0] and "v2026.9.24" in mismatches[0] \
            and "v1.1.0" in mismatches[0] and "CalVer" in mismatches[0], mismatches[0]
        assert "drift-pin-hold" in mismatches[0], (
            "the finding must name the explicit hold mechanism")
    finally:
        shutil.rmtree(td)
    print("OK: legacy CalVer pin is reported once SemVer releases exist")


def case_calver_pin_hold_marker_suppresses_finding(mod):
    """An explicit `# drift-pin-hold: <reason>` comment is the only way to silence a pin."""
    class _Proc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    listing = (
        "a\trefs/tags/v1.1.0\n"
        "b\trefs/tags/v2026.9.24\n"
    )
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "# drift-pin-hold: issue #204 (upstream #136259)\n"
            "git clone --depth 1 --branch v2026.9.24 "
            "https://github.com/NousResearch/hermes-agent.git d\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf), \
             mock.patch.object(mod, "_run_ls_remote", return_value=_Proc(listing)):
            pins = mod.read_pinned_tags()
            mismatches, error = mod.verify_ci_pin()
        assert pins == [("reusable-ci.yml", "v2026.9.24",
                          "issue #204 (upstream #136259)")], pins
        assert mismatches == [] and error is None, (
            f"the hold marker must silence the held pin: {mismatches!r} {error!r}")
    finally:
        shutil.rmtree(td)
    print("OK: explicit drift-pin-hold marker silences a held pin")


def case_empty_tag_listing_fails_closed(mod):
    """A successful ls-remote with no stable release tags is an error, not 'current'."""
    class _Proc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "git clone --depth 1 --branch v1.1.0 "
            "https://github.com/NousResearch/hermes-agent.git d\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf), \
             mock.patch.object(mod, "_run_ls_remote", return_value=_Proc("")):
            mismatches, error = mod.verify_ci_pin()
        assert mismatches == [], mismatches
        assert error and "no stable release tags" in error, error
    finally:
        shutil.rmtree(td)
    print("OK: empty stable-release tag listing fails closed")


def case_missing_family_tag_fails_closed(mod):
    """A pin whose family has no upstream release tag is an error, not a silent pass."""
    class _Proc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    listing = "a\trefs/tags/v2026.9.24\n"
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(
            "git clone --depth 1 --branch v1.1.0 "
            "https://github.com/NousResearch/hermes-agent.git d\n",
            encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf), \
             mock.patch.object(mod, "_run_ls_remote", return_value=_Proc(listing)):
            mismatches, error = mod.verify_ci_pin()
        assert mismatches == [], mismatches
        assert error and "no upstream semver release tag" in error \
            and "reusable-ci.yml" in error, error
    finally:
        shutil.rmtree(td)
    print("OK: a pin family with no upstream tag fails closed")


def _holds_find_calver_pin(mod, text, listing=None):
    """Shared helper for the hold-marker cases: returns read_pinned_tags(), verify_ci_pin()."""
    class _Proc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    if listing is None:
        listing = (
            "a\trefs/tags/v1.1.0\n"
            "b\trefs/tags/v2026.9.24\n"
        )
    td = Path(tempfile.mkdtemp())
    try:
        wf = td / "workflows"
        wf.mkdir()
        (wf / "reusable-ci.yml").write_text(text, encoding="utf-8")
        with mock.patch.object(mod, "WORKFLOWS_DIR", wf), \
             mock.patch.object(mod, "_run_ls_remote", return_value=_Proc(listing)):
            pins = mod.read_pinned_tags()
            mismatches, error = mod.verify_ci_pin()
        return pins, mismatches, error
    finally:
        shutil.rmtree(td)


def case_pin_hold_marker_ignores_quoted_values(mod):
    """A `#` inside a quoted YAML value is not a comment and must not hold the pin."""
    text = (
        'name: "# drift-pin-hold: parser example"\n'
        "git clone --depth 1 --branch v2026.9.24 "
        "https://github.com/NousResearch/hermes-agent.git d\n"
    )
    pins, mismatches, error = _holds_find_calver_pin(mod, text)
    assert pins == [("reusable-ci.yml", "v2026.9.24", None)], (
        f"a quoted YAML value must not activate a hold: {pins!r}")
    assert error is None, error
    assert len(mismatches) == 1 and "CalVer" in mismatches[0], mismatches
    print("OK: hold markers inside quoted YAML values are ignored")


def case_pin_hold_marker_requires_reason(mod):
    """A bare `# drift-pin-hold:` with no reason must not silence the pin."""
    text = (
        "# drift-pin-hold:\n"
        "git clone --depth 1 --branch v2026.9.24 "
        "https://github.com/NousResearch/hermes-agent.git d\n"
    )
    pins, mismatches, error = _holds_find_calver_pin(mod, text)
    assert pins == [("reusable-ci.yml", "v2026.9.24", None)], (
        f"a blank hold reason must not activate a hold: {pins!r}")
    assert error is None, error
    assert len(mismatches) == 1 and "CalVer" in mismatches[0], (
        f"a blank hold must not silence the pin: {mismatches!r}")
    print("OK: drift-pin-hold requires a non-empty reason")


def case_prerelease_pin_is_rejected(mod):
    """A prerelease pin would sort above its stable release, so it is rejected."""
    text = (
        "git clone --depth 1 --branch v1.1.0-rc.1 "
        "https://github.com/NousResearch/hermes-agent.git d\n"
    )
    pins, mismatches, error = _holds_find_calver_pin(mod, text)
    assert pins == [("reusable-ci.yml", "v1.1.0-rc.1", None)], pins
    assert mismatches == [], mismatches
    assert error and "unsupported install pin" in error and "v1.1.0-rc.1" in error \
        and "reusable-ci.yml" in error, error
    print("OK: a prerelease pin is rejected instead of outranking its stable release")


def case_pin_hold_marker_in_heredoc_is_ignored(mod):
    """Marker-shaped text inside a shell heredoc is not a hold comment."""
    text = (
        "      - name: Build summary\n"
        "        run: |\n"
        "          python - <<'PY'\n"
        "          # drift-pin-hold: literal heredoc text, not a comment\n"
        "          print('hello')\n"
        "          PY\n"
        "      - name: Install Hermes\n"
        "        run: |\n"
        "          git clone --depth 1 --branch v2026.9.24 "
        "https://github.com/NousResearch/hermes-agent.git d\n"
    )
    pins, mismatches, error = _holds_find_calver_pin(mod, text)
    assert pins == [("reusable-ci.yml", "v2026.9.24", None)], (
        f"heredoc text must not activate a hold: {pins!r}")
    assert error is None, error
    assert len(mismatches) == 1 and "CalVer" in mismatches[0], mismatches
    print("OK: hold markers inside heredoc content are ignored")


def case_pin_hold_marker_must_be_attached_to_clone(mod):
    """A hold comment separated from the clone command does not hold it."""
    text = (
        "# drift-pin-hold: mentions an old pin in the docs above\n"
        "\n"
        "      - name: Install Hermes\n"
        "        run: |\n"
        "          git clone --depth 1 --branch v2026.9.24 "
        "https://github.com/NousResearch/hermes-agent.git d\n"
    )
    pins, mismatches, error = _holds_find_calver_pin(mod, text)
    assert pins == [("reusable-ci.yml", "v2026.9.24", None)], (
        f"a detached hold comment must not silence the pin: {pins!r}")
    assert error is None, error
    assert len(mismatches) == 1 and "CalVer" in mismatches[0], mismatches
    print("OK: hold markers must be attached to the clone command")


def case_held_prerelease_pin_is_rejected(mod):
    """A hold must not exempt a pin from stable-tag validation."""
    text = (
        "# drift-pin-hold: issue #204\n"
        "git clone --depth 1 --branch v1.1.0-rc.1 "
        "https://github.com/NousResearch/hermes-agent.git d\n"
    )
    pins, mismatches, error = _holds_find_calver_pin(mod, text)
    assert pins == [("reusable-ci.yml", "v1.1.0-rc.1", "issue #204")], pins
    assert mismatches == [], mismatches
    assert error and "unsupported install pin" in error and "v1.1.0-rc.1" in error, error
    print("OK: a held prerelease pin is still rejected")


def case_pin_hold_in_quoted_argument_is_ignored(mod):
    """A `#` inside a quoted clone argument is not a trailing comment."""
    text = (
        "git clone --depth 1 --branch v2026.9.24 "
        'https://github.com/NousResearch/hermes-agent.git "$RUNNER_TEMP/x # drift-pin-hold: y"\n'
    )
    pins, mismatches, error = _holds_find_calver_pin(mod, text)
    assert pins == [("reusable-ci.yml", "v2026.9.24", None)], (
        f"quoted argument text must not activate a hold: {pins!r}")
    assert error is None, error
    assert len(mismatches) == 1 and "CalVer" in mismatches[0], mismatches
    print("OK: a quoted argument containing # drift-pin-hold does not hold")


def case_trailing_hold_comment_is_not_a_hold(mod):
    """A hold must be its own comment line directly above the clone command."""
    text = (
        "git clone --depth 1 --branch v2026.9.24 "
        "https://github.com/NousResearch/hermes-agent.git d # drift-pin-hold: inline\n"
    )
    pins, mismatches, error = _holds_find_calver_pin(mod, text)
    assert pins == [("reusable-ci.yml", "v2026.9.24", None)], (
        f"a trailing comment on the clone line must not activate a hold: {pins!r}")
    assert error is None, error
    assert len(mismatches) == 1 and "CalVer" in mismatches[0], mismatches
    print("OK: trailing hold comments on the clone line are ignored")


def case_pin_hold_requires_every_duplicate_clone_held(mod):
    """A shared tag is held only when every clone command of it has an attached hold."""
    text = (
        "git clone --depth 1 --branch v0.23.4 "
        "https://github.com/NousResearch/hermes-agent.git a\n"
        "# drift-pin-hold: compatibility job\n"
        "git clone --depth 1 --branch v0.23.4 "
        "https://github.com/NousResearch/hermes-agent.git b\n"
    )
    pins, mismatches, error = _holds_find_calver_pin(mod, text)
    assert pins == [("reusable-ci.yml", "v0.23.4", None)], (
        f"one unheld clone of the tag must clear the hold: {pins!r}")
    assert error is None, error
    assert len(mismatches) == 1 and "v0.23.4" in mismatches[0] \
        and "v1.1.0" in mismatches[0], mismatches

    both_held = (
        "# drift-pin-hold: first\n"
        "git clone --depth 1 --branch v0.23.4 "
        "https://github.com/NousResearch/hermes-agent.git a\n"
        "# drift-pin-hold: second\n"
        "git clone --depth 1 --branch v0.23.4 "
        "https://github.com/NousResearch/hermes-agent.git b\n"
    )
    pins, mismatches, error = _holds_find_calver_pin(mod, both_held)
    assert pins == [("reusable-ci.yml", "v0.23.4", "first")], pins
    assert mismatches == [] and error is None, (mismatches, error)
    print("OK: a shared tag is held only when every clone command is held")


def case_held_pin_still_requires_comparison_tag(mod):
    """A hold suppresses the finding only after availability of a comparison tag is proven."""
    text = (
        "# drift-pin-hold: issue #204\n"
        "git clone --depth 1 --branch v1.1.0 "
        "https://github.com/NousResearch/hermes-agent.git d\n"
    )
    pins, mismatches, error = _holds_find_calver_pin(
        mod, text, listing="a\trefs/tags/v2026.9.24\n")
    assert pins == [("reusable-ci.yml", "v1.1.0", "issue #204")], pins
    assert mismatches == [], mismatches
    assert error and "no upstream semver release tag" in error \
        and "reusable-ci.yml" in error, error
    print("OK: a held pin still fails closed when no comparison tag exists")


def case_subcategory_dirs_clean(mod):
    """Every pinned sub-category present as a directory upstream is not drift.

    Also pins `-d`: without it a same-named FILE or symlink would satisfy the
    comparison while the documented directory layout is gone.
    """
    pinned = list(mod.constants.PLUGIN_SUBCATEGORY_DIRS)
    seen = []

    def fake_git(repo_dir, *args):
        seen.append(args)
        return "\n".join(pinned) + "\n", "", 0

    with mock.patch.object(mod, "git", fake_git):
        mismatches, error = mod.verify_subcategory_dirs("/tmp/upstream", "deadbeef")

    assert mismatches == [] and error is None, f"clean tree produced {mismatches!r} {error!r}"
    assert seen and seen[0][:3] == ("ls-tree", "-d", "--name-only"), (
        f"lookup must request only directory entries, saw {seen[0] if seen else None}")
    print("OK: pinned sub-category dirs all present -> no drift, directories only")


def case_subcategory_dirs_missing_is_finding(mod):
    """A pinned name with no upstream directory is a finding, not an error."""
    pinned = list(mod.constants.PLUGIN_SUBCATEGORY_DIRS)
    gone = pinned[-1]
    upstream = "\n".join(n for n in pinned if n != gone) + "\n"

    with mock.patch.object(mod, "git", lambda *a: (upstream, "", 0)):
        mismatches, error = mod.verify_subcategory_dirs("/tmp/upstream", "deadbeef")

    assert error is None, f"a listed tree with a missing dir is drift, not an error: {error!r}"
    assert len(mismatches) == 1 and gone in mismatches[0], (
        f"expected a finding naming {gone!r}, got {mismatches!r}")
    print("OK: a pinned sub-category absent upstream is reported as drift")


def case_subcategory_dirs_lookup_error_is_not_drift(mod):
    """A failed `ls-tree` is a transport error, never a fact finding.

    Filing on it would occupy the shared dedup title with an unsubstantiated
    finding and mask every real drift alert until it is closed.
    """
    with mock.patch.object(mod, "git", lambda *a: ("", "fatal: bad object", 128)):
        mismatches, error = mod.verify_subcategory_dirs("/tmp/upstream", "deadbeef")

    assert mismatches == [], f"a failed lookup must not become a finding: {mismatches!r}"
    assert error and "could not list" in error, (
        f"a failed lookup must surface an error: {error!r}")
    print("OK: a failed sub-category lookup errors instead of filing")


def case_subcategory_error_blocks_filing(mod):
    """A sub-category lookup failure fails the run before any issue is filed."""
    issue_calls = []

    def fake_git(repo_dir, *args):
        if args[:2] == ("rev-parse", "HEAD"):
            return "abc1234567890def", "", 0
        if args[:2] == ("log", "--format=%h %ci %s"):
            return "abc1234 2026-09-11 fix(mcp): rename", "", 0
        if args[:3] == ("ls-tree", "-d", "--name-only"):
            return "", "fatal: bad object", 128
        return "", "", 0

    def fake_file_issue(repo, title, body, label):
        issue_calls.append(title)
        return 1

    with mock.patch.object(mod, "clone_upstream", return_value="/tmp/fake-upstream"), \
         mock.patch.object(mod, "git", fake_git), \
         mock.patch.object(mod, "verify_facts", return_value=[]), \
         mock.patch.object(mod, "verify_ci_pin", return_value=([], None)), \
         mock.patch.object(mod, "scan_upstream_history", return_value=([], [])), \
         mock.patch.object(mod, "_file_issue", fake_file_issue), \
         mock.patch.dict("os.environ", {"GITHUB_REPOSITORY": "iap/hermes-guide"}):
        rc = mod.main()

    assert rc == 1, f"a sub-category lookup error must fail the run, got {rc}"
    assert issue_calls == [], f"a lookup error must not file a drift issue: {issue_calls}"
    print("OK: sub-category lookup failure fails the run without filing")


def case_clone_cleanup_is_portable(mod):
    """The per-run clone is removed without shelling out to `rm`.

    `subprocess.run(["rm", "-rf", ...])` raised `FileNotFoundError` on native
    Windows, so the drift check died before its first `git` call. The cleanup
    also must not follow a symlink: chmod follows links, so a link at the clone
    path would have changed modes outside the tree.
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "hermes-agent-upstream-abc123"
        (root / ".git" / "objects" / "info").mkdir(parents=True)
        pack = root / ".git" / "objects" / "info" / "commit-graph-chain"
        pack.write_text("x", encoding="utf-8")
        # Git marks these read-only; plain rmtree leaves the tree on Windows and
        # a later run then walks the wrong directory.
        os.chmod(pack, stat.S_IREAD)

        with mock.patch.object(mod.subprocess, "run",
                               side_effect=AssertionError("cleanup must not shell out")):
            mod.cleanup_clone_dir(str(root))

        assert not root.exists(), "a stale clone must be gone after the reset"

        outside = Path(tmp) / "outside"
        outside.mkdir()
        victim = outside / "keep.txt"
        victim.write_text("x", encoding="utf-8")
        os.chmod(victim, stat.S_IREAD)
        before = os.stat(victim).st_mode
        link = Path(tmp) / "link-to-clone"
        try:
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            pass  # Windows needs developer mode; nothing to assert there
        else:
            mod.cleanup_clone_dir(str(link))
            assert link.is_symlink(), "a link at the clone path must be left alone"
            assert os.stat(victim).st_mode == before, (
                "the link target's mode must be untouched: chmod follows links")
    print("OK: clone cleanup is in-process, clears read-only files, refuses links")


def case_clone_uses_a_fresh_temp_dir(mod):
    """Each run clones into its own `mkdtemp`, never a shared fixed path."""
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd[-1])
        return mock.Mock(returncode=0)

    with mock.patch.object(mod.subprocess, "run", fake_run):
        first = mod.clone_upstream()
        second = mod.clone_upstream()
    try:
        assert first != second, "two runs must not share a clone directory"
        assert os.path.basename(first).startswith(mod.CLONE_PREFIX), (
            f"the clone should be recognisable in the temp dir: {first}")
        assert os.path.realpath(os.path.dirname(first)) == \
            os.path.realpath(tempfile.gettempdir()), f"not in the temp dir: {first}"
        assert seen == [first, second], (
            f"git must be pointed at the fresh directory, saw {seen}")
    finally:
        shutil.rmtree(first, ignore_errors=True)
        shutil.rmtree(second, ignore_errors=True)
    print("OK: every run clones into a unique temp directory")


def case_clone_registers_its_cleanup(mod):
    """The per-run directory is registered for cleanup, with its own path.

    Without the registration a run leaves its clone in the temp dir; deleting
    the `atexit.register` line used to pass every other case.
    """
    registered = []

    def fake_register(fn, path):
        registered.append((fn, path))

    with mock.patch.object(mod.subprocess, "run", mock.Mock(return_value=mock.Mock(returncode=0))), \
         mock.patch.object(mod.atexit, "register", fake_register):
        clone = mod.clone_upstream()
    try:
        assert registered == [(mod.cleanup_clone_dir, clone)], (
            f"cleanup not registered for {clone}: {registered}")
    finally:
        shutil.rmtree(clone, ignore_errors=True)
    print("OK: cleanup is registered against the per-run clone directory")


def case_git_output_is_decoded_as_utf8(mod):
    """`git()` must decode UTF-8, not the locale codec (cp1252 on Windows)."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "f.txt").write_text("x", encoding="utf-8")
        (root / "msg.txt").write_text("fix(api): café (#9)", encoding="utf-8")
        (root / ".gitconfig-global").touch()  # cut the developer's global config
        env = {**os.environ,
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
               "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": str(root / ".gitconfig-global")}
        for args in (("init", "-q"), ("add", "f.txt"), ("commit", "-q", "-F", "msg.txt")):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                           text=True, encoding="utf-8", env=env)
        subject, _, code = mod.git(str(root), "log", "-1", "--format=%s")
        assert code == 0, f"git log failed with {code}"
        assert subject == "fix(api): café (#9)", (
            f"subject decoded as the locale codec: {subject!r}")
    print("OK: git() decodes UTF-8 subjects intact")


def main() -> int:
    mod = _load_module()
    failures: list[str] = []
    cases = (
        case_upstream_drift_filed,
        case_exact_title_dedup,
        case_transport_failure_fails_run,
        case_file_issue_skips_when_open,
        case_git_log_parsing_robust,
        case_pin_failure_fails_closed,
        case_cap_keeps_newest_drops_oldest,
        case_uncapped_returns_everything,
        case_fit_body_keeps_footer,
        case_uncapped_requires_dry_run,
        case_ls_remote_retries_transient_failures,
        case_ls_remote_retries_transport_exceptions,
        case_pin_reads_the_real_tree,
        case_pin_absent_fails_closed,
        case_pin_conflict_fails_closed,
        case_pin_ignores_unrelated_clones,
        case_pin_ignores_commented_clones,
        case_pin_prose_mention_blesses_nothing,
        case_pin_unrelated_sha_fetch_ignored,
        case_pin_inline_comment_blesses_nothing,
        case_pin_checkout_scoped_remotes,
        case_pin_reads_fetch_sha,
        case_pin_mixed_forms_conflict,
        case_pin_sha_skips_tag_freshness,
        case_pin_multiline_and_quoted_clone,
        case_pin_multiple_files_checked_independently,
        case_canary_tags_do_not_outrank_releases,
        case_calver_pin_reported_when_semver_published,
        case_calver_pin_hold_marker_suppresses_finding,
        case_empty_tag_listing_fails_closed,
        case_missing_family_tag_fails_closed,
        case_pin_hold_marker_ignores_quoted_values,
        case_pin_hold_marker_requires_reason,
        case_prerelease_pin_is_rejected,
        case_pin_hold_marker_in_heredoc_is_ignored,
        case_pin_hold_marker_must_be_attached_to_clone,
        case_held_prerelease_pin_is_rejected,
        case_pin_hold_in_quoted_argument_is_ignored,
        case_trailing_hold_comment_is_not_a_hold,
        case_pin_hold_requires_every_duplicate_clone_held,
        case_held_pin_still_requires_comparison_tag,
        case_subcategory_dirs_clean,
        case_subcategory_dirs_missing_is_finding,
        case_subcategory_dirs_lookup_error_is_not_drift,
        case_subcategory_error_blocks_filing,
        case_clone_cleanup_is_portable,
        case_clone_uses_a_fresh_temp_dir,
        case_clone_registers_its_cleanup,
        case_git_output_is_decoded_as_utf8,
    )
    for case in cases:
        try:
            case(mod)
        except Exception as exc:
            failures.append(f"{case.__name__}: {exc}")
            print(f"FAIL: {case.__name__}: {exc}")
    if failures:
        print(f"\n{len(failures)} failure(s)")
        return 1
    print(f"\nOK: {len(cases)} upstream-drift hygiene case(s) passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
