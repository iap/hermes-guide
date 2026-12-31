# AGENTS.md

Start with the matching row in the [agent task index](docs/agent/README.md).
`CLAUDE.md` imports this file. Keep detailed procedures under `docs/agent/`.

This file governs how to work in the repo. [CONTRIBUTING.md](CONTRIBUTING.md)
owns what to write. Hermes troubleshooting belongs in `skills/`.

## Identity and non-goals

hermes-guide is a **curated Hermes plugin catalog** entry (`hermes-guide`,
community tier) **plus** a skills tap. It inspects Hermes; it contains zero
Hermes source and is not a fork of `hermes-agent`.

- **Complement, don't duplicate.** Prefer built-in `hermes doctor` / helpers when
  they already answer; trim any check that starts overlapping a built-in.
- **Read-only.** No config mutation, no auto-fix, no privileged `capabilities:`
  without a concrete need (`tools/check_no_mutation.py`).
- **Never rebrand Hermes CLI output.** Parse it into check envelopes; do not
  rewrite upstream messages as ours.
- **Not core, permanently.** hermes-guide will not seek to become part of Hermes
  core, and no change to Hermes code or behavior is filed upstream for this
  plugin's benefit. The exception is its own catalog listing, which lives in the
  upstream repository at `plugin-catalog/hermes-guide.yaml` under
  `NousResearch/hermes-agent` — that entry is ours to maintain, so pin bumps and
  disclosure edits there are ordinary maintenance reviewed like any other entry.
  Genuine Hermes defects found while diagnosing still go upstream as ordinary
  bug reports — the rule is about this plugin's scope, not about withholding
  real findings.

## What ships

<!-- BEGIN GENERATED: inventory -->
- **Plugin** — `plugin.yaml` + `__init__.py` / `checks.py` / `constants.py`. Registers `/hermes-doctor` and `hermes guide` (fifteen read-only health checks: config, context, providers, mcp, skills, commands, hooks, plugins, memories, sessions, storage, dashboard, update, gateway, display).
- **Skills** — `thirty-two` `skills/<name>/SKILL.md` files: one install guide (`installing-hermes`), one configuration map (`hermes-configuration-guide`), twenty-eight `diagnosing-*` playbooks, two other skills (`hermes-post-update`, `plugin-authoring`). They install separately, through the skills tap.
<!-- END GENERATED: inventory -->

Catalog install: `hermes plugins install hermes-guide`. Skills: `hermes skills
tap add iap/hermes-guide`. `$HERMES_HOME` is `~/.hermes` on POSIX and
`%LOCALAPPDATA%\hermes` on native Windows; `hermes config path` is ground truth.

Repo layout encyclopedia: [docs/agent/layout.md](docs/agent/layout.md).

## Where a change goes

