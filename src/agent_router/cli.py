"""CLI of the local gateway."""

from __future__ import annotations

import inspect
import io
import json
import math
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import typer

from agent_router import __version__, cli_gateway, cli_jobs
from agent_router import worktree as git_worktree
from agent_router.adapters.base import login_warning
from agent_router.backup import (
    BackupTargetError,
    backup_database,
    default_backup_path,
    prune_backups,
)
from agent_router.cli_common import _config, _export_moment, _gateway, _request
from agent_router.cli_jobs import _job_failure, _job_request
from agent_router.client import GatewayClient, GatewayError, GatewayReadTimeout, GatewayUnavailable
from agent_router.clock import SystemClock, format_age, format_local
from agent_router.config import Config, ConfigError, home_dir
from agent_router.diagnostics import (
    DoctorFinding,
    caller_findings,
    health_findings,
    sink_findings,
    spend_findings,
    task_findings,
    usage_findings,
    weight_findings,
)
from agent_router.export import ExportError
from agent_router.export import export as export_journal
from agent_router.jobs import TERMINAL
from agent_router.jobstore import open_jobstore
from agent_router.periods import approx_length, parse_moment, shift
from agent_router.registry import HARNESS_GROUP, harnesses, load_harness, resolve_backend
from agent_router.runner import ResolvedExecutable, resolve_executable
from agent_router.settings_store import SqliteSettings
from agent_router.store import open_store
from agent_router.usage_reader import usage_drift_warnings

app = typer.Typer(no_args_is_help=True)
_OLLAMA_TIMEOUT_S = 5.0
_USAGE_REFRESH_READ_TIMEOUT_S = 65.0
_USAGE_REFRESH_PROGRESS_INTERVAL_S = 1.0
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"agent-router {__version__}")
        raise typer.Exit()


@app.callback()
def root(
    version: bool = typer.Option(
        False,
        "--version",
        help="Show the version and exit",
        is_eager=True,
        callback=_print_version,
    ),
) -> None:
    """Route coding jobs to AI coding agents by the limits left on your subscriptions."""


def _utf8_output() -> None:
    # piped output on Windows uses the ANSI code page, and Cyrillic crashed the command; a real
    # Windows console is already UTF-8, and NUL is a character device, so isatty() is true for it
    for stream in (sys.stdout, sys.stderr):
        if not isinstance(stream, io.TextIOWrapper):
            continue
        utf8 = (stream.encoding or "").lower().replace("-", "").replace("_", "") == "utf8"
        if stream.isatty() and sys.platform != "win32":
            if not utf8:
                stream.reconfigure(errors="replace")
            continue
        if not utf8:
            stream.reconfigure(encoding="utf-8")


def main() -> None:
    """Console entry point: UTF-8 streams first, because click renders --help while parsing."""
    _utf8_output()
    app()


cli_gateway.register(app)


@app.command()
def advice(
    tier: str = typer.Option("standard", "--tier", help="Job tier: cheap, standard or strong"),
    caller: str | None = typer.Option(
        None, "--caller", help="Name of the calling agent, e.g. claude-code"
    ),
    mode: str | None = typer.Option(
        None, "--mode", help="Job mode: read or write; without it routes of either mode match"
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
        help="Show the choice for a review of this job: the author's model and pool drop out",
    ),
    kind: str | None = typer.Option(
        None, "--kind", help="Job kind; review with --cwd infers the author from the current diff"
    ),
    cwd: str | None = typer.Option(
        None, "--cwd", help="Repository whose current diff identifies the review author"
    ),
) -> None:
    """Check pool pace and see the gateway's route choice before pinning or starting a batch."""
    params: dict[str, Any] = {"tier": tier, "caller": caller, "mode": mode}
    if exclude_pool:
        params["exclude_pools"] = exclude_pool
    if prefer_route:
        params["prefer_routes"] = prefer_route
    if review_of is not None:
        params["review_of"] = review_of
    if kind is not None:
        params["kind"] = kind
    if cwd is not None:
        params["cwd"] = cwd
    result = _request(lambda: _gateway().get("/api/v1/advice", **params))
    if result.get("status") == "draining":
        typer.echo("gateway: draining")
        typer.echo("waiting for jobs: " + (", ".join(result["running_jobs"]) or "none"))
    for pool, windows in result.get("pool_summary", {}).items():
        details = []
        for window in windows:
            used, expected, lag = window["used"], window["expected"], window["lag"]
            usage = "usage unknown" if used is None else f"{used:.1%} used"
            elapsed = "elapsed time unknown" if expected is None else f"{expected:.1%} elapsed"
            if lag is None:
                gap = "pace unknown"
            elif lag == 0:
                gap = "on pace"
            else:
                direction = "behind" if lag > 0 else "ahead of"
                gap = f"{abs(lag) * 100:.1f} pp {direction} pace"
            reset = window["resets_at"] or "unknown"
            details.append(f"{window['id']}: {usage}, {elapsed}, {gap}, resets {reset}")
        typer.echo(f"Pool {pool}: {' | '.join(details) or 'no windows'}")
    typer.echo(f"Tier: {result['tier']}")
    if result.get("mode"):
        typer.echo(f"Mode: {result['mode']}")
    for item in result["chosen"]:
        typer.echo(f"Matching: {item['route']} ({item['pool']}) — {item['reason']}")
    for item in result["excluded"]:
        typer.echo(f"Excluded: {item['route']} ({item['pool']}) — {item['reason']}")
    if result.get("note"):
        typer.echo(f"Note: {result['note']}")


