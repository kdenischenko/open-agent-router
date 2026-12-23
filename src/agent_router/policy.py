"""Route choice function: pure, no I/O."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, tzinfo
from enum import StrEnum
from typing import ClassVar

from agent_router.config import TIERS, Mode, Route, RouteKind, Tier
from agent_router.pacing import PoolStatus

NO_DATA = "no data, calibrate"
LOCAL_AVAILABLE = "local, available"
CALLER_POOL_REASON = "caller pool"
REVIEW_AUTHOR_REASON = "author of reviewed job"
REVIEW_FALLBACK_NOTE = "review runs on the author's model: nothing else was eligible"
TIER_FRAME_NOTE = "tier frame: no route of the job's own tier was free, so the job runs one tier up"
TIER_FRAME_OFFER = "; tier frame could take the job one tier up"
TIER_FRAME_WAITED = ", but a route of the job's own tier is full"


class ReasonCode(StrEnum):
    """Stable machine-readable reasons for route decisions and quota blocks."""

    BEHIND_PACE = "behind_pace"
    AHEAD_OF_PACE = "ahead_of_pace"
    USAGE_UNKNOWN = "usage_unknown"
    LOCAL_POOL = "local_pool"
    EXPLICIT_ROUTE = "explicit_route"
    ROUTE_DISABLED = "route_disabled"
    HARNESS_UNAVAILABLE = "harness_unavailable"
    MODEL_UNAVAILABLE_COOLDOWN = "model_unavailable_cooldown"
    ERROR_COOLDOWN = "error_cooldown"
    REVIEW_AUTHOR = "review_author"
    TIER_NOT_SERVED = "tier_not_served"
    MODE_NOT_SUPPORTED = "mode_not_supported"
    EXCLUDED_FOR_JOB = "excluded_for_job"
    CALLER_POOL = "caller_pool"
    POOL_LIMIT_HIT = "pool_limit_hit"
    WINDOW_EXHAUSTED = "window_exhausted"
    RESERVE = "reserve"
    AT_CAPACITY = "at_capacity"


@dataclass(frozen=True)
class RouteRequest:
    tier: Tier
    mode: Mode | None = None
    caller_pool: str | None = None
    excluded_routes: frozenset[str] = frozenset()
    excluded_pools: frozenset[str] = frozenset()
    explicit: bool = False  # explicit route: reserve and caller pool do not apply
    kind: RouteKind = "harness"
    model_group: str | None = None
    # a review never runs on the model group or pool that produced the reviewed code
    reviewed_model_group: str | None = None
    reviewed_pool: str | None = None
    # tier frame pass only: the tier one step above `tier` that a route must serve to take the
    # job. `tier` stays the tier of the job: the reserve rule compares that one, never the lift.
    lifted_tier: Tier | None = None


@dataclass(frozen=True)
class RouteView:
    route: Route
    available: bool = True
    unavailable_reason: str | None = None
    priority: int = 0
    weight: float = 0.0
    prefer_rank: int | None = None
    unavailable_code: ReasonCode = ReasonCode.HARNESS_UNAVAILABLE


@dataclass(frozen=True)
class PoolBlock:
    """Temporary pool closure after an executor reports a limit."""

    pool: str
    until: datetime
    reason: str
    code: ClassVar[ReasonCode] = ReasonCode.POOL_LIMIT_HIT


@dataclass(frozen=True)
class Snapshot:
    now: datetime
    tz: tzinfo | None  # None: the system zone at the moment of formatting
    pools: Mapping[str, PoolStatus]
    blocks: Mapping[str, PoolBlock]
    route_running: Mapping[str, int] = field(default_factory=dict)
    pool_running: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Choice:
    route: Route
    reason: str
    code: ReasonCode
    note: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Exclusion:
    route: Route
    reason: str
    code: ReasonCode
    at_capacity: bool = False


@dataclass(frozen=True)
class RouteMetrics:
    """Route metrics that build the `decide` sort key."""

    pool: str
    priority: int
    weight: float
    lag: float | None
    score: float
    quality: int
    has_data: bool
    prefer_rank: int | None
    urgency: float | None


@dataclass(frozen=True)
class Decision:
    chosen: tuple[Choice, ...]
    excluded: tuple[Exclusion, ...]
    metrics: Mapping[str, RouteMetrics] = field(default_factory=dict, compare=False)
    # set when the job runs without one of its usual constraints: the review fallback or the
    # tier frame
    note: str | None = field(default=None, compare=False)

    @property
    def at_capacity(self) -> bool:
        return any(item.at_capacity for item in self.excluded)


def _clock(moment: datetime, snapshot: Snapshot) -> str:
    local = moment.astimezone(snapshot.tz)
    fmt = "%H:%M" if local.date() == snapshot.now.astimezone(snapshot.tz).date() else "%d.%m %H:%M"
    return local.strftime(fmt)


def _percent(share: float) -> int:
    return round(share * 100)


def _tier_above(tier: Tier) -> Tier | None:
    """The tier one step above `tier`; None at the top, where nothing can be lifted."""
    index = TIERS.index(tier) + 1
    return TIERS[index] if index < len(TIERS) else None


def _in_frame(route: Route, lifted: Tier | None) -> bool:
    """Whether the tier frame could hand a job to this route: its lowest tier is one step up."""
    if lifted is None or not route.tiers:
        return False
    return min(route.tiers, key=TIERS.index) == lifted


def _serves(request: RouteRequest, route: Route) -> bool:
    """Whether the route serves the tier of this pass: the job's own tier, or in the tier frame
    a job exactly one tier below the route's lowest tier."""
    if request.lifted_tier is not None:
        return _in_frame(route, request.lifted_tier)
    return request.tier in route.tiers


