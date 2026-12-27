"""Job dispatcher: the tick() step, attempts, confirmations, and pool blocks."""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import logging
import os
import sqlite3
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from agent_router import worktree
from agent_router.adapters import ModelObservation, with_preamble
from agent_router.adapters.effort import resolve_effort
from agent_router.auth import CLIENT_TOKEN_ENV, JOB_TOKEN_ENV, JobCredentials
from agent_router.classifier import resolve_tier
from agent_router.clock import Clock, format_local
from agent_router.config import Config, Route
from agent_router.credential_mask import mask_credentials
from agent_router.dispatcher_recovery import REAP_RETRY_PAUSE_S, RecoverFailed, RecoveryMixin
from agent_router.dispatcher_support import (
    _CWD_CHANGED,
    ERROR_TEXT_MAX,
    LOG_TAIL_CHARS,
    _cwd_matches,
    _measurement_tail,
    _read,
    _repo_key,
    _safe_error,
    _tail,
    _writer_key,
    decision_snapshot,
    reason_with_note,
)
from agent_router.events import EventBus
from agent_router.jobs import (
    TERMINAL,
    Attempt,
    AttemptResult,
    CheckedDirectory,
    Job,
    JobRequest,
    RequestRejected,
    Status,
    WrongState,
    can_transition,
    check_cwd,
    check_result_path,
    directory_key,
    new_job_id,
    validate_request_directory,
)
from agent_router.jobstore import JobStore
from agent_router.liveness import Liveness
from agent_router.policy import (
    Choice,
    Decision,
    PoolBlock,
    ReasonCode,
    RouteRequest,
    RouteView,
    Snapshot,
    decide,
)
from agent_router.progress import AttemptLive
from agent_router.registry import HarnessSpec, resolve_backend
from agent_router.review_findings import parse_review_findings
from agent_router.runner import (
    KILL_WAIT_S,
    QUERY_WAIT_S,
    STOP_BUDGET_S,
    ProcessQueryError,
    ProcessResult,
    ResolvedExecutable,
    Runner,
    ShimUnsafeArgs,
    kill_tree,
    process_image,
    process_started,
    resolve_executable,
)
from agent_router.service import (
    SnapshotCache,
    build_snapshot,
    inferred_review_targets,
    review_targets,
    route_views,
)
from agent_router.spend import SpendEntry, entry_for_attempt, estimate_attempt_cost
from agent_router.store import Store
from agent_router.task_profile import (
    RULES_VERSION,
    Brief,
    TaskProfileRecord,
    caller_record,
    resolve_brief,
)
from agent_router.task_profile_extractor import rules_profile

LIMIT_REASON = "limit hit"
EXPLICIT_REASON = "route set by caller"
VIEWS_TTL_S = 60.0
ROUTE_ERROR_STREAK = 2
ROUTE_ERROR_COOLDOWN_S = 1800
LOCK_GRACE_S = 1.0
QUEUE_PAGE = 50
_GUARD_ACTIONS = ("consider", "approval", "collect")

log = logging.getLogger(__name__)

_Tokens = tuple[int | None, int | None, float | None]  # input, output, price


@dataclass
class _Active:
    job_id: str
    n: int
    route: Route
    cancel: threading.Event
    repo: str | None  # writer lock key; None for a read-mode job
    resume_session: str | None = None
    future: concurrent.futures.Future[AttemptResult] | None = None


class _WriteFailed(Exception):
    """Attempt outcome measured but not written to the store."""

    def __init__(self, result: AttemptResult, attempt: Attempt | None = None) -> None:
        super().__init__("attempt outcome not recorded")
        self.result = result
        self.attempt = attempt  # measured tokens, cost, and duration for the retry


