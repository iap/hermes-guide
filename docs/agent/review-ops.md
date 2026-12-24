# Review ops

Review and merge lifecycle for pull requests. Maintenance and runtime rules are
in [deep-ops.md](deep-ops.md).

## Merge stop rule

Before merging, all three facts must be true on the current head:

- Qodo has a review verdict on the current head with no open findings.
- Greptile has a review verdict on the current head with no open findings.
- CodeRabbit has a **review record** on the current head with a clean verdict
  (a review row, or a comment-only clean review: a `CodeRabbit` check-run on
  the head with conclusion `success` and a non-no-op summary, plus a
  CodeRabbit issue summary comment naming that head. The summary's full
  `sourceCommitId` marker binds the head exactly and is primary; the
  abbreviated `up to <sha>` is a fallback only when that marker is absent, and
  then the comment must be created at or after the head's CodeRabbit check
  start).

An unresolved thread from any reviewer bot blocks the merge through
`required_review_thread_resolution`, whatever that bot's verdict says.

`mergeStateStatus: CLEAN` does not satisfy any fact. A CodeRabbit check with
`conclusion: skipped` is **not a review**; treat it as "no review on this head"
and run the trigger gate. A check with conclusion `success` whose summary is a
no-op (`review skipped`, `rate limit`, `no reviewable files`) is not a review
either. A review row in state `DISMISSED` is not a record
either: a later push superseded it, so it is never a clean verdict. A missing
fact is never a clean fact: it blocks the merge unless a maintainer
authorization that names the missing fact is recorded in the PR summary. An
authorization records a gap; it does not convert it into a review.

## Review sequence

A bot finding is a claim, not an instruction. Verify it against the live code and
tests before changing anything; a finding that contradicts the code is declined
with file:line evidence, not implemented.

| Step | State | Action |
|---|---|---|
| 1. Automatic reviewers | A finding bot (Qodo or Greptile) has open findings | Reproduce and cross-check each finding. Fix confirmed defects; reply with evidence and wait for each bot to accept or decline. Never click Resolve yourself. Re-run until both are clean. |
| 2. Requested reviewer | Both automatic reviewers are clean on the current head | A CODEOWNER requests `@coderabbitai review` (incremental; optional on work-in-progress heads, required on the head being merged). Wait for the review record; a trigger comment is not a review. |
| 3. Second findings | CodeRabbit reports findings | Verify each against the code. Fix real findings; decline false positives/negatives with evidence. After new commits, request `@coderabbitai review` again (incremental), never `full review`. |
| 4. Re-check on a new head | Any fix created a new head | The automatic reviewers' resolved findings stand — Qodo and Greptile auto-review each head, and once each has reviewed the PR with no open findings, do not manually re-trigger either. Request CodeRabbit's incremental review of the new head and proceed until its check completes clean on that head. Repeat for each new head with CodeRabbit alone. |
| 5. Merge gate | CodeRabbit clean on the current head; Qodo and Greptile each have a no-open-findings verdict on the current head | All required checks pass, 0 unresolved threads from any bot, `mergeStateStatus: CLEAN`, and merge is explicitly authorized. Qodo and Greptile auto-review each head — a new head does not merge on an older automatic review alone, so require each bot's no-open-findings verdict on the current head (reached by its automatic review, never by a manual trigger; a silent automatic bot on the current head is "not heard" and needs explicit authorization) alongside CodeRabbit's clean completion on the current head. |

- **False positives are first-class.** A bot recommendation can be stale,
  miscited, or wrong for this repo. Cite the guard, test, or source that
  overrules it. Do not implement a fix just because a bot asked.
- **Trigger etiquette.** At most one CodeRabbit trigger per (bot, head), posted
  by a CODEOWNER, and only after Qodo and Greptile have both reviewed that head
  with no review pending or open - never before the automatic reviewers. The
  request is `@coderabbitai review` (incremental); it may be deferred on
  work-in-progress heads, but the head being merged needs a review record.
  `full review` is not part of the normal flow. Do not post a second trigger
  while one review is pending, and do not trigger again with no new commits.
  A silent bot is "not heard", never "clean". Manual triggers are for silence
  only: Qodo auto-reviews, so post `/agentic_review` only when it has no review
  on the PR at all — never on a new head merely because the head changed (that
  is the spam this rule exists to prevent). Once Qodo has reviewed and its
  findings are resolved, do not re-trigger it; let CodeRabbit gate each
  subsequent head until its check completes clean.
- **Deep review operations.** Use `gh api graphql` with `reviewThreads` (required for resolution state; REST has no equivalent — a `GET /pulls/{n}/review-threads` probe returns 404). For reply bodies use GraphQL `addPullRequestReviewThreadReply` when targeting a thread, or REST `pulls/<n>/comments` with `in_reply_to` for inline replies to specific comments. `isOutdated` means outdated by newer changes (the anchor moved or was removed) — it is not evidence of a fix, and GitHub never auto-resolves outdated threads (they still block under `required_review_thread_resolution`). Never resolve a thread before replying with evidence.
- **Both, then merge.** A clean primary reviewer does not replace the second
  review, and a clean second reviewer does not erase a new primary finding.
  Merge only after the primary has reviewed with no open findings AND the
  second reviewer is clean on the current head.
- **Head binding (asymmetric).** A push after a clean review invalidates that
  clean result for the *second* reviewer: re-request its incremental review of
  the new head, and never merge on a mixture of reviews from different commits.
  The primary is different — Qodo auto-reviews each head on its own, so the
  newest head is examined by Qodo automatically; do not manually re-trigger
  it per head. A clean Qodo review whose findings are resolved is not
  re-requested per push. Manually post `/agentic_review` only when Qodo has
  no review on the PR at all (genuinely silent); if no trigger is accepted,
  treat the PR as unreviewed and require explicit authorization before
  merging.

### Head binding per bot

A verdict exists only for the head its bot names. Each bot names it on a
different surface, and each surface has a decoy.

| Bot | Binding fact | Not evidence |
|---|---|---|
| Qodo | the sha in `Review updated until commit ...` | `updated_at` (it moves while the sha stays old), folded `Results up to commit` lines |
| Greptile | the `Greptile Review` check-run on the head commit published by the `greptile-apps` app (read from `commits/<head>/check-runs`) whose output summary reports its review (`N files reviewed, M comments added`) plus the open-thread inventory; a head-bound review row, when Greptile posts one, is also a record | a check-run from another commit or app, a success check with an empty or evidence-free summary, a comment's mutable `commit_id` |
| CodeRabbit | the `CodeRabbit` check-run published by the `coderabbitai` app (conclusion `success`, non-empty non-no-op summary) on the head and the newest CodeRabbit summary comment's full `sourceCommitId` (primary; an `up to` sha is a fallback only on a tagged summary when the full marker is absent and must be created after the head's CodeRabbit check). A summary is a non-reply comment carrying the `summarize by coderabbit.ai` tag or a full `sourceCommitId` marker; auto-generated replies and chat replies are never evidence; summaries are selected newest by `updated_at`; a rejected (stale) abbreviated summary is not displayed as the head | a `skipped` check, an empty or no-op check summary, a rate-limit notice, a `DISMISSED` row, a check from another app |

