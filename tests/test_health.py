"""Health checks built from recorded classifier votes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agent_router.health import HealthCheck, check_classifier, overall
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
