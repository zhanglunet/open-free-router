"""The shipped model list and the refresh sources must agree.

A refresh replaces a provider's list with what its source accepts, so a model
that ships in registry.default.yaml but is missing from the source's allowlist
silently disappears on the first refresh.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from open_free_router.refresh_sources import (
    bigmodel_glm_coding,
    deepseek,
    google_ai_studio,
    groq,
    nvidia_nim,
    openrouter,
    poolside,
    stepfun,
)
from open_free_router.registry import Registry

DEFAULT_REGISTRY = Path(__file__).parents[1] / "src/open_free_router/registry.default.yaml"

ALLOWLISTED = {
    "bigmodel-glm-coding": bigmodel_glm_coding,
    "deepseek": deepseek,
    "google-ai-studio": google_ai_studio,
    "groq": groq,
    "nvidia-nim": nvidia_nim,
    "poolside": poolside,
    "stepfun": stepfun,
}


@pytest.mark.parametrize("provider", sorted(ALLOWLISTED))
def test_shipped_models_survive_a_refresh(provider):
    shipped = {m.effective_upstream_id for m in Registry.load(DEFAULT_REGISTRY).get(provider).models}
    assert shipped
    assert shipped <= set(ALLOWLISTED[provider].KNOWN_FREE)


def _openrouter_model(model_id, supported):
    return {
        "id": model_id,
        "context_length": 262144,
        "pricing": {"prompt": "0", "completion": "0"},
        "architecture": {"input_modalities": ["text"]},
        "supported_parameters": supported,
    }


def test_openrouter_capabilities_come_from_declared_parameters():
    response = MagicMock()
    response.json.return_value = {"data": [
        _openrouter_model("vendor/agentic:free", ["tools", "reasoning", "max_tokens"]),
        _openrouter_model("vendor/plain:free", ["max_tokens"]),
        _openrouter_model("vendor/undeclared:free", None),
    ]}
    with patch.object(openrouter.requests, "get", return_value=response):
        models = {m.id: m for m in openrouter.fetch("https://openrouter.ai/api/v1")}
    flags = {mid: (m.tool_calling, m.reasoning) for mid, m in models.items()}
    assert flags == {
        "vendor/agentic:free": (True, True),
        "vendor/plain:free": (False, False),
        "vendor/undeclared:free": (False, False),
    }
