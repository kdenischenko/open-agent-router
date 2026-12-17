# Changelog

All notable changes are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Read jobs accept `result_path` (CLI: `--out`): the answer is written to that file atomically
  and `wait_job`, `job_result`, `GET /jobs/{id}` and the CLI return the path, the size
  (`result_size`) and the first lines (`result_head`); `include_text` returns the full text.
- Routes and pools accept `max_parallel` to cap the attempts that run at once on one route and
  across one pool. A route at its cap is left out with the reason code `at_capacity`, and a job
  with no other route stays queued until a slot frees. `status` prints the running count against
  the cap and the snapshot API adds `concurrency.routes` and `concurrency.pools` when a cap is
  configured.
- `advice` starts with a per-pool window summary (`used`, `expected`, `lag`, `resets_at`). HTTP
  and MCP return it as `pool_summary`; the CLI prints one line per pool above the routes.
- Every entry of `advice.chosen` and `advice.excluded` carries a stable reason `code` next to
  its display `reason`: pace codes for chosen routes and one code for each exclusion check. The
  status snapshot uses the same codes for an active pool closure (`block.code`) and an exhausted
  window (`windows[].code`).
- `GET /jobs/by-request-id`, `agent-router result --request-id` and the `request_id` parameter
  of the MCP `job_result` tool return the job stored under the `(caller, request_id)` key of a
  submit; the lookup submits nothing.
- The MCP tool `wait_many` and `POST /jobs/wait` wait until any of up to 50 jobs settles or
  awaits approval and return compact records of the jobs whose state the caller has not seen
  yet. `known` keeps unchanged jobs out of the answer, a call takes one wait slot whatever the
  number of jobs, and a file result returns its path, size and head without the text.
- A terminal write job carries `no_changes`: `true` when every attempt measurably left the files
  and HEAD unchanged, `false` when something changed, `null` when the tree was not measured. A
  timed-out attempt carries `timeout_kind`, `hard` or `idle`.
- Every attempt of a job runs with a random job-scoped bearer credential in
  `AGENT_ROUTER_JOB_TOKEN`. The CLI and the stdio MCP server prefer it, MCP over HTTP forwards
  it, and `POST /jobs` answers it with `422 nested_job`: a gateway job cannot submit a job.

### Changed

- The supported Python range starts at 3.14 (`requires-python` is `>=3.14`): CI and the release
  jobs run on 3.14, and the required Windows job runs the browser smoke suite with Chromium.
- The README and `docs/DESIGN.md` explain that a pool far behind its pace takes every eligible
  job until it catches up, and the order of the levers: `priority` is compared before pace,
  `weight` offsets the pace score, and `quality` only breaks ties.
- The installation guide documents a local OpenAI-compatible router as the classifier backend:
  a shadow-mode example, the strict JSON schema of the request and how a non-conforming server
  shows up in the recorded votes.

### Fixed

- A Windows reader that holds `serve.log` open no longer costs the oldest backups on rotation.
- The Jobs list groups the jobs of a linked Git worktree under their repository.
- An ended `wait_job` over Streamable HTTP frees its slot while the general worker pool is busy.
- Restart recovery no longer counts an absent harness process as a clean result. Launch
  containment is stored per attempt and checked during recovery: a descendant that cannot be
  confirmed is recorded with `orphan_process` and `changes_unknown`, and a write job that cannot
  be confirmed ends as partial. The store schema moves to version 14.
- The idle limit counts from the launch of the harness process: a slow launch no longer stops
  a harness as idle before it has done anything. The hard cap still starts before the launch.
- `usage refresh` waits up to 65 seconds per pool instead of the 5-second default of the
  client and no longer reports a slow read as `gateway unavailable`. `GatewayClient.post`
  takes a per-request timeout, and a read timeout raises `GatewayReadTimeout`.

### Security

- Credential-shaped strings (provider keys, JWTs, PEM private keys, bearer headers) are masked
  in error messages and log tails.

## [0.7.0] - 2026-12-14

### Added

- Usage source `zai-coding-plan`: the 5-hour and weekly limits of a Z.AI GLM Coding Plan
  read from the Z.AI usage API with a coding plan API key.
