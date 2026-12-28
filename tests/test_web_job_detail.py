"""Job page redesign: header with status badge, totals, attempt timeline and copy buttons."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, timedelta

import pytest
from fastapi.testclient import TestClient

from agent_router.clock import format_age, format_local
from agent_router.jobs import Attempt
from helpers import BASE_URL
from test_web_jobs import WebRig, csrf_from


@pytest.fixture
def rig(home, config, store, jobstore, clock, tokens) -> WebRig:
    return WebRig(home, config, store, jobstore, clock, tokens)


@pytest.fixture
def web(rig) -> TestClient:
    with TestClient(rig.app, base_url=BASE_URL) as client:
        response = client.post("/login", data={"token": rig.tokens.admin})
        assert response.status_code == 200
        yield client


def job_page(web, job) -> str:
    response = web.get(f"/jobs/{job.id}")
    assert response.status_code == 200
    return response.text


def status_badge(text: str, kind: str, status: str) -> re.Match[str] | None:
    return re.search(
        r'<span\b(?=[^>]*class="status-badge status-badge--'
        + kind
        + r'")[^>]*>\s*'
        + re.escape(status)
        + r"\s*</span>",
        text,
    )


def add_attempt(rig: WebRig, job, n: int, **fields) -> None:
    # WebRig.add_attempt hardcodes n=1; numbered attempts go straight to the store
    rig.jobs.add_attempt(
        Attempt(
            job_id=job.id,
            n=n,
            route="kimi-cli/kimi-for-coding",
            pool="kimi-code",
            started_at=rig.clock.now(),
            finished_at=rig.clock.now(),
            outcome="ok",
            **fields,
        )
    )


# --- missing job ------------------------------------------------------------------------------


def test_missing_job_renders_page_with_jobs_nav_and_back_link(web) -> None:
    response = web.get("/jobs/j_does_not_exist")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "<h1>Job not found</h1>" in response.text
    assert "j_does_not_exist" in response.text
    assert '<nav aria-label="Main navigation">' in response.text
    assert re.search(
        r'<a href="/jobs" class="nav-link" aria-current="page">Jobs</a>', response.text
    )
    assert '<p><a href="/jobs">Back to jobs</a></p>' in response.text


def test_missing_job_fragment_stays_plain_text(web) -> None:
    response = web.get("/fragments/jobs/j_does_not_exist")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text == "job not found"


def test_missing_job_api_error_is_unchanged(web, rig) -> None:
    response = web.get(
        "/api/v1/jobs/j_does_not_exist",
        headers={"Authorization": f"Bearer {rig.tokens.client}"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "error": {"code": "not_found", "message": "job not found: j_does_not_exist"}
    }


# --- header and status badge -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("effort", "sent", "reason"),
    [("max", "xhigh", None), ("medium", None, "zcode has no medium reasoning level")],
)
def test_job_page_shows_requested_sent_and_unsent_effort(web, rig, effort, sent, reason) -> None:
    job = rig.add_job("completed")
    job.request = replace(job.request, effort=effort)
    rig.jobs.update(job)
    add_attempt(rig, job, 1, effort_sent=sent, effort_not_sent_reason=reason)

    text = job_page(web, job)

    assert f"Requested effort: {effort}" in text
    assert "<dt>Sent effort</dt>" in text
    assert f"<dd>{sent or '—'}</dd>" in text
    if reason is not None:
        assert reason in text


@pytest.mark.parametrize("fragment", [False, True], ids=["page", "fragment"])
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", "/jobs"),
        (
            "status=queued&route=kimi-cli%2Fkimi-for-coding&caller=claude-code"
            "&project=Atlas&q=needle&sort=duration&page=2",
            "/jobs?status=queued&amp;route=kimi-cli%2Fkimi-for-coding&amp;caller=claude-code"
            "&amp;project=Atlas&amp;q=needle&amp;sort=duration&amp;page=2",
        ),
        ("status=queued&next=//evil&unknown=value&page=2", "/jobs?status=queued&amp;page=2"),
        ("status=bogus&next=//evil&page=abc&sort=sideways", "/jobs"),
    ],
)
def test_back_to_jobs_keeps_only_valid_list_state(web, rig, fragment, query, expected) -> None:
    job = rig.add_job("running")
    path = f"/fragments/jobs/{job.id}" if fragment else f"/jobs/{job.id}"

    response = web.get(path + (f"?{query}" if query else ""))

    assert response.status_code == 200
    assert f'<p><a href="{expected}">Back to jobs</a></p>' in response.text
    assert "All jobs" not in response.text


def test_running_job_has_header_id_badge_and_live_wrapper(web, rig) -> None:
    job = rig.add_job("running", caller="nightly", tier="cheap")

    text = job_page(web, job)

    headers = re.findall(r"<h2[^>]*>(.*?)</h2>", text, re.S)
    assert any(f"<code>{job.id}</code>" in header for header in headers)
    assert status_badge(text, "running", "Running") is not None
    assert re.search(
        r'<div id="job"(?=[^>]*data-job-id="' + job.id + r'")[^>]*data-terminal="false"', text
    )
    header = re.search(r'<header\b(?=[^>]*class="job-header")[^>]*>(.*?)</header>', text, re.S)
    assert header is not None, "no header.job-header"
    assert re.search(r"<li>\s*Caller: nightly\s*</li>", header.group(1))
    assert re.search(r"<li>\s*Tier: cheap \(fallback\)\s*</li>", header.group(1))
    assert f'action="/jobs/{job.id}/rate"' not in text
    assert "job-rating" not in text


@pytest.mark.parametrize("fragment", [False, True], ids=["page", "fragment"])
@pytest.mark.parametrize(
    ("tier", "tier_source", "pending", "expected"),
    [
        ("cheap", "caller", False, "cheap (caller)"),
        ("standard", "classifier", False, "standard (vote)"),
        ("standard", "needs_triage", False, "standard (triage)"),
        ("standard", "default", False, "standard (fallback)"),
        ("standard", "default", True, "standard (awaiting the vote)"),
    ],
)
def test_job_header_names_where_the_tier_came_from(
    web, rig, fragment, tier, tier_source, pending, expected
) -> None:
    job = rig.add_job("running", tier=tier, tier_source=tier_source, tier_pending=pending)

    path = f"/fragments/jobs/{job.id}" if fragment else f"/jobs/{job.id}"
    response = web.get(path)

    assert response.status_code == 200
    header = re.search(
        r'<header\b(?=[^>]*class="job-header")[^>]*>(.*?)</header>', response.text, re.S
    )
    assert header is not None, "no header.job-header"
    assert re.search(r"<li>\s*Tier: " + re.escape(expected) + r"\s*</li>", header.group(1))


def test_isolated_job_shows_branch_worktree_and_base_commit(web, rig) -> None:
    job = rig.add_job(
        "completed",
        worktree_path=rig.home / "worktrees" / "j_web_1",
        worktree_branch="agent-router/j_web_1",
        base_commit="0123456789abcdef",
    )

    text = job_page(web, job)

    assert "Worktree:" in text
    assert str(rig.home / "worktrees" / "j_web_1") in text
    assert "Branch: agent-router/j_web_1" in text
    assert "Base commit: 0123456789abcdef" in text


def test_failed_job_shows_danger_flash_and_badge(web, rig) -> None:
    job = rig.add_job("failed", error_code="harness_error", error_message="harness exploded")

    text = job_page(web, job)

    assert re.search(r'<p\b(?=[^>]*class="flash flash--danger")(?=[^>]*role="alert")[^>]*>', text)
    assert "harness exploded" in text
    assert status_badge(text, "failed", "Failed") is not None


def test_job_page_shows_work_state_provenance_and_requested_inputs(web, rig) -> None:
    job = rig.add_job(
        "completed",
        text="waiting",
        work_state="needs_input",
        work_state_provenance="footer_unverified",
        work_state_inputs=("choose the output directory", "provide the API credential"),
    )

    text = job_page(web, job)

    assert "Work state:" in text
    assert "needs_input" in text
    assert "footer_unverified" in text
    assert "Requested inputs" in text
    assert "choose the output directory" in text
    assert "provide the API credential" in text
    assert status_badge(text, "completed", "Completed") is not None


def test_job_page_shows_no_work_state_for_a_job_that_did_not_complete(web, rig) -> None:
    job = rig.add_job("failed", error_code="executor_error", text="waiting")

    page = job_page(web, job)

    assert "Work state:" not in page
    assert 'id="requested-inputs"' not in page


def test_job_page_escapes_markup_in_requested_inputs(web, rig) -> None:
    # the inputs are model-written strings: markup in them is shown as text and never becomes
    # page markup, in the list and wherever else a template prints them
    job = rig.add_job(
        "completed",
        text="waiting",
        work_state="needs_input",
        work_state_provenance="footer_unverified",
        work_state_inputs=(
            '<script>alert("x")</script>',
            '" onmouseover="alert(1)',
            "<img src=x onerror=alert(1)>",
        ),
    )

    page = job_page(web, job)

    (section,) = re.findall(
        r'<section\b[^>]*id="requested-inputs"[^>]*>(.*?)</section>', page, re.S
    )
    assert section.strip().endswith(
        "<ul>"
        "<li>&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;</li>"
        "<li>&#34; onmouseover=&#34;alert(1)</li>"
        "<li>&lt;img src=x onerror=alert(1)&gt;</li>"
        "</ul>"
    )
    assert 'onmouseover="' not in page
    assert "<script>alert" not in page and "<img src=x" not in page


# --- completed job: totals, timeline, rating ---------------------------------------------------


def totals_block(text: str) -> str:
    found = re.search(r'<dl\b(?=[^>]*class="job-totals")[^>]*>(.*?)</dl>', text, re.S)
    assert found is not None, "no dl.job-totals"
    return found.group(1)


def test_each_totals_pair_is_wrapped_in_its_own_div(web, rig) -> None:
    job = rig.add_job("completed", text="done")
    add_attempt(rig, job, 1, tokens_in=1000, tokens_out=200, cost_usd=0.01)

    text = job_page(web, job)

    pairs = re.findall(
        r"<div>\s*<dt>\s*([^<]+?)\s*</dt>\s*<dd>(.*?)</dd>\s*</div>",
        totals_block(text),
        re.S,
    )
    assert [label for label, _ in pairs] == ["Attempts", "Tokens", "Cost", "Duration"]


def test_totals_show_dashes_when_no_attempt_has_values(web, rig) -> None:
    job = rig.add_job("running")
    add_attempt(rig, job, 1)

    text = job_page(web, job)

    body = totals_block(text)
    assert re.search(r"<dt>\s*Attempts\s*</dt>\s*<dd>\s*1\s*</dd>", body)
    for label in ("Tokens", "Cost", "Duration"):
        assert re.search(r"<dt>\s*" + label + r"\s*</dt>\s*<dd>\s*—\s*</dd>", body), (
            f"no dash for {label}"
        )


def test_duration_falls_back_to_attempt_durations(web, rig) -> None:
    job = rig.add_job("running")
    add_attempt(rig, job, 1, duration_s=30.0)
    add_attempt(rig, job, 2, duration_s=90.0)

    text = job_page(web, job)

    assert format_age(120) in totals_block(text)


def test_attempt_duration_has_unit_and_missing_cost_is_dash(web, rig) -> None:
    job = rig.add_job("completed", text="done")
    add_attempt(rig, job, 1, duration_s=95.0, cost_usd=0.01)
    add_attempt(rig, job, 2, duration_s=30.0)

    text = job_page(web, job)

    timeline = re.search(r'<ol\b(?=[^>]*class="attempt-timeline")[^>]*>(.*?)</ol>', text, re.S)
    assert timeline is not None, "no ol.attempt-timeline"
    items = re.findall(r"<li>(.*?)</li>", timeline.group(1), re.S)
    assert len(items) == 2
    assert re.search(
        r"<dt>\s*Duration\s*</dt>\s*<dd>\s*" + re.escape(format_age(95)) + r"\s*</dd>", items[0]
    )
    assert re.search(r"<dt>\s*Cost\s*</dt>\s*<dd>\s*\$0\.0100\s*</dd>", items[0])
    assert re.search(
        r"<dt>\s*Duration\s*</dt>\s*<dd>\s*" + re.escape(format_age(30)) + r"\s*</dd>", items[1]
    )
    assert re.search(r"<dt>\s*Cost\s*</dt>\s*<dd>\s*—\s*</dd>", items[1])


def test_attempt_timeline_shows_the_observed_model_and_evidence(web, rig) -> None:
    job = rig.add_job("completed", text="done")
    add_attempt(rig, job, 1, observed_model="provider/model-1", model_evidence="reported")

    text = job_page(web, job)

    timeline = re.search(r'<ol\b(?=[^>]*class="attempt-timeline")[^>]*>(.*?)</ol>', text, re.S)
    assert timeline is not None
    assert "<dt>Observed model</dt>" in timeline.group(1)
    assert "provider/model-1 (reported)" in timeline.group(1)


def test_attempts_without_log_tail_say_no_output(web, rig) -> None:
    job = rig.add_job("failed")
    add_attempt(rig, job, 1, log_tail=None)
    add_attempt(rig, job, 2, log_tail="")

    text = job_page(web, job)

    assert "No output." in text
    assert "attempt-1-tail" not in text
    assert "attempt-2-tail" not in text


def test_completed_job_shows_totals_timeline_and_rating(web, rig) -> None:
    created = rig.clock.now() + timedelta(seconds=1)
    job = rig.add_job(
        "completed",
        text="done",
        finished_at=created + timedelta(hours=1, minutes=2, seconds=3),
    )
    add_attempt(rig, job, 1, tokens_in=1000, tokens_out=200, cost_usd=0.01)
    add_attempt(rig, job, 2, tokens_in=500, tokens_out=100, cost_usd=0.0025)

    text = job_page(web, job)

    totals = re.search(r'<dl\b(?=[^>]*class="job-totals")[^>]*>(.*?)</dl>', text, re.S)
    assert totals is not None, "no dl.job-totals"
    assert re.search(r"<dt>\s*Attempts\s*</dt>\s*<dd>\s*2\s*</dd>", totals.group(1))
    tokens = re.search(r"<dt>\s*Tokens\s*</dt>\s*<dd>\s*(.*?)\s*</dd>", totals.group(1), re.S)
    assert tokens is not None and "1500" in tokens.group(1) and "300" in tokens.group(1)
    assert "$0.0125" in totals.group(1)
    assert format_age(3723) in totals.group(1)

    timeline = re.search(r'<ol\b(?=[^>]*class="attempt-timeline")[^>]*>(.*?)</ol>', text, re.S)
    assert timeline is not None, "no ol.attempt-timeline"
    assert timeline.group(1).count("<li") == 2

    assert f'action="/jobs/{job.id}/rate"' in text
    rating = re.search(r'<section\b(?=[^>]*class="panel job-rating")', text)
    assert rating is not None, "no section.panel.job-rating"
    header_end = text.index(f"<code>{job.id}</code>")
    between = text[header_end : rating.start()]
    assert "<section" not in between and "<dl" not in between and "<details" not in between


# --- awaiting approval: actions survive the redesign --------------------------------------------


def test_awaiting_approval_keeps_deadline_and_actions(web, rig) -> None:
    job = rig.add_job("awaiting_approval")

    response = web.get(f"/jobs/{job.id}?status=awaiting_approval&page=2")
    assert response.status_code == 200
    text = response.text

    assert format_local(job.approval_deadline, UTC) in text
    assert f'action="/jobs/{job.id}/approve"' in text
    assert csrf_from(response)
    for action in ("deny", "cancel"):
        link = re.search(
            r'<a\b(?=[^>]*href="/jobs/' + job.id + r"/" + action + r'")'
            r'(?=[^>]*data-confirm-action="' + action + r'")'
            r'(?=[^>]*aria-label="[^"]+")[^>]*>',
            text,
        )
        assert link is not None, f"no {action} link with data-confirm-action and aria-label"


# --- disclosures and copy buttons ---------------------------------------------------------------


def test_prompt_and_text_open_details_and_attempt_tails_closed(web, rig) -> None:
    job = rig.add_job("completed", prompt="the prompt", text="the answer")
    add_attempt(rig, job, 1, log_tail="first tail")
    add_attempt(rig, job, 2, log_tail="second tail")

    text = job_page(web, job)

    for target in ("job-prompt", "job-text"):
        found = re.search(
            r"<details\b(?=[^>]*\bopen\b)[^>]*>(?:(?!</details>).)*"
            r'<pre\b(?=[^>]*class="wrap")(?=[^>]*id="' + target + r'")',
            text,
            re.S,
        )
        assert found is not None, f"no open details with pre.wrap#{target}"
    for n in (1, 2):
        found = re.search(
            r"<details\b(?![^>]*\bopen\b)[^>]*>(?:(?!</details>).)*"
            r'<pre\b(?=[^>]*class="wrap")(?=[^>]*id="attempt-' + str(n) + r'-tail")',
            text,
            re.S,
        )
        assert found is not None, f"no closed details with pre.wrap#attempt-{n}-tail"


def test_copy_buttons_hidden_and_target_existing_unique_ids(web, rig) -> None:
    job = rig.add_job("completed", prompt="the prompt", text="the answer")
    rig.add_attempt(job, log_tail="tail")

    text = job_page(web, job)

    tags = [match.group(0) for match in re.finditer(r"<button\b[^>]*>", text)]
    copy = [tag for tag in tags if "data-copy-target" in tag]
    assert copy, "no copy buttons"
    targets = []
    for tag in copy:
        assert "hidden" in tag, f"copy button without hidden: {tag}"
        target = re.search(r'data-copy-target="([^"]+)"', tag)
        assert target is not None
        targets.append(target.group(1))
        assert text.count(f'id="{target.group(1)}"') == 1, f"no unique id {target.group(1)}"
    assert len(set(targets)) == len(targets), "copy targets repeat"


def test_app_js_sets_up_copy_buttons(client) -> None:
    script = client.get("/static/app.js").text

    assert "setupCopyButtons" in script
    assert "navigator.clipboard" in script


# --- live progress of a running attempt ---------------------------------------------------------


def live_attempt(rig: WebRig, job, tail: str) -> None:
    import time

    from agent_router.progress import AttemptLive

    log_dir = rig.home / "jobs" / job.id / "attempt-1"
    log_dir.mkdir(parents=True)
    (log_dir / "stdout.log").write_text(tail, encoding="utf-8")
    (log_dir / "stderr.log").write_text("", encoding="utf-8")
    rig.dispatcher._live[job.id] = AttemptLive(
        job.id,
        1,
        "kimi-cli/kimi-for-coding",
        rig.clock.now(),
        time.monotonic(),
        rig.home,
        log_dir,
        14400.0,
        600.0,
    )


def test_running_job_shows_the_live_tail(web, rig) -> None:
    job = rig.add_job("running")
    live_attempt(rig, job, "step one\nstep two\n")

    text = job_page(web, job)

    block = re.search(r'<section\b(?=[^>]*id="live-attempt")[^>]*>(.*?)</section>', text, re.S)
    assert block is not None, "no section#live-attempt"
    assert "kimi-cli/kimi-for-coding" in block.group(1)
    assert "step two" in block.group(1)


def test_not_running_job_has_no_live_block(web, rig) -> None:
    queued = rig.add_job("queued")
    done = rig.add_job("completed", text="done")
    live_attempt(rig, done, "old output\n")  # a live record is ignored once the job is done

    assert 'id="live-attempt"' not in job_page(web, queued)
    assert 'id="live-attempt"' not in job_page(web, done)
    assert "old output" not in job_page(web, done)


def test_live_tail_refreshes_with_the_fragment(web, rig) -> None:
    job = rig.add_job("running")
    live_attempt(rig, job, "fragment output\n")

    response = web.get(f"/fragments/jobs/{job.id}")

    assert response.status_code == 200
    assert "fragment output" in response.text


def test_refresh_keeps_closed_disclosures_closed(client) -> None:
    script = client.get("/static/app.js").text
    refresh = script[script.index("async function refresh") : script.index("setInterval(")]

    # prompt and final text render open: a refresh restores what the visitor chose, both ways
    assert "item.open = open[index]" in refresh