def _exclusion(
    request: RouteRequest, snapshot: Snapshot, view: RouteView
) -> tuple[str, ReasonCode] | None:
    """Exclusion reason for a route; checks run in a fixed order, the first match wins."""
    route = view.route
    if not route.enabled:
        return "route disabled", ReasonCode.ROUTE_DISABLED
    if not view.available:
        reason = view.unavailable_reason or "reason unknown"
        return f"harness unavailable: {reason}", view.unavailable_code
    if not request.explicit and (
        (
            request.reviewed_model_group is not None
            and route.model_group == request.reviewed_model_group
        )
        or (request.reviewed_pool is not None and route.pool == request.reviewed_pool)
    ):
        return REVIEW_AUTHOR_REASON, ReasonCode.REVIEW_AUTHOR
    if not request.explicit and not _serves(request, route):
        if request.lifted_tier is not None:
            return f"does not serve tier {request.lifted_tier}", ReasonCode.TIER_NOT_SERVED
        reason = f"does not serve tier {request.tier}"
        if _in_frame(route, _tier_above(request.tier)):
            reason += TIER_FRAME_OFFER
        return reason, ReasonCode.TIER_NOT_SERVED
    if request.mode is not None and request.mode not in route.modes:
        return f"mode {request.mode} not supported", ReasonCode.MODE_NOT_SUPPORTED
    if route.id in request.excluded_routes or route.pool in request.excluded_pools:
        return "excluded for this job", ReasonCode.EXCLUDED_FOR_JOB
    if not request.explicit and request.caller_pool == route.pool:
        return CALLER_POOL_REASON, ReasonCode.CALLER_POOL
    block = snapshot.blocks.get(route.pool)
    if block is not None and block.until > snapshot.now:
        return f"pool closed until {_clock(block.until, snapshot)}: {block.reason}", block.code
    status = snapshot.pools.get(route.pool)
    if status is None:
        return None
    if status.blocked_by is not None:
        if status.blocked_until is None:
            return f"window {status.blocked_by} exhausted", ReasonCode.WINDOW_EXHAUSTED
        until = _clock(status.blocked_until, snapshot)
        return f"window {status.blocked_by} exhausted until {until}", ReasonCode.WINDOW_EXHAUSTED
    reserve_tier = status.pool.reserve_tier
    if (
        not request.explicit
        and status.reserve_hit
        and reserve_tier is not None
        and TIERS.index(request.tier) < TIERS.index(reserve_tier)
    ):
        reason = f"reserve {_percent(status.pool.reserve)}% for {reserve_tier} tier jobs"
        return reason, ReasonCode.RESERVE
    return None


