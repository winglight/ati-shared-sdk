"""U1E deterministic runner parity artifacts with explicit evidence levels."""

from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, Field, field_validator, model_validator

from .runtime_parity_validation_index import (
    INDEX_THRESHOLD, validate_cost_bindings, validate_intent_uniqueness,
)

from .basket_oms import (
    BasketOmsEventV1,
    create_basket_portfolio_state,
    replay_basket_oms_lifecycle,
)
from .effective_runtime_plan import (
    EffectiveRuntimePlanV1,
    RuntimeEnvironment,
    validate_u2a_multi_asset_data_plan,
)
from .portfolio_projection import ProjectedPortfolioV1
from .portfolio_risk import (
    PortfolioRiskPolicyV1,
    RiskEvaluationPhase,
    RiskSubjectRefV1,
)
from .portfolio_risk_evaluator import (
    PortfolioRiskEvaluationV1,
    PortfolioRiskModelInputsV1,
    evaluate_portfolio_risk_shadow,
)
from .portfolio_state import PortfolioStateSnapshotV1
from .runtime_profiles import RuntimeModelProfileSnapshotV1
from .schemas.unified_runtime import (
    InstrumentRefV1,
    MultiAssetDataPlanV2,
    RunManifestV1,
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    canonical_decimal_string,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
)
from .schemas.unified_runtime_state import (
    OrderIntentV2,
    RuntimeFillCostObservationV1,
    RuntimeMarkObservationV1,
    StrategyIntentV2,
)

ParityLayer = Literal[
    "features",
    "signals",
    "riskDecisions",
    "orders",
    "fills",
    "positions",
    "pnl",
]
EvidenceLevel = Literal[
    "exact",
    "native_trace",
    "triggered_only",
    "aggregate_only",
    "projection",
    "missing",
]
REQUIRED_PARITY_LAYERS: tuple[ParityLayer, ...] = (
    "features",
    "signals",
    "riskDecisions",
    "orders",
    "fills",
    "positions",
    "pnl",
)
RUNNER_ONLY_SIGNAL_FIELDS = frozenset({"experimentId", "replaySource"})
SIGNAL_TIMESTAMP_FIELDS = frozenset(
    {"timestamp", "eventTime", "availableAt", "observedAt"}
)
SIGNAL_DECIMAL_FIELDS = frozenset(
    {
        "quantity",
        "targetQuantity",
        "riskAdjustedQuantity",
        "price",
        "entryPrice",
        "stopPrice",
        "confidence",
        "score",
    }
)
RUNNER_ONLY_RISK_METRIC_FIELDS = frozenset(
    {
        "workflowId",
        "strategyId",
        "specHash",
        "decisionTraceId",
        "sourcePackageKey",
        "shadowedAssetRules",
        "side",
    }
)


def canonicalize_runtime_decimal_value(value: Any) -> str:
    """Canonicalize a runner numeric at a schema-declared Decimal field."""

    if isinstance(value, bool):
        raise UnifiedRuntimeContractError("runner parity decimal values must not be bool")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise UnifiedRuntimeContractError("runner parity decimal values must be finite")
        return canonical_decimal_string(Decimal(str(value)))
    return canonical_decimal_string(value)


