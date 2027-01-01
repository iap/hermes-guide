#!/usr/bin/env python3
"""Report the bot-review state of a pull request, read-only.

Answers one question per bot - has it reviewed *this* head, and with what
verdict - and one for the PR: may the next CodeRabbit review be requested?
The rules it encodes are in docs/agent/review-ops.md (head binding, merge stop
rule, trigger etiquette, follow-up rounds).

Usage::

    python tools/review_state.py 550
    python tools/review_state.py 550 --json
    python tools/review_state.py 550 --ledger-row
    python tools/review_state.py --verify-ruleset
    python tools/review_state.py --selftest

Exit codes: 0 every bot is head-bound and clean and no thread is open;
1 an action or a block remains; 2 the state could not be read.

It only runs read-only `gh` commands. It never posts, triggers, or merges.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone

QODO_LOGIN = "qodo-code-review"
GREPTILE_LOGIN = "greptile-apps"
GREPTILE_CHECK_APP = "greptile-apps"
CODERABBIT_LOGIN = "coderabbitai"
CODERABBIT_CHECK_APP = "coderabbitai"

QODO_HEAD_RE = re.compile(r"review updated until commit\s*(?:<a[^>]*>)?([0-9a-f]{7,40})", re.I)
CR_UP_TO_RE = re.compile(r"up to `?([0-9a-f]{4,40})`?", re.I)
# CodeRabbit's summary carries the full reviewed commit in
# `final_review_risk_coverage`, e.g.
# <!-- final_review_risk_coverage:{"sourceCommitId":"<sha>",...} -->
CR_SOURCE_RE = re.compile(r'"sourceCommitId"\s*:\s*"([0-9a-f]{40})"', re.I)
CR_SUMMARY_MARK = "summarize by coderabbit.ai"
CR_REPLY_MARK = "auto-generated reply by CodeRabbit"
# Greptile's review evidence in its check-run output summary, e.g.
# "Greptile has reviewed the Pull Request.\n\n3 files reviewed, 0 comments added."
GREPTILE_SUMMARY_RE = re.compile(
    r"\d+\s+files?\s+reviewed,\s+\d+\s+comments?\s+added", re.I
)
RATE_RE = re.compile(
    r"(?:next included review (?:will be )?available in|next included review in)"
    r"\s+(\d+)\s+(minutes?|hours?)",
    re.I,
)
TRIGGER_RE = re.compile(r"^(@coderabbitai (?:full )?review|/agentic_review)(?:\s|$)")
# Qodo's dismissal metadata line, e.g. `**Dismissed as** <code>False positive</code>`.
# Anchored to its own line so a finding title containing "Dismissed as" is never
# mistaken for the recorded reason.
QODO_DISMISS_RE = re.compile(
    r"^\s*(?:\*\*Dismissed as:?\*\*|Dismissed as)\s*:?\s*(?:<code>)?(.*?)(?:</code>|\r?\n|$)",
    re.I | re.M,
)
CR_TRIGGER_RE = re.compile(r"^@coderabbitai (?:full )?review(?:\s|$)")
NOOP_RE = re.compile(
    r"review (?:was )?skipped|rate.?limit|no (?:reviewable )?files", re.I
)

THREADS_QUERY = """
query($owner: String!, $repo: String!, $pr: Int!, $endCursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      reviewThreads(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isResolved
          isOutdated
          path
          line
          comments(first: 1) { nodes { author { login } body } }
        }
      }
    }
  }
}
"""


TIMELINE_QUERY = """
query($owner: String!, $repo: String!, $pr: Int!, $endCursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      timelineItems(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          __typename
          ... on IssueComment { databaseId }
          ... on PullRequestCommit { commit { oid } }
        }
      }
    }
  }
}
"""


class GateError(RuntimeError):
    """The state could not be read."""


def _gh(args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GateError(f"gh could not run: {exc}") from exc
    if proc.returncode != 0:
        raise GateError((proc.stderr or proc.stdout).strip() or "gh failed")
    return proc.stdout


def _json_lines(path: str, jq: str) -> list[dict]:
    out = _gh(["api", path, "--paginate", "--jq", jq])
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def _repo(explicit: str | None) -> str:
    if explicit:
        return explicit
    return _gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]).strip()


def fetch(pr: int, repo: str) -> dict:
    base = f"repos/{repo}"
    view = json.loads(
        _gh(["pr", "view", str(pr), "--repo", repo, "--json", "headRefOid,mergeStateStatus"])
    )
    head = view["headRefOid"]
    owner, name = repo.split("/", 1)
    threads_out = _gh(
        [
            "api",
            "graphql",
            "--paginate",
            "-f",
            f"query={THREADS_QUERY}",
            "-F",
            f"owner={owner}",
            "-F",
            f"repo={name}",
            "-F",
            f"pr={pr}",
            "--jq",
            ".data.repository.pullRequest.reviewThreads.nodes[]"
            " | {resolved: .isResolved, outdated: .isOutdated, path, line,"
            " author: .comments.nodes[0].author.login}",
        ]
    )
    timeline_out = _gh(
        [
            "api",
            "graphql",
            "--paginate",
            "-f",
            f"query={TIMELINE_QUERY}",
            "-F",
            f"owner={owner}",
            "-F",
            f"repo={name}",
            "-F",
            f"pr={pr}",
            "--jq",
            (
                ".data.repository.pullRequest.timelineItems.nodes[]"
                ' | if .__typename == "IssueComment" then {kind: "comment", id: .databaseId}'
                ' elif .__typename == "PullRequestCommit" then {kind: "commit", oid: .commit.oid}'
                " else empty end"
            ),
        ]
    )
    return {
        "head": head,
        "reviews": _json_lines(
            f"{base}/pulls/{pr}/reviews",
            ".[] | {user: .user.login, state, commit: .commit_id, submitted: .submitted_at, body}",
        ),
        "comments": _json_lines(
            f"{base}/issues/{pr}/comments",
            ".[] | {id, user: .user.login, created: .created_at, updated: .updated_at, body}",
        ),
        "checks": _json_lines(
            f"{base}/commits/{head}/check-runs",
            ".check_runs[] | {id, name, app: .app.slug, status, conclusion,"
            " started: .started_at, completed: .completed_at, summary: .output.summary}",
        ),
        "statuses": _json_lines(
            f"{base}/commits/{head}/statuses", ".[] | {context, state, created: .created_at}"
        ),
        "merge_state": view["mergeStateStatus"],
        "threads": [json.loads(line) for line in threads_out.splitlines() if line.strip()],
        "timeline": [json.loads(line) for line in timeline_out.splitlines() if line.strip()],
        "head_commit": _gh(
            ["api", f"{base}/commits/{head}", "--jq", ".commit.committer.date"]
        ).strip(),
    }


# Essential branch-ruleset facts documented in review-ops.md#branch-protection.
# A mismatch means either the ruleset changed (update this and the document
# deliberately) or the document is stale.
RULESET_REQUIRED_RULES = {
    "pull_request",
    "required_signatures",
    "non_fast_forward",
    "code_scanning",
    "required_status_checks",
}
MASTER_REF = "refs/heads/master"
# Required contexts and the reporter GitHub binds each one to: a commit status
# carries no integration id, while Analyze (actions) is the GitHub Actions
# check run (integration 15368).
RULESET_EXPECTED_CONTEXTS: dict[str, int | None] = {"gate": None, "Analyze (actions)": 15368}
RULESET_EXPECTED_SCANNERS = {"CodeQL"}
# RepositoryRole ids: maintain=2, write=4, admin=5.
RULESET_EXPECTED_BYPASS = ("RepositoryRole", 5, "pull_request")


def _ref_pattern_regex(pattern: str) -> re.Pattern[str]:
    """Regex for a GitHub ref_name pattern.

    GitHub uses Ruby File.fnmatch with File::FNM_PATHNAME: `*` and `?` never
    match `/`, a `**/` path segment matches zero or more directories, and
    `[...]` matches one character class member (never `/`). A `**` that is not
    a whole path segment behaves like `*` and does not cross `/`.
    """
    out: list[str] = []
    i = 0
    component_start = True
    while i < len(pattern):
        ch = pattern[i]
        if ch == "/":
            out.append("/")
            component_start = True
            i += 1
        elif ch == "*":
            if component_start and pattern.startswith("**/", i):
                out.append("(?:.*/)?")
                i += 3
            else:
                while i < len(pattern) and pattern[i] == "*":
                    i += 1
                out.append("[^/]*")
                component_start = False
        elif ch == "?":
            out.append("[^/]")
            component_start = False
            i += 1
        elif ch == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape(ch))
                i += 1
            else:
                inner = pattern[i + 1:end]
                # Ruby's fnmatch negates a class with a leading `!` (and `^`).
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append(f"(?:(?!/)[{inner}])")
                i = end + 1
            component_start = False
        else:
            out.append(re.escape(ch))
            component_start = False
            i += 1
    return re.compile("^" + "".join(out) + "$")


def _ref_matches(pattern: str, ref: str, default_branch: str | None) -> bool:
    """Whether a ruleset ref_name condition entry matches `ref`.

    GitHub accepts literal refs, fnmatch patterns, `~ALL` and `~DEFAULT_BRANCH`.
    """
    if pattern == "~ALL":
        return True
    if pattern == "~DEFAULT_BRANCH":
        return default_branch is not None and ref == f"refs/heads/{default_branch}"
    try:
        return bool(_ref_pattern_regex(pattern).match(ref))
    except re.error:
        return pattern == ref


def ruleset_covers(detail: dict, ref: str, default_branch: str | None) -> bool:
    """Whether a ruleset's ref_name include/exclude conditions cover `ref`."""
    cond = (detail.get("conditions") or {}).get("ref_name") or {}
    includes = cond.get("include") or []
    excludes = cond.get("exclude") or []
    return any(_ref_matches(p, ref, default_branch) for p in includes) and not any(
        _ref_matches(p, ref, default_branch) for p in excludes
    )


def _uses_default_branch(details: list[dict]) -> bool:
    for d in details:
        cond = (d.get("conditions") or {}).get("ref_name") or {}
        if any("~DEFAULT_BRANCH" in (cond.get(key) or []) for key in ("include", "exclude")):
            return True
    return False


def normalize_ruleset(detail: dict) -> dict:
    """Normalize one ruleset API object into the facts review-ops.md documents."""
    rules = detail.get("rules") or []
    pull: dict = next((r for r in rules if r.get("type") == "pull_request"), {})
    params = pull.get("parameters") or {}
    contexts: dict[str, int | None] = {}
    scanners: set[str] = set()
    for rule in rules:
        if rule.get("type") == "required_status_checks":
            contexts = {
                c.get("context", ""): c.get("integration_id")
                for c in (rule.get("parameters") or {}).get("required_status_checks", [])
            }
        elif rule.get("type") == "code_scanning":
            scanners |= {
                t.get("tool")
                for t in (rule.get("parameters") or {}).get("code_scanning_tools") or []
            }
    return {
        "name": detail.get("name"),
        "enforcement": detail.get("enforcement"),
        "contexts": contexts,
        "scanners": scanners,
        "rules": {r.get("type") for r in rules},
        "required_approving_review_count": params.get("required_approving_review_count"),
        "required_review_thread_resolution": params.get("required_review_thread_resolution"),
        "refs": set(
            ((detail.get("conditions") or {}).get("ref_name") or {}).get("include") or []
        ),
        "bypass": {
            (a.get("actor_type"), a.get("actor_id"), a.get("bypass_mode"))
            for a in detail.get("bypass_actors") or []
        },
    }


def _covering_rulesets(details: list[dict], default_branch: str | None) -> list[dict]:
    """Active branch rulesets whose ref conditions cover master, Default first."""
    covering = [d for d in details if ruleset_covers(d, MASTER_REF, default_branch)]
    return sorted(covering, key=lambda d: (d.get("name") != "Default", d.get("name") or ""))


