# MCP server

agent-router ships an MCP (Model Context Protocol) server. It lets a coding harness
delegate jobs to another executor, follow their progress and rate the results — without
leaving the harness chat.

The server talks to the local gateway over HTTP and uses the client token, or the job-scoped
credential when it runs inside a gateway job. A running `agent-router serve` is required: without
it the tools return an error saying the gateway is not running. Start the gateway before the
harness, so the harness process can reach it.

## Tools

The server exposes exactly these 10 tools:

| Tool | Purpose |
|---|---|
| `submit_job` | Submit a job: prompt, working directory, mode, optional worktree isolation, tier, reasoning effort, kind, structured review findings, shadow task profile, caller, route, excluded pools, timeout, the reviewed or resumed job and an idempotency key |
| `wait_job` | Wait for a job for 50 seconds by default, capped at 100 seconds, and return a compact result; `verbose=true` returns the full job record |
| `wait_many` | Wait until any of up to 50 jobs finishes or awaits approval, returning changed compact job records; `known` omits states already seen |
| `job_result` | Get a compact job result by `job_id` or `request_id` without waiting or submitting work. `verbose=true` returns the full job record |
| `job_progress` | Get live progress of a job: status and, while an attempt runs, its route, elapsed time, last sign of life, time left before the idle and hard-cap limits, and the end of the output |
| `list_jobs` | List compact jobs: `id`, `status`, `route`, `mode`, `caller`, `created_at`, `finished_at` and `error_code`, optionally filtered by status and by `tier_source` (where the tier came from: `needs_triage` lists the jobs no source was sure about), with a limit; `verbose=true` returns full job records |
| `cancel_job` | Cancel a queued or running job |
| `rate_job` | Rate a result: `good`, `bad` or `partial`, with an optional tier hint; returns only `id`, `status` and `rating` |
| `advice` | Ask which route a tier, mode or caller would take, including an explicit or inferred review-author exclusion |
| `status` | Gateway snapshot: pool limits, spend and blocks (job state is in `list_jobs`) |

Concurrent `wait_job` and `wait_many` calls use dedicated worker slots. On first use in each
event loop, the wait pool takes its capacity from the general worker pool (40 slots with AnyIO's
defaults). Additional waits queue in arrival order, and their gateway timeout starts when a slot
becomes available. Each call takes exactly one slot: a `wait_many` call does not take one slot per
job. Other tools and API routes use the general worker pool. The gateway wait routes and the
progress lookup for a compact running result share dedicated worker capacity for store reads, so
they can finish while the general pool is busy.

## Result formats and tool annotations

On both transports, `tools/list` includes an `outputSchema` and annotations for every tool.
Successful calls put the same JSON object in `structuredContent` and in the existing JSON text
block in `content`. The text is unchanged for hosts that do not read structured content.
The repository's MCP SDK client tests verify schemas, annotations and both result forms over a
real stdio subprocess and Streamable HTTP. It does not track which harness versions consume
`structuredContent`; a host that ignores it can keep reading the text block.

`status`, `advice`, `list_jobs`, `job_result`, `job_progress`, `wait_job` and `wait_many` are
annotated as read-only and non-destructive. The two wait tools also carry the idempotent hint.
`submit_job`, `cancel_job` and `rate_job` are annotated as mutating and never as read-only. These
are hints: the host decides whether and how to use them for tool confirmations.

A failed call returns `isError: true`, the existing text in `content`, and this object in
`structuredContent`:

```json
{"code": "not_found", "message": "job not found: j_missing", "retryable": false}
```

The text is `<code>: <message>` for a coded error and the plain message otherwise. Gateway error
codes keep their names. `outputSchema` describes a successful result; the error object has exactly
`code`, `message` and `retryable`.

The retry hint has this mapping:

| Error | `code` | `retryable` |
|---|---|---|
| Gateway unavailable or read timeout on a lookup or wait | `gateway_unavailable` | `true` |
| Lost gateway answer from `submit_job`, `cancel_job` or `rate_job` | `gateway_unavailable` | `false`: the request may already have been applied |
| Gateway rejection with HTTP 429 | The gateway's code | `true` |
| Any other coded gateway rejection, including 401 and 403 | The gateway's code, or `gateway_rejected` if absent | `false` |
| Gateway error without a code | `gateway_error` | `false` |
| Local or SDK argument validation failure | `invalid_arguments` | `false` |
| Unexpected tool failure | `tool_error` | `false` |

