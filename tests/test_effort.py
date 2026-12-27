"""Per-job reasoning effort: request mapping, invocation, persistence and export."""

from __future__ import annotations

import csv
import json
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from agent_router.adapters.kimi import KimiAdapter
from agent_router.adapters.zcode import DEFAULT_PROVIDER, ZCodeAdapter
from agent_router.api import job_json
from agent_router.export import export
from agent_router.registry import HarnessSpec, load_harness
from agent_router.runner import ResolvedExecutable
from helpers import requires_git
from test_dispatcher import ROUTES, ImmediateExecutor, Rig, ScriptAdapter, Step, route

EXE = ResolvedExecutable(Path("bin") / "tool.exe", False)
PROMPT_FILE = Path("jobs") / "j_1" / "prompt.md"
EFFORTS = ("low", "medium", "high", "max")
pytestmark = requires_git


@pytest.fixture
def make_rig(tmp_path, home, store, jobstore, clock, register_harness):
    register_harness("fake", HarnessSpec("fake", ScriptAdapter(), ("fake",), "journal"))
    register_harness("fake2", HarnessSpec("fake2", ScriptAdapter(), ("fake2",), "journal"))
    rigs = []

    def build(executor=None, routes=ROUTES, **tasks):
        rig = Rig(
            tmp_path,
            home,
            store,
            jobstore,
            clock,
            executor or ImmediateExecutor(),
            routes,
            **tasks,
        )
        rigs.append(rig)
        return rig

    yield build
    for rig in rigs:
        rig.close()


def real_rig(make_rig, backend: str, model: str, stdout: str = ""):
    rig = make_rig(routes=(route("effort/test", "pool-a", 5, backend=backend, model=model),))
    spec = load_harness(backend)
    if backend == "kimi":
        spec = replace(spec, adapter=KimiAdapter(rig.home / "kimi-home"))
    elif backend == "zcode":
        spec = replace(spec, adapter=ZCodeAdapter(rig.home / "zcode-home"))
    rig.dispatcher.harnesses[backend] = spec
    rig.runner.add(Step(stdout))
    return rig


def write_catalog(path: Path, values: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "provider": {
                    "models": {
                        "model": {"reasoning_options": [{"type": "effort", "values": values}]}
                    }
                }
            }
        ),
        encoding="utf-8",
    )


def zcode_stdout(level: str) -> str:
    return "\n".join(
        json.dumps(event)
        for event in (
            {
                "type": "turn.started",
                "payload": {
                    "intent": {
                        "modelSelection": {
                            "providerId": DEFAULT_PROVIDER,
                            "modelId": "GLM-5.4",
                            "options": {"reasoningLevel": level},
                        }
                    }
                },
            },
            {"type": "result", "response": "done", "sessionId": "session-1"},
        )
    )


@pytest.mark.parametrize("effort", EFFORTS)
def test_request_effort_is_passed_to_codex_as_a_config_override(make_rig, effort: str) -> None:
    rig = real_rig(make_rig, "codex", "gpt-test")

    job = rig.submit(rig.plain(), route="effort/test", effort=effort)
    rig.tick(2)

    argv = rig.runner.calls[0].inv.argv
    index = argv.index("model_reasoning_effort=" + effort)
    assert argv[index - 1] == "-c"
    assert rig.attempts(job)[0].effort_sent == effort


@pytest.mark.parametrize("effort", EFFORTS)
def test_request_effort_is_passed_to_kimi_in_the_environment_of_one_invocation(
    make_rig, monkeypatch: pytest.MonkeyPatch, effort: str
) -> None:
    monkeypatch.delenv("KIMI_MODEL_THINKING_EFFORT", raising=False)
    rig = real_rig(make_rig, "kimi", "kimi-code/k3")

    rig.submit(rig.plain(), route="effort/test", effort=effort)
    rig.tick(2)

    invocation = rig.runner.calls[0].inv
    assert invocation.env["KIMI_MODEL_THINKING_EFFORT"] == effort
    assert "KIMI_MODEL_THINKING_EFFORT" not in os.environ


@pytest.mark.parametrize("effort", EFFORTS)
def test_request_effort_selects_an_opencode_variant_the_model_lists(
    make_rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, effort: str
) -> None:
    catalog = tmp_path / "models.json"
    write_catalog(catalog, list(EFFORTS))
    monkeypatch.setattr("agent_router.adapters.effort.OPENCODE_CATALOG", catalog)
    rig = real_rig(make_rig, "opencode", "provider/model#low")

    job = rig.submit(rig.plain(), route="effort/test", effort=effort)
    rig.tick(2)

    argv = rig.runner.calls[0].inv.argv
    assert argv[argv.index("--model") + 1] == f"provider/model#{effort}"
    assert rig.attempts(job)[0].effort_sent == effort


