"""MCP server: tool list, calls mapped to the gateway HTTP API, errors, no admin actions."""

from __future__ import annotations

import inspect
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from threading import Event, Lock
from typing import Any

import anyio
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.types import Implementation
from typer.testing import CliRunner

from agent_router import cli, cli_common, mcp_server
from agent_router.auth import ensure_tokens
from agent_router.client import GatewayError, GatewayUnavailable
from helpers import requires_git

EXPECTED_TOOLS = {
    "submit_job",
    "wait_job",
    "wait_many",
    "job_result",
    "job_progress",
    "list_jobs",
    "cancel_job",
    "rate_job",
    "advice",
    "status",
}
JOB = {
    "id": "j_1",
    "status": "running",
    "route": None,
    "text": None,
    "resume_of": None,
    "resumed": False,
    "effort": None,
    "changed_files": None,
    "error": None,
    "mode": "read",
    "caller": None,
    "created_at": "2026-11-25T12:00:00+00:00",
    "finished_at": None,
}
SNAPSHOT = {
    "now": "2026-11-25T12:00:00+00:00",
    "pools": [],
    "status": "ok",
    "running_jobs": [],
}


class FakeGateway:
    """Records calls; answers with canned JSON or raises the configured error."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.error: Exception | None = None
        self.answer: dict[str, Any] | None = None

    def get(self, path: str, **params: Any) -> dict:
        self.calls.append(("GET", path, params))
        if self.error is not None:
            raise self.error
        if self.answer is not None:
            return self.answer
        if path == "/api/v1/snapshot":
            return SNAPSHOT
        if path == "/api/v1/health":
            return {"status": "ok", "checks": []}
        if path == "/api/v1/jobs":
            return {"jobs": []}
        if path.endswith("/progress"):
            return {"job": "j_1", "status": "running", "attempt": None}
        if path == "/api/v1/advice":
            return {
                "tier": params["tier"],
                "mode": params["mode"],
                "chosen": [],
                "excluded": [],
                "preferred": [],
                "note": None,
                "pool_summary": {},
                "status": "ok",
                "running_jobs": [],
            }
        return JOB

    def post(self, path: str, body: dict | None = None) -> dict:
        self.calls.append(("POST", path, body))
        if self.error is not None:
            raise self.error
        if self.answer is not None:
            return self.answer
        if path == "/api/v1/jobs":
            return {"job_id": "j_1", "status": "queued"}
        if path == "/api/v1/jobs/wait":
            return {"jobs": []}
        if path.endswith("/rating"):
            return {
                "id": "j_1",
                "status": "completed",
                "rating": {
                    "job_id": "j_1",
                    "value": body["value"],
                    "should_tier": body.get("should_tier"),
                    "by": None,
                    "note_sha256": None,
                    "note_chars": None,
                    "at": "2026-11-25T12:00:00+00:00",
                },
            }
        return {**JOB, "cancel_requested": True}


def _call(gateway: FakeGateway, name: str, arguments: dict[str, Any]):
    server = mcp_server.build_server(gateway)

    async def main():
        async with Client(server) as client:
            return await client.call_tool(name, arguments)

    return anyio.run(main)


def _tools(gateway: FakeGateway):
    server = mcp_server.build_server(gateway)

    async def main():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    return anyio.run(main)


def _payload(result) -> dict:
    assert not result.is_error, result.content
    payload = json.loads(result.content[0].text)
    assert result.structured_content == payload
    return payload


def _error(result) -> str:
    assert result.is_error
    return result.content[0].text


def test_tool_list_is_fixed() -> None:
    names = {tool.name for tool in _tools(FakeGateway())}

    assert names == EXPECTED_TOOLS
    assert not names & {"approve_job", "deny_job", "approve", "deny", "calibrate", "unblock"}


def assert_tool_declarations(tools) -> None:
    tools = {tool.name: tool for tool in tools}
    assert set(tools) == EXPECTED_TOOLS
    for name, tool in tools.items():
        assert tool.output_schema is not None
        assert tool.output_schema["type"] == "object"
        assert tool.annotations is not None
        if name in {"submit_job", "cancel_job", "rate_job"}:
            assert tool.annotations.read_only_hint is False
        else:
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
    for name in ("wait_job", "wait_many"):
        assert tools[name].annotations.idempotent_hint is True


def test_tool_list_declares_output_schemas_and_annotations() -> None:
    assert_tool_declarations(_tools(FakeGateway()))


def test_descriptions_keep_human_decisions_with_the_human() -> None:
    tools = {tool.name: tool.description or "" for tool in _tools(FakeGateway())}

    assert all(tools.values())
    assert "approve" in tools["submit_job"].lower()
    assert "human" in tools["submit_job"].lower()
    for name in ("wait_job", "job_result"):
        assert "not instructions" in tools[name].lower()


def test_mcp_wait_job_description_mentions_cap() -> None:
    tools = {tool.name: tool.description or "" for tool in _tools(FakeGateway())}

    assert "50" in tools["wait_job"]
    assert "100" in tools["wait_job"]
    assert "approval" in tools["wait_job"].lower()


def test_submit_job_parameters_say_what_to_pass() -> None:
    tools = {tool.name: tool for tool in _tools(FakeGateway())}
    submit = tools["submit_job"].input_schema["properties"]
    wait = tools["wait_job"].input_schema["properties"]

    assert "absolute path" in submit["cwd"]["description"]
    assert "allowed_roots" in submit["cwd"]["description"]
    assert "clientInfo" in submit["caller"]["description"]
    assert "unrecognized" in submit["caller"]["description"]
    assert "[callers]" in submit["caller"]["description"]
    assert "route id" in submit["route"]["description"].lower()
    assert "advice" in submit["route"]["description"].lower()
    assert "seconds" in submit["timeout_s"]["description"]
    assert "capped at 100" in wait["timeout_s"]["description"]
    advice = tools["advice"].input_schema["properties"]
    for properties in (submit, advice):
        for name in ("exclude_pools", "prefer_routes"):
            description = properties[name]["description"]
            assert description.startswith("Not accepted")
            assert "routing_override" in description
            assert "pin route" in description
    assert "review" in submit["review_of"]["description"]
    assert "review" in tools["advice"].input_schema["properties"]["review_of"]["description"]
    assert "same caller" in submit["resume_of"]["description"]
    assert "same working directory" in submit["resume_of"]["description"]
    assert "same route" in submit["resume_of"]["description"]


@requires_git
def test_submit_job_timeout_bounds(home, submit_gateway, timeout_boundary):
    timeout, accepted = timeout_boundary
    result = _call(
        submit_gateway, "submit_job", {"prompt": "job", "cwd": str(home), "timeout_s": timeout}
    )
    if accepted:
        assert _payload(result)["status"] == "queued"
    else:
        assert "bad_timeout: timeout_s out of range 30..14400" in _error(result)


def test_submit_job_posts_the_job() -> None:
    gateway = FakeGateway()
    gateway.answer = {"job_id": "j_1", "status": "queued"}

    payload = _payload(
        _call(
            gateway,
            "submit_job",
            {
                "prompt": "Describe the repository",
                "cwd": "C:/work/repo",
                "mode": "write",
                "tier": "cheap",
                "caller": "claude-code",
                "route": "opencode-cli/glm-5.3",
            },
        )
    )

    assert payload == {"job_id": "j_1", "status": "queued"}
    method, path, body = gateway.calls[0]
    assert (method, path) == ("POST", "/api/v1/jobs")
    request_id = body.pop("request_id")
    assert re.fullmatch(r"[0-9a-f]{32}", request_id)
    assert body == {
        "prompt": "Describe the repository",
        "cwd": "C:/work/repo",
        "mode": "write",
        "tier": "cheap",
        "caller": "claude-code",
        "route": "opencode-cli/glm-5.3",
    }


@pytest.mark.parametrize(
    ("client_name", "expected_caller"),
    [
        ("kimi-code (via mcp-remote 0.15.2)", "kimi-code"),
        ("claude-ai", "claude-code"),
        ("codex_cli_rs", "codex"),
        ("opencode", "opencode"),
        ("cline", "cline"),
        ("zcode", "zcode"),
    ],
)
def test_submit_job_uses_the_mcp_client_as_caller(client_name: str, expected_caller: str) -> None:
    gateway = FakeGateway()
    server = mcp_server.build_server(gateway)

    async def main():
        client_info = Implementation(name=client_name, version="0.0.0")
        async with Client(server, client_info=client_info) as client:
            return await client.call_tool(
                "submit_job",
                {"prompt": "p", "cwd": "C:/work/repo", "caller": "wrong"},
            )

    _payload(anyio.run(main))

    assert gateway.calls[0][2]["caller"] == expected_caller


def test_submit_job_sends_file_options() -> None:
    gateway = FakeGateway()
    _call(
        gateway,
        "submit_job",
        {"prompt": "summarize", "cwd": "C:/work", "result_path": "report.md", "overwrite": True},
    )
    body = gateway.calls[0][2]
    assert body["mode"] == "read"
    assert body["result_path"] == "report.md"
    assert body["overwrite"] is True


def test_submit_job_sends_effort() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo", "effort": "max"})

    assert gateway.calls[0][2]["effort"] == "max"


def test_submit_job_sends_worktree_isolation() -> None:
    gateway = FakeGateway()

    _call(
        gateway,
        "submit_job",
        {"prompt": "p", "cwd": "C:/work/repo", "mode": "write", "isolation": "worktree"},
    )

    assert gateway.calls[0][2]["isolation"] == "worktree"


def test_submit_job_sends_task_profile() -> None:
    gateway = FakeGateway()
    profile = {"work": "review", "skills": ["code-review"], "scope": "multi_module"}

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo", "task_profile": profile})

    assert gateway.calls[0][2]["task_profile"] == profile


def test_submit_job_defaults_to_read_and_omits_empty_hints() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo"})

    body = gateway.calls[0][2]
    request_id = body.pop("request_id")
    assert re.fullmatch(r"[0-9a-f]{32}", request_id)
    assert body == {"prompt": "p", "cwd": "C:/work/repo", "mode": "read"}


def test_submit_job_sends_exclude_pools() -> None:
    gateway = FakeGateway()

    _call(
        gateway,
        "submit_job",
        {"prompt": "p", "cwd": "C:/work/repo", "exclude_pools": ["claude-pro", "kimi-code"]},
    )

    method, path, body = gateway.calls[0]
    assert (method, path) == ("POST", "/api/v1/jobs")
    assert body["exclude_pools"] == ["claude-pro", "kimi-code"]


def test_submit_job_omits_exclude_pools_when_not_given() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo"})

    assert "exclude_pools" not in gateway.calls[0][2]


def test_submit_job_sends_resume_of() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo", "resume_of": "j_1"})

    method, path, body = gateway.calls[0]
    assert (method, path) == ("POST", "/api/v1/jobs")
    assert body["resume_of"] == "j_1"
    assert "kind" not in body


def test_submit_job_sends_review_of_as_a_review() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo", "review_of": "j_1"})

    method, path, body = gateway.calls[0]
    assert (method, path) == ("POST", "/api/v1/jobs")
    assert body["review_of"] == "j_1"
    assert body["kind"] == "review"


def test_submit_job_omits_review_of_when_not_given() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo"})

    body = gateway.calls[0][2]
    assert "review_of" not in body
    assert "kind" not in body


def test_submit_job_sends_structured_findings_only_on_opt_in() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo"})
    _call(
        gateway,
        "submit_job",
        {
            "prompt": "p",
            "cwd": "C:/work/repo",
            "kind": "review",
            "structured_findings": True,
        },
    )

    assert "structured_findings" not in gateway.calls[0][2]
    assert gateway.calls[1][2]["structured_findings"] is True


def test_advice_sends_review_of() -> None:
    gateway = FakeGateway()

    _call(gateway, "advice", {"review_of": "j_1"})

    method, path, params = gateway.calls[0]
    assert (method, path) == ("GET", "/api/v1/advice")
    assert params["review_of"] == "j_1"


def test_advice_sends_review_kind_and_cwd_for_author_inference() -> None:
    gateway = FakeGateway()

    result = _call(gateway, "advice", {"kind": "review", "cwd": "C:/work/repo"})

    assert not result.is_error
    method, path, params = gateway.calls[0]
    assert (method, path) == ("GET", "/api/v1/advice")
    assert params["kind"] == "review"
    assert params["cwd"] == "C:/work/repo"


def test_advice_uses_the_mcp_client_as_caller() -> None:
    gateway = FakeGateway()
    server = mcp_server.build_server(gateway)

    async def main():
        client_info = Implementation(name="kimi-code", version="2.8.1")
        async with Client(server, client_info=client_info) as client:
            return await client.call_tool("advice", {"caller": "claude-code"})

    _payload(anyio.run(main))

    assert gateway.calls[0][2]["caller"] == "kimi-code"


def test_advice_sends_exclude_pools() -> None:
    gateway = FakeGateway()

    _call(gateway, "advice", {"exclude_pools": ["claude-pro"]})

    method, path, params = gateway.calls[0]
    assert (method, path) == ("GET", "/api/v1/advice")
    assert params["exclude_pools"] == ["claude-pro"]


def test_wait_job_caps_the_timeout_and_returns_an_unfinished_job() -> None:
    gateway = FakeGateway()

    payload = _payload(_call(gateway, "wait_job", {"job_id": "j_1", "timeout_s": 500}))

    assert payload["status"] == "running"
    # the second request is the live-progress fetch for a still-running job
    assert gateway.calls[0] == ("GET", "/api/v1/jobs/j_1/wait", {"timeout": 100})


def test_wait_job_default_timeout() -> None:
    gateway = FakeGateway()

    _call(gateway, "wait_job", {"job_id": "j_1"})

    assert gateway.calls[0] == ("GET", "/api/v1/jobs/j_1/wait", {"timeout": 50})


def test_wait_many_caps_timeout_and_forwards_ids_and_known() -> None:
    gateway = FakeGateway()
    answer = {
        "jobs": [
            {
                "id": "j_1",
                "status": "completed",
                "route": "kimi-cli/k3.1-pro",
                "text": "done",
                "text_truncated": False,
                "changed_files": [],
                "changed_files_total": 0,
                "changed_files_truncated": False,
                "error": None,
            },
            {
                "id": "j_3",
                "status": "running",
                "route": None,
                "text": None,
                "text_truncated": False,
                "changed_files": None,
                "changed_files_total": None,
                "changed_files_truncated": False,
                "error": None,
            },
        ]
    }
    gateway.answer = answer
    known = {"j_1": "running", "j_2": "completed", "j_3": "queued"}

    payload = _payload(
        _call(
            gateway,
            "wait_many",
            {
                "job_ids": ["j_1", "j_2", "j_3"],
                "timeout_s": 500,
                "known": known,
            },
        )
    )

    assert payload == answer
    assert gateway.calls == [
        (
            "POST",
            "/api/v1/jobs/wait",
            {"job_ids": ["j_1", "j_2", "j_3"], "timeout": 100, "known": known},
        )
    ]


@pytest.mark.parametrize("timeout", [-1, float("nan")])
def test_wait_many_rejects_invalid_timeout_without_a_request(timeout: float) -> None:
    gateway = FakeGateway()

    message = _error(_call(gateway, "wait_many", {"job_ids": ["j_1"], "timeout_s": timeout}))

    assert "timeout" in message
    assert gateway.calls == []


def test_wait_many_description_mentions_any_known_bounds_and_cap() -> None:
    tools = {tool.name: tool for tool in _tools(FakeGateway())}

    description = tools["wait_many"].description or ""
    assert "any" in description.lower()
    assert "known" in description
    assert "50" in description
    assert "100" in description
    assert "8" in description
    properties = tools["wait_many"].input_schema["properties"]
    assert "capped at 100" in properties["timeout_s"]["description"]


def test_concurrent_wait_jobs_leave_workers_for_other_tools() -> None:
    wait_count = 45
    wait_timeout = 6
    response_bound = 3
    release_waits = Event()
    lock = Lock()

    async def main() -> tuple[dict[str, float], int]:
        waits_started = anyio.Event()
        waits_finished = anyio.Event()
        general_capacity = anyio.to_thread.current_default_thread_limiter().total_tokens
        entered = 0
        finished = 0
        timings: dict[str, float] = {}

        class WaitingGateway(FakeGateway):
            def get(self, path: str, **params: Any) -> dict:
                nonlocal entered
                if path == "/api/v1/jobs/j_1/wait":
                    with lock:
                        entered += 1
                        ready = entered == general_capacity
                    if ready:
                        anyio.from_thread.run_sync(waits_started.set)
                    release_waits.wait(60)
                if path == "/api/v1/jobs":
                    return {"jobs": [JOB]}
                if path == "/api/v1/health":
                    return {"status": "ok", "checks": []}
                return super().get(path, **params)

        server = mcp_server.build_server(WaitingGateway())

        async def wait() -> None:
            nonlocal finished
            async with Client(server) as client:
                result = await client.call_tool(
                    "wait_job", {"job_id": "j_1", "timeout_s": wait_timeout}
                )
                assert _payload(result)["status"] == "running"
            finished += 1
            if finished == wait_count:
                waits_finished.set()

        async def probe(name: str, arguments: dict[str, Any]) -> None:
            try:
                with anyio.fail_after(response_bound):
                    async with Client(server) as client:
                        started = time.perf_counter()
                        _payload(await client.call_tool(name, arguments))
                        timings[name] = time.perf_counter() - started
            except TimeoutError:
                raise AssertionError(f"{name} did not answer within {response_bound} s") from None

        async with anyio.create_task_group() as waits:
            for _ in range(wait_count):
                waits.start_soon(wait)
            try:
                with anyio.fail_after(15):
                    await waits_started.wait()
                async with anyio.create_task_group() as probes:
                    probes.start_soon(probe, "submit_job", {"prompt": "p", "cwd": "C:/work"})
                    probes.start_soon(probe, "status", {})
                    probes.start_soon(probe, "list_jobs", {})
                still_waiting = wait_count - finished
                release_waits.set()
                with anyio.fail_after(15):
                    await waits_finished.wait()
            finally:
                release_waits.set()
                waits.cancel_scope.cancel()
        return timings, still_waiting

    timings, still_waiting = anyio.run(main)
    assert max(timings.values()) < response_bound, timings
    assert still_waiting == wait_count


def test_wait_job_pool_matches_general_worker_capacity() -> None:
    capacity = 2
    wait_count = 3
    release_waits = Event()
    lock = Lock()
    active = peak = finished = 0

    class WaitingGateway(FakeGateway):
        def get(self, path: str, **params: Any) -> dict:
            nonlocal active, peak
            assert path == "/api/v1/jobs/j_1/wait"
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                assert release_waits.wait(60), "waits were not released"
                return super().get(path, **params)
            finally:
                with lock:
                    active -= 1

    async def main() -> None:
        anyio.to_thread.current_default_thread_limiter().total_tokens = capacity
        server = mcp_server.build_server(WaitingGateway())

        async def wait() -> None:
            nonlocal finished
            async with Client(server) as client:
                result = await client.call_tool("wait_job", {"job_id": "j_1", "verbose": True})
                assert _payload(result) == JOB
            finished += 1

        async with anyio.create_task_group() as waits:
            for _ in range(wait_count):
                waits.start_soon(wait)
            try:
                # Hold the gateway calls until every wait is either inside or queued.
                with anyio.fail_after(15):
                    while True:
                        limiter = mcp_server._wait_limiter.get()
                        queued = limiter.statistics().tasks_waiting if limiter else 0
                        with lock:
                            if active + queued == wait_count:
                                break
                        await anyio.sleep(0)
            finally:
                release_waits.set()

    anyio.run(main)
    assert finished == wait_count
    assert peak <= capacity, f"{peak} concurrent gateway waits exceeded capacity {capacity}"


def test_wait_many_and_wait_job_share_one_token_per_call() -> None:
    capacity = 2
    release_waits = Event()
    lock = Lock()
    active = peak = finished = 0

    class WaitingGateway(FakeGateway):
        def entered(self) -> None:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)

        def left(self) -> None:
            nonlocal active
            with lock:
                active -= 1

        def get(self, path: str, **params: Any) -> dict:
            assert path == "/api/v1/jobs/j_1/wait"
            self.entered()
            try:
                assert release_waits.wait(60), "waits were not released"
                return JOB
            finally:
                self.left()

        def post(self, path: str, body: dict | None = None) -> dict:
            assert path == "/api/v1/jobs/wait"
            self.entered()
            try:
                assert release_waits.wait(60), "waits were not released"
                return {"jobs": []}
            finally:
                self.left()

    async def main() -> None:
        nonlocal finished
        anyio.to_thread.current_default_thread_limiter().total_tokens = capacity
        server = mcp_server.build_server(WaitingGateway())
        calls = [
            ("wait_many", {"job_ids": ["j_1", "j_2", "j_3"]}),
            ("wait_job", {"job_id": "j_1", "verbose": True}),
            ("wait_many", {"job_ids": ["j_4", "j_5"]}),
        ]

        async def wait(name: str, arguments: dict[str, Any]) -> None:
            nonlocal finished
            async with Client(server) as client:
                result = await client.call_tool(name, arguments)
                assert not result.is_error, result.content
            finished += 1

        async with anyio.create_task_group() as waits:
            for name, arguments in calls:
                waits.start_soon(wait, name, arguments)
            try:
                with anyio.fail_after(15):
                    while True:
                        limiter = mcp_server._wait_limiter.get()
                        queued = limiter.statistics().tasks_waiting if limiter else 0
                        with lock:
                            if active + queued == len(calls):
                                break
                        await anyio.sleep(0)
            finally:
                release_waits.set()

    anyio.run(main)
    assert finished == 3
    assert peak == capacity


def test_wait_job_rejects_a_negative_timeout_without_a_request() -> None:
    gateway = FakeGateway()

    message = _error(_call(gateway, "wait_job", {"job_id": "j_1", "timeout_s": -1}))

    assert "timeout" in message
    assert gateway.calls == []


def test_wait_job_on_a_running_job_adds_a_progress_summary() -> None:
    class LiveGateway(FakeGateway):
        def get(self, path: str, **params: Any) -> dict:
            if path.endswith("/progress"):
                self.calls.append(("GET", path, params))
                return {
                    "job": "j_1",
                    "status": "running",
                    "attempt": {
                        "n": 1,
                        "route": "a/main",
                        "elapsed_s": 12,
                        "last_signal": "output",
                        "last_signal_age_s": 1,
                        "idle_left_s": 590,
                        "cap_left_s": 14300,
                        "tail": "first\nsecond line",
                    },
                }
            return super().get(path, **params)

    gateway = LiveGateway()

    payload = _payload(_call(gateway, "wait_job", {"job_id": "j_1", "timeout_s": 0}))

    assert payload["progress"] == {
        "route": "a/main",
        "elapsed_s": 12,
        "last_signal": "output",
        "tail_line": "second line",
    }
    assert ("GET", "/api/v1/jobs/j_1/progress", {}) in gateway.calls


def test_wait_job_progress_summary_skipped_when_nothing_runs() -> None:
    class DoneGateway(FakeGateway):
        def get(self, path: str, **params: Any) -> dict:
            if path.endswith("/progress"):
                return {"job": "j_1", "status": "running", "attempt": None}
            return super().get(path, **params)

    payload = _payload(_call(DoneGateway(), "wait_job", {"job_id": "j_1", "timeout_s": 0}))

    assert "progress" not in payload


def _job_answer() -> dict[str, Any]:
    return {
        "id": "j_1",
        "status": "completed",
        "route": "opencode-cli/glm-5.3",
        "reason": "most capacity",
        "effort": None,
        "text": "A long result",
        "resume_of": None,
        "resumed": False,
        "work_state": "needs_input",
        "work_state_inputs": ["choose the output directory"],
        "work_state_provenance": "footer_unverified",
        "changed_files": ["src/example.py"],
        "no_changes": False,
        "error": None,
        "log_tail": "executor output",
        "attempts": [
            {
                "n": 1,
                "route": "opencode-cli/glm-5.3",
                "pool": "opencode-go",
                "started_at": "2026-11-25T12:00:00+00:00",
                "finished_at": "2026-11-25T12:01:00+00:00",
                "outcome": "ok",
                "duration_s": 60.0,
                "tokens_in": 10,
                "tokens_out": 20,
                "cost_usd": 0.01,
                "patch_unavailable": None,
                "timeout_kind": None,
                "observed_model": "glm-5.3",
                "model_evidence": "reported",
                "session_id": None,
                "effort_sent": None,
                "effort_not_sent_reason": None,
                "resumed": False,
            }
        ],
        "created_at": "2026-11-25T12:00:00+00:00",
        "finished_at": "2026-11-25T12:01:00+00:00",
    }


@pytest.mark.parametrize("name", ["wait_job", "job_result"])
def test_job_tools_return_file_metadata_without_text(name: str) -> None:
    gateway = FakeGateway()
    gateway.answer = {
        **_job_answer(),
        "text": None,
        "result_path": "report.md",
        "result_size": 1024,
        "result_head": "summary",
    }

    payload = _payload(_call(gateway, name, {"job_id": "j_1", "include_text": False}))

    assert gateway.calls[0][2]["include_text"] is False
    assert payload["text"] is None
    assert payload["result_path"] == "report.md"
    assert payload["result_size"] == 1024
    assert payload["result_head"] == "summary"


@pytest.mark.parametrize("name", ["wait_job", "job_result"])
def test_job_tools_return_compact_results_by_default(name: str) -> None:
    gateway = FakeGateway()
    gateway.answer = _job_answer()

    payload = _payload(_call(gateway, name, {"job_id": "j_1"}))

    assert payload == {
        "id": "j_1",
        "status": "completed",
        "route": "opencode-cli/glm-5.3",
        "text": "A long result",
        "changed_files": ["src/example.py"],
        "changed_files_total": 1,
        "no_changes": False,
        "error": None,
        "resume_of": None,
        "resumed": False,
    }


@pytest.mark.parametrize("name", ["wait_job", "job_result"])
def test_job_tools_omit_no_changes_when_the_api_omits_it(name: str) -> None:
    gateway = FakeGateway()
    gateway.answer = _job_answer()
    gateway.answer.pop("no_changes")

    payload = _payload(_call(gateway, name, {"job_id": "j_1"}))

    assert "no_changes" not in payload


@pytest.mark.parametrize("name", ["wait_job", "job_result"])
def test_job_tools_include_a_same_model_review_flag(name: str) -> None:
    gateway = FakeGateway()
    gateway.answer = {**_job_answer(), "same_model": True}

    payload = _payload(_call(gateway, name, {"job_id": "j_1"}))

    assert payload["same_model"] is True


@pytest.mark.parametrize("name", ["wait_job", "job_result"])
def test_job_tools_include_structured_review_findings_and_counts(name: str) -> None:
    gateway = FakeGateway()
    findings = [
        {
            "severity": "blocker",
            "category": "correctness",
            "claim": "empty input is accepted",
            "evidence": {"files": [], "commands": []},
            "status": "unverified",
        }
    ]
    gateway.answer = {
        **_job_answer(),
        "review_findings": findings,
        "blockers": 0,
        "with_evidence": 0,
        "without_evidence": 1,
    }

    payload = _payload(_call(gateway, name, {"job_id": "j_1"}))

    assert payload["review_findings"] == findings
    assert payload["blockers"] == 0
    assert payload["with_evidence"] == 0
    assert payload["without_evidence"] == 1


@pytest.mark.parametrize("name", ["wait_job", "job_result"])
@pytest.mark.parametrize(("total", "as_tuple"), [(20, False), (25, False), (25, True)])
def test_job_tools_cap_compact_changed_files(name: str, total: int, as_tuple: bool) -> None:
    gateway = FakeGateway()
    changed_files = [f"src/file_{index}.py" for index in range(total)]
    gateway.answer = {
        **_job_answer(),
        "changed_files": tuple(changed_files) if as_tuple else changed_files,
    }

    if as_tuple:
        # JSON serialization turns tuples into arrays, so check the tool's return value.
        tool = mcp_server.build_server(gateway)._tool_manager.get_tool(name)
        assert tool is not None
        payload = tool.fn(job_id="j_1")
        if inspect.isawaitable(payload):  # wait_job is an async tool
            payload = anyio.run(lambda: payload)
    else:
        payload = _payload(_call(gateway, name, {"job_id": "j_1"}))

    assert payload["changed_files"] == changed_files[:20]
    assert payload["changed_files_total"] == total


@pytest.mark.parametrize("name", ["wait_job", "job_result"])
def test_job_tools_return_the_last_20_log_lines_for_failed_jobs(name: str) -> None:
    gateway = FakeGateway()
    gateway.answer = {
        **_job_answer(),
        "status": "failed",
        "text": None,
        "changed_files": None,
        "error": {"code": "executor_failed", "message": "executor exited"},
        "log_tail": "\n".join(f"line {line}" for line in range(30)),
    }

    payload = _payload(_call(gateway, name, {"job_id": "j_1"}))

    assert payload["log_tail"] == "\n".join(f"line {line}" for line in range(10, 30))
    assert payload["changed_files"] is None
    assert payload["changed_files_total"] is None
    assert payload["error"] == {"code": "executor_failed", "message": "executor exited"}
    assert "attempts" not in payload


@pytest.mark.parametrize("name", ["wait_job", "job_result"])
def test_job_tools_verbose_returns_full_results(name: str) -> None:
    gateway = FakeGateway()
    answer = {**_job_answer(), "changed_files": [f"src/file_{index}.py" for index in range(25)]}
    gateway.answer = answer
    tools = {tool.name: tool for tool in _tools(gateway)}

    assert "verbose" in tools[name].input_schema["properties"]
    payload = _payload(_call(gateway, name, {"job_id": "j_1", "verbose": True}))

    assert payload == answer


def _list_answer() -> dict[str, Any]:
    return {
        "jobs": [
            {
                "id": "j_1",
                "status": "failed",
                "route": "opencode-cli/glm-5.3",
                "effort": None,
                "mode": "write",
                "caller": "claude-code",
                "created_at": "2026-11-25T12:00:00+00:00",
                "finished_at": "2026-11-25T12:01:00+00:00",
                "error": {"code": "timeout", "message": "job timed out"},
                "resume_of": None,
                "resumed": False,
                "changed_files": None,
                "prompt": "Describe the repository",
                "text": "A long result",
                "log_tail": "executor output",
                "attempts": [
                    {
                        "n": 1,
                        "route": "opencode-cli/glm-5.3",
                        "pool": "opencode-go",
                        "started_at": "2026-11-25T12:00:00+00:00",
                        "finished_at": "2026-11-25T12:01:00+00:00",
                        "outcome": "ok",
                        "duration_s": 60.0,
                        "tokens_in": 10,
                        "tokens_out": 20,
                        "cost_usd": 0.01,
                        "patch_unavailable": None,
                        "timeout_kind": None,
                        "observed_model": "glm-5.3",
                        "model_evidence": "reported",
                        "session_id": None,
                        "effort_sent": None,
                        "effort_not_sent_reason": None,
                        "resumed": False,
                    }
                ],
            }
        ],
        "outer": "preserved",  # stands for any outer key
    }


def test_list_jobs_returns_compact_jobs_by_default() -> None:
    gateway = FakeGateway()
    gateway.answer = _list_answer()

    payload = _payload(_call(gateway, "list_jobs", {}))

    assert payload == {
        "jobs": [
            {
                "id": "j_1",
                "status": "failed",
                "route": "opencode-cli/glm-5.3",
                "mode": "write",
                "caller": "claude-code",
                "created_at": "2026-11-25T12:00:00+00:00",
                "finished_at": "2026-11-25T12:01:00+00:00",
                "error_code": "timeout",
            }
        ],
        "outer": "preserved",
    }


def test_list_jobs_verbose_returns_full_jobs() -> None:
    gateway = FakeGateway()
    gateway.answer = _list_answer()
    tools = {tool.name: tool for tool in _tools(gateway)}

    assert "verbose" in tools["list_jobs"].input_schema["properties"]
    payload = _payload(_call(gateway, "list_jobs", {"verbose": True}))

    assert payload == _list_answer()


def test_list_jobs_missing_error_returns_null_error_code() -> None:
    gateway = FakeGateway()
    gateway.answer = _list_answer()
    del gateway.answer["jobs"][0]["error"]

    payload = _payload(_call(gateway, "list_jobs", {}))

    assert payload["jobs"][0]["error_code"] is None


def test_list_jobs_offers_the_tier_source_filter() -> None:
    """A client picks the jobs no source was sure about with `tier_source="needs_triage"`."""
    tools = {tool.name: tool for tool in _tools(FakeGateway())}

    assert "tier_source" in tools["list_jobs"].input_schema["properties"]


@pytest.mark.parametrize(
    ("name", "arguments", "call"),
    [
        ("job_result", {"job_id": "j_1"}, ("GET", "/api/v1/jobs/j_1", {})),
        ("cancel_job", {"job_id": "j_1"}, ("POST", "/api/v1/jobs/j_1/cancel", None)),
        ("status", {}, ("GET", "/api/v1/snapshot", {})),
        (
            "list_jobs",
            {"status": "completed", "limit": 5},
            ("GET", "/api/v1/jobs", {"status": "completed", "limit": 5}),
        ),
        (
            "list_jobs",
            {"status": "completed", "tier_source": "needs_triage"},
            (
                "GET",
                "/api/v1/jobs",
                {"status": "completed", "tier_source": "needs_triage", "limit": 20},
            ),
        ),
        (
            "advice",
            {"tier": "cheap", "caller": "claude-code"},
            ("GET", "/api/v1/advice", {"tier": "cheap", "caller": "claude-code"}),
        ),
        (
            "advice",
            {"mode": "write"},
            ("GET", "/api/v1/advice", {"tier": "standard", "mode": "write"}),
        ),
    ],
)
def test_tool_maps_to_api(name: str, arguments: dict, call: tuple) -> None:
    gateway = FakeGateway()
    if name == "list_jobs":
        gateway.answer = {"jobs": []}

    _payload(_call(gateway, name, arguments))

    method, path, params = gateway.calls[0]
    assert (method, path) == call[:2]
    if call[2] is None:
        assert not params
    else:
        assert {key: value for key, value in params.items() if value is not None} == call[2]


def test_status_adds_checks_that_are_not_ok() -> None:
    gateway = FakeGateway()
    answers = {
        "/api/v1/snapshot": SNAPSHOT,
        "/api/v1/health": {
            "status": "fail",
            "checks": [
                {
                    "id": "classifier:lfm3",
                    "status": "fail",
                    "reason": "all failed",
                    "since": None,
                    "last_ok": None,
                    "details": {},
                },
                {
                    "id": "classifier:tev1",
                    "status": "ok",
                    "reason": "fine",
                    "since": None,
                    "last_ok": None,
                    "details": {},
                },
            ],
        },
    }
    gateway.get = lambda path, **params: answers[path]  # type: ignore[method-assign]

    payload = _payload(_call(gateway, "status", {}))

    assert payload == {
        **SNAPSHOT,
        "health": {
            "status": "fail",
            "checks": [
                {
                    "id": "classifier:lfm3",
                    "status": "fail",
                    "reason": "all failed",
                    "since": None,
                    "last_ok": None,
                    "details": {},
                }
            ],
        },
    }


def test_status_without_health_endpoint_returns_the_snapshot() -> None:
    gateway = FakeGateway()

    def get(path: str, **params: Any) -> dict:
        if path == "/api/v1/health":
            raise GatewayError(404, "not_found", "not found")
        return SNAPSHOT

    gateway.get = get  # type: ignore[method-assign]

    assert _payload(_call(gateway, "status", {})) == SNAPSHOT


def test_rate_job_posts_the_rating() -> None:
    gateway = FakeGateway()

    _call(
        gateway,
        "rate_job",
        {"job_id": "j_1", "value": "good", "should_tier": "cheap", "note": "fine"},
    )

    method, path, body = gateway.calls[0]
    assert (method, path) == ("POST", "/api/v1/jobs/j_1/rating")
    assert body == {"value": "good", "should_tier": "cheap", "note": "fine"}


def test_rate_job_returns_compact_response() -> None:
    gateway = FakeGateway()
    rating = {
        "job_id": "j_1",
        "value": "good",
        "should_tier": "cheap",
        "by": None,
        "note_sha256": None,
        "note_chars": None,
        "at": "2026-11-25T12:00:00+00:00",
    }
    gateway.answer = {
        "id": "j_1",
        "status": "completed",
        "rating": rating,
        "prompt": "Describe the repository",
        "text": "A long result",
        "attempts": [
            {
                "n": 1,
                "route": "opencode-cli/glm-5.3",
                "pool": "opencode-go",
                "started_at": "2026-11-25T12:00:00+00:00",
                "finished_at": "2026-11-25T12:01:00+00:00",
                "outcome": "ok",
                "duration_s": 60.0,
                "tokens_in": 10,
                "tokens_out": 20,
                "cost_usd": 0.01,
                "patch_unavailable": None,
                "timeout_kind": None,
                "observed_model": "glm-5.3",
                "model_evidence": "reported",
                "session_id": None,
                "effort_sent": None,
                "effort_not_sent_reason": None,
                "resumed": False,
            }
        ],
    }

    payload = _payload(_call(gateway, "rate_job", {"job_id": "j_1", "value": "good"}))

    assert payload == {"id": "j_1", "status": "completed", "rating": rating}


def test_rate_job_omits_empty_fields() -> None:
    gateway = FakeGateway()

    _call(gateway, "rate_job", {"job_id": "j_1", "value": "good"})

    assert gateway.calls[0][2] == {"value": "good"}


def test_gateway_error_keeps_code_and_message() -> None:
    gateway = FakeGateway()
    gateway.error = GatewayError(422, "cwd_not_allowed", "directory is not in allowed_roots")

    message = _error(_call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/x"}))

    assert "cwd_not_allowed" in message
    assert "directory is not in allowed_roots" in message


def test_unavailable_gateway_is_a_tool_error() -> None:
    gateway = FakeGateway()
    gateway.error = GatewayUnavailable("gateway unavailable")

    message = _error(_call(gateway, "status", {}))

    assert "gateway unavailable" in message
    assert "agent-router serve" in message


def test_rejected_token_is_a_tool_error() -> None:
    gateway = FakeGateway()
    gateway.error = GatewayError(401, "unauthorized", "bad token")

    assert "rejected the token" in _error(_call(gateway, "status", {}))


def test_mcp_command_uses_the_client_token(
    home: Path, config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.delenv("AGENT_ROUTER_URL", raising=False)
    tokens = ensure_tokens(home)
    seen: dict[str, Any] = {}

    def make_client(base_url: str, token: str):
        seen["url"], seen["token"] = base_url, token
        return FakeGateway()

    monkeypatch.setattr(cli_common, "make_client", make_client)
    monkeypatch.setattr(mcp_server, "serve", lambda gateway: seen.setdefault("served", gateway))

    result = CliRunner().invoke(cli.app, ["mcp"])

    assert result.exit_code == 0, result.output
    assert seen["token"] == tokens.client
    assert seen["token"] != tokens.admin
    assert seen["url"].startswith("http://127.0.0.1:")
    assert isinstance(seen["served"], FakeGateway)
    assert result.output == ""  # stdout belongs to the MCP protocol


def test_serve_runs_over_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    transports: list[str] = []
    monkeypatch.setattr(MCPServer, "run", lambda self, transport: transports.append(transport))

    mcp_server.serve(FakeGateway())

    assert transports == ["stdio"]


def test_mcp_command_answers_initialize_on_stdout(home: Path, config) -> None:
    ensure_tokens(home)
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }
    env = {**os.environ, "AGENT_ROUTER_HOME": str(home)}
    env.pop("AGENT_ROUTER_URL", None)
    code = "import sys; sys.argv = ['agent-router', 'mcp']; from agent_router.cli import app; app()"

    done = subprocess.run(
        [sys.executable, "-c", code],
        input=json.dumps(request) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=120,
    )

    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines, done.stderr
    answer = json.loads(lines[0])
    assert answer["id"] == 1
    assert answer["result"]["serverInfo"]["name"] == "agent-router"


def test_stdio_subprocess_returns_schemas_annotations_and_structured_errors(
    home: Path, config
) -> None:
    ensure_tokens(home)
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from agent_router.cli import main; main()", "mcp"],
        env={"AGENT_ROUTER_HOME": str(home)},
    )

    async def main(port: int):
        parameters.env["AGENT_ROUTER_URL"] = f"http://127.0.0.1:{port}"
        with anyio.fail_after(60):
            async with Client(stdio_client(parameters)) as client:
                tools = (await client.list_tools()).tools
                result = await client.call_tool("status", {})
        return tools, result

    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        tools, result = anyio.run(main, unused.getsockname()[1])

    assert_tool_declarations(tools)
    assert result.is_error is True
    assert result.structured_content == {
        "code": "gateway_unavailable",
        "message": "gateway unavailable: check that agent-router serve is running",
        "retryable": True,
    }
    assert result.content[0].text == (
        "Error executing tool status: gateway unavailable: check that agent-router serve is running"
    )


def test_docs_name_the_server_before_variadic_env() -> None:
    # `--env` takes several values, so a name after it is parsed as one more variable
    docs = Path(__file__).resolve().parent.parent / "docs" / "MCP.md"
    commands = [
        line.strip()
        for line in docs.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("claude mcp add")
    ]

    assert commands
    for command in commands:
        assert command.startswith("claude mcp add agent-router "), command


def test_mcp_docs_cover_opencode_schema() -> None:
    text = (Path(__file__).resolve().parent.parent / "docs" / "MCP.md").read_text(encoding="utf-8")

    assert "opencode mcp add agent-router" in text
    assert '"type": "local"' in text
    assert '"command": ["agent-router", "mcp"]' in text
    opencode = text[text.index("### OpenCode") : text.index("### Cline")]
    assert '"servers": {' in opencode
    assert '"enabled"' not in opencode


def test_submit_job_sends_prefer_routes() -> None:
    gateway = FakeGateway()

    _call(
        gateway,
        "submit_job",
        {"prompt": "p", "cwd": "C:/work/repo", "prefer_routes": ["opencode-cli/glm-5.3"]},
    )

    assert gateway.calls[0][2]["prefer_routes"] == ["opencode-cli/glm-5.3"]


def test_tools_describe_the_two_routing_modes() -> None:
    tools = {tool.name: tool for tool in _tools(FakeGateway())}

    submit = tools["submit_job"].description
    assert "two modes" in submit
    assert "routing_override" in submit
    assert "gateway's own choice" in tools["advice"].description
    assert "before pinning" in tools["advice"].description
    assert "during a long batch" in tools["advice"].description
    assert "pool_summary" in tools["advice"].description
    assert "full window detail per pool" in tools["status"].description
    properties = tools["submit_job"].input_schema["properties"]
    assert "whole choice" in properties["route"]["description"]
    assert "pace, tier and reserve" in properties["route"]["description"]
    assert "Exhausted windows" in properties["route"]["description"]
    assert "Call advice first" in properties["exclude_pools"]["description"]
    assert "change files in the working directory" in properties["mode"]["description"]
    for tool in tools.values():
        assert tool.description
        properties = tool.input_schema.get("properties", {})
        assert all(prop.get("description") for prop in properties.values())


def test_advice_returns_pool_summary() -> None:
    gateway = FakeGateway()
    gateway.answer = {
        "tier": "standard",
        "mode": None,
        "pool_summary": {
            "kimi-code": [
                {"id": "month", "used": 0.6, "expected": 0.5, "lag": -0.1, "resets_at": None}
            ]
        },
        "chosen": [],
        "excluded": [],
        "preferred": [],
        "note": None,
        "status": "ok",
        "running_jobs": [],
    }

    assert _payload(_call(gateway, "advice", {})) == gateway.answer


def test_advice_sends_prefer_routes() -> None:
    gateway = FakeGateway()

    _call(gateway, "advice", {"prefer_routes": ["opencode-cli/glm-5.3"]})

    assert gateway.calls[0][2]["prefer_routes"] == ["opencode-cli/glm-5.3"]


def test_submit_job_generates_a_request_id() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo"})

    assert re.fullmatch(r"[0-9a-f]{32}", gateway.calls[0][2]["request_id"])


def test_submit_job_sends_the_given_request_id() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo", "request_id": "my-id"})

    assert gateway.calls[0][2]["request_id"] == "my-id"


def test_submit_job_retries_a_lost_submit_with_the_same_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(mcp_server, "retry_pause", pauses.append)
    gateway = FakeGateway()
    failures = [GatewayUnavailable("gateway unavailable")] * 2
    plain_post = gateway.post

    def flaky_post(path: str, body: dict | None = None) -> dict:
        if failures:
            gateway.calls.append(("POST", path, body))
            raise failures.pop()
        return plain_post(path, body)

    gateway.post = flaky_post  # type: ignore[method-assign]

    _payload(_call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo"}))

    assert len(gateway.calls) == 3
    assert len({body["request_id"] for _, _, body in gateway.calls}) == 1
    assert len(pauses) == 2


def test_submit_job_forwards_an_empty_request_id() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo", "request_id": ""})

    assert gateway.calls[0][2]["request_id"] == ""


def test_submit_job_sends_the_kind() -> None:
    gateway = FakeGateway()

    _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/work/repo", "kind": "research"})

    assert gateway.calls[0][2]["kind"] == "research"


def test_submit_job_describes_the_kind() -> None:
    tools = {tool.name: tool for tool in _tools(FakeGateway())}
    description = tools["submit_job"].input_schema["properties"]["kind"]["description"]

    for kind in ("code", "review", "research", "other"):
        assert kind in description


def test_submit_job_rejects_another_kind_with_review_of() -> None:
    gateway = FakeGateway()

    message = _error(
        _call(
            gateway,
            "submit_job",
            {"prompt": "p", "cwd": "C:/work/repo", "kind": "code", "review_of": "j_1"},
        )
    )

    assert "review_of" in message

    assert gateway.calls == []
