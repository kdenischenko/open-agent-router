"""Harness adapters: exact commands and parsing of sanitized output samples."""

from __future__ import annotations

import inspect
import json
import shutil
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

import pytest

from agent_router.adapters import (
    MAX_ARG_CHARS,
    ModelObservation,
    RunOutcome,
    looks_like_limit,
    with_preamble,
)
from agent_router.adapters.base import WORK_STATE_PREFIX, settle
from agent_router.adapters.kimi import KimiAdapter
from agent_router.registry import HARNESS_GROUP, load_harness
from agent_router.review_findings import parse_review_findings
from agent_router.runner import ResolvedExecutable, check_shim_args

FIXTURES = Path(__file__).parent / "fixtures"
EXE = ResolvedExecutable(Path("bin") / "tool.exe", False)
SHIM = ResolvedExecutable(Path("bin") / "tool.cmd", True)
PROMPT_FILE = Path("jobs") / "j_1" / "prompt.md"
RESET = datetime(2026, 11, 13, 15, 0, tzinfo=UTC)

kimi = KimiAdapter(FIXTURES / "kimi_missing_home")
opencode = load_harness("opencode").adapter
claude = load_harness("claude").adapter


def sample(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# --- preamble and limit signs ---------------------------------------------------------


def test_preamble_exact_text_for_write() -> None:
    assert with_preamble("do the thing", "write") == (
        "[agent-router] You are executing a delegated task for an orchestrator.\n"
        "Rules:\n"
        "- Work only inside the current working directory.\n"
        "- Do not run `git commit`, `git push`, or any command that rewrites git history.\n"
        "- Do not start long-running background processes.\n"
        "- When finished, reply with a concise final report of what you did or found.\n"
        '- End the final answer with AGENT_ROUTER_WORK_STATE={"state":"completed","inputs":[]} '
        "as the last non-empty line; state is completed, needs_input, incomplete or unverified, "
        "and inputs lists what the agent needs.\n"
        "---\n"
        "do the thing"
    )


def test_preamble_read_adds_read_only_rule() -> None:
    read = with_preamble("look around", "read")
    write = with_preamble("look around", "write")
    rule = "- This is a read-only task: do not create, modify, or delete any files.\n---\n"
    assert rule in read
    assert "read-only" not in write
    assert read.endswith("---\nlook around")


def test_preamble_adds_finding_format_only_on_opt_in() -> None:
    ordinary = with_preamble("review the change", "read")
    structured = with_preamble("review the change", "read", structured_findings=True)

    assert "agent-router-findings" not in ordinary
    (footer,) = [line for line in ordinary.splitlines() if "AGENT_ROUTER_WORK_STATE" in line]
    rules = ordinary.removesuffix("review the change").removesuffix("---\n")
    assert structured.startswith(rules.replace(footer + "\n", ""))
    assert structured.endswith("---\nreview the change")
    assert "```agent-router-findings" in structured
    assert '"severity"' in structured
    assert '"category"' in structured
    assert '"claim"' in structured
    assert '"evidence"' in structured
    assert "repository-relative" in structured
    assert "self_reported" in structured


@pytest.mark.parametrize("mode", ["read", "write"])
def test_preamble_asks_for_the_work_state_footer(mode: str) -> None:
    # one preamble for every harness, passed as the prompt argument or written to the prompt file
    preamble = with_preamble("do the thing", mode)

    assert WORK_STATE_PREFIX in preamble


def test_structured_review_is_not_asked_for_a_work_state_footer() -> None:
    # its findings fence has to be the last thing in the answer: a footer after it would void the
    # findings, a fence after the footer would void the report
    structured = with_preamble("review the change", "read", structured_findings=True)

    assert "AGENT_ROUTER_WORK_STATE" not in structured
    assert "no prose after it" in structured


def test_structured_review_answer_cannot_carry_both_endings() -> None:
    # this is why the review preamble asks for the fence alone
    fence = (
        "```agent-router-findings\n"
        '{"findings": [{"severity": "nit", "category": "correctness", "claim": "a claim", '
        '"evidence": {"files": [], "commands": []}}]}\n'
        "```\n"
    )
    footer = 'AGENT_ROUTER_WORK_STATE={"state":"completed","inputs":[]}'
    fenced = settle(exit_code=0, text="prose\n" + fence, service=[], stderr="")
    both = settle(exit_code=0, text="prose\n" + fence + footer, service=[], stderr="")

    assert fenced.work_state == "unverified"
    assert parse_review_findings(fenced.text) is not None
    assert both.work_state == "completed"
    assert parse_review_findings(both.text) is None


@pytest.mark.parametrize(
    "text",
    [
        "usage limit reached",
        "Quota exhausted for this month",
        "limit reached, come back later",
        "You've hit your limit · resets 3am (Europe/Berlin)",
    ],
)
def test_looks_like_limit_signs(text: str) -> None:
    assert looks_like_limit(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "model unavailable",
        "Rate limit exceeded",
        "rate_limit_error",
        "Too Many Requests",
        "HTTP 429",
        "error 4291",
        "port 14290 is busy",
        "no route to host",
    ],
)
def test_looks_like_limit_ignores_other_errors(text: str) -> None:
    assert not looks_like_limit(text)


@pytest.mark.parametrize(
    "message",
    [
        "provider rate limit exceeded",
        "429 Too Many Requests",
        "rate_limit_error",
    ],
)
def test_provider_rate_limit_is_an_error(message: str) -> None:
    outcome = settle(exit_code=1, text="", service=[message], stderr="")

    assert outcome.status == "error"
    assert outcome.limit_reset_at is None


@pytest.mark.parametrize(
    "message",
    [
        "429 Too Many Requests: usage limit reached",
        "rate_limit_error: quota exhausted",
        "provider rate limit exceeded; limit reached",
        "429 Too Many Requests: you've hit your limit",
        "plan credit code 2056: quota exhausted",
    ],
)
def test_provider_rate_limit_with_subscription_wording_stays_a_limit(message: str) -> None:
    outcome = settle(exit_code=1, text="", service=[message], stderr="")

    assert outcome.status == "limit"


def test_provider_rate_limit_with_reported_reset_time_stays_a_limit() -> None:
    outcome = settle(
        exit_code=1,
        text="",
        service=["429 Too Many Requests; resets at 2026-11-13T15:00:00Z"],
        stderr="",
    )

    assert outcome.status == "limit"
    assert outcome.limit_reset_at == RESET


