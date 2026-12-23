"""Issue plan block: the grammar of the `## Classification` block and its validator."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest

from agent_router import plan_block
from agent_router.config_model import TIERS
from agent_router.task_profile import SCOPE_VALUES, WORK_VALUES

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "TASK_PROFILE.md"

# a valid block of the standard tier, the base of every changed block below; its signals refuse
# cheap (an API change, no tests, two modules)
VALID: dict[str, Any] = {
    "schema": "issue-plan/1",
    "tier": "standard",
    "work": "implement",
    "scope": "multi_module",
    "ready": True,
    "blockers": [],
    "priority": "normal",
    "signals": {
        "api_change": "additive",
        "migration": False,
        "tests_exist": False,
        "recipe": "full",
        "modules": ["cli", "plan_block"],
    },
    "rationale": "New module, CLI command, tests and docs; additive CLI, no API change",
}

NEEDS_STRONG = "tier: migration or a breaking api_change needs strong"


def block(**changes: Any) -> dict[str, Any]:
    """A copy of the valid block; a `signals__name` change replaces `signals[name]`."""
    data = copy.deepcopy(VALID)
    for name, value in changes.items():
        if name.startswith("signals__"):
            data["signals"][name.removeprefix("signals__")] = value
        else:
            data[name] = value
    return data


def without(*names: str) -> dict[str, Any]:
    """The valid block with top-level keys removed."""
    data = block()
    for name in names:
        del data[name]
    return data


def cheap_plan(**changes: Any) -> dict[str, Any]:
    """A block whose signals allow the cheap tier, with changes on top of them."""
    allowed = {
        "tier": "cheap",
        "signals__api_change": "none",
        "signals__tests_exist": True,
        "signals__modules": ["cli"],
    }
    return block(**(allowed | changes))


def fence(item: Any) -> str:
    """One fenced json block; an object or an array is dumped, anything else is the literal text."""
    text = json.dumps(item, ensure_ascii=False, indent=2) if isinstance(item, dict | list) else item
    return f"```json\n{text}\n```"


def body(*items: Any) -> str:
    """An issue body with the given json blocks, in this order, under the heading."""
    parts = [
        "# Add a plan block",
        "",
        "The gateway needs the tier before the job runs.",
        "",
        "## Classification",
        "",
    ]
    for item in items:
        parts += [fence(item), ""]
    parts += ["## Done when", "", "- `agent-router plan check` accepts the block"]
    return "\n".join(parts)


def failure(text: str) -> tuple[str, str]:
    """The code and detail of the fault the validator reports for the text."""
    with pytest.raises(plan_block.PlanBlockError) as info:
        plan_block.check_plan(text)
    return info.value.code, info.value.detail


def doc_section(name: str) -> str:
    """The text of one `## ` section of docs/TASK_PROFILE.md."""
    text = DOC.read_text(encoding="utf-8")
    start = text.index(f"\n## {name}\n")
    end = text.find("\n## ", start + 1)
    return text[start:] if end == -1 else text[start:end]


# Every error case of the grammar with its exact code and detail; the CLI tests run them too.
ERRORS = [
    pytest.param(
        "# Issue\n\nOnly prose.\n",
        "plan_block_missing",
        "no '## Classification' heading",
        id="missing-heading",
    ),
    pytest.param(
        "## Classification\n\n```yaml\ntier: standard\n```\n",
        "plan_block_missing",
        "no fenced json block under '## Classification'",
        id="missing-block",
    ),
    pytest.param(
        body(VALID) + "\n## Classification\n\n" + fence(VALID) + "\n",
        "plan_block_ambiguous",
        "2 '## Classification' headings",
        id="ambiguous-headings",
    ),
    pytest.param(
        body(VALID, VALID),
        "plan_block_ambiguous",
        "2 fenced json blocks under '## Classification'",
        id="ambiguous-blocks",
    ),
    pytest.param(
        body(["standard"]),
        "plan_block_invalid",
        "json: the block is not an object",
        id="not-an-object",
    ),
    pytest.param(
        body(block(extra="x")),
        "plan_block_invalid",
        "block: unknown key 'extra'",
        id="unknown-key",
    ),
    pytest.param(
        body(without("tier")),
        "plan_block_invalid",
        "block: missing key 'tier'",
        id="missing-key",
    ),
    pytest.param(
        body(block(schema="issue-plan/2")),
        "plan_block_invalid",
        "schema: 'issue-plan/2' is not 'issue-plan/1'",
        id="schema",
    ),
    pytest.param(
        body(block(tier="economy")),
        "plan_block_invalid",
        "tier: 'economy' is not one of cheap, standard, strong",
        id="tier",
    ),
    pytest.param(
        body(block(work="test")),
        "plan_block_invalid",
        "work: 'test' is not one of implement, fix, refactor, review, research, "
        "content, ops, smoke",
        id="work",
    ),
    pytest.param(
        body(block(scope="tiny")),
        "plan_block_invalid",
        "scope: 'tiny' is not one of single_file, multi_file, multi_module",
        id="scope",
    ),
    pytest.param(
        body(block(priority="urgent")),
        "plan_block_invalid",
        "priority: 'urgent' is not one of high, normal, low",
        id="priority",
    ),
    pytest.param(
        body(block(ready="yes")),
        "plan_block_invalid",
        "ready: 'yes' is not a boolean",
        id="ready",
    ),
    pytest.param(
        body(block(blockers="none")),
        "plan_block_invalid",
        "blockers: must be an array of non-empty strings",
        id="blockers-type",
    ),
    pytest.param(
        body(block(blockers=[""])),
        "plan_block_invalid",
        "blockers: must be an array of non-empty strings",
        id="blockers-empty-string",
    ),
    pytest.param(
        body(block(ready=False)),
        "plan_block_invalid",
        "blockers: ready is false but no blocker is named",
        id="ready-false-without-blocker",
    ),
    pytest.param(
        body(block(rationale="  ")),
        "plan_block_invalid",
        "rationale: must be a non-empty string",
        id="rationale-empty",
    ),
    pytest.param(
        body(block(rationale=5)),
        "plan_block_invalid",
        "rationale: must be a non-empty string",
        id="rationale-type",
    ),
    pytest.param(
        body(block(rationale="x" * 501)),
        "plan_block_invalid",
        "rationale: 501 characters, at most 500",
        id="rationale-long",
    ),
    pytest.param(
        body(block(signals=[])),
        "plan_block_invalid",
        "signals: must be an object",
        id="signals-type",
    ),
    pytest.param(
        body(block(signals__colour="red")),
        "plan_block_invalid",
        "signals: unknown key 'colour'",
        id="signals-unknown-key",
    ),
    pytest.param(
        body(block(signals__migration=None)),
        "plan_block_invalid",
        "signals.migration: None is not a boolean",
        id="signals-migration-type",
    ),
    pytest.param(
        body(block(signals__api_change="huge")),
        "plan_block_invalid",
        "signals.api_change: 'huge' is not one of none, additive, breaking",
        id="signals-api-change",
    ),
    pytest.param(
        body(block(signals__recipe="none")),
        "plan_block_invalid",
        "signals.recipe: 'none' is not one of full, partial",
        id="signals-recipe",
    ),
    pytest.param(
        body(block(signals__tests_exist=1)),
        "plan_block_invalid",
        "signals.tests_exist: 1 is not a boolean",
        id="signals-tests-exist-type",
    ),
    pytest.param(
        body(block(signals__modules="cli")),
        "plan_block_invalid",
        "signals.modules: must be an array of non-empty strings",
        id="signals-modules-type",
    ),
    pytest.param(
        body(block(signals__modules=["cli", " "])),
        "plan_block_invalid",
        "signals.modules: must be an array of non-empty strings",
        id="signals-modules-empty-string",
    ),
    pytest.param(
        body(block(signals__modules=["cli", "plan_block", "cli"])),
        "plan_block_invalid",
        "signals.modules: a name is repeated",
        id="signals-modules-repeated",
    ),
    pytest.param(
        body(block(blockers=["the schema is still open"])),
        "plan_block_blocked",
        "ready is true with 1 blocker(s)",
        id="blocked",
    ),
    pytest.param(
        body(block(signals__migration=True)),
        "plan_block_tier_mismatch",
        NEEDS_STRONG,
        id="standard-with-migration",
    ),
    pytest.param(
        body(block(tier="cheap")),
        "plan_block_tier_mismatch",
        "tier: cheap needs no api_change and no migration, tests_exist for code, "
        "at most one module",
        id="cheap-with-three-faults",
    ),
]


def test_valid_block_is_returned_as_parsed() -> None:
    assert plan_block.check_plan(body(VALID)) == VALID


def test_block_is_found_below_other_sections_and_fences() -> None:
    # Windows line endings and a trailing space on the heading; a fence above the heading and
    # a json fence under the next heading are not the block
    text = (
        "# Fix the parser\r\n\r\n"
        "## Problem\r\n\r\n"
        "A fenced command is not the block:\r\n\r\n"
        "```bash\r\nagent-router run --tier standard\r\n```\r\n\r\n"
        "## Classification  \r\n\r\n" + fence(VALID).replace("\n", "\r\n") + "\r\n\r\n"
        '## Done when\r\n\r\n```json\r\n{"not": "the plan"}\r\n```\r\n'
    )

    assert plan_block.check_plan(text) == VALID


@pytest.mark.parametrize(("text", "code", "detail"), ERRORS)
def test_error_case(text: str, code: str, detail: str) -> None:
    assert failure(text) == (code, detail)
    # the message style: a lowercase start and no trailing period
    assert not detail[0].isupper() and not detail.endswith(".")


@pytest.mark.parametrize("value", TIERS)
def test_tier_uses_the_gateway_vocabulary(value: str) -> None:
    # on signals that allow every tier, so that each tier name is only a vocabulary check
    assert plan_block.check_plan(body(cheap_plan(tier=value)))["tier"] == value


@pytest.mark.parametrize("value", WORK_VALUES)
def test_work_uses_the_gateway_vocabulary(value: str) -> None:
    assert plan_block.check_plan(body(block(work=value)))["work"] == value


@pytest.mark.parametrize("value", SCOPE_VALUES)
def test_scope_uses_the_gateway_vocabulary(value: str) -> None:
    assert plan_block.check_plan(body(block(scope=value)))["scope"] == value


@pytest.mark.parametrize("value", ["high", "normal", "low"])
def test_priority_vocabulary(value: str) -> None:
    assert plan_block.check_plan(body(block(priority=value)))["priority"] == value


def test_rationale_at_the_limit_is_valid() -> None:
    plan = plan_block.check_plan(body(block(rationale="x" * plan_block.RATIONALE_MAX)))

    assert plan["rationale"] == "x" * 500


def test_not_ready_block_with_a_blocker_is_valid() -> None:
    plan = plan_block.check_plan(body(block(ready=False, blockers=["the schema is still open"])))

    assert plan["ready"] is False


def test_missing_signal_key_is_named() -> None:
    data = block()
    del data["signals"]["migration"]

    assert failure(body(data)) == ("plan_block_invalid", "signals: missing key 'migration'")


def test_malformed_json_is_invalid_with_the_parser_message() -> None:
    code, detail = failure(body('{"tier": "standard",}'))

    assert code == "plan_block_invalid"
    assert detail.startswith("json: ")


def test_empty_block_is_not_json() -> None:
    code, detail = failure(body(""))

    assert code == "plan_block_invalid"
    assert detail.startswith("json: ")


def test_missing_is_reported_before_ambiguous() -> None:
    # two headings and no block anywhere: the block is missing first
    text = "## Classification\n\nsoon\n\n## Classification\n\n```yaml\ntier: cheap\n```\n"

    assert failure(text) == ("plan_block_missing", "no fenced json block under '## Classification'")
    # one block under the second of the two headings
    with_block = text.replace("```yaml\ntier: cheap\n```", fence(VALID))
    assert failure(with_block) == ("plan_block_ambiguous", "2 '## Classification' headings")


def test_ambiguous_block_is_reported_before_its_content_is_read() -> None:
    assert failure(body('{"tier": }', VALID))[0] == "plan_block_ambiguous"


def test_modules_are_not_looked_up_on_disk() -> None:
    plan = plan_block.check_plan(body(block(signals__modules=["no_such_module"])))

    assert plan["signals"]["modules"] == ["no_such_module"]


def test_scope_and_modules_are_not_cross_checked() -> None:
    plan = plan_block.check_plan(
        body(block(scope="single_file", signals__modules=["cli", "jobs", "api"]))
    )

    assert plan["scope"] == "single_file"


@pytest.mark.parametrize("work", ["implement", "fix", "refactor"])
def test_cheap_is_valid_with_one_module_and_tests(work: str) -> None:
    plan = plan_block.check_plan(body(cheap_plan(work=work)))

    assert plan["tier"] == "cheap"


@pytest.mark.parametrize("work", ["content", "ops", "smoke", "review", "research"])
def test_cheap_without_tests_is_valid_outside_code(work: str) -> None:
    plan = plan_block.check_plan(body(cheap_plan(work=work, signals__tests_exist=False)))

    assert plan["tier"] == "cheap"


def test_two_modules_are_not_cheap() -> None:
    # the valid block names two modules and is standard
    assert plan_block.check_plan(body(VALID))["tier"] == "standard"

    assert failure(body(cheap_plan(signals__modules=["cli", "plan_block"]))) == (
        "plan_block_tier_mismatch",
        "tier: cheap needs at most one module",
    )


def test_strong_is_valid_without_a_migration() -> None:
    plan = plan_block.check_plan(body(block(tier="strong")))

    assert plan["tier"] == "strong"


def test_strong_is_valid_with_a_migration_and_a_breaking_api_change() -> None:
    plan = plan_block.check_plan(
        body(block(tier="strong", signals__migration=True, signals__api_change="breaking"))
    )

    assert plan["tier"] == "strong"


def test_a_stricter_tier_is_valid() -> None:
    plan = plan_block.check_plan(body(cheap_plan(tier="standard", work="refactor")))

    assert plan["tier"] == "standard"


@pytest.mark.parametrize(
    ("plan", "detail"),
    [
        pytest.param(
            block(tier="cheap", signals__migration=True), NEEDS_STRONG, id="cheap-migration"
        ),
        pytest.param(block(signals__api_change="breaking"), NEEDS_STRONG, id="standard-breaking"),
        pytest.param(cheap_plan(signals__api_change="breaking"), NEEDS_STRONG, id="cheap-breaking"),
        pytest.param(
            cheap_plan(signals__api_change="additive"),
            "tier: cheap needs no api_change and no migration",
            id="cheap-additive",
        ),
        pytest.param(
            cheap_plan(signals__recipe="partial"),
            "tier: cheap needs recipe full",
            id="cheap-partial-recipe",
        ),
        pytest.param(
            cheap_plan(signals__tests_exist=False),
            "tier: cheap needs tests_exist for code",
            id="cheap-code-without-tests",
        ),
    ],
)
def test_tier_the_signals_do_not_allow(plan: dict[str, Any], detail: str) -> None:
    assert failure(body(plan)) == ("plan_block_tier_mismatch", detail)


@pytest.mark.parametrize(
    ("plan", "code"),
    [
        pytest.param(
            block(blockers=["the schema is still open"], priority="urgent"),
            "plan_block_invalid",
            id="invalid-before-blocked",
        ),
        pytest.param(
            block(blockers=["the schema is still open"], tier="cheap"),
            "plan_block_blocked",
            id="blocked-before-tier-mismatch",
        ),
        pytest.param(
            block(tier="cheap", priority="urgent"),
            "plan_block_invalid",
            id="invalid-before-tier-mismatch",
        ),
    ],
)
def test_several_faults_report_the_first_in_order(plan: dict[str, Any], code: str) -> None:
    assert failure(body(plan))[0] == code


def test_documented_example_is_a_valid_block() -> None:
    section = doc_section("Issue plan block")
    example = re.search(r"```json\n(.*?)\n```", section, re.DOTALL)

    assert example is not None, "the section shows the block"
    plan = plan_block.check_plan("## Classification\n\n" + example.group(0))
    assert plan["schema"] == plan_block.SCHEMA
    for code in plan_block.ERROR_CODES:
        assert f"`{code}`" in section
    assert "agent-router plan check" in section


def test_readme_lists_the_command_with_the_other_commands() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "`profile report`" in readme
    assert "`plan check FILE`" in readme
