"""Deterministic Phase 5 risk rules for one-way isolated linear perpetuals."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, field_validator

from .risk_domains import evaluate_risk_domain_data_gate
from .schemas.crypto_perpetual import (
    PerpetualExecutionPolicyV1,
    PerpetualPositionRiskV1,
)
from .schemas.unified_runtime import (
    InstrumentRefV1,
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    canonical_decimal_string,
    canonical_utc_timestamp,
    validate_u5_instrument_identity,
)


class PerpetualOrderRiskDecisionV1(UnifiedRuntimeModel):
    schema_version: Literal["perpetual-order-risk-decision.v1"] = Field(
        alias="schemaVersion"
    )
    decision: Literal["ALLOW", "ALLOW_REDUCE_ONLY", "BLOCK"]
    instrument_id: str = Field(alias="instrumentId")
    execution_target_id: str = Field(alias="executionTargetId")
    risk_increasing: bool = Field(alias="riskIncreasing")
    strict_reduce_only: bool = Field(alias="strictReduceOnly")
    current_contracts_decimal: str = Field(alias="currentContractsDecimal")
    projected_contracts_decimal: str = Field(alias="projectedContractsDecimal")
    reasons: list[str]
    evaluated_at: str = Field(alias="evaluatedAt")

    @field_validator("current_contracts_decimal", "projected_contracts_decimal", mode="before")
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator("evaluated_at", mode="before")
    @classmethod
    def _normalize_time(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)


def project_one_way_contracts(
    *,
    current_contracts_decimal: Any,
    side: Literal["BUY", "SELL"],
    quantity_decimal: Any,
) -> tuple[str, bool, bool]:
    """Return projected contracts, risk-increasing, and strict-reduction flags."""

    current = Decimal(canonical_decimal_string(current_contracts_decimal))
    quantity = Decimal(canonical_decimal_string(quantity_decimal))
    if quantity <= 0:
        raise UnifiedRuntimeContractError("quantityDecimal must be greater than zero")
    delta = quantity if side == "BUY" else -quantity
    projected = current + delta
    crosses_zero = current != 0 and projected != 0 and (current > 0) != (projected > 0)
    strict_reduction = (
        current > 0
        and side == "SELL"
        and projected >= 0
        and abs(projected) < abs(current)
    ) or (
        current < 0
        and side == "BUY"
        and projected <= 0
        and abs(projected) < abs(current)
    )
    if projected == 0 and current != 0:
        strict_reduction = True
    risk_increasing = abs(projected) > abs(current) or crosses_zero
    return canonical_decimal_string(projected), risk_increasing, strict_reduction


def evaluate_perpetual_order_risk(
    *,
    policy: PerpetualExecutionPolicyV1,
    instrument: InstrumentRefV1,
    side: Literal["BUY", "SELL"],
    quantity_decimal: Any,
    reduce_only: bool,
    position_effect: Literal["OPEN", "CLOSE", "AUTO"],
    current_contracts_decimal: Any,
    data_available_at: dict[str, Any],
    evaluated_at: Any,
    mode_matches: bool,
    reconciliation_ready: bool,
    position_risk: PerpetualPositionRiskV1 | None = None,
    allow_emergency_reduce_only: bool = False,
) -> PerpetualOrderRiskDecisionV1:
    """Evaluate an order without broker fallback or exchange-native assumptions."""

    validate_u5_instrument_identity(instrument)
    if (instrument.asset_class != "CRYPTO_PERPETUAL" or instrument.perpetual_contract_kind != "LINEAR"
            or instrument.settlement_currency != policy.settlement_currency):
        raise UnifiedRuntimeContractError("Perpetual settlement currency or product differs from the execution policy")
    if instrument.instrument_id not in policy.allowed_instrument_ids:
        raise UnifiedRuntimeContractError("instrumentId is not allowed by execution policy")
    if Decimal(instrument.quantity_step) <= 0:
        raise UnifiedRuntimeContractError("instrument quantityStep must be positive")
    quantity = Decimal(canonical_decimal_string(quantity_decimal))
    if quantity < Decimal(instrument.minimum_quantity):
        raise UnifiedRuntimeContractError("quantityDecimal is below instrument minimumQuantity")
    if quantity % Decimal(instrument.quantity_step) != 0:
        raise UnifiedRuntimeContractError("quantityDecimal does not align to quantityStep")

    projected, risk_increasing, strict_reduction = project_one_way_contracts(
        current_contracts_decimal=current_contracts_decimal,
        side=side,
        quantity_decimal=quantity,
    )
    reasons: list[str] = []
    if reduce_only and position_effect != "CLOSE":
        reasons.append("reduce_only_requires_close")
    if reduce_only and not strict_reduction:
        reasons.append("reduce_only_would_not_strictly_reduce")
    if not reduce_only and position_effect == "CLOSE":
        reasons.append("close_requires_reduce_only")
    if not mode_matches:
        reasons.append("mode_or_leverage_mismatch")
    if not reconciliation_ready:
        emergency_proven = (
            allow_emergency_reduce_only
            and reduce_only
            and strict_reduction
            and position_risk is not None
        )
        if not emergency_proven:
            reasons.append("reconciliation_not_ready")

    current = Decimal(canonical_decimal_string(current_contracts_decimal))
    if current != 0:
        if position_risk is None:
            reasons.append("position_risk_snapshot_missing")
        else:
            if position_risk.instrument_id != instrument.instrument_id:
                reasons.append("position_risk_instrument_mismatch")
            if position_risk.execution_target_id != policy.execution_target_id:
                reasons.append("position_risk_target_mismatch")
            if position_risk.settlement_currency != instrument.settlement_currency:
                reasons.append("position_risk_settlement_currency_mismatch")
            if Decimal(position_risk.signed_contracts_decimal) != current:
                reasons.append("position_risk_quantity_mismatch")
            distance = position_risk.liquidation_distance_decimal
            if distance is None:
                reasons.append("liquidation_distance_missing")
            elif (
                Decimal(distance) <= Decimal(policy.liquidation_distance_block_decimal)
                and risk_increasing
            ):
                reasons.append("liquidation_distance_block")

    data_decision = evaluate_risk_domain_data_gate(
        domain_id=policy.risk_domain_id,
        instrument=instrument,
        data_available_at=data_available_at,
        evaluated_at=evaluated_at,
        risk_increasing=risk_increasing,
    )
    if data_decision.missing_data_types:
        reasons.extend(f"missing_{item}" for item in data_decision.missing_data_types)
    if data_decision.stale_data_types:
        reasons.extend(f"stale_{item}" for item in data_decision.stale_data_types)

    hard_reasons = {
        "reduce_only_requires_close",
        "reduce_only_would_not_strictly_reduce",
        "close_requires_reduce_only",
        "mode_or_leverage_mismatch",
        "reconciliation_not_ready",
        "position_risk_snapshot_missing",
        "position_risk_instrument_mismatch",
        "position_risk_target_mismatch",
        "position_risk_settlement_currency_mismatch",
        "position_risk_quantity_mismatch",
        "liquidation_distance_missing",
        "liquidation_distance_block",
    }
    if hard_reasons.intersection(reasons) or (risk_increasing and data_decision.decision == "BLOCK"):
        decision: Literal["ALLOW", "ALLOW_REDUCE_ONLY", "BLOCK"] = "BLOCK"
    elif reduce_only and strict_reduction:
        decision = "ALLOW_REDUCE_ONLY"
    else:
        decision = "ALLOW"
    return PerpetualOrderRiskDecisionV1(
        schemaVersion="perpetual-order-risk-decision.v1",
        decision=decision,
        instrumentId=instrument.instrument_id,
        executionTargetId=policy.execution_target_id,
        riskIncreasing=risk_increasing,
        strictReduceOnly=strict_reduction,
        currentContractsDecimal=current_contracts_decimal,
        projectedContractsDecimal=projected,
        reasons=sorted(set(reasons)),
        evaluatedAt=evaluated_at,
    )
