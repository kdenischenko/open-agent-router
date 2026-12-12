# Glossary

**provider** — the vendor that owns a subscription's limits (Anthropic, Moonshot, OpenAI, OpenCode,
Z.AI). A pool is one subscription with a provider: its windows track that subscription's limits.

**harness** — the runtime a job runs in (Claude Code, Kimi CLI, OpenCode CLI, Codex, Cline,
ZCode). A harness adds spend records to the journal; it never limits anything itself — limits
belong to pools.

**usage source** — where a pool reads the used share of its windows from, for example a vendor
usage endpoint. A source reports fields with a fraction and a reset time; the pool maps those
fields onto its window ids (see `[pools.usage]` in [docs/INSTALL.md](docs/INSTALL.md)).

**task profile** — what a job is about: its kind of work, skill tags and scope, declared by the
caller or extracted from the prompt. It is shadow data: recorded and reported, never used for
routing (see [docs/TASK_PROFILE.md](docs/TASK_PROFILE.md)).

**health check** — a status (`ok`, `warn` or `fail`) the gateway computes from what it already
records, such as classifier votes, usage reads, sink deliveries or the job queue. A change of
status is published as a `health.changed` event.
