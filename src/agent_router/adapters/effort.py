"""Map a job's common reasoning effort to the mechanisms of the built-in harnesses."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from agent_router.jobs import EFFORTS

OPENCODE_CATALOG = Path("~/.cache/opencode/models.json")

_SAME_NAME = {value: value for value in EFFORTS}
EFFORT_MAPPING = {
    "codex": _SAME_NAME,
    "kimi": _SAME_NAME,
    "opencode": _SAME_NAME,
    "cline": {**_SAME_NAME, "max": "xhigh"},
    "claude": _SAME_NAME,
    "zcode": {"low": "low", "high": "high", "max": "max"},
}


@dataclass(frozen=True)
class EffortPlan:
    model: str
    sent: str | None = None
    not_sent_reason: str | None = None


def _opencode_variants(model: str) -> set[str] | None:
    try:
        catalog = json.loads(OPENCODE_CATALOG.expanduser().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    provider, separator, model_id = model.partition("/")
    if not separator or not isinstance(catalog, dict):
        return set()
    provider_record = catalog.get(provider)
    models = provider_record.get("models") if isinstance(provider_record, dict) else None
    record = models.get(model_id) if isinstance(models, dict) else None
    options = record.get("reasoning_options") if isinstance(record, dict) else None
    if not isinstance(options, list):
        return set()
    variants: set[str] = set()
    for option in options:
        if isinstance(option, str):
            variants.add(option)
        elif isinstance(option, dict) and option.get("type") == "effort":
            values = option.get("values")
            if isinstance(values, list):
                variants.update(value for value in values if isinstance(value, str))
    return variants


def resolve_effort(backend: str, model: str, requested: str | None) -> EffortPlan:
    """Resolve one request without consulting route choice or changing its reason."""
    if requested is None:
        return EffortPlan(model)
    sent = EFFORT_MAPPING.get(backend, {}).get(requested)
    if backend == "opencode":
        base = model.partition("#")[0]
        variants = _opencode_variants(base)
        if variants is None:
            return EffortPlan(model, not_sent_reason="opencode model catalog could not be read")
        if requested not in variants:
            reason = f"opencode model catalog has no {requested} variant for {base}"
            return EffortPlan(model, not_sent_reason=reason)
        return EffortPlan(f"{base}#{sent}", sent)
    if backend == "zcode":
        if sent is None:
            return EffortPlan(model, not_sent_reason=f"zcode has no {requested} reasoning level")
        return EffortPlan(f"{model.partition('$')[0]}${sent}", sent)
    if sent is None:
        return EffortPlan(model, not_sent_reason=f"{backend} has no {requested} reasoning effort")
    return EffortPlan(model, sent)
