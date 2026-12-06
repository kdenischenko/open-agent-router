"""Health checks built from recorded classifier votes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agent_router.config_model import HealthSettings
from agent_router.health import (
    HealthCheck,
    HealthStatus,
    HealthTracker,
    check_classifier,
    collect,
    overall,
)
from agent_router.jobs import VoteRow

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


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


def test_too_few_votes_is_ok_however_they_ended() -> None:
    rows = [vote(m, "timeout") for m in (30, 20, 10)]

    [check] = check_classifier(rows, NOW, min_votes=5)

    assert check.status == "ok"
    assert check.reason == "3 votes in the last 24 h, too few to judge"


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
