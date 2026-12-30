---
name: diagnosing-gateway
description: Diagnose Hermes gateway and messaging platform issues — bot not responding, platform allowlist confusion, token validation, gateway connectivity, and multi-platform setup.
version: 1.1.16
metadata:
  hermes:
    tags: [hermes, gateway, messaging, troubleshooting]
    related_skills: [hermes-configuration-guide, diagnosing-auth, diagnosing-bot-mode]
---

# Diagnosing Gateway & Messaging

Goal: reduce any messaging problem to one concrete fix — a gateway restart, a token refresh, or an allowlist entry. The gateway connects Hermes to 20+ messaging platforms.

## 1. Configuration shape

Platform config lives under `gateway.platforms.<name>` in `config.yaml`, but **each platform has its own schema** — there is no universal `token`/`allowlist`/`enabled` shape. Telegram uses polling/webhook with `token`; Discord uses `bot_token` and intents; Matrix uses `homeserver` + `access_token`; WhatsApp uses QR pairing. Always run `hermes gateway setup` for the target platform to see the actual fields.

> Every `$HERMES_HOME/...` path below means the resolved home (`hermes config path`; see config-guide Step 0) — the variable is an override and may be unset, in which case a bare `$HERMES_HOME/logs/...` expands to `/logs/...`.

> [!WARNING]
> Do not copy-paste a `gateway.platforms.<name>` block from one platform to another. Applying a Telegram-shaped block to Discord (or vice versa) silently ignores credentials and the platform will not connect.

## 2. How to inspect

- `hermes gateway status` — gateway process status, platform connections
- `hermes gateway status --deep --full` — detailed diagnostics (macOS: use full PATH)
- `hermes gateway start` / `hermes gateway restart` — manage gateway lifecycle
- `hermes gateway setup` — interactive platform setup wizard (shows actual fields per platform)
- `hermes logs --follow` — watch gateway logs in real-time
- `$HERMES_HOME/logs/gateway.log` — gateway log file (resolve the home first: `hermes config path`)

## 2b. Connectors (named app accounts)

Separately from platforms, Hermes manages named third-party accounts via Nous Portal (`hermes connectors list` — every connector and its state; `accounts [--all]`, `connect`, `rename`, `disconnect`). A bot failing only on services backed by a connector (rather than all platforms) points here, not at gateway connectivity: check `hermes connectors list` for state, `accounts` (with `--all` for retired ones) for the account, `connect --reconnect` (with `--alias` naming which account) to repair a stopped one, `rename`/`disconnect` to tidy up. There is no account-ID targeting — repair is by app + alias.

## 3. Pitfalls (symptom → cause → fix)

1. **Bot not responding to messages** — (a) gateway not running; (b) bot not authorized; (c) user not in allowlist; (d) token expired. → Run `hermes gateway status`; start gateway (`hermes gateway start`); check allowlist in config.yaml; verify token with `hermes gateway setup`.
2. **Messages not delivering** — (a) invalid bot token; (b) platform API down; (c) network issue. → Verify token with `hermes gateway setup`; check platform status page; test network connectivity.
3. **Allowlist confusion — who can talk to the bot?** — (a) user not on platform-specific allowlist; (b) wrong access mode (pairing vs allowlist); (c) first DM already claimed by another user. → Run `hermes gateway setup` to see the actual access-mode options; check `gateway.platforms.<name>` in config.yaml for the platform-specific allowlist field.
4. **Gateway crashes on start** — (a) invalid config.yaml; (b) port already in use; (c) missing dependencies. → Check `$HERMES_HOME/logs/gateway.log`; verify config.yaml syntax; check for port conflicts (`lsof -i :<port>`).
5. **Platform shows as disconnected** — (a) token expired or revoked; (b) platform API changed; (c) network/firewall blocking. → Re-authenticate via `hermes gateway setup`; check platform API status; verify network/firewall rules.
6. **Bot responds twice** — (a) duplicate gateway processes; (b) platform retry on timeout. → Check `launchctl list | grep -i hermes` (macOS); kill duplicate processes; check platform retry settings.
7. **Voice messages not transcribing on Telegram** — ffmpeg unavailable. → See `diagnosing-voice` for the ffmpeg restore (`hermes pm install ffmpeg` on a PM-era install, system package manager on an older checkout); restart the gateway afterward.
8. **Gateway not persisting across reboots** — (a) no launchd/systemd service; (b) gateway not set to auto-start. → Create launchd plist (macOS) or systemd service (Linux) — on Windows use `hermes gateway install` (schtasks ONLOGON); enable auto-start.

## 3b. Keepalive / websocket timeouts (the 1011 signature)

Symptom: the TUI shows `ConnectionClosedError: sent 1011 (internal error) keepalive ping timeout` while a delegate/subagent is running (e.g. during `subagent.list` polling), and `hermes logs` shows the matching server lines:

