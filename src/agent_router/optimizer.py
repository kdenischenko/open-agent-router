"""Observation-only estimates of monthly quota use and route quality."""

from __future__ import annotations

import json
import math
from bisect import insort
from collections import Counter, defaultdict, deque

from agent_router.config import Pool, Route, model_key
from agent_router.config_model import OptimizerSettings
from agent_router.jobs import TERMINAL

TECHNICAL = {
    "executor_error",
    "timeout",
    "limit",
    "no_route",
    "gateway_restarted",
    "resume_unavailable",
    "error",
}


def scarcity(urgency: float | None, kappa: float) -> float:
    if urgency is None:
        return 1.0
    x = kappa * urgency
    e = math.exp(-abs(x))
    return 2 * (e if x > 0 else 1) / (1 + e)


def monthly_share(
    pool: Pool, route: Route, tokens: tuple[float, float] | None, settings: OptimizerSettings
) -> float | None:
    window = next((w for w in pool.windows if w.role == "pace"), None)
    if window is None or tokens is None:
        return None
    d = window.duration
    factor = d.months + (d.days + d.hours / 24) / 30.4
    if pool.unit == "usd":
        if not pool.prices or not window.limit_usd:
            return None
        model = route.model or route.model_group
        prices = pool.prices.models.get(model_key(model)) or pool.prices.models.get(
            route.model_group
        )
        if prices is None:
            return None
        factor *= pool.scale(model) / window.limit_usd
    else:
        prices = settings.pools.get(pool.id)
        if prices is None:
            return None
    return sum(t * price for t, price in zip(tokens, prices, strict=True)) * factor / 1e6


class History:
    """Sorted token samples and quality counts, updated once per finished job or new rating."""

    def __init__(self, routes):
        self.quality = {r.id: r.quality for r in routes}
        self.tokens = defaultdict(lambda: ([], []))
        self.seen = set()
        self.labels = {}
        self.count = Counter()
        self.good = Counter()

    def update(self, rows):
        labels = {}
        technical = set()
        jobs_seen = set()
        for row in rows:
            (
                job,
                status,
                route,
                tier,
                mode,
                code,
                work,
                rating,
                rid,
                pool,
                outcome,
                tin,
                tout,
                n,
                work_state,
            ) = row[:15]
            has_rating = bool(row[15]) if len(row) > 15 else rating is not None
            jobs_seen.add(job)
            if code in TECHNICAL or outcome in TECHNICAL:
                technical.add(job)
            if (
                not (has_rating and rating is None)
                and route
                and (rating or status in {"completed", "partial", "failed"})
            ):
                good = (
                    rating == "good"
                    if rating
                    else status == "completed" and work_state not in {"needs_input", "incomplete"}
                )
                labels[job] = (route, work, good)
            if outcome != "ok" or tin is None or tout is None or (job, n) in self.seen:
                continue
            self.seen.add((job, n))
            for key in ((rid, tier, mode), ("route", rid), ("pool", pool), ()):
                inputs, outputs = self.tokens[key]
                insort(inputs, tin)
                insort(outputs, tout)
        for job in jobs_seen:
            previous = self.labels.pop(job, None)
            if previous:
                self._add(previous, -1)
        for job, label in labels.items():
            if job not in technical:
                self.labels[job] = label
                self._add(label, 1)

    def _add(self, label, sign):
        route, work, good = label
        for key in (
            (),
            ("quality", self.quality.get(route)),
            ("route", route),
            ("work", route, work),
        ):
            self.count[key] += sign
            self.good[key] += good * sign

    def probability(self, route, work):
        p = self.good[()] / self.count[()] if self.count[()] else 0.85
        for key, strength in (
            (("quality", route.quality), 10),
            (("route", route.id), 10),
            (("work", route.id, work), 5),
        ):
            p = (self.good[key] + strength * p) / (self.count[key] + strength)
        return p

    def expected_tokens(self, route, tier, mode, minimum):
        for key in ((route.id, tier, mode), ("route", route.id), ("pool", route.pool), ()):
            inputs, outputs = self.tokens[key]
            if len(inputs) >= minimum:
                mid = len(inputs) // 2
                lo = (len(inputs) - 1) // 2
                return (inputs[lo] + inputs[mid]) / 2, (outputs[lo] + outputs[mid]) / 2
        return None


