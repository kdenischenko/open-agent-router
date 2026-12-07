"""Health checks built from data the gateway already records."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from agent_router.clock import format_age
from agent_router.config_model import HealthSettings
from agent_router.jobs import Job, VoteRow
from agent_router.jobstore import JobStore

if TYPE_CHECKING:
    from agent_router.sinks import SinkState

HealthStatus = Literal["ok", "warn", "fail"]
SEVERITY: dict[HealthStatus, int] = {"ok": 0, "warn": 1, "fail": 2}
# how far back to look for the last success of a check that is failing now
LAST_OK_LOOKBACK = timedelta(days=30)


@dataclass(frozen=True)
class HealthCheck:
    """Status of one subsystem with the reason a person can act on."""

    id: str
    status: HealthStatus
    reason: str
    since: datetime | None  # when the current problem started; None when ok
    last_ok: datetime | None  # latest success among all rows given, not only the window
    details: dict[str, Any] = field(default_factory=dict)


def check_classifier(
    rows: Iterable[VoteRow],
    now: datetime,
    *,
    window: timedelta = timedelta(hours=24),
    min_votes: int = 5,
    warn_rate: float = 0.2,
) -> list[HealthCheck]:
    """Build one health check per classifier seen among live votes, sorted by id."""
    live_by_classifier: dict[str, list[VoteRow]] = {}
    for row in rows:
        if row.offline:
            continue
        live_by_classifier.setdefault(row.classifier_id, []).append(row)

    checks = []
    for classifier_id in sorted(live_by_classifier):
        live = live_by_classifier[classifier_id]
        window_rows = [row for row in live if now - window <= row.at <= now]
        failed = [row for row in window_rows if row.error is not None]
        kinds = _error_kinds(failed)
        votes, errors = len(window_rows), len(failed)
        last_ok_rows = [row for row in live if row.error is None]
        last_ok = max((row.at for row in last_ok_rows), default=None)
        model = max(live, key=lambda row: row.at).model
        details = {
            "model": model,
            "votes": votes,
            "errors": errors,
            "error_kinds": kinds,
        }
        span = _span(window)

        if 0 < votes < min_votes and errors == votes:
            # a rarely used classifier that never answers must not stay green
            status: HealthStatus = "warn"
            reason = (
                f"all {votes} votes failed in the last {span}, too few to fail: "
                f"{_kinds_text(kinds)}"
            )
        elif votes < min_votes:
            status = "ok"
            reason = f"{votes} votes in the last {span}, too few to judge"
        elif errors == votes:
            status = "fail"
            reason = f"all {votes} votes failed in the last {span}: {_kinds_text(kinds)}"
        else:
            failures = f"{errors} of {votes} votes failed in the last {span}: {_kinds_text(kinds)}"
            if errors == 0:
                status = "ok"
                reason = f"{votes} votes in the last {span}, none failed"
            elif errors / votes >= warn_rate:
                status = "warn"
                reason = failures
            else:
                status = "ok"
                reason = failures

        since = min((row.at for row in failed), default=None) if status != "ok" else None
        checks.append(
            HealthCheck(
                id=f"classifier:{classifier_id}",
                status=status,
                reason=reason,
                since=since,
                last_ok=last_ok,
                details=details,
            )
        )
    return checks


def check_usage(
    usage: Mapping[str, Mapping[str, Any]],
    now: datetime,
    *,
    stale_after: timedelta,
) -> list[HealthCheck]:
    """One check per pool read automatically, from the usage fields of the snapshot.

    Fails when reads keep failing or the last success is older than ``stale_after``; warns on a
    failed last read with fresh data, a changed response format or fields the source dropped.
    """
    checks = []
    for pool_id in sorted(usage):
        info = usage[pool_id]
        if info.get("mode") != "auto":
            continue
        source = str(info.get("source"))
        last_ok = _moment(info.get("last_success_at"))
        error = info.get("last_error")
        missing = list(info.get("missing_fields") or [])
        format_changed = bool(info.get("format_changed"))
        age = None if last_ok is None else now - last_ok
        label = f"usage source {source}"
        attempt = _moment(info.get("last_attempt_at"))
        if age is not None:
            overdue = age > stale_after
        else:
            # the reader stamps an attempt before the source answers, so a first read still
            # running is not a failure; a failed one is, and so is one that never ends
            overdue = error is not None or (attempt is not None and now - attempt > stale_after)

        problems = []
        if error is not None:
            problems.append(f"last read failed: {error}")
        if format_changed:
            problems.append("response format may have changed")
        if missing:
            problems.append(f"missing fields: {', '.join(missing)}")
        status: HealthStatus = "ok"
        if overdue:
            status = "fail"
            if age is None:
                lack = "no success yet"
            else:
                lack = f"no success for {format_age(age.total_seconds())}"
            if error is None:
                parts = [lack.replace("success", "successful read", 1), *problems]
                reason = f"{label}: {'; '.join(parts)}"
            else:
                reason = f"{label}: {'; '.join(problems)}; {lack}"
        elif problems:
            status = "warn"
            reason = f"{label}: {'; '.join(problems)}"
        elif last_ok is None:
            reason = f"{label}: first read pending"
        else:
            reason = f"{label} read on schedule"
        checks.append(
            HealthCheck(
                id=f"usage:{pool_id}",
                status=status,
                reason=reason,
                since=last_ok if status == "fail" else None,
                last_ok=last_ok,
                details={
                    "source": source,
                    "last_error": error,
                    "missing_fields": missing,
                    "format_changed": format_changed,
                },
            )
        )
    return checks


def check_sinks(sinks: Mapping[str, SinkState], *, fail_after: int = 3) -> list[HealthCheck]:
    """One check per event sink: an error in the latest delivery warns, a streak of them fails."""
    checks = []
    for name in sorted(sinks):
        state = sinks[name]
        streak = state.consecutive_errors
        if streak == 0:
            status: HealthStatus = "ok"
            reason = f"{state.delivered} events delivered, none failed in a row"
        elif streak < fail_after:
            status = "warn"
            reason = f"last delivery failed: {state.last_error}"
        else:
            status = "fail"
            tail = "none succeeded yet" if state.last_ok_at is None else "since the last success"
            reason = f"{streak} deliveries in a row failed, {tail}: {state.last_error}"
        checks.append(
            HealthCheck(
                id=name,
                status=status,
                reason=reason,
                since=state.failing_since if status != "ok" else None,
                last_ok=state.last_ok_at,
                details={
                    "delivered": state.delivered,
                    "errors": state.errors,
                    "consecutive_errors": streak,
                    "last_error": state.last_error,
                },
            )
        )
    return checks


def check_queue(
    oldest: Job | None, now: datetime, *, warn_after: timedelta = timedelta(minutes=30)
) -> HealthCheck:
    """Warn when the oldest job in ``queued`` has waited longer than ``warn_after``.

    Jobs waiting for approval are not in ``queued``: that wait is a human decision.
    """
    if oldest is None:
        return HealthCheck("queue", "ok", "no queued jobs", None, None)
    waited = now - oldest.created_at
    reason = f"oldest queued job {oldest.id} waited {format_age(waited.total_seconds())}"
    late = waited > warn_after
    return HealthCheck(
        id="queue",
        status="warn" if late else "ok",
        reason=reason,
        since=oldest.created_at if late else None,
        last_ok=None,
        details={
            "job": oldest.id,
            "age_s": waited.total_seconds(),
            "warn_after_s": warn_after.total_seconds(),
        },
    )


def overall(checks: Iterable[HealthCheck]) -> HealthStatus:
    """Return the worst status among the checks, "ok" when there are none."""
    result: HealthStatus = "ok"
    for check in checks:
        if SEVERITY[check.status] > SEVERITY[result]:
            result = check.status
    return result


def collect(
    jobs: JobStore | None,
    now: datetime,
    settings: HealthSettings | None = None,
    *,
    usage: Mapping[str, Mapping[str, Any]] | None = None,
    usage_stale_after: timedelta = timedelta(hours=1),
    sinks: Mapping[str, SinkState] | None = None,
    queue_warn_after: timedelta = timedelta(minutes=30),
) -> list[HealthCheck]:
    """All checks the gateway can compute now; inputs that are not given add no checks."""
    settings = settings or HealthSettings()
    checks: list[HealthCheck] = []
    if jobs is not None:
        try:
            lookback = max(LAST_OK_LOOKBACK, timedelta(hours=settings.window_h))
            rows = jobs.votes_since(now - lookback, offline=False)
        except NotImplementedError:  # a third-party job store may not keep votes
            rows = []
        checks.extend(
            check_classifier(
                rows,
                now,
                window=timedelta(hours=settings.window_h),
                min_votes=settings.min_votes,
                warn_rate=settings.warn_rate,
            )
        )
        try:
            oldest = next(iter(jobs.queued(1)), None)
        except NotImplementedError:
            pass
        else:
            checks.append(check_queue(oldest, now, warn_after=queue_warn_after))
    if usage:
        checks.extend(check_usage(usage, now, stale_after=usage_stale_after))
    if sinks:
        checks.extend(check_sinks(sinks))
    return checks


MONITOR_ID = "health"


def monitor_check(error: Exception | None) -> HealthCheck:
    """The background monitor's own check: a failure to compute the others must not go unseen.

    Only the exception type is named: its message may carry paths or data.
    """
    if error is None:
        return HealthCheck(MONITOR_ID, "ok", "health checks are computed", None, None)
    reason = f"health checks could not be computed: {type(error).__name__}"
    return HealthCheck(MONITOR_ID, "fail", reason, None, None)


class HealthTracker:
    """Turns successive check results into change events, without threads or a clock.

    A check never seen before counts as ok: it is reported only when it is not ok, so the first
    update announces just the problems. Afterwards every check whose status differs from the
    last one seen is reported. A check that disappears is not reported and
    keeps its last status, so it is not announced again when it returns unchanged.

    ``published`` resumes from the statuses announced before a restart, so a problem announced
    then is followed by its recovery; statuses it does not know are dropped.
    """

    def __init__(self, published: Mapping[str, str] | None = None) -> None:
        self._last: dict[str, HealthStatus] = {
            check_id: status  # type: ignore[misc]
            for check_id, status in (published or {}).items()
            if status in SEVERITY
        }

    def published(self) -> dict[str, HealthStatus]:
        """The last status of every check, to be saved and passed back after a restart."""
        return dict(self._last)

    def update(self, checks: Iterable[HealthCheck]) -> list[dict[str, Any]]:
        events = []
        for check in checks:
            previous = self._last.get(check.id)
            self._last[check.id] = check.status
            if previous is None:
                # a check never seen before was fine as far as anyone knows
                if check.status == "ok":
                    continue
                previous = "ok"
            elif previous == check.status:
                continue
            events.append(
                {
                    "check": check.id,
                    "status": check.status,
                    "previous": previous,
                    "reason": check.reason,
                    "since": None if check.since is None else check.since.isoformat(),
                    "last_ok": None if check.last_ok is None else check.last_ok.isoformat(),
                }
            )
        return events


def check_json(check: HealthCheck) -> dict[str, Any]:
    return {
        "id": check.id,
        "status": check.status,
        "reason": check.reason,
        "since": None if check.since is None else check.since.isoformat(),
        "last_ok": None if check.last_ok is None else check.last_ok.isoformat(),
        "details": check.details,
    }


def health_json(checks: list[HealthCheck]) -> dict[str, Any]:
    return {"status": overall(checks), "checks": [check_json(check) for check in checks]}


def _moment(value: Any) -> datetime | None:
    if value is None:
        return None
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def _error_kinds(failed: list[VoteRow]) -> dict[str, int]:
    """Count failures by error kind, sorted by count descending then name."""
    counts = Counter(str(row.error) for row in failed)
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def _kinds_text(kinds: dict[str, int]) -> str:
    return ", ".join(f"{kind} {count}" for kind, count in kinds.items())


def _span(window: timedelta) -> str:
    """Name the window in whole hours when it is a whole number of hours, else minutes."""
    seconds = window.total_seconds()
    if seconds % 3600 == 0:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 60)} min"
