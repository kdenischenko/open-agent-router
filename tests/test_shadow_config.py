from agent_router.config import _parse_task_profile


def test_parallel_extractors_preserve_order_and_primary():
    errors = []
    settings = _parse_task_profile(
        {"primary": "b", "extractors": [{"id": name, "kind": "openai"} for name in ("a", "b")]},
        errors,
    )
    assert errors == []
    assert [item.id for item in settings.extractors] == ["a", "b"]
    assert settings.primary == "b"


def test_optimizer_rejects_bad_limits():
    from agent_router.config import _parse_optimizer

    errors = []
    _parse_optimizer({"delta": 2, "min_token_samples": 0, "enabled": "yes"}, set(), errors)
    assert len(errors) == 3


def test_config_rejects_reserved_duplicate_and_missing_primary():
    errors = []
    _parse_task_profile(
        {"primary": "missing", "extractors": [{"id": name} for name in ("caller", "x", "x")]},
        errors,
    )
    assert len(errors) == 3


def test_optimizer_rejects_unknown_pool_and_invalid_coefficients():
    from agent_router.config import _parse_optimizer

    errors = []
    _parse_optimizer({"pools": {"missing": {"share_per_mtok_in": -1}}}, set(), errors)
    assert len(errors) == 3