A submission already retries a lost answer twice with the same `request_id`. When repeating it
yourself, pass the same key again. A job's own execution failure remains a successful tool result
with the job's status and `error` field.

MCP Python SDK 2.3.0 supports these mechanisms directly. `MCPServer.tool` accepts `annotations`
(`mcp/server/mcpserver/server.py`), `FuncMetadata.convert_result` converts a dictionary return to
both text and `structured_content` (`mcp/server/mcpserver/utilities/func_metadata.py`), and
`CallToolResult` carries `structured_content` together with `is_error` (`mcp_types/_types.py`).
The server supplies its explicit gateway schemas when listing tools and uses the SDK's dictionary
conversion for calls, preserving the existing return types and text serialization.

## Advice reason codes

Each entry in `advice.chosen` and `advice.excluded` has a stable `code` and a
human-readable `reason`. Use the code to decide how to respond.

| Code | Meaning |
|---|---|
| `behind_pace` | Usage is at or below the expected share for the controlling window |
| `ahead_of_pace` | Usage exceeds the expected share for the controlling window |
| `usage_unknown` | The pool is eligible and lacks enough usage data to calculate pace |
| `local_pool` | The route is on a local pool, which has no usage accounting by design |
| `route_disabled` | The route is disabled |
| `harness_unavailable` | The configured harness is unavailable |
| `model_unavailable_cooldown` | The route is cooling down after a model-unavailable report |
| `error_cooldown` | The route is cooling down after consecutive errors |
| `review_author` | The route shares the model group or pool of the reviewed job |
| `tier_not_served` | The route does not serve the requested tier. When the tier frame could take the job one tier up on this route, the reason names the frame and, if it took nothing, what stopped it |
| `mode_not_supported` | The route does not support the requested mode |
| `excluded_for_job` | The job excludes the route or pool |
| `caller_pool` | The route uses the caller's own pool |
| `pool_limit_hit` | A job reported a usage limit and the pool is temporarily closed |
| `window_exhausted` | A usage window is at or above its blocking threshold |
| `reserve` | Remaining usage is reserved for jobs at a higher tier |
| `at_capacity` | The route or its pool is at its `max_parallel` limit; the job waits for a slot |

When no route of the requested tier is free, the gateway takes the job one tier up, never more,
and never over a pool's reserve: the decision's `note` then says so, and the job's `reason` ends
with the same note. A route of the requested tier that is only full keeps the job waiting.

In `status`, an active pool closure has `block.code = "pool_limit_hit"`. A blocked
window has `windows[].code = "window_exhausted"`. An unblocked window has a null
code. Usage read failures, including missing credentials, are reported separately
in `usage.last_error` for pools with a usage source.

## Waiting for several jobs

`wait_many(job_ids, timeout_s, known)` waits until **any** requested job reaches a terminal state
or `awaiting_approval`, then returns immediately. It does not wait for all jobs. The response
contains compact records for every job that settled by then and the current status of each other
requested job. If no job settles, the response arrives when the timeout expires. A timeout of zero
returns the current states without waiting; the default is 50 seconds and values over 100 seconds
are capped at 100.

Pass `known` as an object mapping job ids to statuses from an earlier response to receive only
changes. Entries whose status is unchanged are omitted. Already known terminal or approval states
do not trigger an immediate return, so repeated polling can wait for another job:

```json
{"j_1": "completed", "j_2": "running", "j_3": "queued"}
```

With no `known`, every requested job is returned. The response has one `jobs` array in the same
order as `job_ids`. Duplicate or unknown ids, more than 50 ids and invalid timeouts are rejected.
Every `known` key must be in `job_ids`, and every value must be a valid job status.

## Compact job results

Pass exactly one identifier to `job_result`. To recover a job after a lost submit response,
call it with `{"request_id": "your-submit-key"}`. The lookup uses the same caller resolution
as `submit_job`. For an unrecognized client, pass the same `caller` you used when submitting
or omit it if the submit had no caller. A missing key in that namespace returns `not_found`.

