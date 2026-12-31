#!/usr/bin/env python3
"""Smoke test for checks.check_providers().

Fixtures mirror installed Hermes shapes (v0.23.2): entry-level
``models_discovered`` (config_providers.py / model_switch_providers.py)
plus the legacy ``__discovered_model_catalog__`` sentinel,
``base_url``/``url``/``api`` address order, ``enabled: false`` skipping,
loopback credential exemption, and placeholder URLs accepted unvalidated.
"""

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def make_env(td, config):
    home = td / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(config, encoding="utf-8")
    root = td / "libs"
    pkg = root / "hermes_guide"
    pkg.mkdir(parents=True, exist_ok=True)
    for name in ("__init__.py", "checks.py", "constants.py"):
        shutil.copy(REPO / name, pkg / name)
    for mod in [m for m in sys.modules if m == "hermes_guide" or m.startswith("hermes_guide.")]:
        del sys.modules[mod]
    for entry in list(sys.path):
        if entry.startswith(str(td)):
            sys.path.remove(entry)
    sys.path.insert(0, str(root))
    import hermes_guide.checks as checks

    checks._hermes_home_from_library = lambda: str(home)
    checks._hermes_config_path = lambda: str(home / "config.yaml")
    checks._cache.set({})
    return checks


def run_case(name, config, want_status, must_contain=(), must_not_contain=()):
    td = Path(tempfile.mkdtemp())
    try:
        checks = make_env(td, config)
        r = checks.run_all("providers")["providers"]
        detail = " ".join(str(d) for d in (r.get("detail") or []))
        print(f"{name}: {r['status']} - {r['reason']}")
        assert r["status"] == want_status, r
        for needle in must_contain:
            assert needle in detail or needle in r["reason"], (needle, r)
        for needle in must_not_contain:
            assert needle not in detail and needle not in r["reason"], (needle, r)
        return r
    finally:
        shutil.rmtree(td, ignore_errors=True)


def main():
    run_case("1 healthy", """providers:
  my-gateway:
    api: https://api.example.com/v1
    key_env: MY_API_KEY
    discover_models: false
    models:
      - model-a
      - model-b
""", "healthy")

    run_case("2 broken missing address", """providers:
  bad:
    models:
      - model-a
""", "broken", must_contain=("no usable",))

    # Real upstream shape: entry-level flag + dict catalog of model ids.
    run_case("3 flood entry-level models_discovered", """providers:
  my-gateway:
    api: https://api.example.com/v1
    key_env: MY_API_KEY
    discover_models: true
    models_discovered: true
    models:
      model-a: {}
      model-b: {}
""", "informational", must_contain=("persisted discovered catalog", "2 model(s)"))

    run_case("4 flood legacy sentinel", """providers:
  my-gateway:
    api: https://api.example.com/v1
    key_env: MY_API_KEY
    models:
      __discovered_model_catalog__: true
      model-a: {}
""", "informational", must_contain=("persisted discovered catalog",))

    run_case("5 model_catalog.enabled", """model_catalog:
  enabled: true
  excluded_providers:
    - anthropic
""", "informational", must_contain=("model_catalog.enabled",))

    run_case("6 legacy custom_providers", """custom_providers:
  - name: test-gw
    base_url: https://api.example.com/v1
""", "informational", must_contain=("custom_providers",))

    run_case("7 no providers section", """model:
  default: gpt-4
""", "healthy")

    run_case("8 providers not a dict", """providers: []
""", "broken")

    run_case("9 unknown key + no credential", """providers:
  my-gateway:
    api: https://api.example.com/v1
    bogus_key: value
""", "informational", must_contain=("bogus_key", "no credential declared in config.yaml", "auth.json"))

    # Disabled entries are hidden upstream: half-edited disabled entry is
    # not a broken live provider.
    run_case("10 disabled entry skipped", """providers:
  off-gateway:
    enabled: false
    models:
      - model-a
""", "healthy")

    # `url:` is a first-class upstream address field; loopback needs no key.
    run_case("11 url field + loopback loopback-no-key", """providers:
  local:
    url: http://127.0.0.1:11434/v1
""", "healthy", must_not_contain=("no credential declared", "no usable"))

    # Placeholder URLs expand at runtime: accepted, never broken, and the
    # raw value is not echoed.
    run_case("12 placeholder url accepted", """providers:
  templated:
    api: ${MY_UPSTREAM_URL}/v1
    key_env: MY_API_KEY
""", "healthy", must_not_contain=("MY_UPSTREAM_URL", "no usable"))

    run_case("13 models string allowlist", """providers:
  my-gateway:
    api: https://api.example.com/v1
    key_env: MY_API_KEY
    models: model-a
""", "healthy")

    run_case("14 empty providers", """providers: {}
""", "healthy")

    # baseUrl is a supported upstream camelCase address alias: accepted
    # and not flagged as an unrecognized key.
    run_case("15 baseUrl alias", """providers:
  camel:
    baseUrl: https://api.example.com/v1
    key_env: MY_API_KEY
""", "healthy", must_not_contain=("unrecognized", "no usable"))

    # Legacy format gets the same persisted-catalog flood note.
    run_case("16 legacy persisted catalog", """custom_providers:
  - name: test-gw
    base_url: https://api.example.com/v1
    key_env: MY_API_KEY
    models_discovered: true
    models:
      model-a: {}
      model-b: {}
""", "informational", must_contain=("persisted discovered catalog", "custom_providers[0]"))

    # An ordinary header is not authentication.
    run_case("17 ordinary header is not a credential", """providers:
  my-gateway:
    api: https://api.example.com/v1
    extra_headers:
      User-Agent: my-client
""", "informational", must_contain=("no credential declared in config.yaml",))

    # A credential-bearing header is.
    run_case("18 Authorization header credential", """providers:
  my-gateway:
    api: https://api.example.com/v1
    extra_headers:
      Authorization: Bearer REPLACE_ME
""", "healthy", must_not_contain=("no credential declared",))

    run_case("19 null legacy section is absent", """custom_providers:
""", "healthy")

    run_case("20 nameless legacy entry dropped", """custom_providers:
  - base_url: https://api.example.com/v1
""", "broken", must_contain=("no provider `name`",))

    run_case("21 integer provider id coerced", """providers:
  2070:
    api: https://api.example.com/v1
    key_env: MY_API_KEY
""", "healthy", must_not_contain=("empty provider name",))

    run_case("22 enabled: 0 disables upstream", """providers:
  off-gateway:
    enabled: 0
    models:
      - model-a
""", "healthy")

    run_case("23 builtin settings-only block", """providers:
  anthropic:
    request_timeout_seconds: 30
  openai-codex:
    models:
      gpt-5.4:
        stale_timeout_seconds: 1800
""", "healthy", must_not_contain=("no usable", "no credential declared"))

    run_case("24 baseUrl shadowed by empty base_url", """providers:
  camel:
    base_url: ""
    baseUrl: https://api.example.com/v1
    key_env: MY_API_KEY
""", "broken", must_contain=("no usable",))

    run_case("25 127.example.test is not loopback", """providers:
  tricky:
    api: https://127.example.test/v1
""", "informational", must_contain=("no credential declared",))

    run_case("26 oauth builtin settings-only blocks", """providers:
  nous:
    request_timeout_seconds: 30
  xai-oauth:
    stale_timeout_seconds: 60
""", "healthy", must_not_contain=("no usable", "no credential declared"))

    print("\nALL TESTS PASSED")


if __name__ == "__main__":
    main()