- Harness `zcode`: jobs run on the Z.AI GLM Coding Plan through the CLI core of the ZCode
  desktop app. `[backends.zcode] executable` points to `ZCode.exe`; the nine `zcode/...` routes
  of the template start disabled and name a model with its reasoning level (`GLM-5.4$high`).
  Jobs run under a profile of the gateway's own: read jobs in plan mode, write jobs in `yolo`
  mode. A run on another model than the route's fails instead of passing silently, and `doctor`
  warns when the sign-in of the ZCode CLI is missing.
- Adapters can declare `check_model`, `version_command` and `login_env` with `login_hint`;
  the dispatcher, `doctor` and `init` use them for a harness that needs more than
  `<exe> --version`.
- Caller `zcode` in `[callers]` and the delegation skill in `integrations/zcode/`.
- Opt-in `sandbox_write_roots` on Codex routes lets write jobs access the job's git directory
  and system temp directory.

### Changed

- Per-job and route timeouts now accept 30 to 14400 seconds inclusive.

### Fixed

- Configuration loading rejects unknown SQLite, JSONL and webhook options and suggests close
  matches. The reserved keys `api`, `proxy` and `upstream` have an error message of their own.
  A configuration that lists them under these built-ins no longer loads. The keys had no
  effect, so removing them changes nothing.
- Gateway startup and Uvicorn output now go to a size-rotated `serve.log` alongside console output.
- MCP compact job results list at most 20 changed files, with the full count in
  `changed_files_total`.
- MCP `wait_job` uses separate worker capacity so concurrent waits leave other tools and API routes responsive.
- MCP `submit_job` and `advice` identify known harnesses from `clientInfo`, so a conflicting
  `caller` argument no longer records or routes a Kimi Code job as another caller. Stateful
  HTTP sessions retain that identity after the legacy MCP initialize handshake.
- MCP `wait_job` defaults to 50 seconds so clients with a 60-second limit can receive the result.

## [0.6.0] - 2026-12-09

### Added

- Optional `[optimizer]` shadow decisions with monthly quota costs, smoothed route success and
  an exploration cap. `agent-router report optimizer` compares them with actual choices.
- Optional shadow task profiles declared through the HTTP API, MCP `submit_job`, and CLI
  `--work`/`--skill`/`--scope`. Referenced local Markdown briefs are bounded and resolved without
  leaving the job or repository root; only their status, count and hash go into schema 13, while
  the bounded text stays in the job directory. Local rules and optional parallel OpenAI-compatible extractors record independent profiles.
  Job JSON includes the recorded profile. `agent-router profile report` summarizes work, skills
  and sources, with separate good-rating and technical-failure shares per model family and work,
  marking cells with fewer than five jobs.
- `server.auto_update` (default `false`): before it starts, `serve` installs the latest PyPI
  release over a `uv tool install` and starts again on it. `agent-router self-update` does the
  same once.
- Health checks built from what the gateway already records, each `ok`, `warn` or `fail` with a
  reason, the start of the problem and the last success: per classifier (errors by kind over a
  window), per usage source, per event sink (deliveries), the job queue (a job queued too long)
  and the monitor itself. `GET /api/v1/health` returns them, `/healthz` adds `checks_failing`,
  and the MCP `status` tool adds the checks that are not ok.
- A `health.changed` event whenever a check changes status, recovery included, also across
  restarts; the webhook text format renders it as one line.
- A `[health]` section sets the classifier window, the minimum number of votes, the warning
  error rate and how often the background monitor runs.
- `agent-router doctor` prints the runtime health checks with hints, such as a cold Ollama model
  load that outlasts the vote timeout.
- The dashboard shows the health checks: a link in the header with the number of failing and
  warning checks, a banner with the details on every page while a check is not ok, and on the
  Jobs page the classifier's error rate by kind and its last successful vote.
- `docs/MCP.md` describes connecting Kimi Code to the `/mcp` HTTP endpoint.
- Each pace window carries a `forecast`: the used share at the reset if the period's average
  spend rate holds. `status` returns it with the period length `length_s`, `agent-router status`
  prints lag, forecast and the period, an `advice` choice reason ends with the forecast, and the
  dashboard shows it on the pool card and in the windows table next to the period.
- Observations record the period length of the provider's limit: Codex reports it with each
  meter, and the five-hour and weekly limits of the other sources and the Claude Code status
  line are five hours and seven days. The store schema moves to version 12.
- The `job.rated` and `classifier.voted` events carry the job id in `job` next to the existing
  `job_id`, like every other job event.

### Removed