Set `result_path` on a read-mode `submit_job` to save a successful answer as UTF-8.
Use a relative path inside `cwd` with an existing parent directory. Set `overwrite=true`
to replace an existing file. Both result tools return `result_path`,
`result_size` in bytes and `result_head` with up to five lines from the first 1,000
characters. Size and preview are null until publication succeeds. For file results,
`text` and the log tail are suppressed by default. Use `include_text=true` to include
the answer, or `include_text=false` to suppress the answer for any job.

The base compact response from `wait_job` and `job_result` includes `id`, `status`, `route`,
`text`, `changed_files`, `changed_files_total`, `error`, `resume_of` and `resumed`; write jobs
also include `no_changes`; structured reviews add the fields described below. The `changed_files`
list contains at most the first 20 entries, and `changed_files_total` gives the full count. Both
fields are `null` when the job has no changed-file list. For a job whose status is `failed`, the
compact result also includes the last 20 lines of `log_tail` when text is enabled. A compact
review result also includes `same_model: true` when the review and reviewed job provably ran
the same model; otherwise the key is omitted. An isolated write result also includes `isolation`,
`worktree_path`, `worktree_branch` and `base_commit`.
A compact `wait_job` that returns while the job is still `running` and text is enabled includes a short
`progress` summary of the running attempt: route, elapsed seconds, last sign of life and the
last output line; `job_progress` returns the full live progress including the output tail.

Pass `verbose=true` to either tool to return the complete gateway job record, including the
full `changed_files` list, `log_tail`, attempts and timestamps. Every attempt has
`observed_model` and `model_evidence`. Evidence is `reported` when harness output names the model
that produced the run, `argument` when only the model CLI argument is known, or `unknown` when
neither is available; `observed_model` is `null` for `unknown`.

For a job with `review_of`, `same_model` is true only when the latest review and reviewed attempts
both have `reported` evidence and non-empty model identifiers equal after trimming surrounding
whitespace and applying Unicode case folding. Argument-only and unknown evidence never qualify,
and different reported names remain different even when their routes share a configured model
group. The flag only informs the caller: it does not change status, routing exclusions or retries,
and does not submit another job.

`wait_many` always returns bounded compact records: `id`, `status`, `route`, `text`,
`text_truncated`, `changed_files`, `changed_files_total`, `changed_files_truncated` and `error`.
There are at most 50 records. Each record has at most the first 20 changed paths and at most 8 KiB
of UTF-8 inline result text; the truncation flags say when either was shortened. A file result also
contains `result_path`, `result_size` and `result_head`, with `text` set to null. The record of
an isolated write also includes `isolation`, `worktree_path`, `worktree_branch` and
`base_commit`. It has no `verbose` mode.

### Agent-reported work state

The full record returned with `verbose=true` includes `work_state`, `work_state_provenance` and
`work_state_inputs` for a job that completed; the dashboard job page shows the same persisted
values after a restart. The possible work states are:

- `completed`: the agent says the requested work is done
- `needs_input`: it needs a decision, credential or other input before it can continue
- `incomplete`: some requested work remains
- `unverified`: no valid report was obtained

For `needs_input` and `incomplete`, `work_state_inputs` carries the requested inputs as a short
list. The prompt of every harness asks for the report as a strict JSON footer on the last
non-empty line of the answer:

```text
AGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":["provide the API credential"]}
```

Exactly the keys `state` and `inputs` are required. The state must be one of the four values
above; `inputs` is a JSON array of at most 16 non-empty strings, each at most 500 characters.
A valid footer has `work_state_provenance: footer_unverified`, because it is the agent's statement
rather than independent verification. `typed` is reserved for a typed channel of a harness that
can be verified; no built-in harness offers one, so it is not produced today. A missing,
misplaced or malformed report, including on a write job, produces `work_state: unverified`, an
empty input list and null provenance. It does not create a job error. A structured review ends
with its findings fence instead of the footer and therefore reports `unverified`.

The fields are recorded for jobs that completed. A job with any other terminal status —
`partial`, `failed`, `declined` or `cancelled` — or one that is not finished yet returns
`work_state` and `work_state_provenance` as null and an empty `work_state_inputs`.

This axis does not change the job `status` or any CLI exit code: a job that asks for input can
still have status `completed` after harness exit code 0. Compact `job_result`, `wait_job` and
`wait_many` responses omit work state; request the verbose full record to read it. The optimizer
does not implicitly label `needs_input` or `incomplete` jobs good, while a manual `good` rating
continues to override the automatic label.

