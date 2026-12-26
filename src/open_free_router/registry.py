"""Registry CRUD — single source of truth for providers + free models."""
from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from open_free_router.evidence import FreeTierEvidence

# How many timestamped `*.bak-YYYYMMDD-HHMMSS` backups to keep per file.
# Without this, a long-running `serve` process doing a save on every
# refresh cycle accumulates one backup per cycle forever.
BACKUP_RETENTION = 10


def codex_model_alias(prefix: str, model_id: str) -> str:
    """Return a stable model alias accepted by Codex telemetry tags."""
    safe = re.sub(r"[^a-zA-Z0-9]+", "-", f"{prefix}-{model_id}").strip("-").lower()
    if not safe:
        raise ValueError("Cannot create a Codex alias from an empty model ID")
    return f"ofr-{safe}"


def prune_backups(path: Path, keep: int = BACKUP_RETENTION) -> None:
    """Delete all but the ``keep`` most recent timestamped backups of `path`.

    Backups are named ``<path>.bak-<timestamp>`` (see `Registry.save` /
    `config.save_registry`) and sort correctly by filename since the
    timestamp format is zero-padded and lexicographically ordered.
    """
    pattern = f"{path.name}.bak-*"
    backups = sorted(path.parent.glob(pattern))
    for old in backups[:-keep] if keep > 0 else backups:
        try:
            old.unlink()
        except OSError:
            pass  # best-effort; a failed cleanup shouldn't break the save


@dataclass
class ModelInfo:
    id: str  # Short display ID (e.g. "glm-5.2", "deepseek-chat")
    upstream_id: str = ""  # Upstream API model ID (e.g. "z-ai/glm-5.2"). Falls back to id.
    name: str = ""
    context_window: int = 131072
    max_tokens: int = 8192
    reasoning: bool = False
    tool_calling: bool = False
    free_tier: FreeTierEvidence = field(default_factory=FreeTierEvidence)

    @property
    def effective_upstream_id(self) -> str:
        """Model ID to send to upstream API."""
        return self.upstream_id or self.id

    @classmethod
    def from_dict(cls, d: dict) -> "ModelInfo":
        return cls(
            id=d["id"],
            upstream_id=d.get("upstream_id", ""),
            name=d.get("name", d["id"]),
            context_window=d.get("context_window", 131072),
            max_tokens=d.get("max_tokens", 8192),
            reasoning=d.get("reasoning", False),
            tool_calling=d.get("tool_calling", False),
            free_tier=FreeTierEvidence.from_dict(d.get("free_tier")),
        )

    def to_dict(self, preserve_invalid_evidence: bool = False) -> dict:
        d = {"id": self.id}
        if self.upstream_id:
            d["upstream_id"] = self.upstream_id
        if self.name:
            d["name"] = self.name
        if self.context_window != 131072:
            d["context_window"] = self.context_window
        if self.max_tokens != 8192:
            d["max_tokens"] = self.max_tokens
        if self.reasoning:
            d["reasoning"] = True
        if self.tool_calling:
            d["tool_calling"] = True
        if self.free_tier.configured:
            d["free_tier"] = self.free_tier.to_dict(
                preserve_invalid=preserve_invalid_evidence
            )
        return d


# PRD-173/T2 (T1 §3.3): registry `byos` metadata block. The four fields below
# are fixed by the T1 contract (`docs/plans/2026-10-25-byos-access.md`);
# extending them requires a T1 revision, not a drive-by. A provider without a
# `byos` block is a regular free-tier provider and behaves exactly as before.
BYOS_KINDS = frozenset({"subscription_gateway"})
BYOS_PRIORITY_CLASSES = frozenset({"subscribed", "free"})


@dataclass(frozen=True)
class ByosMetadata:
    """Marks a provider as a BYOS (bring-your-own-subscription) gateway.

    Pure metadata: credentials stay in environment variables referenced by
    *name* (`ProviderConfig.api_key_env`), so registry.yaml never carries a
    secret value. An unknown or malformed `byos` block is dropped (``None``)
    rather than half-applied -- the provider then behaves as it did before
    BYOS existed, which is the conservative direction.
    """

    kind: str = "subscription_gateway"
    priority_class: str = "subscribed"
    enabled: bool = True
    adopted_at: str = ""

    @classmethod
    def from_dict(cls, raw: object) -> "ByosMetadata | None":
        if not isinstance(raw, dict):
            return None
        kind = raw.get("kind", "subscription_gateway")
        if kind not in BYOS_KINDS:
            return None
        priority_class = raw.get("priority_class", "subscribed")
        if priority_class not in BYOS_PRIORITY_CLASSES:
            return None
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            return None
        adopted_at = raw.get("adopted_at", "")
        if not isinstance(adopted_at, str):
            return None
        return cls(
            kind=kind, priority_class=priority_class,
            enabled=enabled, adopted_at=adopted_at,
        )

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "priority_class": self.priority_class,
            "enabled": self.enabled,
            "adopted_at": self.adopted_at,
        }


