"""Issue plan block: the grammar of the `## Classification` block of an issue and its validator.

An issue written for automatic routing carries its tier, task profile and readiness in one
machine-readable block. An orchestrator checks the block and passes the fields to the gateway as
the caller's declaration, so a malformed plan is refused before it becomes a job. The workflow
and the grammar are described in docs/TASK_PROFILE.md.
"""

from __future__ import annotations

import json
import re
from typing import Any

from agent_router.config_model import TIERS
from agent_router.task_profile import SCOPE_VALUES, WORK_VALUES

SCHEMA = "issue-plan/1"
BLOCK_KEYS = (
    "schema",
    "tier",
    "work",
    "scope",
    "ready",
    "blockers",
    "priority",
    "signals",
    "rationale",
)
SIGNAL_KEYS = ("api_change", "migration", "tests_exist", "recipe", "modules")
PRIORITY_VALUES = ("high", "normal", "low")
API_CHANGE_VALUES = ("none", "additive", "breaking")
RECIPE_VALUES = ("full", "partial")
# only work that changes code needs existing tests for the cheap tier
CODE_WORKS = ("implement", "fix", "refactor")
RATIONALE_MAX = 500

# a block with several faults reports the first of these, in this order
ERROR_CODES = (
    "plan_block_missing",
    "plan_block_ambiguous",
    "plan_block_invalid",
    "plan_block_blocked",
    "plan_block_tier_mismatch",
)

_HEADING = re.compile(r"##\s+Classification\s*", re.IGNORECASE)
_FENCE_OPEN = re.compile(r"```json\s*", re.IGNORECASE)
_FENCE_CLOSE = re.compile(r"```\s*")
_MARKDOWN_HEADING = re.compile(r"#{1,6}\s")


