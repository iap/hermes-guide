#!/usr/bin/env python3
"""Regression coverage for checks.check_context_budget() (the `context` scope).

Pins the arithmetic that decides when a session compacts and what the guide
reports about it:

  - a pin corroborated by context_length_cache is healthy; an uncorroborated
    pin is informational (provider metadata is unverifiable offline)
  - no pin and no compression overrides is healthy (Hermes defaults apply)
  - threshold outside (0, 1] (including YAML .inf/.nan) is broken
    CONTEXT_THRESHOLD_INVALID, and threshold_tokens with no resolvable window
    is unknown CONTEXT_UNRESOLVED
  - threshold_tokens only CAPS the ratio trigger (never replaces it), so a cap
    past the window is an informational no-op note, not a broken budget
  - a trigger past the practical cap, an inert target_ratio under the default
    lean tail mode, an auto-picked compression model under
    abort_on_summary_failure, and disabled compression are informational notes
  - an unparsable config is unknown CONTEXT_UNRESOLVED
  - the context cache read is bounded: an oversized or FIFO cache yields no
    entries instead of blocking or ballooning the check, and a linked cache
    file is followed like config.yaml (#579)

Hermetic: isolated temp homes plus the package shim; no Hermes binary, no
network.

Run: python3 tools/test_context_budget.py
"""

from __future__ import annotations

import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _make_env(td: Path, config: str, cache: str | None = None):
    """Isolated Hermes home + importable package copy; returns (home, checks)."""
    home = td / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(config, encoding="utf-8")
    if cache is not None:
        (home / "context_length_cache.yaml").write_text(cache, encoding="utf-8")
    root = td / "libs"
    pkg = root / "hermes_guide"
    pkg.mkdir(parents=True, exist_ok=True)
    for name in ("__init__.py", "checks.py", "constants.py"):
        shutil.copy(REPO / name, pkg / name)
    sys.path.insert(0, str(root))
    import hermes_guide.checks as checks  # noqa: E402

    checks._hermes_home_from_library = lambda: str(home)
    checks._hermes_config_path = lambda: str(home / "config.yaml")
    # The run-scoped memo cache is a ContextVar shared by every case in this
    # process; reset it so each case reads only its own home.
    checks._cache.set({})
    return home, checks


def _run(checks, scope="context"):
    return checks.run_all(scope)[scope]


PINNED = "model:\n  default: m1\n  base_url: https://api.example/v1\n  context_length: 128000\n  max_tokens: 8192\n"
CACHE_OK = "version: 1\ncontext_lengths:\n  m1@https://api.example/v1: 128000\n"


def case_healthy_corroborated_pin(td: Path) -> None:
    _, checks = _make_env(td, PINNED, CACHE_OK)
    r = _run(checks)
    assert r["status"] == "healthy", r
    assert "128,000-token window" in r["reason"], r


def case_pin_uncorroborated(td: Path) -> None:
    _, checks = _make_env(td, PINNED)
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("hand pin" in d for d in r["detail"]), r


def case_no_pin_defaults(td: Path) -> None:
    _, checks = _make_env(td, "model:\n  default: m1\n")
    r = _run(checks)
    assert r["status"] == "healthy" and "defaults apply" in r["reason"], r


def case_threshold_tokens_is_a_cap(td: Path) -> None:
    """threshold_tokens only lowers the trigger; past the window it is a no-op note."""
    _, checks = _make_env(
        td, PINNED + "compression:\n  threshold_tokens: 200000\n", CACHE_OK
    )
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("clamps the cap" in d and "200,000" in d for d in r["detail"]), r


def case_threshold_tokens_sets_numeric_trigger(td: Path) -> None:
    """A binding cap is the reported trigger number, not just a note."""
    _, checks = _make_env(
        td, PINNED + "compression:\n  threshold_tokens: 50000\n", CACHE_OK
    )
    r = _run(checks)
    assert r["status"] == "healthy", r
    assert "compaction at ~50,000" in r["reason"], r


