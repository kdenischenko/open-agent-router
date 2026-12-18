"""Read-only configuration and doctor findings on the settings page."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from agent_router import registry
from agent_router.api import create_app
from agent_router.usage import UsageSourceSpec
from helpers import BASE_URL, full_config_text, with_local_pool, write_config
from test_web_dashboard import authenticated_client

FAKE_SECRET = "settings-test-secret-do-not-render"


@pytest.fixture
def config(home, monkeypatch):
    spec = UsageSourceSpec(
        name="fake-usage",
        factory=lambda pool_usage, env: None,
        windows=frozenset({"monthly"}),
        observation_source="fake_usage",
    )
    monkeypatch.setitem(registry._USAGE_SOURCES, "fake-usage", spec)
    monkeypatch.setenv("SETTINGS_FAKE_API_KEY", FAKE_SECRET)
    text = full_config_text()
    text = text.replace(
        "[[routes]]",
        "[pools.usage]\n"
        'source = "fake-usage"\n'
        'api_key_env = "SETTINGS_FAKE_API_KEY"\n'
        'windows = { monthly = "month" }\n\n'
        "[[routes]]",
        1,
    )
    return write_config(home, text)


def test_settings_requires_login(client):
    response = client.get("/settings", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_settings_shows_configuration_and_doctor_hints(client, tokens):
    authenticated_client(client, tokens)

    response = client.get("/settings")

    assert response.status_code == 200
    text = response.text
    assert '<a href="/settings" class="nav-link" aria-current="page">Settings</a>' in text
    for expected in (
        "OpenCode Go",
        "opencode-go",
        "usd",
        "fake-usage",
        "auto",
        "api_key_env = SETTINGS_FAKE_API_KEY",
        "month",
        "1mo",
        "fixed",
        "pace",
        "cline/glm-5.3",
        "harness",
        "cline",
        "opencode-go/glm-5.3",
        "standard",
        "read",
        "write",
        "disabled",
        "claude-code",
        "claude-pro",
        "tasks.allowed_roots is empty, jobs not accepted",
        "add a working directory to tasks.allowed_roots",
    ):
        assert expected in text


def _pool_card(text: str, pool_id: str) -> str:
    """The settings card of one pool: the markup from its article up to the next pool's."""
    cards = text.split('<article class="panel settings-pool">')[1:]
    return next(card for card in cards if f"<code>{pool_id}</code>" in card)


def test_settings_shows_a_local_pool_without_a_unit(home, store, clock, tokens):
    text = with_local_pool(full_config_text())
    config = write_config(home, '[usage]\ninterval = "1h"\n\n' + text)
    app = create_app(config, store, clock, tokens, home=home, background=False)
    with TestClient(app, base_url=BASE_URL) as client:
        authenticated_client(client, tokens)
        page = client.get("/settings").text

    unit = re.compile(r"<dt>Unit</dt>\s*<dd>(.*?)</dd>", re.S)
    assert unit.search(_pool_card(page, "ollama")).group(1) == "—"
    assert unit.search(_pool_card(page, "opencode-go")).group(1) == "<code>usd</code>"
    assert "pool ollama: usage mode is auto" not in page
    assert "pool opencode-go: usage mode is auto but no source is set" in page


def test_settings_never_renders_secret_or_session_values(client, tokens):
    authenticated_client(client, tokens)
    session = client.cookies.get("ar_session")
    assert session is not None

    response = client.get("/settings")

    assert response.status_code == 200
    assert FAKE_SECRET not in response.text
    assert tokens.admin not in response.text
    assert session not in response.text
