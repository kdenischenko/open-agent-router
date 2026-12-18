"""Webhook event sink: config validation, delivery, filtering and failure handling."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_router.config import ConfigError, SinkSettings
from agent_router.events import Event
from agent_router.jobs import STATUSES
from agent_router.sinks import open_sink
from agent_router.sinks_webhook import WebhookSink

T0 = datetime(2026, 11, 12, 10, tzinfo=UTC)
ENV = "AGENT_ROUTER_TEST_WEBHOOK_URL"


class FakeReceiver:
    """A local HTTP server that records requests and answers with scripted status codes."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.statuses: list[int] = []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                receiver.requests.append(
                    {"path": self.path, "headers": dict(self.headers), "body": body}
                )
                status = receiver.statuses.pop(0) if receiver.statuses else 200
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/topic"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def receiver() -> Iterator[FakeReceiver]:
    server = FakeReceiver()
    yield server
    server.close()


def event(kind: str = "job.completed", **data: Any) -> Event:
    payload = {"job": "j_1", "from": "running", "route": "a/main", "pool": "pool-a"}
    payload.update(data)
    return Event(seq=7, type=kind, at=T0, data=payload)


def settings(**options: Any) -> SinkSettings:
    return SinkSettings(type="webhook", options={"url_env": ENV, **options})


def sink_for(receiver: FakeReceiver, **options: Any) -> WebhookSink:
    return WebhookSink(
        url=receiver.url,
        events=options.pop("events", None),
        fmt=options.pop("fmt", "json"),
        base_url=options.pop("base_url", None),
        timeout_s=2.0,
        retries=options.pop("retries", 1),
        sleep=lambda seconds: None,
    )


# --- config validation ---------------------------------------------------------------


def test_open_sink_reads_the_url_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receiver: FakeReceiver
) -> None:
    monkeypatch.setenv(ENV, receiver.url)

    sink = open_sink(settings(events=["job.completed"], format="text"), tmp_path)
    try:
        assert isinstance(sink, WebhookSink)
        assert sink.url == receiver.url
        assert sink.events == frozenset({"job.completed"})
        assert sink.fmt == "text"
    finally:
        sink.close()


def test_unset_environment_variable_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV, raising=False)

    with pytest.raises(ConfigError, match=ENV):
        open_sink(settings(), tmp_path)


@pytest.mark.parametrize(
    "options",
    [
        {"url_env": ""},
        {"url_env": 5},
        {"format": "xml"},
        {"events": "job.completed"},
        {"events": [1]},
        {"timeout_s": 0},
        {"url": "http://example.invalid/secret"},
    ],
    ids=[
        "empty-env",
        "env-not-text",
        "format",
        "events-not-list",
        "event-not-text",
        "timeout",
        "url",
    ],
)
def test_invalid_webhook_options_are_config_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any]
) -> None:
    monkeypatch.setenv(ENV, "http://127.0.0.1:9/topic")

    with pytest.raises(ConfigError, match='sink "webhook"'):
        open_sink(settings(**options), tmp_path)


def test_non_http_url_is_a_config_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV, "file:///etc/passwd")

    with pytest.raises(ConfigError, match='sink "webhook"'):
        open_sink(settings(), tmp_path)


# --- delivery ----------------------------------------------------------------------------


def test_json_format_posts_the_event_payload(receiver: FakeReceiver) -> None:
    sink = sink_for(receiver, base_url="http://127.0.0.1:8765")

    sink.handle(event())

    (request,) = receiver.requests
    assert request["path"] == "/topic"
    assert request["headers"]["Content-Type"].startswith("application/json")
    body = json.loads(request["body"])
    assert body["type"] == "job.completed"
    assert body["seq"] == 7
    assert body["at"] == T0.isoformat()
    assert body["data"]["job"] == "j_1"
    assert body["url"] == "http://127.0.0.1:8765/jobs/j_1"


def test_json_format_without_base_url_has_no_link(receiver: FakeReceiver) -> None:
    sink_for(receiver).handle(event())

    assert "url" not in json.loads(receiver.requests[0]["body"])


