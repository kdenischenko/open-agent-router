# Install agent-router from scratch

Follow this guide if you downloaded the repository and want to install the gateway. When you finish,
you will have a running gateway, verified harnesses, and the delegation skill in each orchestrator.
If you installed the released package with `uv tool install open-agent-router`, run
`uv tool update-shell` once if `agent-router` is not found, skip steps 1 and 2 and start at
step 3.
Windows is supported; the commands use PowerShell. Linux and macOS are experimental:
CI runs the tests on Linux and macOS as experimental jobs that may fail, but the gateway has not
been checked live there.

## 0. What you need first

- Python 3.14 or newer, [uv](https://docs.astral.sh/uv/), and git.
- At least one harness, installed and signed in using its own method:

| Harness | Executable | Authentication | Pool in config |
|---|---|---|---|
| Kimi Code | `kimi` | `kimi login` | `kimi-code` |
| OpenCode 2.2.6 or newer | `opencode` | `opencode auth login`, OpenCode Go provider | `opencode-go` |
| Cline CLI | `cline` or `cline-cli` | `cline auth <provider>` sets the provider (OpenCode Go here), key and model; see the [official Cline CLI documentation](https://docs.cline.bot/usage/cli-overview) | `opencode-go` |
| Claude Code | `claude` | Sign in with a subscription | `claude-pro` |
| OpenAI Codex 0.172.0 or newer | `codex` | `codex login` with a ChatGPT plan | `chatgpt-plus` |
| ZCode desktop 4.2.0 or newer (CLI core 0.18.4 or newer) | none in PATH: set `[backends.zcode] executable` to `ZCode.exe` | Sign in once through the CLI itself; see [ZCode](#11-zcode-zai-glm-coding-plan) | `zai-coding-plan` |

Install Codex with `npm i -g @openai/codex`, then run `codex login` and choose ChatGPT sign-in.

Check that each command responds to `--version`. ZCode has no command in PATH: `agent-router
doctor` reads its version from the CLI core next to `ZCode.exe`. Harness jobs need no provider keys in the
gateway: it starts harnesses, and they access models using their own authentication. Optional
usage sources and remote classifiers read their own keys from configured environment variables.

## 1. Download and build

```powershell
git clone https://github.com/kdenischenko/open-agent-router.git agent-router
cd agent-router
uv sync
```

## 2. Add the `agent-router` command to PATH

Delegation skills call `agent-router` by name, so the command must be in PATH, not only in `.venv`.
The package is named `open-agent-router` and `uv tool list` shows it under that name, while the
command is `agent-router`.

```powershell
uv tool install --editable .
agent-router --help
```

To install with dependency versions pinned to `uv.lock`, export them as constraints first:

```powershell
uv export --no-hashes --no-dev --no-emit-project -o constraints.txt
uv tool install --constraints constraints.txt <source>
```

Use `.` as `<source>` to install the cloned repository, or `open-agent-router` to install the
released version from PyPI. The `--editable` option makes `git pull`
update the installed version immediately; [back up before upgrading](#back-up-before-upgrading)
first. If `agent-router` is not found, run `uv tool update-shell`
and open a new terminal. `agent-router <command> --help` describes a command and its options; the
“Commands” section in [README](../README.md) has examples.

### Back up before upgrading

1. Back up the built-in SQLite store:

   ```powershell
   agent-router backup
   ```

   The backup contains only the database: job history, ratings, classifier votes, calibrations
   and the spend ledger. See [Backup and restore](#backup-and-restore) for the destination and
   backup options.

   Upgrading from 0.8.x to 0.9.0 migrates the job store to schema 19 on its first start. After
   that, a 0.8 build cannot open the store; keep the backup from step 1 to return to 0.8.
   The per-job reasoning effort update migrates schema 19 to 20. The task domain update migrates
   schema 20 to 21 by adding nullable domain, domain-source, domain-confidence and domain-reason
   columns to task profiles; existing rows read as a missing domain. The route-health query update
   migrates schema 21 to 22 by indexing attempts by route, outcome and finish time. A build that
   supports only schema 19, 20 or 21 cannot open the upgraded store; restore the backup from step 1
   to downgrade.

2. Copy the files that the backup does not contain to a separate location: `config.toml`, any
   `prices-*.toml` files, `client.token`, `admin.token`, and any `jobs/<job-id>/` directories,
   isolated job worktrees, `serve.log` or rotated gateway logs that you need. Keep the token
   copies private.

3. Upgrade or reinstall with the same source you installed from:

   ```powershell
   uv tool install --force open-agent-router
   ```

   Restart `agent-router serve`: a running gateway keeps the old code until restarted. Harnesses
   that connect to the MCP server over HTTP at `/mcp` pick up the new version with the gateway
   restart alone; a stdio client keeps one `agent-router mcp` process per harness, and each
   harness must be restarted or reconfigured. Both transports are described in [MCP.md](MCP.md).

To use `agent-router self-update` instead, complete steps 1 and 2, then run:

```powershell
agent-router self-update
```

On Windows stop the gateway first, or the running process keeps the file locked. The command
installs the latest PyPI release without starting the gateway.

**Update automatically from PyPI.** Complete steps 1 and 2 before enabling automatic updates,
and use [scheduled backups](#backup-and-restore) for later upgrades. With
`server.auto_update = true` in `config.toml` (default `false`), `serve` asks PyPI for the latest
release before it starts. If a newer release exists, it runs
`uv tool install open-agent-router==<version>` and starts `serve` again with the same arguments
on the new version. On Windows `agent-router.exe` is locked while it runs, so a detached
PowerShell waits for the gateway to exit, appends the installation output to `serve.log`, and
starts the gateway again. The restarted gateway resumes rotation. A failed check (no network,
`uv` not on PATH, an install that is not a uv tool or a development build) prints
`auto-update skipped: <reason>` and the gateway starts on the installed version; a failed install
starts it on the installed version too. The update replaces an install from a local directory
with the PyPI release.

A new version may migrate the database to a newer schema on its first start. See
[Downgrade](#downgrade) before replacing the older version.

## 3. Create the config and tokens

```powershell
agent-router init --allowed-root C:/work/projects
```

Install and sign in to at least one harness CLI (Kimi Code, OpenCode, Codex, Cline, Claude Code
or ZCode) before running `init`. The `opencode-go` limits in the template are placeholders; replace them
with your plan limits. After `agent-router serve`, run `agent-router advice --tier standard` to
see which routes can take a job. `agent-router wait <job-id>` exits 4 while the job is still
running; run it again or use `--timeout`.

Pass `--allowed-root` for every directory the gateway may run jobs in. It is added to
`tasks.allowed_roots` in `config.toml`: on the first run `init` creates the file from the
template, on later runs it updates the existing config — nothing is overwritten. A running
gateway reads `config.toml` only at start, so run `agent-router restart --drain` after adding a root. Without the
option, an empty `allowed_roots` denies all jobs and `init` prints the command with your
current directory. Ready-made configs for typical setups are in [`docs/examples/`](examples/). To use one,
run `agent-router init` once, copy the example over the `config.toml` at the path printed by
`init`, and adjust its limits. Then run `agent-router init --allowed-root <dir>` again for each
of your directories: an example starts with an empty `allowed_roots`.

The command prints the gateway home directory (on Windows,
`%LOCALAPPDATA%\agent-router\agent-router`), the path to `config.toml`, the paths to two tokens, the
harnesses it found in PATH or in `[backends]`, hints about routes and limits to fix, and the next
steps with the dashboard address. The commands for a first job appear once a route that takes
read jobs is enabled and a directory is allowed. If `config.toml` is invalid, `init` prints the error and exits
with code 1.
Tokens are not printed, and CLI commands read them automatically. The dashboard asks for the
admin token once: paste the contents of `admin.token`, for example the output of
`Get-Content <path to admin.token>`. Do not publish the tokens.

Set `AGENT_ROUTER_HOME` to use a different gateway home directory. This is useful for a trial
installation alongside your working one. In that case, set a different `server.port` in its config
and set the same variable in every terminal where you run `agent-router`.

## 4. Configure `config.toml`

Open the file whose path was printed by `init`. At minimum, configure the following:

1. **Job directories.** An empty `allowed_roots` denies all jobs. Instead of editing the file,
   `agent-router init --allowed-root C:/work/projects` adds a directory — also to an existing
   config:

   ```toml
   [tasks]
   allowed_roots = ["C:/work/projects"]
   denied_roots = ["C:/work/projects/secret-repo"]
   ```

   Each entry must be a non-empty absolute path after `~` expansion: `~/work` is valid
   and portable, while a relative or empty entry is a config error. The lists themselves
   may stay empty.

   **Worktree isolation (optional).** A write job inside a git repository can run in its own
   checkout, independently of other isolated writes to the same repository:

   ```bash
   agent-router run --mode write --worktree --cwd C:/work/projects/repo "Implement the feature"
   ```

   The HTTP API accepts the same opt-in as `"isolation": "worktree"`; the MCP `submit_job`
   tool takes `isolation="worktree"`. At intake the gateway resolves the current `HEAD`,
   creates branch `agent-router/<job-id>` and a worktree under `<gateway home>/worktrees`,
   and maps a nested job `cwd` to the same relative directory there, created empty when it is
   untracked or ignored. Set an absolute `tasks.worktree_dir` to choose another parent:

   ```toml
   [tasks]
   worktree_dir = "C:/agent-router-worktrees"
   ```

   The parent must be outside the caller's repository, including when the default gateway
   home would put it there. The target directory and branch must not already exist. On
   Windows, a job `cwd` longer than 259 characters in the worktree is rejected because a
   process cannot use it as its current directory.

   The checkout contains `HEAD`, not the caller's uncommitted changes. Ignored files,
   virtual environments such as `.venv`, and initialized submodule contents are not copied
   or linked; install or recreate whatever the task needs inside the worktree. For a project
   managed with uv, the first `uv run` creates a fresh `.venv` and installs its dependencies
   there. Snapshots, changed files and violations are measured there, and the caller's tree
   and `HEAD` stay untouched. The result and dashboard job page report `worktree_path`,
   `worktree_branch` and `base_commit`. The gateway leaves all output uncommitted in the
   worktree.

   Remove a finished job's checkout with `agent-router worktree remove JOB_ID`. This
   discards its uncommitted output and keeps the branch; add `--delete-branch` to delete
   the branch too. Repeating the command succeeds when the branch is already gone. Retention
   cleanup also discards the worktree and its uncommitted output, but only for terminal jobs
   old enough to be purged when `storage.retention_days` is set; it keeps the branch. A failed
   removal retains the job row so a later `worktree remove` or `purge` can retry.

   An unknown isolation value is rejected with `bad_isolation`, isolation on a read job with
   `isolation_requires_write`, and a directory, branch, path-length or git checkout failure
   with `worktree_unavailable`. As with any write job, a directory outside git is rejected
   with `not_a_git_repo`, and a missing one with `cwd_not_allowed` before any worktree is made.

2. **Routes.** `init` leaves active only the `[[routes]]` whose harness it found in PATH; the
   others are commented out. Uncomment a route after you install its harness, and set
   `enabled = true` on the routes you want to use (`cline/glm-5.3`, the four `codex/...` routes and
   the nine `zcode/...` routes
   start disabled, while `claude-cli/sonnet` starts enabled). Write the route model as the harness
   understands it: `kimi-code/k3.1-pro` for Kimi, `opencode-go/<model>` for OpenCode and Cline,
   `gpt-6-luna`, `gpt-6.2-sol`, `gpt-6.1-terra` or `gpt-6.3-astra` for Codex, and
   `GLM-5.4$high` for ZCode (model and reasoning level). Every route that allows `write` has
   `confirm = true`: its jobs wait for `agent-router approve`. Turn it off per route once you trust
   the setup; see [SECURITY](../SECURITY.md). Every harness route needs a non-empty `pool`,
   `backend` and `model`; a route with any of them missing or empty is a config error.
   The default-off option `sandbox_write_roots = true` grants Codex write jobs access to the
   job's git directory (if present) and system temp directory, with no effect on read jobs or
   other backends.

3. **Harness not in PATH.** Specify the path explicitly:

   ```toml
   [backends.claude]
   executable = "C:/Users/<you>/AppData/Roaming/npm/claude.cmd"
   ```

   ZCode always needs this, because its CLI is part of the desktop app:
   `[backends.zcode] executable = "C:/Program Files/ZCode/ZCode.exe"`.

4. **Limits.** The `[[pools.windows]]` windows in the template are examples. Every
   `limit_usd = 10  # set your plan limit` is a placeholder: replace it with the limit of your
   `opencode-go` plan. Leave any extra pools in place: they are not used without routes. A fixed
   window may set `max_age = "2h30m"` — a span like `75m`, `3h` or `2d`. A calibration or usage
   read older than `max_age` is shown as `no data: observation older than max age` until a newer
   one replaces it; when `max_age` is absent, half the window duration applies, capped at 72 h
   (`5h` → `2h30m`, `7d` → `72h`, `1mo` → `72h`).

5. **Prices for Cline.** Cline does not report job costs, so without a price table its spending is
   not counted toward the `opencode-go` limit share. Create `prices-opencode-go.toml` next to
   `config.toml` (USD per 1 million tokens, `[input, output]`; get prices from your provider).
   Replace the zeros with your actual prices:

   ```toml
   "glm-5.3" = [0.0, 0.0]  # put your prices per 1M tokens: [input, output]
   "glm-5.3-flash" = [0.0, 0.0]  # put your prices per 1M tokens: [input, output]
   ```

   The key is the model name without the provider prefix and the `#effort` suffix
   (`opencode-go/glm-5.3#high` → `glm-5.3`); if it is missing, the route's `model_key` is tried.

   Go has one shared limit, but models consume it at different rates (price / model monthly limit).
   `price_file` contains raw provider prices, while model weights are set in the pool:
   `limit_base_usd` is the base (the model limit used to calculate the windows), and monthly limits
   are set in `[pools.model_limits]` by `model_key`. `model_limits_date` records when the limits were
   checked against the console. `doctor` shows its age and models without a limit.

   Add these keys to the existing `opencode-go` pool in `config.toml`; a second `[[pools]]` block
   with the same id fails with a duplicate id error. Put `[pools.model_limits]` after the pool's
   windows:

   ```toml
   [[pools]]
   id = "opencode-go"
   price_file = "prices-opencode-go.toml"
   limit_base_usd = 180
   model_limits_date = "2026-11-16"
   # the other keys and [[pools.windows]] of the pool stay as they are

   [pools.model_limits]
   "glm-5.3-flash" = 180
   "glm-5.3" = 120
   ```

6. **Dashboard sign-in.** The dashboard (`http://127.0.0.1:8787/`) uses the administrative token
   and sets a signed cookie that survives gateway restarts. `server.panel_session_days` controls the
   session length (default 30, from 1 to 365). Signing out of the dashboard or changing `admin.token`
   immediately signs out all browsers.

   The header switch offers Light, System and Dark, including on the login page.
   Both themes require CSS `light-dark()` (Chrome 123, Firefox 120, Safari 17.5 or newer).
   Older browsers use the light theme.

   On Limits, open **Window & spend** and then **Spend history** to see hourly buckets
   for the last 24 hours and daily buckets for the last seven local calendar days.
   USD pools show cost. Other pools show input plus output tokens. Estimated buckets
   are marked, and each chart has a table with the same values. Pools with no entries
   in either period omit **Spend history**. If all pools lack entries, the page shows
   `no spend recorded` once below the pool rows.

   The **Settings** page at `/settings` shows the loaded pools and windows, all routes including
   disabled ones, caller mappings, and configuration-related `doctor` findings with hints. It is
   read-only and works without JavaScript. Only environment variable names are displayed, never
   their values, gateway tokens or other secrets.

   You can also submit a job from the dashboard: the **New job** page at `/jobs/new`, linked from
   the Jobs page, takes a working directory, a `read` or `write` mode, an optional tier (leave it
   empty to let the gateway choose), the prompt and an optional timeout in seconds. The form works
   without JavaScript, shows validation errors beside the fields while keeping the entered values,
   and redirects to the job page on success; with `confirm = true` on the chosen route, the job
   still waits for your approval.

   ```toml
   [server]
   panel_session_days = 30
   ```

7. **Classifier (optional).** A model assesses the job tier (`cheap|standard|strong`). It can be
   local — [Ollama](https://ollama.com) with downloaded models (`ollama pull <model>`) or any
   OpenAI-compatible server — or a cloud provider over `https` with a key from an environment
   variable. Multi-model form:

   ```toml
   [classifier]
   mode = "shadow"          # only record votes; "active" lets the classifier choose the tier
   primary = "tev1"         # the vote that decides in active mode and is recorded in the job
   min_confidence = 0.6     # below this the vote abstains: the job runs at its floor (needs_triage)
   write_floor = "standard" # writing jobs must not be below this tier
   vram_budget_mb = 5300    # total size_vram of live local Ollama models; doctor warns if exceeded

   [[classifier.models]]
   id = "tev1"
   kind = "systemone"       # decision model via /v1/systemone
   model = "tev1:4b-q4_K_M"
   timeout_s = 3

   [[classifier.models]]
   id = "lfm3"
   kind = "ollama"          # chat model via /api/chat
   model = "lfm3:1.7b-q4_K_M"
   timeout_s = 5
   ```

   Both local kinds (`systemone` and `ollama`) ask Ollama to keep the model loaded for 30 minutes.
   Set `timeout_s` high enough to cover a cold model load, which can happen after a longer idle
   period. A model can have its own `min_confidence` and `live = false` (only for `classifier eval`).
   The third kind, `openai`, talks to an OpenAI-compatible chat completions server. A model outside
   loopback needs `url = "https://..."` and `api_key_env = "<VARIABLE>"`. Examples for every kind,
   the privacy note and measured results are in [CLASSIFIER.md](CLASSIFIER.md). The old
   single-model form (`kind`, `url`, `model`, and `timeout_s` directly in `[classifier]`) still
   works; do not mix it with `[[classifier.models]]`. `kind = "none"` disables the classifier.

   A complete `shadow` configuration for a local OpenAI-compatible router is:

   ```toml
   [classifier]
   mode = "shadow"
   primary = "local-router"
   min_confidence = 0.6
   write_floor = "standard"

   [[classifier.models]]
   id = "local-router"
   kind = "openai"
   url = "http://127.0.0.1:8000/v1"
   model = "<model name>"
   timeout_s = 5
   # api_key_env = "LOCAL_ROUTER_API_KEY"  # if the server requires a key
   ```

   Set `model` to the name the server expects. If it requires authorization, uncomment
   `api_key_env` and set that environment variable to the key for the gateway process; otherwise
   omit `api_key_env`. The gateway sends `POST {url}/chat/completions` with
   `response_format.type = "json_schema"` and `json_schema.strict = true`. The endpoint must
   accept this strict JSON schema: a closed object with required `tier` (`cheap`, `standard`, or
   `strong`) and numeric `confidence` fields. A server that rejects the request produces the vote
   error `http_<status>` (for example `http_400`). A server that ignores the schema but returns
   HTTP 200 produces `bad_answer` if its content is not a JSON object with a valid tier and a
   confidence from 0 to 1. Such a server lacks the strict structured-output support this backend
   requires; the gateway does not retry without the schema.

   No live router or engine was tested for acceptance of this strict schema. Check that your
   router forwards `response_format` with `json_schema.strict = true` to an engine that can
   return a response matching the schema. Submit jobs in `shadow` mode and run
   `agent-router classifier report` to confirm that the configured model records successful votes
   and to inspect any errors.

   Enable `active` mode after a week of `shadow` data and checking
   `agent-router classifier report` (see [classifier reporting](CLASSIFIER.md#measuring)). In
   `shadow` mode, votes and errors are only recorded. In `active` mode, the primary's vote sets
   the tier of a job submitted without `--tier`; write jobs are never classified below
   `write_floor`. A missing, failed, or low-confidence primary vote decides nothing: the job runs
   at its floor — `standard`, or `write_floor` for a write job when that is higher — with the
   tier source `needs_triage`, and the job page shows its tier as `triage`. If the classifier
   does not respond within `wait_s` (by default, the `primary` timeout plus 0.5 seconds), the
   job starts the same way. Such a job is neither rejected nor delayed. An unavailable classifier
   never rejects a job.

   Local rules record a shadow profile at submit. Add one or more OpenAI-compatible extractors
   using `[[task_profile.extractors]]` and pick their primary by ID in `[task_profile]`.
   [Task profiles](TASK_PROFILE.md) includes a complete example and provider privacy details.

   Enable shadow cost collection with the following optional settings. Replace the example
   pool ID and coefficients with values for your configured percent pool. Coefficients are
   fractions of one pace window per million tokens.

   ```toml
   [optimizer]
   enabled = true
   kappa = 1.0
   delta = 0.0
   explore_min_n = 20
   explore_max_share = 0.2
   min_token_samples = 3

   [optimizer.pools.example]
   share_per_mtok_in = 0.01
   share_per_mtok_out = 0.05
   ```

   The optimizer defaults to disabled. USD pools use their existing price table and pace limit.

8. **Job timeouts.** A job is stopped at `tasks.default_timeout_s` (default 14400 s, a hard cap),
   or when its harness prints nothing to stdout or stderr for `tasks.idle_timeout_s`
   (default 600 s; `0` disables the check). `--timeout` on `run`, or a route's `timeout_s`,
   replaces the hard cap and accepts 30 to 14400 seconds inclusive. Configurations that previously
   loaded with a route `timeout_s` outside this range are now rejected with
   `routes[N].timeout_s: out of range 30..14400`. The idle limit still applies.
   Claude Code emits JSON events while it runs, so the idle limit applies to its jobs too.

   When a harness reports a typed model-unavailable code (OpenCode prints `provider.no-route`),
   that route and exact model are taken out of automatic rotation for
   `tasks.model_unavailable_cooldown_s` (default 1800 s); other routes and models keep serving.
   The mark is stored in the gateway database and survives restarts. A later success on the same
   route and model clears it, and after expiry the next job may try that route again. The report
   still excludes the route if the harness then hangs until a timeout; the attempt remains a
   `timeout`. Until the cooldown ends, `advice` and the dashboard show the route as excluded with
   `model unavailable, retry after <local time>`, and a route the caller pinned still runs.
   Ordinary provider errors and rate limits create no availability mark.

   A timeout on a route in a local pool also takes that route out of rotation for
   `tasks.model_unavailable_cooldown_s`, even when a hang produces no model-unavailable report.
   The attempt remains a `timeout`, with the usual failed/partial job result and no retry within
   that job. Later automatically routed jobs fall back to another eligible route, including a
   subscription route. Until the cooldown ends, `advice` and the dashboard show
   `local route timed out, retry after <local time>` unless a model-unavailable report applies;
   a caller-pinned route still runs, and the route is available again after the cooldown.

   Kimi Code is silent while it writes a long answer or waits for a subagent; Codex is silent
   while the model reasons; ZCode is silent while a tool runs. All three adapters declare
   `quiet_while_working`, so for kimi, codex and zcode
   jobs the CPU time of the harness process tree and the files changed in the working directory
   count as activity as well; the job is then not stopped as idle while it is still doing something.
   The hard cap applies either way.

   ```toml
   [tasks]
   default_timeout_s = 14400
   idle_timeout_s = 600
   ```

9. **Retention (optional).** Jobs, prompts, results and attempt logs are kept forever by default.
   Set `storage.retention_days` to a positive number of days to make them eligible for manual
   cleanup:

   ```toml
   [storage]
   retention_days = 30
   ```

   Run `agent-router purge --dry-run` to see how many job rows, usage rows and leftover
   directories would be removed, then `agent-router purge` to delete their database records and
   `jobs/<job-id>/` directories. Only terminal jobs whose finish time is older than the limit are
   removed; queued, running and awaiting-approval jobs are always kept. Purge also removes
   orphaned `jobs/<job-id>/` directories left by crashes or older versions once none of their
   files has been modified for longer than the retention period, and it retries directory removals
   that failed during an earlier purge. `--dry-run` reports these orphans and retries separately
   from job rows in its counts but deletes nothing.

   For an isolated write job, purge also removes its worktree and any uncommitted output there,
   while keeping its `agent-router/<job-id>` branch. Without `storage.retention_days`, purge
   does nothing and worktrees remain until `agent-router worktree remove JOB_ID`. Cleanup is
   durable: if worktree removal fails, the job row and its cleanup metadata remain and a later
   purge retries the removal instead of forgetting it.

   Old observations are removed under the same retention cutoff, except that the newest
   observation and the newest observation with a usable reset time for every pool and window pair
   are always kept, regardless of age, so fixed-window reset schedules survive retention. Counter
   samples use the earlier of the retention cutoff and twice the longest configured window duration
   before now, preserving the current window and one more window for pace calculation; monthly
   durations use calendar arithmetic. Spend records are kept for pool window accounting. Purge never
   runs automatically when the gateway starts.

10. **Usage sources (optional).** A usage source reads the used share of a plan's windows from
    the vendor (for example a usage endpoint) instead of manual calibration. The root table sets
    the defaults for all pools:

    ```toml
    [usage]
    mode = "auto"    # "auto" reads usage sources; "manual" is calibration only
    interval = "1h"  # how often sources are read; a span like 1h or 30m, at least 1m
    ```

    Each pool says which source feeds it, how source fields map onto its window ids, and, for
    sources that need a key, which environment variable holds it (`api_key_env`, a variable
    name — never the key itself). The sub-table goes after the pool's `[[pools.windows]]`:

    ```toml
    [pools.usage]
    source = "opencode-go"
    mode = "manual"  # optional; omit to inherit [usage].mode
    api_key_env = "OPENCODE_GO_API_KEY"
    windows = { rolling = "5h", weekly = "week", monthly = "month" }
    ```

    Every key of `windows` is a field the source reports; its value is a window id of that pool.
    An unmapped field is ignored, two fields cannot map to the same window, and a `source` needs
    at least one mapped window. An unknown `source` still fails with `unknown usage source`. The
    package ships five usage sources: `opencode-go`, `claude-code`, `codex`, `kimi-code` and
    `zai-coding-plan`.

    To enable it for the OpenCode Go pool:

    1. Create an API key in the [OpenCode console](https://opencode.ai).
    2. Set the environment variable named by `api_key_env` (`OPENCODE_GO_API_KEY` by default)
       for the user that runs the gateway, so the process started with `agent-router serve`
       sees it.
    3. Add the `[pools.usage]` sub-table to the OpenCode Go pool — the example above shows
       exactly this table.

    The gateway reads the key from the environment on every request; it never stores the key and
    never writes it to a log, a reason code or an error message.

    The `claude-code` source reads the Claude plan's session and weekly figures from the
    `/usage` command of the Claude Code CLI, so the Claude pool gets fresh `5h` and `week`
    figures even when no interactive session feeds the status line. It needs no API key:

    1. Install the Claude Code CLI and sign in once, as the user that runs the gateway:
       `claude auth login`. `claude auth status` should show `"loggedIn": true`.
    2. Add the sub-table to the Claude pool:

       ```toml
       [pools.usage]
       source = "claude-code"
       windows = { session = "5h", weekly_all = "week" }
       # executable = "C:/path/to/claude.exe"  # optional; default: claude from PATH
       ```

    Each read starts the CLI in print mode without your settings, hooks or MCP servers; the
    command runs locally and does not call the model, so a read costs no tokens. The gateway
    never reads the CLI's credentials and never passes a token. The usage endpoint behind
    `/usage` is rate limited, so keep `[usage].interval` at its default of one hour or longer.
    A failed read reports `not_found` (no CLI), `timeout` (no valid report was parsed),
    `unauthorized` (the CLI is not signed in), `rate_limited` or `malformed_response`. A process
    failure after a valid report keeps the points and is shown as a warning by `agent-router
    status`, `doctor` and the dashboard pool card instead.

    The `codex` source reads the ChatGPT plan's 5-hour and weekly limits from the OpenAI Codex
    CLI app-server, so the `chatgpt-plus` pool gets fresh figures automatically. It needs no API
    key. Install the Codex CLI and sign in once with `codex login` as the user that runs the
    gateway, then add the sub-table to the ChatGPT pool:

    ```toml
    [pools.usage]
    source = "codex"
    windows = { primary = "5h", secondary = "week" }
    # executable = "C:/path/to/codex.cmd"  # optional; default: codex from PATH
    ```

    OpenAI marks the app-server as experimental. Each read starts it without calling the model,
    so a read costs no tokens; the gateway never reads the CLI's credentials and never passes a
    token. If the protocol changes, the source reports a reason such as `malformed_response` and
    the pool falls back to the journal and manual calibration. `agent-router doctor` checks that
    the CLI can be found and that `codex login status` reports a signed-in account.

    The `kimi-code` source reads the Kimi Code plan's 5-hour and monthly quotas from the local
    server of the unmodified Kimi Code CLI, so the `kimi-code` pool gets fresh figures
    automatically. It needs no API key; it needs Kimi Code 2.8.1 or newer, signed in once with
    `kimi login` as the user that runs the gateway:

    ```toml
    [pools.usage]
    source = "kimi-code"
    windows = { limit5h = "5h", monthTotal = "month" }
    # executable = "C:/path/to/kimi.cmd"  # optional; default: kimi from PATH
    ```

    Each read starts the CLI's local server (`kimi web --json`) and reads
    `GET /api/v1/oauth/usage` from it — a route the server's own `/openapi.json` lists but
    Kimi's public documentation does not describe. The gateway holds only the server's
    ephemeral token for the duration of one read and never reads Kimi Code credentials; the
    read does not call the model, so it costs no tokens. If the route changes, the source
    reports a reason such as `malformed_response`, or `unsupported_version` when the CLI is
    older than 2.8.1, and the pool falls back to the journal and manual calibration.
    `agent-router doctor` checks that the CLI can be found and is new enough.

    **When sources are read.** With `mode = "auto"` the gateway reads every pool's source on its
    own schedule: about once per `interval`, and never more than once a minute per pool. You can
    also force a read at any time:

    - `agent-router usage refresh [POOL]` — one pool, or every pool with a source;
    - the **Refresh only <pool>** button under **Window & spend** of a pool card, and the
      **Refresh all pools** button above the pool list;
    - `POST /api/v1/usage/refresh` with the admin token and an optional `{"pool": "<id>"}` body.

    The CLI names the pool (or all pools) and shows the elapsed seconds while it waits, up to 65
    seconds for one pool or 65 seconds per pool with a source outside `manual` mode for an
    all-pools pass. If the refresh request times out but the gateway answers a short follow-up
    request, the command exits `4` with `usage refresh may still be running`; any read still in
    progress finishes, and `agent-router status` or a later refresh shows the recorded result.
    A gateway that does not answer the follow-up either is `gateway unavailable` with exit code `5`.

    A pool whose last read (successful or not) is younger than 60 seconds is skipped with the
    reason `too_soon`; a pool in manual mode is never read and shows no button. A successful read
    is recorded the way a manual calibration is: the newest observation of a window wins.
    A failed read reports a reason (`unauthorized`, `timeout`, `error`, `no_data` when no point
    maps onto a window, …) and writes nothing. A Claude Code process failure after a valid report
    is instead a successful read with a warning, so its points are kept; `timeout` is a reason only
    when no valid report was parsed.

    **Where a figure comes from, and whether it is fresh.** Every pool card on the limits page
    shows a line like `Source: opencode-go (auto) · read 12 min ago` under its title when it has a
    usage source: the source, its mode, the age of the last successful read (or `last read failed:
    <reason>`), any `warning: <warning>` from a read that kept usable points, and a `stale` badge.
    Each window shows its `figure` next to its data age: `auto` (the pool's usage source), `manual`
    (a calibration) or `journal` (no observation in the current window — the figure comes from
    spend tracking or a scheduled reset). A pool in `auto` mode is **stale** when no successful
    read is fresher than twice `[usage].interval` (never read counts as stale); manual mode never
    goes stale. `agent-router status` prints the same facts on one usage line per pool with a
    source, and the figure of every window.

    `doctor` adds its own warnings for usage sources: a pool whose `api_key_env` (or the source's
    default variable, `OPENCODE_GO_API_KEY` for `opencode-go`) is not set in the environment of
    the terminal that runs `doctor`; for `claude-code` or `codex`, a CLI that cannot be found or
    is not signed in; for `kimi-code`, a CLI that cannot be found or is older than 2.8.1; for
    `zcode`, a `ZCode.exe` without its CLI core or without the sign-in of the ZCode CLI; a pool
    whose last read failed or returned a non-fatal warning; stale data; and
    `auto` mode without a `source` on a pool that has one. Two more warnings cover usage-source
    drift: one per mapped field the source stopped returning (`usage source <source> no longer
    reports <field>; window <window> falls back to the journal; update agent-router or switch the
    pool to mode = "manual" and calibrate`), and one after three consecutive
    `malformed_response`/`no_data` reads (`usage source <source> response format may have changed;
    update agent-router or switch the pool to mode = "manual" and calibrate`); the dashboard pool
    card shows the same texts. Both mean the vendor's answers no longer match what this agent-router
    version expects: update agent-router to a version that understands the new shape, or switch the
    pool to `mode = "manual"` in `[pools.usage]` and calibrate its windows by hand until then. See
    [TROUBLESHOOTING.md](TROUBLESHOOTING.md#usage-sources-do-not-refresh) for the fixes.

    **Plan renewals (optional).** Add a `[pools.renewal]` sub-table after the pool's windows and
    usage source to record the plan's billing cycle:

    ```toml
    [pools.renewal]
    renews_on = 2027-01-04  # the first renewal date
    period = "monthly"      # "monthly" (default) or "yearly"
    warn_before_days = 7    # default 7; 0 warns on the renewal date
    ```

    `renews_on` is an ISO date, either a TOML date or a `YYYY-MM-DD` string. The next renewal stays
    on that anchor's day where the month has it, otherwise on the last day of the month; a yearly
    February 29 renewal uses February 28 in non-leap years. The renewal date itself is day zero,
    and the following day rolls the next cycle forward. Window quota resets are separate and are
    never used as the billing date.

    `agent-router status` prints the next renewal, days left and whether the warning threshold has
    been reached. When Codex reports `planType`, the same output shows it as a plan hint next to the
    pool. At startup and then hourly, a gateway with a configured renewal checks whether
    `days_left <= warn_before_days` and publishes `pool.renewal_warning` with exactly `{pool,
    renews_on, days_left}`. The published cycle date is kept in the gateway store, so repeated
    checks and restarts do not send the same warning again; the next renewal cycle can warn once
    again. Existing JSONL and webhook sinks receive the event. A webhook `events` filter must
    include `pool.renewal_warning` to forward it.

    No current usage source exposes the billing renewal or expiry date. Enter it once in the pool
    config and restart after changing it. Usage collectors do not read credentials or call private
    billing APIs to discover renewal dates; only metadata a supported source already exposes, such
    as Codex `planType`, is collected automatically.

11. **Notifications (optional).** The `webhook` event sink posts gateway events to an HTTP
    endpoint, for example an [ntfy](https://ntfy.sh) topic:

    ```toml
    [[sinks]]
    type = "webhook"
    url_env = "AGENT_ROUTER_WEBHOOK_URL"
    format = "text"
    ```

    Set `AGENT_ROUTER_WEBHOOK_URL=https://ntfy.sh/<your-topic>` in the environment of the user
    that runs the gateway, so the process started with `agent-router serve` sees it. The URL is a
    secret — anyone who knows an ntfy topic can post to it — so it must come from the environment
    and never from the config file; the sink never writes it to a log, an error message or doctor
    output. When that variable is not set, `agent-router serve` refuses to start with a config
    error, like any other invalid sink; `agent-router doctor` names the missing variable.

    Options: `format` is `"json"` (the default) or `"text"` — JSON posts the event payload,
    `text` posts a one-line message with a `Title` header, which suits ntfy. `events` limits
    delivery to the listed event types; without it every event is posted. `base_url` adds a link
    to the job in the dashboard to each message. `timeout_s` is a positive number of seconds per
    attempt; after a failed attempt, delivery is retried once before the event is
    dropped.

    The sink also carries `health.changed` events (see the next item); in `text` format one reads
    like `health classifier:lfm3 fail (was ok) - all 12 votes failed in the last 24 h: timeout 12`.

12. **Health checks (optional).** The gateway judges its own subsystems from data it already
    records and shows the result at `GET /api/v1/health`, in `status` and as a count in `/healthz`.
    The defaults suit most setups; the optional `[health]` table changes them:

    ```toml
    [health]
    window_h = 24    # hours of classifier votes a check looks at; above 0
    min_votes = 5    # fewer votes in the window are too few to judge; at least 1
    warn_rate = 0.2  # share of failed votes that turns a check to warn; above 0, at most 1
    interval_s = 60  # seconds between background evaluations; at least 1
    ```

    A check is `fail` when every vote in the window failed, `warn` when at least `warn_rate` of
    them failed and `ok` otherwise. Every `interval_s` seconds the gateway re-evaluates the checks
    and publishes a `health.changed` event for each one whose status differs from the last one it
    published, so a webhook sink tells you when a classifier starts failing and when it recovers.
    After a start only checks that are not `ok` are announced.

13. **Local pool (optional).** OpenCode can run cheap read jobs on an Ollama model without a
    subscription pool. Configure the provider and pull the model in Ollama first, then add a
    windowless pool and a route; the model uses OpenCode's `provider/model` form:

    ```toml
    [[pools]]
    id = "ollama"
    title = "Local Ollama"
    kind = "local"
    priority = -10

    [[routes]]
    id = "opencode/ollama"
    pool = "ollama"
    backend = "opencode"
    model = "ollama/qwen3:4b"
    tiers = ["cheap"]
    modes = ["read"]
    quality = 2
    max_parallel = 1
    ```

    Lower numeric `priority` wins, so this route is preferred to subscription routes at their
    default priority 0. At equal priority, a subscription with known pace outranks a windowless
    local pool. The optional positive `max_parallel` limits active attempts on this route; when it
    is full, automatic selection tries another eligible route. A caller-pinned route waits for
    capacity instead. Executable checks and the existing error/model/local-timeout cooldowns control
    local availability; no separate health-check setup is needed. A windowless local pool has no
    usage pace, reserve, calibration, or subscription-window accounting: `doctor` does not ask for
    a usage source on a local pool, and `status` shows it without a calibration hint.

For more about pools, model groups, `priority`, and `weight`, see “How to add a subscription or
harness” in [README](../README.md).

### Keeping writes inside the job directory

`allowed_roots` controls where a job starts, not where its harness can write. The gateway asks every
harness in the prompt to work only inside that directory, but this is not a security boundary.

**Kimi Code.** The gateway runs `kimi -p` non-interactively, with no separate write-mode approval
flag. When the prompt is passed by file, it also passes `--add-dir` for the prompt file's directory
(`jobs/<job id>/` under the gateway home); this adds a workspace directory rather than restricting
access to it. Kimi Code has no documented setting the gateway knows of that restricts or asks before
writes outside the working directory; see the harness's documentation.

**OpenCode.** Write jobs pass `--auto`, which auto-approves permissions that are not explicitly
denied. Add this rule to `opencode.json` to deny access outside its working directories:

```json
{
  "permission": {
    "external_directory": "deny"
  }
}
```

Use `deny`, not `ask`, for unattended gateway write jobs: `--auto` can approve a permission that is
not explicitly denied.

**Cline.** Write jobs pass `--auto-approve true`, which enables tool auto-approval for all tools.
Cline has no documented setting the gateway knows of that restricts or asks before writes outside
the working directory; see the harness's documentation.

**Claude Code.** Write jobs pass `--permission-mode bypassPermissions` and load only project
settings. Claude Code's `--restricted` option confines file tools to its working directories, but
it refuses `bypassPermissions`, so it cannot be combined with the gateway's current write jobs.
The gateway knows no documented setting that confines writes while `bypassPermissions` is in use;
see the harness's documentation.

**OpenAI Codex.** Jobs run `codex exec` with `--ignore-user-config`, so MCP servers and plugins
from `~/.codex/config.toml` are not loaded; ChatGPT sign-in still applies. Interactive approvals
are disabled with `approval_policy=never`. On Windows, jobs use the `unelevated` sandbox, which
needs no administrator setup. Read jobs pass `-s read-only`; write jobs pass `-s workspace-write`
and can change files in the working directory.

**ZCode.** Read jobs run in ZCode's plan mode, where every change to a file is refused; write
jobs run in `yolo` mode, where no tool asks for approval, so a write job can change any file
your user can touch. Each job runs under a profile of the gateway's own, `zcode-home` in the
gateway home directory, so the plugins, hooks, skills and MCP servers of your ZCode setup are
not loaded into jobs. The gateway knows no documented ZCode setting that confines writes; see
the harness's documentation.

## 5. Start the gateway

In a separate terminal that remains open:

```powershell
agent-router serve
```

The gateway listens only on `127.0.0.1:8787` (the port is `server.port`).

**Apply a config change without losing running jobs.** Edit `config.toml`, then run:

```powershell
agent-router restart --drain --timeout 2h
```

The command uses the admin token from the gateway home. It pauses new attempt starts, but still
accepts submissions and leaves queued jobs intact. Running attempts finish without cancellation.
The old gateway then exits, and the command waits for its process to die before starting a
replacement. The replacement inherits `AGENT_ROUTER_HOME` and uses the same `serve --port`
arguments as the old process; queued jobs start there as they do after any gateway restart.
Without `--timeout`, the drain wait has no time limit. A span such as `45m`, `2h` or `3h20m`
bounds it. On timeout the command lists the running job ids and exits with an error; no replacement
starts, and the same gateway resumes starting attempts. Interrupting the command with Ctrl+C or a
closed terminal while it waits for the drain also resumes the gateway without a replacement; the
gateway checks for disconnection every 0.1 seconds. While waiting, `status`, `advice`, `/healthz`
and the dashboard show `draining` and the running job ids.

After the drain succeeds, the command prints `drain complete; waiting for the old gateway process to
exit`. The old process is then committed to exit and the process handoff wait has no time limit: an
in-flight request can keep that process alive after the last attempt finishes. Do not close the
terminal or kill the command during this handoff. Ctrl+C is ignored while the old process exits; if
starting the replacement is interrupted, the command prints a recovery command. If the command is
killed, check `agent-router status` and start `agent-router serve` with the same gateway home and
port if the gateway is unavailable.

The command reports `gateway restarted` only after the replacement answers `/healthz`. If the
replacement does not answer within 300 seconds, the command reports that it may still be starting
and asks you to check `agent-router status` and `serve.log`.

The default replacement is `agent-router serve` from the running installation. It starts in a new
session on POSIX and detached with no console window on Windows. To use a launcher instead, set an
argument list in the running gateway's config:

```toml
[server]
restart_command = ["wscript.exe", "C:/gateway-home/start-hidden.vbs"]
```

The command appends `serve` and any original `--port <port>` arguments to this list. The launcher
must forward all of them to `agent-router` and preserve `AGENT_ROUTER_HOME`; a script that always
runs only `serve` does not preserve a command-line port override. The setting itself is read at
gateway start. Launcher setup is only needed to reproduce a custom autostart mechanism: the
built-in Windows start is already hidden.

With the Linux `systemd --user` example below, the clean old-process exit does not rely on
`Restart=on-failure`: the `restart` command itself starts the detached replacement. That replacement
is not the unit's tracked main process. Keep this distinction in mind when using `systemctl` to
inspect or stop it; a custom launcher is required if the replacement must be supervised by systemd.

**Start automatically when you sign in to Windows without a console window.** Install, check and
remove the per-user Task Scheduler task with:

```powershell
agent-router autostart install
agent-router autostart status
agent-router autostart remove
```

`install` needs no administrator rights and stores no password. It creates one task named
`agent-router-<SID>`, using the current user's SID, triggered when that user signs in with an
interactive user token and least privilege. The task records the absolute `agent-router` executable path and gateway home
directory and starts through a hidden launcher. Run `install` again after moving either path or
changing `AGENT_ROUTER_HOME`; it replaces the task definition. The logon task is independent of any
agent or terminal session.

> **If you install through an agent in a desktop app** (Claude Desktop and other MSIX packages):
> Windows redirects everything the agent creates in `AppData` to
> `%LOCALAPPDATA%\Packages\<package>\LocalCache\…`. This directory is not visible from outside, and
> autostart will not find it. Before `init`, choose a directory outside `AppData` and set it
> permanently: `setx AGENT_ROUTER_HOME "$HOME\.agent-router"`, then open a new terminal.

At sign-in the launcher checks `server.port` on `127.0.0.1` and starts `serve` only if nothing is
listening there. It starts immediately, including while the machine is offline: it does not wait for
the network or check harness sign-ins. A failed automatic update leaves the installed gateway
running, and failed usage reads are retried on their normal schedule. `status` prints `installed`,
`absent` or `stale`; a stale task is disabled or has a different executable, gateway home, launcher
or security definition. It exits `0` for `installed` or `absent`, and `1` for `stale` or an
operation error. `remove` deletes only the task and launcher that match this installation. It is
safe to repeat and refuses a stale task instead of deleting another installation's task. A Task
Scheduler call that has not answered after 30 seconds ends `install`, `status` or `remove` with an
operation error instead of waiting indefinitely.

Harness authentication is per Windows user: sign in to each harness as the same user that owns the
task. The task inherits that user's persistent environment at sign-in, not variables set only in the
terminal where you ran `install`. Set required usage-source API keys, webhook variables and other
harness variables for that user before signing in. `AGENT_ROUTER_HOME` is the exception: `install`
records its current absolute value in the launcher. The ZCode credential variables have additional
restrictions described in [ZCode](#11-zcode-zai-glm-coding-plan); in particular, do not set its
credential secret at user or machine level.

Open a new terminal after changing persistent user variables, then run `agent-router doctor` to
validate the harness sign-ins, executable paths and environment variables for that user. Keep the
MSIX warning above in mind when choosing `AGENT_ROUTER_HOME`. To stop the gateway, end the
`agent-router.exe` process.

**Read the gateway log.** On every platform, `serve` writes to `serve.log` in the gateway home
directory, next to `config.toml`. Startup errors, gateway messages, and Uvicorn output also
appear on the console when available. By default, the active file and three backups retain
up to 20 MiB in total. The newest backup is `serve.log.1`, then `serve.log.2` and `serve.log.3`.
Open any of them as UTF-8 text, or read one with `Get-Content -Encoding UTF8 .\serve.log.1`
in PowerShell or `less serve.log.1` on Linux.

Set `log_max_bytes` (default `5242880`, or 5 MiB) and `log_backup_count` (default `3`) under
`[server]` in `config.toml`, then run `agent-router restart --drain`. Both values are integers.
Set the size to `0` to disable rotation, and keep the backup count at `1` or higher.
A record larger than the configured size is shortened in the file. On Windows, an open
reader of the active log can temporarily block rotation. The gateway keeps appending and
retries on the next record. Existing backups stay unchanged while the reader blocks rotation.
After the reader closes, the next rotation shifts the backups and saves the active log as
`serve.log.1`. A file that grew past the limit while rotation was blocked or during an update
can remain oversized until its backup expires.

**Start automatically on Linux with a `systemd --user` unit.** Root is not required. Create
`~/.config/systemd/user/agent-router.service`:

```ini
[Unit]
Description=agent-router gateway
After=network-online.target

[Service]
Environment=AGENT_ROUTER_HOME=%h/.config/agent-router
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin
ExecStart=%h/.local/bin/agent-router serve
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

`%h` is your home directory. Set `AGENT_ROUTER_HOME` to the path printed by `init` and
`ExecStart` to the `agent-router` that `uv tool dir --bin` points to. The user manager does not
read your shell profile, so `PATH` must contain the directories of the harness CLIs; if
`command -v claude opencode kimi codex` prints other directories, add them, or set
`[backends.<name>] executable`. ZCode needs no `PATH` entry, only
`[backends.zcode] executable` and its two sign-in variables in the unit
(`Environment=ZCODE_CREDENTIALS_FILE=…` and `Environment=ZCODE_CREDENTIAL_SECRET=…`); a file
with the secret, `ZCODE_CREDENTIAL_SECRET_FILE`, keeps the secret itself out of the unit.

Enable and start it, then check it:

```bash
systemctl --user daemon-reload
systemctl --user enable --now agent-router.service
systemctl --user status agent-router.service
agent-router status
```

Gateway output goes to `serve.log` in `AGENT_ROUTER_HOME` and to the journal
(`journalctl --user -u agent-router -f`). After a crash the
unit restarts the gateway in 5 s. Without lingering, the user manager runs the gateway only
while you are signed in; `loginctl enable-linger` keeps it running after you sign out and starts
it at boot.

To remove autostart:

```bash
systemctl --user disable --now agent-router.service
rm ~/.config/systemd/user/agent-router.service
systemctl --user daemon-reload
```

## 6. Verify

Run `doctor` first. `doctor --live` is optional: a fresh setup has `confirm = true` on every route,
so it has nothing to probe until a route has `confirm = false`.

```powershell
agent-router doctor
agent-router doctor --live
```

`doctor` shows whether the config loaded, the database is accessible, which harnesses were found,
which routes are enabled, and whether the gateway responds. The “Runtime health” section lists the health checks built from recorded data: one line per
classifier that has voted, with `since` (when it began failing) and `last ok` in local time and a
hint, for example that a cold Ollama model load can exceed the vote `timeout_s` (Ollama aborts the
load when the client disconnects; look for `aborting load` in `%LOCALAPPDATA%\Ollama\server.log`).
It reads the SQLite store and is skipped for other storage backends; it does not change the exit
code. The warning “route … is enabled, but
harness … not found” means you need `[backends.<name>] executable`, or you should disable the route.
The warning “route …: counter … does not see harness …” means the pool's counter cannot account for
that route's spending, so the pool's `usd` window stays invisible; set `spend = "journal"` on the
route to record its jobs in the journal. The warning “route …: pool … has no counter, so its spend
is invisible; set `spend = "journal"`” means the route inherits the `counter` source on a pool that
has no counter at all. The warning “harness … is older than …, which jobs need” means the harness CLI
lacks a flag the gateway passes, so every job on its routes fails at once: update the harness, or
point `[backends.<name>] executable` to a newer copy.

`--live` runs one short read job per harness in the first directory from `allowed_roots` and uses
a small amount of the limit. It probes only enabled routes that allow `read` and have no
`confirm`. If no routes qualify, it prints
`no routes to probe (disabled, confirm or write-only routes are skipped)` and exits `1`.
To probe a harness, set `confirm = false` on one of its routes and limit that route to
`modes = ["read"]`. The expected result is then `Live <route>: completed` for each harness.

## 7. Calibrate limits

The gateway chooses a route based on usage in each window. Until a window is calibrated, `status`
shows “no data”, and the route choice is blind. Check the percentages in your subscription interface
and record each pool window:

```powershell
agent-router calibrate kimi-code 5h 20
agent-router calibrate kimi-code month 35 --resets-in 12d
agent-router calibrate chatgpt-plus 5h 20 --resets-in 4h
agent-router calibrate chatgpt-plus week 25 --resets-in 6d
agent-router calibrate opencode-go 5h 10
agent-router calibrate opencode-go week 25
agent-router calibrate opencode-go month 40 --resets-in 20d
agent-router status
```

With the `codex` usage source enabled, ChatGPT plan percentages refresh automatically. Without
it, after jobs, check the percentages in the ChatGPT plan and record them with
`agent-router calibrate chatgpt-plus ...` as above. The same holds for the `kimi-code` usage
source and `agent-router calibrate kimi-code ...`.

- A `kind = "fixed"` window (month, Claude and ChatGPT 5h and week) takes a reset time in the
  future: `--resets-in 12d` or `--resets-at 2026-12-01` (a date alone means midnight; add a local
  time as `"2026-12-01 14:00"`; `01.12.2026` also works). A renewed subscription may reset more
  than one window ahead, and that reset is kept as given. Give the reset with every calibration:
  one without it leaves the reset unknown, and so does a reset that has passed until the next
  calibration. With no reset known, `status` shows `reset: unknown`, and the router ranks that
  pool after pools with a known pace. Pace also needs the length of the period that ends at the
  reset, which only a usage source reports (see "Route choice" in `docs/DESIGN.md`): a pool calibrated by
  hand alone shows its usage and reset but no expected pace. The
  dashboard's Calibrate page asks for the provider first, then its window and the reset date.
- A `kind = "rolling"` window (`5h` and `week` for OpenCode Go, `5h` for Kimi Code) has no reset
  time: calibrate it without a reset, and record it again once the window length has passed.
- After recording, the CLI prints `Recorded: <pool> / <window>, <percent>%, resets <local time>`
  (without the reset tail when none was given), and the dashboard opens with a `Recorded ...` line above the limits.
- For `opencode-go`, after calibration the gateway automatically adds spending from the OpenCode
  counter and the Cline job log.

Repeat calibration from time to time. Between calibrations the stored usage moves only where the
gateway can see it:

- a USD pool (`opencode-go`) adds the cost of gateway jobs and the counters above;
- `claude-pro` follows the Claude Code status line while it is connected (section 10);
- `chatgpt-plus` follows the `codex` usage source when it is enabled (section 10);
- `kimi-code` follows the `kimi-code` usage source when it is enabled (section 10);
- a percent pool without a feed keeps the last recorded value.

`status` shows `via gateway since the last observation: <n> jobs, <min> min, <tokens> tokens`
under a pool that ran gateway jobs after its last observation. That line means the stored
percentage is behind; calibrate the pool again once it grows.

## 8. First job

```powershell
agent-router advice --tier standard
agent-router run --no-wait --cwd C:/work/projects/my-repo --mode read "Describe the structure of this repository"
agent-router approve <job-id>
agent-router wait <job-id>
```

`advice` shows which routes are suitable and why the others are excluded: the gateway's own
choice, the one a job without `--route` gets. The pool lines above the routes show each
window's used share, elapsed share, gap to pace and reset time. Check these lines before
pinning `--route`, before starting a batch and again during a long batch.

To run elsewhere, pin `--route`; excluding pools or preferring routes is rejected with
`routing_override`. `run --no-wait` prints the
job id. The template routes have `confirm = true`, so the job waits until you
approve it with `agent-router approve` or on the dashboard; a route with `confirm = false`
starts at once. Without `--no-wait`, `run` waits up to 100 seconds and prints
`job awaits approval: agent-router approve <id> before <time>, then agent-router wait <id>`
when the job awaits approval; for longer jobs, use `agent-router wait <id> --timeout 1500`.

To request a reasoning effort for one run, add `--effort low`, `--effort medium`, `--effort high`
or `--effort max`, for example:

```powershell
agent-router run --cwd C:/work/projects/my-repo --effort high "Review this repository"
```

The same optional `effort` field is accepted by `POST /api/v1/jobs` and MCP `submit_job`; another
value is rejected with `bad_effort`. Omitting it preserves the usual invocation. The selected
harness receives the value through this mapping:

| Harness | Mechanism for one run | Accepted request values |
|---|---|---|
| Codex | `-c model_reasoning_effort=<value>` | `low`, `medium`, `high`, `max` |
| Kimi Code | `KIMI_MODEL_THINKING_EFFORT=<value>` in that invocation's environment | `low`, `medium`, `high`, `max` |
| OpenCode | `--model provider/model#variant` | Only a common value listed for the model in `~/.cache/opencode/models.json` |
| Cline | `--thinking <value>` | `low`, `medium`, `high`; `max` is sent as `xhigh` |
| Claude Code | `--effort <value>` | `low`, `medium`, `high`, `max` |
| ZCode | `reasoningLevel` in the provider config written for the run | `low`, `high`, `max`; `medium` is not sent |

For OpenCode, look under the provider and model in `models.json`: the gateway reads `values` from
the `reasoning_options` entry with `type = "effort"`. It sends a suffix only for a variant present
there and replaces an existing route suffix for that run. If the catalog is missing, unreadable,
malformed or has no requested variant, it sends no new suffix. The attempt continues at the route
or harness default and records `effort_not_sent_reason`; ZCode `medium` is handled the same way.
The job page and API record show the requested and sent values. JSONL/CSV export attempts add
`effort_requested`, `effort_sent` and `effort_not_sent_reason`; without a request, the existing
`effort` field still comes from the route model's `#effort` suffix. Only ZCode's `turn.started`
confirms the level used; other records establish what was sent.

Without a decision the approval expires after `tasks.approval_timeout_s` (default 600 s): the
job ends as `declined` with error `approval_expired` and does not move to another route.
A writing job uses `--mode write`; check its changes yourself with `git diff`. To continue the
harness session of a completed job, use `agent-router run --resume-of <job-id> "Follow up"` with
the same `--cwd` and `--caller`. The follow-up inherits the original route; `--route` may only
repeat it. Codex and Kimi Code support this native one-shot resume; Claude Code, Cline, OpenCode
and ZCode do not. An invalid lineage is rejected with `bad_resume_of`. An unsupported harness ends
with `resume_unavailable` before launch; a session the harness cannot resume ends with the same
error after its attempt. Neither case tries another route or starts a fresh session. Rate the
result with `agent-router rate <id> good|bad|partial`.
Ratings are used by `classifier report` and
`agent-router export`. The dashboard job page refreshes itself, shows the error, and lets
you rate a finished job. Attempt, token, cost and duration totals, a per-attempt timeline,
and expandable prompt, result and output blocks keep the details together; copy buttons
appear when clipboard scripting is available.

## 9. Delegation skill for orchestrators

To let an agent delegate jobs through the gateway, copy your harness's skill into its skills
directory. Codex reads user skills from `~/.agents/skills` (`~/.codex/skills` in older
versions); the snippets use the skills directory of Codex, `$HOME/.agents/skills`. The skills
are not part of the PyPI package: run this from the root of a clone of the repository (remove
unused lines for harnesses you do not use). With PowerShell on Windows:

```powershell
$targets = @{
  "claude-code" = "$HOME/.claude/skills"
  "kimi-code"   = "$HOME/.kimi-code/skills"
  "opencode"    = "$HOME/.config/opencode/skills"
  "cline"       = "$HOME/.cline/skills"
  "codex"       = "$HOME/.agents/skills"
  "zcode"       = "$HOME/.zcode/skills"
}
foreach ($h in $targets.Keys) {
  New-Item -ItemType Directory -Force $targets[$h] | Out-Null
  Copy-Item -Recurse -Force "integrations/$h/agent-router-delegate" $targets[$h]
}
```

With bash or zsh (Linux, macOS, Git Bash):

```bash
while read -r harness dir; do
  mkdir -p "$dir"
  cp -R "integrations/$harness/agent-router-delegate" "$dir"
done <<EOF
claude-code $HOME/.claude/skills
kimi-code $HOME/.kimi-code/skills
opencode $HOME/.config/opencode/skills
cline $HOME/.cline/skills
codex $HOME/.agents/skills
zcode $HOME/.zcode/skills
EOF
```

The directory is created first: without it, `Copy-Item` and `cp -R` would copy the skill under
the name `skills`.
The skill is visible from the next harness session. Each skill passes `--caller <harness>`, and the
gateway uses `[callers]` to map the caller to its own pool, so that the job is not routed back
to the caller's subscription. When the gateway picks the route itself, it never sends a
delegated job back to the caller's own pool (an explicit `--route` is not checked); in a
one-pool setup leave the callers unmapped (`""`), or the jobs have no route.

As an alternative, orchestrators that support MCP can use the built-in MCP server
instead of a skill: `agent-router mcp` serves the job operations over stdio and needs
the running gateway. Registration for each harness is in [MCP.md](MCP.md).

## 10. Claude Code status line (optional)

The status line sends Claude Pro limit percentages to the gateway, so you do not need to calibrate
the `claude-pro` pool manually:

```powershell
agent-router doctor --statusline-snippet
```

Insert the printed `statusLine` key into `~/.claude/settings.json`. If you already have a status line,
it will be replaced. After this, `doctor` shows the age of the last signal. The signal reports Claude
limits only, so `[statusline] pool` must name the pool of your Claude Code routes (`claude-pro` in
the template); the examples without Claude Code leave `[statusline]` out.

## 11. ZCode (Z.AI GLM Coding Plan)

ZCode ships its CLI inside the desktop app, which puts no `zcode` command on PATH: set
`[backends.zcode] executable` as described below. Its routes run on the `zai-coding-plan` pool
with the GLM models of the plan.

1. **Executable.** Set `[backends.zcode] executable` to `ZCode.exe`. The gateway starts the CLI
   core it finds next to it, `resources\glm\zcode.cjs`; `agent-router doctor` prints the version
   of that core (0.18.4 or newer is needed) and warns when the core or the sign-in is missing.

   ```toml
   [backends.zcode]
   executable = "C:/Program Files/ZCode/ZCode.exe"
   ```

2. **Sign in once through the CLI.** The sign-in made in the desktop app is not enough: a
   headless run sees only a sign-in made by the CLI itself, and a core started on its own cannot
   use the credential store of the desktop app. The CLI then keeps its credentials in a file of
   its own, encrypted with a secret, and both come from the environment: `ZCODE_CREDENTIALS_FILE`
   (the file) and `ZCODE_CREDENTIAL_SECRET` (the secret). They belong to the gateway alone: set
   them in the process that runs this sign-in and in the one that starts the gateway, never at
   user or machine level. The desktop app reads the same two names; started after a user-level
   variable was set, it inherits the variable, takes that secret for its own store and can no
   longer sign in (`System credential storage is unavailable`). PowerShell, with the ZCode paths
   of your machine:

   ```powershell
   $zcode = "C:\Program Files\ZCode"
   $dir = Join-Path $env:USERPROFILE ".agent-router\zcode"
   New-Item -ItemType Directory -Force -Path $dir | Out-Null
   $bytes = New-Object byte[] 32
   [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
   $secret = -join ($bytes | ForEach-Object { $_.ToString("x2") })
   $env:ZCODE_CREDENTIAL_SECRET = $secret
   $env:ZCODE_CREDENTIALS_FILE = Join-Path $dir "credentials.json"
   $env:ELECTRON_RUN_AS_NODE = "1"
   $env:ZCODE_BUILTIN_PROVIDER_CONFIG_FILE = Join-Path $zcode "resources\config\provider\zcode-builtin.json"
   $env:ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE = $env:ZCODE_BUILTIN_PROVIDER_CONFIG_FILE
   & "$zcode\ZCode.exe" "$zcode\resources\glm\zcode.cjs" login zai
   ```

   The last command opens a browser for the Z.AI sign-in (`--no-browser` prints the link
   instead). The secret is random and at least 32 bytes long; on a headless server a readable
   file of 32–4096 bytes works in its place, as `ZCODE_CREDENTIAL_SECRET_FILE`. The gateway sets
   the three `ELECTRON_RUN_AS_NODE` / `ZCODE_BUILTIN_…` variables for every job itself; you set
   them here only because the `login` command runs outside the gateway.

   `$secret` lives in that PowerShell window only: put it where the start of the gateway reads
   it (Windows Credential Manager, a password manager) before you close the window. It encrypts
   the credentials file, so a lost secret means a new sign-in.

   The gateway does not store the secret or the file path: every job inherits them from the
   environment of the gateway. A terminal that runs `agent-router serve` needs both variables
   in that terminal alone; a start script sets them in its own environment, reading the secret
   from its store, before it runs `serve`; a service definition needs the same two variables.
   Never put the secret into `config.toml`, a script or a repository. A job that does not see
   them fails with `zcode is not signed in for headless runs`.

3. **Routes.** `init` finds no ZCode on PATH, so it leaves the nine `zcode/...` routes of the
   template commented out in `config.toml`: uncomment them and set `enabled = true` on the ones
   to use. A model is `<model>$<reasoning level>`, with the levels `low`, `high`
   and `max`: `GLM-5.4$high`. Without `$level` the model runs at `max`; another account
   provider of ZCode is written in full,
   `account:zai-team-coding-plan/GLM-5.3$low`. A level other than these three makes the job
   fail at launch. ZCode runs its default model without a word when it does not know the model
   of a route, so the gateway compares the model the run reports with the route: a job that ran
   on another model fails with `zcode ran <model> instead of <model>` as an ordinary error. The
   template gives every ZCode route the `model_key` of
   its model, the same key the OpenCode and Cline routes of that model carry, so a review of a
   job never goes to the model that wrote it, whichever harness served that model.

4. **Usage.** The `zai-coding-plan` pool can read the 5-hour and weekly limits of the plan from
   the Z.AI usage API. Uncomment these lines under the pool:

   ```toml
     [pools.usage]
     source = "zai-coding-plan"  # read the plan's usage from the Z.AI usage API
     api_key_env = "ZAI_CODING_PLAN_API_KEY"
     windows = { five_hour = "5h", weekly = "week" }
   ```

   `ZAI_CODING_PLAN_API_KEY` holds a coding plan API key. Like the sign-in variables, it is
   read from the environment of the gateway and never stored.

The first job in a new gateway home takes a few seconds longer: ZCode prepares the profile
(`zcode-home`, about 80 MB) on first use. Tools started by the job see that profile as their
user profile: Git still reads your global configuration, because it goes by `HOMEDRIVE` and
`HOMEPATH`, while programs that keep their settings in the user profile do not see yours.

## Backup and restore

`agent-router backup` copies the gateway database (`agent-router.sqlite` in the
gateway home directory) using SQLite's online backup API, so the copy is consistent
even while the gateway is running and writing. The backup covers the database
contents: job history, ratings, classifier votes, calibrations and the spend ledger.
It runs locally and needs no running gateway:

```powershell
agent-router backup
```

Without a path the backup is written to
`<gateway home>\backups\agent-router-<UTC YYYYMMDD-HHMMSS>.sqlite`. With a path,
that file is the target:

```powershell
agent-router backup D:/agent-router-backups/snapshot.sqlite
```

A target that is the live database or its `-wal`, `-shm` or `-journal` file, under
any spelling of the path, is refused with `bad_backup_target` before anything is
written.

`--keep N` (N at least 1) prunes older timestamp-named backups in the target
directory after a successful backup, keeping the newest N by filename; files that
are not agent-router timestamped backups are left alone:

```powershell
agent-router backup --keep 14
```

What the backup does not cover:

- `config.toml` and price files (`prices-*.toml`) are separate files next to the
  database; copy them yourself if you need them.
- The two token files are secrets and are never part of the backup; if you lose
  them, `agent-router init` creates them again.
- Job directories `jobs/<job-id>/` with attempt logs and isolated job worktrees
  (`worktrees/` by default) are not included.
- The gateway logs `serve.log` and `serve.log.1`, `serve.log.2`, `serve.log.3` are
  not included.

To restore from a backup:

1. Stop the gateway (end the `agent-router serve` process).
2. Replace `agent-router.sqlite` in the gateway home directory with the backup copy.
3. Remove `agent-router.sqlite-wal` and `agent-router.sqlite-shm` next to it, if
   they exist.
4. Start the gateway again with `agent-router serve`.

**Scheduled backups.** To back up every night on Windows, create a scheduled task
(the path is the one `uv tool dir --bin` prints):

```powershell
schtasks /create /tn "agent-router-backup" /sc daily /st 03:00 `
  /tr '"%USERPROFILE%\.local\bin\agent-router.exe" backup --keep 14'
```

The same on Linux and macOS with cron (adjust the path to your install):

```cron
0 3 * * * "$HOME/.local/bin/agent-router" backup --keep 14
```

Because the backup is consistent while the gateway writes, neither schedule needs
to stop `agent-router serve`. If you set `AGENT_ROUTER_HOME`, set it in the
scheduled task or crontab environment too.

## Downgrade

SQLite schema migrations are one-way. When an older build opens a database with schema version N
and supports only versions up to M, where N is greater than M, it reads the schema version and
refuses the database before changing anything in it. `serve` and other commands that open the
store exit with code 1; `export` also fails with code 1. The error contains:

```text
database schema is version N, this build supports up to M: upgrade agent-router or restore a backup taken with this version
```

Upgrading from 0.8.x to 0.9.0 moves the job store to schema 19, and a 0.8 build then refuses to
open it. The backup taken before the upgrade is the only way back to 0.8. The per-job reasoning
effort update moves schema 19 to 20, and the task domain update moves it to 21 by adding four
nullable task-domain columns. The route-health query update moves it to 22 by adding an attempts
index; older builds refuse the upgraded database in the same way.

To return to an older release, use the backup taken before the upgrade:

1. Stop the gateway.
2. Reinstall the older release over the uv tool installation, replacing `<version>` with the
   release number:

   ```powershell
   uv tool install --force open-agent-router==<version>
   ```

3. Follow [Backup and restore](#backup-and-restore) to replace `agent-router.sqlite` with the
   backup taken before the upgrade and remove its `-wal` and `-shm` sidecars. If you changed
   `config.toml` or price files for the newer release, restore the copies made before upgrading
   as well.
4. Start the older build:

   ```powershell
   agent-router serve
   ```

## Uninstall

Follow these steps in order. The last step is an explicit choice to keep or delete the gateway
home and its data.

1. **Stop the gateway.** If `agent-router serve` runs in a terminal, press Ctrl+C there. If
   the built-in Windows autostart runs it, end the `agent-router.exe` process. For the Linux
   `systemd --user` unit from section 5, run:

   ```bash
   systemctl --user stop agent-router.service
   ```

   Check that the gateway has stopped:

   ```powershell
   agent-router status
   ```

   The command must print `gateway unavailable: check that agent-router serve is running` and
   exit with code 5.

2. **Remove autostart.** On Windows, remove the scheduled task and hidden launcher belonging to
   this installation:

   ```powershell
   agent-router autostart remove
   ```

   The `agent-router autostart` command is available only on Windows. For the Linux `systemd
   --user` unit from section 5, disable it and remove its unit file:

   ```bash
   systemctl --user disable agent-router.service
   ```

   ```bash
   rm ~/.config/systemd/user/agent-router.service
   ```

   ```bash
   systemctl --user daemon-reload
   ```

3. **Remove the MCP registration** from each harness where you added it, for either stdio or
   HTTP. The registration settings are in [MCP.md](MCP.md#connecting-a-harness).

   - Claude Code (repeat in each project or scope where it was registered):

     ```bash
     claude mcp remove agent-router
     ```

   - Codex:

     ```bash
     codex mcp remove agent-router
     ```

   - OpenCode: delete the `agent-router` entry under `mcp` or `mcp.servers` in the
     `opencode.json` where you added it.
   - Cline: delete `agent-router` under `mcpServers` in its MCP settings.
   - Kimi Code: delete `agent-router` under `mcpServers` in `~/.kimi-code/mcp.json`.
   - ZCode: delete `agent-router` under `mcpServers` in `~/.agents/mcp.json` or the project's
     `.agents/mcp.json`.

   Close or restart each harness so that any stdio `agent-router mcp` process from the old
   installation exits.

4. **Remove the delegation skill.** Delete the `agent-router-delegate` directory from each
   skills directory where you copied it in section 9:

   - `$HOME/.claude/skills/agent-router-delegate`
   - `$HOME/.kimi-code/skills/agent-router-delegate`
   - `$HOME/.config/opencode/skills/agent-router-delegate`
   - `$HOME/.cline/skills/agent-router-delegate`
   - `$HOME/.agents/skills/agent-router-delegate` (or `$HOME/.codex/skills/agent-router-delegate`
     with older Codex versions)
   - `$HOME/.zcode/skills/agent-router-delegate`

5. **Uninstall the tool** installed with `uv tool install`:

   ```powershell
   uv tool uninstall open-agent-router
   ```

6. **Choose whether to keep or delete the gateway home.** Keep it if you may reinstall or
   downgrade: this preserves `config.toml`, price files, `client.token`, `admin.token`, the
   database with job history and ratings, and all other local state. No further command is
   needed.

   To delete all local gateway data instead, first copy anything you need. The default directory
   is:

   - Windows: `%LOCALAPPDATA%\agent-router\agent-router`
   - Linux: `~/.config/agent-router`
   - macOS: `~/Library/Application Support/agent-router`

   If `AGENT_ROUTER_HOME` is set, its directory is the gateway home instead; the path printed by
   `init` is authoritative. The directory contains the configuration and tokens, `agent-router.sqlite`, database backups in `backups/`,
   job prompts, results, attempt logs and revert patches in `jobs/`, `serve.log` and its rotated
   logs, and the `zcode-home/` profile when ZCode is used. Isolated job worktrees are in
   `worktrees/` by default; deleting them discards their uncommitted output but keeps their
   branches. A custom `tasks.worktree_dir` outside the gateway home is separate.

   Delete the default directory with the command for your OS. PowerShell on Windows:

   ```powershell
   Remove-Item -Recurse -Force "$env:LOCALAPPDATA\agent-router\agent-router"
   ```

   Linux:

   ```bash
   rm -rf ~/.config/agent-router
   ```

   macOS:

   ```bash
   rm -rf "$HOME/Library/Application Support/agent-router"
   ```

## Not available yet

- Routing from within Cline and OpenCode (as a model provider) is planned.
- Cline runs with the owner's data directory: every run through the gateway adds a job to Cline's
  history.

## Troubleshooting

See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for more failure cases and detailed recovery steps.

| Symptom | What to do |
|---|---|
| `no config at …: run agent-router init first` | `init` was not run for this gateway home directory (`AGENT_ROUTER_HOME`) |
| `config error: …` | A TOML typo or an invalid value; the error text names the field |
| Code `5`, “gateway unavailable” | `agent-router serve` is not running, or another port is used (`AGENT_ROUTER_URL`) |
| Code `6`, “request denied” | The directory is outside `allowed_roots`, the route is disabled, or the queue is full |
| `Live …: failed` | Run the harness manually with the same model: authentication usually has not been completed |
| `zcode is not signed in for headless runs` | The gateway's environment lacks `ZCODE_CREDENTIALS_FILE` or `ZCODE_CREDENTIAL_SECRET`, or the CLI sign-in was never made: see [ZCode](#11-zcode-zai-glm-coding-plan) |
| `Warning: harness zcode is not signed in for its jobs` from `doctor`, while jobs run | The check reads the environment of the command itself. When a start script or a service unit gives the variables to the gateway, run `doctor` through it. Do not set the variables at user or machine level to silence the warning: the ZCode desktop app inherits them and its sign-in fails |
| `zcode ran <model> instead of <model>` | ZCode does not know the model of the route and silently used its default one: correct the model in `[[routes]]` |
| `status`: “no data” | The window is not calibrated (step 7) |
| `shim argument contains an unsafe character '#'` | OpenCode is installed as `opencode.cmd` (npm), and a model with effort `#variant` is not passed through `.cmd`. Specify the `.exe` directly: `[backends.opencode] executable = ".../npm/node_modules/@opencode/cli/bin/opencode.exe"` (the path is in the last line of `opencode.cmd`) |
| `variant unavailable for opencode-go/<model>: <variant>` | The model does not have this effort. See the model's `reasoning_options` in `~/.cache/opencode/models.json`; if empty, do not add a `#…` suffix |
