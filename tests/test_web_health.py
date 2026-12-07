from __future__ import annotations

import re
from dataclasses import replace
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from agent_router.health import HealthCheck
from agent_router.jobs import Vote
from helpers import BASE_URL
from test_web_jobs import WebRig


def make_rig(home, config, store, jobstore, clock, tokens, kind="systemone") -> WebRig:
    config = replace(config, classifier=replace(config.classifier, kind=kind))
    return WebRig(home, config, store, jobstore, clock, tokens)


def page(rig: WebRig, *paths: str) -> str | list[str]:
    """Bodies of the pages, fetched in one logged-in session."""
    with TestClient(rig.app, base_url=BASE_URL) as client:
        assert client.post("/login", data={"token": rig.tokens.admin}).status_code == 200
        bodies = []
        for path in paths or ("/jobs",):
            response = client.get(path)
            assert response.status_code == 200
            bodies.append(response.text)
        return bodies if len(bodies) > 1 else bodies[0]


def check(rig: WebRig, id: str, status: str, reason: str, minutes_ago=None, last_ok=None):
    since = None if minutes_ago is None else rig.clock.now() - timedelta(minutes=minutes_ago)
    return HealthCheck(id, status, reason, since, last_ok, {})


def publish(rig: WebRig, *checks: HealthCheck) -> None:
    rig.app.state.gateway.last_health = list(checks)


def seed_votes(rig: WebRig, errors: dict[str | None, int], *, model="tev1", at=None) -> None:
    """Add live votes for one classifier: error kind (None for a good answer) -> count."""
    at = at or rig.clock.now() - timedelta(hours=1)
    number = 0
    for error, count in errors.items():
        for _ in range(count):
            number += 1
            job = rig.add_job()
            vote = Vote("systemone", model, None if error else "cheap", None, 10, error)
            rig.jobs.add_vote(job.id, vote, at)


def test_header_shows_quiet_all_ok_link(home, config, store, jobstore, clock, tokens) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    publish(rig, check(rig, "queue", "ok", "no queued jobs"))

    text = page(rig)

    link = re.search(r'<a [^>]*class="[^"]*health-link[^"]*"[^>]*>(.*?)</a>', text, re.S)
    assert link is not None
    assert 'href="/api/v1/health"' in link.group(0)
    assert "all ok" in link.group(1)
    assert "status-badge" not in link.group(0)
    assert "health-banner" not in text


def test_header_has_no_health_link_without_session(client) -> None:
    assert "health-link" not in client.get("/login").text


