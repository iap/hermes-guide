# Security Policy

## Supported Versions

Only the latest published version (`0.10.5`) receives security fixes.

| Version | Supported |
| --- | --- |
| 0.10.5 | :white_check_mark: |
| 0.10.4 | :x: |
| 0.10.3 | :x: |
| 0.10.2 | :x: |
| 0.10.1 | :x: |
| 0.10.0 | :x: |
| 0.9.8 | :x: |
| 0.9.7 | :x: |
| 0.8.11 | :x: |
| 0.8.7 | :x: |
| 0.8.5 | :x: |
| 0.8.4 | :x: |

## Reporting a Vulnerability

If you discover a security vulnerability, please report it responsibly by
opening a [private security advisory](https://github.com/iap/hermes-guide/security/advisories/new). We will respond as soon as possible and work with you to address the issue.

Please do not publicly disclose the vulnerability until it has been resolved.

## Read-only Guarantee

This plugin never writes to Hermes configuration or the filesystem — in normal
operation, or during install/uninstall. It reads config (`hermes config path`),
parses SKILL.md / bundle files, and inspects state. The default `hooks` check is
in-process: it reads the configured hooks, consent state and exec bit without
running anything. One opt-in flag has a side effect worth naming: `--deep` runs
`hermes hooks doctor`, which executes each approved shell hook once with a
synthetic payload. Proactive runs never execute hooks. The `update` scope probes
the updater's lock (writable non-blocking open, POSIX read-only fallback for a
root-owned lock, released immediately; no content is written and the lock file
is never deleted). An explicit
`hermes guide` or `/hermes-doctor` run makes one further network call: a
best-effort version check (`git ls-remote --tags origin`, no writes, fails
silently; a non-git install makes no call), at most once per process, printed
after the results. `hermes guide --fast` skips it. An explicit `--update`
performs its lookup in both text and JSON modes unless `--fast` is set (it is
not bound by the once-per-process notice), and probes `origin` for a git
install or the recorded source (the official repository when none is recorded)
otherwise; `--json` suppresses the automatic notice (the document must be the
only stdout), and the opt-in `proactive` mode makes no version check at all
— it is kept off the session boundary so a slow network cannot delay a session
start. The only
plugin-scoped setting it declares is the opt-in `proactive` boolean (see
`plugin.yaml` `config_schema`); it does not touch any other core Hermes config.

Memory findings quote short entry snippets (truncated, e.g. the first 60
characters of a duplicated entry) so the report is actionable without opening
the store files. Snippets come only from the built-in `MEMORY.md`/`USER.md`
stores read above. The plugin itself performs no upload and sends nothing to
any model: the report is returned to the invoking session, which a gateway
delivers through its configured messaging channel like any other command
output.

This contract is enforced in CI by `tools/check_no_mutation.py`, which fails the
build if any Python source introduces a write-mode `open()`, `yaml.dump()` /
`json.dump()`, `Path.write_text()`, `os.remove()`, `shutil.*`, or a mutating
subprocess (`pip`/`install`/`uninstall`).