```
WARNING tui_gateway.ws: ws send failed peer=127.0.0.1:61582 error_type=WebSocketDisconnect
WARNING tui_gateway.ws: ws response send failed peer=127.0.0.1:61582 id=1056 method=subagent.list
ERROR tui_gateway.ws: ws receive failed peer=127.0.0.1:61582
INFO tui_gateway.ws: ws closed peer=127.0.0.1:61582 reason=receive_failed messages=1056 ...
WARNING tools.delegate_tool: Subagent 3 timed out after 990.0s
```

Diagnosis: `dashboard.ws_ping_interval/timeout` configure the gateway LISTENER, not the TUI client: a loopback listener sends no protocol pings, a non-loopback one uses the configured cadence (default 20/20; an explicit `null`/`0` disables) and tolerates two missed pongs when two cycles fit under the ~100s proxy idle cap (defaults: fails near 60s). The `sent 1011 ... keepalive ping timeout` above is the CLIENT's own websockets transport closing, so the dashboard values are not the client's cadence. The stall model still applies: a long blocking call (API latency or a tool) starves pongs on whichever side pings, the client closes first, and the gateway then fails to send the `subagent.list` answer. Check the ~120s before the disconnect for a blocking call:

```bash
hermes logs -n 500 | grep -E "latency=(2[0-9]|[3-9][0-9]|[0-9]{3,})|tool .* completed \(([2-9][0-9]|[0-9]{3,})s"
hermes guide gateway
```

`hermes guide gateway` (`check_gateway_health`) reports the last disconnect reason, message count, and whether a >20s blocking call aligns within 120s. Alignment is correlation, not proof of which thread was executing or that the event loop stalled — gateway turns run in an executor thread, so a slow provider call or large input alone does not establish a loop stall; require independent stall evidence before attributing the disconnect to it. Fix: shrink the delegate context and retry (smaller contexts shorten child work and API cost), avoid free-tier auxiliary chains (429 rate limits add seconds), and `hermes gateway restart` only after the blocking call clears. Do not raise delegate timeouts to compensate — a hung child keeps the dead connection held. See `diagnosing-runtime` § Step 7 for delegate budgets.

## 3c. `Gateway connection timed out; no local fallback`

A thin client (`hermes` TUI or chat) prints this after roughly 90 seconds. There is no local model fallback by design: the client must attach to the host gateway. Upstream raises this as `GatewayClientError` in `GatewayConnection.start` (`hermes_cli/gateway_connection.py::start`), while the owner-start runway may stretch to `MAX_ADAPTIVE_TIMEOUT` (`hermes_cli/gateway_runtime_progress.py:25`, 300s) — the client deadline expires first when owner discovery stalls.

| Symptom | Likely cause | Action |
|---|---|---|
| Timeout on every launch; gateway log says it already serves the profile | `gateway.pid` and `gateway_state.json` name an older PID than `gateway.lock`; upstream `_owner_pid` (`hermes_cli/gateway_runtime.py::_owner_pid`) rejects a recycled PID by its start time | `hermes guide gateway` reports `GATEWAY_OWNER_STALE` only when state names the older PID too; fix with `hermes gateway restart` for that profile, then re-run the check. A mismatch where state already names the lock PID is tolerated — investigate separately. |
| `Another gateway instance is already running` and `did not publish a host record` in `$HERMES_HOME/logs/errors.log` | Duplicate supervisors (launchd plus a manual process supervisor) racing for the host lock | Stop the extra supervisor; resolve the affected profile with `hermes config path`, then run `hermes -p <profile> gateway restart` (omit `-p` for the default profile). Confirm one PID with `hermes gateway status` for that profile. |
| Timeout while control-socket identify or session-ticket queries repeat | Stale `gateway.sock` with no owning process; `hermes_cli/gateway_client.py::private_control_query` cannot mint a ticket | `hermes gateway restart` to republish the socket, then verify with `hermes gateway status --deep --full` |
| Every launch also warns `install out of sync` or `source update could not be finished automatically (6 attempts)` | PM node/npm/pnpm/venv drift; on macOS < 13 keep the node pin and do not let a full update re-resolve it | `hermes pm doctor` first, then the pin-safe repair in `diagnosing-update`; this drift alone does not cause the 90s timeout |

The owner records are JSON under the resolved `$HERMES_HOME`: `gateway.pid`, `gateway.lock` and `gateway_state.json`. Compare `pid` and `start_time`: it is a same-host process-start fingerprint, not a portable timestamp. On Linux it is `/proc/<pid>/stat` field 22 (clock ticks since boot); on macOS and Windows it is `psutil` epoch seconds quantized to centiseconds (`gateway/status.py::_get_process_start_time` at `30bff5e`). The two sources are never mixed on one host, so comparing their values needs no unit conversion. `hermes guide gateway` reports `GATEWAY_OWNER_STALE` only when `gateway.pid` has both a smaller `start_time` and a different PID than `gateway.lock`, **and** `gateway_state.json` also names that older PID. If state already names the lock PID, upstream tolerates the legacy record; treat the timeout as a different failure (duplicate supervisor or stale control socket). Do not delete any owner file while a gateway is running — `hermes gateway restart` republishes them. Verify with `hermes guide gateway` and `hermes gateway status`; one PID and no `GATEWAY_OWNER_STALE` is the pass condition.

