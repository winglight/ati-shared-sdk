"""Deterministic U3 portfolio-risk shadow metrics and rule decisions."""

from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Any, Literal, Mapping, cast

from pydantic import Field, field_validator, model_validator

from .portfolio_projection import ProjectedPortfolioV1
from .portfolio_risk import (
    PortfolioRiskPolicyV1,
    RiskEvaluationPhase,
    RiskSubjectRefV1,
)
from .portfolio_state import PortfolioStateSnapshotV1
from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    canonical_decimal_string,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
    parse_utc_datetime,
)

PortfolioRiskOutcome = Literal["ALLOW", "DEGRADE", "BLOCK", "HALT", "MITIGATE"]


class PortfolioRiskModelInputsV1(UnifiedRuntimeModel):
    """Explicit, versioned model inputs; the evaluator never estimates missing models."""

    schema_version: Literal["portfolio-risk-model-inputs.v1"] = Field(alias="schemaVersion")
    covariance_model_version: str | None = Field(default=None, alias="covarianceModelVersion")
    factor_model_version: str | None = Field(default=None, alias="factorModelVersion")
    classification_model_version: str | None = Field(
        default=None, alias="classificationModelVersion"
    )
    covariance_matrix_decimal: dict[str, dict[str, str]] = Field(
        default_factory=dict, alias="covarianceMatrixDecimal"
    )
    factor_loadings_decimal: dict[str, dict[str, str]] = Field(
        default_factory=dict, alias="factorLoadingsDecimal"
    )
    classifications: dict[str, dict[str, str]] = Field(default_factory=dict)
    correlation_clusters: dict[str, list[str]] = Field(
        default_factory=dict, alias="correlationClusters"
    )
    var_quantile_decimal: str | None = Field(default=None, alias="varQuantileDecimal")
    expected_shortfall_multiplier_decimal: str | None = Field(
        default=None, alias="expectedShortfallMultiplierDecimal"
    )
    as_of: str = Field(alias="asOf")
    available_at: str = Field(alias="availableAt")
    valid_through: str = Field(alias="validThrough")
    content_hash: str | None = Field(default=None, alias="contentHash")

    @field_validator(
        "covariance_model_version",
        "factor_model_version",
        "classification_model_version",
    )
    @classmethod
    def _validate_versions(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_identifier(value, info.field_name)

    @field_validator(
        "var_quantile_decimal",
        "expected_shortfall_multiplier_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_optional_decimals(cls, value: Any) -> str | None:
        return None if value is None else canonical_decimal_string(value)

    @field_validator("covariance_matrix_decimal", mode="before")
    @classmethod
    def _normalize_covariance(cls, value: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, str]]:
        return {
            _require_identifier(row_id, "covariance instrumentId"): {
                _require_identifier(column_id, "covariance instrumentId"): canonical_decimal_string(
                    item
                )
                for column_id, item in sorted(row.items())
            }
            for row_id, row in sorted(value.items())
        }

    @field_validator("factor_loadings_decimal", mode="before")
    @classmethod
    def _normalize_factor_loadings(
        cls, value: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, dict[str, str]]:
        return {
            _require_identifier(instrument_id, "factor instrumentId"): {
                _require_identifier(factor_id, "factorId"): canonical_decimal_string(item)
                for factor_id, item in sorted(loadings.items())
            }
            for instrument_id, loadings in sorted(value.items())
        }

    @field_validator("classifications")
    @classmethod
    def _normalize_classifications(
        cls, value: dict[str, dict[str, str]]
    ) -> dict[str, dict[str, str]]:
        return {
            _require_identifier(dimension, "classification dimension"): {
                _require_identifier(instrument_id, "classification instrumentId"): _require_identifier(
                    bucket_id, "classification bucketId"
                )
                for instrument_id, bucket_id in sorted(assignments.items())
            }
            for dimension, assignments in sorted(value.items())
        }

    @field_validator("correlation_clusters")
    @classmethod
    def _normalize_clusters(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        normalized: dict[str, list[str]] = {}
        for cluster_id, members in sorted(value.items()):
            key = _require_identifier(cluster_id, "correlation clusterId")
            member_ids = sorted(
                _require_identifier(item, "correlation cluster instrumentId") for item in members
            )
            if not member_ids or len(member_ids) != len(set(member_ids)):
                raise UnifiedRuntimeContractError(
                    "correlation cluster members must be non-empty and unique"
                )
            normalized[key] = member_ids
        return normalized

    @field_validator("as_of", "available_at", "valid_through", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @field_validator("content_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "contentHash")

    @model_validator(mode="after")
    def _validate_model_inputs(self) -> "PortfolioRiskModelInputsV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.as_of):
            raise UnifiedRuntimeContractError("model availableAt must not precede asOf")
        if parse_utc_datetime(self.valid_through) < parse_utc_datetime(self.available_at):
            raise UnifiedRuntimeContractError("model validThrough must not precede availableAt")
        covariance_ids = set(self.covariance_matrix_decimal)
        if self.covariance_matrix_decimal:
            if self.covariance_model_version is None:
                raise UnifiedRuntimeContractError("covariance matrix requires covarianceModelVersion")
            if any(set(row) != covariance_ids for row in self.covariance_matrix_decimal.values()):
                raise UnifiedRuntimeContractError("covariance matrix must be square")
            for row_id in sorted(covariance_ids):
                if Decimal(self.covariance_matrix_decimal[row_id][row_id]) < 0:
                    raise UnifiedRuntimeContractError("covariance diagonal must not be negative")
                for column_id in sorted(covariance_ids):
                    if self.covariance_matrix_decimal[row_id][column_id] != self.covariance_matrix_decimal[
                        column_id
                    ][row_id]:
                        raise UnifiedRuntimeContractError("covariance matrix must be symmetric")
            ordered_ids = sorted(covariance_ids)
            lower: list[list[Decimal]] = [
                [Decimal("0") for _ in ordered_ids] for _ in ordered_ids
            ]
            diagonal: list[Decimal] = [Decimal("0") for _ in ordered_ids]
            for row_index, row_id in enumerate(ordered_ids):
                pivot = Decimal(self.covariance_matrix_decimal[row_id][row_id]) - sum(
                    (
                        lower[row_index][prior] ** 2 * diagonal[prior]
                        for prior in range(row_index)
                    ),
                    Decimal("0"),
                )
                if pivot < 0:
                    raise UnifiedRuntimeContractError(
                        "covariance matrix must be positive semidefinite"
                    )
                diagonal[row_index] = pivot
                lower[row_index][row_index] = Decimal("1")
                for next_index in range(row_index + 1, len(ordered_ids)):
                    next_id = ordered_ids[next_index]
                    residual = Decimal(self.covariance_matrix_decimal[next_id][row_id]) - sum(
                        (
                            lower[next_index][prior]
                            * lower[row_index][prior]
                            * diagonal[prior]
                            for prior in range(row_index)
                        ),
                        Decimal("0"),
                    )
                    if pivot == 0:
                        if residual != 0:
                            raise UnifiedRuntimeContractError(
                                "covariance matrix must be positive semidefinite"
                            )
                    else:
                        lower[next_index][row_index] = residual / pivot
            if self.var_quantile_decimal is None or self.expected_shortfall_multiplier_decimal is None:
                raise UnifiedRuntimeContractError("covariance analytics require explicit VaR/ES multipliers")
            if Decimal(self.var_quantile_decimal) <= 0 or Decimal(
                self.expected_shortfall_multiplier_decimal
            ) <= 0:
                raise UnifiedRuntimeContractError("VaR/ES multipliers must be positive")
        if self.factor_loadings_decimal and self.factor_model_version is None:
            raise UnifiedRuntimeContractError("factor loadings require factorModelVersion")
        if self.classifications and self.classification_model_version is None:
            raise UnifiedRuntimeContractError("classifications require classificationModelVersion")
        if self.correlation_clusters and self.covariance_model_version is None:
            raise UnifiedRuntimeContractError("correlation clusters require covarianceModelVersion")
        if self.content_hash is not None and self.content_hash != self.compute_content_hash():
            raise UnifiedRuntimeContractError("contentHash does not match portfolio risk model inputs")
        return self

    def compute_content_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"contentHash"})

    def with_computed_hash(self) -> "PortfolioRiskModelInputsV1":
        return self.model_copy(update={"content_hash": self.compute_content_hash()})


class PortfolioRiskMetricV1(UnifiedRuntimeModel):
    metric_id: str = Field(alias="metricId")
    metric_type: str = Field(alias="metricType")
    dimension_id: str | None = Field(default=None, alias="dimensionId")
    value_decimal: str = Field(alias="valueDecimal")

    @field_validator("metric_id", "metric_type", "dimension_id")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_identifier(value, info.field_name)

    @field_validator("value_decimal", mode="before")
    @classmethod
    def _normalize_decimal(cls, value: Any) -> str:
        return canonical_decimal_string(value)


class PortfolioRiskRuleDecisionV1(UnifiedRuntimeModel):
    rule_id: str = Field(alias="ruleId")
    rule_type: str = Field(alias="ruleType")
    outcome: PortfolioRiskOutcome
    breached: bool
    observed_decimal: str = Field(alias="observedDecimal")
    limit_decimal: str = Field(alias="limitDecimal")
    metric_id: str = Field(alias="metricId")
    reason_code: str = Field(alias="reasonCode")

    @field_validator("rule_id", "rule_type", "metric_id", "reason_code")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("observed_decimal", "limit_decimal", mode="before")
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)


class PortfolioRiskEvaluationV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-risk-evaluation.v1"] = Field(alias="schemaVersion")
    evaluation_id: str = Field(alias="evaluationId")
    snapshot_id: str = Field(alias="snapshotId")
    snapshot_hash: str = Field(alias="snapshotHash")
    projection_id: str = Field(alias="projectionId")
    projection_hash: str = Field(alias="projectionHash")
    policy_id: str = Field(alias="policyId")
    policy_hash: str = Field(alias="policyHash")
    model_inputs_hash: str | None = Field(default=None, alias="modelInputsHash")
    subject: RiskSubjectRefV1
    phase: RiskEvaluationPhase
    metrics: list[PortfolioRiskMetricV1]
    decisions: list[PortfolioRiskRuleDecisionV1]
    overall_outcome: PortfolioRiskOutcome = Field(alias="overallOutcome")
    shadow: Literal[True] = True
    enforced: Literal[False] = False
    evaluation_hash: str | None = Field(default=None, alias="evaluationHash")

    @field_validator("evaluation_id", "snapshot_id", "projection_id", "policy_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "snapshot_hash",
        "projection_hash",
        "policy_hash",
        "model_inputs_hash",
        "evaluation_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @model_validator(mode="after")
    def _validate_evaluation(self) -> "PortfolioRiskEvaluationV1":
        if self.evaluation_hash is not None and self.evaluation_hash != self.compute_evaluation_hash():
            raise UnifiedRuntimeContractError("evaluationHash does not match portfolio risk evaluation")
        return self

    def compute_evaluation_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"evaluationHash"})

    def with_computed_hash(self) -> "PortfolioRiskEvaluationV1":
        return self.model_copy(update={"evaluation_hash": self.compute_evaluation_hash()})


