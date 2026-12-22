# Agent docs

On-demand material for agents and maintainers working **in this repository**.
The always-injected contract lives in [AGENTS.md](../../AGENTS.md). Open one row
below; do not read `deep-ops.md` or `review-ops.md` end to end unless the task
spans rows.

`deep-ops.md` is maintainer/runtime operations. `review-ops.md` is the PR
review, bot-thread, CI-triage and merge lifecycle. `layout.md` maps the tree;
`verification-template.md` is the skill verification shape.

| If you are… | Read only |
|---|---|
| Adding or renaming a tracked path, workflow, or docs file | [layout.md](layout.md) |
| Changing `hermes guide --json`, finding IDs, or envelope shape | [deep-ops.md — JSON contract](deep-ops.md#the-hermes-guide---json-document-phase-4-contract) and the finding-ID bullets under [Rules the gates enforce](deep-ops.md#rules-the-gates-enforce-detail) |
| Adding or changing a diagnostic scope | [Scope checklist](deep-ops.md#changing-a-diagnostic-scope) for the registry, CLI mirror, docs and behavior tests |
| Adding a guard or regression test | [Tool conventions](deep-ops.md#three-output-layers-never-mixed) and [test wiring](deep-ops.md#inventory) |
| Writing or trimming a skill | [Skill authoring and growth policy](../../CONTRIBUTING.md#adding-or-changing-a-skill) |
| Validating a `SKILL.md` change, including a stacked or retargeted PR | [Check the skill version against the fetched PR base](../../CONTRIBUTING.md#checking-skill-versions) |
| Adding a skill Verification / Apply-and-verify section | [verification-template.md](verification-template.md) |
| Committing or publishing a branch | [deep-ops.md — Commit signing](deep-ops.md#commit-signing) and [What belongs in git](deep-ops.md#what-belongs-in-git) |
| Syncing a branch before review | [Branch ownership](deep-ops.md#handoff-and-coordination) and the [settle rule](review-ops.md#settle-rule-a-head-is-final-enough-when) |
| Reporting validation results | [Local and CI coverage](deep-ops.md#testing-requirements) and the [PR template](../../.github/PULL_REQUEST_TEMPLATE.md#validation-results) |
| Reviewing a PR, replying to a bot, or resolving threads | [review-ops.md — Review sequence](review-ops.md#review-sequence) and [Reviewer-bot threads](review-ops.md#reviewer-bot-threads) |
| Deciding whether to request a review | Run `python tools/review_state.py <PR>` before any trigger. Apply the [trigger gate](review-ops.md#trigger-gate-idempotent-head-bound--run-before-every-trigger) and [settle rule](review-ops.md#settle-rule-a-head-is-final-enough-when) |
| Configuring CodeRabbit | [review-ops.md — CodeRabbit configuration](review-ops.md#coderabbit-configuration) |
| Delegating parallel or independent verification work | [review-ops.md — Delegation](review-ops.md#delegation-swarm-and-second-opinions) |
| Merging to master | [review-ops.md — Pre-merge cross-check](review-ops.md#pre-merge-cross-check) and [Branch protection](review-ops.md#branch-protection) |
| Checking platform-specific behavior or installer support | [Claim tiers and host limitations](deep-ops.md#three-claim-tiers) and [installer support](cross-platform.md#installer-support) |
| Writing portable code or handing off OS verification | [Platform rules](cross-platform.md#rules) and [handoff procedure](deep-ops.md#os-labels-environment-and-assist-axes) |
| Touching secrets, fixtures, or `.env` | [deep-ops.md — Security Guidelines](deep-ops.md#security-guidelines) |
| Cutting a release, release readiness, or upstream catalog re-pin | [Release procedure](../../CONTRIBUTING.md#cutting-a-release) including the off-host run, readiness, signing and re-pin |
| Structuring a non-trivial design or problem answer | [deep-ops.md — Explaining](deep-ops.md#explaining) |

Authoring voice, skill naming, and PR workflow stay in
[CONTRIBUTING.md](../../CONTRIBUTING.md). Hermes surface facts stay in
`skills/*/SKILL.md`. Never paste either into AGENTS.md.
