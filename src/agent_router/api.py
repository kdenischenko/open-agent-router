"""Gateway HTTP API (prefix /api/v1) and FastAPI application assembly."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Annotated, Any

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from agent_router import __version__, health, mcp_server
from agent_router.auth import (
    Identity,
    JobCredentials,
    Role,
    Tokens,
    host_allowed,
    identity_for,
)
from agent_router.clock import Clock, to_utc
from agent_router.collectors.claude_statusline import (
    accept_statusline,
    observations_from_rate_limits,
)
from agent_router.config import TIERS, Config
from agent_router.events import EventBus
from agent_router.jobs import (
    KINDS,
    MODES,
    RATING_VALUES,
    STATUSES,
    TERMINAL,
    TIER_SOURCES,
    Attempt,
    Job,
    JobRequest,
    Rating,
    RequestRejected,
    TierLabelJob,
    WrongState,
    routing_override,
    validate_request_directory,
)
from agent_router.ledger import window_state
from agent_router.periods import parse_moment, parse_span
from agent_router.registry import Counter, load_counter
from agent_router.renewal import publish_renewal_warnings
from agent_router.review_findings import review_finding_counts, review_findings_to_data
from agent_router.service import (
    Gateway,
    advice_pool_summary,
    advise,
    decision_json,
    inferred_review_targets,
    worker_loop,
)
from agent_router.sinks import EventSink, SinkMonitor, attach_sinks
from agent_router.store import Observation, Store
from agent_router.task_profile import (
    DEFAULT_DOMAIN_CONFIDENCE_FLOOR,
    ProfileError,
    TaskProfileRecord,
    declared_profile,
    profile_json,
)
from agent_router.usage_reader import UnknownPoolError, UsageReader

STOP_WAIT_S = 2.0
WAIT_MAX_S = 110.0  # max time to wait for a job in a single request
WAIT_SAFETY_S = 1.0  # safety interval for re-reading the job in wait
WAIT_MANY_MAX = 50
WAIT_MANY_CHANGED_FILES_MAX = 20
WAIT_MANY_TEXT_BYTES_MAX = 8 * 1024
JOBS_LIST_MAX = 200
TIER_LABEL_PROMPT_CHARS = 120


class ApiError(Exception):
    """API error: response body is {"error": {"code", "message"}}."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def error_response(status: int, code: str, message: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status_code=status, headers=headers
    )


class HostCheck:
    """Rejects requests with a foreign Host header (DNS rebinding protection).

    Pure ASGI instead of ``@app.middleware("http")``: the BaseHTTPMiddleware wrapper
    hides the ``http.disconnect`` message from the handler, so ``wait`` never learned
    that the connection was dropped.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            raw = next((value for name, value in scope["headers"] if name == b"host"), None)
            if not host_allowed(None if raw is None else raw.decode("latin-1")):
                response = error_response(400, "bad_host", "host header not accepted")
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class McpGate:
    """Bearer auth and strict origin check for MCP, plus the request port and credential.

    The SDK transport accepts any loopback port in the Origin header, so the gateway
    checks the origin itself: only the exact receiving loopback origin passes. The
    receiving port and credential are pinned into contextvars that the MCP tools read to
    self-call the gateway. Pure ASGI for the same reason as HostCheck.
    """

    def __init__(self, app: Any, tokens: Tokens, job_credentials: JobCredentials) -> None:
        self.app = app
        self.tokens = tokens
        self.job_credentials = job_credentials

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        server = scope.get("server")
        port = server[1] if server is not None else None
        raw_origin = next((value for name, value in scope["headers"] if name == b"origin"), None)
        if raw_origin is not None:
            allowed = isinstance(port, int) and raw_origin.decode("latin-1") in (
                f"http://127.0.0.1:{port}",
                f"http://localhost:{port}",
            )
            if not allowed:
                response = error_response(403, "forbidden_origin", "origin not accepted")
                await response(scope, receive, send)
                return
        raw_auth = next(
            (value for name, value in scope["headers"] if name == b"authorization"), None
        )
        scheme, _, value = (raw_auth.decode("latin-1") if raw_auth is not None else "").partition(
            " "
        )
        token = value.strip()
        if (
            scheme.lower() != "bearer"
            or identity_for(token, self.tokens, self.job_credentials) is None
        ):
            response = error_response(401, "unauthorized", "missing or invalid token")
            await response(scope, receive, send)
            return
        reset_token = mcp_server.request_token.set(token)
        try:
            if not isinstance(port, int):
                await self.app(scope, receive, send)
                return
            reset_port = mcp_server.request_port.set(port)
            try:
                await self.app(scope, receive, send)
            finally:
                mcp_server.request_port.reset(reset_port)
        finally:
            mcp_server.request_token.reset(reset_token)


SECURITY_HEADERS = (
    (b"cache-control", b"no-store"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
)


class SecurityHeaders:
    """Security headers on every HTTP response.

    A static file actually served (2xx or 304 under `/static/`) keeps its normal caching
    headers; every other response (dashboard pages, fragments, API responses, errors on any
    path, including the 400/413 responses of HostCheck and BodyLimit) is marked as
    non-cacheable. Pure ASGI for the same reason as HostCheck: it must wrap every response,
    including the ones produced before the router is reached.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        static = scope["path"].startswith("/static/")

        async def secured_send(message: Any) -> None:
            if message["type"] == "http.response.start":
                served_file = static and (
                    200 <= message["status"] < 300 or message["status"] == 304
                )
                extra = SECURITY_HEADERS[1:] if served_file else SECURITY_HEADERS
                headers = list(message.get("headers", []))
                if not served_file:
                    headers = [pair for pair in headers if pair[0].lower() != b"cache-control"]
                headers.extend(extra)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, secured_send)


# a JSON string spends at most twelve bytes on one character: a surrogate pair escaped as two \uXXXX
JSON_BYTES_PER_CHAR = 12
API_BODY_OVERHEAD_BYTES = 64 * 1024  # job fields other than the prompt, and JSON syntax
FORM_BODY_MAX_BYTES = 64 * 1024  # dashboard forms carry a token and a few short fields


def api_body_limit(config: Config) -> int:
    """Largest accepted body under /api/ and /mcp: room for the longest prompt accepted."""
    return config.tasks.max_prompt_chars * JSON_BYTES_PER_CHAR + API_BODY_OVERHEAD_BYTES


class BodyTooLarge(Exception):
    """Raised from receive once a streamed body passes the limit."""