def case_quoted_integer_settings_accepted(td: Path) -> None:
    """Quoted numbers parse the way Hermes's int() parses them."""
    cfg = (
        "model:\n  default: m1\n  base_url: https://api.example/v1\n"
        '  context_length: "128000"\n  max_tokens: "8192"\n'
    )
    _, checks = _make_env(td, cfg, CACHE_OK)
    r = _run(checks)
    assert r["status"] == "healthy" and "128,000-token window" in r["reason"], r


def case_context_length_inf_no_crash(td: Path) -> None:
    """A non-finite window is unusable, not an OverflowError."""
    cfg = "model:\n  default: m1\n  context_length: .inf\ncompression:\n  threshold_tokens: 200000\n"
    _, checks = _make_env(td, cfg)
    r = _run(checks)
    assert r["status"] == "unknown" and r["id"] == "CONTEXT_UNRESOLVED", r


def case_model_thresholds_override(td: Path) -> None:
    """A matching model_thresholds key replaces the global percentage."""
    cfg = PINNED + "compression:\n  model_thresholds:\n    m1: 0.9\n"
    _, checks = _make_env(td, cfg, CACHE_OK)
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("model_thresholds" in d and "effective 0.9" in d for d in r["detail"]), r


def case_equal_ranked_overrides_break_by_key(td: Path) -> None:
    """Equal-length keys resolve like Hermes: the greater key wins."""
    cfg = (
        "model:\n  default: claude-sonnet\n  base_url: https://api.example/v1\n  context_length: 200000\n"
        "compression:\n  model_thresholds:\n    claude: 0.25\n    sonnet: 0.8\n"
    )
    _, checks = _make_env(td, cfg)
    r = _run(checks)
    assert any("'sonnet'" in d and "effective 0.8" in d for d in (r.get("detail") or [])), r


def case_quoted_override_is_used(td: Path) -> None:
    """A quoted numeric override applies, as agent_init's float(v) accepts it."""
    cfg = PINNED + 'compression:\n  model_thresholds:\n    m1: "0.9"\n'
    _, checks = _make_env(td, cfg, CACHE_OK)
    r = _run(checks)
    assert any("effective 0.9" in d for d in (r.get("detail") or [])), r


def case_malformed_override_is_broken(td: Path) -> None:
    """A non-numeric override fails initialization upstream; report it."""
    cfg = PINNED + "compression:\n  model_thresholds:\n    m1: invalid\n"
    _, checks = _make_env(td, cfg, CACHE_OK)
    r = _run(checks)
    assert r["status"] == "broken" and r["id"] == "CONTEXT_THRESHOLD_INVALID", r
    assert "model_thresholds" in r["reason"], r


def case_global_malformed_not_hidden_by_override(td: Path) -> None:
    """A valid override never masks a malformed global threshold."""
    cfg = PINNED + "compression:\n  threshold: invalid\n  model_thresholds:\n    m1: 0.9\n"
    _, checks = _make_env(td, cfg, CACHE_OK)
    r = _run(checks)
    assert r["status"] == "broken" and r["id"] == "CONTEXT_THRESHOLD_INVALID", r
    assert "compression.threshold" in r["reason"], r


def case_broken_reason_names_global_value(td: Path) -> None:
    """An out-of-range global threshold is named, not the valid override."""
    cfg = PINNED + "compression:\n  threshold: 1.5\n  model_thresholds:\n    m1: 0.9\n"
    _, checks = _make_env(td, cfg, CACHE_OK)
    r = _run(checks)
    assert r["status"] == "broken" and r["id"] == "CONTEXT_THRESHOLD_INVALID", r
    assert "1.5" in r["reason"] and "0.9" not in r["reason"], r


def case_malformed_threshold_is_broken(td: Path) -> None:
    """A non-numeric threshold is reported, not silently defaulted."""
    _, checks = _make_env(td, PINNED + "compression:\n  threshold: invalid\n", CACHE_OK)
    r = _run(checks)
    assert r["status"] == "broken" and r["id"] == "CONTEXT_THRESHOLD_INVALID", r
    assert "invalid" in r["reason"], r