def test_typed_subscription_limit_wins_over_provider_rate_limit() -> None:
    outcome = settle(
        exit_code=1,
        text="",
        service=["provider request throttled"],
        stderr="",
        limit_hint=True,
        provider_rate_limit_hint=True,
        limit_reset_at=RESET,
    )

    assert outcome.status == "limit"
    assert outcome.limit_reset_at == RESET


@pytest.mark.parametrize(
    "message",
    [
        "HTTP 503 Service Unavailable: quota check failed, try again",
        "HTTP 500 Internal Server Error: usage limit reached",
        "HTTP 502 Bad Gateway: quota exhausted",
        "HTTP 504 Gateway Timeout: you've hit your limit",
        "internal server error: quota check failed",
        "bad gateway: quota check failed",
        "service unavailable: quota check failed",
        "unavailable service: quota check failed",
        "gateway timeout: quota check failed",
        "provider.http: 502: quota exhausted",
        "503: usage limit reached",
        "Error code: 502 - quota exhausted",
        "quota exhausted, upstream returned 502",
        "upstream returned 503\nusage limit reached",
        "upstream returned 503\r\nusage limit reached",
    ],
)
def test_provider_server_error_with_subscription_wording_is_an_error(message: str) -> None:
    outcome = settle(exit_code=1, text="", service=[message], stderr="")

    assert outcome.status == "error"
    assert outcome.limit_reset_at is None


@pytest.mark.parametrize(
    "message",
    [
        "quota exhausted: cannot reach http://127.0.0.1:8443/v1",
        "quota exhausted: cannot reach http://127.0.0.1:502/v1",
        "quota exhausted\n    at run (/app/cli/dist/main.js:502:11)",
        "quota exhausted (request req_502abc)",
        "usage limit reached: 502 tokens used",
        "quota exhausted: 1,502 requests this hour",
        "plan credit code 2056: quota exhausted",
    ],
)
def test_number_that_is_not_a_status_keeps_subscription_wording_a_limit(message: str) -> None:
    outcome = settle(exit_code=1, text="", service=[message], stderr="")

    assert outcome.status == "limit"
    assert outcome.limit_reset_at is None


def test_typed_subscription_limit_wins_over_provider_server_error() -> None:
    outcome = settle(
        exit_code=1,
        text="",
        service=["HTTP 503 Service Unavailable: plan credit code 2056"],
        stderr="",
        limit_hint=True,
        limit_reset_at=RESET,
    )

    assert outcome.status == "limit"
    assert outcome.limit_reset_at == RESET


# --- command assembly -----------------------------------------------------------------


def test_registry_has_six_adapters() -> None:
    names = {entry.name for entry in metadata.entry_points(group=HARNESS_GROUP)}
    expected = {"kimi", "opencode", "claude", "cline", "codex", "zcode"}
    assert names >= expected
    assert {name: load_harness(name).adapter.name for name in expected} == {
        name: name for name in expected
    }
    assert MAX_ARG_CHARS == 20_000


@pytest.mark.parametrize("mode", ["read", "write"])
def test_kimi_argv_is_same_in_both_modes(mode: str) -> None:
    inv = kimi.build("TEXT", mode, "kimi-code/k3.1-pro", EXE, PROMPT_FILE)
    assert inv.argv == (
        str(EXE.path),
        "-p",
        "TEXT",
        "-m",
        "kimi-code/k3.1-pro",
        "--output-format",
        "stream-json",
    )
    assert inv.stdin_text is None


def test_kimi_long_prompt_goes_by_file() -> None:
    text = "x" * (MAX_ARG_CHARS + 1)
    inv = kimi.build(text, "write", "kimi-code/k3.1-pro", EXE, PROMPT_FILE)
    assert inv.argv == (
        str(EXE.path),
        "-p",
        f"Read the task from the file {PROMPT_FILE.as_posix()} and execute it exactly.",
        "-m",
        "kimi-code/k3.1-pro",
        "--output-format",
        "stream-json",
        "--add-dir",
        PROMPT_FILE.parent.as_posix(),
    )
    assert inv.stdin_text is None
    assert text not in inv.argv


def test_kimi_prompt_of_exactly_max_chars_stays_argument() -> None:
    text = "x" * MAX_ARG_CHARS
    inv = kimi.build(text, "read", "m", EXE, PROMPT_FILE)
    assert inv.argv[2] == text and "--add-dir" not in inv.argv


def test_opencode_argv_uses_standalone_in_read_and_write() -> None:
    base = (
        str(EXE.path),
        "run",
        "--format",
        "json",
        "--archived",
        "--standalone",
        "--model",
        "prov/model-1",
    )
    read = opencode.build("TEXT", "read", "prov/model-1", EXE, PROMPT_FILE)
    write = opencode.build("TEXT", "write", "prov/model-1", EXE, PROMPT_FILE)
    assert read.argv == (*base, "--agent", "plan")
    assert write.argv == (*base, "--auto")
    assert read.stdin_text == "TEXT" and write.stdin_text == "TEXT"


def test_claude_argv_read_and_write() -> None:
    base = (
        str(EXE.path),
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        "sonnet",
    )
    read = claude.build("TEXT", "read", "sonnet", EXE, PROMPT_FILE)
    write = claude.build("TEXT", "write", "sonnet", EXE, PROMPT_FILE)
    isolation = ("--setting-sources", "project", "--strict-mcp-config")
    assert read.argv == (*base, "--permission-mode", "plan", *isolation)
    assert write.argv == (*base, "--permission-mode", "bypassPermissions", *isolation)
    assert read.stdin_text == "TEXT" and write.stdin_text == "TEXT"


@pytest.mark.parametrize("name", ["kimi", "opencode", "claude", "cline", "codex", "zcode"])
@pytest.mark.parametrize("mode", ["read", "write"])
@pytest.mark.parametrize("exe", [EXE, SHIM], ids=["exe", "shim"])
def test_no_adapter_requests_a_typed_work_report(
    name: str, mode: str, exe: ResolvedExecutable, prompt_file: Path
) -> None:
    # the strict footer is the report channel of every harness: a typed channel that cannot be
    # verified live is not requested
    argv = load_harness(name).adapter.build("TEXT", mode, "provider/model", exe, prompt_file).argv

    assert "--json-schema" not in argv


@pytest.fixture
def prompt_file(tmp_path: Path) -> Path:
    """A prompt file in an existing job directory, as the dispatcher prepares it."""
    path = tmp_path / "jobs" / "j_1" / "prompt.md"
    path.parent.mkdir(parents=True)
    return path


