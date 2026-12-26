"""Merge a newer shipped registry template into the user's own registry.

``registry.yaml`` is copied from the template once, on first run, so an existing
install never receives later free-tier evidence and ``auto/free`` runs out of
candidates when the copied evidence expires.

The user's registry wins. This only refreshes evidence that is older than the
shipped one and adds entries the template has not offered before. It never
removes anything, and never touches keys, URLs or model settings.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from open_free_router.evidence import FreeTierEvidence, _parse_time
from open_free_router.registry import ModelInfo, ProviderConfig, Registry


def offered_path(registry_path: Path) -> Path:
    """History sits beside its registry: configs may share one data directory."""
    return registry_path.with_name(f"{registry_path.name}.defaults-offered.json")


def _key(provider: str, model: ModelInfo | None = None) -> str:
    return f"{provider}/{model.effective_upstream_id}" if model else provider


def _host(provider: ProviderConfig) -> str:
    return (urlsplit(provider.upstream_url or provider.base_url).hostname or "").lower()


def _newer(shipped: FreeTierEvidence, local: FreeTierEvidence) -> bool:
    if shipped.status() != "verified":
        return False
    checked = _parse_time(local.verified_at)
    if checked is None or checked > datetime.now(timezone.utc):
        return True  # no usable check date, so nothing newer to protect
    # Expired evidence still counts here: an older shipped check must not
    # revive a model the user looked at more recently.
    return _parse_time(shipped.verified_at) > checked


def merge_defaults(
    local: Registry, shipped: Registry, offered: set[str], evidence_only: bool = False
) -> tuple[Registry, dict]:
    """Return a merged copy and a report. ``local`` is left untouched.

    ``offered`` holds what earlier merges already added. An entry in it that is
    missing locally was removed since and must not come back.
    """
    merged = copy.deepcopy(local)
    report: dict[str, list[str]] = {
        "evidence_updated": [], "models_added": [], "providers_added": [],
        "removed_since": [], "different_upstream": [], "no_longer_shipped": [],
    }
    for name, source in shipped.providers.items():
        target = merged.providers.get(name)
        if target is None:
            if name in offered:
                report["removed_since"].append(name)
            elif not evidence_only:
                merged.add_provider(copy.deepcopy(source))
                report["providers_added"].append(name)
            continue
        if _host(target) != _host(source):
            # Same name, another service: the shipped evidence is not about it.
            report["different_upstream"].append(name)
            continue
        if _newer(source.free_tier, target.free_tier):
            target.free_tier = source.free_tier
            report["evidence_updated"].append(name)
        by_id = {model.effective_upstream_id: model for model in target.models}
        short_ids = {model.id for model in target.models}
        for model in source.models:
            existing = by_id.get(model.effective_upstream_id)
            key = _key(name, model)
            if existing is not None:
                if _newer(model.free_tier, target.free_tier_for(existing)):
                    existing.free_tier = model.free_tier
                    report["evidence_updated"].append(key)
            elif key in offered:
                report["removed_since"].append(key)
            elif not evidence_only and model.id not in short_ids:
                target.models.append(copy.deepcopy(model))
                report["models_added"].append(key)

    shipped_keys = shipped_entries(shipped)
    for name, provider in local.providers.items():
        for key in [name, *(_key(name, model) for model in provider.models)]:
            if key in offered and key not in shipped_keys:
                report["no_longer_shipped"].append(key)
    return merged, report


def shipped_entries(shipped: Registry) -> set[str]:
    return {
        key for name, provider in shipped.providers.items()
        for key in [name, *(_key(name, model) for model in provider.models)]
    }


def load_offered(path: Path) -> set[str]:
    """Read what earlier merges offered; a damaged file must not look empty.

    Treating it as empty would bring back everything the user deleted.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise ValueError(f"cannot read {path}: expected a list of names")
    return set(raw)


def save_offered(path: Path, offered: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(sorted(offered), handle, ensure_ascii=False, indent=1)
        os.replace(temporary, path)
    except OSError:
        Path(temporary).unlink(missing_ok=True)
        raise