def canonicalize_runtime_parity_value(value: Any) -> Any:
    """Convert runner-native values into deterministic contract primitives."""

    if isinstance(value, BaseModel):
        return canonicalize_runtime_parity_value(
            value.model_dump(mode="json", by_alias=True, exclude_none=True)
        )
    if isinstance(value, Mapping):
        return {
            str(key): canonicalize_runtime_parity_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [canonicalize_runtime_parity_value(item) for item in value]
    if isinstance(value, datetime):
        return canonical_utc_timestamp(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise UnifiedRuntimeContractError("runner parity values must be finite")
        return canonical_decimal_string(Decimal(str(value)))
    if isinstance(value, Decimal):
        return canonical_decimal_string(value)
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise UnifiedRuntimeContractError(
        f"unsupported runner parity value: {type(value).__name__}"
    )


def canonicalize_runtime_feature_trace(
    observations: Sequence[Any],
) -> list[dict[str, Any]]:
    """Canonicalize feature outputs and merge chunked feature-set rows."""

    grouped_outputs: dict[tuple[str, str], list[Any]] = {}
    for raw_observation in observations:
        observation = _runtime_parity_mapping(
            raw_observation,
            label="runtime feature observation",
        )
        node_id = str(observation.get("nodeId") or "").strip()
        node_type = str(observation.get("nodeType") or "").strip()
        if not node_id or not node_type.startswith("feature."):
            raise UnifiedRuntimeContractError(
                "runtime feature observations require nodeId and feature.* nodeType"
            )
        identity = (node_id, node_type)
        if "output" not in observation:
            raise UnifiedRuntimeContractError(
                "runtime feature observations require explicit output"
            )
        grouped_outputs.setdefault(identity, []).append(observation["output"])

    trace: list[dict[str, Any]] = []
    for (node_id, node_type), raw_outputs in grouped_outputs.items():
        outputs = [canonicalize_runtime_parity_value(output) for output in raw_outputs]
        feature_sets: list[tuple[list[Any], Any]] = []
        for output in outputs:
            if not isinstance(output, Mapping) or output.get("type") != "feature_set":
                continue
            data = output.get("data")
            rows = data.get("featureRows") if isinstance(data, Mapping) else None
            if not isinstance(rows, list):
                continue
            feature_sets.append((rows, output.get("meta") or {}))
        if feature_sets:
            if len(feature_sets) != len(outputs):
                raise UnifiedRuntimeContractError(
                    "chunked runtime feature observations must use one output contract"
                )
            expected_meta = feature_sets[0][1]
            if any(meta != expected_meta for _, meta in feature_sets[1:]):
                raise UnifiedRuntimeContractError(
                    "chunked runtime feature observation metadata is inconsistent"
                )
            rows_by_identity: dict[tuple[str, str, str, str], Any] = {}
            anonymous_rows: dict[str, Any] = {}
            for rows, _ in feature_sets:
                for row in rows:
                    if not isinstance(row, Mapping):
                        raise UnifiedRuntimeContractError(
                            "runtime feature-set rows must be mappings"
                        )
                    canonical_row = canonicalize_runtime_parity_value(row)
                    row_identity = (
                        str(canonical_row.get("timestamp") or canonical_row.get("time") or ""),
                        str(canonical_row.get("end") or ""),
                        str(canonical_row.get("symbol") or ""),
                        str(canonical_row.get("timeframe") or ""),
                    )
                    if any(row_identity):
                        existing = rows_by_identity.get(row_identity)
                        if existing is not None and existing != canonical_row:
                            raise UnifiedRuntimeContractError(
                                "chunked runtime feature rows conflict at the same semantic identity"
                            )
                        rows_by_identity[row_identity] = canonical_row
                    else:
                        row_hash = compute_runtime_contract_hash(canonical_row)
                        anonymous_rows[row_hash] = canonical_row
            merged_rows = [
                rows_by_identity[key] for key in sorted(rows_by_identity)
            ] + [anonymous_rows[key] for key in sorted(anonymous_rows)]
            canonical_output: Any = {
                "type": "feature_set",
                "data": {"featureRows": merged_rows},
                "meta": expected_meta,
            }
        else:
            if len(outputs) != 1:
                raise UnifiedRuntimeContractError(
                    "runtime feature observation node identity must be unique"
                )
            canonical_output = outputs[0]
        trace.append(
            {
                "nodeId": node_id,
                "nodeType": node_type,
                "output": canonical_output,
            }
        )
    return sorted(trace, key=lambda item: (item["nodeId"], item["nodeType"]))


def canonicalize_runtime_signal_trace(signals: Sequence[Any]) -> list[dict[str, Any]]:
    """Canonicalize complete emitted signals across runner-only wrappers."""

    trace: list[dict[str, Any]] = []
    for raw_signal in signals:
        if isinstance(raw_signal, BaseModel):
            signal = raw_signal.model_dump(mode="json", by_alias=True, exclude_none=True)
        elif isinstance(raw_signal, Mapping):
            signal = raw_signal
        else:
            raise UnifiedRuntimeContractError(
                f"runtime signal trace rows must be mappings, got {type(raw_signal).__name__}"
            )
        trace.append(
            {
                str(key): (
                    canonical_utc_timestamp(value)
                    if str(key) in SIGNAL_TIMESTAMP_FIELDS and value is not None
                    else canonicalize_runtime_decimal_value(value)
                    if str(key) in SIGNAL_DECIMAL_FIELDS and value is not None
                    else canonicalize_runtime_parity_value(value)
                )
                for key, value in sorted(signal.items(), key=lambda item: str(item[0]))
                if str(key) not in RUNNER_ONLY_SIGNAL_FIELDS
                and not str(key).startswith("_")
            }
        )
    return trace


def canonicalize_runtime_order_trace(events: Sequence[Any]) -> list[dict[str, Any]]:
    """Canonicalize explicitly attributed V2 order lifecycle evidence."""

    trace: list[dict[str, Any]] = []
    seen_identities: set[tuple[str, str]] = set()
    for raw_event in events:
        event = _runtime_parity_mapping(raw_event, label="runtime order event")
        required_ids = {
            key: str(event.get(key) or "").strip()
            for key in (
                "intentId",
                "commandId",
                "clientOrderId",
                "strategyIntentId",
                "instrumentId",
            )
        }
        if any(not value for value in required_ids.values()):
            raise UnifiedRuntimeContractError(
                "runtime order events require complete V2 logical identity"
            )
        identity = (required_ids["commandId"], required_ids["clientOrderId"])
        if identity in seen_identities:
            raise UnifiedRuntimeContractError(
                "runtime order command/client identity must be unique"
            )
        seen_identities.add(identity)
        raw_status = str(event.get("status") or "").strip().lower().replace(" ", "_")
        if raw_status.startswith("reject"):
            status = "REJECTED"
        elif raw_status in {"cancelled", "canceled"}:
            status = "CANCELLED"
        elif raw_status in {
            "simulated",
            "submitted",
            "accepted",
            "partiallyfilled",
            "partially_filled",
            "filled",
        }:
            status = "ACCEPTED"
        else:
            raise UnifiedRuntimeContractError(
                f"unsupported runtime order status: {raw_status or '<missing>'}"
            )
        side = str(event.get("side") or "").strip().upper()
        if side not in {"BUY", "SELL"}:
            raise UnifiedRuntimeContractError("runtime order events require BUY/SELL side")
        if "reduceOnly" not in event or not isinstance(event.get("reduceOnly"), bool):
            raise UnifiedRuntimeContractError(
                "runtime order events require explicit reduceOnly bool"
            )
        quantity = event.get("quantityDecimal", event.get("quantity"))
        if quantity is None:
            raise UnifiedRuntimeContractError(
                "runtime order events require quantityDecimal"
            )
        event_time = (
            event.get("eventTime")
            or event.get("availableAt")
            or event.get("timestamp")
            or event.get("orderTimestamp")
            or event.get("executedAt")
        )
        if event_time is None:
            raise UnifiedRuntimeContractError("runtime order events require eventTime")
        item: dict[str, Any] = {
            **required_ids,
            "side": side,
            "quantityDecimal": canonicalize_runtime_decimal_value(quantity),
            "reduceOnly": event["reduceOnly"],
            "status": status,
            "eventTime": canonical_utc_timestamp(event_time),
        }
        rejection_reason = str(event.get("rejectionReason") or event.get("reason") or "").strip()
        if status == "REJECTED" and rejection_reason:
            item["rejectionReason"] = rejection_reason
        trace.append(item)
    return sorted(
        trace,
        key=lambda item: (
            item["eventTime"],
            item["commandId"],
            item["clientOrderId"],
        ),
    )


def canonicalize_runtime_fill_trace(events: Sequence[Any]) -> list[dict[str, Any]]:
    """Canonicalize authoritative fills through their V2 logical order identity."""

    trace: list[dict[str, Any]] = []
    for raw_event in events:
        event = _runtime_parity_mapping(raw_event, label="runtime fill event")
        required_ids = {
            key: str(event.get(key) or "").strip()
            for key in (
                "intentId",
                "commandId",
                "clientOrderId",
                "strategyIntentId",
                "instrumentId",
            )
        }
        if any(not value for value in required_ids.values()):
            raise UnifiedRuntimeContractError(
                "runtime fill events require complete V2 logical identity"
            )
        side = str(event.get("side") or "").strip().upper()
        if side not in {"BUY", "SELL"}:
            raise UnifiedRuntimeContractError("runtime fill events require BUY/SELL side")
        if "reduceOnly" not in event or not isinstance(event.get("reduceOnly"), bool):
            raise UnifiedRuntimeContractError(
                "runtime fill events require explicit reduceOnly bool"
            )
        quantity = event.get("quantityDecimal", event.get("quantity"))
        price = event.get("priceDecimal", event.get("price"))
        if quantity is None or price is None:
            raise UnifiedRuntimeContractError(
                "runtime fill events require quantityDecimal and priceDecimal"
            )
        event_time = (
            event.get("eventTime")
            or event.get("availableAt")
            or event.get("timestamp")
        )
        if event_time is None:
            raise UnifiedRuntimeContractError("runtime fill events require eventTime")
        fee = event.get("feeDecimal", event.get("commission", event.get("fee", 0)))
        multiplier = event.get(
            "priceMultiplierDecimal",
            event.get("priceMultiplier", event.get("pointValue", 1)),
        )
        trace.append(
            {
                **required_ids,
                "side": side,
                "reduceOnly": event["reduceOnly"],
                "quantityDecimal": canonicalize_runtime_decimal_value(quantity),
                "priceDecimal": canonicalize_runtime_decimal_value(price),
                "feeDecimal": canonicalize_runtime_decimal_value(fee),
                "priceMultiplierDecimal": canonicalize_runtime_decimal_value(
                    multiplier
                ),
                "eventTime": canonical_utc_timestamp(event_time),
            }
        )
    return sorted(
        trace,
        key=lambda item: (
            item["eventTime"],
            item["commandId"],
            item["clientOrderId"],
            item["priceDecimal"],
            item["quantityDecimal"],
        ),
    )


def _runtime_parity_mapping(value: Any, *, label: str) -> Mapping[str, Any]:
    if isinstance(value, BaseModel):
        payload = value.model_dump(mode="json", by_alias=True, exclude_none=True)
        if isinstance(payload, Mapping):
            return payload
    if isinstance(value, Mapping):
        return value
    raise UnifiedRuntimeContractError(
        f"{label} rows must be mappings, got {type(value).__name__}"
    )


def project_runtime_fill_cost_attribution(
    observations: Sequence[RuntimeFillCostObservationV1 | Mapping[str, Any]],
    *,
    fills: Sequence[Any],
) -> dict[str, Any]:
    """Reconcile explicit benchmark evidence one-for-one with authoritative fills."""

    canonical_fills = canonicalize_runtime_fill_trace(fills)
    parsed = [
        RuntimeFillCostObservationV1.model_validate(observation)
        for observation in observations
    ]
    if not parsed:
        raise UnifiedRuntimeContractError(
            "fill cost attribution requires at least one explicit observation"
        )
    if len(parsed) != len(canonical_fills):
        raise UnifiedRuntimeContractError(
            "fill cost observations must cover every authoritative fill"
        )
    observation_by_identity = {
        (item.command_id, item.client_order_id, item.fill_ordinal): item
        for item in parsed
    }
    if len(observation_by_identity) != len(parsed):
        raise UnifiedRuntimeContractError(
            "fill cost observations must be unique by logical fill identity"
        )
    ordinals: dict[tuple[str, str], int] = {}
    rows: list[dict[str, Any]] = []
    total_slippage = Decimal("0")
    all_market_impact = bool(parsed) and all(
        item.market_impact_cost_decimal is not None for item in parsed
    )
    total_market_impact = Decimal("0")
    for fill in canonical_fills:
        order_identity = (fill["commandId"], fill["clientOrderId"])
        ordinal = ordinals.get(order_identity, 0)
        ordinals[order_identity] = ordinal + 1
        observation = observation_by_identity.get((*order_identity, ordinal))
        if observation is None:
            raise UnifiedRuntimeContractError(
                "fill cost observation is missing for authoritative fill"
            )
        expected = {
            "instrumentId": observation.instrument_id,
            "side": observation.side,
            "quantityDecimal": observation.quantity_decimal,
            "priceDecimal": observation.fill_price_decimal,
            "priceMultiplierDecimal": observation.price_multiplier_decimal,
            "eventTime": observation.event_time,
        }
        if any(fill.get(key) != value for key, value in expected.items()):
            raise UnifiedRuntimeContractError(
                "fill cost observation does not reconcile with authoritative fill"
            )
        fill_price = Decimal(observation.fill_price_decimal)
        reference_price = Decimal(observation.reference_price_decimal)
        adverse_price = (
            fill_price - reference_price
            if observation.side == "BUY"
            else reference_price - fill_price
        )
        slippage_cost = (
            adverse_price
            * Decimal(observation.quantity_decimal)
            * Decimal(observation.price_multiplier_decimal)
        )
        total_slippage += slippage_cost
        row: dict[str, Any] = {
            "commandId": observation.command_id,
            "clientOrderId": observation.client_order_id,
            "fillOrdinal": observation.fill_ordinal,
            "instrumentId": observation.instrument_id,
            "side": observation.side,
            "quantityDecimal": observation.quantity_decimal,
            "benchmarkType": observation.benchmark_type,
            "referencePriceDecimal": observation.reference_price_decimal,
            "fillPriceDecimal": observation.fill_price_decimal,
            "priceMultiplierDecimal": observation.price_multiplier_decimal,
            "adverseSlippagePriceDecimal": canonical_decimal_string(adverse_price),
            "slippageCostDecimal": canonical_decimal_string(slippage_cost),
            "eventTime": observation.event_time,
        }
        if all_market_impact:
            market_impact = Decimal(observation.market_impact_cost_decimal or "0")
            total_market_impact += market_impact
            row["marketImpactCostDecimal"] = canonical_decimal_string(market_impact)
        rows.append(row)
    result: dict[str, Any] = {
        "slippageEvidence": "native_trace",
        "marketImpactEvidence": "native_trace" if all_market_impact else "missing",
        "totalSlippageCostDecimal": canonical_decimal_string(total_slippage),
        "fills": rows,
    }
    if all_market_impact:
        result["totalMarketImpactCostDecimal"] = canonical_decimal_string(
            total_market_impact
        )
    return result


def _canonical_risk_decision(value: Any) -> str:
    normalized = str(value or "").strip().upper()
    aliases = {
        "ALLOWED": "ALLOW",
        "PASSED": "ALLOW",
        "PASS": "ALLOW",
        "REJECT": "BLOCK",
        "REJECTED": "BLOCK",
        "BLOCKED": "BLOCK",
        "DEGRADED": "DEGRADE",
        "REDUCE": "DEGRADE",
        "NOT_EVALUATED": "NOT_EVALUATED",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in {"ALLOW", "BLOCK", "DEGRADE", "SKIP", "ERROR", "NOT_EVALUATED"}:
        raise UnifiedRuntimeContractError(
            f"unsupported runtime risk decision: {value!r}"
        )
    return normalized


def _canonical_risk_rule_results(
    raw_rules: Any,
    *,
    fallback_decision: str,
) -> list[dict[str, Any]]:
    if raw_rules is None:
        return []
    if not isinstance(raw_rules, Sequence) or isinstance(raw_rules, (str, bytes, bytearray)):
        raise UnifiedRuntimeContractError("runtime risk rule results must be a sequence")
    results: list[dict[str, Any]] = []
    for raw_rule in raw_rules:
        rule = _runtime_parity_mapping(raw_rule, label="runtime risk rule result")
        rule_id = str(rule.get("ruleId") or rule.get("id") or "").strip()
        if not rule_id:
            raise UnifiedRuntimeContractError("runtime risk rule result requires ruleId")
        reasons = rule.get("reasons")
        reason = rule.get("reason") or rule.get("message")
        if reason is None and isinstance(reasons, Sequence) and not isinstance(
            reasons, (str, bytes, bytearray)
        ):
            reason = "; ".join(str(item) for item in reasons if str(item).strip())
        item: dict[str, Any] = {
            "ruleId": rule_id,
            "decision": _canonical_risk_decision(
                rule.get("decision") or fallback_decision
            ),
        }
        if item["decision"] == "ALLOW":
            continue
        if reason is not None and str(reason).strip():
            item["reason"] = str(reason).strip()
        if rule.get("metrics") is not None:
            metrics = _runtime_parity_mapping(
                rule["metrics"],
                label="runtime risk rule metrics",
            )
            item["metrics"] = canonicalize_runtime_parity_value(
                {
                    str(key): value
                    for key, value in metrics.items()
                    if str(key) not in RUNNER_ONLY_RISK_METRIC_FIELDS
                }
            )
        results.append(item)
    return sorted(results, key=lambda item: (item["ruleId"], repr(item)))


def canonicalize_runtime_risk_decision_trace(
    events: Sequence[Any],
) -> list[dict[str, Any]]:
    """Canonicalize Simulation/Paper risk decisions by behavior, not envelope."""

    trace: list[dict[str, Any]] = []
    for raw_event in events:
        event = _runtime_parity_mapping(raw_event, label="runtime risk decision")
        payload = event.get("payload")
        decision_payload = payload if isinstance(payload, Mapping) else event
        signal = event.get("signal")
        signal_payload = signal if isinstance(signal, Mapping) else {}
        raw_decision = (
            decision_payload.get("riskDecision")
            or decision_payload.get("decision")
            or event.get("decision")
            or decision_payload.get("status")
        )
        decision = _canonical_risk_decision(raw_decision)
        timestamp = (
            decision_payload.get("eventTime")
            or decision_payload.get("timestamp")
            or signal_payload.get("eventTime")
            or signal_payload.get("timestamp")
            or event.get("eventTime")
            or event.get("timestamp")
            or event.get("occurredAt")
            or event.get("occurred_at")
        )
        item: dict[str, Any] = {"decision": decision}
        if timestamp is not None:
            item["timestamp"] = canonical_utc_timestamp(timestamp)
        symbol = decision_payload.get("symbol") or event.get("symbol") or signal_payload.get("symbol")
        if symbol is not None and str(symbol).strip():
            item["symbol"] = str(symbol).strip().upper()
        side = decision_payload.get("side") or event.get("side") or signal_payload.get("side") or signal_payload.get("action")
        if side is not None and str(side).strip():
            item["side"] = str(side).strip().upper()
        quantity = decision_payload.get("quantity")
        if quantity is None:
            quantity = signal_payload.get("quantity")
        if quantity is None:
            quantity = signal_payload.get("riskAdjustedQuantity")
        if quantity is not None:
            item["quantity"] = canonicalize_runtime_decimal_value(quantity)
        raw_reasons = decision_payload.get("reasons", event.get("reasons"))
        if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, (str, bytes, bytearray)):
            reasons = [str(reason).strip() for reason in raw_reasons if str(reason).strip()]
        else:
            reason = decision_payload.get("reason") or event.get("reason")
            reasons = [str(reason).strip()] if reason is not None and str(reason).strip() else []
        item["reasons"] = reasons
        raw_rules = (
            decision_payload.get("ruleResults")
            or decision_payload.get("events")
            or event.get("ruleResults")
        )
        rules = _canonical_risk_rule_results(
            raw_rules,
            fallback_decision=decision,
        )
        top_rule_id = str(decision_payload.get("ruleId") or "").strip()
        if (
            decision != "ALLOW"
            and top_rule_id
            and not any(rule["ruleId"] == top_rule_id for rule in rules)
        ):
            rules.append({"ruleId": top_rule_id, "decision": decision})
            rules.sort(key=lambda rule: (rule["ruleId"], repr(rule)))
        item["ruleResults"] = rules
        adjustments = event.get("adjustments") or decision_payload.get("adjustments")
        if isinstance(adjustments, Mapping) and adjustments:
            item["adjustments"] = canonicalize_runtime_parity_value(adjustments)
        trace.append(item)
    return sorted(
        trace,
        key=lambda item: (
            str(item.get("timestamp") or ""),
            str(item.get("symbol") or ""),
            str(item.get("side") or ""),
            repr(item),
        ),
    )


class RuntimeFeatureNodeIdentityV1(UnifiedRuntimeModel):
    node_id: str = Field(alias="nodeId")
    node_type: str = Field(alias="nodeType")

    @field_validator("node_id")
    @classmethod
    def _validate_node_id(cls, value: str) -> str:
        return _require_identifier(value, "nodeId")

    @field_validator("node_type")
    @classmethod
    def _validate_node_type(cls, value: str) -> str:
        normalized = str(value or "").strip()
        if not normalized.startswith("feature."):
            raise UnifiedRuntimeContractError(
                "expected feature node type must use the feature.* namespace"
            )
        return normalized


class RuntimeParityShadowInputV1(UnifiedRuntimeModel):
    """Explicit, non-authoritative manifest/plan pair supplied to a runner."""

    schema_version: Literal["unified-runtime-shadow-input.v1"] = Field(alias="schemaVersion")
    run_manifest: RunManifestV1 = Field(alias="runManifest")
    effective_runtime_plan: EffectiveRuntimePlanV1 = Field(alias="effectiveRuntimePlan")
    order_intents: list[OrderIntentV2] = Field(default_factory=list, alias="orderIntents")
    basket_strategy_intent: StrategyIntentV2 | None = Field(
        default=None,
        alias="basketStrategyIntent",
    )
    basket_oms_events: list[BasketOmsEventV1] = Field(
        default_factory=list,
        alias="basketOmsEvents",
    )
    profile_snapshots: list[RuntimeModelProfileSnapshotV1] = Field(
        default_factory=list,
        alias="profileSnapshots",
    )
    expected_feature_nodes: list[RuntimeFeatureNodeIdentityV1] = Field(
        default_factory=list,
        alias="expectedFeatureNodes",
    )
    mark_observation: RuntimeMarkObservationV1 | None = Field(
        default=None,
        alias="markObservation",
    )
    fill_cost_observations: list[RuntimeFillCostObservationV1] = Field(
        default_factory=list,
        alias="fillCostObservations",
    )
    multi_asset_data_plan: MultiAssetDataPlanV2 | None = Field(
        default=None,
        alias="multiAssetDataPlan",
    )
    instrument_refs: list[InstrumentRefV1] = Field(
        default_factory=list,
        alias="instrumentRefs",
    )
    portfolio_state_snapshot: PortfolioStateSnapshotV1 | None = Field(
        default=None, alias="portfolioStateSnapshot"
    )
    projected_portfolio: ProjectedPortfolioV1 | None = Field(
        default=None, alias="projectedPortfolio"
    )
    portfolio_risk_policy: PortfolioRiskPolicyV1 | None = Field(
        default=None, alias="portfolioRiskPolicy"
    )
    portfolio_risk_subject: RiskSubjectRefV1 | None = Field(
        default=None, alias="portfolioRiskSubject"
    )
    portfolio_risk_phase: RiskEvaluationPhase | None = Field(
        default=None, alias="portfolioRiskPhase"
    )
    portfolio_risk_model_inputs: PortfolioRiskModelInputsV1 | None = Field(
        default=None, alias="portfolioRiskModelInputs"
    )

    @model_validator(mode="after")
    def _validate_identity(self) -> "RuntimeParityShadowInputV1":
        manifest = self.run_manifest
        plan = self.effective_runtime_plan
        if manifest.manifest_hash is None or not manifest.verify_manifest_hash():
            raise UnifiedRuntimeContractError("shadow input requires verified RunManifest hash")
        if plan.plan_hash is None or not plan.verify_plan_hash():
            raise UnifiedRuntimeContractError("shadow input requires verified EffectiveRuntimePlan hash")
        if manifest.effective_runtime_plan_id != plan.plan_id:
            raise UnifiedRuntimeContractError("shadow input manifest and plan IDs do not match")
        if manifest.effective_runtime_plan_hash != plan.plan_hash:
            raise UnifiedRuntimeContractError("shadow input manifest and plan hashes do not match")
        if manifest.environment != plan.environment:
            raise UnifiedRuntimeContractError("shadow input manifest and plan environments do not match")
        if manifest.workflow_id != plan.workflow_id:
            raise UnifiedRuntimeContractError("shadow input manifest and plan workflow IDs do not match")
        if manifest.workflow_version != plan.workflow_version:
            raise UnifiedRuntimeContractError("shadow input manifest and plan workflow versions do not match")
        if manifest.strategy_spec_hash != plan.strategy_spec_hash:
            raise UnifiedRuntimeContractError("shadow input manifest and plan strategy hashes do not match")
        if (self.multi_asset_data_plan is None) != (not self.instrument_refs):
            raise UnifiedRuntimeContractError(
                "shadow input multiAssetDataPlan and instrumentRefs must be supplied together"
            )
        if self.multi_asset_data_plan is not None:
            validate_u2a_multi_asset_data_plan(
                self.multi_asset_data_plan,
                plan,
                self.instrument_refs,
            )
            refs = {item.instrument_id: item for item in self.instrument_refs}
            for instrument_id in self.multi_asset_data_plan.universe.observation_universe:
                instrument = refs[instrument_id]
                if manifest.instrument_metadata_versions.get(instrument_id) != instrument.metadata_version:
                    raise UnifiedRuntimeContractError(
                        f"U2A observation instrument {instrument_id} is absent or drifted in RunManifest metadata"
                    )
        if (self.basket_strategy_intent is None) != (not self.basket_oms_events):
            raise UnifiedRuntimeContractError(
                "shadow input basketStrategyIntent and basketOmsEvents must be supplied together"
            )
        if self.basket_strategy_intent is not None:
            if (
                self.multi_asset_data_plan is None
                or self.multi_asset_data_plan.execution_mode != "basket"
            ):
                raise UnifiedRuntimeContractError(
                    "basket lifecycle requires multiAssetDataPlan executionMode=basket"
                )
            if self.basket_strategy_intent.deployment_id != plan.deployment_id:
                raise UnifiedRuntimeContractError(
                    "basket StrategyIntentV2 deploymentId does not match EffectiveRuntimePlan"
                )
        if self.mark_observation is not None:
            if self.mark_observation.dataset_snapshot_id not in manifest.dataset_snapshot_ids:
                raise UnifiedRuntimeContractError(
                    "shadow input markObservation datasetSnapshotId is outside the RunManifest"
                )
            if self.mark_observation.instrument_id not in manifest.instrument_metadata_versions:
                raise UnifiedRuntimeContractError(
                    "shadow input markObservation instrumentId is outside RunManifest metadata"
                )
        profiles = {profile.kind: profile for profile in plan.profile_refs}
        manifest_profile_ids = {
            "fee": manifest.fee_profile_ref,
            "cost": manifest.cost_model_version,
            "fill": manifest.fill_model_version,
            "execution": manifest.execution_model_version,
        }
        for kind, manifest_profile_id in manifest_profile_ids.items():
            profile = profiles.get(kind)
            if profile is None or profile.profile_id != manifest_profile_id:
                raise UnifiedRuntimeContractError(
                    f"shadow input RunManifest {kind} profile does not match EffectiveRuntimePlan"
                )
        cost_profile = profiles["cost"]
        if max(len(self.order_intents), len(self.fill_cost_observations)) > INDEX_THRESHOLD:
            validate_cost_bindings(self.order_intents, self.fill_cost_observations, cost_profile.profile_id)
        else:
            intent_by_order_identity = {
                (intent.command_id, intent.client_order_id): intent
                for intent in self.order_intents
            }
            observed_fill_identities: set[tuple[str, str, int]] = set()
            observed_quantity_by_order: dict[tuple[str, str], Decimal] = {}
            for observation in self.fill_cost_observations:
                order_identity = (observation.command_id, observation.client_order_id)
                intent = intent_by_order_identity.get(order_identity)
                if intent is None:
                    raise UnifiedRuntimeContractError(
                        "fillCostObservations require matching explicit OrderIntentV2"
                    )
                if observation.cost_profile_id != cost_profile.profile_id:
                    raise UnifiedRuntimeContractError(
                        "fillCostObservation costProfileId does not match EffectiveRuntimePlan"
                    )
                if (
                    observation.instrument_id != intent.instrument_id
                    or observation.side != intent.side
                ):
                    raise UnifiedRuntimeContractError(
                        "fillCostObservation instrument/side does not match OrderIntentV2"
                    )
                fill_identity = (*order_identity, observation.fill_ordinal)
                if fill_identity in observed_fill_identities:
                    raise UnifiedRuntimeContractError(
                        "fillCostObservations must be unique by command/client/fillOrdinal"
                    )
                observed_fill_identities.add(fill_identity)
                observed_quantity_by_order[order_identity] = (
                    observed_quantity_by_order.get(order_identity, Decimal("0"))
                    + Decimal(observation.quantity_decimal)
                )
                if observed_quantity_by_order[order_identity] > Decimal(
                    intent.quantity_decimal
                ):
                    raise UnifiedRuntimeContractError(
                        "fillCostObservation quantity exceeds OrderIntentV2 quantity"
                    )
        if self.profile_snapshots:
            snapshots = {snapshot.kind: snapshot for snapshot in self.profile_snapshots}
            if len(snapshots) != len(self.profile_snapshots):
                raise UnifiedRuntimeContractError(
                    "shadow input profileSnapshots must be unique by kind"
                )
            if set(snapshots) != {"fee", "cost", "fill", "execution"}:
                raise UnifiedRuntimeContractError(
                    "shadow input profileSnapshots must contain fee, cost, fill, and execution"
                )
            for kind, snapshot in snapshots.items():
                profile = profiles[kind]
                if (
                    snapshot.profile_id != profile.profile_id
                    or snapshot.version != profile.version
                    or snapshot.content_hash != profile.content_hash
                ):
                    raise UnifiedRuntimeContractError(
                        f"shadow input {kind} profileSnapshot does not match EffectiveRuntimePlan ref"
                    )
        expected_features = [
            (node.node_id, node.node_type) for node in self.expected_feature_nodes
        ]
        if len(expected_features) != len(set(expected_features)):
            raise UnifiedRuntimeContractError(
                "shadow input expectedFeatureNodes must be unique by nodeId/nodeType"
            )
        if len(self.order_intents) > INDEX_THRESHOLD:
            validate_intent_uniqueness(self.order_intents, basket=self.basket_strategy_intent is not None)
        else:
            intent_ids = [intent.intent_id for intent in self.order_intents]
            command_ids = [intent.command_id for intent in self.order_intents]
            client_order_ids = [intent.client_order_id for intent in self.order_intents]
            strategy_intent_ids = [intent.strategy_intent_id for intent in self.order_intents]
            if any(
                len(values) != len(set(values))
                for values in (
                    intent_ids,
                    command_ids,
                    client_order_ids,
                )
            ) or (
                self.basket_strategy_intent is None
                and len(strategy_intent_ids) != len(set(strategy_intent_ids))
            ):
                raise UnifiedRuntimeContractError(
                    "shadow input OrderIntentV2 identities must be unique"
                )
        plan_targets = {
            (binding.instrument_id, binding.execution_target_id)
            for binding in plan.instrument_bindings
        }
        for intent in self.order_intents:
            if intent.effective_runtime_plan_hash != plan.plan_hash:
                raise UnifiedRuntimeContractError(
                    "shadow OrderIntentV2 effectiveRuntimePlanHash does not match plan"
                )
            if (intent.instrument_id, intent.execution_target_id) not in plan_targets:
                raise UnifiedRuntimeContractError(
                    "shadow OrderIntentV2 target is absent from EffectiveRuntimePlan bindings"
                )
            if (
                self.multi_asset_data_plan is not None
                and intent.instrument_id
                not in self.multi_asset_data_plan.universe.execution_universe
            ):
                raise UnifiedRuntimeContractError(
                    "U2A OrderIntentV2 instrumentId is outside executionUniverse"
                )
        if self.basket_strategy_intent is not None:
            basket_instruments = {
                target.instrument_id for target in self.basket_strategy_intent.targets
            }
            execution_universe = set(
                self.multi_asset_data_plan.universe.execution_universe  # type: ignore[union-attr]
            )
            if basket_instruments != execution_universe:
                raise UnifiedRuntimeContractError(
                    "basket StrategyIntentV2 targets must exactly match executionUniverse"
                )
            initial_basket = create_basket_portfolio_state(
                state_id=f"{manifest.run_id}:basket-shadow",
                run_id=manifest.run_id,
                strategy_intent=self.basket_strategy_intent,
                order_intents=self.order_intents,
            )
            replay_basket_oms_lifecycle(initial_basket, self.basket_oms_events)
        portfolio_bundle = (
            self.portfolio_state_snapshot,
            self.projected_portfolio,
            self.portfolio_risk_policy,
            self.portfolio_risk_subject,
            self.portfolio_risk_phase,
        )
        if any(item is not None for item in portfolio_bundle) and not all(
            item is not None for item in portfolio_bundle
        ):
            raise UnifiedRuntimeContractError(
                "portfolio risk shadow requires snapshot/projection/policy/subject/phase together"
            )
        if self.portfolio_state_snapshot is not None:
            evaluate_runtime_portfolio_risk_shadow(self)
        return self


def evaluate_runtime_portfolio_risk_shadow(
    shadow_input: RuntimeParityShadowInputV1,
) -> PortfolioRiskEvaluationV1 | None:
    snapshot = shadow_input.portfolio_state_snapshot
    projection = shadow_input.projected_portfolio
    policy = shadow_input.portfolio_risk_policy
    subject = shadow_input.portfolio_risk_subject
    phase = shadow_input.portfolio_risk_phase
    if snapshot is None:
        return None
    if projection is None or policy is None or subject is None or phase is None:
        raise UnifiedRuntimeContractError("portfolio risk shadow bundle is incomplete")
    return evaluate_portfolio_risk_shadow(
        evaluation_id=f"{snapshot.snapshot_id}:portfolio-risk:{phase}",
        snapshot=snapshot,
        projection=projection,
        policy=policy,
        subject=subject,
        phase=phase,
        model_inputs=shadow_input.portfolio_risk_model_inputs,
    )


def compute_runtime_portfolio_risk_input_hash(
    shadow_input: RuntimeParityShadowInputV1,
) -> str | None:
    evaluation = evaluate_runtime_portfolio_risk_shadow(shadow_input)
    if evaluation is None:
        return None
    return compute_runtime_contract_hash(
        {
            "snapshotHash": evaluation.snapshot_hash,
            "projectionHash": evaluation.projection_hash,
            "policyHash": evaluation.policy_hash,
            "modelInputsHash": evaluation.model_inputs_hash,
            "subject": evaluation.subject,
            "phase": evaluation.phase,
        }
    )


def project_runtime_portfolio_risk_shadow(
    shadow_input: RuntimeParityShadowInputV1,
) -> list[dict[str, Any]] | None:
    evaluation = evaluate_runtime_portfolio_risk_shadow(shadow_input)
    if evaluation is None:
        return None
    return [
        evaluation.model_dump(mode="json", by_alias=True, exclude_none=True)
    ]


class RuntimeParityLayerEvidenceV1(UnifiedRuntimeModel):
    layer: ParityLayer
    evidence_level: EvidenceLevel = Field(alias="evidenceLevel")
    content_hash: str | None = Field(default=None, alias="contentHash")
    item_count: int | None = Field(default=None, alias="itemCount", ge=0)
    note: str | None = None

    @field_validator("content_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        if value is None:
            return None
        return _require_sha256(value, "contentHash")

    @model_validator(mode="after")
    def _validate_evidence(self) -> "RuntimeParityLayerEvidenceV1":
        if self.evidence_level == "missing":
            if self.content_hash is not None or self.item_count is not None:
                raise UnifiedRuntimeContractError("missing evidence must not claim hash or item count")
        elif self.content_hash is None:
            raise UnifiedRuntimeContractError("non-missing evidence requires contentHash")
        return self


class RuntimeParityArtifactV1(UnifiedRuntimeModel):
    schema_version: Literal["runtime-parity-artifact.v1"] = Field(alias="schemaVersion")
    artifact_id: str = Field(alias="artifactId")
    run_manifest_id: str = Field(alias="runManifestId")
    run_manifest_hash: str = Field(alias="runManifestHash")
    effective_runtime_plan_id: str = Field(alias="effectiveRuntimePlanId")
    effective_runtime_plan_hash: str = Field(alias="effectiveRuntimePlanHash")
    spec_ownership_preview_hash: str | None = Field(
        default=None, alias="specOwnershipPreviewHash"
    )
    parity_input_hash: str | None = Field(default=None, alias="parityInputHash")
    multi_asset_data_plan_hash: str | None = Field(
        default=None,
        alias="multiAssetDataPlanHash",
    )
    portfolio_risk_input_hash: str | None = Field(
        default=None, alias="portfolioRiskInputHash"
    )
    runner_environment: RuntimeEnvironment = Field(alias="runnerEnvironment")
    layers: list[RuntimeParityLayerEvidenceV1] = Field(min_length=7, max_length=7)
    captured_at: str = Field(alias="capturedAt")
    artifact_hash: str | None = Field(default=None, alias="artifactHash")

    @field_validator("artifact_id", "run_manifest_id", "effective_runtime_plan_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "run_manifest_hash",
        "effective_runtime_plan_hash",
        "spec_ownership_preview_hash",
        "parity_input_hash",
        "multi_asset_data_plan_hash",
        "portfolio_risk_input_hash",
        "artifact_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        if value is None:
            return None
        return _require_sha256(value, info.field_name)

    @field_validator("captured_at", mode="before")
    @classmethod
    def _normalize_captured_at(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_layers_and_hash(self) -> "RuntimeParityArtifactV1":
        layer_names = [item.layer for item in self.layers]
        if set(layer_names) != set(REQUIRED_PARITY_LAYERS) or len(layer_names) != len(set(layer_names)):
            raise UnifiedRuntimeContractError("parity artifact requires each canonical layer exactly once")
        if self.artifact_hash is not None and self.artifact_hash != self.compute_artifact_hash():
            raise UnifiedRuntimeContractError("artifactHash does not match canonical parity artifact")
        return self

    def compute_artifact_hash(self) -> str:
        return compute_runtime_contract_hash(
            self,
            exclude_root_fields={"capturedAt", "artifactHash"},
        )

    def with_computed_hash(self) -> "RuntimeParityArtifactV1":
        return self.model_copy(update={"artifact_hash": self.compute_artifact_hash()})


class RuntimeParityLayerDiffV1(UnifiedRuntimeModel):
    layer: ParityLayer
    status: Literal["MATCH", "BEHAVIOR_DIFF", "EVIDENCE_GAP"]
    reference_evidence_level: EvidenceLevel = Field(alias="referenceEvidenceLevel")
    candidate_evidence_level: EvidenceLevel = Field(alias="candidateEvidenceLevel")
    reference_hash: str | None = Field(default=None, alias="referenceHash")
    candidate_hash: str | None = Field(default=None, alias="candidateHash")


class RuntimeParityComparisonV1(UnifiedRuntimeModel):
    schema_version: Literal["runtime-parity-comparison.v1"] = Field(alias="schemaVersion")
    identity_matches: bool = Field(alias="identityMatches")
    comparable: bool
    behavior_matches: bool = Field(alias="behaviorMatches")
    layer_diffs: list[RuntimeParityLayerDiffV1] = Field(alias="layerDiffs")


def compute_runtime_parity_input_hash(
    run_manifest: RunManifestV1,
    effective_plan: EffectiveRuntimePlanV1,
    multi_asset_data_plan: MultiAssetDataPlanV2 | None = None,
    portfolio_risk_input_hash: str | None = None,
) -> str:
    """Hash replay semantics while excluding runner/deployment routing identity."""

    bindings = sorted(
        (
            {
                "instrumentId": binding.instrument_id,
                "instrumentRefHash": binding.instrument_ref_hash,
                "metadataVersion": binding.metadata_version,
            }
            for binding in effective_plan.instrument_bindings
        ),
        key=lambda item: item["instrumentId"],
    )
    policies = sorted(
        (
            {
                "policyType": policy.policy_type,
                "version": policy.version,
                "contentHash": policy.content_hash,
            }
            for policy in effective_plan.policy_refs
        ),
        key=lambda item: item["policyType"],
    )
    profiles = sorted(
        (
            {
                "kind": profile.kind,
                "version": profile.version,
                "contentHash": profile.content_hash,
            }
            for profile in effective_plan.profile_refs
        ),
        key=lambda item: item["kind"],
    )
    payload = {
            "workflowId": run_manifest.workflow_id,
            "workflowVersion": run_manifest.workflow_version,
            "strategySpecHash": run_manifest.strategy_spec_hash,
            "randomSeed": run_manifest.random_seed,
            "workflowEngineVersion": run_manifest.workflow_engine_version,
            "nodeRegistryVersion": run_manifest.node_registry_version,
            "datasetSnapshotIds": sorted(run_manifest.dataset_snapshot_ids),
            "portfolioModelVersion": run_manifest.portfolio_model_version,
            "riskModelVersion": run_manifest.risk_model_version,
            "instrumentMetadataVersions": dict(
                sorted(run_manifest.instrument_metadata_versions.items())
            ),
            "sharedSdkProtocolFingerprint": (
                run_manifest.shared_sdk_protocol_fingerprint
            ),
            "instrumentBindings": bindings,
            "policyRefs": policies,
            "profileRefs": profiles,
        }
    if multi_asset_data_plan is not None:
        payload["multiAssetDataPlanHash"] = compute_runtime_contract_hash(
            multi_asset_data_plan
        )
    if portfolio_risk_input_hash is not None:
        payload["portfolioRiskInputHash"] = _require_sha256(
            portfolio_risk_input_hash, "portfolioRiskInputHash"
        )
    return compute_runtime_contract_hash(payload)


def build_runtime_parity_artifact(
    *,
    artifact_id: str,
    run_manifest: RunManifestV1,
    effective_plan: EffectiveRuntimePlanV1,
    runner_environment: RuntimeEnvironment,
    layer_payloads: Mapping[ParityLayer, Any | None],
    evidence_levels: Mapping[ParityLayer, EvidenceLevel],
    captured_at: str,
    notes: Mapping[ParityLayer, str] | None = None,
    multi_asset_data_plan: MultiAssetDataPlanV2 | None = None,
    portfolio_risk_input_hash: str | None = None,
) -> RuntimeParityArtifactV1:
    if run_manifest.manifest_hash is None or not run_manifest.verify_manifest_hash():
        raise UnifiedRuntimeContractError("parity artifact requires verified RunManifest hash")
    if effective_plan.plan_hash is None or not effective_plan.verify_plan_hash():
        raise UnifiedRuntimeContractError("parity artifact requires verified EffectiveRuntimePlan hash")
    if run_manifest.effective_runtime_plan_id != effective_plan.plan_id:
        raise UnifiedRuntimeContractError("RunManifest effective plan ID does not match")
    if run_manifest.effective_runtime_plan_hash != effective_plan.plan_hash:
        raise UnifiedRuntimeContractError("RunManifest effective plan hash does not match")
    if run_manifest.environment != runner_environment or effective_plan.environment != runner_environment:
        raise UnifiedRuntimeContractError("runner environment does not match manifest and effective plan")
    if set(layer_payloads) != set(REQUIRED_PARITY_LAYERS):
        raise UnifiedRuntimeContractError("layer payloads must declare every canonical parity layer")
    if set(evidence_levels) != set(REQUIRED_PARITY_LAYERS):
        raise UnifiedRuntimeContractError("evidence levels must declare every canonical parity layer")

    from .runtime_parity_stream import StreamedRuntimeParityPayload
    layers: list[RuntimeParityLayerEvidenceV1] = []
    for layer in REQUIRED_PARITY_LAYERS:
        payload = layer_payloads[layer]
        level = evidence_levels[layer]
        if level == "missing":
            if payload is not None:
                raise UnifiedRuntimeContractError(f"missing layer {layer} must not provide payload")
            content_hash = None
            item_count = None
        else:
            if payload is None:
                raise UnifiedRuntimeContractError(f"non-missing layer {layer} requires payload")
            if isinstance(payload, StreamedRuntimeParityPayload):
                content_hash, item_count = payload.content_hash, payload.item_count
            else:
                content_hash = compute_runtime_contract_hash(payload)
                item_count = len(payload) if isinstance(payload, (list, tuple, dict)) else 1
        layers.append(
            RuntimeParityLayerEvidenceV1(
                layer=layer,
                evidenceLevel=level,
                contentHash=content_hash,
                itemCount=item_count,
                note=(notes or {}).get(layer),
            )
        )

    artifact = RuntimeParityArtifactV1(
        schemaVersion="runtime-parity-artifact.v1",
        artifactId=artifact_id,
        runManifestId=run_manifest.run_id,
        runManifestHash=run_manifest.manifest_hash,
        effectiveRuntimePlanId=effective_plan.plan_id,
        effectiveRuntimePlanHash=effective_plan.plan_hash,
        specOwnershipPreviewHash=(
            effective_plan.spec_ownership_preview.preview_hash
            if effective_plan.spec_ownership_preview is not None
            else None
        ),
        parityInputHash=compute_runtime_parity_input_hash(
            run_manifest,
            effective_plan,
            multi_asset_data_plan,
            portfolio_risk_input_hash,
        ),
        multiAssetDataPlanHash=(
            compute_runtime_contract_hash(multi_asset_data_plan)
            if multi_asset_data_plan is not None
            else None
        ),
        portfolioRiskInputHash=portfolio_risk_input_hash,
        runnerEnvironment=runner_environment,
        layers=layers,
        capturedAt=captured_at,
    )
    return artifact.with_computed_hash()


def compare_runtime_parity_artifacts(
    reference: RuntimeParityArtifactV1,
    candidate: RuntimeParityArtifactV1,
) -> RuntimeParityComparisonV1:
    if (
        reference.parity_input_hash is not None
        and candidate.parity_input_hash is not None
    ):
        identity_matches = (
            reference.parity_input_hash == candidate.parity_input_hash
        )
    else:
        identity_matches = (
            reference.run_manifest_hash == candidate.run_manifest_hash
            and reference.effective_runtime_plan_hash
            == candidate.effective_runtime_plan_hash
        )
    reference_layers = {item.layer: item for item in reference.layers}
    candidate_layers = {item.layer: item for item in candidate.layers}
    diffs: list[RuntimeParityLayerDiffV1] = []
    for layer in REQUIRED_PARITY_LAYERS:
        left = reference_layers[layer]
        right = candidate_layers[layer]
        comparable = left.evidence_level in {"exact", "native_trace"} and right.evidence_level in {
            "exact",
            "native_trace",
        }
        status: Literal["MATCH", "BEHAVIOR_DIFF", "EVIDENCE_GAP"]
        if not comparable:
            status = "EVIDENCE_GAP"
        elif left.content_hash == right.content_hash:
            status = "MATCH"
        else:
            status = "BEHAVIOR_DIFF"
        diffs.append(
            RuntimeParityLayerDiffV1(
                layer=layer,
                status=status,
                referenceEvidenceLevel=left.evidence_level,
                candidateEvidenceLevel=right.evidence_level,
                referenceHash=left.content_hash,
                candidateHash=right.content_hash,
            )
        )
    fully_comparable = identity_matches and all(item.status != "EVIDENCE_GAP" for item in diffs)
    return RuntimeParityComparisonV1(
        schemaVersion="runtime-parity-comparison.v1",
        identityMatches=identity_matches,
        comparable=fully_comparable,
        behaviorMatches=(
            fully_comparable
            and all(item.status == "MATCH" for item in diffs)
        ),
        layerDiffs=diffs,
    )
