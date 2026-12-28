# agent-router — design

This document describes how the code works today. It reflects the implementation in
`src/agent_router/`; where behavior is planned but not implemented, it says so explicitly.

## Overview

agent-router is a local gateway that distributes coding jobs between AI subscription harnesses
(Claude Code, Kimi Code, OpenCode, Codex, Cline, ZCode). An orchestrator (typically one of these same harnesses
running the `agent-router-delegate` skill, or a human using the CLI) submits a job: a prompt, a
working directory, a mode, and optional hints. The gateway classifies the job's difficulty,
picks a route by a deterministic policy over the remaining subscription quotas, asks for human
confirmation when the route requires it, runs the harness CLI as a child process, records the
spend, and returns the result. It listens on `127.0.0.1` only and authenticates callers with
bearer tokens. The gateway is not an agent itself: anything that touches tools or files is
delegated to a harness.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
  <img src="assets/architecture-light.svg" alt="Architecture: an orchestrator agent reaches the gateway through the CLI or the MCP server and you through the dashboard; inside the gateway the HTTP API checks tokens, the dispatcher keeps the queue and asks the tier classifier and the route policy, the ledger feeds pace and blocks to the policy, and the runner starts a coding agent CLI; usage figures reach the ledger from calibration, the Claude Code status line, scheduled Claude Code /usage reads, the OpenCode Go usage API, scheduled Codex and Kimi Code usage reads, the Z.AI usage API, the opencode stats counter and the harness journal">
</picture>

## Concepts

- **Pool** — one subscription's quota (`kind = "subscription"`, the default): a set of windows,
  a unit (`percent` or `usd`), optional model weights, a reserve, and levers (`priority`,
  `weight`). A `kind = "local"` pool may omit `unit` and windows and represents local capacity.
  Several routes may spend one pool.
- **Window** — a quota window inside a pool: `duration` (for example `5h`, `7d`, `1mo`), a kind
  (`fixed` — resets at the moment the provider reports, or `rolling`), a role (`pace` — drives
  scheduling; `guard` — only blocks; rolling windows cannot be `pace`), `block_at`, the used
  fraction at which the pool stops serving, and an optional `max_age` — a span like `75m`, `3h`
  or `2d` — after which a fixed observation is treated as "no data" (default: half the window
  duration, capped at 72 h).
- **Route** — a `pool` + `backend` + `model` triple with `tiers`, `quality` (1–5), `modes`,
  `confirm`, `enabled`, optional per-route levers, and an optional positive `max_parallel`.
  The route `kind` is `harness`.
- **Tier** — job difficulty: `cheap`, `standard`, or `strong` (in that order).
- **Job** — a unit of work: prompt, working directory, mode, caller, optional pool exclusions,
  and resulting lifecycle.
- **Harness** (also **executor**) — the agent CLI that runs a job: `claude`, `opencode`,
  `codex`, `cline`, `kimi` or `zcode`.
- **Attempt** — one execution of a job on one route. A job may have several attempts (fallback).
- **Caller** — who submitted the job; `[callers]` maps a caller name to a pool, and that pool is
  excluded from routing (a caller uses its own subscription directly).
- **Mode** — `read` (the harness must not modify files) or `write` (it may).
- **Confirmation** — routes with `confirm = true` pause the job until a human approves or denies
  it with the admin token.

## Job lifecycle

Statuses: `queued`, `awaiting_approval`, `running`, and terminal `completed`, `partial`,
`failed`, `declined`, `cancelled`. Legal transitions: `queued` → any other; `awaiting_approval`
→ `queued`, `declined` or `cancelled`; `running` → `completed`, `partial`, `failed`, `queued`,
`cancelled`.
All transitions go through the dispatcher; worker threads never change status directly.

Flow per dispatcher tick:

1. Classifier votes and finished attempts are collected; expired pool blocks are lifted.
2. Queued jobs are considered in creation order while slots are free
   (`tasks.max_parallel`, default 3). A job waiting on the classifier is skipped until
   `classifier.wait_s` elapses, then its tier is resolved (see Classifier). A non-isolated
   write job waits if another job holds the single-writer lock on its repository; an isolated
   write instead takes the lock on its own worktree.
3. The request is re-validated; rejections (for example `cwd_not_allowed`, `queue_full`)
   finish the job as `failed`. The job directory and its repository root are resolved once at
   intake and reused for the writer lock, the before snapshot, the harness launch and the after
   measurement. If either resolves elsewhere later, the job fails with `cwd_changed`; an attempt
   in progress ends with an error and unknown changes. After `tasks.max_attempts` (default 3) it
   fails with `attempts_exhausted`.
4. The policy chooses a route. Optional positive integer `max_parallel` settings in
   `[[routes]]` and `[[pools]]` cap active attempts on one route and across all routes in one
   pool, respectively. Both settings apply alongside `tasks.max_parallel`. For example,
   set `max_parallel = 1` on a pool shared by models that use one GPU. An omitted setting
   adds no cap. The policy skips a route at capacity, and `advice` reports the scope and
   current count in the exclusion reason. If capacity is the only obstacle for any matching
   route, the job stays queued until a later tick. This also applies to pinned and approved
   routes. `status` and the snapshot API show active counts and configured caps. The
   exclusion carries the reason code `at_capacity`. The API
   adds `concurrency.routes` and `concurrency.pools` when a cap is configured. Each capped
   entry is keyed by ID and reports `running` and `max_parallel`.
   The policy checks capacity after the repository writer lock, and a waiting job holds no
   writer lock. With no matching route, a job becomes `declined` if a confirmation was refused
   earlier, otherwise `failed` with code `no_route` and per-route exclusion reasons.
5. A `confirm` route moves the job to `awaiting_approval` with a deadline
   (`tasks.approval_timeout_s`, default 600 s). Approval pins the route and requeues; denial
   excludes that route, sets `had_refusal`, and requeues; expiry declines the job with
   `approval_expired` and does not move it to another route.
6. Otherwise an attempt starts: the prompt is written to `jobs/<id>/prompt.md`, a git snapshot
   (`HEAD` + working tree) is taken, and the runner is submitted to the thread pool.
   For write jobs on routes with `sandbox_write_roots` enabled, the dispatcher passes the
   job's git directory (if present) and the system temp directory to the adapter, and Codex
   adds each directory to the sandbox with `--add-dir`.

### Isolated write worktrees

A write request may set `isolation = "worktree"` (CLI `--worktree`, MCP `submit_job`
parameter `isolation`). Other values fail with `bad_isolation`; read mode fails with
`isolation_requires_write`. Intake resolves the repository, caller `cwd` and worktree parent
before creating anything. The parent is `tasks.worktree_dir` or `<gateway home>/worktrees`;
it must resolve outside the caller repository, and the target directory and
`agent-router/<job-id>` branch must not exist. A Windows worktree `cwd` over 259 characters
is refused. These validation failures and checkout errors reject the submit with
`worktree_unavailable` and no job row.

The gateway creates the branch at the caller's current `HEAD`, checks it out in a new linked
worktree with a checkout-specific 300-second deadline, and stores resolved worktree paths.
Checkout happens outside the dispatcher lock. The attempt uses the caller's repository-relative
`cwd` in that worktree; the single-writer key is the worktree rather than the caller repository,
so independent isolated writes can run concurrently. Before/after snapshots, changed files and
violations use the isolated tree. The caller's `HEAD`, index and files are not used by the
attempt. The branch, worktree path and base commit are persisted in the job record, returned by
the API and shown on the job page. Uncommitted harness output remains in the worktree.

A fresh checkout contains only `HEAD`: no caller changes, ignored files, virtual environment or
initialized submodule contents are copied. A job directory that is untracked or ignored in the
caller's tree is created empty in the worktree; one that does not exist is refused at intake with
`cwd_not_allowed`, as for any job, and one that `HEAD` holds as a file refuses the submit with
`worktree_unavailable`. For a project managed with uv, the first `uv run` creates and populates a
fresh `.venv` in the worktree. `agent-router worktree remove JOB_ID` removes a finished job's
worktree and uncommitted output while keeping its branch; `--delete-branch` also removes the
branch, and succeeds again when the branch is already gone. Removal unregisters only that
worktree, never a repository-wide prune.
When retention is enabled, purge removes worktrees of eligible terminal jobs and keeps their
branches. It attempts worktree removal before deleting the job row; failure preserves that row
as durable retry metadata, and a later purge or explicit remove retries it. Orphaned staged
directories from interrupted older removals are still swept without deleting a staged directory
whose job row remains.

A read job with `result_path` uses the ordinary read scheduler and harness mode. On success
the dispatcher rechecks the destination against the job directory and configured roots,
writes a temporary file beside the destination, and publishes it atomically before setting
the job to `completed`. A destination collision without `overwrite` fails the job with
`result_exists`.

Attempts and fallback: an attempt ends with outcome `ok`, `limit`, `error`, `timeout`, or
`cancelled`; restart recovery sets `gateway_restarted` on an attempt interrupted by a gateway
restart. On `limit` the pool is blocked (see below) and, unless the attempt changed files or
left a process behind, the pool is added to the job's `excluded_pools` and the job is requeued —
the next attempt goes to another route. On `error` (an executor failure) the same happens by
route: unless the attempt changed files or left a process behind, the route is added to the job's
`excluded_routes` and the job is requeued, so the next attempt goes to another route. A job pinned
to a route (`request.route`) is not moved: its error ends as `failed`, as does a route whose
executable is missing. A write attempt that changed files and then failed ends as `partial` (no
automatic retry); a clean failure that is not moved to another route (a timeout, a pinned
route, no route left) ends as `failed`.

Work state: an `ok` outcome says that the harness exited 0 with text, not that the work is
done, so next to it a run outcome and an attempt result carry the agent's own `work_state` —
`completed`, `needs_input`, `incomplete` or `unverified` — with `work_state_inputs` (what a
`needs_input` or `incomplete` report asks for) and `work_state_provenance`. The report channel
of every harness is a strict footer that the preamble asks for as the last non-empty line of
the final answer:

```
AGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":["a decision on the output path"]}
```

It has exactly the keys `state` and `inputs`; `inputs` is a JSON array of at most 16 non-empty
strings of at most 500 characters each. For every adapter the text that reaches `settle` is
the model's final answer, so the footer can be its last line: Claude's `result` event, Kimi's
last assistant message, Codex's last agent message, OpenCode's text parts of the messages that
ended a turn, Cline's `run_result` and ZCode's `result` event or handed-over plan. A valid
footer has provenance `footer_unverified`: it is the agent's statement, not independent proof.
An adapter may instead pass a typed `work_report` to `settle`, provenance `typed`, which takes
precedence over the footer; no built-in adapter does, because none has a typed channel that can
be verified live. A missing, misplaced or malformed report — on a write job too — stores
`unverified` with no provenance and is not an error. The report never changes the attempt
outcome, the job `status` or the CLI exit codes, so a job can be `completed` while asking for
input. The dispatcher records the three fields on the job only when it completes: a job that
ends `partial`, `failed` or `cancelled` has no work state. A structured review is asked for its
findings fence instead of the footer, because the fence is parsed only as the last block of the
answer, so it reports `unverified`. The fields are persisted in the job record, survive a
restart, appear in the job JSON and the verbose MCP result, and are shown on the job page.

