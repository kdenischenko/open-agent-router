"""ZCode CLI adapter: command construction and parsing of recorded stream-json output."""

from __future__ import annotations

import json
from dataclasses import replace
from importlib import metadata
from pathlib import Path

import pytest

from agent_router.adapters.base import MAX_ARG_CHARS, ModelObservation, RunOutcome
from agent_router.adapters.zcode import BUILTIN_CONFIG, CORE, ZCodeAdapter
from agent_router.registry import HARNESS_GROUP, load_harness
from agent_router.runner import ResolvedExecutable, check_shim_args

FIXTURES = Path(__file__).parent / "fixtures"
EXE = ResolvedExecutable(Path("bin") / "ZCode.exe", False)
SHIM = ResolvedExecutable(Path("bin") / "zcode.cmd", True)
PROVIDER = "account:zai-individual-coding-plan"
READ_SESSION = "sess_00000000-0000-4000-8000-000000000001"
WRITE_SESSION = "sess_00000000-0000-4000-8000-000000000002"
OTHER_SESSION = "sess_00000000-0000-4000-8000-000000000004"
HANDOVER_PLAN = (
    "Create `y.txt` in the working directory with the text `OK`, then read it back to check."
)
DIAGNOSTIC = "ZCode Built-in skipped (not-due)\n"


def adapter() -> ZCodeAdapter:
    return load_harness("zcode").adapter


