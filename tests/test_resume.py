"""Follow-up jobs that resume the harness session of an earlier attempt."""

from __future__ import annotations

import concurrent.futures
import threading
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from agent_router.adapters import RunOutcome
from agent_router.adapters.kimi import KimiAdapter
from agent_router.api import job_json
from agent_router.jobs import Job, RequestRejected
from agent_router.policy import PoolBlock
from agent_router.registry import HarnessSpec, load_harness
from agent_router.runner import Invocation
from helpers import requires_git
from test_dispatcher import ROUTES, ImmediateExecutor, Rig, ScriptAdapter, Step, new_file


@pytest.fixture
def make_rig(tmp_path, home, store, jobstore, clock, register_harness):
    register_harness("fake", HarnessSpec("fake", ScriptAdapter(), ("fake",), "journal"))
    register_harness("fake2", HarnessSpec("fake2", ScriptAdapter(), ("fake2",), "journal"))
    rigs = []

    def build():
        rig = Rig(tmp_path, home, store, jobstore, clock, ImmediateExecutor(), ROUTES)
        rigs.append(rig)
        return rig

    yield build
    for rig in rigs:
        rig.close()


class SessionAdapter(ScriptAdapter):
    name = "session-fake"
    supports_resume = True

    def build(self, text, mode, model, exe, prompt_file, *, resume_session=None) -> Invocation:
        argv = [str(exe.path), mode, model]
        if resume_session is not None:
            argv += ["--resume", resume_session]
        return Invocation(tuple(argv))

    def parse(self, stdout: str, stderr: str, exit_code: int | None) -> RunOutcome:
        if stdout.startswith("ok:"):
            text, marker, session_id = stdout[3:].partition("@")
            return RunOutcome("ok", text=text, session_id=session_id if marker else None)
        return super().parse(stdout, stderr, exit_code)


def use_sessions(rig) -> None:
    rig.dispatcher.harnesses["fake"] = HarnessSpec("fake", SessionAdapter(), ("fake",), "journal")


def complete(rig, cwd: Path, output: str = "ok:done@session-1", **fields) -> Job:
    rig.runner.add(Step(output))
    job = rig.submit(cwd, route="a/main", **fields)
    rig.tick(2)
    assert rig.status(job) == "completed"
    return job


def rejection(call, code: str) -> None:
    with pytest.raises(RequestRejected) as caught:
        call()
    assert caught.value.code == code


def test_session_id_survives_restart_and_follow_up_resumes(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)
    assert rig.attempts(original)[0].session_id == "session-1"

    rig.restart()
    use_sessions(rig)
    rig.runner.add(Step("ok:follow-up@session-1"))
    follow = rig.submit(cwd, resume_of=original.id)
    rig.tick(2)

    assert rig.status(follow) == "completed"
    assert follow.request.route == "a/main"
    assert rig.runner.calls[-1].inv.argv[-2:] == ("--resume", "session-1")
    [attempt] = rig.attempts(follow)
    assert attempt.session_id == "session-1"
    assert attempt.result is not None and attempt.result.resumed
    result = job_json(rig.job(follow), [attempt])
    assert result["resume_of"] == original.id
    assert result["resumed"] is True
    assert result["attempts"][0]["session_id"] == "session-1"
    assert result["attempts"][0]["resumed"] is True


def resume_output(name: str) -> str:
    # Codex and Kimi events are sanitized live captures.
    captured = {
        "codex": (
            '{"type":"thread.started","thread_id":"session-1"}\n'
            '{"type":"turn.started"}\n'
            '{"type":"item.completed","item":{"id":"item_0","type":"agent_message",'
            '"text":"PELICAN-741"}}\n'
            '{"type":"turn.completed","usage":{"input_tokens":48481,'
            '"cached_input_tokens":21871,"cache_write_input_tokens":0,"output_tokens":14,'
            '"reasoning_output_tokens":0}}'
        ),
        "kimi": (
            '{"role":"meta","type":"system.version","version":"2.10.0"}\n'
            '{"role":"assistant","content":"PELICAN-741"}\n'
            '{"role":"meta","type":"session.resume_hint","session_id":"session-1",'
            '"command":"kimi -r session-1",'
            '"content":"To resume this session: kimi -r session-1"}'
        ),
    }
    return captured[name]