@pytest.mark.parametrize(
    ("checks", "label", "kind"),
    [
        ([("fail", "a")], "Health: 1 fail", "danger"),
        ([("warn", "a")], "Health: 1 warn", "warn"),
        ([("fail", "a"), ("warn", "b"), ("warn", "c")], "Health: 1 fail · 2 warn", "danger"),
    ],
)
def test_header_badge_counts_problems_and_takes_worst_colour(
    checks, label, kind, home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    publish(rig, *[check(rig, f"usage:{name}", status, "r", 5) for status, name in checks])

    text = page(rig, "/settings")

    link = re.search(r'<a [^>]*class="[^"]*health-link[^"]*"[^>]*>(.*?)</a>', text, re.S)
    assert link is not None
    assert label in " ".join(link.group(1).split())
    assert f"status-badge--{kind}" in link.group(0)
    assert 'href="/api/v1/health"' in link.group(0)


def test_banner_on_fail_is_open_alert_with_worst_check_in_summary(
    home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    publish(
        rig,
        check(rig, "usage:kimi-code", "warn", "usage is stale", 10),
        check(rig, "classifier:systemone", "fail", "all 42 votes failed", 120),
        check(rig, "sink:webhook:0", "warn", "last delivery failed", 30),
    )

    text = page(rig, "/")

    banner = re.search(
        r'<details [^>]*class="[^"]*health-banner[^"]*"[^>]*>(.*?)</details>', text, re.S
    )
    assert banner is not None
    opening = banner.group(0).split(">", 1)[0]
    assert "flash--danger" in opening
    assert "open" in opening.split()
    assert 'role="alert"' in opening
    summary = " ".join(re.search(r"<summary.*?</summary>", banner.group(0), re.S).group(0).split())
    assert "classifier:systemone" in summary
    assert "all 42 votes failed" in summary
    assert "(+2 more)" in summary


def test_banner_on_warn_only_is_not_an_alert(home, config, store, jobstore, clock, tokens) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    publish(rig, check(rig, "queue", "warn", "oldest job waits", 40))

    text = page(rig)

    opening = re.search(r'<details [^>]*class="[^"]*health-banner[^"]*"[^>]*>', text).group(0)
    assert "flash--warn" in opening
    assert "role=" not in opening
    assert "more)" not in text


def test_banner_table_orders_fail_before_warn_then_by_since(
    home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    publish(
        rig,
        check(rig, "usage:late-warn", "warn", "r", 5),
        check(rig, "usage:early-warn", "warn", "r", 50),
        check(rig, "sink:webhook:0", "fail", "r", 20),
        check(rig, "queue", "ok", "no queued jobs"),
    )

    text = page(rig)

    ids = re.findall(r"<td[^>]*>\s*<code>([^<]+)</code>", text)
    assert ids[:3] == ["sink:webhook:0", "usage:early-warn", "usage:late-warn"]
    assert "queue" not in ids


def test_banner_table_shows_since_with_age_and_last_ok(
    home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    publish(
        rig,
        check(rig, "classifier:a", "fail", "r", 90, last_ok=clock.now() - timedelta(days=9)),
        check(rig, "classifier:b", "fail", "r", 90, last_ok=None),
    )

    text = " ".join(page(rig).split())

    assert "1 h 30 min" in text  # age of since
    assert "never" in text
    assert "<th" in text and "Last ok" in text and "Since" in text


def test_banner_is_on_every_page_but_not_in_fragments(
    home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    publish(rig, check(rig, "queue", "warn", "oldest job waits", 40))

    *full, fragment = page(rig, "/", "/jobs", "/settings", "/calibrate", "/fragments/jobs")
    assert all("health-banner" in body for body in full)
    assert "health-banner" not in fragment


def test_page_computes_health_when_monitor_has_no_result(
    home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    seed_votes(rig, {"timeout": 12})
    assert rig.app.state.gateway.last_health is None

    text = page(rig)

    assert "health-banner" in text
    assert "classifier:systemone" in text


def test_page_survives_failing_health_collection(
    monkeypatch, home, config, store, jobstore, clock, tokens
) -> None:
    from agent_router import api as api_module

    rig = make_rig(home, config, store, jobstore, clock, tokens)

    def broken(gateway):
        raise RuntimeError("boom")

    monkeypatch.setattr(api_module, "collect_health", broken)

    text = page(rig)

    assert "<h1>Jobs</h1>" in text
    assert "health-banner" not in text


def test_classifier_line_when_healthy_shows_window_and_last_ok(
    home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    seed_votes(rig, {None: 40, "timeout": 2}, at=clock.now() - timedelta(minutes=2))

    text = " ".join(page(rig).split())

    assert "24 h: 40 ok / 2 errors (4.8%)" in text
    assert "last ok 2 min ago" in text
    assert "classifier-panel" not in text


def test_classifier_panel_on_failure_shows_bar_legend_and_last_successful_vote(
    home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    seed_votes(rig, {"timeout": 41, "unavailable": 1})
    seed_votes(rig, {None: 1}, at=clock.now() - timedelta(days=9))

    text = page(rig)

    panel = re.search(
        r'<div class="panel classifier-panel".*?</div>\s*</div>|'
        r'<section class="panel classifier-panel".*?</section>',
        text,
        re.S,
    )
    assert panel is not None
    flat = " ".join(re.sub(r"<[^>]+>", " ", panel.group(0)).split())
    assert "Classifier tev1" in flat
    assert "timeout 41, unavailable 1" in flat
    assert "24 h: 42 votes, 100% failed" in flat
    assert "last successful vote:" in flat and "9 d ago" in flat
    image = re.search(r'<[^>]+role="img"[^>]*>', panel.group(0))
    assert image is not None
    assert "timeout 41" in image.group(0) and "aria-label" in image.group(0)
    assert "never" not in flat


def test_classifier_panel_says_never_without_a_successful_vote(
    home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    seed_votes(rig, {"timeout": 10})

    text = " ".join(re.sub(r"<[^>]+>", " ", page(rig)).split())

    assert "last successful vote: never" in text


def test_classifier_without_votes_in_window(home, config, store, jobstore, clock, tokens) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    seed_votes(rig, {None: 3}, at=clock.now() - timedelta(days=3))

    text = page(rig)

    assert "no votes in the last 24 h" in text
    assert 'role="img"' not in text


@pytest.mark.parametrize("path", ["/jobs", "/fragments/jobs"])
def test_classifier_health_is_in_the_refreshed_fragment(
    path, home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    seed_votes(rig, {"timeout": 10})

    assert "classifier-panel" in page(rig, path)


def test_classifier_health_is_hidden_when_classifier_is_disabled(
    home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens, kind="none")
    seed_votes(rig, {"timeout": 10})

    assert "classifier-panel" not in page(rig)


def test_banner_shows_a_problem_with_unknown_start(
    home, config, store, jobstore, clock, tokens
) -> None:
    rig = make_rig(home, config, store, jobstore, clock, tokens)
    publish(
        rig,
        check(rig, "usage:unknown-start", "warn", "r"),
        check(rig, "usage:known-start", "warn", "r", 5),
    )

    text = page(rig, "/")

    ids = re.findall(r"<td[^>]*>\s*<code>([^<]+)</code>", text)
    assert ids[:2] == ["usage:known-start", "usage:unknown-start"]
    assert "<td>—</td>" in text