def sample(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def build(
    tmp_path: Path,
    text: str = "TEXT ONE",
    mode: str = "read",
    model: str = "GLM-5.3-Flash$low",
    exe: ResolvedExecutable = EXE,
) -> tuple[object, Path, Path]:
    """The invocation, the job's prompt file and the profile the jobs run under."""
    home = tmp_path / "gateway" / "zcode-home"
    prompt_file = tmp_path / "jobs" / "j_1" / "prompt.md"
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    return ZCodeAdapter(home).build(text, mode, model, exe, prompt_file), prompt_file, home


def test_zcode_registered() -> None:
    names = {entry.name for entry in metadata.entry_points(group=HARNESS_GROUP)}
    assert "zcode" in names
    spec = load_harness("zcode")
    assert spec.spend == "journal"
    assert spec.executables == ("zcode",)
    assert spec.min_version == "0.18.4"
    assert spec.adapter.name == "zcode"
    assert spec.adapter.reports_progress is True
    assert spec.adapter.quiet_while_working is True


@pytest.mark.parametrize(("mode", "zcode_mode"), [("read", "plan"), ("write", "yolo")])
def test_build_runs_the_core_with_the_mode_and_an_isolated_profile(
    tmp_path: Path, mode: str, zcode_mode: str
) -> None:
    inv, prompt_file, home = build(tmp_path, mode=mode)
    core = str(EXE.path.parent / CORE)
    builtin = str(EXE.path.parent / BUILTIN_CONFIG)
    (config_file,) = tuple(prompt_file.parent.glob("zcode-model-*.json"))

    assert inv.argv == (
        str(EXE.path),
        core,
        "-p",
        "TEXT ONE",
        "--mode",
        zcode_mode,
        "--output-format",
        "stream-json",
        "--no-color",
    )
    assert inv.stdin_text is None
    assert inv.env == {
        "ELECTRON_RUN_AS_NODE": "1",
        "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE": builtin,
        "ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE": builtin,
        "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE": str(config_file),
        "USERPROFILE": str(home),
    }
    # the sign-in of the CLI comes from the gateway's environment and is never set here
    assert not any(name.startswith("ZCODE_CREDENTIAL") for name in inv.env)


def test_build_writes_the_model_selection_in_the_canonical_shape(tmp_path: Path) -> None:
    _, prompt_file, _ = build(tmp_path)
    (config_file,) = tuple(prompt_file.parent.glob("zcode-model-*.json"))
    text = config_file.read_text(encoding="utf-8")

    assert json.loads(text) == {
        "schemaVersion": 1,
        "config": {
            "providerConfigRules": {"providerRules": []},
            "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
            "defaultModelSelection": {
                "providerId": PROVIDER,
                "modelId": "GLM-5.3-Flash",
                "options": {"reasoningLevel": "low"},
            },
        },
    }
    # ZCode rewrites a provider config that is not in its canonical key order
    assert text == (
        '{"schemaVersion":1,"config":{"providerConfigRules":{"providerRules":[]},'
        '"modelConfigRules":{"providerModelRules":[],"manualProviderModelRules":[]},'
        '"defaultModelSelection":{"providerId":"account:zai-individual-coding-plan",'
        '"modelId":"GLM-5.3-Flash","options":{"reasoningLevel":"low"}}}}'
    )


@pytest.mark.parametrize(
    ("model", "provider", "model_id", "level"),
    [
        ("GLM-5.4$high", PROVIDER, "GLM-5.4", "high"),
        ("GLM-5.3", PROVIDER, "GLM-5.3", "max"),  # without a level ZCode runs at max
        (
            "account:zai-team-coding-plan/GLM-5.3$low",
            "account:zai-team-coding-plan",
            "GLM-5.3",
            "low",
        ),
    ],
)
def test_build_reads_provider_model_and_level(
    tmp_path: Path, model: str, provider: str, model_id: str, level: str
) -> None:
    _, prompt_file, _ = build(tmp_path, model=model)
    (config_file,) = tuple(prompt_file.parent.glob("zcode-model-*.json"))
    selection = json.loads(config_file.read_text(encoding="utf-8"))["config"][
        "defaultModelSelection"
    ]

    assert selection == {
        "providerId": provider,
        "modelId": model_id,
        "options": {"reasoningLevel": level},
    }


def test_build_gives_each_model_its_own_file(tmp_path: Path) -> None:
    _, prompt_file, _ = build(tmp_path, model="GLM-5.4$low")
    _, prompt_file, _ = build(tmp_path, model="GLM-5.4$high")
    files = sorted(prompt_file.parent.glob("zcode-model-*.json"))

    assert len(files) == 2
    assert len({file.read_text(encoding="utf-8") for file in files}) == 2


def test_build_long_prompt_goes_by_attached_file(tmp_path: Path) -> None:
    text = "x" * (MAX_ARG_CHARS + 1)
    inv, prompt_file, _ = build(tmp_path, text=text)

    assert inv.argv[2:6] == (
        "-p",
        "The attached file holds the task: execute it exactly.",
        "--attach",
        str(prompt_file),
    )
    assert text not in inv.argv


def test_build_prompt_of_exactly_max_chars_stays_argument(tmp_path: Path) -> None:
    text = "x" * MAX_ARG_CHARS
    inv, _, _ = build(tmp_path, text=text)

    assert inv.argv[3] == text and "--attach" not in inv.argv


def test_build_shim_never_gets_prompt_text_in_argv(tmp_path: Path) -> None:
    text = 'dangerous & text "in quotes" %PATH%'
    inv, prompt_file, _ = build(tmp_path, text=text, exe=SHIM)

    assert all(text not in arg and "dangerous" not in arg for arg in inv.argv)
    assert inv.argv[4:6] == ("--attach", str(prompt_file))
    check_shim_args(inv.argv)  # all shim arguments are safe for cmd.exe


@pytest.mark.parametrize(
    "model", ["GLM-5.4$medium", "GLM-5.4$HIGH", "$low", "account:zai-individual-coding-plan/", ""]
)
def test_build_rejects_a_model_or_level_zcode_would_not_honour(tmp_path: Path, model: str) -> None:
    with pytest.raises(ValueError):
        build(tmp_path, model=model)
    assert not tuple((tmp_path / "jobs" / "j_1").iterdir())  # nothing is written for a bad model


def test_build_without_executable_fails(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        ZCodeAdapter(tmp_path).build(
            "TEXT", "read", "GLM-5.4$high", ResolvedExecutable(None, False), tmp_path / "prompt.md"
        )


def test_build_ignores_sandbox_write_roots(tmp_path: Path) -> None:
    # the dispatcher passes the option to every adapter; ZCode has no sandbox to open
    adapter = ZCodeAdapter(tmp_path)
    with_roots = adapter.build(
        "TEXT",
        "write",
        "GLM-5.4$high",
        EXE,
        tmp_path / "prompt.md",
        sandbox_write_roots=(tmp_path,),
    )

    plain = adapter.build("TEXT", "write", "GLM-5.4$high", EXE, tmp_path / "prompt.md")
    assert with_roots.argv == plain.argv
    assert with_roots.env == plain.env


def test_profile_lives_under_the_gateway_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(tmp_path))

    assert ZCodeAdapter().home == tmp_path / "zcode-home"


def test_version_command_runs_the_core_instead_of_the_desktop_app() -> None:
    assert adapter().version_command(EXE) == (
        (str(EXE.path), str(EXE.path.parent / CORE), "--version"),
        {"ELECTRON_RUN_AS_NODE": "1"},
    )


# --- parsing --------------------------------------------------------------------------


def test_parse_read_ok() -> None:
    outcome = adapter().parse(sample("zcode_read_ok.jsonl"), DIAGNOSTIC, 0)

    assert outcome == RunOutcome(
        "ok",
        text="The only line says: release friday.",
        tokens_in=45120,
        tokens_out=110,
        session_id=READ_SESSION,
    )


def test_parse_write_ok() -> None:
    outcome = adapter().parse(sample("zcode_write_ok.jsonl"), DIAGNOSTIC, 0)

    assert outcome == RunOutcome(
        "ok",
        text="Created `x.txt` with the text OK.",
        tokens_in=64000,
        tokens_out=120,
        session_id=WRITE_SESSION,
    )


def test_parse_write_ok_reads_the_work_state_footer() -> None:
    report = 'AGENT_ROUTER_WORK_STATE={"state":"incomplete","inputs":["the missing fixture"]}'
    answer = "`x.txt` is created; the check against the fixture is still open.\n" + report
    events = [json.loads(line) for line in sample("zcode_write_ok.jsonl").splitlines()]
    for event in events:
        if event["type"] == "turn.completed":
            event["payload"]["response"] = answer
        elif event["type"] == "result":
            event["response"] = answer

    outcome = adapter().parse("\n".join(json.dumps(event) for event in events), DIAGNOSTIC, 0)

    assert outcome.status == "ok"
    assert outcome.text == answer
    assert outcome.work_state == "incomplete"
    assert outcome.work_state_inputs == ("the missing fixture",)
    assert outcome.work_state_provenance == "footer_unverified"


def test_parse_read_plan_reads_the_work_state_footer() -> None:
    # plan mode ends with the plan handed over through a tool call: the plan is the answer
    report = 'AGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":["a decision on the layout"]}'
    plan = HANDOVER_PLAN + "\n" + report
    events = [json.loads(line) for line in sample("zcode_read_plan_denied.jsonl").splitlines()]
    for event in events:
        payload = event.get("payload")
        if event["type"] == "model.streaming" and payload.get("toolName") == "ExitPlanMode":
            payload["input"]["plan"] = plan

    outcome = adapter().parse("\n".join(json.dumps(event) for event in events), DIAGNOSTIC, 0)

    assert outcome.status == "ok"
    assert outcome.text == plan
    assert outcome.work_state == "needs_input"
    assert outcome.work_state_inputs == ("a decision on the layout",)
    assert outcome.work_state_provenance == "footer_unverified"


def test_parse_read_mode_takes_the_plan_of_a_denied_handover() -> None:
    # plan mode ends with the plan handed over through a tool that headless runs deny
    outcome = adapter().parse(sample("zcode_read_plan_denied.jsonl"), DIAGNOSTIC, 0)

    assert outcome.status == "ok"
    assert outcome.text == HANDOVER_PLAN
    assert (outcome.tokens_in, outcome.tokens_out) == (22165, 78)


def test_parse_without_result_line_takes_the_completed_turn() -> None:
    lines = [
        line for line in sample("zcode_read_ok.jsonl").splitlines() if '"type":"result"' not in line
    ]

    outcome = adapter().parse("\n".join(lines), "", 0)

    assert outcome == RunOutcome(
        "ok",
        text="The only line says: release friday.",
        tokens_in=45120,
        tokens_out=110,
        session_id=READ_SESSION,
    )


def test_parse_without_usage_leaves_tokens_unknown() -> None:
    result = json.loads(sample("zcode_read_ok.jsonl").splitlines()[-1])
    del result["usage"]

    outcome = adapter().parse(json.dumps(result), "", 0)

    assert outcome.status == "ok"
    assert outcome.tokens_in is None and outcome.tokens_out is None


def test_parse_empty_reply_without_a_plan_is_error() -> None:
    stdout = json.dumps({"type": "result", "sessionId": READ_SESSION, "response": ""})

    outcome = adapter().parse(stdout, DIAGNOSTIC, 0)

    assert outcome.status == "error" and outcome.error == "empty output"


def test_parse_missing_sign_in_is_named() -> None:
    stderr = DIAGNOSTIC + "Error: Select a model before sending a message (traceId: 4756ae08)\n"

    outcome = adapter().parse("", stderr, 1)

    assert outcome.status == "error"
    assert outcome.error is not None and outcome.error.startswith(
        "zcode is not signed in for headless runs"
    )
    assert "ZCODE_CREDENTIALS_FILE" in outcome.error


def test_parse_masks_multiline_credential_in_stderr_error() -> None:
    pem = "-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----"

    outcome = adapter().parse("", f"Error: invalid key {pem}\nother diagnostics", 1)

    assert outcome.error == "invalid key [redacted]"


def test_parse_error_without_prefix_is_the_last_stderr_line() -> None:
    stderr = DIAGNOSTIC + "--cwd path is not accessible: C:\\workspace\\missing\n"

    outcome = adapter().parse("", stderr, 1)

    assert outcome.status == "error"
    assert outcome.error == "--cwd path is not accessible: C:\\workspace\\missing"


def test_parse_diagnostic_after_the_error_line_does_not_hide_it() -> None:
    stderr = (
        "Error: boom (traceId: trace-1)\n"
        "[project-access-token] code: 'project_token_request_retry'\n"
    )

    outcome = adapter().parse("", stderr, 1)

    assert outcome.status == "error" and outcome.error == "boom (traceId: trace-1)"


def test_parse_failed_turn_with_plan_code_is_limit() -> None:
    # Synthetic fixture in the recorded turn.failed shape; no live exhausted-plan capture exists
    outcome = adapter().parse(sample("zcode_limit.jsonl"), "", 1)

    assert outcome.status == "limit"
    assert outcome.limit_reset_at is None
    assert (
        outcome.error == "The coding plan's credits are used up, the limit resets later: code 2056"
    )
    assert outcome.session_id == "sess_00000000-0000-4000-8000-000000000005"


def test_parse_failed_turn_with_text_and_zero_exit_is_still_a_failure() -> None:
    # the core may still print a closing result with text and exit 0 after a failed turn
    closing = json.dumps({"type": "result", "response": "unfinished text"}) + "\n"
    plan_failure = sample("zcode_limit.jsonl").rstrip("\n") + "\n" + closing
    other_failure = (
        json.dumps(
            {"type": "turn.failed", "payload": {"error": {"message": "boom", "code": "5000"}}}
        )
        + "\n"
        + closing
    )

    limited = adapter().parse(plan_failure, DIAGNOSTIC, 0)
    failed = adapter().parse(other_failure, DIAGNOSTIC, 0)

    assert limited.status == "limit"
    assert (
        limited.error == "The coding plan's credits are used up, the limit resets later: code 2056"
    )
    assert failed.status == "error" and failed.error == "boom: code 5000"


@pytest.mark.parametrize("code", ["20097", "1316", "1319", "1321"])
def test_parse_plan_codes_are_limit_even_without_words(code: str) -> None:
    stdout = (
        sample("zcode_limit.jsonl")
        .replace('"2056"', f'"{code}"')
        .replace("credits are used up, ", "")
    )

    outcome = adapter().parse(stdout, "", 1)

    assert outcome.status == "limit"


def test_parse_failed_turn_with_other_error_is_error() -> None:
    event = {
        "type": "turn.failed",
        "sessionId": READ_SESSION,
        "payload": {
            "error": {"type": "ModelRequestFailed", "message": "fetch failed: ECONNRESET"},
            "turnPhase": "model_request",
        },
    }

    outcome = adapter().parse(json.dumps(event), DIAGNOSTIC, 1)

    assert outcome.status == "error"
    assert outcome.error == "fetch failed: ECONNRESET"
    assert outcome.session_id == READ_SESSION


def test_parse_deduplicates_repeated_failure_details() -> None:
    event = {
        "type": "turn.failed",
        "payload": {
            "error": {"message": "request refused", "detail": "request refused", "code": "1304"}
        },
    }

    outcome = adapter().parse(json.dumps(event), "", 1)

    assert outcome.error == "request refused: code 1304"


@pytest.mark.parametrize(
    ("stdout", "exit_code"),
    [("", 0), ("", None), ('{"type":"turn.started","payload":{}}', 0)],
)
def test_parse_silent_run_is_error(stdout: str, exit_code: int | None) -> None:
    outcome = adapter().parse(stdout, DIAGNOSTIC, exit_code)

    assert outcome.status == "error"
    assert outcome.error in ("empty output", "process did not exit")


def test_parse_broken_output_is_skipped() -> None:
    broken = '{"type": "turn\nnot json at all\n[1, 2]\n\n'

    assert adapter().parse(broken, "", 0).error == "empty output"
    failed = adapter().parse(broken, "", 3)

    assert failed.status == "error" and failed.error


# --- the model actually used ----------------------------------------------------------


def test_observe_model_reuses_turn_started_run_selection() -> None:
    observed = adapter().observe_model(sample("zcode_read_ok.jsonl"), "GLM-5.3-Flash$low")

    assert observed == ModelObservation("GLM-5.3-Flash$low", "reported")


def test_observe_model_without_turn_started_is_explicitly_unknown() -> None:
    stdout = json.dumps({"type": "result", "response": "done"})

    assert adapter().observe_model(stdout, "GLM-5.3-Flash$low") == ModelObservation(None, "unknown")


def test_check_model_accepts_the_model_of_the_route() -> None:
    stdout = sample("zcode_read_ok.jsonl")
    parsed = adapter().parse(stdout, "", 0)

    assert adapter().check_model(parsed, "GLM-5.3-Flash$low", stdout) == parsed
    assert adapter().check_model(parsed, f"{PROVIDER}/GLM-5.3-Flash$low", stdout) == parsed


def test_check_model_rejects_a_run_on_the_default_model() -> None:
    # an unknown model makes ZCode run its default model without an error
    stdout = sample("zcode_other_model.jsonl")
    parsed = adapter().parse(stdout, "", 0)

    checked = adapter().check_model(parsed, "GLM-5.3-Flash$low", stdout)

    assert checked == RunOutcome(
        "error",
        error="zcode ran GLM-5.4$max instead of GLM-5.3-Flash$low",
        tokens_in=22150,
        tokens_out=3,
        session_id=OTHER_SESSION,
    )


def test_check_model_names_a_route_with_another_provider() -> None:
    stdout = sample("zcode_other_model.jsonl")
    parsed = adapter().parse(stdout, "", 0)

    checked = adapter().check_model(parsed, "account:zai-team-coding-plan/GLM-5.4$max", stdout)

    assert (
        checked.error == "zcode ran GLM-5.4$max instead of account:zai-team-coding-plan/GLM-5.4$max"
    )


def test_check_model_names_another_level_of_the_same_model() -> None:
    stdout = sample("zcode_other_model.jsonl")
    parsed = adapter().parse(stdout, "", 0)

    checked = adapter().check_model(parsed, "GLM-5.4$low", stdout)

    assert checked.error == "zcode ran GLM-5.4$max instead of GLM-5.4$low"


def test_check_model_rejects_a_run_that_reports_no_model() -> None:
    # nothing tells which model did the work, so the run cannot pass as the route's model
    stdout = json.dumps({"type": "result", "sessionId": READ_SESSION, "response": "done"})

    checked = adapter().check_model(adapter().parse(stdout, "", 0), "GLM-5.4$low", stdout)

    assert checked == RunOutcome(
        "error",
        error="zcode ran an unreported model instead of GLM-5.4$low",
        session_id=READ_SESSION,
    )


def test_check_model_keeps_an_outcome_that_is_not_ok() -> None:
    stdout = sample("zcode_read_ok.jsonl")
    parsed = replace(adapter().parse(stdout, "", 0), status="error", error="stopped on timeout")

    assert adapter().check_model(parsed, "GLM-5.4$low", stdout) == parsed


# --- line roles -----------------------------------------------------------------------


def test_final_line_is_the_result_event() -> None:
    lines = sample("zcode_read_ok.jsonl").splitlines()

    assert [adapter().is_final_line(line) for line in lines] == [
        *([False] * (len(lines) - 1)),
        True,
    ]
    assert not adapter().is_final_line("not json")
    assert not adapter().is_final_line('{"type":"turn.completed","payload":{"response":"done"}}')


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('{"type":"turn.started","payload":{}}', True),
        ('{"type":"model.streaming","payload":{"kind":"text_delta"}}', True),
        ('{"type":"tool.updated","payload":{"kind":"result"}}', True),
        ('{"type":"result","response":"done"}', True),
        ('{"type":"future.event"}', True),
        ("plain output", False),
        ("not json: {", False),
        ('{"payload":{}}', False),
    ],
)
def test_progress_line_is_any_event(line: str, expected: bool) -> None:
    assert adapter().is_progress_line(line) is expected