| Change | Touch |
|---|---|
| Upstream name/value drift | `constants.py` |
| New or changed health surface | `checks.py` + `_CHECKS`. For [scope changes](docs/agent/deep-ops.md#changing-a-diagnostic-scope), run `python tools/check_cli_surface.py --check-mirror` |
| How-to / troubleshooting | `skills/<name>/SKILL.md` + version bump + provenance footer. [Check against the PR base](CONTRIBUTING.md#checking-skill-versions) |
| Repo CI / guard / regression | Wire new `tools/check_*.py` and `tools/test_*.py` scripts into `reusable-ci.yml` |
| Which gates run locally | `tools/check_gates.py` + `.pre-commit-config.yaml`. CI stays the authority |
| Generated doc blocks | `tools/render_docs.py`, never by hand |
| Agent deep-ops prose | `docs/agent/`, not a longer AGENTS.md |

## Run this before you claim done

For a `SKILL.md` change, run `python tools/render_docs.py --write`,
`python tools/check_skill_version_bump.py <fetched-base-ref>` and
`python tools/check_skill_provenance.py`. Use the PR target, including the
parent branch in a stack. Recheck after retargeting.

Fetch tags for the changelog check. Run the full local checks for every change.

```bash
python tools/check_gates.py
python -m py_compile __init__.py checks.py constants.py
hermes plugins doctor . --ci
```

`python tools/check_gates.py --list` shows local coverage.
If Hermes is missing or doctor times out, record
`not run` with the cause. Follow the [testing requirements](docs/agent/deep-ops.md#testing-requirements)
for regression tests and CI. Executable scripts in `skills/*/scripts/` need
behavioral coverage in `tools/test_*.py` even when the text guards pass.

## Hard contracts (one line each)

| Contract | Guard / owner |
|---|---|
| Three output layers never mixed (Hermes CLI / plugin envelopes / harness `OK:`/`FAIL`) | [deep-ops.md](docs/agent/deep-ops.md#three-output-layers-never-mixed) |
| Checks return envelopes; plugin formats UX | `__init__.py` / `checks.py` |
| Read-only plugin; empty `capabilities:` | `check_no_mutation.py` |
| Drift-prone names live in `constants.py` | `check_upstream_drift.py` |
| Skill version bumps up; provenance footer dated only when facts re-checked | `check_skill_version_bump.py`, `check_skill_provenance.py` |
| Citations resolve against `.github/upstream-drift.baseline` | `check_citation_integrity.py` |
| Finding IDs are public API: add `FINDING_IDS` entries, never rename; `docs/findings.md` is generated | `test_finding_ids.py`, `render_docs.py` |
| `hermes guide --json` is one stdout document; no update notice; `/hermes-doctor` stays text | [deep-ops.md](docs/agent/deep-ops.md#the-hermes-guide---json-document-phase-4-contract) |
| Hooks default to in-process `check_hooks_readonly()` (executes nothing); `--deep` runs `hermes hooks doctor`, which executes approved hooks once; `--fast` wins when both are given | [deep-ops.md](docs/agent/deep-ops.md#read-only-always) |
| Review threads: enumerate `reviewThreads`, reply with evidence, then let the bot resolve (never resolve one yourself); `isOutdated` is not a fix | [review-ops.md](docs/agent/review-ops.md#reviewer-bot-threads) |
| Qodo and Greptile auto-review. Use `/agentic_review` only if Qodo has never reviewed the PR. Never trigger Greptile manually. Once both are clean on this head, only a CODEOWNER requests `@coderabbitai review` (incremental, once per head, optional on WIP heads). A skipped check gives no verdict. | [Review sequence](docs/agent/review-ops.md#review-sequence) and [trigger gate](docs/agent/review-ops.md#trigger-gate-idempotent-head-bound--run-before-every-trigger) |
| Tone / no emoji / no filler | [CONTRIBUTING.md#tone](CONTRIBUTING.md#tone), `check_doc_style.py` |

Stage named paths only. Never use `git add -A` or `git add .`.
[Inspect the staged diff for secrets](docs/agent/deep-ops.md#security-guidelines)
and [verify commit signatures](docs/agent/deep-ops.md#commit-signing).

## Traps

> [!IMPORTANT]
> **Don't guess Hermes hook event names.** The valid set is
> `hermes_cli/plugins.py::VALID_HOOKS` and it grows across releases — read the
> installed source, never a hardcoded count.

> [!WARNING]
> **Don't confuse Hermes with Claude Code or ZCode.** Hermes has no standalone
> command files (commands come from built-ins, skills-as-slash, bundles, and
> plugins), hooks span four separate systems, and plugins are `plugin.yaml` +
> `register(ctx)` — not `plugin.json`. See `diagnosing-commands` and
> `diagnosing-hooks`.

> [!WARNING]
> **Don't confuse hermes-guide with hermes-agent.** `hermes-agent`
> (NousResearch) is the assistant itself — CLI, runtime, doctor, skills
> engine; its bugs go upstream. `hermes-guide` (this repo) is a diagnostics
> plugin + skills tap that only inspects Hermes. Never edit
> `~/.hermes/hermes-agent` source to fix a guide finding, and never file guide
> bugs upstream (or Hermes bugs here) — confirm which component is defective
> first (`hermes --version`, install directory, `hermes guide` output).

> [!WARNING]
> **Don't hardcode a venv path.** Older checkouts carry `venv/` and `.venv/` side
> by side and `project_venv_dir()` resolves `venv` first; PM-era installs have no
> in-tree venv at all and `project_venv_dir()` returns `None` even when a
> dependency environment exists — ask PM (`committed_venv()` for the directory,
> `project_python()` for the interpreter, and they are not interchangeable).
> `diagnosing-path` has the resolution order and the cross-platform patterns.

> [!NOTE]
> **New tap skills count even when unstaged.** Fix missing table, dropdown and
> routing entries before committing. Staging changes style and EOL coverage.
> See [skill authoring](CONTRIBUTING.md#adding-or-changing-a-skill) for the
> inventory and renderer requirements.

> [!TIP]
> **Hermes configuration is YAML**, never JSON. And every diagnosis should end in a
> concrete action: a `hermes <subcommand>`, or a specific file + field edit,
> followed by a `/reload-*` or a restart.

> [!WARNING]
> **On hosts whose macOS < 13, do not let a full `hermes update` re-resolve the
> node tool.** Handling, pins, and upstream tracking live in
> [deep-ops.md — Host limitation register](docs/agent/deep-ops.md#host-limitation-register).

## Release flow (agent checklist)

Follow [Cutting a release](CONTRIBUTING.md#cutting-a-release) for commands and stop conditions.

1. Fetch tags and the PR base. Check skill versions and the active-release guard.
2. Bump `plugin.yaml`, sync derived versions and generate the upcoming changelog
   before committing both together. Pass local gates, CI and review before the
   authorized merge.
3. On clean, synced `master`, confirm a successful off-host `dogfood.yml` run
   on the merged SHA. Check readiness and audit upstream plugin subcategories.
4. With authorization, sign and verify the annotated tag, then push the tag.
   Confirm publication before updating the catalog pin to the tagged commit.
   Validate the catalog and recheck readiness.

## Dual-environment verification

Treat native Windows, POSIX and WSL as distinct. Apply the
[three claim tiers](docs/agent/deep-ops.md#three-claim-tiers) and verify
each platform claim on its target. Only change platform-owned code on its
verifying host. Use [portable patterns](docs/agent/cross-platform.md) for shared code.

## Platform ownership and OS labels

Every PR needs an OS label and named host evidence. For missing verification,
[hand off](docs/agent/deep-ops.md#os-labels-environment-and-assist-axes)
with `needs:os-verify` and one `assist:*` request per target. A passing host
clears only its request. Keep `needs:os-verify` until the last one passes.

## Before you finish

Use the [PR template](.github/PULL_REQUEST_TEMPLATE.md). Report commands,
counts, results and any `not run` checks with reasons. `validate-claim.yml`
checks recognized pass claims against the hermetic rerun. Review counts
and host evidence yourself.

## Pre-merge cross-check (MANDATORY)

**Never merge on green CI alone.** Run `python tools/review_state.py <PR>`
and follow the [pre-merge cross-check](docs/agent/review-ops.md#pre-merge-cross-check).
Require clean verdicts from all three reviewers on this head, no unresolved threads,
all checks passing, `mergeStateStatus: CLEAN` and explicit merge authorization.
Only use the [documented escalation procedure](docs/agent/review-ops.md#merge-stop-rule)
for missing evidence. A silent reviewer is never a clean verdict.