A Qodo finding block is closed when its summary line carries Qodo's own status: `✓ Resolved` or `✗ Dismissed` (the dismissal reason, e.g. `<code>False positive</code>`, is kept in the state's `dismissed` list). A dismissed finding is not open, but it is not a clean verdict either unless the summary is head-bound and every finding is closed; quoted (`>`) summary lines are ignored, and a plain author reply never replaces the review summary. A technical GitHub review row in state `DISMISSED` stays excluded (it is never a record).

### Trigger gate (idempotent, head-bound) — run before every trigger

`python tools/review_state.py <PR>` computes this gate mechanically (each bot's
head-bound state, open threads, reset estimate, next allowed action); the prose
below is the contract it implements. Read a disagreement as a bug in one of
them, not as a choice.

Bot reviews are bound to the commit they reviewed, so triggering is idempotent
per (bot, head): at most one trigger per bot per head, and never while a review
on that head is pending or already completed. This gate is the only sanctioned
way to decide "should I trigger?". Run it before posting any trigger command.

1. Resolve the current head:

       HEAD=$(gh pr view <PR> --json headRefOid -q .headRefOid | cut -c1-8)

2. Read review state for that head, plus PR-wide history. The current-head
   check answers "is this head reviewed?"; the PR-wide history answers "has
   either bot ever reviewed this PR?" — the two manual-trigger conditions
   (Qodo silent, CodeRabbit full-review-once) need the history, not just the
   head. Paginate every query: GitHub caps REST responses at 100 rows per page,
   and an unpaginated query can silently miss the current head's review or a
   recent pending trigger. Retain each review's commit, body, and state in the
   history so a full review is distinguishable from an incremental one. A
   trigger counts as pending for THIS head only if it was posted after the
   head arrived on the PR and its body is the command itself (a mention in
   prose is not a request): `review_state.py` reads the PR timeline, and a
   trigger comment listed before the head commit's `PullRequestCommit` node
   was meant for an earlier head (a commit can be dated before a request
   that was made for the previous head and pushed after it). When the
   timeline has no position for the comment, it falls back to the head
   boundary (the earlier of the head commit's committer date and the
   earliest check-run on the head SHA); verify a trigger's ownership
   against PR history when the timestamp alone is ambiguous. The same
   on-head trigger set decides whether a no-op CodeRabbit check counts as
   the reply to a request on this head (an earlier head's trigger never
   suppresses that). Require that
   the comment body starts with the command and that a matching review or
   check-run record exists before classifying a trigger as accepted. Check
   issue comments before any manual trigger:

       REPO=$(gh repo view --json nameWithOwner -q .nameWithOwner)
       HEAD_SHA=$(gh pr view <PR> --json headRefOid -q .headRefOid)
       # Head boundary = the EARLIER of the head commit's committer date and
       # the earliest check-run started_at on the head SHA (check-run objects
       # carry started_at, not created_at). Either alone is wrong in one
       # direction: committer.date can predate a previous head's trigger, and
       # the first check-run (often CodeRabbit's own) can postdate a trigger
       # sent before CI started. The earlier of the two never hides a trigger
       # for this head. gh applies --jq per page, so collect each page's
       # minimum and take the smallest.
       COMMITTER_DATE=$(gh api "repos/$REPO/commits/$HEAD_SHA" --jq '.commit.committer.date')
       CHECKRUN_DATE=$(gh api "repos/$REPO/commits/$HEAD_SHA/check-runs?per_page=100" \
         --paginate --jq '[.check_runs[].started_at | select(. != null)] | min // empty' \
         2>/dev/null | sort | head -1)
       if [[ -n "$CHECKRUN_DATE" && "$CHECKRUN_DATE" < "$COMMITTER_DATE" ]]; then HEAD_DATE="$CHECKRUN_DATE"; else HEAD_DATE="$COMMITTER_DATE"; fi
       # Fail closed on an empty boundary: an empty HEAD_DATE would make the
       # pending-trigger filter below match every historical trigger.
       [ -n "$HEAD_DATE" ] || { echo "ERROR: HEAD_DATE is empty; cannot judge pending triggers" >&2; return 1 2>/dev/null || exit 1; }
       # Current-head state (per-head gate):
       gh api "repos/$REPO/pulls/<PR>/reviews?per_page=100" --paginate \
         --jq ".[] | select(.commit_id|startswith(\"$HEAD_SHA\")) | {user: .user.login, state, submitted_at}"
       gh api "repos/$REPO/commits/$HEAD_SHA/check-runs?per_page=100" --paginate \
         --jq ".check_runs[] | select(.name==\"CodeRabbit\" and .app.slug==\"coderabbitai\") | {status, conclusion, started_at, completed_at, summary: .output.summary}"
       # CodeRabbit summary comments: a comment-only clean review has no
       # review row; a summary (never an auto-generated reply) names the
       # reviewed head via the full sourceCommitId marker (primary) or a tagged
       # summary's `up to <short sha>` (printed with the same quoted-line and
       # reply filters as review_state.py; `created_at` is the immutable time
       # the freshness rule uses):
       gh api "repos/$REPO/issues/<PR>/comments?per_page=100" --paginate \
         --jq '.[] | select(.user.login=="coderabbitai[bot]") | (.body | split("\n") | map(select(test("^ *>") | not)) | join("\n")) as $own | select($own | contains("auto-generated reply by CodeRabbit") | not) | {created_at, updated_at, kind: (if ($own | contains("summarize by coderabbit.ai")) then "summary" else "other" end), sourceCommitId: ([$own | match("sourceCommitId[^0-9a-f]+(?<sha>[0-9a-f]{40})"; "g") | .captures[0].string] | last), up_to: ([$own | match("up to `?(?<sha>[0-9a-f]{4,40})`?"; "g") | .captures[0].string] | last)}' 
       # PR-wide history (never-reviewed decisions); body retained so a full
       # review (@coderabbitai full review) stays distinguishable from an
       # incremental (@coderabbitai review):
       gh api "repos/$REPO/pulls/<PR>/reviews?per_page=100" --paginate \
         --jq '.[] | {user: .user.login, commit: .commit_id[0:8], state, body: .body[0:80]}'
       # Pending-trigger guard: comments posted AFTER the head boundary
       # whose body IS the command (starts with it, not a prose mention).
       # A trigger is pending only; classify it as accepted only when a
       # record for the SAME bot exists on this head: for CodeRabbit, a
       # review row authored by it AND a `CodeRabbit` check-run from the
       # `coderabbitai` app whose conclusion is `success` and whose
       # `.output.summary` is not a no-op (`review skipped`, `rate limit`,
       # `no reviewable files`) - or, for a comment-only review with no
       # findings (which posts no review row), that check-run plus a
       # non-reply summary comment naming this head: the full `sourceCommitId`
       # marker (primary), or, only on a tagged summary when that marker is
       # absent, `up to <sha>` with the comment created at or after the
       # check's `started_at`. Replies are never evidence; the newest summary
       # by `updated_at` is used. For Qodo, a review row or summary comment
       # from its login. A `skipped`, `neutral`, `cancelled` or failed
       # check-run is not acceptance, and another bot's review row is not
       # acceptance either:
       gh api "repos/$REPO/issues/<PR>/comments?per_page=100" --paginate \
         --jq ".[] | select(.created_at > \"$HEAD_DATE\") \
               | select(.body | test(\"^(@coderabbitai (full )?review|/agentic_review)([[:space:]]|$)\")) \
               | {user: .user.login, created_at, body: .body[0:80]}" 
       # Timeline ownership (when the timestamp boundary is ambiguous): a
       # comment listed before the head commit's PullRequestCommit node was
       # posted before that head arrived on the PR.
       gh api graphql --paginate \
         -f query='query($owner:String!,$repo:String!,$pr:Int!,$endCursor:String){repository(owner:$owner,name:$repo){pullRequest(number:$pr){timelineItems(first:100,after:$endCursor){pageInfo{hasNextPage endCursor} nodes{__typename ... on IssueComment{databaseId createdAt} ... on PullRequestCommit{commit{oid}}}}}}}' \
         -F owner=iap -F repo=hermes-guide -F pr=<PR> \
         --jq '.data.repository.pullRequest.timelineItems.nodes[] | if .__typename=="IssueComment" then "comment \(.databaseId) \(.createdAt)" elif .__typename=="PullRequestCommit" then "commit \(.commit.oid)" else empty end'

