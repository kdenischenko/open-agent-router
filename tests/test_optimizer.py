import math
from collections import deque
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from agent_router.config_model import OptimizerSettings
from agent_router.optimizer import History, Optimizer, monthly_share, scarcity
from agent_router.optimizer import report as optimizer_report
from agent_router.periods import Duration


def test_monthly_share_and_price():
    settings = OptimizerSettings(pools={"pool": (0.03, 0.04)})
    window = NS(role="pace", duration=Duration(days=7), limit_usd=100)
    pool = NS(id="pool", unit="percent", windows=[window])
    route = NS(model="model", model_group="model")
    assert monthly_share(pool, route, (1e6, 2e6), settings) == pytest.approx(0.11 * 7 / 30.4)
    assert monthly_share(pool, route, (1, 2), OptimizerSettings()) is None
    pool.unit = "usd"
    pool.prices = NS(models={"model": (2, 4)})
    pool.scale = lambda model: 3
    assert monthly_share(pool, route, (1e6, 2e6), settings) == pytest.approx(0.30 * 7 / 30.4)
    assert scarcity(math.log(3), 1) == pytest.approx(0.5)
    assert scarcity(None, 1) == 1


def test_quality_floor_exploration_and_missing_cost():
    routes = [NS(id=x, model=x, model_group=x, pool=x, quality=1) for x in ("a", "b")]
    window = NS(role="pace", duration=Duration(months=1))
    pools = [NS(id=r.id, unit="percent", windows=[window]) for r in routes]
    settings = OptimizerSettings(
        pools={"a": (1, 1), "b": (0.1, 0.1)}, min_token_samples=1, explore_min_n=2
    )
    jobs = NS(optimizer_history=lambda **kwargs: [], optimizer_recent=lambda: [])
    opt = Optimizer(NS(optimizer=settings, routes=routes, pools=pools), jobs, None)
    opt.history.update(
        [
            (
                str(i),
                "completed",
                rid,
                "cheap",
                "read",
                None,
                "fix",
                rating,
                rid,
                rid,
                "ok",
                4,
                6,
                1,
                "completed",
            )
            for i, (rid, rating) in enumerate([("a", "good"), ("a", "good"), ("b", "bad")])
        ]
    )
    job = NS(request=NS(route=None, mode="read"), tier="cheap")
    decision = NS(
        chosen=[NS(route=r) for r in routes], metrics={r.id: NS(has_data=False) for r in routes}
    )
    profile = NS(profile=NS(work="fix"), extractor_id="caller")

    def evaluate():
        return opt.evaluate(job, "a", decision, profile)

    assert evaluate()["selected"] == "a"
    opt.settings = replace(settings, delta=1)
    assert evaluate()["selected"] == "b"
    opt.recent = deque([True])
    capped = evaluate()
    assert (capped["reason"], capped["selected"]) == ("explore_capped", "a")
    opt.settings = replace(settings, pools={})
    assert evaluate()["reason"] == "no_cost_model"
    assert opt.evaluate(job, None, decision, profile)["reason"] == "no_route"
    job.request.route = "a"
    assert evaluate()["reason"] == "pinned"


def test_history_ignores_technical_and_uses_medians():
    r = NS(id="r", pool="p", quality=1)
    history = History([r])
    rows = [
        (
            str(i),
            "completed",
            "r",
            "cheap",
            "read",
            None,
            "fix",
            None,
            "r",
            "p",
            "ok",
            n,
            n * 2,
            1,
            "completed",
        )
        for i, n in enumerate([1, 100, 5])
    ]
    history.update(
        rows
        + [
            (
                "x",
                "failed",
                "r",
                "cheap",
                "read",
                "timeout",
                "fix",
                "bad",
                "r",
                "p",
                "timeout",
                100,
                100,
                1,
                "unverified",
            )
        ]
    )
    history.update(rows)
    assert history.count["route", "r"] == 3
    assert history.expected_tokens(r, "strong", "write", 3) == (5, 10)
    assert history.probability(r, "fix") == 1


def test_history_tier_only_label_is_not_implicitly_good() -> None:
    route = NS(id="r", pool="p", quality=1)
    history = History([route])
    row = (
        "labelled",
        "completed",
        "r",
        "cheap",
        "read",
        None,
        "fix",
        None,
        "r",
        "p",
        "ok",
        1,
        2,
        1,
        "completed",
    )

    history.update([row + (True,), ("unrated", *row[1:], False)])

    assert history.count["route", "r"] == 1
    assert history.good["route", "r"] == 1


def test_history_needs_input_and_incomplete_are_not_implicitly_good() -> None:
    route = NS(id="r", pool="p", quality=1)
    history = History([route])
    rows = [
        (
            job_id,
            "completed",
            "r",
            "cheap",
            "read",
            None,
            "fix",
            rating,
            "r",
            "p",
            "ok",
            1,
            2,
            1,
            work_state,
        )
        for job_id, work_state, rating in [
            ("needs", "needs_input", None),
            ("incomplete", "incomplete", None),
            ("rated", "needs_input", "good"),
        ]
    ]

    history.update(rows)

    assert history.count["route", "r"] == 3
    assert history.good["route", "r"] == 1


def test_optimizer_report_tier_only_label_is_not_an_outcome_rating() -> None:
    rows = [
        (
            "a",
            "a",
            "same",
            '{"a": {"cost": null}}',
            "completed",
            "ok",
            None,
            "a",
        )
    ]

    result = optimizer_report(rows)

    assert result["outcomes"] == {"agree": {"ok": 1}, "disagree": {}}
    assert not {"good", "partial", "bad"} & result["outcomes"]["agree"].keys()


def test_history_tier_only_label_removes_cached_implicit_good() -> None:
    route = NS(id="r", pool="p", quality=1)
    history = History([route])
    row = (
        "job",
        "completed",
        "r",
        "cheap",
        "read",
        None,
        "fix",
        None,
        "r",
        "p",
        "ok",
        1,
        2,
        1,
        "completed",
    )
    history.update([row + (False,)])
    assert history.good["route", "r"] == 1

    history.update([row + (True,)])

    assert history.count["route", "r"] == 0
    assert history.good["route", "r"] == 0