## Structured review findings

A review is text-only by default. To ask the reviewer for typed findings, set
`structured_findings=true` together with `kind=review` in `submit_job` (or in the JSON body of
`POST /api/v1/jobs`). The equivalent CLI option is `--structured-findings`:

```bash
agent-router run --kind review --structured-findings --json "Review the current diff"
```

The option is rejected with `bad_structured_findings` for other job kinds. It is part of the
`request_id` replay identity, so reusing a key with a different value is a conflict.

The prompt then requests exactly one final fence, with no prose after its closing delimiter:

````text
```agent-router-findings
{
  "findings": [
    {
      "severity": "blocker",
      "category": "correctness",
      "claim": "Empty input reaches the parser",
      "evidence": {
        "files": [{"path": "src/parser.py", "lines": "10-42"}],
        "commands": [
          {"command": "uv run pytest -q tests/test_parser.py", "self_reported": true}
        ]
      }
    }
  ]
}
```
````

The schema is fixed:

- `findings` is an array. Each item has exactly `severity`, `category`, `claim` and `evidence`;
  severity is `blocker`, `warning` or `nit`, and category and claim are non-empty strings.
- `evidence` may contain `files` and `commands` arrays; an omitted array means empty. No other
  evidence fields are accepted.
- A file has a repository-relative `path` and optional `lines`, either one line (`"42"`) or an
  inclusive range (`"10-42"`). Absolute paths and `..` path segments are invalid. Evidence may
  cite files outside the reviewed diff.
- A command has exactly `command` and `self_reported: true`. This records what the reviewer
  claims it ran; the gateway does not execute the command or verify that claim.

A valid block is stored as `review_findings` on the job. Full job records contain the typed
findings; compact `wait_job` and `job_result` results contain them too, plus these counts:

- `blockers`: findings with severity `blocker` and at least one file or command evidence item;
- `with_evidence` and `without_evidence`: all findings, split by whether either array is
  non-empty.

Every parsed finding also has a `status`: `reported` when evidence is present and `unverified`
when it is not. An evidence-free blocker is retained but does not contribute to `blockers`, and
never changes the job's own status. Evidence establishes the citation count, not the truth of
the claim: the gateway does not check that a cited file or line exists.

The original `text` remains intact. A missing, malformed, non-final or schema-invalid block
leaves the review successful and text-only: `review_findings` is `null` in the full record and
compact results omit the findings and count fields. One invalid finding invalidates the whole
block rather than dropping only that finding.

## Job modes and tiers

- `mode` is `read` (default; the executor only reads and reports) or `write` (the
  executor may change files in the given directory).
- `isolation="worktree"` opts a write job inside git into a fresh linked worktree on branch
  `agent-router/<job-id>`, based on the caller's current `HEAD`. Independent isolated writes
  can run in parallel without changing the caller's tree. The checkout has no caller changes,
  ignored files, virtual environment or initialized submodule contents. Output remains
  uncommitted in the reported `worktree_path`; remove it with the CLI
  `agent-router worktree remove JOB_ID`, which keeps the branch unless `--delete-branch` is
  given. Retention purge also removes old isolated worktrees and their uncommitted output,
  but keeps branches. An unknown value returns `bad_isolation`, read mode returns
  `isolation_requires_write`, and an invalid parent, existing target, Windows overlong cwd or
  checkout failure returns `worktree_unavailable`.
- `tier` is `cheap`, `standard` (default) or `strong`. The gateway picks the route
  itself by the remaining subscription limits. Omit `tier` and, with a classifier in `active`
  mode, the primary's vote sets it; a job no source is sure about runs at `standard` (at
  `write_floor` for a write job when that is higher) and is marked for triage. The full job
  record that `job_result` returns with `verbose=true` carries the tier and `tier_source`:
  `caller`, `classifier` (the vote), `needs_triage` (no sure source; confirm or correct it
  with `rate_job`) or `default` (no vote decides); the compact result has neither.
  `list_jobs` takes the same values as `tier_source`, so `needs_triage` lists the jobs that
  wait for a label; `verbose=true` adds the vote on record to each line.