3. Decide by this table — trigger only in the "trigger" rows:

   | Bot | No review on this head | Review pending | Review completed |
   |---|---|---|---|
   | Qodo (auto-reviews) | wait — it reviews on its own | wait — never trigger over a pending review | do not trigger; triage findings or accept clean |
   | Greptile (auto-reviews) | wait — it reviews on its own; escalate if no check-run 15 min after the head boundary | wait | do not trigger; triage its threads |
   | `/agentic_review` | trigger ONLY if the PR-wide history shows Qodo has never reviewed (silent) AND no trigger is already pending | do not trigger | do not trigger — head already reviewed |
   | `@coderabbitai review` (incremental) | trigger once, by a CODEOWNER, when Qodo and Greptile are clean on this head and no request for this head is in flight | do not trigger | do not trigger for this head; after fixes land a NEW head, run the gate again and trigger once for that head |
   | `@coderabbitai full review` | not part of the normal flow; a coverage gap escalates to the owner (a second request on one head is still spam) | do not trigger | do not trigger |
   | CodeRabbit check `skipped` | **No review.** An unqueued check with no trigger on this head is the normal first state (automatic reviews are off): request the one review. If a trigger was refused with a reset time, retry once at `reset_at` only if the head is unchanged. Otherwise record it and wait for a new head or escalate. `skipped` is never a clean verdict | do not trigger while a request is pending | do not trigger |
   | CodeRabbit check `success` with a no-op summary (`check-noop`) | **No review.** Applies even when a head-bound review row exists (open threads and blocking reviews still take precedence). An unqueued head is the normal first state: request the one review (`TRIGGER_CODERABBIT_ONCE`). After a CodeRabbit trigger on this head, `next_action` returns `ESCALATE_CODERABBIT` instead of waiting only when the no-op check started at or after the newest `@coderabbitai` trigger; a check that started before the request (even if it finished after it) keeps waiting for the requested run, and `/agentic_review` (a Qodo request) is not a CodeRabbit trigger (a refused request's single reset-timed retry still returns `TRIGGER_CODERABBIT_ONCE`, unless a successful non-no-op check has already served a review, in which case record-mismatch keeps waiting). A no-op summary is never a clean verdict, and a success check with an empty summary is not a review either | do not trigger while a request is pending | do not trigger; escalate with the check summary |

4. Spam rules (the reason PR #429 collected five `/agentic_review` posts on one
   head):

   - One trigger per (bot, head). Once a review exists on the current head
     (pending or completed), there is nothing to trigger. A new head resets
     the gate; a prior head's clean result does not carry over to a different
     trigger response.
   - Never issue two triggers for the same bot in one tool block. Trigger one
     bot, confirm its review record lands (step 2), then consider the next.
   - Never issue CodeRabbit's trigger before Qodo and Greptile have reviewed.
     Automatic-reviewers-first is the order; a missing automatic review is "not
     heard", not a signal to skip to CodeRabbit. Use `/agentic_review` only when
     Qodo has never reviewed this PR, and never trigger Greptile manually while
     its automatic review is enabled.
   - Once Qodo and Greptile have reviewed and their findings are resolved, do not
     re-trigger either per head. The per-head gate from then on is CodeRabbit: a
     CODEOWNER requests `@coderabbitai review` (incremental) for new changes,
     never `full review`, and proceeds when the CodeRabbit check completes clean
     on the current head.
   - A notice is not a review either. A rate-limit reply, a billing/trial
     notice (`Your Qodo trial ends soon`), and a `skipped` check all record *no
     review*: classify them as waiting states, never as a verdict or a decline.
     A `CHANGES_REQUESTED` review superseded by a later push is likewise not a
     current verdict (see the head-binding table).
   - A trigger comment is not a review. Wait for that bot's own record on this
     head (CodeRabbit: its review row plus a `CodeRabbit` check-run with
     conclusion `success` and a non-no-op summary, or - for a comment-only
     review with no findings, which posts no review row - that check-run plus
     a summary comment naming this head: the full `sourceCommitId` marker, or,
     only when that marker is absent, `up to <sha>` with the comment created
     at or after the check's `started_at`; Qodo: a review row or summary
     comment from its login).
   - A `skipped` check is not a review, and its meaning depends on the trigger
     history. With automatic reviews off and no trigger on this head, it is the
     normal unqueued state: once Qodo and Greptile are clean on the head,
     request the one review (the trigger table below). After a trigger, it can
     be a rate limit or a refusal: classify from the reset reply, record it,
     and do not re-post while a review is pending or after it was served. A
     refused request (rate-limit reply with a reset time) gets at most one
     retry at `reset_at`, only while the head is unchanged - see "Rate limits:
     retry timing" - never a second retry on the same head; otherwise wait for
     a new head or escalate. `next_action` withholds `TRIGGER_CODERABBIT_ONCE`
     while Qodo or Greptile is not clean on the head and allows that one retry
     only after the reset. Poll with the step-2 commands; do not re-post to
     "check" whether it ran.
   - A silent bot is "not heard," never "clean," and never a reason to
     re-trigger. Classify before escalating: (a) trigger present and no
     check-run for this head - not consumed (author not a CODEOWNER,
     malformed command, bot down); (b) `CodeRabbit` check-run from the
     `coderabbitai` app with conclusion `success` and a non-no-op summary but
     no review row - record mismatch unless the newest CodeRabbit summary
     comment binds this head (a summary is a non-reply comment carrying the
     `summarize by coderabbit.ai` tag or a full `sourceCommitId` marker;
     auto-generated replies and chat replies are never evidence): its full
     `sourceCommitId` marker matches it, or, only on a tagged summary when
     that marker is absent, its `up to <sha>` prefix matches and the comment
     was created at or after the head's CodeRabbit check `started_at` (a
     comment-only review with no findings posts no review row;
     `review_state.py` treats that as clean); (c) check-run `skipped`/`neutral`
     or a no-op `success` summary (`check-noop`) - not queued (auto review
     off), rate limit, or refusal; (d) nothing at all - wait one polling
     window (default 15 minutes) first. Only (a)-(c) escalate; (d) waits.
     With a trigger on the head, a `check-noop` state makes `next_action`
     return `ESCALATE_CODERABBIT`, unless the request was refused and the
     single reset-timed retry applies (`TRIGGER_CODERABBIT_ONCE`, unless a
     successful non-no-op check has already served a review) or the no-op
     check started before the newest CodeRabbit trigger (it is not the reply
     to the request, so keep waiting; `/agentic_review` is not a CodeRabbit
     trigger); with no trigger it returns `TRIGGER_CODERABBIT_ONCE`.

