"""Job commands: run, wait, logs, result, rate, tier labels, cancel, revert and approvals."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import typer

from agent_router import worktree
from agent_router.cli_common import _config, _gateway
from agent_router.client import GatewayClient, GatewayError, GatewayUnavailable
from agent_router.clock import format_local
from agent_router.config import TIERS, home_dir
from agent_router.jobs import KINDS, TERMINAL
from agent_router.jobstore import open_jobstore
from agent_router.store import open_store

retry_pause = time.sleep  # pause between submit retries; tests monkeypatch it

FOLLOW_PAUSE_S = 2.0


def _job_failure(exc: GatewayUnavailable | GatewayError) -> NoReturn:
    if isinstance(exc, GatewayUnavailable):
        typer.echo("gateway unavailable: check that agent-router serve is running", err=True)
        raise typer.Exit(5) from exc
    if exc.status in (401, 403):
        typer.echo("gateway rejected the token", err=True)
        raise typer.Exit(5) from exc
    if exc.code == "queue_full":
        typer.echo("queue is full, try again later", err=True)
        raise typer.Exit(6) from exc
    typer.echo(f"request denied: {exc.message}", err=True)
    raise typer.Exit(6 if 400 <= exc.status < 500 else 1) from exc


def _job_request(call: Callable[[], dict]) -> dict:
    try:
        return call()
    except (GatewayUnavailable, GatewayError) as exc:
        _job_failure(exc)


def _job_summary(job: dict) -> None:
    changed = len(job.get("changed_files") or [])
    typer.echo(
        f"[agent-router] job {job['id']}, status {job['status']}, "
        f"route {job.get('route') or '—'}, route choice {job.get('reason') or '—'}, "
        f"files changed: {changed}",
        err=True,
    )
    if job.get("worktree_path"):
        typer.echo(f"worktree: {job['worktree_path']}", err=True)
        typer.echo(f"branch: {job.get('worktree_branch') or '—'}", err=True)
        typer.echo(f"base commit: {job.get('base_commit') or '—'}", err=True)
    error = job.get("error") or {}
    if job["status"] in {"failed", "partial", "declined"} and error.get("code"):
        typer.echo(f"error {error['code']}: {error.get('message') or '—'}", err=True)
    elif job["status"] == "declined":
        # a declined job without an error: a confirmation was refused and no other route matched
        typer.echo("declined: confirmation refused and no other route matches", err=True)
    violations = job.get("violations") or []
    if violations:
        typer.echo(f"violations: {', '.join(violations)}", err=True)
    files = job.get("changed_files") or []
    if job.get("mode") == "read" and files:
        shown = ", ".join(files[:5])
        more = f" and {len(files) - 5} more" if len(files) > 5 else ""
        typer.echo(f"warning: the read job changed {len(files)} files: {shown}{more}", err=True)
    attempts = job.get("attempts") or []
    if job["status"] in {"failed", "partial"} and attempts:
        # client and gateway share the home, so the attempt directory is local
        last = attempts[-1]["n"]
        typer.echo(f"logs: {home_dir() / 'jobs' / job['id'] / f'attempt-{last}'}", err=True)
    tail = [line for line in (job.get("log_tail") or "").splitlines() if line.strip()]
    if job["status"] == "failed" and tail:
        typer.echo("last log lines:", err=True)
        for line in tail[-5:]:
            typer.echo(f"  {line}", err=True)


def _emit_job(job: dict, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(job, ensure_ascii=False))
    elif job.get("text"):
        typer.echo(job["text"])
    elif job.get("result_size") is not None:
        typer.echo(f"{job['result_path']} ({job['result_size']} bytes)")
        if job.get("result_head"):
            typer.echo(job["result_head"])
    status = job["status"]
    if status in {"completed", "partial", "failed", "declined", "cancelled"}:
        _job_summary(job)
        rating = job.get("rating")
        if rating is None or rating.get("value") is None:
            typer.echo(f"rate: agent-router rate {job['id']} good|bad|partial", err=True)
        if status == "partial":
            raise typer.Exit(2)
        if status != "completed":
            raise typer.Exit(3)
        return
    if status == "awaiting_approval":
        deadline = (job.get("approval") or {}).get("deadline")
        before = "" if not deadline else f" before {format_local(deadline)}"
        typer.echo(
            f"job awaits approval: agent-router approve {job['id']}{before}, "
            f"then agent-router wait {job['id']}",
            err=True,
        )
    else:
        typer.echo(f"job still running; retry: agent-router wait {job['id']}", err=True)
    raise typer.Exit(4)


def _prompt(text: str | None, prompt_file: Path | None) -> str:
    if text is not None and prompt_file is not None:
        typer.echo("pass the text positionally or via --prompt-file, not both", err=True)
        raise typer.Exit(1)
    if prompt_file is not None:
        try:
            return _prompt_text(prompt_file.read_bytes())
        except OSError as exc:
            detail = exc.strerror or type(exc).__name__
            typer.echo(f"could not read prompt file: {detail}", err=True)
            raise typer.Exit(1) from exc
        except UnicodeDecodeError as exc:
            typer.echo("prompt file is not UTF-8", err=True)
            raise typer.Exit(1) from exc
    if text == "-":
        try:
            return _prompt_text(sys.stdin.buffer.read())
        except UnicodeDecodeError as exc:
            typer.echo("prompt on stdin is not UTF-8", err=True)
            raise typer.Exit(1) from exc
    if text is None:
        typer.echo(
            "job text required: pass it as an argument, --prompt-file FILE or - for stdin", err=True
        )
        raise typer.Exit(1)
    return text


def _prompt_text(data: bytes) -> str:
    """Prompt from a file or stdin: BOM stripped, `\\r\\n` → `\\n`, a lone `\\r` kept as is."""
    return data.decode("utf-8-sig").replace("\r\n", "\n")


def _submit_job(client: GatewayClient, body: dict) -> dict:
    """POST the job; a lost answer is retried up to twice with the same request_id.

    A rejection (GatewayError) is never retried: the gateway gave an answer.
    """
    retries = 0
    while True:
        try:
            return client.post("/api/v1/jobs", body)
        except GatewayUnavailable:
            if retries >= 2:
                raise
            retries += 1
            retry_pause(retries)


def run(
    text: str | None = typer.Argument(None, help="Job prompt text, or - for standard input"),
    cwd: Path = typer.Option(Path("."), "--cwd", help="Working directory for the job"),
    mode: str = typer.Option("read", "--mode", help="Job mode: read or write"),
    out: str | None = typer.Option(None, "--out", help="Save a read job result relative to --cwd"),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace an existing result file"),
    include_text: bool = typer.Option(False, "--include-text", help="Include the full file result"),
    worktree: bool = typer.Option(
        False, "--worktree", help="Run a write job in a new branch and git worktree"
    ),
    tier: str | None = typer.Option(None, "--tier", help="Job tier: cheap, standard or strong"),
    kind: str | None = typer.Option(
        None, "--kind", help="Job kind: code, review, research or other"
    ),
    structured_findings: bool = typer.Option(
        False,
        "--structured-findings",
        help="For --kind review, request and return typed findings with evidence counts",
    ),
    caller: str | None = typer.Option(
        None, "--caller", help="Name of the calling agent, e.g. claude-code"
    ),
    route: str | None = typer.Option(
        None,
        "--route",
        help="Pin the job to this route; without it the gateway alone chooses the route",
    ),
    # hidden, yet still sent: the gateway refuses them instead of the CLI dropping them silently
    exclude_pool: list[str] = typer.Option(
        [],
        "--exclude-pool",
        hidden=True,
        help="Not accepted: the gateway rejects it with routing_override; pin --route instead",
    ),
    prefer_route: list[str] = typer.Option(
        [],
        "--prefer-route",
        hidden=True,
        help="Not accepted: the gateway rejects it with routing_override; pin --route instead",
    ),
    review_of: str | None = typer.Option(
        None,
        "--review-of",
        help="Id of the job this job reviews: submits a review that stays off the model "
        "and pool that wrote the code",
    ),
    resume_of: str | None = typer.Option(
        None,
        "--resume-of",
        help="Id of the completed job whose harness session this job resumes on the same route",
    ),
    timeout: int | None = typer.Option(
        None,
        "--timeout",
        help="Job hard time limit in seconds; the idle limit still applies",
    ),
    effort: str | None = typer.Option(
        None, "--effort", help="Reasoning effort for this run: low, medium, high or max"
    ),
    work: str | None = typer.Option(
        None,
        "--work",
        help="Shadow task profile: implement, fix, refactor, review, research, content, "
        "ops or smoke",
    ),
    skill: list[str] = typer.Option(
        [],
        "--skill",
        help="Shadow task profile skill tag; repeat up to 6 times",
    ),
    scope: str | None = typer.Option(
        None,
        "--scope",
        help="Shadow task profile scope: single_file, multi_file or multi_module",
    ),
    domain: str | None = typer.Option(
        None,
        "--domain",
        help="Shadow task domain: code, interface, text, analysis or other",
    ),
    no_wait: bool = typer.Option(
        False, "--no-wait", help="Print the job id and return without waiting"
    ),
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text"),
    prompt_file: Path | None = typer.Option(
        None, "--prompt-file", help="UTF-8 file containing the job prompt"
    ),
    request_id: str | None = typer.Option(
        None,
        "--request-id",
        help="Idempotency key of the submit; repeat a lost submit with the same id and the "
        "gateway returns the existing job instead of starting a second one",
    ),
) -> None:
    """Submit a job and wait for its result."""
    if kind is not None and kind not in KINDS:
        typer.echo(f"unknown job kind: {kind}; choose code, review, research or other", err=True)
        raise typer.Exit(1)
    if review_of is not None and kind not in (None, "review"):
        typer.echo("job kind must be review when --review-of is set", err=True)
        raise typer.Exit(1)
    body: dict[str, Any] = {
        "prompt": _prompt(text, prompt_file),
        "cwd": str(cwd.resolve()),
        "mode": mode,
        "request_id": uuid.uuid4().hex if request_id is None else request_id,
    }
    if worktree:
        body["isolation"] = "worktree"
    for name, value in (
        ("tier", tier),
        ("kind", kind),
        ("caller", caller),
        ("route", route),
        ("timeout_s", timeout),
        ("effort", effort),
        ("review_of", review_of),
        ("result_path", out),
        ("resume_of", resume_of),
    ):
        if value is not None:
            body[name] = value
    if overwrite:
        body["overwrite"] = True
    if review_of is not None:
        body["kind"] = "review"
    if structured_findings:
        body["structured_findings"] = True
    if work is not None or skill or scope is not None or domain is not None:
        if work is None:
            typer.echo("--work is required when --skill, --scope or --domain is set", err=True)
            raise typer.Exit(1)
        body["task_profile"] = {"work": work, "skills": skill, "scope": scope}
        if domain is not None:
            body["task_profile"]["domain"] = domain
    if exclude_pool:
        body["exclude_pools"] = exclude_pool
    if prefer_route:
        body["prefer_routes"] = prefer_route
    client = _gateway()
    submitted = _job_request(lambda: _submit_job(client, body))
    job_id = submitted["job_id"]
    if no_wait:
        typer.echo(job_id)
        return
    # a short first wait lets a job that needs approval return at once instead of after 100 s
    params = {"include_text": "true"} if include_text else {}
    job = _job_request(lambda: client.get(f"/api/v1/jobs/{job_id}/wait", timeout=2, **params))
    if job["status"] not in TERMINAL and job["status"] != "awaiting_approval":
        job = _job_request(lambda: client.get(f"/api/v1/jobs/{job_id}/wait", timeout=98, **params))
    _emit_job(job, as_json)


def _wait_until(
    client: GatewayClient,
    job_id: str,
    timeout_s: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    *,
    include_text: bool = False,
) -> dict:
    """Poll the job in short requests until it reaches a terminal status or the deadline passes.

    The first request always goes out; with `timeout_s <= 100` it is the only one.
    A `running` reply faster than 1 s is followed by a pause before retrying, so as not to
    hammer the gateway. The gateway may be down for at most 10 s in a row, otherwise the
    exception propagates. An `awaiting_approval` reply also returns at once: the job needs a
    human, not more polling.
    """
    timeout_s = max(0.0, float(timeout_s))
    deadline = clock() + timeout_s
    last = clock()
    down_since: float | None = None
    started = False
    job: dict | None = None
    params = {"include_text": "true"} if include_text else {}
    while True:
        remaining = timeout_s if not started else deadline - clock()
        if job is not None and remaining <= 0:
            return job
        try:
            job = client.get(
                f"/api/v1/jobs/{job_id}/wait", timeout=min(100.0, max(0.0, remaining)), **params
            )
        except GatewayUnavailable:
            failed_at = clock()
            if down_since is None:
                down_since = failed_at
            if failed_at - down_since >= 10.0:
                raise
            sleep(1.0)
            started = True
            continue
        down_since = None
        started = True
        now = clock()
        if job["status"] in TERMINAL or job["status"] == "awaiting_approval":
            return job
        if timeout_s <= 100.0:
            return job
        if now - last < 1.0:
            sleep(1.0)
        last = clock()


def wait(
    job_id: str = typer.Argument(..., help="Job identifier"),
    timeout: float = typer.Option(
        100, "--timeout", help="How long this command waits, in seconds; the job keeps running"
    ),
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text"),
    include_text: bool = typer.Option(False, "--include-text", help="Include the full file result"),
) -> None:
    """Wait for a job and print its result."""
    client = _gateway()
    job = _job_request(lambda: _wait_until(client, job_id, timeout, include_text=include_text))
    _emit_job(job, as_json)


def follow_pause() -> None:
    """Pause between progress polls while following a job; tests monkeypatch it."""
    time.sleep(FOLLOW_PAUSE_S)


def _attempt_header(attempt: dict) -> str:
    line = (
        f"attempt {attempt['n']} on route {attempt['route']}, running for {attempt['elapsed_s']} s"
    )
    if attempt.get("last_signal") is not None:
        line += f", last signal {attempt['last_signal']} {attempt['last_signal_age_s']} s ago"
    return line


def _new_lines(shown: list[str], lines: list[str]) -> list[str]:
    """Tail lines not printed yet: the overlap with what was shown is not repeated."""
    overlap = min(len(shown), len(lines))
    while overlap > 0 and lines[:overlap] != shown[-overlap:]:
        overlap -= 1
    return lines[overlap:]


def logs(
    job_id: str = typer.Argument(..., help="Job identifier"),
    follow: bool = typer.Option(
        False, "--follow", help="Keep printing new output until the job ends"
    ),
) -> None:
    """Print the live output of a running job."""
    client = _gateway()
    shown: list[str] = []
    # a last line without its newline may still grow, so while following it is held back
    # until it is complete or the job ends; otherwise its text would be printed twice
    pending = ""
    attempt_shown: tuple | None = None
    while True:
        progress = _job_request(lambda: client.get(f"/api/v1/jobs/{job_id}/progress"))
        attempt = progress.get("attempt")
        if attempt is not None:
            # the header carries changing counters, so it is printed once per attempt
            if (attempt["n"], attempt["route"]) != attempt_shown:
                typer.echo(_attempt_header(attempt))
                attempt_shown = (attempt["n"], attempt["route"])
            tail = attempt.get("tail") or ""
            lines = tail.splitlines()
            pending = ""
            if follow and lines and not tail.endswith(("\n", "\r")):
                pending = lines.pop()
            new = _new_lines(shown, lines)
            shown.extend(new)
            for line in new:
                typer.echo(line)
        if attempt is None or progress["status"] in TERMINAL or not follow:
            if pending:
                typer.echo(pending)
            if attempt is None or progress["status"] in TERMINAL:
                typer.echo(f"job {job_id}: {progress['status']}")
            return
        follow_pause()


def result(
    job_id: str | None = typer.Argument(None, help="Job identifier"),
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text"),
    verbose: bool = typer.Option(False, "--verbose", help="Include every shadow profile"),
    request_id: str | None = typer.Option(None, "--request-id", help="Submit request identifier"),
    caller: str | None = typer.Option(None, "--caller", help="Caller used for the submit"),
    include_text: bool = typer.Option(False, "--include-text", help="Include the full file result"),
) -> None:
    """Print the status and result of a job without waiting."""
    if (job_id is None) == (request_id is None):
        raise typer.BadParameter("provide exactly one of job_id and --request-id")
    if caller is not None and request_id is None:
        raise typer.BadParameter("specify --request-id when using --caller")

    params = {"verbose": "true"} if verbose else {}
    if include_text:
        params["include_text"] = "true"
    path = f"/api/v1/jobs/{job_id}"
    if request_id is not None:
        path = "/api/v1/jobs/by-request-id"
        params["request_id"] = request_id
        if caller is not None:
            params["caller"] = caller
    job = _job_request(lambda: _gateway().get(path, **params))
    _emit_job(job, as_json)
    if verbose and not as_json:
        for profile in job.get("task_profiles", []):
            typer.echo(json.dumps(profile, ensure_ascii=False))


def rate(
    job_id: str = typer.Argument(..., help="Job identifier"),
    value: str = typer.Argument(..., help="Rating: good, bad, or partial"),
    should_tier: str | None = typer.Option(
        None, "--should-tier", help="The tier the job should have had"
    ),
    by: str | None = typer.Option(None, "--by", help="Who rates the job"),
    note: str | None = typer.Option(
        None, "--note", help="Note; only its hash and length are stored"
    ),
) -> None:
    """Rate a job result."""
    body: dict[str, Any] = {"value": value}
    for name, option in (("should_tier", should_tier), ("by", by), ("note", note)):
        if option is not None:
            body[name] = option
    rated = _job_request(lambda: _gateway().post(f"/api/v1/jobs/{job_id}/rating", body))
    typer.echo(f"rating recorded: {rated['id']} — {value}")


def _label_filters(
    kind: str | None,
    since: str | None,
    until: str | None,
    limit: int,
    include_labelled: bool,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "since": since,
        "until": until,
        "limit": limit,
        "unlabelled": "false" if include_labelled else None,
    }


def _vote_summary(vote: dict) -> str:
    if vote.get("error"):
        return f"{vote['classifier_id']}: failed ({vote['error']})"
    return f"{vote['classifier_id']}: {vote.get('tier') or '—'}"


def _print_label_job(job: dict) -> None:
    votes = ", ".join(_vote_summary(vote) for vote in job["votes"])
    typer.echo(
        "\t".join(
            (
                job["id"],
                format_local(job["created_at"]),
                job.get("kind") or "—",
                f"{job['tier']} ({job['tier_source']})",
                votes,
                job["prompt"],
            )
        )
    )


def _write_label(client: GatewayClient, job_id: str, tier: str) -> str:
    try:
        result = client.post(f"/api/v1/jobs/{job_id}/tier-label", {"should_tier": tier})
    except GatewayUnavailable as exc:
        _job_failure(exc)
    except GatewayError as exc:
        if exc.status in (401, 403) or exc.status >= 500:
            _job_failure(exc)
        typer.echo(f"rejected {job_id}: {exc.message}", err=True)
        return "rejected"
    if result["already_labelled"]:
        typer.echo(f"already labelled: {job_id} — {tier}")
        return "already"
    typer.echo(f"labelled: {job_id} — {tier}")
    return "labelled"


def _label_summary(counts: dict[str, int]) -> None:
    typer.echo(
        f"labelled {counts['labelled']}, already labelled {counts['already']}, "
        f"rejected {counts['rejected']}"
    )


def _label_pairs(client: GatewayClient, pairs: list[tuple[str, str | None]]) -> None:
    counts = {"labelled": 0, "already": 0, "rejected": 0}
    for job_id, tier in pairs:
        if tier is None:
            counts["rejected"] += 1
            continue
        if tier not in TIERS:
            typer.echo(f"rejected {job_id}: unknown tier: {tier}", err=True)
            counts["rejected"] += 1
            continue
        counts[_write_label(client, job_id, tier)] += 1
    _label_summary(counts)
    if counts["rejected"]:
        raise typer.Exit(1)


def _stdin_label_pairs() -> list[tuple[str, str | None]]:
    pairs: list[tuple[str, str]] = []
    for line_number, raw in enumerate(sys.stdin, 1):
        line = raw.strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) != 2:
            typer.echo(f"rejected stdin line {line_number}: expected 'job-id tier'", err=True)
            pairs.append((f"stdin line {line_number}", None))
            continue
        pairs.append((fields[0], fields[1]))
    return pairs


def _interactive_labels(client: GatewayClient, params: dict[str, Any]) -> None:
    found = _job_request(lambda: client.get("/api/v1/tier-labels", **params))["jobs"]
    counts = {"labelled": 0, "already": 0, "rejected": 0}
    if not found:
        typer.echo("no jobs to label")
        return
    index = 0
    while index < len(found):
        job = found[index]
        _print_label_job(job)
        answer = typer.prompt(
            "enter confirms, type a tier to correct, s skips, q stops",
            default="",
            show_default=False,
        ).strip()
        if answer == "q":
            break
        if answer == "s":
            typer.echo(f"skipped: {job['id']}")
            index += 1
            continue
        tier = answer if answer else job["tier"]
        if tier not in TIERS:
            typer.echo(f"unknown tier: {tier}; choose cheap, standard or strong", err=True)
            continue
        counts[_write_label(client, job["id"], tier)] += 1
        index += 1
    _label_summary(counts)


def tier_label(
    job_ids: list[str] = typer.Argument(
        [], help="Job identifiers, or - for 'id tier' lines on stdin"
    ),
    tier: str | None = typer.Option(None, "--tier", help="Tier to assign to every given job id"),
    kind: str | None = typer.Option(None, "--kind", help="Interactive list: job kind filter"),
    since: str | None = typer.Option(None, "--since", help="Interactive list: created at or after"),
    until: str | None = typer.Option(None, "--until", help="Interactive list: created before"),
    limit: int = typer.Option(50, "--limit", help="Interactive list: maximum jobs"),
    include_labelled: bool = typer.Option(
        False, "--all", help="Interactive list: include jobs that already have a tier label"
    ),
) -> None:
    """Confirm or correct job tiers interactively, by ids, or from standard input."""
    if not job_ids:
        if tier is not None:
            typer.echo("--tier requires at least one job id", err=True)
            raise typer.Exit(1)
        params = _label_filters(kind, since, until, limit, include_labelled)
        _interactive_labels(_gateway(), params)
        return
    if "-" in job_ids:
        if job_ids != ["-"] or tier is not None:
            typer.echo(
                "use - alone and without --tier to read 'id tier' pairs from stdin", err=True
            )
            raise typer.Exit(1)
        _label_pairs(_gateway(), _stdin_label_pairs())
        return
    if tier is None:
        typer.echo(
            "provide --tier with job ids, - for stdin, or no arguments for interactive", err=True
        )
        raise typer.Exit(1)
    _label_pairs(_gateway(), [(job_id, tier) for job_id in job_ids])


def cancel(job_id: str = typer.Argument(..., help="Job identifier")) -> None:
    """Cancel a queued or running job."""
    job = _job_request(lambda: _gateway().post(f"/api/v1/jobs/{job_id}/cancel"))
    if job["status"] == "running":
        # the executor is still being stopped; the job ends as cancelled once it exits
        typer.echo(
            f"Job {job['id']}: cancel requested, the executor is stopping; "
            f"follow it with agent-router wait {job['id']}"
        )
        return
    typer.echo(f"Job {job['id']}: {job['status']}")


def jobs(
    status: str | None = typer.Option(None, "--status", help="Job status filter"),
    tier_source: str | None = typer.Option(
        None,
        "--tier-source",
        help="Only jobs whose tier came from this source: caller, classifier, needs_triage or "
        "default",
    ),
) -> None:
    """List jobs, optionally by status and by the source of their tier."""
    found = _job_request(
        lambda: _gateway().get("/api/v1/jobs", status=status, tier_source=tier_source)
    )
    for job in found["jobs"]:
        fields = (job.get("route"), job.get("tier"), format_local(job.get("created_at")))
        typer.echo("\t".join([job["id"], job["status"], *(value or "—" for value in fields)]))


def tier_labels(
    kind: str | None = typer.Option(None, "--kind", help="Job kind filter"),
    since: str | None = typer.Option(None, "--since", help="Created at or after this date"),
    until: str | None = typer.Option(None, "--until", help="Created before this date"),
    limit: int = typer.Option(50, "--limit", help="Maximum jobs"),
    include_labelled: bool = typer.Option(
        False, "--all", help="Include jobs that already have a tier label"
    ),
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text"),
) -> None:
    """List finished jobs with classifier votes, oldest first, for tier labelling."""
    params = _label_filters(kind, since, until, limit, include_labelled)
    found = _job_request(lambda: _gateway().get("/api/v1/tier-labels", **params))
    if as_json:
        typer.echo(json.dumps(found, ensure_ascii=False))
        return
    for job in found["jobs"]:
        _print_label_job(job)


def _approve_when_ready(
    client: GatewayClient,
    job_id: str,
    action: str,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    timeout_s: float = 10.0,
    pause_s: float = 0.5,
) -> dict:
    """Wait briefly for a queued job to reach its approval state."""
    deadline = clock() + timeout_s
    path = f"/api/v1/jobs/{job_id}/{action}"
    while True:
        try:
            return client.post(path)
        except GatewayError as exc:
            queued = (
                exc.status == 409 and exc.code == "wrong_state" and exc.message.endswith(": queued")
            )
            if not queued or clock() >= deadline:
                raise
            sleep(pause_s)


def _approve_action(job_id: str, action: str) -> None:
    job = _job_request(lambda: _approve_when_ready(_gateway(admin=True), job_id, action))
    if action == "deny":
        typer.echo(
            f"denied route {job.get('route') or '—'}: the job looks for another route",
            err=True,
        )
    else:
        _job_summary(job)
        if job["status"] not in TERMINAL:
            typer.echo(f"approved: follow the job with agent-router wait {job['id']}", err=True)


def approve(job_id: str = typer.Argument(..., help="Job identifier")) -> None:
    """Approve a job that awaits confirmation."""
    _approve_action(job_id, "approve")


def deny(job_id: str = typer.Argument(..., help="Job identifier")) -> None:
    """Deny a job that awaits confirmation."""
    _approve_action(job_id, "deny")


def unblock(pool: str = typer.Argument(..., help="Pool identifier")) -> None:
    """Remove a pool block set after a limit hit."""
    result = _job_request(lambda: _gateway(admin=True).post(f"/api/v1/pools/{pool}/unblock"))
    window = result.get("blocked_by")
    if not result.get("blocked") or not window:
        typer.echo(f"Pool {result['pool']}: unblocked")
        return
    until = result.get("blocked_until")
    when = f" until {format_local(until)}" if until else ""
    typer.echo(
        f"Pool {result['pool']}: manual block removed, but window {window} is exhausted{when}; "
        "the pool stays excluded until the window resets or a calibration shows room"
    )


def revert(
    job_id: str = typer.Argument(..., help="Job identifier"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show intended paths without changing files"
    ),
) -> None:
    """Reverse a completed or partial write job after checking its saved after-state."""
    home = home_dir()
    config = _config(home)
    if config.storage.backend != "sqlite":
        typer.echo("revert supports only the sqlite store", err=True)
        raise typer.Exit(1)
    store = None
    try:
        store = open_store(config.storage, home)
        jobs_store = open_jobstore(config.storage, home, store)
        job = jobs_store.get(job_id)
        if job is None:
            typer.echo(f"unknown job: {job_id}", err=True)
            raise typer.Exit(1)
        if job.request.mode != "write" or job.status not in {"completed", "partial"}:
            typer.echo("revert requires a completed or partial write job", err=True)
            raise typer.Exit(1)
        attempts = jobs_store.attempts(job_id)
        if not attempts:
            typer.echo("job has no write attempts to revert", err=True)
            raise typer.Exit(1)
        for attempt in attempts:
            if attempt.patch_unavailable is not None:
                typer.echo(
                    f"attempt {attempt.n}: revert unavailable: {attempt.patch_unavailable}",
                    err=True,
                )
                raise typer.Exit(1)
        cwd = job.worktree_cwd or Path(job.request.cwd)
        for position, attempt in enumerate(reversed(attempts)):
            attempt_dir = home / "jobs" / job_id / f"attempt-{attempt.n}"
            if dry_run and position:
                paths = worktree.attempt_paths(attempt_dir)
            else:
                paths = worktree.revert_attempt(cwd, attempt_dir, dry_run=dry_run)
            typer.echo(f"{'would revert' if dry_run else 'reverted'} attempt {attempt.n}")
            for path in paths:
                typer.echo(f"  {path}")
    except (OSError, sqlite3.Error, worktree.WorktreeError, worktree.RevertRefusal) as exc:
        typer.echo(f"revert refused: {exc}", err=True)
        raise typer.Exit(1) from exc
    finally:
        if store is not None:
            store.close()


def register(app: typer.Typer) -> None:
    """Register the job commands on the root app."""
    app.command()(run)
    app.command()(wait)
    app.command()(logs)
    app.command()(result)
    app.command()(rate)
    app.command()(tier_label)
    app.command()(tier_labels)
    app.command()(cancel)
    app.command()(revert)
    app.command()(jobs)
    app.command()(approve)
    app.command()(deny)
    app.command()(unblock)