def case_pin_note_without_model_default(td: Path) -> None:
    """An uncorroborated pin is still reported with no model.default."""
    _, checks = _make_env(td, "model:\n  context_length: 128000\n")
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("hand pin" in d for d in r["detail"]), r


def case_threshold_tokens_shortens_late_trigger(td: Path) -> None:
    """A sane cap silences the late-compaction note on a huge window."""
    cfg = (
        "model:\n  default: m1\n  base_url: https://api.example/v1\n"
        "  context_length: 4194304\n  max_tokens: 8192\n"
        "compression:\n  threshold_tokens: 200000\n"
    )
    cache = "version: 1\ncontext_lengths:\n  m1@https://api.example/v1: 4194304\n"
    _, checks = _make_env(td, cfg, cache)
    r = _run(checks)
    assert r["status"] == "healthy", r
    assert "compaction at ~200,000" in r["reason"], r


def case_default_threshold_is_half(td: Path) -> None:
    """No threshold in config: Hermes' 0.50 default applies on a large window."""
    cfg = "model:\n  default: m1\n  base_url: https://api.example/v1\n  context_length: 4194304\n  max_tokens: 8192\n"
    cache = "version: 1\ncontext_lengths:\n  m1@https://api.example/v1: 4194304\n"
    _, checks = _make_env(td, cfg, cache)
    r = _run(checks)
    assert any("2,093,056" in d for d in r["detail"]), r


def case_small_window_floor(td: Path) -> None:
    """Under 512K the threshold is raised to at least 0.75."""
    _, checks = _make_env(td, PINNED, CACHE_OK)
    r = _run(checks)
    assert "~89,856" in r["reason"], r


def case_max_tokens_past_window_is_note(td: Path) -> None:
    """max_tokens >= window falls back to the whole window upstream, so note it."""
    cfg = PINNED.replace("max_tokens: 8192", "max_tokens: 200000")
    _, checks = _make_env(td, cfg, CACHE_OK)
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("falls back to the whole window" in d for d in r["detail"]), r


def case_unattributed_cache_entry(td: Path) -> None:
    """No model.base_url: a lone cached entry is surfaced, never trusted."""
    cfg = "model:\n  default: m1\ncompression:\n  threshold_tokens: 200000\n"
    cache = "version: 1\ncontext_lengths:\n  m1@https://openrouter.ai/api/v1: 128000\n"
    _, checks = _make_env(td, cfg, cache)
    r = _run(checks)
    assert r["status"] == "unknown" and r["id"] == "CONTEXT_UNRESOLVED", r
    assert any("not attributable" in d for d in r["detail"]), r


def case_cache_key_credentials_redacted(td: Path) -> None:
    """Userinfo and query credentials in a cache key never reach the report."""
    cfg = "model:\n  default: m1\ncompression:\n  threshold_tokens: 200000\n"
    cache = "version: 1\ncontext_lengths:\n  m1@https://user:s3cret@example.invalid/v1?api_key=abc: 128000\n"
    _, checks = _make_env(td, cfg, cache)
    r = _run(checks)
    text = " ".join(str(d) for d in (r.get("detail") or [])) + str(r.get("reason"))
    assert "example.invalid" in text, r
    assert "s3cret" not in text and "abc" not in text, r


def case_disabled_compression_stays_informational(td: Path) -> None:
    """A configured threshold_tokens is unused when compression is disabled."""
    cfg = "model:\n  default: m1\ncompression:\n  enabled: false\n  threshold_tokens: 200000\n"
    _, checks = _make_env(td, cfg)
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("compression.enabled is false" in d for d in r["detail"]), r


def case_threshold_out_of_range(td: Path) -> None:
    _, checks = _make_env(td, PINNED + "compression:\n  threshold: 1.5\n", CACHE_OK)
    r = _run(checks)
    assert r["status"] == "broken" and r["id"] == "CONTEXT_THRESHOLD_INVALID", r


