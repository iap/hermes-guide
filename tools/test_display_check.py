#!/usr/bin/env python3
"""Regression test: the display check must flag only unusable skins.

`display.skin` fails silently upstream: a typo, an unparseable YAML file, or a
color that is not `#rrggbb` all fall back to the `default` skin (or the
terminal default) with no error on any surface. This check is the only place
that reports it, so it must not invent findings for a valid skin either.

Follows the same source-copy import trick as tools/test_mcp_shape.py: the repo
dir is hyphenated ("hermes-guide") so it cannot be imported as a package
directly; copy the sources into a valid package name first.

Usage:
    python tools/test_display_check.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def main(argv: list[str]) -> int:
    failures: list[str] = []

    with tempfile.TemporaryDirectory() as td:
        pkg = Path(td) / "hermes_guide"
        pkg.mkdir()
        for name in ("__init__.py", "checks.py", "constants.py"):
            shutil.copy(REPO / name, pkg / name)
        sys.path.insert(0, td)

        import hermes_guide.checks as checks

        home = Path(td) / "home"
        skins = home / "skins"
        skins.mkdir(parents=True)
        orig_display_config = checks._display_config

        def run(config, builtin=("default", "slate"), home_dir=None):
            root = home_dir or home
            checks._display_home = lambda: str(root)
            checks._display_config = lambda h: (str(root / "config.yaml"), config)
            checks._builtin_skin_names = (
                (lambda: set(builtin)) if builtin is not None else (lambda: None)
            )
            return checks.check_display()

        def expect(name, result, status, finding=None):
            if result["status"] != status:
                failures.append(
                    f"{name}: status {result['status']!r}, expected {status!r}: {result}"
                )
            if finding is not None and result.get("id") != finding:
                failures.append(
                    f"{name}: id {result.get('id')!r}, expected {finding!r}: {result}"
                )

        # 1. A valid user skin is healthy.
        (skins / "mine.yaml").write_text(
            "name: mine\ncolors:\n  ui_accent: '#61AFEF'\n", encoding="utf-8"
        )
        expect("valid user skin", run({"display": {"skin": "mine"}}), "healthy")

        # 1b. Upstream accepts a mapping that merely HAS `name`; an empty name loads.
        (skins / "empty-name.yaml").write_text(
            "name: ''\ncolors:\n  ui_accent: '#61AFEF'\n", encoding="utf-8"
        )
        expect("empty name still loads", run({"display": {"skin": "empty-name"}}), "healthy")

        # 2. A colors block with no section at all inherits the default palette.
        (skins / "branding-only.yaml").write_text(
            "name: branding-only\nbranding:\n  agent_name: Mine\n", encoding="utf-8"
        )
        expect("colors omitted", run({"display": {"skin": "branding-only"}}), "healthy")

        # 2b. The TUI parses rgb(), ansi256() and ansi:<name> too (its own diff
        # defaults use rgb()).
        (skins / "func-colors.yaml").write_text(
            "name: func-colors\ncolors:\n  diff_added: 'rgb(200,255,200)'\n"
            "  diff_removed_word: 'ansi256(174)'\n  ui_tool: 'ansi:red'\n",
            encoding="utf-8",
        )
        expect("rgb/ansi256 colors", run({"display": {"skin": "func-colors"}}), "healthy")

        # 2c. An unknown ansi name is not parseable. The renderer clamps rgb
        # channels, ignores rgba alpha, and emits any ansi256 index, so those
        # forms must not be reported.
        (skins / "range.yaml").write_text(
            "name: range\ncolors:\n  ui_accent: 'rgb(300,0,0)'\n  ui_ok: 'ansi256(999)'\n"
            "  ui_tool: 'ansi:chartreuse'\n",
            encoding="utf-8",
        )
        expect(
            "unknown ansi name",
            run({"display": {"skin": "range"}}),
            "broken",
            "DISPLAY_SKIN_INVALID_COLORS",
        )
        (skins / "clamped.yaml").write_text(
            "name: clamped\ncolors:\n  ui_accent: 'rgb(300,0,0)'\n  ui_ok: 'ansi256(999)'\n"
            "  ui_text: '#abc'\n  ui_border: '#ffffff'\n",
            encoding="utf-8",
        )
        expect("renderer-accepted forms", run({"display": {"skin": "clamped"}}), "healthy")
        # The shared parser takes these, but colorize() leaves them uncolored.
        (skins / "dropped.yaml").write_text(
            "name: dropped\ncolors:\n  ui_border: 'ffffff'\n  ui_error: 'rgba(1,2,3,0.5)'\n",
            encoding="utf-8",
        )
        expect(
            "renderer-dropped forms",
            run({"display": {"skin": "dropped"}}),
            "broken",
            "DISPLAY_SKIN_INVALID_COLORS",
        )

        # 2d. Mixed key types are reported, never a TypeError/CHECK_CRASHED.
        (skins / "numeric-key.yaml").write_text(
            "name: numeric-key\ncolors:\n  1: '#ffffff'\n  ui_accent: '#61AFEF'\n",
            encoding="utf-8",
        )
        r = run({"display": {"skin": "numeric-key"}})
        expect("numeric color key", r, "broken", "DISPLAY_SKIN_INVALID_COLORS")
        if "key is not a string" not in " ".join(r.get("detail") or []):
            failures.append(f"numeric color key: detail does not name the bad key: {r}")

        # 2e. A path-like name must never be followed outside the skins dir:
        # the check quotes what it reads, so that would leak another YAML file.
        outside = home / "outside.yaml"
        outside.write_text(
            "name: outside\ncolors:\n  ui_accent: not-a-color\n", encoding="utf-8"
        )
        for name in ("../outside", outside.with_suffix("").as_posix()):
            r = run({"display": {"skin": name}})
            expect(f"path-like name {name!r}", r, "broken", "DISPLAY_SKIN_NAME_INVALID")
            if "not-a-color" in str(r.get("detail")):
                failures.append(f"path-like name {name!r}: read outside skins/: {r}")

        # 2e2. A control character in the name would reach the text renderer.
        r = run({"display": {"skin": "evil\x1b[31m"}})
        expect("control-char name", r, "broken", "DISPLAY_SKIN_NAME_INVALID")

        # 2e3. A missing config.yaml is reported in-process: no `hermes config path`.
        cfgless = Path(td) / "cfgless"
        (cfgless / "skins").mkdir(parents=True)
        real_run_hermes = checks._run_hermes

        def no_subprocess(*args, **kwargs):
            raise AssertionError("display check spawned a subprocess")

        checks._store().pop("config_path", None)
        checks._store().pop("config_data", None)
        checks._display_home = lambda: str(cfgless)
        checks._display_config = orig_display_config
        checks._run_hermes = no_subprocess
        try:
            r = checks.check_display()
            expect("missing config is in-process", r, "unknown", "CONFIG_PATH_UNRESOLVED")
        except AssertionError as exc:
            failures.append(f"missing config: {exc}")
        finally:
            checks._run_hermes = real_run_hermes

        # 2e4. A non-regular config.yaml is rejected without blocking (POSIX).
        if hasattr(os, "mkfifo"):
            import signal

            fifo_home = Path(td) / "fifo-home"
            (fifo_home / "skins").mkdir(parents=True)
            os.mkfifo(fifo_home / "config.yaml")
            checks._store().pop("config_path", None)
            checks._store().pop("config_data", None)
            checks._display_home = lambda: str(fifo_home)
            checks._display_config = orig_display_config

            def _alarm(signum, frame):
                raise AssertionError("display check blocked on a FIFO")

            sigalrm = getattr(signal, "SIGALRM")
            alarm = getattr(signal, "alarm")
            old_handler = signal.signal(sigalrm, _alarm)
            alarm(10)
            try:
                r = checks.check_display()
                expect("fifo config", r, "unknown", "CONFIG_UNREADABLE")
            finally:
                alarm(0)
                signal.signal(sigalrm, old_handler)

        # 2e9. An existing non-regular skin path is not treated as missing.
        (skins / "dir-skin.yaml").mkdir()
        r = run({"display": {"skin": "dir-skin"}})
        if os.name == "nt":
            expect("directory skin", r, "broken", "DISPLAY_SKIN_UNREADABLE")
        else:
            expect("directory skin", r, "unknown", "DISPLAY_SKIN_UNVERIFIED")
        if hasattr(os, "mkfifo"):
            os.mkfifo(skins / "fifo-skin.yaml")
            r = run({"display": {"skin": "fifo-skin"}})
            expect("fifo skin", r, "unknown", "DISPLAY_SKIN_UNVERIFIED")

        # 2e5. An oversized config.yaml is not parsed for the display scope.
        orig_cfg_max = checks._CONFIG_MAX_BYTES
        checks._CONFIG_MAX_BYTES = 32
        try:
            big_home = Path(td) / "big-home"
            (big_home / "skins").mkdir(parents=True)
            (big_home / "config.yaml").write_text(
                "display:\n  skin: default\n" + "#" * 100 + "\n", encoding="utf-8"
            )
            checks._store().pop("config_path", None)
            checks._store().pop("config_data", None)
            checks._display_home = lambda: str(big_home)
            checks._display_config = orig_display_config
            r = checks.check_display()
            expect("oversized config", r, "unknown", "CONFIG_UNREADABLE")

            # 2e5b. The cap counts raw bytes, not newline-normalized text: a
            # CRLF file that grew after the size check is still refused.
            crlf_home = Path(td) / "crlf-home"
            (crlf_home / "skins").mkdir(parents=True)
            (crlf_home / "config.yaml").write_bytes(
                b"display:\r\n  skin: default\r\n#x\r\n#y\r\n"
            )
            real_fstat = checks.os.fstat

            def small_size(fd):
                st = real_fstat(fd)
                return os.stat_result((*tuple(st)[:6], 32, *tuple(st)[7:]))

            checks.os.fstat = small_size
            try:
                checks._display_home = lambda: str(crlf_home)
                checks._display_config = orig_display_config
                r = checks.check_display()
                expect("crlf oversized config", r, "unknown", "CONFIG_UNREADABLE")
            finally:
                checks.os.fstat = real_fstat

            # 2e6. The cached config from _read_config() is still checked against
            # the cap, without reading the file again: the file is removed first,
            # and a fresh read would report CONFIG_PATH_UNRESOLVED.
            orig_cfg_path = checks._hermes_config_path
            checks._store().clear()
            checks._hermes_config_path = lambda: str(big_home / "config.yaml")
            checks._store()["config_path"] = str(big_home / "config.yaml")
            try:
                cfg_path, cfg_data = checks._read_config()
                if cfg_data is None:
                    failures.append(f"oversized config: _read_config did not parse it: {cfg_path}")
                os.remove(big_home / "config.yaml")
                checks._display_home = lambda: str(big_home)
                checks._display_config = orig_display_config
                r = checks.check_display()
                expect("oversized cached config", r, "unknown", "CONFIG_UNREADABLE")
            finally:
                checks._hermes_config_path = orig_cfg_path
                checks._store().clear()
        finally:
            checks._CONFIG_MAX_BYTES = orig_cfg_max

        # 2e7. A merge ladder in config.yaml is cut by the pair budget before
        # construction (22 levels would flatten to 2**22 pairs).
        bomb_home = Path(td) / "bomb-home"
        (bomb_home / "skins").mkdir(parents=True)
        bomb = "display:\n  skin: default\nb0: &b0 {x: value}\n"
        for level in range(1, 23):
            bomb += f"b{level}: &b{level} {{<<: [*b{level - 1}, *b{level - 1}]}}\n"
        (bomb_home / "config.yaml").write_text(bomb, encoding="utf-8")
        orig_cfg_path = checks._hermes_config_path
        try:
            checks._store().clear()
            checks._hermes_config_path = lambda: str(bomb_home / "config.yaml")
            checks._display_home = lambda: str(bomb_home)
            checks._display_config = orig_display_config
            started = time.monotonic()
            r = checks.check_display()
            elapsed = time.monotonic() - started
            expect("merge ladder config", r, "unknown", "CONFIG_UNREADABLE")
            if elapsed > 5:
                failures.append(f"merge ladder config: took {elapsed:.2f}s")

            # The cached config is refused too, and the config check says so
            # without calling the document CONFIG_UNPARSEABLE.
            cfg_path, cfg_data = checks._read_config()
            if cfg_data is not None:
                failures.append(f"merge ladder config: _read_config parsed it: {cfg_path}")
            if not checks._store().get("config_refusal"):
                failures.append("merge ladder config: no refusal recorded")
            checks._store()["config_path"] = str(bomb_home / "config.yaml")
            checks._display_config = orig_display_config
            r = checks.check_display()
            expect("merge ladder cached display", r, "unknown", "CONFIG_UNREADABLE")
            r = checks.check_config_parses()
            expect("merge ladder config check", r, "unknown", "CONFIG_UNREADABLE")
        finally:
            checks._hermes_config_path = orig_cfg_path
            checks._store().clear()

        # 2e7b. A merge that re-enters a mapping while its own merges are
        # being flattened has no finite count: it is refused (PyYAML 6.0.3
        # duplicates the node exponentially). A child merging its parent is
        # finite and must still parse.
        cycle_home = Path(td) / "cycle-home"
        (cycle_home / "skins").mkdir(parents=True)
        (cycle_home / "config.yaml").write_text(
            "display:\n  skin: default\na: &a {x: 1, <<: [*a, *a]}\n",
            encoding="utf-8",
        )
        try:
            checks._store().clear()
            checks._hermes_config_path = lambda: str(cycle_home / "config.yaml")
            checks._display_home = lambda: str(cycle_home)
            checks._display_config = orig_display_config
            r = checks.check_display()
            expect("merge cycle config", r, "unknown", "CONFIG_UNREADABLE")
            r = checks.check_config_parses()
            expect("merge cycle config check", r, "unknown", "CONFIG_UNREADABLE")

            (cycle_home / "config.yaml").write_text(
                "display:\n  skin: default\nextra: &p {child: {<<: *p}}\n",
                encoding="utf-8",
            )
            checks._store().clear()
            checks._hermes_config_path = lambda: str(cycle_home / "config.yaml")
            checks._display_home = lambda: str(cycle_home)
            checks._display_config = orig_display_config
            r = checks.check_display()
            expect("parent-child merge config", r, "healthy")

            # A mapping whose merge source contains an ordinary recursive
            # value is finite: PyYAML does not follow values during flattening.
            (cycle_home / "config.yaml").write_text(
                "display:\n  skin: default\na: &a {<<: {self: *a}}\n",
                encoding="utf-8",
            )
            checks._store().clear()
            checks._hermes_config_path = lambda: str(cycle_home / "config.yaml")
            checks._display_home = lambda: str(cycle_home)
            checks._display_config = orig_display_config
            r = checks.check_display()
            expect("recursive merge value config", r, "healthy")
            if checks._read_config()[1] is None:
                failures.append("recursive merge value config: _read_config refused it")

            # A nested chain of children merging their ancestor doubles the
            # pair count per level: the parent's total must be final before its
            # children are walked. Depth 12 is 12287 pairs (accepted), depth
            # 16 is 196607.
            for depth, expected in ((12, "healthy"), (16, "unknown")):
                nested = ["display:", "  skin: default", "a0: &a0", "  x: 1"]
                for i in range(1, depth + 1):
                    nested.append("  " * i + f"child: &a{i}")
                    nested.append("  " * (i + 1) + f"<<: [*a{i-1}, *a{i-1}]")
                (cycle_home / "config.yaml").write_text(
                    "\n".join(nested) + "\n", encoding="utf-8"
                )
                checks._store().clear()
                checks._hermes_config_path = lambda: str(cycle_home / "config.yaml")
                checks._display_home = lambda: str(cycle_home)
                checks._display_config = orig_display_config
                r = checks.check_display()
                expect(f"nested parent merge depth {depth}", r, expected)

            # A child of a merge source that merges the active caller must see
            # the caller's full total, not 0: depth 12 has aggregate 32755
            # (accepted) and depth 14 has aggregate 131057 (refused).
            for depth, expected in ((12, "healthy"), (14, "unknown")):
                chain = ["display:", "  skin: default", "p: &p", "  <<: &s",
                         "    child: &c0", "      <<: [*p, *p]"]
                for i in range(1, depth + 1):
                    indent = "    " + "  " * i
                    chain.append(indent + f"child: &c{i}")
                    chain.append(indent + f"  <<: [*c{i-1}, *c{i-1}]")
                (cycle_home / "config.yaml").write_text(
                    "\n".join(chain) + "\n", encoding="utf-8"
                )
                checks._store().clear()
                checks._hermes_config_path = lambda: str(cycle_home / "config.yaml")
                checks._display_home = lambda: str(cycle_home)
                checks._display_config = orig_display_config
                r = checks.check_display()
                expect(f"merge source child depth {depth}", r, expected)

            # A DAG of merge sequences is walked once per node: 25 levels would
            # otherwise be 2**25 visits before YAML rejects the merge.
            seq_dag = ["b0: &s0 [1]"]
            for i in range(1, 26):
                seq_dag.append(f"b{i}: &s{i} [*s{i-1}, *s{i-1}]")
            seq_dag.append("a: {<<: *s25}")
            (cycle_home / "config.yaml").write_text(
                "\n".join(seq_dag) + "\n", encoding="utf-8"
            )
            checks._store().clear()
            checks._hermes_config_path = lambda: str(cycle_home / "config.yaml")
            checks._display_home = lambda: str(cycle_home)
            checks._display_config = orig_display_config
            started = time.monotonic()
            r = checks.check_display()
            elapsed = time.monotonic() - started
            expect("merge sequence dag config", r, "unknown", "CONFIG_UNREADABLE")
            if elapsed > 5:
                failures.append(f"merge sequence dag config: took {elapsed:.2f}s")
        finally:
            checks._hermes_config_path = orig_cfg_path
            checks._store().clear()

        # 2e8. A UTF-16 config.yaml is unreadable: Hermes opens it as UTF-8.
        utf16_home = Path(td) / "utf16-home"
        (utf16_home / "skins").mkdir(parents=True)
        (utf16_home / "config.yaml").write_text("display:\n  skin: default\n", encoding="utf-16")
        try:
            checks._store().clear()
            checks._hermes_config_path = lambda: str(utf16_home / "config.yaml")
            checks._store()["config_path"] = str(utf16_home / "config.yaml")
            cfg_path, cfg_data = checks._read_config()
            if cfg_data is not None:
                failures.append(f"utf-16 config: _read_config parsed it: {cfg_path}")
            checks._display_home = lambda: str(utf16_home)
            checks._display_config = orig_display_config
            r = checks.check_display()
            expect("utf-16 config", r, "unknown", "CONFIG_UNREADABLE")
        finally:
            checks._hermes_config_path = orig_cfg_path
            checks._store().clear()

        # 3. Non-hex colors are flagged, and every offender is named.
        (skins / "bad.yaml").write_text(
            "name: bad\ncolors:\n  ui_accent: red\n  banner_text: '#12345'\n",
            encoding="utf-8",
        )
        r = run({"display": {"skin": "bad"}})
        expect("invalid colors", r, "broken", "DISPLAY_SKIN_INVALID_COLORS")
        detail = " ".join(r.get("detail") or [])
        for key in ("ui_accent", "banner_text"):
            if key not in detail:
                failures.append(f"invalid colors: detail missing {key!r}: {detail}")

        # 3b. An invalid value in a paired overlay is consumed by the TUI too.
        (skins / "overlay.yaml").write_text(
            "name: overlay\ncolors:\n  ui_accent: '#61AFEF'\n"
            "light_colors:\n  ui_accent: not-a-color\n",
            encoding="utf-8",
        )
        r = run({"display": {"skin": "overlay"}})
        expect("invalid overlay color", r, "broken", "DISPLAY_SKIN_INVALID_COLORS")
        if "light_colors.ui_accent" not in " ".join(r.get("detail") or []):
            failures.append(f"invalid overlay color: detail does not name the overlay key: {r}")

        # 3b2. A nested sequence alias must not expand when its value is described:
        # repr() of a shared anchor expands once per reference (billion laughs).
        alias_lines = [
            "name: alias-bomb",
            "colors:",
            "  ui_accent: &a0 [x, x, x, x, x, x, x, x, x, x]",
        ]
        for i in range(1, 10):
            refs = ", ".join([f"*a{i - 1}"] * 10)
            alias_lines.append(f"  ui_k{i}: &a{i} [{refs}]")
        (skins / "alias-bomb.yaml").write_text("\n".join(alias_lines) + "\n", encoding="utf-8")
        r = run({"display": {"skin": "alias-bomb"}})
        expect("alias bomb colors", r, "broken", "DISPLAY_SKIN_INVALID_COLORS")
        if "ui_accent=<list>" not in " ".join(r.get("detail") or []):
            failures.append(f"alias bomb: value not described by type: {r}")

        # 3b4. A binary (non-string) key must not inflate the diagnostic.
        big_b64 = "QUJD" * 200
        (skins / "binary-key.yaml").write_text(
            f"name: binary-key\ncolors:\n  !!binary {big_b64}: '#61AFEF'\n", encoding="utf-8"
        )
        r = run({"display": {"skin": "binary-key"}})
        expect("binary key", r, "broken", "DISPLAY_SKIN_INVALID_COLORS")
        longest = max((len(d) for d in (r.get("detail") or [""])), default=0)
        if longest > 200:
            failures.append(f"binary key: diagnostic not bounded ({longest} chars): {r}")

        # 3b5. An oversized skin is reported unverified before it is read or composed.
        orig_max = checks._SKIN_MAX_BYTES
        checks._SKIN_MAX_BYTES = 256
        orig_fdopen = os.fdopen
        reads = []

        class _RecordingHandle:
            def __init__(self, handle):
                self._handle = handle

            def read(self, size=-1):
                reads.append(size)
                return self._handle.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._handle.close()
                return False

        def _recording_fdopen(fd, mode="r", *args, **kwargs):
            return _RecordingHandle(orig_fdopen(fd, mode, *args, **kwargs))

        setattr(os, "fdopen", _recording_fdopen)
        try:
            (skins / "oversized.yaml").write_text(
                "name: oversized\ncolors:\n  ui_accent: '#61AFEF'\n" + "#" * 400 + "\n",
                encoding="utf-8",
            )
            r = run({"display": {"skin": "oversized"}})
            expect("oversized skin", r, "unknown", "DISPLAY_SKIN_UNVERIFIED")
            if not reads or any(s < 0 or s > checks._SKIN_MAX_BYTES + 1 for s in reads):
                failures.append(f"oversized skin: read not bounded: {reads}")
        finally:
            setattr(os, "fdopen", orig_fdopen)
            checks._SKIN_MAX_BYTES = orig_max

        # 3b6. A long scalar is rejected before the color regexes scan it.
        (skins / "long-color.yaml").write_text(
            "name: long-color\ncolors:\n  ui_accent: \"rgb(" + "1" * 1000 + ")\"\n",
            encoding="utf-8",
        )
        r = run({"display": {"skin": "long-color"}})
        expect("long color value", r, "broken", "DISPLAY_SKIN_INVALID_COLORS")
        if max((len(d) for d in (r.get("detail") or [""])), default=0) > 200:
            failures.append(f"long color value: diagnostic not bounded: {r}")

        # 3b7. The renderer's digit runs are unbounded: a long but valid ansi256
        # is not a finding (the regex itself stays linear).
        (skins / "long-valid.yaml").write_text(
            "name: long-valid\ncolors:\n  ui_accent: \"ansi256(" + "0" * 25 + ")\"\n",
            encoding="utf-8",
        )
        r = run({"display": {"skin": "long-valid"}})
        expect("long valid color", r, "healthy")

        # 3b3. The whitespace set is JavaScript's: U+0085 is not whitespace in
        # JS, U+FEFF is.
        ws_skin = (
            "name: js-ws\n"
            "colors:\n"
            '  ui_accent: "rgb(\\N1,2,3)"\n'
            '  banner_text: "rgb(\\uFEFF1,2,3)"\n'
        )
        (skins / "js-ws.yaml").write_text(ws_skin, encoding="utf-8")
        r = run({"display": {"skin": "js-ws"}})
        expect("js whitespace", r, "broken", "DISPLAY_SKIN_INVALID_COLORS")
        ws_detail = " ".join(r.get("detail") or [])
        if "ui_accent" not in ws_detail or "banner_text" in ws_detail:
            failures.append(f"js whitespace: wrong offenders: {r}")

        # 3c. Upstream's ruamel parser rejects duplicate keys (PyYAML keeps the
        # last one), so this skin falls back to default upstream.
        (skins / "dup.yaml").write_text(
            "name: dup\nname: dup\ncolors:\n  ui_accent: '#61AFEF'\n", encoding="utf-8"
        )
        expect("duplicate keys", run({"display": {"skin": "dup"}}), "broken", "DISPLAY_SKIN_UNREADABLE")

        # 3d. YAML merge keys are valid (and may repeat); only explicit keys collide.
        (skins / "merged.yaml").write_text(
            "base: &p\n  ui_accent: '#61AFEF'\nname: merged\ncolors:\n  <<: *p\n  ui_ok: '#123456'\n",
            encoding="utf-8",
        )
        expect("merge keys", run({"display": {"skin": "merged"}}), "healthy")

        # 3e. A second `<<` in one mapping is rejected upstream, while a shared
        # anchor must not be re-scanned after merge expansion mutated it.
        (skins / "two-merges.yaml").write_text(
            "name: two-merges\ncolors:\n  <<: {ui_accent: '#61AFEF'}\n  <<: {ui_ok: '#123456'}\n",
            encoding="utf-8",
        )
        expect("repeated merge key", run({"display": {"skin": "two-merges"}}), "broken", "DISPLAY_SKIN_UNREADABLE")
        (skins / "shared-anchor.yaml").write_text(
            "name: shared\ncolors:\n  <<: &p\n    <<: {ui_accent: '#61AFEF'}\n    ui_accent: '#123456'\nextra: *p\n",
            encoding="utf-8",
        )
        expect("shared merge anchor", run({"display": {"skin": "shared-anchor"}}), "healthy")
        (skins / "bool-keys.yaml").write_text(
            "name: bool-keys\ncolors:\n  yes: '#123456'\n  true: '#654321'\n", encoding="utf-8"
        )
        expect("yaml-1.1 bool key collision", run({"display": {"skin": "bool-keys"}}), "broken", "DISPLAY_SKIN_UNREADABLE")

        # 3f. Aliases under the size bound stay healthy.
        (skins / "aliases.yaml").write_text(
            "name: aliases\ncolors:\n  ui_accent: &a '#61AFEF'\n"
            "e1: &e1 [*a, *a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
            "e2: &e2 [*e1, *e1, *e1, *e1, *e1, *e1, *e1, *e1, *e1, *e1]\n"
            "e3: &e3 [*e2, *e2, *e2, *e2, *e2, *e2, *e2, *e2, *e2, *e2]\n"
            "e4: [*e3, *e3, *e3, *e3, *e3, *e3, *e3, *e3, *e3, *e3]\n",
            encoding="utf-8",
        )
        expect("alias-heavy skin", run({"display": {"skin": "aliases"}}), "healthy")

        # 3g. Non-ASCII digits satisfy Python's \d but not the renderer's.
        (skins / "unicode-digits.yaml").write_text(
            "name: unicode\ncolors:\n  ui_accent: 'rgb(\u0661,\u0662,\u0663)'\n  ui_ok: 'ansi256(\u0663)'\n",
            encoding="utf-8",
        )
        expect(
            "non-ASCII digits",
            run({"display": {"skin": "unicode-digits"}}),
            "broken",
            "DISPLAY_SKIN_INVALID_COLORS",
        )

        # 3h. A merge ladder still expands exponentially at load time (sequence
        # aliases do not: the loader constructs each node once).
        bomb = ["name: bomb", "colors:", "  ui_accent: '#61AFEF'", "b0: &b0 {ui_ok: '#123456'}"]
        for i in range(1, 21):
            bomb.append(f"b{i}: &b{i} {{<<: [*b{i-1}, *b{i-1}]}}")
        (skins / "bomb.yaml").write_text("\n".join(bomb) + "\n", encoding="utf-8")
        expect("merge ladder", run({"display": {"skin": "bomb"}}), "unknown", "DISPLAY_SKIN_UNVERIFIED")

        # 3h2. A merge ladder in a complex KEY position is counted too: PyYAML
        # constructs the key before rejecting it as unhashable.
        key_bomb = ["name: key-bomb", "colors:", "  ui_accent: '#61AFEF'"]
        key_bomb.append("&k0 {x: value}: 1")
        for i in range(1, 21):
            key_bomb.append(f"&k{i} {{<<: [*k{i-1}, *k{i-1}]}}: 1")
        (skins / "key-bomb.yaml").write_text("\n".join(key_bomb) + "\n", encoding="utf-8")
        expect("merge ladder key", run({"display": {"skin": "key-bomb"}}), "unknown", "DISPLAY_SKIN_UNVERIFIED")

        # 3h3. A merge that re-enters a mapping while its own merges are being
        # flattened is refused, not cached as a partial count; a child merging
        # its parent is finite and stays healthy.
        (skins / "cycle.yaml").write_text(
            "name: self-merge\ncolors:\n  ui_accent: '#61AFEF'\n"
            "a: &a {x: 1, <<: [*a, *a]}\n",
            encoding="utf-8",
        )
        expect("merge cycle skin", run({"display": {"skin": "cycle"}}), "unknown", "DISPLAY_SKIN_UNVERIFIED")
        (skins / "parent-merge.yaml").write_text(
            "name: parent-merge\ncolors:\n  ui_accent: '#61AFEF'\n"
            "extra: &p {child: {<<: *p}}\n",
            encoding="utf-8",
        )
        expect("parent-child merge skin", run({"display": {"skin": "parent-merge"}}), "healthy")
        (skins / "recursive-merge.yaml").write_text(
            "name: recursive-merge\ncolors:\n  ui_accent: '#61AFEF'\n"
            "a: &a {<<: {self: *a}}\n",
            encoding="utf-8",
        )
        expect("recursive merge skin", run({"display": {"skin": "recursive-merge"}}), "healthy")

        # 3i. A recursive anchor loads upstream; it must not be a crash.
        (skins / "cyclic.yaml").write_text(
            "name: cyclic\nextra: &x {self: *x}\n", encoding="utf-8"
        )
        expect("recursive anchor", run({"display": {"skin": "cyclic"}}), "healthy")

        # 3j. A link is followed inside skins/, never out of it: the report
        # quotes what it reads, so an outside target must not leak content.
        outside = Path(td) / "outside.yaml"
        outside.write_text("name: outside\ncolors:\n  ui_accent: 'outside-secret'\n", encoding="utf-8")
        escaping = skins / "escaping.yaml"
        inside = skins / "inner.yaml"
        try:
            escaping.symlink_to(outside)
            inside.symlink_to(skins / "mine.yaml")
        except OSError:
            pass  # Windows without symlink privilege
        else:
            leaked = run({"display": {"skin": "escaping"}})
            expect("escaping link", leaked, "unknown", "DISPLAY_SKIN_UNVERIFIED")
            if "outside-secret" in str(leaked):
                failures.append("escaping link: outside content leaked into the report")
            if "outside.yaml" in str(leaked):
                failures.append("escaping link: outside target path leaked into the report")
            expect(
                "inside link is not followed",
                run({"display": {"skin": "inner"}}),
                "unknown",
                "DISPLAY_SKIN_UNVERIFIED",
            )

        # 3j4. The open itself refuses a link (the swap-after-check race): POSIX
        # maps O_NOFOLLOW's ELOOP to a link; Windows opens the reparse point
        # with FILE_FLAG_OPEN_REPARSE_POINT and never follows it.
        fd, is_link = checks._open_skin_fd(str(skins / "mine.yaml"))
        if fd is None or is_link:
            failures.append(f"open_skin_fd regular: fd={fd} is_link={is_link}")
        else:
            os.close(fd)
        direct_link = Path(td) / "direct-link.yaml"
        try:
            direct_link.symlink_to(outside)
        except OSError:
            pass  # Windows without symlink privilege
        else:
            fd, is_link = checks._open_skin_fd(str(direct_link))
            if fd is not None:
                os.close(fd)
            if not is_link:
                failures.append("open_skin_fd followed a symlink")

        # 3j5. A skin that vanishes between the path check and the open is
        # unverified, not broken; other open failures stay unreadable.
        orig_open_skin = checks._open_skin_fd

        def _raise(exc):
            def _raiser(path):
                raise exc

            return _raiser

        checks._open_skin_fd = _raise(FileNotFoundError(2, "gone"))
        try:
            expect(
                "vanished skin",
                run({"display": {"skin": "mine"}}),
                "unknown",
                "DISPLAY_SKIN_UNVERIFIED",
            )
            checks._open_skin_fd = _raise(NotADirectoryError(20, "not a dir"))
            expect(
                "replaced directory skin",
                run({"display": {"skin": "mine"}}),
                "unknown",
                "DISPLAY_SKIN_UNVERIFIED",
            )
            checks._open_skin_fd = _raise(PermissionError(13, "denied"))
            expect(
                "denied skin",
                run({"display": {"skin": "mine"}}),
                "broken",
                "DISPLAY_SKIN_UNREADABLE",
            )
        finally:
            checks._open_skin_fd = orig_open_skin

        # 3j2. A directory link inside skins/ must not carry the read outside.
        outside_dir = Path(td) / "outside-dir"
        outside_dir.mkdir()
        (outside_dir / "secret.yaml").write_text(
            "name: secret\ncolors:\n  ui_accent: 'outside-dir-secret'\n", encoding="utf-8"
        )
        try:
            (skins / "subdir").symlink_to(outside_dir, target_is_directory=True)
            (skins / "through-dir.yaml").symlink_to(skins / "subdir" / "secret.yaml")
        except OSError:
            pass  # no directory symlink privilege
        else:
            via_dir = run({"display": {"skin": "through-dir"}})
            expect("directory link escape", via_dir, "unknown", "DISPLAY_SKIN_UNVERIFIED")
            if "outside-dir-secret" in str(via_dir):
                failures.append("directory link escape: outside content leaked into the report")

        # 3j3. A skins directory that resolves outside the home is not read.
        home2 = Path(td) / "home2"
        home2.mkdir()
        try:
            (home2 / "skins").symlink_to(outside_dir, target_is_directory=True)
        except OSError:
            pass  # no directory symlink privilege
        else:
            via_dirlink = run({"display": {"skin": "secret"}}, home_dir=home2)
            expect("skins dir outside home", via_dirlink, "unknown", "DISPLAY_SKIN_UNVERIFIED")
            if "outside-dir-secret" in str(via_dirlink):
                failures.append("skins dir outside home: outside content leaked into the report")

        # 3k. An empty document is unreadable - and must not crash the check.
        (skins / "empty.yaml").write_text("", encoding="utf-8")
        expect("empty document", run({"display": {"skin": "empty"}}), "broken", "DISPLAY_SKIN_UNREADABLE")

        # 4. An unparseable skin falls back upstream; it must be broken here.
        (skins / "broken.yaml").write_text("name: [unclosed\n", encoding="utf-8")
        expect(
            "unparseable skin",
            run({"display": {"skin": "broken"}}),
            "broken",
            "DISPLAY_SKIN_UNREADABLE",
        )

        # 5. The loader requires a `name`; a file without one is silently ignored.
        (skins / "noname.yaml").write_text(
            "colors:\n  ui_accent: '#61AFEF'\n", encoding="utf-8"
        )
        expect(
            "missing name",
            run({"display": {"skin": "noname"}}),
            "broken",
            "DISPLAY_SKIN_UNREADABLE",
        )

        # 6. A name that is neither a user file nor a built-in is a silent fallback.
        r = run({"display": {"skin": "typo"}})
        expect("missing skin", r, "broken", "DISPLAY_SKIN_MISSING")
        if "slate" not in (r.get("detail") or ""):
            failures.append(f"missing skin: detail does not list available skins: {r}")

        # 7. Without the skin engine the answer is unknown, never a guessed verdict.
        expect(
            "engine unavailable",
            run({"display": {"skin": "typo"}}, builtin=None),
            "unknown",
            "DISPLAY_SKIN_UNVERIFIED",
        )

        # 8. `default` always exists, even with no skins directory entry.
        expect("default skin", run({"display": {}}), "healthy")

        # 9. An unreadable config is unknown, not healthy.
        expect("config unreadable", run(None), "unknown", "CONFIG_UNREADABLE")

    if failures:
        print("display check regression FAILED:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    print("OK: display check regression")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
