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
from agent_router.jobs import Refusal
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
)
_FOOTER_RULE = (
    '- End the final answer with AGENT_ROUTER_WORK_STATE={"state":"completed","inputs":[]} '
    "as the last non-empty line; state is completed, needs_input, incomplete or unverified, "
    "and inputs lists what the agent needs."
)
_READ_RULE = "- This is a read-only task: do not create, modify, or delete any files."
_STRUCTURED_FINDINGS_RULES = (
    "- End this review with exactly one `agent-router-findings` JSON fence and no prose after it.",
    '- The fence contains {"findings": [...]}; each finding has severity (blocker, warning or '
    "nit), category, claim and evidence.",
    "- Evidence has files and commands arrays. Each file has a repository-relative path and an "
    'optional lines range such as "10-42"; paths outside the reviewed diff are allowed.',
    "- Each command has command and self_reported: true. Commands are claimed by you and are "
    "not run or verified by the gateway.",
    "- Use empty evidence arrays when there is no evidence. A blocker without evidence is "
    "reported as unverified.",
    "```agent-router-findings",
    '{"findings": [{"severity": "blocker", "category": "correctness", "claim": "concrete '
    'claim", "evidence": {"files": [{"path": "src/example.py", "lines": "10-42"}], '
    '"commands": [{"command": "pytest tests/test_example.py", "self_reported": true}]}}]}',
    "```",
)

_LIMIT_SIGNS = re.compile(
    r"usage[ _-]?limit|quota|limit reached|hit your limit",
    re.IGNORECASE,
)
_PROVIDER_RATE_LIMIT_SIGNS = re.compile(
    r"rate[ _-]?limit|too many requests|(?<!\d)429(?!\d)",
    re.IGNORECASE,
)
# a bare 5xx status must stand on its own, set off by punctuation or the end of a line: a number
# glued to a port, a stack frame, an identifier or a count (`127.0.0.1:502`, `main.js:502:11`,
# `req_502abc`, `502 tokens`) is not a status
_PROVIDER_SERVER_ERROR_SIGNS = re.compile(
    r"\bHTTP[ /]?5\d{2}\b|internal[ _-]?server[ _-]?error|bad[ _-]?gateway|"
    r"service[ _-]?unavailable|unavailable[ _-]?service|gateway[ _-]?timeout|"
    r"(?<![\w,.:\-/])5\d{2}(?!\.\d)(?=\s*(?:[^\w\s]|\n|$))",
    re.IGNORECASE,
)
_MODEL_UNAVAILABLE_SIGNS = re.compile(r"provider\.no-route|model unavailable", re.IGNORECASE)
_RESET_AT = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})"
)


ModelEvidence = Literal["reported", "argument", "unknown"]
WorkState = Literal["completed", "needs_input", "incomplete", "unverified"]
# how a work state arrived: `typed` from a `work_report` an adapter passed to settle (none of the
# built-in adapters does), `footer_unverified` from the footer line of the answer text; None when
# no valid report was obtained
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
    refusal: Refusal | None = None  # typed provider refusal; never inferred from free text
    work_state: WorkState = "unverified"
    work_state_inputs: tuple[str, ...] = ()
    work_state_provenance: WorkStateProvenance | None = None

    def __post_init__(self) -> None:
        refusal = self.refusal
        if refusal is None:
            if self.model_unavailable:
                refusal = "model_unavailable"
            elif self.content_rejected:
                refusal = "content_refused"
        object.__setattr__(self, "refusal", refusal)
        object.__setattr__(self, "model_unavailable", refusal == "model_unavailable")
        object.__setattr__(self, "content_rejected", refusal == "content_refused")


class Adapter(Protocol):
    name: str
    reports_progress: bool  # whether stdout/stderr show progress while the job runs
    supports_resume: bool  # whether the harness accepts native session resume in one-shot mode
    supports_model_report: bool  # whether output can show that the harness used another model
    supports_work_state: bool  # whether CPU and file changes show work while output is quiet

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

    # optional: `release_session(session_id)` runs when the attempt launched with
    # `resume_session=session_id` has ended, whether or not its output was parsed; an adapter
    # that keeps a mark for the session from `build` until `parse` drops it there

    # optional: `version_command(exe) -> (argv, env)` prints the harness version where
    # `<exe> --version` would not; `doctor` runs it instead of the default command

    # optional: `login_env: tuple[tuple[str, ...], ...]` lists groups of environment variables
    # of which a job needs one set, and `login_hint: str` says what to do when one is missing