@pytest.mark.parametrize("name", ["kimi", "opencode", "claude", "codex", "zcode"])
@pytest.mark.parametrize("mode", ["read", "write"])
@pytest.mark.parametrize("exe", [EXE, SHIM], ids=["exe", "shim"])
def test_prompt_is_never_a_separate_option(
    name: str, mode: str, exe: ResolvedExecutable, prompt_file: Path
) -> None:
    inv = load_harness(name).adapter.build("--auto", mode, "model", exe, prompt_file)
    for index, arg in enumerate(inv.argv):
        if arg != "--auto":
            continue
        if name == "opencode" and mode == "write" and index == len(inv.argv) - 1:
            continue  # own write-mode flag, not the prompt
        # the prompt is the value of -p: right after the executable, or after the ZCode core
        assert name in ("kimi", "zcode") and inv.argv[index - 1] == "-p"
        assert index == (3 if name == "zcode" else 2)


@pytest.mark.parametrize("name", ["kimi", "opencode", "claude", "codex", "zcode"])
@pytest.mark.parametrize("mode", ["read", "write"])
def test_shim_never_gets_prompt_text_in_argv(name: str, mode: str, prompt_file: Path) -> None:
    text = with_preamble('dangerous & text "in quotes" %PATH%', mode)
    inv = load_harness(name).adapter.build(text, mode, "prov/model-1.5", SHIM, prompt_file)
    assert all(text not in arg and "dangerous" not in arg for arg in inv.argv)
    check_shim_args(inv.argv)  # all shim arguments are safe for cmd.exe
    if name in ("kimi", "zcode"):
        assert "--attach" in inv.argv if name == "zcode" else "--add-dir" in inv.argv
        assert inv.stdin_text is None
    else:
        assert inv.stdin_text == text


@pytest.mark.parametrize("name", ["kimi", "opencode", "claude", "codex", "zcode"])
def test_build_without_executable_fails(name: str) -> None:
    with pytest.raises(ValueError):
        load_harness(name).adapter.build(
            "TEXT", "read", "m", ResolvedExecutable(None, False), PROMPT_FILE
        )


@pytest.mark.parametrize("name", ["kimi", "cline", "opencode", "claude", "codex", "zcode"])
def test_build_takes_the_sandbox_write_roots_the_dispatcher_passes(name: str) -> None:
    # a write route may enable the option on any harness; an adapter that does not take the
    # argument fails the job before it starts
    parameters = inspect.signature(load_harness(name).adapter.build).parameters
    assert parameters["sandbox_write_roots"].kind is inspect.Parameter.KEYWORD_ONLY
    assert parameters["sandbox_write_roots"].default == ()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("claude", True),
        ("kimi", True),
        ("opencode", True),
        ("cline", True),
        ("codex", True),
        ("zcode", True),
    ],
)
def test_adapters_declare_progress_reporting(name: str, expected: bool) -> None:
    assert load_harness(name).adapter.reports_progress is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("claude", False),
        ("kimi", True),
        ("opencode", False),
        ("cline", False),
        ("codex", True),
        ("zcode", False),
    ],
)
def test_adapters_declare_resume_support(name: str, expected: bool) -> None:
    assert load_harness(name).adapter.supports_resume is expected


@pytest.mark.parametrize(
    ("name", "model_report", "work_state"),
    [
        ("claude", False, False),
        ("kimi", False, True),
        ("opencode", False, False),
        ("cline", False, False),
        ("codex", False, True),
        ("zcode", True, True),
    ],
)
def test_adapters_declare_model_report_and_work_state_support(
    name: str, model_report: bool, work_state: bool
) -> None:
    adapter = load_harness(name).adapter
    assert adapter.supports_model_report is model_report
    assert adapter.supports_work_state is work_state


@pytest.mark.parametrize(
    ("name", "option"),
    [
        ("claude", "--resume"),
        ("kimi", "--session"),
        ("codex", "resume"),
    ],
)
def test_build_uses_the_native_one_shot_resume_option(name: str, option: str) -> None:
    inv = load_harness(name).adapter.build(
        "TEXT", "read", "model", EXE, PROMPT_FILE, resume_session="session-1"
    )

    index = inv.argv.index(option)
    assert inv.argv[index + 1] == "session-1"
    if name == "codex":
        assert inv.argv[-3:] == ("resume", "session-1", "-")


@pytest.mark.parametrize("name", ["opencode", "cline", "zcode"])
def test_unconfirmed_adapters_reject_resume(name: str, prompt_file: Path) -> None:
    model = "provider/model" if name == "cline" else "model"
    with pytest.raises(ValueError):
        load_harness(name).adapter.build(
            "TEXT", "read", model, EXE, prompt_file, resume_session="session-1"
        )


# --- parsing: kimi --------------------------------------------------------------------


def test_kimi_ok() -> None:
    outcome = kimi.parse(sample("kimi_ok.jsonl"), "", 0)
    assert outcome == RunOutcome("ok", text="done", session_id="session_<id>")


def test_kimi_multi_takes_last_assistant_text() -> None:
    outcome = kimi.parse(sample("kimi_multi.jsonl"), "", 0)
    assert outcome.status == "ok" and outcome.text == "pineapple"
    assert outcome.tokens_in is None and outcome.tokens_out is None and outcome.cost_usd is None


def kimi_stdout(session_id: str) -> str:
    escaped_id = json.dumps(session_id)[1:-1]
    return sample("kimi_ok.jsonl").replace("session_<id>", escaped_id)


def write_kimi_wire(home: Path, session_id: str, lines: list[str], agent: str = "main") -> Path:
    wire = home / "sessions" / "wd_example" / session_id / "agents" / agent / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    wire.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return wire


def usage_line(**usage: object) -> str:
    return json.dumps({"type": "usage.record", "usage": usage})


def test_kimi_sums_usage_records_from_all_agents(tmp_path: Path) -> None:
    shutil.copytree(FIXTURES / "kimi_usage", tmp_path, dirs_exist_ok=True)
    session_id = "session_EXAMPLE-0000-0000-0000-000000000000"

    outcome = KimiAdapter(tmp_path).parse(kimi_stdout(session_id), "", 0)

    assert outcome == RunOutcome(
        "ok", text="done", tokens_in=738, tokens_out=31, session_id=session_id
    )


