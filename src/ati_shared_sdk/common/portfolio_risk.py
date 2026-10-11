"""U3 risk subject/phase contracts and fail-closed legacy migration."""

from __future__ import annotations

from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_SCOPES
from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    _require_text,
    canonical_runtime_payload,
    compute_runtime_contract_hash,
)

RiskSubjectScope = Literal[
    "system",
    "account_portfolio",
    "strategy_portfolio",
    "asset",
    "position_group",
    "order_intent",
]
RiskEvaluationPhase = Literal[
    "pre_trade",
    "pending_order",
    "post_fill",
    "continuous",
    "exit",
    "scheduled",
    "recovery",
]
RiskRuleAction = Literal["allow", "degrade", "block", "halt", "mitigate"]


class RiskSubjectRefV1(UnifiedRuntimeModel):
    schema_version: Literal["risk-subject-ref.v1"] = Field(alias="schemaVersion")
    subject_scope: RiskSubjectScope = Field(alias="subjectScope")
    subject_id: str = Field(alias="subjectId")
    account_id: str | None = Field(default=None, alias="accountId")
    deployment_id: str | None = Field(default=None, alias="deploymentId")
    instrument_id: str | None = Field(default=None, alias="instrumentId")
    position_group_id: str | None = Field(default=None, alias="positionGroupId")
    order_intent_id: str | None = Field(default=None, alias="orderIntentId")

    @field_validator(
        "subject_id",
        "account_id",
        "deployment_id",
        "instrument_id",
        "position_group_id",
        "order_intent_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_identifier(value, info.field_name)

    @model_validator(mode="after")
    def _validate_subject_identity(self) -> "RiskSubjectRefV1":
        required_by_scope = {
            "account_portfolio": ("account_id",),
            "strategy_portfolio": ("account_id", "deployment_id"),
            "asset": ("account_id", "instrument_id"),
            "position_group": ("account_id", "deployment_id", "position_group_id"),
            "order_intent": ("account_id", "deployment_id", "order_intent_id"),
        }
        missing = [
            field_name
            for field_name in required_by_scope.get(self.subject_scope, ())
            if getattr(self, field_name) is None
        ]
        if missing:
            raise UnifiedRuntimeContractError(
                f"{self.subject_scope} risk subject requires {', '.join(missing)}"
            )
        if self.subject_scope == "system" and any(
            value is not None
            for value in (
                self.account_id,
                self.deployment_id,
                self.instrument_id,
                self.position_group_id,
                self.order_intent_id,
            )
        ):
            raise UnifiedRuntimeContractError(
                "system risk subject must not carry account/strategy/asset/order identity"
            )
        return self


class PortfolioRiskRuleV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-risk-rule.v1"] = Field(alias="schemaVersion")
    rule_id: str = Field(alias="ruleId")
    rule_type: str = Field(alias="ruleType")
    subject_scope: RiskSubjectScope = Field(alias="subjectScope")
    phase: RiskEvaluationPhase
    action: RiskRuleAction
    hard_constraint: bool = Field(default=True, alias="hardConstraint")
    params: dict[str, Any] = Field(default_factory=dict)
    source_policy_id: str = Field(alias="sourcePolicyId")
    source_policy_version: str = Field(alias="sourcePolicyVersion")
    enabled: bool = True

    @field_validator("rule_id", "rule_type", "source_policy_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("source_policy_version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "sourcePolicyVersion")

    @field_validator("params", mode="before")
    @classmethod
    def _canonicalize_params(cls, value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            raise UnifiedRuntimeContractError("risk rule params must be an object")
        canonical = canonical_runtime_payload(value)
        if not isinstance(canonical, dict):
            raise UnifiedRuntimeContractError("risk rule params must canonicalize to an object")
        return canonical

    @model_validator(mode="after")
    def _validate_hard_constraint_action(self) -> "PortfolioRiskRuleV1":
        if self.hard_constraint and self.action in {"allow", "degrade"}:
            raise UnifiedRuntimeContractError(
                "hard portfolio risk constraint must block, halt, or mitigate"
            )
        return self


class PortfolioRiskPolicyV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-risk-policy.v1"] = Field(alias="schemaVersion")
    policy_id: str = Field(alias="policyId")
    version: str
    rules: list[PortfolioRiskRuleV1]
    content_hash: str | None = Field(default=None, alias="contentHash")

    @field_validator("policy_id")
    @classmethod
    def _validate_policy_id(cls, value: str) -> str:
        return _require_identifier(value, "policyId")

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "version")

    @field_validator("content_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "contentHash")

    @model_validator(mode="after")
    def _validate_policy(self) -> "PortfolioRiskPolicyV1":
        identities = [(rule.rule_id, rule.subject_scope, rule.phase) for rule in self.rules]
        if len(identities) != len(set(identities)):
            raise UnifiedRuntimeContractError(
                "portfolio risk rules must be unique by ruleId/subjectScope/phase"
            )
        if any(
            rule.source_policy_id != self.policy_id
            or rule.source_policy_version != self.version
            for rule in self.rules
        ):
            raise UnifiedRuntimeContractError(
                "portfolio risk rule source policy identity must match its owner policy"
            )
        if self.content_hash is not None and self.content_hash != self.compute_content_hash():
            raise UnifiedRuntimeContractError("contentHash does not match portfolio risk policy")
        return self

    def compute_content_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"contentHash"})

    def with_computed_hash(self) -> "PortfolioRiskPolicyV1":
        return self.model_copy(update={"content_hash": self.compute_content_hash()})


