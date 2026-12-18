# Feature status ledger

This page lists existing gateway features with known limitations. It does not list planned features
or ordinary setup failures. Every caveat has evidence in the repository or in an open issue.

Statuses:

- **broken** — the feature cannot do its documented job.
- **half-baked** — the feature is incomplete across supported cases.
- **works with caveats** — the feature is usable within documented limits or with a workaround.

| Feature | Status | What is wrong | Where documented |
|---|---|---|---|
| Gateway on Linux and macOS | half-baked | The test suite runs on both platforms, but the gateway has not been run live on either one. | [Platforms](../README.md#platforms); open issue “Live check on Linux or macOS” |
| MCP tool interface | half-baked | Tools have no output schemas or annotations; results are JSON text and errors do not expose a machine-readable retry signal. | `src/agent_router/mcp_server.py`; open issue “Declare MCP output schemas and tool annotations and return errors as structured content” |
| Content-refusal detection | half-baked | A typed refusal takes precedence over limit and provider-error classification, including structured server errors reported by adapters. OpenCode and Codex report provider content refusals from typed codes; Claude, Kimi, Cline and ZCode can surface them as ordinary harness errors. | [Attempt outcomes and refusals](DESIGN.md); `src/agent_router/adapters/opencode.py`; `src/agent_router/adapters/codex.py` |
| Unavailable-model avoidance | works with caveats | Typed subscription exhaustion wins over 429/5xx statuses; without it, structured adapter-reported server errors and provider 5xx responses or service messages win over subscription wording, while bare rate limits are ordinary errors and create no mark or pool block. Persistent marks expire after their TTL and apply only to the exact route and observed model; caller-pinned or approved routes can still run, and adapters without a typed unavailable-model code cannot create a mark. | [Model availability](DESIGN.md); `src/agent_router/dispatcher.py`; `src/agent_router/jobstore.py` |
| Configuration changes and gateway restart | works with caveats | Configuration is read only at startup, so a change needs a restart; `restart --drain` lets running jobs finish first, while a plain stop still leaves them failed or partial. | [5. Start the gateway](INSTALL.md#5-start-the-gateway); [Commands](../README.md#commands) |
| Job completion status | works with caveats | A harness that exits successfully with non-empty text is reported as completed even when its answer asks for input or says the work is unfinished. The job's `work_state` carries the agent's own report, but the gateway does not verify it: it comes from a footer line, is `unverified` when that line is missing or malformed, and is recorded only for jobs that completed. | [Work state](DESIGN.md); [Agent-reported work state](MCP.md) |
| Working-tree change attribution | works with caveats | Jobs share the caller's working tree; outside edits can be attributed to a job, and concurrent commits can make its recorded HEAD measurement invalid. | [Security](../README.md#security); open issue “Run write jobs in their own git worktree” |
| Partial write-job recovery | works with caveats | A partial job is not retried automatically, and constructing a continuation from its prompt, logs and diff is manual. | Open issue “Continue a partial job as a new job” |
| Codex automatic usage reads | works with caveats | The Codex app-server protocol is experimental; a protocol change can stop automatic reads and leave affected windows on journal figures or manual calibration. | [Usage sources do not refresh](TROUBLESHOOTING.md#usage-sources-do-not-refresh) |
| Counter-based spend tracking | works with caveats | A route that inherits `counter` is not counted when its pool counter cannot see that harness or the pool has no counter; use `spend = "journal"` instead. | [Commands](../README.md#commands) |
| Cline spend tracking | works with caveats | Cline does not report job costs; without a configured price table, its spending is not counted toward the pool's limit share. | [Configure `config.toml`](INSTALL.md#4-configure-configtoml) |
| Manual usage calibration | works with caveats | A manually calibrated fixed window has no expected pace, and a percent pool without an automatic feed keeps its last value until the next calibration. | [Calibrate limits](INSTALL.md#7-calibrate-limits) |
| Write-job revert | works with caveats | Patches are capped at 20 MiB per attempt; changed submodule gitlinks cannot be reverted, later edits or HEAD movement are refused, and plugin storage backends are unsupported. | [Undo a write job](../README.md#undo-a-write-job) |
| Read-result file publication | works with caveats | If the gateway restarts mid-attempt, recovery can attribute a result published by the gateway to the job as a working-tree change. | [Save read results to a file](../README.md#save-read-results-to-a-file) |
| Credential redaction | works with caveats | Opaque tokens and truncated credential fragments can remain visible; prompts, answers, working files and raw harness logs are not masked. | [Security](../README.md#security) |
| Write-job filesystem confinement | works with caveats | Several harnesses have no documented setting that confines auto-approved writes to the job directory; their write jobs can change any file the user can touch. | [Keeping writes inside the job directory](INSTALL.md#keeping-writes-inside-the-job-directory); [Security](../README.md#security) |