def build_portfolio_risk_model_inputs(**payload: Any) -> PortfolioRiskModelInputsV1:
    return PortfolioRiskModelInputsV1(
        schemaVersion="portfolio-risk-model-inputs.v1", **payload
    ).with_computed_hash()


def _limit(rule_type: str, params: Mapping[str, Any], name: str = "limitDecimal") -> Decimal:
    if name not in params:
        raise UnifiedRuntimeContractError(f"{rule_type} requires {name}")
    value = Decimal(canonical_decimal_string(params[name]))
    if value < 0:
        raise UnifiedRuntimeContractError(f"{rule_type} {name} must not be negative")
    return value


def _outcome(action: str, breached: bool) -> PortfolioRiskOutcome:
    if not breached:
        return "ALLOW"
    return cast(
        PortfolioRiskOutcome,
        {
        "allow": "ALLOW",
        "degrade": "DEGRADE",
        "block": "BLOCK",
        "halt": "HALT",
        "mitigate": "MITIGATE",
        }[action],
    )


def _model_required(
    model_inputs: PortfolioRiskModelInputsV1 | None,
    *,
    snapshot_version: str | None,
    input_version: str | None,
    label: str,
) -> PortfolioRiskModelInputsV1:
    if model_inputs is None or model_inputs.content_hash is None:
        raise UnifiedRuntimeContractError(f"{label} risk rule requires hashed model inputs")
    if snapshot_version is None or input_version != snapshot_version:
        raise UnifiedRuntimeContractError(f"{label} model version does not match snapshot")
    return model_inputs