The run outcome and attempt result carry an optional typed `refusal`: `content_refused`,
`model_unavailable`, or none. An adapter sets it only from a provider's typed code, never from
free text. OpenCode recognizes `provider.no-route` and `provider.invalid-request` with the typed
`[security_audit_fail]` moderation code. Codex recognizes `cyber_policy` as a content refusal and
`model_not_found` or `model_not_supported` as model unavailability, in the provider error's `code`
or `type`. An adapter without such a code leaves the class unset.

A content refusal on a clean attempt — nothing changed, no surviving process — does not count as
an executor error for routing: a pinned job fails with the existing error code `content_rejected`;
an unpinned job excludes the route and every enabled route with the same `model_key` for this job
only and is requeued on another model group. When no route is left it fails with
`content_rejected` (not `no_route`). It creates no availability mark.

Route health: a route with `ROUTE_ERROR_STREAK` (2) error attempts in a row — errors finished
after the route's last `ok` attempt, a later `ok` resets the streak, a content-rejected attempt
neither extends nor resets the streak — is marked unavailable for
`ROUTE_ERROR_COOLDOWN_S` (1800 s). The policy excludes such a route and `advice` shows
`harness unavailable: N errors in a row, retry after <local time>`; after the cooldown the route
is available again. A route the caller pinned still runs, and a job already approved for a route
keeps it.

Model availability: a typed `model_unavailable` refusal on an `error` or `timeout` attempt stores
a mark for the route and the attempt's exact observed model. If the attempt has no model
observation, the route's configured model is the fallback. The mark expires after
`tasks.model_unavailable_cooldown_s` (default 1800 s) and is persisted in the job store, so a
dispatcher restart does not clear it or restart its TTL. Until it expires, automatic routing and
`advice` exclude that route and model with code `model_unavailable_cooldown` and reason
`harness unavailable: model unavailable, retry after <local time>`. Other routes, including
routes of the same model, are unaffected; changing the route's exact model also leaves the old
mark inapplicable. A caller-pinned or human-approved route keeps its existing behavior and may
still run. The TTL starts at the unavailable attempt's recorded finish time. A success on the
same route and exact model clears its mark only when the success finished after the mark began;
an older success collected later leaves a newer mark intact. After expiry the next job may try
it again. The refusal otherwise remains an ordinary `error` outcome, or a
`timeout` when the harness reported the typed code before hanging.

ZCode has no typed model-unavailable refusal: when it does not know the route's model it runs its
default model and exits 0. Its `check_model(parsed, model, stdout)` hook turns a reported run on
another model, or on a model the output does not name, into an ordinary error without an
availability mark. Outcome classification gives a typed refusal priority over all limit and
provider-error heuristics. Typed subscription exhaustion — OpenCode's quota error, Z.AI's plan
credit codes, or Claude's rejected rate-limit window — is a `limit` even when a 429 or 5xx status
accompanies it. Without a typed exhaustion signal, a structured server error reported by an
adapter (Claude's 5xx `api_error_status`, `api_error` or `overloaded_error`, and Codex's
`server_error`), a 5xx status in the text, or a service message naming an internal server error,
bad gateway, `service unavailable` or `unavailable service`, or gateway timeout is an ordinary
`error`, even when it also contains subscription wording. A 5xx status in the text is `HTTP 503`,
a bare number set off by punctuation, a line break or the end of the text
(`provider.http: 502: quota exhausted`), or a bare number followed by one of the reasons above
(`503 Service Unavailable`). A number glued to what comes before it (`127.0.0.1:502`,
`main.js:502:11`, `req_502abc`) or followed by other words (`502 tokens`) is not a status.
Otherwise explicit subscription wording
(`usage limit`, `quota`, `limit reached`, or `hit your limit`), or provider throttling with a
reported reset time, is a `limit` and blocks the pool. A provider rate limit without one of those
signals — HTTP 429, a typed `rate_limit` error, or `rate limit` / `too many requests` — is an
ordinary `error`. Provider server errors and rate limits create no availability mark or pool block.

Model observation: every built-in adapter implements `observe_model(stdout, model)`, and the
attempt stores the result as `observed_model` and `model_evidence`. The evidence levels are:
`reported` when harness output names the model that produced the run, `argument` when only the
model passed on the command line is known, and `unknown` when neither is available. Claude reads
`assistant` events' `message.model`; Cline reads `provider` and `id` from the `run_result` event's
`model`; ZCode reads `turn.started` through its `run_selection` parser, including the reasoning
level. Kimi, Codex and OpenCode report `argument`; Claude and Cline fall back to `argument` when
their reported-model event is absent. ZCode has no model CLI argument and reports `unknown`
without `turn.started`, as does an adapter without the optional hook. The fields survive job-store
reloads, appear in each attempt of a job result and verbose MCP result, and are shown on the job
page's attempt timeline.

For a review with `review_of`, the job's `same_model` flag is true only when the latest attempts
of the review and reviewed job both have `reported` evidence and non-empty model identifiers that
are equal after trimming surrounding whitespace and applying Unicode case folding. `argument` and
`unknown` never produce the flag. Different names are different models even when their routes
share a `model_key`; aliases and model groups are not compared. The flag is persisted with the
review and returned in its job result. It is informational: it does not change the review status,
route exclusions or retry queue, and it does not submit another job.

Local routes use these same availability rules: a missing harness executable, the two-error
cooldown, and the model-unavailable cooldown exclude the route with the same advice reasons. Any
local attempt timeout, including an idle stop or a hang with no model-unavailable report, also
takes that route out of rotation for `tasks.model_unavailable_cooldown_s`. The attempt keeps its
`timeout` outcome and the job keeps the usual failed/partial result, without another attempt in
that job. Later automatic selection falls back to another eligible route, including a subscription
route, and `advice` shows `harness unavailable: local route timed out, retry after <local time>`
unless a model-unavailable report applies. The route is available again after the cooldown; these
exclusions are per route, held in memory, and do not stop a caller-pinned route. There is no active
HTTP health check or separate local availability probe.

Limit detection is adapter-side (typed error fields, error patterns and reset times parsed from
CLI output). Only an exhausted subscription limit produces the `limit` outcome; provider throttling
stays an `error`. The dispatcher blocks the pool until the reported reset time, or by exponential
backoff (`tasks.limit_backoff_s` doubling per consecutive limit hit, capped at
`tasks.limit_backoff_max_s`). Blocks expire on tick or via manual `unblock` (admin).

Recovery after restart: queued jobs are simply picked up again. Stored `running` jobs whose last
attempt finished are finalized from the stored result; otherwise the dispatcher reaps the recorded
harness tree if the leader's PID, image name and start time still match, re-measures the working
tree, and finishes the job as `partial` or `failed` with `gateway_restarted`. Each launch records
its containment. On Windows, successful Job Object assignment means `KILL_ON_JOB_CLOSE` stops
the tree when the gateway exits. On POSIX, the harness PID is also its process group ID. Recovery
checks the group even after the leader exits. A group that still exists without a verified leader
is flagged because its numeric ID could have been reused. Descendants that leave the group are
outside this check. Recovery records `orphan_process` and `changes_unknown` when it cannot
confirm cleanup, including launches without recorded containment or without a Windows Job Object.

Graceful restart is a separate path from shutdown and recovery. `POST /api/v1/restart` requires the
admin token and a true `drain` field. Starting a drain is serialized with dispatcher scheduling:
once it takes effect, ticks collect finished attempts but do not start new ones. Submission and
classification continue, queued jobs stay queued, and running attempts receive no cancel signal.
A condition wakes the restart request after the last active attempt is collected. The optional
`timeout_s` bounds this wait; on expiry the request clears the drain flag, returns the remaining
running job ids, and ordinary scheduling resumes without a replacement process.

While draining, the snapshot and advice add `status: draining` and `running_jobs`; `/healthz` uses
the same status and adds those ids, and the dashboard shows a banner with links to the jobs. The
ordinary status is `ok`. After an empty drain, the restart response carries `status: drained`, the
old PID, effective gateway home and replacement argument list. Its background task raises the same
interrupt as Ctrl+C only after the response is sent, so Uvicorn shuts down without cancelling an
attempt (none remains). The external `agent-router restart --drain` command waits for that PID to
exit; process death releases `serve.lock`, and only then does it start the replacement.

The gateway never re-executes itself. The replacement command is the configured
`server.restart_command` argument list, or the running installation's entry point, followed by
`serve` and the original command-line `--port` override if there was one. The starter passes the
effective home in `AGENT_ROUTER_HOME`, detaches into a new session on POSIX, and uses a detached,
new process group without a console window on Windows. The new dispatcher performs ordinary
recovery and picks up queued jobs. A launch failure is reported by the external command because
the old process has already exited.

Violations recorded on the job: `head_moved` (git HEAD changed during the attempt),
`read_mode_files_changed`, `changes_unknown` (post-attempt tree measurement failed or restart
recovery could not confirm process cleanup), `orphan_process` (a harness or descendant survived
its stop, or restart recovery could not confirm process cleanup).

## Nested jobs and job credentials

A gateway job has no gateway children. Every attempt receives a random job-scoped bearer
credential in `AGENT_ROUTER_JOB_TOKEN`; `AGENT_ROUTER_TOKEN` is set to the same value for HTTP MCP
client configs. The dispatcher keeps only its SHA-256 hash, keyed to the parent job id; the
plaintext goes only into the attempt environment. A new attempt replaces the
previous credential, and the credential is revoked when the attempt is released or the job reaches
a terminal status. A gateway restart also invalidates all job credentials. A revoked or otherwise
unknown credential receives the normal `401 unauthorized` response.

The CLI and the stdio MCP client prefer `AGENT_ROUTER_JOB_TOKEN` over `client.token` for client
operations, while HTTP MCP clients read the replaced `AGENT_ROUTER_TOKEN`. Admin commands continue
to require `admin.token`; a job credential has client
capabilities, except that `POST /jobs` always rejects it with `422 nested_job` and a message naming
the parent job. This check happens before idempotent replay, directory validation or queue
insertion, so a nested same-repository write neither waits for the writer lock nor consumes an
execution slot. Top-level submissions with the client or admin token are unchanged. The policy
restricts new gateway jobs only: a harness may still organize its own subprocesses and sub-agents.

The gateway and its job processes run as the same OS user. A job can therefore read
`client.token` and `admin.token` in the gateway home, bypass the job credential, and perform admin
actions such as approving a blocked route. This same-user trust assumption is part of the security
model; the nested-job policy prevents accidental recursion and resource deadlocks, while OS-level
user separation would be required to contain a deliberately bypassing job process.

## Route choice