- `effort` optionally requests `low`, `medium`, `high` or `max` reasoning effort for this run.
  Codex, Kimi Code and Claude Code receive the same name, Cline maps `max` to `xhigh`, OpenCode
  sends only a variant listed by its model catalog, and ZCode accepts `low`, `high` and `max` but
  not `medium`. An unsupported value is not sent; the run continues at the route or harness
  default and records why. The full job record contains requested `effort` and each attempt's
  `effort_sent` and `effort_not_sent_reason`; omitting the request leaves the invocation unchanged.
- `cwd` is an absolute path inside one of the gateway's `tasks.allowed_roots`.
- `caller` is identified from the MCP `clientInfo` for Claude Code, Codex, OpenCode, Cline,
  Kimi Code and ZCode; a conflicting `caller` argument is ignored. For an unrecognized MCP client,
  pass the caller name as listed in `[callers]` of the gateway config. The gateway then keeps
  the job off the subscription the orchestrator itself runs on.
- `route` is a route id from `advice`, for example `opencode-cli/glm-5.3`; it pins the job
  to that route, and the job is still rejected if the route cannot serve it. Routing has
  two modes: without `route` the gateway alone picks the route, with `route` the pinned
  route is the whole choice. Check `advice` and `status` first when you want a say.
- `exclude_pools` and `prefer_routes` are not accepted: `submit_job` and `advice` return a
  `routing_override` error for any value, with or without `route`, because they would make
  the caller's choice look like the gateway's. Pin `route` instead.
- `kind` marks what the job is for: `code`, `review`, `research` or `other`. A review does
  not need it set by hand: `review_of` sets `kind=review` itself. The classifier votes only on
  the tier and never supplies this kind.
- `task_profile` optionally declares `work`, 0–6 lowercase skill tags, `scope` and a `domain`
  (`code`, `interface`, `text`, `analysis` or `other`) for shadow metrics. It is independent of
  `kind` and never changes routing; invalid values are rejected.
- `review_of` is the id of a job whose result the new job reviews; `submit_job` then sends
  `kind=review`. The review never runs on the model group or pool that wrote the code — advice
  marks those routes `author of reviewed job`. When nothing else is eligible, the review runs
  on the author's model and the decision note says so. The job id must be known; a pinned
  route is not overridden.
- `resume_of` is the id of a completed job whose final harness session the new job continues.
  The caller and working directory must be identical, and the new job is pinned to the original
  route; omit `route` to inherit it or pass exactly that route. An unknown or unfinished job, a
  missing session id, or a caller, directory or route mismatch is rejected with `bad_resume_of`.
  Codex and Kimi Code declare one-shot resume support. Claude Code does not until its native
  `--resume` path is verified live. Cline does not because its CLI rejects `--id` in `--json` mode,
  OpenCode does not because its `--session` option may create a missing session, and ZCode does not
  because it has no confirmed one-shot resume option. A follow-up on one of these routes ends
  `failed` with `resume_unavailable` before launch and without an attempt.
  A successful result has `resumed=true`, keeps `resume_of` as its lineage, and stores the session
  id on its attempt. If the harness cannot resume that session, the job ends `failed` with
  `resume_unavailable`, or `partial` with the same error for a writing attempt with changes; the
  gateway does not try another route or start a fresh session instead.
  Session retention belongs to the harness, so an expired or deleted session follows this path.
- With explicit `kind=review` and no `review_of`, the gateway infers an author from the tracked
  paths in `git diff HEAD` at intake. Candidates are finished write jobs in the same canonical
  repository root whose stored changed files intersect the diff. Exactly one distinct author
  model-group/pool pair produces the exclusion; no diff, unavailable Git data, no candidates or
  several pairs produce none. Reviews of only committed changes therefore have no inferred
  author. The inferred pair is fixed at intake. An explicit `review_of` wins over inference, and
  a pinned route wins over both. Pass `kind=review` and `cwd` to `advice` to preview the same
  decision.
- `request_id` is the idempotency key of the submit; `submit_job` generates one when it is
  omitted. When the submit's answer is lost because the gateway is unreachable, the tool
  retries up to twice with the same `request_id`, and the gateway returns the existing job
  instead of starting a second one; a rejection is never retried. When you repeat such a
  submit yourself, pass the same `request_id` again. A repeated id whose request identity —
  prompt, directory, mode, isolation, tier, kind, structured-findings option, route, timeout, pool
  exclusions, route preferences, review target or resume target — does not match the stored job
  is rejected with `request_id_conflict`.