def case_threshold_inf_nan_no_crash(td: Path) -> None:
    """YAML `.inf`/`.nan` parse as floats; the check must report, not raise."""
    for value in (".inf", ".nan"):
        _, checks = _make_env(td, PINNED + f"compression:\n  threshold: {value}\n", CACHE_OK)
        r = _run(checks)
        assert r["status"] == "broken" and r["id"] == "CONTEXT_THRESHOLD_INVALID", (value, r)


def case_cache_conflict_not_corroboration(td: Path) -> None:
    """A cache entry with a different count must not read as corroboration."""
    cache = "version: 1\ncontext_lengths:\n  m1@https://api.example/v1: 64000\n"
    _, checks = _make_env(td, PINNED, cache)
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("disagrees with the cached 64,000" in d for d in r["detail"]), r


def case_cache_resolves_window(td: Path) -> None:
    """No pin: the cached window still lets the budget be checked."""
    cfg = "model:\n  default: m1\n  base_url: https://api.example/v1\n" + "compression:\n  threshold_tokens: 200000\n"
    cache = "version: 1\ncontext_lengths:\n  m1@https://api.example/v1: 128000\n"
    _, checks = _make_env(td, cfg, cache)
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("clamps the cap" in d for d in r["detail"]), r


def case_oversized_cache_yields_no_entries(td: Path) -> None:
    """A cache past the byte cap is a miss, not a load (#579)."""
    home, checks = _make_env(td, PINNED, CACHE_OK)
    cache_path = home / "context_length_cache.yaml"
    cache_path.write_text(
        CACHE_OK + "#" + "x" * checks._CONFIG_MAX_BYTES + "\n", encoding="utf-8"
    )
    assert cache_path.stat().st_size > checks._CONFIG_MAX_BYTES
    assert checks._context_cache_entries(str(home)) == {}


def case_fifo_cache_yields_no_entries(td: Path) -> None:
    """A FIFO swapped in for the cache must not block the read (#579).

    Deadline-guarded like the existing FIFO tests (test_update_lock.py):
    if a regression restored the blocking open(), the alarm fails the case
    in seconds instead of hanging the run.
    """
    if os.name == "nt" or not hasattr(os, "mkfifo") or not hasattr(signal, "SIGALRM"):
        return
    home, checks = _make_env(td, PINNED)
    os.mkfifo(home / "context_length_cache.yaml")

    class _Deadline(BaseException):
        """Alarms must not be swallowable by a reader's `except Exception`."""

    fired = False

    def _timeout(*_):
        nonlocal fired
        fired = True
        raise _Deadline

    prior = signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(5)
    entries = None
    try:
        entries = checks._context_cache_entries(str(home))
    except _Deadline:
        pass
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prior)
    assert not fired, "context cache read blocked on a FIFO"
    assert entries == {}


def case_linked_cache_is_followed(td: Path) -> None:
    """A linked cache file is followed, like config.yaml (#579)."""
    home, checks = _make_env(td, PINNED)
    real = home / "real-cache.yaml"
    real.write_text(CACHE_OK, encoding="utf-8")
    try:
        os.symlink(real, home / "context_length_cache.yaml")
    except OSError:
        return  # unprivileged Windows: symlink creation is unavailable
    entries = checks._context_cache_entries(str(home))
    assert entries == {"m1@https://api.example/v1": 128000}, entries


def case_threshold_tokens_unresolved(td: Path) -> None:
    """threshold_tokens with no resolvable window is unknown, not healthy."""
    cfg = "model:\n  default: m1\ncompression:\n  threshold_tokens: 200000\n"
    _, checks = _make_env(td, cfg)
    r = _run(checks)
    assert r["status"] == "unknown" and r["id"] == "CONTEXT_UNRESOLVED", r


