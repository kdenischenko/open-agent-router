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