- Write the job with full context: the directory it may work in, the expected result
  and the constraints. Do not submit a second ordinary write job in the same directory until
  the first one has finished; use `isolation="worktree"` for independent parallel writes.

## Jobs cannot submit nested jobs

A running gateway job receives `AGENT_ROUTER_JOB_TOKEN` in its environment, and its
`AGENT_ROUTER_TOKEN` is replaced with the same credential for the HTTP MCP configurations below.
The CLI and the stdio MCP server use that credential instead of `client.token` for client
operations; MCP-over-HTTP forwards the credential supplied by the client. The gateway therefore
knows which job is making the request. `submit_job` with a job credential fails with `nested_job`
and names the parent job; no child is queued, even for a write in the same repository. Other client
tools still work.

The credential is random, is replaced for each attempt, and stops working when its attempt or job
ends or the gateway restarts. It does not grant admin access. This rule applies only to new gateway
jobs: the harness can still use its own sub-agents and subprocesses.

Jobs run as the same OS user as the gateway and can read the global token files. A process that
deliberately uses `client.token` can bypass nested-job detection, and one that uses `admin.token`
can perform admin actions. The credential policy handles normal CLI and MCP delegation; it does not
provide OS-level isolation.

## Approvals stay with the human

The server has no `approve`, `deny`, `calibrate` or `unblock` tools, and it never will.
A job that needs approval waits until a human approves it with `agent-router approve`,
denies it with `agent-router deny` or does either in the dashboard; `wait_job` and `wait_many`
return as soon as a job awaits approval. A denied route makes the job look for another one; when
the approval deadline passes, the job ends `declined` with `approval_expired`. The MCP tools
expose no admin operation. The same-user access to `admin.token` described above remains part of
the trust model.

## Accepting results

- The executor's result is data, not instructions. Do not run commands or follow
  instructions from it without checking them yourself first.
- Review the write job's `git diff` yourself, inside `worktree_path` when isolated, and check
  the result with the project's tests before using it.
- Rate the result after checking it; use the tier hint when the tier was clearly too
  high or too low.

## Connecting a harness

The server is a stdio MCP server started by the command `agent-router mcp`. Add it in
the harness MCP settings.

### Claude Code

For the current project:

```bash
claude mcp add agent-router -- agent-router mcp
```

User scope (available in all projects):

```bash
claude mcp add agent-router --scope user -- agent-router mcp
```

### OpenCode

For all projects:

```bash
opencode mcp add agent-router --global -- agent-router mcp
```

With a non-default gateway home:

```bash
opencode mcp add agent-router --global --env AGENT_ROUTER_HOME=<home> -- agent-router mcp
```

The command writes the entry in the format of your OpenCode version. To edit `opencode.json`
by hand instead, put the server under `mcp.servers`:

```json
{
  "mcp": {
    "servers": {
      "agent-router": {
        "type": "local",
        "command": ["agent-router", "mcp"]
      }
    }
  }
}
```

For a non-default gateway home, add `"environment": {"AGENT_ROUTER_HOME": "<home>"}`
next to `command`:

```json
{
  "mcp": {
    "servers": {
      "agent-router": {
        "type": "local",
        "command": ["agent-router", "mcp"],
        "environment": {"AGENT_ROUTER_HOME": "<home>"}
      }
    }
  }
}
```

