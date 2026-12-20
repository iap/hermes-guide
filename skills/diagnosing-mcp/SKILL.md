---
name: diagnosing-mcp
description: Diagnose Hermes MCP servers that will not connect, expose no tools, fail OAuth, or ignore config — with the exact config.yaml fields and hermes mcp commands to fix each.
version: 1.1.23
metadata:
  hermes:
    tags: [hermes, mcp, troubleshooting]
    related_skills: [hermes-configuration-guide]
---

# Diagnosing MCP Configuration

Goal: reduce any MCP problem to one concrete fix — a `mcp_servers:` entry in `$HERMES_HOME/config.yaml` (resolve with `hermes config path`) or a `hermes mcp` subcommand. Hermes registers server tools as `mcp__<server>__<tool>` and one runtime toolset per contributing server (`mcp-<server>`).

> **Disambiguation**: if a model provider is configured but silently unavailable (not an MCP server issue), see `diagnosing-providers`.

## 1. Configuration shape

```yaml
mcp_servers:
  filesystem:                      # stdio server
    command: "npx"
    args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
  linear:                          # OAuth 2.1 HTTP server
    url: "https://mcp.linear.app/mcp"
    auth: oauth
```

Key fields: stdio → `command`, `args`, `env` (only these plus a safe baseline reach the subprocess); http → `url`, `headers`; mTLS → `client_cert` (PEM path or `[cert, key(, password)]`), `client_key`; timing → `timeout` (tool call; `_DEFAULT_TOOL_TIMEOUT = 300` in `tools/mcp/models.py`), `connect_timeout` (`_DEFAULT_CONNECT_TIMEOUT = 60` in `tools/mcp/models.py`, consumed via discovery — read the constant rather than trusting a remembered number), `keepalive_interval`; recycling → `idle_timeout_seconds`, `max_lifetime_seconds` (`tools/mcp/connection.py`); `enabled` (default true — `hermes_cli/mcp_config.py`); `supports_parallel_tool_calls`; `sampling` (per-server block; `expose_client_tools: false` by default — set true to advertise the extended `sampling.tools` capability, `tools/mcp/elicitation.py`). **Verify any default against the installed source:** the defaults live in constants, and a doc that quotes a stale number sends you chasing a non-bug. (`elicitation` is referenced in discovery code; treat its default as version-dependent unless you have checked it.) `${VAR}` in command/args/url/headers is expanded at connect time from the environment including `$HERMES_HOME/.env`.

Per-server tool filtering: `tools.include` (whitelist) / `tools.exclude` (blacklist, fnmatch globs allowed) — **`include` wins when both are set** (`tools/mcp/handlers.py::_make_tool_filter`, verified); an empty `tools.include: []` registers **nothing**; `tools.prompts: false` / `tools.resources: false` disable utility wrappers. If everything callable and all utilities are filtered out, Hermes creates no toolset for that server — by design.

## 2. How to inspect

- `hermes mcp` — interactive picker showing each server's status (available / enabled / installed (disabled)); without a TTY it prints the same text dump instead of the picker (`run_mcp_picker()` gates on `sys.stdin.isatty()` and calls `hermes mcp list`), so no-TTY contexts still get status output. The picker includes enabled plugin-provided servers, but `hermes mcp list` reads only `mcp_servers` (`hermes_cli/mcp_config.py::cmd_mcp_list`): if it says no servers are configured yet you expect a plugin server, inspect that plugin (`hermes plugins list`).
- `hermes mcp list` (alias `ls`) — the explicit non-interactive listing (`--json` for machine-readable output).
- `hermes mcp configure <name>` — re-probe the server and re-pick its tools.
- `hermes mcp login <name>` — run the OAuth flow and wait for it to complete.
- In chat: `/reload mcp` reloads from config on builds with the `/reload` subcommands (upstream main after 2026-11-29); on older builds (e.g. v0.22.x) use `/reload-mcp`. `/context` shows the MCP token share.
- Edit config from a **fresh terminal** while a session is running — the in-session config auto-reload window is short (previously documented as 30s; the window is version-dependent, and a reload that lands mid-OAuth kills the browser flow). Prefer a fresh terminal regardless.

