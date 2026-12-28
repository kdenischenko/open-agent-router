"""Job list page: filters, search, sorting, paging and the refresh fragment."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, timedelta
from html import unescape
from pathlib import PureWindowsPath

import pytest
from fastapi.testclient import TestClient

from agent_router import projects
from agent_router import web as web_module
from agent_router.clock import format_local
from agent_router.jobs import JobRequest
from helpers import git, make_empty_git_repo, requires_git
from test_web_dashboard import login
from test_web_jobs import WebRig


@pytest.fixture
def rig(home, config, store, jobstore, clock, tokens) -> WebRig:
    return WebRig(home, config, store, jobstore, clock, tokens)


@pytest.fixture
def web(rig) -> TestClient:
    with TestClient(rig.app, base_url="http://127.0.0.1:8787") as client:
        assert login(client, rig.tokens.admin).status_code == 303
        yield client


def listed(text: str) -> list[str]:
    """Job ids in list order."""
    return re.findall(r'<a href="/jobs/([^"?]+)(?:\?[^"]*)?" class="job-row__title">', text)


def finish(rig: WebRig, job, seconds: int, status: str = "completed"):
    done = replace(job, status=status, finished_at=job.created_at + timedelta(seconds=seconds))
    rig.jobs.update(done)
    return done


def test_status_filter(web, rig) -> None:
    queued = rig.add_job("queued")
    failed = finish(rig, rig.add_job("running"), 5, "failed")

    assert listed(web.get("/jobs?status=failed").text) == [failed.id]
    assert set(listed(web.get("/jobs").text)) == {queued.id, failed.id}


def test_route_filter_matches_chosen_and_awaiting_route(web, rig, config) -> None:
    other = next(route.id for route in config.routes if route.id != "kimi-cli/kimi-for-coding")
    mine = rig.add_job("queued", route=other)
    rig.add_job("queued")

    assert listed(web.get("/jobs", params={"route": other}).text) == [mine.id]


def test_caller_filter(web, rig) -> None:
    mine = rig.add_job("queued", caller="claude-code")
    rig.add_job("queued", caller="opencode")

    assert listed(web.get("/jobs?caller=claude-code").text) == [mine.id]


def test_tier_source_filter_picks_the_jobs_that_need_triage(web, rig) -> None:
    """The list that labels jobs selects them by the source of their tier."""
    triaged = finish(rig, rig.add_job("running", tier_source="needs_triage"), 5)
    callers = rig.add_job("queued", tier_source="caller")
    rig.add_job("queued", tier_source="default")

    text = web.get("/jobs", params={"tier_source": "needs_triage"}).text

    assert listed(text) == [triaged.id]
    assert '<option value="needs_triage" selected>triage</option>' in text
    # the filter stays in the address when a job is opened from the list
    assert f'<a href="/jobs/{triaged.id}?tier_source=needs_triage" class="job-row__title">' in text
    assert listed(web.get("/jobs?tier_source=needs_triage&status=queued").text) == []
    assert listed(web.get("/jobs?tier_source=caller").text) == [callers.id]


def test_filter_form_offers_every_tier_source(web, rig) -> None:
    rig.add_job("queued")

    text = web.get("/jobs").text

    form = re.search(r'<form method="get" action="/jobs".*?</form>', text, re.S)
    assert form is not None, "no filter form"
    assert re.search(r"<label>\s*Tier source\s*<select name=\"tier_source\">", form.group(0))
    for value, label in [
        ("", "any"),
        ("caller", "caller"),
        ("classifier", "vote"),
        ("needs_triage", "triage"),
        ("default", "fallback"),
    ]:
        assert f'<option value="{value}">{label}</option>' in form.group(0)


def test_project_marker_has_full_cwd_and_filter_groups_worktrees(web, rig, monkeypatch) -> None:
    monkeypatch.setattr(web_module, "JOBS_PAGE_SIZE", 1)
    repo = PureWindowsPath(r"C:\repos\Atlas")
    ordinary = rig.add_job(repo_root=repo)
    checkout = repo / ".claude" / "worktrees" / "fix"
    worktree = rig.add_job(repo_root=checkout)
    cwd = checkout / "src"
    worktree.request = replace(worktree.request, cwd=cwd)
    rig.jobs.update(worktree)
    rig.add_job(repo_root=PureWindowsPath(r"C:\repos\Other"))

    first = web.get("/jobs", params={"project": "  aTLAS  "}).text
    second = web.get("/jobs?project=aTLAS&page=2").text

    assert listed(first) == [worktree.id]
    assert (
        f'<a class="job-row__project" href="/jobs?project=Atlas" title="{cwd}">Atlas</a>' in first
    )
    assert '<span class="job-row__worktree">· fix</span>' in first
    assert 'name="project" maxlength="200" value="aTLAS"' in first
    assert 'href="/jobs?project=aTLAS&amp;page=2" rel="next"' in first
    assert "Jobs 1–1 of 2" in first
    assert "Page 1 of 2" in first
    assert listed(second) == [ordinary.id]
    assert 'href="/jobs?project=aTLAS" rel="prev"' in second
    assert "Jobs 2–2 of 2" in second
    assert "Page 2 of 2" in second


@requires_git
@pytest.mark.parametrize("layout", [".claude-backup/worktrees", "../.scratch/wt"])
def test_linked_worktree_uses_repository_project(web, rig, layout, monkeypatch) -> None:
    config = rig.dispatcher.config
    monkeypatch.setattr(
        rig.dispatcher,
        "config",
        replace(config, tasks=replace(config.tasks, allowed_roots=(rig.home.resolve(),))),
    )
    repo = make_empty_git_repo(rig.home / "Atlas")
    checkout = (repo / layout / "fix").resolve()
    checkout.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "--orphan", "-b", "fix", str(checkout))
    job = rig.dispatcher.submit(JobRequest(prompt="inspect sources", cwd=checkout))
    legacy = rig.add_job(repo_root=checkout)
    lookups = []
    lookup = projects.linked_worktree_project

    def track_lookup(root):
        lookups.append(root)
        return lookup(root)

    now = 0
    monkeypatch.setattr(projects, "monotonic", lambda: now)
    monkeypatch.setattr(projects, "linked_worktree_project", track_lookup)

    page = web.get("/jobs?project=Atlas").text
    assert set(listed(page)) == {job.id, legacy.id}
    assert ">Atlas</a>" in page
    assert '<span class="job-row__worktree">· fix</span>' in page
    assert listed(web.get("/jobs?project=fix").text) == []
    assert lookups == [checkout]

    git(repo, "worktree", "remove", str(checkout))
    assert set(listed(web.get("/jobs?project=Atlas").text)) == {job.id, legacy.id}
    now += 60
    assert listed(web.get("/jobs?project=Atlas").text) == [job.id]
    assert listed(web.get("/jobs?project=Atlas").text) == [job.id]
    assert lookups == [checkout, checkout]


def test_search_by_id_and_prompt_text(web, rig) -> None:
    first = rig.add_job("queued", prompt="Refactor the Parser module")
    second = rig.add_job("queued", prompt="write docs")

    assert listed(web.get("/jobs?q=parser").text) == [first.id]
    assert listed(web.get("/jobs", params={"q": second.id}).text) == [second.id]


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        (" \tRefactor\r\n the\u00a0parser  ", "Refactor the parser"),
        ("x" * 121, "x" * 119 + "…"),
        ("x" * 120, "x" * 120),
        ("Short prompt", "Short prompt"),
        ("", ""),
        (" \t\n", ""),
    ],
)
def test_prompt_preview(prompt, expected) -> None:
    assert web_module._prompt_preview(prompt) == expected


@pytest.mark.parametrize(
    ("prompt", "preview"),
    [(" \tReview\n <parser> ", "Review &lt;parser&gt;"), ("", ""), (" \t\n", "")],
)
def test_row_links_project_and_preview_and_names_actions(web, rig, prompt, preview) -> None:
    job = rig.add_job(
        "awaiting_approval", prompt=prompt, repo_root=PureWindowsPath(r"C:\repos\Atlas Tools")
    )
    rig.add_job(repo_root=PureWindowsPath(r"C:\repos\Other"))

    text = web.get("/fragments/jobs").text

    assert 'class="job-row" data-status="awaiting_approval"' in text
    assert ">Awaiting approval</span>" in text
    assert listed(text).count(job.id) == 1
    chip = re.search(r'<a class="job-row__project" href="([^"]+)"[^>]*>Atlas Tools</a>', text)
    assert chip is not None
    assert chip[1] == "/jobs?project=Atlas+Tools"
    title = f'<a href="/jobs/{job.id}" class="job-row__title">{preview or job.id}</a>'
    assert text.index(title) >= chip.end()
    assert listed(web.get(chip[1]).text) == [job.id]
    assert f"<dd><code>{job.id}</code></dd>" in text
    for action in ("Approve", "Deny", "Cancel"):
        assert f'aria-label="{action} job {job.id} in Atlas Tools"' in text


def test_search_treats_like_wildcards_literally(web, rig) -> None:
    rig.add_job("queued", prompt="plain prompt")

    text = web.get("/jobs?q=%25").text

    assert listed(text) == []
    assert "No jobs match these filters" in text


@pytest.mark.parametrize(
    ("sort", "order"),
    [("newest", [2, 1, 0]), ("oldest", [0, 1, 2]), ("duration", [1, 0, 2])],
)
def test_sorting(web, rig, sort, order) -> None:
    jobs = [
        finish(rig, rig.add_job("running"), 30),
        finish(rig, rig.add_job("running"), 90),
        rig.add_job("queued"),
    ]

    assert listed(web.get(f"/jobs?sort={sort}").text) == [jobs[i].id for i in order]


def test_paging_keeps_filters_in_links(web, rig, monkeypatch) -> None:
    monkeypatch.setattr(web_module, "JOBS_PAGE_SIZE", 2)
    jobs = [rig.add_job("queued", caller="claude-code") for _ in range(5)]

    first = web.get("/jobs?caller=claude-code").text
    second = web.get("/jobs?caller=claude-code&page=2").text
    last = web.get("/jobs?caller=claude-code&page=99").text

    assert listed(first) == [jobs[4].id, jobs[3].id]
    assert 'href="/jobs?caller=claude-code&amp;page=2" rel="next"' in first
    assert "Page 1 of 3" in first
    assert listed(second) == [jobs[2].id, jobs[1].id]
    assert 'href="/jobs?caller=claude-code" rel="prev"' in second
    assert listed(last) == [jobs[0].id]
    assert "Page 3 of 3" in last
    assert "Jobs 5–5 of 5" in last


def test_row_links_keep_validated_filters_and_page(web, rig, monkeypatch) -> None:
    monkeypatch.setattr(web_module, "JOBS_PAGE_SIZE", 1)
    jobs = [
        rig.add_job(
            "queued",
            caller="claude-code",
            prompt="needle in the prompt",
            repo_root=PureWindowsPath(r"C:\repos\Atlas"),
        )
        for _ in range(2)
    ]
    filters = {
        "status": "queued",
        "route": "kimi-cli/kimi-for-coding",
        "caller": "claude-code",
        "project": "Atlas",
        "q": "needle",
        "sort": "oldest",
    }

    first = web.get("/jobs", params=filters).text
    second = web.get("/jobs", params=filters | {"page": "2"}).text

    query = (
        "status=queued&amp;route=kimi-cli%2Fkimi-for-coding&amp;caller=claude-code"
        "&amp;project=Atlas&amp;q=needle&amp;sort=oldest"
    )
    assert f'<a href="/jobs/{jobs[0].id}?{query}" class="job-row__title">' in first
    assert f'<a href="/jobs/{jobs[1].id}?{query}&amp;page=2" class="job-row__title">' in second


@pytest.mark.parametrize(
    "query",
    [
        "status=nope",
        "route=missing/route",
        "tier_source=nope",
        "sort=sideways",
        "page=abc",
        "page=-1",
        "page=" + "9" * 5000,
        "q=" + "x" * 201,
        "project=%20",
        "project=" + "x" * 201,
    ],
)
def test_unknown_values_are_ignored(web, rig, query) -> None:
    job = rig.add_job("queued")

    response = web.get("/jobs?" + query)

    assert response.status_code == 200
    assert listed(response.text) == [job.id]


def test_empty_filtered_result_links_to_clear_filters(web, rig) -> None:
    rig.add_job("queued")

    text = web.get("/jobs?status=failed").text

    assert re.search(
        r'<p class="empty">No jobs match these filters\. <a href="/jobs">Clear filters</a>', text
    )


def test_filter_form_keeps_current_values(web, rig) -> None:
    rig.add_job("queued")

    text = web.get("/jobs?status=failed&q=a%22b&sort=oldest").text

    assert '<form method="get" action="/jobs"' in text
    assert '<option value="failed" selected>Failed</option>' in text
    assert '<option value="oldest" selected>Oldest first</option>' in text
    assert 'value="a&#34;b"' in text or 'value="a&quot;b"' in text


def test_sort_option_labels_keep_submitted_values(web, rig) -> None:
    rig.add_job("queued")

    text = web.get("/jobs").text

    for value, label in [
        ("newest", "Newest first"),
        ("oldest", "Oldest first"),
        ("duration", "Longest completed"),
    ]:
        assert re.search(rf'<option value="{value}"[^>]*>{label}</option>', text)


def test_search_hint_describes_full_id_and_prompt_fragment(web, rig) -> None:
    rig.add_job("queued")

    text = web.get("/jobs").text

    assert 'placeholder="full job id or prompt fragment"' in text


def test_fragment_honours_the_query_string(web, rig) -> None:
    queued = rig.add_job("queued")
    finish(rig, rig.add_job("running"), 5, "failed")

    text = web.get("/fragments/jobs?status=queued").text

    assert 'id="jobs"' in text
    assert listed(text) == [queued.id]
    assert '<form method="get"' not in text


def test_rows_show_status_badge_text_and_finished_duration(web, rig) -> None:
    rig.add_job("queued")
    finish(rig, rig.add_job("running"), 5, "failed")

    text = web.get("/jobs").text

    assert '<span class="status-badge status-badge--failed">Failed</span>' in text
    assert '<span class="status-badge status-badge--queued">Queued</span>' in text
    assert re.findall(
        r'<span class="job-row__duration"><span class="visually-hidden">Took: </span>(.*?)</span>',
        text,
    ) == ["5 s"]


def test_row_shows_labeled_facts_and_full_routing_reason(web, rig) -> None:
    reason = 'ahead of pace by 3 pp; pool "primary" first by preference & capacity'
    job = rig.add_job("queued", caller="claude-code", reason=reason)

    text = web.get("/jobs").text

    facts = re.search(r'<dl class="job-row__facts">(.*?)</dl>', text, re.S)
    assert facts is not None
    created = format_local(job.created_at, tz=UTC)
    assert re.findall(r"<div[^>]*><dt[^>]*>(.*?)</dt><dd>(.*?)</dd></div>", facts[1]) == [
        ("Route", "<code>kimi-cli/kimi-for-coding</code>"),
        ("Caller", "claude-code"),
        (
            "Created",
            f'<time datetime="{job.created_at.isoformat()}">{created}</time>',
        ),
        ("Job ID", f"<code>{job.id}</code>"),
    ]
    tooltip = re.search(r'<span class="job-row__reason" title="([^"]*)">', text)
    assert tooltip is not None
    assert unescape(tooltip[1]) == reason


def test_every_status_has_a_badge_kind() -> None:
    from agent_router.jobs import STATUSES

    assert set(web_module.STATUS_KIND) == set(STATUSES)
