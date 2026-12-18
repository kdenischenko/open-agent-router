"""Claude Code adapter: `claude -p --output-format stream-json --verbose`, prompt via stdin.

The output format was verified live with Claude Code CLI 2.1.330 on Windows.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_router.adapters.base import (
    MISSING_WORK_REPORT,
    WORK_STATE_INPUT_MAX_CHARS,
    WORK_STATE_INPUTS_MAX,
    WORK_STATES,
    ModelObservation,
    RunOutcome,
    as_int,
    executable,
    json_lines,
    settle,
)
from agent_router.config import Mode
from agent_router.registry import HarnessSpec
from agent_router.runner import Invocation, ResolvedExecutable

_PERMISSION = {"read": "plan", "write": "bypassPermissions"}
_INPUT_TOKENS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_WORK_STATE_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "state": {"type": "string", "enum": list(WORK_STATES)},
            "inputs": {
                "type": "array",
                "maxItems": WORK_STATE_INPUTS_MAX,
                "items": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": WORK_STATE_INPUT_MAX_CHARS,
                    "pattern": r"\S",
                },
            },
        },
        "required": ["state", "inputs"],
        "additionalProperties": False,
    },
    separators=(",", ":"),
)


def _result_object(
    stdout: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[str]]:
    """Result object from one legacy JSON document or the stream's result event."""
    try:
        whole = json.loads(stdout)
    except ValueError:
        whole = None
    if isinstance(whole, dict):
        return whole, [whole], []
    events, other = json_lines(stdout)
    for event in reversed(events):
        if event.get("type") == "result":
            return event, events, other
    return None, events, other


def _last_rate_limit(events: list[dict[str, Any]]) -> dict[str, Any]:
    for event in reversed(events):
        if event.get("type") == "rate_limit_event":
            info = event.get("rate_limit_info")
            return info if isinstance(info, dict) else {}
    return {}


def _limit_reset(rate_limit: dict[str, Any]) -> datetime | None:
    if rate_limit.get("status") != "rejected":
        return None
    value = rate_limit.get("resetsAt")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None


class ClaudeAdapter:
    name = "claude"
    reports_progress = True
    supports_resume = False
    supports_model_report = False
    supports_work_state = False

    def build(
        self,
        text: str,
        mode: Mode,
        model: str,
        exe: ResolvedExecutable,
        prompt_file: Path,
        *,
        sandbox_write_roots: tuple[Path, ...] = (),
        resume_session: str | None = None,
    ) -> Invocation:
        schema = [] if exe.is_shim else ["--json-schema", _WORK_STATE_SCHEMA]
        argv = [
            executable(exe),
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            model,
            *schema,
            "--permission-mode",
            _PERMISSION[mode],
            "--setting-sources",
            "project",
            "--strict-mcp-config",
        ]
        if resume_session is not None:
            argv += ["--resume", resume_session]
        return Invocation(tuple(argv), stdin_text=text)

    def parse(self, stdout: str, stderr: str, exit_code: int | None) -> RunOutcome:
        result, events, service = _result_object(stdout)
        if result is None:
            return settle(exit_code=exit_code, text="", service=service, stderr=stderr)
        raw = result.get("result")
        answer = raw if isinstance(raw, str) else ""
        failed = result.get("is_error") is True
        usage = result.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        cost = result.get("total_cost_usd")
        session = result.get("session_id")
        rate_limit = _last_rate_limit(events)
        api_error_status = result.get("api_error_status")
        provider_rate_limit_hint = (
            api_error_status == 429 or result.get("api_error_type") == "rate_limit_error"
        )
        provider_server_error_hint = (
            isinstance(api_error_status, (int, float))
            and not isinstance(api_error_status, bool)
            and api_error_status >= 500
        ) or result.get("api_error_type") in {"api_error", "overloaded_error"}
        limit_hint = rate_limit.get("status") == "rejected"
        harness_error: str | None = None
        if failed or limit_hint or provider_rate_limit_hint or provider_server_error_hint:
            # with is_error, the result field holds the harness's message, not the model's reply
            harness_error = answer.strip() or str(result.get("subtype") or "harness error")
            service.append(harness_error)
        tokens_in = (
            sum(as_int(usage.get(key)) for key in _INPUT_TOKENS)
            if any(key in usage for key in _INPUT_TOKENS)
            else None
        )
        return settle(
            exit_code=1
            if (limit_hint or provider_rate_limit_hint or provider_server_error_hint)
            and exit_code == 0
            else exit_code,
            text="" if failed else answer,
            service=service,
            stderr=stderr,
            limit_hint=limit_hint,
            provider_rate_limit_hint=provider_rate_limit_hint,
            provider_server_error_hint=provider_server_error_hint,
            harness_error=harness_error,
            tokens_in=tokens_in,
            tokens_out=as_int(usage.get("output_tokens")) if "output_tokens" in usage else None,
            cost_usd=float(cost)
            if isinstance(cost, (int, float)) and not isinstance(cost, bool)
            else None,
            session_id=session if isinstance(session, str) else None,
            limit_reset_at=_limit_reset(rate_limit),
            work_report=result.get("structured_output", MISSING_WORK_REPORT),
        )

    def observe_model(self, stdout: str, model: str) -> ModelObservation:
        _, events, _ = _result_object(stdout)
        for event in reversed(events):
            if event.get("type") != "assistant":
                continue
            message = event.get("message")
            reported = message.get("model") if isinstance(message, dict) else None
            if isinstance(reported, str) and reported.strip():
                return ModelObservation.reported(reported)
        return ModelObservation.argument(model)

    def is_final_line(self, line: str) -> bool:
        events, _ = json_lines(line)
        return bool(events) and events[0].get("type") == "result"


HARNESS = HarnessSpec("claude", ClaudeAdapter(), ("claude",), spend="journal")