class Dispatcher(RecoveryMixin):
    """All status transitions happen under one lock; worker threads never change statuses."""

    orphan_wait_s = 5.0  # how long recover() waits for an orphaned process to die
    # worst-case _reap path: two image queries with a pause, creation time, kill and check —
    # or orphan_wait_s plus the final check; plus a 5 s margin
    stop_wait_s = (
        STOP_BUDGET_S
        + max(
            4 * QUERY_WAIT_S + KILL_WAIT_S + REAP_RETRY_PAUSE_S,
            orphan_wait_s + QUERY_WAIT_S,
        )
        + 5.0
    )

    def __init__(
        self,
        config: Config,
        store: Store,
        jobs: JobStore,
        bus: EventBus,
        clock: Clock,
        runner: Runner,
        harnesses: Mapping[str, HarnessSpec],
        executor: concurrent.futures.Executor,
        home: Path,
        tz: tzinfo | None = UTC,
        resolve: Callable[[str], ResolvedExecutable] = resolve_executable,
        kill: Callable[[int], None] = kill_tree,
        image: Callable[[int], str | None] = process_image,
        started: Callable[[int], float | None] = process_started,
        votes: Any = None,
        profiles: Any = None,
    ) -> None:
        self.config = config
        self.store = store
        self.jobs = jobs
        self.bus = bus
        self.clock = clock
        self.runner = runner
        self.harnesses = harnesses
        self.executor = executor
        self.home = Path(home)
        self.tz = tz
        self.credentials = JobCredentials()
        self._resolve = resolve
        self._kill = kill
        self._image = image
        self._started = started
        self.classify_executor = votes
        self.profile_executor = profiles
        self._guard_failures: set[str] = set()
        self._lock = threading.RLock()
        self._store_lock = threading.Lock()
        self._sealed = False
        self._active: dict[str, _Active] = {}
        self._active_lock = threading.Lock()
        self._live: dict[str, AttemptLive] = {}  # running attempts, same lock as _active
        self._writers: dict[str, str] = {}  # repository → writer job
        self._checked_cwds: dict[str, Path] = {}  # resolved at intake; not persisted
        self._saved_results: dict[str, tuple[int, str]] = {}
        self._tree_lock = threading.Lock()
        self._tree_baselines: dict[tuple[str, int], tuple[Path, worktree.TreeSnapshot]] = {}
        self._profile_cache = {}
        self.optimizer = None
        if config.optimizer.enabled:
            try:
                from agent_router.optimizer import Optimizer

                self.optimizer = Optimizer(config, jobs, clock.now())
            except Exception:
                log.exception("optimizer history unavailable")
        self._stopped = False
        self._draining = False
        self._drain_condition = threading.Condition()
        self._views_lock = threading.Lock()
        self._views: list[RouteView] | None = None
        self._views_at: datetime | None = None
        self._exes: dict[str, ResolvedExecutable] = {}
        # route id → end of its local-timeout exclusion; not persisted across restarts
        self._local_timeouts: dict[str, datetime] = {}
        self._cache = SnapshotCache(bus, clock, config.snapshot_ttl_s, self._build_snapshot)

    # --- snapshot and routes ---------------------------------------------------------

    def _build_snapshot(self, now: datetime) -> Snapshot:
        return build_snapshot(
            self.config,
            self.store,
            now,
            self.tz,
            self.jobs.active_blocks(now),
            spend=self.jobs,
        )

    def snapshot(self) -> Snapshot:
        return self._cache.get()

    def running_counts(self) -> tuple[Counter[str], Counter[str]]:
        active = self._active_snapshot()
        return (
            Counter(item.route.id for item in active),
            Counter(item.route.pool for item in active),
        )

    def routing_snapshot(self) -> Snapshot:
        route_running, pool_running = self.running_counts()
        return replace(self.snapshot(), route_running=route_running, pool_running=pool_running)

    def _unavailable(self, route: Route, exes: dict[str, ResolvedExecutable]) -> str | None:
        backend = route.backend
        if backend is None:
            return "harness not set"
        if backend not in self.harnesses:
            return f"unknown harness: {backend}"
        if backend not in exes:
            exes[backend] = resolve_backend(
                self.config.backend_section(backend), self.harnesses[backend], self._resolve
            )
        if exes[backend].path is None:
            return f"executable not found: {backend}"
        return None

    def _refresh_views(self) -> list[RouteView]:
        """The cached route list; recomputed at most once every 60 s. Caller holds the lock."""
        now = self.clock.now()
        fresh = (
            self._views is not None
            and self._views_at is not None
            and 0 <= (now - self._views_at).total_seconds() < VIEWS_TTL_S
        )
        if not fresh:
            exes: dict[str, ResolvedExecutable] = {}
            availability = {
                route.id: self._unavailable(route, exes) for route in self.config.routes
            }
            self._views = route_views(self.config, availability)
            self._views_at = now
            self._exes = exes
        assert self._views is not None
        return self._views

    def _mark_error_streak(
        self,
        view: RouteView,
        now: datetime,
        model_marks: dict[tuple[str, str], datetime],
    ) -> RouteView:
        """A route is unavailable while a model, local-timeout or error-streak cooldown lasts."""
        if not view.available:
            return view
        excluded_until = model_marks.get((view.route.id, view.route.model or ""))
        if excluded_until is not None and excluded_until > now:
            # one model-unavailable report takes the route out of rotation at once
            reason = f"model unavailable, retry after {format_local(excluded_until, self.tz)}"
            return replace(
                view,
                available=False,
                unavailable_reason=reason,
                unavailable_code=ReasonCode.MODEL_UNAVAILABLE_COOLDOWN,
            )
        excluded_until = self._local_timeouts.get(view.route.id)
        if excluded_until is not None and excluded_until > now:
            reason = f"local route timed out, retry after {format_local(excluded_until, self.tz)}"
            return replace(view, available=False, unavailable_reason=reason)
        count, last = self.jobs.route_errors_in_row(view.route.id)
        if last is None or count < ROUTE_ERROR_STREAK:
            return view
        until = last + timedelta(seconds=ROUTE_ERROR_COOLDOWN_S)
        if until <= now:
            return view
        reason = f"{count} errors in a row, retry after {format_local(until, self.tz)}"
        return replace(
            view,
            available=False,
            unavailable_reason=reason,
            unavailable_code=ReasonCode.ERROR_COOLDOWN,
        )

    def views(self) -> list[RouteView]:
        """Routes with executable availability and route health; the cached list is recomputed at
        most once every 60 s, then marked on every call."""
        with self._views_lock:
            now = self.clock.now()
            model_marks = self.jobs.active_model_unavailable(now)
            return [
                self._mark_error_streak(view, now, model_marks) for view in self._refresh_views()
            ]

    def _unmarked_views(self) -> list[RouteView]:
        """The cached routes without route-health marking: for a caller-pinned route."""
        with self._views_lock:
            return list(self._refresh_views())

    # --- status transitions ----------------------------------------------------------

    def _pool_of(self, route_id: str | None) -> str | None:
        if route_id is None:
            return None
        return next((r.pool for r in self.config.routes if r.id == route_id), None)

    def _move(self, job: Job, status: Status, *, attempt: Attempt | None = None) -> None:
        """The only place a status changes: write to the store, then the event."""
        before = job.status
        if not can_transition(before, status):
            raise WrongState(f"transition {before} → {status} not allowed")
        job.status = status
        if status in TERMINAL:
            job.finished_at = self.clock.now()
            if job.request.mode == "write":
                confirmed = bool(job.changed_files) or "head_moved" in job.violations
                unknown = (
                    job.changed_files is None
                    or "changes_unknown" in job.violations
                    or "orphan_process" in job.violations
                )
                if confirmed:
                    job.no_changes = False
                elif unknown:
                    job.no_changes = None
                else:
                    job.no_changes = True
        if attempt is None:
            self.jobs.update(job)
        else:
            self.jobs.start_attempt(job, attempt)
        if status in TERMINAL:
            self.credentials.revoke(job.id)
            self._profile_cache.pop(job.id, None)
            self.refresh_optimizer(job.id)
            self._checked_cwds.pop(job.id, None)
            self._saved_results.pop(job.id, None)
            self._clear_guard_failures(job.id)
        self._announce(job, before)

    def refresh_optimizer(self, job_id: str) -> None:
        if self.optimizer is not None:
            try:
                with self._lock:
                    self.optimizer.history.update(self.jobs.optimizer_history(job_id))
            except Exception:
                log.exception("optimizer history update failed: %s", job_id)

    def _optimizer_profile(self, job: Job) -> TaskProfileRecord:
        profile = self._profile_cache.get(job.id) or self.jobs.task_profile(job.id)
        if profile is None:
            # Queued jobs recovered from older schemas have no persisted brief or profile.
            req = job.request
            rules = rules_profile(req.prompt, "", req.mode, req.kind)
            profile = TaskProfileRecord(job.id, rules, RULES_VERSION, "none", 0, None)
            self.jobs.put_task_profile(profile)
            if req.task_profile is not None:
                profile = caller_record(job.id, req.task_profile, Brief("", "none", 0, None))
                self.jobs.put_task_profile(profile)
        self._profile_cache[job.id] = profile
        return profile

    def _record_optimizer(self, job: Job, n: int, actual: str | None, decision: Decision) -> None:
        if not self.config.optimizer.enabled or self.optimizer is None:
            return
        data = {"version": 1, "actual": actual, "selected": None, "candidates": {}}
        try:
            if job.request.route:
                data["reason"] = "pinned"
            else:
                data = self.optimizer.evaluate(job, actual, decision, self._optimizer_profile(job))
        except Exception:
            log.exception("optimizer decision failed: %s", job.id)
            data["reason"] = "error"
        try:
            self.jobs.record_optimizer(job.id, n, data)
            if data["selected"] is not None:
                self.optimizer.recent.append(data["exploring"])
        except Exception:
            log.exception("optimizer decision not recorded: %s", job.id)

    def _clear_guard_failures(self, job_id: str) -> None:
        for action in _GUARD_ACTIONS:
            self._guard_failures.discard(f"{action}:{job_id}")

    def _announce(self, job: Job, before: Status | None) -> None:
        self.bus.publish(
            f"job.{job.status}",
            {
                "job": job.id,
                "from": before,
                "route": job.route,
                "pool": self._pool_of(job.route),
                "error_code": job.error_code,
            },
        )

    def _fail(self, job: Job, code: str, message: str) -> None:
        job.error_code = code
        job.error_message = mask_credentials(message)
        self._move(job, "failed")

    def _must_get(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    # --- calls from request threads --------------------------------------------------

    def _resolve_resume(self, req: JobRequest) -> tuple[JobRequest, str | None]:
        """Pin a follow-up to its original route and take the final successful session."""
        if req.resume_of is None:
            return req, None
        original = self.jobs.get(req.resume_of)
        if original is None:
            raise RequestRejected("bad_resume_of", f"unknown job: {req.resume_of}")
        if original.status != "completed" or original.route is None:
            raise RequestRejected("bad_resume_of", f"job has no completed session: {req.resume_of}")
        source = next(
            (
                attempt
                for attempt in reversed(self.jobs.attempts(original.id))
                if attempt.route == original.route and attempt.outcome == "ok"
            ),
            None,
        )
        if source is None or not source.session_id:
            raise RequestRejected(
                "bad_resume_of", f"job has no stored session on its final route: {original.id}"
            )
        if req.caller != original.request.caller:
            raise RequestRejected("bad_resume_of", "resume_of requires the same caller")
        if directory_key(req.cwd) != directory_key(original.request.cwd):
            raise RequestRejected("bad_resume_of", "resume_of requires the same working directory")
        if req.route is not None and req.route != original.route:
            raise RequestRejected(
                "bad_resume_of", f"resume_of requires the original route: {original.route}"
            )
        route = next((item for item in self.config.routes if item.id == original.route), None)
        if route is None:
            raise RequestRejected("bad_route", f"unknown route: {original.route}")
        return replace(req, route=original.route), source.session_id

    def submit(self, req: JobRequest) -> Job:
        return self.submit_tracked(req)[0]

    def submit_tracked(self, req: JobRequest) -> tuple[Job, bool]:
        """Submit a job; returns the job and whether it was created by this call.

        A request_id makes the submit idempotent: a repeated request returns the existing job
        only when its prompt, directory, mode, isolation, tier, kind, route, timeout, excluded
        pools, preferred routes, review target, resume target, result file options, effort and
        structured-findings option all match.
        """
        existing = self._request_replay(req)
        if existing is not None:
            # fast path: the insert below would fail on the same UNIQUE index anyway
            return self._replayed(existing, req), False
        req, resume_session_id = self._resolve_resume(req)
        # filesystem and git checks run outside the lock
        checked = validate_request_directory(req, self.config)
        try:
            brief = resolve_brief(req.prompt, checked.cwd, checked.repo_root)
        except Exception:
            log.exception("brief resolution failed")
            brief = Brief("", "none", 0, None)
        if req.review_of is not None and self.jobs.get(req.review_of) is None:
            raise RequestRejected("bad_review_of", f"unknown job: {req.review_of}")
        inferred_model_group, inferred_pool = (None, None)
        if req.kind == "review" and req.review_of is None:
            inferred_model_group, inferred_pool = inferred_review_targets(
                self.config, self.jobs, checked.repo_root
            )
        tier = req.tier or "standard"
        pending = (
            self.config.classifier.mode == "active"
            and req.tier is None
            and self.classify_executor is not None
        )
        job = Job(
            id=new_job_id(),
            request=req,
            status="queued",
            tier=tier,
            tier_source="caller" if req.tier is not None else "default",
            repo_root=checked.repo_root,
            worktree_project=(
                worktree.linked_worktree_project(checked.repo_root)
                if checked.repo_root is not None
                else None
            ),
            created_at=self.clock.now(),
            prompt_sha256=hashlib.sha256(req.prompt.encode("utf-8")).hexdigest(),
            prompt_chars=len(req.prompt),
            tier_pending=pending,
            inferred_model_group=inferred_model_group,
            inferred_pool=inferred_pool,
            resume_session_id=resume_session_id,
        )
        with self._lock:
            if self.jobs.count_waiting() >= self.config.tasks.max_queued:
                raise RequestRejected("queue_full", "queue is full, try again later")
        isolated = None
        if req.isolation == "worktree":
            assert checked.repo_root is not None
            try:
                isolated = worktree.create_isolated(
                    checked.cwd,
                    checked.repo_root,
                    self.config.tasks.worktree_dir or self.home / "worktrees",
                    job.id,
                )
            except worktree.WorktreeError as exc:
                raise RequestRejected(
                    "worktree_unavailable", f"could not create isolated worktree: {exc}"
                ) from exc
            job.worktree_path = isolated.path
            job.worktree_cwd = isolated.cwd
            job.worktree_branch = isolated.branch
            job.base_commit = isolated.base_commit
        with self._lock:
            try:
                if self.jobs.count_waiting() >= self.config.tasks.max_queued:
                    raise RequestRejected("queue_full", "queue is full, try again later")
                self.jobs.create(job)
            except Exception as exc:
                if isolated is not None:
                    with contextlib.suppress(Exception):
                        worktree.remove_isolated(
                            isolated.path,
                            checked.repo_root,
                            isolated.branch,
                            delete_branch=True,
                        )
                if not isinstance(exc, sqlite3.IntegrityError):
                    raise
                # the constraint is the source of truth: a twin won the race to the insert
                existing = self._request_replay(req)
                if existing is None:
                    raise
                return self._replayed(existing, req), False
            self._checked_cwds[job.id] = isolated.cwd if isolated is not None else checked.cwd
            if brief.text:
                try:
                    job_dir = self.home / "jobs" / job.id
                    job_dir.mkdir(parents=True, exist_ok=True)
                    (job_dir / "brief.md").write_text(brief.text, encoding="utf-8", newline="\n")
                except OSError:
                    log.exception("resolved brief not written: %s", job.id)
            self._announce(job, None)
            if self.classify_executor is not None and not self._stopped:
                # a classifier queue failure must not reject the job
                with contextlib.suppress(Exception):
                    self.classify_executor.submit(job.id, req.prompt, job.created_at)
            if req.task_profile is not None:
                try:
                    record = caller_record(job.id, req.task_profile, brief)
                    self.jobs.put_task_profile(record)
                    if self.optimizer is not None:
                        self._profile_cache[job.id] = record
                except Exception:
                    log.exception("caller profile not recorded: %s", job.id)
            try:
                rules = rules_profile(req.prompt, brief.text, req.mode, req.kind)
                record = TaskProfileRecord(
                    job.id, rules, RULES_VERSION, brief.resolved, brief.count, brief.sha256
                )
                self.jobs.put_task_profile(record)
                if self.optimizer is not None:
                    self._profile_cache.setdefault(job.id, record)
            except Exception:
                log.exception("rules profile not recorded: %s", job.id)
            if self.profile_executor is not None:
                # profiling is observational: a queue failure never rejects or delays the job
                try:
                    self.profile_executor.submit(job.id, req.prompt, brief, req.mode, req.kind)
                except Exception:
                    log.exception("profile queue unavailable: %s", job.id)
        return job, True

    def _request_replay(self, req: JobRequest) -> Job | None:
        """The job stored with this request's idempotency key; None when there is none."""
        if req.request_id is None:
            return None
        return self.jobs.by_request_id(req.caller or "", req.request_id)

    def _replayed(self, existing: Job, req: JobRequest) -> Job:
        """The existing job, or request_id_conflict when the same key names a different job."""
        stored = existing.request
        same = (
            stored.mode == req.mode
            and existing.prompt_sha256 == hashlib.sha256(req.prompt.encode("utf-8")).hexdigest()
            and directory_key(stored.cwd) == directory_key(req.cwd)
            and stored.tier == req.tier
            and stored.kind == req.kind
            and (
                stored.route == req.route
                or (
                    stored.resume_of is not None
                    and stored.resume_of == req.resume_of
                    and req.route is None
                )
            )
            and stored.timeout_s == req.timeout_s
            and stored.effort == req.effort
            and frozenset(stored.excluded_pools) == frozenset(req.excluded_pools)
            and tuple(stored.preferred_routes) == tuple(req.preferred_routes)
            and stored.review_of == req.review_of
            and stored.structured_findings == req.structured_findings
            and stored.resume_of == req.resume_of
            and stored.task_profile == req.task_profile
            and stored.result_path == req.result_path
            and stored.overwrite == req.overwrite
            and stored.isolation == req.isolation
        )
        if not same:
            raise RequestRejected(
                "request_id_conflict", "request_id is already used for a different job"
            )
        return existing

    def cancel(self, job_id: str) -> Job:
        with self._lock:
            job = self._must_get(job_id)
            if job.status in TERMINAL:
                raise WrongState(f"job already finished: {job.status}")
            if job.status == "running":
                job.cancel_requested = True
                self.jobs.update(job)
                active = next((a for a in self._active_snapshot() if a.job_id == job.id), None)
                if active is not None:
                    active.cancel.set()  # the runner stops the tree; tick() changes the status
                else:
                    self._move(job, "cancelled")  # no executor left: nothing to wait for
                return job
            job.approval_route = None
            job.approval_deadline = None
            self._move(job, "cancelled")
            return job

    def approve(self, job_id: str) -> Job:
        with self._lock:
            job = self._awaiting(job_id)
            job.approved_route = job.approval_route
            job.approval_route = None
            job.approval_deadline = None
            self._move(job, "queued")
            return job

    def deny(self, job_id: str) -> Job:
        with self._lock:
            job = self._awaiting(job_id)
            self._refuse(job)
            return job

    def _awaiting(self, job_id: str) -> Job:
        job = self._must_get(job_id)
        if job.status != "awaiting_approval":
            if job.status == "declined" and job.error_code == "approval_expired":
                raise WrongState("approval deadline expired")
            raise WrongState(f"job is not awaiting approval: {job.status}")
        if job.approval_deadline is not None and job.approval_deadline <= self.clock.now():
            self._expire(job)  # the decision came too late: record the expiry under the lock
            raise WrongState("approval deadline expired")
        return job

    def _expire(self, job: Job) -> None:
        """An approval deadline passed with no decision: the job is declined, not requeued."""
        route = job.approval_route
        timeout = self.config.tasks.approval_timeout_s
        job.error_code = "approval_expired"
        job.error_message = mask_credentials(
            f"approval deadline expired: route {route} was not approved within {timeout} s"
        )
        job.approval_route = None
        job.approval_deadline = None
        self._move(job, "declined")

    def _refuse(self, job: Job) -> None:
        """Denial: the human refused this route, so it is excluded and the job requeues."""
        if job.approval_route is not None:
            job.excluded_routes = job.excluded_routes | {job.approval_route}
        job.approval_route = None
        job.approval_deadline = None
        job.had_refusal = True
        self._move(job, "queued")

    def _watch_liveness(self, job_id: str, n: int) -> Callable[[Liveness], None]:
        """Attach the runner's liveness tracker to the live record of this attempt."""

        def watch(liveness: Liveness) -> None:
            with self._active_lock:
                live = self._live.get(job_id)
                if live is not None and live.n == n:
                    live.liveness = liveness

        return watch

    def progress(self, job_id: str) -> dict[str, Any] | None:
        """Live state of the running attempt; None for an unknown job, `attempt` None otherwise."""
        job = self.jobs.get(job_id)
        if job is None:
            return None
        with self._active_lock:
            live = self._live.get(job_id)
        return {
            "job": job.id,
            "status": job.status,
            "attempt": None
            if live is None
            else live.attempt_json(self.clock.now(), time.monotonic()),
        }

    def unblock(self, pool: str) -> None:
        with self._lock:
            had = pool in self.jobs.active_blocks(self.clock.now())
            self.jobs.clear_block(pool)
            if had:
                self.bus.publish("pool.unblocked", {"pool": pool, "reason": "manual"})

    # --- tick ------------------------------------------------------------------------

    def _guard(self, key: str, action: Callable[[], None]) -> bool:
        try:
            action()
        except Exception:
            if key not in self._guard_failures:
                self._guard_failures.add(key)
                log.exception("dispatcher action failed: %s", key)
            return False
        self._guard_failures.discard(key)
        return True

    def tick(self) -> None:
        if self._sealed:
            return
        with self._lock:
            if self._sealed:
                return
            self._collect_classified()
            self._collect_profiles()
            self._collect()
            now = self.clock.now()
            for pool in self.jobs.expire_blocks(now):
                self.bus.publish("pool.unblocked", {"pool": pool, "reason": "expired"})
            for job in self.jobs.list("awaiting_approval", limit=self.config.tasks.max_queued):
                if job.approval_deadline is not None and job.approval_deadline <= now:
                    self._guard(f"approval:{job.id}", lambda job=job: self._expire(job))
            if not self._stopped and not self._draining:
                self._start_queued()

    def _collect_profiles(self) -> None:
        profiles = self.profile_executor
        if profiles is None:
            return
        try:
            drained = profiles.drain()
        except Exception:
            log.exception("profile queue unavailable")
            return
        for record in drained:
            try:
                self.jobs.put_task_profile(record)
                if self.optimizer is not None:
                    if record.job_id in self._profile_cache:
                        self._profile_cache[record.job_id] = self.jobs.task_profile(record.job_id)
                    else:
                        job = self.jobs.get(record.job_id)
                        if job is not None and job.status in TERMINAL:
                            self.refresh_optimizer(record.job_id)
            except Exception:
                log.exception("task profile not recorded: %s", record.job_id)

    def _collect_classified(self) -> None:
        """Votes from the queue: event log entry, event; the primary vote goes into the job."""
        votes = self.classify_executor
        if votes is None:
            return
        try:
            drained = votes.drain()
        except Exception:
            log.exception("vote queue unavailable")
            return
        for job_id, vote in drained:
            try:
                self.jobs.add_vote(job_id, vote, self.clock.now())
            except Exception:
                log.exception("classifier vote not recorded: %s", job_id)
                continue
            self.bus.publish(
                "classifier.voted",
                {
                    "job_id": job_id,
                    "job": job_id,
                    "classifier_id": vote.classifier_id,
                    "tier": vote.tier,
                    "confidence": vote.confidence,
                    "latency_ms": vote.latency_ms,
                    "error": vote.error,
                },
            )
            if vote.classifier_id != votes.primary:
                continue
            try:
                job = self.jobs.get(job_id)
                if job is None:
                    continue
                if job.tier_pending and job.status == "queued":
                    # primary decides the tier right away, even on a vote error — no deadline wait
                    tier, source = resolve_tier(vote, job.request.mode, self.config.classifier)
                    job.tier = tier
                    job.tier_source = source
                    job.tier_pending = False
                    if vote.tier is not None:
                        job.classifier_tier = vote.tier
                        job.classifier_confidence = vote.confidence
                elif vote.tier is not None:
                    # shadow or late vote: the tier does not change
                    job.classifier_tier = vote.tier
                    job.classifier_confidence = vote.confidence
                else:
                    continue
                self.jobs.update(job)
            except Exception:
                log.exception("classifier outcome not recorded: %s", job_id)

    def _active_snapshot(self) -> list[_Active]:
        with self._active_lock:
            return list(self._active.values())

    def _free_slots(self) -> int:
        return self.config.tasks.max_parallel - len(self._active_snapshot())

    def _start_queued(self) -> None:
        if self._stopped or self._draining or self._free_slots() <= 0:
            return  # stopped, draining or no free slots: the queue is not read at all
        after: str | None = None
        while not self._stopped and self._free_slots() > 0:
            page = self.jobs.queued(QUEUE_PAGE, after=after)
            for job in page:
                after = job.id
                if self._stopped or self._free_slots() <= 0:
                    return
                self._guard(f"consider:{job.id}", lambda job=job: self._consider(job))
            if len(page) < QUEUE_PAGE:
                return

    def _validate_attempt_directory(self, job: Job) -> CheckedDirectory:
        if job.worktree_path is None:
            return validate_request_directory(job.request, self.config)
        cwd = job.worktree_cwd
        if cwd is None:
            raise RequestRejected("cwd_changed", _CWD_CHANGED)
        try:
            resolved = cwd.resolve()
            root = worktree.repo_root(resolved)
        except worktree.WorktreeError as exc:
            raise RequestRejected("git_unavailable", str(exc)) from exc
        except (OSError, RuntimeError, ValueError) as exc:
            raise RequestRejected("cwd_changed", _CWD_CHANGED) from exc
        if root is None:
            raise RequestRejected("cwd_changed", _CWD_CHANGED)
        return CheckedDirectory(resolved, root)

    def _consider(self, job: Job) -> None:
        """One queued job: writer lock → directory → attempts → route → start."""
        if self._stopped:
            return
        if job.tier_pending:
            # tier not decided yet: wait for the primary vote, but no longer than wait_s
            wait_s = self.config.classifier.wait_s
            if wait_s is None:
                primary = self.config.classifier.primary_model
                wait_s = (primary.timeout_s if primary is not None else 0.0) + 0.5
            if self.clock.now() - job.created_at < timedelta(seconds=wait_s):
                return
            tier, source = resolve_tier(None, job.request.mode, self.config.classifier)
            job.tier = tier
            job.tier_source = source
            job.tier_pending = False
            self.jobs.update(job)
        if job.resume_session_id is not None and any(
            active.route.id == job.request.route and active.resume_session == job.resume_session_id
            for active in self._active_snapshot()
        ):
            return  # native sessions persist conversation state even for read-mode jobs
        write = job.request.mode == "write"
        lock_root = job.worktree_path or job.repo_root
        if write and _writer_key(lock_root) in self._writers:
            return  # repository held by another writer: the job waits without holding up others
        try:
            current = self._validate_attempt_directory(job)
        except RequestRejected as exc:
            if not self._stopped:
                self._fail(job, exc.code, exc.message)  # do not touch the job root
            return
        if self._stopped:
            return  # after the shutdown flag, the step must not touch the store
        checked = self._checked_cwds.get(job.id)
        changed = checked is not None and _repo_key(checked) != _repo_key(current.cwd)
        expected_root = job.worktree_path or job.repo_root
        if changed or _repo_key(expected_root) != _repo_key(current.repo_root):
            self._fail(job, "cwd_changed", _CWD_CHANGED)
            return
        if checked is None:
            # A restarted dispatcher has no intake path in memory; the stored root still anchors it
            checked = current.cwd
            self._checked_cwds[job.id] = checked
        attempts = self.jobs.attempts(job.id)
        if len(attempts) >= self.config.tasks.max_attempts:
            self._exhausted(job, attempts[-1])
            return
        choice, decision = self._choose(job)
        if choice is None:
            if decision.at_capacity:
                return
            self._record_optimizer(job, len(attempts) + 1, None, decision)
            self._no_route(job, decision)
            return
        route = choice.route
        spec = self.harnesses.get(route.backend or "")
        if job.request.resume_of is not None and (
            spec is None or not getattr(spec.adapter, "supports_resume", False)
        ):
            self._fail(
                job,
                "resume_unavailable",
                f"harness on route {route.id} does not support one-shot resume",
            )
            return
        if not (route.confirm and job.approved_route == route.id):
            # an approved route was already recorded when it went to approval
            self._record_optimizer(job, len(attempts) + 1, route.id, decision)
        if route.confirm and job.approved_route != route.id:
            job.route = route.id
            job.reason = reason_with_note(choice, decision)
            job.approval_route = route.id
            job.approval_deadline = self.clock.now() + timedelta(
                seconds=self.config.tasks.approval_timeout_s
            )
            self._move(job, "awaiting_approval")
            return
        if self._stopped:
            return  # shutdown arrived mid-check: the job stays queued
        self._start(
            job,
            checked,
            choice,
            len(attempts) + 1,
            _writer_key(lock_root) if write else None,
            decision,
        )

    def _review_targets(self, review_of: str | None) -> tuple[str | None, str | None]:
        """Model group and pool of the reviewed job's route; nothing when it has not run yet."""
        reviewed = None if review_of is None else self.jobs.get(review_of)
        route_id = None if reviewed is None else reviewed.route
        return review_targets(self.config, route_id)

    def _decide(self, job: Job, routes: list[RouteView], explicit: bool) -> Decision:
        caller = job.request.caller
        # a pinned or approved route is not overridden by the review exclusion
        review_of = job.request.review_of
        if explicit:
            model_group, pool = None, None
        elif review_of is not None:
            model_group, pool = self._review_targets(review_of)
        else:
            model_group, pool = job.inferred_model_group, job.inferred_pool
        request = RouteRequest(
            tier=job.tier,
            mode=job.request.mode,
            caller_pool=self.config.callers.get(caller) if caller else None,
            excluded_routes=job.excluded_routes,
            excluded_pools=job.excluded_pools,
            explicit=explicit,
            kind="harness",
            reviewed_model_group=model_group,
            reviewed_pool=pool,
        )
        return decide(request, self.routing_snapshot(), routes)

    def _choose(self, job: Job) -> tuple[Choice | None, Decision]:
        views = self.views()
        if job.approved_route is not None:
            # an approved route is the human's explicit choice: it runs despite an error streak
            pinned = [
                view for view in self._unmarked_views() if view.route.id == job.approved_route
            ]
            decision = self._decide(job, pinned, explicit=True)
            if decision.chosen:
                return decision.chosen[0], decision
            if decision.at_capacity:
                return None, decision
            # the pinned route no longer passes checks: exclude it and choose again
            job.excluded_routes = job.excluded_routes | {job.approved_route}
            job.approved_route = None
        if job.request.route is not None:
            # the caller pinned the route: it runs even while its error streak cools down
            only = [view for view in self._unmarked_views() if view.route.id == job.request.route]
            decision = self._decide(job, only, explicit=True)
            if decision.chosen:
                # the caller pinned the route: the reason names that, not the pool pace
                choice = replace(
                    decision.chosen[0], reason=EXPLICIT_REASON, code=ReasonCode.EXPLICIT_ROUTE
                )
                return choice, decision
            return None, decision
        decision = self._decide(job, views, explicit=False)
        return (decision.chosen[0] if decision.chosen else None), decision

    def _no_route(self, job: Job, decision: Decision) -> None:
        attempts = self.jobs.attempts(job.id)
        last = attempts[-1].result if attempts else None
        if last is not None and last.refusal == "content_refused":
            # the last attempt was refused on content and the exclusion left no route:
            # report the rejection, not a route shortage
            self._fail(
                job, "content_rejected", last.error or "provider rejected the request content"
            )
            return
        if job.had_refusal:
            job.error_code = None
            job.error_message = "no matching routes left"
            self._move(job, "declined")
            return
        reasons = "; ".join(f"{item.route.id}: {item.reason}" for item in decision.excluded)
        message = f"no matching route: {reasons or 'no routes'}"
        pool = self._caller_pool(job, decision)
        if pool is not None:
            message += (
                "; the gateway never sends a job back to the caller's own pool "
                f"{pool}: add a route on another pool or run without --caller"
            )
        self._fail(job, "no_route", message)

    def _caller_pool(self, job: Job, decision: Decision) -> str | None:
        """The caller's pool, but only when a route was excluded for it."""
        if not any(item.code == ReasonCode.CALLER_POOL for item in decision.excluded):
            return None
        pool = self.config.callers.get(job.request.caller)
        if pool is None:
            pool = next(
                (
                    item.route.pool
                    for item in decision.excluded
                    if item.code == ReasonCode.CALLER_POOL
                ),
                None,
            )
        return pool

    def _exhausted(self, job: Job, last: Attempt) -> None:
        message = f"attempts exhausted; last: {last.outcome or 'unfinished'}"
        self._fail(job, "attempts_exhausted", message)

    def _timeout_s(self, job: Job, route: Route) -> float:
        if job.request.timeout_s is not None:
            return float(job.request.timeout_s)
        if route.timeout_s is not None:
            return float(route.timeout_s)
        return float(self.config.tasks.default_timeout_s)

    def _idle_timeout_s(self, route: Route) -> float | None:
        """The idle limit for a route: None when disabled or the adapter streams no progress."""
        if self.config.tasks.idle_timeout_s == 0:
            return None
        adapter = self.harnesses[route.backend or ""].adapter
        if not getattr(adapter, "reports_progress", True):
            return None
        return float(self.config.tasks.idle_timeout_s)

    def _start(
        self,
        job: Job,
        cwd: Path,
        choice: Choice,
        n: int,
        repo: str | None,
        decision: Decision,
    ) -> None:
        route = choice.route
        job.route = route.id
        job.reason = reason_with_note(choice, decision)
        job_dir = self.home / "jobs" / job.id
        prompt_file = job_dir / "prompt.md"
        if job.request.structured_findings:
            text = with_preamble(job.request.prompt, job.request.mode, structured_findings=True)
        else:
            text = with_preamble(job.request.prompt, job.request.mode)
        try:
            job_dir.mkdir(parents=True, exist_ok=True)
            prompt_file.write_text(text, encoding="utf-8", newline="\n")
        except OSError as exc:
            message = f"job directory unavailable: {type(exc).__name__}"
            self._fail(job, "executor_error", message)
            return
        if self._stopped:  # signal arrived mid-tick: the job stays queued
            return
        now = self.clock.now()
        attempt = Attempt(
            job.id,
            n,
            route.id,
            route.pool,
            started_at=now,
            spend_source=self.config.route_spend(route),
            decision=decision_snapshot(job, decision, now),
        )
        self._move(job, "running", attempt=attempt)
        active = _Active(job.id, n, route, threading.Event(), repo, job.resume_session_id)
        live = AttemptLive(
            job.id,
            n,
            route.id,
            now,
            time.monotonic(),
            cwd,
            prompt_file.parent / f"attempt-{n}",
            self._timeout_s(job, route),
            self._idle_timeout_s(route),
        )
        with self._active_lock:
            self._active[job.id] = active
            self._live[job.id] = live
            if self._stopped:  # shutdown() already took its snapshot: cancel the attempt ourselves
                active.cancel.set()
        if repo is not None:
            self._writers[repo] = job.id
        exe = self._exes.get(route.backend or "") or ResolvedExecutable(None, False)
        arguments = (job, cwd, attempt, route, exe, text, prompt_file, active.cancel)
        try:
            future = self.executor.submit(self._work, *arguments)
        except Exception as exc:  # executor is shut down: the attempt never started
            future = concurrent.futures.Future()
            future.set_exception(exc)
        active.future = future
        future.add_done_callback(
            lambda _done, job_id=job.id, number=n: self.bus.publish(
                "attempt.exited", {"job": job_id, "n": number}
            )
        )

    # --- worker thread: never changes statuses ---------------------------------------

    def _finalize_attempt(self, attempt: Attempt) -> None:
        route = next((item for item in self.config.routes if item.id == attempt.route), None)
        pool = next((item for item in self.config.pools if item.id == attempt.pool), None)
        version: str | None = None
        if route is not None and pool is not None:
            estimated = estimate_attempt_cost(attempt, route, pool)
            if estimated is not None:
                attempt.cost_usd, attempt.cost_estimated = estimated[0], True
                version = estimated[1]
        entry: SpendEntry | None = None
        if attempt.spend_source == "journal":
            entry = entry_for_attempt(attempt, version)
        recorded = self.jobs.update_attempt(attempt, spend=entry)
        if entry is None or not recorded:
            return
        self.bus.publish(
            "spend.recorded",
            {
                "pool": entry.pool,
                "source": entry.source,
                "route": entry.route,
                "cost_usd": entry.cost_usd,
                "tokens_in": entry.tokens_in,
                "tokens_out": entry.tokens_out,
                "estimated": entry.estimated,
            },
        )

    def _write_attempt(self, attempt: Attempt) -> None:
        """After the shutdown flag is set, the worker thread no longer touches the store."""
        with self._store_lock:
            if not self._sealed:
                if attempt.finished_at is None:
                    self.jobs.update_attempt(attempt)
                else:
                    self._finalize_attempt(attempt)

    def _work(
        self,
        job: Job,
        cwd: Path,
        attempt: Attempt,
        route: Route,
        exe: ResolvedExecutable,
        text: str,
        prompt_file: Path,
        cancel: threading.Event,
    ) -> AttemptResult:
        started = time.monotonic()
        duration: float | None = None
        tail = ""
        tokens: _Tokens = (None, None, None)
        try:
            result, duration, tail, tokens = self._attempt(
                job, cwd, attempt, route, exe, text, prompt_file, cancel
            )
        except Exception as exc:  # safety net: failure outside harness launch (store write)
            detail = f"attempt failed: {type(exc).__name__}: {exc}"
            error = _safe_error(detail, cwd)
            result = AttemptResult("error", error=error)
        finally:
            if job.repo_root is not None:
                with self._tree_lock:
                    self._tree_baselines.pop((attempt.job_id, attempt.n), None)
        if (
            job.request.mode == "write"
            and job.repo_root is not None
            and attempt.patch_unavailable is None
            and not (prompt_file.parent / f"attempt-{attempt.n}" / "revert.json").is_file()
        ):
            attempt.patch_unavailable = "capture_failed"
        attempt.finished_at = self.clock.now()
        attempt.outcome = result.outcome
        attempt.duration_s = duration if duration is not None else time.monotonic() - started
        attempt.tokens_in, attempt.tokens_out, attempt.cost_usd = tokens
        attempt.log_tail = tail or (result.error or "")[-LOG_TAIL_CHARS:]
        attempt.result = result
        try:
            self._write_attempt(attempt)  # skipped once the shutdown flag is set
        except Exception as exc:  # the measured outcome goes into the Future with the write error
            raise _WriteFailed(result, attempt) from exc
        return result

    def _capture_before(self, job: Job, cwd: Path, attempt: Attempt, prompt_file: Path) -> None:
        if job.request.mode != "write":
            return
        try:
            worktree.capture_before(cwd, prompt_file.parent / f"attempt-{attempt.n}")
        except Exception:
            attempt.patch_unavailable = "capture_failed"
            log.exception("attempt patch capture failed: %s", job.id)

    def _capture_after(self, job: Job, cwd: Path, attempt: Attempt) -> None:
        if job.request.mode != "write" or attempt.patch_unavailable is not None:
            return
        attempt_dir = self.home / "jobs" / job.id / f"attempt-{attempt.n}"
        try:
            attempt.patch_unavailable = worktree.capture_after(cwd, attempt_dir)
        except Exception:
            attempt.patch_unavailable = "capture_failed"
            log.exception("attempt patch capture failed: %s", job.id)

    def _release_session(self, route: Route, job: Job) -> None:
        """Tell the adapter that the attempt on this resume session is over, parsed or not.

        An adapter may keep a mark for the session from `build` until it parses the output. An
        attempt that ends without a parse, such as a cancelled one, would leave the mark behind.
        """
        if job.resume_session_id is None:
            return
        release = getattr(self.harnesses[route.backend or ""].adapter, "release_session", None)
        if release is not None:
            release(job.resume_session_id)

    def _attempt(
        self,
        job: Job,
        cwd: Path,
        attempt: Attempt,
        route: Route,
        exe: ResolvedExecutable,
        text: str,
        prompt_file: Path,
        cancel: threading.Event,
    ) -> tuple[AttemptResult, float | None, str, _Tokens]:
        """Before snapshot → harness launch → after measurement, whatever happens at launch."""
        if cancel.is_set():
            return AttemptResult("cancelled"), None, "", (None, None, None)
        root = job.repo_root
        in_git = root is not None
        if not _cwd_matches(job, cwd):
            failed = AttemptResult("error", error=_CWD_CHANGED, changed=None)
            return failed, None, "", (None, None, None)
        if root is not None:
            try:
                with self._tree_lock:
                    attempt.head_before = worktree.head(cwd)
                    attempt.tree_before = worktree.tree_snapshot(cwd)
                    self._tree_baselines[(attempt.job_id, attempt.n)] = (
                        root,
                        attempt.tree_before.copy(),
                    )
            except worktree.WorktreeError as exc:
                # without a before snapshot, changes cannot be measured: the harness is not launched
                failed = AttemptResult(
                    "error", error=_safe_error(f"working tree snapshot failed: {exc}", cwd)
                )
                return failed, None, "", (None, None, None)
            self._capture_before(job, cwd, attempt, prompt_file)
            self._write_attempt(attempt)  # recover() computes changes from the before snapshot
        duration: float | None = None
        tail = ""
        tokens: _Tokens = (None, None, None)
        try:
            result, duration, tail, tokens = self._launch(
                job, attempt, route, exe, text, prompt_file, cancel, cwd
            )
        except ShimUnsafeArgs as exc:
            result = AttemptResult(
                "error",
                error=_safe_error(f"shim: {exc}", cwd),
                survived=attempt.pid is not None and not self._reap(attempt),
            )
        except Exception as exc:
            # a runner or parser failure is an executor fault on a resumed job too: it says
            # nothing about the session, so the result is not a failed resume
            result = AttemptResult(
                "error",
                error=_safe_error(f"attempt failed: {type(exc).__name__}: {exc}", cwd),
                survived=attempt.pid is not None and not self._reap(attempt),
            )
        finally:
            self._release_session(route, job)
        if in_git:  # the harness may have changed the tree even on a launch/parsing failure
            if not _cwd_matches(job, cwd):
                result = replace(
                    result,
                    outcome="error",
                    error=_CWD_CHANGED,
                    changed=(),
                    changes_unknown=True,
                )
                tail = _measurement_tail(tail, worktree.WorktreeError(_CWD_CHANGED))
            else:
                try:
                    with self._tree_lock:
                        _, baseline = self._tree_baselines.pop((attempt.job_id, attempt.n))
                        changed, moved = self._changes(cwd, attempt, baseline=baseline)
                    result = replace(result, changed=changed, head_moved=moved)
                except Exception as exc:  # measurement failed: changes are unknown, not "none"
                    result = replace(result, changed=(), changes_unknown=True)
                    tail = _measurement_tail(tail, exc)
            if _cwd_matches(job, cwd):
                self._capture_after(job, cwd, attempt)
            elif job.request.mode == "write" and attempt.patch_unavailable is None:
                attempt.patch_unavailable = "capture_failed"
        return result, duration, tail, tokens

    def _launch(
        self,
        job: Job,
        attempt: Attempt,
        route: Route,
        exe: ResolvedExecutable,
        text: str,
        prompt_file: Path,
        cancel: threading.Event,
        cwd: Path,
    ) -> tuple[AttemptResult, float, str, _Tokens]:
        """Build the command, run the runner, read the logs, and parse the output."""
        adapter = self.harnesses[route.backend or ""].adapter
        mode = job.request.mode
        if job.request.resume_of is not None and job.resume_session_id is None:
            return (
                AttemptResult(
                    "error",
                    error="stored resume session is unavailable",
                    resume_failed=True,
                ),
                0.0,
                "",
                (None, None, None),
            )
        resume = {} if job.resume_session_id is None else {"resume_session": job.resume_session_id}
        backend = route.backend or ""
        effort = resolve_effort(backend, route.model or "", job.request.effort)
        attempt.effort_sent = effort.sent
        attempt.effort_not_sent_reason = effort.not_sent_reason
        options = dict(resume)
        if effort.sent is not None and backend not in {"opencode", "zcode"}:
            options["effort"] = job.request.effort
        try:
            if route.sandbox_write_roots and mode == "write":
                # A linked worktree's git directory sits outside the workspace and pytest uses
                # the system temp. A sandboxed write job needs both paths to stage and test.
                roots = (Path(tempfile.gettempdir()),)
                with contextlib.suppress(worktree.WorktreeError):
                    roots = (worktree.git_dir(cwd), *roots)
                invocation = adapter.build(
                    text,
                    mode,
                    effort.model,
                    exe,
                    prompt_file,
                    sandbox_write_roots=roots,
                    **options,
                )
            else:
                invocation = adapter.build(text, mode, effort.model, exe, prompt_file, **options)
        except Exception as exc:
            error = _safe_error(f"attempt failed: {type(exc).__name__}: {exc}", cwd)
            return (
                AttemptResult(
                    "error",
                    error=error,
                    resume_failed=job.request.resume_of is not None,
                ),
                0.0,
                "",
                (None, None, None),
            )
        credential = self.credentials.issue(job.id)
        invocation = replace(
            invocation,
            env={
                **invocation.env,
                CLIENT_TOKEN_ENV: credential,
                JOB_TOKEN_ENV: credential,
            },
        )

        def on_spawn(pid: int, containment: str) -> None:
            attempt.pid = pid
            attempt.containment = containment
            try:
                attempt.exe_name = self._image(pid)
            except ProcessQueryError:
                attempt.exe_name = None
            attempt.proc_started = self._started(pid)
            self._write_attempt(attempt)

        attempt.containment = "launch_pending"
        self._write_attempt(attempt)
        done = self.runner.run(
            invocation,
            cwd,
            self._timeout_s(job, route),
            prompt_file.parent / f"attempt-{attempt.n}",
            cancel,
            is_final_line=adapter.is_final_line,
            is_progress_line=getattr(adapter, "is_progress_line", None),
            exit_grace_s=self.config.tasks.exit_grace_s,
            on_spawn=on_spawn,
            idle_timeout_s=self._idle_timeout_s(route),
            quiet_while_working=(
                getattr(adapter, "supports_work_state", False)
                and getattr(adapter, "quiet_while_working", False)
            ),
            on_liveness=self._watch_liveness(job.id, attempt.n),
        )
        stdout = _read(done.stdout_path)
        stderr = _read(done.stderr_path)
        observe_model = getattr(adapter, "observe_model", None)
        observed = (
            observe_model(stdout, effort.model) if observe_model is not None else ModelObservation()
        )
        attempt.observed_model = observed.observed_model
        attempt.model_evidence = observed.model_evidence
        tail = _tail(stdout, stderr)
        tokens: _Tokens = (None, None, None)
        if done.cancelled:
            result = AttemptResult("cancelled", survived=done.survived)
        elif done.timed_out:
            if done.idle:
                error = f"executor showed no progress for {int(self.config.tasks.idle_timeout_s)} s"
                detail = self._activity_detail(done)
                if detail:
                    error = f"{error}; {detail}"
            else:
                error = "executor exceeded the allotted time"
            result = AttemptResult(
                "timeout",
                error=error,
                survived=done.survived,
                timeout_kind="idle" if done.idle else "hard",
            )
            # the output up to the timeout may end with the usage line: keep tokens and cost
            try:
                parsed = adapter.parse(stdout, stderr, done.exit_code)
            except Exception:  # truncated or unreadable output: usage stays unknown
                pass
            else:
                attempt.session_id = parsed.session_id
                tokens = (parsed.tokens_in, parsed.tokens_out, parsed.cost_usd)
                result = replace(result, refusal=parsed.refusal)
        else:
            parsed = adapter.parse(stdout, stderr, done.exit_code)
            check_model = getattr(adapter, "check_model", None)
            if getattr(adapter, "supports_model_report", False) and check_model is not None:
                parsed = check_model(parsed, effort.model, stdout)
            attempt.session_id = parsed.session_id
            tokens = (parsed.tokens_in, parsed.tokens_out, parsed.cost_usd)
            outcome = parsed.status
            error = _safe_error(parsed.error, cwd) if parsed.error is not None else None
            if done.survived and outcome == "ok":
                outcome = "error"
                error = "harness process did not exit after stop"
            resume_failed = (
                job.request.resume_of is not None
                and outcome == "error"
                and not parsed.content_rejected
            )
            resumed = (
                job.resume_session_id is not None
                and outcome == "ok"
                and parsed.session_id == job.resume_session_id
            )
            text = parsed.text
            if job.request.resume_of is not None and outcome == "ok" and not resumed:
                outcome = "error"
                error = "harness did not confirm the resumed session"
                text = ""
                resume_failed = True
            result = AttemptResult(
                outcome,
                text=text,
                error=error,
                limit_reset_at=parsed.limit_reset_at,
                survived=done.survived,
                model_unavailable=parsed.model_unavailable,
                content_rejected=parsed.content_rejected,
                refusal=parsed.refusal,
                resumed=resumed,
                resume_failed=resume_failed,
                work_state=parsed.work_state,
                work_state_inputs=parsed.work_state_inputs,
                work_state_provenance=parsed.work_state_provenance,
            )
        return result, done.duration_s, tail, tokens

    @staticmethod
    def _activity_detail(done: ProcessResult) -> str:
        """What was last seen of the harness; empty when there is nothing to add."""
        if done.last_signal is None or done.last_signal_age_s is None:
            return ""
        return f"last activity: {done.last_signal} {int(done.last_signal_age_s)} s ago"

    @staticmethod
    def _changes(
        cwd: Path, attempt: Attempt, *, baseline: worktree.TreeSnapshot | None = None
    ) -> tuple[tuple[str, ...], bool]:
        """Tree changes relative to the before snapshot plus files of new commits if HEAD moved.

        A git failure raises WorktreeError: the caller marks the changes as unknown.
        """
        head_after = worktree.head(cwd)
        before = (attempt.tree_before or {}) if baseline is None else baseline
        files = set(worktree.changed_files(before, worktree.tree_snapshot(cwd)))
        moved = head_after != attempt.head_before
        if moved and head_after is not None:  # without a before HEAD, take the first commit's files
            files.update(worktree.committed_files(cwd, attempt.head_before, head_after))
        return tuple(sorted(files)), moved

    # --- collecting attempt outcomes ---------------------------------------------------

    def _collect(self) -> None:
        for active in [a for a in self._active_snapshot() if a.future is not None]:
            assert active.future is not None
            if active.future.done():
                self._guard(
                    f"collect:{active.job_id}",
                    lambda active=active: self._finish(active, shutdown=False),
                )

    def _release(self, active: _Active) -> None:
        with self._active_lock:
            self._active.pop(active.job_id, None)
            self._live.pop(active.job_id, None)
        with self._drain_condition:
            self._drain_condition.notify_all()
        self.credentials.revoke(active.job_id)
        self._clear_guard_failures(active.job_id)
        if active.repo is not None and self._writers.get(active.repo) == active.job_id:
            del self._writers[active.repo]

    def _result_of(self, active: _Active) -> AttemptResult:
        """Outcome from the Future; if the worker thread could not write it, write it here.

        If this write fails too, the exception propagates: the job gets no terminal status
        with an unfinished attempt, and the next tick or recover() collects it again.
        """
        assert active.future is not None
        try:
            return active.future.result(timeout=0)
        except Exception as exc:
            cause = exc.__cause__ if isinstance(exc, _WriteFailed) and exc.__cause__ else exc
            job = self.jobs.get(active.job_id)
            cwd = Path(job.request.cwd) if job is not None else Path()
            error = _safe_error(f"attempt failed: {type(cause).__name__}: {cause}", cwd)
            if isinstance(exc, _WriteFailed):  # changes and violations are already measured
                result = replace(exc.result, outcome="error", error=error)
            else:
                result = AttemptResult("error", error=error)
            attempts = self.jobs.attempts(active.job_id)
            last = next((a for a in attempts if a.n == active.n), None)
            if last is not None and last.finished_at is None:
                measured = exc.attempt if isinstance(exc, _WriteFailed) else None
                if measured is not None:  # attempt spend is already parsed — don't lose it
                    last.duration_s = measured.duration_s
                    last.tokens_in = measured.tokens_in
                    last.tokens_out = measured.tokens_out
                    last.cost_usd = measured.cost_usd
                    last.cost_estimated = measured.cost_estimated
                    last.patch_unavailable = measured.patch_unavailable
                last.finished_at = self.clock.now()
                last.outcome = "error"
                last.log_tail = result.error
                last.result = result
                self._finalize_attempt(last)  # main thread: the shutdown flag does not apply
            return result

    def _finish(self, active: _Active, *, shutdown: bool) -> None:
        result = self._result_of(active)
        job = self.jobs.get(active.job_id)
        # terminal status already written — do not overwrite
        if job is not None and job.status == "running":
            self._apply(job, active.route.pool, result, shutdown=shutdown)
        # The slot and writer lock are released only after the outcome is applied: on a write
        # failure the job stays with the dispatcher, and the next tick applies it again.
        self._release(active)

    def _apply(
        self,
        job: Job,
        pool: str,
        result: AttemptResult,
        *,
        shutdown: bool,
        recovering: bool = False,
    ) -> None:
        job.same_model = self._same_reported_model(job)
        write = job.request.mode == "write"
        if result.changed is not None:  # changes from all attempts, not just the last one
            job.changed_files = tuple(sorted({*(job.changed_files or ()), *result.changed}))
        violations = list(job.violations)
        if result.head_moved and "head_moved" not in violations:
            violations.append("head_moved")
        if not write and result.changed and "read_mode_files_changed" not in violations:
            violations.append("read_mode_files_changed")
        if result.changes_unknown and "changes_unknown" not in violations:
            violations.append("changes_unknown")
        if result.survived and "orphan_process" not in violations:
            violations.append("orphan_process")
        job.violations = tuple(violations)
        if result.text:
            job.text = result.text
        if result.outcome == "ok" and job.request.structured_findings:
            job.review_findings = parse_review_findings(result.text)
        # An unmeasured tree and a survived process count as a change: on failure a writer
        # ends up as partial.
        changed = (
            bool(result.changed) or result.head_moved or result.changes_unknown or result.survived
        )
        if result.outcome == "limit":
            self._block(pool, result.limit_reset_at, job.id)
        if (
            result.outcome == "timeout"
            and job.route is not None
            and any(item.id == pool and item.kind == "local" for item in self.config.pools)
        ):
            cooldown = timedelta(seconds=self.config.tasks.model_unavailable_cooldown_s)
            self._local_timeouts[job.route] = self.clock.now() + cooldown
        route = next((item for item in self.config.routes if item.id == job.route), None)
        attempt = self.jobs.attempts(job.id)[-1]
        finished_at = attempt.finished_at
        if route is not None and finished_at is not None:
            configured_model = route.model or ""
            model = attempt.observed_model or configured_model
            if result.outcome == "ok":
                self.jobs.clear_model_unavailable(route.id, model, finished_at)
            elif result.outcome in {"error", "timeout"} and result.refusal == "model_unavailable":
                cooldown = timedelta(seconds=self.config.tasks.model_unavailable_cooldown_s)
                until = finished_at + cooldown
                if until > self.clock.now():
                    self.jobs.mark_model_unavailable(
                        route.id,
                        model,
                        finished_at,
                        until,
                        configured_model=configured_model,
                    )
        if job.cancel_requested or (result.outcome == "cancelled" and not shutdown):
            self._move(job, "cancelled")
        elif result.outcome == "ok":
            if job.request.result_path is not None:
                try:
                    job.result_size, job.result_head = self._save_result(
                        job, result.text, recovering=recovering
                    )
                except RequestRejected as exc:
                    self._fail(job, exc.code, exc.message)
                    return
                except OSError:
                    self._fail(job, "result_write_failed", "could not save the job result")
                    return
                job.text = result.text
            job.work_state = result.work_state
            job.work_state_inputs = result.work_state_inputs
            job.work_state_provenance = result.work_state_provenance
            job.error_code = None
            job.error_message = None
            self._move(job, "completed")
        elif shutdown:
            self._emergency(job, "gateway_restarted", "gateway stopped during an attempt", changed)
        elif result.resume_failed:
            self._emergency(
                job,
                "resume_unavailable",
                result.error or "harness session could not be resumed",
                changed,
            )
        elif result.outcome == "limit":
            message = result.error or LIMIT_REASON
            if result.survived or (write and changed):
                self._emergency(job, "limit", message, changed)
                return
            job.excluded_pools = job.excluded_pools | {pool}
            attempts = self.jobs.attempts(job.id)
            if len(attempts) >= self.config.tasks.max_attempts:
                self._exhausted(job, attempts[-1])
                return
            job.error_code = None
            job.error_message = None
            self._move(job, "queued")  # next attempt runs in a different pool
        elif result.outcome == "timeout":
            self._emergency(job, "timeout", result.error or "timeout", changed)
        elif result.refusal == "content_refused" and not changed and not result.survived:
            self._content_rejected(job, result)
        elif not changed and not result.survived and job.request.route is None:
            # executor error with nothing changed and no surviving process: exclude the route
            # and retry elsewhere; a writing attempt with changes ends partial below
            job.excluded_routes = job.excluded_routes | {job.route}
            attempts = self.jobs.attempts(job.id)
            if len(attempts) >= self.config.tasks.max_attempts:
                self._exhausted(job, attempts[-1])
                return
            job.error_code = None
            job.error_message = None
            self._move(job, "queued")  # next attempt runs on another route
        else:
            self._emergency(job, "executor_error", result.error or "executor error", changed)

    def _save_result(self, job: Job, text: str, *, recovering: bool) -> tuple[int, str]:
        # A retry after a failed store update can reuse the already published file.
        saved = self._saved_results.get(job.id)
        if saved is not None:
            return saved
        tasks = self.config.tasks
        cwd = check_cwd(job.request.cwd, tasks)
        checked = self._checked_cwds.get(job.id)
        if checked is not None and not _cwd_matches(job, checked):
            raise RequestRejected("cwd_changed", _CWD_CHANGED)
        target = check_result_path(job.request, cwd, tasks, recovering=recovering)
        data = text.encode("utf-8")
        saved = (len(data), "\n".join(text[:1000].splitlines()[:5]))
        if recovering and not job.request.overwrite:
            try:
                with target.open("rb") as stream:
                    matches = stream.read(len(data) + 1) == data
            except FileNotFoundError:
                pass
            else:
                if matches:
                    return saved
                raise RequestRejected("result_exists", "result_path already exists")
        self._publish_and_rebase_snapshots(job, cwd, target, data)
        self._saved_results[job.id] = saved
        return saved

    def _publish_and_rebase_snapshots(self, job: Job, cwd: Path, target: Path, data: bytes) -> None:
        # Snapshots must miss the temporary file, and only the destination can change the baseline.
        with self._tree_lock:
            eligible = {}
            for root, baseline in self._tree_baselines.values():
                if not target.is_relative_to(root):
                    continue
                if root not in eligible:
                    relative = target.relative_to(root).as_posix()
                    try:
                        before = worktree.tree_snapshot(root).get(relative)
                    except worktree.WorktreeError:
                        continue
                    eligible[root] = (relative, before, [])
                relative, before, baselines = eligible[root]
                if baseline.get(relative) == before:
                    baselines.append(baseline)
            published = self._publish_result(job, cwd, target, data)
            for root, (relative, _, baselines) in eligible.items():
                try:
                    after = worktree.tree_snapshot(root).get(relative)
                    current = target.stat()
                except (OSError, worktree.WorktreeError):
                    continue
                if not os.path.samestat(published, current) or (
                    current.st_size,
                    current.st_mtime_ns,
                ) != (published.st_size, published.st_mtime_ns):
                    continue
                if after is not None and after[1:] != (published.st_size, published.st_mtime_ns):
                    continue
                for baseline in baselines:
                    if after is None:
                        baseline.pop(relative, None)
                    else:
                        baseline[relative] = after

    def _publish_result(self, job: Job, cwd: Path, target: Path, data: bytes) -> os.stat_result:
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                temp = Path(stream.name)
                stream.write(data)
            if check_result_path(job.request, cwd, self.config.tasks) != target:
                raise RequestRejected("bad_result_path", "result directory changed before saving")
            published = temp.stat()
            try:
                if job.request.overwrite:
                    temp.replace(target)
                elif os.name == "nt":
                    temp.rename(target)
                else:
                    # POSIX rename replaces existing files; linking publishes without clobbering.
                    os.link(temp, target)
            except FileExistsError as exc:
                raise RequestRejected("result_exists", "result_path already exists") from exc
            return published
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def _same_reported_model(self, job: Job) -> bool:
        if job.request.review_of is None:
            return False
        reviewed = self.jobs.get(job.request.review_of)
        attempts = self.jobs.attempts(job.id)
        reviewed_attempts = [] if reviewed is None else self.jobs.attempts(reviewed.id)
        if not attempts or not reviewed_attempts:
            return False
        current, author = attempts[-1], reviewed_attempts[-1]
        if current.model_evidence != "reported" or author.model_evidence != "reported":
            return False
        if not current.observed_model or not author.observed_model:
            return False
        return current.observed_model.strip().casefold() == author.observed_model.strip().casefold()

    def _content_rejected(self, job: Job, result: AttemptResult) -> None:
        """The provider refused the prompt on content grounds; not a route or executor failure.

        A pinned job fails at once. An unpinned job moves off the route and every enabled
        route of the same model — the same moderation applies there — and is retried
        elsewhere; when no route is left, `_no_route` keeps the `content_rejected` code.
        """
        message = result.error or "provider rejected the request content"
        if job.request.route is not None:
            self._fail(job, "content_rejected", message)
            return
        group = next(
            (route.model_group for route in self.config.routes if route.id == job.route),
            None,
        )
        same_model = {
            route.id for route in self.config.routes if route.enabled and route.model_group == group
        }
        job.excluded_routes = job.excluded_routes | {job.route} | same_model
        attempts = self.jobs.attempts(job.id)
        if len(attempts) >= self.config.tasks.max_attempts:
            self._fail(job, "content_rejected", message)
            return
        job.error_code = None
        job.error_message = None
        self._move(job, "queued")  # next attempt runs on a route of another model

    def _emergency(self, job: Job, code: str, message: str, changed: bool) -> None:
        """Emergency outcome: partial for a writing attempt with changes, otherwise failed."""
        job.error_code = code
        job.error_message = message
        partial = job.request.mode == "write" and changed
        self._move(job, "partial" if partial else "failed")

    def _block(self, pool: str, reset_at: datetime | None, job_id: str) -> None:
        now = self.clock.now()
        tasks = self.config.tasks
        if reset_at is not None and reset_at > now:
            until = reset_at
        else:
            hits = max(1, self.jobs.limit_hits_in_row(pool))  # the current limit hit is recorded
            seconds = min(tasks.limit_backoff_s * 2 ** (hits - 1), tasks.limit_backoff_max_s)
            until = now + timedelta(seconds=seconds)
        # An active block is never shortened: a parallel limit hit does not cancel an
        # already recognized reset time. The event carries the deadline that actually applies.
        block = self.jobs.add_block(PoolBlock(pool, until, LIMIT_REASON), job_id)
        self.bus.publish("pool.blocked", {"pool": pool, "until": block.until.isoformat()})

    # --- gateway drain and shutdown ----------------------------------------------------

    def begin_drain(self) -> bool:
        """Pause new attempt starts; false when a drain or shutdown is already under way."""
        with self._lock:
            if self._stopped or self._draining:
                return False
            self._draining = True
            return True

    def cancel_drain(self) -> None:
        """Resume ordinary scheduling after a drain that did not hand off the gateway."""
        with self._lock:
            self._draining = False
        with self._drain_condition:
            self._drain_condition.notify_all()

    def drain_state(self) -> dict[str, Any]:
        """Gateway scheduling state and the attempts a drain is still waiting for."""
        running = sorted(active.job_id for active in self._active_snapshot())
        return {"status": "draining" if self._draining else "ok", "running_jobs": running}

    def wait_for_drain(self, timeout_s: float | None) -> bool:
        """Wait until every running attempt is collected, without cancelling any attempt."""
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        with self._drain_condition:
            while self._draining:
                if not self._active_snapshot():
                    return True
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._drain_condition.wait(remaining)
            return False

    def shutdown(self, wait_s: float | None = None) -> None:
        """Cancel attempts, wait for the overall deadline, and seal worker-thread writes."""
        timeout = self.stop_wait_s if wait_s is None else wait_s
        deadline = time.monotonic() + timeout
        # The stop signal and attempt cancellation do not wait for the lock: a dispatcher
        # tick may hold it for the whole directory check (git has its own deadline).
        with self._active_lock:  # an attempt inserted after this is cancelled by _start itself
            self._stopped = True
        for active in self._active_snapshot():
            active.cancel.set()
        if self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            try:
                active = self._active_snapshot()
                for item in active:
                    item.cancel.set()
            finally:
                self._lock.release()
        else:
            active = self._active_snapshot()
            for item in active:
                item.cancel.set()
        futures = [a.future for a in active if a.future is not None]
        concurrent.futures.wait(futures, timeout=max(0.0, deadline - time.monotonic()))
        with self._store_lock:
            self._sealed = True
            # a thread done by now has written its outcome; a late one has not
            done = [f for f in futures if f.done()]
        if self._lock.acquire(timeout=LOCK_GRACE_S):
            try:
                for active in self._active_snapshot():
                    if active.future in done:
                        try:
                            self._finish(active, shutdown=True)
                        except Exception:  # outcome not written: the job stays running
                            log.exception("attempt outcome not applied on shutdown")
                # the ones that did not finish in time stay running until recover()
            finally:
                self._lock.release()
        else:
            log.warning("dispatcher step held the lock: recover() will settle the outcomes")


__all__ = ["ERROR_TEXT_MAX", "LOG_TAIL_CHARS", "Dispatcher", "RecoverFailed", "decision_snapshot"]