def with_preamble(prompt: str, mode: Mode, *, structured_findings: bool = False) -> str:
    """Prompt prefixed with executor rules and any opt-in response format."""
    lines = ["[agent-router] You are executing a delegated task for an orchestrator.", "Rules:"]
    lines.extend(_RULES)
    if not structured_findings:
        # the fence of a structured review has to end its answer, and is parsed only when it
        # does: a footer after it would void the findings, so such a review carries no work state
        lines.append(_FOOTER_RULE)
    if mode == "read":
        lines.append(_READ_RULE)
    if structured_findings:
        lines.extend(_STRUCTURED_FINDINGS_RULES)
    lines.append("---")
    return "\n".join(lines) + "\n" + prompt


def looks_like_limit(text: str) -> bool:
    """Whether a harness service message looks like hitting the subscription limit."""
    return bool(_LIMIT_SIGNS.search(text))


def _looks_like_provider_rate_limit(text: str) -> bool:
    return bool(_PROVIDER_RATE_LIMIT_SIGNS.search(text))


def _looks_like_provider_server_error(text: str) -> bool:
    return bool(_PROVIDER_SERVER_ERROR_SIGNS.search(text))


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
    provider_rate_limit_hint: bool = False,
    provider_server_error_hint: bool = False,
    harness_error: str | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    cost_usd: float | None = None,
    session_id: str | None = None,
    limit_reset_at: datetime | None = None,
    model_unavailable_hint: bool = False,
    content_rejected_hint: bool = False,
    work_report: object = MISSING_WORK_REPORT,
    refusal_hint: Refusal | None = None,
) -> RunOutcome:
    """Shared outcome resolution order.

    Zero exit code with non-empty text is ok unless a typed refusal was reported. A typed refusal
    is an error before limit heuristics, and typed subscription exhaustion (`limit_hint`) is a
    limit before provider-error heuristics. Otherwise a provider server error reported by an
    adapter (`provider_server_error_hint`), a 5xx status in the text, with or without `HTTP` in
    front of it, or a service message naming a server error is an error. Without one,
    subscription-limit signs in service messages (`service`, stderr), or a provider rate limit
    with a reported reset time, produce a limit; a provider rate limit without those signals is
    an error. The model response text is not checked for limit signs. Error outcomes carry a
    refusal only when the adapter supplies a typed class (`refusal_hint`, or a legacy typed
    hint); service-message text alone is never classified.

    A valid typed `work_report` takes precedence over the strict footer in the answer text. It is
    the entry point for a harness whose typed report can be verified; none of the built-in
    adapters passes one, so every report comes from the footer. Footer-derived values have
    `footer_unverified` provenance. A missing, misplaced or malformed report yields `unverified`
    without changing the process outcome.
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
    refusal = refusal_hint
    if refusal is None and model_unavailable_hint:
        refusal = "model_unavailable"
    elif refusal is None and content_rejected_hint:
        refusal = "content_refused"
    if exit_code == 0 and text.strip() and refusal is None:
        return RunOutcome("ok", text=text, **common)
    notes = "\n".join([*service, stderr])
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
    provider_rate_limit = provider_rate_limit_hint or _looks_like_provider_rate_limit(notes)
    reported_reset = reset_time(notes)
    subscription_limit = looks_like_limit(notes) or (
        provider_rate_limit and reported_reset is not None
    )
    server_error = provider_server_error_hint or _looks_like_provider_server_error(notes)
    if refusal is None and (limit_hint or (subscription_limit and not server_error)):
        return RunOutcome(
            "limit",
            text=text,
            limit_reset_at=limit_reset_at or reported_reset,
            error=_short(message),
            **common,
        )
    return RunOutcome(
        "error",
        text=text,
        error=_short(message),
        refusal=refusal,
        **common,
    )