class BodyLimit:
    """Rejects a request body over the limit with 413 before the route parses it.

    The token check runs only after FastAPI has read and parsed the body, so without this
    any local process or a cross-origin page could make the gateway hold gigabytes in memory.
    A declared Content-Length is checked up front; a body without it is counted as it streams,
    and whatever response the app produced after the limit was passed is replaced by the 413.
    """

    def __init__(self, app: Any, *, api_limit: int) -> None:
        self.app = app
        self.api_limit = api_limit

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = (
            self.api_limit
            if scope["path"] == "/mcp" or scope["path"].startswith("/api/")
            else FORM_BODY_MAX_BYTES
        )
        declared = next(
            (value for name, value in scope["headers"] if name == b"content-length"), None
        )
        if declared is not None and declared.strip().isdigit() and int(declared) > limit:
            await self.reject(scope, receive, send, limit)
            return
        received = 0
        exceeded = False
        started = False

        async def counting_receive() -> Any:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise BodyTooLarge
            return message

        async def guarded_send(message: Any) -> None:
            nonlocal started
            if exceeded and not started:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except Exception:
            if not exceeded or started:
                raise
        if exceeded and not started:
            await self.reject(scope, receive, send, limit)

    @staticmethod
    async def reject(scope: Any, receive: Any, send: Any, limit: int) -> None:
        response = error_response(413, "body_too_large", f"request body larger than {limit} bytes")
        await response(scope, receive, send)


def require(gateway: Gateway, role: Role) -> Callable[[Request], Awaitable[Identity]]:
    """FastAPI dependency: identity from the Authorization header; admin satisfies client."""

    async def check(request: Request) -> Identity:
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        found = (
            identity_for(value.strip(), gateway.tokens, gateway.job_credentials)
            if scheme.lower() == "bearer"
            else None
        )
        if found is None:
            raise ApiError(401, "unauthorized", "missing or invalid token")
        if role == "admin" and found.role != "admin":
            raise ApiError(403, "forbidden", "admin token required")
        return found

    return check


# how long a calibration response waits for the extra counter sample: opencode stats may run
# for up to its own timeout, while client commands give up after 5 s
AFTER_CALIBRATION_WAIT_S = 2.0


class ObservationBody(BaseModel):
    """Manual calibration body: percent 0..100 and at most one reset-time field."""

    model_config = ConfigDict(extra="forbid")

    pool: str
    window: str
    percent: StrictFloat | StrictInt = Field(ge=0, le=100)
    resets_at: AwareDatetime | None = None
    resets_in: str | None = None


class UsageRefreshBody(BaseModel):
    """POST /api/v1/usage/refresh body: one pool, or every pool with a usage source."""

    model_config = ConfigDict(extra="forbid")

    pool: StrictStr | None = None


class RestartBody(BaseModel):
    """POST /api/v1/restart body: drain attempts, with an optional wait bound."""

    model_config = ConfigDict(extra="forbid")

    drain: bool
    timeout_s: StrictFloat | StrictInt | None = Field(default=None, ge=0)


def calibrate(gateway: Gateway, body: ObservationBody) -> dict[str, Any]:
    """Manual calibration: observation with source manual, always accepted."""
    pool = gateway.pool(body.pool)
    if pool is None:
        raise ApiError(422, "unknown_pool", f"unknown pool: {body.pool}")
    window = next((item for item in pool.windows if item.id == body.window), None)
    if window is None:
        raise ApiError(422, "unknown_window", f"pool {pool.id} has no window: {body.window}")
    if body.resets_at is not None and body.resets_in is not None:
        raise ApiError(422, "bad_request", "pass either resets_at or resets_in, not both")
    now = gateway.clock.now()
    resets_at = None if body.resets_at is None else to_utc(body.resets_at)
    if body.resets_in is not None:
        try:
            resets_at = now + parse_span(body.resets_in)
        except ValueError as exc:
            raise ApiError(422, "bad_request", str(exc)) from exc
    if resets_at is not None and resets_at <= now:
        raise ApiError(422, "bad_request", "reset time is already in the past")
    if resets_at is not None and window.kind == "rolling":
        raise ApiError(
            422,
            "bad_request",
            f"window {window.id} is rolling: it has no reset time, calibrate without a reset",
        )
    obs = Observation(pool.id, body.window, float(body.percent) / 100.0, now, resets_at, "manual")
    with gateway.write_lock:
        added = gateway.record_observation(obs)
    _after_calibration(gateway, pool.id)
    kept = (
        window_state(pool, window, gateway.store, now).resets_at if window.kind == "fixed" else None
    )
    return {
        "added": added,
        "pool": obs.pool,
        "window": obs.window,
        "fraction": obs.fraction,
        "observed_at": obs.observed_at.isoformat(),
        "resets_at": None if obs.resets_at is None else obs.resets_at.isoformat(),
        "source": obs.source,
        "window_resets_at": None if kept is None else kept.isoformat(),
    }


def _after_calibration(gateway: Gateway, pool_id: str) -> None:
    """Runs the extra counter sampling; a slow counter finishes after the response."""
    hooks = list(gateway.after_calibration)
    if not hooks:
        return

    def run() -> None:
        for hook in hooks:
            with contextlib.suppress(
                Exception
            ):  # a failed extra sampling must not break calibration
                hook(pool_id)

    worker = threading.Thread(target=run, name="after-calibration", daemon=True)
    worker.start()
    worker.join(AFTER_CALIBRATION_WAIT_S)


def accept_signal(gateway: Gateway, payload: Any) -> int:
    """status line rate_limits block → observations; returns how many were accepted."""
    settings = gateway.config.statusline
    if settings is None or not isinstance(payload, Mapping):
        return 0
    pool = gateway.pool(settings.pool)
    if pool is None:
        return 0
    windows = {window.id for window in pool.windows}
    now = gateway.clock.now()
    accepted = 0
    for obs in observations_from_rate_limits(payload.get("rate_limits"), now, settings):
        if obs.window not in windows:
            continue
        with gateway.write_lock:  # staleness check and write happen as one atomic block
            last = gateway.store.last_observation(obs.pool, obs.window)
            if not accept_statusline(obs, last, now):
                continue
            gateway.record_observation(obs)
        accepted += 1
    return accepted


