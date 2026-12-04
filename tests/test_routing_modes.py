"""Routing has two modes, automatic and a pinned route: CLI and MCP against a real gateway."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import anyio
import pytest
from mcp import Client
from typer.testing import CliRunner

from agent_router import cli, cli_common
from agent_router.client import GatewayClient
from test_api_jobs import config_text, fake_backend  # noqa: F401  (fixture)
from test_mcp_http import Gateway, LiveServer, over_http, over_stdio_server, result_view

PIN_A_ROUTE = "pin a route instead"
WHOLE_CHOICE = "the pinned route is the whole choice"


@pytest.fixture
def gateway(tmp_path, home, store, clock, tokens, fake_backend) -> Iterator[Gateway]:  # noqa: F811
    built = Gateway(tmp_path, home, store, clock, tokens)
    yield built
    built.jobs.close()
    built.bus.close()


@pytest.fixture
def live(gateway: Gateway) -> Iterator[LiveServer]:
    with LiveServer(gateway.app) as server:
        yield server


@pytest.fixture
def cli_on_live(
    live: LiveServer, home, monkeypatch: pytest.MonkeyPatch
) -> Callable[[list[str]], object]:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.delenv("AGENT_ROUTER_URL", raising=False)
    monkeypatch.setattr(
        cli_common, "make_client", lambda base_url, token: GatewayClient(live.url, token)
    )
    runner = CliRunner()
    return lambda args: runner.invoke(cli.app, args)


# --- CLI ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--exclude-pool", "pool-a"], PIN_A_ROUTE),
        (["--prefer-route", "fake/main"], PIN_A_ROUTE),
        (["--route", "fake/main", "--exclude-pool", "pool-a"], WHOLE_CHOICE),
        (["--route", "fake/main", "--prefer-route", "fake/main"], WHOLE_CHOICE),
    ],
)
def test_cli_run_with_routing_override_is_rejected(
    cli_on_live, gateway: Gateway, options, message
) -> None:
    result = cli_on_live(["run", "--no-wait", "--cwd", gateway.cwd(), *options, "job text"])

    assert result.exit_code == 6
    assert message in result.stderr
    assert gateway.jobs.list(limit=10) == []


@pytest.mark.parametrize("options", [["--exclude-pool", "pool-a"], ["--prefer-route", "fake/main"]])
def test_cli_advice_with_routing_override_is_rejected(cli_on_live, options) -> None:
    result = cli_on_live(["advice", *options])

    assert result.exit_code == 6
    assert "request denied: " in result.output
    assert PIN_A_ROUTE in result.output


def test_cli_advice_without_override_shows_the_gateway_choice(cli_on_live) -> None:
    result = cli_on_live(["advice"])

    assert result.exit_code == 0
    assert "Matching: fake/main (pool-a)" in result.output


# --- MCP ----------------------------------------------------------------------------------

CONNECTIONS = {"http": over_http, "stdio": over_stdio_server}


def call_tool(live: LiveServer, gateway: Gateway, connect: str, name: str, arguments: dict):
    async def main():
        client: Client = CONNECTIONS[connect](live, gateway.tokens.client)
        async with client:
            return result_view(await client.call_tool(name, arguments))

    return anyio.run(main)


@pytest.mark.parametrize("connect", sorted(CONNECTIONS))
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"exclude_pools": ["pool-a"]}, PIN_A_ROUTE),
        ({"prefer_routes": ["fake/main"]}, PIN_A_ROUTE),
        ({"route": "fake/main", "exclude_pools": ["pool-a"]}, WHOLE_CHOICE),
        ({"route": "fake/main", "prefer_routes": ["fake/main"]}, WHOLE_CHOICE),
    ],
)
def test_mcp_submit_job_with_routing_override_is_rejected(
    live, gateway: Gateway, connect, arguments, message
) -> None:
    submit = {"prompt": "job text", "cwd": gateway.cwd(), **arguments}

    is_error, content = call_tool(live, gateway, connect, "submit_job", submit)

    assert is_error
    assert "routing_override: " in content[0]
    assert message in content[0]
    assert gateway.jobs.list(limit=10) == []


@pytest.mark.parametrize("connect", sorted(CONNECTIONS))
@pytest.mark.parametrize("arguments", [{"exclude_pools": ["pool-a"]}, {"prefer_routes": ["x"]}])
def test_mcp_advice_with_routing_override_is_rejected(live, gateway, connect, arguments) -> None:
    is_error, content = call_tool(live, gateway, connect, "advice", arguments)

    assert is_error
    assert "routing_override: " in content[0]
    assert PIN_A_ROUTE in content[0]