def test_kimi_resume_counts_only_usage_appended_by_the_current_turn(tmp_path: Path) -> None:
    session_id = "session_EXAMPLE"
    main = write_kimi_wire(
        tmp_path,
        session_id,
        [usage_line(inputOther=100, inputCacheRead=20, inputCacheCreation=3, output=7)],
    )
    helper = write_kimi_wire(
        tmp_path,
        session_id,
        [usage_line(inputOther=50, inputCacheRead=10, inputCacheCreation=0, output=5)],
        agent="helper",
    )
    adapter = KimiAdapter(tmp_path)
    first = adapter.parse(kimi_stdout(session_id), "", 0)
    assert (first.tokens_in, first.tokens_out) == (183, 12)

    adapter.build("TEXT", "read", "model", EXE, PROMPT_FILE, resume_session=session_id)
    with main.open("a", encoding="utf-8") as lines:
        lines.write(usage_line(inputOther=10, inputCacheRead=2, inputCacheCreation=1, output=4))
        lines.write("\n")
    with helper.open("a", encoding="utf-8") as lines:
        lines.write(usage_line(inputOther=20, inputCacheRead=0, inputCacheCreation=0, output=6))
        lines.write("\n")
    write_kimi_wire(
        tmp_path,
        session_id,
        [usage_line(inputOther=30, inputCacheRead=0, inputCacheCreation=0, output=8)],
        agent="new-subagent",
    )

    second = adapter.parse(kimi_stdout(session_id), "", 0)

    assert (second.tokens_in, second.tokens_out) == (63, 18)


def test_kimi_missing_usage_key_counts_as_zero(tmp_path: Path) -> None:
    session_id = "session_EXAMPLE"
    write_kimi_wire(
        tmp_path,
        session_id,
        [usage_line(inputOther=100, inputCacheRead=20, output=7)],
    )

    outcome = KimiAdapter(tmp_path).parse(kimi_stdout(session_id), "", 0)

    assert outcome.tokens_in == 120 and outcome.tokens_out == 7


@pytest.mark.parametrize("bad_value", [True, 1.5, -1, "1", None])
def test_kimi_invalid_usage_value_skips_only_that_record(tmp_path: Path, bad_value: object) -> None:
    session_id = "session_EXAMPLE"
    write_kimi_wire(
        tmp_path,
        session_id,
        [
            usage_line(inputOther=bad_value, inputCacheRead=20, inputCacheCreation=0, output=7),
            usage_line(inputOther=100, inputCacheRead=40, inputCacheCreation=6, output=11),
        ],
    )

    outcome = KimiAdapter(tmp_path).parse(kimi_stdout(session_id), "", 0)

    assert outcome.tokens_in == 146 and outcome.tokens_out == 11


def test_kimi_broken_json_line_does_not_hide_valid_usage(tmp_path: Path) -> None:
    session_id = "session_EXAMPLE"
    write_kimi_wire(
        tmp_path,
        session_id,
        [
            '{"type":"usage.record","usage":',
            usage_line(inputOther=100, inputCacheRead=20, inputCacheCreation=3, output=7),
        ],
    )

    outcome = KimiAdapter(tmp_path).parse(kimi_stdout(session_id), "", 0)

    assert outcome.tokens_in == 123 and outcome.tokens_out == 7


def test_kimi_unreadable_wire_keeps_tokens_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = "session_EXAMPLE"
    wire = write_kimi_wire(
        tmp_path,
        session_id,
        [usage_line(inputOther=100, inputCacheRead=20, inputCacheCreation=3, output=7)],
    )
    original_open = Path.open

    def fail_wire_open(self: Path, *args: object, **kwargs: object) -> object:
        if self == wire:
            raise OSError("unreadable")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_wire_open)
    outcome = KimiAdapter(tmp_path).parse(kimi_stdout(session_id), "", 0)

    assert outcome.status == "ok"
    assert outcome.tokens_in is None and outcome.tokens_out is None


@pytest.mark.parametrize("session_id", ["session_*", "session_..", "session_a/b", "session_a\\b"])
def test_kimi_invalid_session_id_never_reads_wire_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_id: str
) -> None:
    stdout = kimi_stdout(session_id)

    def unexpected_open(self: Path, *args: object, **kwargs: object) -> object:
        raise AssertionError(f"unexpected wire read: {self}")

    monkeypatch.setattr(Path, "open", unexpected_open)
    outcome = KimiAdapter(tmp_path).parse(stdout, "", 0)

    assert outcome.status == "ok" and outcome.session_id == session_id
    assert outcome.tokens_in is None and outcome.tokens_out is None


def test_kimi_unexpected_usage_error_does_not_fail_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = KimiAdapter(tmp_path)

    def fail_usage(session_id: str) -> tuple[int, int] | None:
        raise RuntimeError("unexpected usage failure")

    monkeypatch.setattr(adapter, "_usage", fail_usage)
    outcome = adapter.parse(kimi_stdout("session_EXAMPLE"), "", 0)

    assert outcome.status == "ok" and outcome.text == "done"
    assert outcome.tokens_in is None and outcome.tokens_out is None


def test_kimi_missing_session_dir_keeps_tokens_unknown(tmp_path: Path) -> None:
    outcome = KimiAdapter(tmp_path).parse(sample("kimi_ok.jsonl"), "", 0)

    assert outcome.status == "ok"
    assert outcome.tokens_in is None and outcome.tokens_out is None


def test_kimi_without_session_id_keeps_tokens_unknown(tmp_path: Path) -> None:
    stdout = json.dumps({"role": "assistant", "content": "done"})

    outcome = KimiAdapter(tmp_path).parse(stdout, "", 0)

    assert outcome.status == "ok"
    assert outcome.tokens_in is None and outcome.tokens_out is None


def test_kimi_error_exit_code() -> None:
    outcome = kimi.parse("", "error: Cannot combine --prompt with --plan.\n", 1)
    assert outcome.status == "error"
    assert outcome.error == "error: Cannot combine --prompt with --plan."
    assert outcome.limit_reset_at is None


def test_kimi_limit_sample() -> None:
    outcome = kimi.parse("", sample("limit_kimi.txt"), 1)
    assert outcome.status == "limit"
    assert outcome.limit_reset_at == RESET
    assert outcome.error


def test_kimi_provider_rate_limit_in_non_json_stdout_line() -> None:
    outcome = kimi.parse("Error: 429 Too Many Requests\n", "", 1)
    assert outcome.status == "error" and outcome.limit_reset_at is None


