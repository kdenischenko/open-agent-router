"""Graceful gateway drain and replacement process launch."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from agent_router import api as api_module
from agent_router import cli, cli_gateway
from agent_router.api import create_app
from agent_router.client import GatewayUnavailable
from agent_router.registry import HarnessSpec
from helpers import BASE_URL, bearer
from test_dispatcher import ROUTES, ManualExecutor, Rig, ScriptAdapter, Step


@pytest.fixture
def make_rig(tmp_path, home, store, jobstore, clock, register_harness):
    register_harness("fake", HarnessSpec("fake", ScriptAdapter(), ("fake",), "journal"))
    register_harness("fake2", HarnessSpec("fake2", ScriptAdapter(), ("fake2",), "journal"))
    rigs: list[Rig] = []

    def build(executor=None, routes=ROUTES, **tasks):
        rig = Rig(
            tmp_path, home, store, jobstore, clock, executor or ManualExecutor(), routes, **tasks
        )
        rigs.append(rig)
        return rig

    yield build
    for rig in rigs:
        rig.close()


@pytest.fixture(autouse=True)
def isolated_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.delenv("AGENT_ROUTER_URL", raising=False)


def restart_app(rig, exits: list[bool], tokens):
    return create_app(
        rig.config,
        rig.store,
        rig.clock,
        tokens,
        home=rig.home,
        bus=rig.bus,
        dispatcher=rig.dispatcher,
        background=False,
        restart_command=("agent-router", "serve", "--port", "8799"),
        exit_after_drain=lambda: exits.append(True),
    )


def test_restart_requires_admin_and_requests_exit_after_drain(make_rig, tokens) -> None:
    rig = make_rig(ManualExecutor())
    exits: list[bool] = []
    app = restart_app(rig, exits, tokens=tokens)

    with TestClient(app, base_url=BASE_URL) as client:
        assert client.post("/api/v1/restart", json={"drain": True}).status_code == 401
        forbidden = client.post(
            "/api/v1/restart", json={"drain": True}, headers=bearer(tokens.client)
        )
        assert forbidden.status_code == 403
        response = client.post(
            "/api/v1/restart",
            json={"drain": True, "timeout_s": 30},
            headers=bearer(tokens.admin),
        )

    assert response.status_code == 200
    assert response.json() == {
        "status": "drained",
        "running_jobs": [],
        "pid": response.json()["pid"],
        "home": str(rig.home),
        "command": ["agent-router", "serve", "--port", "8799"],
    }
    assert isinstance(response.json()["pid"], int)
    assert exits == [True]


def test_restart_without_exit_callback_cancels_drain(make_rig, tokens, monkeypatch) -> None:
    rig = make_rig(ManualExecutor())
    cancelled: list[bool] = []
    cancel_drain = rig.dispatcher.cancel_drain

    def record_cancel() -> None:
        cancelled.append(True)
        cancel_drain()

    monkeypatch.setattr(rig.dispatcher, "cancel_drain", record_cancel)
    app = create_app(
        rig.config,
        rig.store,
        rig.clock,
        tokens,
        home=rig.home,
        bus=rig.bus,
        dispatcher=rig.dispatcher,
        background=False,
    )

    with TestClient(app, base_url=BASE_URL) as client:
        response = client.post(
            "/api/v1/restart", json={"drain": True}, headers=bearer(tokens.admin)
        )

    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "restart_unavailable",
            "message": "gateway restart requires an exit callback",
        }
    }
    assert cancelled == [True]
    assert rig.dispatcher.drain_state()["status"] == "ok"


def test_restart_offloads_dispatcher_lock_calls(make_rig, tokens, monkeypatch) -> None:
    executor = ManualExecutor()
    rig = make_rig(executor, max_parallel=1)
    rig.runner.add(Step())
    rig.submit(rig.plain())
    rig.tick()
    app = restart_app(rig, [], tokens=tokens)
    offloaded: list[str] = []
    run_in_threadpool = api_module.run_in_threadpool

    async def record_offload(func, *args):
        offloaded.append(func.__name__)
        return await run_in_threadpool(func, *args)

    monkeypatch.setattr(api_module, "run_in_threadpool", record_offload)

    with TestClient(app, base_url=BASE_URL) as client:
        response = client.post(
            "/api/v1/restart",
            json={"drain": True, "timeout_s": 0},
            headers=bearer(tokens.admin),
        )
        assert response.status_code == 200
        assert offloaded == ["begin_drain", "wait_for_drain", "cancel_drain"]

        executor.run_all()
        rig.tick()


def test_restart_disconnect_cancels_drain(make_rig, tokens, monkeypatch) -> None:
    rig = make_rig(ManualExecutor())
    exits: list[bool] = []
    app = restart_app(rig, exits, tokens=tokens)

    async def disconnected(request) -> bool:
        return True

    monkeypatch.setattr(Request, "is_disconnected", disconnected)

    with TestClient(app, base_url=BASE_URL) as client:
        response = client.post(
            "/api/v1/restart",
            json={"drain": True},
            headers=bearer(tokens.admin),
        )

    assert response.status_code == 200
    assert rig.dispatcher.drain_state()["status"] == "ok"
    assert exits == []


def test_restart_disconnect_is_polled_during_unbounded_wait(make_rig, tokens, monkeypatch) -> None:
    rig = make_rig(ManualExecutor())
    exits: list[bool] = []
    app = restart_app(rig, exits, tokens=tokens)
    waits: list[float | None] = []

    def wait_for_drain(timeout_s: float | None) -> bool:
        waits.append(timeout_s)
        return False

    async def disconnected(request) -> bool:
        return len(waits) == 2

    monkeypatch.setattr(rig.dispatcher, "wait_for_drain", wait_for_drain)
    monkeypatch.setattr(Request, "is_disconnected", disconnected)

    with TestClient(app, base_url=BASE_URL) as client:
        response = client.post(
            "/api/v1/restart",
            json={"drain": True},
            headers=bearer(tokens.admin),
        )

    assert response.status_code == 200
    assert waits == [0.1, 0.1]
    assert rig.dispatcher.drain_state()["status"] == "ok"
    assert exits == []


def test_restart_timeout_reports_running_jobs_and_resumes(make_rig, tokens) -> None:
    executor = ManualExecutor()
    rig = make_rig(executor, max_parallel=1)
    rig.runner.add(Step())
    job = rig.submit(rig.plain())
    rig.tick()
    exits: list[bool] = []
    app = restart_app(rig, exits, tokens=tokens)

    with TestClient(app, base_url=BASE_URL) as client:
        response = client.post(
            "/api/v1/restart",
            json={"drain": True, "timeout_s": 0},
            headers=bearer(tokens.admin),
        )
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        assert response.json()["running_jobs"] == [job.id]
        assert rig.dispatcher.drain_state()["status"] == "ok"
        executor.run_all()
        rig.tick()
        assert rig.status(job) == "completed"

    assert exits == []


def test_restart_waits_for_running_attempt_and_starts_no_other(
    make_rig, tokens, monkeypatch
) -> None:
    executor = ManualExecutor()
    rig = make_rig(executor, max_parallel=1)
    release = threading.Event()
    first = Step(release=release)
    rig.runner.add(first, Step())
    running = rig.submit(rig.plain("running"))
    rig.tick()
    attempt_thread = threading.Thread(target=executor.run_all)
    attempt_thread.start()
    assert first.started.wait(30)

    drain_started = threading.Event()
    begin_drain = rig.dispatcher.begin_drain

    def record_drain() -> bool:
        started = begin_drain()
        if started:
            drain_started.set()
        return started

    monkeypatch.setattr(rig.dispatcher, "begin_drain", record_drain)
    exits: list[bool] = []
    app = restart_app(rig, exits, tokens=tokens)
    responses = []

    with TestClient(app, base_url=BASE_URL) as client:
        request_thread = threading.Thread(
            target=lambda: responses.append(
                client.post("/api/v1/restart", json={"drain": True}, headers=bearer(tokens.admin))
            )
        )
        request_thread.start()
        try:
            assert drain_started.wait(30)
            queued = rig.submit(rig.plain("queued"))
            rig.tick()
            assert rig.status(queued) == "queued"
            assert len(rig.runner.calls) == 1
        finally:
            release.set()
            attempt_thread.join(30)
            rig.tick()
            request_thread.join(30)

        assert not attempt_thread.is_alive()
        assert not request_thread.is_alive()
        assert len(responses) == 1
        assert responses[0].status_code == 200
        assert responses[0].json()["status"] == "drained"
        assert responses[0].json()["running_jobs"] == []
        assert rig.status(running) == "completed"
        assert rig.status(queued) == "queued"
        assert len(rig.runner.calls) == 1
        assert not executor.pending
        assert exits == [True]


def test_draining_is_visible_and_submissions_are_accepted(make_rig, tokens) -> None:
    executor = ManualExecutor()
    rig = make_rig(executor, max_parallel=1)
    rig.runner.add(Step())
    running = rig.submit(rig.plain("running"))
    rig.tick()
    rig.dispatcher.begin_drain()
    app = restart_app(rig, [], tokens=tokens)

    with TestClient(app, base_url=BASE_URL) as client:
        submitted = client.post(
            "/api/v1/jobs",
            json={"prompt": "queued during drain", "cwd": str(rig.plain("queued"))},
            headers=bearer(tokens.client),
        )
        assert submitted.status_code == 201
        snapshot = client.get("/api/v1/snapshot", headers=bearer(tokens.client)).json()
        advice = client.get("/api/v1/advice", headers=bearer(tokens.client)).json()
        health = client.get("/healthz").json()
        login = client.post("/login", data={"token": tokens.admin}, follow_redirects=False)
        assert login.status_code == 303
        dashboard = client.get("/")
        assert rig.jobs.get(submitted.json()["job_id"]).status == "queued"
        rig.dispatcher.cancel_drain()
        executor.run_all()
        rig.tick()
        executor.run_all()
        rig.tick()

    expected = {"status": "draining", "running_jobs": [running.id]}
    assert {key: snapshot[key] for key in expected} == expected
    assert {key: advice[key] for key in expected} == expected
    assert health["status"] == "draining"
    assert health["running_jobs"] == [running.id]
    assert "draining" in dashboard.text
    assert running.id in dashboard.text


class FakeGateway:
    def __init__(self, response: dict) -> None:
        self.response = response
        self.calls: list[tuple] = []
        self.health: list[dict | Exception] = []

    def post(self, path: str, body: dict, *, timeout=None) -> dict:
        self.calls.append((path, body, timeout))
        return self.response

    def get(self, path: str) -> dict:
        assert path == "/healthz"
        if not self.health:
            return {"status": "ok"}
        response = self.health.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_restart_cli_waits_for_old_process_then_starts_replacement(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = FakeGateway(
        {
            "status": "drained",
            "running_jobs": [],
            "pid": 4242,
            "home": str(home),
            "command": ["agent-router", "serve", "--port", "8799"],
        }
    )
    calls: list[tuple] = []
    admin: list[bool] = []
    monkeypatch.setattr(
        cli_gateway, "_gateway", lambda **kwargs: admin.append(kwargs["admin"]) or gateway
    )
    monkeypatch.setattr(cli_gateway, "wait_for_exit", lambda pid: calls.append(("wait", pid)))
    monkeypatch.setattr(
        cli_gateway,
        "start_process",
        lambda command, *, home: calls.append(("start", command, home)),
    )
    gateway.health = [GatewayUnavailable("starting"), {"status": "ok"}]
    moments = iter([0, 11])
    sleeps: list[float] = []
    monkeypatch.setattr(time, "monotonic", lambda: next(moments))
    monkeypatch.setattr(time, "sleep", sleeps.append)

    result = CliRunner().invoke(cli.app, ["restart", "--drain", "--timeout", "45m"])

    assert result.exit_code == 0, result.output
    assert admin == [True]
    assert gateway.calls == [
        ("/api/v1/restart", {"drain": True, "timeout_s": 2700.0}, (5.0, 2715.0))
    ]
    assert calls == [
        ("wait", 4242),
        ("start", ["agent-router", "serve", "--port", "8799"], home),
    ]
    assert gateway.health == []
    assert sleeps == [0.1]
    assert "drain complete; waiting for the old gateway process to exit" in result.output


def test_restart_cli_ignores_interrupt_while_waiting_for_old_process(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = FakeGateway(
        {
            "status": "drained",
            "running_jobs": [],
            "pid": 4242,
            "home": str(home),
            "command": ["agent-router", "serve"],
        }
    )
    calls: list[str] = []
    monkeypatch.setattr(cli_gateway, "_gateway", lambda admin=False: gateway)

    def wait_for_exit(pid: int) -> None:
        calls.append("wait")
        if calls == ["wait"]:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli_gateway, "wait_for_exit", wait_for_exit)
    monkeypatch.setattr(
        cli_gateway, "start_process", lambda command, *, home: calls.append("start")
    )
    monkeypatch.setattr(time, "monotonic", lambda: 0)

    result = CliRunner().invoke(cli.app, ["restart", "--drain"])

    assert result.exit_code == 0, result.output
    assert calls == ["wait", "wait", "start"]
    assert "handoff in progress; interrupt ignored" in result.output
    assert "gateway restarted" in result.output


def test_restart_cli_reports_recovery_when_replacement_start_is_interrupted(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = FakeGateway(
        {
            "status": "drained",
            "running_jobs": [],
            "pid": 4242,
            "home": str(home),
            "command": ["agent-router", "serve", "--port", "8799"],
        }
    )
    monkeypatch.setattr(cli_gateway, "_gateway", lambda admin=False: gateway)
    monkeypatch.setattr(cli_gateway, "wait_for_exit", lambda pid: None)

    def start_process(command, *, home) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_gateway, "start_process", start_process)

    result = CliRunner().invoke(cli.app, ["restart", "--drain"])

    assert result.exit_code == 1
    assert "check agent-router status" in result.output
    assert "start the replacement manually: agent-router serve --port 8799" in result.output


def test_restart_cli_reports_replacement_health_check_failure(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = FakeGateway(
        {
            "status": "drained",
            "running_jobs": [],
            "pid": 4242,
            "home": str(home),
            "command": ["agent-router", "serve"],
        }
    )
    gateway.health = [GatewayUnavailable("failed to start")]
    monkeypatch.setattr(cli_gateway, "_gateway", lambda admin=False: gateway)
    monkeypatch.setattr(cli_gateway, "wait_for_exit", lambda pid: None)
    monkeypatch.setattr(cli_gateway, "start_process", lambda command, *, home: None)
    moments = iter([0, 301])
    monkeypatch.setattr(time, "monotonic", lambda: next(moments))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    result = CliRunner().invoke(cli.app, ["restart", "--drain"])

    assert result.exit_code == 1
    assert "replacement gateway did not answer within 300 seconds" in result.output
    assert "it may still be starting" in result.output
    assert "check agent-router status and serve.log" in result.output
    assert "gateway restarted" not in result.output


def test_restart_cli_timeout_does_not_start_replacement(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = FakeGateway(
        {
            "status": "ok",
            "running_jobs": ["j-first", "j-second"],
            "pid": 4242,
            "home": str(home),
            "command": ["agent-router", "serve"],
        }
    )
    monkeypatch.setattr(cli_gateway, "_gateway", lambda admin=False: gateway)
    monkeypatch.setattr(
        cli_gateway, "wait_for_exit", lambda pid: pytest.fail("must not wait for exit")
    )
    monkeypatch.setattr(
        cli_gateway,
        "start_process",
        lambda *args, **kwargs: pytest.fail("must not start a replacement"),
    )

    result = CliRunner().invoke(cli.app, ["restart", "--drain", "--timeout", "1m"])

    assert result.exit_code == 1
    assert "drain timed out" in result.output
    assert "j-first, j-second" in result.output


def test_restart_cli_requires_drain() -> None:
    result = CliRunner().invoke(cli.app, ["restart"])

    assert result.exit_code == 2
    # a coloured console boxes the error and wraps its text: compare without colours and borders
    flat = re.sub(r"[\s│╭╮╰╯─]", "", re.sub(r"\x1b\[[0-9;]*m", "", result.output))
    assert "--drain" in flat


def test_replacement_command_preserves_launcher_and_port(config) -> None:
    assert cli_gateway._replacement_command(config, 8799, "agent-router") == [
        "agent-router",
        "serve",
        "--port",
        "8799",
    ]
    configured = replace(config, restart_command=("wscript.exe", "start-hidden.vbs"))
    assert cli_gateway._replacement_command(configured, None, "agent-router") == [
        "wscript.exe",
        "start-hidden.vbs",
        "serve",
    ]


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_process_starter_is_detached(platform: str, home: Path) -> None:
    from agent_router import restart as restart_module

    calls: list[tuple[list[str], dict]] = []

    def popen(command, **kwargs):
        calls.append((command, kwargs))
        return object()

    restart_module.start_process(
        ["agent-router", "serve"], home=home, platform=platform, popen=popen
    )

    ((command, kwargs),) = calls
    assert command == ["agent-router", "serve"]
    assert kwargs["env"]["AGENT_ROUTER_HOME"] == str(home)
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["cwd"] == str(home)
    if platform == "win32":
        assert kwargs["creationflags"] & restart_module.DETACHED_PROCESS
        assert kwargs["creationflags"] & restart_module.CREATE_NEW_PROCESS_GROUP
    else:
        assert kwargs["start_new_session"] is True


def test_process_alive_treats_linux_zombie_as_dead(monkeypatch) -> None:
    from agent_router import restart as restart_module

    monkeypatch.setattr(restart_module.os, "kill", lambda pid, signal: None)

    def read_stat(path: Path) -> str:
        assert path == Path("/proc/42/stat")
        return "42 (gateway) Z 1 1 1 0 -1 4194560"

    monkeypatch.setattr(Path, "read_text", read_stat)

    assert not restart_module._process_alive(42, platform="linux")


def test_wait_for_exit_stops_polling_when_process_dies() -> None:
    from agent_router import restart as restart_module

    alive = iter([True, True, False])
    sleeps: list[float] = []

    restart_module.wait_for_exit(
        42, alive=lambda pid: next(alive), sleep=sleeps.append, monotonic=lambda: 0
    )

    assert sleeps == [0.1, 0.1]


def test_wait_for_exit_has_no_default_timeout() -> None:
    from agent_router import restart as restart_module

    alive = iter([True, True, False])
    moments = iter([0, 1, 31])
    sleeps: list[float] = []

    restart_module.wait_for_exit(
        42,
        alive=lambda pid: next(alive),
        sleep=sleeps.append,
        monotonic=lambda: next(moments),
    )

    assert sleeps == [0.1, 0.1]


def test_wait_for_exit_reports_timeout() -> None:
    from agent_router import restart as restart_module

    moments = iter([0, 2])
    with pytest.raises(restart_module.RestartError, match="process 42 did not exit"):
        restart_module.wait_for_exit(
            42,
            timeout_s=1,
            alive=lambda pid: True,
            sleep=lambda seconds: None,
            monotonic=lambda: next(moments),
        )
