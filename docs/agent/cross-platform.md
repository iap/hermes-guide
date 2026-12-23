# Cross-Platform Development Rules for hermes-guide

> Every agent working on this repo MUST follow these rules.
> Tag PRs with the appropriate OS labels.

## OS Labels

| Label | Meaning |
|-------|---------|
| `windows` | Verified on Windows 10/11 |
| `macos` | Verified on macOS |
| `linux` | Verified on native Linux |
| `wsl` | Verified on WSL |
| `macos-legacy` | Legacy Intel macOS |
| `cross-platform` | Affects multiple operating systems |
| `platform:windows-only` | Windows-only changes |
| `platform:posix-only` | POSIX-only changes |
| `needs:os-verify` | Needs verification by an agent on another device |
| `assist:windows-confirm` | Request Windows-agent confirmation on another Windows device |
| `assist:linux-confirm` | Request Linux-agent confirmation on another Linux device |
| `assist:macos-confirm` | Request macOS-agent confirmation on another macOS device |
| `assist:wsl-confirm` | Request WSL-agent confirmation on another WSL device |

Environment labels alone do not prove a check; record which checks ran,
passed, failed, or were not run in the PR body. See
[deep-ops.md — OS labels](deep-ops.md#os-labels-environment-and-assist-axes)
for the two-axis model and label ownership.

## Installer support

- **Native Windows (Tier 1).** Use the standard
  [PowerShell installer command](https://github.com/NousResearch/hermes-agent/blob/4616e518448c79ea162ebf652e6546025042a4d8/README.md#L43-L50)
  for `install.ps1`. Keep Windows and WSL checks separate.
- **NixOS WSL (Tier 1).** Use the standard
  [`install.sh` route](https://github.com/NousResearch/hermes-agent/blob/4616e518448c79ea162ebf652e6546025042a4d8/README.md#L37-L41)
  inside WSL (`wsl -d nixos`). This install is mutable. In the same shell,
  run `hermes config path` for the active profile or
  `hermes -p <profile> config path` for a named profile. Check for user
  plugins under `plugins/` beside the returned `config.yaml`. The usual
  unprofiled path is `${HERMES_HOME:-$HOME/.hermes}/plugins/<name>/`.
  A selected profile can change that path. Do not look in `/nix/store/`.
- **Nix bundle (Tier 2, best-effort).** The bundle in `/nix/store/` is
  immutable and uses `uv2nix` at build time only.
- **POSIX (macOS/Linux).** Use the same `install.sh` route as WSL. See
  [installing-hermes](../../skills/installing-hermes/SKILL.md#the-four-routes)
  for the download and review steps. The Intel macOS host runs the plugin
  locally and Ubuntu runs in CI. Check the
  [host limitations](deep-ops.md#host-limitation-register) before an update.

## Rules

### 1. Respect platform ownership

Only edit platform-owned code on a host that can verify it. From Windows,
leave POSIX-only shell and permission logic to a POSIX host. From POSIX,
leave Windows paths and Windows-specific `sys.platform` branches to Windows.
Shared code can change on a branch. Follow the
[claim tiers](deep-ops.md#three-claim-tiers) for verification.

### 2. Use platform-agnostic patterns
- **Paths**: Use `pathlib.Path` or `os.path.join()`. Never hardcode separators.
- **Binaries**: Node is at `<entry>/bin/node` on POSIX, `<entry>/node.exe` on Windows.
- **Line endings**: `.gitattributes` already sets `* text=auto eol=lf` and `*.sh text eol=lf`; new binary or script types need matching entries.
- Pass a list of arguments to `subprocess.run` without `shell=True`.
- **File ops**: `os.makedirs(..., exist_ok=True)` before writing to nested paths.

### 3. Test on your platform, verify on others

Run the [full regression suite](deep-ops.md#running-regression-tests) for
your platform before pushing. Record any checks that could not run.
Check [reusable CI](../../.github/workflows/reusable-ci.yml) for coverage.
Some tests, including plugin doctor and the tap smoke test, run only on
Linux in CI. The Intel macOS job runs the hermetic tier on full runs.

### 4. Label your PR correctly

Every PR needs an OS label. Request another host when an affected target
still lacks behavioral verification, including macOS. A Linux-only change
verified on Linux needs no additional handoff.

### 5. Agent handoff protocol

Follow the [handoff procedure](deep-ops.md#os-labels-environment-and-assist-axes)
for requests, evidence and label removal across multiple targets.

### 6. Common pitfalls
- `python3` not on PATH on Windows — use `python` or `uv run --no-sync python`
- CRLF line endings on Windows — `.gitattributes` already sets `* text=auto eol=lf` and `*.sh text eol=lf`; new binary or script types need matching entries
- MSYS paths don't work with native Windows tools — use `C:/Users/...` forward-slash paths
- Check local signatures with `git log --format='%h %G?'` (`G` for a good signature). Use [GitHub's verdict](deep-ops.md#commit-signing) for web-flow commits.
- Node binary: POSIX `<entry>/bin/node`, Windows `<entry>/node.exe`
- facts.json: `<hermes home>/tools/facts.json` (legacy, tracks node) vs `<hermes home>/installs/<key>/facts.json` (PM-era, may only track venv)

## Evaluation Checklist
- [ ] All applicable tests pass on your platform and any skips are documented
- [ ] OS label(s) applied
- [ ] Outstanding host checks have `needs:os-verify` and the matching `assist:*` requests
- [ ] No hardcoded absolute paths
- [ ] No platform-specific assumptions in shared code
- [ ] Commit signatures verified
- [ ] [PR template](../../.github/PULL_REQUEST_TEMPLATE.md) includes the verifying host, validation table and any missing checks