def test_kimi_final_line() -> None:
    lines = sample("kimi_ok.jsonl").splitlines()
    assert kimi.is_final_line(lines[-1])
    assert not any(kimi.is_final_line(line) for line in lines[:-1])
    assert not kimi.is_final_line('{"role":"assistant","content":"session.resume_hint"}')
    assert not kimi.is_final_line("session.resume_hint")
    assert not opencode.is_final_line(lines[-1]) and not claude.is_final_line(lines[-1])


# --- parsing: opencode ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('{"type":"retry","error":"ECONNRESET"}', False),
        ('  {"type":"retry"}  ', False),
        ('{"type":"step_start"}', True),
        ('{"type":"step_finish"}', True),
        ('{"type":"tool_use"}', True),
        ('{"type":"text","part":{"text":"retry"}}', True),
        ('{"type":"unknown"}', True),
        ('{"type":"retrying"}', True),
        ("plain output", True),
        ("not json: {", True),
    ],
)
def test_opencode_is_progress_line(line: str, expected: bool) -> None:
    assert opencode.is_progress_line(line) is expected


def test_opencode_ok() -> None:
    outcome = opencode.parse(sample("opencode_ok.jsonl"), "", 0)
    assert outcome == RunOutcome(
        "ok", text="pineapple", tokens_in=9067, tokens_out=21, session_id="ses_<id>"
    )


def test_opencode_multi_step_sums_tokens_and_takes_last_message() -> None:
    outcome = opencode.parse(sample("opencode_multi_step.jsonl"), "", 0)
    assert outcome.status == "ok"
    assert outcome.text == "done"  # first message text is not part of the reply
    assert outcome.tokens_in == 9079 + 2563
    assert outcome.tokens_out == 18 + 3
    assert outcome.cost_usd is None


def test_opencode_text_parts_of_last_message_are_joined() -> None:
    def text(message: str, value: str) -> str:
        return json.dumps({"type": "text", "part": {"messageID": message, "text": value}})

    stdout = "\n".join([text("m1", "one"), text("m2", "two"), text("m2", "three")])
    assert opencode.parse(stdout, "", 0).text == "two\nthree"


def test_opencode_keeps_every_answer_that_ended_a_turn() -> None:
    # a follow-up after a background command must not hide the answer given before it
    def text(message: str, value: str) -> str:
        return json.dumps({"type": "text", "part": {"messageID": message, "text": value}})

    def finish(message: str, reason: str) -> str:
        part = {"messageID": message, "reason": reason}
        return json.dumps({"type": "step_finish", "part": part})

    stdout = "\n".join(
        [
            text("m1", "looking"),
            finish("m1", "tool-calls"),
            text("m2", "the answer"),
            finish("m2", "stop"),
            text("m3", "checking the rest"),
            finish("m3", "tool-calls"),
            text("m4", "follow-up"),
            finish("m4", "stop"),
        ]
    )
    assert opencode.parse(stdout, "", 0).text == "the answer\nfollow-up"


def test_opencode_error_event() -> None:
    outcome = opencode.parse(sample("opencode_error.jsonl"), "", 1)
    assert outcome.status == "error"
    assert outcome.error == "provider.no-route: Model unavailable: opencode-go/no-such-model"
    assert outcome.session_id == "ses_<id>"


def test_opencode_model_unavailable_is_reported() -> None:
    outcome = opencode.parse(sample("opencode_error.jsonl"), "", 1)
    assert outcome.status == "error" and outcome.model_unavailable
    assert outcome.refusal == "model_unavailable"


def test_opencode_model_unavailable_from_stderr_line() -> None:
    stderr = "provider.no-route: Model unavailable: opencode-go/longcat-2.0\n"
    outcome = opencode.parse("", stderr, 1)
    assert outcome.status == "error" and outcome.model_unavailable


def test_opencode_model_unavailable_match_is_case_insensitive() -> None:
    line = json.dumps(
        {"type": "error", "error": {"type": "PROVIDER.NO-ROUTE", "message": "MODEL UNAVAILABLE"}}
    )
    outcome = opencode.parse(line + "\n", "", 1)
    assert outcome.status == "error" and outcome.model_unavailable


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        ("", "boom\n"),
        (json.dumps({"type": "error", "error": {"type": "provider.http", "message": "502"}}), ""),
    ],
)
def test_opencode_other_errors_are_not_model_unavailable(stdout: str, stderr: str) -> None:
    outcome = opencode.parse(stdout + ("\n" if stdout else ""), stderr, 1)
    assert outcome.status == "error" and not outcome.model_unavailable
    assert outcome.refusal is None


def test_free_text_model_unavailable_has_no_refusal_class() -> None:
    outcome = settle(
        exit_code=1,
        text="",
        service=["model unavailable", "provider.no-route without a structured error"],
        stderr="",
    )

    assert outcome.status == "error"
    assert outcome.refusal is None
    assert not outcome.model_unavailable


def test_typed_refusal_overrides_zero_exit_with_partial_text() -> None:
    outcome = settle(
        exit_code=0,
        text="partial answer",
        service=[],
        stderr="",
        refusal_hint="content_refused",
    )

    assert outcome.status == "error"
    assert outcome.refusal == "content_refused"


def test_typed_model_unavailable_takes_precedence_over_limit_text() -> None:
    outcome = settle(
        exit_code=1,
        text="",
        service=["provider.no-route: Model unavailable: fake/model-x", "usage limit reached"],
        stderr="",
        model_unavailable_hint=True,
    )

    assert outcome.status == "error"
    assert outcome.refusal == "model_unavailable"


def test_typed_content_refusal_takes_precedence_over_limit_text() -> None:
    outcome = settle(
        exit_code=1,
        text="",
        service=["provider.invalid-request: security_audit_fail", "quota exceeded"],
        stderr="",
        refusal_hint="content_refused",
    )

    assert outcome.status == "error"
    assert outcome.refusal == "content_refused"


@pytest.mark.parametrize(
    ("state", "inputs"),
    [
        ("completed", []),
        ("needs_input", ["a decision on the output path", "an API credential"]),
        ("incomplete", ["the missing fixture"]),
        ("unverified", []),
    ],
)
def test_footer_records_every_work_state(state: str, inputs: list[str]) -> None:
    report = json.dumps({"state": state, "inputs": inputs}, separators=(",", ":"))
    text = f"the answer\nAGENT_ROUTER_WORK_STATE={report}\n\n"

    outcome = settle(exit_code=0, text=text, service=[], stderr="")

    assert outcome.status == "ok"
    assert outcome.text == text
    assert outcome.work_state == state
    assert outcome.work_state_inputs == tuple(inputs)
    assert outcome.work_state_provenance == "footer_unverified"


