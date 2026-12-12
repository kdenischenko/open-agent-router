"""Z.AI coding plan usage source: reads, failure reasons, registration and key secrecy.

`ok.json` is the success response printed in the vendor's documentation of the endpoint
(``docs/bigmodel-coding-plan-usage-quota.md`` of the ZCode repository). `credits.json` has
the shape of a live response of a plan metered in credits, with the figures replaced. The
other fixtures are synthetic: ``weekly.json`` adds the weekly pool in the documented shape,
and no live capture of an error envelope exists yet.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from agent_router import registry
from agent_router.collectors.zai_coding_plan_usage import (
    DEFAULT_API_KEY_ENV,
    SOURCE,
    USAGE_URL,
    ZaiCodingPlanUsage,
)
from agent_router.config_model import Pool, PoolUsage, Window
from agent_router.periods import Duration
from agent_router.usage import UsagePoint, observations

FIXTURES = Path(__file__).parent / "fixtures" / "zai_coding_plan_usage"

KEY = "fake-plan-key.id.secret-for-tests"
NOW = datetime(2026, 11, 21, 12, tzinfo=UTC)


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def responding(payload: bytes, status: int = 200, seen: list[httpx.Request] | None = None):
    """A MockTransport handler that answers every request the same way."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, content=payload, headers={"Content-Type": "application/json"})

    return handler


def raising(exc: Exception):
    """A MockTransport handler that fails every request with the given error."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


def build(handler, env: dict[str, str] | None = None) -> ZaiCodingPlanUsage:
    """A source whose every request goes through the handler; no network is involved."""
    client = httpx.Client(transport=httpx.MockTransport(handler))
    built = ZaiCodingPlanUsage({DEFAULT_API_KEY_ENV: KEY} if env is None else env, client=client)
    return built


def plan_pool() -> Pool:
    """A pool shaped like the template's coding plan pool, with both prompt pools mapped."""
    five = Window("5h", Duration(hours=5), "rolling", "guard", None, 1.0)
    week = Window("week", Duration(days=7), "fixed", "pace", None, 1.0)
    usage = PoolUsage(source="zai-coding-plan", windows={"five_hour": "5h", "weekly": "week"})
    return Pool(
        "zai-coding-plan",
        "Z.AI Coding Plan",
        "percent",
        (five, week),
        0.0,
        None,
        None,
        None,
        None,
        usage=usage,
    )


def epoch(milliseconds: int) -> datetime:
    return datetime.fromtimestamp(milliseconds / 1000, tz=UTC)


def test_ok_read_reports_every_pool() -> None:
    seen: list[httpx.Request] = []
    read = build(responding(fixture("ok.json"), seen=seen)).read()

    assert read.ok
    assert read.points == (
        UsagePoint("five_hour", 0.01, epoch(1778753640304), timedelta(hours=5)),
        UsagePoint("tool_calls", 0.0, epoch(1781345721976)),
    )
    assert str(seen[0].url) == USAGE_URL
    assert seen[0].method == "GET"


def test_key_is_sent_without_bearer_prefix() -> None:
    seen: list[httpx.Request] = []

    build(responding(fixture("ok.json"), seen=seen)).read()

    # the endpoint rejects a key with a Bearer prefix
    assert seen[0].headers["authorization"] == KEY
    assert "authorization" in seen[0].headers and "Bearer" not in seen[0].headers["authorization"]


def test_weekly_pool_is_read_and_observations_carry_the_source_name() -> None:
    read = build(responding(fixture("weekly.json"))).read()

    assert read.points == (
        UsagePoint("five_hour", 0.375, epoch(1795275000000), timedelta(hours=5)),
        UsagePoint("weekly", 0.62, epoch(1795867200000), timedelta(days=7)),
    )
    result = observations(plan_pool(), SOURCE, read, NOW)
    # the rolling window has no reset time of its own; the fixed one keeps the vendor's
    assert [(item.window, item.fraction, item.source) for item in result] == [
        ("5h", 0.375, "zai_coding_plan_usage"),
        ("week", 0.62, "zai_coding_plan_usage"),
    ]
    assert [item.resets_at for item in result] == [None, epoch(1795867200000)]


def test_credit_pools_are_read_like_token_pools() -> None:
    read = build(responding(fixture("credits.json"))).read()

    assert read.points == (
        UsagePoint("five_hour", 0.25, epoch(1795275000000), timedelta(hours=5)),
        UsagePoint("weekly", 0.12, epoch(1795867200000), timedelta(days=7)),
    )


def test_tool_calls_pool_is_ignored_unless_mapped() -> None:
    read = build(responding(fixture("ok.json"))).read()

    result = observations(plan_pool(), SOURCE, read, NOW)

    assert [item.window for item in result] == ["5h"]