def fetch_rulesets(repo: str) -> list[dict]:
    """Normalized live branch rulesets covering master, read-only."""
    listed = _json_lines(f"repos/{repo}/rulesets", ".[]")
    branch = [
        r for r in listed if r.get("target") == "branch" and r.get("enforcement") == "active"
    ]
    if not branch:
        raise GateError("no active branch ruleset")
    # The first active entry is not necessarily master's: read every one and
    # keep only the rulesets whose ref conditions actually cover master,
    # honoring include patterns, symbolic refs and exclusions.
    details = [json.loads(_gh(["api", f"repos/{repo}/rulesets/{r['id']}"])) for r in branch]
    default_branch = None
    if _uses_default_branch(details):
        default_branch = _gh(["api", f"repos/{repo}", "--jq", ".default_branch"]).strip()
    covering = _covering_rulesets(details, default_branch)
    if not covering:
        raise GateError(f"no active branch ruleset covers {MASTER_REF}")
    return [normalize_ruleset(d) for d in covering]


def ruleset_problems(live: dict) -> list[str]:
    """Differences between the live ruleset and the built-in baseline.

    The baseline constants in this file mirror the facts documented in
    docs/agent/review-ops.md#branch-protection; a policy change must update
    both.
    """
    problems: list[str] = []
    if live.get("name") != "Default":
        problems.append(f"ruleset name {live.get('name')!r}, expected 'Default'")
    if live.get("enforcement") != "active":
        problems.append(f"enforcement {live.get('enforcement')!r}, expected 'active'")
    contexts = live.get("contexts") or {}
    if contexts != RULESET_EXPECTED_CONTEXTS:
        problems.append(
            "required contexts "
            f"{sorted(f'{k}:{v}' for k, v in contexts.items())}, expected "
            f"{sorted(f'{k}:{v}' for k, v in RULESET_EXPECTED_CONTEXTS.items())}"
        )
    missing = RULESET_REQUIRED_RULES - (live.get("rules") or set())
    if missing:
        problems.append(f"missing rules {sorted(missing)}")
    if live.get("required_approving_review_count") != 0:
        problems.append(
            "required_approving_review_count "
            f"{live.get('required_approving_review_count')!r}, expected 0"
        )
    if live.get("required_review_thread_resolution") is not True:
        problems.append("required_review_thread_resolution is not enforced")
    if MASTER_REF not in (live.get("refs") or set()):
        problems.append(
            f"ruleset refs {sorted(live.get('refs') or set())}, expected {MASTER_REF}"
        )
    scanners = live.get("scanners") or set()
    if not RULESET_EXPECTED_SCANNERS.issubset(scanners):
        problems.append(
            f"code scanning tools {sorted(scanners)}, expected "
            f"{sorted(RULESET_EXPECTED_SCANNERS)} required"
        )
    bypass = live.get("bypass") or set()
    if RULESET_EXPECTED_BYPASS not in bypass:
        problems.append(
            f"bypass actors {sorted(f'{t}:{i}:{m}' for t, i, m in bypass)}, "
            "expected RepositoryRole:5:pull_request"
        )
    unexpected = sorted(
        f"{t}:{i}:{m}" for t, i, m in bypass if (t, i, m) != RULESET_EXPECTED_BYPASS
    )
    if unexpected:
        problems.append(f"unexpected bypass actors {unexpected}")
    return problems


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _login(user: str | None) -> str:
    """Bot logins carry a `[bot]` suffix on the REST surface but not GraphQL."""
    return (user or "").removesuffix("[bot]")


def _short(sha: str | None) -> str:
    return (sha or "")[:8]


def _head_bound(bound: str | None, head: str) -> bool:
    return bool(bound) and head.startswith(bound or "")


def _latest_check(
    checks: list[dict], name: str, app: str | None = None
) -> dict | None:
    # Keep queued runs (started_at is null until they begin) so a newer queued
    # rerun supersedes an older success on the same head; run ids increase with
    # creation, so they order runs even when started is missing. When app is
    # given, only check runs published by that GitHub App count.
    runs = [c for c in checks if c["name"] == name]
    if app is not None:
        runs = [c for c in runs if c.get("app") == app]
    return max(runs, key=lambda c: (c.get("id") or 0, c.get("started") or "")) if runs else None


def _unquoted(body: str | None) -> str:
    """Comment text without quoted (`>`) lines."""
    return "\n".join(
        line for line in (body or "").splitlines() if not line.lstrip().startswith(">")
    )


