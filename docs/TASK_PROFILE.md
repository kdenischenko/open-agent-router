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

Local rules run at submit for every job, including jobs with a caller declaration. Each
configured extractor has its own bounded background queue and receives the same prompt and
resolved brief. One slow provider does not hold up the others or occupy a job executor.

```toml
[task_profile]
primary = "local"

[[task_profile.extractors]]
id = "local"
kind = "openai"
url = "http://127.0.0.1:1234/v1"
model = "local-model"
timeout_s = 8

[[task_profile.extractors]]
id = "cloud"
kind = "openai"
url = "https://opencode.ai/inference/go/openai/v1"
model = "qwen3.8-flash"
api_key_env = "OPENCODE_GO_API_KEY"
timeout_s = 8
```

Extractor IDs must be unique. The gateway reserves `rules` and `caller`. The first entry
is primary by default. A single extractor can still be configured by placing its fields
directly in `[task_profile]`, with the implicit ID `default`.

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
available. Selection prefers the caller, a successful primary, the first other successful
extractor in configuration order, then rules. Request `GET /api/v1/jobs/{id}?verbose=true` or run
`agent-router result <id> --verbose` to see all rows. With `--verbose --json`, they appear in
`task_profiles`.

## Report

`agent-router profile report` shows distributions of `work`, skills and source, followed by
outcomes for each model family × work cell. `--json` returns the same aggregates for offline
analysis.

The distributions count each job once. Extractor statistics give the error and timeout shares
and median latency in milliseconds. Each pair is compared on jobs with both successful profiles.
Work agreement uses exact matches. Skill agreement is mean Jaccard similarity, with two empty
sets counting as a match.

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

## Issue plan block

An issue that is meant to be submitted as a job without a person in the loop carries its routing
fields in one machine-readable block, so no program parses prose and a malformed plan is refused
before it reaches the gateway. The gateway reads neither issues nor labels; `agent-router plan
check` is the only reader.

### Workflow

1. The planner writes the signals first and derives the tier from them; `rationale` records why.
   A migration or a breaking API change requires `strong`. `cheap` needs a full recipe, existing
   tests for code and one module at most; the rest is `standard`. Code is `work` `implement`,
   `fix` or `refactor`; for `content`, `ops`, `smoke`, `review` and `research` the rule about
   existing tests does not apply. A stricter tier than the signals require is valid: the planner
   may be cautious.
2. Where the signals do not settle the tier, the issue is `ready: false` with the open decision
   in `blockers`, and it is not submitted.
3. The labels `tier:<tier>` and `ready-for-agent` mirror the block. The orchestrator runs
   `agent-router plan check` on the issue body, checks that the labels agree with the block and
   passes `--tier`, `--work` and `--scope` to the gateway. An issue whose block does not validate
   is not submitted.

The block is the caller's declaration: its tier arrives as the caller's `--tier`, and its `work`
and `scope` as the caller's task profile, which replaces the extracted one. The order of the tier
sources and the selection of the profile do not change.

### Grammar

The block is one fenced `json` block under the `## Classification` heading of the issue body,
with exactly these top-level keys:

| Key | Value |
|---|---|
| `schema` | `issue-plan/1` |
| `tier` | `cheap`, `standard` or `strong` |
| `work` | `implement`, `fix`, `refactor`, `review`, `research`, `content`, `ops` or `smoke` |
| `scope` | `single_file`, `multi_file` or `multi_module`: the size of the change |
| `ready` | boolean; `false` when `blockers` is not empty |
| `blockers` | array of non-empty strings naming what keeps the issue from being ready |
| `priority` | `high`, `normal` or `low` |
| `signals` | object with `api_change` (`none`, `additive`, `breaking`), `migration` (boolean), `tests_exist` (boolean), `recipe` (`full`, `partial`) and `modules` (array of strings) |
| `rationale` | a non-empty string of at most 500 characters |

`signals.modules` names the modules the change touches: the stem of one Python file under
`src/agent_router` each, without the `.py` suffix (`cli`, `plan_block`). It is checked only as a
non-empty string, and a repeated name makes the block invalid; the command does not look for the
file. `scope` and `modules` are independent and are not cross-checked.

A document that is not a JSON object, unknown keys, missing keys, values outside the vocabularies
or of the wrong type, an empty or too long `rationale`, a repeated name in `signals.modules` and
`ready: false` without a named blocker make the block invalid.

```json
{
  "schema": "issue-plan/1",
  "tier": "standard",
  "work": "implement",
  "scope": "multi_module",
  "ready": true,
  "blockers": [],
  "priority": "normal",
  "signals": {
    "api_change": "additive",
    "migration": false,
    "tests_exist": false,
    "recipe": "full",
    "modules": ["cli", "plan_block"]
  },
  "rationale": "New module, CLI command, tests and docs; additive CLI, no API change"
}
```

### Checking

```
agent-router plan check FILE [--json]
```

`FILE` is a UTF-8 Markdown file with the issue body, and it is the only thing the command reads:
it needs no gateway and no configuration, and standard input is not supported. The path must be an
existing file; anything else stops the command with a usage error.

The command finds the block, exits `0` and prints its `tier`, `work`, `scope` and `ready`. With
`--json` it prints the parsed plan. A valid block with `ready: false` passes too; the orchestrator
reads `ready` and does not submit the issue.

A fault exits `1` and prints its code; with `--json` the output is
`{"error": "<code>", "detail": "<text>"}`:

| Code | Fault |
|---|---|
| `plan_block_missing` | no `## Classification` heading, or no fenced `json` block under it |
| `plan_block_ambiguous` | more than one heading, or more than one block |
| `plan_block_invalid` | the block does not match the grammar; the detail names the key or the field |
| `plan_block_blocked` | `ready: true` with a non-empty `blockers` |
| `plan_block_tier_mismatch` | a tier the signals do not allow: one other than `strong` with a migration or a breaking API change, or `cheap` with an API change, a migration, a partial recipe, no existing tests for code or more than one module |

A block with several faults reports the first fault in the order of the table. A file that cannot
be read or is not UTF-8 is reported as `read_error`. Comparing the block with the labels of the
issue and submitting a job from it are not part of the command.
