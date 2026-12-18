"""Configuration loading and validation."""

from __future__ import annotations

import importlib
import importlib.resources
import json
import tomllib
from dataclasses import FrozenInstanceError
from datetime import date, timedelta
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from agent_router import plugins
from agent_router.config_model import PoolUsage
from agent_router.sinks import open_sink
from agent_router.store import open_store
from helpers import ALL_HARNESSES

VALID_CONFIG = """\
[[pools]]
id = "pool"
title = "Pool"
unit = "percent"

[[pools.windows]]
id = "week"
duration = "7d"
kind = "fixed"
role = "pace"

[[routes]]
id = "route"
pool = "pool"
backend = "kimi"
model = "m"
tiers = ["standard"]
quality = 3
"""


@pytest.fixture
def config_module():
    return importlib.import_module("agent_router.config")


def load_text(tmp_path: Path, module, text: str):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return module.load_config(path)


@pytest.fixture
def default_config(tmp_path: Path, config_module):
    text = config_module.default_config_text(ALL_HARNESSES)
    return load_text(tmp_path, config_module, text)


@pytest.mark.parametrize(
    ("setting", "expected"), [("", False), ("sandbox_write_roots = true", True)]
)
def test_route_sandbox_write_roots(tmp_path: Path, config_module, setting, expected) -> None:
    config = load_text(tmp_path, config_module, VALID_CONFIG + setting)
    assert config.routes[0].sandbox_write_roots is expected


def test_route_sandbox_write_roots_rejects_strings(tmp_path: Path, config_module) -> None:
    with pytest.raises(config_module.ConfigError) as caught:
        load_text(tmp_path, config_module, VALID_CONFIG + 'sandbox_write_roots = "yes"')
    assert "routes[0].sandbox_write_roots: expected true or false" in str(caught.value)


def test_default_template_loads_five_pools(default_config) -> None:
    assert len(default_config.pools) == 5
    assert {pool.id for pool in default_config.pools} == {
        "chatgpt-plus",
        "claude-pro",
        "kimi-code",
        "opencode-go",
        "zai-coding-plan",
    }


def test_claude_route_is_enabled_and_requires_confirmation(default_config) -> None:
    route = next(route for route in default_config.routes if route.backend == "claude")
    assert route.enabled is True
    assert route.confirm is True


def test_default_template_has_no_sinks(default_config) -> None:
    assert default_config.sinks == ()


def test_default_template_uses_sqlite(default_config) -> None:
    assert default_config.storage.backend == "sqlite"


def test_route_to_unknown_pool_is_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace('pool = "pool"', 'pool = "missing"')
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_route_timeout_bounds(tmp_path, config_module, timeout_boundary):
    timeout, accepted = timeout_boundary
    text = VALID_CONFIG + f"timeout_s = {timeout}\n"
    if accepted:
        assert load_text(tmp_path, config_module, text).routes[0].timeout_s == timeout
    else:
        with pytest.raises(config_module.ConfigError, match=r"timeout_s.*30\.\.14400"):
            load_text(tmp_path, config_module, text)


def test_duplicate_route_id_is_rejected(tmp_path: Path, config_module) -> None:
    text = (
        VALID_CONFIG
        + """\

[[routes]]
id = "route"
pool = "pool"
backend = "kimi"
model = "m"
tiers = ["cheap"]
quality = 2
"""
    )
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_usd_window_requires_limit(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace('unit = "percent"', 'unit = "usd"')
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


@pytest.mark.parametrize("reserve", [-0.01, 1.01])
def test_reserve_outside_unit_interval_is_rejected(
    tmp_path: Path, config_module, reserve: float
) -> None:
    text = VALID_CONFIG.replace('unit = "percent"', f'unit = "percent"\nreserve = {reserve}')
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_non_finite_numbers_are_rejected(tmp_path: Path, config_module, value: str) -> None:
    """TOML allows nan and inf; checks like "not less than zero" let them through."""
    text = VALID_CONFIG + f"\n[server]\nsnapshot_ttl_s = {value}\n"
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_unknown_route_tier_is_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace('tiers = ["standard"]', 'tiers = ["unknown"]')
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_bad_window_duration_is_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace('duration = "7d"', 'duration = "seven days"')
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_window_max_age_parses(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace('role = "pace"', 'role = "pace"\nmax_age = "75m"')
    config = load_text(tmp_path, config_module, text)
    assert getattr(config.pools[0].windows[0], "max_age", None) == timedelta(minutes=75)


def test_window_max_age_defaults_to_half_duration_capped_at_72_hours(
    tmp_path: Path, config_module
) -> None:
    config = load_text(tmp_path, config_module, VALID_CONFIG)
    assert getattr(config.pools[0].windows[0], "max_age", None) == timedelta(hours=72)


def with_renewal(body: str) -> str:
    return VALID_CONFIG.replace("[[routes]]", f"[pools.renewal]\n{body}\n\n[[routes]]", 1)


def test_pool_renewal_is_loaded(tmp_path: Path, config_module) -> None:
    text = with_renewal('renews_on = 2027-01-04\nperiod = "yearly"\nwarn_before_days = 14')

    renewal = load_text(tmp_path, config_module, text).pools[0].renewal

    assert renewal.renews_on == date(2027, 1, 4)
    assert renewal.period == "yearly"
    assert renewal.warn_before_days == 14


def test_pool_renewal_defaults(tmp_path: Path, config_module) -> None:
    renewal = (
        load_text(tmp_path, config_module, with_renewal('renews_on = "2027-01-04"'))
        .pools[0]
        .renewal
    )

    assert renewal.period == "monthly"
    assert renewal.warn_before_days == 7


def test_pool_renewal_is_absent_by_default(tmp_path: Path, config_module) -> None:
    assert load_text(tmp_path, config_module, VALID_CONFIG).pools[0].renewal is None


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('period = "monthly"', "pools[0].renewal.renews_on: must be a date of form YYYY-MM-DD"),
        ('renews_on = "2026-02-30"', "pools[0].renewal.renews_on: must be a date"),
        ('renews_on = 2027-01-04\nperiod = "weekly"', "pools[0].renewal.period: invalid value"),
        ("renews_on = 2027-01-04\nwarn_before_days = -1", "warn_before_days: must be at least 0"),
        ("renews_on = 2027-01-04\nwarn_before_days = 1.5", "warn_before_days: expected an integer"),
        (
            "renews_on = 2027-01-04\nwarn_before_days = true",
            "warn_before_days: expected an integer",
        ),
    ],
)
def test_invalid_pool_renewal_is_rejected(
    tmp_path: Path, config_module, body: str, message: str
) -> None:
    with pytest.raises(config_module.ConfigError) as caught:
        load_text(tmp_path, config_module, with_renewal(body))

    assert message in str(caught.value)