@pytest.mark.parametrize("case", ["no_variant", "missing", "malformed"])
def test_request_effort_is_not_sent_when_the_opencode_catalog_has_no_such_variant_or_cannot_be_read(
    make_rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    catalog = tmp_path / "models.json"
    if case == "no_variant":
        write_catalog(catalog, ["low"])
    elif case == "malformed":
        catalog.write_text("not json", encoding="utf-8")
    monkeypatch.setattr("agent_router.adapters.effort.OPENCODE_CATALOG", catalog)
    rig = real_rig(make_rig, "opencode", "provider/model")

    job = rig.submit(rig.plain(), route="effort/test", effort="high")
    rig.tick(2)

    argv = rig.runner.calls[0].inv.argv
    assert argv[argv.index("--model") + 1] == "provider/model"
    attempt = rig.attempts(job)[0]
    assert attempt.effort_sent is None
    expected = (
        "opencode model catalog has no high variant for provider/model"
        if case == "no_variant"
        else "opencode model catalog could not be read"
    )
    assert attempt.effort_not_sent_reason == expected


@pytest.mark.parametrize("effort", ["low", "high", "max"])
def test_request_effort_replaces_the_zcode_level_and_turn_started_confirms_it(
    make_rig, effort: str
) -> None:
    rig = real_rig(make_rig, "zcode", "GLM-5.4$low", zcode_stdout(effort))

    job = rig.submit(rig.plain(), route="effort/test", effort=effort)
    rig.tick(2)

    assert rig.status(job) == "completed"
    attempt = rig.attempts(job)[0]
    assert attempt.effort_sent == effort
    assert attempt.observed_model == f"GLM-5.4${effort}"
    config_file = Path(rig.runner.calls[0].inv.env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"])
    selection = json.loads(config_file.read_text(encoding="utf-8"))["config"][
        "defaultModelSelection"
    ]
    assert selection["options"]["reasoningLevel"] == effort


def test_request_effort_medium_is_not_sent_to_zcode_and_the_record_says_why(make_rig) -> None:
    rig = real_rig(make_rig, "zcode", "GLM-5.4$low", zcode_stdout("low"))

    job = rig.submit(rig.plain(), route="effort/test", effort="medium")
    rig.tick(2)

    assert rig.status(job) == "completed"
    stored = rig.job(job)
    attempt = rig.attempts(job)[0]
    assert stored.request.effort == "medium"
    assert attempt.effort_sent is None
    assert attempt.effort_not_sent_reason == "zcode has no medium reasoning level"
    config_file = Path(rig.runner.calls[0].inv.env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"])
    assert "low" in config_file.read_text(encoding="utf-8")


def test_request_without_effort_keeps_the_invocation_of_today(make_rig) -> None:
    rig = make_rig()

    job = rig.submit(rig.plain())
    rig.tick(2)

    invocation = rig.runner.calls[0].inv
    assert invocation.argv == (str(Path("/opt/harness/fake")), "read", "model-x")
    assert set(invocation.env) == {"AGENT_ROUTER_TOKEN", "AGENT_ROUTER_JOB_TOKEN"}
    attempt = rig.attempts(job)[0]
    assert attempt.effort_sent is None
    assert attempt.effort_not_sent_reason is None


def test_job_record_and_export_carry_the_requested_and_the_sent_effort(
    make_rig, tmp_path: Path
) -> None:
    rig = real_rig(make_rig, "codex", "gpt-test")

    job = rig.submit(rig.plain(), route="effort/test", effort="max")
    rig.tick(2)

    stored = rig.job(job)
    attempt = rig.attempts(job)[0]
    assert stored.request.effort == "max"
    assert attempt.effort_sent == "max"
    record = job_json(stored, [attempt])
    assert record["effort"] == "max"
    assert record["attempts"][0]["effort_sent"] == "max"
    assert record["attempts"][0]["effort_not_sent_reason"] is None

    since = rig.clock.now() - timedelta(days=1)
    export(rig.store.path, tmp_path / "json", since, None, "jsonl")
    exported = json.loads((tmp_path / "json" / "jobs.jsonl").read_text(encoding="utf-8"))
    exported_attempt = exported["attempts"][0]
    assert exported_attempt["effort_requested"] == "max"
    assert exported_attempt["effort_sent"] == "max"
    assert exported_attempt["effort"] == "max"

    export(rig.store.path, tmp_path / "csv", since, None, "csv")
    with (tmp_path / "csv" / "jobs.csv").open(encoding="utf-8", newline="") as stream:
        row = next(csv.DictReader(stream))
    assert row["attempt_effort_requested"] == "max"
    assert row["attempt_effort_sent"] == "max"
    assert row["attempt_effort"] == "max"


@pytest.mark.parametrize("backend", ["cline", "claude"])
@pytest.mark.parametrize("effort", EFFORTS)
def test_request_effort_uses_the_cline_or_claude_option(backend: str, effort: str) -> None:
    invocation = load_harness(backend).adapter.build(
        "TEXT", "read", "provider/model", EXE, PROMPT_FILE, effort=effort
    )

    option = "--thinking" if backend == "cline" else "--effort"
    sent = "xhigh" if backend == "cline" and effort == "max" else effort
    index = invocation.argv.index(option)
    assert invocation.argv[index + 1] == sent