@pytest.mark.parametrize(
    "report",
    [
        "AGENT_ROUTER_WORK_STATE={",
        'AGENT_ROUTER_WORK_STATE={"state":"unknown","inputs":[]}',
        'AGENT_ROUTER_WORK_STATE={"state":"completed"}',
        'AGENT_ROUTER_WORK_STATE={"state":"completed","inputs":[],"extra":true}',
        'AGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":"a credential"}',
        'AGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":[1]}',
        'AGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":[""]}',
    ],
)
def test_malformed_footer_is_unverified(report: str) -> None:
    outcome = settle(exit_code=0, text=f"the answer\n{report}", service=[], stderr="")

    assert outcome.status == "ok"
    assert outcome.work_state == "unverified"
    assert outcome.work_state_inputs == ()
    assert outcome.work_state_provenance is None


def test_missing_or_misplaced_footer_is_unverified() -> None:
    report = 'AGENT_ROUTER_WORK_STATE={"state":"completed","inputs":[]}'
    for text in ("the answer", f"{report}\nthe answer"):
        outcome = settle(exit_code=0, text=text, service=[], stderr="")
        assert outcome.work_state == "unverified"
        assert outcome.work_state_provenance is None


def test_kimi_recorded_output_reads_the_footer() -> None:
    content = (
        "I need the missing credential.\n"
        'AGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":["API credential"]}'
    )
    stdout = json.dumps({"role": "assistant", "content": content}) + "\n"

    outcome = kimi.parse(stdout, "", 0)

    assert outcome.status == "ok"
    assert outcome.work_state == "needs_input"
    assert outcome.work_state_inputs == ("API credential",)
    assert outcome.work_state_provenance == "footer_unverified"


def test_typed_work_report_takes_precedence_over_the_footer() -> None:
    # entry point for a harness whose typed channel can be verified; none of the built-in ones
    # passes one, so today every report comes from the footer in the answer text
    text = 'waiting for a decision\nAGENT_ROUTER_WORK_STATE={"state":"completed","inputs":[]}'

    outcome = settle(
        exit_code=0,
        text=text,
        service=[],
        stderr="",
        work_report={"state": "needs_input", "inputs": ["choose between the two output paths"]},
    )

    assert outcome.status == "ok"
    assert outcome.work_state == "needs_input"
    assert outcome.work_state_inputs == ("choose between the two output paths",)
    assert outcome.work_state_provenance == "typed"


@pytest.mark.parametrize(
    "report",
    [
        {"state": "completed", "inputs": [], "extra": True},
        {"state": "unknown", "inputs": []},
        {"state": "completed"},
        "needs_input",
    ],
)
def test_malformed_typed_work_report_is_unverified(report: object) -> None:
    # a damaged typed report is not an error and does not fall back to a valid footer
    text = 'waiting\nAGENT_ROUTER_WORK_STATE={"state":"completed","inputs":[]}'

    outcome = settle(exit_code=0, text=text, service=[], stderr="", work_report=report)

    assert outcome.status == "ok"
    assert outcome.work_state == "unverified"
    assert outcome.work_state_inputs == ()
    assert outcome.work_state_provenance is None


def test_claude_recorded_stream_reads_the_footer() -> None:
    # the answer is the result event's `result`, not the assistant text streamed before it
    report = 'AGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":["the output directory"]}'
    answer = "I need the output directory.\n" + report
    streamed_report = 'AGENT_ROUTER_WORK_STATE={"state":"completed","inputs":[]}'
    lines = []
    for line in sample("claude_stream_write.jsonl").splitlines():
        event = json.loads(line)
        message = event.get("message")
        if event.get("type") == "assistant" and isinstance(message, dict):
            for block in message.get("content") or []:
                if block.get("type") == "text":
                    block["text"] += "\n" + streamed_report
        elif event.get("type") == "result":
            event["result"] = answer
        lines.append(json.dumps(event))

    outcome = claude.parse("\n".join(lines), "", 0)

    assert outcome.status == "ok"
    assert outcome.text == answer
    assert outcome.work_state == "needs_input"
    assert outcome.work_state_inputs == ("the output directory",)
    assert outcome.work_state_provenance == "footer_unverified"


@pytest.mark.parametrize("typed", [{"state": "completed", "inputs": []}, {"state": "bogus"}])
def test_claude_ignores_a_structured_output_field(typed: object) -> None:
    # no adapter asks for a typed report, so the result event's structured output is never read
    result = json.loads(sample("claude_ok.json"))
    result["structured_output"] = typed
    result["result"] = (
        'waiting\nAGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":["a decision"]}'
    )

    outcome = claude.parse(json.dumps(result), "", 0)

    assert outcome.status == "ok"
    assert outcome.work_state == "needs_input"
    assert outcome.work_state_inputs == ("a decision",)
    assert outcome.work_state_provenance == "footer_unverified"


@pytest.mark.parametrize("own_part", [False, True], ids=["same-part", "own-part"])
def test_opencode_recorded_output_reads_the_footer(own_part: bool) -> None:
    # text of a message that led to a tool call is not part of the answer
    report = 'AGENT_ROUTER_WORK_STATE={"state":"needs_input","inputs":["the target file name"]}'
    answer = "I need the target file name before I can continue."
    leading_report = 'AGENT_ROUTER_WORK_STATE={"state":"completed","inputs":[]}'
    lines = []
    for line in sample("opencode_multi_step.jsonl").splitlines():
        event = json.loads(line)
        if event.get("type") == "text" and event["part"]["messageID"] == "msg_<id1>":
            event["part"]["text"] += "\n" + leading_report
        elif event.get("type") == "text" and event["part"]["messageID"] == "msg_<id2>":
            event["part"]["text"] = f"{answer}\n{report}" if not own_part else answer
            lines.append(json.dumps(event))
            if own_part:  # a message streams its text in several parts
                event["part"]["id"] = "prt_<id2>"
                event["part"]["text"] = report
                lines.append(json.dumps(event))
            continue
        lines.append(line)

    outcome = opencode.parse("\n".join(lines), "", 0)

    assert outcome.status == "ok"
    assert outcome.text == f"{answer}\n{report}"
    assert outcome.work_state == "needs_input"
    assert outcome.work_state_inputs == ("the target file name",)
    assert outcome.work_state_provenance == "footer_unverified"


