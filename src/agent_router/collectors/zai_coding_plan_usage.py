"""Z.AI GLM Coding Plan usage: limit pools read from the vendor usage endpoint."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import httpx

from agent_router.collectors.response_shape import log_malformed_response
from agent_router.config_model import PoolUsage
from agent_router.usage import UsagePoint, UsageRead, UsageSourceSpec

USAGE_URL = "https://api.z.ai/api/monitor/usage/quota/limit"
DEFAULT_API_KEY_ENV = "ZAI_CODING_PLAN_API_KEY"
TIMEOUT_S = 15.0
# A limit pool is told apart by its type, unit and number: unit 3 counts hours, 5 months,
# 6 weeks. Prompt pools come as credits on newer plans and as tokens on older ones. The
# weekly pool is matched by type and unit only.
PROMPT_POOLS = frozenset({"CREDIT_LIMIT", "TOKENS_LIMIT"})
POOLS = {
    "five_hour": (PROMPT_POOLS, 3, 5),
    "weekly": (PROMPT_POOLS, 6, None),
    "tool_calls": (frozenset({"TIME_LIMIT"}), 5, 1),
}
# the period of the 5-hour and weekly pools is fixed by the plan; the tool-call pool runs
# from one monthly reset to the next
LENGTHS = {"five_hour": timedelta(hours=5), "weekly": timedelta(days=7)}
_SUCCESS_CODES = (0, 200)


def _finite(value: int | float) -> bool:
    """Whether a JSON number is finite; an integer too large for a float is not."""
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _reset_time(value: object) -> datetime | None:
    """UTC reset time from epoch milliseconds; a malformed value raises ValueError."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("reset time is not epoch milliseconds")
    try:
        if not _finite(value) or value <= 0:
            raise ValueError("reset time is not epoch milliseconds")
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except (OverflowError, OSError):  # the value is beyond what the platform clock can hold
        raise ValueError("reset time is not epoch milliseconds") from None


def _pool_name(limit: Mapping[str, object]) -> str | None:
    kind, unit, number = limit.get("type"), limit.get("unit"), limit.get("number")
    for name, (want_kinds, want_unit, want_number) in POOLS.items():
        if kind not in want_kinds or unit != want_unit:
            continue
        if want_number is None or number == want_number:
            return name
    return None


def _point(limit: Mapping[str, object]) -> UsagePoint | None:
    """One limit pool as a point; a malformed percentage or reset time skips the pool.

    `percentage` is the used share of the pool; `usage` and `remaining` are not read.
    """
    name = _pool_name(limit)
    if name is None:
        return None
    percent = limit.get("percentage")
    if isinstance(percent, bool) or not isinstance(percent, int | float):
        return None
    if not _finite(percent) or not 0 <= percent <= 100:
        return None
    try:
        resets_at = _reset_time(limit.get("nextResetTime"))
    except ValueError:
        return None
    return UsagePoint(
        field=name, fraction=percent / 100, resets_at=resets_at, length=LENGTHS.get(name)
    )


def _points(body: object) -> tuple[UsagePoint, ...]:
    """Usable limit pools of the response body; a missing or malformed pool is skipped."""
    if not isinstance(body, Mapping):
        return ()
    data = body.get("data")
    if not isinstance(data, Mapping):
        return ()
    limits = data.get("limits")
    if not isinstance(limits, list):
        return ()
    points = []
    for limit in limits:
        if not isinstance(limit, Mapping):
            continue
        point = _point(limit)
        if point is not None:
            points.append(point)
    return tuple(points)


def _reports_failure(body: object) -> bool:
    """Whether a 2xx response is the vendor's error envelope instead of usage data."""
    if not isinstance(body, Mapping):
        return False
    if body.get("success") is False:
        return True
    code = body.get("code")
    return code is not None and (isinstance(code, bool) or code not in _SUCCESS_CODES)


class ZaiCodingPlanUsage:
    """Reads the plan's 5-hour, weekly and tool-call pools from the Z.AI usage endpoint.

    The API key is looked up in the environment on every read; it is never stored on the
    instance, logged, or included in a reason code.
    """

    def __init__(
        self,
        env: Mapping[str, str],
        api_key_env: str = DEFAULT_API_KEY_ENV,
        client: httpx.Client | None = None,
    ) -> None:
        self._env = env
        self._api_key_env = api_key_env
        self._client = client  # injected in tests; otherwise one is created per read

    def read(self) -> UsageRead:
        key = self._env.get(self._api_key_env) or ""
        if not key:
            return UsageRead(reason="missing_api_key")
        try:
            response = self._get(key)
        # the caught errors are never logged: they carry the request and its authorization header
        except httpx.TimeoutException:
            return UsageRead(reason="timeout")
        except (httpx.HTTPError, httpx.InvalidURL):  # InvalidURL is not an HTTPError
            return UsageRead(reason="unavailable")
        if response.status_code == 401:
            return UsageRead(reason="unauthorized")
        if response.status_code == 403:
            return UsageRead(reason="forbidden")
        if not response.is_success:
            return UsageRead(reason="http_error")
        try:
            body = response.json()
        except ValueError:  # includes json.JSONDecodeError
            log_malformed_response(SOURCE.name, response.content)
            return UsageRead(reason="malformed_response")
        if _reports_failure(body):
            return UsageRead(reason="http_error")
        points = _points(body)
        if not points:
            log_malformed_response(SOURCE.name, response.content)
            return UsageRead(reason="malformed_response")
        return UsageRead(points=points)

    def _get(self, key: str) -> httpx.Response:
        # the endpoint takes the key as it is: with a Bearer prefix the request is rejected
        headers = {"authorization": key}
        if self._client is not None:
            return self._client.get(USAGE_URL, headers=headers, timeout=TIMEOUT_S)
        with httpx.Client(timeout=TIMEOUT_S) as client:
            return client.get(USAGE_URL, headers=headers)


def _factory(pool_usage: PoolUsage, env: Mapping[str, str]) -> ZaiCodingPlanUsage:
    return ZaiCodingPlanUsage(env, pool_usage.api_key_env or DEFAULT_API_KEY_ENV)


SOURCE = UsageSourceSpec(
    name="zai-coding-plan",
    factory=_factory,
    windows=frozenset(POOLS),
    observation_source="zai_coding_plan_usage",
    default_api_key_env=DEFAULT_API_KEY_ENV,
)
