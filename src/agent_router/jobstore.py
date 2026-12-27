"""Job store: the JobStore protocol and a SQLite implementation."""

from __future__ import annotations

import builtins
import contextlib
import json
import os
import re
import shutil
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from pathlib import Path
from typing import Any, Protocol

from agent_router import worktree as git_worktree
from agent_router.adapters.base import (
    WORK_STATE_INPUT_MAX_CHARS,
    WORK_STATE_INPUTS_MAX,
    WORK_STATES,
)
from agent_router.clock import to_utc
from agent_router.config import ConfigError, StorageSettings, Tier
from agent_router.jobs import (
    OUTCOMES,
    Attempt,
    AttemptResult,
    Job,
    JobRequest,
    Rating,
    Status,
    TierLabelJob,
    Vote,
    VoteRow,
)
from agent_router.policy import PoolBlock
from agent_router.projects import job_project
from agent_router.review_findings import review_findings_from_data, review_findings_to_data
from agent_router.route_report import AttemptSample, JobSample
from agent_router.spend import SpendBucket, SpendEntry, SpendTotal
from agent_router.store import STORAGE_GROUP, SqliteStore, Store, from_us, plugin_call, to_us
from agent_router.task_profile import (
    DEFAULT_DOMAIN_CONFIDENCE_FLOOR,
    TaskProfile,
    TaskProfileRecord,
    select_profile,
)
from agent_router.task_profile_report import ProfileSample

_JOB_DIR_NAME = re.compile(r"j_[0-9a-f]{12}")


def _remove_readonly(function, path, _exc) -> None:
    os.chmod(path, os.stat(path).st_mode | stat.S_IWRITE)
    function(path)


@dataclass(frozen=True)
class GatewayUsage:
    """Pool usage through the gateway: jobs, seconds, attempt and proxy-request tokens."""

    jobs: int
    seconds: float
    tokens: int
    proxy_tokens: int = 0