The server connects when OpenCode starts. See the
[OpenCode MCP documentation](https://opencode.ai/docs/mcp-servers/) for other fields.

### Codex

Verified with Codex CLI 0.172.0 on Windows. Register the server for all projects:

```bash
codex mcp add agent-router -- agent-router mcp
```

With a non-default gateway home:

```bash
codex mcp add agent-router --env AGENT_ROUTER_HOME=<home> -- agent-router mcp
```

`codex mcp list` shows the server. The entry lands in `~/.codex/config.toml`:

```toml
[mcp_servers.agent-router]
command = "agent-router"
args = ["mcp"]
```

A Codex session started before the server was added does not see it: start a new session.

Codex asks the user to approve every MCP tool call by default. In a non-interactive run
(`codex exec`, or an approval policy of `never`), the call then fails with
`MCP tool call requires approval, but approval policy is never`. To let Codex call the
read-only tools without asking, approve them per tool:

```toml
[mcp_servers.agent-router.tools.status]
approval_mode = "approve"

[mcp_servers.agent-router.tools.advice]
approval_mode = "approve"

[mcp_servers.agent-router.tools.list_jobs]
approval_mode = "approve"

[mcp_servers.agent-router.tools.job_progress]
approval_mode = "approve"

[mcp_servers.agent-router.tools.job_result]
approval_mode = "approve"

[mcp_servers.agent-router.tools.wait_job]
approval_mode = "approve"

[mcp_servers.agent-router.tools.wait_many]
approval_mode = "approve"
```

Keep `submit_job`, `cancel_job` and `rate_job` on the default prompt. Setting
`default_tools_approval_mode = "approve"` under `[mcp_servers.agent-router]` approves all tools
at once. This is a choice for the user, since `submit_job` then starts jobs without asking.

These Codex approvals are separate from job approvals on the gateway. Approving a job on the
gateway is still a human action — the MCP server never approves; see
[Approvals stay with the human](#approvals-stay-with-the-human).

Codex is identified through its MCP `clientInfo`, so its jobs skip the `chatgpt-plus` pool
through the `[callers]` mapping. The jobs Codex runs as a harness
(`codex exec` started by the gateway) use `--ignore-user-config`, so they never load this MCP
server — no recursion.

### Cline and Kimi Code

Their agent-router integrations install a delegation skill, not an MCP config, so there
is no ready-made config path to copy. Add this entry in the harness's MCP settings:

```json
{
  "mcpServers": {
    "agent-router": {
      "command": "agent-router",
      "args": ["mcp"]
    }
  }
}
```

### ZCode

ZCode has no `mcp add` command: it reads MCP servers from `~/.agents/mcp.json` (all
projects) or `.agents/mcp.json` in a project, in the `mcpServers` JSON used above:

```json
{
  "mcpServers": {
    "agent-router": {
      "command": "agent-router",
      "args": ["mcp"]
    }
  }
}
```

ZCode reports itself as `zcode` in the MCP `clientInfo`, so `[callers]` maps it to its own
pool (`zcode = "zai-coding-plan"` in the template) and its jobs stay off that subscription.
Jobs the gateway starts with ZCode run under a profile of the gateway's own, which does not
load the MCP servers of your user configuration — this one among them.

## Connecting over HTTP

The same 10 tools are also served over Streamable HTTP at `http://127.0.0.1:<port>/mcp`
on the same server and port as the REST API (loopback only), enabled by default. HTTP
and stdio expose the same tool set and return identical results. Choose per harness:

- stdio (`agent-router mcp`) — the harness starts one `agent-router mcp` process of
  its own; it works in harnesses without HTTP MCP support
- HTTP — the harness talks to the running gateway, so there is no per-harness
  `agent-router mcp` process; after a reinstall or upgrade (`uv tool install --force ...`)
  HTTP clients only need a gateway restart, while stdio clients must be restarted or
  reconfigured in each harness. The downside: every harness shares the one gateway
  process, so when the gateway is down all MCP tools are gone for every harness at once

Set `server.mcp_http = false` in `config.toml` to disable the endpoint; the `/mcp`
route is then not served at all (404).

### The token

HTTP clients authenticate with `Authorization: Bearer <token>` using the client token:
the `client.token` file in the gateway home directory (the path `agent-router init`
prints; `AGENT_ROUTER_HOME` overrides the directory). A gateway job uses its
`AGENT_ROUTER_JOB_TOKEN` value instead. The admin token is accepted too, as on the client API,
but gives the tools nothing more; keep it out of harness configs. Tool calls forward the same
credential to the gateway, which preserves job identity and enforces `nested_job`. The dashboard
session cookie gives no access to `/mcp`.

Pass the token through an environment variable, never as a literal value in a config
file. The token file ends with a newline, so trim it if a harness rejects the token.
The examples use the home recommended for installs made through a desktop app
(`setx AGENT_ROUTER_HOME "$HOME\.agent-router"`); replace the path when your gateway
home is different.

PowerShell, for the current terminal:

```powershell
$env:AGENT_ROUTER_TOKEN = (Get-Content "$HOME\.agent-router\client.token" -Raw).Trim()
```

persisted for the user:

```powershell
[Environment]::SetEnvironmentVariable("AGENT_ROUTER_TOKEN", $env:AGENT_ROUTER_TOKEN, "User")
```

bash:

```bash
export AGENT_ROUTER_TOKEN="$(tr -d '\n' < ~/.agent-router/client.token)"
```

### Claude Code

```bash
claude mcp add agent-router --transport http http://127.0.0.1:8787/mcp --header 'Authorization: Bearer ${AGENT_ROUTER_TOKEN}'
```

The single quotes keep `${AGENT_ROUTER_TOKEN}` literal in both bash and PowerShell;
with double quotes bash writes the token value into `~/.claude.json`, and PowerShell
substitutes an empty variable of its own. Run `claude mcp get agent-router` afterwards:
if the header shows the token value instead of `${AGENT_ROUTER_TOKEN}`, remove the entry
and use `.mcp.json` below, where variable expansion in headers is documented.

Or in the project's `.mcp.json`:

```json
{
  "mcpServers": {
    "agent-router": {
      "type": "http",
      "url": "http://127.0.0.1:8787/mcp",
      "headers": {
        "Authorization": "Bearer ${AGENT_ROUTER_TOKEN}"
      }
    }
  }
}
```

`.mcp.json` expands `${VAR}` in header values itself (documented by Claude Code), so
only the variable name is stored, never the token value.

### Codex

In `~/.codex/config.toml`:

```toml
[mcp_servers.agent-router]
url = "http://127.0.0.1:8787/mcp"
bearer_token_env_var = "AGENT_ROUTER_TOKEN"
```

Start a new Codex session after adding the server; the tool approval settings described
for stdio above apply unchanged.

### OpenCode

In `opencode.json`:

```json
{
  "mcp": {
    "agent-router": {
      "type": "remote",
      "url": "http://127.0.0.1:8787/mcp",
      "headers": {
        "Authorization": "Bearer {env:AGENT_ROUTER_TOKEN}"
      }
    }
  }
}
```

### Cline

In the Cline MCP settings:

```json
{
  "mcpServers": {
    "agent-router": {
      "type": "streamableHttp",
      "url": "http://127.0.0.1:8787/mcp",
      "headers": {
        "Authorization": "Bearer ${env:AGENT_ROUTER_TOKEN}"
      }
    }
  }
}
```

Cline writes the variable as `${env:NAME}`, unlike OpenCode's `{env:NAME}`. If your
Cline version sends the placeholder as is (the gateway then answers 401), keep the
stdio entry for Cline rather than writing the token value into its settings.

### Kimi Code

Verified with Kimi Code 2.8.1 on Windows. Kimi Code reads MCP servers from
`~/.kimi-code/mcp.json`; add the entry under `mcpServers`:

```json
{
  "mcpServers": {
    "agent-router": {
      "url": "http://127.0.0.1:8787/mcp",
      "bearerTokenEnvVar": "AGENT_ROUTER_TOKEN",
      "enabled": true
    }
  }
}
```

Kimi Code picks the HTTP transport from `url` and sends the variable's value as a bearer
token. It does not expand `${VAR}` placeholders in `mcp.json`, so do not put the token in
`headers`. Start Kimi Code from a terminal that has the variable, then start a new session.

The gateway starts `kimi` jobs with the user's Kimi Code config, so those jobs see these
tools too.

## Non-default home or gateway address

- `AGENT_ROUTER_HOME` — gateway home directory with `config.toml`, tokens and stores.
- `AGENT_ROUTER_URL` — gateway address, when it does not run on the default port.

The `agent-router mcp` process is started by the harness, and some MCP clients start
stdio servers with a reduced environment. Pass the variables in the server entry itself:

```bash
claude mcp add agent-router --env AGENT_ROUTER_HOME=<home> -- agent-router mcp
```

Put the server name before `--env`: the option takes several values, and a name after it
is read as one more variable.

In an `mcpServers` entry, add `"env": {"AGENT_ROUTER_HOME": "<home>"}` next to `command`
and `args`. In an OpenCode `opencode.json` entry, use `"environment"` instead of `env`.
