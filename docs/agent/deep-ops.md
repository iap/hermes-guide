# Deep ops

Maintenance and runtime rules that are true and enforceable, but not worth
injecting on every agent turn. The always-on summary is
[AGENTS.md](../../AGENTS.md). Review and merge operations live in
[review-ops.md](review-ops.md).

## Rules the gates enforce (detail)

Learn these from the guard, not from memory — each one names its own script.

### Three output layers, never mixed

| Layer | Lives in | Contract |
|---|---|---|
| Hermes CLI | upstream `hermes …` | Whatever Hermes prints. Parse it inside a check; never rebrand or rewrite a Hermes message as ours |
| Plugin UX | `__init__.py` + `checks.py` | Check **envelopes** (`status` / `reason` / `detail`, plus `id` / `impact` / `fix` on broken and unknown); `+/x/~/?` marks; `hermes guide` exits `0` healthy, `1` broken/unknown, `2` bad scope |
| Repo harness | `tools/` (`tests/` for the scanner-hygiene guard and the pytest bridge) | Machine output — `OK:` / `FAIL` / `error:`, success on stdout, failures on stderr, non-zero exit. `--selftest` / `--warn` stay harness-only |

- **Broken and unknown findings carry `id` / `impact` / `fix`.** `id` is a
  `SCREAMING_SNAKE` key in `checks.FINDING_IDS`; `impact` is what the user
  cannot do; `fix` is one concrete action — a `hermes …` command, a file +
  field edit, or a report target when the finding is our defect.
  `run_all()` expands the copy from the registry, so checks never restate it
  and the text renderer ignores the keys. IDs are public API once released:
  add entries, never rename one (`tools/test_finding_ids.py`).
- **Checks return data; the plugin formats UX.** A check must not print a report
  or invent a second exit-code scheme. Return an envelope; `_format_result` and
  `_run_cli` own presentation.
- **A new tool** is `tools/check_<concern>.py` or `tools/test_<concern>.py`.
  Mirror its neighbours: argparse or argv flags, `--selftest` where the detector
  needs its own fixture, stderr for errors, a one-line summary, non-zero on
  failure.
- When a check shells out to Hermes, keep Hermes stdout/stderr as evidence inside
  `detail` / `reason`.

#### The `hermes guide --json` document (Phase 4 contract)

- **stdout is exactly one JSON document**: `schema_version` (`"2"`), `scope`,
  `fast`, top-level `status`, and `checks` with the envelopes passed through
  unchanged, in `run_all()` order. Envelope keys stay `status` / `reason` /
  `detail` — additive envelope fields may appear; existing ones are never
  renamed here. One documented coercion keeps the document always
  serializable: a non-JSON-native `detail` leaf (in practice a YAML-parsed
  date-like `mcp_servers:` name, i.e. `datetime.date`) prints as the same
  text the renderer would show (`str()`); JSON-native values pass through
  untouched and the caller's envelopes stay unmutated.
- **Status and exit codes**: `status` is `broken` when any check is `broken`,
  `unknown` when no check is broken but at least one is `unknown`, and `healthy`
  otherwise. The exit is `0` only for `healthy` and `1` for both `broken` and
  `unknown`; `2` is a bad scope. The `2` path prints
  `{"schema_version": "2", "error": "unknown scope: <scope>"}` on stdout and
  keeps stderr empty — the JSON consumer still gets one and only one stdout
  document.
- **The update notice is suppressed** in JSON mode (its `git ls-remote`
  subprocess and its text output would pollute the document). No other
  subprocess behavior changes: `--json` alone does not imply `--fast`;
  `--json --fast` keeps fast mode's no-subprocess contract.
- `/hermes-doctor` stays text-only; the JSON contract is a terminal surface.

### Changing a diagnostic scope

1. Register the check in `checks.py` (`_CHECKS`). Keep the check read-only
   and return an envelope. Add stable finding IDs where needed.
2. Update `PLUGIN_COMMANDS["guide"]` in `tools/check_cli_surface.py`. Run
   `python tools/check_cli_surface.py --check-mirror` to compare the mirror
   with `_CHECKS` and `_setup_cli` offline. Run this separately from the
   hermetic gates.