class JobStore(Protocol):
    """The core knows only this protocol."""

    def create(self, job: Job, task_profile: TaskProfileRecord | None = None) -> None: ...

    def put_task_profile(self, record: TaskProfileRecord) -> None: ...

    def task_profile(
        self,
        job_id: str,
        *,
        domain_confidence_floor: float = DEFAULT_DOMAIN_CONFIDENCE_FLOOR,
    ) -> TaskProfileRecord | None: ...

    def task_profile_samples(
        self, *, domain_confidence_floor: float = DEFAULT_DOMAIN_CONFIDENCE_FLOOR
    ) -> builtins.list[ProfileSample]: ...

    def profile_records(self, job_id: str | None = None) -> builtins.list[TaskProfileRecord]: ...

    def record_optimizer(self, job_id: str, n: int, data: dict) -> None: ...

    def optimizer_recent(self) -> builtins.list[bool]: ...

    def optimizer_history(
        self, job_id: str | None = None, *, before: datetime | None = None
    ) -> Iterable[Sequence[Any]]: ...

    def optimizer_report_rows(self) -> Iterable[Sequence[Any]]: ...

    def get(self, job_id: str) -> Job | None: ...

    def by_request_id(self, caller: str, request_id: str) -> Job | None:
        """The job stored with this idempotency key; None when there is none."""
        ...

    def update(self, job: Job) -> None: ...

    def finished_write_jobs(self) -> builtins.list[Job]:
        """Finished write jobs with a route and at least one recorded changed file."""
        ...

    def list(self, status: Status | None = None, limit: int = 50) -> builtins.list[Job]:
        """Jobs, newest first."""
        ...

    def search(
        self,
        *,
        status: Status | None = None,
        route: str | None = None,
        caller: str | None = None,
        project: str | None = None,
        q: str | None = None,
        tier_source: str | None = None,
        sort: str = "newest",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[builtins.list[Job], int]:
        """One sorted page of the jobs matching every given filter, with the total match count."""
        ...

    def purge(
        self,
        before: datetime,
        jobs_dir: Path,
        dry_run: bool = False,
        *,
        counter_samples_before: datetime | None = None,
        worktrees_dir: Path | None = None,
    ) -> (
        tuple[builtins.list[str], builtins.list[Path]]
        | tuple[builtins.list[str], builtins.list[Path], int, int]
    ):
        """Delete old jobs and requested usage history; return ids, failures and usage counts."""
        ...

    def queued(self, limit: int, after: str | None = None) -> builtins.list[Job]:
        """Queued jobs in creation order; `after` is the id of the last one seen."""
        ...

    def classifier_agreement(self, limit: int = 500) -> tuple[int, int]: ...

    def count_waiting(self) -> int:
        """How many jobs are in `queued` and `awaiting_approval`."""
        ...

    def add_attempt(self, a: Attempt) -> None: ...

    def start_attempt(self, job: Job, a: Attempt) -> None:
        """The attempt row and the job row are one transaction."""
        ...

    def update_attempt(self, a: Attempt, spend: SpendEntry | None = None) -> bool: ...

    def attempts(self, job_id: str) -> builtins.list[Attempt]: ...

    def add_rating(self, r: Rating) -> None: ...

    def last_rating(self, job_id: str) -> Rating | None:
        """Latest rating for the whole job; None when there are none."""
        ...

    def label_tier(self, job_id: str, should_tier: Tier, at: datetime) -> tuple[Rating, bool]:
        """Store only a tier label, preserving the outcome; the flag marks a no-op repeat."""
        ...

    def tier_label_jobs(
        self,
        *,
        kind: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        unlabelled: bool = True,
        limit: int = 50,
    ) -> builtins.list[TierLabelJob]:
        """Finished jobs with votes, oldest first, optionally only those without a tier label."""
        ...

    def add_vote(self, job_id: str, vote: Vote, at: datetime) -> None: ...

    def votes(self, job_id: str) -> builtins.list[Vote]: ...

    def votes_since(
        self, since: datetime, offline: bool | None = None
    ) -> builtins.list[VoteRow]: ...

    def route_samples_since(
        self, since: datetime
    ) -> tuple[builtins.list[JobSample], builtins.list[AttemptSample]]:
        """Finished jobs and attempts since a moment, for the route scorecard."""
        ...

    def prompts_since(self, since: datetime) -> builtins.list[tuple[str, str]]: ...

    def add_block(self, block: PoolBlock, job_id: str | None) -> PoolBlock:
        """Blocks the pool; an active block's deadline is never shortened. Returns the active
        block."""
        ...

    def active_blocks(self, now: datetime) -> dict[str, PoolBlock]: ...

    def clear_block(self, pool: str) -> None: ...

    def expire_blocks(self, now: datetime) -> builtins.list[str]:
        """Drops expired blocks; returns the pools that reopened."""
        ...

    def close(self) -> None: ...

    def usage_since(self, pool: str, since: datetime | None) -> GatewayUsage: ...

    def add_spend(self, e: SpendEntry) -> bool: ...

    def spend_since(self, pool: str, since: datetime | None) -> SpendTotal: ...

    def spend_buckets(
        self, pool: str, starts: Sequence[datetime], until: datetime
    ) -> builtins.list[SpendBucket]:
        """Non-empty buckets between consecutive starts; the end is exclusive."""
        ...

    def limit_hits_in_row(self, pool: str) -> int:
        """Limit-hit attempts finished after the pool's last successful attempt."""
        ...

    def route_errors_in_row(self, route: str) -> tuple[int, datetime | None]:
        """Error attempts finished after the route's last successful attempt, and the last one's
        finish time; None when the count is 0. Content-rejected attempts are not counted."""
        ...

    def mark_model_unavailable(
        self,
        route: str,
        model: str,
        marked_at: datetime,
        until: datetime,
        *,
        configured_model: str | None = None,
    ) -> None:
        """Exclude this exact route and model unless a later success is already recorded.

        A success without an observed model uses `configured_model`; a direct caller that omits it
        uses the mark's model. An older mark never replaces a newer one.
        """
        ...

    def clear_model_unavailable(self, route: str, model: str, succeeded_at: datetime) -> None:
        """Clear a mark that began before the successful attempt finished."""
        ...

    def active_model_unavailable(self, now: datetime) -> dict[tuple[str, str], datetime]:
        """Unexpired availability marks keyed by route and exact model."""
        ...


_SCHEMA_V2 = (
    """
    CREATE TABLE jobs (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        finished_at INTEGER,
        data TEXT NOT NULL
    )
    """,
    "CREATE INDEX jobs_status ON jobs (status, created_at, seq)",
    "CREATE INDEX jobs_created ON jobs (created_at, seq)",
    """
    CREATE TABLE attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id TEXT NOT NULL,
        n INTEGER NOT NULL,
        route TEXT NOT NULL,
        pool TEXT NOT NULL,
        started_at INTEGER NOT NULL,
        finished_at INTEGER,
        outcome TEXT,
        duration_s REAL,
        tokens_in INTEGER,
        tokens_out INTEGER,
        cost_usd REAL,
        head_before TEXT,
        tree_before TEXT,
        log_tail TEXT,
        pid INTEGER,
        exe_name TEXT,
        UNIQUE (job_id, n)
    )
    """,
    "CREATE INDEX attempts_pool ON attempts (pool, started_at)",
    """
    CREATE TABLE pool_blocks (
        pool TEXT PRIMARY KEY,
        until INTEGER NOT NULL,
        reason TEXT NOT NULL,
        job_id TEXT
    )
    """,
)

_SCHEMA_V5 = (
    "ALTER TABLE attempts ADD COLUMN spend_source TEXT",
    """
    CREATE TABLE spend (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pool TEXT NOT NULL,
        at INTEGER NOT NULL,
        source TEXT NOT NULL,
        route TEXT NOT NULL,
        tokens_in INTEGER,
        tokens_out INTEGER,
        cost_usd REAL,
        estimated INTEGER NOT NULL,
        prices_version TEXT,
        ref_id TEXT NOT NULL,
        ref_n INTEGER NOT NULL,
        UNIQUE (source, ref_id, ref_n)
    )
    """,
    "CREATE INDEX spend_pool_at ON spend (pool, at)",
)

_SCHEMA_V6 = ("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",)

_SCHEMA_V7 = ("ALTER TABLE attempts ADD COLUMN decision TEXT",)

_SCHEMA_V8 = (
    """
    CREATE TABLE ratings (
        id INTEGER PRIMARY KEY,
        job_id TEXT NOT NULL,
        value TEXT NOT NULL,
        should_tier TEXT,
        by TEXT,
        note_sha256 TEXT,
        note_chars INTEGER,
        at TEXT NOT NULL
    )
    """,
    "CREATE INDEX ratings_job_id ON ratings (job_id, id)",
)

_SCHEMA_V9 = (
    "ALTER TABLE counter_samples ADD COLUMN scale_hash TEXT",
    "ALTER TABLE attempts ADD COLUMN cost_estimated INTEGER",
)

_SCHEMA_V10 = (
    """
    CREATE TABLE classifier_votes (
        id INTEGER PRIMARY KEY,
        job_id TEXT NOT NULL,
        classifier_id TEXT NOT NULL,
        model TEXT NOT NULL,
        tier TEXT,
        confidence REAL,
        latency_ms INTEGER,
        error TEXT,
        offline INTEGER NOT NULL DEFAULT 0,
        at TEXT NOT NULL
    )
    """,
    "CREATE INDEX classifier_votes_job ON classifier_votes (job_id)",
)

# (request_caller, request_id) is the idempotency key of a submit; a NULL request_id never
# collides because SQLite treats NULLs as distinct in a UNIQUE index
_SCHEMA_V11 = (
    "ALTER TABLE jobs ADD COLUMN request_caller TEXT",
    "ALTER TABLE jobs ADD COLUMN request_id TEXT",
    "CREATE UNIQUE INDEX jobs_request ON jobs (request_caller, request_id)",
)

_SCHEMA_V13 = (
    """
    CREATE TABLE task_profiles (
        job_id TEXT NOT NULL,
        work TEXT NOT NULL,
        skills TEXT NOT NULL,
        scope TEXT,
        source TEXT NOT NULL,
        taxonomy_version TEXT NOT NULL,
        extractor_version TEXT NOT NULL,
        brief_resolved TEXT NOT NULL,
        brief_count INTEGER NOT NULL,
        brief_sha256 TEXT,
        extractor_error TEXT,
        extractor_latency_ms INTEGER,
        extractor_id TEXT NOT NULL,
        priority INTEGER NOT NULL,
        PRIMARY KEY(job_id, extractor_id)
    )
    """,
    """CREATE TABLE optimizer_decisions (
        seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL, n INTEGER NOT NULL,
        actual_route TEXT, optimizer_route TEXT, work TEXT, work_source TEXT,
        reason TEXT NOT NULL, formula_version INTEGER NOT NULL,
        exploring INTEGER, candidates TEXT NOT NULL
    )""",
    "CREATE INDEX optimizer_job ON optimizer_decisions(job_id, n)",
    "CREATE INDEX task_profiles_work ON task_profiles (work, source)",
)

_SCHEMA_V16 = (
    "ALTER TABLE attempts ADD COLUMN observed_model TEXT",
    "ALTER TABLE attempts ADD COLUMN model_evidence TEXT NOT NULL DEFAULT 'unknown'",
)

_SCHEMA_V17 = (
    """
    CREATE TABLE model_unavailable_marks (
        route TEXT NOT NULL,
        model TEXT NOT NULL,
        marked_at INTEGER NOT NULL,
        until INTEGER NOT NULL,
        PRIMARY KEY (route, model)
    )
    """,
)

_SCHEMA_V19 = (
    """
    CREATE TABLE ratings_v19 (
        id INTEGER PRIMARY KEY,
        job_id TEXT NOT NULL,
        value TEXT,
        should_tier TEXT,
        by TEXT,
        note_sha256 TEXT,
        note_chars INTEGER,
        at TEXT NOT NULL
    )
    """,
    "INSERT INTO ratings_v19 SELECT * FROM ratings",
    "DROP TABLE ratings",
    "ALTER TABLE ratings_v19 RENAME TO ratings",
    "CREATE INDEX ratings_job_id ON ratings (job_id, id)",
)

_SCHEMA_V20 = (
    "ALTER TABLE attempts ADD COLUMN effort_sent TEXT",
    "ALTER TABLE attempts ADD COLUMN effort_not_sent_reason TEXT",
)

_SCHEMA_V21 = (
    "ALTER TABLE task_profiles ADD COLUMN domain TEXT",
    "ALTER TABLE task_profiles ADD COLUMN domain_source TEXT",
    "ALTER TABLE task_profiles ADD COLUMN domain_confidence REAL",
    "ALTER TABLE task_profiles ADD COLUMN domain_reason TEXT",
)

_SCHEMA_V22 = (
    "CREATE INDEX IF NOT EXISTS attempts_route ON attempts (route, outcome, finished_at)",
)


def _newer(alias: str, condition: str = "") -> str:
    """SQL: an observation of the candidate's window recorded after the candidate."""
    return (
        f"EXISTS (SELECT 1 FROM observations AS {alias}"
        f" WHERE {alias}.pool = candidate.pool AND {alias}.window = candidate.window"
        f" AND ({alias}.observed_at > candidate.observed_at OR"
        f" ({alias}.observed_at = candidate.observed_at AND {alias}.id > candidate.id))"
        f"{condition})"
    )


def _purgeable_observations() -> str:
    """SQL selecting observations older than the cutoff that the ledger no longer needs.

    The ledger reads the latest observation of a window, the latest window length a usage
    source reported, and the reset a usage source reported for the period before the current
    one, so an old observation stays while it is the newest of any of these.
    """
    provider = " AND {0}.source != 'manual'"
    newer_length = _newer(
        "lengthy", provider.format("lengthy") + " AND lengthy.length_s IS NOT NULL"
    )
    same_reset = _newer(
        "same", provider.format("same") + " AND same.resets_at = candidate.resets_at"
    )
    # two later periods mean the candidate's reset no longer measures the current period
    later_periods = _newer(
        "later",
        provider.format("later")
        + " AND later.resets_at > candidate.resets_at AND "
        + _newer(
            "latest",
            provider.format("latest") + " AND latest.resets_at > later.resets_at",
        ),
    )
    return (
        "SELECT id FROM observations AS candidate WHERE candidate.observed_at < ?"
        f" AND {_newer('newer')}"
        " AND (candidate.length_s IS NULL OR candidate.source = 'manual'"
        f" OR {newer_length})"
        " AND (candidate.source = 'manual' OR candidate.resets_at IS NULL"
        f" OR {same_reset} OR {later_periods})"
    )


def migrate_jobs_schema(store: Store) -> None:
    """Migrates the SQLite schema to the latest version; called by both the job store and the
    gateway."""
    store.migrate(2, _SCHEMA_V2)
    store.migrate(3, ["ALTER TABLE attempts ADD COLUMN result TEXT"])
    store.migrate(4, ["ALTER TABLE attempts ADD COLUMN proc_started REAL"])
    store.migrate(5, _SCHEMA_V5)
    store.migrate(6, _SCHEMA_V6)
    store.migrate(7, _SCHEMA_V7)
    store.migrate(8, _SCHEMA_V8)
    store.migrate(9, _SCHEMA_V9)
    store.migrate(10, _SCHEMA_V10)
    store.migrate(11, _SCHEMA_V11)
    store.migrate(12, ["ALTER TABLE observations ADD COLUMN length_s INTEGER"])
    store.migrate(13, _SCHEMA_V13)
    store.migrate(14, ["ALTER TABLE attempts ADD COLUMN containment TEXT"])
    store.migrate(15, ["ALTER TABLE attempts ADD COLUMN patch_unavailable TEXT"])
    store.migrate(16, _SCHEMA_V16)
    store.migrate(17, ["ALTER TABLE attempts ADD COLUMN session_id TEXT"])
    store.migrate(18, _SCHEMA_V17)
    store.migrate(19, _SCHEMA_V19)
    store.migrate(20, _SCHEMA_V20)
    store.migrate(21, _SCHEMA_V21)
    store.migrate(22, _SCHEMA_V22)
    # a new migration also raises store.LATEST_SCHEMA


_ATTEMPT_COLUMNS_BASE = (
    "job_id, n, route, pool, started_at, finished_at, outcome, duration_s, tokens_in,"
    " tokens_out, cost_usd, head_before, tree_before, log_tail, pid, exe_name, proc_started,"
    " result, spend_source, decision, cost_estimated, patch_unavailable"
)
_ATTEMPT_COLUMNS = _ATTEMPT_COLUMNS_BASE
_STORED_ATTEMPT_COLUMNS = (
    _ATTEMPT_COLUMNS
    + ", containment, observed_model, model_evidence, session_id,"
    + " effort_sent, effort_not_sent_reason"
)

_SPEND_COLUMNS = (
    "pool, at, source, route, tokens_in, tokens_out, cost_usd, estimated, prices_version,"
    " ref_id, ref_n"
)


def _us(moment: datetime | None) -> int | None:
    return None if moment is None else to_us(moment)


def _moment(value: int | None) -> datetime | None:
    return None if value is None else from_us(value)


def _result_data(result: AttemptResult | None) -> str | None:
    if result is None:
        return None
    return json.dumps(
        {
            "outcome": result.outcome,
            "text": result.text,
            "error": result.error,
            "limit_reset_at": _us(result.limit_reset_at),
            "changed": None if result.changed is None else list(result.changed),
            "head_moved": result.head_moved,
            "changes_unknown": result.changes_unknown,
            "survived": result.survived,
            "model_unavailable": result.model_unavailable,
            "content_rejected": result.content_rejected,
            "refusal": result.refusal,
            "timeout_kind": result.timeout_kind,
            "resumed": result.resumed,
            "resume_failed": result.resume_failed,
            "work_state": result.work_state,
            "work_state_inputs": list(result.work_state_inputs),
            "work_state_provenance": result.work_state_provenance,
        },
        ensure_ascii=False,
    )


def _attempt_result(raw: str | None) -> AttemptResult | None:
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        outcome = data["outcome"]
        reset = data["limit_reset_at"]
        changed = data["changed"]
        if outcome not in OUTCOMES:
            return None
        if reset is not None and (isinstance(reset, bool) or not isinstance(reset, int)):
            return None
        if changed is not None and not (
            isinstance(changed, list) and all(isinstance(name, str) for name in changed)
        ):
            return None
        flags = (data["head_moved"], data["changes_unknown"], data["survived"])
        if not all(isinstance(flag, bool) for flag in flags):
            return None
        unavailable = data.get("model_unavailable", False)
        rejected = data.get("content_rejected", False)
        if not isinstance(unavailable, bool) or not isinstance(rejected, bool):
            return None
        refusal = data.get("refusal")
        if refusal not in (None, "content_refused", "model_unavailable"):
            return None
        timeout_kind = data.get("timeout_kind")
        if timeout_kind not in (None, "hard", "idle"):
            return None
        if not all(isinstance(data[key], (str, type(None))) for key in ("text", "error")):
            return None
        work_state = data.get("work_state", "unverified")
        provenance = data.get("work_state_provenance")
        inputs = data.get("work_state_inputs", [])
        if work_state not in WORK_STATES or provenance not in (None, "typed", "footer_unverified"):
            return None
        if (
            not isinstance(inputs, list)
            or len(inputs) > WORK_STATE_INPUTS_MAX
            or not all(
                isinstance(item, str)
                and bool(item.strip())
                and len(item) <= WORK_STATE_INPUT_MAX_CHARS
                for item in inputs
            )
        ):
            return None
        return AttemptResult(
            outcome=outcome,
            text=data["text"],
            error=data["error"],
            limit_reset_at=None if reset is None else from_us(reset),
            changed=None if changed is None else tuple(changed),
            head_moved=data["head_moved"],
            changes_unknown=data["changes_unknown"],
            survived=data["survived"],
            model_unavailable=unavailable,
            content_rejected=rejected,
            refusal=refusal,
            timeout_kind=timeout_kind if outcome == "timeout" else None,
            resumed=data.get("resumed", False) is True,
            resume_failed=data.get("resume_failed", False) is True,
            work_state=work_state,
            work_state_inputs=tuple(inputs),
            work_state_provenance=provenance,
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def _decision_data(decision: dict | None) -> str | None:
    if decision is None:
        return None
    return json.dumps(decision, ensure_ascii=False)


def _decision(raw: str | None) -> dict | None:
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _job_data(job: Job) -> str:
    request = job.request
    data = {
        "request": {
            "prompt": request.prompt,
            "cwd": str(request.cwd),
            "mode": request.mode,
            "tier": request.tier,
            "kind": request.kind,
            "caller": request.caller,
            "route": request.route,
            "timeout_s": request.timeout_s,
            "effort": request.effort,
            "excluded_pools": sorted(request.excluded_pools),
            "preferred_routes": list(request.preferred_routes),
            "review_of": request.review_of,
            "structured_findings": request.structured_findings,
            "resume_of": request.resume_of,
            "request_id": request.request_id,
            "result_path": request.result_path,
            "overwrite": request.overwrite,
            "isolation": request.isolation,
            "task_profile": None
            if request.task_profile is None
            else {
                "work": request.task_profile.work,
                "skills": list(request.task_profile.skills),
                "scope": request.task_profile.scope,
                "domain": request.task_profile.domain,
                "domain_source": request.task_profile.domain_source,
                "domain_confidence": request.task_profile.domain_confidence,
                "domain_reason": request.task_profile.domain_reason,
                "source": request.task_profile.source,
                "taxonomy_version": request.task_profile.taxonomy_version,
            },
        },
        "tier": job.tier,
        "tier_source": job.tier_source,
        "repo_root": None if job.repo_root is None else str(job.repo_root),
        "worktree_project": job.worktree_project,
        "resume_session_id": job.resume_session_id,
        "worktree_path": None if job.worktree_path is None else str(job.worktree_path),
        "worktree_cwd": None if job.worktree_cwd is None else str(job.worktree_cwd),
        "worktree_branch": job.worktree_branch,
        "base_commit": job.base_commit,
        "route": job.route,
        "reason": job.reason,
        "approval_route": job.approval_route,
        "approval_deadline": _us(job.approval_deadline),
        "approved_route": job.approved_route,
        "had_refusal": job.had_refusal,
        "excluded_routes": sorted(job.excluded_routes),
        "excluded_pools": sorted(job.excluded_pools),
        "cancel_requested": job.cancel_requested,
        "text": job.text,
        "work_state": job.work_state,
        "work_state_inputs": list(job.work_state_inputs),
        "work_state_provenance": job.work_state_provenance,
        "result_size": job.result_size,
        "result_head": job.result_head,
        "review_findings": review_findings_to_data(job.review_findings),
        "changed_files": None if job.changed_files is None else list(job.changed_files),
        "violations": list(job.violations),
        "error_code": job.error_code,
        "error_message": job.error_message,
        "classifier_tier": job.classifier_tier,
        "classifier_confidence": job.classifier_confidence,
        "runner": job.runner,
        "same_model": job.same_model,
        "prompt_sha256": job.prompt_sha256,
        "prompt_chars": job.prompt_chars,
        "tier_pending": job.tier_pending,
        "inferred_model_group": job.inferred_model_group,
        "inferred_pool": job.inferred_pool,
    }
    if request.mode == "write":
        data["no_changes"] = job.no_changes
    return json.dumps(data, ensure_ascii=False)


def _job(row: Sequence[Any]) -> Job:
    job_id, status, created_at, finished_at, raw = row
    data = json.loads(raw)
    request = data["request"]
    changed = data["changed_files"]
    return Job(
        id=job_id,
        request=JobRequest(
            prompt=request["prompt"],
            cwd=Path(request["cwd"]),
            mode=request["mode"],
            tier=request["tier"],
            kind=request["kind"],
            caller=request["caller"],
            route=request["route"],
            timeout_s=request["timeout_s"],
            effort=request.get("effort"),
            excluded_pools=frozenset(request.get("excluded_pools", [])),
            preferred_routes=tuple(request.get("preferred_routes", [])),
            review_of=request.get("review_of"),
            structured_findings=bool(request.get("structured_findings", False)),
            resume_of=request.get("resume_of"),
            request_id=request.get("request_id"),
            result_path=request.get("result_path"),
            overwrite=request.get("overwrite", False),
            isolation=request.get("isolation"),
            task_profile=None
            if request.get("task_profile") is None
            else TaskProfile(**request["task_profile"]),
        ),
        status=status,
        tier=data["tier"],
        tier_source=data["tier_source"],
        repo_root=None if data["repo_root"] is None else Path(data["repo_root"]),
        worktree_project=data.get("worktree_project"),
        resume_session_id=data.get("resume_session_id"),
        worktree_path=None if data.get("worktree_path") is None else Path(data["worktree_path"]),
        worktree_cwd=None if data.get("worktree_cwd") is None else Path(data["worktree_cwd"]),
        worktree_branch=data.get("worktree_branch"),
        base_commit=data.get("base_commit"),
        route=data["route"],
        reason=data["reason"],
        approval_route=data["approval_route"],
        approval_deadline=_moment(data["approval_deadline"]),
        approved_route=data["approved_route"],
        had_refusal=bool(data["had_refusal"]),
        excluded_routes=frozenset(data["excluded_routes"]),
        excluded_pools=frozenset(data["excluded_pools"]),
        cancel_requested=bool(data["cancel_requested"]),
        text=data["text"],
        work_state=data.get("work_state"),
        work_state_inputs=tuple(data.get("work_state_inputs", [])),
        work_state_provenance=data.get("work_state_provenance"),
        result_size=data.get("result_size"),
        result_head=data.get("result_head"),
        review_findings=review_findings_from_data(data.get("review_findings")),
        changed_files=None if changed is None else tuple(changed),
        no_changes=data.get("no_changes"),
        violations=tuple(data["violations"]),
        error_code=data["error_code"],
        error_message=data["error_message"],
        classifier_tier=data["classifier_tier"],
        classifier_confidence=data["classifier_confidence"],
        runner=data["runner"],
        same_model=bool(data.get("same_model", False)),
        created_at=from_us(created_at),
        finished_at=_moment(finished_at),
        prompt_sha256=data.get("prompt_sha256"),
        prompt_chars=data.get("prompt_chars"),
        tier_pending=bool(data.get("tier_pending", False)),
        inferred_model_group=data.get("inferred_model_group"),
        inferred_pool=data.get("inferred_pool"),
    )


def _attempt_values(a: Attempt) -> tuple[Any, ...]:
    tree = None
    if a.tree_before is not None:
        tree = json.dumps({path: list(state) for path, state in a.tree_before.items()})
    return (
        a.job_id,
        a.n,
        a.route,
        a.pool,
        to_us(a.started_at),
        _us(a.finished_at),
        a.outcome,
        a.duration_s,
        a.tokens_in,
        a.tokens_out,
        a.cost_usd,
        a.head_before,
        tree,
        a.log_tail,
        a.pid,
        a.exe_name,
        a.proc_started,
        _result_data(a.result),
        a.spend_source,
        _decision_data(a.decision),
        int(a.cost_estimated),
        a.patch_unavailable,
        a.containment,
        a.observed_model,
        a.model_evidence,
        a.session_id,
        a.effort_sent,
        a.effort_not_sent_reason,
    )


def _attempt(row: Sequence[Any]) -> Attempt:
    tree = None
    if row[12] is not None:
        tree = {
            path: (str(state[0]), int(state[1]), int(state[2]))
            for path, state in json.loads(row[12]).items()
        }
    return Attempt(
        job_id=row[0],
        n=row[1],
        route=row[2],
        pool=row[3],
        started_at=from_us(row[4]),
        finished_at=_moment(row[5]),
        outcome=row[6],
        duration_s=row[7],
        tokens_in=row[8],
        tokens_out=row[9],
        cost_usd=row[10],
        head_before=row[11],
        tree_before=tree,
        log_tail=row[13],
        pid=row[14],
        exe_name=row[15],
        proc_started=row[16],
        result=_attempt_result(row[17]),
        spend_source=row[18],
        decision=_decision(row[19]),
        cost_estimated=bool(row[20]),
        patch_unavailable=row[21],
        containment=row[22] if len(row) > 22 else None,
        observed_model=row[23] if len(row) > 23 else None,
        model_evidence=row[24] if len(row) > 24 else "unknown",
        session_id=row[25] if len(row) > 25 else None,
        effort_sent=row[26] if len(row) > 26 else None,
        effort_not_sent_reason=row[27] if len(row) > 27 else None,
    )


def _spend_values(e: SpendEntry) -> tuple[Any, ...]:
    return (
        e.pool,
        to_us(e.at),
        e.source,
        e.route,
        e.tokens_in,
        e.tokens_out,
        e.cost_usd,
        int(e.estimated),
        e.prices_version,
        e.ref_id,
        e.ref_n,
    )


_RATING_COLUMNS = "job_id, value, should_tier, by, note_sha256, note_chars, at"


def _rating_values(r: Rating) -> tuple[Any, ...]:
    return (
        r.job_id,
        r.value,
        r.should_tier,
        r.by,
        r.note_sha256,
        r.note_chars,
        to_utc(r.at).isoformat(),
    )


def _rating(row: Sequence[Any]) -> Rating:
    return Rating(
        job_id=row[0],
        value=row[1],
        should_tier=row[2],
        by=row[3],
        note_sha256=row[4],
        note_chars=row[5],
        at=datetime.fromisoformat(row[6]),
    )


_VOTE_COLUMNS = "classifier_id, model, tier, confidence, latency_ms, error, offline"


def _vote(row: Sequence[Any]) -> Vote:
    return Vote(
        classifier_id=row[0],
        model=row[1],
        tier=row[2],
        confidence=row[3],
        latency_ms=row[4],
        error=row[5],
        offline=bool(row[6]),
    )


_PROFILE_ORDER = (
    "CASE WHEN extractor_id = 'caller' THEN 0 WHEN source = 'extractor' "
    "AND extractor_error IS NULL THEN 1 WHEN extractor_id = 'rules' THEN 2 ELSE 3 END, priority"
)

_TASK_PROFILE_COLUMNS = (
    "job_id, work, skills, scope, source, taxonomy_version, extractor_version,"
    " brief_resolved, brief_count, brief_sha256, extractor_error, extractor_latency_ms,"
    " extractor_id, priority, domain, domain_source, domain_confidence, domain_reason"
)


def _task_profile_values(record: TaskProfileRecord) -> tuple[Any, ...]:
    profile = record.profile
    return (
        record.job_id,
        profile.work,
        json.dumps(profile.skills, ensure_ascii=False),
        profile.scope,
        profile.source,
        profile.taxonomy_version,
        record.extractor_version,
        record.brief_resolved,
        record.brief_count,
        record.brief_sha256,
        record.extractor_error,
        record.extractor_latency_ms,
        record.extractor_id,
        record.priority,
        profile.domain,
        profile.domain_source,
        profile.domain_confidence,
        profile.domain_reason,
    )


def _put_task_profile(conn: Any, record: TaskProfileRecord) -> None:
    assignments = ", ".join(
        f"{name} = excluded.{name}" for name in _TASK_PROFILE_COLUMNS.split(", ")[1:]
    )
    conn.execute(
        f"INSERT INTO task_profiles ({_TASK_PROFILE_COLUMNS})"
        f" VALUES ({', '.join('?' for _ in range(18))})"
        f" ON CONFLICT(job_id, extractor_id) DO UPDATE SET {assignments}",
        _task_profile_values(record),
    )


def _task_profile(row: Sequence[Any]) -> TaskProfileRecord:
    return TaskProfileRecord(
        job_id=row[0],
        profile=TaskProfile(
            work=row[1],
            skills=tuple(json.loads(row[2])),
            scope=row[3],
            source=row[4],
            taxonomy_version=row[5],
            domain=row[14],
            domain_source=row[15],
            domain_confidence=row[16],
            domain_reason=row[17],
        ),
        extractor_version=row[6],
        brief_resolved=row[7],
        brief_count=row[8],
        brief_sha256=row[9],
        extractor_error=row[10],
        extractor_latency_ms=row[11],
        extractor_id=row[12],
        priority=row[13],
    )


class SqliteJobStore:
    """Jobs, attempts, spend, and pool blocks in the observation store's SQLite file."""

    _JOB_COLUMNS = "id, status, created_at, finished_at, data"

    def __init__(self, store: SqliteStore) -> None:
        self._store = store
        migrate_jobs_schema(store)

    def close(self) -> None:
        """Connections belong to SqliteStore — there is nothing to close here."""

    # --- jobs -------------------------------------------------------------------

    def create(self, job: Job, task_profile: TaskProfileRecord | None = None) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                f"INSERT INTO jobs ({self._JOB_COLUMNS}, request_caller, request_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    job.id,
                    job.status,
                    to_us(job.created_at),
                    _us(job.finished_at),
                    _job_data(job),
                    job.request.caller or "",
                    job.request.request_id,
                ),
            )
            if task_profile is not None:
                _put_task_profile(conn, task_profile)

    def put_task_profile(self, record: TaskProfileRecord) -> None:
        with self._store.transaction() as conn:
            if conn.execute("SELECT 1 FROM jobs WHERE id=?", (record.job_id,)).fetchone():
                _put_task_profile(conn, record)

    def task_profile(
        self,
        job_id: str,
        *,
        domain_confidence_floor: float = DEFAULT_DOMAIN_CONFIDENCE_FLOOR,
    ) -> TaskProfileRecord | None:
        rows = self._store.connection().execute(
            f"SELECT {_TASK_PROFILE_COLUMNS} FROM task_profiles WHERE job_id = ?"
            f" ORDER BY {_PROFILE_ORDER}",
            (job_id,),
        )
        return select_profile(
            (_task_profile(row) for row in rows),
            domain_confidence_floor=domain_confidence_floor,
        )

    def record_optimizer(self, job_id: str, n: int, data: dict) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO optimizer_decisions(job_id,n,actual_route,optimizer_route,"
                "work,work_source,reason,formula_version,exploring,candidates)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    n,
                    data["actual"],
                    data["selected"],
                    data.get("work"),
                    data.get("work_source"),
                    data["reason"],
                    data["version"],
                    data.get("exploring"),
                    json.dumps(data["candidates"], allow_nan=False),
                ),
            )

    def optimizer_recent(self) -> builtins.list[bool]:
        rows = self._store.connection().execute(
            "SELECT exploring FROM optimizer_decisions WHERE optimizer_route IS NOT NULL"
            " ORDER BY seq DESC LIMIT 100"
        )
        return [bool(row[0]) for row in reversed(rows.fetchall())]

    def optimizer_report_rows(self):
        return self._store.connection().execute(
            "SELECT d.actual_route,d.optimizer_route,d.reason,d.candidates,j.status,a.outcome,"
            "(SELECT value FROM ratings WHERE job_id=j.id ORDER BY id DESC LIMIT 1),"
            "json_extract(j.data, '$.route') FROM optimizer_decisions d "
            "JOIN jobs j ON j.id=d.job_id "
            "LEFT JOIN attempts a ON a.job_id=d.job_id AND a.n=d.n AND a.route=d.actual_route "
            "AND d.seq=(SELECT MAX(last.seq) FROM optimizer_decisions last WHERE "
            "last.job_id=d.job_id AND last.n=d.n) ORDER BY d.seq"
        )

    def optimizer_history(self, job_id: str | None = None, *, before: datetime | None = None):
        query = (
            "SELECT j.id, j.status, json_extract(j.data,'$.route'), json_extract(j.data,'$.tier'), "
            "json_extract(j.data,'$.request.mode'), json_extract(j.data,'$.error_code'), "
            "(SELECT work FROM task_profiles WHERE job_id=j.id "
            f"ORDER BY {_PROFILE_ORDER} LIMIT 1), "
            "(SELECT value FROM ratings WHERE job_id=j.id ORDER BY id DESC LIMIT 1), "
            "a.route,a.pool,a.outcome,a.tokens_in,a.tokens_out,a.n, "
            "json_extract(j.data,'$.work_state'), "
            "EXISTS (SELECT 1 FROM ratings r WHERE r.job_id=j.id) "
            "FROM jobs j LEFT JOIN attempts a ON a.job_id=j.id WHERE j.finished_at IS NOT NULL"
        )
        params = []
        if job_id is not None:
            query += " AND j.id=?"
            params.append(job_id)
        if before is not None:
            query += " AND j.finished_at<=?"
            params.append(to_us(before))
        return self._store.connection().execute(query, params)

    def profile_records(self, job_id: str | None = None) -> builtins.list[TaskProfileRecord]:
        query = f"SELECT {_TASK_PROFILE_COLUMNS} FROM task_profiles"
        params = () if job_id is None else (job_id,)
        if params:
            query += " WHERE job_id = ?"
        rows = self._store.connection().execute(
            query + f" ORDER BY job_id, {_PROFILE_ORDER}", params
        )
        return [_task_profile(row) for row in rows]

    def get(self, job_id: str) -> Job | None:
        row = (
            self._store.connection()
            .execute(f"SELECT {self._JOB_COLUMNS} FROM jobs WHERE id = ?", (job_id,))
            .fetchone()
        )
        return None if row is None else _job(row)

    def by_request_id(self, caller: str, request_id: str) -> Job | None:
        row = (
            self._store.connection()
            .execute(
                f"SELECT {self._JOB_COLUMNS} FROM jobs WHERE request_caller = ? AND request_id = ?",
                (caller, request_id),
            )
            .fetchone()
        )
        return None if row is None else _job(row)

    def update(self, job: Job) -> None:
        with self._store.transaction() as conn:
            done = conn.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, data = ? WHERE id = ?",
                (job.status, _us(job.finished_at), _job_data(job), job.id),
            )
            if done.rowcount != 1:
                raise KeyError(job.id)

    def finished_write_jobs(self) -> builtins.list[Job]:
        rows = self._store.connection().execute(
            f"SELECT {self._JOB_COLUMNS} FROM jobs WHERE finished_at IS NOT NULL"
            " AND json_extract(data, '$.request.mode') = 'write'"
            " AND json_extract(data, '$.route') IS NOT NULL"
            " AND json_array_length(json_extract(data, '$.changed_files')) > 0"
            " ORDER BY created_at DESC, seq DESC"
        )
        return [_job(row) for row in rows.fetchall()]

    def list(self, status: Status | None = None, limit: int = 50) -> builtins.list[Job]:
        conn = self._store.connection()
        if status is None:
            rows = conn.execute(
                f"SELECT {self._JOB_COLUMNS} FROM jobs ORDER BY created_at DESC, seq DESC LIMIT ?",
                (int(limit),),
            )
        else:
            rows = conn.execute(
                f"SELECT {self._JOB_COLUMNS} FROM jobs WHERE status = ?"
                " ORDER BY created_at DESC, seq DESC LIMIT ?",
                (status, int(limit)),
            )
        return [_job(row) for row in rows.fetchall()]

    def search(
        self,
        *,
        status: Status | None = None,
        route: str | None = None,
        caller: str | None = None,
        project: str | None = None,
        q: str | None = None,
        tier_source: str | None = None,
        sort: str = "newest",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[builtins.list[Job], int]:
        conditions: list[str] = []
        params: list[Any] = []
        if status is not None:
            conditions.append("status = ?")
            params.append(status)
        if route is not None:
            conditions.append(
                "(json_extract(data, '$.route') = ?"
                " OR json_extract(data, '$.approval_route') = ?"
                " OR json_extract(data, '$.approved_route') = ?)"
            )
            params.extend((route, route, route))
        if caller is not None:
            conditions.append("json_extract(data, '$.request.caller') = ?")
            params.append(caller)
        if tier_source is not None:
            conditions.append("json_extract(data, '$.tier_source') = ?")
            params.append(tier_source)
        if project is not None:
            conditions.append(
                "job_project(json_extract(data, '$.repo_root'),"
                " json_extract(data, '$.request.cwd'),"
                " json_extract(data, '$.worktree_project')) = ?"
            )
            params.append(project.casefold())
        if q is not None:
            conditions.append(
                "(id = ? OR instr(lower(json_extract(data, '$.request.prompt')), lower(?)) > 0)"
            )
            params.extend((q, q))
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        order = {
            "oldest": "created_at ASC, seq ASC",
            "duration": (
                "finished_at IS NULL ASC, (finished_at - created_at) DESC,"
                " created_at DESC, seq DESC"
            ),
        }.get(sort, "created_at DESC, seq DESC")
        conn = self._store.connection()
        if project is not None:
            conn.create_function(
                "job_project",
                3,
                lambda root, cwd, project: job_project(root, cwd, project)[0].casefold(),
            )
        total = int(conn.execute(f"SELECT COUNT(*) FROM jobs{where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT {self._JOB_COLUMNS} FROM jobs{where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, int(limit), int(offset)),
        )
        return [_job(row) for row in rows.fetchall()], total

    def purge(
        self,
        before: datetime,
        jobs_dir: Path,
        dry_run: bool = False,
        *,
        counter_samples_before: datetime | None = None,
        worktrees_dir: Path | None = None,
    ) -> (
        tuple[builtins.list[str], builtins.list[Path]]
        | tuple[builtins.list[str], builtins.list[Path], int, int]
    ):
        moment = to_us(before)
        condition = (
            "COALESCE(finished_at, created_at) < ? AND status IN"
            " ('completed', 'partial', 'failed', 'declined', 'cancelled')"
        )
        query = f"SELECT id, data FROM jobs WHERE {condition} ORDER BY created_at, seq"
        rows = self._store.connection().execute(query, (moment,)).fetchall()
        job_ids = [row[0] for row in rows]
        isolated = []
        for job_id, raw in rows:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if data.get("worktree_path") is not None:
                isolated.append(
                    (
                        job_id,
                        Path(data["worktree_path"]),
                        Path(data["repo_root"]),
                        data.get("worktree_branch"),
                    )
                )
        failed_dirs = []
        if not dry_run:
            blocked = set()
            if worktrees_dir is not None:
                for job_id, path, root, branch in isolated:
                    try:
                        git_worktree.remove_isolated(path, root, branch)
                    except (OSError, git_worktree.WorktreeError):
                        blocked.add(job_id)
                        failed_dirs.append(path)
            job_ids = [job_id for job_id in job_ids if job_id not in blocked]
            if job_ids:
                with self._store.transaction() as conn:
                    for job_id in job_ids:
                        for table in (
                            "attempts",
                            "ratings",
                            "classifier_votes",
                            "task_profiles",
                            "optimizer_decisions",
                        ):
                            conn.execute(
                                f"DELETE FROM {table} WHERE job_id IN"
                                f" (SELECT id FROM jobs WHERE {condition} AND id = ?)",
                                (moment, job_id),
                            )
                        conn.execute(
                            f"DELETE FROM jobs WHERE {condition} AND id = ?",
                            (moment, job_id),
                        )
        if not dry_run:
            for job_id in job_ids:
                directory = Path(jobs_dir) / job_id
                try:
                    with contextlib.suppress(FileNotFoundError):
                        shutil.rmtree(directory, onexc=_remove_readonly)
                except OSError:
                    failed_dirs.append(directory)
            if worktrees_dir is not None:
                with contextlib.suppress(FileNotFoundError):
                    for staged in sorted(Path(worktrees_dir).iterdir()):
                        if (
                            staged.is_symlink()
                            or not staged.is_dir()
                            or not staged.name.startswith(".removing-j_")
                        ):
                            continue
                        job_id = staged.name.removeprefix(".removing-")
                        row = (
                            self._store.connection()
                            .execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,))
                            .fetchone()
                        )
                        if row is not None:
                            continue
                        try:
                            git_worktree.remove_staged(staged)
                        except (OSError, git_worktree.WorktreeError):
                            failed_dirs.append(staged)

        purged_ids = set(job_ids)
        cutoff = moment / 1_000_000
        # Sweeping retries failed removals without a schema change and also cleans up after crashes
        # and older versions.
        with contextlib.suppress(FileNotFoundError):
            for directory in sorted(Path(jobs_dir).iterdir()):
                job_id = directory.name
                if job_id in purged_ids or _JOB_DIR_NAME.fullmatch(job_id) is None:
                    continue
                if directory.is_symlink() or not directory.is_dir():
                    continue
                row = (
                    self._store.connection()
                    .execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,))
                    .fetchone()
                )
                if row is not None:
                    continue
                try:
                    newest_mtime = max(
                        (path.stat().st_mtime for path in directory.rglob("*") if path.is_file()),
                        default=directory.stat().st_mtime,
                    )
                    if newest_mtime >= cutoff:
                        continue
                    if dry_run:
                        job_ids.append(job_id)
                    else:
                        shutil.rmtree(directory, onexc=_remove_readonly)
                        job_ids.append(job_id)
                except FileNotFoundError:
                    continue
                except OSError:
                    failed_dirs.append(directory)
        if counter_samples_before is None:
            return job_ids, failed_dirs
        observations, samples = self.purge_usage(before, counter_samples_before, dry_run=dry_run)
        return job_ids, failed_dirs, observations, samples

    def purge_usage(
        self, before: datetime, counter_samples_before: datetime, dry_run: bool = False
    ) -> tuple[int, int]:
        moment = to_us(before)
        counter_moment = to_us(counter_samples_before)
        observation_ids = _purgeable_observations()
        sample_condition = "sampled_at < ?"
        if dry_run:
            conn = self._store.connection()
            observations = conn.execute(
                f"SELECT COUNT(*) FROM observations WHERE id IN ({observation_ids})", (moment,)
            ).fetchone()[0]
            samples = conn.execute(
                f"SELECT COUNT(*) FROM counter_samples WHERE {sample_condition}",
                (counter_moment,),
            ).fetchone()[0]
            return int(observations), int(samples)
        with self._store.transaction() as conn:
            observations = conn.execute(
                f"DELETE FROM observations WHERE id IN ({observation_ids})", (moment,)
            ).rowcount
            samples = conn.execute(
                f"DELETE FROM counter_samples WHERE {sample_condition}", (counter_moment,)
            ).rowcount
        return observations, samples

    def queued(self, limit: int, after: str | None = None) -> builtins.list[Job]:
        conn = self._store.connection()
        place = None
        if after is not None:
            place = conn.execute(
                "SELECT created_at, seq FROM jobs WHERE id = ?", (after,)
            ).fetchone()
        if place is None:
            rows = conn.execute(
                f"SELECT {self._JOB_COLUMNS} FROM jobs WHERE status = 'queued'"
                " ORDER BY created_at, seq LIMIT ?",
                (int(limit),),
            )
        else:
            rows = conn.execute(
                f"SELECT {self._JOB_COLUMNS} FROM jobs WHERE status = 'queued'"
                " AND (created_at > ? OR (created_at = ? AND seq > ?))"
                " ORDER BY created_at, seq LIMIT ?",
                (place[0], place[0], place[1], int(limit)),
            )
        return [_job(row) for row in rows.fetchall()]

    def classifier_agreement(self, limit: int = 500) -> tuple[int, int]:
        row = (
            self._store.connection()
            .execute(
                "SELECT"
                " COALESCE(SUM(json_extract(data, '$.classifier_tier') ="
                " json_extract(data, '$.tier')), 0), COUNT(*)"
                " FROM ("
                " SELECT data FROM jobs"
                " WHERE json_extract(data, '$.tier_source') = 'caller'"
                " AND json_extract(data, '$.classifier_tier') IS NOT NULL"
                " ORDER BY created_at DESC, seq DESC LIMIT ?"
                ")",
                (int(limit),),
            )
            .fetchone()
        )
        return int(row[0]), int(row[1])

    def count_waiting(self) -> int:
        row = (
            self._store.connection()
            .execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'awaiting_approval')")
            .fetchone()
        )
        return int(row[0])

    # --- attempts --------------------------------------------------------------

    def add_attempt(self, a: Attempt) -> None:
        marks = ", ".join("?" * 28)
        with self._store.transaction() as conn:
            conn.execute(
                f"INSERT INTO attempts ({_STORED_ATTEMPT_COLUMNS}) VALUES ({marks})",
                _attempt_values(a),
            )

    def start_attempt(self, job: Job, a: Attempt) -> None:
        """The attempt row and the job row are one transaction."""
        marks = ", ".join("?" * 28)
        with self._store.transaction() as conn:
            done = conn.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, data = ? WHERE id = ?",
                (job.status, _us(job.finished_at), _job_data(job), job.id),
            )
            if done.rowcount != 1:
                raise KeyError(job.id)
            conn.execute(
                f"INSERT INTO attempts ({_STORED_ATTEMPT_COLUMNS}) VALUES ({marks})",
                _attempt_values(a),
            )

    @staticmethod
    def _insert_spend(conn: Any, e: SpendEntry) -> bool:
        marks = ", ".join("?" * 11)
        inserted = conn.execute(
            f"INSERT INTO spend ({_SPEND_COLUMNS}) VALUES ({marks}) ON CONFLICT DO NOTHING",
            _spend_values(e),
        )
        return inserted.rowcount == 1

    def update_attempt(self, a: Attempt, spend: SpendEntry | None = None) -> bool:
        values = _attempt_values(a)
        inserted = False
        with self._store.transaction() as conn:
            done = conn.execute(
                "UPDATE attempts SET route = ?, pool = ?, started_at = ?, finished_at = ?,"
                " outcome = ?, duration_s = ?, tokens_in = ?, tokens_out = ?, cost_usd = ?,"
                " head_before = ?, tree_before = ?, log_tail = ?, pid = ?, exe_name = ?,"
                " proc_started = ?, result = ?, spend_source = ?, decision = ?,"
                " cost_estimated = ?, patch_unavailable = ?, containment = ?,"
                " observed_model = ?, model_evidence = ?, session_id = ?,"
                " effort_sent = ?, effort_not_sent_reason = ? WHERE job_id = ? AND n = ?",
                (*values[2:], a.job_id, a.n),
            )
            if done.rowcount != 1:
                raise KeyError((a.job_id, a.n))
            if spend is not None:
                inserted = self._insert_spend(conn, spend)
        return inserted

    def attempts(self, job_id: str) -> builtins.list[Attempt]:
        rows = self._store.connection().execute(
            f"SELECT {_STORED_ATTEMPT_COLUMNS} FROM attempts WHERE job_id = ? ORDER BY n", (job_id,)
        )
        return [_attempt(row) for row in rows.fetchall()]

    # --- ratings ----------------------------------------------------------------

    def add_rating(self, r: Rating) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                f"INSERT INTO ratings ({_RATING_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                _rating_values(r),
            )

    def last_rating(self, job_id: str) -> Rating | None:
        row = (
            self._store.connection()
            .execute(
                f"SELECT {_RATING_COLUMNS} FROM ratings WHERE job_id = ? ORDER BY id DESC LIMIT 1",
                (job_id,),
            )
            .fetchone()
        )
        return None if row is None else _rating(row)

    def label_tier(self, job_id: str, should_tier: Tier, at: datetime) -> tuple[Rating, bool]:
        with self._store.transaction() as conn:
            row = conn.execute(
                f"SELECT {_RATING_COLUMNS} FROM ratings WHERE job_id = ? ORDER BY id DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            previous = None if row is None else _rating(row)
            if previous is not None and previous.should_tier == should_tier:
                return previous, True
            rating = Rating(
                job_id=job_id,
                value=None if previous is None else previous.value,
                should_tier=should_tier,
                by=None if previous is None else previous.by,
                note_sha256=None if previous is None else previous.note_sha256,
                note_chars=None if previous is None else previous.note_chars,
                at=at,
            )
            conn.execute(
                f"INSERT INTO ratings ({_RATING_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                _rating_values(rating),
            )
        return rating, False

    def tier_label_jobs(
        self,
        *,
        kind: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        unlabelled: bool = True,
        limit: int = 50,
    ) -> builtins.list[TierLabelJob]:
        conditions = [
            "j.finished_at IS NOT NULL",
            "EXISTS (SELECT 1 FROM classifier_votes v WHERE v.job_id = j.id)",
        ]
        params: list[Any] = []
        if unlabelled:
            conditions.append(
                "(SELECT r.should_tier FROM ratings r WHERE r.job_id = j.id"
                " ORDER BY r.id DESC LIMIT 1) IS NULL"
            )
        if kind is not None:
            conditions.append("json_extract(j.data, '$.request.kind') = ?")
            params.append(kind)
        if since is not None:
            conditions.append("j.created_at >= ?")
            params.append(to_us(since))
        if until is not None:
            conditions.append("j.created_at < ?")
            params.append(to_us(until))
        params.append(int(limit))
        rows = self._store.connection().execute(
            f"SELECT {self._JOB_COLUMNS},"
            " (SELECT r.should_tier FROM ratings r WHERE r.job_id = j.id"
            " ORDER BY r.id DESC LIMIT 1)"
            f" FROM jobs j WHERE {' AND '.join(conditions)}"
            " ORDER BY j.created_at, j.seq LIMIT ?",
            params,
        )
        found = []
        for row in rows.fetchall():
            job = _job(row[:5])
            found.append(TierLabelJob(job, tuple(self.votes(job.id)), row[5]))
        return found

    # --- classifier votes --------------------------------------------------------

    def add_vote(self, job_id: str, vote: Vote, at: datetime) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO classifier_votes"
                " (job_id, classifier_id, model, tier, confidence, latency_ms, error, offline, at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    vote.classifier_id,
                    vote.model,
                    vote.tier,
                    vote.confidence,
                    vote.latency_ms,
                    vote.error,
                    int(vote.offline),
                    to_utc(at).isoformat(),
                ),
            )

    def votes(self, job_id: str) -> builtins.list[Vote]:
        rows = self._store.connection().execute(
            f"SELECT {_VOTE_COLUMNS} FROM classifier_votes WHERE job_id = ? ORDER BY id",
            (job_id,),
        )
        return [_vote(row) for row in rows.fetchall()]

    def votes_since(self, since: datetime, offline: bool | None = None) -> builtins.list[VoteRow]:
        query = (
            "SELECT v.job_id, v.classifier_id, v.model, v.tier, v.confidence, v.latency_ms,"
            " v.error, v.offline, v.at, j.data, j.created_at,"
            " (SELECT r.value FROM ratings r WHERE r.job_id = v.job_id"
            "  ORDER BY r.id DESC LIMIT 1),"
            " (SELECT r.should_tier FROM ratings r WHERE r.job_id = v.job_id"
            "  ORDER BY r.id DESC LIMIT 1),"
            " (SELECT work FROM task_profiles WHERE job_id = v.job_id"
            f" ORDER BY {_PROFILE_ORDER} LIMIT 1),"
            " (SELECT scope FROM task_profiles WHERE job_id = v.job_id"
            f" ORDER BY {_PROFILE_ORDER} LIMIT 1)"
            " FROM classifier_votes v JOIN jobs j ON j.id = v.job_id"
            " WHERE v.at >= ?"
        )
        params: list[Any] = [to_utc(since).isoformat()]
        if offline is not None:
            query += " AND v.offline = ?"
            params.append(int(offline))
        query += " ORDER BY v.at, v.id"
        rows = self._store.connection().execute(query, params)
        result: list[VoteRow] = []
        for row in rows.fetchall():
            data = json.loads(row[9])
            request = data["request"]
            result.append(
                VoteRow(
                    job_id=row[0],
                    classifier_id=row[1],
                    model=row[2],
                    tier=row[3],
                    confidence=row[4],
                    latency_ms=row[5],
                    error=row[6],
                    offline=bool(row[7]),
                    at=datetime.fromisoformat(row[8]),
                    job_tier=data["tier"],
                    tier_source=data["tier_source"],
                    mode=request["mode"],
                    created_at=from_us(row[10]),
                    rating_value=row[11],
                    rating_should_tier=row[12],
                    job_kind=request.get("kind"),
                    prompt_chars=data.get("prompt_chars"),
                    profile_work=row[13],
                    profile_scope=row[14],
                )
            )
        return result

    def task_profile_samples(
        self, *, domain_confidence_floor: float = DEFAULT_DOMAIN_CONFIDENCE_FLOOR
    ) -> builtins.list[ProfileSample]:
        rows = self._store.connection().execute(
            f"SELECT {_TASK_PROFILE_COLUMNS}, json_extract(j.data, '$.route'),"
            " j.finished_at IS NOT NULL,"
            " (SELECT r.value FROM ratings r WHERE r.job_id = j.id"
            "  ORDER BY r.id DESC LIMIT 1),"
            " CASE WHEN json_extract(j.data, '$.error_code') IN"
            "   ('executor_error', 'timeout', 'limit', 'no_route', 'gateway_restarted',"
            " 'resume_unavailable')"
            "  OR EXISTS (SELECT 1 FROM attempts a WHERE a.job_id = j.id"
            "   AND a.outcome IN ('error', 'timeout', 'limit', 'gateway_restarted'))"
            "  THEN 1 ELSE 0 END"
            " FROM task_profiles p JOIN jobs j ON j.id = p.job_id"
            f" ORDER BY j.created_at, j.seq, {_PROFILE_ORDER}"
        )
        result = []
        for _job_id, group in groupby(rows, key=lambda row: row[0]):
            grouped = list(group)
            selected = select_profile(
                (_task_profile(row) for row in grouped),
                domain_confidence_floor=domain_confidence_floor,
            )
            if selected is None:
                continue
            route, terminal, rating, technical = grouped[0][18:]
            profile = selected.profile
            result.append(
                ProfileSample(
                    work=profile.work,
                    skills=profile.skills,
                    source=profile.source,
                    route=route,
                    terminal=bool(terminal),
                    rating=rating,
                    technical_failure=bool(technical),
                    domain=profile.domain,
                    domain_source=profile.domain_source,
                    domain_confidence=profile.domain_confidence,
                    domain_reason=profile.domain_reason,
                )
            )
        return result

    def prompts_since(self, since: datetime) -> builtins.list[tuple[str, str]]:
        rows = self._store.connection().execute(
            "SELECT id, data FROM jobs WHERE created_at >= ? ORDER BY created_at, seq",
            (to_us(since),),
        )
        return [(job_id, json.loads(raw)["request"]["prompt"]) for job_id, raw in rows.fetchall()]

    def route_samples_since(
        self, since: datetime
    ) -> tuple[builtins.list[JobSample], builtins.list[AttemptSample]]:
        # tokens stay None unless at least one attempt reports them; cost stays None
        # unless at least one attempt has a figure, and estimated marks estimated ones
        moment = to_us(since)
        rows = (
            self._store.connection()
            .execute(
                "SELECT j.data, j.status,"
                " (SELECT r.value FROM ratings r WHERE r.job_id = j.id"
                "  ORDER BY r.id DESC LIMIT 1),"
                " SUM(a.duration_s),"
                " CASE WHEN COUNT(a.tokens_in) + COUNT(a.tokens_out) = 0 THEN NULL"
                " ELSE SUM(COALESCE(a.tokens_in, 0) + COALESCE(a.tokens_out, 0)) END,"
                " SUM(a.cost_usd), COALESCE(MAX(a.cost_estimated), 0)"
                " FROM jobs j LEFT JOIN attempts a ON a.job_id = j.id"
                " WHERE j.finished_at IS NOT NULL AND j.finished_at >= ?"
                " GROUP BY j.id ORDER BY j.created_at, j.seq",
                (moment,),
            )
            .fetchall()
        )
        jobs: list[JobSample] = []
        for raw, status, rating, duration_s, tokens, cost_usd, estimated in rows:
            data = json.loads(raw)
            jobs.append(
                JobSample(
                    route=data["route"],
                    tier=data["tier"],
                    mode=data["request"]["mode"],
                    status=status,
                    rating=rating,
                    duration_s=duration_s,
                    tokens=None if tokens is None else int(tokens),
                    cost_usd=cost_usd,
                    cost_estimated=bool(estimated),
                )
            )
        attempt_rows = (
            self._store.connection()
            .execute(
                "SELECT a.route, a.outcome,"
                " json_extract(j.data, '$.tier'), json_extract(j.data, '$.request.mode')"
                " FROM attempts a JOIN jobs j ON j.id = a.job_id"
                " WHERE a.finished_at IS NOT NULL AND a.finished_at >= ? ORDER BY a.id",
                (moment,),
            )
            .fetchall()
        )
        attempts = [
            AttemptSample(route=route, tier=tier, mode=mode, outcome=outcome)
            for route, outcome, tier, mode in attempt_rows
        ]
        return jobs, attempts

    def usage_since(self, pool: str, since: datetime | None) -> GatewayUsage:
        floor = -(2**62) if since is None else to_us(since)
        conn = self._store.connection()
        row = conn.execute(
            "SELECT COUNT(DISTINCT job_id), COALESCE(SUM(duration_s), 0),"
            " COALESCE(SUM(COALESCE(tokens_in, 0) + COALESCE(tokens_out, 0)), 0)"
            " FROM attempts WHERE pool = ? AND started_at >= ?",
            (pool, floor),
        ).fetchone()
        proxy = conn.execute(
            "SELECT COALESCE(SUM(COALESCE(tokens_in, 0) + COALESCE(tokens_out, 0)), 0)"
            " FROM spend WHERE pool = ? AND source = 'proxy' AND at > ?",
            (pool, floor),
        ).fetchone()
        return GatewayUsage(
            jobs=int(row[0]),
            seconds=float(row[1]),
            tokens=int(row[2]),
            proxy_tokens=int(proxy[0]),
        )

    def add_spend(self, e: SpendEntry) -> bool:
        with self._store.transaction() as conn:
            return self._insert_spend(conn, e)

    def spend_since(self, pool: str, since: datetime | None) -> SpendTotal:
        floor = -(2**62) if since is None else to_us(since)
        row = (
            self._store.connection()
            .execute(
                "SELECT COALESCE(SUM(source = 'job'), 0),"
                " COALESCE(SUM(source = 'proxy'), 0),"
                " COALESCE(SUM(COALESCE(tokens_in, 0) + COALESCE(tokens_out, 0)), 0),"
                " COALESCE(SUM(cost_usd), 0), COALESCE(MAX(estimated), 0)"
                " FROM spend WHERE pool = ? AND at > ?",
                (pool, floor),
            )
            .fetchone()
        )
        return SpendTotal(
            jobs=int(row[0]),
            requests=int(row[1]),
            tokens=int(row[2]),
            cost_usd=float(row[3]),
            estimated=bool(row[4]),
        )

    def spend_buckets(
        self, pool: str, starts: Sequence[datetime], until: datetime
    ) -> builtins.list[SpendBucket]:
        original_starts = list(starts)
        if not original_starts:
            return []
        moments = [to_utc(start) for start in original_starts]
        end = to_utc(until)
        if (
            any(left >= right for left, right in zip(moments, moments[1:], strict=False))
            or moments[-1] >= end
        ):
            raise ValueError("bucket starts must be ascending and before until")
        cases = []
        params: list[Any] = []
        for index, start in enumerate(moments):
            stop = moments[index + 1] if index + 1 < len(moments) else end
            cases.append("WHEN at >= ? AND at < ? THEN ?")
            params.extend((to_us(start), to_us(stop), index))
        params.extend((pool, to_us(moments[0]), to_us(end)))
        rows = self._store.connection().execute(
            "SELECT CASE " + " ".join(cases) + " ELSE -1 END AS bucket_index,"
            " COALESCE(SUM(COALESCE(tokens_in, 0) + COALESCE(tokens_out, 0)), 0),"
            " COALESCE(SUM(cost_usd), 0), COALESCE(MAX(estimated), 0)"
            " FROM spend WHERE pool = ? AND at >= ? AND at < ?"
            " GROUP BY bucket_index ORDER BY bucket_index",
            params,
        )
        result = []
        for index, tokens, cost_usd, estimated in rows.fetchall():
            if index < 0:
                continue
            result.append(
                SpendBucket(
                    start=original_starts[index],
                    tokens=int(tokens),
                    cost_usd=float(cost_usd),
                    estimated=bool(estimated),
                )
            )
        return result

    def limit_hits_in_row(self, pool: str) -> int:
        # Order the streak by finish time: a pool's attempts run in parallel, so a row
        # inserted earlier may finish later. The id breaks ties.
        conn = self._store.connection()
        last_ok = conn.execute(
            "SELECT finished_at, id FROM attempts"
            " WHERE pool = ? AND outcome = 'ok' AND finished_at IS NOT NULL"
            " ORDER BY finished_at DESC, id DESC LIMIT 1",
            (pool,),
        ).fetchone()
        if last_ok is None:
            row = conn.execute(
                "SELECT COUNT(*) FROM attempts"
                " WHERE pool = ? AND outcome = 'limit' AND finished_at IS NOT NULL",
                (pool,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) FROM attempts"
                " WHERE pool = ? AND outcome = 'limit' AND finished_at IS NOT NULL"
                " AND (finished_at > ? OR (finished_at = ? AND id > ?))",
                (pool, last_ok[0], last_ok[0], last_ok[1]),
            ).fetchone()
        return int(row[0])

    def route_errors_in_row(self, route: str) -> tuple[int, datetime | None]:
        # Order the streak by finish time: a row inserted earlier may finish later. The id
        # breaks ties.
        conn = self._store.connection()
        last_ok = conn.execute(
            "SELECT finished_at, id FROM attempts"
            " WHERE route = ? AND outcome = 'ok' AND finished_at IS NOT NULL"
            " ORDER BY finished_at DESC, id DESC LIMIT 1",
            (route,),
        ).fetchone()
        query = (
            "SELECT COUNT(*), MAX(finished_at) FROM attempts"
            " WHERE route = ? AND outcome = 'error' AND finished_at IS NOT NULL"
            # a content rejection is the provider's refusal, not the route's failure: it
            # neither extends nor resets the streak
            " AND COALESCE(json_extract(result, '$.content_rejected'), 0) = 0"
        )
        if last_ok is None:
            row = conn.execute(query, (route,)).fetchone()
        else:
            row = conn.execute(
                query + " AND (finished_at > ? OR (finished_at = ? AND id > ?))",
                (route, last_ok[0], last_ok[0], last_ok[1]),
            ).fetchone()
        count = int(row[0])
        return count, None if count == 0 else from_us(row[1])

    # --- model availability marks -------------------------------------------------

    def mark_model_unavailable(
        self,
        route: str,
        model: str,
        marked_at: datetime,
        until: datetime,
        *,
        configured_model: str | None = None,
    ) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO model_unavailable_marks (route, model, marked_at, until)"
                " SELECT ?, ?, ?, ?"
                " WHERE NOT EXISTS ("
                " SELECT 1 FROM attempts"
                " WHERE route = ? AND COALESCE(observed_model, ?) = ?"
                " AND outcome = 'ok' AND finished_at > ?"
                " )"
                " ON CONFLICT (route, model) DO UPDATE SET"
                " marked_at = excluded.marked_at, until = excluded.until"
                " WHERE excluded.marked_at >= model_unavailable_marks.marked_at",
                (
                    route,
                    model,
                    to_us(marked_at),
                    to_us(until),
                    route,
                    model if configured_model is None else configured_model,
                    model,
                    to_us(marked_at),
                ),
            )

    def clear_model_unavailable(self, route: str, model: str, succeeded_at: datetime) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                "DELETE FROM model_unavailable_marks"
                " WHERE route = ? AND model = ? AND marked_at < ?",
                (route, model, to_us(succeeded_at)),
            )

    def active_model_unavailable(self, now: datetime) -> dict[tuple[str, str], datetime]:
        moment = to_us(now)
        conn = self._store.connection()
        query = "SELECT route, model, until FROM model_unavailable_marks ORDER BY route, model"
        rows = conn.execute(query).fetchall()
        if any(until <= moment for _, _, until in rows):
            with self._store.transaction() as conn:
                conn.execute("DELETE FROM model_unavailable_marks WHERE until <= ?", (moment,))
                rows = conn.execute(query).fetchall()
        return {(route, model): from_us(until) for route, model, until in rows if until > moment}

    # --- pool blocks ------------------------------------------------------------

    def add_block(self, block: PoolBlock, job_id: str | None) -> PoolBlock:
        until = to_us(block.until)
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT until, reason FROM pool_blocks WHERE pool = ?", (block.pool,)
            ).fetchone()
            if row is not None and row[0] >= until:
                return PoolBlock(block.pool, from_us(row[0]), row[1])
            conn.execute(
                "INSERT OR REPLACE INTO pool_blocks (pool, until, reason, job_id)"
                " VALUES (?, ?, ?, ?)",
                (block.pool, until, block.reason, job_id),
            )
        return block

    def active_blocks(self, now: datetime) -> dict[str, PoolBlock]:
        rows = self._store.connection().execute(
            "SELECT pool, until, reason FROM pool_blocks WHERE until > ? ORDER BY pool",
            (to_us(now),),
        )
        return {row[0]: PoolBlock(row[0], from_us(row[1]), row[2]) for row in rows.fetchall()}

    def clear_block(self, pool: str) -> None:
        with self._store.transaction() as conn:
            conn.execute("DELETE FROM pool_blocks WHERE pool = ?", (pool,))

    def expire_blocks(self, now: datetime) -> builtins.list[str]:
        moment = to_us(now)
        with self._store.transaction() as conn:
            rows = conn.execute(
                "SELECT pool FROM pool_blocks WHERE until <= ? ORDER BY pool", (moment,)
            ).fetchall()
            conn.execute("DELETE FROM pool_blocks WHERE until <= ?", (moment,))
        return [row[0] for row in rows]


def open_jobstore(settings: StorageSettings, home: Path, store: Store) -> JobStore:
    """Job store per settings: built-in SQLite or a third-party backend by name."""
    if settings.backend == "sqlite":
        if not isinstance(store, SqliteStore):
            raise ConfigError(["sqlite job store requires an sqlite observation store"])
        return SqliteJobStore(store)
    return plugin_call(
        STORAGE_GROUP, settings.backend, "open_jobstore", settings.options, Path(home), store
    )
