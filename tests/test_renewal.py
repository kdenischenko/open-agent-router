from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone

from fastapi.testclient import TestClient

from agent_router.api import create_app
from agent_router.clock import FakeClock
from agent_router.config_model import PoolRenewal, SinkSettings
from agent_router.jobstore import migrate_jobs_schema
from agent_router.renewal import next_renewal, publish_renewal_warnings, renewal_state
from agent_router.settings_store import SqliteSettings
from helpers import BASE_URL


def test_monthly_renewal_keeps_the_original_day_after_a_short_month() -> None:
    renewal = PoolRenewal(date(2026, 1, 31), "monthly")

    assert next_renewal(renewal, date(2026, 3, 1)) == date(2026, 3, 31)


def test_renewal_date_itself_is_day_zero() -> None:
    renewal = PoolRenewal(date(2026, 11, 20), "monthly", 7)
    clock = FakeClock(datetime(2026, 11, 20, 12, tzinfo=UTC))

    state = renewal_state(renewal, clock.now(), UTC)

    assert state.renews_on == date(2026, 11, 20)
    assert state.days_left == 0
    assert state.warning is True


def test_yearly_leap_day_renewal_clamps_only_in_non_leap_years() -> None:
    renewal = PoolRenewal(date(2028, 2, 29), "yearly")

    assert next_renewal(renewal, date(2029, 1, 1)) == date(2029, 2, 28)
    assert next_renewal(renewal, date(2031, 3, 1)) == date(2032, 2, 29)


def test_renewal_days_and_warning_use_the_fake_clock() -> None:
    renewal = PoolRenewal(date(2026, 11, 20), "monthly", 7)
    clock = FakeClock(datetime(2026, 11, 12, 9, tzinfo=UTC))
    assert renewal_state(renewal, clock.now(), UTC).warning is False

    clock.advance(timedelta(days=1))
    state = renewal_state(renewal, clock.now(), UTC)

    assert state.days_left == 7
    assert state.warning is True


def test_renewal_uses_the_gateway_local_date() -> None:
    renewal = PoolRenewal(date(2026, 11, 20), "monthly", 7)
    clock = FakeClock(datetime(2026, 11, 20, 1, tzinfo=UTC))

    state = renewal_state(renewal, clock.now(), timezone(timedelta(hours=-5)))

    assert state.renews_on == date(2026, 11, 20)
    assert state.days_left == 1


def test_warning_is_published_once_per_cycle_and_not_repeated_after_restart(
    config, store, bus
) -> None:
    renewal = PoolRenewal(date(2026, 11, 20), "monthly", 7)
    pool = replace(config.pools[0], renewal=renewal)
    configured = replace(config, pools=(pool,))
    clock = FakeClock(datetime(2026, 11, 13, 9, tzinfo=UTC))
    migrate_jobs_schema(store)
    settings = SqliteSettings(store)

    published = publish_renewal_warnings(configured, bus, settings, clock.now(), UTC)

    assert [(event.type, dict(event.data)) for event in published] == [
        (
            "pool.renewal_warning",
            {"pool": pool.id, "renews_on": "2026-11-20", "days_left": 7},
        )
    ]
    assert publish_renewal_warnings(configured, bus, settings, clock.now(), UTC) == ()
    restarted_settings = SqliteSettings(store)
    assert publish_renewal_warnings(configured, bus, restarted_settings, clock.now(), UTC) == ()

    clock.set(datetime(2026, 12, 13, 9, tzinfo=UTC))
    next_cycle = publish_renewal_warnings(configured, bus, restarted_settings, clock.now(), UTC)
    assert [dict(event.data) for event in next_cycle] == [
        {"pool": pool.id, "renews_on": "2026-12-20", "days_left": 7}
    ]


def test_warning_is_quiet_before_the_threshold_and_without_a_renewal(config, store, bus) -> None:
    pool = replace(config.pools[0], renewal=PoolRenewal(date(2026, 11, 20), "monthly", 7))
    configured = replace(config, pools=(pool, replace(config.pools[1], renewal=None)))
    clock = FakeClock(datetime(2026, 11, 12, 9, tzinfo=UTC))
    migrate_jobs_schema(store)
    settings = SqliteSettings(store)

    assert publish_renewal_warnings(configured, bus, settings, clock.now(), UTC) == ()
    assert publish_renewal_warnings(config, bus, settings, clock.now(), UTC) == ()
    assert bus.seq == 0


def test_running_gateway_sends_the_warning_to_configured_sinks(
    config, store, clock, tokens, home, bus
) -> None:
    pools = (replace(config.pools[0], renewal=PoolRenewal(date(2026, 11, 20))), *config.pools[1:])
    pools = tuple(replace(pool, counter=None) for pool in pools)
    configured = replace(
        config,
        pools=pools,
        sinks=(SinkSettings(type="jsonl", options={"path": "events.jsonl"}),),
    )
    app = create_app(configured, store, clock, tokens, home=home, bus=bus, background=True)

    with TestClient(app, base_url=BASE_URL) as client:
        assert client.get("/healthz").status_code == 200

    records = [json.loads(line) for line in (home / "events.jsonl").read_text().splitlines()]
    warnings = [record for record in records if record["type"] == "pool.renewal_warning"]
    assert [record["data"] for record in warnings] == [
        {"pool": "claude-pro", "renews_on": "2026-11-20", "days_left": 7}
    ]