@pytest.mark.parametrize("value", ["0m", "-1h"])
def test_window_max_age_must_be_positive(tmp_path: Path, config_module, value: str) -> None:
    text = VALID_CONFIG.replace('role = "pace"', f'role = "pace"\nmax_age = "{value}"')
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_caller_to_unknown_pool_is_rejected(tmp_path: Path, config_module) -> None:
    text = (
        VALID_CONFIG
        + """\

[callers]
unknown-caller = "missing"
"""
    )
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_rolling_pace_window_is_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace('kind = "fixed"', 'kind = "rolling"')
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_pool_without_pace_window_is_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace('role = "pace"', 'role = "guard"')
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_local_pool_without_windows_is_accepted(tmp_path: Path, config_module) -> None:
    config = load_text(
        tmp_path,
        config_module,
        """\
[[pools]]
id = "local"
title = "Local models"
kind = "local"
priority = -10

[[routes]]
id = "opencode/local"
pool = "local"
backend = "opencode"
model = "ollama/qwen3:4b"
tiers = ["cheap"]
quality = 2
max_parallel = 1
""",
    )

    assert config.pools[0].kind == "local"
    assert config.pools[0].windows == ()
    assert config.routes[0].max_parallel == 1


@pytest.mark.parametrize("value", [0, -1])
def test_route_max_parallel_must_be_positive(tmp_path: Path, config_module, value: int) -> None:
    with pytest.raises(config_module.ConfigError, match=r"max_parallel: must be at least 1"):
        load_text(tmp_path, config_module, VALID_CONFIG + f"max_parallel = {value}\n")


@pytest.mark.parametrize("character", ["&", "|", "^", "%", '"', "\n", "\r"])
def test_cmd_unsafe_model_is_rejected(tmp_path: Path, config_module, character: str) -> None:
    model = json.dumps(f"bad{character}model")
    text = VALID_CONFIG.replace('model = "m"', f"model = {model}")
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


@pytest.mark.parametrize("character", ["&", "|", "^", "%", '"', "\n", "\r"])
def test_cmd_unsafe_executable_is_rejected(tmp_path: Path, config_module, character: str) -> None:
    executable = json.dumps(f"bad{character}executable")
    text = (
        VALID_CONFIG
        + f"""\

[backends.bad]
executable = {executable}
"""
    )
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_sink_without_type_is_rejected(tmp_path: Path, config_module) -> None:
    text = (
        VALID_CONFIG
        + """\

[[sinks]]
path = "events.jsonl"
"""
    )
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_max_queued_below_one_is_rejected(tmp_path: Path, config_module) -> None:
    text = (
        VALID_CONFIG
        + """\

[tasks]
max_queued = 0
"""
    )
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


def test_task_timeout_defaults(config_module) -> None:
    tasks = config_module.TaskSettings(allowed_roots=(), denied_roots=())
    assert tasks.default_timeout_s == 14400
    assert tasks.idle_timeout_s == 600
    assert tasks.model_unavailable_cooldown_s == 1800


def test_default_template_task_timeouts(default_config) -> None:
    assert default_config.tasks.default_timeout_s == 14400
    assert default_config.tasks.idle_timeout_s == 600
    assert default_config.tasks.model_unavailable_cooldown_s == 1800


