"""Opt-in structured findings parsed from the final block of a review."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Literal

Severity = Literal["blocker", "warning", "nit"]
FindingStatus = Literal["reported", "unverified"]
SEVERITIES = ("blocker", "warning", "nit")

_BLOCK = re.compile(
    r"^```agent-router-findings[ \t]*\r?\n(?P<body>.*?)^```[ \t]*(?:\r?\n)?\s*\Z",
    re.MULTILINE | re.DOTALL,
)
_OPENING = re.compile(r"^```agent-router-findings[ \t]*\r?$", re.MULTILINE)
_LINES = re.compile(r"(?P<start>[1-9][0-9]{0,8})(?:-(?P<end>[1-9][0-9]{0,8}))?")


@dataclass(frozen=True)
class FileEvidence:
    path: str
    lines: str | None = None


@dataclass(frozen=True)
class CommandEvidence:
    command: str
    self_reported: bool = True


@dataclass(frozen=True)
class Evidence:
    files: tuple[FileEvidence, ...] = ()
    commands: tuple[CommandEvidence, ...] = ()


@dataclass(frozen=True)
class ReviewFinding:
    severity: Severity
    category: str
    claim: str
    evidence: Evidence
    status: FindingStatus


def _keys(value: object, required: set[str], optional: set[str] | None = None) -> bool:
    if not isinstance(value, dict):
        return False
    keys = set(value)
    return required <= keys and keys <= required | (optional or set())


def _text(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _line_range(value: object) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    match = _LINES.fullmatch(value)
    if match is None:
        return False
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    return start <= end


def _file_evidence(value: object) -> FileEvidence | None:
    if not _keys(value, {"path"}, {"lines"}) or not _text(value["path"]):
        return None
    path = value["path"]
    windows = PureWindowsPath(path)
    if (
        PurePosixPath(path).is_absolute()
        or windows.is_absolute()
        or windows.drive
        or "\0" in path
        or ".." in path.replace("\\", "/").split("/")
        or not _line_range(value.get("lines"))
    ):
        return None
    return FileEvidence(path, value.get("lines"))


def _command_evidence(value: object) -> CommandEvidence | None:
    if (
        not _keys(value, {"command", "self_reported"})
        or not _text(value["command"])
        or value["self_reported"] is not True
    ):
        return None
    return CommandEvidence(value["command"], self_reported=True)


def _evidence(value: object) -> Evidence | None:
    if not _keys(value, set(), {"files", "commands"}):
        return None
    raw_files = value.get("files", [])
    raw_commands = value.get("commands", [])
    if not isinstance(raw_files, list) or not isinstance(raw_commands, list):
        return None
    files = [_file_evidence(item) for item in raw_files]
    commands = [_command_evidence(item) for item in raw_commands]
    if any(item is None for item in files) or any(item is None for item in commands):
        return None
    return Evidence(
        files=tuple(item for item in files if item is not None),
        commands=tuple(item for item in commands if item is not None),
    )


def _finding(value: object) -> ReviewFinding | None:
    if not _keys(value, {"severity", "category", "claim", "evidence"}):
        return None
    if (
        value["severity"] not in SEVERITIES
        or not _text(value["category"])
        or not _text(value["claim"])
    ):
        return None
    evidence = _evidence(value["evidence"])
    if evidence is None:
        return None
    has_evidence = bool(evidence.files or evidence.commands)
    return ReviewFinding(
        severity=value["severity"],
        category=value["category"],
        claim=value["claim"],
        evidence=evidence,
        status="reported" if has_evidence else "unverified",
    )


def _findings(value: object) -> tuple[ReviewFinding, ...] | None:
    if not _keys(value, {"findings"}) or not isinstance(value["findings"], list):
        return None
    findings = [_finding(item) for item in value["findings"]]
    if any(item is None for item in findings):
        return None
    return tuple(item for item in findings if item is not None)


def parse_review_findings(text: str) -> tuple[ReviewFinding, ...] | None:
    """Parse one schema-valid final fence; any other review remains text-only."""
    if len(_OPENING.findall(text)) != 1:
        return None
    match = _BLOCK.search(text)
    if match is None:
        return None
    try:
        payload = json.loads(match.group("body"))
    except (ValueError, RecursionError):
        return None
    return _findings(payload)


def review_findings_to_data(
    findings: tuple[ReviewFinding, ...] | None,
) -> list[dict] | None:
    if findings is None:
        return None
    return [
        {
            "severity": finding.severity,
            "category": finding.category,
            "claim": finding.claim,
            "evidence": {
                "files": [
                    {"path": item.path, "lines": item.lines} for item in finding.evidence.files
                ],
                "commands": [
                    {"command": item.command, "self_reported": item.self_reported}
                    for item in finding.evidence.commands
                ],
            },
            "status": finding.status,
        }
        for finding in findings
    ]


def review_findings_from_data(value: object) -> tuple[ReviewFinding, ...] | None:
    """Load canonical stored findings, rejecting damaged or non-canonical data."""
    if not isinstance(value, list):
        return None
    stripped = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {
            "severity",
            "category",
            "claim",
            "evidence",
            "status",
        }:
            return None
        stripped.append({key: item[key] for key in ("severity", "category", "claim", "evidence")})
    findings = _findings({"findings": stripped})
    if findings is None:
        return None
    if any(item["status"] != finding.status for item, finding in zip(value, findings, strict=True)):
        return None
    return findings


def review_finding_counts(findings: tuple[ReviewFinding, ...]) -> dict[str, int]:
    """Count evidence-backed blockers separately from all findings without evidence."""
    return {
        "blockers": sum(
            finding.severity == "blocker"
            and bool(finding.evidence.files or finding.evidence.commands)
            for finding in findings
        ),
        "with_evidence": sum(
            bool(finding.evidence.files or finding.evidence.commands) for finding in findings
        ),
        "without_evidence": sum(
            not (finding.evidence.files or finding.evidence.commands) for finding in findings
        ),
    }
