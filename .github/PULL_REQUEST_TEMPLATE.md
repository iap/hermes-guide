<!--
validate-claim.yml reruns the hermetic gates on the PR head. It fails when
a recognized pass claim contradicts a failed rerun. Reviewers still need
the actual counts, commands and host evidence for each check.
-->

## What / Why

<!-- What changed, and what problem it solves. Link the issue it closes. -->

## Environment
<!-- Name only the host(s) that ran checks on the OS / shell line. Put
other targets and missing checks in Notes. label-pr-metadata.yml can add
labels for every OS named on that line, even one marked "not run".
Every PR needs an OS label. Check that the workflow applied it.
Priority is optional. Name any relevant OS or WSL version with the claim. -->
- OS / shell: [e.g. macOS + zsh (POSIX) / Linux + bash / Windows native + PowerShell / WSL]
- Priority: [P1 / P2 / P3 — optional; P1 blocks a release for a user, P2 is a
real defect, P3 is polish]
- Python: [e.g. 3.11.9 / 3.12.x / 3.13.x]
- Hermes version: [`hermes --version` output]
- Install route: [install.sh / Desktop app / Nix / PyPI / git checkout]
- Profile: [default / named profile]
- Platform-specific claims in this PR were checked on: [this machine / other env — name it]

## Validation Results
<!-- REQUIRED FORMAT. One row per check you ran. The "Result" column must carry
a COUNT (e.g. 5/5, 16/16), not a bare "OK". If a check is platform-gated,
skipped, or could not run on your host, say so explicitly in the Notes column
and leave Result as "not run" — that is honest and accepted. A wrong count is
not accepted.

Paste the actual final line of each command's output into Notes so a reviewer
can compare it against the re-run.

Before merge, update this table to its final state: no box may still say
"pending" on a merged PR. Same rule as issue checkboxes (CONTRIBUTING) —
a merged PR claiming pending work misleads the next reader. -->

| Check | Command | Result | Notes |
|---|---|---|---|
| Hermetic gates | `python tools/check_gates.py` | [x/y] | [aggregates the hermetic gates from `check_gates.py --list` — paste the `OK: x/y` line] |
| Generated doc blocks | `python tools/render_docs.py` | [x/y] | [add/removed a skill? run `--write` first] |
| Version bump | `python tools/check_skill_version_bump.py <fetched-base-ref>` | [x/y or not run] | [name the PR base, including a stacked parent, and paste the result] |
| Syntax | `python -m py_compile __init__.py checks.py constants.py` | [x/y] | [paste the line] |
| Regression tests | [Run each applicable suite](https://github.com/iap/hermes-guide/blob/master/docs/agent/deep-ops.md#running-regression-tests) | [x/y or not run] | [list commands and per-file results below, including any skips] |
| Citation integrity | `python tools/check_citation_integrity.py --src <checkout>` | [x/y or not run] | [needs a Hermes checkout] |
| Provenance | `python tools/check_skill_provenance.py` | [x/y or not run] | [paste the line] |
| Counts | `python tools/test_skill_counts.py` | [x/y or not run] | [paste the line] |

- [ ] Changed `SKILL.md` files have version bumps
- [ ] Facts verified against installed/upstream Hermes source (cite file + lines)
- [ ] `.github/upstream-drift.baseline` bumped if this absorbs upstream drift
- [ ] Anything I could NOT verify is listed above, not omitted

## Review gate
- [ ] Qodo reviewed the current head; no open findings.
- [ ] Greptile reviewed the current head; no open findings.
- [ ] CodeRabbit reviewed the current head; clean.

## Notes for reviewers
<!-- Anything a reviewer should check by hand: judgement calls, facts that depend
on a specific upstream revision, or a check you expect to behave differently on
another platform. If a CI leg is Linux-gated, say which and why. -->