class LegacyRiskRuleMigrationV1(UnifiedRuntimeModel):
    schema_version: Literal["legacy-risk-rule-migration.v1"] = Field(alias="schemaVersion")
    legacy_rule_type: str = Field(alias="legacyRuleType")
    legacy_scope: str = Field(alias="legacyScope")
    candidate_subject_scopes: list[RiskSubjectScope] = Field(alias="candidateSubjectScopes")
    candidate_phases: list[RiskEvaluationPhase] = Field(alias="candidatePhases")
    selected_subject_scope: RiskSubjectScope = Field(alias="selectedSubjectScope")
    selected_phase: RiskEvaluationPhase = Field(alias="selectedPhase")
    migrated_rule: PortfolioRiskRuleV1 = Field(alias="migratedRule")


LEGACY_RISK_RULE_CANDIDATES: dict[
    str, tuple[tuple[RiskSubjectScope, ...], tuple[RiskEvaluationPhase, ...]]
] = {
    "daily_trade_limit": (("strategy_portfolio",), ("pre_trade",)),
    "time_window_gate": (("strategy_portfolio",), ("pre_trade",)),
    "market_close_protection": (("asset",), ("pre_trade", "continuous", "exit")),
    "no_overnight_positions": (("strategy_portfolio", "position_group"), ("pre_trade", "continuous")),
    "loss_streak_gate": (("strategy_portfolio",), ("pre_trade",)),
    "event_blackout_gate": (("asset",), ("pre_trade",)),
    "cooldown_after_order": (
        ("strategy_portfolio", "account_portfolio", "system"),
        ("pre_trade", "pending_order", "continuous"),
    ),
    "entry_location_gate": (("strategy_portfolio",), ("pre_trade",)),
    "market_data_freshness_gate": (("asset",), ("pre_trade",)),
    "regime_filter_gate": (("strategy_portfolio",), ("pre_trade",)),
    "max_order_quantity": (("order_intent",), ("pre_trade",)),
    "max_notional": (("order_intent", "asset"), ("pre_trade",)),
    "max_risk_per_trade": (("strategy_portfolio", "order_intent"), ("pre_trade",)),
    "duplicate_order_guard": (("order_intent",), ("pending_order",)),
    "slippage_guard": (("order_intent",), ("pre_trade",)),
    "stale_quote_reject": (("asset", "order_intent"), ("pre_trade",)),
    "limit_price_band": (("order_intent",), ("pre_trade",)),
    "daily_max_loss": (("account_portfolio",), ("continuous",)),
    # This is the strategy-owned no-pyramid gate. It is intentionally distinct
    # from account-wide concurrent-position policies and symbol quantity caps.
    "max_open_positions": (("position_group",), ("pre_trade",)),
    "max_symbol_position": (("position_group",), ("pre_trade", "continuous")),
    "reduce_on_risk_score": (("strategy_portfolio", "position_group"), ("continuous", "exit")),
    "max_unrealized_loss": (("position_group",), ("continuous", "exit")),
    "max_position_age": (("position_group",), ("continuous", "exit")),
    "max_drawdown": (("account_portfolio",), ("continuous",)),
    "max_margin_usage": (("account_portfolio",), ("pre_trade", "continuous")),
    "global_halt": (("system", "account_portfolio"), ("pre_trade", "continuous", "recovery")),
    "loss_streak_days": (("account_portfolio",), ("scheduled", "continuous")),
    "feature_predicate_gate": (("strategy_portfolio",), ("pre_trade",)),
    "reference_stop_distance_band": (
        ("strategy_portfolio", "order_intent"),
        ("pre_trade",),
    ),
    "risk_budget_position_sizing": (
        ("strategy_portfolio", "order_intent"),
        ("pre_trade",),
    ),
    "pending_order_max_age": (("order_intent",), ("pending_order",)),
    "pending_order_reference_invalidation": (("order_intent",), ("pending_order",)),
    "cooldown_after_realized_loss": (("strategy_portfolio",), ("pre_trade",)),
    "period_loss_budget": (
        ("account_portfolio", "strategy_portfolio"),
        ("pre_trade", "continuous"),
    ),
    "equity_floor": (("account_portfolio",), ("pre_trade", "continuous")),
    "period_loss_limit": (("account_portfolio",), ("pre_trade", "continuous")),
    "period_profit_cap": (("account_portfolio",), ("pre_trade", "continuous")),
    "period_profit_objective": (("account_portfolio",), ("scheduled", "continuous")),
    "best_period_ratio": (("account_portfolio",), ("scheduled", "continuous")),
    "minimum_active_periods": (("account_portfolio",), ("scheduled",)),
    "position_limit": (("asset", "order_intent"), ("pre_trade", "continuous")),
    "event_exposure_limit": (
        ("account_portfolio", "asset", "order_intent"),
        ("pre_trade", "continuous"),
    ),
    "payout_cycle_gate": (("account_portfolio",), ("scheduled", "pre_trade")),
}