- The `anchor` key of a window: a reset comes from the provider, never from a configured
  calendar. A configuration that still sets it fails with `unknown key`. The `anchored` field
  of a `status` window and the settings page's "Reset anchor" column are gone with it.

### Fixed

- A database written by a newer version is refused before anything in it changes: the store,
  the gateway and `export` fail with a message naming the database's schema version and the
  latest one this build supports, instead of reading and writing it as if it were compatible.
- `agent-router backup` refuses a target that is the live database or its `-wal`, `-shm` or
  `-journal` file, also through another spelling of the path, with `bad_backup_target` before
  writing anything; replacing the open database used to lose the gateway's later writes.
- A reset reported further ahead than one window, as after an early subscription renewal, is
  kept instead of dropped, both from usage sources and in manual calibration.
- Pace comes from the provider's facts only. A window's reset is the one its latest reading
  reports, never one reused from an older reading or moved forward by the configured duration;
  expected usage is the elapsed share of the provider's period that ends at that reset, and a
  monthly period runs from the previous reset a usage source reported to the current one. After
  an early renewal (used 71% → 0%, reset Dec 6 → Jan 6) expected usage, lag and forecast are 0
  instead of an urgency of about 16. A reset that has passed leaves the next one unknown until
  the next reading, and a window without a known period has no pace.
- Retention keeps the observations pace needs: the latest period length a usage source
  reported and the newest reading of the previous period.
- The calibration preview no longer shows an expected share derived from the calendar: the
  period comes from the provider's readings, and the Limits page shows it after saving.
- A repeated `request_id` replays only when the full request identity matches — prompt hash,
  normalized directory, mode, tier, kind, route, timeout, `review_of`, excluded pools as an
  unordered set and preferred routes as an ordered tuple; any difference is rejected with
  `request_id_conflict`.
- Automatic routing no longer takes caller constraints that change its choice. A job or an
  advice request with `exclude_pools` or `prefer_routes` (`--exclude-pool`, `--prefer-route`)
  is rejected with `422 routing_override` in the API, CLI, MCP and dashboard, with or without
  `route`: the gateway alone picks an automatic route, and a caller that wants a say pins
  `route` instead. Advice shows only the gateway's own choice, and its `preferred` field stays
  empty; the dashboard's job form no longer offers excluded pools. Jobs stored with these
  fields still load, and a queued one fails with `routing_override` instead of running on a
  narrowed choice.
- The `claude-code` usage source reads the session and weekly percentages from the `/usage`
  text when the CLI's structured report has no limit rows, instead of failing with
  `malformed_response`; such figures carry no reset times and a warning.
- The webhook sink builds its dashboard link from the job id in `job` or `job_id`, so
  `job.rated` and `classifier.voted` events get a link and a readable job line too.
- The attempt outcome type lists `gateway_restarted`, the outcome restart recovery sets on an
  attempt interrupted by a gateway restart.

## [0.5.0] - 2026-11-28

### Added

- The MCP tools are also served over Streamable HTTP at `/mcp` on the gateway's own
  server and port (loopback only, enabled by default): the same tool set and results as
  the stdio server, authenticated with the client bearer token, behind the API's Host
  check and an exact loopback `Origin` check. Set `server.mcp_http = false` to remove the
  endpoint.
- A `kimi-code` usage source reads the Kimi Code plan's 5-hour and monthly quotas from the local
  server of the signed-in Kimi Code CLI, so the pool no longer needs manual calibration.

## [0.4.0] - 2026-11-28

### Added

- A `codex` usage source reads the ChatGPT plan's 5-hour and weekly limits from the Codex CLI app-server.
- OpenAI Codex CLI harness with ChatGPT Plus pool, read/write sandbox modes and JSONL usage parsing.
- `agent-router purge` applies `storage.retention_days` to old observations and counter samples,
  reports their counts, keeps the newest observation and usable reset per pool window, and protects
  counter samples for twice the longest configured pool window duration.
- A built-in `webhook` event sink posts gateway events to an HTTP endpoint — `format = "json"`
  (default) sends the event payload, `format = "text"` a one-line message with a `Title` header
  (for example an ntfy topic) — with an optional `events` filter (all events when absent), a
  dashboard link from `base_url`, a positive `timeout_s` per attempt and one retry by default.
  The URL is a secret read only from the environment variable named by `url_env`, never stored in
  the config and never written to a log or an error; `doctor` warns when that variable is not set.