## 4. Localization workflow

1. `hermes gateway status` — verify gateway is running and platforms connected.
2. `hermes gateway status --deep --full` — detailed diagnostics.
3. Check `tail -50 "$HERMES_HOME/logs/gateway.log"` — recent errors.
4. Check config.yaml `gateway.platforms.<name>` — verify token, allowlist, enabled.
5. Match the failure: not responding → pitfall 1; not delivering → pitfall 2; allowlist → pitfall 3.
6. Apply the fix, `hermes gateway restart`, and verify with `hermes gateway status`.

## 5. Cross-references

- `hermes-configuration-guide` — for $HERMES_HOME resolution and config.yaml structure
- `diagnosing-auth` — for token validation and OAuth flows
- `diagnosing-bot-mode` — for bot-specific gateway issues
- `diagnosing-voice` — for voice message transcription issues
- `diagnosing-host-pressure` — when several platforms fail at once or adapters are discarded after a load timeout; rule out host pressure before editing tokens or allowlists

## Verification

The gateway is healthy when `hermes gateway status` shows the process running and all configured platforms connected with no auth errors in the log.

```bash
# Confirm gateway process and platform connections
hermes gateway status
```

Pass: output shows the process running and each configured platform connected (no auth errors).

Fail: platform still disconnected — re-run `hermes gateway setup` for that platform, then `hermes gateway restart`.

```bash
# Confirm no new errors since the fix (POSIX shell; use Git Bash/WSL on Windows)
cfg=$(hermes config path)
before=$(wc -l < "$(dirname "$cfg")/logs/gateway.log")
hermes gateway restart
tail -n +"$((before + 1))" "$(dirname "$cfg")/logs/gateway.log" | grep -E 'ERROR|token' || true
```

Pass: no `ERROR` or `token` lines after the restart timestamp.
Fail: token errors persist — the credential was not saved; re-run `hermes gateway setup` and confirm the token field.

## Report

This skill diagnoses gateway and messaging platform issues — bot not responding, platform allowlist confusion, token validation, gateway connectivity, and multi-platform setup. When you run the diagnostic workflow, present findings in the standard format below.

### Summary
Your Telegram bot is not responding to messages because the gateway is not running. The bot token is valid, but the gateway process that polls Telegram for updates is stopped.

### Findings
| Severity | What | Evidence |
|---|---|---|
| HIGH | Gateway process is not running | `hermes gateway status` shows `gateway: not running`; no platform connections listed |
| MEDIUM | Bot token may be expired | `hermes gateway status --deep` shows `telegram: token validation failed` |

### Recommended Fix
Run `hermes gateway start` to start the gateway, then verify with `hermes gateway status`. If the token is expired, run `hermes gateway setup` to re-authenticate, then `hermes gateway restart`.

### References
- `$HERMES_HOME/logs/gateway.log` — gateway log file
- `hermes_cli/gateway.py` — gateway CLI commands
- `hermes_cli/platforms/` — platform-specific adapters

*Facts re-verified 2026-11-06 against the installed Hermes (v0.22.5, `tui_gateway/ws.py` per-connection task reads, `gateway_client` websocket defaults; `hermes logs` keepalive signature) and this repo's `check_gateway_health` in `checks.py`; earlier verification 2026-09-28 against upstream source at commit `cedf4a3d78675283fa93e4e6ea2d6212bf414667` (`hermes_cli/gateway.py`, `hermes_cli/platforms/`). Connectors section verified 2026-10-15 against the installed CLI (`hermes connectors`: list/accounts/connect/rename/disconnect). Re-verify before reuse.*

*Facts re-verified 2026-12-03 against upstream revision `30bff5e45c389bdc3b6cd42515ab5bb8f2f083d6`: in `hermes_cli/gateway_connection.py` the 90s wait raises `GatewayClientError`; `hermes_cli/gateway_runtime_progress.py` sets `MAX_ADAPTIVE_TIMEOUT` to 300.0; the `_owner_pid` function in `hermes_cli/gateway_runtime.py` falls through from a stale `gateway.pid` to `gateway.lock` and rejects a recycled PID by start time; the `private_control_query` function in `hermes_cli/gateway_client.py` handles the control-socket ticket query. The duplicate-owner log line was observed on the local host at v0.23.2+63.gd61cb27.dirty and is not verified at the pinned revision. Re-verified 2026-12-06 at `900453ec`: the timeout is raised by `GatewayConnection.start` (`hermes_cli/gateway_connection.py::start`; previously cited by a line number). Re-verified 2026-12-10 at `92967c2`: `dashboard.ws_ping_interval/timeout` configure the listener (`hermes_cli/web_server_keepalive.py`): loopback sends no protocol pings, an explicit null/0 disables them, and a peer fails only after two missed pongs when two cycles fit under the ~100s proxy cap; the 1011 close is the client's own transport. Re-verified 2026-12-30 against upstream HEAD `dde1e2c6`: `GatewayConnection.start(timeout=90)` raises the documented no-local-fallback timeout; the class method citation is used to avoid a revision-specific line number.*