## 3. Pitfalls (symptom → cause → fix)

1. **Server not listed at all** — YAML syntax error in `config.yaml` drops servers (or the whole file), `enabled: false` skips the server entirely, or the entry was **simply never added**. → **Permanent:** validate YAML, check the entry exists under `mcp_servers:`, set `enabled: true` or remove the field. **Temporary:** `/reload mcp` (older builds: `/reload-mcp`) picks up a corrected config without restarting the session.
2. **`command not found` / spawn ENOENT** — `command` is not on PATH. On Windows point at the `.cmd`/`.exe` or use an absolute path; check the PATH the server will actually be spawned with — run `hermes mcp test <name>` to surface the spawn error, and read `hermes logs errors` for details. Note that Hermes's own JS runs on the PM-managed Node, not a system Node, so `node --version` in your shell does not describe the interpreter Hermes uses — it only tells you what a server you launch with a bare `node` would get. When PM reports node missing (or the managed Node cannot execute on the host), point `command` at a working Node directly: resolve the store first (`hermes config path` for the active home; `${HERMES_RUNTIME_DIR}` overrides `$HERMES_HOME/tools` when set), then paste the resolved absolute path (e.g. `.../tools/node-<ver>-<target>/bin/npx` on POSIX, `...\node-<ver>-<target>\npx.cmd` on native Windows — not the `$HERMES_HOME` variable itself) — verify it runs (`<path> --version`) before trusting it. Note `npx` itself shebangs `env node`, so this only helps where `node` also resolves in the spawned environment: if `hermes mcp test` then fails naming `node`, apply the same absolute-path treatment to the interpreter.
3. **Tools missing** — a `tools.include`/`exclude` filter removed them (include wins), or the server session lacks the capability (resource/prompt wrappers only register when the server supports them), or the server failed to connect so nothing registered. → Run `hermes mcp configure <name>`; check status in `hermes mcp`.
4. **OAuth never completes** — (a) config edited inside a running session: the version-dependent auto-reload window can interrupt the browser flow → run `hermes mcp login <name>` from a fresh terminal; (b) headless/remote host → use paste-back of the redirect URL, SSH port-forward, or `oauth.redirect_uri` (`tools/mcp/auth/flows.py`, verified); (c) WAF 403s loopback redirects → check the redirect-host knob **in your version** — verify with `grep -rn redirect_host tools/mcp/ tools/mcp_oauth*.py` in the installed source before relying on it).
5. **OAuth login "works" but tool calls time out** — the provider rejects dynamic client registration (Google Drive, Atlassian): `tools/list` succeeds unauthenticated, so login looks fine but no token lands. → Create an OAuth client in the provider console and set `oauth.client_id` / `oauth.client_secret`, then `hermes mcp login <name>`.
6. **Tool call times out** — slow server startup. → Raise `timeout` / `connect_timeout` on that entry.
7. **Catalog MCP entry stale after Hermes update** — catalog MCPs never auto-update. → On a build that has retired the catalog, edit the existing `mcp_servers.<name>` entry in place and confirm with `hermes mcp list`; if you add the replacement under a new name instead, disable or remove the old entry once the new one works, or both tool sets load. Do not re-add an existing name to refresh it: `hermes mcp add` prompts to overwrite before its later prompts, and it has no flags for headers or timeouts, so `hermes_cli/mcp_config.py::_save_mcp_server` replaces the entry and silently drops them; if you must replace it, stop running sessions first (an in-session auto-reload can register the tools the dropped filters had excluded before you restore them), back the entry up, and restore the dropped fields before starting a session again: headers, timeouts, the `oauth` block (client credentials), and the `tools` block (`include` is re-prompted, `exclude` is not, so answering the tool prompt with its default re-registers tools you had excluded). Builds that still ship the catalog can re-run `hermes mcp install <name>` (`hermes mcp catalog` lists what is available) instead. If `args` pins a package version, adding the entry under another name does not update it: edit the version in `mcp_servers.<name>.args`, test the server, then reload. A server running from a local checkout also needs its own update and rebuild per vendor instructions before reloading. Current builds no longer ship `hermes mcp catalog`/`install` at upstream `4616e51` (`hermes_cli/subcommands/mcp.py`), so edit the entry directly; older builds may still offer them.
8. **Claude-Code-style config pasted in** — `mcpServers` JSON or nested `mcp.servers` is not read. → Use top-level `mcp_servers:` in YAML (or import the agent's config with `hermes migrate`):

   ```bash
   hermes migrate claude-code
   ```

   On older builds this was `hermes import-agent claude-code` after `hermes plugins install agent-importers`; the importer is now the built-in `migrate` subcommand (`hermes migrate --help` lists `claude-code`, `codex`, `cursor`, `openclaw`, and others).
9. **Server works without a key but you want identified/limited use** — some servers (e.g. context7) run free anonymously and also accept an API key. → Set the key in the active `.env` (resolve it first: `hermes config path` prints the config file, `.env` sits beside it — never assume `~/.hermes`) as `CONTEXT7_API_KEY`. For catalog-installed entries, which use HTTP transport (`optional-mcps/context7/manifest.yaml` declares `transport.type: http`), add it as a Bearer header via `mcp_servers.context7.headers` — `env:` only reaches spawned subprocesses and never authenticates HTTP requests. For stdio servers, reference it as `${CONTEXT7_API_KEY}` in the entry's `env:`. `hermes mcp test <name>` reports OAuth and HTTP-header auth modes (stdio `env:` keys show as `Auth: none` even when set — verify those from the entry instead).

## 4. Localization workflow

1. `hermes config path` → open the file, confirm the entry exists under `mcp_servers:` and YAML parses.
2. `hermes mcp` → read the entry's status: absent → pitfall 1; disabled → enable it; present-but-failing → step 3.
3. Match the failure: ENOENT → 2; timeout → 6; OAuth → 4/5.
4. Check filters (pitfall 3) before blaming the connection.
5. Apply the fix, then `/reload mcp` (older builds: `/reload-mcp`) or restart, and confirm the `mcp__<server>__*` tools appear (`/context`).
6. Re-run the detector: `hermes guide mcp` headless or `/hermes-doctor mcp` in-session; `+` means healthy, `~` means informational, and `x`/`?` means unresolved.

## Verification

The server is healthy when `hermes mcp test <name>` succeeds and its tools appear in the active session.

```bash
# Confirm server connectivity (dedicated probe)
hermes mcp test <name>
```

Pass: probe reports connected/available; no connection error.
Fail: server still fails — re-check the pitfall matched in step 3 and re-apply the fix.

```bash
# Confirm tools visible in the active session
# (run inside a hermes session)
/context
```

Pass: `mcp-<server>` toolset appears with at least one tool. If the entry's `tools.include`/`exclude` filters intentionally remove everything callable (e.g. `tools.include: []`), no toolset is created — by design (section 1) — and its absence is not a failure.
Fail: tools the configuration intends to expose are absent — `/reload mcp` (older builds: `/reload-mcp`) and check `hermes logs errors` for a new spawn or OAuth error.

## Report

This skill diagnoses MCP servers that will not connect, expose no tools, fail OAuth, or ignore config. When you run the diagnostic workflow, present findings in the standard format below.

### Summary
Your MCP server is not listed because the `command` field is not on PATH. The server entry exists in config.yaml but the spawn fails with ENOENT, so the server is silently dropped.

### Findings
| Severity | What | Evidence |
|---|---|---|
| HIGH | MCP server `command` not found on PATH | `hermes mcp` shows server as `failed`; error: `spawn npx ENOENT` |
| MEDIUM | Server uses bare `npx` instead of absolute path | Config has `command: "npx"` but `npx` is not on the PATH the server is spawned with |

### Recommended Fix
Edit `$HERMES_HOME/config.yaml` and change the server's `command` to an absolute path (e.g., `/usr/local/bin/npx` on POSIX or `C:\path\to\npx.cmd` on Windows), then run `/reload mcp` (older builds: `/reload-mcp`) and verify with `hermes mcp`.

### References
- `$HERMES_HOME/config.yaml` — `mcp_servers:` entry
- `hermes_cli/mcp_config.py` — MCP config loading
- `tools/mcp/models.py` — `_DEFAULT_TOOL_TIMEOUT` and `_DEFAULT_CONNECT_TIMEOUT`

---

*Facts re-verified 2026-09-14 (corrective pass) against upstream source at commit `46a0daee58abbc1b07f84f505a5ba90f1958295c`: `mcp__<server>__<tool>` naming and the per-server `mcp-<server>` toolset alias (`tools/mcp_tool_schema.py`, `tools/mcp_tool_registration.py`); the server field set and defaults (`tools/mcp_tool_common.py`, `tools/mcp_tool_discovery.py`, `hermes_cli/mcp_config.py`); `include`-wins filtering with fnmatch and the empty-list semantics (`tools/mcp_tool_registration.py`); recycling fields (`tools/mcp_tool.py`); `redirect_uri` (`tools/mcp_oauth.py`); the `install`/`configure`/`login` subcommands. Four previously asserted specifics could **not** be confirmed at current main and are now marked version-dependent instead of quoted as fact: the 30s reload window, `oauth.redirect_host`, the `elicitation` default, and the exact `connect_timeout` value. Re-checked 2026-10-12 against upstream main (`53bc70c5`): `_DEFAULT_CONNECT_TIMEOUT = 60` lived in `tools/mcp_tool.py` at that revision (consumed via discovery; line re-checked 2026-10-19 at upstream `86fa9e6`, moved from `:233`; the file has since moved into `tools/mcp/`). Re-checked 2026-10-14 against the live install: absolute store-`npx` path resolves MCP spawn when PM node is unverifiable (stdio `env:` keys report `Auth: none`; `npx` still needs `node` on the spawned PATH). Verified 2026-10-15 against the installed source at `9bda154d` (v0.21.7): per-server `sampling:` block with `expose_client_tools` default false (`tools/mcp_tool_sampling.py`). Re-verified 2026-10-20 against the installed source at `dd519c74` (v0.22.2+1915): the `hermes mcp` picker gates on `sys.stdin.isatty()` and degrades to the catalog text dump instead of failing (`hermes_cli/mcp_picker.py::run_mcp_picker`, then named `run_picker`), with `hermes mcp list` as the explicit text form (`hermes_cli/mcp_config.py::cmd_mcp_list`; `hermes mcp catalog` has since been retired). Re-verified 2026-12-06 against upstream main `900453ecae9c`: the MCP client moved into `tools/mcp/`; `tools/mcp/schema.py` defines `MCP_TOOL_NAME_PREFIX`, `tools/mcp/models.py` the `_DEFAULT_TOOL_TIMEOUT = 300` and `_DEFAULT_CONNECT_TIMEOUT = 60`, `tools/mcp/handlers.py::_make_tool_filter` the include-wins predicate, recycling fields live in `tools/mcp/connection.py`, and `expose_client_tools` in `tools/mcp/elicitation.py`; `hermes_cli/mcp_picker.py::run_mcp_picker` gates on `sys.stdin.isatty()` and falls back to `hermes_cli/mcp_config.py::cmd_mcp_list`; `hermes mcp catalog`/`hermes mcp install` are retired on upstream main (re-checked 2026-12-15 at `4616e51`: the MCP subcommands no longer include them, `hermes_cli/subcommands/mcp.py`) though the shipped CLI may still offer them; `/reload-mcp` is a retired alias answered with a rename notice (`hermes_cli/commands.py::RETIRED_COMMANDS`), so use `/reload mcp`; OAuth flows live in `tools/mcp/auth/flows.py` (`tools/mcp_oauth.py` is a generated shim), and `hermes mcp add` saves a fresh entry, re-prompting `tools.include` but not `tools.exclude` and dropping the `oauth` block. Re-checked 2026-12-19 against the live CLI (v0.23.2): `hermes import-agent` is gone; agent import is the built-in `hermes migrate <agent>` (e.g. `claude-code`). Re-verify before reuse.*