@app.command()
def calibrate(
    pool: str = typer.Argument(..., help="Pool identifier"),
    window: str = typer.Argument(..., help="Window id, e.g. 5h or month"),
    percent: float = typer.Argument(..., help="Used share of the window, in percent"),
    resets_at: str | None = typer.Option(
        None,
        "--resets-at",
        help='Window reset date and optional local time, e.g. 2026-12-01, "01.12.2026 14:00"',
    ),
    resets_in: str | None = typer.Option(
        None, "--resets-in", help="Time until the window resets, e.g. 3h20m"
    ),
) -> None:
    """Record the usage your subscription shows for a pool window."""
    if not (math.isfinite(percent) and 0 <= percent <= 100):
        typer.echo("percent must be between 0 and 100", err=True)
        raise typer.Exit(1)
    body: dict[str, Any] = {"pool": pool, "window": window, "percent": percent}
    if resets_at is not None:
        try:
            moment = parse_moment(resets_at)
        except ValueError as exc:
            typer.echo(
                "invalid reset time: expected a date such as 2026-12-01 or 01.12.2026, "
                "optionally with a time such as 14:00"
            )
            raise typer.Exit(1) from exc
        body["resets_at"] = moment.isoformat()
    if resets_in is not None:
        body["resets_in"] = resets_in
    result = _request(lambda: _gateway(admin=True).post("/api/v1/observations", body))
    line = f"Recorded: {result['pool']} / {result['window']}, {percent:g}%"
    reset = result.get("resets_at") or result.get("window_resets_at")
    if reset:
        line += f", resets {format_local(reset)}"
    typer.echo(line)


usage_app = typer.Typer(help="Read the usage sources of your plans")
app.add_typer(usage_app, name="usage")


def _usage_refresh_progress(target: str, started: float, stop: threading.Event) -> None:
    while not stop.wait(_USAGE_REFRESH_PROGRESS_INTERVAL_S):
        elapsed = max(0, int(time.monotonic() - started))
        typer.echo(f"reading usage: {target} ({elapsed}s)", err=True)


@usage_app.command("refresh")
def usage_refresh(
    pool: str | None = typer.Argument(
        None, help="Pool identifier; without it every pool with a usage source"
    ),
) -> None:
    """Read the usage sources now and record what they report."""
    body: dict[str, Any] = {} if pool is None else {"pool": pool}
    read_timeout = _USAGE_REFRESH_READ_TIMEOUT_S
    if pool is None:
        config = _config(home_dir())
        eligible = sum(
            pool.usage.source is not None and config.usage_mode(pool.id) != "manual"
            for pool in config.pools
        )
        read_timeout *= max(1, eligible)
    client = _gateway(admin=True)
    target = pool or "all pools"
    started = time.monotonic()
    stop = threading.Event()
    progress = threading.Thread(
        target=_usage_refresh_progress,
        args=(target, started, stop),
        name="usage-refresh-progress",
        daemon=True,
    )
    typer.echo(f"reading usage: {target} (0s)", err=True)
    progress.start()

    def read() -> dict:
        try:
            return client.post(
                "/api/v1/usage/refresh",
                body,
                timeout=(5.0, read_timeout),
            )
        except GatewayReadTimeout as exc:
            client.get("/api/v1/snapshot")
            elapsed = max(0, int(time.monotonic() - started))
            typer.echo(
                f"usage refresh may still be running after {elapsed}s: {target}; "
                "check agent-router status later",
                err=True,
            )
            raise typer.Exit(4) from exc

    try:
        result = _request(read)
    finally:
        stop.set()
        progress.join()
    for item in result.get("read", []):
        typer.echo(f"Read: {item['pool']} ({', '.join(item['windows'])})")
    for item in result.get("failed", []):
        typer.echo(f"Failed: {item['pool']} — {item['reason']}")
    for item in result.get("skipped", []):
        typer.echo(f"Skipped: {item['pool']} — {item['reason']}")


worktree_app = typer.Typer(help="Remove write-job worktrees")
app.add_typer(worktree_app, name="worktree")


