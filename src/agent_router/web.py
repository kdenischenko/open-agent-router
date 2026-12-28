"""Server-rendered pages of the web dashboard."""

from __future__ import annotations

import hmac
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from urllib.parse import unquote, urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from starlette.datastructures import FormData
from starlette.responses import HTMLResponse, PlainTextResponse, Response
from starlette.templating import Jinja2Templates

from agent_router import __version__, api, health, route_report
from agent_router.clock import format_age, format_local
from agent_router.config import TIERS
from agent_router.config_model import TIMEOUT_MAX_S, TIMEOUT_MIN_S
from agent_router.diagnostics import doctor_findings
from agent_router.health import HealthCheck
from agent_router.jobs import MODES, STATUSES, TERMINAL, Attempt, Job
from agent_router.periods import parse_moment
from agent_router.projects import job_project
from agent_router.service import Gateway, decision_json
from agent_router.usage_reader import UnknownPoolError, usage_drift_warnings

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
# static URLs carry the package version, so a browser does not keep old assets after an upgrade
TEMPLATES.env.globals["asset_version"] = __version__
TEMPLATES.env.globals["job_project"] = job_project
TEMPLATES.env.filters["age"] = format_age

JOBS_PAGE_SIZE = 50
JOB_SORTS = ("newest", "oldest", "duration")
JOB_SORT_LABELS = {
    "newest": "Newest first",
    "oldest": "Oldest first",
    "duration": "Longest completed",
}
JOB_FILTER_MAX_CHARS = 200
# the badge colour of each job status; the status name itself is always shown as text
STATUS_LABELS = {status: status.replace("_", " ").capitalize() for status in STATUSES}
STATUS_KIND = {
    "queued": "info",
    "running": "info",
    "awaiting_approval": "warn",
    "completed": "ok",
    "partial": "warn",
    "failed": "danger",
    "declined": "danger",
    "cancelled": "muted",
}
TIER_TITLES = {"cheap": "Economy", "standard": "Standard", "strong": "Strong"}
# how the dashboard names the source of a tier, on the job page and in the list filter: the
# caller's --tier, the primary's vote, the floor of a job no source is sure about, or no deciding
# vote at all (shadow mode, no classifier)
TIER_SOURCE_LABELS = {
    "caller": "caller",
    "classifier": "vote",
    "needs_triage": "triage",
    "default": "fallback",
}
TIER_PENDING_LABEL = "awaiting the vote"
LIMIT_STALE_AFTER_S = 6 * 3600
USAGE_MESSAGE_MAX_CHARS = 300  # the flash after a limits refresh, carried in the query
HEALTH_SEVERITY = health.SEVERITY
CLASSIFIER_SEGMENT_KINDS = {
    "timeout": "danger",
    "unavailable": "warn",
    "ok": "ok",
}


def _pool_display(pool: dict) -> dict:
    """Attach presentation levels without changing the gateway snapshot."""
    levels = ("muted", "ok", "warn", "danger")
    stale = (pool.get("usage") or {}).get("stale")
    worst = "danger" if pool.get("block") else "warn" if stale else "muted"
    windows = []
    for window in pool["windows"]:
        used = window.get("used")
        if pool.get("block") or window.get("blocked") or (used is not None and used >= 1):
            level = "danger"
        elif (
            (used is not None and used >= 0.9)
            or (window.get("forecast") or 0) > 1
            or (window.get("age_s") or 0) > LIMIT_STALE_AFTER_S
            or stale
        ):
            level = "warn"
        else:
            level = "muted" if used is None else "ok"
        windows.append(window | {"level": level})
        worst = max(worst, level, key=levels.index)
    return pool | {"windows": windows, "level": worst}


def _health_summary(checks: list[HealthCheck] | None) -> dict | None:
    if checks is None:
        return None
    problems = sorted(
        (check for check in checks if check.status != "ok"),
        key=lambda check: (
            -HEALTH_SEVERITY[check.status],
            check.since is None,
            check.since.timestamp() if check.since is not None else 0,
        ),
    )
    status = health.overall(checks)
    return {
        "status": status,
        "fail": sum(check.status == "fail" for check in checks),
        "warn": sum(check.status == "warn" for check in checks),
        "problems": problems,
    }


def _classifier_segment_kind(error: str) -> str:
    if error.startswith("http_"):
        return "info"
    return CLASSIFIER_SEGMENT_KINDS.get(error, "muted")


def _countdown(moment: str, now: datetime) -> str:
    seconds = (datetime.fromisoformat(moment) - now).total_seconds()
    return "now" if seconds <= 0 else f"in {format_age(seconds)}"


def _resets_soon(moment: str, now: datetime) -> bool:
    return 0 < (datetime.fromisoformat(moment) - now).total_seconds() <= 3600


def _prompt_preview(prompt: str) -> str:
    preview = " ".join(prompt.split())
    return f"{preview[:119].rstrip()}…" if len(preview) > 120 else preview


def tier_origin(job: Job) -> str:
    """Where the tier of the job came from, as the job page names it."""
    if job.tier_pending:
        return TIER_PENDING_LABEL
    return TIER_SOURCE_LABELS.get(job.tier_source, job.tier_source)