def test_opencode_limit_is_not_model_unavailable() -> None:
    outcome = opencode.parse(sample("limit_opencode.txt"), "", 1)
    assert outcome.status == "limit" and not outcome.model_unavailable


def test_opencode_limit_sample_by_error_type() -> None:
    outcome = opencode.parse(sample("limit_opencode.txt"), "", 1)
    assert outcome.status == "limit"
    assert outcome.error is not None and outcome.error.startswith("provider.quota-exceeded")


def test_opencode_provider_rate_limit_by_error_message() -> None:
    line = json.dumps(
        {"type": "error", "error": {"type": "provider.http", "message": "429 Too Many Requests"}}
    )
    assert opencode.parse(line + "\n", "", 1).status == "error"


# --- parsing: claude ------------------------------------------------------------------


def test_claude_ok() -> None:
    outcome = claude.parse(sample("claude_ok.json"), "", 0)
    assert outcome == RunOutcome(
        "ok",
        text="pineapple",
        tokens_in=1200 + 8000,
        tokens_out=45,
        cost_usd=0.0123,
        session_id="<session id>",
    )


def test_claude_error() -> None:
    outcome = claude.parse(sample("claude_error.json"), "", 1)
    assert outcome.status == "error" and outcome.text == ""
    assert outcome.error == "Invalid model name: no-such-model"


def test_claude_is_error_wins_over_zero_exit_code() -> None:
    assert claude.parse(sample("claude_error.json"), "", 0).status == "error"


def test_claude_limit_sample() -> None:
    outcome = claude.parse(sample("limit_claude.txt"), "", 1)
    assert outcome.status == "limit" and outcome.limit_reset_at == RESET


def test_claude_stream_read_includes_cache_tokens_and_allows_rate_event() -> None:
    outcome = claude.parse(sample("claude_stream_read.jsonl"), "", 0)
    assert outcome == RunOutcome(
        "ok",
        text="ok",
        tokens_in=2 + 23429 + 26344,
        tokens_out=4,
        cost_usd=0.09639439999999999,
        session_id="<session_id>",
    )


def test_claude_stream_write_takes_result_before_trailing_system_event() -> None:
    outcome = claude.parse(sample("claude_stream_write.jsonl"), "", 0)
    assert outcome.status == "ok" and outcome.text == "The command printed `42`."
    assert outcome.tokens_in == 4 + 10204 + 62487
    assert outcome.tokens_out == 385
    assert outcome.cost_usd == 0.0028585700000000004


def test_claude_stream_ignores_result_fields_on_other_event_types() -> None:
    events = [
        {"type": "result", "is_error": False, "result": "right"},
        {"type": "system", "is_error": True, "result": "wrong"},
    ]
    stdout = "\n".join(json.dumps(event) for event in events)
    outcome = claude.parse(stdout, "", 0)
    assert outcome.status == "ok" and outcome.text == "right"


def test_claude_final_line_is_result_event() -> None:
    lines = sample("claude_stream_write.jsonl").splitlines()
    assert [claude.is_final_line(line) for line in lines] == [
        *([False] * (len(lines) - 2)),
        True,
        False,
    ]
    assert not claude.is_final_line("not json")
    assert not claude.is_final_line('{"result":"old format without an event type"}')


@pytest.mark.parametrize(
    "result_fields",
    [{"api_error_status": 429}, {"api_error_type": "rate_limit_error"}],
)
def test_claude_stream_provider_rate_limit_is_an_error(result_fields: dict) -> None:
    result = {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "result": "provider request throttled",
        **result_fields,
    }

    outcome = claude.parse(json.dumps(result), "", 1)

    assert outcome.status == "error"
    assert outcome.error == "provider request throttled"
    assert outcome.limit_reset_at is None


@pytest.mark.parametrize(
    "result_fields",
    [
        {"api_error_status": 500},
        {"api_error_status": 503},
        {"api_error_status": 529},
        {"api_error_type": "api_error"},
        {"api_error_type": "overloaded_error"},
    ],
)
def test_claude_stream_provider_server_error_with_quota_wording_is_an_error(
    result_fields: dict,
) -> None:
    result = {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "result": "quota check failed; retry at 2026-11-13T15:00:00Z",
        **result_fields,
    }

    outcome = claude.parse(json.dumps(result), "", 1)

    assert outcome.status == "error"
    assert outcome.error == "quota check failed; retry at 2026-11-13T15:00:00Z"
    assert outcome.limit_reset_at is None
    assert outcome.refusal is None


@pytest.mark.parametrize(
    ("result_fields", "rate_limit_status", "expected_status", "expected_reset"),
    [
        ({"api_error_status": 429}, "allowed", "limit", None),
        ({"api_error_type": "rate_limit_error"}, "allowed", "limit", None),
        ({}, "rejected", "limit", datetime.fromtimestamp(1795389000, UTC)),
        (
            {"api_error_status": 429},
            "rejected",
            "limit",
            datetime.fromtimestamp(1795389000, UTC),
        ),
        (
            {"api_error_type": "rate_limit_error"},
            "rejected",
            "limit",
            datetime.fromtimestamp(1795389000, UTC),
        ),
        (
            {"api_error_status": 503},
            "rejected",
            "limit",
            datetime.fromtimestamp(1795389000, UTC),
        ),
    ],
)
def test_claude_stream_limit_detection(
    result_fields: dict,
    rate_limit_status: str,
    expected_status: str,
    expected_reset: datetime | None,
) -> None:
    # Synthetic input from the observed event schemas; no live exhausted-plan capture exists
    events = [
        {
            "type": "rate_limit_event",
            "rate_limit_info": {"status": rate_limit_status, "resetsAt": 1795389000},
        },
        {
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "result": "You've hit your limit · resets 3am (Europe/Berlin)",
            **result_fields,
        },
    ]
    stdout = "\n".join(json.dumps(event) for event in events)
    outcome = claude.parse(stdout, "", 1)
    assert outcome.status == expected_status
    assert outcome.error == "You've hit your limit · resets 3am (Europe/Berlin)"
    assert outcome.limit_reset_at == expected_reset


# --- model observation ----------------------------------------------------------------


def test_claude_reports_the_assistant_message_model_not_the_init_model() -> None:
    observed = claude.observe_model(sample("claude_stream_read.jsonl"), "claude-haiku-5-5")

    assert observed == ModelObservation("claude-sonnet-5-5", "reported")