def test_limit_without_reset_time_is_kept() -> None:
    payload = json.dumps(
        {
            "code": 200,
            "success": True,
            "data": {"limits": [{"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 4}]},
        }
    ).encode()

    read = build(responding(payload)).read()

    assert read.points == (UsagePoint("five_hour", 0.04, None, timedelta(hours=5)),)


@pytest.mark.parametrize(
    "limit",
    [
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5},
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": "12"},
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": True},
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 101},
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": -1},
        {
            "type": "TOKENS_LIMIT",
            "unit": 3,
            "number": 5,
            "percentage": 12,
            "nextResetTime": "tomorrow",
        },
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 12, "nextResetTime": 0},
        # numbers too large for a float or for the platform clock skip the pool only
        {
            "type": "TOKENS_LIMIT",
            "unit": 3,
            "number": 5,
            "percentage": 12,
            "nextResetTime": 10**400,
        },
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 12, "nextResetTime": 10**20},
        {
            "type": "TOKENS_LIMIT",
            "unit": 3,
            "number": 5,
            "percentage": 12,
            "nextResetTime": 253402300800000,
        },
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 10**400},
        {"type": "UNKNOWN_LIMIT", "unit": 3, "number": 5, "percentage": 12},
        {"type": "TIME_LIMIT", "unit": 3, "number": 5, "percentage": 12},
        {"type": "TOKENS_LIMIT", "unit": 5, "number": 1, "percentage": 12},
        "not a mapping",
    ],
)
def test_bad_or_unmapped_limit_is_skipped_others_kept(limit: object) -> None:
    good = {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 12}
    payload = json.dumps({"code": 200, "data": {"limits": [limit, good]}}).encode()

    read = build(responding(payload)).read()

    assert read.points == (UsagePoint("five_hour", 0.12, None, timedelta(hours=5)),)


@pytest.mark.parametrize(
    ("status", "payload", "reason"),
    [
        (401, b"{}", "unauthorized"),
        (403, b"{}", "forbidden"),
        (404, b"{}", "http_error"),
        (418, b"{}", "http_error"),
        (429, b"{}", "http_error"),
        (500, b"{}", "http_error"),
        (200, fixture("error_envelope.json"), "http_error"),
    ],
)
def test_http_failures_report_reason_codes(status: int, payload: bytes, reason: str) -> None:
    read = build(responding(payload, status=status)).read()

    assert read.reason == reason
    assert read.points == ()


def test_timeout_reports_reason() -> None:
    assert build(raising(httpx.ReadTimeout("too slow"))).read().reason == "timeout"


def test_transport_error_reports_unavailable() -> None:
    assert build(raising(httpx.ConnectError("connection closed"))).read().reason == "unavailable"


def test_invalid_url_reports_unavailable() -> None:
    # httpx.InvalidURL is not an httpx.HTTPError, so it needs its own branch
    assert build(raising(httpx.InvalidURL("bad url"))).read().reason == "unavailable"


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"",
        b"{}",
        b"[]",
        b'{"code": 200, "data": {}}',
        b'{"code": 200, "data": {"limits": []}}',
        b'{"code": 200, "data": {"limits": [{}]}}',
        fixture("malformed.json"),
    ],
)
def test_malformed_body_reports_reason(payload: bytes) -> None:
    assert build(responding(payload)).read().reason == "malformed_response"


def test_malformed_body_logs_only_its_redacted_shape(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        build(responding(b'{"data": "sentinel-not-json-476385"}')).read()

    # the logged shape keeps field names and value types, never the values
    assert "sentinel-not-json-476385" not in caplog.text


@pytest.mark.parametrize("env", [{}, {DEFAULT_API_KEY_ENV: ""}])
def test_missing_or_empty_key_needs_no_request(env: dict[str, str]) -> None:
    seen: list[httpx.Request] = []

    read = build(responding(fixture("ok.json"), seen=seen), env=env).read()

    assert read.reason == "missing_api_key"
    assert seen == []


def test_key_comes_from_the_configured_variable() -> None:
    seen: list[httpx.Request] = []
    client = httpx.Client(transport=httpx.MockTransport(responding(fixture("ok.json"), seen=seen)))

    read = ZaiCodingPlanUsage({"MY_PLAN_KEY": KEY}, "MY_PLAN_KEY", client=client).read()

    assert read.ok
    assert seen[0].headers["authorization"] == KEY


def test_key_never_appears_in_reasons_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG):
        reads = [
            build(responding(b"not json")).read(),
            build(responding(b"{}", status=401)).read(),
            build(raising(httpx.ConnectError(f"refused {KEY}"))).read(),
        ]

    assert [read.reason for read in reads] == ["malformed_response", "unauthorized", "unavailable"]
    assert KEY not in caplog.text
    assert KEY not in " ".join(str(read) for read in reads)


def test_factory_takes_the_key_variable_from_pool_usage() -> None:
    usage = PoolUsage(
        source="zai-coding-plan", api_key_env="MY_PLAN_KEY", windows={"five_hour": "5h"}
    )

    built = SOURCE.factory(usage, {})

    assert isinstance(built, ZaiCodingPlanUsage)
    # without a key no request is made, so the reads below stay offline
    assert built.read().reason == "missing_api_key"
    # a key under another variable name is not used
    assert SOURCE.factory(usage, {DEFAULT_API_KEY_ENV: KEY}).read().reason == "missing_api_key"


def test_registry_loads_the_registered_source() -> None:
    assert registry.load_usage_source("zai-coding-plan") is SOURCE
    assert SOURCE.name == "zai-coding-plan"
    assert SOURCE.windows == frozenset({"five_hour", "weekly", "tool_calls"})
    assert SOURCE.observation_source == "zai_coding_plan_usage"
    assert SOURCE.default_api_key_env == "ZAI_CODING_PLAN_API_KEY"