def evaluate_portfolio_risk_shadow(
    *,
    evaluation_id: str,
    snapshot: PortfolioStateSnapshotV1,
    projection: ProjectedPortfolioV1,
    policy: PortfolioRiskPolicyV1,
    subject: RiskSubjectRefV1,
    phase: RiskEvaluationPhase,
    model_inputs: PortfolioRiskModelInputsV1 | None = None,
) -> PortfolioRiskEvaluationV1:
    if not snapshot.verify_snapshot_hash() or snapshot.snapshot_hash is None:
        raise UnifiedRuntimeContractError("portfolio risk requires verified snapshotHash")
    if projection.projection_hash is None or projection.compute_projection_hash() != projection.projection_hash:
        raise UnifiedRuntimeContractError("portfolio risk requires verified projectionHash")
    if projection.source_snapshot_hash != snapshot.snapshot_hash:
        raise UnifiedRuntimeContractError("projection does not belong to snapshot")
    if policy.content_hash is None or policy.compute_content_hash() != policy.content_hash:
        raise UnifiedRuntimeContractError("portfolio risk requires verified policy contentHash")
    if subject.account_id is not None and subject.account_id != snapshot.account_id:
        raise UnifiedRuntimeContractError("risk subject account does not match snapshot")
    if model_inputs is not None:
        if model_inputs.content_hash is None or model_inputs.compute_content_hash() != model_inputs.content_hash:
            raise UnifiedRuntimeContractError("portfolio risk requires verified model input hash")
        if parse_utc_datetime(model_inputs.available_at) > parse_utc_datetime(snapshot.as_of):
            raise UnifiedRuntimeContractError("portfolio risk model was unavailable at snapshot asOf")
        if parse_utc_datetime(model_inputs.valid_through) < parse_utc_datetime(snapshot.as_of):
            raise UnifiedRuntimeContractError("portfolio risk model is stale at snapshot asOf")

    committed = {
        key: Decimal(value) for key, value in projection.committed_by_instrument_decimal.items()
    }
    committed_gross = Decimal(projection.committed_gross_decimal)
    committed_net = sum(committed.values(), Decimal("0"))
    equity = Decimal(snapshot.equity_decimal)
    margin = Decimal(projection.projected_margin_used_decimal)
    if equity == 0 and margin > 0:
        raise UnifiedRuntimeContractError("positive margin with zero equity cannot be evaluated")
    margin_ratio = Decimal("0") if equity == 0 else margin / equity

    metric_values: dict[tuple[str, str | None], Decimal] = {
        ("gross_exposure", None): committed_gross,
        ("net_exposure", None): abs(committed_net),
        ("margin_usage", None): margin_ratio,
        ("leverage", None): Decimal("0") if equity == 0 else committed_gross / equity,
        ("working_order_exposure", None): Decimal(
            snapshot.exposure.working_order_gross_decimal
        ),
    }
    for instrument_id, value in sorted(committed.items()):
        concentration = Decimal("0") if committed_gross == 0 else abs(value) / committed_gross
        metric_values[("asset_concentration", instrument_id)] = concentration

    active_rules = sorted(
        (
            rule
            for rule in policy.rules
            if rule.enabled and rule.subject_scope == subject.subject_scope and rule.phase == phase
        ),
        key=lambda rule: rule.rule_id,
    )
    correlation_needed = any(
        rule.rule_type == "max_correlated_exposure" for rule in active_rules
    )
    var_es_needed = any(
        rule.rule_type in {"portfolio_var_limit", "portfolio_es_limit", "portfolio_var_es_limit"}
        for rule in active_rules
    )
    factor_needed = any(rule.rule_type == "max_factor_exposure" for rule in active_rules)
    classification_dimensions = {
        dimension
        for dimension, rule_type in (
            ("sector", "max_sector_concentration"),
            ("currency", "max_currency_concentration"),
        )
        if any(rule.rule_type == rule_type for rule in active_rules)
    }
    if correlation_needed or var_es_needed:
        _model_required(
            model_inputs,
            snapshot_version=snapshot.covariance_model_version,
            input_version=None if model_inputs is None else model_inputs.covariance_model_version,
            label="covariance",
        )
    if factor_needed:
        _model_required(
            model_inputs,
            snapshot_version=snapshot.factor_model_version,
            input_version=None if model_inputs is None else model_inputs.factor_model_version,
            label="factor",
        )
    if classification_dimensions:
        _model_required(
            model_inputs,
            snapshot_version=snapshot.classification_model_version,
            input_version=None if model_inputs is None else model_inputs.classification_model_version,
            label="classification",
        )

    if model_inputs is not None and (correlation_needed or var_es_needed):
        if correlation_needed and not model_inputs.correlation_clusters:
            raise UnifiedRuntimeContractError("correlation rule requires explicit clusters")
        for cluster_id, members in model_inputs.correlation_clusters.items():
            value = sum((abs(committed.get(item, Decimal("0"))) for item in members), Decimal("0"))
            metric_values[("correlated_exposure", cluster_id)] = value
    if model_inputs is not None and var_es_needed:
        missing_covariance = set(committed) - set(model_inputs.covariance_matrix_decimal)
        if missing_covariance:
            raise UnifiedRuntimeContractError("covariance matrix does not cover projected instruments")
        variance = Decimal("0")
        for row_id, row_value in committed.items():
            for column_id, column_value in committed.items():
                variance += (
                    row_value
                    * column_value
                    * Decimal(model_inputs.covariance_matrix_decimal[row_id][column_id])
                )
        if variance < 0:
            raise UnifiedRuntimeContractError("portfolio covariance produced negative variance")
        with localcontext() as context:
            context.prec = 50
            sigma = variance.sqrt()
        metric_values[("portfolio_var", None)] = sigma * Decimal(
            model_inputs.var_quantile_decimal or "0"
        )
        metric_values[("portfolio_es", None)] = sigma * Decimal(
            model_inputs.expected_shortfall_multiplier_decimal or "0"
        )

    if model_inputs is not None and factor_needed:
        missing_factors = set(committed) - set(model_inputs.factor_loadings_decimal)
        if missing_factors:
            raise UnifiedRuntimeContractError("factor model does not cover projected instruments")
        factor_ids = sorted(
            {
                factor_id
                for loadings in model_inputs.factor_loadings_decimal.values()
                for factor_id in loadings
            }
        )
        for factor_id in factor_ids:
            exposure = sum(
                (
                    value
                    * Decimal(model_inputs.factor_loadings_decimal[instrument_id].get(factor_id, "0"))
                    for instrument_id, value in committed.items()
                ),
                Decimal("0"),
            )
            metric_values[("factor_exposure", factor_id)] = abs(exposure)

    if model_inputs is not None and classification_dimensions:
        for dimension in sorted(classification_dimensions):
            assignments = model_inputs.classifications.get(dimension, {})
            if set(committed) - set(assignments):
                raise UnifiedRuntimeContractError(
                    f"{dimension} classifications do not cover projected instruments"
                )
            buckets: dict[str, Decimal] = {}
            for instrument_id, value in committed.items():
                bucket_id = assignments[instrument_id]
                buckets[bucket_id] = buckets.get(bucket_id, Decimal("0")) + abs(value)
            for bucket_id, value in sorted(buckets.items()):
                ratio = Decimal("0") if committed_gross == 0 else value / committed_gross
                metric_values[(f"{dimension}_concentration", bucket_id)] = ratio

    metrics = [
        PortfolioRiskMetricV1(
            metricId=f"metric:{metric_type}:{dimension_id or 'portfolio'}",
            metricType=metric_type,
            dimensionId=dimension_id,
            valueDecimal=value,
        )
        for (metric_type, dimension_id), value in sorted(
            metric_values.items(), key=lambda item: (item[0][0], item[0][1] or "")
        )
    ]
    decisions: list[PortfolioRiskRuleDecisionV1] = []
    for rule in active_rules:
        dimension_id: str | None = None
        limit_name = "limitDecimal"
        metric_type_by_rule = {
            "max_gross_exposure": "gross_exposure",
            "max_net_exposure": "net_exposure",
            "max_margin_usage": "margin_usage",
            "max_leverage": "leverage",
            "max_working_order_exposure": "working_order_exposure",
            "max_asset_concentration": "asset_concentration",
            "max_sector_concentration": "sector_concentration",
            "max_currency_concentration": "currency_concentration",
            "max_correlated_exposure": "correlated_exposure",
            "max_factor_exposure": "factor_exposure",
            "portfolio_var_limit": "portfolio_var",
            "portfolio_es_limit": "portfolio_es",
        }
        metric_type = metric_type_by_rule.get(rule.rule_type)
        if metric_type is None:
            if rule.rule_type == "portfolio_var_es_limit":
                for nested_metric, nested_limit in (
                    ("portfolio_var", "varLimitDecimal"),
                    ("portfolio_es", "esLimitDecimal"),
                ):
                    observed = metric_values[(nested_metric, None)]
                    limit = _limit(rule.rule_type, rule.params, nested_limit)
                    breached = observed > limit
                    decisions.append(
                        PortfolioRiskRuleDecisionV1(
                            ruleId=rule.rule_id,
                            ruleType=rule.rule_type,
                            outcome=_outcome(rule.action, breached),
                            breached=breached,
                            observedDecimal=observed,
                            limitDecimal=limit,
                            metricId=f"metric:{nested_metric}:portfolio",
                            reasonCode=("LIMIT_BREACHED" if breached else "WITHIN_LIMIT"),
                        )
                    )
                continue
            raise UnifiedRuntimeContractError(
                f"portfolio shadow evaluator does not support rule type {rule.rule_type}"
            )
        if metric_type == "asset_concentration":
            dimension_id = rule.params.get("instrumentId") or subject.instrument_id
        elif metric_type == "sector_concentration":
            dimension_id = rule.params.get("sectorId")
        elif metric_type == "currency_concentration":
            dimension_id = rule.params.get("currencyId")
        elif metric_type == "correlated_exposure":
            dimension_id = rule.params.get("clusterId")
        elif metric_type == "factor_exposure":
            dimension_id = rule.params.get("factorId")
        if dimension_id is not None:
            dimension_id = _require_identifier(dimension_id, f"{rule.rule_type} dimension")
            observed = metric_values.get((metric_type, dimension_id))
            if observed is None:
                raise UnifiedRuntimeContractError(
                    f"{rule.rule_type} dimension {dimension_id} is absent from risk inputs"
                )
        else:
            candidates = [
                (candidate_dimension, value)
                for (candidate_type, candidate_dimension), value in metric_values.items()
                if candidate_type == metric_type
            ]
            if not candidates:
                raise UnifiedRuntimeContractError(f"no metric is available for {rule.rule_type}")
            dimension_id, observed = max(
                candidates, key=lambda item: (item[1], item[0] or "")
            )
        if metric_type in {
            "margin_usage",
            "leverage",
            "asset_concentration",
            "sector_concentration",
            "currency_concentration",
        }:
            limit_name = "limitRatioDecimal"
        if rule.rule_type == "max_margin_usage" and limit_name not in rule.params:
            for legacy_name in (
                "maxRatioDecimal",
                "maxMarginUsage",
                "maxMarginUsagePct",
                "max_margin_usage",
                "max_margin_usage_pct",
                "value",
            ):
                if legacy_name in rule.params:
                    limit_name = legacy_name
                    break
        limit = _limit(rule.rule_type, rule.params, limit_name)
        breached = observed > limit
        decisions.append(
            PortfolioRiskRuleDecisionV1(
                ruleId=rule.rule_id,
                ruleType=rule.rule_type,
                outcome=_outcome(rule.action, breached),
                breached=breached,
                observedDecimal=observed,
                limitDecimal=limit,
                metricId=f"metric:{metric_type}:{dimension_id or 'portfolio'}",
                reasonCode=("LIMIT_BREACHED" if breached else "WITHIN_LIMIT"),
            )
        )
    severity = {"ALLOW": 0, "DEGRADE": 1, "MITIGATE": 2, "BLOCK": 3, "HALT": 4}
    overall: PortfolioRiskOutcome = max(
        (item.outcome for item in decisions), key=lambda item: severity[item], default="ALLOW"
    )
    result = PortfolioRiskEvaluationV1(
        schemaVersion="portfolio-risk-evaluation.v1",
        evaluationId=evaluation_id,
        snapshotId=snapshot.snapshot_id,
        snapshotHash=snapshot.snapshot_hash,
        projectionId=projection.projection_id,
        projectionHash=projection.projection_hash,
        policyId=policy.policy_id,
        policyHash=policy.content_hash,
        modelInputsHash=None if model_inputs is None else model_inputs.content_hash,
        subject=subject,
        phase=phase,
        metrics=metrics,
        decisions=decisions,
        overallOutcome=overall,
        shadow=True,
        enforced=False,
    )
    return result.with_computed_hash()


__all__ = [
    "PortfolioRiskEvaluationV1",
    "PortfolioRiskMetricV1",
    "PortfolioRiskModelInputsV1",
    "PortfolioRiskOutcome",
    "PortfolioRiskRuleDecisionV1",
    "build_portfolio_risk_model_inputs",
    "evaluate_portfolio_risk_shadow",
]
