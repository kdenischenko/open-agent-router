# Task profile

The gateway records a shadow profile for each submitted job: the kind of work (`work`), up to six
skill tags, and an optional scope. Profiles are observation data only. They do not change the tier,
score, route choice, or execution of a job.

## Declaring a profile

The HTTP `POST /api/v1/jobs` body, the MCP `submit_job` tool, and the CLI accept an optional
`task_profile` with this shape:

```json
{
  "work": "fix",
  "skills": ["python", "testing"],
  "scope": "multi_file"
}
```

`work` is one of `implement`, `fix`, `refactor`, `review`, `research`, `content`, `ops`, or `smoke`.
A skill is a distinct lowercase tag matching `[a-z0-9-]{1,32}`; unknown specialty tags are allowed.
`scope` is `single_file`, `multi_file`, or `multi_module`, and may be omitted. The gateway assigns
`source = "caller"` and the current taxonomy version. Invalid declarations are rejected with
`422 bad_task_profile`.

CLI example:

```bash
agent-router run --work fix --skill python --skill testing --scope multi_file \
  "Repair the failing parser tests"
```

## Automatic extraction

Without a caller declaration, a single background worker extracts the profile after submit. It has
its own queue and never occupies or delays a job executor. With no `[task_profile]` configuration,
local keyword and mode rules produce a `source = "rules"` profile immediately when the worker
reaches the job. Queue overflow also falls back to rules.

An OpenAI-compatible cloud extractor is configured as follows:

```toml
[task_profile]
kind = "openai"
url = "https://opencode.ai/inference/go/openai/v1"
model = "qwen3.8-flash"
api_key_env = "OPENCODE_GO_API_KEY"
timeout_s = 8
```

The gateway posts to `{url}/chat/completions` with a strict JSON schema, temperature zero, the
prompt limited to 6,000 characters and the resolved brief limited to 3,000. The API key is read
from the named environment variable on every call and is never stored. A stable
`x-opencode-session: task-profile-<job-id>` header is included, as required by OpenCode Go. Remote
URLs must use HTTPS and name a key variable; loopback URLs may omit it.

A successful model answer has `source = "extractor"`. Timeout, HTTP failure, malformed JSON, a
missing key or another extractor failure produces the rules profile instead and records the error
code (`timeout`, `http_<status>`, `bad_answer`, `no_api_key`, or `unavailable`) plus latency. None
of these failures rejects or delays the job. The model receives task text, so configure a cloud
extractor only for jobs whose prompt and brief may be sent to that provider.

## Local Markdown briefs

When the prompt names local `.md` paths, the gateway resolves them relative to the job directory
and, if different, the repository root. Absolute paths are accepted only inside those roots. Paths
outside the roots, including links that lead outside, are not read. At most 12,000 characters are
kept across all referenced files.

The profile records `brief_resolved` (`all`, `partial`, or `none`), the number of references, and
the SHA-256 of the resolved text. The database never stores the brief text itself. The bounded text
is written to `jobs/<job-id>/brief.md`, next to the existing `prompt.md`, and is removed by the
normal job purge.

`GET /api/v1/jobs/{id}` and `agent-router result <id> --json` include `task_profile` when it is
available, or `null` while no profile has been recorded. Existing `kind` remains an independent
request hint with its original meaning.

## Report

`agent-router profile report` shows distributions of `work`, skills and source, followed by
outcomes for each model family × work cell. `--json` returns the same aggregates for offline
analysis.

Each outcome has `n`, `rated_n`, `good_share`, `technical_failures` and
`technical_failure_share`. Quality and reliability are deliberately separate: `good_share` uses
only the latest explicit ratings of jobs without a technical failure, while the technical share
counts `executor_error`, `timeout`, `limit`, `no_route` and `gateway_restarted` across the job and
its attempts. An earlier failed attempt counts even when a later route completes the job. A bad
rating attached to a technical failure is not treated as evidence of poor domain quality. Jobs
without a final route are grouped under `unrouted`, so `no_route` remains visible.

Cells with `n < 5` have `low_sample = true` in JSON and an `(n<5)` marker in text. These are
observational aggregates, not a model ranking: work mix, route assignment and missing ratings can
all confound comparisons.
