"""Shared helpers for harness adapters: outcomes, work-state reports, preambles and limits."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from agent_router.config import Mode
from agent_router.credential_mask import mask_credentials
from agent_router.runner import Invocation, ResolvedExecutable

MAX_ARG_CHARS = 20_000
ERROR_MAX_CHARS = 500
EMPTY_OUTPUT = "empty output"

# Windows NTSTATUS codes surfaced as process exit codes when a harness crashes.
NTSTATUS_NAMES = {
    0xC0000005: "STATUS_ACCESS_VIOLATION",
    0xC00000FD: "STATUS_STACK_OVERFLOW",
    0xC0000135: "STATUS_DLL_NOT_FOUND",
    0xC0000142: "STATUS_DLL_INIT_FAILED",
    0xC000013A: "STATUS_CONTROL_C_EXIT",
    0xC0000409: "STATUS_STACK_BUFFER_OVERRUN",
}
NTSTATUS_MIN = 0xC0000000


def _format_exit_code(exit_code: int) -> str:
    if NTSTATUS_MIN <= exit_code <= 0xFFFFFFFF:
        name = NTSTATUS_NAMES.get(exit_code)
        suffix = f" {name}" if name else ""
        return f"exit code {exit_code} (0x{exit_code:08X}{suffix})"
    return f"exit code {exit_code}"


_RULES = (
    "- Work only inside the current working directory.",
    "- Do not run `git commit`, `git push`, or any command that rewrites git history.",
    "- Do not start long-running background processes.",
    "- When finished, reply with a concise final report of what you did or found.",
    '- End the final answer with AGENT_ROUTER_WORK_STATE={"state":"completed","inputs":[]} '
    "as the last non-empty line; state is completed, needs_input, incomplete or unverified, "
    "and inputs lists what the agent needs.",
)
_READ_RULE = "- This is a read-only task: do not create, modify, or delete any files."

_LIMIT_SIGNS = re.compile(
    r"rate[ _-]?limit|usage[ _-]?limit|quota|limit reached|hit your limit|"
    r"too many requests|(?<!\d)429(?!\d)",
    re.IGNORECASE,
)
_MODEL_UNAVAILABLE_SIGNS = re.compile(r"provider\.no-route|model unavailable", re.IGNORECASE)
_RESET_AT = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})"
)


ModelEvidence = Literal["reported", "argument", "unknown"]
WorkState = Literal["completed", "needs_input", "incomplete", "unverified"]
WorkStateProvenance = Literal["typed", "footer_unverified"]
WORK_STATES: tuple[WorkState, ...] = ("completed", "needs_input", "incomplete", "unverified")
WORK_STATE_PREFIX = "AGENT_ROUTER_WORK_STATE="
WORK_STATE_INPUTS_MAX = 16
WORK_STATE_INPUT_MAX_CHARS = 500
MISSING_WORK_REPORT = object()


def _work_report(value: object) -> tuple[WorkState, tuple[str, ...]] | None:
    """A self-report with exactly the two wire fields and a bounded list of input names."""
    if not isinstance(value, dict) or set(value) != {"state", "inputs"}:
        return None
    state = value["state"]
    inputs = value["inputs"]
    if (
        state not in WORK_STATES
        or not isinstance(inputs, list)
        or len(inputs) > WORK_STATE_INPUTS_MAX
    ):
        return None
    if not all(
        isinstance(item, str) and item.strip() and len(item) <= WORK_STATE_INPUT_MAX_CHARS
        for item in inputs
    ):
        return None
    return state, tuple(inputs)


def _footer_work_report(text: str) -> tuple[WorkState, tuple[str, ...]] | None:
    line = _last_line(text)
    if not line.startswith(WORK_STATE_PREFIX):
        return None
    try:
        value = json.loads(line[len(WORK_STATE_PREFIX) :])
    except ValueError:
        return None
    return _work_report(value)


def _work_state(
    text: str, work_report: object
) -> tuple[WorkState, tuple[str, ...], WorkStateProvenance | None]:
    if work_report is not MISSING_WORK_REPORT:
        report = _work_report(work_report)
        if report is None:
            return "unverified", (), None
        state, inputs = report
        return state, inputs, "typed"
    report = _footer_work_report(text)
    if report is None:
        return "unverified", (), None
    state, inputs = report
    return state, inputs, "footer_unverified"


@dataclass(frozen=True)
class ModelObservation:
    observed_model: str | None = None
    model_evidence: ModelEvidence = "unknown"

    @classmethod
    def reported(cls, model: str) -> ModelObservation:
        value = model.strip()
        return cls(value or None, "reported" if value else "unknown")

    @classmethod
    def argument(cls, model: str) -> ModelObservation:
        value = model.strip()
        return cls(value or None, "argument" if value else "unknown")


@dataclass(frozen=True)
class RunOutcome:
    status: Literal["ok", "error", "limit"]
    text: str = ""
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: float | None = None
    session_id: str | None = None
    limit_reset_at: datetime | None = None
    error: str | None = None
    model_unavailable: bool = False  # the route's model is gone, not a job or quota failure
    content_rejected: bool = False  # the provider refused the request on content grounds
    work_state: WorkState = "unverified"
    work_state_inputs: tuple[str, ...] = ()
    work_state_provenance: WorkStateProvenance | None = None


class Adapter(Protocol):
    name: str
    reports_progress: bool  # whether stdout/stderr show progress while the job runs

    def build(
        self,
        text: str,
        mode: Mode,
        model: str,
        exe: ResolvedExecutable,
        prompt_file: Path,
        *,
        sandbox_write_roots: tuple[Path, ...] = (),
    ) -> Invocation: ...

    def parse(self, stdout: str, stderr: str, exit_code: int | None) -> RunOutcome: ...

    def is_final_line(self, line: str) -> bool: ...

    # optional: `is_progress_line(line) -> bool` tells the runner which stdout lines reset the
    # idle limit; an adapter without it counts all output as progress

    # optional: `quiet_while_working: bool` (False when absent) marks a harness that stays
    # silent while it works; the runner then counts CPU time and changed files as activity,
    # so such a harness is not stopped as idle while it is still doing something

    # optional: `observe_model(stdout, model) -> ModelObservation` reports the model named by
    # the harness output, or only the CLI model argument when the output cannot prove it

    # optional: `check_model(parsed, model, stdout) -> RunOutcome` sees a run that parsed as ok
    # and may reject it; the dispatcher calls it with the route's model, for a harness that can
    # run another model than the one asked for

    # optional: `version_command(exe) -> (argv, env)` prints the harness version where
    # `<exe> --version` would not; `doctor` runs it instead of the default command

    # optional: `login_env: tuple[tuple[str, ...], ...]` lists groups of environment variables
    # of which a job needs one set, and `login_hint: str` says what to do when one is missing


def with_preamble(prompt: str, mode: Mode) -> str:
    """Prompt prefixed with executor rules; read mode adds a ban on changing files."""
    lines = ["[agent-router] You are executing a delegated task for an orchestrator.", "Rules:"]
    lines.extend(_RULES)
    if mode == "read":
        lines.append(_READ_RULE)
    lines.append("---")
    return "\n".join(lines) + "\n" + prompt


def looks_like_limit(text: str) -> bool:
    """Whether a harness service message looks like hitting the subscription limit."""
    return bool(_LIMIT_SIGNS.search(text))


def looks_like_model_unavailable(text: str) -> bool:
    """Whether a harness service message reports the route's model as unavailable."""
    return bool(_MODEL_UNAVAILABLE_SIGNS.search(text))