- Job submission is idempotent: an optional `request_id` (CLI `--request-id`, generated when
  omitted; an MCP `submit_job` parameter) is unique per caller in the job store. A repeated
  submit with the same key and the same prompt, working directory and mode returns the existing
  job with `200` instead of starting a second one (`201` for a new job), a conflicting reuse is
  rejected `422 request_id_conflict`, and a malformed id `422 bad_request_id`. The CLI and the
  MCP server retry a submit whose answer was lost up to twice with the same id. After `purge`
  the id is forgotten and starts a new job again.
- Provider content rejections (e.g. OpenCode's `security_audit_fail` behind
  `provider.invalid-request`) are reported by the adapter as `content_rejected`: a clean
  attempt fails a pinned job with code `content_rejected`, moves an unpinned job off all routes
  of the same model (the job is requeued and fails with `content_rejected` when no route is
  left), and no longer harms route health.
- Dashboard and API responses (including rejected-host and body-limit errors) carry security
  headers: `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer` and `X-Frame-Options: DENY`; static assets keep normal caching.
- `docs/INSTALL.md` describes autostart on Linux with a `systemd --user` unit.
- Job submission and advice accept `exclude_pools` (repeatable `--exclude-pool` in the CLI and
  pool selection in the dashboard) to keep routes on the requested subscriptions out of the choice.
- Job submission and advice accept `prefer_routes` (repeatable `--prefer-route` in the CLI and
  MCP): eligible preferred routes run first in the given order, and the gateway still falls
  back to the other routes, unlike `--route` which pins the job to one route.
- A route whose harness reports its model as unavailable (OpenCode's
  `provider.no-route: Model unavailable: <provider>/<model>`) is taken out of rotation after a
  single failure for `tasks.model_unavailable_cooldown_s` (default 1800 s, new config key);
  `advice` and the dashboard show `model unavailable, retry after <local time>`, a
  gateway-chosen job is retried on the next route, and a caller-pinned route fails without a
  retry.
- A usage read that stops returning a mapped field, or fails with `malformed_response`/`no_data`
  three times in a row, is surfaced as usage-source drift: the snapshot `usage` object gains
  `missing_fields` and `format_changed`, the reader publishes `usage.fields_missing` when the
  missing set changes, and the dashboard and `doctor` warn with the remediation
  (`update agent-router or switch the pool to mode = "manual" and calibrate`).
- The Limits page charts spend per pool over the last 24 hours and seven days from the journal,
  with USD or token units, estimate markers, accessible tables and responsive inline SVG.
- The dashboard's read-only Settings page shows pools, windows, routes, caller mappings and
  configuration-related doctor findings with hints, without exposing tokens or environment values.
- The dashboard has a New job page at `/jobs/new`, linked from the Jobs page: it submits a job
  with working directory, mode, optional tier (empty picks the gateway default), prompt and
  optional timeout. The form works without JavaScript, keeps the entered values next to per-field
  validation errors, redirects to the job page on success and leaves the normal approval flow
  untouched.
- Kimi Code jobs count the CPU time of the harness process tree and the files changed in the
  working directory as activity, so a harness that stays silent while it works is no longer
  stopped as idle. A job stopped as idle names the last sign of life it saw
  (`executor showed no progress for 600 s; last activity: files 640 s ago`).
- Live progress of a running attempt: `GET /api/v1/jobs/{id}/progress` returns the job status
  and, while an attempt runs, its route, elapsed time, the last sign of life, the time left
  before the idle and hard-cap limits and the redacted end of the attempt logs. The new CLI
  command `agent-router logs JOB_ID` prints it (`--follow` polls and prints only new lines until
  the job ends), the MCP server gains a `job_progress` tool and a `progress` summary inside a
  still-running `wait_job` result, and the dashboard job page shows the live output, refreshed
  with the page's own polling.
- `agent-router report routes [--since DATE] [--json]` prints a route scorecard with one row
  per route, tier and mode from jobs, attempts and ratings: job and attempt outcomes, rating
  shares, duration/token/cost medians; rows with at least 5 jobs are ranked by good share, rows
  below the minimum are listed separately as unranked, and rows for routes no longer in the
  config are marked.
- The main dashboard page gains a Routes section showing the same scorecard for the last
  30 days.