def test_text_format_posts_one_line_with_a_title(receiver: FakeReceiver) -> None:
    sink = sink_for(receiver, fmt="text")

    sink.handle(event("job.failed", error_code="executor_error"))

    (request,) = receiver.requests
    assert request["headers"]["Content-Type"].startswith("text/plain")
    assert request["headers"]["Title"] == "agent-router: job.failed"
    text = request["body"].decode("utf-8")
    assert "\n" not in text
    assert "j_1" in text and "a/main" in text and "executor_error" in text


def test_events_filter_skips_other_events(receiver: FakeReceiver) -> None:
    sink = sink_for(receiver, events=frozenset({"job.completed"}))

    sink.handle(event("job.running"))
    sink.handle(event("job.completed"))

    assert len(receiver.requests) == 1


def test_without_a_filter_every_event_is_posted(receiver: FakeReceiver) -> None:
    sink = sink_for(receiver)

    sink.handle(event("job.running"))
    sink.handle(event("pool.blocked", pool="pool-a"))

    assert len(receiver.requests) == 2


# --- failures ----------------------------------------------------------------------------


def test_server_error_is_retried(receiver: FakeReceiver) -> None:
    receiver.statuses = [500]
    sink = sink_for(receiver, retries=1)

    sink.handle(event())

    assert len(receiver.requests) == 2
    assert sink.failures == 0


def test_failed_delivery_is_counted_and_never_raises(receiver: FakeReceiver) -> None:
    receiver.statuses = [500, 500]
    sink = sink_for(receiver, retries=1)

    outcome = sink.handle(event())

    assert len(receiver.requests) == 2
    assert sink.failures == 1
    assert outcome == "failed"


def test_unreachable_receiver_is_counted_and_never_raises() -> None:
    sink = WebhookSink(
        url="http://127.0.0.1:9/topic",
        events=None,
        fmt="json",
        base_url=None,
        timeout_s=0.5,
        retries=0,
        sleep=lambda seconds: None,
    )

    sink.handle(event())

    assert sink.failures == 1


def test_failure_log_does_not_reveal_the_url(caplog: pytest.LogCaptureFixture) -> None:
    sink = WebhookSink(
        url="http://127.0.0.1:9/secret-token-topic",
        events=None,
        fmt="json",
        base_url=None,
        timeout_s=0.5,
        retries=0,
        sleep=lambda seconds: None,
    )

    sink.handle(event())

    assert "secret-token-topic" not in caplog.text