Routing has exactly two modes. In automatic mode (no `route`) the gateway alone picks the route
from its configuration and pool usage; its own rules — the caller's pool from `[callers]` and
the review rule below — are part of that choice. In manual mode the caller pins `route`, and the
pinned route is the whole choice. Nothing in between is accepted: a request that carries
`exclude_pools` or `prefer_routes` is a pin in disguise, so `POST /jobs` and `GET /advice` reject
it with `422 routing_override` in both modes — the automatic message says to pin a route
instead — rather than record the caller's choice as the gateway's. A caller that wants a say
reads `advice` and `status` and then either submits an automatic job or pins a route. A job
stored with these fields still loads; if it is still queued, its next attempt fails with the
same code.

The policy is a pure function of the request and the quota snapshot. Exclusion filters, in order
(first match wins, with the reason logged): route `enabled = false`; harness executable
unavailable; the author of the reviewed job — a `review` job with `review_of` excludes every
route of the reviewed route's model group (`model_key`) and pool (`author of reviewed job`);
`tier` not in `route.tiers`; `mode` not in `route.modes`; route or pool excluded
for this job; caller's own pool; pool blocked until a known time; a window exhausted past its
`block_at`; and the reserve rule — if the pool's remaining headroom is at or below `reserve`,
jobs below `reserve_tier` are excluded. Explicitly requested routes skip the tier, caller,
author and reserve filters and ignore `priority`/`weight`. If the author exclusion leaves no route,
it is dropped instead of failing the job: the choice runs without it and the decision carries
the note `review runs on the author's model: nothing else was eligible`, which is also appended
to the job's route reason. `review_of` with a kind other than `review` or with an unknown job id
is rejected at intake (`bad_review_of`) and by advice (`bad_request`); a reviewed job that has
not run yet has no route, so nothing is excluded.

The tier frame follows. When the first pass chose no route and no route of the job's own tier is
at capacity, `decide()` runs a second pass with the tier relaxed by one step: a route then counts
as serving a job exactly one tier below its lowest served tier, so a `strong`-only route may take a
`standard` job and a route from `standard` up may take a `cheap` job. Nothing is lifted two tiers
or ever down. Only the tier exclusion is relaxed; mode, the author of a reviewed job, the
caller's pool, blocked pools, exhausted windows and the reserve still exclude, and the reserve
rule reads the job's own tier, so the frame never spends a reserve. A free lifted route is taken
with the note `tier frame: no route of the job's own tier was free, so the job runs one tier up`,
which reaches the job's route reason and the attempt's decision like the review note; the job
keeps its own tier. A route of the job's own tier that is eligible but full keeps the job waiting
and nothing is lifted, and when the lifted routes are full the job waits for them. For a review
the frame pass comes before the author fallback, which stays at the job's own tier. Pins stay
outside the frame. In `advice`, an excluded route the frame could use keeps the code
`tier_not_served`; its reason names the frame and, when the frame took nothing, what stopped it.
The route scorecard and the shadow cost optimizer count a lifted job under its own tier, on a
route that does not list it; the note in the attempt's decision tells it apart.

An explicit `kind=review` without `review_of` can infer the author at intake. The gateway reads
tracked paths from `git diff HEAD` in the accepted working tree and considers finished write jobs
from the same canonical repository root whose stored changed files intersect those paths. Exactly
one distinct configured model-group/pool pair among the candidates produces the same author
exclusion. An empty or unavailable diff, no candidates and several distinct pairs produce no
exclusion; in particular, reviewing only committed changes does not infer an author. The inferred
pair is persisted with the review, so later tree changes and gateway restarts do not alter it.
An explicit `review_of` takes precedence over inference, and a pinned route takes precedence over
both. `GET /advice` accepts `kind=review` with `cwd` to show the same inferred decision before
submission. The classifier still votes only on the tier; it never supplies the job kind.

Survivors are ordered by a key built from: `prefer` rank (when several routes share a
`model_key`, `[models."<key>"] prefer = [pools...]` orders their pools), `priority` (lower
first), pacing score, `quality` (higher first), and route id. The score is
`lag * 100 / max(1 - expected, 0.02) + weight` — the window's `urgency` in percentage points,
plus a `weight` nudge. Levers resolve route → backend → pool default. Routes with no usage
data get score 0 and sort after routes with data at equal priority. A windowless local pool has
no pace accounting and its choice reason is `local, available` with the code `local_pool`. Thus a
subscription with known pace outranks it at equal priority, while a lower numeric local `priority`
makes the local route win. Priority remains dominant in the other direction too: a behind-pace
subscription whose priority is lower than the local pool's wins. A typical cheap local route
therefore serves only `cheap` and has a lower numeric priority than its subscription fallbacks.

This intentionally concentrates eligible jobs on an under-used pool until it catches up, even
when a comfortable pool has a higher-quality route. Mode is a hard eligibility check, and tier is
one up to the tier frame; quality only breaks ties after priority, usage availability and pacing
score. A lower `priority` on a route, backend or pool places it before the pace comparison, while
`weight` offsets its pacing score.

Pacing compares expected and actual usage per `pace` window, from the provider's facts only: the
used share, the reset and the length `L` of the limit's period that ends at the reset. With
`elapsed = L - (reset - now)`, `expected = clamp(elapsed / L, 0, 1)` is the elapsed share of the
period, `used` is the consumed share, `lag = expected - used`. A renewed subscription may reset
more than one period ahead, so `elapsed` can be negative: nothing is expected yet. Without a
reset or a known `L` the window has no pace. Positive lag means the
pool is under-consuming and should be preferred. Lag alone ignores how little time may be left
before the reset, so the score divides it by the remaining share of the window (with a floor of
`0.02` to avoid division by zero): `urgency = lag / (1 - expected)
= (1 - used) / (1 - expected) - 1` — how many times faster than an even pace the pool must
spend to use up its window. The pool's urgency, like its lag, is the minimum across its pace
windows (the window closest to exhaustion dominates), so a pool whose reset is near and whose
allowance is still unspent outranks a pool with the same lag but weeks of time left. Each pace
window also carries a `forecast`: the used share at the reset if the period's average spend rate
holds, `used + used / elapsed * (reset - now)`. It is 0 when nothing is used, may exceed 1 (the
allowance runs out before the reset), and is null without a pace or when something is used
before the period has begun (`elapsed <= 0`), since no rate can be measured. `status` returns it
with the period length `length_s` next to `expected` and `lag`, and an `advice` choice reason
ends with it.

