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
| Content-refusal detection | half-baked | Only the OpenCode adapter reports provider content refusals; other adapters can surface them as ordinary harness errors. | `src/agent_router/adapters/opencode.py`; open issue “Tell a content refusal from an unavailable model and keep availability marks across restarts” |
| Unavailable-model avoidance | works with caveats | Route cooldowns for unavailable models live only in dispatcher memory, so a restart clears them and the route can be tried again. | `src/agent_router/dispatcher.py`; open issue “Tell a content refusal from an unavailable model and keep availability marks across restarts” |
| Configuration changes and gateway restart | works with caveats | Configuration is read only at startup; stopping the gateway stops running attempts and leaves their jobs failed or partial. | [Create the config and tokens](INSTALL.md#3-create-the-config-and-tokens); open issue “Restart the gateway without losing running jobs” |
| Review-job results | works with caveats | Reviews return free text without typed findings, so callers must parse prose and cannot distinguish evidence-backed findings. | Open issue “Parse review results as typed findings and mark blocking findings without evidence” |
| Job completion status | works with caveats | A harness that exits successfully with non-empty text is reported as completed even when its answer asks for input or says the work is unfinished. | Open issue “Record the agent's own work state next to the exit code” |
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