class JobBody(BaseModel):
    """POST /api/v1/jobs body; validate_request checks the values."""

    model_config = ConfigDict(extra="forbid")

    prompt: StrictStr
    cwd: StrictStr
    mode: StrictStr = "read"
    tier: StrictStr | None = None
    kind: StrictStr | None = None
    caller: StrictStr | None = None
    route: StrictStr | None = None
    timeout_s: Any = None  # fractional, boolean, etc. — error code bad_timeout, not bad_request
    effort: StrictStr | None = None
    exclude_pools: list[Annotated[StrictStr, Field(min_length=1)]] | None = None
    prefer_routes: list[Annotated[StrictStr, Field(min_length=1)]] | None = None
    review_of: Annotated[StrictStr, Field(min_length=1)] | None = None
    structured_findings: StrictBool = False
    resume_of: Annotated[StrictStr, Field(min_length=1)] | None = None
    request_id: StrictStr | None = None  # format checked later: bad_request_id, not bad_request
    isolation: StrictStr | None = None
    task_profile: dict[str, Any] | None = None
    result_path: StrictStr | None = None
    overwrite: StrictBool = False


class RatingBody(BaseModel):
    """POST /api/v1/jobs/{id}/rating body; the note text is not stored."""

    model_config = ConfigDict(extra="forbid")

    value: StrictStr
    should_tier: StrictStr | None = None
    by: StrictStr | None = None
    note: StrictStr | None = None


class TierLabelBody(BaseModel):
    """POST /api/v1/jobs/{id}/tier-label body; no outcome rating is accepted."""

    model_config = ConfigDict(extra="forbid")

    should_tier: StrictStr


class WaitManyBody(BaseModel):
    """POST /api/v1/jobs/wait body: one any-completion wait and optional state deltas."""

    model_config = ConfigDict(extra="forbid")

    job_ids: list[Annotated[StrictStr, Field(min_length=1)]] = Field(
        min_length=1, max_length=WAIT_MANY_MAX
    )
    timeout: float = WAIT_MAX_S
    known: dict[StrictStr, StrictStr] = Field(default_factory=dict)


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else to_utc(moment).isoformat()


def rating_json(rating: Rating) -> dict[str, Any]:
    """Job rating in the JSON response: no note text, only its hash and length."""
    return {
        "job_id": rating.job_id,
        "value": rating.value,
        "should_tier": rating.should_tier,
        "by": rating.by,
        "note_sha256": rating.note_sha256,
        "note_chars": rating.note_chars,
        "at": _iso(rating.at),
    }


def tier_label_job_json(found: TierLabelJob) -> dict[str, Any]:
    """One labelling row: no full prompt, only a bounded single-line preview."""
    job = found.job
    return {
        "id": job.id,
        "created_at": _iso(job.created_at),
        "kind": job.request.kind,
        "tier": job.tier,
        "tier_source": job.tier_source,
        "votes": [
            {"classifier_id": vote.classifier_id, "tier": vote.tier, "error": vote.error}
            for vote in found.votes
        ],
        "prompt": " ".join(job.request.prompt.split())[:TIER_LABEL_PROMPT_CHARS],
        "should_tier": found.should_tier,
    }


def require_dispatcher(gateway: Gateway) -> Any:
    """Job dispatcher, or the 503 tasks_disabled error shared by the jobs routes."""
    if gateway.dispatcher is None:
        raise ApiError(503, "tasks_disabled", "job dispatcher is not running")
    return gateway.dispatcher


def submit_job(gateway: Gateway, body: JobBody) -> Job:
    """Validate and submit a job through the dispatcher used by the API and dashboard."""
    return submit_job_created(gateway, body)[0]


def submit_job_created(gateway: Gateway, body: JobBody) -> tuple[Job, bool]:
    """Submit a job; the flag tells a new job (201) apart from a replayed one (200)."""
    dispatcher = require_dispatcher(gateway)
    try:
        task_profile = None if body.task_profile is None else declared_profile(body.task_profile)
    except ProfileError as exc:
        raise ApiError(422, "bad_task_profile", str(exc)) from exc
    request = JobRequest(
        prompt=body.prompt,
        cwd=Path(body.cwd),
        mode=body.mode,  # type: ignore[arg-type]
        tier=body.tier,  # type: ignore[arg-type]
        kind=body.kind,
        caller=body.caller,
        route=body.route,
        timeout_s=body.timeout_s,
        effort=body.effort,  # type: ignore[arg-type]
        excluded_pools=frozenset(body.exclude_pools or []),
        preferred_routes=tuple(body.prefer_routes or []),
        review_of=body.review_of,
        structured_findings=body.structured_findings,
        resume_of=body.resume_of,
        request_id=body.request_id,
        isolation=body.isolation,  # type: ignore[arg-type]
        task_profile=task_profile,
        result_path=body.result_path,
        overwrite=body.overwrite,
    )
    try:
        return dispatcher.submit_tracked(request)
    except RequestRejected as exc:
        status = 429 if exc.code == "queue_full" else 422
        raise ApiError(status, exc.code, exc.message) from exc