class Optimizer:
    def __init__(self, config, jobs, now):
        self.settings = config.optimizer
        self.pools = {p.id: p for p in config.pools}
        self.history = History(config.routes)
        self.history.update(jobs.optimizer_history(before=now))
        self.recent = deque(jobs.optimizer_recent(), maxlen=100)

    def evaluate(self, job, actual, decision, profile):
        data = {"version": 1, "actual": actual, "selected": None, "candidates": {}}
        if job.request.route:
            return dict(data, reason="pinned")
        work = profile.profile.work
        data.update(work=work, work_source=profile.extractor_id)
        if actual is None:
            return dict(data, reason="no_route")
        settings = self.settings
        candidates = data["candidates"]
        for choice in decision.chosen:
            r = choice.route
            p = self.history.probability(r, work)
            tokens = self.history.expected_tokens(
                r, job.tier, job.request.mode, settings.min_token_samples
            )
            share = monthly_share(self.pools[r.pool], r, tokens, settings)
            metrics = decision.metrics[r.id]
            lam = scarcity(metrics.urgency if metrics.has_data else None, settings.kappa)
            cost = lam * share / p if share is not None and p > 0 else None
            candidates[r.id] = {
                "pool": r.pool,
                "p": p,
                "share": share,
                "lambda": lam,
                "cost": cost,
                "n": self.history.count["route", r.id],
            }
        floor = candidates[actual]["p"] - settings.delta
        ranked = sorted(
            (
                rid
                for rid, row in candidates.items()
                if row["cost"] is not None and row["p"] >= floor
            ),
            key=lambda rid: candidates[rid]["cost"],
        )
        capped = False
        for rid in ranked:
            exploring = candidates[rid]["n"] < settings.explore_min_n
            recent_share = sum(self.recent) / len(self.recent) if self.recent else 0
            if exploring and recent_share >= settings.explore_max_share:
                capped = True
                continue
            reason = "explore_capped" if capped else ("same" if rid == actual else "cheaper")
            return dict(data, selected=rid, reason=reason, exploring=exploring)
        return dict(data, reason="explore_capped" if capped else "no_cost_model")


def report(rows):
    reasons = Counter()
    substitutions = Counter()
    totals = {"actual": 0.0, "selected": 0.0}
    shares = {key: Counter() for key in totals}
    outcomes = {"agree": Counter(), "disagree": Counter()}
    comparisons = matches = comparable_costs = 0
    for actual, selected, reason, raw, status, outcome, rating, final_route in rows:
        reasons[reason] += 1
        if selected is None:
            continue
        comparisons += 1
        matches += selected == actual
        if selected != actual:
            substitutions[actual, selected] += 1
        if status in TERMINAL and outcome:
            key = "agree" if actual == selected else "disagree"
            label = rating if rating and outcome == "ok" and actual == final_route else outcome
            outcomes[key][label] += 1
        candidates = json.loads(raw)
        if candidates[actual]["cost"] is None:
            continue
        comparable_costs += 1
        for key, route in (("actual", actual), ("selected", selected)):
            row = candidates[route]
            totals[key] += row["cost"]
            shares[key][row["pool"]] += row["share"]
    n = reasons.total()
    return {
        "n": n,
        "comparisons": comparisons,
        "match_share": matches / comparisons if comparisons else None,
        "comparable_costs": comparable_costs,
        "cost": totals,
        "pool_shares": shares,
        "reasons": reasons,
        "explore_capped_share": reasons["explore_capped"] / n if n else None,
        "no_cost_model_share": reasons["no_cost_model"] / n if n else None,
        "substitutions": [
            {"actual": a, "selected": b, "n": count}
            for (a, b), count in substitutions.most_common()
        ],
        "outcomes": outcomes,
    }