def test_model_unavailable_cooldown_is_read(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG + "\n[tasks]\nmodel_unavailable_cooldown_s = 300\n"
    config = load_text(tmp_path, config_module, text)
    assert config.tasks.model_unavailable_cooldown_s == 300


def test_model_unavailable_cooldown_below_one_is_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG + "\n[tasks]\nmodel_unavailable_cooldown_s = 0\n"
    messages = error_messages(tmp_path, config_module, text)
    assert "tasks.model_unavailable_cooldown_s: must be at least 1" in messages


def test_idle_timeout_zero_is_accepted(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG + "\n[tasks]\nidle_timeout_s = 0\n"
    assert load_text(tmp_path, config_module, text).tasks.idle_timeout_s == 0


def test_idle_timeout_below_zero_is_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG + "\n[tasks]\nidle_timeout_s = -1\n"
    messages = error_messages(tmp_path, config_module, text)
    assert "tasks.idle_timeout_s: must be at least 0" in messages


@pytest.mark.parametrize("field", ["allowed_roots", "denied_roots"])
@pytest.mark.parametrize("root", ["", ".", "projects", "C:foo"])
def test_task_roots_must_be_absolute(tmp_path: Path, config_module, field: str, root: str) -> None:
    text = VALID_CONFIG + f"\n[tasks]\n{field} = [{json.dumps(root)}]\n"
    messages = error_messages(tmp_path, config_module, text)
    assert f"tasks.{field}[0]: must be an absolute path" in messages


@pytest.mark.parametrize("field", ["allowed_roots", "denied_roots"])
def test_absolute_task_root_is_accepted(tmp_path: Path, config_module, field: str) -> None:
    root = tmp_path / "work"
    text = VALID_CONFIG + f"\n[tasks]\n{field} = [{json.dumps(str(root))}]\n"
    config = load_text(tmp_path, config_module, text)
    assert getattr(config.tasks, field) == (root,)


def test_absolute_worktree_dir_is_accepted(tmp_path: Path, config_module) -> None:
    worktree_dir = tmp_path / "worktrees"
    text = VALID_CONFIG + f"\n[tasks]\nworktree_dir = {json.dumps(str(worktree_dir))}\n"

    config = load_text(tmp_path, config_module, text)

    assert config.tasks.worktree_dir == worktree_dir


def test_worktree_dir_must_be_absolute(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG + '\n[tasks]\nworktree_dir = "worktrees"\n'

    messages = error_messages(tmp_path, config_module, text)

    assert "tasks.worktree_dir: must be an absolute path" in messages


def test_worktree_dir_expands_tilde(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_module
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    text = VALID_CONFIG + '\n[tasks]\nworktree_dir = "~/worktrees"\n'

    config = load_text(tmp_path, config_module, text)

    assert config.tasks.worktree_dir == tmp_path / "worktrees"


@pytest.mark.parametrize("field", ["pool", "backend", "model"])
@pytest.mark.parametrize("value", [None, ""], ids=["missing", "empty"])
def test_harness_route_requires_fields(
    tmp_path: Path, config_module, field: str, value: str | None
) -> None:
    lines = [line for line in VALID_CONFIG.splitlines() if not line.startswith(f"{field} =")]
    text = "\n".join(lines) + "\n"
    if value is not None:
        text = text.replace('id = "route"', f'id = "route"\n{field} = ""')
    messages = error_messages(tmp_path, config_module, text)
    assert f"routes[0].{field}: a non-empty string is required" in messages


@pytest.mark.parametrize("backend", ["SQLite", "bad backend", "bad!"])
def test_invalid_storage_backend_is_rejected(tmp_path: Path, config_module, backend: str) -> None:
    text = (
        VALID_CONFIG
        + f"""\

[storage]
backend = {json.dumps(backend)}
"""
    )
    with pytest.raises(config_module.ConfigError):
        load_text(tmp_path, config_module, text)


@pytest.mark.parametrize(
    ("section", "option", "message"),
    [
        (
            "[storage]",
            "retenton_days",
            'storage: unknown key "retenton_days"; did you mean "retention_days"?',
        ),
        (
            '[[sinks]]\ntype = "jsonl"',
            "pat",
            'sinks[0]: unknown key "pat"; did you mean "path"?',
        ),
        (
            '[[sinks]]\ntype = "webhook"',
            "timeout",
            'sinks[0]: unknown key "timeout"; did you mean "timeout_s"?',
        ),
        ('[storage]\nbackend = "sqlite"', "xyz", 'storage: unknown key "xyz"'),
    ],
)
def test_builtin_options_reject_unknown_keys(tmp_path, config_module, section, option, message):
    with pytest.raises(config_module.ConfigError) as caught:
        load_text(tmp_path, config_module, f"{VALID_CONFIG}\n{section}\n{option} = 30\n")
    assert caught.value.messages == [message]


@pytest.mark.parametrize("backend", ['""', "42"], ids=["empty", "non-string"])
def test_storage_invalid_backend_reports_only_selector_error(tmp_path, config_module, backend):
    with pytest.raises(config_module.ConfigError) as caught:
        load_text(
            tmp_path, config_module, f"{VALID_CONFIG}\n[storage]\nbackend = {backend}\nxyz = 30\n"
        )
    assert caught.value.messages == ["storage.backend: a non-empty string is required"]


@pytest.mark.parametrize(
    "selector", ["", 'type = ""\n', "type = 42\n"], ids=["missing", "empty", "non-string"]
)
def test_sink_invalid_type_reports_only_selector_error(tmp_path, config_module, selector):
    with pytest.raises(config_module.ConfigError) as caught:
        load_text(tmp_path, config_module, f"{VALID_CONFIG}\n[[sinks]]\n{selector}xyz = 30\n")
    assert caught.value.messages == ["sinks[0].type: a non-empty string is required"]


def test_builtin_options_reject_reserved_keys(tmp_path, config_module):
    reserved = "upstream = {}\napi = {}\nproxy = {}\n"
    with pytest.raises(config_module.ConfigError) as caught:
        load_text(
            tmp_path,
            config_module,
            VALID_CONFIG
            + "\n[storage]\nretention_days = 30\n"
            + reserved
            + '\n[[sinks]]\ntype = "jsonl"\npath = "events.jsonl"\n'
            + reserved
            + '\n[[sinks]]\ntype = "webhook"\nurl_env = "TEST_WEBHOOK_URL"\n'
            + reserved,
        )
    assert caught.value.messages == [
        'storage: key "upstream" is reserved and not implemented',
        'storage: key "api" is reserved and not implemented',
        'storage: key "proxy" is reserved and not implemented',
        'sinks[0]: key "upstream" is reserved and not implemented',
        'sinks[0]: key "api" is reserved and not implemented',
        'sinks[0]: key "proxy" is reserved and not implemented',
        'sinks[1]: key "upstream" is reserved and not implemented',
        'sinks[1]: key "api" is reserved and not implemented',
        'sinks[1]: key "proxy" is reserved and not implemented',
    ]


def test_builtin_options_are_loaded(tmp_path, config_module):
    config = load_text(
        tmp_path,
        config_module,
        VALID_CONFIG
        + """
[storage]
retention_days = 30

[[sinks]]
type = "jsonl"
path = "events.jsonl"
max_bytes = 123

[[sinks]]
type = "webhook"
url_env = "TEST_WEBHOOK_URL"
format = "text"
events = ["job.done"]
timeout_s = 2.5
base_url = "https://example.com"
""",
    )

    assert config.storage.retention_days == 30
    assert config.storage.options == {}
    jsonl, webhook = config.sinks
    assert jsonl.type == "jsonl"
    assert jsonl.options == {"path": "events.jsonl", "max_bytes": 123}
    assert webhook.type == "webhook"
    assert webhook.options == {
        "url_env": "TEST_WEBHOOK_URL",
        "format": "text",
        "events": ["job.done"],
        "timeout_s": 2.5,
        "base_url": "https://example.com",
    }


def test_builtin_options_accept_supported_reserved_name(config_module):
    assert config_module.builtin_option_errors(["api"], frozenset({"api"}), "storage") == []


def test_plugin_options_reach_factories(tmp_path, config_module, monkeypatch):
    options = "arbitrary = 42\napi = {}\nproxy = {}\nupstream = {}\n"
    config = load_text(
        tmp_path,
        config_module,
        VALID_CONFIG
        + '\n[storage]\nbackend = "custom"\nretention_days = 30\n'
        + options
        + '\n[[sinks]]\ntype = "custom"\n'
        + options,
    )

    def factory(options, home):
        assert home == tmp_path
        return dict(options)

    def load_plugin(group, name):
        assert name == "custom"
        return {
            "agent_router.storage": SimpleNamespace(open_store=factory),
            "agent_router.sinks": factory,
        }[group]

    monkeypatch.setattr(plugins, "load_plugin", load_plugin)
    expected = tomllib.loads(options)
    assert config.storage.retention_days == 30
    assert config.storage.options == expected
    assert open_store(config.storage, tmp_path) == expected
    assert open_sink(config.sinks[0], tmp_path) == expected


def test_config_errors_are_collected_together(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace('unit = "percent"', 'unit = "percent"\nreserve = 2')
    text = text.replace('pool = "pool"', 'pool = "missing"')
    text += """\

[[sinks]]
path = "events.jsonl"
"""
    with pytest.raises(config_module.ConfigError) as caught:
        load_text(tmp_path, config_module, text)
    assert len(caught.value.messages) >= 3


def test_config_error_string_contains_all_messages(config_module) -> None:
    error = config_module.ConfigError(["first problem", "second problem"])
    assert "first problem" in str(error)
    assert "second problem" in str(error)


def test_window_anchor_is_an_unknown_key(tmp_path: Path, config_module) -> None:
    # a window's reset comes from the provider, never from a configured calendar
    text = VALID_CONFIG.replace('role = "pace"', 'role = "pace"\nanchor = 2026-01-31T12:00:00Z')
    messages = error_messages(tmp_path, config_module, text)
    assert any(message.endswith(".anchor: unknown key") for message in messages)


def test_config_uses_immutable_containers(default_config) -> None:
    assert isinstance(default_config.pools, tuple)
    assert isinstance(default_config.routes, tuple)
    assert isinstance(default_config.sinks, tuple)
    assert isinstance(default_config.pools[0].windows, tuple)
    assert isinstance(default_config.callers, MappingProxyType)
    assert isinstance(default_config.backends, MappingProxyType)
    assert isinstance(default_config.storage.options, MappingProxyType)


def test_config_dataclasses_are_frozen(default_config) -> None:
    with pytest.raises(FrozenInstanceError):
        default_config.port = 9000
    with pytest.raises(FrozenInstanceError):
        default_config.pools[0].id = "changed"
    with pytest.raises(FrozenInstanceError):
        default_config.tasks.max_queued = 1


def test_agent_router_home_overrides_home_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_module
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(tmp_path / "custom-home"))
    assert config_module.home_dir() == tmp_path / "custom-home"


def test_tilde_in_home_and_roots_expands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_module
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AGENT_ROUTER_HOME", "~/ar")
    config = load_text(
        tmp_path,
        config_module,
        VALID_CONFIG + '\n[tasks]\nallowed_roots = ["~/work"]\ndenied_roots = ["~/private"]\n',
    )

    assert config_module.home_dir() == tmp_path / "ar"
    assert config.tasks.allowed_roots == (tmp_path / "work",)
    assert config.tasks.denied_roots == (tmp_path / "private",)


def test_unknown_route_key_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace("quality = 3", "quality = 3\nconfrm = true")
    messages = error_messages(tmp_path, config_module, text)
    assert any("routes[0].confrm: unknown key" in message for message in messages)


def test_unknown_top_level_section_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG + "\n[sever]\nport = 8787\n"
    messages = error_messages(tmp_path, config_module, text)
    assert any("sever: unknown key" in message for message in messages)


def test_unknown_nested_key_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace('role = "pace"', 'role = "pace"\nreset_day = 1')
    text += '\n[classifier]\nkind = "none"\nconfidense = 0.9\n'
    messages = error_messages(tmp_path, config_module, text)
    assert any("pools[0].windows[0].reset_day: unknown key" in m for m in messages)
    assert any("classifier.confidense: unknown key" in m for m in messages)


def test_upstreams_not_supported(tmp_path: Path, config_module) -> None:
    text = (
        VALID_CONFIG
        + """
[upstreams.x]
kind = "openai"
pool = "pool"
base_url = "https://example.invalid/v1"
key_env = "X_KEY"
"""
    )
    messages = error_messages(tmp_path, config_module, text)
    assert any(
        "upstreams: API proxy is not implemented yet, remove the section" in message
        for message in messages
    )


def test_route_kind_api_not_supported(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace("quality = 3", 'kind = "api"\nquality = 3')
    messages = error_messages(tmp_path, config_module, text)
    assert any(
        "routes[0].kind: API proxy is not implemented yet" in message for message in messages
    )


def test_default_template_loads(tmp_path: Path, config_module) -> None:
    load_text(tmp_path, config_module, config_module.default_config_text())


def test_template_write_routes_need_confirm(config_module) -> None:
    raw = tomllib.loads(config_module.default_config_text(ALL_HARNESSES))
    for route in raw["routes"]:
        if "write" in route.get("modes", []):
            assert route.get("confirm") is True, route["id"]


def test_template_has_no_author_limits(config_module) -> None:
    text = config_module.default_config_text(ALL_HARNESSES)
    raw = tomllib.loads(text)
    limits = [
        window["limit_usd"]
        for pool in raw["pools"]
        for window in pool.get("windows", [])
        if "limit_usd" in window
    ]
    assert limits
    assert not ({12, 30, 60} & set(limits))
    for line in text.splitlines():
        if "limit_usd" in line:
            assert "# set your plan limit" in line


def test_template_packaged() -> None:
    root = importlib.resources.files("agent_router")
    assert (root / "config.example.toml").is_file()


def test_default_config_comments_all_routes(tmp_path: Path, config_module) -> None:
    config = load_text(tmp_path, config_module, config_module.default_config_text())
    assert config.routes == ()


def error_messages(tmp_path: Path, module, text: str) -> list[str]:
    with pytest.raises(module.ConfigError) as caught:
        load_text(tmp_path, module, text)
    return caught.value.messages


def test_several_errors_name_their_places(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG.replace('duration = "7d"', 'duration = "seven days"')
    text = text.replace('tiers = ["standard"]', 'tiers = ["unknown"]')
    messages = error_messages(tmp_path, config_module, text)
    assert len(messages) >= 2
    assert any("duration" in message for message in messages)
    assert any("tiers" in message for message in messages)


@pytest.mark.parametrize("line", ["duration = 5", ""])
def test_non_string_duration_is_a_config_error(tmp_path: Path, config_module, line: str) -> None:
    text = VALID_CONFIG.replace('duration = "7d"', line)
    messages = error_messages(tmp_path, config_module, text)
    assert any("duration" in message for message in messages)


def test_statusline_must_point_to_existing_pool_and_windows(tmp_path: Path, config_module) -> None:
    unknown_pool = VALID_CONFIG + '\n[statusline]\npool = "missing"\n'
    assert any(
        "statusline.pool" in message
        for message in error_messages(tmp_path, config_module, unknown_pool)
    )
    unknown_windows = VALID_CONFIG + '\n[statusline]\npool = "pool"\n'
    messages = error_messages(tmp_path, config_module, unknown_windows)
    assert any("statusline.five_hour" in message for message in messages)
    assert not any("statusline.seven_day" in message for message in messages)
    fine = VALID_CONFIG + '\n[statusline]\npool = "pool"\nfive_hour = "week"\n'
    assert load_text(tmp_path, config_module, fine).statusline.five_hour == "week"


def test_default_template_statusline_matches_claude_pool(default_config) -> None:
    assert default_config.statusline is not None
    assert default_config.statusline.pool == "claude-pro"
    assert (default_config.statusline.five_hour, default_config.statusline.seven_day) == (
        "5h",
        "week",
    )


@pytest.mark.parametrize(
    "line",
    ["port = 0", "port = 65536", "counter_interval_s = 0", "snapshot_ttl_s = -1.0"],
)
def test_server_values_out_of_range_are_rejected(tmp_path: Path, config_module, line: str) -> None:
    messages = error_messages(tmp_path, config_module, VALID_CONFIG + f"\n[server]\n{line}\n")
    assert any(line.split()[0] in message for message in messages)


def test_server_restart_command_is_an_argument_list(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG + '\n[server]\nrestart_command = ["wscript.exe", "start-hidden.vbs"]\n'
    assert load_text(tmp_path, config_module, text).restart_command == (
        "wscript.exe",
        "start-hidden.vbs",
    )


@pytest.mark.parametrize("value", ['"agent-router serve"', "[]", '[""]'])
def test_server_restart_command_rejects_empty_or_scalar_values(
    tmp_path: Path, config_module, value: str
) -> None:
    text = VALID_CONFIG + f"\n[server]\nrestart_command = {value}\n"
    messages = error_messages(tmp_path, config_module, text)
    assert any("server.restart_command" in message for message in messages)


def test_empty_agent_router_home_is_ignored(monkeypatch: pytest.MonkeyPatch, config_module) -> None:
    monkeypatch.setenv("AGENT_ROUTER_HOME", "")
    assert config_module.home_dir().name == "agent-router"
    assert config_module.home_dir().is_absolute()


def test_default_template_has_placeholder_limits(default_config) -> None:
    pools = {pool.id: pool for pool in default_config.pools}
    assert pools["claude-pro"].reserve == 0.15 and pools["claude-pro"].reserve_tier == "strong"
    assert [(w.id, w.kind, w.role) for w in pools["kimi-code"].windows] == [
        ("5h", "rolling", "guard"),
        ("month", "fixed", "pace"),
    ]
    go = pools["opencode-go"]
    assert go.unit == "usd" and go.counter == "opencode_stats"
    assert go.counter_provider == "opencode-go"
    assert [(w.id, w.kind, w.role, w.limit_usd) for w in go.windows] == [
        ("5h", "rolling", "guard", 10.0),
        ("week", "rolling", "guard", 10.0),
        ("month", "fixed", "pace", 10.0),
    ]
    assert [w.block_at for w in go.windows] == [0.9, 0.9, 1.0]
    chatgpt = pools["chatgpt-plus"]
    assert chatgpt.title == "ChatGPT Plus" and chatgpt.unit == "percent"
    assert [(w.id, str(w.duration), w.kind, w.role) for w in chatgpt.windows] == [
        ("5h", "5h", "fixed", "guard"),
        ("week", "7d", "fixed", "pace"),
    ]
    routes = {route.id: route for route in default_config.routes}
    assert set(routes) == {
        "claude-cli/sonnet",
        "cline/glm-5.3",
        "codex/gpt-6-luna",
        "codex/gpt-6.1-terra",
        "codex/gpt-6.2-astra",
        "codex/gpt-6.2-sol",
        "kimi-cli/k3.1-pro",
        "kimi-cli/kimi-for-coding",
        "opencode-cli/glm-5.3",
        "opencode-cli/glm-5.3-flash",
        "zcode/glm-5.3-flash-high",
        "zcode/glm-5.3-flash-low",
        "zcode/glm-5.3-flash-max",
        "zcode/glm-5.3-high",
        "zcode/glm-5.3-low",
        "zcode/glm-5.3-max",
        "zcode/glm-5.4-high",
        "zcode/glm-5.4-low",
        "zcode/glm-5.4-max",
    }
    assert routes["kimi-cli/k3.1-pro"].tiers == frozenset({"standard", "strong"})
    assert routes["kimi-cli/k3.1-pro"].model == "kimi-code/k3.1-pro"
    assert routes["opencode-cli/glm-5.3-flash"].tiers == frozenset({"cheap"})
    qualities = [5, 4, 3, 3, 5, 4, 4, 3, 4, 2, 3, 2, 3, 4, 3, 4, 5, 4, 5]
    assert [routes[name].quality for name in sorted(routes)] == qualities
    assert all(route.modes == frozenset({"read", "write"}) for route in routes.values())
    zai = pools["zai-coding-plan"]
    assert zai.unit == "percent" and zai.usage.source is None
    assert [(w.id, str(w.duration), w.kind, w.role) for w in zai.windows] == [
        ("5h", "5h", "rolling", "guard"),
        ("week", "7d", "fixed", "pace"),
    ]
    zcode = {route.id: route for route in routes.values() if route.backend == "zcode"}
    assert {name: route.model for name, route in zcode.items()} == {
        "zcode/glm-5.4-low": "GLM-5.4$low",
        "zcode/glm-5.4-high": "GLM-5.4$high",
        "zcode/glm-5.4-max": "GLM-5.4$max",
        "zcode/glm-5.3-low": "GLM-5.3$low",
        "zcode/glm-5.3-high": "GLM-5.3$high",
        "zcode/glm-5.3-max": "GLM-5.3$max",
        "zcode/glm-5.3-flash-low": "GLM-5.3-Flash$low",
        "zcode/glm-5.3-flash-high": "GLM-5.3-Flash$high",
        "zcode/glm-5.3-flash-max": "GLM-5.3-Flash$max",
    }
    assert all(not route.enabled and route.pool == "zai-coding-plan" for route in zcode.values())
    assert default_config.port == 8787 and default_config.classifier.kind == "none"
    assert default_config.tasks.allowed_roots == ()


def _classifier_text(body: str) -> str:
    return VALID_CONFIG + "\n[classifier]\n" + body


def _classifier_models_text(body: str) -> str:
    return VALID_CONFIG + "\n[[classifier.models]]\n" + body


def test_classifier_tev1_kind_is_rejected(tmp_path: Path, config_module) -> None:
    messages = error_messages(
        tmp_path, config_module, _classifier_text('kind = "tev1"\nmodel = "tev1:4b-q4_K_M"\n')
    )
    assert any("classifier.kind: invalid value" in message for message in messages)


@pytest.mark.parametrize("kind", ["systemone", "openai"])
def test_classifier_accepts_systemone_and_openai(tmp_path: Path, config_module, kind: str) -> None:
    text = _classifier_text(f'kind = "{kind}"\nmodel = "tev1:4b-q4_K_M"\n')
    config = load_text(tmp_path, config_module, text)
    assert config.classifier.kind == kind


def test_classifier_remote_https_with_key_env_accepted(tmp_path: Path, config_module) -> None:
    text = _classifier_models_text(
        'id = "remote"\n'
        'kind = "openai"\n'
        'url = "https://classifier.example.com/v1"\n'
        'model = "remote-model"\n'
        'api_key_env = "CLASSIFIER_API_KEY"\n'
    )
    config = load_text(tmp_path, config_module, text)
    model = config.classifier.effective_models[0]
    assert model.kind == "openai"
    assert model.api_key_env == "CLASSIFIER_API_KEY"


def test_classifier_remote_http_with_key_env_is_rejected(tmp_path: Path, config_module) -> None:
    text = _classifier_models_text(
        'id = "remote"\n'
        'kind = "openai"\n'
        'url = "http://classifier.example.com/v1"\n'
        'model = "remote-model"\n'
        'api_key_env = "CLASSIFIER_API_KEY"\n'
    )
    messages = error_messages(tmp_path, config_module, text)
    assert (
        "classifier.models[0].url: address must be loopback, or https with api_key_env" in messages
    )


def test_classifier_remote_https_without_key_env_is_rejected(tmp_path: Path, config_module) -> None:
    text = _classifier_models_text(
        'id = "remote"\n'
        'kind = "openai"\n'
        'url = "https://classifier.example.com/v1"\n'
        'model = "remote-model"\n'
    )
    messages = error_messages(tmp_path, config_module, text)
    assert (
        "classifier.models[0].url: address must be loopback, or https with api_key_env" in messages
    )


def test_classifier_bad_key_env_name_is_rejected(tmp_path: Path, config_module) -> None:
    text = _classifier_models_text(
        'id = "remote"\n'
        'kind = "openai"\n'
        'url = "https://classifier.example.com/v1"\n'
        'model = "remote-model"\n'
        'api_key_env = "1BAD-KEY"\n'
    )
    messages = error_messages(tmp_path, config_module, text)
    assert "classifier.models[0].api_key_env: not a valid environment variable name" in messages


def test_classifier_loopback_with_key_env_accepted(tmp_path: Path, config_module) -> None:
    text = _classifier_models_text(
        'id = "local"\n'
        'kind = "systemone"\n'
        'url = "http://localhost:11434"\n'
        'model = "tev1:4b-q4_K_M"\n'
        'api_key_env = "LOCAL_KEY"\n'
    )
    config = load_text(tmp_path, config_module, text)
    assert config.classifier.effective_models[0].api_key_env == "LOCAL_KEY"


def test_classifier_single_model_key_env_propagates(tmp_path: Path, config_module) -> None:
    text = _classifier_text(
        'kind = "systemone"\nmodel = "tev1:4b-q4_K_M"\napi_key_env = "SINGLE_KEY"\n'
    )
    config = load_text(tmp_path, config_module, text)
    assert config.classifier.api_key_env == "SINGLE_KEY"
    assert config.classifier.effective_models[0].api_key_env == "SINGLE_KEY"


@pytest.mark.parametrize(
    "url", ["https://classifier.example:not-a-port/v1", "http://127.0.0.1:99999"]
)
def test_classifier_url_with_bad_port_is_rejected(tmp_path: Path, config_module, url: str) -> None:
    text = _classifier_models_text(
        'id = "remote"\n'
        'kind = "openai"\n'
        f'url = "{url}"\n'
        'model = "remote-model"\n'
        'api_key_env = "CLASSIFIER_API_KEY"\n'
    )
    messages = error_messages(tmp_path, config_module, text)
    assert (
        "classifier.models[0].url: address must be loopback, or https with api_key_env" in messages
    )


def test_classifier_single_model_keeps_common_settings(tmp_path: Path, config_module) -> None:
    text = _classifier_text(
        'kind = "openai"\n'
        'url = "https://classifier.example.com/v1"\n'
        'model = "remote-model"\n'
        'api_key_env = "CLASSIFIER_API_KEY"\n'
        'mode = "active"\n'
        "min_confidence = 0.2\n"
        'write_floor = "strong"\n'
        "wait_s = 9\n"
        "vram_budget_mb = 1000\n"
    )
    settings = load_text(tmp_path, config_module, text).classifier
    assert settings.mode == "active"
    assert settings.min_confidence == 0.2
    assert settings.write_floor == "strong"
    assert settings.wait_s == 9
    assert settings.vram_budget_mb == 1000


def test_classifier_single_model_common_settings_are_validated(
    tmp_path: Path, config_module
) -> None:
    text = _classifier_text('kind = "systemone"\nmin_confidence = 2\nwait_s = -1\n')
    messages = error_messages(tmp_path, config_module, text)
    assert "classifier.min_confidence: must be in the range 0..1" in messages
    assert "classifier.wait_s: cannot be negative" in messages


def test_classifier_key_env_with_models_is_rejected(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG + (
        '\n[classifier]\napi_key_env = "LOCAL_API_KEY"\n'
        '\n[[classifier.models]]\nid = "studio"\nkind = "openai"\n'
        'url = "http://127.0.0.1:1234/v1"\nmodel = "model"\n'
    )
    messages = error_messages(tmp_path, config_module, text)
    assert "classifier: old form and [[classifier.models]] used together" in messages


def test_task_profile_openai_settings_are_loaded(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG + (
        '\n[task_profile]\nkind = "openai"\n'
        'url = "https://extractor.example.com/v1"\n'
        'model = "cheap-model"\napi_key_env = "TASK_PROFILE_KEY"\ntimeout_s = 8\n'
    )

    settings = load_text(tmp_path, config_module, text).task_profile

    assert settings.kind == "openai"
    assert settings.url == "https://extractor.example.com/v1"
    assert settings.model == "cheap-model"
    assert settings.api_key_env == "TASK_PROFILE_KEY"
    assert settings.timeout_s == 8


def test_task_profile_remote_endpoint_requires_https_and_key(tmp_path: Path, config_module) -> None:
    text = VALID_CONFIG + (
        '\n[task_profile]\nkind = "openai"\n'
        'url = "http://extractor.example.com/v1"\nmodel = "cheap-model"\n'
    )

    messages = error_messages(tmp_path, config_module, text)

    assert "task_profile.url: address must be loopback, or https with api_key_env" in messages


def test_task_profile_defaults_to_rules_only(config) -> None:
    assert config.task_profile.kind == "none"


def test_init_template_has_routing_keys(default_config) -> None:
    assert default_config.models["kimi-k3.1-pro"].prefer == ("kimi-code", "opencode-go")
    routes = {route.id: route for route in default_config.routes}
    cline = routes["cline/glm-5.3"]
    assert (cline.enabled, cline.backend, cline.pool) == (False, "cline", "opencode-go")
    assert cline.model == "opencode-go/glm-5.3" and cline.model_key == "glm-5.3"
    assert cline.tiers == frozenset({"standard"}) and cline.quality == 4
    assert routes["kimi-cli/k3.1-pro"].model_key == "kimi-k3.1-pro"
    sol = routes["codex/gpt-6.2-sol"]
    astra = routes["codex/gpt-6.2-astra"]
    assert (sol.enabled, sol.backend, sol.pool, sol.model) == (
        False,
        "codex",
        "chatgpt-plus",
        "gpt-6.2-sol",
    )
    assert sol.tiers == frozenset({"standard"})
    codex = {route.id: route for route in default_config.routes if route.backend == "codex"}
    assert {
        route_id: (route.model, route.tiers, route.enabled) for route_id, route in codex.items()
    } == {
        "codex/gpt-6-luna": ("gpt-6-luna", frozenset({"cheap"}), False),
        "codex/gpt-6.2-sol": ("gpt-6.2-sol", frozenset({"standard"}), False),
        "codex/gpt-6.1-terra": ("gpt-6.1-terra", frozenset({"standard"}), False),
        "codex/gpt-6.2-astra": ("gpt-6.2-astra", frozenset({"strong"}), False),
    }
    assert (astra.enabled, astra.backend, astra.pool, astra.model) == (
        False,
        "codex",
        "chatgpt-plus",
        "gpt-6.2-astra",
    )
    assert astra.tiers == frozenset({"strong"})
    assert default_config.callers["codex"] == "chatgpt-plus"
    assert default_config.callers["cline"] == "opencode-go"
    assert default_config.callers["opencode"] == "opencode-go"
    assert default_config.callers["claude-code"] == "claude-pro"
    assert default_config.route_spend(cline) == "journal"
    assert default_config.route_spend(sol) == "journal"


def test_init_template_groups_a_model_across_harnesses(default_config) -> None:
    # a review of a job never goes to the model that wrote it, whichever pool served that model
    groups = {route.id: route.model_group for route in default_config.routes}
    levels = ("low", "high", "max")

    assert {groups[f"zcode/glm-5.3-{level}"] for level in levels} == {"glm-5.3"}
    assert {groups[f"zcode/glm-5.4-{level}"] for level in levels} == {"glm-5.4"}
    assert {groups[f"zcode/glm-5.3-flash-{level}"] for level in levels} == {"glm-5.3-flash"}
    assert groups["opencode-cli/glm-5.3-flash"] == "glm-5.3-flash"
    assert groups["opencode-cli/glm-5.3"] == groups["cline/glm-5.3"] == "glm-5.3"


def _usage_text(root: str = "", pool: str = "") -> str:
    text = VALID_CONFIG
    if pool:
        text = text.replace("[[routes]]", "[pools.usage]\n" + pool + "\n[[routes]]")
    if root:
        text += "\n[usage]\n" + root
    return text


@pytest.fixture
def fake_usage_source(monkeypatch: pytest.MonkeyPatch):
    """A registered fake usage source so pool tables with source pass registry validation."""
    from agent_router import registry
    from agent_router.usage import UsageSourceSpec

    spec = UsageSourceSpec(
        "fake-usage",
        lambda pool_usage, env: None,
        frozenset({"monthly", "rolling"}),
        "fake_usage",
    )
    monkeypatch.setitem(registry._USAGE_SOURCES, "fake-usage", spec)
    return spec


def test_usage_defaults(tmp_path: Path, config_module) -> None:
    config = load_text(tmp_path, config_module, VALID_CONFIG)
    assert (config.usage.mode, config.usage.interval_s) == ("auto", 3600)
    assert config.pools[0].usage == config_module.PoolUsage()
    assert config.usage_mode("pool") == "auto"


def test_usage_root_table_parses(tmp_path: Path, config_module) -> None:
    root = 'mode = "manual"\ninterval = "30m"\n'
    config = load_text(tmp_path, config_module, _usage_text(root=root))
    assert (config.usage.mode, config.usage.interval_s) == ("manual", 1800)


@pytest.mark.parametrize("root", ['mode = "nope"\n', 'interval = "abc"\n', "interval = 5\n"])
def test_usage_root_bad_values_are_rejected(tmp_path: Path, config_module, root: str) -> None:
    messages = error_messages(tmp_path, config_module, _usage_text(root=root))
    key = root.split()[0]
    assert any(message.startswith(f"usage.{key}:") for message in messages)


def test_usage_root_unknown_key_is_rejected(tmp_path: Path, config_module) -> None:
    messages = error_messages(tmp_path, config_module, _usage_text(root="every = 5\n"))
    assert "usage.every: unknown key" in messages


def test_pool_usage_maps_windows(tmp_path: Path, config_module, fake_usage_source) -> None:
    text = _usage_text(pool='source = "fake-usage"\nwindows = { monthly = "week" }\n')
    usage = load_text(tmp_path, config_module, text).pools[0].usage
    assert usage.source == "fake-usage"
    assert dict(usage.windows) == {"monthly": "week"}


def test_pool_usage_unknown_window_is_rejected(
    tmp_path: Path, config_module, fake_usage_source
) -> None:
    text = _usage_text(pool='source = "fake-usage"\nwindows = { monthly = "nope" }\n')
    messages = error_messages(tmp_path, config_module, text)
    assert 'pools[0].usage.windows.monthly: unknown window "nope"' in messages


def test_pool_usage_two_fields_one_window_is_rejected(
    tmp_path: Path, config_module, fake_usage_source
) -> None:
    text = _usage_text(
        pool='source = "fake-usage"\nwindows = { monthly = "week", rolling = "week" }\n'
    )
    messages = error_messages(tmp_path, config_module, text)
    assert (
        'pools[0].usage.windows.rolling: window "week" is already mapped from field "monthly"'
        in messages
    )


def test_pool_usage_source_without_windows_is_rejected(
    tmp_path: Path, config_module, fake_usage_source
) -> None:
    text = _usage_text(pool='source = "fake-usage"\n')
    messages = error_messages(tmp_path, config_module, text)
    assert "pools[0].usage.windows: map at least one source field to a window" in messages


@pytest.mark.parametrize("pool", ['windows = { monthly = "week" }\n', 'api_key_env = "X_KEY"\n'])
def test_pool_usage_without_source_is_rejected(tmp_path: Path, config_module, pool: str) -> None:
    messages = error_messages(tmp_path, config_module, _usage_text(pool=pool))
    assert "pools[0].usage: windows and api_key_env require source" in messages


def test_pool_usage_executable_is_read(tmp_path: Path, config_module, fake_usage_source) -> None:
    text = _usage_text(
        pool='source = "fake-usage"\nexecutable = "C:/tools/claude.exe"\n'
        'windows = { monthly = "week" }\n'
    )
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    config = config_module.load_config(path)
    assert config.pools[0].usage.executable == "C:/tools/claude.exe"


def test_pool_usage_executable_without_source_is_rejected(tmp_path: Path, config_module) -> None:
    text = _usage_text(pool='executable = "claude"\n')
    messages = error_messages(tmp_path, config_module, text)
    assert "pools[0].usage: executable requires source" in messages


def test_pool_usage_empty_executable_is_rejected(
    tmp_path: Path, config_module, fake_usage_source
) -> None:
    text = _usage_text(
        pool='source = "fake-usage"\nexecutable = " "\nwindows = { monthly = "week" }\n'
    )
    messages = error_messages(tmp_path, config_module, text)
    assert "pools[0].usage.executable: must not be empty" in messages


def test_pool_usage_bad_api_key_env_is_rejected(
    tmp_path: Path, config_module, fake_usage_source
) -> None:
    text = _usage_text(
        pool='source = "fake-usage"\napi_key_env = "1BAD"\nwindows = { monthly = "week" }\n'
    )
    messages = error_messages(tmp_path, config_module, text)
    assert "pools[0].usage.api_key_env: must look like an environment variable name" in messages


def test_pool_usage_bad_mode_is_rejected(tmp_path: Path, config_module) -> None:
    text = _usage_text(pool='mode = "nope"\n')
    messages = error_messages(tmp_path, config_module, text)
    assert "pools[0].usage.mode: invalid value: 'nope'; allowed: auto, manual" in messages


def test_pool_usage_unknown_key_is_rejected(tmp_path: Path, config_module) -> None:
    messages = error_messages(tmp_path, config_module, _usage_text(pool="src = 5\n"))
    assert "pools[0].usage.src: unknown key" in messages


def test_usage_mode_inheritance(tmp_path: Path, config_module, fake_usage_source) -> None:
    text = _usage_text(
        root='mode = "manual"\n',
        pool='source = "fake-usage"\nmode = "auto"\nwindows = { monthly = "week" }\n',
    )
    config = load_text(tmp_path, config_module, text)
    assert config.usage_mode("pool") == "auto"  # pool override wins
    assert config.usage_mode("missing") == "manual"  # anything else inherits the root


def test_auto_mode_without_source_is_valid(tmp_path: Path, config_module) -> None:
    config = load_text(tmp_path, config_module, _usage_text(root='mode = "auto"\n'))
    assert config.usage.mode == "auto"


def test_default_template_usage_is_commented_out(default_config) -> None:
    assert (default_config.usage.mode, default_config.usage.interval_s) == ("auto", 3600)
    assert all(pool.usage == PoolUsage() for pool in default_config.pools)


def _health_text(body: str) -> str:
    return VALID_CONFIG + "\n[health]\n" + body


def test_health_defaults(tmp_path: Path, config_module) -> None:
    config = load_text(tmp_path, config_module, VALID_CONFIG)
    assert config.health == config_module.HealthSettings(24.0, 5, 0.2, 60)


def test_health_table_parses(tmp_path: Path, config_module) -> None:
    body = "window_h = 0.5\nmin_votes = 3\nwarn_rate = 1\ninterval_s = 10\n"
    config = load_text(tmp_path, config_module, _health_text(body))
    assert config.health == config_module.HealthSettings(0.5, 3, 1.0, 10)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("window_h = 0\n", "health.window_h: must be positive"),
        ('window_h = "day"\n', "health.window_h: expected a number"),
        ("min_votes = 0\n", "health.min_votes: must be at least 1"),
        ("min_votes = 2.5\n", "health.min_votes: expected an integer"),
        ("warn_rate = 0\n", "health.warn_rate: must be above 0 and at most 1"),
        ("warn_rate = 1.5\n", "health.warn_rate: must be above 0 and at most 1"),
        ("interval_s = 0\n", "health.interval_s: must be at least 1"),
        ("every = 5\n", "health.every: unknown key"),
    ],
)
def test_health_bad_values_are_rejected(
    tmp_path: Path, config_module, body: str, message: str
) -> None:
    assert message in error_messages(tmp_path, config_module, _health_text(body))
