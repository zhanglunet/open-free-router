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
    nous,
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


@pytest.mark.parametrize("provider", ["bigmodel-glm-coding", "google-ai-studio", "groq", "nvidia-nim"])
def test_refresh_keeps_shipped_capabilities(provider):
    """These sources' APIs declare no capabilities, so the source must know them.

    refresh() replaces the model objects, and routing drops a model whose
    tool_calling flag went back to False.
    """
    shipped = {
        m.effective_upstream_id: (m.tool_calling, m.reasoning)
        for m in Registry.load(DEFAULT_REGISTRY).get(provider).models
    }
    response = MagicMock()
    # Google's source reads "models"/"name", the others "data"/"id".
    response.json.return_value = {
        "data": [{"id": mid} for mid in shipped],
        "models": [{"name": f"models/{mid}"} for mid in shipped],
    }
    source = ALLOWLISTED[provider]
    with patch.object(source.requests, "get", return_value=response):
        refreshed = source.fetch("https://upstream.example/v1", api_key="test-placeholder")
    assert {m.id: (m.tool_calling, m.reasoning) for m in refreshed} == shipped


def _declared_model(model_id, supported):
    return {
        "id": model_id,
        "context_length": 262144,
        "pricing": {"prompt": "0", "completion": "0"},
        "architecture": {"input_modalities": ["text"]},
        "supported_parameters": supported,
    }


@pytest.mark.parametrize("source", [openrouter, nous])
def test_capabilities_come_from_declared_parameters(source):
    response = MagicMock()
    response.json.return_value = {"data": [
        _declared_model("vendor/agentic:free", ["tools", "reasoning", "max_tokens"]),
        _declared_model("vendor/plain:free", ["max_tokens"]),
        _declared_model("vendor/undeclared:free", None),
    ]}
    with patch.object(source.requests, "get", return_value=response):
        models = {m.id: m for m in source.fetch("https://upstream.example/v1", api_key="test-placeholder")}
    flags = {mid: (m.tool_calling, m.reasoning) for mid, m in models.items()}
    assert flags == {
        "vendor/agentic:free": (True, True),
        "vendor/plain:free": (False, False),
        "vendor/undeclared:free": (False, False),
    }
