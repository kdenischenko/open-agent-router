"""Health checks built from recorded classifier votes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_router.config_model import HealthSettings
from agent_router.health import (
    HealthCheck,
    HealthStatus,
    HealthTracker,
    check_classifier,
    check_queue,
    check_sinks,
    check_usage,
    collect,
    overall,
)
from agent_router.jobs import Job, JobRequest, VoteRow
from agent_router.sinks import SinkState

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def queued_job(job_id: str, *, minutes_ago: float) -> Job:
    return Job(
        id=job_id,
        request=JobRequest(prompt="x", cwd=Path("."), mode="read"),
        status="queued",
        tier="standard",
        tier_source="classifier",
        repo_root=None,
        created_at=NOW - timedelta(minutes=minutes_ago),
    )


class FakeJobs:
    """The two job store calls collect() makes: votes and queued jobs."""

    def __init__(self, queued: list[Job]) -> None:
        self.queued_jobs = queued
        self.statuses_asked: list[str] = []

    def votes_since(self, since: datetime, offline: bool | None = None) -> list[VoteRow]:
        return []

    def queued(self, limit: int, after: str | None = None) -> list[Job]:
        self.statuses_asked.append("queued")
        return self.queued_jobs[:limit]


def vote(
    minutes_ago: float,
    error: str | None = None,
    *,
    classifier_id: str = "lfm3",
    offline: bool = False,
) -> VoteRow:
    at = NOW - timedelta(minutes=minutes_ago)
    return VoteRow(
        job_id=f"j_{minutes_ago}",
        classifier_id=classifier_id,
        model=f"{classifier_id}-model",
        tier=None if error else "standard",
        confidence=None if error else 0.5,
        latency_ms=8000 if error else 700,
        error=error,
        offline=offline,
        at=at,
        job_tier="standard",
        tier_source="classifier",
        mode="read",
        created_at=at,
        rating_value=None,
        rating_should_tier=None,
    )


def test_all_votes_failed_is_fail_with_kinds_and_streak_start() -> None:
    rows = [vote(m, "timeout") for m in (600, 500, 400, 300, 200)] + [vote(100, "unavailable")]

    [check] = check_classifier(rows, NOW)

    assert check.id == "classifier:lfm3"
    assert check.status == "fail"
    assert check.reason == "all 6 votes failed in the last 24 h: timeout 5, unavailable 1"
    assert check.since == NOW - timedelta(minutes=600)
    assert check.last_ok is None
    assert check.details == {
        "model": "lfm3-model",
        "votes": 6,
        "errors": 6,
        "error_kinds": {"timeout": 5, "unavailable": 1},
    }


def test_last_ok_is_found_outside_the_window() -> None:
    rows = [vote(60 * 48)] + [vote(m, "timeout") for m in (50, 40, 30, 20, 10)]

    [check] = check_classifier(rows, NOW)

    assert check.status == "fail"
    assert check.last_ok == NOW - timedelta(hours=48)
    assert check.since == NOW - timedelta(minutes=50)


def test_error_rate_above_threshold_is_warn() -> None:
    rows = [vote(50, "timeout"), vote(40), vote(30, "http_500"), vote(20), vote(10)]

    [check] = check_classifier(rows, NOW, warn_rate=0.4)

    assert check.status == "warn"
    assert check.reason == "2 of 5 votes failed in the last 24 h: http_500 1, timeout 1"
    assert check.since == NOW - timedelta(minutes=50)
    assert check.last_ok == NOW - timedelta(minutes=10)


def test_low_error_rate_is_ok() -> None:
    rows = [vote(50, "timeout")] + [vote(m) for m in (40, 30, 20, 10)]

    [check] = check_classifier(rows, NOW, warn_rate=0.5)

    assert check.status == "ok"
    assert check.reason == "1 of 5 votes failed in the last 24 h: timeout 1"
    assert check.since is None


def test_too_few_votes_with_a_success_are_ok() -> None:
    rows = [vote(30, "timeout"), vote(20, "timeout"), vote(10)]

    [check] = check_classifier(rows, NOW, min_votes=5)

    assert check.status == "ok"
    assert check.reason == "3 votes in the last 24 h, too few to judge"


def test_too_few_votes_that_all_failed_warn() -> None:
    rows = [vote(m, "timeout") for m in (30, 20, 10)]

    [check] = check_classifier(rows, NOW, min_votes=5)

    assert check.status == "warn"
    assert check.reason == "all 3 votes failed in the last 24 h, too few to fail: timeout 3"
    assert check.since == NOW - timedelta(minutes=30)


def test_offline_votes_and_old_votes_are_ignored() -> None:
    rows = [vote(m, "timeout", offline=True) for m in (50, 40, 30, 20, 10)]
    rows += [vote(60 * 30, "timeout") for _ in range(5)]

    [check] = check_classifier(rows, NOW)

    assert check.status == "ok"
    assert check.details["votes"] == 0


def test_each_classifier_gets_its_own_check_in_id_order() -> None:
    rows = [vote(m, "timeout", classifier_id="tev1") for m in (50, 40, 30, 20, 10)]
    rows += [vote(m, classifier_id="lfm3") for m in (50, 40, 30, 20, 10)]

    checks = check_classifier(rows, NOW)

    assert [(c.id, c.status) for c in checks] == [
        ("classifier:lfm3", "ok"),
        ("classifier:tev1", "fail"),
    ]


def test_window_is_configurable_and_named_in_reason() -> None:
    rows = [vote(m, "timeout") for m in (50, 40, 30, 20, 10)]

    [check] = check_classifier(rows, NOW, window=timedelta(hours=1))

    assert check.reason == "all 5 votes failed in the last 1 h: timeout 5"


def test_no_rows_yield_no_checks() -> None:
    assert check_classifier([], NOW) == []


def test_overall_is_the_worst_status() -> None:
    def make(status: str) -> HealthCheck:
        return HealthCheck(id=status, status=status, reason="", since=None, last_ok=None)  # type: ignore[arg-type]

    assert overall([]) == "ok"
    assert overall([make("ok"), make("warn")]) == "warn"
    assert overall([make("warn"), make("fail"), make("ok")]) == "fail"


def test_no_failures_says_none_failed() -> None:
    rows = [vote(m) for m in (50, 40, 30, 20, 10)]

    [check] = check_classifier(rows, NOW, window=timedelta(minutes=90))

    assert check.status == "ok"
    assert check.reason == "5 votes in the last 90 min, none failed"
    assert check.details["error_kinds"] == {}


# --- settings ----------------------------------------------------------------------


class FakeVotes:
    """A job store that only keeps votes."""

    def __init__(self, rows: list[VoteRow]) -> None:
        self.rows = rows

    def votes_since(self, since: datetime, offline: bool | None = None) -> list[VoteRow]:
        return [row for row in self.rows if row.at >= since]

    def queued(self, limit: int) -> list[Job]:
        raise NotImplementedError


def test_collect_applies_the_settings() -> None:
    rows = [vote(m, "timeout") for m in (60, 50, 40, 30)] + [vote(20)]
    jobs = FakeVotes(rows)

    [default] = collect(jobs, NOW, HealthSettings())  # type: ignore[arg-type]
    [few] = collect(jobs, NOW, HealthSettings(min_votes=6))  # type: ignore[arg-type]
    [tolerant] = collect(jobs, NOW, HealthSettings(warn_rate=0.9))  # type: ignore[arg-type]
    [short] = collect(jobs, NOW, HealthSettings(window_h=0.5, min_votes=1))  # type: ignore[arg-type]

    assert default.status == "warn"
    assert few.status == "ok"
    assert tolerant.status == "ok"
    assert short.reason == "1 of 2 votes failed in the last 30 min: timeout 1"


# --- change events -----------------------------------------------------------------


def check(check_id: str, status: HealthStatus, reason: str = "r") -> HealthCheck:
    failing = status != "ok"
    return HealthCheck(
        id=check_id,
        status=status,
        reason=reason,
        since=NOW - timedelta(hours=1) if failing else None,
        last_ok=NOW - timedelta(days=1),
    )


def test_tracker_first_update_reports_only_checks_that_are_not_ok() -> None:
    tracker = HealthTracker()

    events = tracker.update([check("a", "ok"), check("b", "fail", "all votes failed")])

    assert events == [
        {
            "check": "b",
            "status": "fail",
            "previous": "ok",
            "reason": "all votes failed",
            "since": (NOW - timedelta(hours=1)).isoformat(),
            "last_ok": (NOW - timedelta(days=1)).isoformat(),
        }
    ]


def test_tracker_reports_each_transition_once() -> None:
    tracker = HealthTracker()
    tracker.update([check("a", "ok")])

    assert tracker.update([check("a", "ok")]) == []
    [warn] = tracker.update([check("a", "warn")])
    assert tracker.update([check("a", "warn", "other reason")]) == []
    [fail] = tracker.update([check("a", "fail")])
    [back] = tracker.update([check("a", "ok")])

    assert (warn["previous"], warn["status"]) == ("ok", "warn")
    assert (fail["previous"], fail["status"]) == ("warn", "fail")
    assert (back["previous"], back["status"]) == ("fail", "ok")
    assert back["since"] is None


def test_tracker_ignores_a_disappeared_check_and_remembers_its_status() -> None:
    tracker = HealthTracker()
    tracker.update([check("a", "fail"), check("b", "ok")])

    assert tracker.update([check("b", "ok")]) == []
    assert tracker.update([check("a", "fail"), check("b", "ok")]) == []


def test_tracker_reports_a_check_that_appears_later_only_when_not_ok() -> None:
    tracker = HealthTracker()
    tracker.update([check("a", "ok")])

    assert tracker.update([check("a", "ok"), check("b", "ok")]) == []
    [event] = tracker.update([check("a", "ok"), check("b", "warn"), check("c", "fail")])[:1]
    assert event["check"] == "b"


def test_tracker_events_pass_the_event_bus_data_rules() -> None:
    from agent_router.clock import FakeClock
    from agent_router.events import EventBus

    bus = EventBus(FakeClock(NOW))
    [event] = HealthTracker().update([check("classifier:lfm3", "fail")])

    assert bus.publish("health.changed", event).data["check"] == "classifier:lfm3"


def usage_info(**overrides) -> dict:
    info = {
        "source": "kimi-code",
        "mode": "auto",
        "last_attempt_at": (NOW - timedelta(minutes=1)).isoformat(),
        "last_success_at": (NOW - timedelta(minutes=1)).isoformat(),
        "last_error": None,
        "warning": None,
        "missing_fields": [],
        "format_changed": False,
    }
    info.update(overrides)
    return info


STALE_AFTER = timedelta(minutes=30)


def test_usage_fresh_read_is_ok() -> None:
    [check] = check_usage({"kimi": usage_info()}, NOW, stale_after=STALE_AFTER)

    assert check.id == "usage:kimi"
    assert check.status == "ok"
    assert check.last_ok == NOW - timedelta(minutes=1)
    assert check.details["source"] == "kimi-code"


def test_usage_manual_pool_is_skipped() -> None:
    assert check_usage({"kimi": usage_info(mode="manual")}, NOW, stale_after=STALE_AFTER) == []


def test_usage_failing_reads_past_the_limit_fail_with_source_and_error() -> None:
    last_ok = NOW - timedelta(hours=3)
    info = usage_info(last_success_at=last_ok.isoformat(), last_error="timeout")

    [check] = check_usage({"kimi": info}, NOW, stale_after=STALE_AFTER)

    assert check.status == "fail"
    assert check.reason == "usage source kimi-code: last read failed: timeout; no success for 3 h"
    assert check.since == last_ok
    assert check.last_ok == last_ok


def test_usage_never_read_successfully_after_an_attempt_fails() -> None:
    info = usage_info(last_success_at=None, last_error="no_api_key")

    [check] = check_usage({"kimi": info}, NOW, stale_after=STALE_AFTER)

    assert check.status == "fail"
    assert check.reason == "usage source kimi-code: last read failed: no_api_key; no success yet"
    assert check.last_ok is None


def test_usage_first_read_in_progress_is_ok() -> None:
    # the reader stamps the attempt before the source answers: a gateway that just started
    # has an attempt without a result, which is not a failure
    info = usage_info(last_success_at=None, last_attempt_at=NOW.isoformat())

    [check] = check_usage({"kimi": info}, NOW, stale_after=STALE_AFTER)

    assert check.status == "ok"
    assert check.reason == "usage source kimi-code: first read pending"


def test_usage_first_read_that_never_ends_fails() -> None:
    attempt = NOW - STALE_AFTER - timedelta(minutes=1)
    info = usage_info(last_success_at=None, last_attempt_at=attempt.isoformat())

    [check] = check_usage({"kimi": info}, NOW, stale_after=STALE_AFTER)

    assert check.status == "fail"
    assert check.reason == "usage source kimi-code: no successful read yet"


def test_usage_not_attempted_yet_is_ok() -> None:
    info = usage_info(last_success_at=None, last_attempt_at=None)

    [check] = check_usage({"kimi": info}, NOW, stale_after=STALE_AFTER)

    assert check.status == "ok"


def test_usage_recent_failure_with_fresh_data_warns() -> None:
    info = usage_info(last_error="timeout")

    [check] = check_usage({"kimi": info}, NOW, stale_after=STALE_AFTER)

    assert check.status == "warn"
    assert check.reason == "usage source kimi-code: last read failed: timeout"


def test_usage_stale_without_error_fails() -> None:
    last_ok = NOW - timedelta(hours=2)

    [check] = check_usage(
        {"kimi": usage_info(last_success_at=last_ok.isoformat())}, NOW, stale_after=STALE_AFTER
    )

    assert check.status == "fail"
    assert check.reason == "usage source kimi-code: no successful read for 2 h"


def test_usage_format_change_and_missing_fields_warn() -> None:
    info = usage_info(format_changed=True, missing_fields=["weekly"])

    [check] = check_usage({"kimi": info}, NOW, stale_after=STALE_AFTER)

    assert check.status == "warn"
    assert check.reason == (
        "usage source kimi-code: response format may have changed; missing fields: weekly"
    )


def test_usage_checks_are_sorted_by_pool() -> None:
    checks = check_usage({"b": usage_info(), "a": usage_info()}, NOW, stale_after=STALE_AFTER)

    assert [check.id for check in checks] == ["usage:a", "usage:b"]


def sink_state(**overrides) -> SinkState:
    values = {
        "delivered": 10,
        "errors": 0,
        "consecutive_errors": 0,
        "last_error": None,
        "last_error_at": None,
        "last_ok_at": NOW - timedelta(minutes=5),
    }
    values.update(overrides)
    return SinkState(**values)


def test_sink_without_errors_is_ok() -> None:
    [check] = check_sinks({"sink:webhook:0": sink_state()})

    assert check.id == "sink:webhook:0"
    assert check.status == "ok"
    assert check.last_ok == NOW - timedelta(minutes=5)


def test_sink_with_a_recent_error_warns_and_keeps_the_error() -> None:
    state = sink_state(
        errors=1,
        consecutive_errors=1,
        last_error="delivery_failed",
        last_error_at=NOW - timedelta(minutes=1),
        failing_since=NOW - timedelta(minutes=1),
    )

    [check] = check_sinks({"sink:webhook:0": state})

    assert check.status == "warn"
    assert check.reason == "last delivery failed: delivery_failed"
    assert check.since == NOW - timedelta(minutes=1)


def test_sink_that_keeps_failing_is_fail() -> None:
    state = sink_state(
        errors=4,
        consecutive_errors=3,
        last_error="OSError",
        last_error_at=NOW - timedelta(minutes=1),
        last_ok_at=None,
    )

    [check] = check_sinks({"sink:jsonl:1": state})

    assert check.status == "fail"
    assert check.reason == "3 deliveries in a row failed, none succeeded yet: OSError"
    assert check.last_ok is None
    assert check.details["errors"] == 4


def test_collect_includes_usage_and_sinks_when_given() -> None:
    checks = collect(
        None,
        NOW,
        usage={"kimi": usage_info()},
        sinks={"sink:webhook:0": sink_state()},
    )

    assert [check.id for check in checks] == ["usage:kimi", "sink:webhook:0"]


def test_queue_is_ok_when_nothing_waits() -> None:
    check = check_queue(None, NOW)

    assert check.id == "queue"
    assert check.status == "ok"
    assert check.reason == "no queued jobs"


def test_queue_with_a_young_job_is_ok() -> None:
    job = queued_job("j_1", minutes_ago=5)

    check = check_queue(job, NOW)

    assert check.status == "ok"
    assert check.reason == "oldest queued job j_1 waited 5 min"


def test_queue_warns_when_the_oldest_job_waited_too_long() -> None:
    job = queued_job("j_old", minutes_ago=45)

    check = check_queue(job, NOW)

    assert check.status == "warn"
    assert check.reason == "oldest queued job j_old waited 45 min"
    assert check.since == NOW - timedelta(minutes=45)
    assert check.details == {"job": "j_old", "age_s": 2700.0, "warn_after_s": 1800.0}


def test_queue_threshold_is_configurable() -> None:
    job = queued_job("j_1", minutes_ago=5)

    assert check_queue(job, NOW, warn_after=timedelta(minutes=3)).status == "warn"


def test_collect_queue_uses_the_oldest_queued_job_and_ignores_approval_waits() -> None:
    store = FakeJobs([queued_job("j_old", minutes_ago=40)])

    [check] = collect(store, NOW)

    assert check.id == "queue"
    assert check.status == "warn"
    assert store.statuses_asked == ["queued"]


def test_a_failing_collection_is_announced_and_so_is_its_recovery() -> None:
    from agent_router.health import monitor_check

    tracker = HealthTracker()
    assert tracker.update([monitor_check(None)]) == []

    [down] = tracker.update([monitor_check(RuntimeError("boom"))])
    [up] = tracker.update([monitor_check(None)])

    assert down["check"] == "health"
    assert (down["previous"], down["status"]) == ("ok", "fail")
    assert down["reason"] == "health checks could not be computed: RuntimeError"
    assert (up["previous"], up["status"]) == ("fail", "ok")


def test_collect_reads_votes_for_a_window_longer_than_the_lookback() -> None:
    rows = [vote(60 * 24 * d, "timeout") for d in (8, 9, 10, 11, 12, 13)]
    rows += [vote(m) for m in (40, 30, 20, 10)]

    [classifier, *_] = collect(FakeVotes(rows), NOW, HealthSettings(window_h=24 * 30))  # type: ignore[arg-type]

    assert classifier.details["votes"] == 10
    assert classifier.status == "warn"


def test_a_failing_sink_is_failing_since_the_first_error_of_its_streak() -> None:
    state = SinkState(
        delivered=1,
        errors=3,
        consecutive_errors=3,
        last_error="OSError",
        last_error_at=NOW,
        last_ok_at=NOW - timedelta(hours=3),
        failing_since=NOW - timedelta(hours=2),
    )

    [check] = check_sinks({"sink:webhook:0": state})

    assert check.since == NOW - timedelta(hours=2)


def test_tracker_resumes_from_published_statuses_and_announces_recovery() -> None:
    tracker = HealthTracker({"a": "fail", "b": "warn"})

    events = tracker.update([check("a", "ok"), check("b", "warn")])

    assert [(e["check"], e["previous"], e["status"]) for e in events] == [("a", "fail", "ok")]
    assert tracker.published() == {"a": "ok", "b": "warn"}


def test_tracker_ignores_unknown_statuses_in_saved_state() -> None:
    tracker = HealthTracker({"a": "broken"})  # type: ignore[dict-item]

    assert tracker.update([check("a", "ok")]) == []
