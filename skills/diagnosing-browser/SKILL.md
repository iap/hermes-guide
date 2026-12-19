---
name: diagnosing-browser
description: Diagnose Hermes browser automation issues — CDP connection failures, attach problems, agent-browser/build-gate history, and browser tool errors across the pre-v52 built-in tools and the v52 browser_exec surface.
version: 1.1.13
metadata:
  hermes:
    tags: [hermes, browser, cdp, playwright, troubleshooting]
    related_skills: [hermes-configuration-guide, diagnosing-plugins, diagnosing-host-pressure]
---

# Diagnosing Browser Automation

Goal: reduce any browser problem to one concrete fix — a CDP endpoint, a Chromium install, or a version ruling. Two upstream browser surfaces exist:

- **Pre-v52 installed surface (through v0.22.2, what this guide runs against)**: built-in `browser_*` tools (`browser_snapshot`, …) and `browser.backend: cdp | playwright | browser_use`.
- **Config v52+ (upstream `5894e750`)**: agent-browser and the built-in `browser_*` tools are removed; `browser_exec` (`tools/browser_use_cli.py::browser_exec`) is the only core browser; `browser.backend` is dropped (51→52 migration, `hermes_cli/config_migrations_browser.py`) and agent-browser's `AGENT_BROWSER_*` .env keys move to the `browser.*` keys below.

Detect the surface: the v52 run prints a one-time notice naming the dropped `browser.backend` key (step 51→52, `hermes_cli/config_migrations_browser.py`), and pre-v52 installs still accept that key — do not rely on key rejection; pin it with `hermes --version`.

## 1. Configuration shape

Pre-v52 (installed through v0.22.2; `$HERMES_HOME` is `~/.hermes` on POSIX and `%LOCALAPPDATA%\hermes` on native Windows — `hermes config path` prints it):

```yaml
# $HERMES_HOME/config.yaml
browser:
  backend: "cdp"              # cdp | playwright | browser_use
  cdp:
    endpoint: "http://127.0.0.1:9222"
    user_data_dir: "$HERMES_HOME/chrome-debug"
  playwright:
    browser: "chromium"       # chromium | firefox | webkit
    headless: true
```

v52+ (`hermes_cli/config_defaults.py` at `5894e750`):

```yaml
# $HERMES_HOME/config.yaml
browser:
  cdp_url: "http://127.0.0.1:9222"   # attach to an existing Chromium; "" = local launch
  engine: "auto"                     # auto | lightpanda ("chrome" reads as auto)
  executable_path: ""                # "" = pm's chromium (`hermes pm install chromium`)
  user_data_dir: ""                  # persistent profile dir; "" = fresh throwaway profile
  use_real_profile: false            # consent-gated: browse with a snapshot of the real profile
```

## 2. How to inspect

- `/browser status` — show current browser connection state
- `/browser connect` — auto-launch/connect to a local Chromium-family browser
- `/browser connect ws://host:port` — connect to a specific CDP endpoint (loopback only — unencrypted)
- `/browser disconnect` — detach and return to cloud/local mode
- `hermes browser close-profile` — (Windows only) kill the profile's browser tree so a new real-profile snapshot can copy cookies
- `hermes logs --follow` — watch for browser-related errors
- `google-chrome --version` / `brave-browser --version` — check browser version
- `<path-to-playwright-chromium> --version` — probe a Playwright-managed binary directly for OS/dyld aborts before reading launch logs (pitfall 9)

> [!WARNING]
> CDP is a privileged browser-control interface. `ws://` is unencrypted — reserve it for loopback (`127.0.0.1`). For remote CDP, use `wss://` (TLS) or an authenticated tunnel (e.g. SSH). Exposing CDP over cleartext on an untrusted network lets attackers observe or inject browser-control traffic.

## 3. Pitfalls (symptom → cause → fix)

