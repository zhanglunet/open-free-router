"""Deterministic route planning for explicit and virtual model IDs.

This module deliberately contains no network I/O.  It turns a requested model
into an ordered, bounded candidate list that the proxy executor can consume.
Keeping planning separate makes route decisions explainable and lets every wire
protocol share the same behaviour.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import math
from typing import Iterable

from open_free_router.costing import CostConfig, cost_factor, credential_slots, excluded_by_cost
from open_free_router.failover import bounded_bool as _policy_bool
from open_free_router.failover import bounded_number as _policy_number
from open_free_router.latency import (
    LatencyConfig,
    latency_dimension,
)
from open_free_router.registry import ModelInfo, ProviderConfig, Registry, codex_model_alias
from open_free_router.scoring import (
    DEFAULT_WEIGHTS,
    CandidateScore,
    FactorScore,
    ScoringConfig,
    score_candidate,
)


BUILTIN_ALIASES = ("auto", "auto/coding", "auto/fast", "auto/free")

# PRD-059/T1 §4.2: policy-level dimension weights for the final score.
POLICY_WEIGHT_DEFAULTS = {"quality": 0.5, "cost": 0.3, "latency": 0.2}
# PRD-059/T1 §4.1: the four factors that make up the quality dimension.
QUALITY_FACTOR_NAMES = ("health", "success_rate", "capability", "free_evidence")


def _parse_policy_weights(raw: object) -> dict[str, float]:
    """Parse routing.policy.weights; T1 §4.2 defaults, auto-normalized."""
    source = raw if isinstance(raw, dict) else {}
    weights = {}
    for name, default in POLICY_WEIGHT_DEFAULTS.items():
        try:
            value = float(source.get(name, default))
        except (TypeError, ValueError, OverflowError):
            value = default
        weights[name] = value if math.isfinite(value) and value >= 0 else default
    total = sum(weights.values())
    if total <= 0:
        return dict(POLICY_WEIGHT_DEFAULTS)
    return {name: value / total for name, value in weights.items()}


def _bounded_policy_number(value: object, default: float) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) and 0.0 <= number <= 1.0 else default


def _quality_dimension(score: CandidateScore, missing_default: float) -> float:
    """T1 §4.1 quality dimension from the four quality factors, renormalized."""
    numerator = 0.0
    denominator = 0.0
    for name in QUALITY_FACTOR_NAMES:
        weight = DEFAULT_WEIGHTS[name]
        numerator += score.factors[name].value * weight
        denominator += weight
    if denominator <= 0:
        return missing_default
    return numerator / denominator


@dataclass(frozen=True)
class RoutingDiagnostic:
    severity: str
    code: str
    path: str
    message: str
    fix: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "severity": self.severity,
            "code": self.code,
            "path": self.path,
            "message": self.message,
            "fix": self.fix,
        }


@dataclass(frozen=True)
class AliasRule:
    candidates: tuple[str, ...] = ()
    require_tool_calling: bool = False


@dataclass(frozen=True)
class RoutingConfig:
    """Validated routing settings with compatibility-safe defaults."""

    aliases: dict[str, AliasRule] = field(default_factory=dict)
    fallback_enabled: bool = True
    max_attempts: int = 3
    explicit_model_fallback: bool = False
    scoring: ScoringConfig = field(default_factory=ScoringConfig)
    # PRD-059/T1 §4.2: policy-level dimension weights for the final score.
    policy_weights: dict[str, float] = field(
        default_factory=lambda: dict(POLICY_WEIGHT_DEFAULTS)
    )
    cost_downgrade_threshold: float = 0.10
    cost_downgrade_factor: float = 0.5
    # PRD-059/T1 §4.1: realtime TTFB sampling (switchable, bounded window).
    latency_enabled: bool = True
    latency_window_size: int = 100
    # PRD-059/T1 §2: retry, backoff and timeout policy (T4: yaml-driven).
    retry_same_candidate_on_429: bool = True
    retry_after_max_seconds: float = 120.0
    backoff_base_seconds: float = 1.0
    backoff_factor: float = 2.0
    backoff_cap_seconds: float = 30.0
    backoff_jitter: float = 0.25
    connect_timeout_seconds: float = 10.0
    ttfb_timeout_seconds: float = 30.0
    switch_timeout_seconds: float = 10.0
    request_timeout_seconds: float = 120.0
    total_budget_seconds: float = 300.0

    @classmethod
    def from_dict(cls, raw: dict | None) -> "RoutingConfig":
        raw = raw if isinstance(raw, dict) else {}
        aliases: dict[str, AliasRule] = {}
        aliases_raw = raw.get("aliases") or {}
        if not isinstance(aliases_raw, dict):
            aliases_raw = {}
        for name, value in aliases_raw.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(value, dict):
                continue
            candidates = tuple(
                item.strip()
                for item in (value.get("candidates") or [])
                if isinstance(item, str) and item.strip()
            )
            require = value.get("require") or {}
            aliases[name.strip()] = AliasRule(
                candidates=candidates,
                require_tool_calling=bool(
                    isinstance(require, dict) and require.get("tool_calling", False)
                ),
            )

        fallback = raw.get("fallback") or {}
        if not isinstance(fallback, dict):
            fallback = {}
        try:
            max_attempts = int(fallback.get("max_attempts", 3))
        except (TypeError, ValueError):
            max_attempts = 3
        max_attempts = min(10, max(1, max_attempts))
        policy = raw.get("policy") or {}
        if not isinstance(policy, dict):
            policy = {}
        latency_enabled = policy.get("latency_enabled", True)
        if not isinstance(latency_enabled, bool):
            latency_enabled = True
        try:
            latency_window_size = int(policy.get("latency_window_size", 100))
        except (TypeError, ValueError, OverflowError):
            latency_window_size = 100
        latency_window_size = min(10000, max(1, latency_window_size))
        # PRD-059/T1 §2: retry/backoff/timeout knobs. Out-of-range values fall
        # back to the documented defaults with a warning (T1 §7).
        retry_same_candidate_on_429 = _policy_bool(
            policy.get("retry_same_candidate_on_429"), True,
            "routing.policy.retry_same_candidate_on_429")
        retry_after_max_seconds = _policy_number(
            policy.get("retry_after_max_seconds"), 120.0, 0, 3600,
            "routing.policy.retry_after_max_seconds")
        backoff_base_seconds = _policy_number(
            policy.get("backoff_base_seconds"), 1.0, 0, 10,
            "routing.policy.backoff_base_seconds")
        backoff_factor = _policy_number(
            policy.get("backoff_factor"), 2.0, 1, 4,
            "routing.policy.backoff_factor")
        backoff_cap_seconds = _policy_number(
            policy.get("backoff_cap_seconds"), 30.0, 1, 300,
            "routing.policy.backoff_cap_seconds")
        backoff_jitter = _policy_number(
            policy.get("backoff_jitter"), 0.25, 0, 0.5,
            "routing.policy.backoff_jitter")
        connect_timeout_seconds = _policy_number(
            policy.get("connect_timeout_seconds"), 10.0, 1, 120,
            "routing.policy.connect_timeout_seconds")
        ttfb_timeout_seconds = _policy_number(
            policy.get("ttfb_timeout_seconds"), 30.0, 1, 600,
            "routing.policy.ttfb_timeout_seconds")
        switch_timeout_seconds = _policy_number(
            policy.get("switch_timeout_seconds"), 10.0, 1, 600,
            "routing.policy.switch_timeout_seconds")
        request_timeout_seconds = _policy_number(
            policy.get("request_timeout_seconds"), 120.0, 5, 3600,
            "routing.policy.request_timeout_seconds")
        total_budget_seconds = _policy_number(
            policy.get("total_budget_seconds"), 300.0, 10, 3600,
            "routing.policy.total_budget_seconds")
        return cls(
            aliases=aliases,
            fallback_enabled=bool(fallback.get("enabled", True)),
            max_attempts=max_attempts,
            explicit_model_fallback=bool(fallback.get("explicit_model", False)),
            scoring=ScoringConfig.from_dict(raw.get("scoring", {})),
            policy_weights=_parse_policy_weights(policy.get("weights")),
            cost_downgrade_threshold=_bounded_policy_number(
                policy.get("cost_downgrade_threshold"), 0.10
            ),
            cost_downgrade_factor=_bounded_policy_number(
                policy.get("cost_downgrade_factor"), 0.5
            ),
            latency_enabled=latency_enabled,
            latency_window_size=latency_window_size,
            retry_same_candidate_on_429=retry_same_candidate_on_429,
            retry_after_max_seconds=retry_after_max_seconds,
            backoff_base_seconds=backoff_base_seconds,
            backoff_factor=backoff_factor,
            backoff_cap_seconds=backoff_cap_seconds,
            backoff_jitter=backoff_jitter,
            connect_timeout_seconds=connect_timeout_seconds,
            ttfb_timeout_seconds=ttfb_timeout_seconds,
            switch_timeout_seconds=switch_timeout_seconds,
            request_timeout_seconds=request_timeout_seconds,
            total_budget_seconds=total_budget_seconds,
        )


@dataclass(frozen=True)
class RouteTarget:
    provider_name: str
    provider: ProviderConfig
    model: ModelInfo

    @property
    def canonical_id(self) -> str:
        return f"{self.provider.model_prefix}/{self.model.id}"

    @property
    def upstream_model_id(self) -> str:
        return self.model.effective_upstream_id

    @property
    def byos_class(self) -> str:
        """PRD-173/T3 (T1 §4.1): the bucket this target sorts into.

        Providers carrying a registry ``byos`` block use its
        ``priority_class`` ("subscribed" for BYOS subscription gateways);
        every other provider — the regular free-tier fleet — is "free".
        """
        if self.provider.byos is not None:
            return self.provider.byos.priority_class
        return "free"


@dataclass(frozen=True)
class RoutePlan:
    requested_model: str
    strategy: str
    candidates: tuple[RouteTarget, ...]
    rejected: tuple[dict[str, str], ...] = ()
    scores: tuple[CandidateScore, ...] = ()

    @property
    def selected(self) -> RouteTarget | None:
        return self.candidates[0] if self.candidates else None

    def explain(self) -> dict:
        return {
            "requested_model": self.requested_model,
            "strategy": self.strategy,
            "candidates": [target.canonical_id for target in self.candidates],
            # PRD-173/T3 (T1 §4.1): per-candidate bucket label. Purely
            # additive — every pre-existing key keeps its exact shape.
            "byos_class": {
                target.canonical_id: target.byos_class for target in self.candidates
            },
            "selected": self.selected.canonical_id if self.selected else None,
            "rejected": list(self.rejected),
            "scoring": {
                "enabled": bool(self.scores),
                "candidates": [score.to_dict() for score in self.scores],
            },
        }


def _subscribed_first(candidates: list[RouteTarget]) -> list[RouteTarget]:
    """PRD-173/T3 (T1 §4.2): one stable subscribed-first bucketing pass.

    Runs *after* the strategy (priority order or scoring) has produced its
    sequence: the ``subscribed`` bucket moves to the front as a whole and the
    relative order inside each bucket is preserved exactly. With no
    ``subscribed`` candidate this is an identity function, so free-only
    registries behave byte-for-byte as before. Fallback rules (PRD-059
    triggers, backoff, circuit breaking) are untouched — this only changes
    the initial queue order, and the plan keeps its original strategy name
    so no failover-ledger vocabulary is polluted.
    """
    subscribed = [target for target in candidates if target.byos_class == "subscribed"]
    if not subscribed:
        return candidates
    others = [target for target in candidates if target.byos_class != "subscribed"]
    return subscribed + others


def _spread_providers(candidates: list[RouteTarget]) -> list[RouteTarget]:
    """Take one model per provider in turn, keeping each provider's own order.

    Models of one provider usually share a key, so its timeout or spent quota
    takes them all out together. The plan is cut to ``max_attempts``; without
    this, one provider listing enough models fills it and nothing is left to
    fall back to. The first candidate never changes.
    """
    taken: dict[str, int] = {}
    turns = []
    for target in candidates:
        turns.append(taken.get(target.provider_name, 0))
        taken[target.provider_name] = turns[-1] + 1
    return [target for _, target in sorted(zip(turns, candidates), key=lambda row: row[0])]


class RoutePlanner:
    """Build deterministic plans from registry order and explicit rules."""

    def __init__(
        self,
        registry: Registry,
        config: RoutingConfig | dict | None = None,
        prefer_subscribed: bool = False,
    ):
        self.registry = registry
        self.config = config if isinstance(config, RoutingConfig) else RoutingConfig.from_dict(config)
        # PRD-173/T3 (T1 §4.2): the config.yaml `byos.prefer_subscribed`
        # switch, wired in by the serve/proxy layer. False (the default)
        # keeps every plan byte-identical to the pre-BYOS behaviour.
        self.prefer_subscribed = bool(prefer_subscribed)

    def virtual_model_ids(self) -> tuple[str, ...]:
        custom = tuple(name for name in self.config.aliases if name not in BUILTIN_ALIASES)
        return BUILTIN_ALIASES + custom

    def _targets(self) -> Iterable[RouteTarget]:
        for provider_name, provider in self.registry.providers.items():
            for model in provider.models:
                yield RouteTarget(provider_name, provider, model)

    @staticmethod
    def _matches(target: RouteTarget, model_id: str) -> bool:
        model = target.model
        provider = target.provider
        return model_id in {
            model.id,
            f"{provider.model_prefix}/{model.id}",
            model.effective_upstream_id,
            f"{provider.name}/{model.effective_upstream_id}",
            codex_model_alias(provider.model_prefix, model.id),
        }

    def resolve_explicit(self, model_id: str) -> RouteTarget | None:
        for target in self._targets():
            if self._matches(target, model_id):
                return target
        return None

    def plan(
        self,
        requested_model: str,
        signals: dict[str, dict] | None = None,
        resilience=None,
        latency_store=None,
    ) -> RoutePlan:
        """Build a route plan.

        ``resilience`` is an optional ``ResilienceManager`` (or compatible
        stub exposing ``can_attempt``).  When given, candidates whose every
        credential slot is blocked (quota exhausted, cooling down, circuit
        open, …) are excluded up front — PRD-059/T1 §4.4 — instead of wasting
        a candidate slot the executor would reject anyway.

        ``latency_store`` is an optional ``LatencyStore`` (PRD-059/T3).  When
        given and sampling is enabled, the latency dimension uses the
        realtime sliding-window p50 for each candidate; otherwise it falls
        back to the probe-snapshot latency factor (T1 §4.2).
        """
        if requested_model not in self.virtual_model_ids():
            target = self.resolve_explicit(requested_model)
            return RoutePlan(
                requested_model=requested_model,
                strategy="explicit",
                candidates=(target,) if target else (),
            )

        rule = self.config.aliases.get(requested_model)
        require_tools = requested_model == "auto/coding"
        if rule and rule.candidates:
            require_tools = require_tools or rule.require_tool_calling
            source: list[RouteTarget] = []
            rejected: list[dict[str, str]] = []
            for reference in rule.candidates:
                target = self.resolve_explicit(reference)
                if target:
                    source.append(target)
                else:
                    rejected.append({"model": reference, "reason": "not_registered"})
        else:
            if rule:
                require_tools = require_tools or rule.require_tool_calling
            source = list(self._targets())
            rejected = []

        candidates: list[RouteTarget] = []
        seen: set[tuple[str, str]] = set()
        for target in source:
            if require_tools and not target.model.tool_calling:
                rejected.append({"model": target.canonical_id, "reason": "tool_calling_required"})
                continue
            # PRD-173/T3 (T1 §3.5): a BYOS provider with registry
            # `byos.enabled: false` has left sorting and probing, so it must
            # never be subscribed-bucketed to the front. The existing
            # rejected channel carries the fact — no new field names.
            if target.provider.byos is not None and not target.provider.byos.enabled:
                rejected.append({"model": target.canonical_id, "reason": "byos_disabled"})
                continue
            if requested_model == "auto/free":
                evidence_status = target.provider.free_tier_for(target.model).status()
                if evidence_status != "verified":
                    rejected.append({
                        "model": target.canonical_id,
                        "reason": f"free_evidence_{evidence_status}",
                    })
                    continue
            identity = (target.provider_name, target.upstream_model_id)
            if identity in seen:
                continue
            seen.add(identity)
            candidates.append(target)

        if resilience is not None:
            # PRD-059/T1 §4.4: drop candidates the resilience manager already
            # blocks (credits exhausted, 429 cooldown, circuit open).  The
            # verdict comes straight from can_attempt — no new classification.
            kept: list[RouteTarget] = []
            for target in candidates:
                excluded, reason = excluded_by_cost(target, resilience)
                if excluded:
                    rejected.append({"model": target.canonical_id, "reason": reason})
                else:
                    kept.append(target)
            candidates = kept

        # The list is cut to max_attempts below, so providers without a
        # key must not take slots from ones that can be tried. With no
        # configured provider at all, keep them: the executor turns that
        # into the "run setup" error.
        configured = [
            target for target in candidates
            if target.provider.auth_mode == "none" or credential_slots(target.provider)
        ]
        if configured:
            ready = {id(target) for target in configured}
            rejected.extend(
                {"model": target.canonical_id, "reason": "credential_missing"}
                for target in candidates if id(target) not in ready
            )
            candidates = configured

        scores: tuple[CandidateScore, ...] = ()
        score_by_model: dict[str, CandidateScore] = {}
        if self.config.scoring.enabled:
            cost_config = CostConfig(
                downgrade_threshold=self.config.cost_downgrade_threshold,
                downgrade_factor=self.config.cost_downgrade_factor,
                missing_default=self.config.scoring.missing_default,
            )
            latency_config = LatencyConfig.from_routing(self.config)
            policy = self.config.policy_weights
            scored = []
            for order, target in enumerate(candidates):
                target_signals = dict((signals or {}).get(target.provider_name, {}))
                target_signals.update((signals or {}).get(target.canonical_id, {}))
                base = score_candidate(
                    target, requested_model, self.config.scoring, target_signals, require_tools
                )
                # PRD-059/T1 §4.1–§4.2: three explainable dimensions.
                quality = _quality_dimension(base, self.config.scoring.missing_default)
                cost_value, cost_source = cost_factor(
                    target_signals.get("quota"), cost_config
                )
                if target_signals.get("quota") is None:
                    cost_source = target_signals.get("quota_source", cost_source)
                # PRD-059/T3: realtime p50 when sampling is on and data exists;
                # otherwise the probe-snapshot latency factor (T1 §4.2).
                latency_value, latency_source = latency_dimension(
                    target,
                    latency_store,
                    latency_config,
                    base.factors["latency"].value,
                    base.factors["latency"].source,
                )
                total = (
                    policy["quality"] * quality
                    + policy["cost"] * cost_value
                    + policy["latency"] * latency_value
                )
                factors = {
                    "quality": FactorScore(
                        round(quality, 6), round(policy["quality"], 6),
                        round(policy["quality"] * quality, 6), "scoring_v1",
                    ),
                    "cost": FactorScore(
                        cost_value, round(policy["cost"], 6),
                        round(policy["cost"] * cost_value, 6), cost_source,
                    ),
                    "latency": FactorScore(
                        round(latency_value, 6), round(policy["latency"], 6),
                        round(policy["latency"] * latency_value, 6),
                        latency_source,
                    ),
                }
                combined = CandidateScore(target.canonical_id, round(total, 6), factors)
                scored.append((combined.total, order, target, combined))
            scored.sort(key=lambda row: (-row[0], row[1]))
            candidates = [row[2] for row in scored]
            score_by_model = {row[3].model: row[3] for row in scored}

        if not (rule and rule.candidates):
            # A list the user wrote is an order the user chose.
            candidates = _spread_providers(candidates)

        if self.prefer_subscribed:
            # PRD-173/T3 (T1 §4.2): stable bucketing applied after the
            # strategy has spoken; explicit requests never reach this point.
            candidates = _subscribed_first(candidates)

        if score_by_model:
            # Re-align scores with the final candidate order (a no-op while
            # scoring is off or bucketing moved nothing).
            scores = tuple(
                score_by_model[target.canonical_id]
                for target in candidates[:self.config.max_attempts]
            )

        return RoutePlan(
            requested_model=requested_model,
            strategy="scored" if self.config.scoring.enabled else "priority",
            candidates=tuple(candidates[:self.config.max_attempts]),
            rejected=tuple(rejected),
            scores=scores,
        )


def diagnose_routing_config(raw: object, registry: Registry) -> list[RoutingDiagnostic]:
    """Return actionable diagnostics for values the compatibility parser normalizes."""
    issues: list[RoutingDiagnostic] = []

    def add(severity: str, code: str, path: str, message: str, fix: str = ""):
        issues.append(RoutingDiagnostic(severity, code, path, message, fix))

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        add(
            "error", "routing_not_mapping", "routing",
            "routing 必须是 YAML 对象，当前配置会被忽略。",
            "将 routing 改为对象；运行 `open-free-router route explain auto` 复查",
        )
        return issues

    fallback = raw.get("fallback", {})
    if not isinstance(fallback, dict):
        add("error", "fallback_not_mapping", "routing.fallback", "fallback 必须是 YAML 对象。")
    else:
        attempts = fallback.get("max_attempts", 3)
        parsed_attempts = attempts if type(attempts) is int else 0
        if not 1 <= parsed_attempts <= 10:
            add(
                "error", "invalid_max_attempts", "routing.fallback.max_attempts",
                "max_attempts 必须是 1 到 10 的整数；当前运行时会回退到安全范围。",
                "把 routing.fallback.max_attempts 设置为 3",
            )
        for key in ("enabled", "explicit_model"):
            if key in fallback and not isinstance(fallback[key], bool):
                add(
                    "error", "invalid_boolean", f"routing.fallback.{key}",
                    f"{key} 必须写为 true 或 false，不能使用字符串。",
                    f"把 routing.fallback.{key} 改为 true 或 false",
                )
        if fallback.get("explicit_model") is True:
            add(
                "warning", "explicit_fallback_enabled", "routing.fallback.explicit_model",
                "显式模型允许静默换模，响应能力和数据处理方可能发生变化。",
                "如不需要显式换模，将 routing.fallback.explicit_model 设置为 false",
            )

    scoring = raw.get("scoring", {})
    if not isinstance(scoring, dict):
        add("error", "scoring_not_mapping", "routing.scoring", "scoring 必须是 YAML 对象。")
    else:
        if "enabled" in scoring and not isinstance(scoring["enabled"], bool):
            add(
                "error", "invalid_boolean", "routing.scoring.enabled",
                "enabled 必须写为 true 或 false；无效值会保持关闭。",
                "把 routing.scoring.enabled 设置为 true 或 false",
            )
        weights = scoring.get("weights", {})
        if not isinstance(weights, dict):
            add("error", "weights_not_mapping", "routing.scoring.weights", "weights 必须是 YAML 对象。")
        else:
            defaults = ScoringConfig().weights
            total = sum(value for name, value in defaults.items() if name not in weights)
            for name, value in weights.items():
                path = f"routing.scoring.weights.{name}"
                if name not in defaults:
                    add("warning", "unknown_score_factor", path, f"未知评分因子 {name} 会被忽略。")
                    continue
                try:
                    parsed = float(value)
                except (TypeError, ValueError, OverflowError):
                    parsed = -1.0
                if not math.isfinite(parsed) or parsed < 0:
                    add("error", "invalid_score_weight", path, "评分权重必须是非负有限数字。")
                else:
                    total += parsed
            if weights and total <= 0:
                add(
                    "error", "zero_score_weights", "routing.scoring.weights",
                    "已配置评分权重的总和必须大于 0。",
                )
        if "missing_default" in scoring:
            try:
                missing = float(scoring["missing_default"])
            except (TypeError, ValueError, OverflowError):
                missing = -1.0
            if not math.isfinite(missing) or not 0 <= missing <= 1:
                add(
                    "error", "invalid_missing_default", "routing.scoring.missing_default",
                    "缺失值默认分必须在 0 到 1 之间。",
                )
        try:
            good = float(scoring.get("latency_good_ms", 500))
            bad = float(scoring.get("latency_bad_ms", 10000))
        except (TypeError, ValueError, OverflowError):
            good, bad = -1.0, -1.0
        if not all(math.isfinite(value) for value in (good, bad)) or good < 0 or bad <= good:
            add(
                "error", "invalid_latency_bounds", "routing.scoring",
                "latency_good_ms 必须非负，latency_bad_ms 必须更大。",
            )

    policy = raw.get("policy", {})
    if not isinstance(policy, dict):
        add("error", "policy_not_mapping", "routing.policy", "policy 必须是 YAML 对象。")
    else:
        weights = policy.get("weights", {})
        if not isinstance(weights, dict):
            add(
                "error", "policy_weights_not_mapping", "routing.policy.weights",
                "weights 必须是 YAML 对象。",
            )
        else:
            defaults = dict(POLICY_WEIGHT_DEFAULTS)
            total = sum(value for name, value in defaults.items() if name not in weights)
            for name, value in weights.items():
                path = f"routing.policy.weights.{name}"
                if name not in defaults:
                    add("warning", "unknown_policy_factor", path, f"未知选路维度 {name} 会被忽略。")
                    continue
                try:
                    parsed = float(value)
                except (TypeError, ValueError, OverflowError):
                    parsed = -1.0
                if not math.isfinite(parsed) or parsed < 0:
                    add("error", "invalid_policy_weight", path, "选路维度权重必须是非负有限数字。")
                else:
                    total += parsed
            if weights and total <= 0:
                add(
                    "error", "zero_policy_weights", "routing.policy.weights",
                    "选路维度权重总和必须大于 0。",
                )
        for key in ("cost_downgrade_threshold", "cost_downgrade_factor"):
            if key in policy:
                try:
                    parsed = float(policy[key])
                except (TypeError, ValueError, OverflowError):
                    parsed = -1.0
                if not math.isfinite(parsed) or not 0.0 <= parsed <= 1.0:
                    add(
                        "error", "invalid_cost_policy_value", f"routing.policy.{key}",
                        f"{key} 必须在 0 到 1 之间。",
                    )
        if "latency_enabled" in policy and not isinstance(policy["latency_enabled"], bool):
            add(
                "error", "invalid_boolean", "routing.policy.latency_enabled",
                "latency_enabled 必须写为 true 或 false；无效值会保持开启实时采样。",
                "把 routing.policy.latency_enabled 设置为 true 或 false",
            )
        if "latency_window_size" in policy:
            try:
                parsed = int(policy["latency_window_size"])
            except (TypeError, ValueError, OverflowError):
                parsed = 0
            if parsed < 1 or parsed > 10000:
                add(
                    "error", "invalid_latency_window", "routing.policy.latency_window_size",
                    "latency_window_size 必须是 1 到 10000 的整数；当前运行时会回退到 100。",
                    "把 routing.policy.latency_window_size 设置为 100",
                )
        # PRD-059/T4: retry/backoff/timeout policy knobs (T1 §2, §7).
        if "retry_same_candidate_on_429" in policy and not isinstance(
            policy["retry_same_candidate_on_429"], bool
        ):
            add(
                "error", "invalid_boolean", "routing.policy.retry_same_candidate_on_429",
                "retry_same_candidate_on_429 必须写为 true 或 false；无效值会保持开启同候选重试。",
                "把 routing.policy.retry_same_candidate_on_429 设置为 true 或 false",
            )
        for key, low, high, default in (
            ("retry_after_max_seconds", 0, 3600, 120),
            ("backoff_base_seconds", 0, 10, 1.0),
            ("backoff_factor", 1, 4, 2.0),
            ("backoff_cap_seconds", 1, 300, 30),
            ("backoff_jitter", 0, 0.5, 0.25),
            ("connect_timeout_seconds", 1, 120, 10),
            ("ttfb_timeout_seconds", 1, 600, 30),
            ("switch_timeout_seconds", 1, 600, 10),
            ("request_timeout_seconds", 5, 3600, 120),
            ("total_budget_seconds", 10, 3600, 300),
        ):
            if key in policy:
                try:
                    parsed = float(policy[key])
                except (TypeError, ValueError, OverflowError):
                    parsed = float("nan")
                if not math.isfinite(parsed) or not low <= parsed <= high:
                    add(
                        "error", "invalid_failover_policy_value", f"routing.policy.{key}",
                        f"{key} 必须在 {low} 到 {high} 之间；当前运行时会回退到 {default}。",
                        f"把 routing.policy.{key} 设置为 {default}",
                    )
        try:
            total_b = float(policy.get("total_budget_seconds", 300))
            request_b = float(policy.get("request_timeout_seconds", 120))
        except (TypeError, ValueError, OverflowError):
            total_b, request_b = 300.0, 120.0
        if (
            math.isfinite(total_b) and math.isfinite(request_b)
            and total_b < request_b
        ):
            add(
                "warning", "total_budget_below_request_timeout", "routing.policy.total_budget_seconds",
                "total_budget_seconds 小于单次请求超时，故障转移可能在第一次尝试后就被总预算截断。",
                "把 routing.policy.total_budget_seconds 设为不小于 request_timeout_seconds",
            )

    aliases = raw.get("aliases", {})
    if not isinstance(aliases, dict):
        add(
            "error", "aliases_not_mapping", "routing.aliases",
            "aliases 必须是按别名命名的 YAML 对象，当前内容会被忽略。",
            "运行 `open-free-router models` 查看可用模型 ID",
        )
        return issues

    planner = RoutePlanner(registry, raw)
    for name, value in aliases.items():
        path = f"routing.aliases.{name}"
        if not isinstance(name, str) or not name.strip():
            add("error", "invalid_alias_name", path, "路由别名不能为空。")
            continue
        if not isinstance(value, dict):
            add("error", "alias_not_mapping", path, "别名规则必须是 YAML 对象。")
            continue
        candidates = value.get("candidates", [])
        if candidates is not None and not isinstance(candidates, list):
            add(
                "error", "candidates_not_list", f"{path}.candidates",
                "candidates 必须是模型 ID 数组。", "运行 `open-free-router models` 查看有效 ID",
            )
            continue
        candidates = candidates or []
        seen: set[str] = set()
        for index, candidate in enumerate(candidates):
            candidate_path = f"{path}.candidates[{index}]"
            if not isinstance(candidate, str) or not candidate.strip():
                add("error", "invalid_candidate", candidate_path, "候选模型 ID 必须是非空字符串。")
                continue
            candidate = candidate.strip()
            if candidate in seen:
                add("warning", "duplicate_candidate", candidate_path, f"候选 {candidate} 重复，将被去重。")
            seen.add(candidate)
            if candidate == name or candidate in aliases:
                add(
                    "error", "alias_candidate_reference", candidate_path,
                    "候选必须引用真实注册表模型，不能引用路由别名。",
                    "运行 `open-free-router models` 查看有效 ID",
                )
            elif planner.resolve_explicit(candidate) is None:
                add(
                    "error", "candidate_not_registered", candidate_path,
                    f"候选 {candidate} 未在 registry.yaml 中注册。",
                    "运行 `open-free-router models` 查看有效 ID",
                )
        require = value.get("require", {})
        if require is not None and not isinstance(require, dict):
            add("error", "require_not_mapping", f"{path}.require", "require 必须是 YAML 对象。")
        elif isinstance(require, dict) and "tool_calling" in require and not isinstance(require["tool_calling"], bool):
            add(
                "error", "invalid_boolean", f"{path}.require.tool_calling",
                "tool_calling 必须写为 true 或 false。",
            )

    for alias in planner.virtual_model_ids():
        plan = planner.plan(alias)
        if not plan.candidates:
            severity = "error" if alias in aliases else "warning"
            add(
                severity, "no_eligible_candidates", f"routing.aliases.{alias}",
                f"路由 {alias} 没有可用候选。",
                f"运行 `open-free-router route explain {alias}` 查看过滤原因",
            )
            continue
        missing = sorted({
            target.provider_name for target in plan.candidates
            if target.provider.auth_mode != "none" and not target.provider.effective_key
        })
        ready = [
            target for target in plan.candidates
            if target.provider.auth_mode == "none" or target.provider.effective_key
        ]
        if missing:
            severity = "warning" if ready or alias not in aliases else "error"
            code = "candidates_missing_credentials" if ready else "no_credential_candidates"
            add(
                severity, code, f"routing.aliases.{alias}",
                f"路由候选包含未配置凭据的提供商：{', '.join(missing)}。",
                "运行 `open-free-router setup` 配置凭据",
            )
    return issues

