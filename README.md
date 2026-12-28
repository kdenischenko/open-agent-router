<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/banner-dark.svg">
  <img src="https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/banner-light.svg" alt="open-agent-router: route coding jobs across your AI subscriptions">
</picture>

**English** | [Русский](https://github.com/kdenischenko/open-agent-router/blob/main/README_RU.md)

# open-agent-router

**Hand coding-agent jobs to the AI subscriptions you already pay for — Claude Code, Kimi Code,
OpenCode, Codex, Cline, ZCode — and let a local gateway pick the one with the most limit left.**

[![PyPI](https://img.shields.io/pypi/v/open-agent-router.svg)](https://pypi.org/project/open-agent-router/)
[![CI](https://github.com/kdenischenko/open-agent-router/actions/workflows/ci.yml/badge.svg)](https://github.com/kdenischenko/open-agent-router/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/kdenischenko/open-agent-router/blob/main/LICENSE)
[![Python 3.14 or newer](https://img.shields.io/badge/python-3.14%2B-blue.svg)](https://www.python.org)
[![Windows | Linux | macOS (experimental)](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS%20(experimental)-blue.svg)](https://github.com/kdenischenko/open-agent-router#platforms)
[![Status: alpha](https://img.shields.io/badge/status-alpha-orange.svg)](https://github.com/kdenischenko/open-agent-router/blob/main/ROADMAP.md)

This is an early alpha (v0.9.0); interfaces and configuration may change.

## Why

You pay for several AI coding subscriptions, but each one has its own limits and pace.
You do not want a job to fail mid-run because a limit ran out, and you do not want to
spend a strong model on a task a cheap one handles fine. open-agent-router is a local
gateway that keeps your subscriptions busy without surprises:

- **Subscriptions do not sit idle.** The gateway tracks usage in every limit window and
  prefers the pool that is furthest behind its pace for the time left in the window. When one
  window is far behind its pace, its pool takes every job it can serve until it catches up.
  This is intended — the under-used subscription is spent first. Lower `priority` values win
  before pace is compared, while `weight` adjusts the pace score; both can be set on a route,
  backend or pool. Quality only breaks ties after priority, usage availability and pace score.
- **Limits do not surprise you.** A pool that reports a limit is blocked until its reset;
  on a usage limit and on an executor error the job moves to another route. A writing
  attempt that already changed files ends `partial` and is not retried.
- **Jobs go where they are cheap enough.** Each job gets a tier — `cheap`, `standard` or
  `strong` — and the gateway picks a route for that tier by priority and by how far each
  subscription is behind its pace; only when no route of that tier is free does the job run one
  tier up. An optional classifier — a local model or a cloud one — can assign the tier for you.

It is for you if you have two or more subscriptions to agentic coding CLIs (such as Claude Code,
Kimi Code, OpenCode, Codex, Cline or ZCode) and an orchestrator agent that delegates jobs to others.

![Terminal: agent-router advice ranks enabled OpenCode, Kimi Code, Codex and Claude Code routes by pace; agent-router status shows Claude Code, ChatGPT Plus and OpenCode Go windows filled automatically by scheduled usage sources and Kimi Code windows filled manually](https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/demo.svg)

## How is this different from LiteLLM, OpenRouter or switching by hand?

- **LiteLLM, OpenRouter and other API gateways** route single model requests using API keys,
  with usage billed per token. open-agent-router hands whole jobs — a prompt, a directory and
  a read or write mode — to the subscriptions you already pay for through their official CLIs,
  and never sees provider keys for those jobs: each CLI uses its own sign-in. Optional usage
  sources and remote classifiers read separately configured keys.
- **Switching by hand** means checking several usage pages and guessing which limit resets
  first. The gateway keeps track of every limit window and its pace, moves a job to another
  route when a limit is hit, and keeps strong models for the jobs that need them.
- **An agent's own model picker** stays inside one subscription. The gateway spreads jobs
  across subscriptions from different providers, and an orchestrator agent can use it through
  the CLI or the MCP server.

## Quick start

You need Python 3.14 or newer, [uv](https://docs.astral.sh/uv/), git, and at least one harness CLI
(Kimi Code, OpenCode, Codex, Cline, Claude Code or ZCode), installed and signed in.

```bash
uv tool install open-agent-router
agent-router init --allowed-root <directory>
agent-router serve
```

To run the latest `main` instead, install with `uv tool install git+https://github.com/kdenischenko/open-agent-router`. When
upgrading an existing installation, first follow
[Back up before upgrading](https://github.com/kdenischenko/open-agent-router/blob/main/docs/INSTALL.md#back-up-before-upgrading). If
`agent-router` is not found after the install, run `uv tool update-shell` and open a new
terminal. `serve` keeps running in its terminal; stop it with Ctrl+C.

With the gateway running, `agent-router advice --tier standard` shows which routes can take a
job. The pool summary shows each window's used share, elapsed share, gap to pace and reset time.
Check it before pinning a route or deciding to exclude pools, once before a batch and again during a
long batch. If a pinned pool is ahead of pace, prefer a model of the same tier from a pool behind pace
or keep the pin deliberately. The gateway accepts explicit route pins for manual selection and
rejects `exclude_pools` with `routing_override`. Use `status` for full window detail.

The `opencode-go` limits in the template are placeholders; replace them with your plan limits.

The `open-agent-router` package installs the `agent-router` command. `init` creates the
gateway home directory with `config.toml` and two tokens, adds `<directory>` to
`tasks.allowed_roots` (repeat `init --allowed-root` to allow more directories, also on an
existing config, then run `restart --drain` on a running gateway) and prints the next steps. Routes are enabled
for the harnesses `init` finds, including `claude-cli/sonnet`, except Cline, Codex and ZCode: set
`enabled = true` on `cline/glm-5.3`, a `codex/...` or a `zcode/...` route in `config.toml` to use them. Jobs run before you
calibrate the pools; record your real usage later with `agent-router calibrate`. Ready-made configs for typical setups are
in [`docs/examples/`](https://github.com/kdenischenko/open-agent-router/tree/main/docs/examples). Then submit a job from another terminal:

```bash
agent-router run --no-wait --cwd <directory> --mode read "Describe the structure of this repository"
agent-router approve <job-id>
agent-router wait <job-id>
```

`wait` exits 4 while the job is still running; run it again, or use `--timeout` to wait longer.
A job that needs approval returns at once with
`job awaits approval: agent-router approve <id> before <time>, then agent-router wait <id>`.
While a job runs, `agent-router logs <job-id>` shows the live output of the running attempt —
route, elapsed time, the last sign of life and the end of the attempt log — and `--follow`
keeps printing new lines until the job ends. The data comes from
`GET /api/v1/jobs/{id}/progress`.

### Request reasoning effort for one job

```bash
agent-router run --effort high --cwd <directory> "Review this repository"
```

The optional `effort` request field accepts `low`, `medium`, `high` and `max` on the CLI, the job
API and MCP `submit_job`. Without it, the invocation is unchanged. The gateway maps the common
value to the selected harness for that one run:

| Harness | What is sent | Common values |
|---|---|---|
| Codex | `-c model_reasoning_effort=<value>` | `low`, `medium`, `high`, `max` |
| Kimi Code | `KIMI_MODEL_THINKING_EFFORT=<value>` in the invocation environment | `low`, `medium`, `high`, `max` |
| OpenCode | `--model provider/model#variant` | A common value only when the model's own catalog lists that variant |
| Cline | `--thinking <value>` | `low`, `medium`, `high`; `max` becomes `xhigh` |
| Claude Code | `--effort <value>` | `low`, `medium`, `high`, `max` |
| ZCode | `reasoningLevel` in the per-run provider config | `low`, `high`, `max`; `medium` is not sent |

OpenCode's catalog is `~/.cache/opencode/models.json`. If it cannot be read or lists no requested
variant, OpenCode receives no new variant. ZCode `medium` is likewise not sent. The run continues
with the route or harness default, and the attempt records why. The job page, API record and export
carry both the requested and sent values; an export of a job without a request keeps reading the
route's `#effort` suffix. Only ZCode confirms the level in its output; for the other harnesses the
record proves what the gateway sent, not what the model used. Route choice and its `reason` do not
change.

### Isolate a write job in a worktree

```bash
agent-router run --mode write --worktree --cwd <repository> "Implement the feature"
```

The gateway creates `agent-router/<job-id>` from the caller's `HEAD` and runs in a separate
worktree under the gateway home, or under the absolute `tasks.worktree_dir` when configured.
The API field and MCP `submit_job` parameter are both `isolation="worktree"`. Isolated writes
to one repository can run in parallel while the caller's tree and `HEAD` stay unchanged. The
job result and dashboard page show the branch, worktree path and base commit.

A worktree is a fresh checkout: it has no caller changes, ignored files, `.venv` or other
virtual environment, or initialized submodule contents. Output stays uncommitted there.
`agent-router worktree remove JOB_ID` discards that output and removes the worktree but keeps
the branch; `--delete-branch` also deletes the branch. Repeating the command succeeds when the
branch is already gone. When retention is enabled, `purge` does the same for old terminal
jobs and keeps their branches. See
[docs/INSTALL.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/INSTALL.md#4-configure-configtoml) for configuration, cleanup retries,
Windows path limits and the `bad_isolation`, `isolation_requires_write` and
`worktree_unavailable` errors.

### Undo a write job

Every completed or partial write job saves a binary-safe patch for each attempt, including
tracked and untracked files. Capture uses a temporary index and stores new Git objects in the
job directory; it does not change your index, `HEAD` or refs. A patch is limited to **20 MiB per
attempt**. If capture fails or the patch is larger, the job keeps its original outcome and the
attempt records `patch_unavailable` as `capture_failed` or `patch_too_large`. Changed submodule
gitlinks are not revertible and record `capture_failed`.

```bash
agent-router revert <job-id> --dry-run
agent-router revert <job-id>
```

The dry run prints the intended paths without changing file bytes. The real command reverts
attempts newest-first and runs Git's reverse-apply check before writing. It refuses if a changed
file was subsequently edited, deleted or renamed, or if `HEAD` moved after the attempt. An attempt
that itself moved `HEAD` cannot be reverted: the command never resets `HEAD`, checks out commits
or updates your index. An isolated job is reverted inside its worktree; the caller's tree stays
unchanged. The command reads the SQLite store directly and is unavailable for plugin storage
backends.

Patches contain the full before-and-after file content, which can include secrets and other
sensitive data, under the gateway home's `jobs` directory. The existing `agent-router purge`
lifecycle removes them together with the job's prompts, results and logs.

![Terminal: a job on the opencode-cli/glm-5.3 route is submitted with run --no-wait, approved, awaited and rated; status then shows automatic Claude Code, ChatGPT Plus and OpenCode Go usage figures and manual Kimi Code figures](https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/cycle.svg)

Every route in the `init` template has `confirm = true`, so a job waits until you approve it
with `approve` or in the dashboard. Set `confirm = false` on a route to let its jobs start
right away. Without a decision the approval expires after `tasks.approval_timeout_s`
(default 600 s): the job ends as `declined` with error `approval_expired` and does not move
to another route.

A job is stopped when it exceeds `tasks.default_timeout_s` (default 14400 s, a hard cap), or
when the harness prints nothing to stdout or stderr for `tasks.idle_timeout_s` (default 600 s;
`0` disables the check). `--timeout` on `run`, or `route.timeout_s`, replaces the hard cap and
accepts 30 to 14400 seconds inclusive. The idle limit still applies. Claude Code emits JSON
events while it runs, so the idle limit applies to its jobs too.

In `GET /api/v1/jobs/{id}`, each attempt has `timeout_kind`: `idle` when the idle limit stopped
it, `hard` when the hard cap stopped it, and `null` for non-timeout and legacy attempts. Terminal
write jobs have a job-level `no_changes`: `true` when all attempts measurably left files and HEAD
unchanged, `false` when any attempt changed files or moved HEAD, and `null` when measurement is
unknown or no attempt was measured. Unknown measurements and surviving harness processes cannot
report `true`. Read-job results omit `no_changes`.

A job that completed also carries the agent's own `work_state`: `completed`, `needs_input`,
`incomplete` or `unverified`. `work_state_inputs` is the requested-input list reported with
`needs_input` or `incomplete`, and `work_state_provenance` says how the report arrived. The prompt
of every harness asks for this strict footer as the last non-empty line of the answer:

```text
AGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":["a decision on the output path"]}
```

The footer requires exactly `state` and `inputs`; `inputs` contains at most 16 non-empty strings
of at most 500 characters each. A footer report has provenance `footer_unverified`: it records
the agent's statement, not independent proof. `typed` is reserved for a typed channel of a
harness that can be verified; no built-in harness offers one, so it is not produced today. A
missing, misplaced or malformed report stores `work_state: unverified` with null provenance,
including on a write job; it is not a job error. The fields are recorded for jobs that completed:
a job with any other terminal status (`partial`, `failed`, `declined`, `cancelled`) has
`work_state: null` and an empty `work_state_inputs`, and so does a job that is not finished yet.
A structured review ends with its findings fence, so it reports `unverified`. The job page and
verbose MCP `job_result` show these fields. Work state never changes `status` or the CLI exit
codes, so a job can be `completed` while asking for input. Automatic optimizer labels do not
treat `needs_input` or `incomplete` as good; a manual `good` rating still overrides that default.

Kimi Code prints one JSON line per finished message, so it is silent while the model writes a
long answer or a subagent works. Codex is also silent while the model reasons, and ZCode while a
tool runs. For kimi, codex and zcode jobs the CPU time of the harness process tree and the files
changed in the working directory count as activity too, and a job that is stopped as idle says
which sign of life was seen last. The hard cap applies either way.

The dashboard header offers Light, System and Dark on every page, including login.
System follows your device and clears the preference. Light and Dark are saved in an
HTTP-only browser cookie for one year. Switching works without JavaScript.
Both themes require CSS `light-dark()` (Chrome 123, Firefox 120, Safari 17.5 or newer).
Older browsers use the light theme.

The full guide — harness sign-in, limit calibration, autostart on Windows and Linux, the web dashboard
and the delegation skills for orchestrators — is in [docs/INSTALL.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/INSTALL.md).

## Use from your agent

An orchestrator agent can work through the gateway in two ways. Claude Code, OpenCode, Kimi Code,
Cline, Codex and ZCode can all delegate jobs through it.

The first is the MCP server. Register it with your orchestrator, for example with
`claude mcp add agent-router -- agent-router mcp`: it exposes job operations as MCP
tools with output schemas, annotations, and both structured and text results. It
needs the running gateway. Setup for every supported harness is in
[docs/MCP.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/MCP.md).
The same tools are also served over HTTP at `http://127.0.0.1:<port>/mcp` (enabled by
default; `server.mcp_http = false` turns it off): HTTP clients share the one gateway
process, so after a reinstall or upgrade they only need a gateway restart, while stdio
clients must be restarted per harness.

The second way is a delegation skill: ready-made delegation instructions for
orchestrators live in [`integrations/`](https://github.com/kdenischenko/open-agent-router/tree/main/integrations): clone or download the
repository and copy the `agent-router-delegate` folder of your harness into its skills directory.

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/architecture-dark.svg">
  <img src="https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/architecture-light.svg" alt="Architecture: an orchestrator agent submits jobs through the agent-router CLI or the MCP server and you use the web dashboard; the gateway HTTP API checks tokens, the dispatcher gets a tier from the optional classifier (local or cloud models) and a route from the route policy, which ranks pools by pace urgency from the ledger; the runner starts a coding agent CLI in the job directory. Usage figures reach the ledger from manual calibration, the Claude Code status line, scheduled Claude Code /usage reads, scheduled Codex and Kimi Code usage reads, the OpenCode Go usage API, the opencode stats counter and the harness journal">
</picture>

You submit a job: a prompt, a directory, a mode and optional hints. The gateway estimates
the tier, checks the remaining limits and pace of every pool, picks a route, queues the
job and — for routes with `confirm = true` — waits until you approve it. It then runs the
coding agent CLI (the *harness*: `claude`, `codex`, `kimi`, `opencode`, `cline` or `zcode`) as a child process
in the job directory, records the spend and returns the result. See
[docs/DESIGN.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/DESIGN.md) for the full architecture.

### Where usage figures come from

The route choice is only as good as the usage it knows. Every window shows where its figure
came from (`figure:` in `agent-router status`, the pool card on the dashboard):

| Source | Pools | How it arrives |
|---|---|---|
| Manual calibration | any | `agent-router calibrate` or the dashboard's Calibrate page |
| Claude Code status line | Claude | the status line script posts rate limits to the gateway |
| OpenCode Go usage API | OpenCode Go | read every `[usage].interval` in `auto` mode, after a known fixed-window reset, or now with `agent-router usage refresh` |
| Claude Code `/usage` | Claude | the signed-in Claude Code CLI, read like the OpenCode Go usage API |
| Codex app-server | ChatGPT Plus | 5-hour and weekly limits read from the signed-in Codex CLI like the OpenCode Go usage API |
| Kimi Code local server | Kimi Code | 5-hour and monthly quotas read from the signed-in Kimi Code CLI like the OpenCode Go usage API |
| Z.AI usage API | Z.AI GLM Coding Plan | 5-hour and weekly limits read with a coding plan API key from a variable named by `api_key_env`, like the OpenCode Go usage API |
| `opencode stats` counter | `usd` pools | cumulative cost sampled from OpenCode |
| Harness journal | `usd` pools | cost each job reports or is estimated at, added on top of the last figure |

A usage source that fails or goes stale is shown as such in `status`, `doctor` and the
dashboard. When a fixed window's known reset passes, its figure stays attributed to the last
automatic reading or manual calibration; a note names the reset and says that a new reading is
pending. Setup is in [docs/INSTALL.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/INSTALL.md).

A pool can also carry its plan's billing renewal in `[pools.renewal]`: the first `renews_on`
date, a `monthly` or `yearly` period and `warn_before_days`. `agent-router status` shows the
next date, the days left and the warning state, plus the plan type when Codex reports one.
At the configured threshold the gateway publishes `pool.renewal_warning` once per renewal
cycle, including across restarts, so webhook sinks can notify you before the plan renews.
Renewal dates are manual configuration; quota window resets are not treated as billing dates,
and collectors do not call private billing APIs to discover them.

## Tier classifier

A job submitted without `--tier` can get its tier from a classifier model. It can be local —
a decision or chat model in [Ollama](https://ollama.com), or any OpenAI-compatible server
such as LM Studio — or a cloud provider over HTTPS with a key from an environment variable.
Several models can vote side by side: in `shadow` mode they only record votes, and
`agent-router classifier report` compares them with the tiers you confirm before you let one
of them decide. In `active` mode the vote sets the tier of a job submitted without `--tier`; a
job the vote is not sure about runs at `standard` and is marked for triage, and every job page
shows where its tier came from. Configuration examples, what the classifier receives and measured
results are in
[docs/CLASSIFIER.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/CLASSIFIER.md).

Independent of tier classification, the gateway records a shadow task profile (`work`, skill tags,
scope and a `code`, `interface`, `text`, `analysis` or `other` domain) and resolves bounded local
Markdown briefs. Local rules and optional parallel OpenAI-compatible extractors profile every job;
the domain comes only from a caller or extractor, with a configurable confidence floor. This is
observation data and never affects routing. See
[docs/TASK_PROFILE.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/TASK_PROFILE.md).

## Dashboard

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/dashboard-dark.png">
  <img src="https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/dashboard-light.png" alt="Dashboard Limits page with Settings navigation: a job awaiting approval, then pool cards showing automatic Claude Code /usage, ChatGPT Plus Codex and OpenCode Go figures read two minutes ago, manual Kimi Code figures, usage bars, pace badges, reset countdowns, data age, and 24-hour and seven-day spend charts">
</picture>

The gateway also serves a dashboard at `http://127.0.0.1:<port>/` (the port is
`server.port`, default 8787). Log in with the admin token: paste the contents of the
`admin.token` file whose path `init` prints. Automatic refreshes keep the last content after a
failed request and show **Updates paused** with **Retry**; an expired session shows **Signed out**
with a login link instead.

- **Limits** — jobs waiting for your approval come first, with Approve and Deny. Below them
  each pool shows one row per window, with week and month before 5h. On desktop, usage bars
  line up across pools for comparison. Each row shows the reset countdown and any available
  pace and forecast figures. **Refresh all pools** reads every eligible non-manual source.
  Click a pool or open **Window & spend** to refresh only that pool, check data age, source and
  warnings, or view 24-hour and seven-day spend charts and tables. The full limits table stays
  under a disclosure. **Where to send now** loads on opening and refreshes while open. Expand
  a tier for alternatives, exclusions and notes. Under **Settings → Routes**, the on-demand
  **Routes** scorecard covers the last 30 days by route, tier and mode: job and attempt outcomes,
  ratings, duration/token/cost medians and ranking.
- **Health** — every page shows the state of the gateway's own checks next to the navigation:
  a quiet **all ok**, or **Health: 1 fail · 2 warn** coloured by the worst status, linking to
  `/api/v1/health`. While any check is not ok a banner under the header lists the checks, worst
  first, with the reason, when the problem began and when the check last succeeded; it can be
  folded with a click.
- **Jobs** — each row links to the job by project, any linked Git worktree name and a one-line
  prompt preview. Linked worktrees appear under their repository in the project filter. The status
  sits beside the link and the job ID appears in the metadata below it.
  Filter by status, route, tier source (caller, vote, triage or fallback), caller or project,
  search by full job id or a prompt fragment, and sort by newest or oldest creation time or
  longest completed duration. The list shows 50 jobs per page.
  With a classifier configured, the page also shows how many of its hints matched the tier
  the caller chose and its vote health over the health window: a line while it works, and a panel
  with the error kinds and the last successful vote when its checks warn or fail.
  Selections apply immediately and typing applies after 300 ms. Clear the active filters above
  the results or use **Filter** to submit without JavaScript. Bookmark the URL to save a filtered
  view. Opening a job and following **Back to jobs** keeps the validated filters and page.
- **New job** — a form linked from the Jobs page: working directory, `read`/`write` mode, an optional
  tier (empty lets the gateway decide), the prompt and an optional timeout. It works without JavaScript,
  shows validation errors beside the fields while keeping your values, and on success redirects to the
  new job's page; a route with `confirm = true` still waits for approval before the job runs.
- **Job page** — refreshes itself while the job runs; shows the tier and where it came from
  (caller, vote, triage or fallback), attempt, token, cost and duration totals, a per-attempt
  timeline, the error, task domain with its source, confidence and reason, and the prompt, final
  text and per-attempt output in expandable blocks with copy buttons; lets you rate a finished job. An isolated write also
  shows its worktree path, branch and base commit. An unknown job id returns
  a 404 page with a **Back to jobs** link.
- **Calibrate** — record what your subscription page shows. Errors are shown per field and,
  with scripts on, the form previews the pace and the local reset time; after saving, the
  updated pool card is highlighted.
- **Settings** — a read-only view of pools and their windows, routes (including disabled ones),
  caller mappings, and configuration-related doctor findings with hints. Findings load once after
  the page. Environment variable names are shown, but never their values or any tokens.

<table>
  <tr>
    <td width="50%">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/jobs-dark.png">
        <img src="https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/jobs-light.png" alt="Job list with a Submit a job link, filters, one job awaiting approval and finished jobs on Claude Code, Codex, Kimi Code and OpenCode routes, with status badges, callers, creation times and durations">
      </picture>
    </td>
    <td width="50%">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/job-dark.png">
        <img src="https://raw.githubusercontent.com/kdenischenko/open-agent-router/main/docs/assets/job-light.png" alt="Completed Claude Code job on claude-cli/sonnet with its caller, mode and tier, rating form, attempt, token and duration totals, prompt, final text, changed files and attempt timeline">
      </picture>
    </td>
  </tr>
</table>

## Harnesses

A *harness* is the coding agent CLI that does the work. The gateway runs each one with the
sign-in you already made in it, so harness jobs need no provider keys. Optional usage sources
and remote classifiers read their own configured keys.

| Harness | CLI command | Spend source | Status |
|---|---|---|---|
| Kimi Code | `kimi` | journal | tested live on Windows |
| OpenCode | `opencode` | counter (`opencode stats`) | tested live on Windows |
| Cline | `cline` or `cline-cli` | journal | tested live on Windows |
| Claude Code | `claude` | journal | tested live on Windows |
| OpenAI Codex | `codex` | journal | tested live on Windows |
| ZCode | none on PATH: set `[backends.zcode] executable` to `ZCode.exe` | journal | tested live on Windows |

ZCode ships its CLI inside the desktop app, which puts no `zcode` command on PATH: point
`[backends.zcode] executable` at `ZCode.exe`, and sign in once through the CLI
itself — the sign-in made in the desktop app is not enough ([docs/INSTALL.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/INSTALL.md#11-zcode-zai-glm-coding-plan)).
Its routes run on the Z.AI GLM Coding Plan with the models `GLM-5.4`, `GLM-5.3` and
`GLM-5.3-Flash`, each at the reasoning level written after `$`: `GLM-5.4$high` is `GLM-5.4`
thinking hard, `$low` and `$max` are the other two levels.

## Platforms

Windows is supported and tested in CI and live. Linux and macOS are experimental:
the test suite runs on them in CI, but the gateway has not been run live there,
and autostart is documented for Windows and for Linux with `systemd --user`. Help wanted — see
[ROADMAP](https://github.com/kdenischenko/open-agent-router/blob/main/ROADMAP.md).

## Commands

All commands are `agent-router <command>`. Run `agent-router <command> --help` for every
option.

| Command | What it does |
|---|---|
| `init` | Create the gateway home, `config.toml`, tokens; `--allowed-root DIR` allows job dirs |
| `serve` | Run the gateway on `127.0.0.1` (`--port` overrides `server.port`); with `server.auto_update = true` it first installs the latest PyPI release ([back up first](https://github.com/kdenischenko/open-agent-router/blob/main/docs/INSTALL.md#back-up-before-upgrading)) and starts again on it |
| `restart --drain [--timeout SPAN]` | Pause new attempts, wait for running jobs, then start a replacement without cancelling work; on timeout resume the same gateway (admin token) |
| `self-update` | Install the latest PyPI release over a `uv tool install` of the gateway; [back up first](https://github.com/kdenischenko/open-agent-router/blob/main/docs/INSTALL.md#back-up-before-upgrading) |
| `autostart install\|status\|remove` | Manage the per-user Windows Task Scheduler task that starts `serve` at sign-in; `status` reports `installed`, `absent` or `stale` |
| `mcp` | Run an MCP server over stdio for orchestrator agents |
| `status` | Show pool usage, expected pace, lag, forecast at reset, period length and window resets in local time; configured plan renewals and Codex plan-type hints |
| `advice` | Show matching routes for a tier (and `--mode read` or `write`) and why the others are excluded: the gateway's own choice, the one an automatic job gets; `--review-of JOB_ID` shows the choice for a review of that job |
| `calibrate POOL WINDOW PERCENT` | Record the usage your subscription shows; `--resets-at` or `--resets-in 10d` sets the reset of a fixed window, a rolling window takes none (admin token) |
| `usage refresh [POOL]` | Read the usage sources now and record what they report; without a pool every pool with a source outside `manual` mode is read, and a pool read within the last 60 s is skipped; shows elapsed progress and waits up to 65 s per eligible pool, exiting `4` after a responsive follow-up if the read may still be running (admin token) |
| `unblock POOL` | Remove a pool block set after a limit hit (admin token) |
| `run [TEXT]` | Submit a job and wait up to 100 s; `--no-wait` prints the job id, `-` reads the prompt from stdin; `--mode write --worktree` runs in a new branch and isolated git worktree; without `--route` the gateway alone picks the route, `--route ROUTE` pins it (excluding pools or preferring routes is rejected with `routing_override`: pin a route instead), `--kind KIND` marks the job as `code`, `review`, `research` or `other`, `--structured-findings` opts a review into typed findings and evidence counts, `--work`, repeated `--skill`, `--scope` and `--domain` declare a shadow task profile without changing routing, `--review-of JOB` submits a review kept off the model and pool that wrote the code, `--request-id ID` makes a repeated submit return the existing job |
| `wait JOB_ID` | Wait for a job and print its result; retries for up to 10 s while the gateway restarts |
| `logs JOB_ID` | Print the live output of the running attempt (route, elapsed time, last sign of life, tail of the attempt log); `--follow` keeps printing new lines until the job ends |
| `result [JOB_ID]` | Print the status and result of a job without waiting. Use `--request-id ID` to look up an existing job by its submit key. `--verbose` includes all shadow profiles |
| `rate JOB_ID good\|bad\|partial` | Rate a finished job; the last rating wins, a `--note` is stored as hash and length only |
| `tier-labels` | List finished jobs with classifier votes and no confirmed tier, oldest first; filter with `--kind`, `--since`, `--until` and `--limit`, include labelled jobs with `--all`, or emit data with `--json` |
| `tier-label [JOB_ID ...]` | Confirm or correct tiers without setting an outcome: bare `tier-label` is interactive, `--tier TIER` labels the given ids, and `tier-label -` reads `id tier` pairs from stdin |
| `jobs` | List jobs with status, route, tier and creation time, optionally by `--status` and `--tier-source` (`needs_triage` lists the jobs that wait for triage) |
| `cancel JOB_ID` | Cancel a queued or running job |
| `revert JOB_ID` | Reverse a completed or partial write job after checking its saved after-state; `--dry-run` only prints intended paths; patches are capped at 20 MiB per attempt and later edits or `HEAD` movement are refused; requires SQLite storage |
| `worktree remove JOB_ID` | Remove a finished isolated job's worktree and uncommitted output while keeping its branch; `--delete-branch` also deletes the branch |
| `approve JOB_ID` / `deny JOB_ID` | Approve or deny a job that awaits confirmation (admin token) |
| `doctor` | Check config, store, harnesses and gateway; prints runtime health from recorded data (a classifier whose votes fail) with the time it began failing and a hint; warns when a route's `counter` spend is invisible: the pool counter cannot see its harness, or the pool has no counter; `--live` runs one read job per harness on routes without `confirm` |
| `export --since DATE` | Export jobs, attempts, ratings, classifier votes and usage as JSON Lines or CSV; texts are replaced by hash and length, CSV cells that a spreadsheet would read as a formula get a leading `'` |
| `purge` | Delete terminal jobs and old usage history under `storage.retention_days`, with job prompts, results, attempt logs, revert patches and isolated worktrees (including uncommitted output); isolated job branches and spend records are kept; `--dry-run` only reports the counts |
| `backup [PATH]` | Copy the gateway database consistently while it is being written; without a path writes `<home>/backups/agent-router-<UTC timestamp>.sqlite`, `--keep N` keeps the newest N timestamp-named backups in the target directory; see [Backup and restore](https://github.com/kdenischenko/open-agent-router/blob/main/docs/INSTALL.md#backup-and-restore) |
| `classifier report` | Show classifier votes, errors by cause and accuracy against ratings, also per true tier, job kind, prompt length and profile `work` and `scope`; `--compare-at TIME` puts two periods side by side; `--json` adds the tier matrix and latency |
| `classifier eval --models ID,...` | Replay past prompts through offline classifier models |
| `profile report` | Compare extractor agreement, errors and latency; show shadow work/skill/source distributions and model-family × work outcomes; good ratings exclude technical failures, cells with fewer than 5 jobs are marked; `--json` prints all aggregates |
| `report optimizer` | Compare recorded shadow cost choices, quota shares, substitutions and observed outcomes; `--json` prints aggregates |
| `report routes` | Scorecard with one row per route, tier and mode: job and attempt outcomes, rating shares, duration/token/cost medians (estimates marked `~`); rows with at least 5 jobs are ranked by good share, the rest are listed as unranked; `--since DATE` limits the window, `--json` prints the rows |
| `plan check FILE` | Check the `## Classification` block of an issue written for automatic routing and print its `tier`, `work`, `scope` and `ready`; a block that is missing, ambiguous, invalid, blocked or at a tier its signals do not allow exits `1` with its `plan_block_*` code, `--json` prints the plan or the error as JSON; the grammar is in [docs/TASK_PROFILE.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/TASK_PROFILE.md) |

After a lost submit response, run `agent-router result --request-id ID` to recover the job
without submitting work. If the submit specified a caller, add `--caller NAME` with that
same name. A key missing from that caller's namespace returns `not_found`.

SQLite keeps job history forever by default. To bound it, set `retention_days = 30` in `[storage]`,
then run `agent-router purge`. Age is measured from the job's finish time. Queued, running and
awaiting-approval jobs are never purged, and `serve` does not purge automatically. Purge also
removes leftover job directories from earlier failed removals or crashes. Old observations and
counter samples are removed under the same retention period; the newest observation and newest
usable reset for each pool window are kept, and samples remain for twice the longest configured
window duration. Check all counts first with `agent-router purge --dry-run`.
SQLite rejects misspelled options such as `retenton_days` when loading the configuration.

`doctor --statusline-snippet` prints the settings for the Claude Code status line, which reports
Claude usage to the gateway; see [docs/INSTALL.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/INSTALL.md).

A route without an explicit `spend` inherits the usage source of its harness. When that source is
`counter` and the counter of the route's pool cannot see the route's harness, the pool's `usd`
window never counts the route's spending; `doctor` warns about it and suggests `spend = "journal"`,
which records every job in the journal instead. A route that inherits `counter` on a pool with no
counter is invisible in the same way, and `doctor` warns about it too.

### Save read results to a file

```sh
agent-router run "Summarize the repository" --cwd ./repo --out notes.md
```

The gateway saves successful read results as UTF-8. Choose a relative path inside the job
directory with an existing parent directory. Use `--overwrite` to replace an existing file.
Jobs can run in parallel and the gateway publishes each completed file atomically.
The gateway accounts for its own publications when measuring overlapping attempts in a Git
working tree. If the gateway restarts mid-attempt, recovery can report a published result as a
working-tree change.
`run`, `wait` and `result` show the path, byte count and a short preview by default for
file results. Pass `--include-text` to print the full answer.

## Exit codes

Commands that call the gateway exit `5` when the gateway is unavailable or rejects the
token, `6` when the request is denied with HTTP 4xx (including a full queue), and `1` on
other errors. For `run`, `wait` and `result`, once the job state is known: `0` —
`completed`, `2` — `partial`, `3` — `failed`, `declined` or `cancelled`, `4` — the job is
not finished yet. `run --no-wait` exits `0` after a successful submit. `usage refresh` exits `4`
when its wait ends and a short follow-up shows that the gateway is responsive, but the read may
still be running; any read still in progress continues and its recorded result is visible through
`status` or a later refresh. Local errors
(configuration, store, reading the prompt, a malformed `--resets-at`) exit `1`; `doctor --live`
exits `1` unless every probe completes.

Common failures and their fixes are in [docs/TROUBLESHOOTING.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/TROUBLESHOOTING.md).
Known limitations of existing features are tracked in [docs/FEATURES.md](https://github.com/kdenischenko/open-agent-router/blob/main/docs/FEATURES.md).

## Environment variables

- `AGENT_ROUTER_HOME` — directory with `config.toml`, tokens and stores; defaults to the
  per-user `agent-router` configuration directory.
- `AGENT_ROUTER_URL` — gateway address for client commands and the Claude Code status line;
  defaults to `http://127.0.0.1:<server.port>` and must use `http` or `https`. Client commands
  report unsupported schemes or URL parsing errors as configuration errors (exit code `1`);
  the status line skips forwarding for these URLs and continues to render the limits.

## Adding a subscription or harness

1. **Pool.** Add a `[[pools]]` section with `[[pools.windows]]` for your plan:
   `unit = "percent"` for subscriptions that show a percentage, or `unit = "usd"` with
   `limit_usd` for subscriptions billed in dollars. Optional: `priority`, `weight` (a
   nudge in percentage points of the pace score,
   `100 * lag / max(1 - expected, 0.02) + weight`) and `price_file` —
   a TOML table
   `"<model>" = [input, output]` (USD per 1M tokens) used when the harness does not
   report a cost.
2. **Harness.** For a new CLI, write an adapter module like
   `src/agent_router/adapters/opencode.py` exposing `HARNESS = HarnessSpec(...)` (name,
   adapter, executable names, spend source `counter`/`journal`), register an entry point
   in the `agent_router.harnesses` group in `pyproject.toml`, then `uv sync`. Adapter
   tests use redacted output samples in `tests/fixtures/` and never run the real CLI. If
   the executable is not in PATH, set `[backends.<name>] executable`.
3. **Routes.** Add `[[routes]]` with `pool`, `backend`, `model`, `tiers`, `quality`,
   `modes`; start a new route with `enabled = false`.
4. **Models.** To share one model across pools, give its routes a common `model_key` and
   order the pools in `[models."<model_key>"] prefer = [...]`.
5. **Verify.** `agent-router doctor` shows the harness, its version and enabled routes;
   `agent-router doctor --live` runs one short job per harness (needs a non-empty
   `allowed_roots`); `agent-router status` shows pool usage.

## Security

agent-router is a local tool for a single user and **not a sandbox**: in `--mode write`
the harness starts with auto-approved tools and can change any file your user can touch.
The threat model and how to report a vulnerability are in
[SECURITY.md](https://github.com/kdenischenko/open-agent-router/blob/main/SECURITY.md).

The gateway replaces recognized credentials with `[redacted]` in error messages,
failure diagnostics and log tails before shortening those texts. Built-in signatures
cover common OpenAI, Anthropic, Google, Groq, Hugging Face, GitHub and AWS key formats,
JWTs, PEM private keys and authorization bearer headers. Opaque tokens outside a
recognized format and fragments cut off during log capture can remain visible. Prompts,
answers, working files and raw harness logs are outside this masking.

A `read_mode_files_changed` violation on a read-mode job means the working tree changed
while the job ran. If someone else wrote to the same repository in parallel, the
violation is attributed to the job even though the executor changed nothing.

## Subscriptions

Use only official ways to access the providers and follow their terms. You are
responsible for complying with them. The project is not affiliated with the providers
and does not bypass their restrictions.

## Contributing and roadmap

Contributions are welcome: open an issue before a large change, follow
[CONTRIBUTING.md](https://github.com/kdenischenko/open-agent-router/blob/main/CONTRIBUTING.md), and keep the gates green
(`uv run ruff check`, `uv run ruff format --check`, `uv run pytest -q`). Plans — Linux
and macOS support and an OpenAI-compatible proxy — are in
[ROADMAP.md](https://github.com/kdenischenko/open-agent-router/blob/main/ROADMAP.md).

## License

[MIT](https://github.com/kdenischenko/open-agent-router/blob/main/LICENSE).