- `agent-router backup [PATH]` copies the gateway database with SQLite's online
  backup API, so the backup is consistent even while the gateway writes; without a
  path it writes `<home>/backups/agent-router-<UTC YYYYMMDD-HHMMSS>.sqlite`, and
  `--keep N` prunes older timestamp-named backups in the target directory after a
  successful backup, keeping the newest N and leaving unrelated files alone.
  Restore steps and scheduled-backup examples are in `docs/INSTALL.md`.
- `agent-router run --kind` and the MCP `submit_job` tool set the job kind (`code`, `review`,
  `research` or `other`); `--review-of` and `review_of` set `review`.

### Changed

- Job errors name a Windows NTSTATUS exit code, e.g. `exit code 3221226505 (0xC0000409
  STATUS_STACK_BUFFER_OVERRUN)`; unknown codes in the NTSTATUS range show their hex value.
- The README now says that a window far behind its pace makes its pool take every job it can
  serve until it catches up, and that `priority` and `weight` in the config change the order.
- The test suite runs without the harness CLIs installed, and the Ubuntu CI job verifies this;
  tests that genuinely need `git` declare that dependency.
- The MCP `list_jobs` tool returns compact job summaries by default; `verbose=true` returns the
  full job records.
- The installation guide documents the write-mode flags and outside-directory controls of each
  supported harness, including OpenCode's `external_directory` permission.
- The `claude-cli/sonnet` route is enabled by default when Claude Code is installed.
- Claude Code jobs use `stream-json`, so their output resets the idle timeout while the job runs.
  Write jobs use `bypassPermissions` instead of silently denying commands, and both modes load
  only project settings with strict MCP configuration instead of the user's Claude setup.

### Fixed

- `doctor` warns when OpenCode is older than 2.2.6: its `opencode run` rejects `--archived`, so
  every job on its routes failed with `executor_error` without an earlier hint.
- The job page attempt timeline formats each attempt's duration with units, like the job total
  duration, and shows a dash instead of an empty cell when an attempt has no cost.
- Approval cards on the Limits page keep Approve and Deny side by side in one responsive row.
- The result text of an OpenCode job keeps every answer that ended a turn, so a short follow-up
  after a background command no longer replaces the main answer.
- SystemOne classifier requests keep the Ollama model loaded for 30 minutes, matching Ollama chat
  requests.
- The New job page shows the Jobs disabled notice and omits the submit form when the job
  dispatcher is not running.
- Claude Code plan usage remains available when the CLI fails after a valid report; the warning is
  shown by `agent-router status`, `doctor` and the dashboard pool card.
- `agent-router purge` retries directory removals that failed during an earlier run and also
  sweeps orphaned `jobs/<job-id>/` directories older than the retention cutoff.
- `tasks.allowed_roots` and `tasks.denied_roots` entries must be non-empty absolute paths after
  `~` expansion, so `~/...` stays valid and portable while relative or empty entries are config
  errors. Harness routes without a non-empty `pool`, `backend` and `model` are also rejected.
- Kimi Code jobs record input and output tokens from the session logs, including subagent usage.
- Claude Code plan limits are detected from result errors and rejected rate-limit events, including
  the reset time. Input token usage now includes cache creation and cache reads.
- Fixed windows accept an optional `max_age` span (default: half the window duration, capped at
  72 h); an observation older than `max_age` — a manual calibration as much as a usage read —
  is reported as `no data: observation older than max age`, while a passed scheduled reset still
  yields a fresh zero-usage window.
- The MCP `rate_job` tool returns only the compact fields `id`, `status` and `rating` instead of
  the full job.

## [0.3.0] - 2026-11-22

### Changed

- Route choice ranks a pool by its urgency, `100 * lag / max(1 - expected, 0.02)`: a pool
  with an unspent allowance and a near reset now outranks a pool with a larger lag and more
  time left. `weight` is an offset on this score, which is twice the lag halfway through a
  window, so weights tuned for the old score may need doubling. Status and decision JSON
  gain an `urgency` field next to `lag`.

### Added

- Each release tag also creates a GitHub release with the changelog notes, the wheel and the
  source archive, and a signed build provenance attestation that `gh attestation verify` checks.
- `[usage]` and `[pools.usage]` config tables and the `agent_router.usage_sources` entry point
  group for sources that read a pool's usage from the vendor.