def _html_text(fragment: str) -> str:
    """Visible text of a small HTML fragment, whitespace normalized."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip()


def _qodo_dismiss_reason(block: str) -> str | None:
    """Dismissal reason Qodo recorded on its metadata line, when present."""
    match = QODO_DISMISS_RE.search(block)
    if not match:
        return None
    return _html_text(match.group(1)) or None


def _trigger_comments_on_head(data: dict, now: datetime) -> list[dict]:
    """Trigger comments posted for the current head.

    The PR timeline records when the head arrived on the PR: a trigger listed
    before the head commit's PullRequestCommit node was meant for an earlier
    head even when its timestamp is after the commit's committer date. Falls
    back to the head boundary (earlier of the head commit committer date and
    the earliest check-run start) when a timeline position is unknown.
    """
    head = data["head"]
    checks_started = [
        _ts(c.get("started")) for c in (data.get("checks") or []) if c.get("started")
    ]
    boundary_candidates = [
        t for t in [_ts(data.get("head_commit")), *checks_started] if t
    ]
    boundary = min(boundary_candidates) if boundary_candidates else None
    timeline = data.get("timeline") or []
    head_arrival = None
    for index, item in enumerate(timeline):
        if item.get("kind") == "commit" and item.get("oid") == head:
            head_arrival = index
    comment_positions = {
        item.get("id"): index
        for index, item in enumerate(timeline)
        if item.get("kind") == "comment" and item.get("id") is not None
    }

    def on_head(comment: dict) -> bool:
        position = comment_positions.get(comment.get("id"))
        if head_arrival is not None and position is not None:
            return position > head_arrival
        if boundary is None:
            return True
        return (_ts(comment["created"]) or now) >= boundary

    return [
        c
        for c in data.get("comments", [])
        if TRIGGER_RE.match(c["body"] or "") and on_head(c)
    ]


def _qodo_head(body: str | None) -> str | None:
    """Head named by a Qodo review summary, ignoring quoted (`>`) lines."""
    heads = QODO_HEAD_RE.findall(_unquoted(body))
    return heads[-1] if heads else None


def qodo_state(data: dict) -> dict:
    comments = [c for c in data["comments"] if _login(c["user"]) == QODO_LOGIN]
    if not comments:
        return {"bot": "qodo", "state": "not-heard", "bound": None, "open": 0, "dismissed": []}
    # Qodo also posts quote replies to our comments from the same login; the
    # review summary is a comment whose own (unquoted) text names the reviewed
    # head. A summary that names the current head wins; otherwise take the
    # newest summary (created time, then updated) so a stale one is reported.
    reviewed = [c for c in comments if _qodo_head(c["body"])]
    latest = max(
        reviewed or comments,
        key=lambda c: (
            bool(_head_bound(_qodo_head(c["body"]), data["head"])),
            c["created"],
            c["updated"],
        ),
    )
    bound = _qodo_head(latest["body"])
    open_titles: set[str] = set()
    dismissed: list[dict[str, str | None]] = []
    for block in re.split(r"(?=<summary>)", _unquoted(latest["body"])):
        title = re.match(r"<summary>\s*\d+\.\s+(.*?)(?:</summary>|$)", block)
        if not title:
            continue
        # Qodo wraps a closed finding's title in <s>...</s> and appends the
        # status as a following <code> element; an open finding has no
        # status element. Inspect only the status part so a title that
        # mentions the dismissed marker is not mistaken for a dismissed
        # finding, and keep inline <code> text inside the title.
        summary_html = title.group(1)
        closed = re.match(r"<s>(.*?)</s>\s*(.*)$", summary_html)
        title_html = closed.group(1) if closed else summary_html
        status_html = closed.group(2) if closed else ""
        if "✓ Resolved" in status_html:
            continue
        if "✗ Dismissed" in status_html:
            dismissed.append({"title": _html_text(title_html), "reason": _qodo_dismiss_reason(block)})
            continue
        open_titles.add(re.sub(r"\s+", " ", summary_html).strip())
    state = "clean" if _head_bound(bound, data["head"]) and not open_titles else (
        "findings" if _head_bound(bound, data["head"]) else "stale"
    )
    # Render the bound with the same head prefix the ledger row prints, so a
    # head-bound verdict never reads as a mismatched (stale) row.
    shown = _short(data["head"]) if _head_bound(bound, data["head"]) else _short(bound) or None
    return {
        "bot": "qodo",
        "state": state,
        "bound": shown,
        "open": len(open_titles),
        "dismissed": dismissed,
    }


def greptile_state(data: dict) -> dict:
    rows = [r for r in data["reviews"] if _login(r["user"]) == GREPTILE_LOGIN]
    on_head = [
        r
        for r in rows
        if _head_bound(r.get("commit"), data["head"]) and r["state"] != "DISMISSED"
    ]
    open_threads = [
        t
        for t in data["threads"]
        if _login(t["author"]) == GREPTILE_LOGIN and not t["resolved"]
    ]
    check = _latest_check(data["checks"], "Greptile Review", app=GREPTILE_CHECK_APP)
    submitted = [r for r in on_head if r.get("submitted")]
    approved = [r["submitted"] for r in submitted if r["state"] == "APPROVED"]
    changes = [r["submitted"] for r in submitted if r["state"] == "CHANGES_REQUESTED"]
    blocking = bool(changes) and (not approved or max(approved) <= max(changes))
    # A successful check is evidence only when its summary reports the review
    # it ran ("N files reviewed, M comments added"), not merely a green status.
    check_summary = (check.get("summary") or "") if check else ""
    check_clean = bool(
        check
        and check["conclusion"] == "success"
        and GREPTILE_SUMMARY_RE.search(check_summary)
    )
    if open_threads or blocking:
        state = "findings"
    elif on_head:
        state = "clean"
    elif check_clean:
        # The check runs on the head commit by construction, so with no
        # unresolved threads it is head-bound evidence of a clean pass.
        state = "clean"
    else:
        state = "not-heard"
    # A clean check-run is bound to the head by construction; carry it so the
    # generated ledger row names the reviewed head instead of '-'.
    bound = (
        _short(on_head[-1]["commit"])
        if on_head
        else (_short(data["head"]) if check_clean else None)
    )
    return {
        "bot": "greptile",
        "state": state,
        "bound": bound,
        "open": len(open_threads),
    }


def coderabbit_state(data: dict, now: datetime) -> dict:
    rows = [r for r in data["reviews"] if _login(r["user"]) == CODERABBIT_LOGIN]
    on_head = [
        r
        for r in rows
        if _head_bound(r.get("commit"), data["head"]) and r["state"] != "DISMISSED"
    ]
    open_threads = [
        t for t in data["threads"] if _login(t["author"]) == CODERABBIT_LOGIN and not t["resolved"]
    ]
    check = _latest_check(data["checks"], "CodeRabbit", app=CODERABBIT_CHECK_APP)
    comments = [c for c in data["comments"] if _login(c["user"]) == CODERABBIT_LOGIN]
    # The summary comment carries the head it reviewed: the full source sha in
    # its coverage marker, else `up to <short sha>` (only when the full marker
    # is absent). The newest summary comment is the applicable one; auto-
    # generated replies and chat replies are not summaries, so a later reply
    # with a stale abbreviated marker cannot hide a valid summary. Quoted lines
    # are not evidence.
    def marker(body: str | None) -> tuple[str, str] | None:
        text = _unquoted(body)
        sources = CR_SOURCE_RE.findall(text)
        if sources:
            return ("full", sources[-1])
        ups = CR_UP_TO_RE.findall(text)
        if ups:
            return ("up to", ups[-1])
        return None

    # Only a review summary is evidence, never an auto-generated reply: a
    # qualifying summary is a non-reply comment carrying either CodeRabbit's
    # summary tag or the full sourceCommitId marker (an untagged full marker
    # competes with tagged summaries; a tagged summary may use `up to`).
    summaries: list[tuple[dict, tuple[str, str]]] = []
    for c in comments:
        text = _unquoted(c["body"])
        if CR_REPLY_MARK in text:
            continue
        m = marker(c["body"])
        if m and (CR_SUMMARY_MARK in text or m[0] == "full"):
            summaries.append((c, m))
    chosen = max(summaries, key=lambda cm: cm[0]["updated"]) if summaries else None
    up_to = None
    up_to_created = None
    if chosen:
        up_to = chosen[1][1]
        # The immutable creation time: an in-place edit must not refresh a
        # stale summary past the head's check start.
        up_to_created = chosen[0]["created"]
    # A later chat reply must not erase a rate-limit refusal: read the newest
    # rate-limit notice on its own. A dedicated refusal reply is measured from
    # its immutable created time (an edit must not move the window). When
    # CodeRabbit injects the notice into its existing summary comment by
    # editing it in place, created_at is the earlier review and updated_at is
    # when the notice appeared, so use updated_at for a summary comment.
    # Pick the notice by its effective time, not by created time: an older
    # summary edited later can be newer than a dedicated refusal created after
    # the summary.
    reset = None
    refused_at = None
    newest: tuple[datetime, datetime] | None = None
    for c in comments:
        body = c["body"] or ""
        # CodeRabbit formats its own summary warning as a blockquote. In an
        # auto-generated chat reply, only the reply's own words are evidence.
        text = _unquoted(body)
        reply = CR_REPLY_MARK in text
        rate = RATE_RE.search(text if reply else body)
        if not rate:
            continue
        notice = c["created"]
        if not reply and CR_SUMMARY_MARK in text and c.get("updated"):
            notice = max(notice, c["updated"])
        stamp = datetime.fromisoformat(notice.replace("Z", "+00:00"))
        minutes = int(rate.group(1)) * (60 if rate.group(2).lower().startswith("hour") else 1)
        # GitHub timestamps have second precision. In a tie, wait longer.
        window = (stamp, stamp + timedelta(minutes=minutes + 2))
        if newest is None or window > newest:
            newest = window
    if newest is not None:
        stamp, reset = newest
        refused_at = stamp.isoformat().replace("+00:00", "Z")
    check_summary = (check.get("summary") or "").strip() if check else ""
    check_noop = bool(
        check
        and check["conclusion"] == "success"
        and NOOP_RE.search(check_summary)
    )
    # A successful check with an empty summary is not a completed review.
    check_ok = bool(
        check and check["conclusion"] == "success" and check_summary and not check_noop
    )
    # A no-op check that predates the current request is not the reply to it
    # (the request's own run may not be visible yet): keep waiting instead of
    # escalating. Compare the check's start with the newest CodeRabbit trigger
    # (a /agentic_review for Qodo is not a CodeRabbit request); fail closed
    # when the start time cannot establish the ordering.
    check_time = _ts(check.get("started")) if check else None
    latest_trigger = max(
        (
            c
            for c in _trigger_comments_on_head(data, now)
            if CR_TRIGGER_RE.match(c["body"] or "") and _ts(c.get("created"))
        ),
        key=lambda c: c["created"],
        default=None,
    )
    trigger_time = _ts(latest_trigger["created"]) if latest_trigger else None
    noop_from_request = check_noop and (
        trigger_time is None
        or (check_time is not None and check_time >= trigger_time)
    )
    pending = bool(check and check["status"] in {"queued", "in_progress"})
    submitted = [r for r in on_head if r.get("submitted")]
    approved = [r["submitted"] for r in submitted if r["state"] == "APPROVED"]
    changes = [r["submitted"] for r in submitted if r["state"] == "CHANGES_REQUESTED"]
    # A later COMMENTED never clears a standing CHANGES_REQUESTED; only a
    # later APPROVED does.
    blocking = bool(changes) and (not approved or max(approved) <= max(changes))
    # A comment-only review with no findings posts no review row: the check-run
    # on the head plus the summary that names it are the record. A full source
    # sha binds exactly; an abbreviated `up to` sha also has to postdate the
    # head's CodeRabbit check (or head commit), so an old summary that happens
    # to share a short prefix cannot clear a new head.
    summary_created = _ts(up_to_created)
    evidence_time = (
        _ts(check.get("started")) if check else None
    ) or _ts(data.get("head_commit"))
    summary_bound = (
        bool(up_to)
        and _head_bound(up_to, data["head"])
        and (
            len(up_to or "") >= 40
            or (
                summary_created is not None
                and evidence_time is not None
                and summary_created >= evidence_time
            )
        )
    )
    if open_threads or blocking:
        state = "findings"
    elif on_head and check_ok:
        state = "clean"
    elif check_ok and summary_bound:
        state = "clean"
    elif check_ok:
        state = "record-mismatch"
    elif reset and now < reset:
        state = "rate-limited"
    elif pending:
        state = "pending"
    elif check and check["conclusion"] == "skipped":
        state = "check-skipped"
    elif noop_from_request:
        state = "check-noop"
    else:
        state = "record-mismatch" if on_head else "not-heard"
    bound: str | None
    if on_head or summary_bound:
        bound = _short(data["head"])
    else:
        bound = _short(up_to) if up_to else None
    return {
        "bot": "coderabbit",
        "state": state,
        "bound": bound or None,
        "open": len(open_threads),
        "reset": reset.isoformat().replace("+00:00", "Z") if reset else None,
        "refused_at": refused_at,
        "served": check_ok,
    }


def next_action(states: list[dict], cr_trigger: bool, cr_retry: bool = False) -> str:
    by = {s["bot"]: s for s in states}
    auto_open = by["qodo"]["open"] + by["greptile"]["open"]
    if auto_open:
        return "TRIAGE_AUTO_FINDINGS"
    if by["qodo"]["state"] == "not-heard":
        return "WAIT_QODO"
    if by["qodo"]["state"] == "stale":
        # Qodo re-reviews every head automatically; a stale record is a wait,
        # never a reason to post /agentic_review.
        return "WAIT_QODO"
    if by["greptile"]["state"] != "clean":
        # Greptile auto-reviews every head too: not heard, or a blocking
        # findings verdict with no open thread, withholds the CodeRabbit
        # trigger until Greptile is clean on the head.
        return "WAIT_GREPTILE"
    cr = by["coderabbit"]
    if cr["state"] == "clean":
        return "MERGE_IF_AUTHORIZED"
    if cr["state"] == "rate-limited":
        return f"WAIT_UNTIL {cr['reset']}"
    if cr["state"] in {"pending", "findings"}:
        return "WAIT_CODERABBIT"
    if cr_retry and not cr.get("served"):
        # One trigger per head; a request refused with a rate-limit reply is
        # not a review, so exactly one retry is allowed after reset_at. This
        # applies to a record mismatch too (e.g. an older no-op check that is
        # not the reply to the refused request), unless a successful non-no-op
        # check already served a review (record-mismatch waits).
        return "TRIGGER_CODERABBIT_ONCE"
    if cr["state"] == "record-mismatch":
        return "WAIT_CODERABBIT"
    if cr["state"] == "check-noop":
        # A completed no-op check (review skipped, no reviewable files, rate
        # limit) is not a review. On an unqueued head it is the normal first
        # state; after a trigger that it postdates it must surface for
        # escalation.
        return "ESCALATE_CODERABBIT" if cr_trigger else "TRIGGER_CODERABBIT_ONCE"
    if cr_trigger:
        return "WAIT_CODERABBIT"
    return "TRIGGER_CODERABBIT_ONCE"


def evaluate(data: dict, now: datetime) -> dict:
    head = data["head"]
    states = [qodo_state(data), greptile_state(data), coderabbit_state(data, now)]
    on_head_triggers = _trigger_comments_on_head(data, now)
    cr_triggers = [
        c for c in on_head_triggers if CR_TRIGGER_RE.match(c["body"] or "")
    ]
    cr_trigger = bool(cr_triggers)
    open_threads = [t for t in data["threads"] if not t["resolved"]]
    gate_rows = [s for s in data["statuses"] if s["context"] == "gate"]
    gate = max(gate_rows, key=lambda s: s["created"]) if gate_rows else None
    gate_ok = bool(gate and gate["state"] == "success")
    # Required contexts: the `gate` commit status and the `Analyze (actions)`
    # check run; CodeQL is enforced by the ruleset's code_scanning rule and
    # reflected in merge_state.
    analyze = _latest_check(data["checks"], "Analyze (actions)")
    ci_ok = gate_ok and bool(analyze and analyze["conclusion"] == "success")
    cr_state = next(s for s in states if s["bot"] == "coderabbit")
    refused_at = cr_state.get("refused_at")
    cr_retry = bool(
        len(cr_triggers) == 1
        and refused_at
        and (_ts(refused_at) or now) >= (_ts(cr_triggers[0]["created"]) or now)
    )
    action = next_action(states, cr_trigger, cr_retry)
    blockers: list[str] = []
    if not ci_ok:
        blockers.append("ci")
    blockers.extend(f"{s['bot']}:{s['state']}" for s in states if s["state"] != "clean")
    if open_threads:
        blockers.append(f"threads:{len(open_threads)}")
    if data.get("merge_state") != "CLEAN":
        blockers.append(f"mergeState:{data.get('merge_state')}")
    ready = not blockers
    if ready:
        action = "MERGE_IF_AUTHORIZED"
    elif action == "MERGE_IF_AUTHORIZED":
        action = "BLOCKED " + ",".join(blockers)
    return {
        "head": head,
        "states": states,
        "open_threads": [
            {"path": t["path"], "line": t["line"], "author": t["author"]} for t in open_threads
        ],
        "ci_ok": ci_ok,
        "trigger_on_head": cr_trigger,
        "action": action,
        "ready": ready,
    }


# The ledger's verdict vocabulary (docs/agent/review-ops.md#review-ledger).
_LEDGER_VERDICTS = {
    "clean": "clean",
    "findings": "findings",
    "not-heard": "waiting",
    "stale": "waiting",
    "pending": "waiting",
    "record-mismatch": "waiting",
    "rate-limited": "rate-limited",
    "check-skipped": "check-skipped",
    "check-noop": "check-noop",
}


def ledger_rows(result: dict) -> list[str]:
    """Review-ledger rows for the evaluated head.

    Only the fields the state reader knows are filled; attempt, requested,
    reply, findings and disposition stay '-' until an agent records them.
    """
    rows = []
    for s in result["states"]:
        verdict = _LEDGER_VERDICTS.get(s["state"], "waiting")
        rows.append(
            f"| {_short(result['head'])} | {s['bot']} | {s['bound'] or '-'} | - | - | - "
            f"| {s.get('reset') or '-'} | - | - | {verdict} |"
        )
    return rows


def _selftest() -> int:
    head = "0123456789abcdef0123456789abcdef01234567"
    failures: list[str] = []
    count = 0

    def case(name: str, got, want) -> None:
        nonlocal count
        count += 1
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    case(
        "qodo head",
        QODO_HEAD_RE.findall(
            'Review updated until commit <a href="https://github.com/o/r/commit/abc1234">abc1234</a>'
        )[-1],
        "abc1234",
    )
    case("qodo head bound", _head_bound("0123456", head), True)
    case("qodo head stale", _head_bound("fffffff", head), False)
    rate = RATE_RE.search("**Next included review available in 45 minutes.**")
    case("rate limit", rate.group(1) if rate else None, "45")
    rate_h = RATE_RE.search("Your next included review will be available in 2 hours.")
    case("rate limit hours", rate_h.group(2) if rate_h else None, "hours")
    case("trigger", bool(TRIGGER_RE.match("@coderabbitai review")), True)
    case("trigger prose", bool(TRIGGER_RE.match("please @coderabbitai review this")), False)
    case("noop", bool(NOOP_RE.search("Automatic reviews are disabled; review skipped")), True)
    case(
        "up to",
        CR_UP_TO_RE.findall("Review finished up to `0123456`")[-1],
        "0123456",
    )
    now = datetime(2026, 12, 19, 2, 0, tzinfo=timezone.utc)
    cr = coderabbit_state(
        {
            "head": head,
            "reviews": [],
            "comments": [
                {
                    "user": CODERABBIT_LOGIN,
                    "created": "2026-12-19T01:31:25Z",
                    "updated": "2026-12-19T01:31:25Z",
                    "body": "**Next included review available in 45 minutes.**",
                }
            ],
            "checks": [],
            "threads": [],
        },
        now,
    )
    case("rate-limited state", cr["state"], "rate-limited")
    case("reset arithmetic", cr["reset"], "2026-12-19T02:18:25Z")
    cr_inplace = coderabbit_state(
        {
            "head": head,
            "reviews": [],
            "comments": [
                {
                    "user": CODERABBIT_LOGIN,
                    "created": "2026-12-19T01:00:00Z",
                    "updated": "2026-12-19T05:00:00Z",
                    "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                    "<!-- This is an auto-generated comment: rate limited by coderabbit.ai -->\n"
                    "> ## Review limit reached\n"
                    "> **Next included review available in 32 minutes.**\n",
                }
            ],
            "checks": [],
            "threads": [],
        },
        datetime(2026, 12, 19, 5, 10, tzinfo=UTC),
    )
    case(
        "in-place summary rate-limit notice uses updated time",
        cr_inplace["refused_at"],
        "2026-12-19T05:00:00Z",
    )
    case(
        "in-place summary rate-limit reset",
        cr_inplace["reset"],
        "2026-12-19T05:34:00Z",
    )
    case("in-place summary rate-limit state", cr_inplace["state"], "rate-limited")
    cr_edited_reply = coderabbit_state(
        {
            "head": head,
            "reviews": [],
            "comments": [
                {
                    "user": CODERABBIT_LOGIN,
                    "created": "2026-12-19T01:00:00Z",
                    "updated": "2026-12-19T05:00:00Z",
                    "body": "<!-- This is an auto-generated reply by CodeRabbit -->\n\n"
                    "**Next included review available in 32 minutes.**",
                }
            ],
            "checks": [],
            "threads": [],
        },
        datetime(2026, 12, 19, 1, 10, tzinfo=UTC),
    )
    case(
        "edited dedicated refusal reply keeps created time",
        cr_edited_reply["reset"],
        "2026-12-19T01:34:00Z",
    )
    cr_mixed_notices = coderabbit_state(
        {
            "head": head,
            "reviews": [],
            "comments": [
                {
                    "user": CODERABBIT_LOGIN,
                    "created": "2026-12-19T01:00:00Z",
                    "updated": "2026-12-19T03:00:00Z",
                    "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                    "> **Next included review available in 32 minutes.**\n",
                },
                {
                    "user": CODERABBIT_LOGIN,
                    "created": "2026-12-19T02:00:00Z",
                    "updated": "2026-12-19T02:00:00Z",
                    "body": "<!-- This is an auto-generated reply by CodeRabbit -->\n\n"
                    "**Next included review available in 10 minutes.**",
                },
            ],
            "checks": [],
            "threads": [],
        },
        datetime(2026, 12, 19, 3, 10, tzinfo=UTC),
    )
    case(
        "an edited summary notice newer than a dedicated refusal wins",
        cr_mixed_notices["refused_at"],
        "2026-12-19T03:00:00Z",
    )
    case(
        "an edited summary notice newer than a dedicated refusal sets reset",
        cr_mixed_notices["reset"],
        "2026-12-19T03:34:00Z",
    )
    case(
        "an edited summary notice newer than a dedicated refusal is rate-limited",
        cr_mixed_notices["state"],
        "rate-limited",
    )
    cr_after = coderabbit_state(
        {
            "head": head,
            "reviews": [],
            "comments": [
                {
                    "user": CODERABBIT_LOGIN,
                    "created": "2026-12-19T01:31:25Z",
                    "updated": "2026-12-19T01:31:25Z",
                    "body": "**Next included review available in 45 minutes.**",
                }
            ],
            "checks": [],
            "threads": [],
        },
        datetime(2026, 12, 19, 3, 0, tzinfo=timezone.utc),
    )
    case("reset passed falls back", cr_after["state"], "not-heard")
    case(
        "skipped is not clean",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [],
                "checks": [
                    {
                        "name": "CodeRabbit",
                        "app": "coderabbitai",
                        "status": "completed",
                        "conclusion": "skipped",
                        "started": "2026-12-19T01:00:00Z",
                        "summary": "",
                    }
                ],
                "threads": [],
            },
            now,
        )["state"],
        "check-skipped",
    )
    greptile_check_only = greptile_state(
        {
            "head": head,
            "reviews": [],
            "checks": [
                {
                    "name": "Greptile Review",
                    "app": "greptile-apps",
                    "status": "completed",
                    "conclusion": "success",
                    "started": "2026-12-19T01:00:00Z",
                    "summary": "Greptile has reviewed the Pull Request.\n\n3 files reviewed, 0 comments added.",
                }
            ],
            "threads": [],
        }
    )
    case("greptile head-bound check is evidence", greptile_check_only["state"], "clean")
    case("greptile check-only verdict is bound to the head", greptile_check_only["bound"], "01234567")
    case(
        "greptile review on head is clean",
        greptile_state(
            {
                "head": head,
                "reviews": [
                    {
                        "user": GREPTILE_LOGIN,
                        "state": "COMMENTED",
                        "commit": head,
                        "submitted": "2026-12-19T01:00:00Z",
                        "body": "",
                    }
                ],
                "checks": [],
                "threads": [],
            }
        )["state"],
        "clean",
    )
    case(
        "dismissed is not a record",
        greptile_state(
            {
                "head": head,
                "reviews": [
                    {
                        "user": GREPTILE_LOGIN,
                        "state": "DISMISSED",
                        "commit": head,
                        "submitted": "2026-12-19T01:00:00Z",
                        "body": "",
                    }
                ],
                "checks": [],
                "threads": [],
            }
        )["state"],
        "not-heard",
    )
    done = [
        {
            "user": CODERABBIT_LOGIN,
            "state": "APPROVED",
            "commit": head,
            "submitted": "2026-12-19T01:00:00Z",
            "body": "",
        },
        {
            "user": CODERABBIT_LOGIN,
            "state": "CHANGES_REQUESTED",
            "commit": head,
            "submitted": "2026-12-19T02:00:00Z",
            "body": "",
        },
    ]
    ok_check = [
        {
            "name": "CodeRabbit",
            "app": "coderabbitai",
            "status": "completed",
            "conclusion": "success",
            "started": "2026-12-19T02:00:00Z",
            "summary": "Result: Success - Review completed",
        }
    ]
    case(
        "greptile blocking verdict is not clean",
        greptile_state(
            {
                "head": head,
                "reviews": [
                    {
                        "user": GREPTILE_LOGIN,
                        "state": "CHANGES_REQUESTED",
                        "commit": head,
                        "submitted": "2026-12-19T01:00:00Z",
                        "body": "",
                    }
                ],
                "checks": [],
                "threads": [],
            }
        )["state"],
        "findings",
    )
    case(
        "equal-time change request stays blocking",
        coderabbit_state(
            {
                "head": head,
                "reviews": [
                    {**done[0], "submitted": "2026-12-19T02:00:00Z"},
                    done[1],
                ],
                "comments": [],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "findings",
    )
    case(
        "latest coderabbit verdict wins",
        coderabbit_state(
            {"head": head, "reviews": done, "comments": [], "checks": ok_check, "threads": []},
            now,
        )["state"],
        "findings",
    )
    cleared = [
        {**done[1], "submitted": "2026-12-19T01:00:00Z"},
        {**done[0], "submitted": "2026-12-19T03:00:00Z"},
    ]
    case(
        "later approval clears coderabbit block",
        coderabbit_state(
            {"head": head, "reviews": cleared, "comments": [], "checks": ok_check, "threads": []},
            now,
        )["state"],
        "clean",
    )
    case(
        "green check without review row",
        coderabbit_state(
            {"head": head, "reviews": [], "comments": [], "checks": ok_check, "threads": []},
            now,
        )["state"],
        "record-mismatch",
    )
    case(
        "comment-only clean review without a review row",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T02:30:00Z",
                        "updated": "2026-12-19T02:30:00Z",
                        "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                        "Security architecture risk: Low · up to 012345 · Partial coverage",
                    }
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "clean",
    )
    case(
        "green check with a stale summary sha stays record-mismatch",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T01:00:00Z",
                        "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                        "up to `fedcba98`",
                    }
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "record-mismatch",
    )
    case(
        "chat reply after summary keeps the head-bound up-to",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T02:10:00Z",
                        "updated": "2026-12-19T02:10:00Z",
                        "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                        "up to `012345`",
                    },
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T02:20:00Z",
                        "updated": "2026-12-19T02:20:00Z",
                        "body": "Here is how the trigger gate works: ...",
                    },
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "clean",
    )
    case(
        "later stale up-to reply does not hide the full source marker",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T03:00:00Z",
                        "body": "<!-- final_review_risk_coverage:"
                        '{"sourceCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"coveredCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"kind":"reviewed"} --> up to `012345`',
                    },
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T04:00:00Z",
                        "updated": "2026-12-19T04:00:00Z",
                        "body": "<!-- This is an auto-generated reply by CodeRabbit -->\n"
                        "Earlier review noted up to `fedcba98`.",
                    },
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "clean",
    )
    case(
        "newer up-to summary wins over an older full-marker summary",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T01:00:00Z",
                        "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->"
                        "<!-- final_review_risk_coverage:"
                        '{"sourceCommitId":"fedcba9876543210fedcba9876543210fedcba98",'
                        '"coveredCommitId":"fedcba9876543210fedcba9876543210fedcba98",'
                        '"kind":"reviewed"} --> up to `fedcba`',
                    },
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T02:30:00Z",
                        "updated": "2026-12-19T02:30:00Z",
                        "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                        "**Merge Risk:** **⚪ Minimal** · up to `012345`",
                    },
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "clean",
    )
    case(
        "completed no-op check is a distinct non-review state",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [],
                "checks": [
                    {
                        "name": "CodeRabbit",
                        "app": "coderabbitai",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T02:00:00Z",
                        "summary": "Automatic reviews are disabled; review skipped",
                    }
                ],
                "threads": [],
            },
            now,
        )["state"],
        "check-noop",
    )
    case(
        "a no-op check with a head-bound review row is still check-noop",
        coderabbit_state(
            {
                "head": head,
                "reviews": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "state": "COMMENTED",
                        "commit": head,
                        "submitted": "2026-12-19T01:50:00Z",
                        "body": "",
                    }
                ],
                "comments": [],
                "checks": [
                    {
                        "name": "CodeRabbit",
                        "app": "coderabbitai",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T02:00:00Z",
                        "summary": "Automatic reviews are disabled; review skipped",
                    }
                ],
                "threads": [],
            },
            now,
        )["state"],
        "check-noop",
    )
    case(
        "a Qodo command does not mask a CodeRabbit no-op reply",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    },
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:10:00Z",
                        "updated": "2026-12-19T02:10:00Z",
                        "body": "/agentic_review",
                    },
                ],
                "checks": [
                    {
                        "id": 1,
                        "name": "CodeRabbit",
                        "app": "coderabbitai",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T02:05:00Z",
                        "completed": "2026-12-19T02:06:00Z",
                        "summary": "Automatic reviews are disabled; review skipped",
                    }
                ],
                "threads": [],
            },
            now,
        )["state"],
        "check-noop",
    )
    case(
        "CodeRabbit chat after the trigger does not mask a no-op reply",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    },
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:10:00Z",
                        "updated": "2026-12-19T02:10:00Z",
                        "body": "@coderabbitai rate limit",
                    },
                ],
                "checks": [
                    {
                        "id": 1,
                        "name": "CodeRabbit",
                        "app": "coderabbitai",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T02:05:00Z",
                        "completed": "2026-12-19T02:06:00Z",
                        "summary": "Automatic reviews are disabled; review skipped",
                    }
                ],
                "threads": [],
            },
            now,
        )["state"],
        "check-noop",
    )
    case(
        "an in-flight no-op check that started before the trigger is not the reply",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    }
                ],
                "checks": [
                    {
                        "id": 1,
                        "name": "CodeRabbit",
                        "app": "coderabbitai",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T01:00:00Z",
                        "completed": "2026-12-19T02:05:00Z",
                        "summary": "Automatic reviews are disabled; review skipped",
                    }
                ],
                "threads": [],
            },
            now,
        )["state"],
        "not-heard",
    )
    case(
        "an empty CodeRabbit check summary is not a review",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T02:30:00Z",
                        "updated": "2026-12-19T02:30:00Z",
                        "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                        "<!-- final_review_risk_coverage:"
                        '{"sourceCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"coveredCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"kind":"reviewed"} -->',
                    }
                ],
                "checks": [
                    {
                        "name": "CodeRabbit",
                        "app": "coderabbitai",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T02:00:00Z",
                        "summary": "",
                    }
                ],
                "threads": [],
            },
            now,
        )["state"],
        "not-heard",
    )
    case(
        "an empty CodeRabbit check summary does not clear a head-bound row",
        coderabbit_state(
            {
                "head": head,
                "reviews": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "state": "COMMENTED",
                        "commit": head,
                        "submitted": "2026-12-19T01:50:00Z",
                        "body": "",
                    }
                ],
                "comments": [],
                "checks": [
                    {
                        "name": "CodeRabbit",
                        "app": "coderabbitai",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T02:00:00Z",
                        "summary": "",
                    }
                ],
                "threads": [],
            },
            now,
        )["state"],
        "record-mismatch",
    )
    case(
        "greptile check with empty summary is not a review",
        greptile_state(
            {
                "head": head,
                "reviews": [],
                "checks": [
                    {
                        "name": "Greptile Review",
                        "app": "greptile-apps",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T01:00:00Z",
                        "summary": "",
                    }
                ],
                "threads": [],
            }
        )["state"],
        "not-heard",
    )
    case(
        "greptile check from another app is ignored",
        greptile_state(
            {
                "head": head,
                "reviews": [],
                "checks": [
                    {
                        "name": "Greptile Review",
                        "app": "github-actions",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T01:00:00Z",
                        "summary": "Greptile has reviewed the Pull Request.\n\n3 files reviewed, 0 comments added.",
                    }
                ],
                "threads": [],
            }
        )["state"],
        "not-heard",
    )
    case(
        "old summary sharing a short sha does not clear a new head",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T01:30:00Z",
                        "updated": "2026-12-19T01:30:00Z",
                        "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                        "up to `012345`",
                    }
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "record-mismatch",
    )
    case(
        "stale abbreviated summary keeps its raw bound in the ledger row",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T01:30:00Z",
                        "updated": "2026-12-19T01:30:00Z",
                        "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                        "up to `012345`",
                    }
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["bound"],
        "012345",
    )
    case(
        "untagged full-marker summary competes with a tagged up-to summary",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T01:00:00Z",
                        "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                        "up to `fedcba98`",
                    },
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T02:30:00Z",
                        "updated": "2026-12-19T02:30:00Z",
                        "body": "<!-- final_review_risk_coverage:"
                        '{"sourceCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"coveredCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"kind":"reviewed"} -->',
                    },
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "clean",
    )
    case(
        "a reply with a full sourceCommitId marker is not evidence",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T02:30:00Z",
                        "updated": "2026-12-19T02:30:00Z",
                        "body": "<!-- This is an auto-generated reply by CodeRabbit -->\n"
                        "<!-- final_review_risk_coverage:"
                        '{"sourceCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"coveredCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"kind":"reviewed"} -->',
                    }
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "record-mismatch",
    )
    case(
        "a CodeRabbit check from another app is ignored",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T02:30:00Z",
                        "updated": "2026-12-19T02:30:00Z",
                        "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                        "<!-- final_review_risk_coverage:"
                        '{"sourceCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"coveredCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"kind":"reviewed"} -->',
                    }
                ],
                "checks": [
                    {
                        "id": 1,
                        "name": "CodeRabbit",
                        "app": "github-actions",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T02:00:00Z",
                        "summary": "",
                    }
                ],
                "threads": [],
            },
            now,
        )["state"],
        "not-heard",
    )
    case(
        "full sourceCommitId marker binds the summary to the head",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T00:30:00Z",
                        "updated": "2026-12-19T00:30:00Z",
                        "body": "<!-- final_review_risk_coverage:"
                        '{"sourceCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"coveredCommitId":"0123456789abcdef0123456789abcdef01234567",'
                        '"kind":"reviewed"} --> up to `012345`',
                    }
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "clean",
    )
    case(
        "full sourceCommitId marker on another head stays record-mismatch",
        coderabbit_state(
            {
                "head": head,
                "reviews": [],
                "comments": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T01:00:00Z",
                        "body": "<!-- final_review_risk_coverage:"
                        '{"sourceCommitId":"fedcba9876543210fedcba9876543210fedcba98",'
                        '"coveredCommitId":"fedcba9876543210fedcba9876543210fedcba98",'
                        '"kind":"reviewed"} --> up to `fedcba`',
                    }
                ],
                "checks": ok_check,
                "threads": [],
            },
            now,
        )["state"],
        "record-mismatch",
    )

    case(
        "later greptile approval clears block",
        greptile_state(
            {
                "head": head,
                "reviews": [
                    {
                        "user": GREPTILE_LOGIN,
                        "state": "CHANGES_REQUESTED",
                        "commit": head,
                        "submitted": "2026-12-19T01:00:00Z",
                        "body": "",
                    },
                    {
                        "user": GREPTILE_LOGIN,
                        "state": "APPROVED",
                        "commit": head,
                        "submitted": "2026-12-19T02:00:00Z",
                        "body": "",
                    },
                ],
                "checks": [],
                "threads": [],
            }
        )["state"],
        "clean",
    )

    def states(q: str, g: str, c: str) -> list[dict]:
        return [
            {"bot": "qodo", "state": q, "open": 0},
            {"bot": "greptile", "state": g, "open": 0},
            {"bot": "coderabbit", "state": c, "open": 0, "reset": None},
        ]

    case(
        "coderabbit waits for qodo",
        next_action(states("not-heard", "clean", "not-heard"), False),
        "WAIT_QODO",
    )
    case(
        "stale qodo waits",
        next_action(states("stale", "clean", "not-heard"), False),
        "WAIT_QODO",
    )
    case(
        "coderabbit waits for greptile",
        next_action(states("clean", "not-heard", "not-heard"), False),
        "WAIT_GREPTILE",
    )
    case(
        "blocking greptile verdict without open thread waits",
        next_action(states("clean", "findings", "not-heard"), False),
        "WAIT_GREPTILE",
    )
    case(
        "open greptile findings triaged first",
        next_action(
            [
                {"bot": "qodo", "state": "clean", "open": 0},
                {"bot": "greptile", "state": "findings", "open": 1},
                {"bot": "coderabbit", "state": "not-heard", "open": 0, "reset": None},
            ],
            False,
        ),
        "TRIAGE_AUTO_FINDINGS",
    )
    case(
        "coderabbit triggers once automatic reviewers are clean",
        next_action(states("clean", "clean", "not-heard"), False),
        "TRIGGER_CODERABBIT_ONCE",
    )
    case(
        "coderabbit trigger on head blocks",
        next_action(states("clean", "clean", "not-heard"), True),
        "WAIT_CODERABBIT",
    )
    case(
        "triggered no-op check escalates instead of waiting",
        next_action(states("clean", "clean", "check-noop"), True),
        "ESCALATE_CODERABBIT",
    )
    case(
        "unqueued no-op check still takes the first trigger",
        next_action(states("clean", "clean", "check-noop"), False),
        "TRIGGER_CODERABBIT_ONCE",
    )
    case(
        "allowed retry wins over a no-op check",
        next_action(states("clean", "clean", "check-noop"), True, True),
        "TRIGGER_CODERABBIT_ONCE",
    )
    ledger = ledger_rows(
        {
            "head": head,
            "states": [
                {"bot": "qodo", "state": "clean", "bound": "01234567", "open": 0},
                {"bot": "greptile", "state": "findings", "bound": "01234567", "open": 1},
                {
                    "bot": "coderabbit",
                    "state": "rate-limited",
                    "bound": None,
                    "open": 0,
                    "reset": "2026-12-19T02:18:25Z",
                },
            ],
        }
    )
    case(
        "ledger qodo row",
        ledger[0],
        "| 01234567 | qodo | 01234567 | - | - | - | - | - | - | clean |",
    )
    case(
        "ledger greptile row",
        ledger[1],
        "| 01234567 | greptile | 01234567 | - | - | - | - | - | - | findings |",
    )
    case(
        "ledger coderabbit row",
        ledger[2],
        "| 01234567 | coderabbit | - | - | - | - | 2026-12-19T02:18:25Z | - | - | rate-limited |",
    )
    live = {
        "name": "Default",
        "enforcement": "active",
        "contexts": {"gate": None, "Analyze (actions)": 15368},
        "scanners": {"CodeQL"},
        "rules": {
            "deletion",
            "pull_request",
            "code_scanning",
            "non_fast_forward",
            "required_status_checks",
            "required_signatures",
        },
        "required_approving_review_count": 0,
        "required_review_thread_resolution": True,
        "refs": {"refs/heads/master"},
        "bypass": {("RepositoryRole", 5, "pull_request")},
    }
    case("ruleset matches", ruleset_problems(live), [])
    drifted = {
        **live,
        "name": "Master",
        "contexts": {"gate": None, "Analyze (actions)": None},
        "scanners": {"Semgrep"},
        "rules": {"pull_request", "required_status_checks"},
        "refs": {"refs/heads/main"},
        "bypass": {("RepositoryRole", 2, "always"), ("User", 123, "pull_request")},
    }
    case(
        "ruleset drift is named",
        ruleset_problems(drifted),
        [
            "ruleset name 'Master', expected 'Default'",
            "required contexts ['Analyze (actions):None', 'gate:None'], expected "
            "['Analyze (actions):15368', 'gate:None']",
            "missing rules ['code_scanning', 'non_fast_forward', 'required_signatures']",
            "ruleset refs ['refs/heads/main'], expected refs/heads/master",
            "code scanning tools ['Semgrep'], expected ['CodeQL'] required",
            "bypass actors ['RepositoryRole:2:always', 'User:123:pull_request'], expected "
            "RepositoryRole:5:pull_request",
            "unexpected bypass actors ['RepositoryRole:2:always', 'User:123:pull_request']",
        ],
    )
    import contextlib
    import io

    original_fetch_rulesets = globals()["fetch_rulesets"]
    try:
        globals()["fetch_rulesets"] = lambda repo: [live]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["--verify-ruleset", "--repo", "o/r"])
        case(
            "verify-ruleset success is stdout only",
            (code, stdout.getvalue().startswith("OK:"), stderr.getvalue()),
            (0, True, ""),
        )
        globals()["fetch_rulesets"] = lambda repo: [drifted]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["--verify-ruleset", "--repo", "o/r"])
        case(
            "verify-ruleset failure is stderr only",
            (code, stdout.getvalue(), stderr.getvalue().startswith("FAIL: ")),
            (1, "", True),
        )
    finally:
        globals()["fetch_rulesets"] = original_fetch_rulesets
    case(
        "dismissed CodeRabbit review is not a record",
        coderabbit_state(
            {
                "head": head,
                "reviews": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "state": "DISMISSED",
                        "commit": head,
                        "submitted": "2026-12-19T01:00:00Z",
                        "body": "",
                    }
                ],
                "comments": [],
                "checks": [],
                "threads": [],
            },
            now,
        )["state"],
        "not-heard",
    )
    for name, detail, ref, default, want in [
        (
            "literal include covers",
            {"conditions": {"ref_name": {"include": ["refs/heads/master"], "exclude": []}}},
            "refs/heads/master",
            "main",
            True,
        ),
        (
            "wildcard include covers",
            {"conditions": {"ref_name": {"include": ["refs/heads/mas*"], "exclude": []}}},
            "refs/heads/master",
            "main",
            True,
        ),
        (
            "~ALL covers",
            {"conditions": {"ref_name": {"include": ["~ALL"], "exclude": []}}},
            "refs/heads/master",
            "main",
            True,
        ),
        (
            "~DEFAULT_BRANCH covers default",
            {"conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}},
            "refs/heads/master",
            "master",
            True,
        ),
        (
            "~DEFAULT_BRANCH skips other",
            {"conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}},
            "refs/heads/master",
            "main",
            False,
        ),
        (
            "single star does not cross a slash",
            {"conditions": {"ref_name": {"include": ["refs/heads/*"], "exclude": []}}},
            "refs/heads/foo/master",
            "main",
            False,
        ),
        (
            "double star crosses zero directories",
            {"conditions": {"ref_name": {"include": ["refs/heads/**/master"], "exclude": []}}},
            "refs/heads/master",
            "main",
            True,
        ),
        (
            "double star crosses several directories",
            {"conditions": {"ref_name": {"include": ["refs/heads/**/master"], "exclude": []}}},
            "refs/heads/foo/bar/master",
            "main",
            True,
        ),
        (
            "bare double star does not cross a slash",
            {"conditions": {"ref_name": {"include": ["refs/**"], "exclude": []}}},
            "refs/heads/master",
            "main",
            False,
        ),
        (
            "bare double star exclusion does not drop master",
            {
                "conditions": {
                    "ref_name": {
                        "include": ["refs/heads/master"],
                        "exclude": ["refs/**"],
                    }
                }
            },
            "refs/heads/master",
            "master",
            True,
        ),
        (
            "embedded double star exclusion does not drop master",
            {
                "conditions": {
                    "ref_name": {
                        "include": ["refs/heads/master"],
                        "exclude": ["refs/heads/ma**/ster"],
                    }
                }
            },
            "refs/heads/master",
            "master",
            True,
        ),
        (
            "embedded double star cannot cross a slash",
            {"conditions": {"ref_name": {"include": ["refs/heads/ma**/ster"], "exclude": []}}},
            "refs/heads/master",
            "main",
            False,
        ),
        (
            "leading double star covers nested master",
            {"conditions": {"ref_name": {"include": ["refs/**/master"], "exclude": []}}},
            "refs/heads/master",
            "main",
            True,
        ),
        (
            "negated class matches master",
            {"conditions": {"ref_name": {"include": ["refs/heads/[!a]aster"], "exclude": []}}},
            "refs/heads/master",
            "main",
            True,
        ),
        (
            "negated class excluding m does not match master",
            {"conditions": {"ref_name": {"include": ["refs/heads/[!m]aster"], "exclude": []}}},
            "refs/heads/master",
            "main",
            False,
        ),
        (
            "negated class exclusion drops master",
            {
                "conditions": {
                    "ref_name": {
                        "include": ["refs/heads/master"],
                        "exclude": ["refs/heads/[!a]aster"],
                    }
                }
            },
            "refs/heads/master",
            "master",
            False,
        ),
        (
            "double star exclusion drops master",
            {
                "conditions": {
                    "ref_name": {
                        "include": ["refs/heads/master"],
                        "exclude": ["refs/heads/**/master"],
                    }
                }
            },
            "refs/heads/master",
            "master",
            False,
        ),
        (
            "~DEFAULT_BRANCH exclude drops master",
            {
                "conditions": {
                    "ref_name": {
                        "include": ["refs/heads/master"],
                        "exclude": ["~DEFAULT_BRANCH"],
                    }
                }
            },
            "refs/heads/master",
            "master",
            False,
        ),
        (
            "excluded master is not covered",
            {
                "conditions": {
                    "ref_name": {
                        "include": ["refs/heads/master"],
                        "exclude": ["refs/heads/master"],
                    }
                }
            },
            "refs/heads/master",
            "master",
            False,
        ),
        (
            "other branch is not covered",
            {"conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}}},
            "refs/heads/master",
            "main",
            False,
        ),
    ]:
        case(name, ruleset_covers(detail, ref, default), want)
    case(
        "covering rulesets prefer Default and keep order stable",
        [
            d["name"]
            for d in _covering_rulesets(
                [
                    {
                        "name": "Other",
                        "conditions": {"ref_name": {"include": ["refs/heads/master"]}},
                    },
                    {
                        "name": "Default",
                        "conditions": {"ref_name": {"include": ["~ALL"], "exclude": []}},
                    },
                ],
                "master",
            )
        ],
        ["Default", "Other"],
    )
    case(
        "~DEFAULT_BRANCH detection reads include and exclude",
        (
            _uses_default_branch(
                [
                    {
                        "conditions": {
                            "ref_name": {
                                "include": ["refs/heads/master"],
                                "exclude": ["~DEFAULT_BRANCH"],
                            }
                        }
                    }
                ]
            ),
            _uses_default_branch(
                [
                    {
                        "conditions": {
                            "ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}
                        }
                    }
                ]
            ),
            _uses_default_branch(
                [
                    {
                        "conditions": {
                            "ref_name": {"include": ["refs/heads/master"], "exclude": []}
                        }
                    }
                ]
            ),
        ),
        (True, True, False),
    )
    case(
        "qodo bound is normalized to the head prefix",
        qodo_state(
            {
                "head": head,
                "comments": [
                    {
                        "user": QODO_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T01:00:00Z",
                        "body": "Review updated until commit 0123456",
                    }
                ],
                "threads": [],
            }
        )["bound"],
        "01234567",
    )
    case(
        "qodo current-head summary wins over a newer-created stale one",
        qodo_state(
            {
                "head": head,
                "comments": [
                    {
                        "user": QODO_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T03:00:00Z",
                        "body": "Review updated until commit 0123456",
                    },
                    {
                        "user": QODO_LOGIN,
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "Review updated until commit ffffffff",
                    },
                ],
                "threads": [],
            }
        ),
        {"bot": "qodo", "state": "clean", "bound": "01234567", "open": 0, "dismissed": []},
    )
    case(
        "qodo quoted marker does not hide the review summary",
        qodo_state(
            {
                "head": head,
                "comments": [
                    {
                        "user": QODO_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T01:00:00Z",
                        "body": "Review updated until commit 0123456",
                    },
                    {
                        "user": QODO_LOGIN,
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "> Review updated until commit ffffffff\n\nreply text",
                    },
                ],
                "threads": [],
            }
        ),
        {"bot": "qodo", "state": "clean", "bound": "01234567", "open": 0, "dismissed": []},
    )
    case(
        "qodo quote reply does not hide the review summary",
        qodo_state(
            {
                "head": head,
                "comments": [
                    {
                        "user": QODO_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T01:00:00Z",
                        "body": "Review updated until commit 0123456",
                    },
                    {
                        "user": QODO_LOGIN,
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "> Disposition for the open finding: ...",
                    },
                ],
                "threads": [],
            }
        ),
        {"bot": "qodo", "state": "clean", "bound": "01234567", "open": 0, "dismissed": []},
    )

    qodo_mixed_summary = (
        "Review updated until commit <a href=\"https://github.com/o/r/commit/0123456\">0123456</a>\n\n"
        "🔴 **High**\n\n"
        "<details>\n"
        "<summary>  1.  <s>Open finding</s> <code>🐞 Bug</code></summary>\n"
        "<p>detail</p>\n"
        "</details>\n\n"
        "🟠 **Medium**\n\n"
        "<details>\n"
        "<summary>  2.  <s>Dismissed finding</s> <code>✗ Dismissed</code> <code>Requirement gap</code></summary>\n\n"
        "<br/>\n\n"
        "**Dismissed as** <code>False positive</code>\n\n"
        "<details><summary>Dismissal explanation</summary>\n<pre>\nNot a real issue.\n</pre>\n</details>\n\n"
        "<!-- qodo-finding-reference\n<code>↗ .coderabbit.yaml[R57]</code> <code>●● Moderate</code>\n-->\n"
        "> <details>\n"
        "><summary>Description</summary>\n"
        "><pre>\n>Quoted text mentions <summary>  9.  <s>Quoted finding</s> <code>✗ Dismissed</code></summary>\n"
        "></pre>\n"
        "></details>\n"
        "</details>\n"
    )
    qodo_mixed = qodo_state(
        {
            "head": head,
            "comments": [
                {
                    "user": QODO_LOGIN,
                    "created": "2026-12-19T01:00:00Z",
                    "updated": "2026-12-19T01:00:00Z",
                    "body": qodo_mixed_summary,
                }
            ],
            "threads": [],
        }
    )
    case("qodo mixed summary counts only the open finding", qodo_mixed["open"], 1)
    case("qodo mixed summary is findings", qodo_mixed["state"], "findings")
    case(
        "qodo mixed summary keeps the dismissal reason",
        qodo_mixed["dismissed"],
        [{"title": "Dismissed finding", "reason": "False positive"}],
    )
    qodo_dismissed_summary = (
        "Review updated until commit 0123456\n\n"
        "<details>\n"
        "<summary>  1.  <s>Only finding</s> <code>✗ Dismissed</code> <code>Requirement gap</code></summary>\n\n"
        "**Dismissed as** <code>False positive</code>\n"
        "</details>\n"
    )
    qodo_dismissed = qodo_state(
        {
            "head": head,
            "comments": [
                {
                    "user": QODO_LOGIN,
                    "created": "2026-12-19T01:00:00Z",
                    "updated": "2026-12-19T01:00:00Z",
                    "body": qodo_dismissed_summary,
                },
                {
                    "user": QODO_LOGIN,
                    "created": "2026-12-19T02:00:00Z",
                    "updated": "2026-12-19T02:00:00Z",
                    "body": "> Review updated until commit ffffffff\n\nAll findings are dismissed.",
                },
            ],
            "threads": [],
        }
    )
    case("qodo all-dismissed summary is clean", qodo_dismissed["state"], "clean")
    case("qodo all-dismissed summary counts zero open", qodo_dismissed["open"], 0)
    case(
        "qodo all-dismissed summary keeps the reason despite a plain reply",
        qodo_dismissed["dismissed"],
        [{"title": "Only finding", "reason": "False positive"}],
    )
    case(
        "qodo dismissed summary on another head is stale",
        qodo_state(
            {
                "head": head,
                "comments": [
                    {
                        "user": QODO_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T01:00:00Z",
                        "body": qodo_dismissed_summary.replace("0123456", "fffffff"),
                    }
                ],
                "threads": [],
            }
        )["state"],
        "stale",
    )
    qodo_marker_title = qodo_state(
        {
            "head": head,
            "comments": [
                {
                    "user": QODO_LOGIN,
                    "created": "2026-12-19T01:00:00Z",
                    "updated": "2026-12-19T01:00:00Z",
                    "body": "Review updated until commit 0123456\n\n"
                    "<details>\n"
                    "<summary>  1.  Explain ✗ Dismissed and ✓ Resolved handling "
                    "<code>🐞 Bug</code></summary>\n"
                    "<p>detail</p>\n"
                    "</details>\n",
                }
            ],
            "threads": [],
        }
    )
    case("qodo marker text in an open title stays open", qodo_marker_title["open"], 1)
    case("qodo marker text in an open title is findings", qodo_marker_title["state"], "findings")
    qodo_code_title = qodo_state(
        {
            "head": head,
            "comments": [
                {
                    "user": QODO_LOGIN,
                    "created": "2026-12-19T01:00:00Z",
                    "updated": "2026-12-19T01:00:00Z",
                    "body": "Review updated until commit 0123456\n\n"
                    "<details>\n"
                    "<summary>  1.  <s>Handle <code>foo</code> before default</s> "
                    "<code>✗ Dismissed</code> <code>Requirement gap</code></summary>\n\n"
                    "**Dismissed as** <code>False positive</code>\n"
                    "</details>\n",
                }
            ],
            "threads": [],
        }
    )
    case(
        "qodo dismissed title keeps inline code text",
        qodo_code_title["dismissed"],
        [{"title": "Handle foo before default", "reason": "False positive"}],
    )
    case("qodo dismissed title with inline code is clean", qodo_code_title["state"], "clean")
    qodo_metadata_title = qodo_state(
        {
            "head": head,
            "comments": [
                {
                    "user": QODO_LOGIN,
                    "created": "2026-12-19T01:00:00Z",
                    "updated": "2026-12-19T01:00:00Z",
                    "body": "Review updated until commit 0123456\n\n"
                    "<details>\n"
                    "<summary>  1.  <s>Preserve Dismissed as metadata</s> "
                    "<code>✗ Dismissed</code> <code>Requirement gap</code></summary>\n\n"
                    "**Dismissed as** <code>False positive</code>\n"
                    "</details>\n",
                }
            ],
            "threads": [],
        }
    )
    case(
        "qodo dismissal reason is read from the metadata line, not the title",
        qodo_metadata_title["dismissed"],
        [{"title": "Preserve Dismissed as metadata", "reason": "False positive"}],
    )
    case(
        "qodo quoted summary lines are ignored",
        qodo_state(
            {
                "head": head,
                "comments": [
                    {
                        "user": QODO_LOGIN,
                        "created": "2026-12-19T01:00:00Z",
                        "updated": "2026-12-19T01:00:00Z",
                        "body": qodo_mixed_summary
                        + "> <summary>  3.  <s>Quoted finding</s> <code>✗ Dismissed</code></summary>\n",
                    }
                ],
                "threads": [],
            }
        )["open"],
        1,
    )
    case(
        "rate-limited retry allowed after reset",
        next_action(
            [
                {"bot": "qodo", "state": "clean", "open": 0},
                {"bot": "greptile", "state": "clean", "open": 0},
                {
                    "bot": "coderabbit",
                    "state": "check-skipped",
                    "open": 0,
                    "reset": "2026-12-19T02:32:10Z",
                },
            ],
            True,
            True,
        ),
        "TRIGGER_CODERABBIT_ONCE",
    )
    case(
        "no second retry after a second refusal",
        next_action(
            [
                {"bot": "qodo", "state": "clean", "open": 0},
                {"bot": "greptile", "state": "clean", "open": 0},
                {
                    "bot": "coderabbit",
                    "state": "check-skipped",
                    "open": 0,
                    "reset": "2026-12-19T02:32:10Z",
                },
            ],
            True,
            False,
        ),
        "WAIT_CODERABBIT",
    )

    def gate_data(
        analyze,
        comments=None,
        code_check="skipped",
        head_commit="2026-12-18T23:00:00Z",
        code_summary="Result: Success - Review completed",
        code_started="2026-12-19T01:00:00Z",
        code_completed="2026-12-19T01:05:00Z",
        timeline=None,
    ):
        qodo_clean = [
            {
                "user": QODO_LOGIN,
                "created": "2026-12-19T01:30:00Z",
                "updated": "2026-12-19T01:30:00Z",
                "body": f"Review updated until commit {head}",
            }
        ]
        return {
            "head": head,
            "reviews": [],
            "comments": qodo_clean + (comments or []),
            "checks": [
                {
                    "name": "Greptile Review",
                    "app": "greptile-apps",
                    "status": "completed",
                    "conclusion": "success",
                    "started": "2026-12-19T01:00:00Z",
                    "summary": "Greptile has reviewed the Pull Request.\n\n3 files reviewed, 0 comments added.",
                },
                {
                    "name": "CodeRabbit",
                    "app": "coderabbitai",
                    "status": "completed",
                    "conclusion": code_check,
                    "started": code_started,
                    "completed": code_completed,
                    "summary": code_summary,
                },
                {
                    "name": "Analyze (actions)",
                    "status": "completed" if analyze else "in_progress",
                    "conclusion": analyze,
                    "started": "2026-12-19T01:00:00Z",
                    "summary": "",
                },
            ],
            "statuses": [
                {"context": "gate", "state": "success", "created": "2026-12-19T01:00:00Z"}
            ],
            "merge_state": "CLEAN",
            "threads": [],
            "timeline": timeline or [],
            "head_commit": head_commit,
        }

    eval_now = datetime(2026, 12, 19, 2, 40, tzinfo=timezone.utc)
    base_gate = gate_data("success")
    empty_check_ledger = ledger_rows(
        evaluate(
            {
                **base_gate,
                "checks": [
                    c for c in base_gate["checks"] if c["name"] == "Analyze (actions)"
                ]
                + [
                    {
                        "name": "Greptile Review",
                        "app": "greptile-apps",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T01:00:00Z",
                        "summary": "",
                    },
                    {
                        "name": "CodeRabbit",
                        "app": "coderabbitai",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T01:00:00Z",
                        "summary": "",
                    },
                ],
            },
            eval_now,
        )
    )
    case(
        "ledger greptile row with empty check summary is not clean",
        empty_check_ledger[1],
        "| 01234567 | greptile | - | - | - | - | - | - | - | waiting |",
    )
    case(
        "ledger coderabbit row with empty check summary is not clean",
        empty_check_ledger[2],
        "| 01234567 | coderabbit | - | - | - | - | - | - | - | waiting |",
    )
    case(
        "ci ok with Analyze (actions) success",
        evaluate(gate_data("success"), eval_now)["ci_ok"],
        True,
    )
    case(
        "ci not ok with Analyze (actions) failed",
        evaluate(gate_data("failure"), eval_now)["ci_ok"],
        False,
    )
    case(
        "ci not ok with Analyze (actions) pending",
        evaluate(gate_data(None), eval_now)["ci_ok"],
        False,
    )

    refused = [
        {
            "user": "iap",
            "created": "2026-12-19T02:00:00Z",
            "updated": "2026-12-19T02:00:00Z",
            "body": "@coderabbitai review",
        },
        {
            "user": CODERABBIT_LOGIN,
            "created": "2026-12-19T02:00:10Z",
            "updated": "2026-12-19T02:00:10Z",
            "body": "**Next included review available in 30 minutes.**",
        },
    ]
    case(
        "refused request retried after reset",
        evaluate(gate_data("success", comments=refused), eval_now)["action"],
        "TRIGGER_CODERABBIT_ONCE",
    )
    case(
        "refused request waits before reset",
        evaluate(
            gate_data("success", comments=refused),
            datetime(2026, 12, 19, 2, 10, tzinfo=timezone.utc),
        )["action"],
        "WAIT_UNTIL 2026-12-19T02:32:10Z",
    )
    inplace_refused = [
        {
            "user": "iap",
            "created": "2026-12-19T01:59:50Z",
            "updated": "2026-12-19T01:59:50Z",
            "body": "@coderabbitai review",
        },
        {
            "user": CODERABBIT_LOGIN,
            "created": "2026-12-19T01:00:00Z",
            "updated": "2026-12-19T02:00:00Z",
            "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
            "> ## Review limit reached\n"
            "> **Next included review available in 32 minutes.**\n",
        },
    ]
    case(
        "in-place summary refusal is attributed to the trigger it answered",
        evaluate(gate_data("success", comments=inplace_refused), eval_now)["action"],
        "TRIGGER_CODERABBIT_ONCE",
    )
    case(
        "in-place summary refusal waits before its updated reset",
        evaluate(
            gate_data("success", comments=inplace_refused),
            datetime(2026, 12, 19, 2, 10, tzinfo=UTC),
        )["action"],
        "WAIT_UNTIL 2026-12-19T02:34:00Z",
    )
    # The older reply expires at 04:02. The newer notice expires at 03:34.
    # Pick by notice time even when the newer wait ends sooner.
    mixed_refused = [
        {
            "user": "iap",
            "created": "2026-12-19T02:55:00Z",
            "updated": "2026-12-19T02:55:00Z",
            "body": "@coderabbitai review",
        },
        {
            "user": CODERABBIT_LOGIN,
            "created": "2026-12-19T01:00:00Z",
            "updated": "2026-12-19T03:00:00Z",
            "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
            "> **Next included review available in 32 minutes.**\n",
        },
        {
            "user": CODERABBIT_LOGIN,
            "created": "2026-12-19T02:00:00Z",
            "updated": "2026-12-19T02:00:00Z",
            "body": "<!-- This is an auto-generated reply by CodeRabbit -->\n\n"
            "**Next included review available in 2 hours.**",
        },
    ]
    case(
        "the newest effective refusal authorizes the retry before the older window ends",
        evaluate(
            gate_data("success", comments=mixed_refused),
            datetime(2026, 12, 19, 3, 40, tzinfo=UTC),
        )["action"],
        "TRIGGER_CODERABBIT_ONCE",
    )
    case(
        "triggered no-op success check escalates",
        evaluate(
            gate_data(
                "success",
                comments=[
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    }
                ],
                code_check="success",
                code_summary="Automatic reviews are disabled; review skipped",
                code_started="2026-12-19T02:05:00Z",
            ),
            eval_now,
        )["action"],
        "ESCALATE_CODERABBIT",
    )
    case(
        "a no-op check predating the trigger keeps waiting",
        evaluate(
            gate_data(
                "success",
                comments=[
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    }
                ],
                code_check="success",
                code_summary="Automatic reviews are disabled; review skipped",
            ),
            eval_now,
        )["action"],
        "WAIT_CODERABBIT",
    )
    case(
        "in-flight no-op check started before the trigger keeps waiting",
        evaluate(
            gate_data(
                "success",
                comments=[
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    }
                ],
                code_check="success",
                code_summary="Automatic reviews are disabled; review skipped",
                code_started="2026-12-19T01:00:00Z",
                code_completed="2026-12-19T02:05:00Z",
            ),
            eval_now,
        )["action"],
        "WAIT_CODERABBIT",
    )
    case(
        "a later Qodo command does not mask a triggered no-op",
        evaluate(
            gate_data(
                "success",
                comments=[
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    },
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:10:00Z",
                        "updated": "2026-12-19T02:10:00Z",
                        "body": "/agentic_review",
                    },
                ],
                code_check="success",
                code_summary="Automatic reviews are disabled; review skipped",
                code_started="2026-12-19T02:05:00Z",
                code_completed="2026-12-19T02:06:00Z",
            ),
            eval_now,
        )["action"],
        "ESCALATE_CODERABBIT",
    )
    case(
        "later CodeRabbit chat does not mask a triggered no-op",
        evaluate(
            gate_data(
                "success",
                comments=[
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    },
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:10:00Z",
                        "updated": "2026-12-19T02:10:00Z",
                        "body": "@coderabbitai rate limit",
                    },
                ],
                code_check="success",
                code_summary="Automatic reviews are disabled; review skipped",
                code_started="2026-12-19T02:05:00Z",
                code_completed="2026-12-19T02:06:00Z",
            ),
            eval_now,
        )["action"],
        "ESCALATE_CODERABBIT",
    )
    case(
        "refused request with a head-bound row still retries after reset",
        evaluate(
            {
                **gate_data(
                    "success",
                    comments=refused,
                    code_check="success",
                    code_summary="Automatic reviews are disabled; review skipped",
                    code_started="2026-12-19T01:00:00Z",
                    code_completed="2026-12-19T01:05:00Z",
                ),
                "reviews": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "state": "COMMENTED",
                        "commit": head,
                        "submitted": "2026-12-19T01:50:00Z",
                        "body": "",
                    }
                ],
            },
            eval_now,
        )["action"],
        "TRIGGER_CODERABBIT_ONCE",
    )
    case(
        "refused request does not retry after a served review",
        evaluate(
            gate_data(
                "success",
                comments=refused,
                code_check="success",
                code_summary="Result: Success - Review completed",
                code_started="2026-12-19T01:00:00Z",
                code_completed="2026-12-19T01:05:00Z",
            ),
            eval_now,
        )["action"],
        "WAIT_CODERABBIT",
    )
    case(
        "trigger posted before the head arrived is not on this head",
        evaluate(
            gate_data(
                "success",
                head_commit="2026-12-19T01:50:00Z",
                comments=[
                    {
                        "id": 9001,
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    }
                ],
                code_check="success",
                code_summary="Automatic reviews are disabled; review skipped",
                code_started="2026-12-19T02:05:00Z",
                code_completed="2026-12-19T02:06:00Z",
                timeline=[
                    {"kind": "comment", "id": 9001},
                    {"kind": "commit", "oid": head},
                ],
            ),
            eval_now,
        )["action"],
        "TRIGGER_CODERABBIT_ONCE",
    )
    case(
        "trigger posted after the head arrived is on this head",
        evaluate(
            gate_data(
                "success",
                head_commit="2026-12-19T01:50:00Z",
                comments=[
                    {
                        "id": 9001,
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    }
                ],
                code_check="success",
                code_summary="Automatic reviews are disabled; review skipped",
                code_started="2026-12-19T02:05:00Z",
                code_completed="2026-12-19T02:06:00Z",
                timeline=[
                    {"kind": "commit", "oid": head},
                    {"kind": "comment", "id": 9001},
                ],
            ),
            eval_now,
        )["action"],
        "ESCALATE_CODERABBIT",
    )
    case(
        "trigger missing from the timeline falls back to the boundary",
        evaluate(
            gate_data(
                "success",
                comments=[
                    {
                        "id": 9002,
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    }
                ],
                code_check="success",
                code_summary="Automatic reviews are disabled; review skipped",
                code_started="2026-12-19T02:05:00Z",
                code_completed="2026-12-19T02:06:00Z",
                timeline=[
                    {"kind": "commit", "oid": head},
                    {"kind": "comment", "id": 9999},
                ],
            ),
            eval_now,
        )["action"],
        "ESCALATE_CODERABBIT",
    )
    case(
        "earlier-head trigger does not suppress a no-op check without a start time",
        coderabbit_state(
            {
                "head": head,
                "reviews": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "state": "COMMENTED",
                        "commit": head,
                        "submitted": "2026-12-19T01:50:00Z",
                        "body": "",
                    }
                ],
                "comments": [
                    {
                        "id": 9009,
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    }
                ],
                "checks": [
                    {
                        "id": 1,
                        "name": "CodeRabbit",
                        "app": "coderabbitai",
                        "status": "completed",
                        "conclusion": "success",
                        "started": None,
                        "completed": "2026-12-19T02:06:00Z",
                        "summary": "Automatic reviews are disabled; review skipped",
                    }
                ],
                "threads": [],
                "head_commit": "2026-12-19T01:50:00Z",
                "timeline": [
                    {"kind": "comment", "id": 9009},
                    {"kind": "commit", "oid": head},
                ],
            },
            now,
        )["state"],
        "check-noop",
    )
    case(
        "earlier-head trigger does not hide the first request on a no-op head",
        evaluate(
            {
                **gate_data(
                    "success",
                    head_commit="2026-12-19T01:50:00Z",
                    comments=[
                        {
                            "id": 9009,
                            "user": "iap",
                            "created": "2026-12-19T02:00:00Z",
                            "updated": "2026-12-19T02:00:00Z",
                            "body": "@coderabbitai review",
                        }
                    ],
                    code_check="success",
                    code_summary="Automatic reviews are disabled; review skipped",
                    code_started=None,
                    code_completed="2026-12-19T02:06:00Z",
                    timeline=[
                        {"kind": "comment", "id": 9009},
                        {"kind": "commit", "oid": head},
                    ],
                ),
                "reviews": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "state": "COMMENTED",
                        "commit": head,
                        "submitted": "2026-12-19T01:55:00Z",
                        "body": "",
                    }
                ],
            },
            eval_now,
        )["action"],
        "TRIGGER_CODERABBIT_ONCE",
    )
    case(
        "qodo dismissed finding does not hide an unresolved GitHub thread",
        evaluate(
            {
                **gate_data(
                    "success",
                    comments=[
                        {
                            "user": QODO_LOGIN,
                            "created": "2026-12-19T01:40:00Z",
                            "updated": "2026-12-19T01:40:00Z",
                            "body": qodo_dismissed_summary,
                        },
                        {
                            "user": CODERABBIT_LOGIN,
                            "created": "2026-12-19T01:45:00Z",
                            "updated": "2026-12-19T01:45:00Z",
                            "body": "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
                            "<!-- final_review_risk_coverage:"
                            '{"sourceCommitId":"0123456789abcdef0123456789abcdef01234567",'
                            '"coveredCommitId":"0123456789abcdef0123456789abcdef01234567",'
                            '"kind":"reviewed"} -->',
                        },
                    ],
                    code_check="success",
                ),
                "threads": [
                    {
                        "author": QODO_LOGIN,
                        "resolved": False,
                        "outdated": False,
                        "path": "tools/review_state.py",
                        "line": 1,
                    }
                ],
            },
            eval_now,
        )["action"],
        "BLOCKED threads:1",
    )
    case(
        "triggered no-op check with a head-bound COMMENTED row escalates",
        evaluate(
            {
                **gate_data(
                    "success",
                    comments=[
                        {
                            "user": "iap",
                            "created": "2026-12-19T02:00:00Z",
                            "updated": "2026-12-19T02:00:00Z",
                            "body": "@coderabbitai review",
                        }
                    ],
                    code_check="success",
                    code_summary="Automatic reviews are disabled; review skipped",
                    code_started="2026-12-19T02:05:00Z",
                ),
                "reviews": [
                    {
                        "user": CODERABBIT_LOGIN,
                        "state": "COMMENTED",
                        "commit": head,
                        "submitted": "2026-12-19T01:50:00Z",
                        "body": "",
                    }
                ],
            },
            eval_now,
        )["action"],
        "ESCALATE_CODERABBIT",
    )
    case(
        "refused request retried after reset despite a no-op check",
        evaluate(
            gate_data(
                "success",
                comments=refused,
                code_check="success",
                code_summary="Automatic reviews are disabled; review skipped",
            ),
            eval_now,
        )["action"],
        "TRIGGER_CODERABBIT_ONCE",
    )
    case(
        "chat reply after refusal keeps the retry",
        evaluate(
            gate_data(
                "success",
                comments=[
                    *refused,
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T02:05:00Z",
                        "updated": "2026-12-19T02:05:00Z",
                        "body": "Here is how the trigger gate works: ...",
                    },
                ],
            ),
            eval_now,
        )["action"],
        "TRIGGER_CODERABBIT_ONCE",
    )
    same_second = {
        **refused[1],
        "created": "2026-12-19T02:00:00Z",
        "body": "**Next included review available in 1 hour.**",
    }
    for first, second in ((same_second, inplace_refused[1]), (inplace_refused[1], same_second)):
        case(
            f"same-second notices compare hours and minutes (first created {first['created']})",
            evaluate(
                gate_data("success", comments=[inplace_refused[0], first, second]),
                datetime(2026, 12, 19, 2, 10, tzinfo=UTC),
            )["action"],
            "WAIT_UNTIL 2026-12-19T03:02:00Z",
        )
    chat_quote = {
        "user": CODERABBIT_LOGIN,
        "created": "2026-12-19T02:01:00Z",
        "updated": "2026-12-19T02:01:00Z",
        "body": "<!-- This is an auto-generated reply by CodeRabbit -->\n"
        "> **Next included review available in 2 minutes.**\n"
        "That was the earlier notice.",
    }
    case(
        "a quoted refusal in chat cannot authorize a duplicate trigger",
        evaluate(gate_data("success", comments=[refused[0], chat_quote]), eval_now)["action"],
        "WAIT_CODERABBIT",
    )
    case(
        "a quoted refusal in chat cannot shorten a live window",
        evaluate(
            gate_data("success", comments=[*refused, chat_quote]),
            datetime(2026, 12, 19, 2, 10, tzinfo=UTC),
        )["action"],
        "WAIT_UNTIL 2026-12-19T02:32:10Z",
    )
    quoted_tag = {
        **chat_quote,
        "updated": "2026-12-19T02:07:00Z",
        "body": "<!-- This is an auto-generated reply by CodeRabbit -->\n"
        "> <!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
        "> **Next included review available in 2 minutes.**\n"
        "**Next included review available in 30 minutes.**",
    }
    case(
        "a dedicated reply uses its own wait and creation time despite a quoted summary",
        evaluate(
            gate_data("success", comments=[refused[0], quoted_tag]),
            datetime(2026, 12, 19, 2, 10, tzinfo=UTC),
        )["action"],
        "WAIT_UNTIL 2026-12-19T02:33:00Z",
    )
    case(
        "edited older refusal does not authorize the current trigger",
        evaluate(
            gate_data(
                "success",
                head_commit="2026-12-19T01:00:00Z",
                comments=[
                    {
                        "user": "iap",
                        "created": "2026-12-19T00:00:00Z",
                        "updated": "2026-12-19T00:00:00Z",
                        "body": "@coderabbitai review",
                    },
                    {
                        "user": CODERABBIT_LOGIN,
                        "created": "2026-12-19T00:00:10Z",
                        "updated": "2026-12-19T02:00:20Z",
                        "body": "**Next included review available in 30 minutes.**",
                    },
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:00:00Z",
                        "updated": "2026-12-19T02:00:00Z",
                        "body": "@coderabbitai review",
                    },
                ],
            ),
            eval_now,
        )["action"],
        "WAIT_CODERABBIT",
    )
    latest_queued = _latest_check(
        [
            {
                "id": 1,
                "name": "Analyze (actions)",
                "status": "completed",
                "conclusion": "success",
                "started": "2026-12-19T01:00:00Z",
            },
            {
                "id": 2,
                "name": "Analyze (actions)",
                "status": "queued",
                "conclusion": None,
                "started": None,
            },
        ],
        "Analyze (actions)",
    )
    case("latest check prefers the newer queued run", (latest_queued or {}).get("id"), 2)
    case(
        "queued rerun supersedes an older success",
        evaluate(
            {
                **gate_data("success"),
                "checks": [
                    {
                        "id": 1,
                        "name": "Analyze (actions)",
                        "status": "completed",
                        "conclusion": "success",
                        "started": "2026-12-19T01:00:00Z",
                        "summary": "",
                    },
                    {
                        "id": 2,
                        "name": "Analyze (actions)",
                        "status": "queued",
                        "conclusion": None,
                        "started": None,
                        "summary": "",
                    },
                ],
            },
            eval_now,
        )["ci_ok"],
        False,
    )
    case(
        "second trigger on the head blocks another",
        evaluate(
            gate_data(
                "success",
                comments=[
                    *refused,
                    {
                        "user": "iap",
                        "created": "2026-12-19T02:35:00Z",
                        "updated": "2026-12-19T02:35:00Z",
                        "body": "@coderabbitai review",
                    },
                ],
            ),
            eval_now,
        )["action"],
        "WAIT_CODERABBIT",
    )
    for f in failures:
        print("FAIL:", f)
    if not failures:
        print(f"OK: review_state selftest ({count - len(failures)}/{count} cases)")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", nargs="?", type=int)
    parser.add_argument("--repo")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--now", help="ISO-8601 clock for rate-limit decisions (testing)")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument(
        "--ledger-row", action="store_true", help="print the review-ledger rows for the head"
    )
    parser.add_argument(
        "--verify-ruleset",
        action="store_true",
        help="compare the live branch ruleset with the built-in baseline "
        "(mirrored in docs/agent/review-ops.md#branch-protection)",
    )
    args = parser.parse_args(argv)
    if args.selftest:
        return _selftest()
    if args.pr is None and not args.verify_ruleset:
        parser.error("PR number is required unless --selftest or --verify-ruleset")
    now = (
        datetime.fromisoformat(args.now.replace("Z", "+00:00"))
        if args.now
        else datetime.now(timezone.utc)
    )
    try:
        repo = _repo(args.repo)
        if args.verify_ruleset:
            rulesets = fetch_rulesets(repo)
            problems = [
                (f"{live.get('name')}: " if len(rulesets) > 1 else "") + problem
                for live in rulesets
                for problem in ruleset_problems(live)
            ]
            for problem in problems:
                print(f"FAIL: {problem}", file=sys.stderr)
            if not problems:
                print(
                    "OK: branch ruleset matches the built-in baseline "
                    "(tools/review_state.py; mirrored in docs/agent/review-ops.md#branch-protection)"
                )
            return 1 if problems else 0
        data = fetch(args.pr, repo)
        result = evaluate(data, now)
    except (GateError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.ledger_row:
        for row in ledger_rows(result):
            print(row)
    elif args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"PR head: {_short(result['head'])}")
        for s in result["states"]:
            extra = f" reset={s['reset']}" if s.get("reset") else ""
            print(
                f"  {s['bot']:<10} {s['state']:<15} bound={s['bound'] or '-':<8}"
                f" open={s['open']}{extra}"
            )
        print(f"  ci: {'green' if result['ci_ok'] else 'not green'}")
        print(f"  open threads: {len(result['open_threads'])}")
        print(f"  next action: {result['action']}")
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