## Follow-up review rounds

The trigger gate above decides *whether* a head may be reviewed. This section
decides *when a head is worth a review credit* and *which PR spends the next
one*. CodeRabbit's OSS review cap is shared by every open PR in the repository
and resets on a rolling window, so a credit spent on an unsettled head is taken
from another PR.

### Settle rule (a head is final enough when)

All of these hold. The trigger gate is necessary, not sufficient:

1. No commit on the head for 10 minutes, or the round is explicitly closed in
   the ledger.
2. CI finished, with the required contexts (`gate`, `Analyze (actions)`)
   successful. A
   review of a red head reviews code that will change.
3. The branch is not behind `master`. Merge the base **before** the round,
   never after: a merge commit invalidates the review and costs the next
   credit. Never rebase while `required_signatures` is enforced - a rebase
   rewrites the signed commits.
4. Every finding of the previous round has a disposition (thread reply with a
   fix sha or a reasoned decline). The next pass re-reports anything left
   undispositioned.
5. Qodo and Greptile are heard on the head with no finding awaiting a fix.

### Round batching

- One credit per round, one round per batch of fixes: the commits answering
  one review, pushed together.
- Batch minor fixes and any required base merge before the next round.
  Request a separate review only if this is the final change before merge.
- Never rebase or merge between the last review and the merge. If the branch
  must move, the round restarts.
- At most one CodeRabbit trigger in flight per PR, and at most two across all
  open PRs.

### Serialization when PRs compete for the cap

When several PRs are settled, post the next trigger for the highest rank only:

| Rank | Criterion |
|---|---|
| 1 | One clean review from merge: required checks green, Qodo clean on the head, 0 unresolved threads, every CodeRabbit thread dispositioned. |
| 2 | A CodeRabbit record already exists on an earlier head (the second round re-reads only the delta). |
| 3 | Oldest settled head first (`committed_at`), so no PR starves. |

When you defer a PR, post one line on it naming the PR that holds the next
credit. The requester's CODEOWNER status is an identity, not a queue slot.

### Rate limits: retry timing

A trigger over the cap is answered with "Next included review available in N
minutes". The window rolls, so N changes per attempt.

1. Record the newest notice time plus the stated wait and a two-minute
   buffer as `reset_at` in UTC. Use `created_at` for a dedicated refusal,
   even after edits. CodeRabbit can add a warning to a previous summary
   marked `summarize by coderabbit.ai`. For that summary use `updated_at`
   if later than `created_at`. Compare these notice times across comments.
   If they tie, wait for the later reset.
   Ignore quoted notices and summary tags in auto-generated chat replies.
   Keep the warning blockquote in a review summary, where CodeRabbit posts
   the actual wait.
2. No trigger before `reset_at`: one inside the window posts another limit
   comment and no review.
3. At `reset_at`, retry once, and only if the head is still settled. A
   rate-limited trigger is not a review request that was served; the one
   trigger per (bot, head) rule is about reviews, not refusals.
4. No bot reply and no review record 15 minutes after a retry means
   `no-response`: record it and stop. Observed: reply in 10 s, review 6-8 min
   after trigger; some triggers produced no record at all.
5. A second limit reply replaces `reset_at`; keep the earlier row.
6. A retry can be refused again: the observed allowance here is roughly one
   CodeRabbit review per hour, shared by every open PR. Probe with
   `@coderabbitai rate limit` (a chat command, not a review trigger) while
   waiting instead of re-posting early, and keep at most the single guarded
   retry of step 3 queued for the window.

### Review ledger

Every PR carries exactly one ledger comment, delimited by
`<!-- review-ledger -->`, updated in place (`PATCH issues/comments/<id>`),
never re-posted. It is the shared record across sessions and hosts. One row per
(head, bot, attempt), newest first:

```
<!-- review-ledger -->
| head | bot | bound | attempt | requested | reply | reset_at | findings | disposition | verdict |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 486de76 | coderabbit | - | 1 | 12-19 01:31Z | 01:31Z rate-limited(45m) | 12-19 02:18Z | - | - | rate-limited |
| 486de76 | coderabbit | - | 2 | 12-19 02:18Z | 02:18Z rate-limited(50m) | 12-19 03:10Z | - | - | rate-limited |
| ada47fa | coderabbit | - | 1 | 12-12 19:57Z | 19:56Z check-skipped | - | - | - | check-skipped |
```

- `bound` is the head the bot's own record names (Qodo's summary line,
  Greptile's review/check, CodeRabbit's summary `sourceCommitId` or `up to`). `bound` different from
  `head` is a stale row, whatever the verdict says.
- `attempt` is `1` for the first trigger and `2` for the single retry after a
  refusal. A retry appends a row; it never overwrites the earlier one.
- `reply` carries its kind: `completed`, `rate-limited(Nm)`, `no-response`,
  `check-skipped`.
- `findings` is `x fixed / y declined / z open`; `disposition` links the round
  summary.
- `verdict` is `clean`, `findings`, `carried`, `waiting`, `rate-limited`,
  `check-skipped`, `check-noop`, `no-response` or `superseded`. `superseded` covers a
  `DISMISSED` review row: a push dismissed it, so it is never a clean verdict.
- A `skipped` check is "not queued" and is recorded as `check-skipped`, never
  as a verdict.
- A `success` check with a no-op summary (`review skipped`, `rate limit`,
  `no reviewable files`) is recorded as `check-noop`, never as a verdict.
- The pre-merge cross-check requires a `clean` row for the current head from
  each of Qodo, Greptile and CodeRabbit, or an `authorized-gap` row whose
  missing fact matches the maintainer authorization recorded in the PR summary.

## CodeRabbit configuration

