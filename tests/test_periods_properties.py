from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta

import pytest

from agent_router.config import Window
from agent_router.ledger import WindowState
from agent_router.pacing import window_pace
from agent_router.periods import parse_duration

PACE_SEED = 20261113
CASE_COUNT = 200
DURATION_TEXTS = ("5h", "3d", "7d", "1mo")
DURATION_SPANS = {
    "5h": timedelta(hours=5),
    "3d": timedelta(days=3),
    "7d": timedelta(days=7),
    "1mo": timedelta(days=30),
}


def _pace_cases() -> list:
    rng = random.Random(PACE_SEED)
    cases = []
    for case in range(CASE_COUNT):
        text = DURATION_TEXTS[case % len(DURATION_TEXTS)]
        kind = ("fixed", "rolling")[case % 2]
        role = "guard" if case % 4 == 0 else "pace"
        window = Window(
            id=f"window-{case}",
            duration=parse_duration(text),
            kind=kind,
            role=role,
            limit_usd=None,
            block_at=1.0 if role == "pace" else 0.9,
        )
        now = datetime(2026, 11, 12, 12, tzinfo=UTC) + timedelta(
            seconds=rng.randint(-30 * 24 * 60 * 60, 30 * 24 * 60 * 60)
        )
        length = DURATION_SPANS[text]
        window_start = now - length * rng.uniform(-0.25, 1.5)
        resets_at = window_start + length
        observed_at = now + timedelta(seconds=rng.randint(-3 * 24 * 60 * 60, 3 * 24 * 60 * 60))
        # ledger usage is capped at 1.0 (ledger: min(..., 1.0)); edges set explicitly
        used = rng.uniform(0.0, 1.0)
        if case % 11 == 0:
            used = 1.0
        elif case % 13 == 0:
            used = 0.0
        known = case % 7 != 0
        state = WindowState(
            pool="pool",
            window=window.id,
            known=known,
            used=used if known else None,
            source="manual" if known else None,
            observed_at=observed_at if known else None,
            length=length,
            resets_at=resets_at,
            estimated=False,
            note=None if known else "no data",
        )
        case_id = (
            f"seed={PACE_SEED};case={case};duration={text};kind={kind};role={role};"
            f"used={used:.17g};known={known};now={now.isoformat()};"
            f"observed_at={observed_at.isoformat()};window_start={window_start.isoformat()};"
            f"resets_at={resets_at.isoformat()}"
        )
        cases.append(pytest.param(window, state, now, id=case_id))
    return cases


@pytest.mark.parametrize(("window", "state", "now"), _pace_cases())
def test_window_pace_lag_is_bounded(window: Window, state: WindowState, now: datetime):
    pace = window_pace(window, state, now)
    lag = pace.lag

    if lag is not None:
        assert pace.expected is not None and 0.0 <= pace.expected <= 1.0
        assert math.isfinite(lag)
        assert -1.0 <= lag <= 1.0