def test_claude_falls_back_to_the_model_argument() -> None:
    assert claude.observe_model(sample("claude_ok.json"), "sonnet") == ModelObservation(
        "sonnet", "argument"
    )


@pytest.mark.parametrize("name", ["kimi", "opencode", "codex"])
def test_adapter_reports_only_the_model_argument(name: str) -> None:
    adapter = load_harness(name).adapter

    assert adapter.observe_model("", "provider/model-1") == ModelObservation(
        "provider/model-1", "argument"
    )
    assert adapter.observe_model("", "") == ModelObservation(None, "unknown")


# --- shared cases ---------------------------------------------------------------------


@pytest.mark.parametrize("name", ["kimi", "opencode", "claude", "codex", "zcode"])
def test_empty_output_with_zero_code_is_error(name: str) -> None:
    outcome = load_harness(name).adapter.parse("", "", 0)
    assert outcome.status == "error" and outcome.error == "empty output"


@pytest.mark.parametrize("name", ["kimi", "opencode", "claude", "codex", "zcode"])
def test_broken_output_is_skipped(name: str) -> None:
    broken = '{"role": "assist\nnot json at all\n[1, 2]\n{"type": "text", "part": 5}\n\n'
    outcome = load_harness(name).adapter.parse(broken, "", 0)
    assert outcome.status == "error" and outcome.error == "empty output"
    failed = load_harness(name).adapter.parse(broken, "", 3)
    assert failed.status == "error" and failed.error


@pytest.mark.parametrize("name", ["kimi", "opencode", "claude", "codex", "zcode"])
def test_no_exit_code_is_error(name: str) -> None:
    outcome = load_harness(name).adapter.parse("", "", None)
    assert outcome.status == "error" and outcome.error == "process did not exit"


ANSWER_ABOUT_LIMITS = "Use a rate limit: on quota errors and HTTP 429 back off and retry."


def test_answer_mentioning_limits_is_ok_kimi() -> None:
    stdout = json.dumps({"role": "assistant", "content": ANSWER_ABOUT_LIMITS}) + "\n"
    outcome = kimi.parse(stdout, "", 0)
    assert outcome.status == "ok" and outcome.text == ANSWER_ABOUT_LIMITS


def test_answer_mentioning_limits_is_ok_opencode() -> None:
    stdout = json.dumps(
        {"type": "text", "part": {"messageID": "m1", "type": "text", "text": ANSWER_ABOUT_LIMITS}}
    )
    outcome = opencode.parse(stdout + "\n", "", 0)
    assert outcome.status == "ok" and outcome.text == ANSWER_ABOUT_LIMITS


def test_answer_mentioning_limits_is_ok_claude() -> None:
    stdout = json.dumps({"result": ANSWER_ABOUT_LIMITS, "is_error": False})
    outcome = claude.parse(stdout, "", 0)
    assert outcome.status == "ok" and outcome.text == ANSWER_ABOUT_LIMITS


def test_failed_run_with_answer_about_limits_is_error_not_limit() -> None:
    # limit signs are matched only in service messages, not in the model's reply text
    stdout = json.dumps({"role": "assistant", "content": ANSWER_ABOUT_LIMITS}) + "\n"
    outcome = kimi.parse(stdout, "boom\n", 1)
    assert outcome.status == "error" and outcome.error == "boom"


def test_opencode_content_rejection_is_reported() -> None:
    outcome = opencode.parse(sample("opencode_content_rejected.jsonl"), "", 1)

    assert outcome.status == "error"
    assert outcome.content_rejected
    assert outcome.refusal == "content_refused"
    assert not outcome.model_unavailable
    assert "security_audit_fail" in (outcome.error or "")


def test_opencode_content_rejection_requires_the_typed_marker() -> None:
    line = json.dumps(
        {
            "type": "error",
            "error": {
                "type": "provider.invalid-request",
                "message": "the text security_audit_fail alone is not a provider code",
            },
        }
    )

    outcome = opencode.parse(line + "\n", "", 1)

    assert outcome.status == "error"
    assert outcome.refusal is None
    assert not outcome.content_rejected


def test_opencode_other_invalid_request_is_not_a_content_rejection() -> None:
    line = json.dumps(
        {
            "type": "error",
            "error": {"type": "provider.invalid-request", "message": "max_tokens is too large"},
        }
    )

    outcome = opencode.parse(line + chr(10), "", 1)

    assert outcome.status == "error"
    assert not outcome.content_rejected


def test_opencode_ordinary_error_is_not_a_content_rejection() -> None:
    outcome = opencode.parse(sample("opencode_error.jsonl"), "", 1)

    assert not outcome.content_rejected


@pytest.mark.parametrize(
    ("code", "name"),
    [
        (0xC0000005, "STATUS_ACCESS_VIOLATION"),
        (0xC00000FD, "STATUS_STACK_OVERFLOW"),
        (0xC0000135, "STATUS_DLL_NOT_FOUND"),
        (0xC0000142, "STATUS_DLL_INIT_FAILED"),
        (0xC000013A, "STATUS_CONTROL_C_EXIT"),
        (0xC0000409, "STATUS_STACK_BUFFER_OVERRUN"),
    ],
)
def test_settle_names_a_known_ntstatus_exit_code(code: int, name: str) -> None:
    outcome = settle(exit_code=code, text="", service=[], stderr="")

    assert outcome.error == f"exit code {code} (0x{code:08X} {name})"


def test_settle_shows_an_unknown_ntstatus_exit_code_in_hex() -> None:
    outcome = settle(exit_code=0xC0001234, text="", service=[], stderr="")

    assert outcome.error == f"exit code {0xC0001234} (0xC0001234)"


def test_settle_masks_diagnostics_before_selecting_or_shortening_error_text() -> None:
    pem = "-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----"
    assert settle(exit_code=1, text="", service=[], stderr=pem).error == "[redacted]"

    message = "invalid credential: sk-" + "x" * 1000
    outcome = settle(exit_code=1, text="", service=[], stderr="", harness_error=message)
    assert outcome.error == "invalid credential: [redacted]"


@pytest.mark.parametrize("code", [1, 2, 255, 0xBFFFFFFF, -9])
def test_settle_keeps_an_ordinary_exit_code(code: int) -> None:
    outcome = settle(exit_code=code, text="", service=[], stderr="")

    assert outcome.error == f"exit code {code}"