1. **Browser not connecting** — (a) browser not started with `--remote-debugging-port=9222`; (b) port 9222 not open; (c) wrong endpoint URL. → Launch browser with `--remote-debugging-port=9222 --user-data-dir="${HERMES_HOME:-$HOME/.hermes}/chrome-debug"` (POSIX shell; native Windows: `%LOCALAPPDATA%\hermes\chrome-debug`); verify port is open (`curl http://127.0.0.1:9222/json/version`); check the endpoint in config.yaml (`browser.cdp.endpoint` pre-v52, `browser.cdp_url` v52+).
2. **Chrome 144+ CDP tools fail despite successful connect** — historically #12912 (now closed): Chrome 144+ built-in remote debugging reported success but CDP tools failed. → First re-check current behavior before downgrading — the upstream gate has since been reworked; only downgrade to <144 if a current failure reproduces, and check `hermes_cli/browser_connect.py` (loopback attach + real-profile snapshot helpers) for how the endpoint is discovered and normalized.
3. **Playwright not found (pre-v52 surface)** — (a) Playwright not installed; (b) browser binaries not downloaded. → On a PM-era install run `hermes pm install playwright` (these components are PM-managed opt-outs; a bare `pip install` targets your shell's Python, not Hermes's); on an older checkout `pip install playwright && playwright install chromium`; verify through Hermes's own interpreter, not the shell's — `python -c "import playwright"` can report the module missing even after `hermes pm install playwright` succeeded, sending you back to a repair you already did (there is no `python` shim on a PM-era install). Use `hermes doctor` or check the committed environment directly. On v52+ the `browser:` block has no Playwright keys — the local runtime path is `browser_exec` plus Chromium (`hermes pm install chromium`); pin the surface before installing anything named Playwright.
4. **agent-browser gate blocks CDP (pre-v52 surface, historically #15952, now closed)** — old builds required agent-browser even with a CDP endpoint configured, and the gate later moved to a routed requirements check in `tools/browser_tool.py`. v52 removed agent-browser and with it this gate; `tools/browser_tool.py` and `tools/browser_tool_install.py` survive only as frozen compatibility stubs (`tools/browser_tool.py::warm_agent_browser_npx_cache`) for pre-PM update runs. → Try `/browser connect` first. If the current error names agent-browser, the running build predates v52: install it (`hermes pm install agent-browser`) or update Hermes. On v52+ an agent-browser error cannot occur.
5. **Browser tools return empty or timeout** — (a) browser crashed or closed; (b) page not loaded; (c) selector not found. → Check `/browser status`; verify page loaded; inspect the DOM with `browser_exec` (v52+) or `browser_snapshot` (pre-v52).
6. **Camofox backend unsupported** — Camofox is REST-only, no CDP surface, and it left core (v52+ reads catalog-plugin values from the free-form `browser.camofox` mapping). → Switch to CDP or the local `browser_exec` runtime.
7. **Browser profile conflicts** — multiple Hermes instances using same user-data-dir. → Use separate `user_data_dir` per profile; close other browser instances.
8. **Sub-agent can't use main agent's CDP browser** — keychain access error on macOS. → Grant keychain access to the terminal app; or use a separate CDP endpoint per agent.
9. **Playwright/Chromium install or launch fails on macOS 12 (Intel)** — symptoms split by cause: (a) missing expected binary — the client names a cache path that does not exist (e.g. a `chromium_headless_shell-1259/…` path); (b) existing binary crashes — dyld abort (`Symbol not found: (_kVTCompressionPropertyKey_ReferenceBufferCount)` from VideoToolbox), surfaced only as launch logs ending "Target page, context or browser has been closed"; (c) install refusal — `playwright install chromium` → "Playwright does not support chromium on mac12" (newest Playwright dropped macOS 12). → For (a) record the exact path the client named and check whether the file exists; look in the effective Playwright cache for the client in use (`PLAYWRIGHT_BROWSERS_PATH` when set — except the value `0`, which means the installed package's `.local-browsers` directory, not a directory named `0` — else `~/Library/Caches/ms-playwright`) and run `--version` only on candidates that exist — for (b) the same probe settles it in under a second. On this host the cached **1228** builds (headless shell and full Chromium) run and **1243** dyld-crashes. If no candidate exists or passes `--version`, there is no install fix on macOS 12: attach to a working system Chrome over CDP, or use a Playwright release whose browser build this OS can run — re-verify per release, and do not `playwright install` latest expecting it to heal this. Pin a verified binary by path, keeping the two Hermes routes separate — a CDP override outranks the local pin (`tools/browser_use_cli.py::_resolve_backend_cdp`: `BU_CDP_*` env, then `BROWSER_CDP_URL`/`browser.cdp_url`, then cloud, then local; `executable_path` is ignored while `cdp_url`, a cloud provider, or `use_real_profile` is active): local launch (host placement only — placement is evaluated before the host executable is selected in `tools/browser_session.py`: terminal-sandbox placement dispatches to the sandbox Chromium and a refused placement errors, neither validates a host pin, and clearing the profile does not change placement — run this test only in an approved host-placed session, do not weaken the placement policy) = set `browser.executable_path` to the tested **full** Chromium, clear `browser.cdp_url`, ensure no `BU_CDP_*`/`BROWSER_CDP_URL` override is active, set `browser.cloud_provider: local` (the definitive-local value that stops credential autodetect of BrowserUse/Browserbase in `tools/browser_session_cloud.py`), `browser.engine: auto`, and `browser.use_real_profile: false` — else the smoke test can pass through a cloud session, the consented real-profile snapshot, or Lightpanda without ever starting the pinned binary — and verify with a minimal `browser_exec` page load *plus* confirmation that Hermes launched the executable at `browser.executable_path` (its process path); a page load alone does not validate the pin (v52+). Restart the Hermes process that owns the browser session before that smoke test — a live session is reused per cache key (`tools/browser_session.py`), so changing the pin alone does not relaunch Chromium and the test would keep driving the old binary. For the test also set `browser.user_data_dir` to "" temporarily (fresh throwaway profile): restarting one process does not release a persistent profile another process holds, and persistent profiles are keyed/shared by their dir, so the restarted process can reattach to the old Chromium instead of launching the pin — a Bot Desktop shared profile is likewise a separate shared target to exclude during the test. Restore the original profile setting only after stopping any other process holding that profile, then re-confirm the `browser.executable_path` process path with the restored profile; if another process must keep the profile, give the pinned browser a dedicated profile instead; CDP attach = start the known-good full Chromium manually with `--remote-debugging-port=9222 --user-data-dir=<dedicated profile>`, point `browser.cdp_url` (or `/browser connect`) at that loopback endpoint first clearing any `BU_CDP_URL`/`BU_CDP_WS` values in the Hermes process environment (they outrank the connect endpoint in the `_resolve_backend_cdp` precedence above), and treat `/browser status` as a diagnostic only — proof is the listener on that port belonging to the tested Chromium (its process path) plus a `browser_exec` read of a known page open only in that browser; `/browser connect` discovery does not honor `executable_path`. JS Playwright: `chromium.launch({ executablePath })`; a newer client driving the 1228 browser worked for launch/input/screenshots in practice — a fallback to re-verify per upgrade, not a supported pairing. Measurement validity: headless-shell frame rates (~10 fps under SwiftShader) are not comparable to headed ones, but neither does an empty longtask log exonerate the page — longtask entries only fire for main-thread tasks ≥50ms, above a 16.7ms frame budget, and GPU delays never appear there. For perf claims: headed full Chromium, bare run (no screenshots in the window), load average recorded beside the numbers (see `diagnosing-host-pressure`: load ≠ CPU), and per-system in-page timings (sim step / scene sync / render submit) or a browser performance trace for attribution — on this host that combination showed presentation stalls under load average >20 alongside 0.14ms sim steps, which bounds but does not rule out page-side work.

## 4. Localization workflow

1. `/browser status` — check current connection state.
2. `google-chrome --version` — verify browser version (historical gate was <144 for CDP; only constrain the build if a current failure reproduces — see pitfall 2). Where no system Chrome is on PATH (common on this macOS 12 host), substitute the cached Playwright binary's `--version` (pitfall 9).
3. `curl http://127.0.0.1:9222/json/version` — verify CDP endpoint is reachable (pre-v52 `backend: cdp`, or v52+ with `cdp_url` set; other runtimes verify their own path — see step 7).
4. Check config.yaml `browser:` block — pre-v52: backend and endpoint; v52+: `cdp_url`, `engine`, `executable_path`.
5. Match the failure: not connecting → pitfall 1; Chrome-version-gated tools → pitfall 2 (only if reproduced now); Playwright missing → pitfall 3 (pre-v52), except on macOS 12 where pitfall 9's missing-binary check comes first (its install advice repeats the unsupported install); gated although configured → pitfall 4 (only if the current error names agent-browser on a pre-v52 build).
6. Apply the fix, then verify by route: CDP attach → `/browser connect` + `/browser status` plus a DOM readback (`browser_exec` v52+, `browser_snapshot` pre-v52) proving the tool drives that browser (pitfall 9); local pin → do **not** run `/browser connect` (it sets a CDP override that outranks the pin) — minimal `browser_exec` load plus `browser.executable_path` process-path confirmation (pitfall 9).
7. Headless: `/browser*` steps need a live session. Check the `browser:` block in `config.yaml`. Pre-v52: if `browser.backend` is `cdp`, verify the configured endpoint and browser build. v52+: verify `cdp_url` (or the local launch path) and `engine`.

## 5. Cross-references

- `hermes-configuration-guide` — for $HERMES_HOME resolution and config.yaml structure
- `diagnosing-plugins` — for plugin loading and capability issues
- `diagnosing-host-pressure` — load average vs CPU, and why frame-time verdicts on this host need the load recorded beside them (pitfall 9)
- Browser tool failures are tool-level, not frontend-level. For frontend rendering around the browser, see `diagnosing-cli` or `diagnosing-tui` (install first with `hermes skills install iap/hermes-guide/skills/diagnosing-cli` or `hermes skills install iap/hermes-guide/skills/diagnosing-tui`, then `/reload-skills`); for runtime failures, see `diagnosing-runtime`.

## Verification

After applying the fix, verify by route:

```bash
# CDP attach only:
/browser status               # diagnostic only — not proof of the tool's target (pitfall 9)
hermes logs --follow          # no browser errors
# Local pin: minimal browser_exec page load + process path == browser.executable_path (pitfall 9)
```

Pass: CDP attach — status healthy *and* a DOM readback from the tested Chromium (`browser_exec` v52+, `browser_snapshot` pre-v52, after clearing any `BU_CDP_*` override); local pin — page load with the pinned executable confirmed as the launched process; either way no browser errors in logs.

Fail: re-check the pitfall matched and re-apply the fix.


## Report

This skill diagnoses browser automation issues — CDP connection failures, attach problems across the pre-v52 built-in tools and the v52 `browser_exec` surface, and browser tool errors. When you run the diagnostic workflow, present findings in the standard format below.

### Summary
Your browser automation fails — browser tools return empty or timeout, the CDP attach fails, or the gate names a missing requirement. First record the surface you are on (`hermes --version`, plus the v52 notice if present) and the `/browser status` output; connection state is evidence, not an assumption. Historically Chrome 144+ built-in remote debugging or agent-browser gating broke attach — both were reworked, and config v52 upstream removed agent-browser plus the built-in `browser_*` tools entirely.

### Findings
| Severity | What | Evidence |
|---|---|---|
| HIGH | CDP tools fail or return empty | `/browser status` output for the actual connection state; the DOM read (`browser_exec` v52+, `browser_snapshot` pre-v52) reproduces the failure; `google-chrome --version` records the browser build |
| MEDIUM | Pre-v52 agent-browser gate blocks an otherwise configured setup | Log names the missing requirement, and `/browser status` plus the version pin have pre-v52 in evidence; install only what the current error names |
| MEDIUM | Pre-v52 config keys (`backend`, `cdp:`, `playwright:`) on a v52+ install | Migration notice names the dropped keys; keys are ignored |
| MEDIUM | Playwright/Chromium install or launch fails on macOS 12 (Intel) | Install refusal ("does not support chromium on mac12"), dyld VideoToolbox abort, or the client's named cache path absent — each reproduced; the existence check plus `<binary> --version` probe separates missing/dead binaries from configuration (pitfall 9) |

### Recommended Fix
Reproduce first: confirm the failure on the current browser build and read the routed error. Only downgrade Chrome below 144 if a current failure implicates the build, and only install agent-browser (`hermes pm install agent-browser`, pre-v52 only) if the current error names it. On macOS 12, reproduce with the binary `--version` probe first (pitfall 9) — a dyld abort there means pin a known-good cached build via `executable_path`/CDP attach, not a config change. On v52+ route all browser work through `browser_exec` — never the retired built-in tool names. For CDP attach, run `/browser connect` (after clearing any `BU_CDP_URL`/`BU_CDP_WS` override in the Hermes process, which outranks the connect endpoint) and verify with `/browser status` as a diagnostic plus a DOM readback from the tested Chromium (`browser_exec` v52+, `browser_snapshot` pre-v52); for the local pin, do not run `/browser connect` (it sets a CDP override that outranks `browser.executable_path`) — verify with a minimal `browser_exec` page load and the process path of `browser.executable_path`, as in pitfall 9.

### References
- `$HERMES_HOME/config.yaml` (`hermes config path` prints it) — the `browser:` block (pre-v52 `backend` + `cdp:`/`playwright:` sub-blocks; v52+ `cdp_url`/`engine`/`user_data_dir` keys)
- `hermes_cli/browser_connect.py` — shared helpers for attaching to a loopback CDP port and snapshotting the real profile
- `tools/browser_use_cli.py::browser_exec` — the only core browser (v52+)
- `hermes_cli/config_migrations_browser.py` — the v52 (51→52) migration that drops `browser.backend` and moves `AGENT_BROWSER_*`
- `tools/browser_supervisor.py` + `tools/browser_supervisor_capture.py` + `tools/browser_supervisor_dialogs.py` + `tools/browser_supervisor_frames.py` — browser supervision logic

*Facts re-verified 2026-09-21 against upstream source at commit `cedf4a3d78675283fa93e4e6ea2d6212bf414667`: `hermes_cli/browser_connect.py`, `hermes_cli/browser_supervisor.py`; plus the official docs (hermes-agent.nousresearch.com/docs/user-guide/features/browser). Re-checked 2026-10-12 against upstream main (`53bc70c5`): supervision logic lives under `tools/browser_supervisor.py` with `capture`/`dialogs`/`frames` split files (`tools/browser_supervisor_capture.py`, `tools/browser_supervisor_dialogs.py`, `tools/browser_supervisor_frames.py`); #12912 and #15952 closed, downgrade/agent-browser directives reframed as historical. Re-checked 2026-10-24 against upstream main (`5894e750`): config step 51→52 (`hermes_cli/config_migrations_browser.py`) removes agent-browser and the built-in `browser_*` tools; `browser_exec` (`tools/browser_use_cli.py::browser_exec`) is the only core browser and its `browser:` defaults (`cdp_url`, `engine`, `executable_path`, `user_data_dir`, `use_real_profile`, `dialog_policy`) carry no Playwright keys; `/browser status|connect|disconnect` remain — CLI path `hermes_cli/cli_commands_mixin.py::_BROWSER_SUBCOMMANDS` (with `::_browser_status`) and gateway path `hermes_cli/cli_browser_gateway.py::gateway_browser` (the `browser.manage` RPC with `_normalize_cdp_url`); `tools/browser_tool.py` and `tools/browser_tool_install.py` are frozen stubs (`tools/browser_tool.py::warm_agent_browser_npx_cache`); `hermes_cli/browser_connect.py` resolves/launches a debug browser on a loopback CDP port (dual-stack IPv4/IPv6) and snapshots the real profile for `browser.use_real_profile`; `tools/browser_supervisor.py`, `tools/browser_supervisor_capture.py`, `tools/browser_supervisor_dialogs.py`, and `tools/browser_supervisor_frames.py` still exist. The installed host surface (v0.22.2, upstream `dd519c74`) predates v52 — the pre-v52 wording covers it. Re-checked 2026-12-12 on this host (macOS 12.7.6, Intel): the macOS 12 Playwright/Chromium pitfall — newest Playwright's install refusal, the dyld VideoToolbox abort on cached build 1243, the working cached 1228 headless-shell/full binaries (including under a newer JS client via explicit `executablePath`), and the headless-shell frame-rate artifact vs headed full Chromium (a host measurement, not proof that headless stalls are unrelated to page work — longtask entries only fire at ≥50ms) — host-tooling evidence from live launches, with no upstream Hermes source claims added beyond the `_resolve_backend_cdp` precedence named in pitfall 9. Re-verify before reuse.*
