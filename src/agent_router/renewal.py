"""Subscription renewal dates and their once-per-cycle warning events."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, tzinfo

from agent_router.config_model import Config, PoolRenewal
from agent_router.events import Event, EventBus
from agent_router.settings_store import SqliteSettings


@dataclass(frozen=True)
class RenewalState:
    renews_on: date
    days_left: int
    warning: bool


def _advance_months(anchor: date, months: int) -> date:
    index = anchor.year * 12 + anchor.month - 1 + months
    year, month = divmod(index, 12)
    day = min(anchor.day, calendar.monthrange(year, month + 1)[1])
    return date(year, month + 1, day)


def next_renewal(renewal: PoolRenewal, today: date) -> date:
    """The configured cycle's date on or after today, counted from the original anchor."""
    months_per_cycle = 1 if renewal.period == "monthly" else 12
    elapsed_months = (
        (today.year - renewal.renews_on.year) * 12 + today.month - renewal.renews_on.month
    )
    cycles = max(0, elapsed_months // months_per_cycle)
    candidate = _advance_months(renewal.renews_on, cycles * months_per_cycle)
    if candidate < today:
        candidate = _advance_months(renewal.renews_on, (cycles + 1) * months_per_cycle)
    return candidate


def renewal_state(renewal: PoolRenewal, now: datetime, tz: tzinfo | None = None) -> RenewalState:
    today = now.astimezone(tz).date()
    renews_on = next_renewal(renewal, today)
    days_left = (renews_on - today).days
    return RenewalState(
        renews_on=renews_on,
        days_left=days_left,
        warning=days_left <= renewal.warn_before_days,
    )


def publish_renewal_warnings(
    config: Config,
    bus: EventBus,
    settings: SqliteSettings,
    now: datetime,
    tz: tzinfo | None = None,
) -> tuple[Event, ...]:
    """Publish each due warning once; the stored cycle date suppresses repeats after restart."""
    published = []
    for pool in config.pools:
        if pool.renewal is None:
            continue
        state = renewal_state(pool.renewal, now, tz)
        if not state.warning:
            continue
        key = f"pool_renewal_warning:{pool.id}"
        cycle = state.renews_on.isoformat()
        if settings.get(key) == cycle:
            continue
        event = bus.publish(
            "pool.renewal_warning",
            {"pool": pool.id, "renews_on": cycle, "days_left": state.days_left},
        )
        settings.set(key, cycle)
        published.append(event)
    return tuple(published)
