"""Deterministic, read-only health checks.

Every check returns an envelope:

    {"status": "healthy" | "informational" | "broken" | "unknown",
     "reason": str, "detail": ...}

- `healthy`       — nothing to act on.
- `informational` — intentional/expected state worth a glance (e.g. a plugin
  discovered but not opted in). Not a failure.
- `broken`        — something that will cause real breakage.
- `unknown`       — could not determine (path/env unavailable).

Checks are read-only by design: they resolve paths, read files, parse them, and
shell out to `hermes ... doctor`-style commands. They never mutate config,
enable/disable anything, or auto-fix.

The default hooks check is in-process (`check_hooks_readonly()`): it inspects
configuration, consent state and the exec bit without running anything. The
deep variant (`--deep`, `check_hooks()`) runs `hermes hooks doctor`, which
executes every approved shell hook once with a synthetic payload — that is
what verifies a hook actually runs. It is opt-in precisely because it is not
side-effect free; proactive runs (session start/end) always stay in-process.
"""

import collections
import contextvars
import datetime
import importlib
import io
import json
import math
import os
import pathlib
import re
import stat
import subprocess
import sys
import time
from bisect import bisect_right
from contextlib import suppress

import yaml

from . import constants

HERMES_EXE = "hermes.exe" if sys.platform == "win32" else "hermes"

# `_run` reports a missing binary as -127, not 127, and a candidate that exists
# but cannot be launched as -126. These mean "this candidate is unusable", not
# "Hermes said no", so they alone justify trying the next one. -1 stays out: it is
# the generic unexpected failure, where we cannot tell a launch problem from a
# real one, so it is reported rather than silently retried elsewhere.
_NOT_EXECUTABLE = (-127, -126, 126, 127)

# A subprocess that outlives its budget. Deliberately outside
# _NOT_EXECUTABLE: a hang says nothing about which install is ours, so it
# must not fall through to another install's answers — it is reported
# distinctly so callers can name the cause instead of guessing from a repr.
_TIMEOUT = -124

# Wall-clock budget for the two `hermes` subcommands the checks shell out to.
#
# These are per-CALL deadlines, not per-candidate budgets: `_run_hermes` may
# try more than one entry point before one answers, and the remaining time is
# divided among the remaining candidates. The floor has to clear a cold
# `hermes` start on a loaded host. Measured on a macOS 12.7 install where `hermes
# config path` took 12-25 s across runs, so a 15 s budget made every check
# report "cannot resolve $HERMES_HOME" through no fault of the install - the
# answer arrived a few seconds after the deadline. `config path` pays full
# interpreter start plus config load; `hooks doctor` runs the same boot path
# and enumerates hooks, so it gets the larger budget rather than the 30 s that
# left it close to the edge.
_CONFIG_PATH_TIMEOUT = 60
_HOOKS_DOCTOR_TIMEOUT = 90

# A real config.yaml is a few KB; the display scope's own config read stops at
# this size so a standalone `hermes guide display` stays bounded. The shared
# `_read_config()` is NOT capped: its consumers (dashboard, memory) act on the
# parsed values and a refused parse would silently change their verdicts.
_CONFIG_MAX_BYTES = 1024 * 1024
# A merge ladder in YAML grows the flattened pair count exponentially; a real
# config flattens to a few hundred pairs.
_CONFIG_MAX_PAIRS = 100_000

# Errno values that mean "this path cannot be launched here", mirroring
# _NOT_EXECUTABLE on the exception path. Anything outside this set is host or
# process state (out of memory, fd exhaustion, interrupted, timed out), not a
# verdict on the candidate, so it must NOT trigger a fallback to another install.
#
# ENOEXEC   wrong binary format, e.g. a console script whose shebang cannot resolve
# ELOOP     symlink cycle
# ENAMETOOLONG / ETXTBSY / E2BIG   path or argument too long, text file busy
# EACCES / EPERM   present but not executable
# EISDIR    the candidate is a directory
# ENOTDIR   a component of the candidate path is a regular file (stale layout)
# EFAULT    bad address; EINVAL   invalid argument, e.g. exec of a directory
# ENODEV    the backing device disappeared
import errno as _errno

_CANDIDATE_UNUSABLE_ERRNOS = frozenset({
    _errno.ENOEXEC,
    _errno.ELOOP,
    _errno.ENAMETOOLONG,
    _errno.ETXTBSY,
    _errno.E2BIG,
    _errno.EACCES,
    _errno.EPERM,
    _errno.EISDIR,
    _errno.ENOTDIR,
    _errno.EFAULT,
    _errno.EINVAL,
    _errno.ENODEV,
})


def _run(cmd, timeout=20):
    """Run a subprocess; return (returncode, stdout, stderr) as separate strings."""
    try:
        out = subprocess.run(  # nosec B607
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, check=False,
        )
        return out.returncode, out.stdout or "", out.stderr or ""
    except FileNotFoundError:
        return -127, "", f"{cmd[0]}: command not found on PATH"
    except PermissionError as exc:
        # The file exists but cannot be executed (EACCES/EPERM). That makes this
        # candidate unusable, not the install broken, so it must be reported as
        # such or the next candidate is never tried.
        return -126, "", f"{cmd[0]}: permission denied ({exc.errno})"
    except OSError as exc:
        # Only errnos that mean THIS FILE cannot be launched qualify. Host-level
        # pressure (ENOMEM, EMFILE, ENFILE, EAGAIN, ENOBUFS, EINTR) says nothing
        # about the candidate: treating those as "unusable" would fall through to
        # another install and report ITS config and hooks state as ours, which is
        # exactly the misreport this resolver exists to prevent.
        if exc.errno in _CANDIDATE_UNUSABLE_ERRNOS:
            return -126, "", f"{cmd[0]}: cannot execute ({exc.errno}): {exc.strerror}"
        return -1, "", repr(exc)
    except subprocess.TimeoutExpired:
        return _TIMEOUT, "", f"{cmd[0]}: timed out after {timeout}s"
    except Exception as exc:  # nosec B110
        return -1, "", repr(exc)


def _path_hermes_executables():
    """Every `hermes` on `PATH`, in search order, deduplicated.

    `shutil.which` returns only the FIRST match, so a resolver that stops there
    cannot fall through when that one entry point is present but unusable - a
    pip console script whose trampoline needs a utility this host lacks (macOS
    before 13 has no `realpath(1)`) exits 126 and the check answers for no
    install even though a working `hermes` sits further down `PATH`. Walking
    the whole `PATH` is what makes the fall-through contract meaningful.
    """
    found: list[str] = []
    seen = set()
    # An UNSET PATH and an explicitly EMPTY one are different states. Unset
    # means "use the system default", so search os.defpath -- which is what
    # shutil.which does. Empty means one empty component, i.e. the current
    # directory, and must NOT gain the default directories. Reading the
    # variable with a "" default conflates them and searches only `.`.
    raw_path = os.environ.get("PATH")
    search = os.defpath if raw_path is None else raw_path
    for directory in search.split(os.pathsep):
        # An EMPTY PATH component means the current directory in POSIX (and the
        # equivalent Windows behaviour), so `PATH=:/usr/bin` searches `./`. Map it
        # to os.curdir, as shutil.which does; dropping empty components instead
        # makes a PATH-only install in the working directory undiscoverable.
        candidate = os.path.join(directory or os.curdir, HERMES_EXE)
        if not os.path.isfile(candidate):
            continue
        # Dedupe on the RESOLVED target, not the abspath: abspath only
        # normalises `.`/`..` and leaves symlinks intact, so two PATH entries
        # that symlink to one hermes both survive and the same binary is
        # launched -- and waited on -- twice. realpath() collapses them.
        # Store the resolved path, not PATH's spelling. A relative candidate
        # (the empty-component `./hermes` case) would otherwise be resolved
        # against whatever cwd the CALLER has by launch time, not the cwd it
        # was discovered from -- so it is stored absolute, and dedup keys off
        # the same value.
        resolved = os.path.realpath(candidate)
        if resolved in seen:
            continue
        seen.add(resolved)
        found.append(resolved)
    return found


def _hermes_candidates():
    """Candidate `hermes` executables, most authoritative first.

    The install executing this check is the one whose answers are true, so its
    own entry point (beside `sys.executable`) outranks whatever `PATH` happens
    to resolve. A second install earlier on `PATH` must not answer for us.

    After that sibling, EVERY `hermes` on `PATH` is a candidate in search order.
    One unusable entry point must not exhaust the list: the resolver's own
    contract is "the most authoritative executable that works", and it can only
    keep that promise if a working install is reachable after a broken one.
    """
    bindir = os.path.dirname(os.path.abspath(sys.executable))
    sibling = os.path.join(bindir, HERMES_EXE) if bindir else None
    ordered = [sibling]
    ordered.extend(_path_hermes_executables())
    # Dedupe on the resolved target (mirroring _path_hermes_executables):
    # the sibling spelling bypasses that dedup, so a symlinked sibling
    # would otherwise survive beside its PATH twin and boot twice.
    seen = set()
    unique = []
    for path in ordered:
        if not path or not os.path.exists(path):
            continue
        resolved = os.path.realpath(path)
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(path)
    return unique


def _run_hermes(args, timeout=20):
    """Run `hermes <args>` against the most authoritative executable that works.

    Falls through candidates only on `_NOT_EXECUTABLE` (missing, or present but
    not launchable); any other non-zero return is Hermes' own answer and is
    reported as-is, so a real failure is never retried against a different
    install until it looks green.

    *timeout* is a deadline, not a per-attempt budget: the remaining time is
    divided among the remaining candidates so the total wall-clock never
    exceeds *timeout*. A candidate that hangs raises TimeoutExpired (not an
    OSError), so it is NOT in _NOT_EXECUTABLE and does not fall through —
    falling through would answer from a different install than the one that
    hung. Each attempt receives a fair share of the remaining time (minimum
    10s, so a slow-but-working candidate on a loaded host is not starved by
    the floor), keeping the fallback reachable without starving early
    candidates.
    """
    if _FAST_MODE.get():
        return -1, "", "fast mode: subprocess skipped (no `hermes` launch)"
    candidates = _hermes_candidates()
    if not candidates:
        return -127, "", f"{HERMES_EXE}: not found beside this interpreter or on PATH"
    deadline = time.monotonic() + timeout
    rc, stdout, stderr = -127, "", ""
    for index, exe in enumerate(candidates):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        left = len(candidates) - index
        attempt = min(remaining, max(10.0, remaining / left))
        rc, stdout, stderr = _run([exe, *args], timeout=attempt)
        if rc not in _NOT_EXECUTABLE:
            return rc, stdout, stderr
    return rc, stdout, stderr


# Per-run memoization. Each run_all() gets its own store (cleared at start)
# so overlapping runs in different threads/contexts never see each other's
# resolutions: a concurrent normal run cannot clear a fast run's seeded
# config path, and memoization still happens exactly once per check within
# one run. A ContextVar holding None default (never a shared dict — a mutable
# default would be one store for every context); _store() materializes it.
_cache: contextvars.ContextVar[dict | None] = contextvars.ContextVar("_cache", default=None)


def _store() -> dict:
    """The memoization dict for this run_all() invocation's context."""
    store = _cache.get()
    if store is None:
        store = {}
        _cache.set(store)
    return store

# Fast-mode switch for run_all(fast=True): _run_hermes short-circuits instead
# of starting a subprocess, so a degraded host (minutes per launch while
# Hermes retries failed update completion) still gets a bounded, honest
# report. A ContextVar (not a process global): overlapping runs in different
# threads/contexts keep their own mode, so a concurrent normal run can neither
# clear a fast run's suppression nor inherit it. run_all sets and resets it
# via token, so the value never leaks past the call.
_FAST_MODE: contextvars.ContextVar[bool] = contextvars.ContextVar("_FAST_MODE", default=False)


def _hermes_home_from_library():
    """Derive $HERMES_HOME from ``hermes_constants`` — no subprocess.

    The plugin runs inside Hermes, so ``hermes_constants`` is importable and
    ``get_hermes_home()`` returns the same path ``hermes config path`` would.
    This eliminates the ``config path`` subprocess (~8-25 s) in the common case.
    Returns None when the import fails (e.g. outside a live Hermes process).
    """
    try:
        from hermes_constants import get_hermes_home  # type: ignore[import-not-found]

        home = get_hermes_home()
        if home and os.path.isdir(home):
            return home
    except Exception:
        return None
    return None


def _hermes_config_path():
    store = _store()
    if "config_path" not in store:
        # Fast path: construct from library-derived home (no subprocess)
        home = _hermes_home_from_library()
        if home:
            config = os.path.join(home, constants.CONFIG_FILENAME)
            if os.path.isfile(config):
                store["config_path"] = config
                return store["config_path"]
        # Slow path: fall back to `hermes config path` subprocess
        rc, stdout, _ = _run_hermes(list(constants.CLI_CONFIG_PATH_ARGV), timeout=_CONFIG_PATH_TIMEOUT)
        lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
        # Use stdout only (never stderr) — the path is printed to stdout.
        store["config_path"] = lines[-1] if rc == 0 and lines else None
    return store["config_path"]


def _hermes_home():
    """Resolve $HERMES_HOME, preferring the library (fast) over the CLI (slow)."""
    # Fast path: derive from hermes_constants (no subprocess)
    home = _hermes_home_from_library()
    if home:
        return home
    # Slow path: fall back to `hermes config path` subprocess
    path = _hermes_config_path()
    return os.path.dirname(path) if path else None