The period length comes from the provider. A limit with a fixed period carries it with each
reading: the Codex meters report `windowDurationMins`, and the five-hour and weekly limits of
the other usage sources and of the Claude Code status line are five hours and seven days by
definition; a manual calibration takes the length the latest reading of that window named. A
monthly limit has no fixed period: it runs from the previous reset a usage source reported for
the window to the current one (for example Dec 6 to Jan 6), and without such a reset in the
history its length, and so its pace, is unknown. The configured window `duration` never sets
the pace. The same
function backs the `advice` API and CLI, so the shown recommendation is exactly what a job with
the same tier, mode and caller would get. `GET /advice` takes `review_of` as a job id, or
`kind=review` with `cwd` for author inference; its `preferred` field is always an empty list.
Each chosen and excluded entry includes a stable
`code` alongside its display `reason`. The snapshot uses the same codes for active pool
closures and exhausted windows. See [MCP reason codes](MCP.md#advice-reason-codes).

Advice puts one line per pool above the routes in CLI output. HTTP and MCP return the same summary
in `pool_summary`, keyed by pool ID with a list of windows. Each window has `id`, `used` (quota share),
`expected` (elapsed time share used for pacing), `lag` (expected minus used) and `resets_at` (UTC).
Shares are fractions, and unavailable values are null. Guard windows have no pace calculation.
Use status for full window detail.

Check advice before pinning a route or deciding to exclude pools, once before a batch and again
during a long batch. If the intended pool is ahead of pace, prefer a model of the same tier in a
pool behind pace or keep the pin deliberately. Pace, tier and reserve checks do not constrain a pin.
Exhausted windows and other route eligibility checks still apply.

## Usage tracking

The ledger computes each window's state from observations and spend records:

- **Observations** (`pool`, `window`, `fraction` 0..1, `observed_at`, optional `resets_at`,
  `source`, optional period `length`) come from manual calibration (`calibrate` command / `POST /api/v1/observations`),
  from the Claude Code status line (a small script posts the `rate_limits` block —
  `five_hour` and `seven_day` percentages with reset times — to
  `/api/v1/signals/claude-statusline`), or from usage sources (below).
- **Counters**: for pools with `counter = "opencode_stats"` the collector periodically runs
  `opencode stats --json --cost --models --all` and stores cumulative USD samples; growth
  between samples is attributed to the window. A counter declares the harnesses it can see in its
  `sees` set: a route whose spend source is `counter` is invisible to a counter that does not list
  its harness, so `doctor` suggests `spend = "journal"` for it. A route that inherits `counter` on
  a pool with no counter has nothing to read, so `doctor` suggests `spend = "journal"` for it too.
  The baseline is the sample nearest to the observation time, or to the window start after a
  scheduled reset, within the tolerance; after a reset with no such sample the first later sample
  is used and the window is marked as a lower bound. A change in model weights (the pool's `scale_hash`)
  invalidates the base and asks for recalibration.
- **Spend records** are written per attempt: pool, route, tokens in/out, `cost_usd`, and an
  `estimated` flag. For `usd` pools the spend since the window base is added on top of the
  observed fraction.

**Usage sources** (entry point group `agent_router.usage_sources`) are the seam for vendors that
report a window's used share with a reset time instead of cumulative spend. A source's `read()`
returns points — a source field name, a fraction 0..1, an optional `resets_at` and an optional
period `length` — or a reason
code when there is no data. Each pool maps source fields to its window ids with
`[pools.usage] windows`, and the mapped points become observations with
`source = spec.observation_source` (e.g. `opencode_go_usage`); the newest observation of a window
wins, and for `usd` windows journal spend after it is added on top, as above. A rolling window
gets no reset time or length, and a fixed window's reset is dropped when it is not in the future, the same
rule manual calibration enforces; a reset further ahead than one window is kept as reported, since
a renewed subscription resets a whole period after the renewal. `[usage].mode = "auto"`
reads the sources on every `[usage].interval`; `"manual"` keeps calibration-only behavior. A pool
may override the mode.
The shipped `opencode-go` source reads the OpenCode Go plan meters (`rolling`, `weekly`,
`monthly`) from the vendor usage endpoint; a failed read yields a reason code (`missing_api_key`,
`unauthorized`, `forbidden`, `http_error`, `timeout`, `unavailable`, `malformed_response`) instead
of an exception, and the key from `api_key_env` never reaches a reason or a log.
The shipped `claude-code` source reads the Claude plan meters (`session`, `weekly_all`) by
running `claude -p /usage --setting-sources "" --strict-mcp-config --output-format stream-json
--verbose --no-session-persistence` (an argument list, no shell, a timeout, the process tree
killed on Windows and POSIX) and taking `usage_report.rate_limits.limits[]` from the synthetic
message whose `local_command_run.command` is `usage`: `kind` is the field, `percent / 100` the
fraction, `resets_at` the reset. Rows with another `kind`, a percent outside 0..100 or a
malformed reset are skipped. When the report has no rows at all (`rate_limits` or its
`limits` is null, as the CLI sends for a plan that was just renewed), the `Current session:` and
`Current week (all models):` percentages of the message text are used instead, without reset
times and with a warning. Its reason codes are `not_found` (no CLI), `timeout` (no valid report
was parsed before the process timed out), `unauthorized` (the CLI is not signed in, checked with
`claude auth status --json` when the message has no `usage_report`, or `rate_limits_available` is
false), `rate_limited` (the CLI says the usage endpoint is rate limited) and `malformed_response`
(no `usage_report`, or no usable row and no figures in the text). A process failure after a valid report keeps the points and
adds a warning instead of a failure reason. A non-synthetic assistant message means the prompt reached the model: the source stops the
process and reports `malformed_response`. The source never reads the Claude Code credentials
and never passes a token; the CLI uses the user's own `claude auth login`. The CLI path is
`claude` from `PATH` unless the pool sets `[pools.usage] executable`.
The shipped `codex` source reads the ChatGPT plan meters (`primary`, `secondary`, normally mapped
to `5h` and `week`) by initializing the experimental `codex app-server` JSON-RPC protocol and
calling `account/rateLimits/read` without calling a model. `usedPercent / 100` is the fraction and
the Unix timestamp `resetsAt` is the reset; invalid rows are skipped. Its reason codes are
`not_found` (no CLI), `timeout`, `error`, `unauthorized` (not signed in) and
`malformed_response` (no usable rate-limit response). A process failure after valid rate limits
keeps the points and adds a warning. The source never reads Codex credentials and never passes a
token; the CLI uses the user's own `codex login`, and `doctor` checks `codex login status`. The CLI
path is `codex` from `PATH` unless the pool sets `[pools.usage] executable`.
The shipped `kimi-code` source reads the Kimi Code plan meters (`limit5h`, `limit7d`,
`monthTotal`, `monthCode`, normally mapped to `5h` and `month`) from the local server of the
unmodified Kimi Code CLI: it starts `kimi web --json --port 0 --log-level silent` (no shell, an
argument list, a timeout, the process tree killed on Windows and POSIX on every path), takes the
origin and the ephemeral bearer token from the single ready line on stdout and reads
`GET /api/v1/oauth/usage` — a route the server's own `/openapi.json` lists but Kimi's public
documentation does not describe. `usedRatio` is the fraction and the ISO 8601 `resetAt` the reset;
meters with a bad ratio or reset are skipped. Its reason codes are `not_found` (no CLI or start
failed), `timeout` (no ready line or no HTTP answer), `unsupported_version` (a CLI without
`web --json`, which rejects the option), `unauthorized` (an account-side error with status 401
or a message asking to log in again, or the local server rejecting the token), `error` and `malformed_response` (no usable ready line
or body). The token is a secret held in a local variable for one read: it never reaches a reason,
a warning or a log, and a bad ready line is reported without the response-shape log; a malformed
HTTP body is logged redacted. The source never reads Kimi Code credentials; the CLI uses the
user's own `kimi login`. The CLI path is `kimi` from `PATH` unless the pool sets `[pools.usage]
executable`; `doctor` warns when the CLI is missing or older than 2.8.1.
On `malformed_response`, all five sources log a warning containing only the answer's redacted
shape: raw byte length, JSON key names, value types, string and list lengths, and allowlisted event
type names. Other strings and all numbers and ids are omitted; unparseable, empty or truncated
output logs only its byte length and parse failure.

**The usage reader** builds one source instance per pool with `usage.source` and reads it on a
schedule and on demand. In auto mode a background thread (`usage-reader`) calls
`refresh(scheduled=True)` on a short tick of `min(60 s, interval)`; the reader itself gates per
pool: a scheduled pass skips a pool whose last attempt is younger than `[usage].interval_s`, any
pass skips a pool attempted within the last 60 seconds (`MIN_REFRESH_S`, reason `too_soon`), and a
pool whose effective mode is `manual` is never read. When a fixed window's known reset has passed,
the next scheduled pass reads that pool without waiting for the interval; failed reset reads retry
on later passes, still no more often than `MIN_REFRESH_S`. The check and the new attempt time are taken
in one step, so a refresh arriving while another one reads the same pool is skipped. A forced read is available through
`POST /api/v1/usage/refresh` (admin token, optional `{"pool": "<id>"}` body), the
`agent-router usage refresh [POOL]` command, and the **Refresh all pools** / **Refresh only <pool>** buttons of the
dashboard.
Each read writes its observations through the same path as a calibration and runs the same
out-of-schedule counter check; a source exception becomes the reason `error`, and a read in which
no point maps onto a window becomes `no_data`. Each pass publishes one event per pool on the bus:
`usage.read` with `{pool, source, windows}` and an optional `warning` on success,
`usage.read_failed` with `{pool, source, reason}` on failure. Events and results carry ids, reason
codes and fixed warning messages: never keys or response bodies. Per pool the reader keeps
`last_attempt_at`, `last_success_at`, `last_reason` and `last_warning` in memory for display.

After each successful source call the reader also compares the pool's `[pools.usage] windows`
mapping with the mapped fields that produced valid observations. Per pool, `UsageReadState` keeps
`missing_fields` — a sorted tuple of the mapped fields without a valid observation, `()` when none
are missing — and a `format_changed` flag; returned fields the mapping does not use are ignored.
This state is updated even when nothing maps and the read becomes `no_data`. The pass publishes
`usage.fields_missing` with `{pool, source, fields}` only when the missing set changes to a
non-empty one; when the fields come back, the state clears without a recovery event. Three
consecutive failures with reason `malformed_response` or `no_data` set `format_changed` (from the
third), and a successful read resets the streak.

The snapshot reports both where a figure comes from and whether the reads behind it are fresh.
Each window carries `figure_source`: `"auto"` when its latest observation came from the pool's
usage source (the observation `source` equals the source spec's `observation_source`),
`"manual"` for `source == "manual"`, and `"journal"` otherwise — no observation in the current
window or a collector that is neither. A scheduled reset keeps the latest observation's
provenance, so its `figure_source` remains `"auto"` or `"manual"` while the snapshot's window
`source` remains `"scheduled_reset"`. Each pool with `usage.source` carries
a `usage` object — `{source, mode, last_attempt_at, last_success_at, last_error, warning, age_s,
stale, missing_fields, format_changed}` — and pools without a source have `usage: null`. `warning`
is a string or null. `stale` is true when the pool's effective mode is `auto` and no successful
read is fresher than `2 * [usage].interval_s`, including never; the threshold lives in one helper
(`agent_router.usage.is_stale`) so the dashboard, `status` and `doctor` agree. `doctor` additionally
warns when the variable named by `api_key_env` (or the source spec's `default_api_key_env`) is
missing from the environment, prints the warning of the spec's own `check` (for `claude-code` and
`codex`: a missing CLI or a CLI that is not signed in; for `kimi-code`: a missing CLI or one older
than 2.8.1), and when a pool is in auto mode without a `source` —
but only when the pool's own `[pools.usage]` sets `mode = "auto"` or the config has a `[usage]`
table, so configs that never mention usage stay quiet. A `kind = "local"` pool is never reported
this way: it has no usage source by design. The dashboard and `doctor` also warn on
usage-source drift: one warning per missing mapped field — `usage source <source> no longer reports
<field>; window <window> falls back to the journal; update agent-router or switch the pool to
mode = "manual" and calibrate` — and, when `format_changed` is set, `usage source <source> response
format may have changed; update agent-router or switch the pool to mode = "manual" and calibrate`.
`doctor` prefixes both with `Warning: pool <id>: `; the dashboard pool card shows the same texts.
Pools in manual mode do not show these drift warnings.

Each pool also carries its `kind` (`subscription` or `local`), `renewal` and `plan_type` beside
its windows. Without `[pools.renewal]`, `renewal` is null; otherwise it is
`{renews_on, days_left, warning}`. The gateway computes the next date from the configured anchor
and its monthly or yearly period in the gateway's local timezone.
Cycles always count from the anchor, clamping to the end of a short month rather than drifting;
the renewal day is day zero. `warning` is true when `days_left <= warn_before_days`. `plan_type`
is the latest non-empty plan hint reported by a usage source, currently Codex `planType`, or null.
Quota `resetAt` values remain window data and never become billing renewal dates.

Cost is exact when the harness reports it (`cost_estimated = false`). Otherwise it is estimated
from the pool's `price_file` — a TOML table `"<model>" = [in, out]` in USD per 1M tokens —
multiplied by the model weight `limit_base_usd / model_limits[model]`, and tagged with the price
file's content version. Rolling-window observations older than the window are treated as "no
data"; exhausted-at-`block_at` windows block the pool. A fixed window also has a staleness rule:
an observation older than the window's `max_age` is treated as "no data" with the note
`no data: observation older than max age`, while `observed_at` and `resets_at` stay on the window
when they are known. `max_age` is a span (`75m`, `3h`, `2d`); without one the gateway uses half
the window duration, capped at 72 h (`5h` → `2h30m`, `7d` → `72h`, `1mo` → `72h`). The rule
applies to manual calibrations as much as to source reads, and the note surfaces in the snapshot,
in `advice` route choices and in the decision candidates stored with a job. A fixed window's
reset is the one its latest observation reports, as is: a reading or a calibration without a
reset leaves it unknown (`no data, set the reset time`), and a reset from an older observation
is never reused. When that reset has passed, the window counts as freshly reset — used 0 from
the reset moment (`source = "scheduled_reset"`), not discarded merely for being old — and its
next reset stays unknown until the next reading or calibration. Its note names the reset in the
gateway's local time and says that a new usage reading is pending. Retention (`purge`) keeps the
observations this needs: the latest one of each window, the latest period length a usage source
reported, and the newest reading of the period before the current one.

## Classifier

The classifier predicts the required tier (`cheap` / `standard` / `strong`) from the prompt.
Three kinds exist: `systemone` (POST to `{url}/v1/systemone`, a score + confidence answer taken
from the class probabilities), `ollama` (POST to `{url}/api/chat` with a JSON-schema answer;
confidence recomputed from token logprobs) and `openai` (POST to `{url}/chat/completions` with a
JSON-schema `response_format`; confidence from token logprobs when the server returns them,
otherwise the model's own). A URL is either loopback or `https` with `api_key_env`: the key is
read from that environment variable at every request and sent as a bearer token; a missing key
ends the vote with `no_api_key` without a request. A loopback URL is reached directly, without
the environment proxy; an `https` URL keeps using it. The classifier receives the prompt, cut to
its first 3000 and last 1000 characters when longer than 4000. Examples and measurements are in
[CLASSIFIER.md](CLASSIFIER.md).

Config `[classifier]`: `mode` (`shadow` — votes are recorded but never applied — or `active`),
`primary` (the deciding model id), `min_confidence` (default 0.6, per-model override possible),
`write_floor` (default `standard`: write jobs are never classified below this tier),
`wait_s`, `vram_budget_mb`, and `[[classifier.models]]` entries (`id`, `kind`, `model`, `url`,
`timeout_s`, `api_key_env`, `live`). In active mode the primary's vote is applied only to a job
submitted without `--tier`, and never below `write_floor`; an unavailable classifier never stops
the gateway. A missing, errored or low-confidence vote decides nothing: the job runs at its
floor — `standard`, or `write_floor` for a write job when that is higher — with the tier source
`needs_triage`, and is neither rejected nor delayed. Every job stores `tier_source`: `caller`
(the caller's `--tier`), `classifier` (the vote), `needs_triage`, or `default` where no vote
decides (shadow mode, no classifier). The value is in the job JSON, the CSV export and the
attempt's decision snapshot; the job page of the dashboard names it, and every job list
(`GET /jobs`, the dashboard, the CLI and MCP `list_jobs`) selects jobs by it. The tier a
`needs_triage` job ran with is never a label for the report. In shadow mode the caller's hint or the
default decides, and agreement is measured from stored votes.

Votes run through a single priority queue (primary model first; a bounded backlog drops
secondary votes under load). A vote timeout of a local Ollama model starts one background load
of that model (up to 300 s), because Ollama aborts a cold load when the vote request gives up.
`classifier eval` replays past job prompts through selected models
offline: it unloads live local Ollama models from VRAM and marks the votes `offline`; live
voting resumes afterwards. `classifier report` computes, per classifier and split by
live/offline: accuracy against ground truth (manual `should_tier` ratings or outcome-free labels
from `tier-label`, then caller tiers of jobs rated `good`), the tier confusion matrix, the underestimation rate, latency p50/p95, error
rate, and a before/after split around the last `mode` change. It also counts the failed votes by
their stored error and the labelled votes per true tier, job kind, prompt length and the `work`
and `scope` of the profile the job shows, each with an explicit bucket for a missing value;
`--compare-at` adds the same figures for two periods cut by the time of the vote
([Measuring](CLASSIFIER.md#measuring)).

Rules profile every job at submission. Each cloud extractor gets its own bounded queue.
The job detail selects a single profile from the persisted rows by caller declaration,
successful primary, remaining successful extractors in configuration order, then rules. Its domain
is resolved independently from a caller declaration or the same extractor order. Extractor answers
must agree and the selected answer must meet `task_profile.domain_confidence_floor` (default 0.6);
disagreement and lower confidence produce `other` with the corresponding reason. If no extractor
answers, rules still supply `work`, skills and scope, while the domain is `other` with
`no_extractor`. The domain, its source, confidence and reason are observation fields only: route
selection, scoring and tier classification never read them. Raw extractor rows remain available for
pairwise domain agreement in the profile report. See [Task profiles](TASK_PROFILE.md) for the
vocabulary, collection limits, report definitions and the issue plan block.

## Shadow cost optimizer

With `optimizer.enabled`, the dispatcher records a second choice for each routing decision.
The live policy continues to run the job. The optimizer considers the same eligible routes.
Each record carries a reason: `pinned` (the caller pinned the route), `no_route` (the
policy found no route), `no_cost_model` (no route has a cost estimate), `explore_capped`,
`same`, `cheaper` or `error`. A route that needs approval is recorded once, when it is
chosen. Formula version 1 minimizes

```
cost = lambda * monthly_share / p
lambda = 2 / (1 + exp(kappa * urgency))
```

Missing urgency gives a multiplier of one. USD pools use input and output token prices
per million, model scale and pace-window USD limit. Percent pools use configured shares
per million input and output tokens. Window shares are multiplied by window length in
months (30.4 days per month). A missing price, limit, coefficient pair or token estimate
leaves the route without a cost estimate.

Input and output medians come from successful attempts with both token counts. The first
group with enough samples wins, in order of route/tier/mode, route, pool and global history.
Success uses the latest explicit rating (good = 1), otherwise completion counts as good unless
the agent reported `needs_input` or `incomplete`, and partial or failed jobs count as bad. A
rating row with a null outcome is a tier-only label and does not use that implicit fallback.
A job with any technical failure (executor error, timeout, limit, no route, gateway restart)
is left out of the quality estimate, even if a later attempt succeeded. The initial global
prior is 0.85. Quality and route rates
each use ten prior observations, and route/work uses five. The probability floor is the
actual route's probability minus `delta`. Exploration is limited by the fraction of the
last 100 selections that had fewer than `explore_min_n` quality samples.

`agent-router report optimizer --json` compares paired cost estimates, raw monthly shares
by pool, substitutions, coverage and actual outcomes grouped by agreement. Outcomes refer
only to observed attempts. The history cache loads when the dispatcher starts and refreshes
on completion, rating and late profile updates.

## Route report

The route scorecard — `agent-router report routes` and the dashboard's Routes section — is a
pure report: `route_report.build(jobs, attempts, quality, min_jobs=5)` takes job samples, attempt
samples and the config's route qualities and returns the rows, and the caller supplies the
samples from `JobStore.route_samples_since(since)`, which folds finished jobs since a date
together with their latest rating and per-attempt totals (duration, tokens, cost with the
`estimated` flag) and every attempt's outcome. Each row is keyed by route id, tier and mode and
carries job counts per outcome (completed/partial/failed/cancelled), attempt counts per outcome
(limit/error/timeout), rating counts with the rated share and the good share, and medians for
duration (median and p90), tokens and cost; estimated costs are marked `~`. Rows with at least
`min_jobs` (default 5) jobs are ranked first, ordered by good share, and rows below the minimum
follow in the same order as unranked. A row's `quality` and its `in_config` flag come from the
config's `routes`: a route that no longer exists in the config keeps its row and is marked as no
longer configured. The dashboard's Routes section runs the same build over the last 30 days. If
the job store does not provide `route_samples_since`, the dashboard shows `not available for this
store` instead of the scorecard.

## Runner and harness adapters

The runner starts the harness without a shell: `Popen(argv, cwd, env, stdout/stderr to pipes)`.
The environment is inherited plus `NO_COLOR=1` and `PWD` set to the working directory (opencode
reads it). On Windows the child gets its own process group and no console window. Each attempt
also gets a Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`: the harness is created suspended,
assigned to the job, and only then resumed, closing the launch/assignment race. Descendants join
the same job. Stopping or finishing an attempt terminates the job and queries its process list;
anything left sets `survived` and produces `orphan_process`. Job and process handles are closed
on every exit, and closing the last job handle also stops the tree if the gateway crashes. When
inherited pipes stay open after a stop, the runner closes the parent's raw pipe handles without
flushing or waiting for buffered wrapper locks; Windows I/O is cancelled first, while POSIX readers
and the stdin writer poll for shutdown so they do not wait for a surviving descendant. Windows 8 and later support
nested jobs, but an enclosing job or policy can reject assignment. If
job creation or assignment fails, the harness is resumed and the legacy
`taskkill /PID <pid> /T /F` stop remains in use; in that mode a descendant of a dead harness is not
visible to the survivor check. On POSIX, stopping still uses `SIGTERM` then `SIGKILL` to the process
group. Output is streamed to per-attempt log files, capped at 20 MiB per stream with a truncation
marker.
Timeouts: per-job `timeout_s`, else `route.timeout_s`, else `tasks.default_timeout_s`
(14400 s, a hard cap). The hard-cap clock starts when the runner begins the launch, before
environment preparation and Job Object creation. The idle clock
starts after successful process launch; on Windows this is after the suspended process has been
assigned to its Job Object and resumed. Process startup therefore consumes the hard cap but not
the idle budget. A launched harness with no stdout, stderr or other enabled sign of life for the
full `tasks.idle_timeout_s` (600 s) is stopped as idle, before the hard cap when that cap is
later; `0` disables the idle check. An explicit per-job or route `timeout_s`
replaces the hard cap and accepts 30 to 14400 seconds inclusive. Configurations that previously
loaded with a route `timeout_s` outside this range are now rejected with
`routes[N].timeout_s: out of range 30..14400`. The idle limit still applies. Each adapter declares
`reports_progress`: Claude Code, kimi, opencode, codex and cline stream their output (`True`). An
adapter may also declare which stdout lines count as progress; without that declaration, all output
counts. OpenCode JSON events with type `retry` do not count as progress, while its other output
does. For Codex, only item and turn events count. After an
adapter-recognized final line a lingering process is killed within `tasks.exit_grace_s` (60 s).
Long prompts or shim (`.cmd`/`.bat`) executables switch the prompt from argv to a prompt file with
a "read the task from the file" instruction; shim arguments are validated against a safe
character set.

Live progress: while an attempt runs, the dispatcher keeps its in-memory state (`progress.py` —
attempt number, route, start time, log paths, idle and hard-cap limits) and the runner hands it
the attempt's liveness tracker before the start callback, so progress during that callback uses
the launch marker. `GET /jobs/{id}/progress` turns that into the job status plus,
for a running attempt, elapsed time (the dispatcher's clock), the last sign of life with its age
and the time left before the idle and hard-cap limits (the runner's monotonic clock). Before the
launch marker, idle time left is the full configured budget. From the launch marker until the
first sign of life it counts down from the marker, then from the latest sign of life. Hard-cap
time left starts before launch. The response also includes the
end of the attempt logs — read from the tail of the files in bounded chunks, joined like the
stored log tail. Both tails mask recognized credentials before the final character limit.
The live tail also removes job directory paths with `worktree.without_paths`.
The CLI shows it with `agent-router logs` (`--follow` polls and prints only new
lines, holding back a line until it is complete), the MCP server as `job_progress` and a summary inside a still-running `wait_job`, and the job page of the
dashboard renders it inside the block its refresh fragment already replaces.

A harness that stays silent while it works would otherwise be stopped as idle. An adapter declares
`supports_work_state` and may set `quiet_while_working`: when both are true, the runner samples two
more signs of life every 30 s and treats a positive sample as activity. The CPU time of the
attempt's process tree grew by at least 1% of one core over the time between samples (on Windows
from the job object's accounting information,
which includes the processes that already exited; on Linux from `/proc/<pid>/stat` of the process
group), or a file under the working directory changed (the newest mtime of the tree, skipping
`.git`, `.venv`, `node_modules`, `__pycache__` and the attempt's own log directory; the walk
stops after 20000 files). A signal that cannot be read is absent, not an error. The idle error
then names the last sign of life (`executor showed no progress for 600 s; last activity: files
640 s ago`). Kimi, codex and zcode declare it: kimi prints one JSON line per finished message,
so a long answer or a running subagent looks like silence, Codex is silent while the model
reasons, and ZCode while a tool runs. The
other adapters use output as their sign of life. The hard cap applies either way.

OpenCode runs with `--standalone` so its session uses a private server in the child process tree;
without it, stopping the `opencode run` client would leave the session running in the background
service.

### Per-job reasoning effort

`JobRequest.effort` accepts `low`, `medium`, `high` and `max`; it comes from CLI `--effort`, the
job API's `effort` field or MCP `submit_job`. Intake rejects another value with `bad_effort`, and
idempotent replay includes the field in request identity. A missing value follows the original
adapter call unchanged and does not affect route choice or its `reason`.

`adapters/effort.py` holds the single mapping table. The dispatcher resolves it once per attempt,
passes the resulting model and adapter options, and stores `effort_sent` and
`effort_not_sent_reason` on the attempt (schema 20). The requested value remains in the serialized
job request.

| Harness | Per-run mechanism | Mapping |
|---|---|---|
| Codex | `-c model_reasoning_effort=<value>` | Every common value keeps its name |
| Kimi Code | `KIMI_MODEL_THINKING_EFFORT=<value>` in `Invocation.env` | Every common value keeps its name |
| OpenCode | `#variant` on the route's `provider/model` | Sent only when `~/.cache/opencode/models.json` lists the requested variant for that model |
| Cline | `--thinking <value>` | Names are unchanged except `max` → `xhigh` |
| Claude Code | `--effort <value>` | Every common value keeps its name |
| ZCode | `reasoningLevel` in the existing per-run provider config | `low`, `high`, `max`; `medium` has no counterpart |

OpenCode catalog entries are matched by provider and model, reading the `values` of the
`reasoning_options` entry whose `type` is `effort`. An unreadable or malformed catalog, or one
without the requested variant, produces no request-specific suffix and a recorded reason. A
supported request replaces the route's existing OpenCode `#variant` or ZCode `$level`. ZCode's
model observation and `check_model` use that same effective model, so `turn.started` confirms the
requested level. For other harnesses only the emitted argument or environment is known.

The API job record includes the requested `effort` and each attempt's sent value and skip reason;
the dashboard shows them in the header and attempt timeline. Export attempts carry
`effort_requested`, `effort_sent` and `effort_not_sent_reason`. The existing `effort` export field
is the sent value for an explicit request, and keeps deriving the route model's `#effort` suffix
when no request was made.

Adapters (`adapters/`) build argv/stdin and parse output:

- **kimi** — `kimi -p <text> -m <model> --output-format stream-json`; prompt in argv (or a prompt
  file); read mode is enforced by the preamble only; NDJSON events, last assistant message is
  the answer; input and output tokens are summed from `usage.record` events appended by the current
  invocation to every agent's `wire.jsonl` under the session directory in `~/.kimi-code`, including
  subagents; spend source `journal`; `quiet_while_working`, so a silent answer is not idle.
- **claude** — `claude -p --output-format stream-json --verbose --model <m> --permission-mode
  <mode> --setting-sources project --strict-mcp-config`, prompt via stdin; read maps to
  `plan`, write to `bypassPermissions`. The isolation flags keep the user's settings, hooks,
  plugins and MCP servers out of the job. The NDJSON event with type `result` carries `result`,
  `usage` (including cache tokens) and `total_cost_usd`; spend source `journal`.
- **codex** — `codex exec --json --skip-git-repo-check --ignore-user-config -c
  windows.sandbox=unelevated -c approval_policy=never -m <model> -s <mode> [--add-dir <path> ...] -`,
  prompt via stdin; read maps to `read-only`, write to `workspace-write`; write jobs with
  `sandbox_write_roots` enabled add the job's git directory and the system temp directory;
  JSONL item and turn events carry the final agent message and token usage; spend source `journal`;
  `quiet_while_working`, so reasoning without output is not automatically idle.
- **opencode** — `opencode run --format json --archived --standalone --model <m>`, prompt via
  stdin; read maps to `--agent plan`, write to `--auto`; NDJSON `step_finish` events carry tokens
  and cost; spend source `counter`. `--archived` first shipped in OpenCode 2.2.6, the harness's
  `min_version`: `doctor` warns about an older CLI, which rejects every job.
- **cline** — `cline --json -P <provider> -m <model> [--plan | --auto-approve true] -- <prompt>`;
  read maps to `--plan`, write to `--auto-approve`; the `run_result` event carries tokens and
  cost; spend source `journal`.
- **zcode** — `ZCode.exe resources\glm\zcode.cjs -p <text> --mode <mode> --output-format
  stream-json --no-color`: the CLI core of the ZCode desktop app, started with
  `ELECTRON_RUN_AS_NODE=1` and found next to the executable named in
  `[backends.zcode] executable` (the desktop app adds no `zcode` to PATH). The prompt is the argument of
  `-p`, or goes through `--attach <prompt file>` for a shim or a long prompt. The core has no
  flag for the model: each job gets a provider config file next to its prompt with the model and
  reasoning level of the route (`<model>$<level>`), and runs under
  `USERPROFILE=<gateway home>\zcode-home`, so the plugins, hooks, skills and MCP servers of the
  user's ZCode setup are not loaded; the sign-in of the ZCode CLI (`ZCODE_CREDENTIALS_FILE`,
  `ZCODE_CREDENTIAL_SECRET`) is inherited from the gateway's environment. Read maps to `plan`,
  write to `yolo`. The closing `result` event carries the answer, tokens and session id; when
  plan mode ends with a denied `ExitPlanMode`, the plan of that tool call is the answer. A
  `turn.failed` event makes the run a failure whatever text and exit code follow it. Spend
  source `journal`; `quiet_while_working`; `check_model`. `version_command` runs the core's
  `--version`, because `ZCode.exe --version` would open the desktop app, and `login_env` with
  `login_hint` let `doctor` and `init` name a missing sign-in.

Each adapter declares `supports_resume`, `supports_model_report` and `supports_work_state`. The
latter two gate `check_model` and `quiet_while_working` respectively. Codex uses
`codex exec ... resume <session-id> -`, and Kimi Code passes `--session <session-id>`. Claude Code
has a `--resume <session-id>` command path but declares no support until one-shot resume is verified
live. Cline declares no support because its CLI rejects `--id` in `--json` mode. OpenCode declares
no support because its `--session` option may create a missing session, which would hide a failed
resume; ZCode has no confirmed one-shot resume option. Every parsed session id is stored on its
attempt. A request with `resume_of` takes the final successful attempt's session and route,
requires the same caller and working directory, and is pinned to that route. Follow-ups that share a route and native
session id run one at a time in every mode because each invocation persists conversation state. The
dispatcher marks the result `resumed` only when the harness reports the requested session id. A
build refusal, harness error or missing session
confirmation on a resumed attempt ends the job with `resume_unavailable`, without route fallback or
a fresh session. A route without one-shot resume support produces the same terminal outcome before
launch and without an attempt. Usage limits, timeouts and content refusals keep their normal
outcomes, including `partial` for a writing attempt with changes. A route excluded before launch
keeps its normal `no_route` or `declined` outcome. A harness that fails while its result is
parsed is an executor fault as on any other job: the job ends with `executor_error` and not with
`resume_unavailable`.

Every adapter prepends a preamble to the prompt: work only in the given directory, no
`git commit` / `git push` / history rewriting, no long-running background processes, end with a
concise report and the work-state footer line (see Job lifecycle); read mode adds "do not
create, modify, or delete any files", and a structured review is asked for its findings fence
instead of the footer. Each adapter module exposes `HARNESS = HarnessSpec(...)` and registers
via the `agent_router.harnesses` entry-point group; counters use `agent_router.counters`.

## Storage and API

One SQLite database (`agent-router.sqlite` in the gateway home; WAL, schema versioning via
`user_version`, pluggable through the `agent_router.storage` entry point). Tables: `observations`,
`counter_samples`, `jobs` (JSON blob per job, including the request with its prompt; `prompt_sha256`
and `prompt_chars` let exports omit the text), `attempts` (one row per attempt with result, git
snapshots, log tail, spend source, decision snapshot, observed model, model evidence,
`patch_unavailable` and harness `session_id`), `pool_blocks`, `model_unavailable_marks` (route,
exact model and expiry), `spend`, `ratings` (nullable outcome value for tier-only labels; note kept
as hash + length only), `classifier_votes`,
`task_profiles` (shadow work, skills, scope, source, taxonomy and extractor versions, brief
status/hash, extractor error and latency), and `settings` (atomic flags, panel epoch, export
salt). Schema version 13 added `task_profiles` and `optimizer_decisions`; version 14 adds
`attempts.containment`; version 15 adds `attempts.patch_unavailable` for revert capture failures;
version 16 adds the attempt's observed model and model evidence; version 17 adds the attempt's
harness `session_id`; version 18 adds persistent model availability marks; version 19 makes the
rating outcome nullable so a row can carry only a confirmed tier. Version 22 adds `attempts_route`
on `(route, outcome, finished_at)` for route-health streak queries. Purge removes both
tables' rows with their jobs.
The `jobs` table also carries the idempotency key of a submit in the columns `request_caller` and
`request_id`, with a UNIQUE index on the pair: a second job with the same key cannot be inserted,
and a NULL `request_id` never collides because SQLite treats NULLs as distinct. The key lives as
long as its job does — `purge` forgets it with the job row, so a purged `request_id` starts a
new job again. Purge also sweeps orphaned `jobs/<job-id>/` directories (job-id-shaped names with
no `jobs` row) older than the cutoff — preferred over a deletion-marker schema because it needs
no schema change and also cleans directories left behind by crashes or older versions.

Events: an in-process `EventBus` with named subscribers, each on its own daemon thread with a
bounded queue (overflow drops, never blocks). Event payloads pass a JSON round-trip plus a key
blacklist (no prompts, paths, tokens). Sinks: a built-in rotating JSONL file, a built-in webhook
sink and entry-point plugins; events are not stored in SQLite. The webhook sink POSTs each event
to an HTTP endpoint — `format = "json"` (default) sends the event payload, optionally with a
dashboard link from `base_url`, and `format = "text"` sends a one-line message with a `Title`
header for services like ntfy; an optional `events` list restricts the types, all events when it
is absent. The URL is read only from the environment variable named by `url_env` and never appears
in a log, an error or doctor output; an unset variable is a config error, so the gateway does
not start without it. Delivery bypasses proxies from the environment. A failed delivery is retried once under a positive
`timeout_s`; an event that still cannot be delivered is counted on the sink and dropped without
raising, so a dead endpoint never blocks the bus.

Configuration loading checks option names in `[storage]` for SQLite and in `[[sinks]]` for JSONL
and webhook. Unknown keys are reported with their section and a suggestion when a supported
key is close. An option removed in an upgrade is reported as an unknown key. Remove it or
correct its name before reloading the configuration.

The `backend` and `type` keys select the implementation. The gateway validates and consumes
`storage.retention_days` for every backend. Third-party storage and sinks receive the
remaining options without checking their names. The keys `api`, `proxy` and `upstream` are
reserved for the model-request path. The built-ins report each of these keys as reserved and
not implemented, and a configuration that lists them under a built-in does not load.

The published event types: `job.<status>` for each job status, `attempt.exited`, `job.rated`,
`classifier.voted`, `pool.blocked`, `pool.unblocked`, `pool.renewal_warning`, `spend.recorded`,
`observation.added`, `observation.updated`, `counter.sampled`, `usage.read`, `usage.read_failed` and
`usage.fields_missing`, `health.changed`. Job events carry the job id in `job`; `job.rated` and
`classifier.voted` carry it in both `job` and `job_id`, and the webhook sink reads either.

`pool.renewal_warning` carries exactly `pool`, `renews_on` and `days_left`. A dedicated background
thread checks configured renewals at startup and hourly, publishing when the warning threshold is
reached. The announced renewal date is stored per pool in the settings table; a pass or restart
that resolves to the same cycle is silent, while a later cycle may publish once. The webhook text
form includes the date and days left after the pool and action. Renewal dates come from manual pool
configuration: collectors neither read credentials nor call private billing APIs to obtain them.

`health.changed` is published by a background thread that evaluates the health checks every
`[health].interval_s` and reports each check whose status differs from the last one it published:
`check` (the check id), `status`, `previous`, `reason`, `since` and `last_ok` (ISO times or null).
The published statuses are kept in the store, and the first evaluation after a start compares
with them: a problem announced before a restart is followed by its recovery, and a check without a
published status is announced only when it is not ok, so a healthy first start is silent. A check
that disappears is not reported. When the checks cannot be computed at all, the
thread reports its own check `health` as `fail` (the reason names only the exception type) and
reports it again when the checks recover. The webhook text format renders it as one line
that names the check, the new and the previous status and the reason.

HTTP API under `/api/v1` (token in `Authorization: Bearer`; the admin token satisfies client
routes; only `127.0.0.1`/`localhost` Host headers are accepted):

- Client: `GET /snapshot`, `POST /signals/claude-statusline`, `GET /advice`, `GET /events/stats`,
  `GET /health` (see below), job operations — `POST /jobs`, `GET /jobs` (newest first; `status`,
  `tier_source` and `limit`, an unknown value is `422 bad_request`), `GET /jobs/{id}`,
  `GET /jobs/{id}/wait` and `POST /jobs/wait` (long-polls, capped; the latter waits for any of
  up to 50 jobs and accepts known states for delta responses), `GET /jobs/{id}/progress` (live
  attempt state), `POST /jobs/{id}/cancel`, `POST /jobs/{id}/rating`, `GET /tier-labels`
  (finished jobs with votes, oldest first; `kind`, local-date or ISO `since`/`until`, `unlabelled`
  and `limit`), `POST /jobs/{id}/tier-label` (stores `should_tier` while preserving the latest
  outcome, author and note metadata; repeats return `already_labelled`).
- Admin: `POST /observations` (calibration), `POST /jobs/{id}/approve`, `POST /jobs/{id}/deny`,
  `POST /pools/{id}/unblock`, `POST /restart` (drain and process handoff).
- `GET /healthz` is unauthenticated. Its `status` says that the process answers (`ok`, or
  `draining` during a graceful restart); `running_jobs` is added while draining.
  `checks_failing` counts the health checks in `fail`, without describing them. It reads the
  background monitor's last result, so it costs no store query; without that result it computes
  the checks, and when they cannot be computed `checks_failing` is null while `status` stays `ok`.

Health checks are computed on request from data the gateway already records. `GET /health` returns
the worst status (`ok`, `warn` or `fail`) and the checks; each has an `id`, a `status`, a `reason` a
person can act on, `since` (when the current problem started, as far as the gateway recorded it —
see each check), `last_ok` (the last success within 30 days) and `details`. The classifier check
(`classifier:<id>`, one per classifier with live votes) looks at the last `[health].window_h` hours
(24): it fails when every vote failed, warns when at least `warn_rate` (20%) failed and stays ok
with fewer than `min_votes` (5) votes unless every one of them failed, which warns; `since` is the
first failed vote in the window; `details` counts the errors by kind (`timeout`, `unavailable`,
`http_<code>`, `bad_answer`, `no_api_key`). Other checks:

- `usage:<pool>` — one per pool whose usage source is read automatically. It fails when the last
  read failed and nothing succeeded for two read intervals (or ever), or when no read succeeded
  for that long without an error; it warns on a failed last read with fresh data, a response
  format that may have changed, or fields the source stopped reporting. The reason names the
  source and the last error; `since` is the last successful read. A first read that is still
  running after a start is pending, not a failure, until it fails or outlasts two intervals.
- `sink:<type>:<index>` — one per configured event sink, from the deliveries the gateway recorded: a
  failed latest delivery warns, three in a row fail; `since` is the first failure of the current
  streak. `details` carry the counts and the last error (an exception type or `delivery_failed`,
  never a message).
- `queue` — warns when the oldest job in `queued` was created more than 30 minutes ago; the reason
  names the job and its wait, and `since` is its creation. Jobs awaiting approval are not counted.

The MCP `status` tool adds the checks that are not ok to the snapshot.

The dashboard renders the same checks (the monitor's last result, or a fresh computation when it
has none; a failing computation leaves the pages without the health parts): a header link, a
banner on every full page while a check is not ok, and the classifier block of the Jobs page,
which refreshes with the job list.

Request bodies are limited before parsing, since the token is checked only after the body is read:
under `/api/` the limit is room for the longest accepted prompt (`tasks.max_prompt_chars` × 12 bytes,
the worst case of a JSON-escaped character, plus 64 KiB), dashboard forms get 64 KiB. A declared
`Content-Length` over the limit is rejected at once, a streamed body as soon as it passes the limit;
both answer `413` with the code `body_too_large`.

Every response carries security headers — `Cache-Control: no-store`,
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and `X-Frame-Options: DENY` —
set by the outermost middleware, so the 400 and 413 responses of the Host and body-limit checks
carry them too. A static file that is actually served keeps its normal caching and gets only the
other three; errors under `/static/` are marked `no-store` like any other response.

Intake validation failures answer `422` with an `error.code` naming what was wrong: `POST /jobs`
with a job credential rejects a nested submission with `nested_job`; it rejects `exclude_pools`
or `prefer_routes` with `routing_override`, alongside `bad_route`,
`bad_tier`, `bad_caller` and the other field codes, and a `review_of` without `kind=review` or
naming an unknown job with `bad_review_of`. `structured_findings` without `kind=review` is
rejected with `bad_structured_findings`. An unknown, unfinished or incompatible resume target is
rejected with `bad_resume_of`; a target whose route is no longer in the config is rejected with
`bad_route`, like any other unknown route. Worktree requests add `bad_isolation`,
`isolation_requires_write` and `worktree_unavailable`. `GET /advice` rejects the same two
parameters with `routing_override` and reports other invalid query values — an unknown tier,
mode or reviewed job — as `bad_request`.

Not-found answers use two codes: `job_not_found` for a `404` from `POST /jobs/{id}/rating` or `POST /jobs/{id}/tier-label`,
and `not_found` for a `404` from the other job and pool endpoints and for unknown routes.

`POST /jobs` takes an optional `request_id`: 1–128 characters of `[A-Za-z0-9._:-]`; any other
value is rejected `422 bad_request_id`. The pair (caller or empty string, `request_id`) is the
idempotency key of the submit, enforced by the UNIQUE index on the `jobs` table — the constraint
is the source of truth, so two concurrent submits with one key still create one job. The identity
of a submit is its prompt hash, normalized working directory, mode, isolation, tier, kind, route
(a resume job stores its inherited route), `resume_of`, `timeout_s`, `structured_findings`,
`task_profile`, `review_of`, the set of `excluded_pools` (unordered, so a permutation replays) and the tuple of
`preferred_routes` (ordered, so a permutation is a different request). A repeated submit with a
known key and the same identity returns the existing job with `200` (same `{"job_id", "status"}`
body, no new job, no announce, no classifier submit), while a new job answers `201`. A key reused
with any differing identity field is rejected `422 request_id_conflict`. The key is remembered
only while the job is kept: after `purge` the same `request_id` creates a new job again.

`GET /jobs/by-request-id?request_id=ID` reads the job for that key. The optional `caller`
query parameter selects the same namespace as the submit and defaults to the empty namespace.
Client and admin tokens use the same lookup rule. The caller name is a namespace within the
shared gateway, and the token authorizes access to the gateway. A missing key returns
`404 not_found`. The endpoint accepts `verbose=true` for the same detail as `GET /jobs/{job_id}`.

For a review with `structured_findings=true`, the dispatcher adds the findings-block format to
that review's prompt. A successful result ending in one schema-valid `agent-router-findings`
JSON fence is parsed into typed `review_findings` in the job JSON blob, while the original text
is retained. Findings carry reviewer-reported file and command evidence; commands are never run
by the gateway, and file paths need not be in the reviewed diff. Findings without evidence are
marked `unverified`, and only evidence-backed blockers contribute to the `blockers` count.
Missing or invalid blocks produce no findings or counts and do not change the job status.

Tokens are files `client.token` / `admin.token` in the gateway home, created by `init` (or the first
`serve`) with owner-only permissions where the OS supports them. The dashboard (`web.py`, Jinja2, no
frontend build) logs in with the admin token and sets a signed `ar_session` cookie (HMAC keyed from
the admin token, revocable via a settings epoch); every POST form carries a per-session CSRF token.
Pages: an approvals inbox on the Limits page; limits cards that show every window of a pool at
once (week and month before 5h) with usage bars, pacing and reset countdowns, each pool and window
coloured by its level; data age and source, stale and blocked notes, the per-pool refresh and the
spend history sit under **Window & spend**, which opens from anywhere on the card; pool unblock
forms; a collapsible limits table; jobs with approve/deny/cancel; calibration form. The Limits
page keeps closed pools in its initial response. **Where to send now** is a closed native
disclosure whose fragment loads when opened, one line per tier with the alternatives, exclusions
and notes behind a second disclosure; advice refreshes every 30 s only while open and loads again
whenever its disclosure is opened. The **Routes** scorecard is a closed disclosure under
Settings → Routes.
Settings renders the configuration without running doctor checks, then fills **Doctor findings**
once from `/fragments/doctor`; that fragment is not polled. Calibration re-renders submitted
values with field errors, enhances the form with inline validation and a usage/reset preview,
and highlights the recorded pool after the redirect and subsequent limits-fragment refreshes.
Deny and Cancel ask for confirmation: a dialog with JavaScript, a `GET /jobs/{id}/deny` or
`/cancel` confirmation page without it;
both post to the same routes. `GET /jobs` and its refresh fragment `/fragments/jobs` take
`status`, `route`, `tier_source` (where the tier came from: `caller`, `classifier`,
`needs_triage` or `default`), `caller`, `project`, `q` (job id, or a substring of the prompt,
case-insensitive for ASCII letters), `sort` (`newest`, `oldest`, `duration`) and `page`; unknown
or malformed values are ignored, and a page past the end shows the last one. The search is
`JobStore.search` in
SQL over the stored job data. The job page refreshes itself, shows the error and lets you rate
a finished job. An unknown id on `GET /jobs/{id}` renders a 404 page in the normal layout; its
fragment and the JSON API keep their plain-text and structured error responses. Fragment polling
sends no request when its target is absent or inside a closed disclosure. It keeps the current
content after a network error, non-200 response or missing fragment and offers
a retry beside that region. The server answers an expired session with a 303 to `/login`, which
fetch follows; the script recognizes the final redirect URL and offers a login link instead.
It shows the attempt, token, cost and duration totals, a per-attempt timeline, and the prompt,
final text and per-attempt output in expandable blocks; copy buttons appear when clipboard
scripting is available.

## MCP over HTTP

Besides stdio, the MCP tools are served over Streamable HTTP at `/mcp` on the same
FastAPI server and port as the REST API (`server.port`), loopback only — one process
serves the API, the dashboard and the MCP endpoint. The transport is stateful and
answers with JSON: the session retains `clientInfo` from the initialize handshake for
legacy MCP clients. A gateway restart drops sessions, and clients initialize new ones.
Both transports advertise the same output schemas and annotations and return the same
structured and text tool results, including structured error details with retry hints.
`server.mcp_http` (default `true`) turns the endpoint off; a non-boolean value is a
config error.

`server.auto_update` (default `false`) makes `serve` compare its version with the latest
release on PyPI before it takes the port, while holding the instance lock. Only plain `X.Y.Z`
versions are compared, and only a `uv tool install` (the interpreter prefix lies in `uv tool
dir`) is updated. A newer release is installed with `uv tool install open-agent-router==X.Y.Z`
and `serve` starts again with `AGENT_ROUTER_SKIP_UPDATE=1`, so an install that leaves the old
version in place cannot loop; `serve` removes the variable before it runs jobs. On Windows the
running executable cannot be replaced, so a detached PowerShell waits for the process to exit,
installs and starts `serve`; elsewhere the install runs in place and the process `exec`s the new
version. Any failure leaves the installed version running. The user-facing backup and restore
steps are in [INSTALL.md](INSTALL.md#back-up-before-upgrading).

Auth is `Authorization: Bearer` with the client, admin or live job credential through the same
identity check as the API routes; the dashboard session cookie is not accepted on `/mcp`. The
Host header check that guards the API applies unchanged. The gateway's own `/mcp` gate
then checks `Origin`: when present it must be exactly `http://127.0.0.1:<port>` or
`http://localhost:<port>` of the receiving port, otherwise the request is rejected with
403 and the code `forbidden_origin`; an absent Origin is allowed. The SDK's
`TransportSecuritySettings` repeats a looser loopback Host/Origin check behind it. No new
tools are added: approving jobs stays a human action.

Each tool handler calls the gateway's own loopback API with the bearer credential from the
incoming request through a `GatewayClient` whose port and credential come from context variables,
so an HTTP answer is byte-identical to what the stdio server returns for the same call. The
session task inherits them from the opening request, and that port remains valid for
the gateway's lifetime. Blocking API routes and synchronous tools share AnyIO's default
worker capacity. The asynchronous `wait_job` and `wait_many` tools use a separate limiter that
takes its capacity from the general worker pool on first use in each event loop (40 slots with
AnyIO's defaults). Each invocation takes one token, including a multi-job wait; the server uses
one event watcher per requested job and no per-job thread. The limiter also covers the progress
lookup for compact single-job results. The wait and progress routes check authorization on the
event loop and share a dedicated worker slot for store reads, so they can finish while the general
pool is busy. Additional waits queue in arrival order and begin their gateway request when a slot
becomes available. A wait lasts 50 seconds by default, capped at 100; the cap applies to the
gateway wait after admission.

## Module map

| Module | Responsibility |
|---|---|
| `activity.py` | Signs of life of a silent harness: CPU time of the process tree and files changed in the working tree |
| `api.py` | FastAPI app: routes, token checks, host guard, lifespan wiring |
| `auth.py` | Token files, job credentials, dashboard session cookies, CSRF tokens |
| `autostart.py` | Per-user Windows Task Scheduler registration, hidden launcher validation and detached gateway startup at sign-in |
| `backup.py` | Consistent SQLite backups, target checks against the live database, retention of timestamped copies |
| `classifier.py` | facade re-exporting the classifier modules; tier resolution and dashboard snapshot |
| `classifier_backends.py` | systemone/ollama/openai backend clients, prompts and answer parsing |
| `classifier_eval.py` | offline evaluation and live-model unloading |
| `classifier_report.py` | classifier accuracy/latency report |
| `classifier_votes.py` | vote queue and flag coordination |
| `cli.py` | `agent-router` root app and the `advice`, `calibrate`, `purge`, `backup`, `export`, `usage`, `classifier`, `profile`, `report`, `plan`, `doctor`, `worktree` and `mcp` commands |
| `cli_common.py` | Helpers shared by the CLI command modules (config loading, gateway client, quoting) |
| `cli_gateway.py` | CLI commands `init`, `serve`, `restart`, `status`, `self-update` and `autostart` with their helpers |
| `cli_jobs.py` | CLI job commands: `run`, `wait`, `logs`, `result`, `rate`, `cancel`, `revert`, `jobs`, `approve`, `deny`, `unblock` |
| `client.py` | Minimal stdlib HTTP client used by the CLI |
| `clock.py` | Clock protocol (system/fake), UTC helpers, local-time formatting |
| `config.py` | TOML parsing and validation: `load_config`, config template, re-exports of the config model |
| `config_classifier.py` | Parsing of the `[classifier]` section: single-model form, `[[classifier.models]]`, endpoint address checks |
| `config_model.py` | Immutable configuration data model: tier/mode/spend literals, settings dataclasses, `Config`, `ConfigError` |
| `config_values.py` | Generic TOML value checks (keys, tables, scalars) used by the config parsers |
| `diagnostics.py` | Configuration and runtime-health findings shared by `doctor` and the dashboard |
| `dispatcher.py` | Job state machine: scheduling, attempts, fallback, blocks |
| `dispatcher_recovery.py` | Startup recovery: applies recorded outcomes, finishes interrupted attempts as emergencies, reaps orphan processes |
| `dispatcher_support.py` | Dispatcher helpers without dispatcher state: writer lock keys, output tails, route-choice snapshots |
| `events.py` | In-process event bus with per-subscriber threads |
| `export.py` | Redacted JSONL/CSV export of jobs, spend, observations |
| `health.py` | Health checks from recorded data (classifiers, usage sources, sinks, queue), status tracking for `health.changed` |
| `jobs.py` | Job/attempt/rating/vote data model, statuses and transitions |
| `jobstore.py` | SQLite storage for jobs, attempts, ratings, votes, blocks, spend |
| `ledger.py` | Window state from observations, counters, and spend |
| `lifecycle.py` | One `serve` process per gateway home: an OS lock on `serve.lock` |
| `liveness.py` | Liveness of a running harness: the idle limit on silent output and the hard time cap |
| `mcp_server.py` | MCP tools over stdio and HTTP (`/mcp`) for orchestrators; gateway client API, no admin actions |
| `optimizer.py` | Shadow cost optimizer: monthly quota shares, smoothed route success, exploration cap, report |
| `pacing.py` | Expected vs used usage, lag, reserve and block computation |
| `periods.py` | Window durations and boundary arithmetic |
| `plan_block.py` | Grammar and validator of the `## Classification` block of an issue: location of the block, vocabulary and signal checks behind `plan check` |
| `plugins.py` | Entry-point loading for harnesses, counters, storage, sinks |
| `policy.py` | Deterministic route filters and ordering |
| `prices.py` | Price-file parsing and token-based cost estimation |
| `progress.py` | Live state of a running attempt: bounded log-tail reads and the progress payload |
| `projects.py` | Project name and worktree label for the Jobs list and project filter |
| `registry.py` | Harness/counter specs, backend resolution, config validation |
| `renewal.py` | Anchored monthly/yearly renewal dates and persistent once-per-cycle warnings |
| `restart.py` | Old-PID wait and detached replacement process start for a drained gateway |
| `review_findings.py` | Opt-in review-block schema, typed findings, evidence status and counts |
| `route_report.py` | Route scorecard core: rows per route, tier and mode from jobs, attempts, ratings and config quality |
| `runner.py` | Child-process execution, log capture, timeouts, process-tree kill |
| `selfupdate.py` | Latest PyPI release check and `uv tool install` update for `self-update` and `server.auto_update` |
| `service.py` | Gateway composition: snapshot cache, waiters, background loops |
| `settings_store.py` | Atomic key-value flags over the `settings` table |
| `sinks.py` | Event sink protocol and the rotating JSONL sink |
| `sinks_webhook.py` | Webhook event sink: JSON or text POST with retries, env-only URL |
| `spend.py` | Spend records and attempt cost estimation |
| `statusline.py` | Claude Code status line script (posts rate limits to the gateway) |
| `task_profile.py` | Task profile schema, caller validation and bounded local brief resolution |
| `task_profile_extractor.py` | OpenAI-compatible profile extraction and local rules fallback |
| `task_profile_queue.py` | Independent asynchronous queues for profile extractors |
| `task_profile_report.py` | Work/skill/source aggregates and family-by-work outcomes |
| `store.py` | SQLite storage for observations and counter samples |
| `usage.py` | Usage source protocol and spec, mapping of source points to window observations, staleness rule (`is_stale`) |
| `usage_reader.py` | Scheduled and on-demand reads of usage sources into observations, per-pool read health |
| `web.py` | Dashboard pages and fragments |
| `winjob.py` | Windows job objects: every process an attempt starts stops with the attempt |
| `worktree.py` | Git snapshots, changed-file detection, path sanitizing, isolated worktree creation and removal |
| `adapters/base.py` | Adapter protocol, preamble, work-state footer parsing, outcome settling, limit hints |
| `adapters/{kimi,claude,opencode,codex,cline,zcode}.py` | Per-harness argv and output parsing |
| `collectors/claude_statusline.py` | Status-line JSON to observations |
| `collectors/claude_code_usage.py` | `claude-code` usage source: `/usage` of the Claude Code CLI |
| `collectors/codex_usage.py` | `codex` usage source: ChatGPT plan limits from the Codex CLI app-server |
| `collectors/kimi_code_usage.py` | `kimi-code` usage source: Kimi Code plan quotas from the CLI's local server |
| `collectors/opencode_go_usage.py` | `opencode-go` usage source: OpenCode Go usage endpoint |
| `collectors/opencode_stats.py` | `opencode stats` counter sampler |
| `collectors/response_shape.py` | Redacted logging of the shape of a malformed usage-source answer |
| `collectors/zai_coding_plan_usage.py` | `zai-coding-plan` usage source: 5-hour and weekly limits from the Z.AI usage API |

## Planned

- **Model-request path**: an OpenAI-compatible proxy and direct API providers. The config keys
  `[upstreams]` and route `kind = "api"` are reserved for it; until it exists the config is
  rejected if they are used.
- **Linux and macOS support**: the process, git, and CLI layers have POSIX branches and the test
  suite runs on Linux and macOS in CI (experimental, allowed to fail); the gateway has been run
  live only on Windows. Autostart is documented for Windows and for Linux with `systemd --user`.
