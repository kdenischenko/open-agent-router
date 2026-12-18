"""ZCode CLI adapter: `ZCode.exe zcode.cjs -p <text> --output-format stream-json`.

The CLI core ships inside the desktop bundle next to `ZCode.exe`; there is no `zcode` command
on PATH. The headless core has no flag for the model: a run takes its model and reasoning level
from a provider config file written next to the job's prompt, and it runs under an isolated
profile so that the user's plugins, hooks and MCP servers are not loaded.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path

from agent_router.adapters.base import (
    MAX_ARG_CHARS,
    ModelObservation,
    RunOutcome,
    as_int,
    executable,
    json_lines,
    settle,
)
from agent_router.config import Mode, home_dir
from agent_router.credential_mask import mask_credentials
from agent_router.registry import HarnessSpec
from agent_router.runner import Invocation, ResolvedExecutable

CORE = Path("resources") / "glm" / "zcode.cjs"
# started on its own, the core does not find its built-in provider config: both point to it
BUILTIN_CONFIG = Path("resources") / "config" / "provider" / "zcode-builtin.json"
DEFAULT_PROVIDER = "account:zai-individual-coding-plan"
DEFAULT_LEVEL = "max"
LEVELS = ("low", "high", "max")
_MODE = {"read": "plan", "write": "yolo"}
_ATTACH_PHRASE = "The attached file holds the task: execute it exactly."
_PLAN_TOOL = "ExitPlanMode"
_TURN_FAILED = "turn.failed"
_DIAGNOSTIC = "ZCode Built-in "
# plan credits that Z.AI reports as exhausted, beyond the limit signs every harness shares
_LIMIT = re.compile(
    r"credit_balance_exhausted|(?:spend|usage)_limit_exceeded|\b(?:2056|20097|131[6-9]|132[01])\b"
)
# the headless core reports a missing CLI sign-in as a missing model
_NO_SIGN_IN = "Select a model before sending a message"
_SIGN_IN_ERROR = (
    "zcode is not signed in for headless runs (ZCode: Select a model before sending a message): "
    "set ZCODE_CREDENTIALS_FILE and ZCODE_CREDENTIAL_SECRET in the environment of the gateway "
    "and sign in once with the ZCode CLI"
)
Selection = tuple[str, str, str]


def parse_model(model: str) -> Selection:
    """Route model as (provider, model id, reasoning level): `id$level` or `provider/id$level`."""
    name, separator, level = model.partition("$")
    provider, slash, model_id = name.rpartition("/")
    if not slash:
        provider, model_id = DEFAULT_PROVIDER, name
    if not model_id:
        raise ValueError(f"zcode route needs a model such as GLM-5.4${DEFAULT_LEVEL}")
    # ZCode runs an unknown level at its default without a word, so the level is checked here
    level = level if separator and level else DEFAULT_LEVEL
    if level not in LEVELS:
        raise ValueError(f'zcode reasoning level "{level}" is not one of low, high, max')
    return provider, model_id, level


def format_model(selection: Selection) -> str:
    provider, model_id, level = selection
    if provider == DEFAULT_PROVIDER:
        return f"{model_id}${level}"
    return f"{provider}/{model_id}${level}"


def provider_config(selection: Selection) -> str:
    """Personal provider config in the canonical key order: ZCode rewrites any other shape."""
    provider, model_id, level = selection
    return json.dumps(
        {
            "schemaVersion": 1,
            "config": {
                "providerConfigRules": {"providerRules": []},
                "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
                "defaultModelSelection": {
                    "providerId": provider,
                    "modelId": model_id,
                    "options": {"reasoningLevel": level},
                },
            },
        },
        separators=(",", ":"),
    )


def run_selection(event: dict[str, object]) -> Selection | None:
    """The model a `turn.started` event names for the run, or None when the event has none."""
    payload = event.get("payload")
    intent = payload.get("intent") if isinstance(payload, dict) else None
    selection = intent.get("modelSelection") if isinstance(intent, dict) else None
    if not isinstance(selection, dict):
        return None
    provider = selection.get("providerId")
    model_id = selection.get("modelId")
    if not isinstance(provider, str) or not isinstance(model_id, str):
        return None
    options = selection.get("options")
    level = options.get("reasoningLevel") if isinstance(options, dict) else None
    return provider, model_id, level if isinstance(level, str) and level else DEFAULT_LEVEL


def _failure(error: dict[str, object]) -> str:
    """Message of a failed turn with the provider code and details, each of them once."""
    message = error.get("message")
    parts: list[object] = [message]
    code = error.get("code")
    if isinstance(code, str) and code and not (isinstance(message, str) and code in message):
        parts.append(f"code {code}")
    parts += [error.get("detail"), error.get("underlyingErrorMessage")]
    return ": ".join(dict.fromkeys(part for part in parts if isinstance(part, str) and part))


def _stderr_error(stderr: str) -> str | None:
    """The last `Error:` line of stderr, without the prefix: diagnostics may follow it."""
    for line in reversed(mask_credentials(stderr).splitlines()):
        line = line.strip()
        if line.startswith("Error: "):
            message = line[len("Error: ") :].strip()
            return _SIGN_IN_ERROR if _NO_SIGN_IN in message else message
    return None


def _run_selection(stdout: str) -> Selection | None:
    events, _ = json_lines(stdout)
    return next((run_selection(event) for event in events if run_selection(event)), None)


class ZCodeAdapter:
    name = "zcode"
    reports_progress = True
    supports_resume = False
    supports_model_report = True
    supports_work_state = True
    # while a tool runs nothing reaches the output, so CPU time and changed files count as activity
    quiet_while_working = True
    # each group needs one of its variables in the gateway's environment for a signed-in run
    login_env = (
        ("ZCODE_CREDENTIALS_FILE",),
        ("ZCODE_CREDENTIAL_SECRET", "ZCODE_CREDENTIAL_SECRET_FILE"),
    )
    login_hint = (
        "jobs need the sign-in of the ZCode CLI itself: set ZCODE_CREDENTIALS_FILE and "
        "ZCODE_CREDENTIAL_SECRET in the environment of the gateway and sign in once; the "
        "gateway's start script or service unit sets them, never the user or machine level "
        "(the ZCode desktop app inherits them and can no longer sign in); this check reads the "
        "environment of the command it runs in, so run it through that script "
        "(docs/INSTALL.md, ZCode)"
    )

    def __init__(self, home: Path | None = None) -> None:
        self._home = home

    @property
    def home(self) -> Path:
        """The profile of every job: under the gateway home, away from the user's own config."""
        return self._home if self._home is not None else home_dir() / "zcode-home"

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
        if resume_session is not None:
            raise ValueError("zcode has no confirmed one-shot resume option")
        root = Path(executable(exe))
        selection = parse_model(model)
        digest = hashlib.sha256(model.encode("utf-8")).hexdigest()[:12]
        config_file = prompt_file.parent / f"zcode-model-{digest}.json"
        config_file.write_text(provider_config(selection), encoding="utf-8")
        by_file = exe.is_shim or len(text) > MAX_ARG_CHARS
        argv = [str(root), str(root.parent / CORE), "-p", _ATTACH_PHRASE if by_file else text]
        if by_file:
            argv += ["--attach", str(prompt_file)]
        argv += ["--mode", _MODE[mode], "--output-format", "stream-json", "--no-color"]
        builtin = str(root.parent / BUILTIN_CONFIG)
        return Invocation(
            tuple(argv),
            env={
                "ELECTRON_RUN_AS_NODE": "1",
                "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE": builtin,
                "ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE": builtin,
                "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE": str(config_file),
                "USERPROFILE": str(self.home),
            },
        )

    def parse(self, stdout: str, stderr: str, exit_code: int | None) -> RunOutcome:
        events, service = json_lines(stdout)
        text = ""
        plan = ""
        session_id: str | None = None
        tokens_in: int | None = None
        tokens_out: int | None = None
        harness_error: str | None = None
        turn_failed = False
        for event in events:
            kind = event.get("type")
            payload = event.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            if session_id is None and isinstance(event.get("sessionId"), str):
                session_id = event["sessionId"]
            if kind == "model.streaming" and payload.get("kind") == "tool_call":
                # plan mode ends with the plan handed over through a tool that headless runs deny
                tool_input = payload.get("input")
                candidate = tool_input.get("plan") if isinstance(tool_input, dict) else None
                if payload.get("toolName") == _PLAN_TOOL and isinstance(candidate, str):
                    plan = candidate
            elif kind == _TURN_FAILED:
                turn_failed = True
                error = payload.get("error")
                message = _failure(error) if isinstance(error, dict) else ""
                if message:
                    service.append(message)
                    harness_error = message
            elif kind in ("turn.completed", "result"):
                summary = payload if kind == "turn.completed" else event
                response = summary.get("response")
                if isinstance(response, str) and response.strip():
                    text = response
                usage = summary.get("usage")
                if isinstance(usage, dict):
                    if "inputTokens" in usage:
                        tokens_in = as_int(usage.get("inputTokens"))
                    if "outputTokens" in usage:
                        tokens_out = as_int(usage.get("outputTokens"))
        if not text and plan.strip():
            text = plan
        # a failed turn is never a success, whatever text and exit code follow it
        if turn_failed and exit_code == 0:
            exit_code = 1
        # the core prints a provider config diagnostic to stderr on every run, success included
        notes = "\n".join(line for line in stderr.splitlines() if not line.startswith(_DIAGNOSTIC))
        if harness_error is None:
            harness_error = _stderr_error(notes)
        return settle(
            exit_code=exit_code,
            text=text,
            service=service,
            stderr=notes,
            limit_hint=bool(_LIMIT.search("\n".join([*service, notes]))),
            harness_error=harness_error,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            session_id=session_id,
        )

    def observe_model(self, stdout: str, model: str) -> ModelObservation:
        used = _run_selection(stdout)
        return ModelObservation() if used is None else ModelObservation.reported(format_model(used))

    def check_model(self, parsed: RunOutcome, model: str, stdout: str) -> RunOutcome:
        """A run that did not prove to use the route's model is an error: ZCode falls back silently.

        A run that reports no model at all is rejected too: nothing tells which model did the work.
        """
        if parsed.status != "ok":
            return parsed
        used = _run_selection(stdout)
        expected = parse_model(model)
        if used == expected:
            return parsed
        ran = format_model(used) if used is not None else "an unreported model"
        return replace(
            parsed,
            status="error",
            text="",
            error=f"zcode ran {ran} instead of {format_model(expected)}",
            model_unavailable=True,
        )

    def is_final_line(self, line: str) -> bool:
        events, _ = json_lines(line)
        return bool(events) and events[0].get("type") == "result"

    def is_progress_line(self, line: str) -> bool:
        events, _ = json_lines(line)
        return isinstance(events[0].get("type"), str) if events else False

    def version_command(self, exe: ResolvedExecutable) -> tuple[tuple[str, ...], dict[str, str]]:
        """`ZCode.exe --version` would open the desktop app: the core prints the version."""
        root = executable(exe)
        return (root, str(Path(root).parent / CORE), "--version"), {"ELECTRON_RUN_AS_NODE": "1"}


HARNESS = HarnessSpec("zcode", ZCodeAdapter(), ("zcode",), spend="journal", min_version="0.18.4")
