"""Structured review findings: final-block parsing, validation and evidence counts."""

from __future__ import annotations

import json

import pytest

from agent_router.review_findings import (
    CommandEvidence,
    Evidence,
    FileEvidence,
    ReviewFinding,
    parse_review_findings,
    review_finding_counts,
    review_findings_to_data,
)


def findings_block(payload: object) -> str:
    return f"```agent-router-findings\n{json.dumps(payload)}\n```"


def finding(
    severity: str = "blocker",
    *,
    files: list[dict] | None = None,
    commands: list[dict] | None = None,
) -> dict:
    return {
        "severity": severity,
        "category": "correctness",
        "claim": "the parser accepts an empty path",
        "evidence": {"files": files or [], "commands": commands or []},
    }


def test_valid_final_block_returns_typed_findings() -> None:
    text = "Review prose\n" + findings_block(
        {
            "findings": [
                finding(files=[{"path": "src/parser.py", "lines": "10-42"}]),
                finding(
                    severity="warning",
                    commands=[{"command": "uv run pytest -q", "self_reported": True}],
                ),
            ]
        }
    )

    findings = parse_review_findings(text)

    assert findings == (
        ReviewFinding(
            severity="blocker",
            category="correctness",
            claim="the parser accepts an empty path",
            evidence=Evidence(files=(FileEvidence("src/parser.py", "10-42"),)),
            status="reported",
        ),
        ReviewFinding(
            severity="warning",
            category="correctness",
            claim="the parser accepts an empty path",
            evidence=Evidence(commands=(CommandEvidence("uv run pytest -q", self_reported=True),)),
            status="reported",
        ),
    )
    assert review_findings_to_data(findings) == [
        {
            "severity": "blocker",
            "category": "correctness",
            "claim": "the parser accepts an empty path",
            "evidence": {
                "files": [{"path": "src/parser.py", "lines": "10-42"}],
                "commands": [],
            },
            "status": "reported",
        },
        {
            "severity": "warning",
            "category": "correctness",
            "claim": "the parser accepts an empty path",
            "evidence": {
                "files": [],
                "commands": [
                    {"command": "uv run pytest -q", "self_reported": True},
                ],
            },
            "status": "reported",
        },
    ]


def test_empty_findings_list_is_a_valid_block() -> None:
    findings = parse_review_findings(findings_block({"findings": []}))

    assert findings == ()
    assert review_finding_counts(findings) == {
        "blockers": 0,
        "with_evidence": 0,
        "without_evidence": 0,
    }


@pytest.mark.parametrize(
    "text",
    [
        "prose only",
        findings_block({"findings": []}) + "\ntrailing prose",
        "```json\n" + json.dumps({"findings": []}) + "\n```",
        findings_block({"findings": []}) + "\n" + findings_block({"findings": []}),
    ],
)
def test_missing_or_nonfinal_or_ambiguous_block_is_ignored(text: str) -> None:
    assert parse_review_findings(text) is None


def test_malformed_json_is_ignored() -> None:
    assert parse_review_findings("```agent-router-findings\n{not json}\n```") is None


@pytest.mark.parametrize(
    "text",
    [
        "```agent-router-findings\n" + "9" * 4301 + "\n```",
        findings_block(
            {"findings": [finding(files=[{"path": "src/parser.py", "lines": "1" * 4301}])]}
        ),
    ],
)
def test_oversized_json_numbers_are_ignored(text: str) -> None:
    assert parse_review_findings(text) is None


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {},
        {
            "findings": {},
        },
        {"findings": [finding()], "extra": True},
        {"findings": [{**finding(), "severity": "critical"}]},
        {"findings": [{**finding(), "category": ""}]},
        {"findings": [{**finding(), "category": "\ud800"}]},
        {"findings": [{**finding(), "claim": " "}]},
        {"findings": [{**finding(), "extra": True}]},
        {"findings": [{**finding(), "evidence": []}]},
        {"findings": [finding(files=[{"path": "/tmp/parser.py"}])]},
        {"findings": [finding(files=[{"path": "C:/work/parser.py"}])]},
        {"findings": [finding(files=[{"path": "../parser.py"}])]},
        {"findings": [finding(files=[{"path": "src/../parser.py"}])]},
        {"findings": [finding(files=[{"path": "src/parser.py", "lines": "42-10"}])]},
        {"findings": [finding(files=[{"path": "src/parser.py", "lines": "ten"}])]},
        {"findings": [finding(files=[{"path": "src/parser.py", "lines": "1-2\u0662"}])]},
        {"findings": [finding(commands=[{"command": "pytest"}])]},
        {"findings": [finding(commands=[{"command": "pytest", "self_reported": False}])]},
    ],
)
def test_schema_invalid_block_is_ignored(payload: object) -> None:
    assert parse_review_findings(findings_block(payload)) is None


def test_mixed_evidence_marks_unsupported_findings_unverified() -> None:
    text = findings_block(
        {
            "findings": [
                finding(),
                finding(files=[{"path": "docs/outside-the-diff.md"}]),
                finding(severity="nit"),
            ]
        }
    )

    findings = parse_review_findings(text)

    assert findings is not None
    assert [item.status for item in findings] == ["unverified", "reported", "unverified"]
    assert findings[1].evidence.files[0].path == "docs/outside-the-diff.md"
    assert review_finding_counts(findings) == {
        "blockers": 1,
        "with_evidence": 1,
        "without_evidence": 2,
    }
