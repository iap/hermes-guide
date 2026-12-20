---
name: diagnosing-sessions
description: Diagnose Hermes session issues — runaway sessions, loop signatures, context bloat, and session management problems.
version: 1.0.5
metadata:
  hermes:
    tags: [hermes, sessions, troubleshooting]
    related_skills: [hermes-configuration-guide, diagnosing-host-pressure, diagnosing-storage]
---

# Diagnosing Sessions

Goal: reduce any session problem to one concrete fix — a fresh session, a model change, or a context split.

## 1. How to inspect

- `hermes guide` — runs `check_session_health` (runaway session audit)
- `hermes sessions list` — all sessions with metadata
- `hermes sessions list --limit 50` — find session by ID
- `hermes sessions optimize-storage` — reclaim space (stop gateway first)
- `tail -100 ~/.hermes/logs/agent.log` — recent session activity

## 2. Common failures

### Runaway session (loop signature)

**Symptom:** `hermes guide` flags a session with many turns + high tool use + large context resends.

**Cause:** Free-tier model struggling with complex research; context window filling up; generate-then-verify in same turn.

**Fix:**
```bash
# Start a fresh session
hermes  # new session
# Or use a more capable model for research:
# Set model to a non-free-tier default in config.yaml
# Split work: generate in one turn, verify in another
```

### Session not found

**Symptom:** `hermes sessions list` shows no matching session ID.

**Cause:** Session expired, deleted, or wrong $HERMES_HOME.

**Fix:**
```bash
hermes sessions list          # find correct ID
hermes config path            # verify $HERMES_HOME
```

### Session database corrupted

**Symptom:** `hermes sessions list` errors; state.db unreadable.

**Cause:** Crash during write, disk full, or concurrent access.

**Fix:**
First stop the gateway and any other Hermes process holding the database, so nothing writes mid-snapshot.
```bash
home=$(dirname "$(hermes config path)")   # $HERMES_HOME; never assume ~/.hermes
snap="state.db.$(date +%Y%m%d-%H%M%S).bak"
# WAL-safe snapshot: a plain cp of state.db can miss committed writes in -wal.
# Relative names inside $home keep quotes and spaces out of SQLite's parser.
( cd "$home" && sqlite3 state.db ".backup '$snap'" ) || exit 1
# integrity_check can print corruption rows while still exiting 0: compare text.
check=$( cd "$home" && sqlite3 "$snap" "pragma integrity_check;" ) || exit 1
[ "$check" = "ok" ] || { echo "snapshot integrity: $check"; exit 1; }
# Only with a verified snapshot and Hermes stopped:
hermes sessions repair
# If repair refuses, keep the original database AND its -wal/-shm sidecars,
# and follow `hermes sessions repair --help` / offline recovery.
hermes --version
```

### Context bloat (slow responses)

**Symptom:** Responses get slower as conversation grows; high token usage.

**Cause:** Large context window accumulating; tool outputs not being compacted.

**Fix:**
- Start a new session for new topics
- Use `/compact` if available
- Reduce tool output verbosity
- Budget check: `hermes guide context` audits the window and compression
  arithmetic (`hermes-guide`). The window resolves as an explicit
  `model.context_length` pin, then provider metadata, then
  `context_length_cache.yaml`, then the family default / 256K fallback; an
  uncorroborated pin is unverifiable offline.
- Compression fires at `compression.threshold x (context_length - max_tokens)`
  (0.50 by default, raised to at least 0.75 under a 512K window; the result
  is floored at 64K, capped at 85% of the budget only when that floor binds,
  and a matching `compression.model_thresholds` key overrides the
  percentage), capped by `compression.threshold_tokens`. Cap it there for
  long sessions: a 4M-token window with the default threshold compacts only
  past ~2.09M tokens, which is slow and expensive long before it fires.
- The summary is capped at `min(5% of window, 10000)` tokens and the tail
  budget under the default lean mode is 2.5% of the window (10K-25K);
  `compression.target_ratio` is read only in the legacy tail mode.
- Pin `auxiliary.compression.provider` / `.model` if `abort_on_summary_failure`
  is on, instead of letting a free-only auto pick summarize.
- See `diagnosing-host-pressure` for OOM-related slowdowns

## 3. Verification

```bash
hermes guide               # session health check passes
hermes sessions list       # sessions load correctly
hermes  # new session works
```

Pass: session health check shows healthy; new sessions work.

Fail: session health check flags runaway — start fresh session and split work.

## Verification

After applying the fix:

```bash
hermes guide               # session health check passes
hermes sessions list       # sessions load correctly
hermes  # new session works
```

Pass: session health check shows healthy; new sessions work.

Fail: session health check flags runaway — start fresh session and split work.


## 4. Related

- `diagnosing-host-pressure` — OOM and host load
- `diagnosing-storage` — disk and database issues
- `hermes-disk-housekeeping` — cleanup procedures

*Facts re-verified 2026-10-31 against upstream source at commit `cedf4a3d78675283fa93e4e6ea2d6212bf414667`: `hermes_cli/checks.py` (check_session_health), `hermes_constants.py` (get_hermes_home). Context-budget section added 2026-12-20 from the installed source (v0.23.2+63.gd61cb27): `agent/model_metadata.py` (resolution order), `agent/context_compressor.py` (trigger formula, summary cap, lean tail), `hermes_cli/config_defaults.py` (tail-mode default). Re-verify before reuse.*