def job_json(
    job: Job,
    attempts: Sequence[Attempt],
    rating: Rating | None = None,
    task_profile: TaskProfileRecord | None = None,
    *,
    include_text: bool | None = None,
) -> dict[str, Any]:
    """Job state and result; the prompt and tokens are not included."""
    if include_text is None:
        include_text = job.request.result_path is None
    tail = None
    if include_text:
        tail = next((a.log_tail for a in reversed(attempts) if a.log_tail), None)
    data = {
        "id": job.id,
        "status": job.status,
        "mode": job.request.mode,
        "isolation": job.request.isolation,
        "worktree_path": None if job.worktree_path is None else str(job.worktree_path),
        "worktree_branch": job.worktree_branch,
        "base_commit": job.base_commit,
        "tier": job.tier,
        "tier_source": job.tier_source,
        "classifier_tier": job.classifier_tier,
        "classifier_confidence": job.classifier_confidence,
        "prompt_sha256": job.prompt_sha256,
        "prompt_chars": job.prompt_chars,
        "kind": job.request.kind,
        "caller": job.request.caller,
        "resume_of": job.request.resume_of,
        "resumed": any(
            attempt.result is not None and attempt.result.resumed for attempt in attempts
        ),
        "route": job.route,
        "reason": job.reason,
        "effort": job.request.effort,
        "approval": None
        if job.approval_route is None
        else {"route": job.approval_route, "deadline": _iso(job.approval_deadline)},
        "attempts": [
            {
                "n": a.n,
                "route": a.route,
                "pool": a.pool,
                "started_at": _iso(a.started_at),
                "finished_at": _iso(a.finished_at),
                "outcome": a.outcome,
                "duration_s": a.duration_s,
                "tokens_in": a.tokens_in,
                "tokens_out": a.tokens_out,
                "cost_usd": a.cost_usd,
                "patch_unavailable": a.patch_unavailable,
                "timeout_kind": a.result.timeout_kind
                if a.outcome == "timeout" and a.result is not None
                else None,
                "observed_model": a.observed_model,
                "model_evidence": a.model_evidence,
                "session_id": a.session_id,
                "effort_sent": a.effort_sent,
                "effort_not_sent_reason": a.effort_not_sent_reason,
                "resumed": a.result is not None and a.result.resumed,
            }
            for a in attempts
        ],
        "text": job.text if include_text else None,
        "work_state": job.work_state,
        "work_state_inputs": list(job.work_state_inputs),
        "work_state_provenance": job.work_state_provenance,
        "review_findings": review_findings_to_data(job.review_findings),
        **(
            {
                "result_path": job.request.result_path,
                "result_size": job.result_size,
                "result_head": job.result_head,
            }
            if job.request.result_path is not None
            else {}
        ),
        "changed_files": None if job.changed_files is None else list(job.changed_files),
        **({"no_changes": job.no_changes} if job.request.mode == "write" else {}),
        "violations": list(job.violations),
        "error": None
        if job.error_code is None
        else {"code": job.error_code, "message": job.error_message or ""},
        "log_tail": tail,
        "created_at": _iso(job.created_at),
        "finished_at": _iso(job.finished_at),
        "rating": None if rating is None else rating_json(rating),
        "cancel_requested": job.cancel_requested,
        "same_model": job.same_model,
        "task_profile": None if task_profile is None else profile_json(task_profile),
    }
    if job.review_findings is not None:
        data.update(review_finding_counts(job.review_findings))
    return data


def stored_job_json(
    jobs: Any,
    job: Job,
    attempts: Sequence[Attempt],
    rating: Rating | None = None,
    *,
    verbose: bool = False,
    include_text: bool | None = None,
    domain_confidence_floor: float = DEFAULT_DOMAIN_CONFIDENCE_FLOOR,
) -> dict[str, Any]:
    records = []
    profile = None
    try:
        options = (
            {}
            if domain_confidence_floor == DEFAULT_DOMAIN_CONFIDENCE_FLOOR
            else {"domain_confidence_floor": domain_confidence_floor}
        )
        profile = jobs.task_profile(job.id, **options)
        if verbose and hasattr(jobs, "profile_records"):
            records = jobs.profile_records(job.id)
        elif profile is not None:
            records = [profile]
    except Exception:
        logging.getLogger(__name__).exception("task profiles unavailable: %s", job.id)
    data = job_json(job, attempts, rating, profile, include_text=include_text)
    if verbose:
        data["task_profiles"] = [profile_json(record) for record in records]
    return data


def tier_labels(
    gateway: Gateway,
    *,
    kind: str | None,
    since: str | None,
    until: str | None,
    unlabelled: bool,
    limit: int,
) -> dict[str, Any]:
    """List finished jobs with votes for tier confirmation or correction."""
    dispatcher = require_dispatcher(gateway)
    if kind is not None and kind not in KINDS:
        raise ApiError(422, "bad_request", f"unknown job kind: {kind}")
    if not 1 <= limit <= JOBS_LIST_MAX:
        raise ApiError(422, "bad_request", f"limit must be between 1 and {JOBS_LIST_MAX}")
    try:
        since_moment = parse_moment(since) if since is not None else None
        until_moment = parse_moment(until) if until is not None else None
    except ValueError as exc:
        raise ApiError(422, "bad_request", str(exc)) from exc
    if since_moment is not None and until_moment is not None and since_moment >= until_moment:
        raise ApiError(422, "bad_request", "since must be before until")
    found = dispatcher.jobs.tier_label_jobs(
        kind=kind,
        since=since_moment,
        until=until_moment,
        unlabelled=unlabelled,
        limit=limit,
    )
    return {"jobs": [tier_label_job_json(job) for job in found]}


def rate(gateway: Gateway, job_id: str, body: RatingBody) -> dict[str, Any]:
    """Rate a finished job: validate, store the rating and publish job.rated."""
    dispatcher = require_dispatcher(gateway)
    job = dispatcher.jobs.get(job_id)
    if job is None:
        raise ApiError(404, "job_not_found", f"job not found: {job_id}")
    if job.status not in TERMINAL:
        raise ApiError(409, "job_not_finished", f"job is not finished yet: {job.status}")
    if body.value not in RATING_VALUES:
        raise ApiError(422, "bad_rating", f"unknown rating: {body.value}")
    if body.should_tier is not None and body.should_tier not in TIERS:
        raise ApiError(422, "bad_tier", f"unknown tier: {body.should_tier}")
    rating = Rating(
        job_id=job_id,
        value=body.value,
        should_tier=body.should_tier,
        by=body.by,
        note_sha256=None
        if body.note is None
        else hashlib.sha256(body.note.encode("utf-8")).hexdigest(),
        note_chars=None if body.note is None else len(body.note),
        at=gateway.clock.now(),
    )
    dispatcher.jobs.add_rating(rating)
    dispatcher.refresh_optimizer(job_id)
    gateway.bus.publish(
        "job.rated",
        {
            "job_id": job_id,
            "job": job_id,
            "value": rating.value,
            "should_tier": rating.should_tier,
        },
    )
    return stored_job_json(
        dispatcher.jobs,
        job,
        dispatcher.jobs.attempts(job_id),
        rating,
        domain_confidence_floor=gateway.config.task_profile.domain_confidence_floor,
    )


def label_tier(gateway: Gateway, job_id: str, body: TierLabelBody) -> dict[str, Any]:
    """Confirm or correct a finished job's tier without creating or changing its outcome."""
    dispatcher = require_dispatcher(gateway)
    job = dispatcher.jobs.get(job_id)
    if job is None:
        raise ApiError(404, "job_not_found", f"job not found: {job_id}")
    if job.status not in TERMINAL:
        raise ApiError(409, "job_not_finished", f"job is not finished yet: {job.status}")
    if body.should_tier not in TIERS:
        raise ApiError(422, "bad_tier", f"unknown tier: {body.should_tier}")
    rating, already_labelled = dispatcher.jobs.label_tier(
        job_id, body.should_tier, gateway.clock.now()
    )
    if not already_labelled:
        dispatcher.refresh_optimizer(job_id)
    return {
        "job_id": job_id,
        "should_tier": rating.should_tier,
        "already_labelled": already_labelled,
        "rating": rating_json(rating),
    }