def _open_regular(path):
    """An O_NONBLOCK descriptor for a regular file, or None.

    O_NONBLOCK keeps a FIFO swapped in for the file from blocking the open,
    and S_ISREG then rejects anything that is not a regular file. A symlink to
    a regular file is followed (config.yaml is often a dotfile symlink).
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
    except OSError:
        regular = False
    if not regular:
        os.close(fd)
        return None
    return fd


def _parse_config(stream):
    """(mapping, refusal) for a YAML document given as text or a text stream.

    `refusal` names why the merge-expanded pair budget stopped the parse;
    malformed or non-mapping documents return (None, None). The budget is
    counted on the composed tree before any construction, so a merge ladder
    cannot multiply the load. The document is parsed once: construction reuses
    the composed node tree instead of loading the text again.
    """
    try:
        root = yaml.compose(stream)
        if root is None:
            return None, None
        sizes: dict[int, int] = {}
        budget = [0, 0]  # [largest mapping, sum of every mapping]
        _flattened_pairs(root, sizes, budget)
        if budget[0] > _CONFIG_MAX_PAIRS or budget[1] > _CONFIG_MAX_PAIRS:
            return None, f"merge expansion exceeds {_CONFIG_MAX_PAIRS} pairs"
        loader = yaml.SafeLoader("")
        try:
            loaded = loader.construct_document(root)
        finally:
            loader.dispose()
    except Exception:
        return None, None
    return (loaded if isinstance(loaded, dict) else None), None


def _read_config_source(path, limit=None):
    """(mapping, refusal, byte_size) for a regular config file.

    Opens with O_NONBLOCK and requires a regular file, then streams the text
    into PyYAML, so no separate decoded copy of the document is held. With
    `limit`, a file whose UTF-8 size exceeds it is reported as (None, None,
    size). The merge-expanded pair budget is checked before construction.
    """
    fd = _open_regular(path)
    if fd is None:
        return None, None, 0
    try:
        size = os.fstat(fd).st_size
    except OSError:
        os.close(fd)
        return None, None, 0
    try:
        handle = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None, None, size
    try:
        with handle:
            if limit is not None and size > limit:
                return None, None, size
            if limit is not None:
                # Raw bytes, not decoded characters: text-mode newline
                # normalization would shrink a CRLF file below its real size.
                raw = handle.read(limit + 1)
                if len(raw) > limit:
                    return None, None, size
                data, refusal = _parse_config(raw.decode("utf-8"))
            else:
                with io.TextIOWrapper(handle, encoding="utf-8") as text_handle:
                    data, refusal = _parse_config(text_handle)
                    # Record what was consumed, not the size sampled before
                    # reading: a writer can grow the file during the parse.
                    with suppress(OSError):
                        size = max(size, text_handle.tell())
    except (OSError, UnicodeDecodeError):
        return None, None, size
    return data, refusal, size


def _read_config():
    """Return (path, data) for the active config; data is None on parse failure.

    A document refused by the merge-expanded pair budget also leaves data None
    and stores the reason in `config_refusal`, so consumers can tell it apart
    from malformed YAML.
    """
    path = _hermes_config_path()
    if not path:
        return None, None
    store = _store()
    if "config_data" not in store:
        data, refusal, size = _read_config_source(path)
        # Recorded so the display scope can apply its own byte cap to a config
        # that another check already parsed.
        store["config_bytes"] = size
        store["config_data"] = data
        store["config_refusal"] = refusal
    return path, store["config_data"]


def frontmatter(path):
    """Extract the frontmatter mapping from a SKILL.md.

    Mirrors Hermes' ``parse_frontmatter``: returns ``{}`` for no-fence input
    (the loader registers such skills under their directory name), and ``None``
    only for a non-mapping frontmatter block (list/scalar root) so callers
    never call ``.get()`` on an unusable value.
    """
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            text = f.read()
    except Exception:
        return None
    if not text.startswith("---"):
        return {}
    # Upstream closes the fence on a LINE-anchored ``\n---\s*\n``
    # (agent/skill_utils.py::parse_frontmatter), not on the first ``---``
    # substring: a quoted value containing ``---`` must not truncate the block.
    end_match = re.search(r"\n---\s*\n", text[3:])
    if not end_match:
        return {}
    yaml_text = text[3 : end_match.start() + 3]
    try:
        # PyYAML's SafeLoader is pure Python; the C loader is materially
        # faster across a large skills tree and is still a safe loader.
        fm = yaml.load(  # nosec B506 - CSafeLoader/SafeLoader are safe loaders
            yaml_text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)
        )
    except Exception:
        # Mirror Hermes' parse_frontmatter fallback: recover key:value lines
        # from malformed YAML so a recoverable `name:` is not lost.
        fm = {}
        for line in yaml_text.strip().split("\n"):
            if ":" in line:
                key, value = line.split(":", 1)
                fm[key.strip()] = value.strip()
    return fm if isinstance(fm, dict) else None


def _plugin_skill_names():
    """Names shipped by this plugin (repo skills/*/SKILL.md frontmatter `name`).

    Falls back to the directory basename when frontmatter is unreadable — the
    hub installs by directory name, so that is the fallback users see too.
    """
    if "plugin_skills" in _store():
        return _store()["plugin_skills"]
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")
    names = set()
    if os.path.isdir(root):
        for dirpath, dirnames, filenames in os.walk(root):
            if "SKILL.md" in filenames:
                fm = frontmatter(os.path.join(dirpath, "SKILL.md"))
                # Same unvalidated-YAML hazard as `check_skills`: a mapping
                # or sequence `name` is unhashable, so `names.add` would raise
                # TypeError instead of naming the bad file. A non-string name
                # falls back to the directory basename, and the count/provenance
                # guards report the malformed file separately.
                raw = (fm or {}).get("name")
                names.add(raw if isinstance(raw, str) and raw else os.path.basename(dirpath))
    _store()["plugin_skills"] = names
    return names


def _has_symlink_cycle(skills_root):
    """True when ``skills_root`` contains a symlink that points back at an
    ancestor. Hermes' own walker follows symlinks without cycle detection, so
    a cycle there would stall diagnostics; detect it first and use the
    cycle-safe mirror instead. Iterative to avoid RecursionError on deep trees.
    """
    root_real = os.path.realpath(skills_root)
    try:
        with os.scandir(skills_root) as entries:
            root_names = [entry.name for entry in entries]
    except OSError:
        return False
    root_has = "SKILL.md" in root_names and not os.path.isdir(os.path.join(skills_root, "SKILL.md"))
    stack: list[tuple[str, frozenset[str], list[str], int, bool]] = [
        (skills_root, frozenset({root_real}), root_names, 0, root_has)
    ]
    while stack:
        dirpath, ancestors, names, idx, has_skill_md = stack.pop()
        if idx >= len(names):
            continue
        if idx + 1 < len(names):
            stack.append((dirpath, ancestors, names, idx + 1, has_skill_md))
        name = names[idx]
        if name in constants.SKILL_EXCLUDED_DIRS:
            continue
        if has_skill_md and name in constants.SKILL_SUPPORT_DIRS:
            continue
        child = os.path.join(dirpath, name)
        if not os.path.isdir(child):
            continue
        real = os.path.realpath(child)
        if real in ancestors:
            return True
        try:
            with os.scandir(child) as entries:
                child_names = [entry.name for entry in entries]
        except OSError:
            continue
        child_has = "SKILL.md" in child_names and not os.path.isdir(os.path.join(child, "SKILL.md"))
        stack.append((child, ancestors | {real}, child_names, 0, child_has))
    return False


def _skill_index_paths(skills_root):
    """SKILL.md paths under ``skills_root`` that Hermes would discover.

    Prefers Hermes' own walker (the normal in-session case), so the plugin sees
    exactly the set the loader sees. The local mirror exists for the hermetic
    tier and must prune by NAME — ``constants.SKILL_EXCLUDED_DIRS`` — never by
    "any dotted directory": Hermes loads a skill that sits under a dotted dir it
    does not list, and its walk follows symlinked directories.
    """
    # Hermes' walker follows symlinks without cycle detection, so only use
    # it when the tree is cycle-free; otherwise fall through to the mirror.
    if not _has_symlink_cycle(skills_root):
        try:
            from agent.skill_utils import iter_skill_index_files  # type: ignore

            return [str(path) for path in iter_skill_index_files(pathlib.Path(skills_root), "SKILL.md")]
        except Exception:  # nosec B110 - best-effort fallthrough
            pass
    found: list[str] = []
    root_real = os.path.realpath(skills_root)
    try:
        with os.scandir(skills_root) as entries:
            root_names = [entry.name for entry in entries]
    except OSError:
        return sorted(found)
    root_has = "SKILL.md" in root_names and not os.path.isdir(os.path.join(skills_root, "SKILL.md"))
    if root_has:
        found.append(os.path.join(skills_root, "SKILL.md"))
    stack: list[tuple[str, frozenset[str], list[str], int, bool]] = [
        (skills_root, frozenset({root_real}), root_names, 0, root_has)
    ]
    while stack:
        dirpath, ancestors, names, idx, has_skill_md = stack.pop()
        if idx >= len(names):
            continue
        if idx + 1 < len(names):
            stack.append((dirpath, ancestors, names, idx + 1, has_skill_md))
        name = names[idx]
        if name in constants.SKILL_EXCLUDED_DIRS:
            continue
        if has_skill_md and name in constants.SKILL_SUPPORT_DIRS:
            continue
        child = os.path.join(dirpath, name)
        if not os.path.isdir(child):
            continue
        real = os.path.realpath(child)
        if real in ancestors:
            continue
        try:
            with os.scandir(child) as entries:
                child_names = [entry.name for entry in entries]
        except OSError:
            continue
        child_has = "SKILL.md" in child_names and not os.path.isdir(os.path.join(child, "SKILL.md"))
        if child_has:
            found.append(os.path.join(child, "SKILL.md"))
        stack.append((child, ancestors | {real}, child_names, 0, child_has))
    return sorted(found)


def _iter_skills():
    """Yield (skill_dir_path, frontmatter_or_None) for every SKILL.md, cached.

    Only skills Hermes itself would discover are yielded. The walk prunes the
    loader's excluded dir names (``.archive``, ``.hub``, ``venv``,
    ``node_modules``, ``site-packages``, the ``.hermes-dist`` swap dir, ...) and
    the support dirs of a skill root, and it follows symlinked directories as
    the loader does. A skill under a dotted directory the loader does not list
    is therefore still reported, and a stray ``SKILL.md`` under a vendored
    ``venv``/``node_modules``/``references`` tree is not.
    """
    if "skills" not in _store():
        home = _hermes_home()
        out = []
        if home:
            skills_root = os.path.join(home, "skills")
            if os.path.isdir(skills_root):
                out = [
                    (os.path.dirname(path), frontmatter(path))
                    for path in _skill_index_paths(skills_root)
                ]
        _store()["skills"] = out
    return _store()["skills"]


def _bundled_skill_names():
    """Return the set of Hermes-bundled skill names from ``.bundled_manifest``.

    The manifest is Hermes' authoritative ``name:hash`` record of skills it
    ships and updates. Skills in this set are Hermes-managed, so their issues
    are not user-fixable (an update overwrites them) and are labelled
    distinctly instead of prompting the user to edit them.
    """
    if "bundled_names" not in _store():
        home = _hermes_home()
        names = set()
        if home:
            manifest = os.path.join(home, "skills", constants.BUNDLED_SKILLS_MANIFEST)
            if os.path.isfile(manifest):
                try:
                    with open(manifest, "r", encoding="utf-8") as f:
                        for line in f:
                            name = line.split(":", 1)[0].strip()
                            if name:
                                names.add(name)
                except Exception:
                    # Unreadable/malformed manifest — treat as empty (best-effort;
                    # fail open toward user-actionable labels).
                    names = set()
        _store()["bundled_names"] = names
    return _store()["bundled_names"]


def _as_name_set(value):
    """Normalize ``plugins.enabled``/``plugins.disabled`` into a set of names.

    Hermes reads both keys as lists only (``plugins_discovery.py``:
    ``set(enabled) if isinstance(enabled, list) else None``). A scalar is
    malformed and load-equivalent to an empty list, so it must not be treated
    as a one-item list — ``enabled: my-plugin`` would otherwise report a plugin
    as active while the loader ignores the key. ``check_plugins`` reports the
    wrong shape separately.

    Non-string entries inside a list are ignored: malformed entries (dicts,
    ints, ...) must not reach ``set()``/``sorted()`` and crash the diagnostic.
    """
    if not isinstance(value, list):
        return set()
    return {v for v in value if isinstance(v, str)}


# Bundle slugs follow Hermes agent/skill_bundles.py::_slugify (ASCII only).
# Skill command slugs follow agent/skill_commands.py::slugify_skill_name, whose
# `\w` keeps Unicode letters: `report` and `report报告` are distinct commands.
_BUNDLE_INVALID_CHARS = re.compile(r"[^a-z0-9-]")
_SKILL_INVALID_CHARS = re.compile(r"[^\w-]")
_BUNDLE_MULTI_HYPHEN = re.compile(r"-{2,}")


def _bundle_slug(name):
    """Normalize a bundle name to the hyphenated slash-command slug."""
    if not isinstance(name, str):
        return ""
    cmd = name.lower().replace(" ", "-").replace("_", "-")
    cmd = _BUNDLE_INVALID_CHARS.sub("", cmd)
    return _BUNDLE_MULTI_HYPHEN.sub("-", cmd).strip("-")


def _skill_slug(name):
    """Normalize a skill name like agent/skill_commands.py::slugify_skill_name."""
    if not isinstance(name, str):
        return ""
    cmd = name.lower().replace(" ", "-").replace("_", "-")
    cmd = _SKILL_INVALID_CHARS.sub("", cmd)
    return _BUNDLE_MULTI_HYPHEN.sub("-", cmd).strip("-")


def _rel_path(path, base):
    """Return `path` relative to `base` for compact, unambiguous diagnostics."""
    try:
        return os.path.relpath(path, base)
    except ValueError:  # different drives (Windows)
        return path


def _version_label(value):
    """Render a skill version for messages: ``v1.2.3``, or ``unversioned``.

    A bare ``f"v{value}"`` over a missing version produced the string
    "vunversioned" in the collision message — nonsense the user cannot act on.
    """
    text = str(value or "").strip()
    return f"v{text}" if text else "unversioned"


# --- config ---------------------------------------------------------------

def check_config_parses():
    path, data = _read_config()
    if not path:
        return {
            "id": "CONFIG_PATH_UNRESOLVED",
            "status": "unknown",
            "reason": "`hermes config path` failed",
            "detail": None,
        }
    if not os.path.exists(path):
        return {
            "id": "CONFIG_MISSING",
            "status": "broken",
            "reason": "config file missing",
            "detail": path,
        }
    if data is None:
        refusal = _store().get("config_refusal")
        if refusal:
            return {
                "id": "CONFIG_UNREADABLE",
                "status": "unknown",
                "reason": f"config.yaml {refusal}; not inspected",
                "detail": path,
            }
        return {
            "id": "CONFIG_UNPARSEABLE",
            "status": "broken",
            "reason": "config.yaml does not parse (or root is not a mapping)",
            "detail": path,
        }
    return {"status": "healthy", "reason": "config.yaml parses", "detail": path}


# --- Context window & compression budget ------------------------------------

def _positive_int(value):
    """Coerce a config value the way Hermes's int() does; None when unusable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if not isinstance(value, (int, float)):
        return None
    return int(value) if value > 0 else None


def _context_cache_entries(home):
    """`<model>@<base_url>` -> cached token count (empty on any miss).

    Reads through `_read_config_source`, so the cache is a bounded
    regular-file read (byte cap plus merge-pair budget; a FIFO or an
    oversized file yields no entries instead of blocking or ballooning the
    check). A linked cache file is followed, like config.yaml, rather than
    refused: Hermes writes the cache inside $HERMES_HOME and only positive
    int values are taken from it.
    """
    path = os.path.join(home, constants.CONTEXT_LENGTH_CACHE_FILENAME)
    data, _, _ = _read_config_source(path, _CONFIG_MAX_BYTES)
    lengths = data.get("context_lengths") if isinstance(data, dict) else None
    if not isinstance(lengths, dict):
        return {}
    return {k: _positive_int(v) for k, v in lengths.items() if isinstance(k, str) and _positive_int(v)}


def _mapping(value):
    """Narrow a config section to a dict (empty when absent or malformed)."""
    return value if isinstance(value, dict) else {}


def _text(value):
    """Narrow a config value to a string (empty when absent or not a string)."""
    return value if isinstance(value, str) else ""


def _redact_url(text):
    """Strip userinfo, query and fragment from the URL embedded in a cache key.

    A base_url can carry credentials (`https://user:token@host/v1?key=...`);
    the key is printed as a hint, so only scheme, host and path survive.
    """
    scheme = text.find("://")
    if scheme == -1:
        return text
    head, url = text[: scheme + 3], text[scheme + 3 :]
    url = url.split("?", 1)[0].split("#", 1)[0]
    authority, sep, rest = url.partition("/")
    authority = authority.rsplit("@", 1)[-1]
    return head + authority + (sep + rest if sep else "")


def _effective_threshold(model_name, provider, overrides, default):
    """Mirror agent/context_compressor.py::resolve_model_threshold.

    agent_init builds the map with ``float(v)`` per entry, so a non-numeric
    value fails initialization upstream; here it marks the override unusable.
    Keys are model-name substrings, optionally ``<provider>:<substr>`` scoped;
    the longest matching key wins, ties broken by key comparison. Returns
    ``(threshold, matched_key_or_None, usable)``.
    """
    best = None
    for key in overrides:
        if not isinstance(key, str):
            continue
        scope, sep, substr = key.partition(":")
        if sep:
            rank = (len(substr), 1) if scope.strip().lower() == provider and substr in model_name else None
        else:
            rank = (len(key), 0) if key in model_name else None
        if rank is None:
            continue
        candidate = (rank, key)
        if best is None or candidate > best:
            best = candidate
    if best is None:
        return default, None, True
    try:
        value = float(overrides[best[1]])
    except (TypeError, ValueError):
        return default, best[1], False
    return value, best[1], math.isfinite(value) and 0 < value <= 1


def _compaction_trigger(window, max_tokens, threshold, cap):
    """Mirror ContextCompressor._compute_threshold_tokens plus the configured cap.

    Effective input budget is the window minus the output reservation, or the
    whole window when that leaves nothing. Percent is raised to 0.75 under a
    512K window, the result is floored at 64K (capped at 85% of the budget when
    the floor binds) and never reaches the budget itself. The configured
    `threshold_tokens` then caps it, clamped to the window.
    """
    budget = window - max_tokens
    if budget <= 0:
        budget = window
    pct = threshold
    if window < constants.CONTEXT_SMALL_WINDOW_LIMIT:
        pct = max(pct, constants.CONTEXT_SMALL_WINDOW_THRESHOLD)
    base = int(budget * pct)
    trigger = max(base, constants.CONTEXT_MINIMUM_TOKENS)
    trigger_cap = int(budget * constants.CONTEXT_TRIGGER_CAP_RATIO)
    if trigger > base and trigger > trigger_cap:
        trigger = max(base, trigger_cap)
    if trigger >= budget:
        trigger = max(1, min(trigger_cap, budget - 1))
    if cap is not None:
        trigger = min(trigger, cap, window)
    return trigger


def check_context_budget():
    """Audit the model context window and the compression budget arithmetic.

    Mirrors the resolution order (an explicit `model.context_length` pin wins
    over provider metadata, the cache, and the family default) and the trigger
    formula in `agent/context_compressor.py`: `threshold x (window - max_tokens)`,
    capped by `compression.threshold_tokens`. Offline, provider metadata cannot
    be verified, so an uncorroborated pin is informational, never healthy or
    broken.
    """
    path, data = _read_config()
    if not path:
        return {
            "id": "CONTEXT_UNRESOLVED",
            "status": "unknown",
            "reason": "cannot resolve config.yaml",
            "detail": None,
        }
    if data is None:
        return {
            "id": "CONTEXT_UNRESOLVED",
            "status": "unknown",
            "reason": "config.yaml unreadable or unparsable",
            "detail": path,
        }
    model = _mapping(data.get("model"))
    compression = _mapping(data.get("compression"))
    auxiliary = _mapping(data.get("auxiliary"))

    pin = _positive_int(model.get("context_length"))
    max_tokens = _positive_int(model.get("max_tokens")) or 0
    enabled = compression.get("enabled") is not False
    raw_threshold = compression.get("threshold")
    threshold = constants.CONTEXT_COMPRESSION_THRESHOLD_DEFAULT
    threshold_malformed = False
    if raw_threshold is not None:
        try:
            if isinstance(raw_threshold, bool):
                raise ValueError
            threshold = float(raw_threshold)
        except (TypeError, ValueError):
            threshold_malformed = True
    # .inf/.nan parse from YAML as floats; neither is a usable threshold and
    # int(effective * threshold) would raise, so validate before converting.
    threshold_valid = not threshold_malformed and math.isfinite(threshold) and 0 < threshold <= 1
    threshold_tokens = _positive_int(compression.get("threshold_tokens"))
    tail_mode = compression.get("tail_mode") or constants.CONTEXT_TAIL_MODE_DEFAULT

    model_name = _text(model.get("default"))
    base_url = _text(model.get("base_url"))
    provider = _text(model.get("provider")).strip().lower()
    effective_threshold = threshold
    override_key = None
    override_usable = True
    if model_name:
        effective_threshold, override_key, override_usable = _effective_threshold(
            model_name, provider, _mapping(compression.get("model_thresholds")), threshold
        )
    if override_key is not None:
        # A matching override never hides a malformed global value: Hermes
        # floats the global threshold before applying any override.
        threshold_valid = threshold_valid and override_usable
    entries = _context_cache_entries(os.path.dirname(path))
    cached = None
    unattributed = None
    if model_name and entries:
        for key in (f"{model_name}@{base_url.rstrip('/')}", f"{model_name}@{base_url}", f"{model_name}@{base_url.rstrip('/')}/"):
            if key in entries:
                cached = entries[key]
                break
        if cached is None and not base_url:
            # With no model.base_url the active endpoint is unknowable
            # offline, so a cached entry cannot be attributed to it: surface
            # it as a note, never as the window.
            matches = [k for k in entries if k.startswith(model_name + "@")]
            if len(matches) == 1:
                unattributed = (matches[0], entries[matches[0]])
    # Mirrors the resolution order offline: the pin wins, then the cache.
    # Provider metadata and the family default need the live provider.
    window = pin or cached
    window_source = "pin" if pin else ("cache" if cached else None)
    budget = None
    if window:
        budget = window - max_tokens if window - max_tokens > 0 else window
    # `threshold_tokens` is an upper CAP on the ratio trigger, itself clamped
    # to the context length (agent/context_compressor.py::_apply_threshold_tokens_cap),
    # never a replacement trigger.
    trigger = (
        _compaction_trigger(window, max_tokens, effective_threshold, threshold_tokens)
        if enabled and threshold_valid and window is not None
        else None
    )

    notes = []
    if override_key is not None:
        notes.append(
            f"compression.model_thresholds[{override_key!r}] overrides the global threshold for {model_name}: effective {effective_threshold:g}"
        )
    if pin and cached and pin != cached:
        notes.append(
            f"window pin {pin:,} disagrees with the cached {cached:,}: Hermes uses the pin, but the cache records what the provider reported"
        )
    elif pin and cached is None:
        where = f" for {model_name}" if model_name else ""
        notes.append(
            f"window {pin:,} is a hand pin with no context_length_cache entry{where}: provider metadata is unverifiable offline"
        )
    if unattributed is not None:
        notes.append(
            f"cached window {unattributed[1]:,} under {_redact_url(unattributed[0])} is not attributable without model.base_url"
        )
    if max_tokens and window is not None and max_tokens >= window:
        notes.append(
            f"model.max_tokens ({max_tokens:,}) is at/past the window: Hermes falls back to the whole window as the input budget"
        )
    if threshold_tokens is not None and budget is not None and threshold_tokens >= budget:
        notes.append(
            f"compression.threshold_tokens ({threshold_tokens:,}) is at/past the input budget: Hermes clamps the cap, so it changes nothing"
        )
    if enabled and trigger is not None and trigger > constants.CONTEXT_PRACTICAL_CAP_TOKENS:
        notes.append(
            f"compaction does not fire until ~{trigger:,} tokens: set compression.threshold_tokens to cap history cost"
        )
    if compression.get("target_ratio") is not None and tail_mode != "legacy":
        notes.append(
            f"compression.target_ratio is inert while tail_mode is {tail_mode!r} (read only in the legacy tail branch)"
        )
    aux_compression = _mapping(auxiliary.get("compression"))
    if compression.get("abort_on_summary_failure") is True and (
        aux_compression.get("provider") in (None, "", "auto") or auxiliary.get("free_only") is True
    ):
        notes.append(
            "abort_on_summary_failure is on while the compression model is auto-picked/free-only: pin auxiliary.compression.provider and .model"
        )
    if not enabled:
        notes.append("compression.enabled is false: long sessions grow until the provider rejects the request")

    if enabled and not threshold_valid:
        if threshold_malformed:
            reason = f"compression.threshold {raw_threshold!r} is not a usable ratio in (0, 1]"
        elif not (math.isfinite(threshold) and 0 < threshold <= 1):
            reason = f"compression.threshold {threshold!r} is not a usable ratio in (0, 1]"
        elif override_key is not None and not override_usable:
            reason = f"compression.model_thresholds[{override_key!r}] is not a usable ratio in (0, 1]"
        else:
            reason = f"compression.threshold {effective_threshold!r} is not a usable ratio in (0, 1]"
        return {
            "id": "CONTEXT_THRESHOLD_INVALID",
            "status": "broken",
            "reason": reason,
            "detail": notes or None,
        }
    if enabled and threshold_tokens is not None and window is None:
        return {
            "id": "CONTEXT_UNRESOLVED",
            "status": "unknown",
            "reason": "compression.threshold_tokens is set but the context window cannot be resolved offline",
            "detail": notes or ["no model.context_length pin and no context_length_cache entry for the default model"],
        }
    if notes:
        return {"status": "informational", "reason": f"{len(notes)} context-budget note(s)", "detail": notes}
    if window is not None:
        reason = f"context budget consistent: {window:,}-token window ({window_source})"
        if trigger:
            reason += f", compaction at ~{trigger:,}"
        return {"status": "healthy", "reason": reason}
    return {"status": "healthy", "reason": "no context window or compression override to audit; Hermes defaults apply"}


# --- Providers ---------------------------------------------------------------

_PLACEHOLDER_RE = re.compile(r"\{[^}]+\}")


def _provider_enabled(entry):
    """Mirror upstream is_provider_enabled (config_providers.py).

    Absent defaults enabled; booleans pass through; strings are disabled
    only for false/0/no/off; every other value (including an explicit
    null) is bool(flag).
    """
    if "enabled" not in entry:
        return True
    flag = entry.get("enabled")
    if isinstance(flag, bool):
        return flag
    if isinstance(flag, str):
        return flag.strip().lower() not in {"false", "0", "no", "off"}
    return bool(flag)


def _provider_address(entry):
    """First usable address, mirroring upstream _pick_provider_base_url.

    Upstream first copies the camelCase alias `baseUrl` into `base_url`
    only when `base_url` is absent, then tries base_url, url, api. Blank
    or non-string values are skipped, unresolved {placeholder} values are
    accepted unvalidated, and anything else must parse with a scheme and
    host. The value itself is never echoed into a finding (it may carry
    embedded credentials or query tokens).
    """
    from urllib.parse import urlparse

    effective = entry
    if "base_url" not in entry and "baseUrl" in entry:
        effective = dict(entry)
        effective["base_url"] = entry["baseUrl"]
    for field in constants.PROVIDER_ADDRESS_FIELDS:
        raw = effective.get(field)
        if not (isinstance(raw, str) and raw.strip()):
            continue
        candidate = raw.strip()
        if _PLACEHOLDER_RE.search(candidate):
            return candidate
        try:
            parsed = urlparse(candidate)
        except ValueError:
            continue
        if parsed.scheme and parsed.netloc:
            return candidate
    return None


def _provider_is_loopback(url):
    """True only for localhost or an IP-literal loopback address.

    A DNS name that merely starts with ``127.`` (e.g. 127.example.test)
    is not loopback, so literal parsing decides.
    """
    import ipaddress
    from urllib.parse import urlparse

    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _model_catalog_explicitly_enabled(value):
    """True only for an explicit opt-in. Upstream defaults the remote
    catalog to enabled, so flagging the implicit default would noise every
    stock config; an explicit true/1/yes/on (or any truthy non-bool) counts.
    """
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "on"}
    if isinstance(value, bool):
        return False
    return bool(value) if isinstance(value, (int, float)) else False


def _persisted_catalog_count(entry):
    """Count of a Hermes-persisted discovered catalog, or None.

    Entry-level ``models_discovered: true`` (current shape) or the legacy
    in-mapping ``__discovered_model_catalog__`` sentinel (older shape),
    mirroring model_switch.py::_entry_models_discovered. Applies to both
    `providers:` entries and legacy `custom_providers:` entries, which
    upstream normalizes through the same path.
    """
    models = entry.get("models")
    if not isinstance(models, dict):
        return None
    if entry.get("models_discovered") is not True and (
        models.get("__discovered_model_catalog__") is not True
    ):
        return None
    return sum(
        1 for k in models
        if k not in ("__discovered_model_catalog__", "__explicit_model_allowlist__")
    )


def check_providers():
    """Audit `providers:` / legacy `custom_providers:` for structural
    validity and persisted-catalog flood risk. Read-only.

    Shapes mirror installed Hermes (v0.23.2): entry-level
    ``models_discovered: true`` (or the older in-mapping
    ``__discovered_model_catalog__`` sentinel) marks a Hermes-persisted
    catalog, never a pin (model_switch.py::_entry_models_discovered);
    ``enabled: false`` entries are hidden upstream and skipped here.
    """
    path, data = _read_config()
    if not path or data is None:
        return {
            "id": "CONFIG_UNREADABLE",
            "status": "unknown",
            "reason": "cannot read config",
            "detail": path,
        }

    broken = []
    notes = []
    auth_issues = []
    legacy_issues = []
    flood_notes = []
    enabled_names = []

    # Legacy format: top-level custom_providers: list (still read at
    # runtime, deduplicated against providers:; migrated on update).
    if "custom_providers" in data:
        legacy = data["custom_providers"]
        if legacy is None:
            pass  # explicit null: upstream treats it as an absent section
        elif not isinstance(legacy, list):
            broken.append("`custom_providers` must be a list")
        elif legacy:
            legacy_issues.append(
                "top-level `custom_providers:` list is the deprecated pre-v12 format; "
                "it is still read at runtime but `hermes update` migrates it to `providers:`"
            )
            for idx, entry in enumerate(legacy):
                if not isinstance(entry, dict):
                    broken.append(f"`custom_providers[{idx}]` is not a mapping")
                    continue
                legacy_name = entry.get("name")
                if legacy_name is None or not str(legacy_name).strip():
                    broken.append(
                        f"`custom_providers[{idx}]` has no provider `name` — "
                        f"Hermes drops nameless legacy entries"
                    )
                if _provider_address(entry) is None:
                    broken.append(
                        f"`custom_providers[{idx}]` has no usable base_url/url/api address"
                    )
                persisted = _persisted_catalog_count(entry)
                if persisted is not None:
                    flood_notes.append(
                        f"`custom_providers[{idx}]` carries a persisted discovered catalog "
                        f"({persisted} model(s), models_discovered) — metadata, not a pin; "
                        f"the picker still lists these persisted IDs — replace the mapping "
                        f"with a list allowlist AND set discover_models: false to stop "
                        f"the flood (discover_models: false alone stops probing but "
                        f"the persisted IDs remain listed) "
                        
                    )

    providers = data.get("providers")
    if providers is not None and not isinstance(providers, dict):
        broken.append("`providers` must be a mapping (dict), got " + type(providers).__name__)
        providers = {}

    # Remote curated catalog: only an explicit enable is a flood note.
    model_catalog = data.get("model_catalog")
    if model_catalog is not None and not isinstance(model_catalog, dict):
        broken.append("`model_catalog` must be a mapping")
    elif isinstance(model_catalog, dict):
        if _model_catalog_explicitly_enabled(model_catalog.get("enabled")):
            flood_notes.append(
                "`model_catalog.enabled: true` — remote curated catalog refreshes in "
                "background and may flood the picker with hundreds of models"
            )
        excluded = model_catalog.get("excluded_providers")
        if excluded is not None and not isinstance(excluded, list):
            broken.append("`model_catalog.excluded_providers` must be a list")

    for name, entry in (providers or {}).items():
        # Mirror coerce_provider_id: unquoted YAML `2070:` loads as int and
        # is a valid provider ID upstream.
        name_id = "" if name is None else str(name).strip()
        if not name_id:
            broken.append(f"`providers` has an empty provider name after coercion: {name!r}")
            continue
        label = f"`providers.{name_id}`"
        if not isinstance(entry, dict):
            broken.append(f"{label} is not a mapping")
            continue
        # Disabled entries are hidden upstream; a half-edited disabled
        # entry is not a broken live provider.
        if not _provider_enabled(entry):
            continue
        enabled_names.append(name_id)

        unknown = sorted(str(k) for k in entry if k not in constants.PROVIDER_ENTRY_KEYS)
        if unknown:
            notes.append(f"{label} has unrecognized key(s): {', '.join(unknown)}")

        url = _provider_address(entry)
        # A builtin provider block with no address is settings-only
        # (timeouts / per-model metadata read by provider ID upstream);
        # it needs neither an endpoint nor a credential key here.
        settings_only_builtin = (
            url is None and name_id.lower() in constants.BUILTIN_PROVIDER_IDS
        )
        if url is None and not settings_only_builtin:
            broken.append(f"{label} has no usable base_url/url/api address (one is required)")

        # Upstream's normalizer keeps only bool/str for discover_models.
        dm = entry.get("discover_models")
        if dm is not None and not isinstance(dm, (bool, str)):
            broken.append(
                f"{label}.discover_models must be a boolean or string, got {type(dm).__name__}"
            )

        models = entry.get("models")
        if models is not None:
            if isinstance(models, dict):
                persisted = _persisted_catalog_count(entry)
                if persisted is not None:
                    flood_notes.append(
                        f"{label} carries a persisted discovered catalog "
                        f"({persisted} model(s), models_discovered) — metadata, not a pin; "
                        f"the picker still lists these persisted IDs — replace the mapping "
                        f"with a list allowlist AND set discover_models: false to stop "
                        f"the flood (discover_models: false alone stops probing but "
                        f"the persisted IDs remain listed) "
                        
                    )
                elif not settings_only_builtin:
                    notes.append(f"{label}.models is a dict (per-model metadata, not an allowlist)")
                # settings-only builtin: a models dict is per-model settings
                # (e.g. timeouts), read by provider ID upstream — no note.
            elif isinstance(models, (list, str)):
                pass  # allowlist shapes upstream accepts
            else:
                broken.append(f"{label}.models must be a list/string allowlist or a dict (metadata)")

        # Credentials declared in config.yaml: a string-valued credential
        # key, a credential-bearing extra header (Authorization / API-key
        # headers only — an ordinary header like User-Agent is not
        # authentication), or a loopback endpoint (keyless by design).
        # Credentials pooled via `hermes auth` live in auth.json, which
        # this check does not read, so the note says only that none is
        # declared in config.yaml.
        def _str_field(*keys):
            for k in keys:
                v = entry.get(k)
                if isinstance(v, str) and v.strip():
                    return True
            return False

        extra_headers = entry.get("extra_headers")
        has_headers_cred = isinstance(extra_headers, dict) and any(
            isinstance(k, str)
            and k.strip().lower() in {"authorization", "x-api-key", "api-key"}
            and isinstance(v, str) and v.strip()
            for k, v in extra_headers.items()
        )
        if not settings_only_builtin and not (
            _str_field("key_cmd", "key_env", "api_key_env", "api_key", "apiKey", "keyEnv", "apiKeyEnv")
            or has_headers_cred
            or (url is not None and _provider_is_loopback(url))
        ):
            auth_issues.append(
                f"{label} has no credential declared in config.yaml "
                f"(key_cmd/key_env/api_key/api_key_env) and is not a loopback endpoint; "
                f"credentials from `hermes auth` pooling (auth.json) or the derived "
                f"`HERMES_CUSTOM_<SLUG>_API_KEY` env var are not read by this check"
            )

    all_notes = notes + auth_issues + legacy_issues + flood_notes
    if broken:
        return {
            "id": "PROVIDER_CONFIG_INVALID",
            "status": "broken",
            "reason": f"{len(broken)} provider issue(s)",
            "detail": broken + all_notes,
        }
    if flood_notes:
        return {
            "status": "informational",
            "reason": f"{len(flood_notes)} catalog flood note(s); {len(all_notes)} total note(s)",
            "detail": all_notes,
        }
    if all_notes:
        return {
            "status": "informational",
            "reason": f"{len(all_notes)} provider note(s)",
            "detail": all_notes,
        }
    if enabled_names:
        return {
            "status": "healthy",
            "reason": (
                f"providers well-formed ({len(enabled_names)} entr"
                f"{'y' if len(enabled_names) == 1 else 'ies'})"
            ),
            "detail": enabled_names,
        }
    return {
        "status": "healthy",
        "reason": "no enabled `providers:` entries; Hermes defaults apply",
        "detail": None,
    }


# --- MCP ------------------------------------------------------------------

def _parse_enabled(value, default=True):
    """Mirror Hermes hermes_cli/tools_config.py::_parse_enabled_flag.

    Hermes treats ``enabled: false``, ``"false"``, ``"no"``, ``"off"``, and ``0``
    as disabled; matching this avoids flagging disabled servers as broken.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    return default


def check_mcp_servers_shape():
    path, data = _read_config()
    if not path or data is None:
        return {
            "id": "CONFIG_UNREADABLE",
            "status": "unknown",
            "reason": "cannot read config",
            "detail": path,
        }

    broken = []
    notes = []
    # Check parsed top-level keys (not raw text) so comments/strings don't
    # trigger false "foreign key" findings.
    for key in constants.FOREIGN_MCP_KEYS:
        if key in data:
            broken.append(
                f"foreign key `{key}` present (silently not read; use `{constants.CONFIG_MCP_SERVERS}`)"
            )

    servers = data.get(constants.CONFIG_MCP_SERVERS)
    if servers is None:
        servers = {}
    if isinstance(servers, dict):
        for name, entry in servers.items():
            if not isinstance(entry, dict):
                broken.append(f"`{constants.CONFIG_MCP_SERVERS}.{name}` is not a mapping")
                continue
            if "disabled" in entry:
                notes.append(
                    f"`{constants.CONFIG_MCP_SERVERS}.{name}` uses `disabled:` "
                    f"(not read by Hermes; server stays enabled) — set `enabled: false` to disable"
                )
            if not _parse_enabled(entry.get("enabled")):
                notes.append(f"`{constants.CONFIG_MCP_SERVERS}.{name}` is disabled (skipped)")
                continue
            if not entry.get(constants.MCP_STDIO_KEY) and not entry.get(constants.MCP_HTTP_KEY):
                broken.append(
                    f"`{constants.CONFIG_MCP_SERVERS}.{name}` has neither "
                    f"`{constants.MCP_STDIO_KEY}` nor `{constants.MCP_HTTP_KEY}`"
                )
    else:
        broken.append(
            f"`{constants.CONFIG_MCP_SERVERS}` must be a mapping, got {type(servers).__name__}"
        )

    if broken:
        return {
            "id": "MCP_SERVER_MALFORMED",
            "status": "broken",
            "reason": f"{len(broken)} MCP issue(s)",
            "detail": broken + notes,
        }
    if notes:
        return {"status": "informational", "reason": f"{len(notes)} note(s)", "detail": notes}
    return {"status": "healthy", "reason": "MCP servers well-formed", "detail": list(servers.keys()) if isinstance(servers, dict) else []}


# --- skills ---------------------------------------------------------------

def check_skills():
    home = _hermes_home()
    if not home:
        return {
            "id": "HOME_UNRESOLVED",
            "status": "unknown",
            "reason": "cannot resolve $HERMES_HOME",
            "detail": None,
        }
    skills_root = os.path.join(home, "skills")
    if not os.path.isdir(skills_root):
        return {"status": "healthy", "reason": "no skills directory", "detail": skills_root}

    findings = []
    seen = 0
    bundled = _bundled_skill_names()
    for dirpath, fm in _iter_skills():
        seen += 1
        # Label [bundled] only from the skill's declared name (what Hermes
        # keys the manifest on). The directory basename is not reliable
        # ownership evidence — two skills at different depths can share a
        # basename — so an unreadable/nameless skill is never inferred to be
        # bundled.
        name = fm.get("name") if fm else None
        # `name` is unvalidated YAML: a mapping or sequence value is unhashable,
        # so `name in bundled` raises TypeError and crashes the whole check.
        # Only a real string can match a bundled name; anything else is simply
        # not bundled, and the missing-`name` finding below reports it.
        tag = " [bundled]" if isinstance(name, str) and name in bundled else ""
        if fm is None:
            # Non-mapping frontmatter block (list/scalar root) — the loader
            # cannot use this.
            findings.append(f"{dirpath}: SKILL.md has non-mapping frontmatter{tag}")
            continue
        # Only report what the loader genuinely cannot use: a `name` or
        # `description` that is present but not a non-empty string. Missing
        # `name` is fine (the loader falls back to the directory name);
        # missing `description` is fine (the loader falls back to the first
        # body line).
        for req in ("name", "description"):
            if req in fm:
                val = fm[req]
                if not isinstance(val, str) or not val.strip():
                    findings.append(f"{dirpath}: frontmatter `{req}` is not a non-empty string{tag}")

    if findings:
        return {
            "id": "SKILLS_ISSUES",
            "status": "broken",
            "reason": f"{len(findings)} skill issue(s)",
            "detail": findings,
        }

    # Guide-skill adoption nudge — informational only, never fails the check:
    # the plugin repo ships skills/ alongside checks.py; compare their names
    # against what Hermes discovered under $HERMES_HOME/skills and surface the
    # missing ones with a one-command installer.
    guide_names = _plugin_skill_names()
    if guide_names:
        installed = set()
        for dirpath, fm in _iter_skills():
            installed.add((fm or {}).get("name") or os.path.basename(dirpath.rstrip(os.sep)))
        missing = sorted(guide_names - installed)
        if missing:
            # One standalone command per skill. A `for ...; do ...; done` loop
            # is bash-only, and `;`-joined batches are not portable either:
            # cmd.exe has no `;` separator and expands %VAR%. Each hint is its
            # own detail line, and only names that can be quoted literally in
            # every supported shell become commands.
            def installable(name: str) -> bool:
                return re.fullmatch(r"[A-Za-z0-9 ._-]+", name) is not None

            commands = [
                f'hermes skills install "{constants.SKILLS_INSTALL_SOURCE}/skills/{s}"'
                for s in missing if installable(s)
            ]
            unsafe = [s for s in missing if not installable(s)]
            detail = [f"skills directory: {skills_root}", *commands]
            if unsafe:
                detail.append(
                    "cannot render a safe install command for: "
                    + ", ".join(repr(s) for s in unsafe)
                    + f" - install from the tap: hermes skills tap add {constants.SKILLS_INSTALL_SOURCE}"
                )
            return {
                "status": "informational",
                "reason": (
                    f"{seen} skill(s) present with valid frontmatter; "
                    f"guide skills: {len(guide_names) - len(missing)}/{len(guide_names)} installed — "
                    "run the missing install commands one at a time (each is a separate detail line)"
                ),
                "detail": detail,
            }

    return {"status": "healthy", "reason": f"{seen} skill(s) present with valid frontmatter", "detail": skills_root}


# --- commands -------------------------------------------------------------

def _builtin_command_names():
    """Return the set of built-in slash-command names and aliases from Hermes core.

    Best-effort: returns an empty set if the import fails (e.g. running outside
    a live Hermes environment), in which case the builtin-collision check is
    silently skipped rather than false-positives.
    """
    try:
        from hermes_cli.commands import COMMAND_REGISTRY  # type: ignore[import-not-found]

        names = set()
        for cmd in COMMAND_REGISTRY:
            names.add(cmd.name)
            for alias in cmd.aliases or ():
                names.add(alias)
        return names
    except Exception:
        return set()


# Slash-command name resolution mirrors agent/skill_commands.py::_scan_skill_md:
# a declared `name` wins, and a skill with NO `name` key registers under its
# directory name. Platform aliases mirror agent/skill_utils.py::PLATFORM_MAP.
_PLATFORM_ALIASES = {"macos": "darwin", "linux": "linux", "windows": "win32"}


def _skill_matches_platform(fm):
    """True when the skill's ``platforms:`` gate allows the current OS.

    Prefers Hermes' own predicate (the normal in-session case); the local
    mirror exists for the hermetic tier. ``environments:`` and
    ``requires_apps:`` are NOT mirrored here: they are offer-time /
    app-registry gates that need a live Hermes to evaluate, and a mirror that
    guessed would invent collisions the loader never registers. The caller
    discloses that the mirror saw only the platform gate.
    """
    if not isinstance(fm, dict):
        return True
    try:
        from agent.skill_utils import skill_matches_platform

        return bool(skill_matches_platform(fm))
    except Exception:  # nosec B110 - best-effort fallthrough
        pass
    platforms = fm.get(constants.SKILL_PLATFORMS_KEY)
    if not platforms:
        return True
    if not isinstance(platforms, list):
        platforms = [platforms]
    current = sys.platform
    for platform in platforms:
        normalized = str(platform).lower().strip()
        mapped = _PLATFORM_ALIASES.get(normalized, normalized)
        # No truthiness guard: upstream tests `current.startswith(mapped)`,
        # and a blank entry matches every OS. Dropping it made
        # `platforms: [""]` exclude a skill Hermes still registers.
        if current.startswith(mapped):
            return True
    return False


def _skill_command_name(dirpath, fm, skills_root):
    """Name a skill registers as a bare slash command, or ``""`` for none.

    Mirrors ``_scan_skill_md``: a declared string ``name`` wins (an empty one
    yields no command), and only a skill with NO ``name`` key falls back to its
    directory name — at any depth, because the loader's fallback is the
    SKILL.md's parent directory name and does not care about depth. A nested
    nameless skill still collides with a same-named sibling or a built-in, so
    the fallback must not be narrowed to the skills root. A non-string ``name``
    is unusable to the loader.
    """
    if not isinstance(fm, dict):
        return ""
    if "name" in fm:
        name = fm.get("name")
        return name if isinstance(name, str) else ""
    return os.path.basename(dirpath.rstrip(os.sep))


_CATALOG_STATUSES = frozenset({"unique", "shadowed", "ambiguous"})


def _catalog_command_entries(home):
    """``(skill_md_path, name, version)`` for skills the loader gives a bare slug, or None.

    Mirrors ``agent/skill_commands.py::scan_skill_commands``: only catalog
    entries with ``status == "unique"`` register a bare ``/slug``; shadowed and
    ambiguous copies are reached by path and must not be reported as
    collisions. The status set mirrors `agent/skill_utils.py::resolve_skill_catalog`
    (`unique`, `shadowed`, `ambiguous`); `tools/skills_tool.py::_skill_catalog`
    has already applied the platform/environment/apps gates and the disabled
    list, so this path can neither miss nor invent one.

    Returns None when the catalog is unavailable (outside a live Hermes
    process), describes a different home, or carries an entry whose shape is
    not understood. A valid catalog with no unique entries — empty, all
    shadowed/ambiguous, or all names empty — returns ``[]``: that is an
    authoritative empty command set, not a reason to scan the filesystem.
    Callers fall back to the local mirror only on None.
    """
    try:
        _skill_catalog = importlib.import_module("tools.skills_tool")._skill_catalog
        get_hermes_home = importlib.import_module("hermes_constants").get_hermes_home

        if os.path.realpath(str(get_hermes_home())) != os.path.realpath(home):
            return None
        entries = _skill_catalog()
    except Exception:
        return None
    if not isinstance(entries, list):
        return None
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        status = entry.get("status")
        name = entry.get("name")
        if (
            not isinstance(status, str)
            or status not in _CATALOG_STATUSES
            or not isinstance(name, str)
        ):
            return None
        raw_path = entry.get("path")
        if isinstance(raw_path, str):
            path = raw_path
        elif isinstance(raw_path, os.PathLike):
            path = os.fspath(raw_path)
        else:
            return None
        if not isinstance(path, str) or not path:
            return None
        if status != "unique" or not name:
            continue
        out.append((path, name, (frontmatter(path) or {}).get("version")))
    return out


def check_commands():
    """Detect skill-bundle slug collisions, malformed bundle files, and builtin shadowing.

    Command names come from Hermes' own skill catalog when it is importable
    (the normal in-session case): the catalog resolves tier precedence and
    applies the loader's platform/environment gates, so a shadowed copy is
    never reported as a collision and a name-less skill is not missed. Outside
    a live Hermes process — or when the catalog's shape is not understood —
    the local mirror reproduces the loader's name rule (declared name, else
    directory name at the top of the skills root).
    """
    home = _hermes_home()
    if not home:
        return {
            "id": "HOME_UNRESOLVED",
            "status": "unknown",
            "reason": "cannot resolve $HERMES_HOME",
            "detail": None,
        }

    entries = _catalog_command_entries(home)
    mirror_used = entries is None
    if entries is None:
        skills_root = os.path.join(home, "skills")
        entries = []
        for dirpath, fm in _iter_skills():
            if not _skill_matches_platform(fm):
                continue
            name = _skill_command_name(dirpath, fm, skills_root)
            if name:
                entries.append((os.path.join(dirpath, "SKILL.md"), name, fm.get("version")))

    skill_slugs = set()
    skill_slug_owners: dict[str, str] = {}  # slug -> first skill dir (first-wins, mirrors Hermes)
    skill_slug_versions: dict[str, str] = {}  # slug -> version string of first owner
    collisions = []
    for skill_md, name, version in entries:
        s = _skill_slug(name)
        if not s:
            continue
        dirpath = os.path.dirname(skill_md)
        skill_slugs.add(s)
        if s in skill_slug_owners:
            collisions.append(
                f"skill `{_rel_path(skill_slug_owners[s], home)}` "
                f"({_version_label(skill_slug_versions.get(s))}) and "
                f"`{_rel_path(dirpath, home)}` ({_version_label(version)}) "
                f"both normalize to `/{s}` (first wins)"
            )
        else:
            skill_slug_owners[s] = dirpath
            skill_slug_versions[s] = str(version or "").strip()

    # Skill-vs-builtin collisions: a skill whose slug matches a built-in command
    # name is silently shadowed (built-in wins). Surface this so the user can
    # rename the skill before wondering why `/<name>` behaves unexpectedly.
    builtin_names = _builtin_command_names()
    if builtin_names:
        for skill_md, name, _version in entries:
            s = _skill_slug(name)
            if s and s in builtin_names:
                collisions.append(
                    f"skill `{_rel_path(os.path.dirname(skill_md), home)}` (/{s}) shadows a built-in command "
                    f"(built-in wins — rename the skill or expect the builtin behavior)"
                )

    malformed = []
    bundle_slugs: dict[str, str] = {}  # slug -> first bundle stem (bundle-vs-bundle first-wins)
    bundles_root = os.path.join(home, constants.SKILL_BUNDLES_DIRNAME)
    if os.path.isdir(bundles_root):
        for fn in sorted(os.listdir(bundles_root)):
            if not fn.endswith((".yaml", ".yml")):
                continue
            stem = fn.rsplit(".", 1)[0]
            bundle_path = os.path.join(bundles_root, fn)
            try:
                with open(bundle_path, "r", encoding="utf-8") as f:
                    loaded = yaml.safe_load(f)
            except Exception as exc:
                malformed.append(f"bundle `{stem}` failed to parse: {exc}")
                continue

            # Mirror Hermes agent/skill_bundles.py::_load_bundle_file: a bundle
            # must be a mapping with a non-empty `skills` list and a resolvable
            # name/slug, otherwise Hermes skips it during slash-command discovery.
            if not isinstance(loaded, dict):
                malformed.append(f"bundle `{stem}` is not a mapping (skipped by Hermes)")
                continue

            skills = loaded.get("skills") or []
            if not isinstance(skills, list):
                malformed.append(f"bundle `{stem}`: `skills` is not a list (skipped by Hermes)")
            elif not [s for s in skills if str(s).strip()]:
                malformed.append(f"bundle `{stem}` has an empty `skills` list (skipped by Hermes)")

            name = str(loaded.get("name") or stem).strip()
            if not name:
                malformed.append(f"bundle `{stem}` has no usable name (skipped by Hermes)")
                continue
            slug = _bundle_slug(name)
            if not slug:
                malformed.append(f"bundle `{stem}` yields an empty slug (skipped by Hermes)")
                continue

            if slug in bundle_slugs:
                collisions.append(
                    f"bundle `{stem}` (/{slug}) shadows bundle "
                    f"`{bundle_slugs[slug]}` (/{slug}) (first wins)"
                )
            else:
                bundle_slugs[slug] = stem

            if slug in skill_slugs:
                collisions.append(f"bundle `{stem}` (/{slug}) shadows skill `/{slug}` (bundle wins)")

    if malformed:
        return {
            "id": "COMMANDS_BUNDLE_MALFORMED",
            "status": "broken",
            "reason": f"{len(malformed)} malformed bundle(s)",
            "detail": malformed + collisions,
        }
    if collisions:
        return {"status": "informational", "reason": f"{len(collisions)} slug collision(s)", "detail": collisions}
    if mirror_used and entries:
        # The mirror evaluated only the platform gate; the environment/apps
        # gates need a live Hermes. Say so instead of letting `healthy` read as
        # full coverage (the same honesty rule the hooks check follows).
        return {
            "status": "informational",
            "reason": "no slug collisions (offline mirror: platforms gate only)",
            "detail": "in a live Hermes process the catalog applies the "
                      "platform, environment and app gates too",
        }
    return {"status": "healthy", "reason": "no slug collisions or malformed bundles", "detail": None}


# --- hooks ----------------------------------------------------------------

def _check_allowlist_json(home=None):
    """Return a broken envelope if ``shell-hooks-allowlist.json`` is present but
    not valid JSON; otherwise ``None`` (no finding).

    Independent of the ``hermes hooks doctor`` summary wording: a malformed
    allowlist is broken even when doctor reports healthy or an unrecognized
    summary.

    Pass an already-resolved *home* when the caller has one (the read-only
    path does) so this does not re-resolve ``$HERMES_HOME`` — outside a live
    Hermes process that resolution stacks a slow ``config path`` subprocess.
    """
    if home is None:
        home = _hermes_home()
    if not home:
        return None
    allowlist = os.path.join(home, constants.HOOKS_ALLOWLIST_FILENAME)
    if not os.path.exists(allowlist):
        return None
    try:
        with open(allowlist, "r", encoding="utf-8") as f:
            json.load(f)
    except Exception:
        return {
            "id": "HOOKS_ALLOWLIST_INVALID",
            "status": "broken",
            "reason": "shell-hooks-allowlist.json is not valid JSON",
            "detail": allowlist,
        }
    return None


def _merge_allowlist_json(result, source_label, home=None):
    """Merge a malformed-allowlist finding into a hooks verdict.

    A malformed ``shell-hooks-allowlist.json`` is real breakage regardless of
    the other verdict — but it must not *replace* that verdict's findings:
    returning the allowlist envelope alone silently dropped them, hiding the
    very problems the user is diagnosing. Shared by the doctor-backed and the
    in-process hooks checks so the two cannot drift.
    """
    allowlist_result = _check_allowlist_json(home)
    if allowlist_result is None:
        return result
    detail = [allowlist_result.get("detail")]
    if result.get("status") in ("broken", "unknown"):
        detail.append(f"{source_label}: {result.get('reason')}")
        extra = result.get("detail")
        if isinstance(extra, list):
            detail.extend(extra)
        elif extra:
            detail.append(str(extra))
    return {
        "id": "HOOKS_ALLOWLIST_INVALID",
        "status": "broken",
        "reason": allowlist_result.get("reason"),
        "detail": detail,
    }


# `AUTH` must not stand alone: a bare `AUTH` word matched `--author` and
# `AUTHOR=Jane Doe`, corrupting the report with no credential involved. But
# dropping it outright also exposed credential-bearing names such as
# `BASIC_AUTH=alice:private-value` and `AUTH_HEADER='Basic ...'` (Greptile
# regression). So keep compound `AUTH` names and exclude the AUTHOR shape.
_CRED_WORDS = (
    r"TOKEN|SECRET|PASSWORD|PASSWD|PWD|API[-_]?KEY|"
    r"ACCESS[-_]?KEY[-_]?ID|CREDENTIAL|"
    r"AUTH(?:ORIZATION|[-_]?(?:TOKEN|KEY|SECRET|BEARER|HEADER|CREDENTIALS?)|S)?"
    r"(?!OR)"
)

# A credential key is a bare name (`API_KEY`), a quoted JSON name
# (`"api_key"`), or an explicit flag (`--api-key`).
# The leading lookbehind anchors a match at the START of a name run. Without it,
# every position inside a long run retried the whole word alternation, which was
# quadratic on a multi-KB token; with it, the run is scanned once and the name
# length stays unbounded (a 65+ char name must still be recognised).
_CRED_KEY = r'(?<![A-Za-z0-9_-])"?[A-Z0-9_-]*(?:' + _CRED_WORDS + r')[A-Z0-9_-]*"?'
# `--user`/`--username` and curl's `--proxy-user` carry HTTP auth too; keep
# them separate so `--user-agent` is not mistaken for a credential flag.
_CRED_FLAG_KEY = (
    r'(?:(?<![\w-])--(?!auth[-_]?(?:mode|type|method)(?:[\s=]|$))[A-Z0-9_-]*(?:' + _CRED_WORDS + r')[A-Z0-9_-]*'
    r'|--(?:proxy-)?user(?:name)?)'
)

# A shell word may concatenate adjacent bare, quoted and escaped segments
# (`top'secret'`, `top\ secret`). Consume every segment but stop at an
# unescaped separator so the next argument is left intact.
# The bare run is ONE character per outer iteration (and the Bearer branch is
# atomic) on purpose: a `(?:[^\s...]+)+` shape lets one long unbroken token be
# partitioned exponentially many ways, which stalled redaction of a 20 KB
# doctor line for tens of seconds.
_CRED_VALUE = (
    r'(?:"(?:(?!\n[ \t]*[\u2717\u26a0])(?:[^"\\]|\\.))*"|\'[^\']*\'|(?>Bearer\s+\S+)|(?:\\.|[^\s,;\'"\\]))+'
)

# Ordinary keys need a real `:` or `=` separator. Requiring it is what stops
# `_CRED_RE` from reading a hook NAME as a credential key: without it,
# `auth-hook PASSWORD="..."` matched `auth-hook` as the key and swallowed only
# the first word of the real value (Greptile regression).
_CRED_RE = re.compile(
    r"(?i)(?P<key>" + _CRED_KEY + r")[ \t]*(?P<sep>[:=])[ \t]*(?P<val>" + _CRED_VALUE + r")"
)

# Flag-style keys (`--api-key ***`, `--user=***`) separate key from value
# with whitespace or `=`.
_CRED_FLAG_RE = re.compile(
    r"(?i)(?P<key>" + _CRED_FLAG_KEY + r")(?:[ \t]*=[ \t]*|[ \t]+)(?P<val>" + _CRED_VALUE + r")"
)

# `-u` is curl's short basic-auth flag, but `python -u` means unbuffered and
# `sort -u` means unique. Mask it only when the value contains the `user:pass`
# separator, so a script path such as `python -u /tmp/hook.py` survives.
_CRED_SHORT_USER_RE = re.compile(
    r"(?i)(?P<key>(?<![\w-])-u)"
    r"(?P<sep>[ \t]*=[ \t]*|[ \t]+|(?=[^\s=]))(?P<val>" + _CRED_VALUE + r")"
)

_BEARER_RE = re.compile(
    # `Authorization: Basic <cred>` / `Authorization: Bearer *** <cred>` — the
    # scheme word and the credential are both dropped; no stray token remains.
    r'(?i)\b(?P<key>Authorization|X-Auth|X-Authorization|Proxy-Authorization)[ \t]*[:=][ \t]*(?:"(?:(?!\n[ \t]*[\u2717\u26a0])(?:[^"\\]|\\.))*"|\'[^\']*\'|(?:[A-Za-z]+\s+)?\S+)'
)
# Standalone bearer credentials (`--oauth2-bearer <jwt>`, `Bearer <token>`) are
# not tied to an Authorization header.
_BEARER_TOKEN_RE = re.compile(
    r'(?i)(?<![\w-])(?:"?Bearer"?|--oauth2-bearer)[ \t]+'
    r'(?P<val>(?:"(?:[^"\\\r\n]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|[^\s"\'])+)'
)
_PROVIDER_KEY_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|sk[-_][A-Za-z0-9_-]{16,})\b")
_URL_CRED_RE = re.compile(r"(?i)\b(?P<scheme>[a-z][a-z0-9+.-]*://)[^/@\s]+@")

# Redaction input budget: a DoS backstop, not a display limit. An over-budget
# stream is replaced by an omission notice instead of being redacted partially:
# a quoted credential that starts inside the prefix but closes past the cut
# would otherwise keep its unmasked beginning.
_REDACT_INPUT_CAP = 32768

_RECORD_MARKERS = "\u2717\u26a0\u2713\u2139"
_RECORD_BOUNDARY_RE = re.compile(r"[ \t]*[" + _RECORD_MARKERS + r"](?=[ \t\r\n]|$)")


def _continuation_spans(text):
    """Spans of backslash-newlines that continue the shell word.

    Quote-aware: a doctor marker at the start of the continuation line is a
    record boundary only when it is outside a quoted credential. A regex
    lookahead cannot know that state, so a password split as
    ``PASSWORD="correct\\`` / ``✗ horse"`` used to stay unfolded and leak the
    tail. Fold inside single/double quotes unconditionally; outside quotes,
    preserve a genuine marker record. Escaped backslash pairs are consumed
    unchanged, matching shell rules.
    """
    spans = []
    quote = None
    i = 0
    length = len(text)
    while i < length:
        char = text[i]
        if char == "\n":
            # A bare newline ends the logical record. Reset quote state so a
            # malformed/unclosed quote in one record cannot swallow a later
            # record's marker as credential text (Qodo finding).
            quote = None
            i += 1
            continue
        if quote is not None:
            if char == "\\":
                if quote == "'" and i + 1 < length and text[i + 1] == "'":
                    # Single quotes have no escapes: the quote closes here.
                    quote = None
                    i += 2
                    continue
                if i + 1 < length and text[i + 1] == "\\":
                    i += 2  # escaped backslash is a literal
                    continue
                if i + 1 < length and text[i + 1] == quote:
                    i += 2  # escaped quote, stays inside the string
                    continue
                j = i + 1
                if j < length and text[j] == "\r":
                    j += 1
                if j < length and text[j] == "\n":
                    spans.append((i, j + 1))
                    i = j + 1
                    continue
                i += 1
                continue
            if char == quote:
                quote = None
            i += 1
            continue
        if char in ("'", '"'):
            quote = char
            i += 1
            continue
        if char == "\\":
            if i + 1 < length and text[i + 1] == "\\":
                i += 2  # escaped backslash is a literal, not a continuation
                continue
            j = i + 1
            if j < length and text[j] == "\r":
                j += 1
            if j < length and text[j] == "\n":
                if _RECORD_BOUNDARY_RE.match(text, j + 1):
                    i = j + 1  # genuine doctor record boundary
                    continue
                spans.append((i, j + 1))
                i = j + 1
                continue
            if i + 1 < length and text[i + 1] not in ("\n", "\r"):
                # Escaped character outside quotes (`\"`, `\'`): the quote is
                # literal and must not open quote state (Qodo finding).
                i += 2
                continue
        i += 1
    return spans


def _redact_hook_matches(pattern, replacement, text):
    """Match logical shell words, replacing only their original source spans.

    A continuation can split a credential key, separator or value. Matching a
    folded view covers each form without changing unrelated doctor evidence.
    Rebuild that view per pass to preserve the existing nested-value ordering.
    """
    if "\\\n" not in text and "\\\r\n" not in text:
        return pattern.sub(replacement, text)

    spans = _continuation_spans(text)
    if not spans:
        return pattern.sub(replacement, text)

    chunks = []
    boundaries = []
    skipped = [0]
    cursor = 0
    for start, end in spans:
        chunks.append(text[cursor:start])
        boundaries.append(start - skipped[-1])
        skipped.append(skipped[-1] + (end - start))
        cursor = end
    chunks.append(text[cursor:])
    logical = "".join(chunks)

    chunks = []
    cursor = 0
    for match in pattern.finditer(logical):
        redacted = replacement(match)
        if redacted == match.group():
            # In particular, python/sort -u are not basic-auth credentials.
            continue
        start = match.start() + skipped[bisect_right(boundaries, match.start())]
        # Map the last matched character, excluding any continuation after it.
        last = match.end() - 1
        end = last + skipped[bisect_right(boundaries, last)] + 1
        chunks.extend((text[cursor:start], redacted))
        cursor = end
    chunks.append(text[cursor:])
    return "".join(chunks)


def _redact_hook_output(text):
    """Strip credential-looking values from `hermes hooks doctor` output.

    The doctor prints configured hook commands, and a command may carry a
    token (`API_KEY=*** `Authorization: Bearer ***`). The report is returned
    into a session that a gateway can deliver to a chat channel, so raw
    stdout cannot be copied through. Hook names, the script path and the
    ✗/⚠ markers are preserved; only the credential VALUE is replaced — never
    the rest of the line.

    The regex set runs over a BOUNDED input (``_REDACT_INPUT_CAP``). An
    over-budget stream is replaced by a fixed omission notice containing no raw
    output: redacting only a prefix could leave a quoted credential's beginning
    unmasked when its closing quote lies past the cut.
    """
    if len(text) > _REDACT_INPUT_CAP:
        return (
            f"[{len(text)} chars of hooks-doctor output omitted: "
            f"over the {_REDACT_INPUT_CAP}-char redaction budget]"
        )
    if not text:
        return text

    def _red(m):
        d = m.groupdict()
        key = d.get("key") or ""
        sep = d.get("sep") or ""
        if not key:
            return m.group(0)
        # Keep the separator's shape: `:` and `=` keep theirs, a whitespace
        # separator becomes a single space so `--api-key***` reads as `--api-key ***`.
        return f"{key}{sep if sep else ' '}***"

    # Flag-style keys FIRST: a quoted flag value may itself contain an
    # assignment or an auth header (`--password "…TOKEN=x"` or
    # `--password "private X-Auth: Bearer abc"`), and masking the whole
    # quoted value first stops the inner rule from consuming part of it and
    # leaving the rest of the password visible (Greptile / CodeRabbit
    # regression). `_BEARER_RE` runs after so an unquoted
    # `Authorization: Bearer <token>` is still masked before `_CRED_RE`.
    text = _redact_hook_matches(_CRED_FLAG_RE, lambda m: f"{m.group('key')} ***", text)
    # Standalone bearer pairs next: the flag rule already masked a quoted value
    # as a whole, so `--password "private Bearer abc"` cannot leak here;
    # an unquoted `"Bearer" <token>` must be masked before `_CRED_RE`
    # consumes the scheme word.
    text = _redact_hook_matches(_BEARER_TOKEN_RE, lambda m: f"{m.group(0).split()[0]} ***", text)
    # Authorization (and common proxy/auth header variants): its value is
    # `scheme credential`, and the generic key rule would otherwise match the
    # header name and leave the token behind.
    text = _redact_hook_matches(_BEARER_RE, lambda m: f"{m.group('key')}=***", text)
    text = _redact_hook_matches(_CRED_RE, _red, text)
    text = _redact_hook_matches(
        _CRED_SHORT_USER_RE,
        lambda m: (
            f"{m.group('key')} ***"
            if ":" in (m.group("val") or "")
            else m.group(0)
        ),
        text,
    )
    text = _redact_hook_matches(_PROVIDER_KEY_RE, lambda m: "***", text)
    text = _redact_hook_matches(_URL_CRED_RE, lambda m: f"{m.group('scheme')}***@", text)
    return text


def check_hooks():
    """Deep hooks check: runs `hermes hooks doctor` and redacts its output.

    The doctor executes each approved hook once with a synthetic payload.
    This is the `--deep` path only; the default is `check_hooks_readonly()`.
    """
    # `hermes hooks doctor` exits 0 even with problems, so we parse its output
    # (rc is not a reliable signal — it is 0 in all cases). Count the U+2717 /
    # U+26A0 markers emitted per hook rather than matching the summary line's
    # exact wording.
    rc, stdout, stderr = _run_hermes(
        list(constants.CLI_HOOKS_DOCTOR_ARGV), timeout=_HOOKS_DOCTOR_TIMEOUT
    )
    safe_stdout = _redact_hook_output(stdout)
    safe_stderr = _redact_hook_output(stderr)
    if rc != 0 or not stdout.strip():
        return {
            "id": "HOOKS_DOCTOR_UNAVAILABLE",
            "status": "unknown",
            "reason": f"`hermes hooks doctor` unavailable or failed (rc={rc})",
            # Keep Hermes stderr as evidence: a timeout surfaces here as
            # rc=-124 with a "timed out after Ns" message naming the cause.
            "detail": (safe_stderr.strip()[:2000] or safe_stdout.strip()[:2000]) or None,
        }
    if constants.HOOKS_DOCTOR_NONE_CONFIGURED in stdout:
        result = {"status": "healthy", "reason": "no shell hooks configured", "detail": None}
    else:
        # U+2717 and U+26A0 are the only stable per-hook markers in the output.
        markers = re.findall(constants.HOOKS_DOCTOR_MARKER_RE, stdout)
        if markers:
            result = {
                "id": "HOOKS_DOCTOR_FINDINGS",
                "status": "broken",
                "reason": f"`hermes hooks doctor` reported {len(markers)} finding(s)",
                "detail": safe_stdout.strip()[:2000],
            }
        elif constants.HOOKS_DOCTOR_HEALTHY_SUMMARY in stdout:
            result = {"status": "healthy", "reason": "hooks doctor passed", "detail": None}
        else:
            # Output ran but matched no known summary pattern — treat as unknown
            # rather than falsely healthy in case Hermes changed its wording.
            result = {
                "id": "HOOKS_DOCTOR_OPAQUE",
                "status": "unknown",
                "reason": "`hermes hooks doctor` output matched no known summary pattern",
                "detail": safe_stdout.strip()[:2000],
            }
    # A malformed allowlist is real breakage regardless of the doctor's verdict —
    # but it must not *replace* the doctor's findings. _merge_allowlist_json
    # keeps both; see its docstring for why merging (not replacing) matters.
    return _merge_allowlist_json(result, "`hermes hooks doctor`")


def _load_shell_hooks():
    """Import ``agent.shell_hooks`` lazily; None when unavailable.

    The plugin runs inside Hermes, so this normally resolves — the same
    fast-path pattern as ``_hermes_home_from_library``. Outside a live Hermes
    process (the hermetic test tier, say) it returns None and callers degrade
    to ``unknown`` instead of crashing.
    """
    try:
        from agent import shell_hooks  # type: ignore

        return shell_hooks
    except Exception:
        return None


def check_hooks_readonly():
    """Inspect configured hooks in-process: no hook runs, no subprocess starts.

    This is the default for every path, including proactive session boundaries
    and the explicit `/hermes-doctor` / `hermes guide` surfaces. The deep
    variant (`--deep`) runs `hermes hooks doctor`, which executes every
    approved hook once with a synthetic payload — correct when the user asked
    for it, wrong for a default they did not opt into. This reads the same
    sources the doctor reads — configured hooks
    (`iter_configured_hooks`, which parses without registering), consent state
    (`allowlist_entry_for`) and the exec bit (`script_is_executable`) — and
    reports the static subset of findings. Deeper doctor checks (mtime drift,
    live execution) stay behind `--deep`.
    """
    shell_hooks = _load_shell_hooks()
    if shell_hooks is None:
        return {
            "id": "HOOKS_INSPECTION_UNAVAILABLE",
            "status": "unknown",
            "reason": "agent.shell_hooks unavailable; hooks not inspected",
            "detail": None,
        }
    # Resolve config from the library-derived home only — no CLI fallback.
    # A proactive boundary must not start a subprocess.
    home = _hermes_home_from_library()
    if not home:
        return {
            "id": "HOME_UNRESOLVED",
            "status": "unknown",
            "reason": "hermes home not resolvable; hooks not inspected",
            "detail": None,
        }
    config_path = os.path.join(home, constants.CONFIG_FILENAME)
    if not os.path.lexists(config_path):
        # Home is known, so a malformed allowlist is still resolvable: merge
        # it in rather than letting `unknown` hide a real `broken`.
        return _merge_allowlist_json({
            "id": "HOOKS_CONFIG_NOT_FOUND",
            "status": "unknown",
            "reason": "config.yaml not found at library-derived home; hooks not inspected",
            "detail": None,
        }, "in-process hooks inspection", home)
    data, _, _ = _read_config_source(config_path)
    if data is None:
        return _merge_allowlist_json({
            "id": "HOOKS_CONFIG_UNREADABLE",
            "status": "unknown",
            "reason": "config not readable; hooks not inspected",
            "detail": None,
        }, "in-process hooks inspection", home)
    try:
        specs = shell_hooks.iter_configured_hooks(data)
    except Exception as exc:
        return _merge_allowlist_json({
            "id": "HOOKS_INSPECTION_FAILED",
            "status": "unknown",
            "reason": f"hooks config could not be inspected ({type(exc).__name__})",
            "detail": None,
        }, "in-process hooks inspection", home)
    if not specs:
        # Annotated broadly: `detail` is a list in the findings branch below
        # and None here; mypy joins the branch assignments otherwise.
        result: dict = {"status": "healthy", "reason": "no shell hooks configured", "detail": None}
    else:
        findings = []
        for spec in specs:
            try:
                allowlisted = (
                    shell_hooks.allowlist_entry_for(spec.event, spec.command) is not None
                )
                executable = shell_hooks.script_is_executable(spec.command)
            except Exception as exc:
                findings.append(f"{spec.event}: inspection failed ({type(exc).__name__}: {exc})")
                continue
            if not executable:
                findings.append(f"{spec.event}: script not executable")
            if not allowlisted:
                findings.append(
                    f"{spec.event}: not allowlisted — will not fire until approved "
                    f"(run the agent interactively and approve at the TTY prompt, "
                    f"or use `--accept-hooks` which approves all hooks)"
                )
        if findings:
            result = {
                "id": "HOOKS_FINDINGS",
                "status": "broken",
                "reason": f"{len(findings)} hook finding(s)",
                "detail": findings,
            }
        else:
            result = {
                "status": "healthy",
                "reason": f"{len(specs)} shell hook(s) allowlisted and executable",
                "detail": None,
            }
    return _merge_allowlist_json(result, "in-process hooks inspection", home)


# --- plugins --------------------------------------------------------------

def _bundled_plugins_dir():
    """Resolve the bundled plugins directory the loader scans, or None.

    Uses Hermes' own resolver so nested category layouts (browser/, image_gen/,
    model-providers/, platforms/, ...) resolve exactly as the loader does. The
    import is dynamic (importlib) so it stays mypy-clean and the check still
    runs when imported outside a live Hermes process (e.g. in a unit test).
    """
    try:
        resolver = getattr(importlib.import_module("hermes_cli.plugins"), "get_bundled_plugins_dir")
        return str(resolver())
    except Exception:
        return None


def _manifest_name(value, d):
    """Return a manifest ``name`` as a non-empty string, or None if malformed.

    A missing/empty name falls back to the directory basename (the existing
    manifest contract). Any other type — a list, number, mapping — is not a
    usable identifier: returning it would make the collector feed an
    unhashable value into ``set``/``sorted`` and crash the check.

    Non-empty strings are returned unchanged, including padded names: Hermes
    preserves the manifest name when it gates `plugins.enabled`, so stripping
    here would make `name: "  foo  "` match `enabled: [foo]` while the loader
    does not.
    """
    if value is None:
        return os.path.basename(d)
    if not isinstance(value, str):
        return None
    return value or os.path.basename(d)


def _read_plugin_meta(d):
    """Return a directory plugin's ``(name, kind)``, or None if none exists.

    Accepts ``plugin.yaml`` then ``plugin.yml`` (mirroring
    ``plugins_cmd._read_manifest_info``), then falls back to portable
    ``plugin.json`` Agent Plugin packages — Hermes's own ``scan_directory``
    resolves all three, so a ``plugin.json``-only plugin that is enabled and
    loaded must not be reported as missing. The portable schema is a flat
    mapping with a top-level ``name`` (see ``hermes_cli.agent_plugins``).

    ``kind`` is needed by the fallback opt-in notes: exclusive and
    model-provider plugins are selected by a category key, never by
    ``plugins.enabled``, so advising the reader to enable them is wrong.
    """
    for ext in ("plugin.yaml", "plugin.yml"):
        manifest_file = os.path.join(d, ext)
        if os.path.isfile(manifest_file):
            try:
                with open(manifest_file, "r", encoding="utf-8") as f:
                    manifest = yaml.safe_load(f)
            except Exception:
                # Unparseable manifest: not a usable plugin (mirrors the
                # plugin.json path below, which returns None on corrupt JSON).
                # A corrupt manifest must not fall back to the basename and
                # report a broken plugin as healthy/discovered.
                return None
            if manifest is None:
                manifest = {}
            if not isinstance(manifest, dict):
                # List/scalar root has no `name` mapping: unusable as a manifest.
                return None
            name = _manifest_name(manifest.get("name"), d)
            if name is None:
                return None
            kind = manifest.get("kind")
            return name, kind if isinstance(kind, str) else ""
    portable = os.path.join(d, "plugin.json")
    if os.path.isfile(portable):
        try:
            with open(portable, "r", encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception:
            # Malformed JSON / unreadable file: not a usable plugin manifest.
            return None
        if isinstance(manifest, dict):
            name = _manifest_name(manifest.get("name"), d)
            if name is None:
                return None
            kind = manifest.get("kind")
            return name, kind if isinstance(kind, str) else ""
    return None


def _read_plugin_manifest(d):
    """Return a directory plugin's manifest ``name``, or None if none exists."""
    meta = _read_plugin_meta(d)
    return meta[0] if meta is not None else None


def _collect_plugin_ids(root, prefix, depth, skip_names, seen, by_dir=None):
    """Recursively collect discoverable plugin identifiers, mirroring
    ``plugins_cmd._scan_level``: a plugin resolves by its manifest ``name`` or
    its path-derived ``key`` (``<category>/<dirname>``). Both are added to
    *seen* so ``plugins.enabled`` matches by name or key alike.

    When *by_dir* is given, each resolved ``dirpath -> (name, kind)`` is also
    recorded there so callers needing per-directory metadata (the opt-in notes
    loop) do not re-walk and re-parse every manifest.
    """
    if not root or not os.path.isdir(root):
        return
    for d in sorted(os.listdir(root)):
        dpath = os.path.join(root, d)
        if not os.path.isdir(dpath):
            continue
        if depth == 0 and skip_names and d in skip_names:
            continue
        meta = _read_plugin_meta(dpath)
        if meta is not None:
            name, _kind = meta
            key = f"{prefix}/{d}" if prefix else name
            seen.add(name)
            seen.add(key)
            if by_dir is not None:
                by_dir[dpath] = meta
            continue
        if depth >= 1:
            continue
        sub_prefix = f"{prefix}/{d}" if prefix else d
        _collect_plugin_ids(dpath, sub_prefix, depth + 1, set(), seen, by_dir)



def _upstream_manifests(home):
    """Directory manifests from Hermes' own discovery, or None when unavailable.

    ``collect_directory_manifests()`` is the loader's import-free scan: it
    applies the real bundled skip set and the real user scan, and every
    manifest carries ``name``/``key``/``kind``/``source``/``path``. Using it
    keeps `plugins.enabled` judged against what Hermes actually discovers
    instead of a second, drift-prone copy of that logic.

    Only when the loader's home is OUR home: a test or profile whose config
    is stubbed would otherwise be judged against another profile's plugins.
    On that mismatch (and when the module is absent, as in unit tests) the
    caller falls back to the mirror, which cannot infer ``kind`` — the
    upstream path is the one that knows an exclusive provider from a
    standalone plugin.
    """
    try:
        from hermes_cli.plugins_discovery import collect_directory_manifests  # type: ignore[import-not-found]  # noqa: I001
        from hermes_constants import get_hermes_home

        if os.path.realpath(str(get_hermes_home())) != os.path.realpath(home):
            return None
        return list(collect_directory_manifests())
    except Exception:
        return None



def _skipped_category_ids(bundled_root):
    """Map ids under the bundled sub-category dirs to their category name.

    Upstream excludes these dirs from `collect_directory_manifests()`, so a
    manifest under one is absent from the manifest list even though the
    directory exists. Reading just these dirs names the real activation path
    instead of reporting the plugin as missing.
    """
    found: dict[str, str] = {}
    if not bundled_root:
        return found
    for category in constants.PLUGIN_SUBCATEGORY_DIRS:
        category_dir = os.path.join(bundled_root, category)
        if not os.path.isdir(category_dir):
            continue
        ids: set[str] = set()
        _collect_plugin_ids(category_dir, category, 1, set(), ids)
        for ident in ids:
            found.setdefault(ident, category)
    return found


def _manifest_ids(manifest):
    """String identifiers from a loader manifest (``name`` and ``key``).

    Upstream does not validate the manifest name type, so a malformed
    ``name: [a, b]`` can reach this path even though our own reader rejects
    it. Only strings are identifiers: returning a list would make the caller's
    ``set`` construction raise and turn the whole check into CHECK_CRASHED.
    """
    ids = []
    for attr in ("name", "key"):
        value = getattr(manifest, attr, None)
        if isinstance(value, str) and value:
            ids.append(value)
    return ids


def _plugins_from_manifests(manifests, enabled, disabled, plugins_root, bundled_root):
    """Judge `plugins.enabled` against the loader's own manifests.

    A resolved manifest is not the same as a usable entry: `exclusive` and
    `model-provider` kinds are selected by their category, and a bundled
    `backend`/`platform` loads without an entry. Those cases must not be
    reported healthy (the entry is inert) or missing (the manifest exists).
    """
    by_id = {}
    user_ids = set()
    for manifest in manifests:
        ids = _manifest_ids(manifest)
        for ident in ids:
            by_id[ident] = manifest
        if getattr(manifest, "source", "") != "bundled":
            user_ids.update(ids)

    skipped_ids = None  # scanned on first unresolved id, not on every run

    broken = []
    notes = []
    advisories = []
    bundled_only = []
    for name in sorted(enabled):
        if name in constants.PLUGIN_SUBCATEGORY_DIRS and name not in user_ids:
            # A bare sub-category name is not a plugin id — those dirs use
            # their own selection keys. But a *user* manifest may legitimately
            # carry that name (e.g. a plugin called `delegation`), so only skip
            # when no user manifest defines it. Note the correct activation
            # path instead of letting the entry look healthy.
            notes.append(
                f"`{name}` is a sub-category directory; it activates via its "
                "own selection key, not plugins.enabled"
            )
            continue
        if name in disabled:
            continue  # Hermes' disabled deny-list wins over enabled
        manifest = by_id.get(name)
        if manifest is None:
            if skipped_ids is None:
                skipped_ids = _skipped_category_ids(bundled_root)
            category = skipped_ids.get(name)
            if category:
                broken.append(
                    f"`{name}` is a plugin under `plugins/{category}/`; it activates "
                    "via that category's selection key, not plugins.enabled"
                )
            else:
                broken.append(
                    f"`{name}` is enabled but no matching plugin manifest was found"
                )
            continue
        kind = getattr(manifest, "kind", "") or ""
        source = getattr(manifest, "source", "")
        if kind == "exclusive":
            broken.append(
                f"`{name}` is an exclusive {source} plugin; it activates via its "
                "category's selection key (for example memory.provider), not "
                f"`{constants.CONFIG_PLUGINS_SECTION}.{constants.CONFIG_PLUGINS_ENABLED}`"
            )
        elif kind == "model-provider":
            advisories.append(
                f"`{name}` is a model provider; it is selected by provider config "
                "or --provider, not plugins.enabled"
            )
        elif source == "bundled" and kind in {"backend", "platform"}:
            advisories.append(
                f"`{name}` is a bundled {kind}; it loads without a plugins.enabled entry"
            )
        elif name not in user_ids:
            # Resolves via the bundled dir only: absent from the user plugins
            # dir by design. Named explicitly so neither users nor models
            # misdiagnose it as missing.
            bundled_only.append(name)

    notes.extend(_user_dir_notes(manifests, plugins_root, enabled, disabled))

    if bundled_only:
        names = ", ".join(f"`{n}`" for n in bundled_only)
        verb = "resolves" if len(bundled_only) == 1 else "resolve"
        bundled_note = [
            (f"{names} {verb} via the bundled plugins dir "
            "(absent from the user plugins dir — expected)")
        ]
    else:
        bundled_note = []
    if broken:
        return {
            "id": "PLUGINS_MISSING_OR_BROKEN",
            "status": "broken",
            "reason": f"{len(broken)} enabled plugin(s) missing or broken",
            "detail": broken + notes + advisories + bundled_note,
        }
    if notes:
        return {
            "status": "informational",
            "reason": f"{len(notes)} plugin(s) not enabled",
            "detail": notes + advisories + bundled_note,
        }
    if advisories:
        return {
            "status": "informational",
            "reason": f"{len(advisories)} plugin activation note(s)",
            "detail": advisories + bundled_note,
        }
    if bundled_note:
        return {
            "status": "informational",
            "reason": "enabled plugins resolve via the bundled dir",
            "detail": bundled_note,
        }
    return {
        "status": "healthy",
        "reason": "plugins consistent with enable list",
        "detail": sorted(enabled),
    }


def _user_dir_notes(manifests, plugins_root, enabled, disabled):
    """Manifest-bearing top-level user-dir plugins that are neither enabled nor disabled."""
    notes = []
    seen = set()
    for manifest in manifests:
        if getattr(manifest, "source", "") != "user":
            continue
        path = getattr(manifest, "path", "") or ""
        # normcase: on Windows $HERMES_HOME is commonly spelled with different
        # casing than the manifest path (C:\Users\... vs c:\users\...), and a
        # raw string compare would silently drop every opt-in note.
        if (os.path.normcase(os.path.dirname(os.path.abspath(path)))
                != os.path.normcase(os.path.abspath(plugins_root))):
            continue
        kind = getattr(manifest, "kind", "") or ""
        if kind in {"exclusive", "model-provider"}:
            # Selected by a category key (memory.provider, provider config),
            # never by plugins.enabled; "opt-in" would tell the reader to
            # enable something that cannot load that way.
            continue
        name = getattr(manifest, "name", None)
        key = getattr(manifest, "key", None)
        if not isinstance(name, str) or not name or name in seen:
            continue
        if not isinstance(key, str):
            key = None
        seen.add(name)
        # Both identifiers gate the plugin: a directory-derived key can be the
        # string in `plugins.enabled` even when it differs from the name.
        if (name not in enabled and (key is None or key not in enabled)
                and name not in disabled
                and (key is None or key not in disabled)):
            notes.append(f"`{name}` discovered but not enabled (opt-in)")
    return notes


def check_plugins(manifests=None):
    path, data = _read_config()
    home = _hermes_home()
    if not path or data is None or not home:
        return {
            "id": "CONFIG_UNREADABLE",
            "status": "unknown",
            "reason": "cannot read config",
            "detail": path,
        }

    plugins_cfg = data.get(constants.CONFIG_PLUGINS_SECTION)
    if plugins_cfg is None:
        plugins_cfg = {}
    if not isinstance(plugins_cfg, dict):
        # Mirror the MCP check: a present-but-not-a-mapping section is
        # broken, not silently healthy. A string/list here means the loader
        # reads nothing while the user believes plugins are configured.
        return {
            "id": "PLUGINS_CONFIG_SHAPE",
            "status": "broken",
            "reason": f"`{constants.CONFIG_PLUGINS_SECTION}` must be a mapping, "
            f"got {type(plugins_cfg).__name__}",
            "detail": path,
        }
    # Hermes accepts only lists for these keys; a scalar is malformed and the
    # loader ignores it. Report that shape instead of silently treating the
    # scalar as an active (or denied) plugin.
    for key in (constants.CONFIG_PLUGINS_ENABLED, constants.CONFIG_PLUGINS_DISABLED):
        value = plugins_cfg.get(key)
        if value is not None and not isinstance(value, list):
            return {
                "id": "PLUGINS_CONFIG_SHAPE",
                "status": "broken",
                "reason": f"`{constants.CONFIG_PLUGINS_SECTION}.{key}` must be a "
                f"list, got {type(value).__name__}",
                "detail": path,
            }
    enabled = _as_name_set(plugins_cfg.get(constants.CONFIG_PLUGINS_ENABLED))
    disabled = _as_name_set(plugins_cfg.get(constants.CONFIG_PLUGINS_DISABLED))

    plugins_root = os.path.join(home, "plugins")

    # Prefer the loader's own discovery when it is importable (the normal
    # in-session case): it carries `kind` and `source`, which `plugin.yaml`
    # alone cannot provide — bundled memory providers declare no `kind:` and
    # upstream derives `exclusive` from their source. The local mirror below
    # stays as the fallback for unit tests and builds without the module.
    upstream = manifests if manifests is not None else _upstream_manifests(home)
    if upstream is not None:
        return _plugins_from_manifests(
            upstream, enabled, disabled, plugins_root, _bundled_plugins_dir()
        )

    skip = set(constants.PLUGIN_SUBCATEGORY_DIRS)

    # Collect every plugin the loader can see — the user dir *and* the bundled
    # dir (with its category sub-layouts) — by both manifest name and key. This
    # is what makes enabled bundled plugins (e.g. `disk-cleanup`)
    # resolvable instead of being falsely flagged missing.
    # User and bundled ids stay segregated: the bundled-only note must not
    # claim a plugin the user dir already provides (by name or by nested
    # path-derived key), and Hermes' disabled deny-list wins over enabled.
    user_known: set[str] = set()
    user_manifests: dict[str, tuple[str, str]] = {}
    _collect_plugin_ids(plugins_root, "", 0, set(), user_known, user_manifests)
    # Subcategory dirs resolve by their own selection keys (memory.provider,
    # context.engine, image_gen.provider, --provider), never plugins.enabled, so
    # their contents are not discoverable ids. Names come from constants.py,
    # which is the single source of truth for values that drift upstream.
    bundled_known: set[str] = set()
    _collect_plugin_ids(
        _bundled_plugins_dir(), "", 0, set(constants.PLUGIN_SUBCATEGORY_DIRS), bundled_known
    )
    known = user_known | bundled_known

    broken = []
    bundled_only = []
    notes = []
    skipped_ids = None  # scanned on first unresolved id, not on every run
    for name in sorted(enabled):
        if name in skip and name not in user_known:
            # A bare sub-category name is not a plugin id. A user manifest with
            # that name is a real plugin and must still be judged.
            notes.append(
                f"`{name}` is a sub-category directory; it activates via its "
                "own selection key, not plugins.enabled"
            )
            continue
        if name in disabled:
            continue  # Hermes' disabled deny-list wins over enabled
        if name not in known:
            if skipped_ids is None:
                skipped_ids = _skipped_category_ids(_bundled_plugins_dir())
            category = skipped_ids.get(name)
            if category:
                broken.append(
                    f"`{name}` is a plugin under `plugins/{category}/`; it activates "
                    "via that category's selection key, not plugins.enabled"
                )
            else:
                broken.append(
                    f"`{name}` is enabled but no matching plugin manifest was found"
                )
        elif name not in user_known:
            # Resolves via the bundled dir only: absent from the user plugins
            # dir by design. Named explicitly so neither users nor models
            # misdiagnose it as missing.
            bundled_only.append(name)

    if os.path.isdir(plugins_root):
        for entry in sorted(os.listdir(plugins_root)):
            if entry.startswith(".") or entry == "__pycache__":
                continue
            dpath = os.path.join(plugins_root, entry)
            if not os.path.isdir(dpath):
                continue
            # Reuse the single walk above: re-parsing every manifest here
            # doubled the I/O per run.
            manifest_meta = user_manifests.get(dpath)
            if manifest_meta is None:
                # No manifest — not a plugin. Hermes does not load it either, so
                # reporting a stray state/vendor directory would be noise.
                continue
            manifest_name, kind = manifest_meta
            if kind in {"exclusive", "model-provider"}:
                # Selected by a category key, never plugins.enabled: the same
                # suppression `_user_dir_notes()` applies on the upstream path.
                continue
            # Match on the manifest name, which is what `plugins.enabled` keys
            # on; the directory basename is not a reliable identifier.
            if manifest_name not in enabled and manifest_name not in disabled:
                notes.append(f"`{manifest_name}` discovered but not enabled (opt-in)")

    if bundled_only:
        names = ", ".join(f"`{n}`" for n in bundled_only)
        verb = "resolves" if len(bundled_only) == 1 else "resolve"
        bundled_note = [
            (f"{names} {verb} via the bundled plugins dir "
            "(absent from the user plugins dir — expected)")
        ]
    else:
        bundled_note = []
    if broken:
        return {
            "id": "PLUGINS_MISSING_OR_BROKEN",
            "status": "broken",
            "reason": f"{len(broken)} enabled plugin(s) missing or broken",
            "detail": broken + notes + bundled_note,
        }
    if notes:
        return {"status": "informational", "reason": f"{len(notes)} plugin(s) not enabled", "detail": notes + bundled_note}
    if bundled_note:
        return {"status": "informational", "reason": "enabled plugins resolve via the bundled dir", "detail": bundled_note}
    return {"status": "healthy", "reason": "plugins consistent with enable list", "detail": sorted(enabled)}


# --- memory ---------------------------------------------------------------

_MEM_USER_LEAD = re.compile(
    # "User <pref/identity-verb> …" reads as a user-profile fact; bare "User …"
    # does not ("User authentication uses OAuth" is a legitimate agent note),
    # so the profile keyword must follow "user" directly.
    r"^\s*(?:the\s+)?user\s+"
    r"(?:prefers?|wants?|likes?|dislikes?|hates?|loves?|identity|gets?|has|"
    r"works?|rejects?|uses?|understands?|demands?|merges?|avoids?|tolerates?|"
    r"expects?|does)\b",
    re.IGNORECASE,
)
_MEM_DATE_LEAD = re.compile(r"^\s*\[\d{4}-\d{2}-\d{2}\]")

# Reverse mis-target: environment/project context parked in USER.md. The lead
# must be an environment noun (or an absolute path/URL) — a profile line may
# legitimately mention a project by name ("User maintains project atlas"), so
# a bare "project" anywhere is not enough. The lookahead keeps hyphenated
# compounds ("project-based learning") from matching.
_MEM_ENV_LEAD = re.compile(
    r"^\s*(?:\[\d{4}-\d{2}-\d{2}\]\s*)?"
    r"(?:"
    r"(?:the\s+)?(?:project|repo|repository|workspace|codebase|environment|"
    r"build|ci|deploy(?:ment)?|branch|remote|endpoint|config(?:uration)?|"
    r"path|directory|folder|tool|command|pipeline|service|gateway)"
    r"(?=\s*:|\s+(?:builds?|runs?|uses?|lives?|is|are|has|requires?|needs?|"
    r"deploys?|targets?|fails?|passes?|breaks?)\b)"
    r"|user\s+(?:auth(?:entication)?|session|accounts?|database|api|cli|config)\b"
    r"|(?:/Users/|/home/|~/|https?://|[A-Za-z]:[\\/]|[\\/]{2}[^\s\\/]+[\\/])"
    r")",
    re.IGNORECASE,
)
_WS_NORM = re.compile(r"[\s\W_]+", re.UNICODE)


def _mem_tokens(entry):
    """Normalize an entry into a token set for near-duplicate comparison."""
    return frozenset(_WS_NORM.split(_WS_NORM.sub(" ", entry.lower()).strip())) - {""}


def _memory_limit(data, store):
    """Return the configured char limit for a store (defaults mirror upstream)."""
    mem_cfg = data.get(constants.CONFIG_MEMORY_SECTION) if isinstance(data, dict) else None
    key = "memory_char_limit" if store == "MEMORY.md" else "user_char_limit"
    default = constants.MEMORY_CHAR_LIMIT_DEFAULT if store == "MEMORY.md" else constants.USER_CHAR_LIMIT_DEFAULT
    if isinstance(mem_cfg, dict):
        value = mem_cfg.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return default


def check_memory_hygiene():
    """Read-only hygiene audit of the built-in memory stores (MEMORY.md/USER.md).

    Complements `hermes memory status` (which reports provider/store health)
    with content-level findings: over-limit stores, exact/near-duplicate
    entries, user-preference entries mis-targeted into the agent-notes store,
    environment/project entries mis-targeted into the profile store, and an
    undated dynamic store. Never mutates anything.

    Complexity note: near-duplicate detection is O(n^2) over entries, capped
    at MEMORY_NEAR_DUP_ENTRY_CAP tokenized entries; exact duplicates use a
    Counter. The configured char limits (~2,200) do NOT bound entry counts —
    over-limit files are reported as broken and scanned only up to the cap, so
    an over-limit store cannot stall a session boundary.
    """
    home = _hermes_home()
    if not home:
        return {
            "id": "HOME_UNRESOLVED",
            "status": "unknown",
            "reason": "cannot resolve $HERMES_HOME",
            "detail": None,
        }
    config_path, data = _read_config()
    # Configured limits are unknown when the config was refused: skip the
    # limit comparison but keep the content checks below.
    limit_refused = data is None and bool(_store().get("config_refusal"))

    memories_dir = os.path.join(home, "memories")
    broken = []
    notes = []
    if limit_refused:
        notes.append(
            f"memory limits not verified: config.yaml at {config_path} was not parsed"
        )
    missing = []
    stores_present = 0

    for store in constants.BUILTIN_MEMORY_STORES:
        store_path = os.path.join(memories_dir, store)
        if not os.path.isfile(store_path):
            missing.append(store)
            continue
        stores_present += 1
        try:
            with open(store_path, "r", encoding="utf-8") as f:
                text = f.read()
        except Exception as exc:
            broken.append(f"{store}: unreadable ({type(exc).__name__})")
            continue

        entries = [e.strip() for e in text.split(f"\n{constants.MEMORY_ENTRY_DELIMITER}\n") if e.strip()]
        limit = _memory_limit(data, store)
        # Match the runtime's own measurement: Hermes counts the delimiter-joined
        # entries (memory_tool_store.py: `len(ENTRY_DELIMITER.join(entries))`),
        # not the raw file bytes. Using `len(text)` counted trailing separators /
        # stray whitespace and could report "over limit" for a store the runtime
        # would still accept.
        size = len(f"\n{constants.MEMORY_ENTRY_DELIMITER}\n".join(entries))

        if not limit_refused:
            if size > limit:
                broken.append(
                    f"{store}: {size}/{limit} chars — over limit; "
                    "writes will be rejected or evicted (consolidate: remove/merge stale entries)"
                )
            elif size > 0.85 * limit:
                notes.append(f"{store}: {size}/{limit} chars — approaching limit")

        # Exact duplicates (the tool's own rejection is exact-match, so these
        # can only appear via replace/manual edits — still worth flagging).
        # Counter, not list.count per element: the latter is O(n^2) full-string
        # compares on every proactive session boundary.
        counts = collections.Counter(entries)
        exact_dups = sorted(e for e, n in counts.items() if n > 1)
        for e in exact_dups[:3]:
            broken.append(f"{store}: exact duplicate entry ({e[:60]}…) — remove one copy")

        # Near-duplicates: normalized token-set overlap on entries >20 chars.
        # Capped: the pairwise pass is O(n^2) and char limits do not bound
        # entry counts, so an over-limit store could stall a session boundary.
        # Built incrementally so entries past the cap are never tokenized.
        tokenized: list[tuple[int, frozenset]] = []
        truncated = False
        for i, e in enumerate(entries):
            if len(e) <= 20:
                continue
            if len(tokenized) >= constants.MEMORY_NEAR_DUP_ENTRY_CAP:
                truncated = True
                break
            tokenized.append((i, _mem_tokens(e)))
        reported_pairs = set()
        near_dups = 0
        for a in range(len(tokenized)):
            for b in range(a + 1, len(tokenized)):
                ia, ta = tokenized[a]
                ib, tb = tokenized[b]
                if not ta or not tb:
                    continue
                overlap = len(ta & tb) / len(ta | tb)
                if overlap >= 0.8 and (ia, ib) not in reported_pairs:
                    reported_pairs.add((ia, ib))
                    near_dups += 1
                    if near_dups <= 3:
                        notes.append(
                            f"{store}: entries #{ia + 1} and #{ib + 1} are near-duplicates "
                            f"({overlap:.0%} overlap) — merge into one"
                        )
        if near_dups > 3:
            notes.append(f"{store}: {near_dups} near-duplicate pair(s) total")
        if truncated:
            notes.append(
                f"{store}: near-duplicate scan capped at "
                f"{constants.MEMORY_NEAR_DUP_ENTRY_CAP} entries (store over limit?)"
            )

        # Mis-target: user-profile facts in the agent-notes store. Only checked
        # on MEMORY.md — USER.md leading with "User" is correct, not a finding.
        if store == "MEMORY.md":
            mis_targets = [e for e in entries if _MEM_USER_LEAD.match(e)]
            for e in mis_targets[:3]:
                notes.append(
                    f"{store}: entry reads like a user-profile fact ({e[:50]}…) — "
                    "it belongs in USER.md (target=user), where it loads for every session too"
                )
            if len(mis_targets) > 3:
                notes.append(f"{store}: {len(mis_targets)} user-profile entry(ies) total")

        # Reverse mis-target: environment/project facts in the profile store.
        # A note, not broken: the profile budget (1375 chars) is the scarce one,
        # so project context parked here crowds out the identity facts.
        if store == "USER.md":
            env_entries = [e for e in entries if _MEM_ENV_LEAD.match(e)]
            if env_entries:
                n = len(env_entries)
                if n == 1:
                    notes.append(
                        f"{store}: an entry reads like environment/project context — "
                        "it belongs in MEMORY.md (target=memory), dated [YYYY-MM-DD]"
                    )
                else:
                    notes.append(
                        f"{store}: {n} entries read like environment/project context — "
                        "they belong in MEMORY.md (target=memory), dated [YYYY-MM-DD]"
                    )
            if len(env_entries) > 3:
                notes.append(f"{store}: {len(env_entries)} environment/project entry(ies) total")

        # Dynamic store benefits from entry dates (staleness tracking): report
        # every undated entry, not just an all-undated store.
        if store == "MEMORY.md" and entries:
            undated = [e for e in entries if not _MEM_DATE_LEAD.match(e)]
            if len(undated) == len(entries):
                notes.append(
                    f"{store}: no entry has a [YYYY-MM-DD] date prefix — "
                    "dating entries makes staleness checkable"
                )
            elif undated:
                notes.append(
                    f"{store}: {len(undated)} of {len(entries)} entries lack a "
                    "[YYYY-MM-DD] date prefix — dating entries makes staleness checkable"
                )

    if broken:
        return {
            "id": "MEMORIES_ISSUES",
            "status": "broken",
            "reason": f"{len(broken)} memory issue(s)",
            "detail": broken + notes,
        }
    if stores_present == 0:
        return {"status": "healthy", "reason": "no memory files yet (nothing to audit)", "detail": memories_dir}
    if limit_refused:
        # Content checks above still ran; confirmed issues (broken) win, but
        # unchecked limits must not read as a clean result.
        return {
            "id": "CONFIG_UNREADABLE",
            "status": "unknown",
            "reason": "cannot read config; memory limits not verified",
            "detail": notes,
        }
    for store in missing:
        notes.append(f"{store}: not created yet (Hermes creates it on first write)")
    if notes:
        return {"status": "informational", "reason": f"{len(notes)} memory note(s)", "detail": notes}
    return {"status": "healthy", "reason": "memory stores within limits, no hygiene findings", "detail": memories_dir}


# --- session loop-signature audit ------------------------------------------

# A runaway research/agentic session (observed incident, log timestamps
# 2026-10-16 local: 47-turn session, 20+ tool-turns/turn, 70K+ input
# tokens/call on a free-tier default model) leaves a recognizable signature
# in logs/agent.log: repeated heavy turns, large context resends,
# alternation repairs after interrupts. Thresholds below are ours (not
# upstream drift) — set from that incident with headroom.
#
# Log-shape anchor (re-check if Hermes changes its logging): "Turn ended"
# lines are emitted by agent/turn_finalizer.py, "API call #N: model=...
# in=..." lines by agent/turn_usage.py, both under the
# agent.conversation_loop logger with the session id in [...] brackets
# (API lines) or session= (turn lines).
_SESSION_LOG_TAIL_LINES = 3000
_SESSION_RECENT_LINES = 1000
_SESSION_LOOP_MIN_TURNS = 15
_SESSION_LOOP_MIN_API_CALLS = 20
_SESSION_LOOP_MIN_HEAVY_TURNS = 3
_SESSION_LOOP_MIN_STREAK = 10
_SESSION_LOOP_MIN_TOOL_TURNS = 10
_SESSION_LOOP_MIN_INPUT_TOKENS = 40000
_SESSION_ELEVATED_MIN_TURNS = 8

_TURN_END_RE = re.compile(
    r"Turn ended:.*?tool_turns=(\d+).*?session=(\S+)"
)
_API_CALL_RE = re.compile(
    r"\[(\S+)\] agent\.conversation_loop: API call #\d+: model=(\S+).*?in=(\d+)"
)
_REPAIR_RE = re.compile(
    r"(?:alternation repair|Repaired \d+ message-alternation violations)"
    r".*?session=([^\s)]+)"
)


def _read_log_tail(path, max_lines):
    """Read the last lines by seeking backwards, avoiding a full log scan.

    Decode after joining blocks so a UTF-8 character crossing a block boundary
    survives. Count universal newlines as the original text reader does, and
    read one extra newline to discard any incomplete first line.
    """
    blocks: list[bytes] = []
    newlines = 0
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        position = fh.tell()
        while position and newlines <= max_lines:
            size = min(position, 65536)
            position -= size
            fh.seek(position)
            block = fh.read(size)
            newlines += block.count(b"\n") + block.count(b"\r") - block.count(b"\r\n")
            if blocks and block.endswith(b"\r") and blocks[-1].startswith(b"\n"):
                newlines -= 1
            blocks.append(block)
    text = b"".join(reversed(blocks)).decode("utf-8", errors="replace")
    return list(collections.deque(io.StringIO(text, newline=None), maxlen=max_lines))


def _session_stats(lines):
    """Aggregate per-session loop signals from agent.log lines.

    Returns {session_id: {turns, api_calls, heavy_turns, max_streak,
    max_in_tokens, repairs, free_model, last_seen}}. Interrupted turns never
    emit "Turn ended", so api_calls and the uninterrupted-API-call streak
    are the primary volume signals for sessions that keep getting
    interrupted — exactly the looping shape. heavy_turns counts turns with
    >= _SESSION_LOOP_MIN_TOOL_TURNS tool calls so one heavy turn plus one
    big (unrelated) context call cannot trip the signature. Never raises on
    malformed lines — a diagnostic must survive the logs it exists to
    diagnose.
    """
    stats: dict[str, dict[str, int | bool]] = {}

    def _bucket(session):
        return stats.setdefault(
            session,
            {"turns": 0, "api_calls": 0, "heavy_turns": 0, "streak": 0,
             "max_streak": 0, "max_in_tokens": 0, "repairs": 0,
             "free_model": False, "last_seen": 0},
        )

    for idx, line in enumerate(lines):
        try:
            m = _TURN_END_RE.search(line)
            if m:
                s = _bucket(m.group(2))
                s["turns"] += 1
                if int(m.group(1)) >= _SESSION_LOOP_MIN_TOOL_TURNS:
                    s["heavy_turns"] += 1
                s["streak"] = 0
                s["last_seen"] = idx
                continue
            m = _API_CALL_RE.search(line)
            if m:
                s = _bucket(m.group(1))
                s["api_calls"] += 1
                s["streak"] += 1
                s["max_streak"] = max(s["max_streak"], s["streak"])
                s["max_in_tokens"] = max(s["max_in_tokens"], int(m.group(3)))
                if ":free" in m.group(2):
                    s["free_model"] = True
                s["last_seen"] = idx
                continue
            m = _REPAIR_RE.search(line)
            if m:
                s = _bucket(m.group(1))
                s["repairs"] += 1
                s["last_seen"] = idx
        except (ValueError, IndexError):
            continue
    return stats


def check_session_health():
    """Read-only runaway-session audit from logs/agent.log.

    Flags sessions matching the loop signature (many turns + high per-turn
    tool use + large context resends): the fix is a fresh session, a
    capable (non-free-tier) default model for research work, and splitting
    generate-then-verify into separate turns. Never mutates anything; reads
    only the log tail.
    """
    home = _hermes_home()
    if not home:
        return {
            "id": "HOME_UNRESOLVED",
            "status": "unknown",
            "reason": "cannot resolve $HERMES_HOME",
            "detail": None,
        }
    log_path = os.path.join(home, "logs", "agent.log")
    if not os.path.exists(log_path):
        # Hermes writes agent.log on every run: absent means no runs yet,
        # so there is genuinely nothing to audit (same precedent as absent
        # memory stores reporting healthy).
        return {"status": "healthy", "reason": "no agent activity logged yet (nothing to audit)",
                "detail": log_path}
    try:
        lines = _read_log_tail(log_path, _SESSION_LOG_TAIL_LINES)
    except OSError as exc:
        return {
            "id": "SESSIONS_LOG_UNREADABLE",
            "status": "unknown",
            "reason": f"cannot read agent log: {exc}",
            "detail": log_path,
        }
    tail = list(lines)
    stats = _session_stats(tail)
    loop_lines = sum(1 for line in tail if "conversation_loop" in line)
    if loop_lines and not stats:
        # Log tail is unusable (rotated format? truncated lines?) — that is
        # indeterminate, never a clean bill of health.
        return {
            "id": "SESSIONS_LOG_UNPARSED",
            "status": "unknown",
            "reason": "log tail has session lines but none parsed",
            "detail": log_path,
        }
    if not stats:
        return {"status": "healthy", "reason": "no session activity in recent log tail",
                "detail": log_path}
    recent_from = len(tail) - _SESSION_RECENT_LINES
    broken = []
    notes = []
    for session, s in sorted(stats.items()):
        volume = s["turns"] >= _SESSION_LOOP_MIN_TURNS or s["api_calls"] >= _SESSION_LOOP_MIN_API_CALLS
        repeated = s["heavy_turns"] >= _SESSION_LOOP_MIN_HEAVY_TURNS or s["max_streak"] >= _SESSION_LOOP_MIN_STREAK
        big_context = s["max_in_tokens"] >= _SESSION_LOOP_MIN_INPUT_TOKENS
        corroborated = s["repairs"] >= 1 or s["free_model"]
        current = s["last_seen"] >= recent_from
        summary = (
            f"session {session}: {s['turns']} turns, "
            f"{s['api_calls']} api calls, "
            f"{s['heavy_turns']} heavy turn(s), "
            f"{s['max_in_tokens']} max input tokens"
            + (", free-tier model" if s["free_model"] else "")
            + (f", {s['repairs']} interrupt repair(s)" if s["repairs"] else "")
        )
        if volume and repeated and big_context and corroborated:
            if current:
                broken.append(
                    summary + " — runaway signature: start a fresh session, "
                    "check the default model tier, split generate-then-verify "
                    "into separate turns"
                )
            else:
                notes.append(summary + " — past runaway signature, session idle in recent log")
        elif s["turns"] >= _SESSION_ELEVATED_MIN_TURNS or big_context:
            notes.append(summary + " — elevated")
    if broken:
        return {
            "id": "SESSIONS_RUNAWAY",
            "status": "broken",
            "reason": f"{len(broken)} runaway session(s)",
            "detail": broken + notes,
        }
    if notes:
        return {"status": "informational", "reason": f"{len(notes)} elevated session(s)", "detail": notes}
    return {"status": "healthy", "reason": "no runaway session signature in recent log tail",
            "detail": log_path}


# --- stale update-lock audit ------------------------------------------------

# Observed live 2026-10-16: a timeout-killed plugin install left
# hermes-agent/.git/hermes-update.lock with a dead owner PID, and every
# `hermes` CLI invocation hung on "an update is still running" until the
# lock was removed by hand (liveness-verified first). The check below
# reports the verdict; removal stays human-confirmed — this tool never
# deletes the lock itself.
#
# Install roots are resolved like the installed updater
# (hermes_cli/update_lock.py checkout_lock_path): `<root>/.git` as a dir or
# as a `gitdir:` file (linked worktree/submodule) names the common dir
# through `commondir`; no `.git` means a ZIP install whose lock sits at the
# root. The standard co-located `<home>/hermes-agent` root is the only
# candidate: an unrecognized layout reads unknown, never healthy.
_UPDATE_LOCK_INSTALL_DIR = "hermes-agent"
_UPDATE_LOCK_GIT_NAME = "hermes-update.lock"
_UPDATE_LOCK_ROOT_NAME = ".hermes-update.lock"
# Windows lease range mirroring the updater's R5b joiner slots: a dead
# owner's completion child holds a lease byte, not the main byte.
_WINDOWS_LOCK_OFFSET = 1 << 20
_WINDOWS_LEASE_SLOTS = 16


def _install_git_common_dir(root):
    """Git common dir of an install root, or None (mirrors upstream _git_common_dir).

    None means NO git metadata at all (ZIP layout or bare root). Anything
    present-but-unreadable raises OSError: a corrupt `.git` must read
    unknown, never silently become a ZIP guess.
    """
    dot = os.path.join(root, ".git")
    if not os.path.lexists(dot):
        return None
    if os.path.isdir(dot):
        gitdir = dot
    elif os.path.isfile(dot):
        with open(dot, encoding="utf-8-sig") as fh:
            text = fh.read().strip()
        if not text.startswith("gitdir:"):
            raise OSError(f"{dot} is not a gitdir pointer")
        target = text[len("gitdir:"):].strip()
        gitdir = target if os.path.isabs(target) else os.path.join(root, target)
    else:
        raise OSError(f"{dot} is not a file or directory")
    commondir = os.path.join(gitdir, "commondir")
    if os.path.lexists(commondir) and not os.path.isfile(commondir):
        raise OSError(f"{commondir} is not a file")
    if os.path.isfile(commondir):
        with open(commondir, encoding="utf-8-sig") as fh:
            gitdir = os.path.join(gitdir, fh.read().strip())
    return os.path.normpath(gitdir)


def _checkout_lock_candidates(home):
    """Candidate lock paths for the standard co-located install root."""
    root = os.path.join(home, _UPDATE_LOCK_INSTALL_DIR)
    common = _install_git_common_dir(root)
    if common is not None:
        return [os.path.join(common, _UPDATE_LOCK_GIT_NAME)]
    if os.path.exists(root):
        # Present root, no git dir: ZIP-install layout.
        return [os.path.join(root, _UPDATE_LOCK_ROOT_NAME)]
    return []


def _checkout_lock_free(path):
    """Non-blocking kernel-lock probe: True free, False held, None indeterminate.

    Takes and instantly releases the lock the updater holds (flock on POSIX;
    the record byte plus lease range on Windows — a dead owner's completion
    child holds a lease, never the record alone). A momentary collide may
    delay a racing updater by microseconds; the probe itself holds nothing
    on return.
    """
    if os.name == "nt":
        try:
            import msvcrt
            # getattr, not attribute access: typeshed guards msvcrt members
            # to win32, so mypy on POSIX sees none of them.
            _locking = getattr(msvcrt, "locking")
            _NBLCK = getattr(msvcrt, "LK_NBLCK")
            _UNLCK = getattr(msvcrt, "LK_UNLCK")
            fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        except OSError:
            return None
        slots = [_WINDOWS_LOCK_OFFSET] + list(range(
            _WINDOWS_LOCK_OFFSET + 1, _WINDOWS_LOCK_OFFSET + 1 + _WINDOWS_LEASE_SLOTS))
        taken = []
        try:
            for off in slots:
                os.lseek(fd, off, os.SEEK_SET)
                try:
                    _locking(fd, _NBLCK, 1)
                except OSError:
                    return False
                taken.append(off)
            return True
        except OSError:
            return None
        finally:
            for off in taken:
                with suppress(OSError):
                    os.lseek(fd, off, os.SEEK_SET)
                    _locking(fd, _UNLCK, 1)
            os.close(fd)
    try:
        import fcntl
        # getattr, not attribute access: typeshed guards fcntl members
        # to POSIX, so mypy on Windows sees none of them.
        _flock = getattr(fcntl, "flock")
        _EX = getattr(fcntl, "LOCK_EX")
        _NB = getattr(fcntl, "LOCK_NB")
        try:
            # Writable first: NFS grants exclusive locks only on
            # writable descriptors; read-only is the fallback for
            # root-owned lock files, where flock still works locally.
            fd = os.open(path, os.O_RDWR)
        except OSError:
            fd = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        try:
            _flock(fd, _EX | _NB)
        except BlockingIOError:
            return False
        return True
    except OSError:
        return None
    finally:
        os.close(fd)


def _lock_owner_alive(pid):
    """Liveness probe for the lock owner PID: True alive, False dead, None indeterminate.

    POSIX uses os.kill(pid, 0), which is side-effect-free there. On native
    Windows os.kill(pid, 0) TERMINATES the probed process (TerminateProcess
    path — POSIX signal 0 has no Windows equivalent), so Windows uses
    ctypes OpenProcess + GetExitCodeProcess instead (stdlib-only, no kill).
    An indeterminate probe returns None — never guess dead, because the
    dead verdict authorizes a human to delete the lock.
    """
    if not 0 < pid <= 0xFFFFFFFF:
        # 0/-1 are kill(2) process-group selectors, not processes; anything
        # past DWORD range cannot be a PID on any supported platform. A
        # corrupt lock reading must never probe (or read as) a live owner.
        return None
    if os.name == "nt":
        try:
            return _windows_pid_alive(pid)
        except Exception:
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return None
    return True


def _windows_pid_alive(pid):
    """Existence check without TerminateProcess (see _lock_owner_alive).

    PROCESS_QUERY_LIMITED_INFORMATION (0x1000) is the documented minimum
    for GetExitCodeProcess — SYNCHRONIZE alone would fail the call. An
    access-denied open means alive-but-unopenable (system processes), which
    maps to None, never False: False authorizes deleting a live lock.
    """
    try:
        import ctypes
        from ctypes import wintypes
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None  # not a Windows runtime at all
        kernel32 = windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.GetLastError.restype = wintypes.DWORD
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            err = kernel32.GetLastError()
            if err == 5:  # ERROR_ACCESS_DENIED: alive, unopenable
                return None
            if err == 87:  # ERROR_INVALID_PARAMETER: no such PID
                return False
            return None  # any other failure is unmeasured, never dead
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return None
            # STILL_ACTIVE residual: a process that genuinely exited with
            # code 259 reads alive. Fail-closed (wait, do not remove) and
            # pathological in practice; removal stays human-confirmed.
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def _update_tail_state(home):
    """Qualified installs plus any error that prevented scanning them."""
    installs = pathlib.Path(home) / "installs"
    qualified: list[tuple[pathlib.Path, pathlib.Path, int]] = []
    if not installs.is_dir():
        return qualified, None
    try:
        children = sorted(p for p in installs.iterdir() if p.is_dir())
    except OSError as exc:
        return qualified, str(exc)
    scan_error = None
    for install in children:
        marker = install / constants.UPDATE_TAIL_PENDING_FILENAME
        attempts_file = install / constants.UPDATE_TAIL_ATTEMPTS_FILENAME
        try:
            if not marker.is_file() or not attempts_file.is_file():
                continue
            attempts = int(attempts_file.read_text(encoding="utf-8").strip())
        except OSError as exc:
            scan_error = scan_error or str(exc)
            continue
        except ValueError:
            continue
        if attempts >= constants.UPDATE_TAIL_MAX_ATTEMPTS:
            qualified.append((marker, attempts_file, attempts))
    return qualified, scan_error


def check_update_lock():
    """Read-only audit of update locks, keeping a capped tail and lock visible."""
    home = _hermes_home()
    if not home:
        return {
            "id": "HOME_UNRESOLVED",
            "status": "unknown",
            "reason": "cannot resolve $HERMES_HOME",
            "detail": None,
        }
    tail, scan_error = _update_tail_state(home)
    result = _check_update_lock_only(home)
    notes = []
    if scan_error is not None:
        notes.append(f"update tail markers could not be inspected: {scan_error}")
    if not tail:
        if notes:
            existing = result.get("detail")
            base = [str(d) for d in existing] if isinstance(existing, list) else ([str(existing)] if existing else [])
            result["detail"] = base + notes
        return result
    detail = [str(p) for entry in tail for p in entry[:2]] + notes
    detail.append(f"lock audit: {result.get('status')} — {result.get('reason')}")
    lock_detail = result.get("detail")
    if lock_detail is not None:
        detail.extend([str(d) for d in lock_detail] if isinstance(lock_detail, list) else [str(lock_detail)])
    return {
        "id": "UPDATE_TAIL_PENDING",
        "status": "broken",
        "reason": f"update completion tail backed off after {tail[0][2]} attempts",
        "detail": detail,
    }


def _check_update_lock_only(home):
    """Resolve the checkout lock like the installed updater.

    An unrecognized layout reads unknown, never healthy. Tests owner-PID
    liveness, then the kernel lock itself: a dead owner with a HELD checkout is
    genuinely wedged (broken — wait for the holder, never delete); a dead owner
    with a FREE checkout is harmless residue (informational — safe to remove with
    human confirmation, CLI unaffected); anything unmeasurable reads unknown.
    Never removes anything.
    """
    try:
        candidates = _checkout_lock_candidates(home)
    except OSError as exc:
        return {
            "id": "UPDATE_CHECKOUT_UNRESOLVED",
            "status": "unknown",
            "reason": f"cannot resolve the install checkout ({exc.strerror or exc})",
            "detail": home,
        }
    if not candidates:
        return {
            "id": "UPDATE_LAYOUT_UNRECOGNIZED",
            "status": "unknown",
            "reason": "install layout unrecognized (no hermes-agent checkout beside $HERMES_HOME) — verify the update lock by hand",
            "detail": home,
        }
    lock_path = None
    for candidate in candidates:
        try:
            with open(candidate, encoding="utf-8", errors="replace") as fh:
                first = fh.readline().strip()
        except FileNotFoundError:
            continue  # absent here; another candidate (or healthy) may apply
        except OSError as exc:
            return {
                "id": "UPDATE_LOCK_UNREADABLE",
                "status": "unknown",
                "reason": "update lock present but unreadable",
                "detail": f"{candidate} ({exc.strerror or exc})",
            }
        lock_path = candidate
        break
    if lock_path is None:
        return {"status": "healthy", "reason": "no update lock present (nothing to audit)",
                "detail": candidates[0]}
    try:
        pid = int(first)
    except ValueError:
        return {
            "id": "UPDATE_LOCK_MALFORMED",
            "status": "unknown",
            "reason": "unreadable update lock",
            "detail": lock_path,
        }
    # PID liveness cannot exclude PID reuse: a recycled PID reads alive.
    # The removal step stays human-confirmed for exactly this reason — the
    # check authorizes nothing by itself.
    alive = _lock_owner_alive(pid)
    if alive is True:
        return {"status": "informational",
                "reason": f"update in progress (owner PID {pid} alive) — wait, do not remove the lock",
                "detail": lock_path}
    if alive is False:
        free = _checkout_lock_free(lock_path)
        if free is False:
            return {
                "id": "UPDATE_LOCK_HELD",
                "status": "broken",
                "reason": f"update owner PID {pid} dead but the checkout is still held by a process it started — every hermes invocation wedges until it exits; wait, do not remove the lock",
                "detail": lock_path,
            }
        if free is True:
            return {"status": "informational",
                    "reason": f"stale update lock record (owner PID {pid} dead, checkout free) — harmless residue, CLI unaffected; safe to remove with human confirmation",
                    "detail": lock_path}
        return {
            "id": "UPDATE_LOCK_UNPROBEABLE",
            "status": "unknown",
            "reason": f"owner PID {pid} dead but the checkout lock cannot be probed — verify by hand before touching the lock",
            "detail": lock_path,
        }
    return {
        "id": "UPDATE_LOCK_INDETERMINATE",
        "status": "unknown",
        "reason": f"owner PID {pid} liveness indeterminate — verify by hand before touching the lock",
        "detail": lock_path,
    }


# --- finding contract -----------------------------------------------------

# id -> (title, impact, fix). IDs are public API once released: additive
# entries are safe, but renaming or removing one needs a schema version bump.
# `impact` says what the user cannot do; `fix` names one concrete command or
# file edit. `run_all()` attaches both, so checks stay free of duplicated
# copy and `_format_result` keeps rendering only `reason` / `detail`.
FINDING_IDS: dict[str, tuple[str, str, str]] = {
    "CONFIG_PATH_UNRESOLVED": (
        "config path unresolved",
        ("Hermes cannot locate `config.yaml`, so custom providers, models, and "
        "tools may silently fall back to defaults."),
        "Run `hermes config path`; if it fails, reinstall the Hermes CLI.",
    ),
    "CONTEXT_UNRESOLVED": (
        "context budget unmeasurable",
        ("The context window and compression budget cannot be audited, so a "
        "mis-sized window or a compaction that never fires stays invisible."),
        ("Fix the config path or YAML reported by `hermes guide config`; when "
        "the config parses, set `model.context_length` (or drop "
        "`compression.threshold_tokens`), then re-run `hermes guide context`."),
    ),
    "CONTEXT_THRESHOLD_INVALID": (
        "compression budget inconsistent",
        ("Compaction cannot protect the session: the configured trigger is "
        "invalid or the window leaves no room for input, so history is not "
        "shrunk before requests overflow."),
        ("Lower `model.max_tokens`, correct `model.context_length`, or set "
        "`compression.threshold` to a value in (0, 1] in config.yaml, then "
        "re-run `hermes guide context`."),
    ),
    "CONFIG_MISSING": (
        "config file missing",
        ("Hermes runs on built-in defaults; any custom provider, model, or tool "
        "choice is ignored."),
        ("Run `hermes setup` or restore the file to the reported path, then "
        "re-run `hermes guide config`."),
    ),
    "CONFIG_UNPARSEABLE": (
        "config.yaml does not parse",
        ("Hermes cannot load its settings, so affected features fall back or "
        "fail at startup."),
        ("Fix the YAML at the reported path (indentation, quoting, duplicate "
        "keys), then re-run `hermes guide config`."),
    ),
    "CONFIG_UNREADABLE": (
        "config unreadable or unparsable",
        ("The affected surface cannot be inspected because the config could not "
        "be loaded (unreadable file or invalid YAML)."),
        ("Check read permissions on the reported path, and if the file is "
        "readable fix its YAML, then re-run `hermes guide`."),
    ),
    "HOME_UNRESOLVED": (
        "Hermes home unresolved",
        ("The affected surface cannot be inspected because the Hermes home "
        "directory could not be resolved."),
        ("Run `hermes config path` to confirm the profile resolves, then re-run "
        "`hermes guide <scope>`."),
    ),
    "MCP_SERVER_MALFORMED": (
        "MCP server entry malformed",
        ("The listed MCP servers will not start, so their tools are unavailable "
        "to the agent."),
        ("Move foreign keys such as `mcpServers` under the top-level "
        "`mcp_servers` mapping, make `mcp_servers` a mapping, and fix the "
        "listed entries (`command` for stdio, `url` for HTTP); then re-run "
        "`hermes guide mcp`."),
    ),
    "SKILLS_ISSUES": (
        "skill issues",
        ("The listed skills will not load or will be shadowed, so their "
        "instructions and slash commands are missing."),
        ("Fix the listed frontmatter, name, or path problems, then re-run "
        "`hermes guide skills`."),
    ),
    "COMMANDS_BUNDLE_MALFORMED": (
        "command bundle malformed",
        "Commands defined in the listed bundles will not resolve.",
        ("Fix or remove the listed bundle files, then re-run "
        "`hermes guide commands`."),
    ),
    "HOOKS_ALLOWLIST_INVALID": (
        "shell-hooks allowlist invalid",
        ("The shell-hook consent list cannot be read, so approved hooks may be "
        "skipped or re-prompt, and any other hook problems are quoted in the "
        "detail."),
        ("Repair or delete the reported `shell-hooks-allowlist.json`, then fix "
        "the hook problems in the detail and re-run `hermes guide hooks`."),
    ),
    "HOOKS_DOCTOR_FINDINGS": (
        "hooks doctor findings",
        ("One or more hooks fail or are misconfigured, so the events they guard "
        "are unhandled."),
        ("Fix each hook reported by `hermes hooks doctor`, then re-run "
        "`hermes guide hooks`."),
    ),
    "HOOKS_DOCTOR_UNAVAILABLE": (
        "hooks doctor unavailable",
        ("Hook health could not be verified, so a broken hook can fail silently "
        "at runtime."),
        "Run `hermes hooks doctor` manually and fix the error it reports.",
    ),
    "HOOKS_DOCTOR_OPAQUE": (
        "hooks doctor output unrecognized",
        ("Hook health could not be determined because the doctor output was not "
        "recognized."),
        ("Run `hermes hooks doctor` manually and compare its output with the "
        "installed Hermes version."),
    ),
    "HOOKS_INSPECTION_UNAVAILABLE": (
        "hooks inspection unavailable",
        ("Hooks were skipped in this run, so hook failures surface only during "
        "a session."),
        ("Hooks are inspected in-process by default and nothing was inspected "
        "here — add `--deep` (or run `hermes hooks doctor` directly) for the "
        "live check that executes each approved hook once."),
    ),
    "HOOKS_CONFIG_NOT_FOUND": (
        "hooks config missing",
        ("Hooks cannot be inspected because the profile's config file was not "
        "found."),
        "Run `hermes config path` and restore the profile's `config.yaml`.",
    ),
    "HOOKS_CONFIG_UNREADABLE": (
        "hooks config unreadable",
        ("Hooks cannot be inspected because the config file could not be "
        "loaded."),
        ("Check read permissions on the profile's `config.yaml`, and if the "
        "file is readable fix its YAML, then re-run `hermes guide hooks`."),
    ),
    "HOOKS_INSPECTION_FAILED": (
        "hook inspection failed",
        ("Hooks could not be inspected because the hook configuration raised an "
        "error."),
        ("Re-run `hermes guide hooks`; if it repeats, report the exception type "
        "shown in the reason."),
    ),
    "HOOKS_FINDINGS": (
        "hook findings",
        ("One or more shell hooks are malformed, unreachable, or not "
        "allowlisted, so the events they guard are unhandled."),
        ("Fix the listed hook entries in `config.yaml`, and approve each valid "
        "hook at the interactive prompt when the detail says it is not "
        "allowlisted; then re-run `hermes guide hooks`."),
    ),
    "PLUGINS_CONFIG_SHAPE": (
        "plugins config malformed",
        ("The `plugins` section or its `enabled`/`disabled` keys have the wrong "
        "shape, so Hermes ignores those settings and plugins may not load."),
        ("Rewrite `plugins` in `config.yaml` as a mapping with `enabled` and "
        "`disabled` lists, then re-run `hermes guide plugins`."),
    ),
    "PLUGINS_MISSING_OR_BROKEN": (
        "plugin missing or broken",
        ("The listed enabled plugins are missing or failed to load, so their "
        "commands, tools, and hooks are absent."),
        ("Run `hermes plugins list`; reinstall a missing plugin, and for an "
        "exclusive provider select its category key (for example "
        "`memory.provider`) instead of `plugins.enabled`."),
    ),
    "MEMORIES_ISSUES": (
        "memory issues",
        ("The listed memory files are inconsistent, so stored context may be "
        "stale or ignored."),
        ("Fix the listed files under `$HERMES_HOME/memories/`, then re-run "
        "`hermes guide memories`."),
    ),
    "SESSIONS_LOG_UNREADABLE": (
        "session log unreadable",
        ("Session activity cannot be analyzed, so runaway sessions stay "
        "undetected."),
        ("Check read permissions on the reported agent log, then re-run "
        "`hermes guide sessions`."),
    ),
    "SESSIONS_LOG_UNPARSED": (
        "session log unparsed",
        ("Session activity cannot be analyzed because the log format was not "
        "recognized."),
        ("Re-run `hermes guide sessions`; if it repeats, check the log format "
        "written by the installed Hermes version."),
    ),
    "SESSIONS_RUNAWAY": (
        "runaway session",
        ("The listed sessions are burning API calls and context without "
        "progress, which inflates cost and degrades answers."),
        ("Start a new session instead of resuming the listed one, and separate "
        "generation from verification into distinct turns."),
    ),
    "UPDATE_CHECKOUT_UNRESOLVED": (
        "install checkout unresolved",
        ("The install checkout cannot be located, so update health cannot be "
        "verified."),
        ("Run `hermes doctor` to confirm the install layout, then re-run "
        "`hermes guide update`."),
    ),
    "UPDATE_LAYOUT_UNRECOGNIZED": (
        "install layout unrecognized",
        ("The install layout was not recognized, so a stuck update lock cannot "
        "be ruled out."),
        ("Run `hermes doctor` to confirm the install layout, then locate the "
        "checkout and its update lock by hand."),
    ),
    "UPDATE_LOCK_UNREADABLE": (
        "update lock unreadable",
        ("A stale update lock may be blocking every `hermes` command, and it "
        "could not be read."),
        ("Check read permissions on the reported lock file, then re-run "
        "`hermes guide update`."),
    ),
    "UPDATE_LOCK_MALFORMED": (
        "update lock malformed",
        ("The update lock does not name an owner, so update state cannot be "
        "determined."),
        ("The lock must contain one PID; if no update is running, remove the "
        "reported file with human confirmation."),
    ),
    "UPDATE_LOCK_HELD": (
        "update lock held",
        ("Every `hermes` invocation can wedge until the process holding the "
        "checkout exits."),
        ("Wait for the process holding the checkout to exit (owner PID in the "
        "reason); do not remove the lock while it is held."),
    ),
    "UPDATE_LOCK_UNPROBEABLE": (
        "update lock unprobeable",
        ("A dead update owner may still be holding the checkout, and that "
        "could not be verified."),
        ("Check for a running `hermes` or `git` process by hand before touching "
        "the reported lock file."),
    ),
    "UPDATE_LOCK_INDETERMINATE": (
        "update lock indeterminate",
        ("Update ownership cannot be determined, so removing the lock could "
        "interrupt a live update."),
        ("Check whether the owner PID in the reason is alive by hand before "
        "touching the reported lock file."),
    ),
    "UPDATE_TAIL_PENDING": (
        "update completion tail backed off",
        ("Every Hermes launch still owes the source-update repair, so launches "
        "warn or burn minutes in the retry loop until the tail is finished."),
        ("Follow `diagnosing-update`: confirm the node pin is host-compatible, "
        "clear the reported `source-completion-*` markers, then run an ordinary "
        "`hermes` command (`--version` skips startup recovery and cannot finish "
        "the tail)."),
    ),
    "FAST_MODE_UNRESOLVED": (
        "fast mode skipped a surface",
        "The affected surface was skipped, so its real state is unknown.",
        "Re-run `hermes guide <scope>` without `--fast`.",
    ),
    "CHECK_CRASHED": (
        "check crashed",
        ("The affected check failed to run, so its surface was not inspected "
        "(a defect in hermes-guide, not in your config)."),
        ("Re-run `hermes guide <scope>`; if it repeats, file the exception type "
        "and `hermes --version` at "
        "https://github.com/iap/hermes-guide/issues."),
    ),
    "STORAGE_UNREADABLE": (
        "state.db unreadable",
        ("The session database cannot be stat'd, so its size and health could "
        "not be audited."),
        ("Check file permissions on the reported `state.db` path and re-run "
        "`hermes guide storage`."),
    ),
    "STORAGE_NOT_REGULAR": (
        "state.db not a regular file",
        ("The `state.db` path exists but is not a regular file (a directory, "
        "FIFO, or symlink to a non-file), so no session database can be read "
        "or measured there."),
        ("Inspect the reported `state.db` path; it is not a database. Remove or "
        "rename the directory/FIFO/symlink, then restart the session so Hermes "
        "recreates a real `state.db`."),
    ),
    "STORAGE_LARGE": (
        "state.db large",
        ("A large session database takes longer to back up, uses more disk, and "
        "makes `optimize-storage` slower to reclaim space."),
        ("Stop the gateway and all sessions, then run `hermes sessions "
        "optimize-storage` (see `hermes sessions optimize-storage --help`). "
        "Do not use `--force` while holders are live."),
    ),
    "GATEWAY_LOG_UNREADABLE": (
        "gateway log unreadable",
        ("Gateway connection health cannot be audited because the agent log "
        "could not be read."),
        ("Check read permissions on the reported agent log, then re-run "
        "`hermes guide gateway`."),
    ),
    "GATEWAY_HEALTH_ISSUES": (
        "gateway connection failures",
        ("The listed gateway websocket disconnects mean subagent polling and "
        "delegation status were lost during the affected sessions."),
        ("See `diagnosing-gateway` (keepalive/timeout section); reduce delegate "
        "context and retry the deep dive, then re-run `hermes guide gateway`."),
    ),
    "GATEWAY_OWNER_STALE": (
        "stale gateway owner record",
        ("Two gateway owner records name different PIDs, so a thin client can "
        "attach to the stale one and time out with no local fallback."),
        ("Run `hermes gateway restart` to publish one live owner, then re-run "
        "`hermes guide gateway`."),
    ),
    "DASHBOARD_NODE_OUTDATED": (
        "dashboard node outdated",
        ("The PM-managed Node version differs from the lockfile pin, so the "
        "dashboard Web UI build uses a toolchain the lock does not describe."),
        ("Check the lock pin against the host's macOS floor first (see "
        "`DASHBOARD_NODE_OS_FLOOR_MISMATCH`), confirm the active launcher uses "
        "this checkout, and get the user's approval, then run `hermes pm "
        "install node` (explicit install bypasses the lazy-install policy) and "
        "verify with `hermes guide dashboard`."),
    ),
    "DASHBOARD_NODE_OS_FLOOR_MISMATCH": (
        "dashboard node OS floor mismatch",
        ("The pinned Node requires a newer macOS than this host provides, so "
        "the staged binary fails dyld verification and the Web UI cannot build."),
        ("Pin Node to a host-compatible 24.x build in pm/lock.json with "
        "official SHASUMS256 digests, clear the `source-completion-*` "
        "backoff markers, then run `hermes pm install --without cua-driver` "
        "and verify with `hermes pm doctor`. Do not use `hermes pm lock "
        "--bump` (it can hang on this host class) or `hermes pm install "
        "node`. Full steps in `diagnosing-update`. Or upgrade macOS. "
        "Workaround: `hermes dashboard --skip-build`."),
    ),
    "DASHBOARD_NODE_ENGINES_MISMATCH": (
        "dashboard node engines mismatch",
        ("The installed Node/npm does not satisfy package.json engines, so "
        "`npm ci --engine-strict` fails during the Web UI build."),
        ("Confirm the active launcher uses this checkout and get explicit "
        "approval before changing a pin or installing. On macOS < 13 hand-set "
        "a pin that both satisfies engines and runs here in pm/lock.json, then "
        "run `hermes pm install --without cua-driver`; elsewhere run `hermes "
        "pm lock --bump <label> <ver>` then `hermes pm install <label>`. If no "
        "build satisfies both engines and this macOS, keep the pin and "
        "upgrade macOS or use `hermes dashboard --skip-build`. An unsupported "
        "range reads as unknown, not broken."),
    ),
    "DASHBOARD_WEBUI_STALE_BUILD": (
        "dashboard web UI stale",
        ("The built Web UI dist is stale relative to current sources, so the "
        "dashboard serves an old UI or rebuilds on every launch."),
        ("Run `hermes dashboard` to rebuild the Web UI, or use "
        "`hermes dashboard --skip-build` to serve the existing dist."),
    ),
    "DASHBOARD_LAZY_INSTALL_DISABLED": (
        "dashboard lazy installs disabled",
        ("Lazy installs are disabled while Node is missing or outdated, so the "
        "dashboard build refuses to fetch the toolchain it needs."),
        ("Recover an unreadable pm/lock.json before any PM command; if it is "
        "valid but has no Node pin, restore one that satisfies engines and "
        "the host floor. Confirm the active launcher uses this checkout, get "
        "the user's approval, then run `hermes pm install --without "
        "cua-driver` on macOS < 13 (a bare install pulls the incompatible "
        "driver) or `hermes pm install` elsewhere, and re-run `hermes guide "
        "dashboard`."),
    ),
    "DASHBOARD_CHECKOUT_UNRESOLVED": (
        "dashboard checkout unresolved",
        ("No unambiguous `hermes-agent` checkout could be selected under "
        "$HERMES_HOME (either none was found, or several installs had "
        "checkouts without paired facts), so the dashboard check could not "
        "read the lock pin, the package.json engines, or the built Web UI "
        "receipt. It reports unknown rather than guessing at a different "
        "install."),
        ("With explicit user confirmation, place the Hermes source checkout at "
        "`hermes-agent` inside the Hermes home (the directory containing the "
        "path printed by `hermes config path`; for example `git clone "
        "https://github.com/NousResearch/hermes-agent <home>/hermes-agent`), "
        "then re-run `hermes guide dashboard`."),
    ),
    "DISPLAY_SKIN_MISSING": (
        "configured skin missing",
        ("Hermes silently falls back to the default skin, so the look set in "
        "`display.skin` is not applied anywhere."),
        ("Run `hermes skin list` and activate an existing skin with `hermes "
        "skin use <name>`, then re-run `hermes guide display`."),
    ),
    "DISPLAY_SKIN_UNREADABLE": (
        "skin file unreadable",
        ("The skin cannot be loaded, so Hermes falls back to the default look "
        "and every color in the file is ignored."),
        ("Fix the YAML at the reported path (it must be a mapping with a "
        "`name`), or delete it, then re-run `hermes guide display`. If that "
        "path is a symlink, edit or remove the link itself - it can point "
        "outside $HERMES_HOME."),
    ),
    "DISPLAY_SKIN_INVALID_COLORS": (
        "skin colors invalid",
        ("A color no surface can parse is dropped, so parts of the skin "
        "silently render in the terminal default."),
        ("Replace the listed values with `#rrggbb` hex (or an `rgb()` / "
        "`ansi256()` color), then re-run `hermes guide display`."),
    ),
    "DISPLAY_SKIN_NAME_INVALID": (
        "skin name invalid",
        ("A name with path separators or a drive letter can resolve outside "
        "$HERMES_HOME/skins, so the active skin is not what the skins "
        "directory lists."),
        ("Run `hermes skin list` and activate a plain skin name with `hermes "
        "skin use <name>`, then re-run `hermes guide display`."),
    ),
    "DISPLAY_SKIN_UNVERIFIED": (
        "skin resolution unverified",
        ("Whether `display.skin` names a real skin could not be checked, so a "
        "typo may be silently falling back to the default look."),
        ("Run `hermes skin list` and confirm the configured name appears, "
        "activate one with `hermes skin use <name>`, or simplify an oversized "
        "skin document."),
    ),
    "PROVIDER_CONFIG_INVALID": (
        "provider config invalid",
        ("A provider entry is structurally invalid (wrong shape or no usable "
        "address), so that provider will not load; an invalid optional value "
        "(such as a non-boolean/non-string `discover_models`) is dropped by "
        "Hermes' normalizer and that setting silently does not take effect."),
        ("Fix the listed entries in `config.yaml` — `providers` must be a "
        "mapping whose entries each carry a usable `base_url`, `url`, or "
        "`api` address (tried in that order); `custom_providers` must be a "
        "list of mappings with an address; `model_catalog` must be a mapping; "
        "and `discover_models` must be a boolean or string. Then re-run "
        "`hermes guide providers`."),
    ),
    # Catalog-flood findings are informational and carry no id (the house
    # pattern for informational envelopes); their actionable detail is in
    # the check's own notes. Remove any persisted discovered catalog or
    # set `model_catalog.enabled: false` / extend `excluded_providers`.
}

_FINDING_STATUSES = ("broken", "unknown")


def _attach_finding(result):
    """Add `impact` and `fix` to a broken or unknown envelope.

    The id comes from the check; the copy comes from `FINDING_IDS` in one
    place so it cannot drift per call site. Healthy and informational
    envelopes are returned untouched, and `_format_result` ignores the new
    keys, so text output is unchanged.
    """
    if result.get("status") not in _FINDING_STATUSES:
        return result
    meta = FINDING_IDS.get(result.get("id", ""))
    if meta is None:
        return result
    result.setdefault("impact", meta[1])
    result.setdefault("fix", meta[2])
    return result


# --- state.db storage audit --------------------------------------------------

_STORAGE_DB_NAME = "state.db"
_STORAGE_WARN_BYTES = 512 * 1024 * 1024  # 512 MiB
_STORAGE_BROKEN_BYTES = 1024 * 1024 * 1024  # 1 GiB


def check_storage():
    """Read-only audit of $HERMES_HOME/state.db size.

    Reports size and warns when the session database grows large enough to
    slow `hermes sessions optimize-storage` or reclaim space. Never mutates
    anything; reads only file metadata.
    """
    home = _hermes_home()
    if not home:
        return {
            "id": "HOME_UNRESOLVED",
            "status": "unknown",
            "reason": "cannot resolve $HERMES_HOME",
            "detail": None,
        }
    db_path = os.path.join(home, _STORAGE_DB_NAME)
    # Probe with lstat first so a dangling symlink is still "present" (its
    # target is what matters), and so a permission error on the path surfaces
    # as STORAGE_UNREADABLE instead of being mistaken for absence.
    try:
        lst = os.lstat(db_path)
    except FileNotFoundError:
        # Genuine absence = a profile Hermes has not run yet: "nothing to audit"
        # (same precedent as the sessions check's absent agent.log). Deliberate —
        # not a revert of 5b8a3e9: a missing DB is not a broken host, and an
        # unexpected absence on a used host means the home/profile resolution
        # is wrong, which HOME_UNRESOLVED already covers.
        return {
            "status": "healthy",
            "reason": "no state.db yet (nothing to audit)",
            "detail": db_path,
        }
    except OSError as exc:
        return {
            "id": "STORAGE_UNREADABLE",
            "status": "unknown",
            "reason": f"cannot stat state.db: {exc}",
            "detail": db_path,
        }
    if not stat.S_ISREG(lst.st_mode) and not stat.S_ISLNK(lst.st_mode):
        return {
            "id": "STORAGE_NOT_REGULAR",
            "status": "unknown",
            "reason": "state.db is not a regular file",
            "detail": db_path,
        }
    try:
        st = os.stat(db_path) if stat.S_ISLNK(lst.st_mode) else lst
    except OSError as exc:
        return {
            "id": "STORAGE_UNREADABLE",
            "status": "unknown",
            "reason": f"cannot stat state.db: {exc}",
            "detail": db_path,
        }
    if not stat.S_ISREG(st.st_mode):
        return {
            "id": "STORAGE_NOT_REGULAR",
            "status": "unknown",
            "reason": "state.db is not a regular file",
            "detail": db_path,
        }
    size = st.st_size
    mb = size / (1024 * 1024)
    gb = size / (1024 * 1024 * 1024)
    if size >= _STORAGE_BROKEN_BYTES:
        return {
            "id": "STORAGE_LARGE",
            "status": "broken",
            "reason": f"state.db is large ({gb:.2f} GiB) — reclaim space",
            "detail": [
                db_path,
                f"size: {gb:.2f} GiB ({mb:.0f} MiB)",
                "Run `hermes sessions optimize-storage` after stopping the gateway and all sessions (see `hermes sessions optimize-storage --help`). Do not use `--force` while holders are live.",
                "For ephemeral files and caches (test/temp/cron-output, request dumps, scratch), run `/disk-cleanup` in a session or follow the `hermes-disk-housekeeping` skill.",
            ],
        }
    if size >= _STORAGE_WARN_BYTES:
        return {
            "status": "informational",
            "reason": f"state.db is growing ({mb:.0f} MiB) — consider reclaiming space",
            "detail": [
                db_path,
                f"size: {mb:.0f} MiB",
                "If disk space is tight, run `hermes sessions optimize-storage` offline (gateway stopped, all sessions closed). See `hermes sessions optimize-storage --help`.",
                "For ephemeral files and caches (test/temp/cron-output, request dumps, scratch), run `/disk-cleanup` in a session or follow the `hermes-disk-housekeeping` skill.",
            ],
        }
    return {
        "status": "healthy",
        "reason": f"state.db size OK ({mb:.0f} MiB)",
        "detail": db_path,
    }


# --- gateway keepalive health ------------------------------------------------

_GATEWAY_LOG_TAIL_LINES = 3000
_GATEWAY_RECENT_LINES = 1000
_GATEWAY_BLOCKING_SECONDS = 20.0
_GATEWAY_BLOCK_WINDOW_SECONDS = 120.0


def _gateway_owner_record(path):
    """Read a ``gateway.pid`` / ``gateway.lock`` record without acting on it."""
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if isinstance(data, int) and not isinstance(data, bool) and data > 0:
        return (data, None)
    if isinstance(data, dict):
        pid = data.get("pid")
        start = data.get("start_time")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            return (pid, start if isinstance(start, (int, float)) else None)
    return None


def _gateway_owner_stale(home):
    """The older of two disagreeing owner records is stale, not a second gateway."""
    pid_record = _gateway_owner_record(os.path.join(home, constants.GATEWAY_PID_FILENAME))
    lock_record = _gateway_owner_record(os.path.join(home, constants.GATEWAY_LOCK_FILENAME))
    if not pid_record or not lock_record or pid_record[0] == lock_record[0]:
        return None
    pid_start, lock_start = pid_record[1], lock_record[1]
    if pid_start is None or lock_start is None or pid_start >= lock_start:
        return None
    try:
        state = json.loads(pathlib.Path(os.path.join(home, constants.GATEWAY_STATE_FILENAME)).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(state, dict) or state.get("pid") != pid_record[0]:
        return None
    return pid_record, lock_record


_DISCONNECT_RE = re.compile(
    r"ws closed peer=(\S+).*?reason=(\S+).*?messages=(\d+)"
)
_SEND_FAIL_RE = re.compile(
    r"ws (response )?send failed peer=(\S+)(?:.*id=(\d+) method=(\S+))?"
)
_RECEIVE_FAIL_RE = re.compile(r"ws receive failed peer=(\S+)")
_DELEGATE_TIMEOUT_RE = re.compile(r"Subagent (\d+) timed out after ([0-9.]+)s")
_API_LATENCY_RE = re.compile(r"latency=([0-9.]+)s")
_TOOL_SECONDS_RE = re.compile(
    r"tool .* completed \(([0-9.]+)s"
)
_KEEPALIVE_RE = re.compile(
    r"tui_gateway\.ws.*keepalive|keepalive ping timeout"
)
_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _parse_log_timestamp(line: str):
    """Parse the ``YYYY-MM-DD HH:MM:SS`` log prefix, or return None."""
    m = _LOG_TS_RE.match(line)
    if not m:
        return None
    try:
        return datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")  # noqa: DTZ007
    except ValueError:
        return None


def check_gateway_health():
    """Read-only audit of gateway owner records and websocket disconnects.

    A stale owner is broken, but the log audit still runs so concurrent
    disconnect evidence stays visible in the same envelope.
    """
    home = _hermes_home()
    if not home:
        return {
            "id": "HOME_UNRESOLVED",
            "status": "unknown",
            "reason": "cannot resolve $HERMES_HOME",
            "detail": None,
        }
    owner_stale = _gateway_owner_stale(home)
    result = _check_gateway_logs(home)
    if not owner_stale:
        return result
    pid_record, lock_record = owner_stale
    detail = [
        f"{os.path.join(home, constants.GATEWAY_PID_FILENAME)} -> pid={pid_record[0]} start_time={pid_record[1]}",
        f"{os.path.join(home, constants.GATEWAY_LOCK_FILENAME)} -> pid={lock_record[0]} start_time={lock_record[1]}",
        f"log audit: {result.get('status')} — {result.get('reason')}",
    ]
    log_detail = result.get("detail")
    if log_detail is not None:
        detail.extend([str(d) for d in log_detail] if isinstance(log_detail, list) else [str(log_detail)])
    return {
        "id": "GATEWAY_OWNER_STALE",
        "status": "broken",
        "reason": "gateway owner records disagree (stale gateway.pid)",
        "detail": detail,
    }


def _check_gateway_logs(home):
    """Audit the log tail for disconnects, send failures and keepalive timeouts."""
    log_path = os.path.join(home, "logs", "agent.log")
    try:
        lines = _read_log_tail(log_path, _GATEWAY_LOG_TAIL_LINES)
    except FileNotFoundError:
        return {"status": "healthy", "reason": "no agent activity logged yet (nothing to audit)",
                "detail": log_path}
    except OSError as exc:
        return {
            "id": "GATEWAY_LOG_UNREADABLE",
            "status": "unknown",
            "reason": f"cannot read agent log: {exc}",
            "detail": log_path,
        }
    tail = list(lines)
    recent_from = len(tail) - _GATEWAY_RECENT_LINES

    disconnects = []  # (index, timestamp_or_none, peer, reason, messages)
    send_failures = []  # (index, timestamp_or_none, kind, method_or_none) kind is "send" or "receive"
    delegate_timeouts = []  # (index, timestamp_or_none, seconds)
    timeout_unparsed = False  # a matched timeout line whose seconds failed to parse
    keepalive_hits = []  # (index, timestamp_or_none) of gateway keepalive lines
    blocking = []  # (index, timestamp_or_none, seconds, kind)
    now = datetime.datetime.now()  # noqa: DTZ005

    for index, line in enumerate(tail):
        ts = _parse_log_timestamp(line)
        m = _DISCONNECT_RE.search(line)
        if m:
            disconnects.append((index, ts, m.group(1), m.group(2), int(m.group(3))))
        m = _SEND_FAIL_RE.search(line)
        if m:
            # Group 1 is "response " or empty: both are send failures.
            send_failures.append((index, ts, "send", m.group(4)))
        if _RECEIVE_FAIL_RE.search(line):
            send_failures.append((index, ts, "receive", None))
        m = _DELEGATE_TIMEOUT_RE.search(line)
        if m:
            try:
                delegate_timeouts.append((index, ts, float(m.group(2))))
            except ValueError:
                timeout_unparsed = True
        if _KEEPALIVE_RE.search(line):
            keepalive_hits.append((index, ts))
        m = _API_LATENCY_RE.search(line)
        if m:
            try:
                latency = float(m.group(1))
            except ValueError:
                latency = 0.0
            if latency >= _GATEWAY_BLOCKING_SECONDS:
                blocking.append((index, ts, latency, "api"))
        m = _TOOL_SECONDS_RE.search(line)
        if m:
            try:
                tool_seconds = float(m.group(1))
            except ValueError:
                tool_seconds = 0.0
            if tool_seconds >= _GATEWAY_BLOCKING_SECONDS:
                blocking.append((index, ts, tool_seconds, "tool"))

    if not disconnects and not send_failures and not delegate_timeouts and not keepalive_hits and not timeout_unparsed:
        return {"status": "healthy", "reason": "no gateway disconnects in recent log tail",
                "detail": log_path}

    def _is_recent(index, ts):
        """A disconnect is recent by line position AND (when timestamped) not older than 7 days."""
        if index < recent_from:
            return False
        if ts is not None and (now - ts).days > 7:  # noqa: SIM103
            return False
        return True

    detail: list[str] = [log_path]
    broken: list[str] = []
    notes: list[str] = []
    notes_include_gateway = False

    def _report(entry, index, ts):
        nonlocal notes_include_gateway
        if _is_recent(index, ts):
            broken.append(entry)
        else:
            notes.append(entry)
            notes_include_gateway = True

    def _is_normal_close(reason):
        """Normal TUI exits, never a failure. Only a websocket close code 1000
        (normal closure) counts; other client_disconnect codes (e.g. 1009
        oversized message) are abnormal."""
        m = re.search(r"code=(\d+)", reason)
        if m:
            return m.group(1) == "1000"
        return "client_disconnect" in reason

    for index, ts, peer, reason, messages in disconnects:
        if _is_normal_close(reason):
            notes.append(f"normal close peer={peer} reason={reason} messages={messages}")
            continue
        aligned = False
        if ts is not None:
            for b_index, b_ts, seconds, kind in blocking:
                if b_ts is None or b_index >= index:
                    continue
                elapsed = (ts - b_ts).total_seconds()
                if 0 <= elapsed <= _GATEWAY_BLOCK_WINDOW_SECONDS:
                    aligned = True
                    break
        entry = f"disconnect peer={peer} reason={reason} messages={messages}"
        entry += " — aligned with a >20s blocking call (event-loop stall)" if aligned \
            else " — no >20s blocking call in the preceding 120s"
        _report(entry, index, ts)

    for index, ts, kind, method in send_failures:
        if kind == "send":
            entry = f"send failure method={method}" if method else "send failure"
        else:
            entry = "receive failure"
        _report(entry, index, ts)
    for index, ts in keepalive_hits:
        entry = "gateway keepalive ping timeout in log"
        _report(entry, index, ts)
    # Delegate timeouts alone are not a gateway failure: the child-wait path
    # also emits them on its own inactivity budget. They are broken context
    # only when a gateway failure is already present; otherwise informational.
    has_gateway_failure = bool(broken)
    if has_gateway_failure:
        for index, ts, seconds in delegate_timeouts:
            entry = f"delegate timeout after {seconds}s"
            if _is_recent(index, ts):
                broken.append(entry)
            else:
                notes.append(entry)
    else:
        for index, ts, seconds in delegate_timeouts:
            notes.append(f"delegate timeout after {seconds}s (no gateway failure)")

    def _aggregate(entries):
        counts: dict[str, int] = {}
        order: list[str] = []
        for entry in entries:
            if entry not in counts:
                order.append(entry)
            counts[entry] = counts.get(entry, 0) + 1
        return [f"{entry} (×{counts[entry]})" if counts[entry] > 1 else entry for entry in order]

    broken = _aggregate(broken)
    notes = _aggregate(notes)

    if broken:
        return {
            "id": "GATEWAY_HEALTH_ISSUES",
            "status": "broken",
            "reason": f"{len(broken)} recent gateway failure log entries",
            "detail": detail + broken + notes,
        }
    if timeout_unparsed:
        return {
            "id": "GATEWAY_HEALTH_ISSUES",
            "status": "unknown",
            "reason": "delegate timeout line could not be parsed",
            "detail": detail + notes,
        }
    if notes and all(str(entry).startswith("normal close") for entry in notes):
        return {"status": "healthy", "reason": "gateway closed normally (no failures)",
                "detail": detail + notes}
    if notes and not notes_include_gateway:
        return {"status": "informational", "reason": "no gateway failures (delegate timeouts only)",
                "detail": detail + notes}
    return {"status": "informational", "reason": f"{len(notes)} past gateway disconnect(s)",
            "detail": detail + notes}


_VERSION_RE = re.compile(r"^v?(\d{1,9})(?:\.(\d{1,9}))?(?:\.(\d{1,9}))?$")
_COMPARATOR_RE = re.compile(
    r"^(>=|<=|>|<|=|\^|~)?\s*v?(\d{1,9})(?:\.(\d{1,9}|[xX*]))?(?:\.(\d{1,9}|[xX*]))?$")


def _version_tuple(text):
    """(major, minor, patch) from a version string, or None when unparsable."""
    if not isinstance(text, str):
        return None
    match = _VERSION_RE.match(text.strip())
    if not match:
        return None
    return tuple(int(part) if part else 0 for part in match.groups())


def _next_partial(version, given):
    """Exclusive bound npm uses for a partial operand (`<=1.2` means <1.3.0)."""
    if given <= 1:
        return (version[0] + 1, 0, 0)
    return (version[0], version[1] + 1, 0)


def _comparator_accepts(token, have):
    """True/False for one comparator, None when the token cannot be evaluated."""
    if token in ("*", "x", "X"):
        return True
    match = _COMPARATOR_RE.match(token)
    if not match:
        return None
    op = match.group(1) or ""
    parts = []
    for raw in match.groups()[1:]:
        if raw is None or raw in ("x", "X", "*"):
            break
        parts.append(int(raw))
    given = len(parts)
    if not given:
        return True  # bare wildcard
    version = tuple(parts + [0] * (3 - given))
    if op in ("", "="):
        return have[:given] == version[:given] if given < 3 else have == version
    if op == ">=":
        return have >= version
    if op == "<":
        return have < version
    if op == ">":
        return have >= _next_partial(version, given) if given < 3 else have > version
    if op == "<=":
        return have < _next_partial(version, given) if given < 3 else have <= version
    if op == "~":
        upper = (version[0], version[1] + 1, 0) if given >= 2 else (version[0] + 1, 0, 0)
        return version <= have < upper
    if op == "^":
        if version[0] > 0 or given == 1:
            upper = (version[0] + 1, 0, 0)
        elif version[1] > 0 or given == 2:
            upper = (0, version[1] + 1, 0)
        else:
            upper = (0, 0, version[2] + 1)
        return version <= have < upper
    return None


def _engines_accepts(req, version):
    """True/False when *version* satisfies an npm engines range, None if unsure.

    Every ``||`` branch is evaluated (the range is a union: one accepting
    branch is enough), and a branch is a conjunction of comparators. This is
    the semver reading the previous first-major comparison got wrong: `^24 ||
    ^22` accepts Node 22.
    """
    have = _version_tuple(version)
    if have is None:
        return None
    verdicts: list[bool | None] = []
    for branch in str(req).split("||"):
        merged: list[str] = []
        for token in branch.split():
            if merged and merged[-1] in (">=", "<=", ">", "<", "=", "^", "~"):
                merged[-1] += token
            else:
                merged.append(token)
        if not merged:
            verdicts.append(True)  # npm reads an empty branch as unrestricted
            continue
        parts = [_comparator_accepts(token, have) for token in merged]
        if None in parts:
            # An unsupported token (hyphen range, prerelease bound, ...) makes
            # the whole branch uncertain; a False beside it is not evidence.
            verdicts.append(None)
        elif False in parts:
            verdicts.append(False)
        else:
            verdicts.append(True)
    if True in verdicts:
        return True
    if None in verdicts:
        return None
    return False


def check_dashboard():
    """Read-only audit of dashboard PM node/npm toolchain and Web UI freshness.

    The dashboard build is the only surface that runs the PM-managed
    Node/npm toolchain via `hermes_cli/source_build.py` (PM node only,
    never PATH node). A lock/installed version skew, an OS floor above
    the host, an engines mismatch, or a stale dist all fail the build
    with messages that name neither the scope nor the fix. This check
    reads only files (pm facts/lock, package.json engines, hermes-build.json,
    config lazy policy) and never executes npm/node, so --fast is safe.
    """
    if _FAST_MODE.get():
        return {
            "id": "FAST_MODE_UNRESOLVED",
            "status": "unknown",
            "reason": "skipped in fast mode: dashboard toolchain not inspected",
            "detail": None,
        }
    home = _hermes_home()
    if not home:
        return {
            "id": "HOME_UNRESOLVED",
            "status": "unknown",
            "reason": "cannot resolve $HERMES_HOME",
            "detail": None,
        }
    # PM-era installs store facts under installs/<key>/facts.json; fall back
    # to the legacy tools/facts.json location. The legacy file is the
    # primary: this host tracks node in tools/facts.json while the
    # installs/<key>/facts.json only carries the venv. Locking onto the
    # install dir's facts and dropping the legacy file reported a
    # healthy toolchain as missing.
    #
    # The checkout, however, must come from the same install as the facts
    # when possible: reading the lock pin from one checkout while reading
    # installed evidence from another install's facts would compare a pin
    # against the wrong toolchain. So resolve the checkout from the
    # install dir when both facts and checkout live there, and fall back
    # to $HERMES_HOME/hermes-agent otherwise.
    facts_path = os.path.join(home, "tools", "facts.json")
    installs_dir = os.path.join(home, "installs")
    install_dir = None
    checkout = None
    install_has_node = False
    if os.path.isdir(installs_dir):
        for entry in sorted(os.listdir(installs_dir)):
            candidate_facts = os.path.join(installs_dir, entry, "facts.json")
            candidate_checkout = os.path.join(installs_dir, entry, "hermes-agent")
            if os.path.isfile(candidate_facts) and os.path.isdir(candidate_checkout):
                install_dir = os.path.join(installs_dir, entry)
                checkout = candidate_checkout
                facts_path = candidate_facts
                break
    # Prefer the install dir's facts when they actually track the toolchain;
    # otherwise fall back to the shared legacy tools/facts.json. The legacy
    # file is shared across installs, so it must never displace install-local
    # evidence: a legacy node-26 entry compared against a paired install's
    # node-24 lock would report a mismatch on a healthy host, and a legacy
    # entry with a version but no `entry` cannot be verified and must not
    # override facts whose binary exists.
    # An install whose facts carry only the venv must not lock facts_path
    # onto them: a valid legacy node entry would otherwise be ignored and
    # the toolchain reported as missing.
    if install_dir is not None:
        install_facts = os.path.join(install_dir, "facts.json")
        if os.path.isfile(install_facts):
            try:
                with open(install_facts, "r", encoding="utf-8") as f:
                    inst = json.load(f)
                inst_node = inst.get("packages", {}).get("node") if isinstance(inst.get("packages"), dict) else None
                if isinstance(inst_node, dict) and inst_node.get("entry"):
                    inst_bin = os.path.join(
                        install_dir,
                        inst_node["entry"],
                        "node.exe" if sys.platform == "win32" else os.path.join("bin", "node"),
                    )
                    if os.path.isfile(inst_bin):
                        facts_path = install_facts
                        install_has_node = True
                    else:
                        # install facts exist but their node binary is absent;
                        # fall back to the shared legacy path
                        facts_path = os.path.join(home, "tools", "facts.json")
                else:
                    # venv-only install facts: fall back to legacy
                    facts_path = os.path.join(home, "tools", "facts.json")
            except Exception:  # nosec B110 - install facts unreadable is not a verdict; stay on the legacy file
                facts_path = os.path.join(home, "tools", "facts.json")
    # Fall back to the shared legacy file when the selected facts do not
    # carry a verifiable node entry. This runs regardless of which path
    # facts_path currently holds, so a venv-only install file does not
    # block a valid legacy node entry.
    legacy_facts = os.path.join(home, "tools", "facts.json")
    if not install_has_node and os.path.isfile(legacy_facts):
        try:
            with open(legacy_facts, "r", encoding="utf-8") as f:
                legacy = json.load(f)
            legacy_node = legacy.get("packages", {}).get("node") if isinstance(legacy.get("packages"), dict) else None
            if isinstance(legacy_node, dict) and legacy_node.get("entry"):
                node_bin = os.path.join(
                    os.path.dirname(legacy_facts),
                    legacy_node["entry"],
                    "node.exe" if sys.platform == "win32" else "bin/node",
                )
                if os.path.isfile(node_bin):
                    facts_path = legacy_facts
        except Exception:  # nosec B110 - best-effort fallthrough
            pass
    # Resolve checkout: prefer $HERMES_HOME/hermes-agent, but also check
    # the same PM install dir as facts (not a different one).
    if checkout is None:
        candidate = os.path.join(home, "hermes-agent")
        if os.path.isdir(candidate):
            checkout = candidate
    if checkout is None and install_dir is not None:
        candidate = os.path.join(install_dir, "hermes-agent")
        if os.path.isdir(candidate):
            checkout = candidate
    if checkout is None and os.path.isdir(installs_dir):
        candidates = [
            os.path.join(installs_dir, entry, "hermes-agent")
            for entry in sorted(os.listdir(installs_dir))
            if os.path.isdir(os.path.join(installs_dir, entry, "hermes-agent"))
        ]
        # Only use the fallback when exactly one install has a checkout;
        # otherwise we would pair a lock pin with the wrong toolchain.
        if len(candidates) == 1:
            checkout = candidates[0]
        ambiguous_checkouts = len(candidates) > 1
    else:
        ambiguous_checkouts = False
    if checkout is None:
        if ambiguous_checkouts:
            reason = (
                "multiple hermes-agent checkouts found under "
                "$HERMES_HOME/installs; cannot select one without paired "
                "facts (avoid pairing a lock pin with the wrong toolchain)"
            )
        else:
            reason = "no hermes-agent checkout found under $HERMES_HOME"
        return {
            "id": "DASHBOARD_CHECKOUT_UNRESOLVED",
            "status": "unknown",
            "reason": reason,
            "detail": home,
        }
    lock_path = os.path.join(checkout, "pm", "lock.json")
    installed_node = None
    installed_npm = None
    try:
        with open(facts_path, "r", encoding="utf-8") as f:
            facts = json.load(f)
        pkgs = facts.get("packages", {}) if isinstance(facts, dict) else {}
        if isinstance(pkgs.get("node"), dict):
            node_entry = pkgs["node"].get("entry")
            node_version = pkgs["node"].get("version")
            # Verify the binary actually exists (facts.json may be stale).
            facts_dir = os.path.dirname(facts_path)
            if node_entry:
                node_bin = os.path.join(facts_dir, node_entry,
                                        "node.exe" if sys.platform == "win32" else "bin/node")
                if os.path.isfile(node_bin):
                    installed_node = node_version
                else:
                    installed_node = None
            else:
                # No entry field: cannot verify binary, treat as unverified
                installed_node = None
        if isinstance(pkgs.get("npm"), dict):
            installed_npm = pkgs["npm"].get("version")
    except Exception:  # nosec B110
        # Best-effort read: an unreadable facts.json leaves installed_* unset.
        pass
    lock_node = None
    try:
        with open(lock_path, "r", encoding="utf-8") as f:
            lock = json.load(f)
        lock_node = lock.get("packages", {}).get("node", {}).get("version")
    except Exception:  # nosec B110
        # Best-effort read: an unreadable lock leaves lock_node None.
        pass
    if installed_node is None and lock_node is not None:
        return {
            "id": "DASHBOARD_NODE_OUTDATED",
            "status": "broken",
            "reason": f"PM node not installed (lock pins {lock_node})",
            "detail": [facts_path, lock_path],
        }
    if installed_node and lock_node and installed_node != lock_node:
        return {
            "id": "DASHBOARD_NODE_OUTDATED",
            "status": "broken",
            "reason": f"PM node {installed_node} differs from lock {lock_node}",
            "detail": [f"installed: {installed_node}", f"lock: {lock_node}"],
        }
    # OS floor: node >=25 official builds link libc++ 1900 (macOS 13.5+).
    # Node 24 (libc++ 1800, minos 13.5) still runs on 12.7.6 in practice,
    # so only flag >=25. Darwin only; other platforms skip.
    if sys.platform == "darwin" and lock_node:
        try:
            major = int(str(lock_node).split(".")[0])
        except Exception:
            major = 0
        import platform as _platform

        mac_ver = _platform.mac_ver()[0]
        try:
            parts = [int(x) for x in mac_ver.split(".")[:2]]
        except Exception:
            parts = []
        host_major = parts[0] if parts else 0
        os_floor_violated = (major >= 26 and host_major < 14) or (major == 25 and host_major < 13)
        if os_floor_violated:
            required = "14+" if major >= 26 else "13+"
            return {
                "id": "DASHBOARD_NODE_OS_FLOOR_MISMATCH",
                "status": "broken",
                "reason": f"pinned node {lock_node} requires macOS {required}, host is {mac_ver or 'unknown'}",
                "detail": [f"host macOS: {mac_ver}", f"lock node: {lock_node}"],
            }
    # Engines vs installed
    engines_node = None
    engines_npm = None
    try:
        with open(os.path.join(checkout, "package.json"), "r", encoding="utf-8") as f:
            pkg = json.load(f)
        if isinstance(pkg, dict) and isinstance(pkg.get("engines"), dict):
            engines_node = pkg["engines"].get("node")
            engines_npm = pkg["engines"].get("npm")
    except Exception:  # nosec B110
        # Best-effort read: an unreadable package.json leaves engines_* unset.
        pass
    engines_findings = []
    for installed, req, label in ((installed_node, engines_node, "node"), (installed_npm, engines_npm, "npm")):
        if not isinstance(req, str):
            continue
        # engines.npm may be a message string (not a version range)
        # e.g. "npm is not supported, use pnpm". Skip only that shape: a
        # digit-free range such as "*" or "<*" is still a range.
        if label == "npm" and not re.search(r"\d", req) and re.search(r"[a-wyzA-WYZ]", req):
            continue
        if installed is None:
            engines_findings.append(("unknown", label, req, None))
            continue
        verdict = _engines_accepts(req, installed)
        if verdict is True:
            continue
        engines_findings.append(("broken" if verdict is False else "unknown", label, req, installed))
    # Both requirements are examined before returning: a real violation
    # outranks an unevaluable one, so a false node positive cannot hide an
    # npm violation.
    for state, label, req, installed in engines_findings:
        if state == "broken":
            return {
                "id": "DASHBOARD_NODE_ENGINES_MISMATCH",
                "status": "broken",
                "reason": f"{label} {installed} violates engines {req}",
                "detail": [f"installed {label}: {installed}", f"engines.{label}: {req}"],
            }
    # An unevaluable result is held instead of returned: a confirmed failure
    # below (lazy policy, missing receipt) must win, and this is returned only
    # if nothing else fails.
    pending_engines = None
    if engines_findings:
        _state, label, req, installed = engines_findings[0]
        reason = (
            f"{label} not recorded in PM facts but engines requires {req}"
            if installed is None
            else f"engines.{label} range {req} cannot be evaluated against {installed}"
        )
        detail = [f"engines.{label}: {req}"]
        if installed is not None:
            detail.append(f"installed {label}: {installed}")
        pending_engines = {
            "id": "DASHBOARD_NODE_ENGINES_MISMATCH",
            "status": "unknown",
            "reason": reason,
            "detail": detail,
        }
    # Lazy policy: disabled while node is missing/outdated blocks the build
    config_path, cfg = _read_config()
    config_refused = cfg is None and bool(_store().get("config_refusal"))
    lazy = True
    if isinstance(cfg, dict):
        sec = cfg.get("security", {})
        if isinstance(sec, dict) and "allow_lazy_installs" in sec:
            lazy = sec["allow_lazy_installs"] is True
    env_disabled = bool(os.environ.get("HERMES_DISABLE_LAZY_INSTALLS"))
    if env_disabled:
        lazy = False
    if not lazy and (installed_node is None or lock_node is None or installed_node != lock_node):
        return {
            "id": "DASHBOARD_LAZY_INSTALL_DISABLED",
            "status": "broken",
            "reason": "lazy installs disabled while PM node is missing",
            "detail": "HERMES_DISABLE_LAZY_INSTALLS is set" if env_disabled else "security.allow_lazy_installs is false",
        }
    # Web UI freshness: dist present and built with installed node
    dist = os.path.join(checkout, "hermes_cli", "web_dist")
    build_json = os.path.join(dist, "hermes-build.json")
    # Indeterminate toolchain (no lock pin or no installed evidence) is never healthy.
    if installed_node is None or lock_node is None:
        return {
            "id": "DASHBOARD_NODE_OUTDATED",
            "status": "unknown",
            "reason": "dashboard toolchain indeterminate (no lock pin or no PM facts)",
            "detail": [facts_path, lock_path],
        }
    if not os.path.isfile(build_json):
        return {
            "id": "DASHBOARD_WEBUI_STALE_BUILD",
            "status": "broken",
            "reason": "web UI dist not built (dashboard will build on launch)",
            "detail": dist,
        }
    if installed_node:
        try:
            with open(build_json, "r", encoding="utf-8") as f:
                built = json.load(f)
            built_node = built.get("node") if isinstance(built, dict) else None
            if not isinstance(built_node, str) or not built_node.strip():
                return {
                    "id": "DASHBOARD_WEBUI_STALE_BUILD",
                    "status": "broken",
                    "reason": "web UI build receipt is empty or invalid",
                    "detail": build_json,
                }
            if built_node and built_node != installed_node:
                return {
                    "id": "DASHBOARD_WEBUI_STALE_BUILD",
                    "status": "broken",
                    "reason": f"web UI built with node {built_node}, installed is {installed_node}",
                    "detail": build_json,
                }
            # Verify the build output is present (not just the receipt).
            index_html = os.path.join(dist, "index.html")
            if not os.path.isfile(index_html):
                return {
                    "id": "DASHBOARD_WEBUI_STALE_BUILD",
                    "status": "broken",
                    "reason": "web UI dist is incomplete (no entry page)",
                    "detail": dist,
                }
        except Exception:  # nosec B110
            return {
                "id": "DASHBOARD_WEBUI_STALE_BUILD",
                "status": "unknown",
                "reason": "web UI build receipt cannot be read",
                "detail": build_json,
            }
    if config_refused and not env_disabled:
        # The config-independent build checks above still ran, but the
        # lazy-install policy cannot be inferred from defaults. A held
        # engines result carries its own specific reason.
        return pending_engines or {
            "id": "CONFIG_UNREADABLE",
            "status": "unknown",
            "reason": "cannot read config; lazy-install policy not verified",
            "detail": config_path,
        }
    if not lazy:
        return pending_engines or {
            "id": "DASHBOARD_LAZY_INSTALL_DISABLED",
            "status": "informational",
            "reason": "lazy installs disabled (toolchain OK, web UI present)",
            "detail": "HERMES_DISABLE_LAZY_INSTALLS is set" if env_disabled else "security.allow_lazy_installs is false",
        }
    if pending_engines:
        return pending_engines
    return {
        "status": "healthy",
        "reason": "dashboard toolchain OK",
        "detail": f"node {installed_node or 'unknown'} npm {installed_npm or 'unknown'}",
    }


# --- display --------------------------------------------------------------

# Mirrors the ink renderer's colorize() branches: '#'-prefixed 3/6-digit hex,
# rgb() with exactly three channels (chalk clamps them), ansi256(any index),
# and ansi:<one of the 16 names>. The shared parser also accepts bare hex and
# rgba(), but the renderer silently leaves those uncolored.
_SKIN_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_SKIN_HEX3_RE = re.compile(r"^#[0-9a-fA-F]{3}$")
# The renderer matches in JavaScript (hermes-ink/src/ink/colorize.ts), and JS
# \s is not Python \s: no U+0085 or C0 separators, and it does include U+FEFF.
# The possessive quantifiers keep matching linear on a long digit run; the
# delimiters are never digits, so the accepted language is unchanged.
_JS_SPACE = r"[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"
_SKIN_RGB_RE = re.compile(
    rf"^rgb\({_JS_SPACE}?[0-9]++(?:,{_JS_SPACE}?[0-9]++){{2}}{_JS_SPACE}?\)$"
)
_SKIN_ANSI_RE = re.compile(rf"^ansi256\({_JS_SPACE}?[0-9]++{_JS_SPACE}?\)$")


def _builtin_skin_names():
    """Built-in skin names, or None when the skin engine cannot be consulted.

    Reads the registry directly: list_skins() also opens every user `*.yaml`,
    and a FIFO without a writer would block the report indefinitely.
    """
    try:
        from hermes_cli.skin_engine import _BUILTIN_SKINS  # type: ignore[import-not-found]
        return set(_BUILTIN_SKINS)
    except Exception:
        return None


def _skin_scan(text):
    """(duplicate-key problems, expanded node count) for a skin document.

    Duplicate detection matches upstream ruamel's policy and runs on the
    composed tree before any construction: PyYAML's merge expansion mutates
    shared anchor nodes in place, so scanning during construction would see an
    inherited key as a duplicate on the anchor's second use. Merge keys are
    allowed to repeat per mapping and are skipped, but a second `<<` in one
    mapping is reported because upstream rejects it. The merge-expanded pair
    count bounds what a load would expand to.
    """
    root = yaml.compose(text)
    if root is None:
        return [], 0, 0
    problems: list[str] = []
    loader = yaml.SafeLoader(text)
    try:
        _walk_skin_keys(root, loader, problems)
    finally:
        loader.dispose()
    sizes: dict[int, int] = {}
    budget = [0, 0]  # [largest mapping, sum of every mapping]
    _flattened_pairs(root, sizes, budget)
    return problems, budget[0], budget[1]


def _walk_skin_keys(node, loader, problems, visited=None):
    # Aliases share node objects, so an un-memoized walk expands them
    # exponentially (a "billion laughs" skin would stall every scope).
    if visited is None:
        visited = set()
    if id(node) in visited:
        return
    visited.add(id(node))
    if isinstance(node, yaml.MappingNode):
        merge_seen = False
        seen = set()
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                if merge_seen:
                    _add_problem(problems, "repeated merge key `<<`")
                merge_seen = True
            elif isinstance(key_node, yaml.ScalarNode):
                key = loader.construct_object(key_node, deep=True)
                if key in seen and len(problems) < _MAX_REPORTED_PROBLEMS:
                    problems.append(f"duplicate key {_short_repr(key)}")
                seen.add(key)
            _walk_skin_keys(value_node, loader, problems, visited)
    elif isinstance(node, yaml.SequenceNode):
        for child in node.value:
            _walk_skin_keys(child, loader, problems, visited)


# A real skin flattens to a few dozen pairs; a merge ladder grows exponentially.
_SKIN_MAX_PAIRS = 100_000


def _merge_sources(node):
    """Mappings PyYAML's flatten_mapping recurses into for `node`'s merges."""
    if not isinstance(node, yaml.MappingNode):
        return []
    sources = []
    for key_node, value_node in node.value:
        if key_node.tag != "tag:yaml.org,2002:merge":
            continue
        if isinstance(value_node, yaml.MappingNode):
            sources.append(value_node)
        elif isinstance(value_node, yaml.SequenceNode):
            sources.extend(
                child for child in value_node.value if isinstance(child, yaml.MappingNode)
            )
    return sources


def _merge_cycle(node, visiting, done):
    """True when merge keys recurse back into a mapping being flattened.

    Follows merge edges only, as PyYAML's flatten_mapping does: an ordinary
    value inside a merged mapping is constructed later, after flattening.
    """
    if id(node) in visiting:
        return True
    if id(node) in done:
        return False
    visiting.add(id(node))
    try:
        for source in _merge_sources(node):
            if _merge_cycle(source, visiting, done):
                return True
    finally:
        visiting.discard(id(node))
    done.add(id(node))
    return False


def _merge_pairs(node, sizes, budget, active, merge_done):
    """Pairs a merge value contributes: a mapping or a sequence of mappings.

    Sequence totals are memoized in `sizes` too, so an alias DAG of merge
    sequences is walked once per node.
    """
    if isinstance(node, yaml.MappingNode):
        return _mapping_pairs(node, sizes, budget, active, merge_done)
    if isinstance(node, yaml.SequenceNode):
        if id(node) in sizes:
            return sizes[id(node)]
        if id(node) in active:
            return 0
        active.add(id(node))
        try:
            total = sum(
                _merge_pairs(child, sizes, budget, active, merge_done)
                for child in node.value
            )
        finally:
            active.discard(id(node))
        sizes[id(node)] = total
        return total
    return 0


def _mapping_pairs(node, sizes, budget, active, merge_done):
    """Own plus merge-expanded pairs of one mapping, memoized.

    Merge sources are counted through their own merge keys only; their
    ordinary children are not walked here. A child that merges an active
    mapping therefore never sees an incomplete 0: the parent's total is final
    before any ordinary child is counted.

    flatten_mapping copies each merged anchor's pairs into the target, so a
    merge ladder grows exponentially. A merge cycle (merge keys recursing back
    into a mapping being flattened) has no finite count; it marks the budget
    exceeded instead.
    """
    if id(node) in sizes:
        return sizes[id(node)]
    if id(node) in active:
        return 0
    if _merge_cycle(node, set(), merge_done):
        budget[0] = budget[1] = max(_CONFIG_MAX_PAIRS, _SKIN_MAX_PAIRS) + 1
    active.add(id(node))
    try:
        own = 0
        merged = 0
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                merged += _merge_pairs(value_node, sizes, budget, active, merge_done)
            else:
                own += 1
        total = own + merged
    finally:
        active.discard(id(node))
    sizes[id(node)] = total
    budget[0] = max(budget[0], total)
    budget[1] += total
    return total


def _walk_pairs(node, sizes, budget, seen, merge_done):
    """Count every mapping in the composed tree (aliases once)."""
    if id(node) in seen:
        return
    seen.add(id(node))
    if isinstance(node, yaml.MappingNode):
        _mapping_pairs(node, sizes, budget, set(), merge_done)
        for key_node, value_node in node.value:
            if key_node.tag != "tag:yaml.org,2002:merge":
                # A complex key is constructed before PyYAML rejects it as
                # unhashable, so its subtree counts against the budget too.
                _walk_pairs(key_node, sizes, budget, seen, merge_done)
            _walk_pairs(value_node, sizes, budget, seen, merge_done)
    elif isinstance(node, yaml.SequenceNode):
        for child in node.value:
            _walk_pairs(child, sizes, budget, seen, merge_done)


def _flattened_pairs(node, sizes, budget):
    """Budget every mapping's merge-expanded pair count in the tree.

    PyYAML flattens a mapping before it constructs its values, so a child that
    merges its parent is finite; only merge cycles are refused. Sequence
    aliases are constructed once per node and do not multiply, and a recursive
    alias contributes 0 (the loader constructs it once).
    """
    _walk_pairs(node, sizes, budget, set(), set())


# The TUI colorizer's named ANSI colors (its ansi:<name> switch).
_ANSI_COLOR_NAMES = frozenset((
    "black", "red", "green", "yellow", "blue", "magenta", "cyan", "white",
    "blackBright", "redBright", "greenBright", "yellowBright",
    "blueBright", "magentaBright", "cyanBright", "whiteBright",
))


def _skin_color_ok(value):
    """A color the ink renderer applies: `#`-hex (3 or 6 digits), `rgb()` (3 channels), `ansi256()`, or `ansi:<name>`."""
    if not isinstance(value, str):
        return False
    if _SKIN_HEX_RE.match(value) or _SKIN_HEX3_RE.match(value):
        return True
    if value.startswith("ansi:"):
        return value[len("ansi:"):] in _ANSI_COLOR_NAMES
    return bool(_SKIN_RGB_RE.match(value) or _SKIN_ANSI_RE.match(value))


def _display_home():
    """$HERMES_HOME for the display check: in-process only, never a subprocess."""
    return _hermes_home_from_library() or os.environ.get("HERMES_HOME")


def _display_config(home):
    """(path, data) for the display check: in-process only, never a subprocess.

    Uses the run's cached config when another check already read it; otherwise
    reads $HERMES_HOME/config.yaml directly, so a missing file never starts
    `hermes config path` (60 s timeout). The read is non-blocking, requires a
    regular file, and both paths cap the config at _CONFIG_MAX_BYTES and the
    merge-expanded pair count at _CONFIG_MAX_PAIRS, so a swapped-in FIFO, an
    enormous config or a merge ladder cannot hang or exhaust the display report.
    """
    store = _store()
    if "config_path" in store and "config_data" in store:
        # A config already parsed by the config check pays the same cap as a
        # standalone display read.
        if store.get("config_bytes", 0) > _CONFIG_MAX_BYTES:
            return store["config_path"], None
        return store["config_path"], store["config_data"]
    path = os.path.join(home, constants.CONFIG_FILENAME)
    # lexists, not isfile: a FIFO or directory named config.yaml must reach the
    # regular-file check in _read_config_source (CONFIG_UNREADABLE), not read
    # as "not found".
    if not os.path.lexists(path):
        return None, None
    data, _, _ = _read_config_source(path, _CONFIG_MAX_BYTES)
    return path, data


def _is_link_or_junction(path):
    """True for a symlink, or on Windows a junction/reparse point.

    Python 3.11 has no os.path.isjunction and islink() does not see junctions.
    """
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return bool(isjunction(path))
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _open_skin_fd(path):
    """(fd, is_link) for a skin file, never following a final-component link.

    POSIX opens with O_NOFOLLOW and maps ELOOP to a link. Windows has no
    O_NOFOLLOW: it opens the reparse point itself with
    FILE_FLAG_OPEN_REPARSE_POINT and reports it as a link when its attributes
    carry FILE_ATTRIBUTE_REPARSE_POINT, so a symlink swapped in after the path
    check is never followed. Raises OSError when the file cannot be opened.
    """
    if os.name != "nt":
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            return os.open(path, flags), False
        except OSError as exc:
            if exc.errno == _errno.ELOOP:
                return None, True
            raise
    return _open_skin_fd_windows(path)


def _open_skin_fd_windows(path):
    """Windows no-follow open via CreateFileW(FILE_FLAG_OPEN_REPARSE_POINT)."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    windll = getattr(ctypes, "windll", None)
    if windll is None:
        raise OSError(_errno.ENOSYS, "no windll")
    kernel32 = windll.kernel32
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]

    class _AttributeTagInfo(ctypes.Structure):
        _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]

    handle = kernel32.CreateFileW(
        path,
        0x80000000,  # GENERIC_READ
        0x7,  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
        None,
        3,  # OPEN_EXISTING
        0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
        None,
    )
    win_error = getattr(ctypes, "WinError")
    if not handle or handle == wintypes.HANDLE(-1).value:
        raise win_error(kernel32.GetLastError())
    try:
        info = _AttributeTagInfo()
        if not kernel32.GetFileInformationByHandleEx(
            handle, 9, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise win_error(kernel32.GetLastError())
        if info.FileAttributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
            return None, True
        open_osfhandle = getattr(msvcrt, "open_osfhandle")
        fd = open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        handle = None  # the descriptor owns the handle now
        return fd, False
    finally:
        if handle is not None:
            kernel32.CloseHandle(handle)


def _within_dir(path, root):
    """True when `path` is `root` or below it (case-insensitive on Windows)."""
    path, root = os.path.normcase(path), os.path.normcase(root)
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # different drives on Windows
        return False


def _plain_skin_name(name):
    """True when `name` is a bare file stem, so the join stays inside skins/."""
    return (
        bool(name)
        and name not in (".", "..")
        and name.isprintable()
        and os.path.basename(name) == name
        and "\\" not in name  # POSIX basename does not split a Windows separator
    )


# A hostile skin can repeat one alias to grow any diagnostic list; cap it.
_MAX_REPORTED_PROBLEMS = 50
# A real skin is a few KB; cap the file before reading or composing it.
_SKIN_MAX_BYTES = 1024 * 1024


def _short_repr(value, limit=60):
    """repr() bounded to `limit` characters, without formatting a long scalar in full."""
    text = repr(value[:limit]) if isinstance(value, (str, bytes)) else repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _add_problem(problems, message):
    """Append a diagnostic message while under the cap."""
    if len(problems) < _MAX_REPORTED_PROBLEMS:
        problems.append(message)


def _skin_value_text(value):
    """Bounded rendering of a color value for the report.

    A nested sequence alias makes repr() expand the same object once per
    reference, so only scalars are quoted and everything else is described by
    its type.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return _short_repr(value)
    return f"<{type(value).__name__}>"


def _skin_key_text(key):
    """A color key safe for the text report: printable keys as-is, capped."""
    if isinstance(key, str) and key.isprintable():
        return key if len(key) <= 60 else key[:57] + "..."
    return _short_repr(key)


def _skin_color_problems(colors):
    """Skin color entries no surface can parse (hex, rgb(), ansi256() and ansi:<name> are accepted)."""
    if colors is None:
        return []
    if not isinstance(colors, dict):
        return ["colors is not a mapping"]
    problems: list[str] = []
    # Aliases share one object: validate each distinct value once, so a long
    # scalar reused by thousands of entries is scanned once, not per entry.
    checked: dict[int, bool] = {}
    # Sort on the bounded text: a YAML mapping may mix string keys with
    # int/bool/null, and sorted() on the raw keys raises TypeError.
    for key, value in sorted(colors.items(), key=lambda item: _short_repr(item[0])):
        if not isinstance(key, str):
            _add_problem(
                problems, f"{_skin_key_text(key)}={_skin_value_text(value)} (key is not a string)"
            )
            continue
        ident = id(value)
        if ident not in checked:
            checked[ident] = _skin_color_ok(value)
        if not checked[ident]:
            _add_problem(problems, f"{_skin_key_text(key)}={_skin_value_text(value)}")
    return problems


def check_display():
    """Audit the display skin: the configured name resolves and its YAML is usable.

    `display.skin` is applied silently: a typo, or a skin file that fails to
    parse, falls back to the `default` skin with no error on any surface, and
    `hermes doctor` does not inspect skins at all.
    """
    home = _display_home()
    if not home:
        return {
            "id": "HOME_UNRESOLVED",
            "status": "unknown",
            "reason": "cannot resolve $HERMES_HOME",
            "detail": None,
        }
    path, config = _display_config(home)
    if path is None:
        return {
            "id": "CONFIG_PATH_UNRESOLVED",
            "status": "unknown",
            "reason": "config.yaml was not found under $HERMES_HOME",
            "detail": os.path.join(home, constants.CONFIG_FILENAME),
        }
    if not isinstance(config, dict):
        return {
            "id": "CONFIG_UNREADABLE",
            "status": "unknown",
            "reason": "config.yaml could not be read as a mapping",
            "detail": path,
        }
    display = config.get("display")
    display = display if isinstance(display, dict) else {}
    raw = display.get("skin")
    skin = raw.strip() if isinstance(raw, str) and raw.strip() else "default"
    if not _plain_skin_name(skin):
        # Never follow a name outside $HERMES_HOME/skins: the check quotes what
        # it reads back in its report, so a path-like name would leak an
        # unrelated YAML file's contents into text/JSON output.
        return {
            "id": "DISPLAY_SKIN_NAME_INVALID",
            "status": "broken",
            "reason": f"display.skin {skin!r} is not a plain skin name",
            "detail": os.path.join(home, "skins"),
        }
    skins_dir = os.path.join(home, "skins")
    user_file = os.path.join(skins_dir, f"{skin}.yaml")
    # A bare name can still open an outside file through a link. Neither the
    # skins dir nor the file is allowed to resolve out of the home: a link is
    # reported before anything resolves it (realpath would stats the target
    # and an unavailable network share would stall the report), and the check
    # never quotes content from outside the skins dir.
    if _is_link_or_junction(skins_dir):
        return {
            "id": "DISPLAY_SKIN_UNVERIFIED",
            "status": "unknown",
            "reason": f"skin {skin!r} lives in a linked skins directory; not followed",
            "detail": user_file,
        }
    if not _within_dir(os.path.realpath(skins_dir), os.path.realpath(home)):
        return {
            "id": "DISPLAY_SKIN_UNVERIFIED",
            "status": "unknown",
            "reason": f"skin {skin!r} lives in a skins directory outside $HERMES_HOME",
            "detail": user_file,
        }
    if _is_link_or_junction(user_file):
        return {
            "id": "DISPLAY_SKIN_UNVERIFIED",
            "status": "unknown",
            "reason": f"skin {skin!r} is a link; not followed",
            "detail": user_file,
        }
    # lexists, not isfile: an existing FIFO or directory must reach the
    # regular-file check below instead of falling through to built-in lookup.
    if os.path.lexists(user_file):
        try:
            # The open itself must not follow a link swapped in after the checks
            # above (O_NOFOLLOW on POSIX, FILE_FLAG_OPEN_REPARSE_POINT on
            # Windows); O_NONBLOCK keeps a swapped-in FIFO from blocking the
            # open, and the descriptor is then required to be a regular file.
            try:
                fd, is_link = _open_skin_fd(user_file)
            except OSError as exc:
                if exc.errno in (_errno.ENOENT, _errno.ENOTDIR):
                    # The entry vanished between lexists() and the open (or a
                    # path component became a file or a swapped-in directory
                    # link no longer contains it): not a broken skin.
                    return {
                        "id": "DISPLAY_SKIN_UNVERIFIED",
                        "status": "unknown",
                        "reason": f"skin {skin!r} disappeared before it could be read",
                        "detail": user_file,
                    }
                raise
            if is_link:
                return {
                    "id": "DISPLAY_SKIN_UNVERIFIED",
                    "status": "unknown",
                    "reason": f"skin {skin!r} is a link; not followed",
                    "detail": user_file,
                }
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                return {
                    "id": "DISPLAY_SKIN_UNVERIFIED",
                    "status": "unknown",
                    "reason": f"skin {skin!r} is not a regular file",
                    "detail": user_file,
                }
            with os.fdopen(fd, "rb") as handle:
                raw = handle.read(_SKIN_MAX_BYTES + 1)
            if len(raw) > _SKIN_MAX_BYTES:
                return {
                    "id": "DISPLAY_SKIN_UNVERIFIED",
                    "status": "unknown",
                    "reason": f"skin {skin!r} is larger than {_SKIN_MAX_BYTES} bytes",
                    "detail": user_file,
                }
            text = raw.decode("utf-8-sig")
            key_problems, expanded, aggregate = _skin_scan(text)
            if key_problems:
                # Report before safe_load: it expands merge aliases, which a
                # deep merge ladder can make expensive on an invalid skin.
                return {
                    "id": "DISPLAY_SKIN_UNREADABLE",
                    "status": "broken",
                    "reason": f"skin {skin!r} has duplicate keys",
                    "detail": key_problems,
                }
            if expanded > _SKIN_MAX_PAIRS or aggregate > _SKIN_MAX_PAIRS:
                return {
                    "id": "DISPLAY_SKIN_UNVERIFIED",
                    "status": "unknown",
                    "reason": (
                        f"skin {skin!r} expands to {expanded} merged YAML pairs"
                        f" ({aggregate} across mappings)"
                    ),
                    "detail": user_file,
                }
            data = yaml.safe_load(text)
        except Exception as exc:  # health: any parse failure loads the default skin
            return {
                "id": "DISPLAY_SKIN_UNREADABLE",
                "status": "broken",
                "reason": f"skin {skin!r} does not parse ({type(exc).__name__})",
                "detail": user_file,
            }
        # Upstream's loader accepts any mapping that has the key (`"name" in data`);
        # an empty name still loads, so do not require it to be truthy.
        if not isinstance(data, dict) or "name" not in data:
            return {
                "id": "DISPLAY_SKIN_UNREADABLE",
                "status": "broken",
                "reason": f"skin {skin!r} is not a mapping with a `name`",
                "detail": user_file,
            }
        problems = _skin_color_problems(data.get("colors"))
        # The TUI overlays a paired palette on top of `colors`; an invalid value
        # there is dropped just like an invalid base color.
        for overlay in ("light_colors", "dark_colors"):
            problems += [f"{overlay}.{problem}" for problem in _skin_color_problems(data.get(overlay))]
        if problems:
            return {
                "id": "DISPLAY_SKIN_INVALID_COLORS",
                "status": "broken",
                "reason": f"skin {skin!r} has unparsable color values",
                "detail": problems,
            }
        return {"status": "healthy", "reason": f"skin {skin!r} loads", "detail": user_file}
    if skin == "default":
        return {"status": "healthy", "reason": "skin 'default' is built in", "detail": None}
    builtin = _builtin_skin_names()
    if builtin is None:
        return {
            "id": "DISPLAY_SKIN_UNVERIFIED",
            "status": "unknown",
            "reason": f"skin {skin!r} is not a user file and the built-in list is unavailable",
            "detail": os.path.join(home, "skins"),
        }
    if skin not in builtin:
        return {
            "id": "DISPLAY_SKIN_MISSING",
            "status": "broken",
            "reason": f"display.skin names {skin!r}, which is not a built-in or user skin",
            "detail": ", ".join(sorted(builtin)),
        }
    return {"status": "healthy", "reason": f"skin {skin!r} is built in", "detail": None}


# --- runner ---------------------------------------------------------------

_CHECKS = [
    ("config", check_config_parses),
    ("context", check_context_budget),
    ("providers", check_providers),
    ("mcp", check_mcp_servers_shape),
    ("skills", check_skills),
    ("commands", check_commands),
    # In-process by default: the doctor variant executes every approved hook,
    # so it is reachable only through the explicit `--deep` flag.
    ("hooks", check_hooks_readonly),
    ("plugins", check_plugins),
    # Label is "memories" (the $HERMES_HOME/memories/ directory the check
    # audits) — "memory" is reserved by constants.PLUGIN_SUBCATEGORY_DIRS and
    # the F3 guard forbids it as a literal here.
    ("memories", check_memory_hygiene),
    # Label is "sessions" (the per-session loop signatures audited in
    # logs/agent.log) — "session" singular is avoided for the same
    # collision-safety reason as "memories" above.
    ("sessions", check_session_health),
    ("storage", check_storage),
    ("dashboard", check_dashboard),
    # Label is "update" (the hermes-agent update lock audited for stale
    # dead-owner state) — "upgrade" is not a Hermes term, so no alias.
    ("update", check_update_lock),
    # Label is "gateway" (gateway websocket keepalive disconnects audited in
    # logs/agent.log) — "gateway_health" is longer than the surface; the
    # function keeps the longer name for grep-ability.
    ("gateway", check_gateway_health),
    # Label is "display" (the display skin surface: display.skin and its
    # $HERMES_HOME/skins/<name>.yaml file) — one label per user-facing surface.
    ("display", check_display),
]

def check_plugin_update():
    """Report whether a newer hermes-guide release is available and how to
    apply it (read-only: prints the command, never runs it).

    Complements `_version_check()` in `__init__.py` (the notice shown after
    every non-fast run) with an explicit, on-demand surface: install type,
    current vs. latest version, the exact update command for that install type
    (pinned installs cannot use `hermes plugins update`), and guide-skill
    adoption. Never mutates config or the filesystem; `--fast` skips the
    network probe.
    """
    plugin_dir = os.path.dirname(os.path.abspath(__file__))
    plugins_dir = os.path.dirname(plugin_dir)

    # Current version from the shipped manifest (no import of __init__).
    current = None
    try:
        manifest_path = os.path.join(plugin_dir, "plugin.yaml")
        with open(manifest_path, "r", encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^version:\s*[\"']?([0-9]+\.[0-9]+\.[0-9]+)", line.strip())
                if m:
                    current = m.group(1)
                    break
    except Exception:
        current = None

    # Install type from Hermes' install metadata, plus git-clone detection.
    meta_path = os.path.join(plugins_dir, ".install-metadata.json")
    pinned = False
    source = None
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            entry = meta.get("hermes-guide") if isinstance(meta, dict) else None
            if isinstance(entry, dict):
                pinned = bool(entry.get("pinned"))
                source = entry.get("source")
        except Exception:  # nosec B110 - best-effort fallthrough
            pass
    is_git = os.path.isdir(os.path.join(plugin_dir, ".git")) or os.path.isfile(
        os.path.join(plugin_dir, ".git")
    )
    # For pinned git installs, the release probe runs against `origin`, so the
    # reinstall command must target the same repository the SHA came from.
    origin_url = None
    if is_git and pinned and not _FAST_MODE.get():
        try:
            proc = subprocess.run(
                ["git", "remote", "get-url", "origin"],  # nosec B607
                capture_output=True, text=True, timeout=5, cwd=plugin_dir, check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw = proc.stdout.strip()
                # Redact embedded credentials (user:pass@) and resolve
                # relative paths against plugin_dir so the copied command
                # works from any working directory.
                if raw.startswith(("http://", "https://")):
                    # Strip userinfo from https://user:pass@host/... only;
                    # SSH URLs (ssh://git@host or git@host:path) keep their
                    # required username.
                    import re as _re
                    raw = _re.sub(r"(://)[^/@]*@", r"\1", raw)
                elif raw.startswith("git@"):
                    pass  # SCP-like SSH form carries no inline credentials
                elif raw.startswith("ssh://"):
                    pass  # SSH form keeps its required username
                elif not raw.startswith("/") and not raw.startswith("~"):
                    # Relative local path: resolve against plugin_dir.
                    raw = os.path.normpath(os.path.join(plugin_dir, raw))
                origin_url = raw
        except Exception:
            origin_url = None

    if is_git and pinned:
        install_type = "pinned git"
    elif is_git:
        install_type = "git (unpinned)"
    elif source:
        install_type = "catalog"
    else:
        install_type = "copied"

    # Latest version via git ls-remote (best effort, never raises).
    # Skipped under --fast: no subprocess/network on the degraded-host path.
    # For git installs, probe `origin`; otherwise probe the recorded (or
    # official) source so copied/catalog installs can also detect releases.
    latest = None
    latest_sha = None
    if not _FAST_MODE.get():
        remote = "origin" if is_git else (source if isinstance(source, str) and source else "https://github.com/iap/hermes-guide.git")
        try:
            proc = subprocess.run(
                ["git", "ls-remote", "--tags", "--sort=v:refname", remote],  # nosec B607
                capture_output=True, text=True, timeout=10, cwd=plugin_dir if is_git else None, check=False,
            )
            if proc.returncode == 0:
                import re as _re

                tag_re = _re.compile(r"refs/tags/v(\d+\.\d+\.\d+)(\^\{\})?$")
                # Collect (version, tag_obj_sha, peeled_sha) per tag. Tags
                # arrive sorted by ref name, and a peeled ref (^{}) follows
                # its tag, so we can fold as we go.
                latest = None
                latest_sha = None
                current_tag = None
                current_obj = None
                current_peeled = None
                def _flush():
                    nonlocal latest, latest_sha, current_tag, current_obj, current_peeled
                    if current_tag is None:
                        return
                    latest = current_tag
                    latest_sha = current_peeled if current_peeled else current_obj
                    current_tag = None
                    current_obj = None
                    current_peeled = None
                for line in proc.stdout.splitlines():
                    parts = line.split()
                    if len(parts) < 2:
                        continue
                    sha, ref = parts[0], parts[1]
                    m = tag_re.search(ref)
                    if not m:
                        continue
                    ver = m.group(1)
                    peeled = ref.endswith("^{}")
                    if ver != current_tag:
                        _flush()
                        current_tag = ver
                    if peeled:
                        current_peeled = sha
                    else:
                        current_obj = sha
                _flush()
        except Exception:
            latest = None

    # Update command tailored to the install type. Prefer the recorded
    # source (supports forks) and fall back to the official repo. For pinned
    # git installs, prefer origin's URL since the SHA came from there.
    if pinned and origin_url:
        repo = origin_url
    else:
        repo = source if isinstance(source, str) and source else "https://github.com/iap/hermes-guide.git"
    if pinned:
        # Only offer a concrete SHA when it is actually newer than the
        # installed version; otherwise a fork whose newest tag is older
        # would hand the user a downgrade command.
        newer_available = False
        if current and latest:
            try:
                newer_available = tuple(int(x) for x in latest.split(".")) > tuple(int(x) for x in current.split("."))
            except Exception:
                newer_available = False
        if latest_sha and newer_available:
            cmd = (
                f"hermes plugins install '{repo}' "
                f"--force --yes-deps --ref {latest_sha}"
            )
        else:
            cmd = (
                f"hermes plugins install '{repo}' "
                "--force --yes-deps --ref <40-character commit SHA>"
            )
    elif is_git:
        cmd = "hermes plugins update hermes-guide"
    else:
        cmd = f"hermes plugins install '{repo}' --force --yes-deps --enable"

    # Version comparison (best effort).
    update_available = False
    if current and latest:
        try:
            def _pv(v):
                return tuple(int(x) for x in v.split("."))

            update_available = _pv(latest) > _pv(current)
        except Exception:
            update_available = False

    # Guide-skill adoption (reuse the same nudge as check_skills).
    # Only report missing when Hermes home could actually be inspected;
    # an unresolved home yields an empty skill list, which would otherwise
    # masquerade as "every guide skill missing".
    home = _hermes_home()
    if home and os.path.isdir(os.path.join(home, "skills")):
        guide_names = _plugin_skill_names()
        installed = set()
        for _dirpath, fm in _iter_skills():
            fm_name = (fm or {}).get("name")
            name = fm_name if isinstance(fm_name, str) and fm_name else os.path.basename(_dirpath.rstrip(os.sep))
            installed.add(name)
        missing = sorted(guide_names - installed) if guide_names else []
        adoption_unknown = False
    else:
        missing = []
        adoption_unknown = True

    if update_available:
        status = "informational"
        reason = f"hermes-guide update available: {current} -> {latest}"
    elif current and latest and not update_available:
        status = "healthy"
        reason = f"hermes-guide is up to date ({current})"
    else:
        status = "healthy"
        if _FAST_MODE.get():
            reason = f"hermes-guide {current or 'unknown'} (fast mode: network skipped)"
        else:
            reason = f"hermes-guide {current or 'unknown'} (latest unknown)"

    detail = [f"install type: {install_type}"]
    if latest:
        detail.append(f"latest: {latest}")
    if update_available or not latest or not current:
        detail.append(f"update: {cmd}")
    else:
        detail.append("update: no update needed (already at latest)")
    if missing:
        detail.append(
            "guide skills missing: " + ", ".join(missing)
            + "  (hermes skills install iap/hermes-guide/skills/<name>)"
        )
    if adoption_unknown:
        if home:
            detail.append(
                "guide skills adoption: unknown (no skills directory under the Hermes home)"
            )
        else:
            detail.append("guide skills adoption: unknown (Hermes home not resolvable)")
    detail.append("skills tap update: hermes skills tap update iap/hermes-guide")

    return {
        "status": status,
        "reason": reason,
        "detail": detail,
    }



def labels():
    """Return the valid check labels in report order (scope validation + CLI help)."""
    return [label for label, _ in _CHECKS]


def run_all(scope=None, deep_hooks=False, fast=False):
    """Run every check, or exactly the one named by ``scope``.

    Each check is isolated: a crash in one check surfaces as a `broken`
    envelope instead of aborting the whole report (a diagnostic tool must
    survive the broken inputs it exists to diagnose).

    ``scope`` must equal one of the check labels. An unrecognized scope raises
    ``ValueError`` naming the valid ones — matching on a substring would let
    ``s`` silently run four checks and a typo report success.

    Hooks are inspected in-process by default (``check_hooks_readonly``): no
    hook runs, no subprocess starts. ``deep_hooks`` opts into the
    doctor-backed variant (``check_hooks``), which executes each approved hook
    once; the explicit ``--deep`` flag is the only path that sets it.

    ``fast`` is the degraded-host variant: no subprocess starts at all (every
    ``_run_hermes`` call short-circuits) and hooks always use the in-process
    variant. Home/config resolve from the library only; when they do not (no
    live Hermes process), each requested check reports ``unknown`` as skipped
    in fast mode instead of paying the 60 s + 90 s subprocess budgets. When
    home resolves but config.yaml is absent, the expected path is still
    reported (missing, not unknown). A partial fast report beats a
    timeout-killed full one.
    """
    _store().clear()
    valid = labels()
    if scope is not None and scope not in valid:
        raise ValueError(
            f"unknown scope {scope!r}; valid scopes: {', '.join(valid)} "
            "(if docs name a scope missing here, the installed hermes-guide "
            "predates them — run `hermes plugins update hermes-guide` "
            "(or reselect the pin on a pinned install))"
        )
    token = None
    if fast:
        home = _hermes_home_from_library()
        if not home:
            wanted = [scope] if scope is not None else valid
            return {
                label: _attach_finding({
                    "id": "FAST_MODE_UNRESOLVED",
                    "status": "unknown",
                    "reason": "skipped in fast mode: home not resolvable "
                    "without a subprocess",
                    "detail": None,
                })
                for label in wanted
            }
        # Seed the expected config path from the known home (file or not):
        # the slow-path subprocess is blocked below, so without this a
        # missing config.yaml would read unknown instead of missing.
        _store()["config_path"] = os.path.join(home, constants.CONFIG_FILENAME)
        token = _FAST_MODE.set(True)
    results = {}
    try:
        for label, fn in _CHECKS:
            if scope is not None and scope != label:
                continue
            if deep_hooks and not fast and label == "hooks":
                fn = check_hooks
            try:
                results[label] = _attach_finding(fn())
            except Exception as exc:
                results[label] = _attach_finding({
                    "id": "CHECK_CRASHED",
                    "status": "broken",
                    "reason": f"check crashed ({type(exc).__name__}: {exc})",
                    "detail": None,
                })
    finally:
        if token is not None:
            _FAST_MODE.reset(token)
    return results