[`.coderabbit.yaml`](../../.coderabbit.yaml) owns this repository's CodeRabbit
policy. It carries the settings previously held in the UI and uses
`inheritance: false`; ordinary repository/organization UI settings do not fill
omitted values. Organization/workspace global overrides can still win. Edit the
tracked file for project changes, and inspect the resolved configuration when
the observed behavior differs. See CodeRabbit's
[configuration precedence](https://docs.coderabbit.ai/configuration/configuration-inheritance).

Qodo and Greptile are the automatic reviewers. After their findings are
addressed, a CODEOWNER may request `@coderabbitai review` (incremental) -
optional on work-in-progress heads, required for a head that will be merged.
After fixes, request it again for new changes only; never post
`@coderabbitai full review`, which re-reviews the entire PR and creates
duplicate findings. CodeRabbit's automatic and automatic incremental reviews
are disabled, so a push alone does not request another pass. The reason is
reviewer hygiene, not a broken integration: a third reviewer running the same
pass would re-report the same findings (duplicate comments) and can contradict
the others with different verdicts on the same diff (bot-vs-bot conflict). The
two automatic reviewers run each head; CodeRabbit runs on request, once they
are clean, and reviews only the diff since. This rationale does not assert that
the automatic reviewers have covered every head - the asymmetric head-binding
rule keeps CodeRabbit as the per-head gate while Qodo and Greptile auto-review
each head (manual `/agentic_review` only when Qodo has never reviewed the PR).
Mention `@coderabbitai` for follow-up chat. See the
[command reference](https://docs.coderabbit.ai/reference/review-commands).

With `reviews.auto_approvals.enabled: false`, CodeRabbit submits its review as
a comment instead of a request-changes block, so `reviewDecision` can stay
empty even when it has findings. `reviews.request_changes_workflow` is a legacy
alias for the same setting: CodeRabbit reads it as
`reviews.auto_approvals.enabled`, and setting both to different values turns
Automatic Approvals off and reports a configuration error. Unresolved threads
still gate the merge through `required_review_thread_resolution` - read the
review's threads and summary, not the PR's review decision. A standing
`CHANGES_REQUESTED` review from CodeRabbit on the current head stays blocking
until the review is dismissed or the head changes: a later `COMMENTED` review
does not clear it, and with Automatic Approvals off CodeRabbit will not approve
to clear it. Pushing a new head only drops the old review from this tool's
current-head set; it does not by itself clear GitHub's review state, so check
`mergeStateStatus: CLEAN` separately before merging.

A `CodeRabbit` check in the `skipped` state (`gh pr checks` displays it as `skipping`) is the expected state with
automatic review off — observed on PR #427 with `auto_review: false` and no
review queued. In that state it records that no pass was queued and the review
waits for the explicit request above; it is not a clean verdict, not a decline,
and not evidence that the PR had nothing to review. Read `skipping` as "not
queued"; never as "reviewed" or "clean". These are third-party check semantics,
so confirm them on a live PR before relying on them, as the verification
paragraph below requires.
`review_status: false` separately suppresses CodeRabbit's per-push "Review
skipped" comment, which was the same noise on a different surface (#229).

The assertive profile is intentional: use CodeRabbit for a thorough second
opinion, with concrete evidence for parser/fallback findings. Keep review
metadata and static-analysis tools; suppress the extra PR-description summary,
diagrams, effort estimate, and poem. The file also disables docstring generation
and the generic docstring-percentage check, since that threshold is not a repo
requirement. Incorrect or missing contract documentation still merits review.
Automatic approvals are off, so CodeRabbit comments on findings instead of
requesting changes (see the request-changes note above); the built-in
finishing-touch code generators are off.
Issue enrichment stays enabled independently; issue planning stays disabled.

`AGENTS.md` is detected automatically; `CONTRIBUTING.md` is explicitly included
as a guideline. Path instructions focus on contracts and observed review gaps,
including the trigger requirement introduced in PR #354. They are advisory and
do not guarantee deduplication across reviewers. CI remains the enforcement
layer. Web search is enabled for upstream context; findings must distinguish
the pinned citation baseline or targeted installed version from newer upstream
behavior. See [code guidelines](https://docs.coderabbit.ai/knowledge-base/code-guidelines)
and [path instructions](https://docs.coderabbit.ai/configuration/path-instructions).

Verify on a PR after the configuration is available to CodeRabbit:

1. Post `@coderabbitai configuration` and check the source annotations: manual
   reviews, manual incremental reviews, approvals off (comment-only), web search
   on, and this file's path instructions. Investigate global overrides if they
   differ.
2. Run `@coderabbitai review`; inspect reviewed commits, skipped files, and
   findings against the current PR head. A schema check cannot verify live
   installation access, plan availability, or review quality.
3. After several representative PRs, compare actionable findings, repeated or
   declined findings, and review rounds. Adjust a specific instruction when
   evidence shows a gap; keep security and behavior coverage intact.

## Reviewer-bot threads

A bot finding (CodeRabbit or similar) is a claim to verify, not a task to obey. Triage each thread before replying: reproduce it against the repo guards and cited code, then fix or decline with file:line evidence. Never resolve a thread to unblock a merge; only the reviewer bot's accept/decline can close it.

The REST comments view lists findings but not resolution state, and that
state is GraphQL-only. Read the authoritative inventory first: 

```bash
REPO=$(gh repo view --json nameWithOwner -q .nameWithOwner)
gh api graphql --paginate -f query='
query($owner:String!,$repo:String!,$pr:Int!,$endCursor:String){
  repository(owner:$owner,name:$repo){pullRequest(number:$pr){
    reviewThreads(first:100,after:$endCursor){
      pageInfo{hasNextPage endCursor}
      nodes{id isResolved isOutdated path line startLine diffSide subjectType
        comments(first:100){nodes{databaseId author{login} body createdAt}}}}}}
}' -F owner="${REPO%/*}" -F repo="${REPO#*/}" -F pr=<PR> \
  --jq '.data.repository.pullRequest.reviewThreads.nodes[]|select(.isResolved==false)|{path,line,startLine,diffSide,isOutdated,thread:.id,firstCommentId:.comments.nodes[0].databaseId,author:.comments.nodes[0].author.login,body:.comments.nodes[0].body}'
```

`--paginate` follows `endCursor` until `hasNextPage` is false; never declare a
PR clear from one page. Treat the result as binary: no rows after paging means
clear (report `OK: 0 unresolved review threads`); any row is a thread to triage
before replying. `isOutdated: true` means newer changes made the thread outdated
(the anchor moved or was removed) — it is not evidence the finding was fixed.
Each row carries both ids: `thread=PRRT_…` feeds
`addPullRequestReviewThreadReply`; `firstCommentId=<numeric>` feeds the REST
`in_reply_to` reply below. Ids carried in a review body are not thread nodes.
`resolveReviewThread` and GitHub's "Resolve conversation" button are not
substitutes for bot acceptance: leave the thread open until the bot accepts or
declines. If a bot closes an incomplete fix, reply and ask it to reopen; do not
merge on that thread.

- Reply inline so the reason sits next to the finding. Derive the repo —
  never hardcode `iap/hermes-guide`, or a fork checkout posts the verdict
  onto an unrelated upstream PR sharing the number (misdirection, not a
  clean error):
  `gh api repos/$(gh repo view --json nameWithOwner -q .nameWithOwner)/pulls/<PR>/comments -X POST -f body="<verdict>: <reason + evidence>" -F in_reply_to=<comment-id>`
  Glance at the resolved repo before posting; the token needs PR write scope
  wherever the PR lives.
- Accepts cite the fixing commit. Declines cite the guard or code that overrules the finding (e.g. "provenance 21/21 green; symbol proof is `check_citation_integrity`'s job").
- Posting is mechanical; the verdict must be verified first.
- **Body plumbing: `-f` takes the text, never an envelope; multi-paragraph bodies and every comment edit go through a payload file; every write is re-read.** `gh api … -X POST -f body="<plain text>"` is fine for a one-line verdict — the value is the comment text and `gh` wraps it into the request itself. Handing `-f` a JSON wrapper (`-f body='{"body": "…"}'`) double-wraps it: GitHub publishes the wrapper as the visible comment, raw and unrendered, posted from your own account. It happened in #284 — a round summary and three thread replies rendered as `{"body": …}` garbage. For anything with newlines, formatting, or tables, write the request body to a file (a file whose `{"body": "…"}` JSON *is* the request) and post it, then re-read:
  `gh api repos/…/issues/<N>/comments -X POST --input payload.json` — PATCH is the same call with `-X PATCH` against `issues/comments/<id>` or `pulls/comments/<id>`.
  After every POST/PATCH, GET the comment back and check its first characters are the verdict text — if they are `{`, fix immediately, before resolving threads or merging.

Round summaries use one shape so a human reads the verdict in one glance —
fixed count, declined count, fixing commit, then the evidence. One line per
finding, cause → change; declines carry reason + file:line evidence; close
with the verification line (tests, gates, mypy/CI as applicable):

  **Round N adjudication — X fixed, Y declined** (`<sha>`)
  Fixed:
  - <cause> → <change>
  Declined (with reason + evidence):
  - <finding> (<why it stands>)
  Verification: <tests x/y, gates, mypy/CI>

## Branch protection

`master` is gated by a **ruleset** named `Default` (target `branch`, condition
`refs/heads/master`), not by the older branch-protection API. Two required
status-check contexts gate every merge: **`gate`** and **`Analyze (actions)`**
— and they are satisfied by *different* reporters, which is the trap this section exists to
name. The rest of the ruleset is policy, not checks. Inspect it with:

```bash
REPO=$(gh repo view --json nameWithOwner -q .nameWithOwner)
gh api "repos/$REPO/rulesets" --jq '.[] | {name,target,enforcement,bypass_actors}'
gh api "repos/$REPO/rulesets/<id>" --jq '.rules[] | {type}'
```

`python tools/review_state.py --verify-ruleset` compares every active branch ruleset
whose ref conditions cover `master` (literal refs, fnmatch patterns, `~ALL`,
`~DEFAULT_BRANCH`, and exclusions) against the built-in baseline in
`tools/review_state.py` (`RULESET_REQUIRED_RULES`, `RULESET_EXPECTED_CONTEXTS`,
`RULESET_EXPECTED_SCANNERS`, `RULESET_EXPECTED_BYPASS`, plus the approval and
thread-resolution expectations). That baseline mirrors the facts documented in
this section: name, active enforcement, required contexts and their integration
ids, required rules, `CodeQL` as a `code_scanning` tool, approval and
thread-resolution settings, the literal `refs/heads/master` include, and the
single bypass actor. The command compares the live ruleset with the Python
baseline, not with this prose - a documented policy change must update both
`docs/agent/review-ops.md` and the constants in `tools/review_state.py`.
A passing comparison prints one `OK:` line on stdout and exits 0; each
mismatch prints `FAIL: ...` on stderr and the command exits 1; a read error
prints `ERROR: ...` on stderr and exits 2.

- **The required `gate` context is a commit _status_, not a check run.** The
  ruleset's `required_status_checks` entry named `gate` is satisfied only by a
  commit status carrying that context; a GitHub Actions check run of the same
  name does **not** satisfy it (#292, proven by bisecting the live ruleset on
  #291). `Analyze (actions)` is the opposite: a check run reported by the
  GitHub Actions app (integration 15368). `CodeQL` is a third thing - the
  `github-advanced-security` check run is not a required context; the ruleset's
  `code_scanning` rule enforces CodeQL separately. `ci.yml` therefore does both for
  the gate — the `gate` job (a check run, what a human reads) collapses the whole
  reusable workflow, every matrix leg plus the `legacy-mac` tier, into one
  verdict, and a publish step posts `context=gate` as a commit status, which is
  why that job holds `permissions: statuses: write`. The matrix legs still
  publish under their own names; they are simply not required. Requiring those
  names individually (`plugin / plugin (ubuntu-24.04, 3.11)`) is the failure mode
  #290 removed: adding a Python version left the new leg unguarded, and dropping
  one left a required context that never reports and blocks every merge until a
  maintainer edits the rules. **The context name is the interface**: renaming the
  `gate` job alone is safe, but changing the status context, or dropping the
  publish step, blocks every merge — change either together with the ruleset.
- **Two kinds of PR can never satisfy `gate`, and both are structural, not
  flaky.** A PR from a **fork** gets a read-only `GITHUB_TOKEN` on
  `pull_request` — GitHub downgrades it for every fork run — so the publish
  step's `POST` is refused, the status never appears, and the merge sits
  `BLOCKED` with every leg green. The same holds for a PR that triggers no
  `ci.yml` run at all, e.g. a `GITHUB_TOKEN`-authored PR (the case
  CONTRIBUTING.md's changelog note describes). Retrying changes nothing: the
  context cannot report. Landing one means the maintainer's
  pull-request-scoped bypass — a listed actor may merge a PR past the rules,
  unreported required checks included — or, if external forks ever matter,
  replacing the in-job publisher with a trusted `workflow_run` publisher that
  posts the status from the base repository.
- **Thread resolution is also a rule — and it was _not_ what blocked #290.** The
  ruleset sets `required_review_thread_resolution` with
  `required_approving_review_count: 0`, so no human approval is required yet a
  single unresolved bot thread does block a merge. #290 was misread twice through
  this lens; the bisect on #291 showed the real cause was the absent `gate`
  **status**, not a thread. Read `mergeStateStatus` and name the failing
  requirement before blaming a thread — and never clear a block by resolving a
  thread nobody answered; reply with evidence and wait for the bot's
  accept/decline. Never manually resolve it.
- **The maintainer holds a scoped bypass.** A single repository-role bypass
  actor (repository admin, `RepositoryRole` actor_id 5) with
  `bypass_mode: pull_request` lets the maintainer merge a PR past an
  unresolved thread. It is pull-request-scoped on purpose: it does not open a path around
  `required_signatures` or `non_fast_forward` for a direct push to `master`. It
  is a stuck-thread escape hatch, not a way past triage — resolve or decline the
  thread with evidence first, as the pre-merge cross-check requires.
- **Duplicate `startup_failure` runs on the same SHA are GitHub-side noise, but
  the run object alone does not prove it.** An unassociated duplicate carries
  `pull_requests: []`, `run_attempt: 1` and no check-run annotation. That is a
  signature, not evidence that the commit never reported: this repo requires
  the `Analyze (actions)` check run and the `gate` commit status, and both exist
  per SHA. Confirm them before treating the failure as cosmetic —
  `gh api repos/iap/hermes-guide/commits/<sha>/status` must show `gate:
  success`, and `.../check-runs` must show `Analyze (actions): success`. Observed
  2026-10-22 on `CI`, `validate-claim` and `label-pr-metadata`: empty
  `pull_requests`, while the same SHA carried both required records from the
  real runs. If either record is missing, the duplicate is unexplained — do not
  merge past it on the strength of the signature.

## Delegation (swarm and second opinions)

Delegate when tasks are independent (parallel workstreams), verification must
be independent (a fresh context re-checking your work), or the path is
unexecutable on the current host (Windows-only code from macOS, long probes).
Do not delegate trivially serial work — overhead without independence is just
slower same-model output.

### Vehicles and independence

| Vehicle | Independence | Notes |
|---|---|---|
| Parallel tool calls (single message) | Shared model/context | Independent reads/searches only; no isolation. |
| Built-in subagents (`task`) | Fresh context, same engine | Good for parallelism; weak for judgment independence. Share failure modes. |
| `agent_manager` (worktree/local) | Separate process/session; can use different config/model | Isolated FS; use `versions: true` only to compare alternatives. |
| Hermes CLI on another model/host | Different engine + env | Strongest for verification/diversity. Record model/host used. |

"Independently verified" must name the vehicle. Same model = corroboration,
not independence.

### Decomposition and ownership

- **Map dependencies.** Only parallelize disjoint work. Shared files/contracts
  (e.g. `constants.py`, `AGENTS.md`, lockfiles, CI) get a single owner.
- **Assign strict ownership.** Give each agent an allowlist of files/dirs; no-go
  shared files. Cross-agent calls are impossible — coordinate via the integrator.
- **Plan integration.** Decide order (types → impl → tests) and have one
  integrator apply changes sequentially with gates between steps.
- **Serialize on conflicts.** If ownership is unclear, serialize. Read-mostly
  parallelism is safest.

### Briefing requirements

Every delegated run must include:
- **Goal:** Exact task, not "investigate".
- **Scope:** Allowlist + explicit no-go.
- **Evidence required:** Concrete artifacts (file:line, command output, test
  names) — not opinions.
- **Constraints:** No file edits/push/merge/restart unless asked; respect
  read-only rules.
- **Verification hints:** Relevant guards/tests to run/cite.
- **Context:** Minimal pointers needed.

Save transcripts for long probes.

### Execution discipline

- **Start serial.** Discover constraints/dependencies first if ambiguous.
- **Cross-check before acting.** Treat worker output as evidence, not verdict.
  Reproduce claims against source; run relevant gates.
- **One owner per branch/PR.** Follow multi-environment coordination (announce
  claims, don't force-push others' branches, batch bot reviews per settled head).
- **Integrate deliberately.** Apply one agent's verified changes at a time,
  run affected gates/tests, resolve conflicts. Never bulk-apply unverified diffs.
- **Track work.** Use `todowrite` for multi-step parallel work; keep ownership
  explicit.
- **Respect norms.** Never `git add -A`; follow signing, security, and review
  gates.

### Anti-patterns

- **Parallelizing serial dependencies** — overhead, not speed.
- **Shared mutable files** — assign single owner or serialize.
- **Vague briefs** — leads to unfocused output.
- **Same-model "independent" verification** — call it corroboration.
- **Merging swarm output unverified** — cross-check first.
- **Parallel pushes/merges/triggers** — one integrator, batch reviews.

## Pre-merge cross-check

Never merge on green CI alone. For the normal merge path, immediately before
merging a PR, verify: all checks pass (not pending), every review thread
resolved by the bot after a reply that fixes or declines the finding with
evidence (never human-resolved to unblock), CodeRabbit clean on the current
head, and Qodo and Greptile each have a no-open-findings verdict on the current
head (both auto-review each head; do not manually re-trigger either per head —
a bot silent on a PR it never reviewed is not a clean reviewer),
`mergeStateStatus` is `CLEAN`, and
the merge is explicitly authorized. A recorded maintainer-authorized bypass is
the exception to the unresolved-thread check; it does not mark the thread as
accepted. When enumerating threads, use `gh api graphql`
reviewThreads for resolution state and full bodies; REST `pulls/<n>/comments`
only for quick inline enumeration (Greptile bodies live there, not in
`reviews`). Report the checklist result, then merge.

### Evaluation (before any merge)

Evaluate the bot-review state itself right before the merge decision — a
green CI board does not prove the review loop converged. Run this only at
merge decision time, on the current head:

1. **Thread hygiene.** Enumerate `reviewThreads` (paginated). For every
   unresolved thread, classify it: live finding (code still present), outdated
   (`isOutdated: true` — decide whether the concern survives the anchor move;
   an outdated thread is not a fix), or declined-unaccepted (evidence reply
   posted, bot has not resolved). Count comments per thread: more than one
   agent reply on the same finding with no head change in between is a
   duplicate — bots do not parse plain-text replies, and a second identical
   reply changes nothing. One reply per finding per head; the next move after
   a reply is a bot re-review, not another reply.
2. **Follow-up path.** For a Qodo decline the bot has not accepted after a
   re-review, post the `@qodo` chat-dismiss reply (reason + file:line) — the
   plain decline shape does not dismiss. A silent Qodo head (no review
   arrives) goes straight to step 3. For a CodeRabbit decline, after the
   bot's re-review of the evidence, post `@coderabbitai resolve` as a reply
   in that thread (verified per-thread scope, #433); the top-level command
   (all threads) applies only once every other CodeRabbit thread is
   accepted or resolved. With `auto_approvals` enabled a top-level
   `@coderabbitai resolve` can also submit a CodeRabbit approval within the
   risk limits - it is not resolution-only.
   One nuance the merge blocker does not show: `mergeStateStatus: BLOCKED`
   caused by `required_review_thread_resolution` means only "a conversation
   must be resolved first" — it does not mean the review failed. When every
   unresolved thread is (a) fixed or declined with evidence **in the current
   head**, (b) the bot is **positively clean** on that head (a completed
   review with no open findings), and (c) every `isOutdated` thread's concern
   has been re-decided under step 1, the conversation gate is the only
   remaining **review-thread** blocker (required checks and merge
   authorization still apply): run steps 2–3 against that thread (resolve command /
   chat-dismiss / re-review wait), and if the bot still will not accept,
   escalate under step 3 rather than treating BLOCKED as a code defect or
   merging on CI alone. A silent bot is never "clean" for (b) — it goes to
   step 3 — and `isOutdated` never substitutes for the fix in (a).
3. **Escalation.** If no re-review of the head arrives, or the bot still
   will not resolve after its own re-review of the replies, stop: leave
   the thread open, record the exact state in the PR summary, and escalate to the maintainer (recorded bypass or explicit
   authorization). Never click "Resolve conversation" — an agent-resolved
   thread records the agent, not the bot, as the acceptor, and destroys the
   audit trail. A follow-up issue is the right home for a defect in already
   merged code, never for unmerged code.
4. **Verdict.** Report: checks (all pass, none pending), threads
   (N unresolved, classified), CodeRabbit (clean on this head, or the recorded
   authorization), Qodo (verdict on this head or not heard), Greptile (verdict on
   this head or not heard), `mergeStateStatus`, and the authorization. If
   any element is missing, the verdict is "blocked" — name the element, do
   not average past it.

### CI failure triage (before merge)

A red CI gate is a signal that something is unknown — not a label to work
around. When a check fails:

1. **Read the actual failure**, not just the red badge. Identify the failing
   step and its error message. "Environmental" is a hypothesis, not a
   conclusion.
2. **Classify**: regression from this PR, pre-existing on the base branch, or
   environmental. Reproduce locally where possible (hermetic gates first;
   CI-tier checks with `--src`); compare against the same check on the base
   branch.
3. **Fix regressions** before merging. Do not merge a known regression.
4. **Environmental or pre-existing failures**: document them in the PR
   validation table with evidence (run ID, error text, base-branch comparison).
   Do not merge silently; obtain explicit authorization.
5. **Re-run CI** after any fix — a single green run on the fixed commit is
   required before merge. "It should pass now" is not verification.
6. **Never force-merge or bypass a failing gate** without the above steps
   documented.

## No draft conversion

Do not convert the PR to draft to block merging.
Reply to threads with file:line evidence or a reasoned decline; wait for the
bot to accept or decline, and never resolve the thread yourself.
A `wip` label exists in the repo and is optional and cosmetic only.

## Comment discipline

Prefer not posting a PR-level comment when thread
replies suffice — the thread reply is the evidence record. When a summary
comment is necessary (e.g. both bots heard, final status), keep it short and
essential: one line per bot/finding, no prose, no per-finding enumeration.
The goal is a human-readable status, not a changelog. Bad: a 5000-character
comment listing every finding. Good:

```
Qodo: clean (3 findings fixed: chmod 600, pip install, provenance).
CodeRabbit: clean (15 findings fixed: portability, safety, quoting).
CI: 13/13 gates pass. 0 unresolved threads. Ready for merge.
```

**Draft before publishing.** Write the comment body to a local file or scratch
buffer first, then review it before posting. This prevents terminal output,
stack traces, or unrelated context from leaking into the public comment (as
happened when a 13,954-character Hermes startup banner was accidentally
included in a PR body). Steps:

1. Draft the comment in a file (`/tmp/comment.md` or a scratch buffer).
2. Read it back and verify: Is it short? On-topic? Free of terminal output,
   stack traces, or unrelated context? Would a human reviewer understand it
   in under 10 seconds?
3. Cross-check against the live state: Do the claims match the actual code
   and CI results? No false positives (claiming a fix that isn't there) or
   false negatives (omitting a real finding).
4. Post only after the draft passes review. Use `--input` with a payload file
   for multi-line bodies (see "Body plumbing" above).

**Comment templates.** Use these exact shapes; do not improvise longer forms.

Thread reply (fix applied):
```
Fixed: <one-line what changed> (`path:line`). Fix on: <commit-sha>.
```

Thread reply (fix applied, needs follow-up PR):
```
Follow-up: <one-line what/why> (tracked in #<pr-or-issue>).
```

Thread reply (declined):
```
Declined: <one-line reason> (`path:line` evidence).
```

Thread reply (outdated anchor):
```
Addressed (anchor moved): <one-line what changed> (`path:line` evidence).
```

PR summary (final status, ≤ 4 lines):
```
Qodo: <clean | N findings fixed>.
CodeRabbit: <clean | N findings fixed>.
CI: <pass | fail>. Threads: <N unresolved>.
<Ready for merge | Blocked: reason>.
```

**Bot-owned resolution.** Reply with evidence first; the reviewer bot owns the
accept/decline decision and the thread state. A plain reply — Fixed or
Declined — never resolves a thread; only the bot's actions do:

- **Qodo — two distinct reply paths (word them correctly):**
  - **Fixed** (code changed): reply in the thread as plain text **starting with
    `Fixed in <sha>: ...` and do NOT tag `@qodo`.** Qodo's attribution engine
    detects the fix from the pushed code and marks the finding *implemented*;
    tagging `@qodo` on a fixed finding instead routes the reply to the chat
    agent, which records a dismissal reason (e.g. "Dismissed — rejected") and
    closes the thread with the wrong audit reason. State what changed and the
    commit sha. Verified 2026-11-19 from Qodo's chat docs (dismissal reasons) and
    Qodo skills guidance (fixed-finding attribution): the four dismissal
    reasons (false positive / rejected / deferred / intentional) are for
    findings closed *without* a code change.
  - **Closed without a code change** (false positive / by design / deferred):
    start the reply with `@qodo` and use canonical wording so the chat agent
    records the matching reason — `@qodo this is a false positive — ...`,
    `@qodo this is intentional — ...`, `@qodo deferring — ...`, or
    `@qodo not fixing this — ...`. The portal Dismiss link is the alternative
    (irreversible; portal access required).
  A re-review updates each finding's status — Qodo marks Outdated/Resolved only
  when the code changed enough that the finding no longer applies. Wait for the
  finding to be marked resolved; a reply alone is not acceptance. (#434)
- **CodeRabbit:** on a new head, check the thread state — a finding the
  re-review no longer reports may resolve, but do not assume it. If the
  thread remains open after the bot's re-review of the evidence, post
  `@coderabbitai resolve` as a reply **in that thread** — verified on
  disposable PR #436 to resolve only that thread. A top-level
  `@coderabbitai resolve` resolves **all** CodeRabbit threads at once (and,
  with auto approvals enabled, can also submit an approval within the risk
  limits), so use it only when every other CodeRabbit thread is accepted or
  resolved. (The commands guide claims in-reply use is unsupported; live
  behavior contradicts it — #433.)
- **No bot confirmation:** leave the thread unresolved and stop. A stalled or
  silent bot is not an approval. Escalate to the maintainer; never click
  "Resolve conversation" or call `resolveReviewThread` to fill the gap. A
  maintainer-authorized bypass is recorded in the PR summary; it does not turn
  an unresolved thread into an accepted one.

Bot resolution is not proof the fix is complete: if the bot closes a thread
while the fix is incomplete, reply and ask it to reopen; do not merge on that
thread. Never resolve before posting evidence, and never close an unaddressed
thread to clear the gate.
**False-positive discipline.** Every bot finding must be cross-checked against
the actual code and upstream source before implementing a fix. A finding that
contradicts the live contract (e.g. a handler signature that does not match
the dispatch module) is declined with evidence, not blindly fixed. A fix that
introduces a new finding is re-verified before merge.

If Qodo never ran (no Qodo comment on the PR), use its documented manual trigger
(`/agentic_review` for this installation) and wait for that review. If no
trigger is accepted, treat the head as unreviewed: say so and obtain explicit
authorization before merging.
On a merged PR CodeRabbit can still review the diff, but that is a second
pass, not a gate — label it as such in the result.

When another session has announced a cross-check of a PR, its author waits for
that verdict — or an explicit `go` — before merging. Green CI and resolved
threads do not stand in for it: #298 and #315 both merged mid-verification and
needed correction PRs (#314, #316) minutes later.