def _settled(job: Job, now: datetime) -> bool:
    """A job the wait call returns for: finished, or waiting on a human decision."""
    return (
        job.status in TERMINAL
        or job.status == "awaiting_approval"
        or (job.approval_deadline is not None and job.approval_deadline <= now)
    )


def _wait_many_job_json(job: Job) -> dict[str, Any]:
    text = job.text if job.request.result_path is None else None
    text_truncated = False
    if text is not None:
        encoded = text.encode("utf-8")
        if len(encoded) > WAIT_MANY_TEXT_BYTES_MAX:
            text = encoded[:WAIT_MANY_TEXT_BYTES_MAX].decode("utf-8", errors="ignore")
            text_truncated = True
    changed_files = job.changed_files
    total = None if changed_files is None else len(changed_files)
    return {
        "id": job.id,
        "status": job.status,
        "route": job.route,
        "text": text,
        **(
            {
                "result_path": job.request.result_path,
                "result_size": job.result_size,
                "result_head": job.result_head,
            }
            if job.request.result_path is not None
            else {}
        ),
        **(
            {
                "isolation": job.request.isolation,
                "worktree_path": None if job.worktree_path is None else str(job.worktree_path),
                "worktree_branch": job.worktree_branch,
                "base_commit": job.base_commit,
            }
            if job.request.isolation is not None
            else {}
        ),
        "text_truncated": text_truncated,
        "changed_files": None
        if changed_files is None
        else list(changed_files[:WAIT_MANY_CHANGED_FILES_MAX]),
        "changed_files_total": total,
        "changed_files_truncated": total is not None and total > WAIT_MANY_CHANGED_FILES_MAX,
        "error": None
        if job.error_code is None
        else {"code": job.error_code, "message": job.error_message or ""},
    }


class Background:
    """App background threads: each gets a stop event and is joined for at most 2 s."""

    def __init__(self) -> None:
        self.stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self, name: str, target: Callable[[threading.Event], None]) -> None:
        thread = threading.Thread(target=target, args=(self.stop,), name=name, daemon=True)
        self._threads.append(thread)
        thread.start()

    def shutdown(self) -> None:
        self.stop.set()
        for thread in self._threads:
            thread.join(STOP_WAIT_S)
        self._threads.clear()


HEALTH_PUBLISHED_KEY = "health_published"  # statuses announced by health.changed


def _load_published(gateway: Gateway) -> dict[str, str]:
    """Statuses announced before a restart; a missing or damaged record starts afresh."""
    try:
        found = json.loads(gateway.settings.get(HEALTH_PUBLISHED_KEY) or "{}")
    except (ValueError, sqlite3.Error):
        return {}
    if not isinstance(found, dict):
        return {}
    return {str(key): str(value) for key, value in found.items()}


def collect_health(gateway: Gateway) -> list[health.HealthCheck]:
    """Health checks from the inputs the gateway has now."""
    usage = {
        pool["id"]: pool["usage"]
        for pool in gateway.snapshot_view()["pools"]
        if pool.get("usage") is not None
    }
    return health.collect(
        gateway.jobs,
        gateway.clock.now(),
        gateway.config.health,
        usage=usage,
        # auto mode promises reads on the interval; two missed intervals are stale
        usage_stale_after=timedelta(seconds=2 * gateway.config.usage.interval_s),
        sinks=None if gateway.sink_monitor is None else gateway.sink_monitor.states(),
    )