def _capacity_reason(snapshot: Snapshot, route: Route) -> str | None:
    running = snapshot.route_running.get(route.id, 0)
    if route.max_parallel is not None and running >= route.max_parallel:
        return f"route concurrency limit reached ({running}/{route.max_parallel})"
    status = snapshot.pools.get(route.pool)
    if status is not None:
        limit = status.pool.max_parallel
        running = snapshot.pool_running.get(route.pool, 0)
        if limit is not None and running >= limit:
            return f"pool concurrency limit reached ({running}/{limit})"
    return None


def _pace_reason(status: PoolStatus) -> tuple[str, ReasonCode]:
    """Choice reason from the window that determines the pool's urgency (the smallest urgency)."""
    paces = [pace for pace in status.windows if pace.urgency is not None]
    pace = min(paces, key=lambda item: (item.urgency, item.window.id))
    lag = pace.lag or 0.0
    expected = pace.expected or 0.0
    verb, code = (
        ("behind pace", ReasonCode.BEHIND_PACE)
        if lag >= 0
        else ("ahead of pace", ReasonCode.AHEAD_OF_PACE)
    )
    detail = (
        f"{pace.window.id}: {_percent(expected)}% of time elapsed,"
        f" {_percent(pace.state.used or 0.0)}% used,"
        f" {_percent(1.0 - expected)}% of time left"
    )
    if pace.forecast is not None:
        detail += f", forecast {_percent(pace.forecast)}% at reset"
    return f"{verb} by {_percent(abs(lag))} pp ({detail})", code


def _choice_note(status: PoolStatus | None, has_data: bool) -> str | None:
    if status is None:
        return None
    if has_data:
        paces = [pace for pace in status.windows if pace.urgency is not None]
        return min(paces, key=lambda item: (item.urgency, item.window.id)).state.note
    pace_note = next(
        (
            pace.state.note
            for pace in status.windows
            if pace.window.role == "pace" and pace.state.note
        ),
        None,
    )
    return pace_note or next((pace.state.note for pace in status.windows if pace.state.note), None)


def _ordinal(rank: int) -> str:
    """Preference rank as a word or ordinal: 'first' for 0, then 2nd, 3rd, ..."""
    if rank == 0:
        return "first"
    place = rank + 1
    teens = 10 <= place % 100 <= 20
    suffix = "th" if teens else {1: "st", 2: "nd", 3: "rd"}.get(place % 10, "th")
    return f"{place}{suffix}"


def decide(request: RouteRequest, snapshot: Snapshot, routes: Sequence[RouteView]) -> Decision:
    """Eligible routes in preference order and excluded ones; each carries its reason and code.

    A review can fall back to the author's model when no independent route is eligible.
    A review waits when an otherwise eligible independent route is at capacity.
    The tier frame takes a route one tier up when no route of the job's own tier is free.
    """
    decision = _decide(request, snapshot, routes)
    if decision.chosen or request.explicit:
        return decision
    if decision.at_capacity:
        # a route of the job's own tier is eligible but full: the job waits for it and
        # nothing is lifted
        return _frame_not_run(decision)
    lifted = _tier_above(request.tier)
    frame = None
    if lifted is not None:
        frame = _decide(replace(request, lifted_tier=lifted), snapshot, routes)
        if frame.chosen or frame.at_capacity:
            return _frame_decision(frame, decision, lifted)
    final = decision
    if request.reviewed_model_group is not None or request.reviewed_pool is not None:
        # the tier frame found nothing: the author's model at the job's own tier is the last resort
        relaxed = replace(request, reviewed_model_group=None, reviewed_pool=None)
        retried = _decide(relaxed, snapshot, routes)
        if retried.chosen:
            final = replace(retried, note=REVIEW_FALLBACK_NOTE)
        elif retried.at_capacity:
            final = retried
    if frame is None:
        return final
    return _lift_stopped(final, frame, lifted)


def _frame_not_run(decision: Decision) -> Decision:
    """A decision that waits for a full route of the job's own tier: the tier frame was not
    run, so a route it could have taken says what kept the job from it."""
    excluded = tuple(
        replace(item, reason=f"{item.reason}{TIER_FRAME_WAITED}")
        if item.code == ReasonCode.TIER_NOT_SERVED and item.reason.endswith(TIER_FRAME_OFFER)
        else item
        for item in decision.excluded
    )
    return replace(decision, excluded=excluded)