@dataclass
class ProviderConfig:
    name: str
    base_url: str = ""
    upstream_url: str = ""
    api_key: str = ""
    api_key_env: str = ""  # Prefer an environment reference for auto-discovered providers.
    auth_mode: str = "bearer"  # "none" only for explicitly verified keyless endpoints.
    api_keys: list[str] = field(default_factory=list)
    models: list[ModelInfo] = field(default_factory=list)
    auto_refresh: bool = False
    refresh_method: str = "manual"
    prefix: str = ""  # Short prefix for model IDs (e.g. "nv" for nvidia-nim)
    free_tier: FreeTierEvidence = field(default_factory=FreeTierEvidence)
    byos: ByosMetadata | None = None  # PRD-173: set only for BYOS subscription gateways.

    @property
    def effective_key(self) -> str:
        if self.api_keys:
            return self.api_keys[0]
        if self.api_key:
            return self.api_key
        return os.environ.get(self.api_key_env, "") if self.api_key_env else ""

    @property
    def model_prefix(self) -> str:
        """Short prefix for model IDs. Falls back to name if not set."""
        return self.prefix or self.name

    def free_model_ids(self) -> set[str]:
        return {m.id for m in self.models}

    def free_tier_for(self, model: ModelInfo) -> FreeTierEvidence:
        """Return the model override or the provider-level evidence fallback."""
        return model.free_tier if model.free_tier.configured else self.free_tier


class Registry:
    """In-memory registry with save/load."""

    def __init__(self, data: dict | None = None):
        self.providers: dict[str, ProviderConfig] = {}
        if data:
            self._load(data)

    def _load(self, data: dict):
        for name, cfg in data.items():
            if name == "defaults" or not isinstance(cfg, dict):
                continue
            models = [ModelInfo.from_dict(m) for m in cfg.get("models", [])]
            self.providers[name] = ProviderConfig(
                name=name,
                base_url=cfg.get("base_url", ""),
                upstream_url=cfg.get("upstream_url", cfg.get("base_url", "")),
                api_key=cfg.get("api_key", ""),
                api_key_env=cfg.get("api_key_env", ""),
                auth_mode=(
                    "none"
                    if cfg.get(
                        "auth_mode", "none" if name == "opencode-zen-free" else "bearer"
                    ) == "none"
                    else "bearer"
                ),
                api_keys=cfg.get("api_keys", []),
                models=models,
                auto_refresh=cfg.get("auto_refresh", False),
                refresh_method=cfg.get("refresh_method", "manual"),
                prefix=cfg.get("prefix", ""),
                free_tier=FreeTierEvidence.from_dict(cfg.get("free_tier")),
                byos=ByosMetadata.from_dict(cfg.get("byos")),
            )

    def to_dict(self) -> dict:
        out = {}
        for name, p in self.providers.items():
            d = {
                "base_url": p.base_url,
                "auto_refresh": p.auto_refresh,
                "refresh_method": p.refresh_method,
            }
            if p.upstream_url and p.upstream_url != p.base_url:
                d["upstream_url"] = p.upstream_url
            if p.api_key:
                d["api_key"] = p.api_key
            if p.api_key_env:
                d["api_key_env"] = p.api_key_env
            if p.auth_mode != "bearer":
                d["auth_mode"] = p.auth_mode
            if p.api_keys:
                d["api_keys"] = p.api_keys
            if p.prefix:
                d["prefix"] = p.prefix
            if p.byos is not None:
                d["byos"] = p.byos.to_dict()
            if p.free_tier.configured:
                d["free_tier"] = p.free_tier.to_dict(preserve_invalid=True)
            if p.models:
                d["models"] = [
                    m.to_dict(preserve_invalid_evidence=True) for m in p.models
                ]
            out[name] = d
        return out

    def get(self, name: str) -> ProviderConfig | None:
        return self.providers.get(name)

    def update_models(self, name: str, models: list[ModelInfo]) -> bool:
        p = self.providers.get(name)
        if not p:
            return False
        # Sources return the full upstream ID as `id`, while the shipped registry
        # uses short IDs, so matching on `id` alone would drop the evidence.
        previous = {model.id: model for model in p.models}
        by_upstream = {model.effective_upstream_id: model for model in p.models}
        for model in models:
            old = previous.get(model.id) or by_upstream.get(model.effective_upstream_id)
            if old and not model.free_tier.configured:
                model.free_tier = old.free_tier
        p.models = models
        return True

    def add_provider(self, cfg: ProviderConfig):
        self.providers[cfg.name] = cfg

    @classmethod
    def load(cls, path: Path) -> "Registry":
        import yaml
        try:
            with open(path) as f:
                data = yaml.safe_load(f) or {}
        except FileNotFoundError:
            data = {}
        return cls(data)

    def save(self, path: Path):
        import shutil, datetime
        import yaml
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            backup = path.with_suffix(f".yaml.bak-{datetime.datetime.now():%Y%m%d-%H%M%S}")
            shutil.copy2(path, backup)
            try:
                backup.chmod(0o600)
            except OSError:
                pass
            prune_backups(path)
        with open(path, "w") as f:
            yaml.dump(self.to_dict(), f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        try:
            path.chmod(0o600)
        except OSError:
            pass
