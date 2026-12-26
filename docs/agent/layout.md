# Layout

Repo structure for agents and maintainers. The always-on [AGENTS.md](../../AGENTS.md)
points here; `tools/test_skill_counts.py` requires this table to cover every
tracked top-level path and every `.github/` file.

## Layout

| Path | Purpose |
|---|---|
| `plugin.yaml` | Plugin manifest — name, version, config schema. Declares no `capabilities:` on purpose |
| `__init__.py` | Plugin entrypoint; registers `/hermes-doctor` and `hermes guide` |
| `checks.py` | The read-only health checks and the `_CHECKS` registry every doc derives its scope list from |
| `checks_redaction.py` | Credential redaction for hook and doctor output; `checks.py` re-exports every name as a facade |
| `constants.py` | Single source of truth for names/values that drift across Hermes versions |
| `pyproject.toml` | Project metadata and the mypy configuration |
| `skills/<name>/SKILL.md` | The skills tap surface (one directory per skill) |
| `plugin-skills/<name>/SKILL.md` | Skills the plugin registers itself via `ctx.register_skill` — currently the `start` router. Outside `skills/` on purpose: the tap inventory, generated counts, and install loop stay exact |
| `tools/check_*.py` | Guard linters — every one is a machine gate with an exit code |
| `tools/check_gates.py` | Runs the local hermetic checks. Use `--list` to see which checks it includes |
| `tools/review_state.py` | Reports reviews on the current PR commit and open threads. Use `--ledger-row` for the review ledger and `--verify-ruleset` to check branch protection |
| `tools/sync_version.py` | Writes `plugin.yaml`'s version into `__init__.py`, `pyproject.toml`, and `SECURITY.md`; dry-run by default, fails closed on an unrecognized layout |
| `tools/check_doc_style.py` | Tone guard: emoji outside Python string literals, filler phrases in Markdown prose |
| `tools/check_eol_contract.py` | Line-ending guard: the `.gitattributes` rules the tracked tree depends on, plus `git ls-files --eol` proving the index is LF and `assets/` is binary |
| `tools/check_install_scan.py` | Install-scan parity: runs upstream's real `skills_guard.py` at the revision in `.github/install-scan.pin` over every skill, asserting `should_allow_install()` is true at community trust. CI tier — needs a checkout, and executes the pinned upstream scanner |
| `tools/check_issue_templates.py` | Reporter-surface guard: issue-template schema, and docs that promise a route the chooser does not offer |
| `tools/check_skill_dogfood.py` | Read-only live-install smoke test, plus `--release` all-scope JSON dogfood gate and report; entry point for the off-host `dogfood` workflow |
| `tools/test_*.py` | Regression suites for the plugin and for `tools/` itself |
| `tools/render_docs.py` | Renders the generated blocks in README.md, AGENTS.md, and docs/findings.md |
| `tools/pr_metadata_labels.py` | PR label/priority parser shared by the labelling workflows |
| `tests/check_scanner_hygiene.py` | Scanner-hygiene guard — lives under `tests/` (not `tools/`) because the upstream install scanner rates its literal attack-string fixtures dangerous outside a tests directory |
| `tests/test_hook_redaction.py` | Deep-hook credential regression — synthetic credential fixtures stay under `tests/` for install-scanner hygiene |
| `docs/agent/` | On-demand agent/maintainer deep ops (this tree); not injected every turn |
| `docs/findings.md` | Generated catalog of stable finding ids with scope, impact, and fix (source: `checks.FINDING_IDS`) |
| `assets/` | Binary documentation assets referenced from README.md (concept banner); never edited by hand |
| `docs/embedding.md` | Host-app integration guide — guarantee chain, bridge patterns, eval scenario |
| `.github/workflows/reusable-ci.yml` | Ubuntu and Windows matrix with platform-specific steps. Full runs also check Python syntax and hermetic gates on Intel macOS |
| `.github/workflows/ci.yml` | Passes `base-ref` and `run-full-gate` to reusable CI and publishes the combined result as the required `gate` commit status |
| `.github/workflows/upstream-drift.yml` | Weekly watch; opens an issue when Hermes changes a watched file or drift-prone fact |
| `.github/workflows/validate-claim.yml` | Compares recognized PR pass claims with the hermetic rerun's exit status |
| `.github/workflows/label-prs.yml`, `label-pr-metadata.yml`, `labels-bootstrap.yml` | Auto-labelling (paths, then PR body); bootstrap creates the `assist:*` palette |
| `.github/workflows/release.yml` | Release on an annotated tag: the tag must match `plugin.yaml`, be GitHub-verified, name a commit on master, have a changelog section, then publish |
| `.github/workflows/dogfood.yml` | Manual off-host release dogfood: installs Hermes at a pinned tag, installs the candidate plugin, runs every guide scope, and writes the report to the job summary |
| `.github/upstream-drift.baseline` | The pinned upstream revision that file/symbol citations resolve against |
| `.github/labeler.yml` | Path-based area labels (skills, plugin, testing, ci, drift, tooling, documentation); body-based labels live in `label-pr-metadata.yml` |
| `.github/install-scan.pin` | The pinned upstream revision used only by `check_install_scan.py`; independent of the citation baseline because scanner entry points move |
| `.github/CODEOWNERS` | Code-owner assignment for all paths (the owner is the default reviewer; CODEOWNERS requests reviews, it does not guarantee them, and it is not a merge gate unless a ruleset or branch protection rule requires code-owner review) |
| `.github/ISSUE_TEMPLATE/` | Bug report, assist request, config, and per-skill drift templates |
| `.github/PULL_REQUEST_TEMPLATE.md` | PR environment, validation evidence and review checklist |
| `.github/dependabot.yml` | Weekly version-update PRs for the SHA-pinned actions |
| `.pre-commit-config.yaml` | Local hook running the hermetic gate tier at commit time |
| `.coderabbit.yaml` | Versioned CodeRabbit policy: manual second pass, focused instructions, UI policy carried explicitly; see [review-ops.md](review-ops.md#coderabbit-configuration) |
| `.pr_agent.toml` | Reviewer-bot config: Qodo automatic primary, repo-tuned instructions |
| `AGENTS.md` | Always-on agent contract (slim); deep ops live under `docs/agent/` |
| `CLAUDE.md` | `@AGENTS.md` import — the Claude Code entry point |
| `CONTRIBUTING.md` | The authoring standard: naming, content rules, voice |
| `README.md` | User-facing overview, catalog install, skill table |
| `SECURITY.md` | Security policy |
| `CHANGELOG.md` | Release history generated from conventional commits |
| `LICENSE` | MIT |
| `.gitignore` | The durable control for what never enters the index |
| `.gitattributes` | LF-in-the-index contract for text plus `binary` marking for `assets/`; overrides a Windows clone's `core.autocrlf=true` |

Keep the layout stable: plugin Python at the repo root, skills under
`skills/<name>/`, plugin-registered skills under `plugin-skills/<name>/`
(deliberately outside `skills/`, whose contents drive the generated counts and
the tap install loop), harness scripts under `tools/` — except scripts with
literal attack-string or credential fixtures, which live under `tests/` because
the upstream install scanner rates those fixtures dangerous anywhere else.
Do not add ad-hoc scripts at the root or under `skills/` that CI or
agents are expected to run. New maintainer deep-ops prose goes under
`docs/agent/`, not a new top-level file, unless a human asks for one.