@pytest.mark.parametrize(
    ("name", "option"),
    [
        ("codex", "resume"),
        ("kimi", "--session"),
    ],
)
def test_resume_adapters_build_and_parse_output(make_rig, name: str, option: str) -> None:
    rig = make_rig()
    adapter = KimiAdapter(rig.home / "kimi-home") if name == "kimi" else load_harness(name).adapter
    rig.dispatcher.harnesses["fake"] = HarnessSpec("fake", adapter, ("fake",), "journal")
    cwd = rig.plain()
    output = resume_output(name)
    original = complete(rig, cwd, output)

    rig.runner.add(Step(output))
    follow = rig.submit(cwd, resume_of=original.id)
    rig.tick(2)

    assert rig.status(follow) == "completed"
    argv = rig.runner.calls[-1].inv.argv
    assert argv[argv.index(option) + 1] == "session-1"
    [attempt] = rig.attempts(follow)
    assert attempt.session_id == "session-1"
    assert attempt.result is not None and attempt.result.resumed
    assert rig.job(follow).text == "PELICAN-741"


def kimi_rig(make_rig) -> tuple[Rig, KimiAdapter, Path, Job]:
    """A rig whose route runs the Kimi Code adapter, and its job on a completed session."""
    rig = make_rig()
    adapter = KimiAdapter(rig.home / "kimi-home")
    rig.dispatcher.harnesses["fake"] = HarnessSpec("fake", adapter, ("fake",), "journal")
    cwd = rig.plain()
    original = complete(rig, cwd, resume_output("kimi"))
    return rig, adapter, cwd, original


@pytest.mark.parametrize(
    ("step", "code"),
    [
        (Step(resume_output("kimi")), None),
        (
            Step('{"role":"meta","type":"error","content":"session is gone"}', exit_code=1),
            "resume_unavailable",
        ),
        (Step(raises=RuntimeError("harness did not start")), "executor_error"),
    ],
    ids=["parsed", "no-session-id", "runner-failure"],
)
def test_ended_resume_attempt_leaves_no_usage_offsets_behind(
    make_rig, step: Step, code: str | None
) -> None:
    rig, adapter, cwd, original = kimi_rig(make_rig)

    rig.runner.add(step)
    follow = rig.submit(cwd, resume_of=original.id)
    rig.tick(3)

    done = rig.job(follow)
    assert (done.status, done.error_code) == ("completed" if code is None else "failed", code)
    assert rig.runner.calls[-1].inv.argv[-2:] == ("--session", "session-1")
    assert adapter._usage_offsets == {}


def test_cancelled_resume_leaves_no_usage_offsets_behind(make_rig) -> None:
    rig, adapter, cwd, original = kimi_rig(make_rig)
    release = threading.Event()

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        rig.dispatcher.executor = executor
        step = Step(resume_output("kimi"), release=release)
        rig.runner.add(step)
        follow = rig.submit(cwd, resume_of=original.id)
        try:
            rig.tick()
            assert step.started.wait(30)
            assert adapter._usage_offsets == {"session-1": {}}  # the mark of the running attempt
            rig.dispatcher.cancel(follow.id)
            release.set()
            active = rig.dispatcher._active[follow.id]
            assert active.future is not None
            active.future.result(timeout=30)
            rig.tick()
        finally:
            release.set()

    done = rig.job(follow)
    assert (done.status, done.error_code) == ("cancelled", None)
    assert rig.attempts(follow)[0].outcome == "cancelled"
    assert adapter._usage_offsets == {}