- `opencode-go` usage source: reads the OpenCode Go plan's rolling, weekly and monthly meters
  from the vendor usage endpoint; the API key comes from the environment variable named by
  `api_key_env` and is never stored or logged.
- `claude-code` usage source: reads the Claude plan's session and weekly figures from the
  `/usage` command of the signed-in Claude Code CLI, without calling the model or touching its
  credentials; `[pools.usage] executable` sets the CLI path, and `doctor` warns when the CLI is
  missing or not signed in.
- Usage sources are read every `[usage].interval` in `auto` mode and on demand with
  `agent-router usage refresh`, `POST /api/v1/usage/refresh` or the "Refresh limits" button;
  each read publishes `usage.read` or `usage.read_failed`.
- The snapshot reports where each window's figure comes from (`figure_source`) and the read
  health of a pool's usage source (`usage`); the dashboard, `agent-router status` and
  `agent-router doctor` show the source and warn when reads are stale or failing.

## [0.2.0] - 2026-11-21

### Added

- `storage.retention_days` and `agent-router purge`: delete terminal jobs older than the limit
  with their prompts, results and attempt logs; spend records are kept, `--dry-run` only
  reports the count.
- `doctor` warns about a route whose `counter` spend the pool cannot see — the pool counter does
  not list the route's harness, or the pool has no counter — and suggests `spend = "journal"`.

### Changed

- On Windows each attempt runs in its own job object: every process the harness starts stops
  with the attempt and with the gateway. When the job object cannot be used, the `taskkill`
  fallback applies.
- OpenCode jobs run with `opencode run --standalone`, so a stopped job does not keep running in
  the OpenCode background service.
- Client commands connect with a short timeout, so an unreachable gateway is reported at once.
- Job timeouts: `tasks.default_timeout_s` is now a hard cap (default 14400 s), and a job is
  stopped when the harness prints nothing to stdout or stderr for `tasks.idle_timeout_s`
  (default 600 s; `0` disables the check). An explicit job or route `timeout_s` replaces the
  hard cap, but the idle limit still applies. Claude Code prints its JSON only at the end, so
  its jobs get only the hard cap.

### Fixed

- Security: on filesystems that ignore case or Unicode normalization (the macOS default), a job
  directory spelled differently from a `tasks.denied_roots` entry was accepted, and one spelled
  differently from a `tasks.allowed_roots` entry was rejected. Roots are now also matched by the
  directory's identity on the volume, and write jobs in one repository spelled two ways no longer
  run at the same time.
- The gateway rejects a request body over the size limit with `413 body_too_large` before
  parsing it.
- `AGENT_ROUTER_URL` with a scheme other than `http` or `https` is a configuration error.
- A token with line breaks or characters outside latin-1 is reported as an error instead of a
  traceback.
- Classifier requests to loopback models no longer go through the environment proxy.
- A job whose directory is replaced by a link after intake fails with `cwd_changed` instead of
  running elsewhere.
- Log rotation recovers from flush, close and replace failures.
- CSV export: a text cell that starts with `=`, `+`, `-`, `@`, a tab or a carriage return now
  gets a leading `'`, so spreadsheet apps do not run it as a formula.

## [0.1.0] - 2026-11-21

Alpha for Windows.

- Job gateway: `agent-router run` sends a coding job to one of your AI coding subscriptions
  (OpenCode, Kimi Code, Cline, Claude Code) and returns the result.
- Routing by tier, priority and remaining limits, with pacing across usage windows.
- Usage tracking across limit windows, with manual calibration.
- Optional tier classification with local or cloud models.
- Web dashboard, Claude Code status line and JSONL/CSV export.
- Delegation skills for Claude Code, OpenCode, Kimi Code and Cline.
- MCP server for orchestrator agents to submit and track jobs.
- Guided setup with `agent-router init`, ready-made configs and calibration guidance.
- Installable from PyPI as `open-agent-router`; the command is `agent-router`.
- Experimental Linux and macOS support; Windows-only autostart.
- Troubleshooting guide for common gateway, harness, limit and approval failures.

[Unreleased]: https://github.com/kdenischenko/open-agent-router/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/kdenischenko/open-agent-router/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/kdenischenko/open-agent-router/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/kdenischenko/open-agent-router/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/kdenischenko/open-agent-router/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/kdenischenko/open-agent-router/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/kdenischenko/open-agent-router/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/kdenischenko/open-agent-router/releases/tag/v0.1.0