3. Check the four hand-written references against the registry. Update the
   `plugin.yaml` description, `__init__.py` module docstring, `README.md`
   check count and `plugin-skills/start/SKILL.md` valid scopes. Apply the
   [skill version check](../../CONTRIBUTING.md#checking-skill-versions) to
   the router too. Update the tap playbook if users need a fix path.
4. Run `python tools/render_docs.py --write` for the generated inventory,
   scope lists and finding catalog. Run `python tools/check_scope_enumeration.py`
   for the hand-written references.
5. Test the new behavior in `tools/test_*.py`, including malformed input,
   fast mode and JSON output where relevant. [Wire new tests into CI](#inventory)
   and run the [full local checks](../../AGENTS.md#run-this-before-you-claim-done).

### Python style

No separate formatter is configured. Match the neighbouring function in
`checks.py`: return an envelope, do not print a report, and keep drift-prone
strings in `constants.py`.

### Read-only, always

`checks.py` resolves paths, reads files, parses, and shells out to `hermes …`
commands. It never mutates config and never auto-fixes
(`tools/check_no_mutation.py`). One command is not side-effect free: `hermes
hooks doctor` executes each approved hook once, so it runs only behind the
opt-in `--deep` flag on `/hermes-doctor` and `hermes guide`. `--fast` wins
when both are supplied: fast mode starts no subprocess, so the doctor path does
not run. The default hooks check is `check_hooks_readonly()` — in-process, reads config, consent
state and the exec bit, and executes nothing; proactive runs use it too (no
hook runs, no subprocess). A new check returns an envelope and tolerates
malformed input without crashing.

`plugin.yaml` keeps `capabilities:` empty. Do not add one without a concrete need.

### Values that drift go in `constants.py`

When an upstream name or value changes, edit `constants.py` — not a string
literal in `checks.py`. `tools/check_upstream_drift.py` watches these upstream.

One direction only, and that is the gap. `verify_subcategory_dirs()` proves every
name in `PLUGIN_SUBCATEGORY_DIRS` is a real upstream directory, so a pin naming
something that is gone — or was never there (`observability`) — fails loudly. It
cannot see the reverse: a *new* upstream sub-category the pin omits is the same
blind spot from the other end — `computer_use` was missing until #297.
No listing-only heuristic closes it — `kanban` and `hermes-achievements` are
directories with no `plugin.yaml` that ship a `dashboard/manifest.json`, not
sub-categories — so audit the list by hand before each release (CONTRIBUTING.md,
"Cutting a release").

### Versions and provenance

- A changed `SKILL.md` needs a higher `version` (`check_skill_version_bump.py`,
  ordered — a downgrade fails too).
- `plugin.yaml`, `__init__.py`, `SECURITY.md`, and `pyproject.toml` must agree on
  the plugin version (`check_version_consistency.py`).
- Every skill ends with a dated, upstream-anchored provenance footer on its final
  non-empty line (`check_skill_provenance.py`). Refresh the date when you
  re-check the facts — do not touch it when you only reworded prose, or the
  footer starts claiming verification that did not happen.
- File/symbol citations (a repository path followed by `::` and a symbol, or by
  a line number) must resolve against the revision in
  `.github/upstream-drift.baseline`
  (`check_citation_integrity.py --src <checkout>`). The cited symbols live in the
  Hermes tree, so fetch the pinned baseline commit into that checkout before
  running the check — `git -C "<checkout>" fetch --depth 1 origin "$pin"`, where
  `$pin` is the revision read from `.github/upstream-drift.baseline`
  (utf-8-sig decoded, stripped) — then run `check_citation_integrity.py --src <checkout>`
  with the script's default revision (the baseline file). This fetch-before-check
  ordering matches reusable-ci.yml. To re-pin after an upstream release, run
  `check_upstream_drift.py` and follow its instruction: edit
  `.github/upstream-drift.baseline` to the reported upstream head, then re-run
  the citation check and the hermetic gates.
- Every skill must still be *installable* under the upstream scanner at the
  revision pinned in `.github/install-scan.pin`, at community trust
  (`check_install_scan.py --src <checkout>`). That pin is deliberately separate
  from the citation baseline: citations follow the newest upstream revision,
  while the scanner must stay at a revision where its entry points still exist.
  Coupling them froze drift detection when upstream moved
  `plugin_guard_context.py` (#494).
  A mirror of the rules cannot enforce this — the mirror in
  `tests/check_scanner_hygiene.py` is exactly why `diagnosing-host-pressure` sat
  un-installable for months with every gate green (#204). Prefer a signal that
  reaches upstream's own entry point over one that re-implements it.

## Security Guidelines

Before any commit:

- **No hardcoded secrets.** API keys, passwords, tokens, and credentials stay out of source files. Use environment variables or a secrets manager; never embed them in `checks.py`, skill text, or test code.
- **Scan the staged diff.** Run `git diff --cached` and inspect it for secret-shaped strings before committing. If a token pattern appears, unstage the file and remove the value.
- **Test fixtures are not an exception.** Literal attack strings and fake credentials used by guards belong under `tests/` — this is why `tests/check_scanner_hygiene.py` lives there instead of `tools/` (see [layout.md](layout.md)). Do not place fixture files containing secret-shaped values outside `tests/`.
- **Never stage `.env`.** `.gitignore` is the durable control — verify `.env` is listed there. If you need to commit an env template, use `.env.example` with no real values.

These rules complement the "What belongs in git" table below.

## Commit signing

Local `commit.gpgsign` / `tag.gpgsign` cover only commits and tags created by
`git` on this machine. Server-side writes bypass them:

- A commit created through the GitHub **Contents API** is unsigned even when the
  account has a signing key. Before opening a PR, check
  `gh api repos/<owner>/<repo>/commits/<sha> --jq .commit.verification.verified`;
  if it is `false`, recreate the commit locally with `git commit -S` and push the
  branch instead.
- GitHub web-UI commits are signed by web-flow. Squash merges are signed by
  GitHub and verify on the merged commit; the original branch commits are not
  what lands. Locally, `git log --show-signature` may say "No public key" for
  web-flow commits until GitHub's key is imported — use the API verdict, not the
  local keyring, for those.
- Catalog re-pins in other repositories are upstream contributions and follow
  the same rule: commit locally with `git commit -S`, verify with
  `git verify-commit`, then push and open the PR. Never rewrite a merged
  upstream branch to repair a signature.

Verification is provenance, not content review: an unsigned commit can still be
correct, but it breaks the signature chain for anyone checking it later.

## Testing Requirements

Guards read text; tests execute behavior. Both are required, neither substitutes for the other.

Most `check_*.py` scripts are static linters that read files or parse AST — they cannot catch a script that works on its own inputs but misparses Hermes output. Exceptions like `check_skill_dogfood.py` shell out to a live `hermes` and are runtime checks. Every `test_*.py` runs code against stubbed fixtures to close the gap. A green guard suite is not evidence a behavioral script is correct.

### Authority

[Reusable CI](../../.github/workflows/reusable-ci.yml) owns the test matrix,
including platform-specific skips. Use `python tools/check_gates.py --list` for
the local tier. The pre-commit hook runs that tier. During a skill edit,
`python tools/check_gates.py --quick` checks counts, generated blocks and
provenance. Run the [full local checks](../../AGENTS.md#run-this-before-you-claim-done)
before reporting results.

If the local CLI is unavailable or times out, run the gates and `py_compile`.
Report doctor and any CI-only checks you could not run as `not run` with the
cause in the [validation table](../../.github/PULL_REQUEST_TEMPLATE.md#validation-results).
`validate-claim.yml` independently reruns the hermetic tier on PR heads.

Repository Actions policies (Settings → Actions → Policies) can block a workflow before any job starts: a run with `startup_failure` and no jobs usually means the actor is not allowed or the event is restricted (`pull_request_target` is blocked by default on public repositories). `label-prs` and `label-pr-metadata` trigger on `pull_request_target` so the run gets a write token and reads the workflow and labeler config from the base branch; a fork PR therefore cannot change what labels it, and neither workflow checks out or executes PR code (the metadata parser runs from the base commit). The repository policy must allow that event for these two workflows.

### Local interpreter

The plugin's only dependency is PyYAML (`pyproject.toml`), so any Python >= 3.11 carrying it runs the suite. Build the local env on the 3.11 floor — the oldest leg CI runs — not on the host default, or a green local run proves nothing CI will reproduce:

```sh
uv venv --python 3.11
uv pip install "PyYAML>=6.0,<7"
uv run --no-sync python tools/check_gates.py
```

`uv pip install` and `uv run` resolve `.venv` per platform, so the block needs no shell-specific interpreter path (POSIX `.venv/bin/python`, Windows `.venv\Scripts\python.exe`). `--no-sync` matters: bare `uv run` writes a `uv.lock` into the clone; the root `/uv.lock` is gitignored here, but the lockfile is still unnecessary noise -- use `--no-sync` to avoid generating it. `.venv/`, `venv/`, and the root `/uv.lock` are gitignored; this repo deliberately carries no `uv.lock`. Do not move `reusable-ci.yml` or `.pre-commit-config.yaml` to uv: with one dependency there is nothing to resolve, and the pre-commit hook calls `python` from `PATH` by design (`language: system`). `uv` is a convenience for creating the env, not a project tool — the version pin is what matters.

Git history walks on the Hermes checkout (`~/.hermes/hermes-agent`, ~1 GB across ~190 packs) can hang for minutes: prefer `git show <rev>:<path>` or a shallow/blobless clone over range logs there, and never let a checkout walk gate a local verdict.

### Inventory

- `python tools/check_gates.py --list` — the hermetic tier (no network/Hermes; count from `--list`)
- `tools/check_tool_coverage.py` — enforces that every `tools/*.py` and `tests/*.py` is wired into a workflow `run:` block; fails if a test is dead
- `tools/test_*.py` — run applicable regression suites individually. Only
  `tools/test_skill_counts.py` is also in the local hermetic tier. See
  [running regression tests](#running-regression-tests) for the commands.

If you add a test file, wire it into `reusable-ci.yml` or `check_tool_coverage.py` will fail.

### Running regression tests

A bare `python tools/test_*.py` can run only the first file and pass the
remaining names as arguments. Run one interpreter per file. The full sweep
requires a live Hermes CLI for `tools/test_readonly_runtime.py`. If a
prerequisite is missing, record the affected suite as `not run` and run
the others individually. These loops stop at the first failure.

POSIX shell

```sh
(
  for file in tools/test_*.py; do
    python "$file" || exit 1
  done
)
```

PowerShell

```powershell
foreach ($file in Get-ChildItem tools/test_*.py) {
    python $file.FullName
    if ($LASTEXITCODE) { throw "Failed: $($file.Name)" }
}
```

## What belongs in git

Publish the plugin + tap surface and the harness CI runs. Everything else is
local until the user explicitly asks for it.

| Commit | Do not commit |
|---|---|
| `plugin.yaml`, `__init__.py`, `checks.py`, `constants.py`, `pyproject.toml` | Secrets and env files — already gitignored, never force-add |
| `skills/*/SKILL.md` | Agent/verification scratch (`.cluster/`, `.verify/`, root `tmp*.json`, `q*.json`, `.openclaw/`) |
| `tools/*.py`, `.github/workflows/` | IDE/OS junk, venvs, caches, logs, archives |
| Docs (`README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `SECURITY.md`, `LICENSE`, `docs/agent/`) | Unsolicited new top-level files or directories — ask first |
| A deliberate `.gitignore` entry when a private path keeps recurring | Personal notes, one-off probes, "just in case" dumps |

- **`.gitignore` is the durable control; this table is the reminder.** Extend the
  ignore rules rather than relying on remembering what not to `git add`.
- **Never `git add -A` / `git add .`** here. Stage named paths.
- **User intent wins.** If they want a previously private path published, stage it
  on purpose and say so in the commit message — do not silently broaden the ignore
  rules afterwards.

## Multi-environment maintenance

This repo is maintained in parallel from **different host environments**, each
with its own checkout and its own installed Hermes. Treat hosts as three
classes — **native Windows**, **POSIX** (macOS / Linux), and **WSL** (not
Windows, not plain POSIX). A fact verified on one is not verified on the others.

### Three claim tiers

| Tier | Examples | Who may assert |
|---|---|---|
| **Shared / hermetic** | Gates, envelopes, most of `checks.py` / `tools/`, `constants.py` drift pins | Any host. CI (`ubuntu` + `windows` in `reusable-ci.yml`) is authority — do not dual-checkout just to re-prove hermetic Python |
| **Cross-platform prose** | Shared skill steps, path-resolution *order*, catalog install wording | One host lands the change; name which host ran the check. The other host confirms later or the PR marks that host `not run` — never imply both without evidence |
| **Platform-owned** | `$HERMES_HOME` shape, CLI/TUI, installers, shells, console encoding | Only a session on that host class |

Hermes facts CI cannot see (`hermes config path`, TUI rendering, installer
layouts) stay in the second and third tiers. Lean on CI for shared code; use
dual checkouts for those Hermes-facing facts.

### OS labels: environment and assist axes

The [label table](cross-platform.md#os-labels) separates the environment
that ran a check from the devices still needed. Every PR needs an OS label.
Name the actual OS in `OS / shell:` (for example, `Linux + bash`).
`label-pr-metadata.yml` adds a label for each recognized OS on the
`OS / shell:` line, even in “Windows not run”. It can reapply labels on
edits or removal. Put pending targets and outcomes in Notes, for example
`Verified: Linux. macOS: not run`.

1. **Sender.** Use the [claim tiers](#three-claim-tiers) to identify missing
   verification. List the changed files, target OS, exact commands and
   assumptions. Mark unrun checks `not run`. Add `needs:os-verify` and the
   corresponding `assist:*` label for each outstanding OS.
2. **Receiver.** Run the requested commands on that host, record each result
   and comment with the evidence. On failure or `not run`, keep both labels.
   Only after every requested check for that host passes, add its OS label
   and remove its own `assist:*` request.
3. **Last receiver.** Remove `needs:os-verify` only when the last outstanding
   request passes. For example, if Windows passes while WSL remains untested,
   keep `assist:wsl-confirm` and `needs:os-verify`.

`labels-bootstrap.yml` owns the label names. Apply `cross-platform`,
`platform:windows-only`, `platform:posix-only` and verification requests
manually as appropriate. Use `assist:*` for routing across devices. Do not
add an `os:*` axis.

### Host limitation register

Facts verified on a live host that constrain what an agent session there may
run non-hermetically. Add an entry only with a named host class and a date;
drop it when a Hermes release removes the constraint. Every command below is a
Hermes-side state machine, not a guide check — this register only tells an
agent what it must not assume.

- **macOS < 13 (verified on a 12.7.6 x86_64 host, 2026-10-19/20):** the PM node
  pin re-resolves to builds linked against a newer libc++
  (`__libcpp_verbose_abort`) than the OS ships, staged-node verification fails
  (`pm/install.py:457`), the update tail stays owed, and every `hermes` launch
  retries it under a six-attempt cap before printing a warning per launch.
  cua-driver fails the same way (Swift Foundation symbol; upstream #141649).
  Handling: keep `pm/lock.json` node pinned to a runnable 24.x — 24.13.1 is the
  known-good store build — with digests from official nodejs.org SHASUMS256
  files (unofficial-builds for `*-musl`); clear
  `~/.hermes/installs/<install-id>/source-completion-{pending,attempts}` before
  the install, then run `hermes pm install --without cua-driver` (the default
  closure installs node/npm/pnpm and omits cua-driver), verify with
  `hermes pm doctor`, and let one uninterrupted ordinary command
  (`hermes doctor`) run; `hermes --version` bypasses startup recovery and is
  for verification afterwards.
  `hermes pm install node` cannot combine with `--without`; `hermes pm lock
  --bump` can hang on this host class. Scoped
  `hermes pm update node --check` respects a hand-set pin ("up to date"); only a
  full `hermes update` re-resolution jumps the major. Upstream tracking:
  #137512 (node), #130574 (skip-Node escape hatch), #141649 (cua-driver).

### Surface ownership

| Surface | Verifying host |
|---|---|
| `diagnosing-cli` / `diagnosing-tui` | Classic CLI vs Node TUI split; Windows slices inside each |
| Windows sides of `diagnosing-path` / `diagnosing-desktop` | Native Windows |
| POSIX `$HERMES_HOME` / `~/.hermes` behavior | POSIX |
| WSL path / home / console quirks | WSL (state `wsl` in the PR Environment line) |
| Everything else under `skills/` | Cross-platform prose unless a section is explicitly platform-gated |

### Handoff and coordination

- Check `gh pr list` and the PR Environment blocks before overlapping work.
  Duplicate fixes have collided before (#54/#55).
- Use short-lived branches targeting `master` or the parent of a
  [stacked PR](../../CONTRIBUTING.md#stacked-prs). One session owns each
  branch. Announce ownership before starting review fixes. Ask before pushing
  to another session's branch and never force-push a branch another session
  has checked out.
- Agree on shared branch updates first. Follow the
  [settle rule](review-ops.md#settle-rule-a-head-is-final-enough-when).
  Merge the base before review. Never rebase while `required_signatures` is
  enforced. A new head needs fresh review evidence.
- Batch fixes, then use the [review procedure](review-ops.md#review-sequence)
  on the settled head. Review quota is shared across PRs.

## Explaining

Applies when the answer is not a one-liner. Brevity is governed by Tone in
[CONTRIBUTING.md](../../CONTRIBUTING.md#tone); this covers what a longer answer
owes the reader.

- Structure a non-trivial design or problem as problem → concrete example or
  short trace → solution, then say why the solution is necessary rather than
  optional complexity.
- Prefer concrete behavior and a small illustration over an abstract summary,
  dense terminology, or an unexplained list of changes. Name the exact command,
  file, and field rather than the category it belongs to.
- Removing filler does not license replacing it with hedging. A short answer
  plus the command that produced the fact beats an adjective about the fact.