def test_resume_rejects_unknown_and_unfinished_jobs_before_queueing(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    queued = rig.submit(cwd, route="a/main")

    rejection(lambda: rig.submit(cwd, resume_of="j_missing"), "bad_resume_of")
    rejection(lambda: rig.submit(cwd, resume_of=queued.id), "bad_resume_of")
    assert len(rig.jobs.list(limit=10)) == 1


def test_resume_rejects_a_completed_job_without_a_session(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd, "ok:done")

    rejection(lambda: rig.submit(cwd, resume_of=original.id), "bad_resume_of")


def test_resume_requires_the_same_caller_directory_and_route(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)

    rejection(lambda: rig.submit(cwd, caller="agent-a", resume_of=original.id), "bad_resume_of")
    rejection(lambda: rig.submit(rig.plain("other"), resume_of=original.id), "bad_resume_of")
    rejection(lambda: rig.submit(cwd, route="b/main", resume_of=original.id), "bad_resume_of")
    assert len(rig.jobs.list(limit=10)) == 1


def test_resume_target_whose_route_left_the_config_is_an_unknown_route(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)  # runs on a/main
    kept = tuple(item for item in rig.config.routes if item.id != "a/main")
    rig.config = replace(rig.config, routes=kept)
    rig.dispatcher.config = rig.config

    rejection(lambda: rig.submit(cwd, resume_of=original.id), "bad_route")
    assert len(rig.jobs.list(limit=10)) == 1


def test_resume_on_an_unsupported_harness_finishes_without_launching(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)
    rig.dispatcher.harnesses["fake"] = HarnessSpec("fake", ScriptAdapter(), ("fake",), "journal")

    follow = rig.submit(cwd, resume_of=original.id)
    rig.tick()

    done = rig.job(follow)
    assert (done.status, done.error_code) == ("failed", "resume_unavailable")
    assert done.error_message == "harness on route a/main does not support one-shot resume"
    assert rig.attempts(follow) == []
    assert len(rig.runner.calls) == 1
    assert len(rig.jobs.list(limit=10)) == 2


def test_follow_ups_of_one_session_run_one_at_a_time(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)
    release = threading.Event()
    first_step = Step("ok:first@session-1", release=release)
    second_step = Step("ok:second@session-1")
    rig.runner.add(first_step, second_step)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        rig.dispatcher.executor = executor
        first = rig.submit(cwd, resume_of=original.id)
        second = rig.submit(cwd, resume_of=original.id)
        try:
            rig.tick()
            assert first_step.started.wait(30)
            assert rig.status(first) == "running"
            assert rig.status(second) == "queued"
            assert len(rig.runner.calls) == 2

            rig.tick()
            assert not second_step.started.is_set()
            active = rig.dispatcher._active[first.id]
            assert active.future is not None
            release.set()
            active.future.result(timeout=30)
            rig.tick()
            assert second_step.started.wait(30)
            second_active = rig.dispatcher._active[second.id]
            assert second_active.future is not None
            second_active.future.result(timeout=30)
            rig.tick()
        finally:
            release.set()

    assert rig.status(first) == "completed"
    assert rig.status(second) == "completed"
    assert [call.inv.argv[-2:] for call in rig.runner.calls[1:]] == [
        ("--resume", "session-1"),
        ("--resume", "session-1"),
    ]


def test_failed_resume_is_terminal_and_does_not_start_another_attempt(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)
    before = rig.job(original)

    rig.runner.add(Step("error:session is gone", exit_code=1))
    follow = rig.submit(cwd, resume_of=original.id)
    rig.tick(3)

    failed = rig.job(follow)
    assert failed.status == "failed"
    assert failed.error_code == "resume_unavailable"
    assert failed.error_message == "session is gone"
    assert len(rig.attempts(follow)) == 1
    assert len(rig.runner.calls) == 2
    assert rig.job(original) == before


def test_a_fresh_session_id_is_not_accepted_as_a_resume(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)

    rig.runner.add(Step("ok:fresh@another-session"))
    follow = rig.submit(cwd, resume_of=original.id)
    rig.tick(3)

    failed = rig.job(follow)
    assert failed.status == "failed"
    assert failed.error_code == "resume_unavailable"
    assert "did not confirm" in (failed.error_message or "")
    assert len(rig.runner.calls) == 2


def test_parse_failure_of_a_resumed_attempt_is_an_executor_error(make_rig) -> None:
    # the harness could not report its result: an executor fault as on any other job, which says
    # nothing about the session, so it is not a failed resume
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)

    rig.runner.add(Step("crash"))
    follow = rig.submit(cwd, resume_of=original.id)
    rig.tick(3)

    done = rig.job(follow)
    assert (done.status, done.error_code) == ("failed", "executor_error")
    assert (done.error_message or "").startswith("attempt failed: ValueError")
    assert len(rig.attempts(follow)) == 1
    assert len(rig.runner.calls) == 2