@worktree_app.command("remove")
def worktree_remove(
    job_id: str = typer.Argument(..., help="Job identifier"),
    delete_branch: bool = typer.Option(
        False, "--delete-branch", help="Also delete the job branch after removing the worktree"
    ),
) -> None:
    """Remove a finished isolated job's worktree and keep its branch by default."""
    home = home_dir()
    store = None
    try:
        config = _config(home)
        store = open_store(config.storage, home)
        jobs = open_jobstore(config.storage, home, store)
        job = jobs.get(job_id)
        if job is None:
            typer.echo(f"job not found: {job_id}", err=True)
            raise typer.Exit(1)
        if job.status not in TERMINAL:
            typer.echo(f"job is not finished: {job.status}", err=True)
            raise typer.Exit(1)
        if job.worktree_path is None or job.worktree_branch is None or job.repo_root is None:
            typer.echo(f"job has no isolated worktree: {job_id}", err=True)
            raise typer.Exit(1)
        deleted = git_worktree.remove_isolated(
            job.worktree_path,
            job.repo_root,
            job.worktree_branch,
            delete_branch=delete_branch,
        )
        typer.echo(f"removed worktree: {job.worktree_path}")
        if delete_branch:
            if deleted:
                typer.echo(f"deleted branch: {job.worktree_branch}")
            else:
                typer.echo(f"branch already gone: {job.worktree_branch}")
    except (ConfigError, OSError, sqlite3.Error, git_worktree.WorktreeError) as exc:
        typer.echo(f"worktree removal failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    finally:
        if store is not None:
            store.close()


@app.command()
def purge(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be deleted without deleting it"
    ),
) -> None:
    """Delete old terminal jobs and usage history governed by storage.retention_days."""
    home = home_dir()
    config = _config(home)
    retention_days = config.storage.retention_days
    if retention_days is None:
        typer.echo("retention is disabled: set storage.retention_days in config.toml")
        return
    store = None
    try:
        store = open_store(config.storage, home)
        jobs = open_jobstore(config.storage, home, store)
        now = SystemClock().now()
        before = now - timedelta(days=retention_days)
        durations = [window.duration for pool in config.pools for window in pool.windows]
        counter_samples_before = before
        if durations:
            longest = max(durations, key=approx_length)
            counter_samples_before = min(before, shift(now, longest, -2))
        supports_usage = callable(getattr(jobs, "purge_usage", None))
        worktree_options = (
            {"worktrees_dir": config.tasks.worktree_dir or home / "worktrees"}
            if "worktrees_dir" in inspect.signature(jobs.purge).parameters
            else {}
        )
        if dry_run and supports_usage:
            result = jobs.purge(
                before,
                home / "jobs",
                dry_run=True,
                counter_samples_before=counter_samples_before,
                **worktree_options,
            )
        else:
            result = jobs.purge(before, home / "jobs", dry_run=True, **worktree_options)
        purged, failed_dirs = result[:2]
        observation_count, counter_sample_count = result[2:] or (0, 0)
        row_ids = {job_id for job_id in purged if jobs.get(job_id) is not None}
        if not dry_run:
            if supports_usage:
                result = jobs.purge(
                    before,
                    home / "jobs",
                    counter_samples_before=counter_samples_before,
                    **worktree_options,
                )
            else:
                result = jobs.purge(before, home / "jobs", **worktree_options)
            purged, failed_dirs = result[:2]
            observation_count, counter_sample_count = result[2:] or (0, 0)
    except (ConfigError, OSError, sqlite3.Error) as exc:
        typer.echo(f"purge failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    finally:
        if store is not None:
            store.close()
    row_count = sum(job_id in row_ids for job_id in purged)
    entry_count = len(purged) - row_count
    action = "would purge" if dry_run else "purged"
    messages = []
    if row_count or not entry_count:
        noun = "job" if row_count == 1 else "jobs"
        messages.append(f"{action} {row_count} {noun}")
    if entry_count:
        noun = "entry" if entry_count == 1 else "entries"
        messages.append(f"{'would remove' if dry_run else 'removed'} {entry_count} job {noun}")
    typer.echo(" and ".join(messages))
    noun = "observation" if observation_count == 1 else "observations"
    typer.echo(f"{action} {observation_count} {noun}")
    noun = "counter sample" if counter_sample_count == 1 else "counter samples"
    typer.echo(f"{action} {counter_sample_count} {noun}")
    for directory in failed_dirs:
        typer.echo(f"warning: could not remove {directory}", err=True)
    if failed_dirs:
        raise typer.Exit(1)


@app.command()
def backup(
    path: Path | None = typer.Argument(
        None, help="Backup file; by default a timestamped file in the home backups directory"
    ),
    keep: int | None = typer.Option(
        None, "--keep", min=1, help="Keep only the newest N timestamped backups"
    ),
) -> None:
    """Back up the SQLite store without stopping the gateway."""
    home = home_dir()
    config = _config(home)
    if config.storage.backend != "sqlite":
        typer.echo("backup supports only the sqlite store")
        raise typer.Exit(1)
    database = home / "agent-router.sqlite"
    if not database.exists():
        typer.echo(f"no database: {database}")
        raise typer.Exit(1)
    target = path or default_backup_path(home, SystemClock().now())
    try:
        size = backup_database(database, target)
        typer.echo(f"{target} ({size} bytes)")
        if keep is not None:
            for removed in prune_backups(target.parent, keep):
                typer.echo(removed)
    except BackupTargetError as exc:
        typer.echo(f"{exc.code}: {exc}")
        raise typer.Exit(1) from exc
    except (OSError, sqlite3.Error) as exc:
        typer.echo(f"backup failed: {exc}")
        raise typer.Exit(1) from exc


@app.command("export")
def export_command(
    since: str = typer.Option(..., "--since", help="Start time in ISO 8601 format"),
    until: str | None = typer.Option(None, "--until", help="End time in ISO 8601 format"),
    fmt: str = typer.Option("jsonl", "--format", help="Output format: jsonl or csv"),
    out: Path | None = typer.Option(None, "--out", help="Output directory"),
) -> None:
    """Export the job journal as JSON Lines or CSV."""
    since_moment = _export_moment(since)
    until_moment = None if until is None else _export_moment(until)
    if fmt not in ("jsonl", "csv"):
        typer.echo("invalid export format: expected jsonl or csv")
        raise typer.Exit(1)
    home = home_dir()
    config = _config(home)
    if config.storage.backend != "sqlite":
        typer.echo("export supports only the sqlite store")
        raise typer.Exit(1)
    db_path = home / "agent-router.sqlite"
    if not db_path.exists():
        typer.echo(f"no database: {db_path}")
        raise typer.Exit(1)
    out_dir = out or Path(f"agent-router-export-{datetime.now():%Y%m%d}")
    route_models = {route.id: route.model for route in config.routes if route.model}
    primary_model = config.classifier.primary_model
    primary = None if primary_model is None else primary_model.id
    try:
        paths = export_journal(
            db_path, out_dir, since_moment, until_moment, fmt, route_models, primary
        )
    except FileNotFoundError as exc:
        typer.echo(f"no database: {db_path}")
        raise typer.Exit(1) from exc
    except (ExportError, sqlite3.Error) as exc:
        typer.echo(f"export failed: {exc}")
        raise typer.Exit(1) from exc
    for path in paths:
        typer.echo(path)


classifier_app = typer.Typer(help="Inspect the job tier classifier")
app.add_typer(classifier_app, name="classifier")


def _labelled_text(block: dict[str, Any]) -> str:
    """`matched/labeled (accuracy) under U over O`; `no data` when nothing is labelled."""
    if not block["labeled"]:
        return "no data"
    return (
        f"{block['matched']}/{block['labeled']} ({block['accuracy']:.1%}) "
        f"under {block['under']} over {block['over']}"
    )


def _accuracy_text(accuracy: float | None) -> str:
    return "no data" if accuracy is None else f"{accuracy:.1%}"


def _causes_text(group: dict[str, Any]) -> str:
    causes = ", ".join(f"{cause} {count}" for cause, count in group["errors_by_cause"].items())
    return causes or "-"


def _votes_text(count: int) -> str:
    return f"{count} vote" if count == 1 else f"{count} votes"


def _bucket_label(name: str, bucket: str) -> str:
    return f"{name.replace('_', ' ')} {bucket}"


def _voted_buckets(group: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Bucket label to its counts, for the buckets with a vote, in the order of the report."""
    if group is None:
        return {}
    return {
        _bucket_label(name, bucket): counts
        for name, buckets in group["groups"].items()
        for bucket, counts in buckets.items()
        if counts["votes"]
    }


def _bucket_order(group: dict[str, Any]) -> list[str]:
    """Every bucket of a classifier, the empty ones too, in the order of the report."""
    return [
        _bucket_label(name, bucket)
        for name, buckets in group["groups"].items()
        for bucket in buckets
    ]


def _by_classifier(groups: list[dict[str, Any]]) -> dict[tuple[str, bool], dict[str, Any]]:
    return {(group["classifier_id"], group["offline"]): group for group in groups}


def _echo_rows(rows: list[tuple[str, str, str]]) -> None:
    """`label  before  after` with aligned columns."""
    label_width = max(len(label) for label, _, _ in rows)
    cell_width = max(len(left) for _, left, _ in rows)
    typer.echo(f"  {'':<{label_width}}  {'before':<{cell_width}}  after")
    for label, left, right in rows:
        typer.echo(f"  {label:<{label_width}}  {left:<{cell_width}}  {right}")


def _echo_comparison(before: dict[str, Any] | None, after: dict[str, Any] | None) -> None:
    """Two periods of one classifier side by side; `-` where a period has no such vote."""
    left = _voted_buckets(before)
    right = _voted_buckets(after)
    # both periods list their buckets in the same order, so one of them orders those of both
    labels = [label for label in _bucket_order(after or before) if label in left or label in right]

    def both(render: Callable[[dict[str, Any]], str]) -> tuple[str, str]:
        return (
            "-" if before is None else render(before),
            "-" if after is None else render(after),
        )

    rows = [
        ("votes", *both(lambda group: str(group["votes"]))),
        ("errors", *both(lambda group: str(group["errors"]))),
        ("errors by cause", *both(_causes_text)),
        ("accuracy, confirmed", *both(lambda group: _accuracy_text(group["truth"]["accuracy"]))),
        ("accuracy, weak", *both(lambda group: _accuracy_text(group["weak"]["accuracy"]))),
    ]
    for label in labels:
        for kind, name in (("truth", "confirmed"), ("weak", "weak")):
            left_text = _labelled_text(left[label][kind]) if label in left else "-"
            right_text = _labelled_text(right[label][kind]) if label in right else "-"
            rows.append((f"{label}, {name}", left_text, right_text))
    _echo_rows(rows)


@classifier_app.command("report")
def classifier_report(
    since: str | None = typer.Option(None, "--since", help="Start time in ISO 8601 format"),
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text"),
    compare_at: str | None = typer.Option(
        None,
        "--compare-at",
        help="Compare two periods: the votes before and from this time (ISO 8601)",
    ),
) -> None:
    """Show classifier accuracy and vote counts."""
    from agent_router import classifier

    home = home_dir()
    config = _config(home)
    if config.storage.backend != "sqlite":
        typer.echo("classifier report supports only the sqlite store")
        raise typer.Exit(1)
    store = open_store(config.storage, home)
    try:
        jobs = open_jobstore(config.storage, home, store)
        settings = SqliteSettings(store)
        moment = _export_moment(since) if since else _EPOCH
        boundary = _export_moment(compare_at) if compare_at else None
        result = classifier.report(
            jobs.votes_since(moment), settings.get("classifier_mode_since"), compare_at=boundary
        )
    finally:
        store.close()
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    split = result.get("split")
    if split is not None:
        before = sum(group["votes"] for group in split["before"])
        after = sum(group["votes"] for group in split["after"])
        typer.echo(
            f"mode {split['mode']} since {split['since']}: "
            f"{before} votes before, {after} votes after"
        )
    comparison = result.get("comparison")
    if comparison is not None:
        before = sum(group["votes"] for group in comparison["before"])
        after = sum(group["votes"] for group in comparison["after"])
        typer.echo(f"comparison at {comparison['at']}: {before} votes before, {after} votes after")
    if not result["classifiers"]:
        typer.echo("no votes yet")
        return
    earlier = _by_classifier(comparison["before"]) if comparison is not None else {}
    later = _by_classifier(comparison["after"]) if comparison is not None else {}
    for group in result["classifiers"]:
        kind = "offline" if group["offline"] else "live"
        accuracy = group["truth"]["accuracy"]
        typer.echo(
            f"Classifier {group['classifier_id']} ({group['model']}, {kind}): "
            f"{group['votes']} votes, {group['errors']} errors, "
            f"accuracy {'no data' if accuracy is None else f'{accuracy:.1%}'}"
        )
        if group["errors_by_cause"]:
            typer.echo(f"  errors by cause: {_causes_text(group)}")
        if comparison is None:
            for label, counts in _voted_buckets(group).items():
                typer.echo(
                    f"  {label}: {_votes_text(counts['votes'])}, "
                    f"confirmed {_labelled_text(counts['truth'])}; "
                    f"weak {_labelled_text(counts['weak'])}"
                )
        else:
            key = (group["classifier_id"], group["offline"])
            _echo_comparison(earlier.get(key), later.get(key))


@classifier_app.command("eval")
def classifier_eval(
    models: str = typer.Option(..., "--models", help="Comma-separated classifier identifiers"),
    since: str | None = typer.Option(None, "--since", help="Start time in ISO 8601 format"),
) -> None:
    """Evaluate classifier models offline on stored prompts."""
    from agent_router import classifier

    home = home_dir()
    config = _config(home)
    if config.storage.backend != "sqlite":
        typer.echo("offline eval supports only the sqlite store")
        raise typer.Exit(1)
    store = open_store(config.storage, home)
    try:
        jobs = open_jobstore(config.storage, home, store)
        settings = SqliteSettings(store)
        selected = [item.strip() for item in models.split(",") if item.strip()]
        known = {item.id: item for item in config.classifier.effective_models}
        unknown = [item for item in selected if item not in known]
        if unknown:
            typer.echo(f"unknown classifier: {unknown[0]}")
            raise typer.Exit(1)
        chosen = [known[item] for item in selected]
        moment = _export_moment(since) if since else _EPOCH
        prompts = jobs.prompts_since(moment)
        live = [item for item in config.classifier.effective_models if item.live]
        try:
            count = classifier.run_eval(
                prompts,
                chosen,
                live=live,
                flags=settings,
                add_vote=jobs.add_vote,
                now=SystemClock().now,
                pid=os.getpid(),
                post=classifier.post,
                get=classifier.get,
                clock=time.monotonic,
                sleep=time.sleep,
            )
        except classifier.EvalError as exc:
            typer.echo(str(exc))
            raise typer.Exit(1) from exc
    finally:
        store.close()
    typer.echo(f"votes recorded: {count}")


profile_app = typer.Typer(help="Inspect shadow task profiles")
app.add_typer(profile_app, name="profile")


def _profile_distribution(label: str, values: dict[str, int]) -> None:
    typer.echo(f"{label}: " + ", ".join(f"{name} {count}" for name, count in values.items()))


@profile_app.command("report")
def profile_report(
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text"),
) -> None:
    """Summarize task profiles and separate quality from technical failures."""
    from agent_router import task_profile_report

    home = home_dir()
    config = _config(home)
    if config.storage.backend != "sqlite":
        typer.echo("profile report supports only the sqlite store")
        raise typer.Exit(1)
    store = open_store(config.storage, home)
    try:
        jobs = open_jobstore(config.storage, home, store)
        result = task_profile_report.build(
            jobs.task_profile_samples(
                domain_confidence_floor=config.task_profile.domain_confidence_floor
            ),
            config.routes,
            domain_confidence_floor=config.task_profile.domain_confidence_floor,
        )
        records = jobs.profile_records() if hasattr(jobs, "profile_records") else []
        result.update(task_profile_report.compare(records))
    finally:
        store.close()
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    typer.echo(
        "Domain confidence floor: task_profile.domain_confidence_floor = "
        f"{result['domain_confidence_floor']}"
    )
    if not result["profiles"]:
        typer.echo("no task profiles yet")
        return
    typer.echo(f"Profiles: {result['profiles']}")
    _profile_distribution("Work", result["work"])
    _profile_distribution("Skills", result["skills"])
    _profile_distribution("Source", result["source"])
    _profile_distribution("Domain", result["domain"])
    other_share = result["domain_other"]["share"]
    typer.echo(
        f"Other domain share: {other_share:.1%}"
        if other_share is not None
        else "Other domain share: -"
    )
    _profile_distribution("Other domain reasons", result["domain_other"]["reasons"])
    for row in result["extractors"]:
        latency = row["median_latency_ms"]
        typer.echo(
            f"{row['extractor_id']}: n={row['n']}, errors {row['error_share']:.1%}, "
            f"timeouts {row['timeout_share']:.1%}, median latency {latency} ms"
        )
    for row in result["agreement"]:
        domain = ""
        if row["domain_n"]:
            domain = (
                f", domain agreement {row['domain_agreement']:.1%} "
                f"({row['domain_n']} comparable jobs)"
            )
        typer.echo(
            f"{row['left']} / {row['right']}: n={row['n']}, "
            f"work agreement {row['work_agreement']:.1%}, skill Jaccard {row['skills_jaccard']:.3f}"
            f"{domain}"
        )
    for row in result["outcomes"]:
        good = "-"
        if row["good_share"] is not None:
            good = f"{row['good_ratings']}/{row['rated_n']} ({row['good_share']:.0%})"
        technical = f"{row['technical_failures']}/{row['n']} ({row['technical_failure_share']:.0%})"
        marker = " (n<5)" if row["low_sample"] else ""
        typer.echo(
            f"{row['model_family']} / {row['work']}: n={row['n']}, good {good}, "
            f"technical failures {technical}{marker}"
        )


report_app = typer.Typer(help="Summarize the job history")
app.add_typer(report_app, name="report")


@report_app.command("optimizer")
def optimizer_report(
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text"),
) -> None:
    """Compare shadow cost decisions with actual route choices."""
    from agent_router.optimizer import report

    home = home_dir()
    config = _config(home)
    if config.storage.backend != "sqlite":
        typer.echo("optimizer report supports only the sqlite store")
        raise typer.Exit(1)
    store = open_store(config.storage, home)
    try:
        jobs = open_jobstore(config.storage, home, store)
        result = report(jobs.optimizer_report_rows())
    finally:
        store.close()
    if as_json:
        typer.echo(json.dumps(result))
    else:
        for key, value in result.items():
            typer.echo(f"{key}: {json.dumps(value)}")


def _report_share(count: int, total: int) -> str:
    return f"{count}/{total} ({count / total:.0%})" if total else "-"


def _report_row_line(row: dict[str, Any], min_jobs: int) -> str:
    outcomes = row["outcomes"]
    attempts = row["attempts"]
    ratings = row["ratings"]
    rated = row["rated"]
    jobs = row["jobs"]
    duration = row["duration_s"]
    duration_text = (
        "-" if duration["median"] is None else f"{duration['median']:.1f}s/{duration['p90']:.1f}s"
    )
    tokens = row["tokens_median"]
    cost = row["cost_median"]
    cost_text = "-" if cost is None else f"${cost:.2f}"
    if cost is not None and row["cost_estimated"]:
        cost_text = f"~{cost_text}"
    markers = ""
    if not row["ranked"]:
        markers += f" (fewer than {min_jobs} jobs)"
    if not row["in_config"]:
        markers += " (not in config)"
    quality = "-" if row["quality"] is None else row["quality"]
    attempt_text = (
        f"attempts limit {attempts['limit']}/error {attempts['error']}"
        f"/timeout {attempts['timeout']}"
    )
    return (
        f"{row['route']} {row['tier']} {row['mode']}: jobs {jobs}, "
        f"completed {outcomes['completed']}, partial {outcomes['partial']}, "
        f"failed {outcomes['failed']}, cancelled {outcomes['cancelled']}, "
        f"{attempt_text}, "
        f"duration median/p90 {duration_text}, tokens median "
        f"{'-' if tokens is None else f'{tokens:.0f}'}, cost {cost_text}, "
        f"quality {quality}, rated {_report_share(rated, jobs)}, "
        f"good {_report_share(ratings['good'], rated)}, "
        f"partial {_report_share(ratings['partial'], rated)}, "
        f"bad {_report_share(ratings['bad'], rated)}{markers}"
    )


@report_app.command("routes")
def report_routes(
    since: str | None = typer.Option(None, "--since", help="Start time in ISO 8601 format"),
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text"),
) -> None:
    """Show a scorecard of routes from finished jobs and their ratings."""
    from agent_router import route_report

    home = home_dir()
    config = _config(home)
    if config.storage.backend != "sqlite":
        typer.echo("report routes supports only the sqlite store")
        raise typer.Exit(1)
    store = open_store(config.storage, home)
    try:
        jobs = open_jobstore(config.storage, home, store)
        moment = _export_moment(since) if since else _EPOCH
        samples_jobs, samples_attempts = jobs.route_samples_since(moment)
        quality = {route.id: route.quality for route in config.routes}
        result = route_report.build(samples_jobs, samples_attempts, quality)
    finally:
        store.close()
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    if not result["rows"]:
        typer.echo("no finished jobs")
        return
    for row in result["rows"]:
        typer.echo(_report_row_line(row, result["min_jobs"]))


plan_app = typer.Typer(help="Check an issue written for automatic routing")
app.add_typer(plan_app, name="plan")


@plan_app.command("check")
def plan_check(
    path: Path = typer.Argument(
        ..., exists=True, dir_okay=False, help="UTF-8 Markdown file with the issue body"
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the plan or the error as JSON"),
) -> None:
    """Check the Classification block of an issue body and print its routing fields."""
    from agent_router import plan_block

    failure: tuple[str, str] | None
    try:
        # a byte order mark is dropped, as in a prompt file; the validator splits any line ending
        text = path.read_bytes().decode("utf-8-sig")
        plan = plan_block.check_plan(text)
    except plan_block.PlanBlockError as exc:
        failure = (exc.code, exc.detail)
    except OSError as exc:
        failure = ("read_error", f"could not read plan file: {exc.strerror or type(exc).__name__}")
    except UnicodeDecodeError:
        failure = ("read_error", "plan file is not UTF-8")
    else:
        failure = None
    if failure is not None:
        code, detail = failure
        if as_json:
            typer.echo(json.dumps({"error": code, "detail": detail}, ensure_ascii=False))
        else:
            typer.echo(f"{code}: {detail}", err=True)
        raise typer.Exit(1)
    if as_json:
        typer.echo(json.dumps(plan, ensure_ascii=False))
        return
    typer.echo(f"Tier: {plan['tier']}")
    typer.echo(f"Work: {plan['work']}")
    typer.echo(f"Scope: {plan['scope']}")
    typer.echo(f"Ready: {'true' if plan['ready'] else 'false'}")


def _doctor_classifier(config: Config) -> None:
    """Local Ollama memory and budget; other classifier endpoints report their key state."""
    from agent_router import classifier

    settings = config.classifier
    models = settings.effective_models
    grouped: dict[str, list[Any]] = {}
    for model in models:
        if not classifier.is_local_ollama(model):
            parsed = urlparse(model.url)
            host = parsed.hostname or ""
            if ":" in host:
                host = f"[{host}]"
            port = "" if parsed.port is None else f":{parsed.port}"
            line = (
                f"Classifier {model.id} ({model.model}): {model.kind} at "
                f"{parsed.scheme}://{host}{port}"
            )
            if model.api_key_env is not None:
                state = "set" if os.environ.get(model.api_key_env) else "missing"
                line += f", key from ${model.api_key_env}: {state}"
            typer.echo(line)
            continue
        grouped.setdefault(model.url.rstrip("/"), []).append(model)
    total = 0
    for url, local_models in grouped.items():
        try:
            tags = {
                item.get("name")
                for item in classifier.get(f"{url}/api/tags", timeout=_OLLAMA_TIMEOUT_S)
                .json()
                .get("models", [])
                if isinstance(item, dict)
            }
            ps = classifier.get(f"{url}/api/ps", timeout=_OLLAMA_TIMEOUT_S).json().get("models", [])
            loaded = {
                item.get("name"): round(int(item.get("size_vram") or 0) / (1024 * 1024))
                for item in ps
                if isinstance(item, dict)
            }
        except Exception:
            typer.echo("Ollama unavailable")
            continue
        for model in local_models:
            if model.model not in tags:
                typer.echo(f"Classifier {model.id} ({model.model}): not in Ollama")
                continue
            size = loaded.get(model.model)
            if size is None:
                typer.echo(f"Classifier {model.id} ({model.model}): not loaded")
                continue
            typer.echo(f"Classifier {model.id} ({model.model}): size_vram {size} MiB")
            if model.live:
                total += size
    if not grouped:
        return
    typer.echo(f"Live classifiers: {total} MiB with a budget of {settings.vram_budget_mb} MiB")
    if total > settings.vram_budget_mb:
        typer.echo(
            f"Warning: live classifiers take {total} MiB "
            f"with a budget of {settings.vram_budget_mb} MiB"
        )


def _print_doctor_findings(findings: list[DoctorFinding]) -> None:
    for finding in findings:
        prefix = "Warning: " if finding.level == "warning" else ""
        typer.echo(f"{prefix}{finding.message}")


def _doctor_health(config: Config, home: Path, now: datetime) -> None:
    """Runtime health checks from recorded data; the section is skipped without an sqlite store."""
    from agent_router import health

    if config.storage.backend != "sqlite":
        typer.echo("runtime health skipped: supports only the sqlite store")
        return
    store = None
    try:
        store = open_store(config.storage, home)
        jobs = open_jobstore(config.storage, home, store)
        checks = health.collect(jobs, now, config.health)
    except (ConfigError, OSError, RuntimeError, sqlite3.Error) as exc:
        typer.echo(f"Warning: runtime health: error: {exc}")
        return
    finally:
        if store is not None:
            store.close()
    if not checks:
        return
    typer.echo("Runtime health")
    for finding in health_findings(checks, config):
        prefix = "Warning: " if finding.level == "warning" else ""
        typer.echo(f"{prefix}{finding.message}")
        if finding.hint:
            typer.echo(f"  hint: {finding.hint}")


def _doctor_callers(config: Config) -> None:
    _print_doctor_findings(caller_findings(config))


def _doctor_store(config: Config, home: Path) -> None:
    store = None
    try:
        store = open_store(config.storage, home)
        typer.echo(f"Store: available ({config.storage.backend})")
        if config.statusline is None:
            typer.echo("Last status line signal: not configured")
            return
        observations = [
            store.last_observation(config.statusline.pool, window)
            for window in (config.statusline.five_hour, config.statusline.seven_day)
        ]
        signals = [
            obs for obs in observations if obs is not None and obs.source == "claude_statusline"
        ]
        if not signals:
            typer.echo("Last status line signal: no data")
            return
        age = max(
            0.0, (SystemClock().now() - max(obs.observed_at for obs in signals)).total_seconds()
        )
        typer.echo(f"Last status line signal: {age:.0f} s ago")
    except (ConfigError, OSError, RuntimeError, sqlite3.Error) as exc:
        typer.echo(f"Store: error: {exc}")
        raise typer.Exit(1) from exc
    finally:
        if store is not None:
            store.close()


def _version_output(argv: list[str], env: dict[str, str] | None) -> str | None:
    """First output line of a version command, or None when it fails or prints nothing."""
    try:
        done = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
            env=None if env is None else {**os.environ, **env},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    output = done.stdout or done.stderr
    return next(
        (line.strip() for line in output.decode("utf-8", "replace").splitlines() if line.strip()),
        None,
    )


def _harness_version(exe: ResolvedExecutable) -> str | None:
    if exe.path is None:
        return None
    return _version_output([str(exe.path), "--version"], None)


def _version_tuple(text: str) -> tuple[int, ...] | None:
    match = re.search(r"\d+(?:\.\d+)+", text)
    return tuple(int(part) for part in match.group().split(".")) if match else None


def _older_than(version: str | None, minimum: str | None) -> str | None:
    """The found version as text when it is below `minimum`; unknown versions are not reported."""
    if version is None or minimum is None:
        return None
    found, needed = _version_tuple(version), _version_tuple(minimum)
    if found is None or needed is None or found >= needed:
        return None
    return ".".join(map(str, found))


def _doctor_backends(config: Config) -> None:
    typer.echo("Harness | Found | Launch | Version | Enabled routes")
    configured = harnesses(config)
    builtins = {entry.name for entry in metadata.entry_points(group=HARNESS_GROUP)}
    for name in sorted(builtins | set(configured)):
        spec = configured.get(name) or load_harness(name)
        section = config.backend_section(name)
        exe = resolve_backend(section, spec, resolve_executable)
        label = name if section.harness == name else f"{name} ({section.harness})"
        routes = [route.id for route in config.routes if route.enabled and route.backend == name]
        outdated = None
        if exe.path is None:
            launch = "—"
            version = "—"
        else:
            kind = "shim" if exe.is_shim else "executable"
            launch = f"{exe.path} ({kind})"
            version_command = getattr(spec.adapter, "version_command", None)
            if version_command is None:
                detected = _harness_version(exe)
            else:
                argv, env = version_command(exe)
                detected = _version_output(list(argv), env)
            version = detected or "failed to detect"
            outdated = _older_than(detected, spec.min_version)
        typer.echo(
            f"{label} | {'yes' if exe.path is not None else 'no'} | {launch} | "
            f"{version} | {', '.join(routes) or '—'}"
        )
        if outdated is not None:
            typer.echo(
                f"Warning: harness {name} {outdated} is older than {spec.min_version}, "
                f"which jobs need: update it or set [backends.{name}] executable"
            )
        warning = login_warning(name, spec.adapter) if exe.path is not None else None
        if warning:
            typer.echo(f"Warning: {warning}")
        if exe.path is None:
            for route in routes:
                typer.echo(f"Warning: route {route} is enabled, but harness {name} not found")


def _doctor_weights(config: Config) -> None:
    _print_doctor_findings(weight_findings(config))


def _doctor_spend(config: Config) -> None:
    _print_doctor_findings(spend_findings(config))


def _doctor_usage(config: Config) -> None:
    _print_doctor_findings(usage_findings(config))


def _doctor_sinks(config: Config) -> None:
    _print_doctor_findings(sink_findings(config))


def _doctor_usage_state(config: Config, client: GatewayClient) -> None:
    """Read health from the running gateway: read problems and stale usage data per pool."""
    if not any(pool.usage.source is not None for pool in config.pools):
        return
    snapshot = _request(lambda: client.get("/api/v1/snapshot"))
    configured = {pool.id: pool for pool in config.pools}
    for pool in snapshot.get("pools", []):
        info = pool.get("usage")
        if info is None:
            continue
        settings = configured.get(pool["id"])
        if settings is not None and info["mode"] != "manual":
            for warning in usage_drift_warnings(
                info["source"],
                info.get("missing_fields", []),
                info.get("format_changed", False),
                settings.usage.windows,
            ):
                typer.echo(f"Warning: pool {pool['id']}: {warning}")
        if info.get("last_error"):
            typer.echo(f"Warning: pool {pool['id']}: last usage read failed: {info['last_error']}")
        if info.get("warning"):
            typer.echo(f"Warning: pool {pool['id']}: last usage read: {info['warning']}")
        if not info.get("stale"):
            continue
        age = info.get("age_s")
        if age is None:
            typer.echo(f"Warning: pool {pool['id']}: usage data is stale, no successful read yet")
        else:
            typer.echo(
                f"Warning: pool {pool['id']}: usage data is stale, "
                f"no successful read for {format_age(age)}"
            )


def _doctor_live(config: Config, client: GatewayClient) -> bool:
    if not config.tasks.allowed_roots:
        typer.echo("Warning: allowed_roots is empty — live probes skipped")
        return True
    ok = True
    probed = False
    seen: set[str] = set()
    cwd = config.tasks.allowed_roots[0]
    for route in config.routes:
        if (
            not route.enabled
            or route.confirm
            or route.backend is None
            or route.backend in seen
            or "read" not in route.modes
        ):
            continue
        seen.add(route.backend)
        probed = True
        body = {
            "prompt": "Reply with exactly: ok",
            "cwd": str(cwd.resolve()),
            "mode": "read",
            "route": route.id,
        }
        submitted = _job_request(lambda body=body: client.post("/api/v1/jobs", body))
        job_id = submitted["job_id"]
        job = _job_request(
            lambda job_id=job_id: client.get(f"/api/v1/jobs/{job_id}/wait", timeout=100)
        )
        status = job["status"]
        if status not in TERMINAL:
            try:
                client.post(f"/api/v1/jobs/{job_id}/cancel")
            except GatewayUnavailable as exc:
                _job_failure(exc)
            except GatewayError as exc:
                if exc.status != 409:
                    _job_failure(exc)
                job = _job_request(lambda job_id=job_id: client.get(f"/api/v1/jobs/{job_id}"))
                status = job["status"]
                if status not in TERMINAL:
                    ok = False
                    typer.echo(f"Live {route.id}: {status} — cancel failed, job still running")
                    continue
            else:
                ok = False
                if status == "awaiting_approval":
                    typer.echo(f"Live {route.id}: awaiting approval — cancelled")
                else:
                    typer.echo(f"Live {route.id}: did not complete within 100 s — cancelled")
                continue
        if status == "completed":
            typer.echo(f"Live {route.id}: completed")
            continue
        ok = False
        code = (job.get("error") or {}).get("code")
        suffix = f" ({code})" if code else ""
        typer.echo(f"Live {route.id}: {status}{suffix}")
    if not probed:
        typer.echo("no routes to probe (disabled, confirm or write-only routes are skipped)")
        return False
    return ok


def statusline_command(home: Path, platform: str = sys.platform) -> str:
    """Status-line command with the path shell-escaped; ValueError means the path is unsafe."""
    text = str(home)
    if "\n" in text or "\r" in text:
        raise ValueError("newline in the gateway home directory path is not allowed")
    if platform != "win32":
        return f"agent-router-statusline --home {shlex.quote(text)}"
    path = home.as_posix()
    if any(character in path for character in '"%!^&|<>$`'):
        raise ValueError("gateway home directory path contains a shell-unsafe character")
    return f'agent-router-statusline --home "{path}"'


@app.command()
def doctor(
    statusline_snippet: bool = typer.Option(
        False, "--statusline-snippet", help="Print the Claude Code status line settings snippet"
    ),
    live: bool = typer.Option(
        False, "--live", help="Also run a short read job on each enabled harness"
    ),
) -> None:
    """Check the setup: config, store, harnesses, weights, usage — and the live gateway."""
    home = home_dir()
    if statusline_snippet:
        expanded = home.expanduser()
        try:
            home = expanded.resolve()
        except (OSError, RuntimeError):
            home = expanded.absolute()
        try:
            command = statusline_command(home)
        except ValueError as exc:
            typer.echo(
                "gateway home directory path is unsafe for the command line: "
                "set AGENT_ROUTER_HOME to a simple path",
                err=True,
            )
            raise typer.Exit(1) from exc
        typer.echo(
            json.dumps(
                {"statusLine": {"type": "command", "command": command}},
                ensure_ascii=False,
            )
        )
        return
    config = _config(home)
    typer.echo("Config: loaded")
    _doctor_store(config, home)
    _doctor_backends(config)
    _doctor_weights(config)
    _doctor_spend(config)
    _doctor_classifier(config)
    _doctor_callers(config)
    _doctor_usage(config)
    _doctor_sinks(config)
    _print_doctor_findings(task_findings(config))
    _doctor_health(config, home, SystemClock().now())
    client = _gateway()
    stats = _request(lambda: client.get("/api/v1/events/stats"))
    typer.echo(f"Gateway: available, event #{stats['seq']}")
    for name, counters in stats["subscribers"].items():
        typer.echo(
            f"Subscriber {name}: delivered={counters['delivered']} "
            f"dropped={counters['dropped']} errors={counters['errors']}"
        )
        if counters["dropped"] or counters["errors"]:
            typer.echo(f"Warning: subscriber {name} has drops or errors")
    _doctor_usage_state(config, client)
    if live and not _doctor_live(config, client):
        raise typer.Exit(1)


cli_jobs.register(app)


@app.command()
def mcp() -> None:
    """Run an MCP server over stdio for orchestrator agents."""
    # imported lazily so the other commands don't pay for the mcp package
    from agent_router import mcp_server

    # stdout belongs to the MCP protocol, so setup failures go to stderr
    mcp_server.serve(_gateway(err=True))