def migrate_legacy_runtime_risk_rule(
    legacy_rule: Mapping[str, Any],
    *,
    source_policy_id: str,
    source_policy_version: str,
    subject_scope: RiskSubjectScope | None = None,
    phase: RiskEvaluationPhase | None = None,
) -> LegacyRiskRuleMigrationV1:
    rule_type = _require_identifier(
        legacy_rule.get("type") or legacy_rule.get("ruleType"), "legacy rule type"
    )
    legacy_scope = _require_identifier(legacy_rule.get("scope"), "legacy scope")
    supported_scopes = SUPPORTED_RUNTIME_RISK_RULE_SCOPES.get(rule_type)
    if supported_scopes is None or legacy_scope not in supported_scopes:
        raise UnifiedRuntimeContractError(
            f"legacy rule {rule_type} does not support scope {legacy_scope}"
        )
    candidates = LEGACY_RISK_RULE_CANDIDATES.get(rule_type)
    if candidates is None:
        raise UnifiedRuntimeContractError(f"legacy rule {rule_type} has no U3 migration mapping")
    subject_candidates, phase_candidates = candidates
    if subject_scope is None:
        if len(subject_candidates) != 1:
            raise UnifiedRuntimeContractError(
                f"legacy rule {rule_type} requires explicit subjectScope selection"
            )
        subject_scope = subject_candidates[0]
    if subject_scope not in subject_candidates:
        raise UnifiedRuntimeContractError(
            f"subjectScope {subject_scope} is not a candidate for legacy rule {rule_type}"
        )
    if phase is None:
        if len(phase_candidates) != 1:
            raise UnifiedRuntimeContractError(
                f"legacy rule {rule_type} requires explicit phase selection"
            )
        phase = phase_candidates[0]
    if phase not in phase_candidates:
        raise UnifiedRuntimeContractError(
            f"phase {phase} is not a candidate for legacy rule {rule_type}"
        )
    rule_id = _require_identifier(
        legacy_rule.get("ruleId") or legacy_rule.get("id"), "legacy ruleId"
    )
    migrated = PortfolioRiskRuleV1(
        schemaVersion="portfolio-risk-rule.v1",
        ruleId=rule_id,
        ruleType=rule_type,
        subjectScope=subject_scope,
        phase=phase,
        action=legacy_rule.get("action") or "block",
        hardConstraint=legacy_rule.get("hardConstraint", True),
        params=legacy_rule.get("params") or {},
        sourcePolicyId=source_policy_id,
        sourcePolicyVersion=source_policy_version,
        enabled=legacy_rule.get("enabled", True),
    )
    return LegacyRiskRuleMigrationV1(
        schemaVersion="legacy-risk-rule-migration.v1",
        legacyRuleType=rule_type,
        legacyScope=legacy_scope,
        candidateSubjectScopes=list(subject_candidates),
        candidatePhases=list(phase_candidates),
        selectedSubjectScope=subject_scope,
        selectedPhase=phase,
        migratedRule=migrated,
    )


def build_portfolio_risk_policy(
    *,
    policy_id: str,
    version: str,
    rules: Sequence[PortfolioRiskRuleV1 | Mapping[str, Any]],
) -> PortfolioRiskPolicyV1:
    parsed = [
        item if isinstance(item, PortfolioRiskRuleV1) else PortfolioRiskRuleV1.model_validate(item)
        for item in rules
    ]
    parsed.sort(key=lambda item: (item.rule_id, item.subject_scope, item.phase))
    return PortfolioRiskPolicyV1(
        schemaVersion="portfolio-risk-policy.v1",
        policyId=policy_id,
        version=version,
        rules=parsed,
    ).with_computed_hash()


__all__ = [
    "LEGACY_RISK_RULE_CANDIDATES",
    "LegacyRiskRuleMigrationV1",
    "PortfolioRiskPolicyV1",
    "PortfolioRiskRuleV1",
    "RiskEvaluationPhase",
    "RiskRuleAction",
    "RiskSubjectRefV1",
    "RiskSubjectScope",
    "build_portfolio_risk_policy",
    "migrate_legacy_runtime_risk_rule",
]