@pytest.mark.parametrize(
    ("step", "code"),
    [
        (Step("limit"), "no_route"),
        (Step("", exit_code=None, timed_out=True), "timeout"),
        (Step("rejected", exit_code=1), "content_rejected"),
    ],
    ids=["limit", "timeout", "content-rejected"],
)
def test_resume_keeps_non_resume_failure_outcomes(make_rig, step: Step, code: str) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)

    rig.runner.add(step)
    follow = rig.submit(cwd, resume_of=original.id)
    rig.tick(3)

    done = rig.job(follow)
    assert (done.status, done.error_code) == ("failed", code)
    assert len(rig.attempts(follow)) == 1


@requires_git
@pytest.mark.parametrize(
    ("step", "code"),
    [
        (Step("limit", action=new_file()), "limit"),
        (Step("", exit_code=None, timed_out=True, action=new_file()), "timeout"),
        (Step("rejected", exit_code=1, action=new_file()), "executor_error"),
        (Step("crash", action=new_file()), "executor_error"),
    ],
    ids=["limit", "timeout", "content-rejected", "parse-failure"],
)
def test_changed_resume_attempt_keeps_emergency_outcome(make_rig, step: Step, code: str) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.repo()
    original = complete(rig, cwd)

    rig.runner.add(step)
    follow = rig.submit(cwd, "write", resume_of=original.id)
    rig.tick(3)

    done = rig.job(follow)
    assert (done.status, done.error_code) == ("partial", code)
    assert done.changed_files == ("новый файл.txt",)  # non-ascii on purpose
    assert len(rig.attempts(follow)) == 1


def test_resume_with_blocked_original_pool_has_no_route(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)
    rig.jobs.add_block(
        PoolBlock("pool-a", rig.clock.now() + timedelta(hours=1), "test"),
        None,
    )

    follow = rig.submit(cwd, resume_of=original.id)
    rig.tick()

    done = rig.job(follow)
    assert (done.status, done.error_code) == ("failed", "no_route")
    assert "pool closed until" in (done.error_message or "")
    assert rig.attempts(follow) == []


def test_resume_with_denied_original_route_is_declined(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    routes = tuple(replace(route, confirm=route.id == "a/main") for route in rig.config.routes)
    rig.config = replace(rig.config, routes=routes)
    rig.dispatcher.config = rig.config
    cwd = rig.plain()
    rig.runner.add(Step("ok:done@session-1"))
    original = rig.submit(cwd, route="a/main")
    rig.tick()
    rig.dispatcher.approve(original.id)
    rig.tick(2)
    assert rig.status(original) == "completed"

    follow = rig.submit(cwd, resume_of=original.id)
    rig.tick()
    assert rig.status(follow) == "awaiting_approval"
    rig.dispatcher.deny(follow.id)
    rig.tick()

    done = rig.job(follow)
    assert (done.status, done.error_code) == ("declined", None)
    assert rig.attempts(follow) == []


def test_resume_of_is_part_of_request_id_matching(make_rig) -> None:
    rig = make_rig()
    use_sessions(rig)
    cwd = rig.plain()
    original = complete(rig, cwd)

    follow = rig.submit(cwd, resume_of=original.id, request_id="follow-1")
    replay = rig.submit(cwd, resume_of=original.id, request_id="follow-1")

    assert replay.id == follow.id
    rejection(lambda: rig.submit(cwd, resume_of=None, request_id="follow-1"), "request_id_conflict")
    assert len(rig.jobs.list(limit=10)) == 2
