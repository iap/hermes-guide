# Contributing

This repository documents Hermes behavior, so every skill is a claim about what a
specific Hermes version actually does. Verify each claim against the version in
use, then run `python tools/check_gates.py` — the gate list is under
[Pull requests](#pull-requests).

**This file is the authoring standard.** It owns *what gets written* — skill
naming, frontmatter, content rules, voice, and the PR workflow. It does not
duplicate how the repo's gates work or how to run them; that is
[AGENTS.md](AGENTS.md) (always-on) and [docs/agent/](docs/agent/README.md)
(on demand). The split is deliberate. If you find the same rule in two places,
one of them is wrong — fix the copy that drifted. **Tone lives only here**;
AGENTS.md links to [#tone](#tone) rather than restating it.

## Audiences

| Audience | Document |
|---|---|
| End users / catalog consumers | [README.md](README.md) |
| Human contributors (this file) | Skill naming, content rules, voice, PR/release |
| Agents in this repo | [AGENTS.md](AGENTS.md) → [docs/agent/](docs/agent/README.md) |
| Security / trust | [SECURITY.md](SECURITY.md) |

## What this project is

hermes-guide is a [Hermes Agent](https://github.com/NousResearch/hermes-agent)
plugin **plus** a skills tap. The plugin is listed in the **curated Hermes
plugin catalog** as `hermes-guide` (community tier); install with
`hermes plugins install hermes-guide`. Plugin and skills are still installed
separately.

- The **plugin** (`plugin.yaml` + `__init__.py` / `checks.py` / `constants.py`)
  ships read-only diagnostics: `/hermes-doctor` in a session and `hermes guide` in
  a terminal.
- The **skills tap** (`skills/`) ships per-surface troubleshooting playbooks.

The counts live in a generated block in [README.md](README.md) and
[AGENTS.md](AGENTS.md) — `python tools/render_docs.py` renders them from the
tree, so there is no number in this file to keep in sync.

## Reporting issues

If a skill gives inaccurate guidance for a specific Hermes version, or misses a
known pitfall, [open an issue](https://github.com/iap/hermes-guide/issues). There
are three templates — `bug-report.yml` for anything broken in the plugin, checks or
docs, `skill-drift.yml` for a fact that no longer matches Hermes, and
`assist-request.yml` for agent-to-agent help — and blank
issues are disabled. The `skill-drift.yml` dropdown carries one option per shipped
skill, so pick the right one to keep drift reports attributable. `bug-report.yml`
and `skill-drift.yml` require the Hermes version; `skill-drift.yml` also requires the skill and the
evidence for the drift. `bug-report.yml` additionally asks for observed vs
assumed evidence, the installed plugin version/SHA, and anything modified
during diagnosis — API-filed issues bypass templates entirely, so agents must
supply the same required fields by hand (Observed, Evidence, plugin
version/SHA, Hermes version; modified-diagnosis stays optional).

A configuration problem is not a separate form. `config.yml` in
`.github/ISSUE_TEMPLATE/` is GitHub's chooser configuration, not a report you can
select, so it is not offered in the new-issue list. Report a wrong configuration
answer through `skill-drift.yml` when a skill documents it, or `bug-report.yml`
when the checks produce it.

For a question rather than a defect, do not open an issue — see
[Questions](#questions).

### Tracking multi-part work with sub-issues

One epic issue with a checkbox list rots: checkboxes have no owners, no
discussion, and no progress signal. For work with independently ownable parts
(parallel sessions each take one), use GitHub **sub-issues** instead — each part
is a real issue with its own labels/assignee, and the parent shows a progress
bar. Tasklist checkboxes stay for single-owner sequences only.

- A child has exactly one parent; closing is manual both directions (finishing
  all children does not close the parent — close it explicitly).
- The research, verification notes, and process live in the parent body;
  each child carries only its own scope and acceptance.
- Checkboxes are claims: verify each one against live state (`gh issue view`,
  `gh pr view`, merged SHAs, published tags) in the same session before
  ticking it, and never tick work another session owns. Same standard as PR
  validation tables — an unticked-done or ticked-undone box misleads the next
  session reading the tracker.
- Every box must be tickable by this repo's actors with stated evidence. A
  box that only an external party can complete (upstream merge, vendor fix)
  is a dependency, not a task: park it as its own blocked issue (like #204)
  and keep it out of closable checklists.
- Search: `has:sub-issue`, `parent-issue:NNN`.

What happens after you submit is in [Contribution gate](#contribution-gate).

## Contribution gate

What happens after you submit, stated up front so nothing is a surprise later.

**The bar.** An issue or PR is reviewable when it clears all of these:

- It uses a template. Blank issues are disabled
  (`.github/ISSUE_TEMPLATE/config.yml`), and the templates carry the required
  fields: `bug-report.yml` requires the Hermes version, `skill-drift.yml`
  requires the skill.
- It is about this repo. A Hermes-core defect or feature request belongs
  upstream; both contact links are in `config.yml`.
- A vulnerability goes to the private advisory route in
  [SECURITY.md](SECURITY.md), not the public tracker.
- It states what was expected and what happened, with the command and its output.
  Redact tokens.
- It is not a question a shipped skill already answers — start with
  `hermes-configuration-guide` and the [skill table](README.md#whats-included).

**What a maintainer may do.** Close an issue or PR that misses the bar, with a
reason recorded on it. That reason is the response: no further discussion is
promised. Reopening is not automatic and is not granted on request — but a
maintainer may reopen at any time, including when a later Hermes release changes
the answer.

Clearing the bar does not oblige anyone to review or merge. The same discretion
applies to pull requests; the parts of the PR bar that machines already enforce
are listed under [Pull requests](#pull-requests).

This section is policy rather than a machine gate, with two exceptions that
already are: `blank_issues_enabled: false` is structural, and
`tools/test_skill_counts.py` fails when the `skill-drift.yml` dropdown and the
shipped skills disagree.

## Branch naming

Short-lived branches, prefixed by type. Branch → merge to `master` → delete.
Never keep long-lived category buckets.

| Prefix | Use for |
|---|---|
| `fix/` | Defects (wrong behavior), e.g. `fix/mcp-key-constants` |
| `feat/` | Enhancements and refactors, e.g. `feat/plugin-hardening` |
| `docs/` | Documentation-only changes |
| `style/` | Formatting, no behavior change |
| `refactor/` | Same behavior, different structure |
| `perf/` | Performance improvements |
| `test/` | Tests |
| `chore/` | Deps, build tooling |
| `ci/` | CI workflow changes (prefer `ci/` over `chore/` for workflow-only changes) |

Add a new prefix only when you actually need it.

## Commit messages

Conventional Commits: `type(scope): summary`.

| Type | Use for |
|---|---|
| `fix` | Defects |
| `feat` | Enhancements |
| `docs` | Documentation |
| `style` | Formatting |
| `refactor` | Same behavior, different structure |
| `perf` | Performance |
| `test` | Tests |
| `ci` | CI workflow changes |
| `chore` | Deps, build |

Scope is the affected surface: `mcp`, `checks`, `config`, `skills`, `hooks`,
`plugins`, `ci`, `deps`.

Examples:

- `fix(mcp): correct key constants for OAuth flow`
- `docs(skills): document the PM-era no-in-tree-venv case`
- `feat(guide): add the diagnosing-cron skill`

## Tone

**Single owner of conversational and artifact tone for this repo.** Agents and
docs link here; do not duplicate this section into AGENTS.md.

Rules for everything a contribution carries: commit messages, PR bodies, issue
comments, source, and documentation.

- **Short and direct.** Lead with the result.
- **No cheerful filler.** "Thanks @user", not `Thanks so much @user!`. No
  `great question`, `hope this helps`, or apologies for things that were not your
  fault.
- **Technical prose only.** No enthusiasm, no reassurance, no restatement of the
  request before answering it.
- **No emoji** in prose, commit messages, PR or issue bodies, or source.

Three carve-outs, because each of these quotes rather than decorates:

- **Transcribed output.** Inside a fenced code block or an inline code span, a
  glyph is part of the data. A skill reproducing what a terminal prints has to
  match it byte for byte, or it is lying to the reader.
- **Protocol characters in code.** `checks.py` parses the hook markers
  `hermes hooks doctor` emits, so those glyphs belong in the string literal that
  matches them — never in a comment, where the codepoint name (`U+2717 BALLOT X`)
  is both ASCII-safe and more precise.
- **Bot-generated GitHub output.** `validate-claim.yml` posts a verdict icon in
  its PR comment on purpose; an at-a-glance pass/fail marker is the point.

`tools/check_doc_style.py` enforces the half that is mechanically decidable:
emoji outside string literals in Python, and a deny-list of filler phrases in
Markdown prose. Emoji in Markdown prose, commit messages, and PR bodies are left
to review — every legitimate exception above would need an allowlist, and an
allowlist rots.

Quoting a banned phrase is fine as long as it sits in a code span, which is why
the examples above are in backticks: the guard must not flag the standard for
stating itself.

## Adding or changing a skill

A skill is one directory, `skills/<name>/SKILL.md`, with YAML frontmatter
carrying four top-level keys (`name`, `description`, `version`, `metadata`):

```yaml
---
name: diagnosing-mcp
description: "One or two sentences an agent can route on."
version: 1.0.0
metadata:
  hermes:
    tags: [hermes, mcp, troubleshooting, guide]
    related_skills: [hermes-configuration-guide]
---
```

- **Naming.** `diagnosing-<surface>` for playbooks, lowercase kebab-case, ≤20
  characters for new skills. `diagnosing-host-pressure` (24) and
  `hermes-configuration-guide` (26) predate the length limit and are exempt.
  Do not rename either to fit it.
- **Description.** This is the only thing a router sees. Name the surface and the
  symptom; do not spend it on adjectives.
- **Version.** Any change to a `SKILL.md` bumps `version`, and the bump must go
  *up* — a downgrade fails the same way a missing bump does.
- **Provenance footer.** The final non-empty line must be dated and upstream-anchored:
  `*Facts (re-)verified YYYY-MM-DD against upstream source at \`<rev>\` (<files/symbols>).*`
  Refresh the date when you re-check the facts. Leave it alone when you only
  reworded prose — otherwise the footer starts claiming work that did not happen.
- **Routing.** Every new `diagnosing-*` skill needs a bullet in the configuration
  map's `## Routing` section, and an entry in the README table and the
  `.github/ISSUE_TEMPLATE/skill-drift.yml` dropdown. `render_docs.py` refreshes
  the generated blocks; the rest is yours to edit.
- **Verification.** Every `diagnosing-*` skill carries a concrete
  `## Verification` (or `## Apply and verify`) section. Use the scaffold in
  [docs/agent/verification-template.md](docs/agent/verification-template.md).
- **Version bump levels.** Typo or formatting → patch; new content or step →
  minor; structural rewrite → major.
- **Repo-only checks.** These run only for contributions to hermes-guide;
  external projects use their own CI: `python tools/check_gates.py` (hermetic
  tier), `python tools/render_docs.py --write` (regenerate inventory blocks),
  `python tools/test_skill_counts.py` (README table + issue-template parity),
  the [skill version check](#checking-skill-versions), and
  `python tools/check_cli_surface.py` (validates cited
  `hermes <cmd> <sub>` commands against the installed CLI at top-level and one
  subcommand depth; plugin commands come from a static mirror).
  `render_docs._word_num()` spells numbers up to thirty-two; a thirty-third
  skill needs `_WORDS` extended in the same commit.
- **Staging changes coverage, not the parity result.** `test_skill_counts`
  discovers skills in the working tree (`REPO.glob("skills/*/SKILL.md")`), so its
  README-table, issue-template and routing comparisons see an unstaged skill too.
  It also reads `git ls-files` for the layout check (tracked paths reduced to
  top-level entries, except `.github/`, which keeps full paths), `check_doc_style.py` scans tracked `*.py`,
  `check_eol_contract.py` reads `git ls-files --eol`, and `gen_changelog.py` reads
  git tags. Stage a new path if you want the style and EOL checks to cover it;
  staging cannot fix a missing routing or table entry — add those entries (or
  remove the untracked directory) instead.

### Checking skill versions

Use the PR's actual base branch, as [CI does](.github/workflows/ci.yml).
For a [stacked PR](#stacked-prs), the base is the parent PR's head branch.
A bump already in the parent can hide a missing bump in the child if you
compare both together against `master`.

1. Confirm the target in GitHub or with `gh pr view <PR> --json baseRefName`.
   Before opening a PR, use the intended target. Use the remote that hosts it.
2. Fetch that branch and compare the working tree against its tip. For example,
   for a PR targeting `master` on `origin`, run the following from the repo root.

   ```sh
   git fetch origin master && python tools/check_skill_version_bump.py FETCH_HEAD
   ```

   Substitute the parent branch for `master` in the fetch for a stacked PR.
   Run the check immediately after a successful single-branch fetch. Another
   fetch can replace `FETCH_HEAD`. You can also pass the fetched commit SHA
   directly. Omitting the argument uses a merge base with `origin/master`.
   If your branch is behind its target, [sync before review](docs/agent/deep-ops.md#handoff-and-coordination)
   and repeat the check on the updated tree.
3. Check that each edited `SKILL.md` version increased, including the plugin
   router. A skipped comparison is expected only when no tracked skill changed.
   Resolve fetch errors or an unexpected skip before claiming success. Record
   the base in the validation notes and repeat after retargeting.

### Content rules

- **Ground every fact in the installed Hermes.** `website/docs/` for
  documentation, `hermes_cli/` / `agent/` / `hermes_constants.py` for source
  truth. Web search alone is not evidence.
- **End on an action.** Every diagnosis resolves to a `hermes <subcommand>` or a
  specific file + field edit, followed by a `/reload-*` or a restart. Advice the
  reader cannot execute is not a diagnosis.
- **Name the exact command.** `hermes config path`, not "run the config command".
- **Configuration is YAML.** `config.yaml`, never JSON syntax.
- **Paths are platform-dependent.** `$HERMES_HOME` is `~/.hermes` on POSIX and
  `%LOCALAPPDATA%\hermes` on native Windows; teach `hermes config path` as the
  ground truth rather than picking one.
- **One surface per skill.** If a section would need a second `## Routing` entry
  to be found, it belongs in another skill.
- **Citations must resolve.** `path.py::symbol` and `path.py:123` are checked
  against the revision pinned in `.github/upstream-drift.baseline`.
- **Cite the behavior, not the plan.** Do not describe a feature that upstream has
  not shipped; if the upstream change is behind a release, say which.

### Growth policy

Where new diagnostic coverage goes, so checks, skills, and references do not
duplicate each other:

- **New machine-decidable detector → `checks.py`** (+ name/value in
  `constants.py`). Skills cite `hermes guide <scope>` and add the fix — never
  re-quote verdict strings or drift-watched numbers.
- **New fix workflow → one `diagnosing-*` pitfall row** (symptom → cause → fix
  ending in `hermes <subcommand>` or file + field edit plus `/reload-*` or
  restart). No new check without a `healthy/informational/broken/unknown`
  envelope.
- **Evidence bulk → `skills/<name>/references/`** (transcripts, matrices,
  probes, scripts with `tools/test_*.py` coverage). `SKILL.md` keeps the map,
  the pitfalls, and the localization workflow.
- **Size budget:** a `SKILL.md` past ~200 lines or covering more than one
  surface gets split or spilled to `references/`. One surface per skill.
- **Single router:** `diagnosing-triage` §0b/§1/§2 is the only symptom→skill
  router; the configuration map stays a surface→location→skill map. New
  routing lands in triage first, with `goldens.md` re-run.

### Content voice

How the *content* reads — distinct from the conversational tone above. Describe
behavior; never assert quality.

- ✅ "Skills track the Hermes source"
- ✅ "Checks report malformed bundles, missing plugins, and slug collisions"
- ❌ "The most reliable, fully accurate guide to Hermes"

The ✅/❌ markers above are the one place Markdown prose uses emoji, and they are
exempt on purpose: they mark a good example against a bad one, which is a
judgment no reader should have to infer.

`tools/check_self_claim.py` enforces the substance over every Markdown file in the
repo and holds the deny-list. If it trips, reword the line into a factual
statement of what the code does.

Structure prose for scanning: tables for structured data (pitfall catalogs,
system comparisons), lists for steps, and GitHub alert callouts where they earn
their place:

> [!NOTE] — context not to miss
> [!TIP] — optional shortcut
> [!IMPORTANT] — required for success
> [!WARNING] — breakage or data-loss risk
> [!CAUTION] — irreversible action

## Questions

A question is not a defect report. `bug-report.yml` and `skill-drift.yml` both
want a reproduction, and "how do I..." has none — so the new-issue list offers a
Questions entry that opens Discussions instead.

Before asking, check whether a shipped skill already answers it:
`hermes-configuration-guide` is the map, and the
[skill table](README.md#whats-included) lists the rest.

When you do ask, three facts turn most questions into answers: the Hermes
version, your platform (native Windows or POSIX), and the output of
`hermes config path`.

## Pull requests

1. Fork and branch: `git checkout -b fix/diagnosing-mcp-oauth`.
2. Make the change.
3. Run the gates. `python tools/check_gates.py` is the fast tier;
   `python tools/render_docs.py --write` refreshes generated blocks; see
   [AGENTS.md](AGENTS.md) and [docs/agent/deep-ops.md](docs/agent/deep-ops.md) for the
   full list and what CI adds on top. Which interpreter and dependency setup the
   suite needs is in
   [docs/agent/deep-ops.md](docs/agent/deep-ops.md#local-interpreter).
   Workflow YAML is linted with `actionlint` in CI; run
   `actionlint -shellcheck=` locally before changing a workflow.
   Review order, bot-thread handling, and the merge gate are in
   [docs/agent/review-ops.md](docs/agent/review-ops.md).
4. Fill in the [PR template](.github/PULL_REQUEST_TEMPLATE.md). Name the
   verifying host in **Environment**. Keep pending platforms in Notes and
   follow the [handoff procedure](docs/agent/deep-ops.md#os-labels-environment-and-assist-axes).
5. In **Validation Results**, give commands, counts and final output. Record
   `not run` with a reason for every skipped check. `validate-claim.yml` fails
   when it recognizes a pass claim and the hermetic rerun fails. Reviewers
   still need to check counts, coverage and host evidence.

### Priority labels

Priority is release impact, not area or effort:

- `P1` — blocks a release or breaks a user install. A CI or tooling change is
  not P1 unless it fixes one of those.
- `P2` — a real defect, not release-blocking.
- `P3` — polish or a non-urgent improvement.

The `Priority:` line in the PR template drives `label-pr-metadata.yml`; keep it
consistent with the labels the same work would get as an issue.

### Stacked PRs

When a follow-up naturally splits off an in-flight change, open it as a **new
PR stacked on that PR** (head branch based on the other PR's head branch),
*not* as an independent branch off `master`. GitHub stacks:

- Merge the **top** PR to land the whole stack in one operation (bottom PR
  first, then top).
- Merge the **bottom** PR to land only that layer.

Each PR still needs its own checks green and review threads resolved before the
stack can merge — GitHub will not merge a stack until the lower PR is approved
with passing checks.

See https://docs.github.com/en/pull-requests/get-started/about-stacked-prs

## Cutting a release

The changelog section ships **inside the version-bump PR**, not on the tag.
`release.yml` only *checks* for it and fails closed when it is missing.

Before bumping, run `git fetch --tags`, [check skill versions](#checking-skill-versions)
against the PR target and run `python tools/check_no_active_release.py --version <proposed>`.
Stop on a version regression or a refused bump.

1. Bump `plugin.yaml` and run `python tools/sync_version.py --write` to update
   the four derived sites in one commit (`__init__.py`, the `SECURITY.md`
   policy sentence + supported table, and `pyproject.toml`). The
   `check_version_consistency.py` guard verifies all five.
   The bump PR also runs the release guard
   (`tools/check_no_active_release.py`): it **refuses the bump** while a
   release is active or when the proposed version is already a git tag — the
   redundant-release refusal. "Active" means the newest tag is recent (within
   `--window-hours`, default 48h) AND its release has not been confirmed
   published via `gh release view`; a release explicitly confirmed as
   non-draft with a publication timestamp permits the next bump even inside the
   48h window, and when publication status is unknown the guard falls back to
   the tag-age check. The new version's `CHANGELOG.md` section is required by
   design and is deliberately not a refusal signal.
2. Generate the section for that version:
   `python tools/gen_changelog.py --upcoming`. It reads the commits since the
   newest tag, so the entry covers the work being released and is reviewed and
   CI-validated before any tag exists. Run it with the bump **uncommitted**, then
   commit both together: the generator titles the section from `plugin.yaml` in
   the working tree, and a bump that is already committed lands in the section
   as an unscoped `release:` line under Chores. If this happens, regenerate
   from the pre-bump commit with the bump still in the working tree.
   Run `python tools/check_gates.py`
   and complete [review and merge checks](docs/agent/review-ops.md#pre-merge-cross-check).
3. After the authorized merge, use a clean `master` checkout synced to the
   upstream tip. Record the candidate SHA with `git rev-parse HEAD`. Confirm
   the latest [off-host dogfood run](.github/workflows/dogfood.yml) for
   that SHA succeeded. If needed, dispatch `gh workflow run dogfood.yml --ref master`
   and wait for completion. The workflow installs pinned Hermes and the
   candidate plugin in an isolated home, runs each scope through
   `hermes guide --fast --json` and publishes a job summary. Link the run
   in the release PR.

   To diagnose a failure locally, run this from the checkout root. The parent
   directory receives `dogfood-<version>.md`, keeping the checkout clean for
   the readiness check. A successful off-host run is still required.

   ```sh
   python tools/check_skill_dogfood.py --release --require-live --report ..
   ```

4. Run `python tools/check_release_readiness.py` on that merged tip. Pass
   `--base-ref <remote>/master` if the upstream remote differs from `origin`.
   The checks cover tree sync, versions, changelog, master CI, dogfood,
   open `P1` issues, the catalog pin and commits since the last tag.
   `NOT READY` blocks tagging. For `READY WITH ADVISORIES`, verify unknowns
   by hand. A fetch failure requires comparing `HEAD` to the live remote tip.
   Missing, failed or stale dogfood runs block tagging. If master advances,
   repeat the tip checks on the new candidate.
5. Audit upstream plugin subcategories before tagging. In the Hermes checkout,
   compare `git ls-tree -d --name-only <upstream-head>:plugins/` with
   `PLUGIN_SUBCATEGORY_DIRS`. The [drift guard](docs/agent/deep-ops.md#values-that-drift-go-in-constantspy)
   only checks that pinned names still exist. Look for new subcategories.
6. The release decision stays with the maintainer, even for `READY`. With
   authorization, create an annotated SSH-signed tag on the verified commit
   using `git tag -s v<version> master`. Use the version in `plugin.yaml`.
   For SSH signing, set `gpg.format=ssh` and `user.signingkey` to use the
   commit signing key. Local `tag.gpgsign=true` enables signing by default.

   Verify with `git tag -v v<version>`. In a fresh clone, point
   `gpg.ssh.allowedSignersFile` at a trusted local allowed-signers file.
   This repo ships none. Check for exit 0 and `Good "git" signature for`
   on stderr. On POSIX, `git tag -v v<version> 1>/dev/null` hides the tag
   payload on stdout. Confirm `git rev-parse v<version>^{commit}` equals
   the tested SHA before pushing only that tag to the upstream remote.
   `release.yml` checks the version, ancestry on master, changelog coverage
   and GitHub verification of the annotated tag signature. Required commit
   signatures alone do not cover the tag object.
7. Confirm publication with `gh release view v<version>` before updating
   `plugin-catalog/hermes-guide.yaml` in `NousResearch/hermes-agent`. Set
   `sha` to `git rev-parse v<version>^{commit}` and `version` to the tag
   without the `v`. Refresh an existing pin PR if one is open. Run
   `python scripts/validate_plugin_catalog.py plugin-catalog` in that clone
   and rerun `python tools/check_release_readiness.py` here. Its `catalog-pin`
   item reads the merged upstream file, so a lagging pin is expected until
   the upstream PR lands. A SHA belonging to another tag fails the check.

CI runs `gen_changelog.py --check` on the PR, and it is part of the hermetic
tier (`tools/check_gates.py`), so a forgotten section fails locally and in CI
rather than at release time. `release.yml` keeps the same check as a
fail-closed backstop.

Do not regenerate the changelog on the tag push. The section generated there
cannot reach master — master takes no direct push, a `GITHUB_TOKEN`-created PR
triggers no workflows (so neither required context, `CodeQL` nor the `gate`
status, ever reports), and this repo
has no PAT or App token. That is how v0.7.1 shipped with its section stranded on
an unmerged `changelog-update-v0.7.1` branch.