TEMPLATES.env.filters["countdown"] = _countdown
TEMPLATES.env.filters["resets_soon"] = _resets_soon
TEMPLATES.env.filters["prompt_preview"] = _prompt_preview


def job_totals(job: Job, attempts: list[Attempt]) -> dict:
    """Totals over attempts; a field stays None when no attempt has a value for it."""
    durations = [attempt.duration_s for attempt in attempts if attempt.duration_s is not None]
    duration_s: float | None
    if job.finished_at is not None:
        duration_s = (job.finished_at - job.created_at).total_seconds()
    elif durations:
        duration_s = sum(durations)
    else:
        duration_s = None
    return {
        "tokens_in": _sum_field(attempts, "tokens_in"),
        "tokens_out": _sum_field(attempts, "tokens_out"),
        "cost_usd": _sum_field(attempts, "cost_usd"),
        "duration_s": duration_s,
        "attempts": len(attempts),
    }


def _sum_field(attempts: list[Attempt], name: str) -> int | float | None:
    values = [getattr(attempt, name) for attempt in attempts]
    values = [value for value in values if value is not None]
    return sum(values) if values else None


def _field(form: FormData, name: str) -> str:
    value = form.get(name)
    return value if isinstance(value, str) else ""


def web_router(deps: Gateway) -> APIRouter:
    router = APIRouter()
    local = partial(format_local, tz=deps.tz)
    secure_cookie = False

    def session_id(request: Request) -> str | None:
        sid = request.cookies.get("ar_session")
        return sid if deps.panel.valid(sid) else None

    def login_redirect() -> RedirectResponse:
        return RedirectResponse("/login", status_code=303)

    def awaiting_count() -> int | None:
        if deps.dispatcher is None:
            return None
        return len(deps.dispatcher.jobs.list("awaiting_approval", 100))

    def page_health() -> list[HealthCheck] | None:
        checks = deps.last_health
        if checks is not None:
            return checks
        try:
            return api.collect_health(deps)
        except Exception:  # a page must render even when the store does not answer
            return None

    def classifier_context(health_checks: list[HealthCheck] | None, now: datetime) -> dict:
        matched, compared = (0, 0) if deps.jobs is None else deps.jobs.classifier_agreement()
        found = max(
            (check for check in health_checks or [] if check.id.startswith("classifier:")),
            key=lambda check: HEALTH_SEVERITY[check.status],
            default=None,
        )
        details = {} if found is None else found.details
        votes = details.get("votes", 0)
        errors = details.get("errors", 0)
        error_kinds = details.get("error_kinds", {})
        counts = [*error_kinds.items(), ("ok", votes - errors)]
        segments = []
        start = 0.0
        for error, count in counts:
            width = 100 * count / votes if votes else 0.0
            segments.append(
                {
                    "kind": _classifier_segment_kind(error),
                    "start": f"{start:.2f}",
                    "width": f"{width:.2f}",
                }
            )
            start += width
        return {
            "matched": matched,
            "compared": compared,
            "percent": round(100 * matched / compared) if compared else 0,
            "model": None if found is None else details.get("model"),
            "votes": votes,
            "errors": errors,
            "error_kinds": error_kinds,
            "last_ok": None if found is None else found.last_ok,
            "status": None if found is None else found.status,
            "window": f"{deps.config.health.window_h:g} h",
            "ok": votes - errors,
            "error_percent": f"{100 * errors / votes:.1f}" if votes else "0.0",
            "failed_percent": round(100 * errors / votes) if votes else 0,
            "last_ok_age": (
                None
                if found is None or found.last_ok is None
                else format_age((now - found.last_ok).total_seconds())
            ),
            "segments": segments,
            "legend": ", ".join(f"{error} {count}" for error, count in error_kinds.items()),
        }

    def render_page(
        request: Request,
        template: str,
        context: dict,
        *,
        sid: str | None,
        nav: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        context = dict(context)
        if sid is not None:
            context["csrf"] = deps.panel.csrf_for(sid)
            context["nav"] = nav
        if nav is not None:
            count = awaiting_count()
            context["awaiting_count"] = count
            context["awaiting_display"] = (
                None if count is None else "99+" if count > 99 else str(count)
            )
        if sid is not None and nav is not None:
            if "health" not in context:
                context["health"] = _health_summary(page_health())
            context["drain"] = deps.drain_state()
            context.setdefault("now", deps.clock.now())
            context.setdefault("local", local)
        return TEMPLATES.TemplateResponse(request, template, context, status_code=status_code)

    def message_page(
        request: Request,
        sid: str | None,
        message: str,
        href: str,
        link_text: str,
        *,
        status_code: int = 200,
    ) -> HTMLResponse:
        nav = None
        if sid is not None:
            nav = "jobs" if href.startswith("/jobs") else "limits"
        return render_page(
            request,
            "message.html",
            {
                "title": "Notice",
                "message": message,
                "link_href": href,
                "link_text": link_text,
            },
            sid=sid,
            nav=nav,
            status_code=status_code,
        )

    def csrf_failed(request: Request, sid: str) -> HTMLResponse:
        return message_page(
            request, sid, "invalid CSRF token", "/", "Back to the dashboard", status_code=403
        )

    def utc_offset_minutes() -> int:
        """The dashboard time zone offset now, for the calibration preview in the browser."""
        offset = deps.clock.now().astimezone(deps.tz).utcoffset()
        return 0 if offset is None else int(offset.total_seconds() // 60)

    def calibration_page(
        request: Request,
        sid: str,
        *,
        error: str | None = None,
        errors: dict[str, str] | None = None,
        values: dict[str, str] | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        return render_page(
            request,
            "calibrate.html",
            {
                "title": "Manual calibration",
                "pools": deps.config.pools,
                "error": error,
                "errors": errors or {},
                "values": values or {},
                "utc_offset_minutes": utc_offset_minutes(),
            },
            sid=sid,
            nav="calibrate",
            status_code=status_code,
        )

    @router.get("/login")
    def get_login(request: Request) -> Response:
        if session_id(request) is not None:
            return RedirectResponse("/", status_code=303)
        return TEMPLATES.TemplateResponse(request, "login.html", {"title": "Log in", "error": None})

    @router.post("/login")
    async def post_login(request: Request) -> Response:
        form = await request.form()
        given = _field(form, "token").encode("utf-8")
        expected = deps.tokens.admin.encode("utf-8")
        if not given or not hmac.compare_digest(given, expected):
            return TEMPLATES.TemplateResponse(
                request,
                "login.html",
                {"title": "Log in", "error": "admin token not accepted"},
                status_code=401,
            )
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            "ar_session",
            deps.panel.issue(),
            httponly=True,
            samesite="strict",
            path="/",
            secure=secure_cookie,
            max_age=deps.config.panel_session_days * 86400,
        )
        return response

    @router.post("/theme")
    async def post_theme(request: Request) -> Response:
        sid = session_id(request)
        form = await request.form()
        if sid is not None:
            if not deps.panel.csrf_ok(sid, _field(form, "csrf")):
                return csrf_failed(request, sid)
        else:
            origin = request.headers.get("origin")
            source = origin if origin is not None else request.headers.get("referer", "")
            try:
                ref = urlsplit(source)
            except ValueError:
                return PlainTextResponse("invalid origin", status_code=403)
            # A TLS proxy may forward the request over HTTP while preserving Host.
            if (
                ref.scheme not in ("http", "https")
                or ref.netloc.lower() != request.url.netloc.lower()
                or not ref.hostname
                or ref.username is not None
                or not source.isprintable()
                or " " in source
                or "\\" in source
                or (origin is not None and source.lower() != f"{ref.scheme}://{ref.netloc.lower()}")
            ):
                return PlainTextResponse("invalid origin", status_code=403)

        theme = _field(form, "theme")
        if theme not in ("light", "system", "dark"):
            return PlainTextResponse("invalid theme", status_code=400)
        path = _field(form, "return_to")
        decoded = unquote(path)
        if (
            not path.startswith("/")
            or decoded.startswith("//")
            or "\\" in decoded
            or not decoded.isprintable()
        ):
            path = "/"
        response = RedirectResponse(path, status_code=303)
        if theme == "system":
            response.delete_cookie("ar_theme", httponly=True, samesite="lax", secure=secure_cookie)
        else:
            response.set_cookie(
                "ar_theme",
                theme,
                max_age=31536000,
                httponly=True,
                samesite="lax",
                secure=secure_cookie,
            )
        return response

    @router.post("/logout")
    async def post_logout(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        form = await request.form()
        if not deps.panel.csrf_ok(sid, _field(form, "csrf")):
            return csrf_failed(request, sid)
        deps.panel.logout()
        response = login_redirect()
        response.delete_cookie("ar_session", path="/", httponly=True, samesite="strict")
        return response

    def job_filters(request: Request) -> dict[str, str]:
        """Filters from the query string; unknown or malformed values are dropped, not errors."""
        params = request.query_params
        filters: dict[str, str] = {}
        status = params.get("status", "")
        if status in STATUSES:
            filters["status"] = status
        route = params.get("route", "")
        if any(item.id == route for item in deps.config.routes):
            filters["route"] = route
        tier_source = params.get("tier_source", "")
        if tier_source in TIER_SOURCE_LABELS:
            filters["tier_source"] = tier_source
        caller = params.get("caller", "").strip()
        if 0 < len(caller) <= JOB_FILTER_MAX_CHARS:
            filters["caller"] = caller
        project = params.get("project", "").strip()
        if 0 < len(project) <= JOB_FILTER_MAX_CHARS:
            filters["project"] = project
        q = params.get("q", "").strip()
        if 0 < len(q) <= JOB_FILTER_MAX_CHARS:
            filters["q"] = q
        sort = params.get("sort", "")
        if sort in JOB_SORTS and sort != JOB_SORTS[0]:
            filters["sort"] = sort
        return filters

    def job_page_number(request: Request) -> int:
        raw = request.query_params.get("page", "")
        # a length check first: int() refuses strings of thousands of digits
        return int(raw) if raw.isdecimal() and len(raw) <= 6 and int(raw) > 0 else 1

    def job_list_query(filters: dict[str, str], page: int) -> str:
        params = {**filters, "page": str(page)} if page > 1 else filters
        return urlencode(params)

    def job_list_href(filters: dict[str, str], page: int) -> str:
        query = job_list_query(filters, page)
        return "/jobs" + ("?" + query if query else "")

    def job_list(request: Request) -> dict | None:
        if deps.dispatcher is None:
            return None
        filters = job_filters(request)
        search = {
            "status": filters.get("status"),
            "route": filters.get("route"),
            "tier_source": filters.get("tier_source"),
            "caller": filters.get("caller"),
            "project": filters.get("project"),
            "q": filters.get("q"),
            "sort": filters.get("sort", JOB_SORTS[0]),
            "limit": JOBS_PAGE_SIZE,
        }
        page = job_page_number(request)
        found, total = deps.dispatcher.jobs.search(**search, offset=(page - 1) * JOBS_PAGE_SIZE)
        pages = max(1, -(-total // JOBS_PAGE_SIZE))
        if page > pages:
            page = pages
            found, total = deps.dispatcher.jobs.search(**search, offset=(page - 1) * JOBS_PAGE_SIZE)
        if "sort" not in filters:
            # jobs waiting for a human come first within the page, as on the home page
            found = sorted(found, key=lambda job: job.status != "awaiting_approval")

        def page_href(number: int) -> str:
            return job_list_href(filters, number)

        return {
            "jobs": found,
            "total": total,
            "page": page,
            "pages": pages,
            "first": (page - 1) * JOBS_PAGE_SIZE + 1 if found else 0,
            "last": (page - 1) * JOBS_PAGE_SIZE + len(found),
            "prev_href": page_href(page - 1) if page > 1 else None,
            "next_href": page_href(page + 1) if page < pages else None,
            "back_query": job_list_query(filters, page),
            "filters": filters,
        }

    def jobs_page(
        request: Request,
        sid: str,
        listing: dict | None,
        *,
        fragment: bool = False,
    ) -> HTMLResponse:
        now = deps.clock.now()
        health_checks = page_health()
        classifier = None
        if deps.config.classifier.kind != "none":
            classifier = classifier_context(health_checks, now)
        context = {
            "title": "Jobs",
            "jobs": [] if listing is None else listing["jobs"],
            "listing": listing,
            "filters": {} if listing is None else listing["filters"],
            "tasks_disabled": listing is None,
            "classifier": classifier,
            "health": _health_summary(health_checks),
            "now": now,
            "statuses": STATUSES,
            "routes": [item.id for item in deps.config.routes],
            "tier_sources": list(TIER_SOURCE_LABELS.items()),
            "callers": sorted(deps.config.callers),
            "sorts": JOB_SORTS,
            "sort_labels": JOB_SORT_LABELS,
            "status_kind": STATUS_KIND,
            "status_labels": STATUS_LABELS,
            "local": local,
        }
        template = "_jobs.html" if fragment else "jobs.html"
        return render_page(request, template, context, sid=sid, nav=None if fragment else "jobs")

    def approval_items() -> list[dict]:
        if deps.dispatcher is None:
            return []
        found = deps.dispatcher.jobs.list("awaiting_approval", 100)
        now = deps.clock.now()
        items = []
        for job in found:
            route = next(
                (item for item in deps.config.routes if item.id == job.approval_route), None
            )
            pool = (
                next((item for item in deps.config.pools if item.id == route.pool), None)
                if route is not None
                else None
            )
            remaining = (
                (job.approval_deadline - now).total_seconds()
                if job.approval_deadline is not None
                else 0.0
            )
            prompt = job.request.prompt
            items.append(
                {
                    "job": job,
                    "pool_title": pool.title if pool is not None else None,
                    "prompt": prompt[:200],
                    "prompt_truncated": len(prompt) > 200,
                    "expired": remaining <= 0,
                    "countdown": "expired" if remaining <= 0 else f"in {format_age(remaining)}",
                }
            )
        return items

    def usage_refresh_pools() -> set[str]:
        """Pools whose card offers a refresh: a source is built and the mode is not manual."""
        reader = deps.usage_reader
        if reader is None:
            return set()
        return {
            pool.id
            for pool in deps.config.pools
            if reader.state(pool.id) is not None and deps.config.usage_mode(pool.id) != "manual"
        }

    def usage_warnings(snapshot: dict) -> dict[str, list[str]]:
        configured = {pool.id: pool for pool in deps.config.pools}
        warnings = {}
        for pool in snapshot["pools"]:
            info = pool.get("usage")
            settings = configured.get(pool["id"])
            if info is None or settings is None or info["mode"] == "manual":
                continue
            messages = usage_drift_warnings(
                info["source"],
                info.get("missing_fields", []),
                info.get("format_changed", False),
                settings.usage.windows,
            )
            if messages:
                warnings[pool["id"]] = messages
        return warnings

    def spend_chart(pool, chart_id: str, title: str, starts: list[datetime], end: datetime) -> dict:
        rows = deps.jobs.spend_buckets(pool.id, starts, end)
        by_start = {row.start: row for row in rows}
        buckets = []
        values = []
        for start in starts:
            row = by_start.get(start)
            value = 0.0 if row is None else row.cost_usd if pool.unit == "usd" else row.tokens
            values.append(value)
            displayed = f"{value:.2f} USD" if pool.unit == "usd" else f"{int(value)} tokens"
            label = (
                local(start) if chart_id == "day" else start.astimezone(deps.tz).strftime("%d.%m")
            )
            buckets.append(
                {
                    "label": label,
                    "iso": start.isoformat(),
                    "value": displayed,
                    "estimated": row is not None and row.estimated,
                }
            )
        slot = 600 / len(starts)
        peak = max(values, default=0)
        bars = []
        for index, value in enumerate(values):
            if value <= 0:
                continue
            height = 100 * value / peak
            bars.append(
                {
                    "x": f"{index * slot + 1:.2f}",
                    "y": f"{110 - height:.2f}",
                    "width": f"{slot - 2:.2f}",
                    "height": f"{height:.2f}",
                }
            )
        total = f"{sum(values):.2f} USD" if pool.unit == "usd" else f"{int(sum(values))} tokens"
        estimated = any(row.estimated for row in rows)
        return {
            "id": chart_id,
            "title": title,
            "aria_label": f"{pool.title}, {title}: {total}{', estimated' if estimated else ''}",
            "total": total,
            "estimated": estimated,
            "buckets": buckets,
            "bars": bars,
            "has_data": bool(rows),
        }

    def spend_charts(now: datetime) -> dict[str, list[dict] | None]:
        if deps.jobs is None:
            return {}
        result = {}
        day_starts = [now - timedelta(hours=24 - index) for index in range(24)]
        local_now = now.astimezone(deps.tz)
        today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_starts = [today - timedelta(days=6 - index) for index in range(7)]
        for pool in deps.config.pools:
            charts = [
                spend_chart(pool, "day", "Last 24 hours", day_starts, now),
                spend_chart(pool, "week", "Last 7 days", week_starts, now),
            ]
            result[pool.id] = charts if any(chart["has_data"] for chart in charts) else None
        return result

    def limits_context(request: Request, snapshot: dict) -> dict:
        now = deps.clock.now()
        return {
            "pools": [_pool_display(pool) for pool in snapshot["pools"]],
            "local": local,
            "now": now,
            "stale_after_s": LIMIT_STALE_AFTER_S,
            "recorded_pool": recorded_pool(request),
            "usage_refresh": usage_refresh_pools(),
            "usage_warnings": usage_warnings(snapshot),
            "spend_charts": spend_charts(now),
        }

    def advice_context() -> dict:
        decisions_by_tier = deps.advise_tiers(TIERS)
        decisions = [
            decision_json(tier, decisions_by_tier[tier]) | {"title": TIER_TITLES[tier]}
            for tier in TIERS
        ]
        return {"decisions": decisions}

    def routes_context() -> dict:
        """Per-route scorecard over the last 30 days; None without a job store."""
        if deps.jobs is None:
            return {"routes_report": None}
        if not hasattr(deps.jobs, "route_samples_since"):
            return {"routes_report": None, "routes_unavailable": True}
        since = deps.clock.now() - timedelta(days=30)
        jobs, attempts = deps.jobs.route_samples_since(since)
        quality = {route.id: route.quality for route in deps.config.routes}
        return {"routes_report": route_report.build(jobs, attempts, quality)}

    def recorded_pool(request: Request) -> str | None:
        """The pool of the recorded pair in the query, or None unless the pair is configured."""
        pool_id = request.query_params.get("recorded_pool")
        window_id = request.query_params.get("recorded_window")
        pool = next((item for item in deps.config.pools if item.id == pool_id), None)
        if pool is None or not any(window.id == window_id for window in pool.windows):
            return None
        return pool.id

    def recorded_line(request: Request, snapshot: dict) -> str | None:
        """The confirmation line for a just-recorded pair, or None when the params are absent."""
        pool_id = request.query_params.get("recorded_pool")
        window_id = request.query_params.get("recorded_window")
        if not pool_id or not window_id:
            return None
        pool = next((item for item in deps.config.pools if item.id == pool_id), None)
        if pool is None or not any(window.id == window_id for window in pool.windows):
            return None
        found = next(
            (
                window
                for item in snapshot["pools"]
                if item["id"] == pool_id
                for window in item["windows"]
                if window["id"] == window_id
            ),
            None,
        )
        if found is None or found.get("used") is None:
            return None
        line = f"Recorded {pool.title} / {window_id}: used {found['used'] * 100:.0f}%"
        resets_at = found.get("resets_at")
        if resets_at:
            line += f", reset {local(resets_at)}"
        return line

    def usage_message(request: Request) -> str | None:
        """The flash line after POST /limits/refresh; the redirect carries it in the query."""
        message = request.query_params.get("usage_message", "").strip()
        return message[:USAGE_MESSAGE_MAX_CHARS] or None

    @router.get("/")
    def get_index(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        snapshot = deps.snapshot_view()
        context = {
            "title": "Limits",
            "recorded": recorded_line(request, snapshot),
            "usage_message": usage_message(request),
            "approvals": approval_items(),
        } | limits_context(request, snapshot)
        return render_page(request, "index.html", context, sid=sid, nav="limits")

    @router.get("/fragments/approvals")
    def get_approvals_fragment(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        return render_page(request, "_approvals.html", {"approvals": approval_items()}, sid=sid)

    @router.get("/fragments/limits")
    def get_limits(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        snapshot = deps.snapshot_view()
        return render_page(request, "_limits.html", limits_context(request, snapshot), sid=sid)

    @router.get("/fragments/advice")
    def get_advice(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        return render_page(request, "_advice.html", advice_context(), sid=sid)

    @router.get("/fragments/routes")
    def get_routes(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        return render_page(request, "_routes.html", routes_context(), sid=sid)

    @router.get("/jobs")
    def get_jobs(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        return jobs_page(request, sid, job_list(request))

    submit_error_fields = {
        "bad_prompt": "prompt",
        "bad_mode": "mode",
        "bad_tier": "tier",
        "bad_timeout": "timeout_s",
        "cwd_not_allowed": "cwd",
        "not_a_git_repo": "cwd",
        "git_unavailable": "cwd",
    }

    def submit_page(
        request: Request,
        sid: str,
        *,
        error: str | None = None,
        errors: dict[str, str] | None = None,
        values: dict[str, str | list[str]] | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        return render_page(
            request,
            "submit.html",
            {
                "title": "New job",
                "error": error,
                "errors": errors or {},
                "values": values or {"mode": "read"},
                "modes": MODES,
                "tiers": TIERS,
                "timeout_min_s": TIMEOUT_MIN_S,
                "timeout_max_s": TIMEOUT_MAX_S,
            },
            sid=sid,
            nav="jobs",
            status_code=status_code,
        )

    @router.get("/jobs/new")
    def get_job_submit(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        if deps.dispatcher is None:
            return jobs_page(request, sid, None)
        return submit_page(request, sid)

    @router.post("/jobs/new")
    async def post_job_submit(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        form = await request.form()
        if not deps.panel.csrf_ok(sid, _field(form, "csrf")):
            return csrf_failed(request, sid)
        values = {
            name: _field(form, name) for name in ("cwd", "mode", "tier", "prompt", "timeout_s")
        }
        # the form has no such field; a crafted post gets the API's rejection, not a silent drop
        exclude_pools = [
            value for value in form.getlist("exclude_pools") if isinstance(value, str) and value
        ]
        raw_timeout = values["timeout_s"]
        try:
            timeout_s = int(raw_timeout) if raw_timeout else None
        except ValueError:
            timeout_s = raw_timeout
        try:
            job = api.submit_job(
                deps,
                api.JobBody(
                    prompt=values["prompt"],
                    cwd=values["cwd"],
                    mode=values["mode"],
                    tier=values["tier"] or None,
                    timeout_s=timeout_s,
                    exclude_pools=exclude_pools,
                ),
            )
        except api.ApiError as exc:
            field = submit_error_fields.get(exc.code)
            return submit_page(
                request,
                sid,
                error="check the job field values" if field else exc.message,
                errors={field: exc.message} if field else {},
                values=values,
                status_code=exc.status,
            )
        return RedirectResponse(f"/jobs/{job.id}", status_code=303)

    @router.get("/fragments/jobs")
    def get_jobs_fragment(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        return jobs_page(request, sid, job_list(request), fragment=True)

    def job_context(request: Request, job: Job, attempts: list[Attempt]) -> dict:
        prompt_chars = job.prompt_chars if job.prompt_chars is not None else len(job.request.prompt)
        live = None
        if job.status == "running":
            found = deps.dispatcher.progress(job.id)
            live = None if found is None else found.get("attempt")
        return {
            "title": f"Job {job.id}",
            "job": job,
            "tier_origin": tier_origin(job),
            "back_href": job_list_href(job_filters(request), job_page_number(request)),
            "prompt": job.request.prompt[:2000],
            "prompt_truncated": prompt_chars > 2000,
            "prompt_chars": prompt_chars,
            "attempts": attempts,
            "live": live,
            "totals": job_totals(job, attempts),
            "status_kind": STATUS_KIND,
            "status_labels": STATUS_LABELS,
            "caller": job.request.caller,
            "last_rating": deps.dispatcher.jobs.last_rating(job.id),
            "task_profile": deps.dispatcher.jobs.task_profile(
                job.id,
                domain_confidence_floor=deps.config.task_profile.domain_confidence_floor,
            ),
            "local": local,
            "terminal": job.status in TERMINAL,
        }

    @router.get("/jobs/{job_id}")
    def get_job(request: Request, job_id: str) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        if deps.dispatcher is None:
            return jobs_page(request, sid, None)
        job = deps.dispatcher.jobs.get(job_id)
        if job is None:
            return render_page(
                request,
                "message.html",
                {
                    "title": "Job not found",
                    "message": f"job not found: {job_id}",
                    "link_href": "/jobs",
                    "link_text": "Back to jobs",
                },
                sid=sid,
                nav="jobs",
                status_code=404,
            )
        context = job_context(request, job, deps.dispatcher.jobs.attempts(job_id))
        return render_page(request, "job.html", context, sid=sid, nav="jobs")

    @router.get("/fragments/jobs/{job_id}")
    def get_job_fragment(request: Request, job_id: str) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        if deps.dispatcher is None:
            return jobs_page(request, sid, None)
        job = deps.dispatcher.jobs.get(job_id)
        if job is None:
            return PlainTextResponse("job not found", status_code=404)
        context = job_context(request, job, deps.dispatcher.jobs.attempts(job_id))
        return render_page(request, "_job.html", context, sid=sid)

    CONFIRM_ACTIONS = {
        "deny": {
            "title": "Deny the route",
            "heading": "Deny this route?",
            "text": "the route is excluded and the job goes back to the queue",
            "button": "Deny",
        },
        "cancel": {
            "title": "Cancel the job",
            "heading": "Cancel this job?",
            "text": "the job stops and is marked as cancelled",
            "button": "Cancel",
        },
    }

    def get_job_confirmation(request: Request, job_id: str, action: str) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        if deps.dispatcher is None:
            return PlainTextResponse(
                "jobs are disabled: the job dispatcher is not running", status_code=503
            )
        job = deps.dispatcher.jobs.get(job_id)
        if job is None:
            return PlainTextResponse("job not found", status_code=404)
        context = {"action": action, "job": job} | CONFIRM_ACTIONS[action]
        return render_page(request, "confirm_action.html", context, sid=sid, nav="jobs")

    @router.get("/jobs/{job_id}/deny")
    def get_job_deny(request: Request, job_id: str) -> Response:
        return get_job_confirmation(request, job_id, "deny")

    @router.get("/jobs/{job_id}/cancel")
    def get_job_cancel(request: Request, job_id: str) -> Response:
        return get_job_confirmation(request, job_id, "cancel")

    async def post_job_action(request: Request, job_id: str, action: str) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        form = await request.form()
        if not deps.panel.csrf_ok(sid, _field(form, "csrf")):
            return csrf_failed(request, sid)
        if deps.dispatcher is None:
            return PlainTextResponse(
                "jobs are disabled: the job dispatcher is not running", status_code=503
            )
        try:
            getattr(deps.dispatcher, action)(job_id)
        except KeyError:
            return message_page(
                request, sid, "job not found", f"/jobs/{job_id}", "Back to the job", status_code=404
            )
        except api.WrongState as exc:
            return message_page(
                request, sid, str(exc), f"/jobs/{job_id}", "Back to the job", status_code=409
            )
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @router.post("/jobs/{job_id}/approve")
    async def post_job_approve(request: Request, job_id: str) -> Response:
        return await post_job_action(request, job_id, "approve")

    @router.post("/jobs/{job_id}/deny")
    async def post_job_deny(request: Request, job_id: str) -> Response:
        return await post_job_action(request, job_id, "deny")

    @router.post("/jobs/{job_id}/cancel")
    async def post_job_cancel(request: Request, job_id: str) -> Response:
        return await post_job_action(request, job_id, "cancel")

    @router.post("/jobs/{job_id}/rate")
    async def post_job_rate(request: Request, job_id: str) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        form = await request.form()
        if not deps.panel.csrf_ok(sid, _field(form, "csrf")):
            return csrf_failed(request, sid)
        if deps.dispatcher is None:
            return PlainTextResponse(
                "jobs are disabled: the job dispatcher is not running", status_code=503
            )
        try:
            api.rate(
                deps,
                job_id,
                api.RatingBody(
                    value=_field(form, "value"),
                    should_tier=_field(form, "should_tier") or None,
                    by="dashboard",
                ),
            )
        except api.ApiError as exc:
            return message_page(
                request,
                sid,
                exc.message,
                f"/jobs/{job_id}",
                "Back to the job",
                status_code=exc.status,
            )
        except ValidationError:
            return message_page(
                request,
                sid,
                "check the rating values",
                f"/jobs/{job_id}",
                "Back to the job",
                status_code=422,
            )
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    @router.post("/pools/{pool_id}/unblock")
    async def post_pool_unblock(request: Request, pool_id: str) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        form = await request.form()
        if not deps.panel.csrf_ok(sid, _field(form, "csrf")):
            return csrf_failed(request, sid)
        if deps.dispatcher is None:
            return PlainTextResponse(
                "jobs are disabled: the job dispatcher is not running", status_code=503
            )
        if deps.pool(pool_id) is None:
            return PlainTextResponse("pool not found", status_code=404)
        deps.dispatcher.unblock(pool_id)
        return RedirectResponse("/", status_code=303)

    @router.post("/limits/refresh")
    async def post_limits_refresh(request: Request) -> Response:
        """Reads the usage sources now: one pool from the form field, or all of them."""
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        form = await request.form()
        if not deps.panel.csrf_ok(sid, _field(form, "csrf")):
            return csrf_failed(request, sid)
        reader = deps.usage_reader
        if reader is None:
            return message_page(
                request, sid, "usage sources are not available", "/", "Back to the dashboard"
            )
        pool = _field(form, "pool") or None
        try:
            result = reader.refresh(pool)
        except UnknownPoolError:
            return PlainTextResponse("pool not found", status_code=404)
        parts = [f"Read: {item.pool} ({', '.join(item.windows)})" for item in result.read]
        parts += [f"Failed: {item.pool} — {item.reason}" for item in result.failed]
        parts += [f"Skipped: {item.pool} — {item.reason}" for item in result.skipped]
        anchor = f"#limit-{pool}" if pool is not None else "#limits"
        query = urlencode({"usage_message": "; ".join(parts)}) if parts else ""
        return RedirectResponse(f"/{'?' + query if query else ''}{anchor}", status_code=303)

    def settings_context() -> dict:
        pools = []
        for pool in deps.config.pools:
            usage = None
            if pool.usage.source is not None or pool.usage.mode is not None:
                usage = {
                    "source": pool.usage.source,
                    "mode": deps.config.usage_mode(pool.id),
                    "api_key_env": pool.usage.api_key_env,
                }
            pools.append(
                {
                    "id": pool.id,
                    "title": pool.title,
                    # a local pool has no unit: its configured value is only a filler
                    "unit": None if pool.kind == "local" else pool.unit,
                    "usage": usage,
                    "windows": [
                        {
                            "id": window.id,
                            "kind": window.kind,
                            "role": window.role,
                            "duration": str(window.duration),
                        }
                        for window in pool.windows
                    ],
                }
            )
        routes = [
            {
                "id": route.id,
                "kind": route.kind,
                "pool": route.pool,
                "backend": route.backend if route.kind == "harness" else route.upstream,
                "model": route.model,
                "tiers": [tier for tier in TIERS if tier in route.tiers],
                "modes": [mode for mode in ("read", "write") if mode in route.modes],
                "enabled": route.enabled,
            }
            for route in deps.config.routes
        ]
        return {
            "title": "Settings",
            "pools": pools,
            "routes": routes,
            "callers": [
                {"name": name, "pool": pool} for name, pool in sorted(deps.config.callers.items())
            ],
        }

    @router.get("/settings")
    def get_settings(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        return render_page(request, "settings.html", settings_context(), sid=sid, nav="settings")

    @router.get("/fragments/doctor")
    def get_doctor(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        findings = doctor_findings(deps.config)
        return render_page(request, "_doctor.html", {"findings": findings}, sid=sid)

    @router.get("/calibrate")
    def get_calibration(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        return calibration_page(request, sid)

    @router.post("/calibrate")
    async def post_calibration(request: Request) -> Response:
        sid = session_id(request)
        if sid is None:
            return login_redirect()
        form = await request.form()
        if not deps.panel.csrf_ok(sid, _field(form, "csrf")):
            return csrf_failed(request, sid)
        values = {
            name: _field(form, name)
            for name in ("target", "percent", "resets_date", "resets_time", "resets_in")
        }

        def invalid(
            message: str, field: str, *, status: int = 422, field_message: str | None = None
        ) -> HTMLResponse:
            return calibration_page(
                request,
                sid,
                error=message,
                errors={field: field_message or message},
                values=values,
                status_code=status,
            )

        target = values["target"]
        if not target:
            return invalid("choose a pool and window", "target")
        reset_date, reset_time = values["resets_date"], values["resets_time"]
        resets_in = values["resets_in"] or None
        if reset_time and not reset_date:
            return invalid("set the reset date", "resets_date")
        if reset_date and resets_in:
            return invalid("set either the reset date or reset in, not both", "resets_in")
        try:
            pool_index, window_index = (int(part) for part in target.split(":"))
            if pool_index < 0 or window_index < 0:
                raise ValueError
            pool = deps.config.pools[pool_index]
            window = pool.windows[window_index]
        except (ValueError, IndexError):
            return invalid("check the calibration field values", "target")
        bad_percent = {"field_message": "enter a number from 0 to 100"}
        try:
            percent = float(values["percent"])
        except ValueError:
            return invalid("check the calibration field values", "percent", **bad_percent)
        try:
            resets_at = parse_moment(f"{reset_date} {reset_time}", deps.tz) if reset_date else None
        except ValueError:
            return invalid("check the calibration field values", "resets_date")
        try:
            # every other field is already checked: a validation error here is the percent range
            body = api.ObservationBody(
                pool=pool.id,
                window=window.id,
                percent=percent,
                resets_at=resets_at,
                resets_in=resets_in,
            )
        except ValidationError:
            return invalid("check the calibration field values", "percent", **bad_percent)
        try:
            api.calibrate(deps, body)
        except api.ApiError as exc:
            if exc.code in {"unknown_pool", "unknown_window"}:
                field = "target"
            else:
                field = "resets_in" if resets_in else "resets_date"
            return invalid(exc.message, field, status=exc.status)
        query = urlencode({"recorded_pool": pool.id, "recorded_window": window.id})
        return RedirectResponse(f"/?{query}#limit-{pool.id}", status_code=303)

    return router