def case_late_compaction(td: Path) -> None:
    cfg = (
        "model:\n  default: m1\n  base_url: https://api.example/v1\n"
        "  context_length: 4194304\n  max_tokens: 8192\n"
    )
    cache = "version: 1\ncontext_lengths:\n  m1@https://api.example/v1: 4194304\n"
    _, checks = _make_env(td, cfg, cache)
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("does not fire until" in d for d in r["detail"]), r


def case_target_ratio_inert(td: Path) -> None:
    _, checks = _make_env(td, PINNED + "compression:\n  target_ratio: 0.15\n", CACHE_OK)
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("target_ratio is inert" in d for d in r["detail"]), r
    # With the legacy tail mode it is consulted, so no inert note.
    _, checks = _make_env(
        td, PINNED + "compression:\n  target_ratio: 0.15\n  tail_mode: legacy\n", CACHE_OK
    )
    r = _run(checks)
    assert r["status"] == "healthy", r


def case_abort_on_summary_failure_auto_model(td: Path) -> None:
    cfg = (
        PINNED
        + "compression:\n  abort_on_summary_failure: true\n"
        + "auxiliary:\n  compression:\n    provider: auto\n"
    )
    _, checks = _make_env(td, cfg, CACHE_OK)
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("abort_on_summary_failure" in d for d in r["detail"]), r


def case_compression_disabled(td: Path) -> None:
    _, checks = _make_env(td, PINNED + "compression:\n  enabled: false\n", CACHE_OK)
    r = _run(checks)
    assert r["status"] == "informational", r
    assert any("compression.enabled is false" in d for d in r["detail"]), r


def case_unparseable_config(td: Path) -> None:
    _, checks = _make_env(td, "model: [\n")
    r = _run(checks)
    assert r["status"] == "unknown" and r["id"] == "CONTEXT_UNRESOLVED", r


def case_registered_in_scope_list(td: Path) -> None:
    _, checks = _make_env(td, PINNED, CACHE_OK)
    assert "context" in checks.labels(), checks.labels()


def main() -> int:
    cases = [
        case_healthy_corroborated_pin,
        case_pin_uncorroborated,
        case_no_pin_defaults,
        case_threshold_tokens_is_a_cap,
        case_threshold_tokens_sets_numeric_trigger,
        case_quoted_integer_settings_accepted,
        case_context_length_inf_no_crash,
        case_model_thresholds_override,
        case_equal_ranked_overrides_break_by_key,
        case_quoted_override_is_used,
        case_malformed_override_is_broken,
        case_global_malformed_not_hidden_by_override,
        case_broken_reason_names_global_value,
        case_malformed_threshold_is_broken,
        case_pin_note_without_model_default,
        case_threshold_tokens_shortens_late_trigger,
        case_default_threshold_is_half,
        case_small_window_floor,
        case_max_tokens_past_window_is_note,
        case_unattributed_cache_entry,
        case_cache_key_credentials_redacted,
        case_disabled_compression_stays_informational,
        case_threshold_out_of_range,
        case_threshold_inf_nan_no_crash,
        case_cache_conflict_not_corroboration,
        case_cache_resolves_window,
        case_oversized_cache_yields_no_entries,
        case_fifo_cache_yields_no_entries,
        case_linked_cache_is_followed,
        case_threshold_tokens_unresolved,
        case_late_compaction,
        case_target_ratio_inert,
        case_abort_on_summary_failure_auto_model,
        case_compression_disabled,
        case_unparseable_config,
        case_registered_in_scope_list,
    ]
    failed = 0
    for case in cases:
        with tempfile.TemporaryDirectory() as raw:
            try:
                case(Path(raw))
                print(f"OK: {case.__name__}")
            except AssertionError as exc:
                failed += 1
                print(f"FAIL: {case.__name__}: {exc}", file=sys.stderr)
    if failed:
        print(f"{failed}/{len(cases)} case(s) failed", file=sys.stderr)
        return 1
    print(f"OK: {len(cases)} context-budget case(s) passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