def test_delivery_ignores_proxy_settings(
    receiver: FakeReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    sink = sink_for(receiver, retries=0)

    sink.handle(event())

    assert len(receiver.requests) == 1
    assert sink.failures == 0


# --- every published event type --------------------------------------------------------

_JOB_STATUS_EVENTS = [f"job.{status}" for status in STATUSES]
_JOB_EVENTS = [
    *(
        (kind, {"job": "j_1", "from": None, "route": "a/main", "pool": "pool-a"})
        for kind in _JOB_STATUS_EVENTS
    ),
    ("attempt.exited", {"job": "j_1", "n": 1}),
    ("job.rated", {"job_id": "j_1", "value": "good", "should_tier": None}),
    (
        "classifier.voted",
        {
            "job_id": "j_1",
            "classifier_id": "systemone",
            "tier": "cheap",
            "confidence": 0.8,
            "latency_ms": 120,
            "error": None,
        },
    ),
]
_POOL_EVENTS = [
    ("pool.blocked", {"pool": "pool-a", "until": T0.isoformat()}),
    ("pool.unblocked", {"pool": "pool-a", "reason": "manual"}),
    (
        "pool.renewal_warning",
        {"pool": "pool-a", "renews_on": "2026-11-20", "days_left": 7},
    ),
    (
        "spend.recorded",
        {
            "pool": "pool-a",
            "source": "journal",
            "route": "a/main",
            "cost_usd": 0.1,
            "tokens_in": 1,
            "tokens_out": 1,
            "estimated": False,
        },
    ),
    ("observation.added", {"pool": "pool-a", "window": "5h", "source": "manual", "fraction": 0.1}),
    (
        "observation.updated",
        {"pool": "pool-a", "window": "5h", "source": "manual", "fraction": 0.1},
    ),
    ("counter.sampled", {"pool": "pool-a"}),
    ("usage.read", {"pool": "pool-a", "source": "codex", "windows": ["5h"]}),
    ("usage.read_failed", {"pool": "pool-a", "source": "codex", "reason": "timeout"}),
    ("usage.fields_missing", {"pool": "pool-a", "source": "codex", "fields": ["resets_at"]}),
]


@pytest.mark.parametrize(("kind", "data"), _JOB_EVENTS, ids=[kind for kind, _ in _JOB_EVENTS])
def test_every_job_event_keeps_the_job_id_and_the_link(
    receiver: FakeReceiver, kind: str, data: dict[str, Any]
) -> None:
    base = "http://127.0.0.1:8765"
    sink_for(receiver, base_url=base).handle(Event(seq=1, type=kind, at=T0, data=data))
    sink_for(receiver, fmt="text", base_url=base).handle(Event(seq=2, type=kind, at=T0, data=data))

    as_json, as_text = receiver.requests
    assert json.loads(as_json["body"])["url"] == f"{base}/jobs/j_1"
    text = as_text["body"].decode("utf-8")
    assert text.startswith("job j_1 ")
    assert f"{base}/jobs/j_1" in text


@pytest.mark.parametrize(("kind", "data"), _POOL_EVENTS, ids=[kind for kind, _ in _POOL_EVENTS])
def test_every_pool_event_names_the_pool(
    receiver: FakeReceiver, kind: str, data: dict[str, Any]
) -> None:
    sink_for(receiver, fmt="text", base_url="http://127.0.0.1:8765").handle(
        Event(seq=1, type=kind, at=T0, data=data)
    )

    text = receiver.requests[0]["body"].decode("utf-8")
    assert text.startswith("pool pool-a ")
    assert "/jobs/" not in text


def test_renewal_warning_text_includes_the_date_and_days(receiver: FakeReceiver) -> None:
    data = {"pool": "pool-a", "renews_on": "2026-11-20", "days_left": 7}

    sink_for(receiver, fmt="text").handle(
        Event(seq=1, type="pool.renewal_warning", at=T0, data=data)
    )

    assert receiver.requests[0]["body"].decode("utf-8") == (
        "pool pool-a renewal warning renews_on=2026-11-20 days_left=7"
    )


def test_health_changed_text_names_the_check_and_both_statuses(receiver: FakeReceiver) -> None:
    data = {
        "check": "classifier:lfm3",
        "status": "fail",
        "previous": "ok",
        "reason": "all 5 votes failed in the last 24 h: timeout 5",
        "since": None,
        "last_ok": None,
    }
    sink_for(receiver, fmt="text", base_url="http://127.0.0.1:8765").handle(
        Event(seq=1, type="health.changed", at=T0, data=data)
    )

    (request,) = receiver.requests
    assert request["body"].decode("utf-8") == (
        "health classifier:lfm3 fail (was ok) - all 5 votes failed in the last 24 h: timeout 5"
    )
    assert request["headers"]["Title"] == "agent-router: health.changed"


def test_health_changed_json_posts_the_payload_without_a_link(receiver: FakeReceiver) -> None:
    data = {"check": "classifier:lfm3", "status": "ok", "previous": "fail", "reason": "r"}
    sink_for(receiver, base_url="http://127.0.0.1:8765").handle(
        Event(seq=1, type="health.changed", at=T0, data=data)
    )

    record = json.loads(receiver.requests[0]["body"])
    assert record["data"] == data
    assert "url" not in record


def test_outcome_tells_delivered_from_skipped(receiver: FakeReceiver) -> None:
    sink = sink_for(receiver, events=frozenset({"job.running"}))

    assert sink.handle(event("job.running")) == "delivered"
    assert sink.handle(event("pool.blocked")) == "skipped"