def _frame_decision(frame: Decision, first: Decision, lifted: Tier) -> Decision:
    """The tier-frame pass as the decision: routes outside the frame keep their first-pass reason,
    and the note is set only when a lifted route was taken."""
    own = {item.route.id: item for item in first.excluded}
    excluded = tuple(
        item if _in_frame(item.route, lifted) else own.get(item.route.id, item)
        for item in frame.excluded
    )
    note = TIER_FRAME_NOTE if frame.chosen else None
    return replace(frame, excluded=excluded, note=note)


def _lift_stopped(decision: Decision, frame: Decision, lifted: Tier) -> Decision:
    """A decision at the job's own tier after the tier frame found nothing: a route the frame
    could use then says what kept it out one tier up."""
    stopped = {item.route.id: item.reason for item in frame.excluded}
    excluded = []
    for item in decision.excluded:
        reason = stopped.get(item.route.id)
        if (
            item.code == ReasonCode.TIER_NOT_SERVED
            and reason is not None
            and _in_frame(item.route, lifted)
        ):
            item = replace(item, reason=f"{item.reason}, but {reason}")
        excluded.append(item)
    return replace(decision, excluded=tuple(excluded))


def _decide(request: RouteRequest, snapshot: Snapshot, routes: Sequence[RouteView]) -> Decision:
    groups: dict[str, list[tuple[tuple[int, int, float, int, str], RouteView, Choice]]] = {}
    metrics: dict[str, RouteMetrics] = {}
    excluded: list[Exclusion] = []
    for view in routes:
        route = view.route
        if route.kind != request.kind:
            continue
        if request.model_group is not None and request.model_group != route.model_group:
            continue
        excluded_reason = _exclusion(request, snapshot, view)
        if excluded_reason is not None:
            reason, code = excluded_reason
            excluded.append(Exclusion(route, reason, code))
            continue
        capacity_reason = _capacity_reason(snapshot, route)
        if capacity_reason is not None:
            excluded.append(
                Exclusion(route, capacity_reason, ReasonCode.AT_CAPACITY, at_capacity=True)
            )
            continue
        priority = 0 if request.explicit else view.priority
        weight = 0.0 if request.explicit else view.weight
        status = snapshot.pools.get(route.pool)
        has_data = (
            status is not None
            and status.known
            and status.lag is not None
            and status.urgency is not None
        )
        if has_data:
            score = status.urgency * 100 + weight
            reason, code = _pace_reason(status)
            if weight != 0:
                reason += f", weight {weight:+g}".replace("-", "−")
        else:
            score = 0.0
            # a local pool has no usage accounting by design, so this is not missing data
            if status is not None and status.pool.kind == "local":
                reason, code = LOCAL_AVAILABLE, ReasonCode.LOCAL_POOL
            else:
                reason, code = NO_DATA, ReasonCode.USAGE_UNKNOWN
        if priority != 0:
            reason += f", priority {priority}"
        if view.prefer_rank is not None:
            rank = _ordinal(view.prefer_rank)
            reason += f"; model {route.model_group}: pool {route.pool} {rank} by preference"
        key = (priority, 0 if has_data else 1, -score, -route.quality, route.id)
        metrics[route.id] = RouteMetrics(
            pool=route.pool,
            priority=priority,
            weight=weight,
            lag=None if status is None else status.lag,
            score=score,
            quality=route.quality,
            has_data=has_data,
            prefer_rank=view.prefer_rank,
            urgency=None if status is None else status.urgency,
        )
        choice = Choice(route, reason, code, _choice_note(status, has_data))
        groups.setdefault(route.model_group, []).append((key, view, choice))

    ordered_groups = []
    for model_group, members in groups.items():
        members.sort(
            key=lambda item: (
                (0, item[1].prefer_rank, item[0])
                if item[1].prefer_rank is not None
                else (1, 0, item[0])
            )
        )
        ordered_groups.append((members[0][0], model_group, members))
    ordered_groups.sort(key=lambda item: (item[0], item[1]))
    excluded.sort(key=lambda item: item.route.id)
    chosen = tuple(choice for _, _, members in ordered_groups for _, _, choice in members)
    return Decision(
        chosen=chosen,
        excluded=tuple(excluded),
        metrics=metrics,
    )
