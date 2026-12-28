"""The shipped model list and the refresh sources must agree.

A refresh replaces a provider's list with what its source accepts, so a model
that ships in registry.default.yaml but is missing from the source's allowlist
silently disappears on the first refresh.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from open_free_router.refresh_sources import (
    google_ai_studio,
    groq,
    nous,
    nvidia_nim,
    openrouter,
    sensenova,
)
from open_free_router.evidence import FreeTierEvidence
from open_free_router.refresh import refresh
from open_free_router.registry import Registry
from open_free_router.resilience import ResilienceManager
from open_free_router.routing import RoutePlanner, RoutingConfig

DEFAULT_REGISTRY = Path(__file__).parents[1] / "src/open_free_router/registry.default.yaml"

ALLOWLISTED = {
    "google-ai-studio": google_ai_studio,
    "groq": groq,
    "nvidia-nim": nvidia_nim,
    "sensenova": sensenova,
}


@pytest.mark.parametrize("provider", sorted(ALLOWLISTED))
def test_shipped_models_survive_a_refresh(provider):
    shipped = {m.effective_upstream_id for m in Registry.load(DEFAULT_REGISTRY).get(provider).models}
    assert shipped
    assert shipped <= set(ALLOWLISTED[provider].KNOWN_FREE)


@pytest.mark.parametrize("provider", ["google-ai-studio", "groq", "nvidia-nim", "sensenova"])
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


def _evidence_clock():
    """A moment inside the shipped evidence window, so the suite never expires."""
    verified = [
        datetime.fromisoformat(m.free_tier.verified_at.replace("Z", "+00:00"))
        for p in Registry.load(DEFAULT_REGISTRY).providers.values()
        for m in p.models if m.free_tier.configured
    ]
    assert verified
    return max(verified) + timedelta(days=1)


@pytest.fixture
def during_evidence_window(monkeypatch):
    clock = _evidence_clock()
    real = FreeTierEvidence.status
    monkeypatch.setattr(
        FreeTierEvidence, "status", lambda self, now=None: real(self, now or clock)
    )


def test_fresh_install_has_auto_free_candidates(during_evidence_window):
    config = RoutingConfig.from_dict({"fallback": {"max_attempts": 10}})
    plan = RoutePlanner(Registry.load(DEFAULT_REGISTRY), config).plan("auto/free")
    assert {t.provider_name for t in plan.candidates} == {
        "google-ai-studio", "groq", "nvidia-nim", "openrouter", "sensenova",
    }
    # No official page currently shows these as free, so they must stay out.
    assert {item["model"] for item in plan.rejected} >= {
        "gai/gemini-2.5-flash",
    }


def test_shipped_evidence_is_valid_and_model_scoped():
    for provider in Registry.load(DEFAULT_REGISTRY).providers.values():
        # Provider-level evidence would vouch for any paid model a user adds.
        assert not provider.free_tier.configured, provider.name
        for model in provider.models:
            assert not model.free_tier.validation_errors, model.id


def test_refresh_keeps_evidence_when_the_source_returns_full_ids(during_evidence_window):
    """The registry ships short IDs; sources return the upstream ID as `id`."""
    registry = Registry.load(DEFAULT_REGISTRY)
    provider = registry.get("groq")
    provider.api_key = "test-placeholder"
    response = MagicMock()
    response.json.return_value = {
        "data": [{"id": m.effective_upstream_id} for m in provider.models]
    }
    with patch.object(groq.requests, "get", return_value=response):
        assert refresh(registry, "groq") == {"groq": True}
    models = registry.get("groq").models
    assert [m.id for m in models] != [m.id for m in Registry.load(DEFAULT_REGISTRY).get("groq").models]
    assert [m.free_tier.status() for m in models] == ["verified"] * len(models)


@pytest.mark.parametrize("provider", ["google-ai-studio", "groq", "nvidia-nim", "openrouter", "sensenova"])
def test_auto_free_works_with_a_key_for_any_one_provider(provider, during_evidence_window):
    """Keyless providers earlier in the list must not use up max_attempts."""
    registry = Registry.load(DEFAULT_REGISTRY)
    registry.get(provider).api_key = "test-placeholder"
    # `route explain` and MCP plan without a resilience manager; the proxy uses one.
    for resilience in (None, ResilienceManager()):
        plan = RoutePlanner(registry).plan("auto/free", resilience=resilience)
        assert {t.provider_name for t in plan.candidates} == {provider}
        assert "credential_missing" in {item["reason"] for item in plan.rejected}


def test_no_key_at_all_keeps_candidates_for_the_setup_error(during_evidence_window):
    registry = Registry.load(DEFAULT_REGISTRY)
    assert RoutePlanner(registry).plan("auto/free", resilience=ResilienceManager()).candidates