class PlanBlockError(ValueError):
    """The issue body has no valid plan block; `code` is one of ERROR_CODES."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def check_plan(text: str) -> dict[str, Any]:
    """Return the plan block of an issue body, or raise PlanBlockError for its first fault.

    Inside `plan_block_invalid` the keys of the block come first, then its fields in the order
    of BLOCK_KEYS, then the keys and the fields of `signals`.
    """
    return _validate(_load(text))


def _load(text: str) -> Any:
    """Parse the one fenced json block under the one `## Classification` heading."""
    lines = text.splitlines()
    headings = [index for index, line in enumerate(lines) if _HEADING.fullmatch(line)]
    if not headings:
        raise PlanBlockError("plan_block_missing", "no '## Classification' heading")
    blocks: list[str] = []
    for index in headings:
        # the section of a heading ends at the next heading of any level
        end = index + 1
        while end < len(lines) and not _MARKDOWN_HEADING.match(lines[end]):
            end += 1
        blocks.extend(_fenced_json(lines, index + 1, end))
    if not blocks:
        raise PlanBlockError("plan_block_missing", "no fenced json block under '## Classification'")
    if len(headings) > 1:
        raise PlanBlockError(
            "plan_block_ambiguous", f"{len(headings)} '## Classification' headings"
        )
    if len(blocks) > 1:
        raise PlanBlockError(
            "plan_block_ambiguous",
            f"{len(blocks)} fenced json blocks under '## Classification'",
        )
    try:
        return json.loads(blocks[0])
    except json.JSONDecodeError as exc:
        raise PlanBlockError("plan_block_invalid", f"json: {exc.msg}") from exc


def _fenced_json(lines: list[str], start: int, end: int) -> list[str]:
    """The text inside each fenced json block between two line positions.

    A fence that never closes runs to the end of the range, so its text is what the reader sees.
    """
    found: list[str] = []
    position = start
    while position < end:
        if _FENCE_OPEN.fullmatch(lines[position]):
            close = position + 1
            while close < end and not _FENCE_CLOSE.fullmatch(lines[close]):
                close += 1
            found.append("\n".join(lines[position + 1 : close]))
            position = close + 1
        else:
            position += 1
    return found


def _validate(block: Any) -> dict[str, Any]:
    if not isinstance(block, dict):
        raise PlanBlockError("plan_block_invalid", "json: the block is not an object")
    _check_keys(block, BLOCK_KEYS, "block")
    if block["schema"] != SCHEMA:
        raise PlanBlockError("plan_block_invalid", f"schema: {block['schema']!r} is not {SCHEMA!r}")
    _check_choice(block["tier"], "tier", TIERS)
    _check_choice(block["work"], "work", WORK_VALUES)
    _check_choice(block["scope"], "scope", SCOPE_VALUES)
    _check_choice(block["priority"], "priority", PRIORITY_VALUES)
    _check_boolean(block["ready"], "ready")
    blockers = _strings(block["blockers"], "blockers")
    if not block["ready"] and not blockers:
        raise PlanBlockError(
            "plan_block_invalid", "blockers: ready is false but no blocker is named"
        )
    rationale = block["rationale"]
    if not isinstance(rationale, str) or not rationale.strip():
        raise PlanBlockError("plan_block_invalid", "rationale: must be a non-empty string")
    if len(rationale) > RATIONALE_MAX:
        raise PlanBlockError(
            "plan_block_invalid", f"rationale: {len(rationale)} characters, at most {RATIONALE_MAX}"
        )
    signals = block["signals"]
    if not isinstance(signals, dict):
        raise PlanBlockError("plan_block_invalid", "signals: must be an object")
    _check_keys(signals, SIGNAL_KEYS, "signals")
    _check_choice(signals["api_change"], "signals.api_change", API_CHANGE_VALUES)
    _check_choice(signals["recipe"], "signals.recipe", RECIPE_VALUES)
    _check_boolean(signals["migration"], "signals.migration")
    _check_boolean(signals["tests_exist"], "signals.tests_exist")
    modules = _strings(signals["modules"], "signals.modules")
    if len(set(modules)) != len(modules):
        raise PlanBlockError("plan_block_invalid", "signals.modules: a name is repeated")
    # a block with several faults reports the first code of ERROR_CODES: the grammar faults
    # come before the blocked state, and the tier after both
    if block["ready"] and blockers:
        raise PlanBlockError("plan_block_blocked", f"ready is true with {len(blockers)} blocker(s)")
    _check_tier(block, modules)
    return block


def _check_keys(obj: dict[str, Any], expected: tuple[str, ...], where: str) -> None:
    unknown = sorted(set(obj) - set(expected))
    missing = sorted(set(expected) - set(obj))
    if unknown:
        raise PlanBlockError("plan_block_invalid", f"{where}: unknown key {unknown[0]!r}")
    if missing:
        raise PlanBlockError("plan_block_invalid", f"{where}: missing key {missing[0]!r}")


def _check_choice(value: Any, field: str, choices: tuple[str, ...]) -> None:
    if value not in choices:
        raise PlanBlockError(
            "plan_block_invalid", f"{field}: {value!r} is not one of {', '.join(choices)}"
        )


def _check_boolean(value: Any, field: str) -> None:
    if not isinstance(value, bool):
        raise PlanBlockError("plan_block_invalid", f"{field}: {value!r} is not a boolean")


def _strings(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise PlanBlockError(
            "plan_block_invalid", f"{field}: must be an array of non-empty strings"
        )
    return value


def _check_tier(block: dict[str, Any], modules: list[str]) -> None:
    """Refuse a tier the signals do not allow; a stricter tier is the planner's choice."""
    signals = block["signals"]
    tier = block["tier"]
    if tier != "strong" and (signals["migration"] or signals["api_change"] == "breaking"):
        raise PlanBlockError(
            "plan_block_tier_mismatch", "tier: migration or a breaking api_change needs strong"
        )
    if tier != "cheap":
        return
    unmet = []
    if signals["recipe"] != "full":
        unmet.append("recipe full")
    if signals["api_change"] != "none" or signals["migration"]:
        unmet.append("no api_change and no migration")
    if block["work"] in CODE_WORKS and not signals["tests_exist"]:
        unmet.append("tests_exist for code")
    if len(modules) > 1:
        unmet.append("at most one module")
    if unmet:
        raise PlanBlockError("plan_block_tier_mismatch", "tier: cheap needs " + ", ".join(unmet))