def api_router(
    gateway: Gateway,
    restart_command: Sequence[str],
    exit_after_drain: Callable[[], None] | None,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1")
    client = Depends(require(gateway, "client"))
    admin = Depends(require(gateway, "admin"))
    wait_read_limiter = CapacityLimiter(1)

    @router.get("/snapshot")
    def get_snapshot(role: Identity = client) -> dict[str, Any]:
        return gateway.snapshot_view()

    @router.post("/observations")
    def post_observation(body: ObservationBody, role: Identity = admin) -> dict[str, Any]:
        return calibrate(gateway, body)

    @router.post("/usage/refresh")
    def post_usage_refresh(
        body: UsageRefreshBody | None = None, role: Identity = admin
    ) -> dict[str, Any]:
        reader = gateway.usage_reader
        if reader is None:
            raise ApiError(503, "usage_disabled", "usage reader is not running")
        try:
            result = reader.refresh(None if body is None else body.pool)
        except UnknownPoolError as exc:
            raise ApiError(422, "unknown_pool", str(exc)) from exc
        return result.to_json()

    @router.post("/signals/claude-statusline")
    async def post_statusline(request: Request, role: Identity = client) -> dict[str, Any]:
        try:
            payload = await request.json()
        except Exception:  # not JSON or not UTF-8: the signal is simply not accepted
            payload = None
        return {"accepted": await run_in_threadpool(accept_signal, gateway, payload)}

    @router.get("/advice")
    def get_advice(
        tier: str = "standard",
        caller: str | None = None,
        mode: str | None = None,
        exclude_pools: Annotated[list[Annotated[str, Field(min_length=1)]] | None, Query()] = None,
        prefer_routes: Annotated[list[Annotated[str, Field(min_length=1)]] | None, Query()] = None,
        review_of: str | None = None,
        kind: str | None = None,
        cwd: str | None = None,
        role: Identity = client,
    ) -> dict[str, Any]:
        if tier not in TIERS:
            raise ApiError(422, "bad_request", f"unknown tier: {tier}")
        if mode is not None and mode not in MODES:
            raise ApiError(422, "bad_request", f"unknown mode: {mode}")
        if kind is not None and kind not in KINDS:
            raise ApiError(422, "bad_request", f"unknown job kind: {kind}")
        # advice shows the gateway's own choice, the same one an automatic job would get
        override = routing_override(exclude_pools or (), prefer_routes or (), None)
        if override is not None:
            raise ApiError(422, "routing_override", override)
        reviewed_route: str | None = None
        if review_of is not None:
            reviewed = None if gateway.jobs is None else gateway.jobs.get(review_of)
            if reviewed is None:
                raise ApiError(422, "bad_request", f"unknown job: {review_of}")
            reviewed_route = reviewed.route
        inferred_model_group, inferred_pool = None, None
        if kind == "review" and review_of is None and cwd is not None:
            try:
                checked = validate_request_directory(
                    JobRequest("advice", Path(cwd), kind=kind), gateway.config
                )
            except RequestRejected as exc:
                raise ApiError(422, "bad_request", exc.message) from exc
            if gateway.jobs is not None:
                inferred_model_group, inferred_pool = inferred_review_targets(
                    gateway.config, gateway.jobs, checked.repo_root
                )
        snapshot = gateway.snapshot()
        decision = advise(
            gateway.config,
            snapshot,
            tier,  # type: ignore[arg-type]
            caller,
            mode,  # type: ignore[arg-type]
            gateway.views(),
            reviewed_route,
            inferred_model_group,
            inferred_pool,
        )
        return {
            "pool_summary": advice_pool_summary(snapshot),
            **decision_json(tier, decision, mode),  # type: ignore[arg-type]
        } | gateway.drain_state()

    @router.get("/health")
    def get_health(role: Identity = client) -> dict[str, Any]:
        return health.health_json(collect_health(gateway))

    @router.get("/events/stats")
    def get_event_stats(role: Identity = client) -> dict[str, Any]:
        return {"seq": gateway.bus.seq, "subscribers": gateway.bus.stats()}

    # --- jobs ----------------------------------------------------------------------

    def tasks() -> Any:
        return require_dispatcher(gateway)

    def not_found(job_id: str) -> ApiError:
        return ApiError(404, "not_found", f"job not found: {job_id}")

    def act(job_id: str, action: Callable[[str], Job]) -> dict[str, Any]:
        dispatcher = tasks()
        try:
            job = action(job_id)
        except KeyError as exc:
            raise not_found(job_id) from exc
        except WrongState as exc:
            raise ApiError(409, "wrong_state", str(exc)) from exc
        return stored_job_json(
            dispatcher.jobs,
            job,
            dispatcher.jobs.attempts(job.id),
            dispatcher.jobs.last_rating(job.id),
            domain_confidence_floor=gateway.config.task_profile.domain_confidence_floor,
        )

    @router.post("/jobs", status_code=201)
    def post_job(body: JobBody, response: Response, role: Identity = client) -> dict[str, Any]:
        if role.parent_job is not None:
            raise ApiError(
                422,
                "nested_job",
                f"gateway jobs cannot submit nested jobs: parent job {role.parent_job}",
            )
        job, created = submit_job_created(gateway, body)
        if not created:
            response.status_code = 200
        return {"job_id": job.id, "status": job.status}

    @router.get("/jobs")
    def list_jobs(
        status: str | None = None,
        limit: int = 50,
        tier_source: str | None = None,
        role: Identity = client,
    ) -> dict[str, Any]:
        dispatcher = tasks()
        if status is not None and status not in STATUSES:
            raise ApiError(422, "bad_request", f"unknown status: {status}")
        if tier_source is not None and tier_source not in TIER_SOURCES:
            raise ApiError(422, "bad_request", f"unknown tier source: {tier_source}")
        if not 1 <= limit <= JOBS_LIST_MAX:
            raise ApiError(422, "bad_request", f"limit must be between 1 and {JOBS_LIST_MAX}")
        found, _total = dispatcher.jobs.search(status=status, tier_source=tier_source, limit=limit)
        return {
            "jobs": [
                stored_job_json(
                    dispatcher.jobs,
                    job,
                    dispatcher.jobs.attempts(job.id),
                    dispatcher.jobs.last_rating(job.id),
                    domain_confidence_floor=gateway.config.task_profile.domain_confidence_floor,
                )
                for job in found
            ]
        }

    @router.get("/tier-labels")
    def list_tier_labels(
        kind: str | None = None,
        since: str | None = None,
        until: str | None = None,
        unlabelled: bool = True,
        limit: int = 50,
        role: Identity = client,
    ) -> dict[str, Any]:
        return tier_labels(
            gateway, kind=kind, since=since, until=until, unlabelled=unlabelled, limit=limit
        )

    @router.post("/jobs/wait")
    async def wait_many(
        body: WaitManyBody, request: Request, role: Identity = client
    ) -> dict[str, Any]:
        """Waits for any newly settled job and returns only states the caller has not seen."""
        dispatcher = tasks()
        job_ids = body.job_ids
        if len(set(job_ids)) != len(job_ids):
            duplicate = next(job_id for job_id in job_ids if job_ids.count(job_id) > 1)
            raise ApiError(422, "bad_request", f"duplicate job id: {duplicate}")
        unknown_known = next((job_id for job_id in body.known if job_id not in job_ids), None)
        if unknown_known is not None:
            raise ApiError(422, "bad_request", f"known job id not requested: {unknown_known}")
        for status in body.known.values():
            if status not in STATUSES:
                raise ApiError(422, "bad_request", f"unknown status: {status}")
        if not body.timeout >= 0:  # also rejects NaN
            raise ApiError(422, "bad_request", "timeout must be non-negative")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(body.timeout, WAIT_MAX_S)

        def read_jobs() -> list[Job]:
            jobs = []
            for job_id in job_ids:
                job = dispatcher.jobs.get(job_id)
                if job is None:
                    raise not_found(job_id)
                jobs.append(job)
            return jobs

        with gateway.waiters.watch_many(job_ids) as changed:
            while True:
                changed.clear()  # before reading: notifications after this point are not lost
                jobs = await to_thread.run_sync(read_jobs, limiter=wait_read_limiter)
                now = dispatcher.clock.now()
                newly_settled = any(
                    _settled(job, now) and body.known.get(job.id) != job.status for job in jobs
                )
                left = deadline - loop.time()
                disconnected = False
                if not newly_settled and left > 0:
                    disconnected = await request.is_disconnected()
                if newly_settled or left <= 0 or disconnected:
                    return {
                        "jobs": [
                            _wait_many_job_json(job)
                            for job in jobs
                            if body.known.get(job.id) != job.status
                        ]
                    }
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), min(WAIT_SAFETY_S, left))

    def job_detail(
        jobs: Any, job: Job, verbose: bool, include_text: bool | None = None
    ) -> dict[str, Any]:
        return stored_job_json(
            jobs,
            job,
            jobs.attempts(job.id),
            jobs.last_rating(job.id),
            verbose=verbose,
            include_text=include_text,
            domain_confidence_floor=gateway.config.task_profile.domain_confidence_floor,
        )

    @router.get("/jobs/by-request-id")
    def get_job_by_request_id(
        request_id: str,
        caller: str = "",
        verbose: bool = False,
        include_text: bool | None = None,
        role: Identity = client,
    ) -> dict[str, Any]:
        jobs = tasks().jobs
        job = jobs.by_request_id(caller, request_id)
        if job is None:
            raise not_found(request_id)
        return job_detail(jobs, job, verbose, include_text)

    @router.get("/jobs/{job_id}")
    def get_job(
        job_id: str,
        role: Identity = client,
        verbose: bool = False,
        include_text: bool | None = None,
    ) -> dict[str, Any]:
        jobs = tasks().jobs
        job = jobs.get(job_id)
        if job is None:
            raise not_found(job_id)
        return job_detail(jobs, job, verbose, include_text)

    @router.get("/jobs/{job_id}/progress")
    async def get_progress(job_id: str, role: Identity = client) -> dict[str, Any]:
        dispatcher = tasks()
        # A compact MCP wait holds its slot until this lookup returns.
        found = await to_thread.run_sync(dispatcher.progress, job_id, limiter=wait_read_limiter)
        if found is None:
            raise not_found(job_id)
        return found

    @router.get("/jobs/{job_id}/wait")
    async def wait_job(
        job_id: str,
        request: Request,
        timeout: float = WAIT_MAX_S,
        role: Identity = client,
        include_text: bool | None = None,
    ) -> Any:
        """Waits for a terminal status or an approval prompt without holding a server thread.

        An `awaiting_approval` job returns at once: the caller must hand it to a human.
        """
        dispatcher = tasks()
        if not timeout >= 0:  # also rejects NaN
            raise ApiError(422, "bad_request", "timeout must be non-negative")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(timeout, WAIT_MAX_S)
        with gateway.waiters.watch(job_id) as changed:
            while True:
                changed.clear()  # before reading: a notification issued after it will not be lost
                job = await to_thread.run_sync(
                    dispatcher.jobs.get, job_id, limiter=wait_read_limiter
                )
                if job is None:
                    raise not_found(job_id)
                left = deadline - loop.time()
                if _settled(job, dispatcher.clock.now()) or left <= 0:
                    attempts = await to_thread.run_sync(
                        dispatcher.jobs.attempts, job_id, limiter=wait_read_limiter
                    )
                    rating = await to_thread.run_sync(
                        dispatcher.jobs.last_rating, job_id, limiter=wait_read_limiter
                    )
                    return await to_thread.run_sync(
                        functools.partial(
                            stored_job_json,
                            dispatcher.jobs,
                            job,
                            attempts,
                            rating,
                            include_text=include_text,
                        ),
                        limiter=wait_read_limiter,
                    )
                if await request.is_disconnected():
                    # uvicorn does not cancel the handler on disconnect: leave on our own
                    rating = await to_thread.run_sync(
                        dispatcher.jobs.last_rating, job_id, limiter=wait_read_limiter
                    )
                    return await to_thread.run_sync(
                        functools.partial(
                            stored_job_json,
                            dispatcher.jobs,
                            job,
                            (),
                            rating,
                            include_text=include_text,
                        ),
                        limiter=wait_read_limiter,
                    )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), min(WAIT_SAFETY_S, left))

    @router.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, role: Identity = client) -> dict[str, Any]:
        return act(job_id, tasks().cancel)

    @router.post("/jobs/{job_id}/approve")
    def approve_job(job_id: str, role: Identity = admin) -> dict[str, Any]:
        return act(job_id, tasks().approve)

    @router.post("/jobs/{job_id}/deny")
    def deny_job(job_id: str, role: Identity = admin) -> dict[str, Any]:
        return act(job_id, tasks().deny)

    @router.post("/jobs/{job_id}/rating")
    def rate_job(job_id: str, body: RatingBody, role: Identity = client) -> dict[str, Any]:
        return rate(gateway, job_id, body)

    @router.post("/jobs/{job_id}/tier-label")
    def label_job_tier(job_id: str, body: TierLabelBody, role: Identity = client) -> dict[str, Any]:
        return label_tier(gateway, job_id, body)

    @router.post("/pools/{pool_id}/unblock")
    def unblock_pool(pool_id: str, role: Identity = admin) -> dict[str, Any]:
        dispatcher = tasks()
        if gateway.pool(pool_id) is None:
            raise ApiError(404, "not_found", f"pool not found: {pool_id}")
        dispatcher.unblock(pool_id)
        # only the manual block is removed; an exhausted window keeps the pool excluded
        status = gateway.snapshot().pools.get(pool_id)
        blocked_by = None if status is None else status.blocked_by
        return {
            "pool": pool_id,
            "blocked": blocked_by is not None,
            "blocked_by": blocked_by,
            "blocked_until": None if blocked_by is None else _iso(status.blocked_until),
        }

    @router.post("/restart")
    async def post_restart(
        body: RestartBody, background_tasks: BackgroundTasks, request: Request, role: Role = admin
    ) -> dict[str, Any]:
        if not body.drain:
            raise ApiError(422, "bad_request", "drain must be true")
        dispatcher = tasks()
        if not await run_in_threadpool(dispatcher.begin_drain):
            raise ApiError(409, "restart_in_progress", "a gateway restart is already draining")
        if exit_after_drain is None:
            await run_in_threadpool(dispatcher.cancel_drain)
            raise ApiError(503, "restart_unavailable", "gateway restart requires an exit callback")
        deadline = None if body.timeout_s is None else time.monotonic() + body.timeout_s
        while True:
            wait_s = 0.1
            if deadline is not None:
                wait_s = min(wait_s, max(0.0, deadline - time.monotonic()))
            drained = await run_in_threadpool(dispatcher.wait_for_drain, wait_s)
            if await request.is_disconnected():
                drained = False
                break
            if drained:
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
        if drained:
            background_tasks.add_task(exit_after_drain)
        else:
            await run_in_threadpool(dispatcher.cancel_drain)
        return {
            "status": "drained" if drained else "ok",
            "running_jobs": dispatcher.drain_state()["running_jobs"],
            "pid": os.getpid(),
            "home": str(gateway.home),
            "command": list(restart_command),
        }

    return router


