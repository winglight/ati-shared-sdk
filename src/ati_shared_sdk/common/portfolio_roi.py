"""U6 deterministic capital-allocation snapshots and cost-after-PnL ROI metrics."""

from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .effective_runtime_plan import EffectiveRuntimePlanV1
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


def _decimal(value: Any) -> str:
    return canonical_decimal_string(value)


def _non_negative(value: str, field_name: str) -> str:
    if Decimal(value) < 0:
        raise UnifiedRuntimeContractError(f"{field_name} must not be negative")
    return value


class CapitalAllocationRecordV1(UnifiedRuntimeModel):
    schema_version: Literal["capital-allocation-record.v1"] = Field(alias="schemaVersion")
    allocation_id: str = Field(alias="allocationId")
    strategy_id: str = Field(alias="strategyId")
    deployment_id: str = Field(alias="deploymentId")
    position_group_id: str = Field(alias="positionGroupId")
    effective_runtime_plan_hash: str = Field(alias="effectiveRuntimePlanHash")
    allocated_capital_decimal: str = Field(alias="allocatedCapitalDecimal")
    allocated_margin_decimal: str = Field(alias="allocatedMarginDecimal")
    allocated_risk_budget_decimal: str = Field(alias="allocatedRiskBudgetDecimal")
    average_capital_used_decimal: str = Field(alias="averageCapitalUsedDecimal")
    peak_capital_used_decimal: str = Field(alias="peakCapitalUsedDecimal")
    average_margin_used_decimal: str = Field(alias="averageMarginUsedDecimal")
    peak_margin_used_decimal: str = Field(alias="peakMarginUsedDecimal")
    effective_from: str = Field(alias="effectiveFrom")
    effective_to: str | None = Field(default=None, alias="effectiveTo")
    allocation_method_id: str = Field(alias="allocationMethodId")
    allocation_method_version: str = Field(alias="allocationMethodVersion")

    @field_validator(
        "allocation_id",
        "strategy_id",
        "deployment_id",
        "position_group_id",
        "allocation_method_id",
        "allocation_method_version",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("effective_runtime_plan_hash", mode="before")
    @classmethod
    def _validate_plan_hash(cls, value: Any) -> str:
        return _require_sha256(value, "effectiveRuntimePlanHash")

    @field_validator(
        "allocated_capital_decimal",
        "allocated_margin_decimal",
        "allocated_risk_budget_decimal",
        "average_capital_used_decimal",
        "peak_capital_used_decimal",
        "average_margin_used_decimal",
        "peak_margin_used_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return _decimal(value)

    @field_validator("effective_from", "effective_to", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str | None:
        return None if value is None else canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_record(self) -> "CapitalAllocationRecordV1":
        decimal_fields = (
            "allocated_capital_decimal",
            "allocated_margin_decimal",
            "allocated_risk_budget_decimal",
            "average_capital_used_decimal",
            "peak_capital_used_decimal",
            "average_margin_used_decimal",
            "peak_margin_used_decimal",
        )
        for field_name in decimal_fields:
            _non_negative(getattr(self, field_name), field_name)
        if Decimal(self.allocated_capital_decimal) <= 0:
            raise UnifiedRuntimeContractError("allocatedCapitalDecimal must be positive")
        if Decimal(self.allocated_risk_budget_decimal) <= 0:
            raise UnifiedRuntimeContractError("allocatedRiskBudgetDecimal must be positive")
        if Decimal(self.average_capital_used_decimal) > Decimal(
            self.peak_capital_used_decimal
        ):
            raise UnifiedRuntimeContractError(
                "averageCapitalUsedDecimal must not exceed peakCapitalUsedDecimal"
            )
        if Decimal(self.peak_capital_used_decimal) > Decimal(
            self.allocated_capital_decimal
        ):
            raise UnifiedRuntimeContractError(
                "peakCapitalUsedDecimal must not exceed allocatedCapitalDecimal"
            )
        if Decimal(self.average_margin_used_decimal) > Decimal(
            self.peak_margin_used_decimal
        ):
            raise UnifiedRuntimeContractError(
                "averageMarginUsedDecimal must not exceed peakMarginUsedDecimal"
            )
        if Decimal(self.peak_margin_used_decimal) > Decimal(
            self.allocated_margin_decimal
        ):
            raise UnifiedRuntimeContractError(
                "peakMarginUsedDecimal must not exceed allocatedMarginDecimal"
            )
        if self.effective_to is not None and parse_utc_datetime(
            self.effective_to
        ) <= parse_utc_datetime(self.effective_from):
            raise UnifiedRuntimeContractError("effectiveTo must be later than effectiveFrom")
        return self


class CapitalAllocationSnapshotV1(UnifiedRuntimeModel):
    schema_version: Literal["capital-allocation-snapshot.v1"] = Field(alias="schemaVersion")
    snapshot_id: str = Field(alias="snapshotId")
    account_id: str = Field(alias="accountId")
    base_currency: str = Field(alias="baseCurrency")
    portfolio_state_snapshot_id: str = Field(alias="portfolioStateSnapshotId")
    portfolio_state_snapshot_hash: str = Field(alias="portfolioStateSnapshotHash")
    allocations: list[CapitalAllocationRecordV1] = Field(min_length=1)
    as_of: str = Field(alias="asOf")
    available_at: str = Field(alias="availableAt")
    snapshot_hash: str | None = Field(default=None, alias="snapshotHash")

    @field_validator(
        "snapshot_id",
        "account_id",
        "portfolio_state_snapshot_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("base_currency")
    @classmethod
    def _normalize_currency(cls, value: str) -> str:
        token = str(value or "").strip().upper()
        if not token:
            raise UnifiedRuntimeContractError("baseCurrency must not be empty")
        return token

    @field_validator(
        "portfolio_state_snapshot_hash",
        "snapshot_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator("as_of", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_snapshot(self) -> "CapitalAllocationSnapshotV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.as_of):
            raise UnifiedRuntimeContractError("availableAt must not precede asOf")
        allocation_ids = [item.allocation_id for item in self.allocations]
        if len(set(allocation_ids)) != len(allocation_ids):
            raise UnifiedRuntimeContractError("capital allocationIds must be unique")
        grouped: dict[tuple[str, str, str], list[CapitalAllocationRecordV1]] = {}
        for item in self.allocations:
            grouped.setdefault(
                (item.strategy_id, item.deployment_id, item.position_group_id), []
            ).append(item)
        for records in grouped.values():
            ordered = sorted(records, key=lambda item: item.effective_from)
            for previous, current in zip(ordered, ordered[1:], strict=False):
                if previous.effective_to is None or parse_utc_datetime(
                    previous.effective_to
                ) > parse_utc_datetime(current.effective_from):
                    raise UnifiedRuntimeContractError(
                        "capital allocation windows must not overlap"
                    )
        if self.snapshot_hash is not None and self.snapshot_hash != self.compute_snapshot_hash():
            raise UnifiedRuntimeContractError(
                "snapshotHash does not match capital allocation snapshot"
            )
        return self

    def compute_snapshot_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"snapshotHash"})

    def with_computed_hash(self) -> "CapitalAllocationSnapshotV1":
        return self.model_copy(update={"snapshot_hash": self.compute_snapshot_hash()})

    def verify_snapshot_hash(self) -> bool:
        return self.snapshot_hash is not None and self.snapshot_hash == self.compute_snapshot_hash()


class StrategyPnlAttributionV1(UnifiedRuntimeModel):
    schema_version: Literal["strategy-pnl-attribution.v1"] = Field(alias="schemaVersion")
    attribution_id: str = Field(alias="attributionId")
    capital_allocation_id: str = Field(alias="capitalAllocationId")
    strategy_id: str = Field(alias="strategyId")
    deployment_id: str = Field(alias="deploymentId")
    position_group_id: str = Field(alias="positionGroupId")
    window_start: str = Field(alias="windowStart")
    window_end: str = Field(alias="windowEnd")
    gross_pnl_decimal: str = Field(alias="grossPnlDecimal")
    fee_cost_decimal: str = Field(alias="feeCostDecimal")
    slippage_cost_decimal: str = Field(alias="slippageCostDecimal")
    funding_cost_decimal: str = Field(alias="fundingCostDecimal")
    borrow_cost_decimal: str = Field(alias="borrowCostDecimal")
    other_cost_decimal: str = Field(alias="otherCostDecimal")
    execution_shortfall_decimal: str = Field(alias="executionShortfallDecimal")
    gross_traded_notional_decimal: str = Field(alias="grossTradedNotionalDecimal")
    net_pnl_decimal: str = Field(alias="netPnlDecimal")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator(
        "attribution_id",
        "capital_allocation_id",
        "strategy_id",
        "deployment_id",
        "position_group_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "gross_pnl_decimal",
        "fee_cost_decimal",
        "slippage_cost_decimal",
        "funding_cost_decimal",
        "borrow_cost_decimal",
        "other_cost_decimal",
        "execution_shortfall_decimal",
        "gross_traded_notional_decimal",
        "net_pnl_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return _decimal(value)

    @field_validator(
        "window_start",
        "window_end",
        "event_time",
        "available_at",
        mode="before",
    )
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_attribution(self) -> "StrategyPnlAttributionV1":
        if parse_utc_datetime(self.window_end) <= parse_utc_datetime(self.window_start):
            raise UnifiedRuntimeContractError("windowEnd must be later than windowStart")
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not precede eventTime")
        for field_name in (
            "fee_cost_decimal",
            "slippage_cost_decimal",
            "funding_cost_decimal",
            "borrow_cost_decimal",
            "other_cost_decimal",
            "execution_shortfall_decimal",
            "gross_traded_notional_decimal",
        ):
            _non_negative(getattr(self, field_name), field_name)
        expected_net = Decimal(self.gross_pnl_decimal) - sum(
            (
                Decimal(self.fee_cost_decimal),
                Decimal(self.slippage_cost_decimal),
                Decimal(self.funding_cost_decimal),
                Decimal(self.borrow_cost_decimal),
                Decimal(self.other_cost_decimal),
            ),
            Decimal("0"),
        )
        if Decimal(self.net_pnl_decimal) != expected_net:
            raise UnifiedRuntimeContractError(
                "netPnlDecimal must equal gross PnL minus explicit costs"
            )
        return self


class TimeWeightedReturnPeriodV1(UnifiedRuntimeModel):
    schema_version: Literal["time-weighted-return-period.v1"] = Field(alias="schemaVersion")
    period_id: str = Field(alias="periodId")
    window_start: str = Field(alias="windowStart")
    window_end: str = Field(alias="windowEnd")
    beginning_equity_decimal: str = Field(alias="beginningEquityDecimal")
    ending_equity_decimal: str = Field(alias="endingEquityDecimal")
    boundary_external_flow_decimal: str = Field(alias="boundaryExternalFlowDecimal")
    available_at: str = Field(alias="availableAt")

    @field_validator("period_id")
    @classmethod
    def _validate_period_id(cls, value: str) -> str:
        return _require_identifier(value, "periodId")

    @field_validator(
        "beginning_equity_decimal",
        "ending_equity_decimal",
        "boundary_external_flow_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return _decimal(value)

    @field_validator("window_start", "window_end", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_period(self) -> "TimeWeightedReturnPeriodV1":
        if Decimal(self.beginning_equity_decimal) <= 0:
            raise UnifiedRuntimeContractError("beginningEquityDecimal must be positive")
        if Decimal(self.ending_equity_decimal) < 0:
            raise UnifiedRuntimeContractError("endingEquityDecimal must not be negative")
        if parse_utc_datetime(self.window_end) <= parse_utc_datetime(self.window_start):
            raise UnifiedRuntimeContractError("windowEnd must be later than windowStart")
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.window_end):
            raise UnifiedRuntimeContractError("period availableAt must not precede windowEnd")
        return self


RoiMetricStatus = Literal["EVALUATED", "NOT_EVALUATED"]


class PortfolioRoiMetricV1(UnifiedRuntimeModel):
    metric_id: str = Field(alias="metricId")
    scope: Literal["account", "strategy", "position_group", "allocation"]
    subject_id: str = Field(alias="subjectId")
    metric_type: Literal[
        "net_pnl",
        "time_weighted_return",
        "return_on_average_capital",
        "return_on_average_margin",
        "rorac",
        "turnover",
        "execution_shortfall_ratio",
        "marginal_return_contribution",
    ] = Field(alias="metricType")
    status: RoiMetricStatus
    value_decimal: str | None = Field(default=None, alias="valueDecimal")
    numerator_decimal: str | None = Field(default=None, alias="numeratorDecimal")
    denominator_decimal: str | None = Field(default=None, alias="denominatorDecimal")
    reason_code: str | None = Field(default=None, alias="reasonCode")

    @field_validator("metric_id", "subject_id", "reason_code")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_identifier(value, info.field_name)

    @field_validator(
        "value_decimal",
        "numerator_decimal",
        "denominator_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_optional_decimals(cls, value: Any) -> str | None:
        return None if value is None else _decimal(value)

    @model_validator(mode="after")
    def _validate_metric(self) -> "PortfolioRoiMetricV1":
        if self.status == "EVALUATED":
            if self.value_decimal is None or self.reason_code is not None:
                raise UnifiedRuntimeContractError(
                    "evaluated ROI metrics require valueDecimal and no reasonCode"
                )
        elif self.value_decimal is not None or self.reason_code is None:
            raise UnifiedRuntimeContractError(
                "not-evaluated ROI metrics require reasonCode and no valueDecimal"
            )
        return self


class PortfolioRoiEvaluationV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-roi-evaluation.v1"] = Field(alias="schemaVersion")
    evaluation_id: str = Field(alias="evaluationId")
    capital_allocation_snapshot_hash: str = Field(alias="capitalAllocationSnapshotHash")
    portfolio_state_snapshot_hash: str = Field(alias="portfolioStateSnapshotHash")
    shadow: Literal[True] = True
    allocation_authorized: Literal[False] = Field(default=False, alias="allocationAuthorized")
    status: Literal["COMPLETE", "PARTIAL"]
    metrics: list[PortfolioRoiMetricV1]
    evaluated_at: str = Field(alias="evaluatedAt")
    evaluation_hash: str | None = Field(default=None, alias="evaluationHash")

    @field_validator("evaluation_id")
    @classmethod
    def _validate_evaluation_id(cls, value: str) -> str:
        return _require_identifier(value, "evaluationId")

    @field_validator(
        "capital_allocation_snapshot_hash",
        "portfolio_state_snapshot_hash",
        "evaluation_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator("evaluated_at", mode="before")
    @classmethod
    def _normalize_evaluated_at(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_evaluation(self) -> "PortfolioRoiEvaluationV1":
        partial = any(item.status == "NOT_EVALUATED" for item in self.metrics)
        if (self.status == "PARTIAL") != partial:
            raise UnifiedRuntimeContractError(
                "ROI evaluation status must reflect not-evaluated metrics"
            )
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"evaluatedAt", "evaluationHash"},
        )
        if self.evaluation_hash is not None and self.evaluation_hash != expected_hash:
            raise UnifiedRuntimeContractError(
                "evaluationHash does not match portfolio ROI evaluation"
            )
        return self

    def verify_evaluation_hash(self) -> bool:
        return self.evaluation_hash is not None and self.evaluation_hash == compute_runtime_contract_hash(
            self,
            exclude_root_fields={"evaluatedAt", "evaluationHash"},
        )


def build_capital_allocation_snapshot(
    *,
    snapshot_id: str,
    portfolio_snapshot: PortfolioStateSnapshotV1,
    effective_plans: Mapping[str, EffectiveRuntimePlanV1],
    allocations: Sequence[CapitalAllocationRecordV1 | Mapping[str, Any]],
    as_of: Any,
    available_at: Any,
) -> CapitalAllocationSnapshotV1:
    if not portfolio_snapshot.verify_snapshot_hash():
        raise UnifiedRuntimeContractError("U6 requires a hash-valid PortfolioStateSnapshotV1")
    if portfolio_snapshot.reconciliation_status != "RECONCILED":
        raise UnifiedRuntimeContractError("U6 requires a reconciled PortfolioStateSnapshotV1")
    if portfolio_snapshot.stale_components:
        raise UnifiedRuntimeContractError("U6 rejects stale PortfolioStateSnapshotV1 components")
    normalized = [
        item
        if isinstance(item, CapitalAllocationRecordV1)
        else CapitalAllocationRecordV1.model_validate(item)
        for item in allocations
    ]
    group_by_id = {
        item.position_group_id: item for item in portfolio_snapshot.position_groups
    }
    for item in normalized:
        group = group_by_id.get(item.position_group_id)
        if group is None or group.deployment_id != item.deployment_id:
            raise UnifiedRuntimeContractError(
                "capital allocation must reference a PortfolioStateSnapshotV1 position group "
                "owned by the same deployment"
            )
        plan = effective_plans.get(item.deployment_id)
        if plan is None:
            raise UnifiedRuntimeContractError(
                f"missing EffectiveRuntimePlanV1 for deployment: {item.deployment_id}"
            )
        if not plan.verify_plan_hash():
            raise UnifiedRuntimeContractError("U6 requires hash-valid EffectiveRuntimePlanV1")
        if plan.account_id != portfolio_snapshot.account_id:
            raise UnifiedRuntimeContractError(
                "EffectiveRuntimePlanV1 accountId must match PortfolioStateSnapshotV1"
            )
        if plan.deployment_id != item.deployment_id or plan.plan_hash != item.effective_runtime_plan_hash:
            raise UnifiedRuntimeContractError(
                "capital allocation must bind its deployment EffectiveRuntimePlanV1 hash"
            )
    normalized_as_of = canonical_utc_timestamp(as_of)
    if parse_utc_datetime(normalized_as_of) < parse_utc_datetime(
        portfolio_snapshot.available_at
    ):
        raise UnifiedRuntimeContractError(
            "capital allocation asOf must not precede PortfolioStateSnapshotV1 availableAt"
        )
    snapshot = CapitalAllocationSnapshotV1(
        schemaVersion="capital-allocation-snapshot.v1",
        snapshotId=snapshot_id,
        accountId=portfolio_snapshot.account_id,
        baseCurrency=portfolio_snapshot.base_currency,
        portfolioStateSnapshotId=portfolio_snapshot.snapshot_id,
        portfolioStateSnapshotHash=portfolio_snapshot.snapshot_hash,
        allocations=sorted(
            normalized,
            key=lambda item: (
                item.strategy_id,
                item.deployment_id,
                item.position_group_id,
                item.effective_from,
                item.allocation_id,
            ),
        ),
        asOf=normalized_as_of,
        availableAt=available_at,
    )
    return snapshot.with_computed_hash()


def _ratio_metric(
    *,
    metric_id: str,
    scope: Literal["account", "strategy", "position_group", "allocation"],
    subject_id: str,
    metric_type: Any,
    numerator: Decimal,
    denominator: Decimal,
    missing_reason: str,
) -> PortfolioRoiMetricV1:
    if denominator == 0:
        return PortfolioRoiMetricV1(
            metricId=metric_id,
            scope=scope,
            subjectId=subject_id,
            metricType=metric_type,
            status="NOT_EVALUATED",
            numeratorDecimal=numerator,
            denominatorDecimal=denominator,
            reasonCode=missing_reason,
        )
    with localcontext() as context:
        context.prec = 50
        value = numerator / denominator
    return PortfolioRoiMetricV1(
        metricId=metric_id,
        scope=scope,
        subjectId=subject_id,
        metricType=metric_type,
        status="EVALUATED",
        valueDecimal=value,
        numeratorDecimal=numerator,
        denominatorDecimal=denominator,
    )


def evaluate_portfolio_roi(
    *,
    evaluation_id: str,
    allocation_snapshot: CapitalAllocationSnapshotV1,
    attributions: Sequence[StrategyPnlAttributionV1 | Mapping[str, Any]],
    twr_periods: Sequence[TimeWeightedReturnPeriodV1 | Mapping[str, Any]],
    evaluated_at: Any,
) -> PortfolioRoiEvaluationV1:
    if not allocation_snapshot.verify_snapshot_hash():
        raise UnifiedRuntimeContractError("U6 requires a hash-valid CapitalAllocationSnapshotV1")
    normalized_attributions = [
        item
        if isinstance(item, StrategyPnlAttributionV1)
        else StrategyPnlAttributionV1.model_validate(item)
        for item in attributions
    ]
    normalized_periods = [
        item
        if isinstance(item, TimeWeightedReturnPeriodV1)
        else TimeWeightedReturnPeriodV1.model_validate(item)
        for item in twr_periods
    ]
    allocation_by_id = {
        item.allocation_id: item for item in allocation_snapshot.allocations
    }
    attribution_ids = [item.attribution_id for item in normalized_attributions]
    if len(set(attribution_ids)) != len(attribution_ids):
        raise UnifiedRuntimeContractError("attributionId values must be unique")
    covered_allocations: set[str] = set()
    for attribution in normalized_attributions:
        allocation = allocation_by_id.get(attribution.capital_allocation_id)
        if allocation is None:
            raise UnifiedRuntimeContractError(
                "PnL attribution references an unknown capitalAllocationId"
            )
        covered_allocations.add(allocation.allocation_id)
        if (
            attribution.strategy_id,
            attribution.deployment_id,
            attribution.position_group_id,
        ) != (
            allocation.strategy_id,
            allocation.deployment_id,
            allocation.position_group_id,
        ):
            raise UnifiedRuntimeContractError(
                "PnL attribution identity must match its capital allocation"
            )
        if parse_utc_datetime(attribution.window_start) < parse_utc_datetime(
            allocation.effective_from
        ) or (
            allocation.effective_to is not None
            and parse_utc_datetime(attribution.window_end)
            > parse_utc_datetime(allocation.effective_to)
        ):
            raise UnifiedRuntimeContractError(
                "PnL attribution window must be contained by its allocation window"
            )
    if covered_allocations != set(allocation_by_id):
        raise UnifiedRuntimeContractError(
            "PnL attribution must exactly cover capital allocations"
        )
    ordered_periods = sorted(normalized_periods, key=lambda item: item.window_start)
    period_ids = [item.period_id for item in ordered_periods]
    if len(set(period_ids)) != len(period_ids):
        raise UnifiedRuntimeContractError("TWR periodId values must be unique")
    for previous, current in zip(ordered_periods, ordered_periods[1:], strict=False):
        if parse_utc_datetime(previous.window_end) > parse_utc_datetime(
            current.window_start
        ):
            raise UnifiedRuntimeContractError("TWR periods must not overlap")

    account_id = allocation_snapshot.account_id
    total_net = sum(
        (Decimal(item.net_pnl_decimal) for item in normalized_attributions),
        Decimal("0"),
    )
    total_traded = sum(
        (Decimal(item.gross_traded_notional_decimal) for item in normalized_attributions),
        Decimal("0"),
    )
    total_shortfall = sum(
        (Decimal(item.execution_shortfall_decimal) for item in normalized_attributions),
        Decimal("0"),
    )
    average_capital = sum(
        (Decimal(item.average_capital_used_decimal) for item in allocation_snapshot.allocations),
        Decimal("0"),
    )
    average_margin = sum(
        (Decimal(item.average_margin_used_decimal) for item in allocation_snapshot.allocations),
        Decimal("0"),
    )
    allocated_risk = sum(
        (Decimal(item.allocated_risk_budget_decimal) for item in allocation_snapshot.allocations),
        Decimal("0"),
    )
    metrics: list[PortfolioRoiMetricV1] = [
        PortfolioRoiMetricV1(
            metricId="account:net-pnl",
            scope="account",
            subjectId=account_id,
            metricType="net_pnl",
            status="EVALUATED",
            valueDecimal=total_net,
            numeratorDecimal=total_net,
        ),
        _ratio_metric(
            metric_id="account:return-on-average-capital",
            scope="account",
            subject_id=account_id,
            metric_type="return_on_average_capital",
            numerator=total_net,
            denominator=average_capital,
            missing_reason="average_capital_unavailable",
        ),
        _ratio_metric(
            metric_id="account:return-on-average-margin",
            scope="account",
            subject_id=account_id,
            metric_type="return_on_average_margin",
            numerator=total_net,
            denominator=average_margin,
            missing_reason="average_margin_unavailable",
        ),
        _ratio_metric(
            metric_id="account:rorac",
            scope="account",
            subject_id=account_id,
            metric_type="rorac",
            numerator=total_net,
            denominator=allocated_risk,
            missing_reason="allocated_risk_budget_unavailable",
        ),
        _ratio_metric(
            metric_id="account:turnover",
            scope="account",
            subject_id=account_id,
            metric_type="turnover",
            numerator=total_traded,
            denominator=average_capital,
            missing_reason="average_capital_unavailable",
        ),
        _ratio_metric(
            metric_id="account:execution-shortfall-ratio",
            scope="account",
            subject_id=account_id,
            metric_type="execution_shortfall_ratio",
            numerator=total_shortfall,
            denominator=total_traded,
            missing_reason="traded_notional_unavailable",
        ),
    ]
    if ordered_periods:
        with localcontext() as context:
            context.prec = 50
            linked = Decimal("1")
            for period in ordered_periods:
                period_return = (
                    Decimal(period.ending_equity_decimal)
                    - Decimal(period.boundary_external_flow_decimal)
                    - Decimal(period.beginning_equity_decimal)
                ) / Decimal(period.beginning_equity_decimal)
                linked *= Decimal("1") + period_return
        metrics.append(
            PortfolioRoiMetricV1(
                metricId="account:time-weighted-return",
                scope="account",
                subjectId=account_id,
                metricType="time_weighted_return",
                status="EVALUATED",
                valueDecimal=linked - Decimal("1"),
            )
        )
    else:
        metrics.append(
            PortfolioRoiMetricV1(
                metricId="account:time-weighted-return",
                scope="account",
                subjectId=account_id,
                metricType="time_weighted_return",
                status="NOT_EVALUATED",
                reasonCode="twr_periods_unavailable",
            )
        )

    net_by_allocation: dict[str, Decimal] = {
        allocation_id: Decimal("0") for allocation_id in allocation_by_id
    }
    for attribution in normalized_attributions:
        net_by_allocation[attribution.capital_allocation_id] += Decimal(
            attribution.net_pnl_decimal
        )
    allocations_by_strategy: dict[str, list[CapitalAllocationRecordV1]] = {}
    allocations_by_group: dict[str, list[CapitalAllocationRecordV1]] = {}
    for allocation in allocation_snapshot.allocations:
        allocations_by_strategy.setdefault(allocation.strategy_id, []).append(allocation)
        allocations_by_group.setdefault(allocation.position_group_id, []).append(allocation)
    for strategy_id, strategy_allocations in sorted(allocations_by_strategy.items()):
        strategy_net = sum(
            (net_by_allocation[item.allocation_id] for item in strategy_allocations),
            Decimal("0"),
        )
        strategy_average_capital = sum(
            (Decimal(item.average_capital_used_decimal) for item in strategy_allocations),
            Decimal("0"),
        )
        strategy_risk = sum(
            (Decimal(item.allocated_risk_budget_decimal) for item in strategy_allocations),
            Decimal("0"),
        )
        metrics.extend(
            [
                PortfolioRoiMetricV1(
                    metricId=f"strategy:{strategy_id}:net-pnl",
                    scope="strategy",
                    subjectId=strategy_id,
                    metricType="net_pnl",
                    status="EVALUATED",
                    valueDecimal=strategy_net,
                    numeratorDecimal=strategy_net,
                ),
                _ratio_metric(
                    metric_id=f"strategy:{strategy_id}:return-on-average-capital",
                    scope="strategy",
                    subject_id=strategy_id,
                    metric_type="return_on_average_capital",
                    numerator=strategy_net,
                    denominator=strategy_average_capital,
                    missing_reason="average_capital_unavailable",
                ),
                _ratio_metric(
                    metric_id=f"strategy:{strategy_id}:rorac",
                    scope="strategy",
                    subject_id=strategy_id,
                    metric_type="rorac",
                    numerator=strategy_net,
                    denominator=strategy_risk,
                    missing_reason="allocated_risk_budget_unavailable",
                ),
            ]
        )
    for group_id, group_allocations in sorted(allocations_by_group.items()):
        group_net = sum(
            (net_by_allocation[item.allocation_id] for item in group_allocations),
            Decimal("0"),
        )
        group_average_capital = sum(
            (Decimal(item.average_capital_used_decimal) for item in group_allocations),
            Decimal("0"),
        )
        metrics.extend(
            [
                PortfolioRoiMetricV1(
                    metricId=f"position-group:{group_id}:net-pnl",
                    scope="position_group",
                    subjectId=group_id,
                    metricType="net_pnl",
                    status="EVALUATED",
                    valueDecimal=group_net,
                    numeratorDecimal=group_net,
                ),
                _ratio_metric(
                    metric_id=f"position-group:{group_id}:return-on-average-capital",
                    scope="position_group",
                    subject_id=group_id,
                    metric_type="return_on_average_capital",
                    numerator=group_net,
                    denominator=group_average_capital,
                    missing_reason="average_capital_unavailable",
                ),
            ]
        )
    for allocation_id, net_pnl in sorted(net_by_allocation.items()):
        metrics.append(
            _ratio_metric(
                metric_id=f"allocation:{allocation_id}:marginal-return-contribution",
                scope="allocation",
                subject_id=allocation_id,
                metric_type="marginal_return_contribution",
                numerator=net_pnl,
                denominator=average_capital,
                missing_reason="portfolio_average_capital_unavailable",
            )
        )
    evaluation = PortfolioRoiEvaluationV1(
        schemaVersion="portfolio-roi-evaluation.v1",
        evaluationId=evaluation_id,
        capitalAllocationSnapshotHash=allocation_snapshot.snapshot_hash,
        portfolioStateSnapshotHash=allocation_snapshot.portfolio_state_snapshot_hash,
        status=(
            "PARTIAL"
            if any(item.status == "NOT_EVALUATED" for item in metrics)
            else "COMPLETE"
        ),
        metrics=sorted(metrics, key=lambda item: item.metric_id),
        evaluatedAt=evaluated_at,
    )
    return evaluation.model_copy(
        update={
            "evaluation_hash": compute_runtime_contract_hash(
                evaluation,
                exclude_root_fields={"evaluatedAt", "evaluationHash"},
            )
        }
    )


__all__ = [
    "CapitalAllocationRecordV1",
    "CapitalAllocationSnapshotV1",
    "PortfolioRoiEvaluationV1",
    "PortfolioRoiMetricV1",
    "StrategyPnlAttributionV1",
    "TimeWeightedReturnPeriodV1",
    "build_capital_allocation_snapshot",
    "evaluate_portfolio_roi",
]