def reset_time(text: str) -> datetime | None:
    """Limit reset time from a message: the first ISO 8601 timestamp with a timezone."""
    for match in _RESET_AT.finditer(text):
        raw = match.group(0).replace(" ", "T")
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            found = datetime.fromisoformat(raw)
        except ValueError:
            continue
        if found.tzinfo is not None:
            return found
    return None


def executable(exe: ResolvedExecutable) -> str:
    if exe.path is None:
        raise ValueError("harness executable not found")
    return str(exe.path)


def login_warning(name: str, adapter: object) -> str | None:
    """Why the harness's jobs cannot run for a missing sign-in, or None when all is set."""
    unset = [
        f"{' or '.join(group)} not set"
        for group in getattr(adapter, "login_env", ())
        if not any(os.environ.get(variable) for variable in group)
    ]
    if not unset:
        return None
    return (
        f"harness {name} is not signed in for its jobs ({', '.join(unset)}): {adapter.login_hint}"
    )


def json_lines(stdout: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Output lines split into JSON objects and everything else (harness service messages)."""
    events: list[dict[str, Any]] = []
    other: list[str] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            other.append(line)
            continue
        if isinstance(value, dict):
            events.append(value)
        else:
            other.append(line)
    return events, other


def as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _short(text: str) -> str:
    text = text.strip()
    return text if len(text) <= ERROR_MAX_CHARS else text[-ERROR_MAX_CHARS:]


def _last_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""


def settle(
    *,
    exit_code: int | None,
    text: str,
    service: list[str],
    stderr: str,
    limit_hint: bool = False,
    harness_error: str | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    cost_usd: float | None = None,
    session_id: str | None = None,
    limit_reset_at: datetime | None = None,
    model_unavailable_hint: bool = False,
    content_rejected_hint: bool = False,
    work_report: object = MISSING_WORK_REPORT,
) -> RunOutcome:
    """Shared outcome resolution order.

    Zero exit code with non-empty text is always ok. Otherwise limit, if limit signs appear
    in the service messages (`service`, stderr) or the harness itself reported the error as
    a limit (`limit_hint`); otherwise error. The model response text is not checked for
    limit signs. Error outcomes are marked as model-unavailable when the service messages
    report the route's model as gone (`model_unavailable_hint` or the signs); a provider
    content rejection (`content_rejected_hint`) is reported the same way.

    A valid typed `work_report` takes precedence over the strict footer in the answer text.
    Footer-derived values have `footer_unverified` provenance. A missing, misplaced or malformed
    report yields `unverified` without changing the process outcome.
    """
    common = {
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": cost_usd,
        "session_id": session_id,
    }
    state, inputs, provenance = _work_state(text, work_report)
    common.update(
        work_state=state,
        work_state_inputs=inputs,
        work_state_provenance=provenance,
    )
    if exit_code == 0 and text.strip():
        return RunOutcome("ok", text=text, **common)
    notes = "\n".join([*service, stderr])
    unavailable = model_unavailable_hint or looks_like_model_unavailable(notes)
    if harness_error:
        message = mask_credentials(harness_error)
    elif exit_code == 0:
        message = EMPTY_OUTPUT
    else:
        message = _last_line(mask_credentials(stderr)) or _last_line(
            mask_credentials("\n".join(service))
        )
        if not message:
            message = "process did not exit" if exit_code is None else _format_exit_code(exit_code)
    if limit_hint or looks_like_limit(notes):
        return RunOutcome(
            "limit",
            text=text,
            limit_reset_at=limit_reset_at or reset_time(notes),
            error=_short(message),
            **common,
        )
    return RunOutcome(
        "error",
        text=text,
        error=_short(message),
        model_unavailable=unavailable,
        content_rejected=content_rejected_hint,
        **common,
    )