def create_app(
    config: Config,
    store: Store,
    clock: Clock,
    tokens: Tokens,
    *,
    home: Path,
    tz: tzinfo | None = UTC,
    bus: EventBus | None = None,
    dispatcher: Any = None,
    background: bool = True,
    restart_command: Sequence[str] | None = None,
    exit_after_drain: Callable[[], None] | None = None,
) -> FastAPI:
    if bus is None:
        bus = dispatcher.bus if dispatcher is not None else EventBus(clock)
    gateway = Gateway(
        config, store, clock, tokens, home=home, tz=tz, bus=bus, dispatcher=dispatcher
    )
    counter_names = dict.fromkeys(pool.counter for pool in config.pools if pool.counter is not None)
    counters: dict[str, Counter] = {
        name: load_counter(name).factory(config, store, clock, bus) for name in counter_names
    }

    def hook(pool_id: str) -> None:
        pool = gateway.pool(pool_id)
        if pool is not None and pool.counter is not None:
            counters[pool.counter].sample_once()

    gateway.after_calibration.append(hook)
    usage_reader = UsageReader(config, gateway, clock, bus)
    gateway.usage_reader = usage_reader
    sink_monitor = SinkMonitor(clock)
    gateway.sink_monitor = sink_monitor
    if dispatcher is not None:
        bus.subscribe("waiters", gateway.waiters.notify)

    def loop(stop: threading.Event) -> None:
        while True:
            for sampler in counters.values():
                with contextlib.suppress(Exception):
                    sampler.sample_once()
            if stop.wait(config.counter_interval_s):
                return

    def usage_loop(stop: threading.Event) -> None:
        # short tick: the reader itself decides per pool whether the interval has passed
        tick = min(60, config.usage.interval_s)
        while True:
            with contextlib.suppress(Exception):
                usage_reader.refresh(scheduled=True)
            if stop.wait(tick):
                return

    def renewal_loop(stop: threading.Event) -> None:
        while True:
            with contextlib.suppress(Exception):
                publish_renewal_warnings(config, bus, gateway.settings, clock.now(), tz)
            if stop.wait(3600):
                return

    def health_loop(stop: threading.Event) -> None:
        tracker = health.HealthTracker(_load_published(gateway))
        while True:
            try:
                found = collect_health(gateway)
                gateway.last_health = found
                checks = [*found, health.monitor_check(None)]
            except Exception as exc:  # the failure becomes a check of its own and is announced
                gateway.last_health = None
                checks = [health.monitor_check(exc)]
            with contextlib.suppress(Exception):  # the bus may already be closed on shutdown
                events = tracker.update(checks)
                for event in events:
                    bus.publish("health.changed", event)
                if events:
                    gateway.settings.set(HEALTH_PUBLISHED_KEY, json.dumps(tracker.published()))
            if stop.wait(config.health.interval_s):
                return

    threads = Background()
    sinks: list[EventSink] = []
    mcp_sessions = None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        gateway.waiters.bind(asyncio.get_running_loop())
        try:  # startup also happens inside: resources are released if boot fails
            if background:
                sinks.extend(attach_sinks(bus, config, gateway.home, sink_monitor))
                threads.start("counter-sampler", loop)
                threads.start("health-monitor", health_loop)
                if any(pool.renewal is not None for pool in config.pools):
                    threads.start("renewal-monitor", renewal_loop)
                if usage_reader.has_sources:
                    threads.start("usage-reader", usage_loop)
                if dispatcher is not None:
                    await run_in_threadpool(dispatcher.recover)
                    threads.start("job-worker", lambda stop: worker_loop(dispatcher, bus, stop))
            if mcp_sessions is not None:
                # the MCP session manager must be running while /mcp requests are served
                async with mcp_sessions.run():
                    yield
            else:
                yield
        finally:
            # shutdown order: worker threads, dispatcher, event bus, sinks, store
            threads.shutdown()
            if dispatcher is not None:
                await run_in_threadpool(dispatcher.shutdown)
                dispatcher.executor.shutdown(wait=False, cancel_futures=True)
                if dispatcher.classify_executor is not None:
                    dispatcher.classify_executor.shutdown(wait=False, cancel_futures=True)
                if dispatcher.profile_executor is not None:
                    dispatcher.profile_executor.shutdown(wait=False, cancel_futures=True)
            stuck = set(bus.close())
            for index, sink in enumerate(sinks):
                if f"sink:{config.sinks[index].type}:{index}" not in stuck:
                    with contextlib.suppress(Exception):
                        sink.close()
            sinks.clear()
            if dispatcher is not None:
                dispatcher.jobs.close()
            store.close()

    app = FastAPI(
        title="agent-router",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.gateway = gateway
    app.state.counters = counters
    app.state.counter_sampler = counters.get("opencode_stats")
    app.state.usage_reader = usage_reader
    app.state.background = threads
    app.state.waiters = gateway.waiters

    app.add_middleware(BodyLimit, api_limit=api_body_limit(config))
    app.add_middleware(HostCheck)
    app.add_middleware(SecurityHeaders)

    @app.exception_handler(ApiError)
    async def on_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def on_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = ", ".join(".".join(str(part) for part in error["loc"]) for error in exc.errors())
        return error_response(422, "bad_request", f"invalid request data: {fields}")

    @app.exception_handler(StarletteHTTPException)
    async def on_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "error")
        return error_response(exc.status_code, code, str(exc.detail))

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        # "status" says the process answers; failing checks are counted, not described,
        # because this endpoint needs no token
        checks = gateway.last_health
        if checks is None:  # no background monitor, or its last run failed
            try:
                checks = collect_health(gateway)
            except Exception:  # liveness must answer even when the store does not
                checks = None
        failing = None if checks is None else sum(1 for c in checks if c.status == "fail")
        drain = gateway.drain_state()
        result: dict[str, Any] = {
            "status": drain["status"],
            "version": __version__,
            "checks_failing": failing,
        }
        if drain["status"] == "draining":
            result["running_jobs"] = drain["running_jobs"]
        return result

    app.include_router(
        api_router(gateway, restart_command or ("agent-router", "serve"), exit_after_drain)
    )
    # Local import breaks the cycle: web uses the model and calibration function from api.
    from agent_router.web import web_router

    app.include_router(web_router(gateway))
    if config.mcp_http:
        mcp_asgi, mcp_sessions = mcp_server.http_app(tokens)
        # the sub-app's own Route already sits at /mcp: wrap, do not mount
        app.routes.append(
            Route(
                "/mcp",
                endpoint=McpGate(mcp_asgi, tokens, gateway.job_credentials),
                include_in_schema=False,
            )
        )
    app.mount(
        "/static",
        StaticFiles(directory=Path(__file__).parent / "static"),
        name="static",
    )
    return app
