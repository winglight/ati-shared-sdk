"""Versioned execution/spec templates shared by Studio and local runtimes.

Provider names live only in catalog metadata and parameter values.  The
materialized Risk/EE documents and fee components remain provider-neutral.
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .symbols import extract_known_symbol_root


class TemplateRef(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    template_id: str = Field(alias="templateId")
    template_version: str = Field(alias="templateVersion")
    template_hash: str | None = Field(default=None, alias="templateHash")


class SourceRef(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    label: str
    url: str
    verified_at: datetime = Field(alias="verifiedAt")


class SpecTemplate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    template_id: str = Field(alias="templateId")
    template_version: str = Field(alias="templateVersion")
    kind: Literal["risk", "ee"]
    name: str
    category: str = "general"
    provider: str | None = None
    program: str | None = None
    effective_from: datetime = Field(alias="effectiveFrom")
    effective_to: datetime | None = Field(default=None, alias="effectiveTo")
    review_due_at: datetime | None = Field(default=None, alias="reviewDueAt")
    source_refs: list[SourceRef] = Field(default_factory=list, alias="sourceRefs")
    spec: dict[str, Any]
    template_hash: str | None = Field(default=None, alias="templateHash")

    @model_validator(mode="after")
    def _set_hash(self) -> "SpecTemplate":
        expected = content_hash(self.model_dump(by_alias=True, exclude={"template_hash"}, mode="json"))
        if self.template_hash is not None and self.template_hash != expected:
            raise ValueError("templateHash does not match template content")
        self.template_hash = expected
        return self

    def ref(self) -> TemplateRef:
        return TemplateRef(
            templateId=self.template_id,
            templateVersion=self.template_version,
            templateHash=self.template_hash,
        )

    def materialize(self) -> dict[str, Any]:
        return deepcopy(self.spec)


class SpecTemplateBundle(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    bundle_id: str = Field(alias="bundleId")
    bundle_version: str = Field(alias="bundleVersion")
    risk_template_ref: TemplateRef = Field(alias="riskTemplateRef")
    ee_template_ref: TemplateRef = Field(alias="eeTemplateRef")


class InstrumentPolicy(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    asset_classes: list[str] = Field(default_factory=list, alias="assetClasses")
    allowed_roots: list[str] = Field(default_factory=list, alias="allowedRoots")
    allowed_symbols_source: str | None = Field(default=None, alias="allowedSymbolsSource")
    active_contracts_only: bool = Field(default=False, alias="activeContractsOnly")
    allow_options: bool = Field(default=False, alias="allowOptions")
    allow_stocks: bool = Field(default=False, alias="allowStocks")
    allow_futures: bool = Field(default=False, alias="allowFutures")


class TaskTemplate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    template_id: str = Field(alias="templateId")
    template_version: str = Field(alias="templateVersion")
    name: str
    category: str = "general"
    applies_to: list[Literal["backtest", "simulation"]] = Field(alias="appliesTo")
    adapter_profile_id: str | None = Field(default=None, alias="adapterProfileId")
    risk_template_ref: TemplateRef | None = Field(default=None, alias="riskTemplateRef")
    ee_template_ref: TemplateRef | None = Field(default=None, alias="eeTemplateRef")
    defaults_by_run_type: dict[str, dict[str, Any]] = Field(default_factory=dict, alias="defaultsByRunType")
    execution_defaults: dict[str, Any] = Field(default_factory=dict, alias="executionDefaults")
    instrument_policy: InstrumentPolicy = Field(default_factory=InstrumentPolicy, alias="instrumentPolicy")
    monte_carlo_defaults: dict[str, Any] = Field(default_factory=dict, alias="monteCarloDefaults")
    program_analysis_defaults: dict[str, Any] = Field(default_factory=dict, alias="programAnalysisDefaults")
    report_profile_ref: dict[str, Any] = Field(default_factory=dict, alias="reportProfileRef")
    optimization_defaults: dict[str, Any] = Field(default_factory=dict, alias="optimizationDefaults")
    template_hash: str | None = Field(default=None, alias="templateHash")

    @model_validator(mode="after")
    def _set_hash(self) -> "TaskTemplate":
        expected = content_hash(self.model_dump(by_alias=True, exclude={"template_hash"}, mode="json"))
        if self.template_hash is not None and self.template_hash != expected:
            raise ValueError("templateHash does not match template content")
        self.template_hash = expected
        return self

    def defaults_for(self, run_type: Literal["backtest", "simulation"]) -> dict[str, Any]:
        if run_type not in self.applies_to:
            raise ValueError(f"task template {self.template_id} does not apply to {run_type}")
        if self.defaults_by_run_type:
            return deepcopy(self.defaults_by_run_type.get(run_type) or {})
        return {
            "execution": deepcopy(self.execution_defaults),
            "instrumentPolicy": self.instrument_policy.model_dump(by_alias=True, mode="json"),
            "monteCarlo": deepcopy(self.monte_carlo_defaults),
            "reportProfileRef": deepcopy(self.report_profile_ref),
            "optimization": deepcopy(self.optimization_defaults),
        }


class FeeComponent(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    type: Literal[
        "fixed_per_order",
        "per_contract_per_side",
        "product_round_turn",
        "per_share",
        "notional_rate",
        "sell_only_per_share",
        "sell_only_notional_rate",
        "minimum_per_order",
        "maximum_per_order",
        "monthly_fixed_cost",
        "profit_split",
    ]
    label: str | None = None
    amount: Decimal | None = None
    rate: Decimal | None = None
    product_rates: dict[str, Decimal] = Field(default_factory=dict, alias="productRates")
    asset_classes: list[str] = Field(default_factory=list, alias="assetClasses")
    charge_timing: str | None = Field(default=None, alias="chargeTiming")
    allocate_to_sides: Literal["half_each_side", "full_each_side"] = Field(default="half_each_side", alias="allocateToSides")
    min_per_order: Decimal | None = Field(default=None, alias="minPerOrder")
    max_per_order: Decimal | None = Field(default=None, alias="maxPerOrder")
    max_order_notional_rate: Decimal | None = Field(default=None, alias="maxOrderNotionalRate")
    round_up_to_currency_minor_unit: bool = Field(default=False, alias="roundUpToCurrencyMinorUnit")


class FeeProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    fee_profile_id: str = Field(alias="feeProfileId")
    version: str
    name: str
    currency: str = "USD"
    effective_from: datetime = Field(alias="effectiveFrom")
    effective_to: datetime | None = Field(default=None, alias="effectiveTo")
    components: list[FeeComponent]
    economics: dict[str, Any] = Field(default_factory=dict)
    source_refs: list[SourceRef] = Field(default_factory=list, alias="sourceRefs")
    unknown_product_policy: Literal["reject_task"] = Field(default="reject_task", alias="unknownProductPolicy")
    unknown_asset_policy: Literal["reject_task"] = Field(default="reject_task", alias="unknownAssetPolicy")
    profile_hash: str | None = Field(default=None, alias="profileHash")

    @model_validator(mode="after")
    def _set_hash(self) -> "FeeProfile":
        expected = content_hash(self.model_dump(by_alias=True, exclude={"profile_hash"}, mode="json"))
        if self.profile_hash is not None and self.profile_hash != expected:
            raise ValueError("profileHash does not match fee profile content")
        self.profile_hash = expected
        return self


class FeeFill(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    product: str
    asset_class: str = Field(alias="assetClass")
    side: Literal["buy", "sell"]
    quantity: Decimal = Field(gt=0)
    price: Decimal = Field(gt=0)
    is_first_fill_for_order: bool = Field(default=True, alias="isFirstFillForOrder")


class FeeCharge(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    component_type: str = Field(alias="componentType")
    label: str | None = None
    amount: Decimal


class FeeCalculation(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    fee_profile_id: str = Field(alias="feeProfileId")
    profile_hash: str = Field(alias="profileHash")
    currency: str
    charges: list[FeeCharge]
    total: Decimal


class UnknownFeeProfileError(ValueError):
    pass


class UnsupportedFeeInstrumentError(ValueError):
    pass


def content_hash(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return f"sha256:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"


def _ceil_minor_unit(value: Decimal) -> Decimal:
    return (value * Decimal("100")).to_integral_value(rounding=ROUND_CEILING) / Decimal("100")


def calculate_fill_fees(profile: FeeProfile, fill: FeeFill) -> FeeCalculation:
    """Calculate provider-neutral fill costs or reject unsupported instruments."""

    product = fill.product.strip().upper()
    asset_class = fill.asset_class.strip().upper()
    quantity = abs(fill.quantity)
    notional = quantity * fill.price
    raw_charges: list[FeeCharge] = []
    applicable_trade_component = False
    minimums: list[Decimal] = []
    maximums: list[Decimal] = []

    for component in profile.components:
        if component.type in {"monthly_fixed_cost", "profit_split"}:
            continue
        allowed_assets = {item.strip().upper() for item in component.asset_classes}
        if allowed_assets and asset_class not in allowed_assets:
            continue
        amount = Decimal("0")
        if component.type == "product_round_turn":
            fee_product = extract_known_symbol_root(product, component.product_rates) or product
            rate = component.product_rates.get(fee_product)
            if rate is None:
                continue
            applicable_trade_component = True
            side_factor = Decimal("0.5") if component.allocate_to_sides == "half_each_side" else Decimal("1")
            amount = rate * quantity * side_factor
        elif component.type == "per_contract_per_side":
            if component.rate is None:
                raise ValueError("per_contract_per_side component requires rate")
            applicable_trade_component = True
            amount = component.rate * quantity
        elif component.type in {"per_share", "sell_only_per_share"}:
            if component.type.startswith("sell_only") and fill.side != "sell":
                continue
            if component.rate is None:
                raise ValueError(f"{component.type} component requires rate")
            applicable_trade_component = True
            amount = component.rate * quantity
        elif component.type in {"notional_rate", "sell_only_notional_rate"}:
            if component.type.startswith("sell_only") and fill.side != "sell":
                continue
            if component.rate is None:
                raise ValueError(f"{component.type} component requires rate")
            applicable_trade_component = True
            amount = component.rate * notional
        elif component.type == "fixed_per_order":
            if not fill.is_first_fill_for_order:
                continue
            applicable_trade_component = True
            amount = component.amount or Decimal("0")
        elif component.type == "minimum_per_order":
            minimums.append(component.amount or component.min_per_order or Decimal("0"))
            continue
        elif component.type == "maximum_per_order":
            if component.max_order_notional_rate is not None:
                maximums.append(component.max_order_notional_rate * notional)
            else:
                maximums.append(component.amount or component.max_per_order or Decimal("0"))
            continue
        if component.max_per_order is not None:
            amount = min(amount, component.max_per_order)
        if component.max_order_notional_rate is not None:
            amount = min(amount, component.max_order_notional_rate * notional)
        if component.round_up_to_currency_minor_unit and amount > 0:
            amount = _ceil_minor_unit(amount)
        raw_charges.append(FeeCharge(componentType=component.type, label=component.label, amount=amount))

    if not applicable_trade_component:
        raise UnsupportedFeeInstrumentError(
            f"fee profile {profile.fee_profile_id} does not support {asset_class}:{product}"
        )

    total = sum((item.amount for item in raw_charges), Decimal("0"))
    if minimums and fill.is_first_fill_for_order:
        minimum = max(minimums)
        if total < minimum:
            raw_charges.append(FeeCharge(componentType="minimum_per_order", amount=minimum - total))
            total = minimum
    if maximums and fill.is_first_fill_for_order:
        maximum = min(maximums)
        if total > maximum:
            raw_charges.append(FeeCharge(componentType="maximum_per_order", amount=maximum - total))
            total = maximum
    total = total.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
    return FeeCalculation(
        feeProfileId=profile.fee_profile_id,
        profileHash=profile.profile_hash,
        currency=profile.currency,
        charges=raw_charges,
        total=total,
    )


_LEGACY_VERIFIED_AT = datetime(2026, 7, 21, tzinfo=UTC)
_VERIFIED_AT = datetime(2026, 8, 2, tzinfo=UTC)

TOPSTEP_SUPPORTED_FUTURE_ROOTS = (
    "ES", "MES", "NQ", "MNQ", "RTY", "M2K", "YM", "MYM",
)
TOPSTEP_PRODUCT_MULTIPLIERS = {
    "ES": 1.0,
    "MES": 0.1,
    "NQ": 1.0,
    "MNQ": 0.1,
    "RTY": 1.0,
    "M2K": 0.1,
    "YM": 1.0,
    "MYM": 0.1,
}
TOPSTEP_ROUND_TURN_RATES = {
    "ES": Decimal("3.78"),
    "MES": Decimal("1.22"),
    "NQ": Decimal("3.78"),
    "MNQ": Decimal("1.22"),
    "RTY": Decimal("3.78"),
    "M2K": Decimal("1.22"),
    "YM": Decimal("3.78"),
    "MYM": Decimal("1.22"),
}

TOPSTEP_RULE_SOURCES = [
    SourceRef(label="Trading Combine Parameters", url="https://help.topstep.com/en/articles/8284197-trading-combine-parameters", verifiedAt=_VERIFIED_AT),
    SourceRef(label="Permitted Products", url="https://help.topstep.com/en/articles/8284206-when-and-what-products-can-i-trade", verifiedAt=_VERIFIED_AT),
    SourceRef(label="Maximum Loss Limit", url="https://help.topstep.com/en/articles/8284204-what-is-the-maximum-loss-limit", verifiedAt=_VERIFIED_AT),
    SourceRef(label="Daily Loss Limit", url="https://help.topstep.com/en/articles/10490293-daily-loss-limit-in-the-trading-combine-and-express-funded-account", verifiedAt=_VERIFIED_AT),
    SourceRef(label="Consistency", url="https://help.topstep.com/en/articles/8284208-consistency-at-topstep", verifiedAt=_VERIFIED_AT),
]


def _topstep_risk_spec() -> dict[str, Any]:
    return {
        "schemaVersion": "risk.v2",
        "riskSpecId": "risk-spec-18d47d42-8c99-4345-a899-0774477ee431",
        "enabled": True,
        "mode": "strategy_first",
        "scope": "strategy",
        "target": {"symbols": list(TOPSTEP_SUPPORTED_FUTURE_ROOTS), "assetClass": "FUT"},
        "rules": {
            "preEntry": [{
                "ruleId": "market_close_protection",
                "type": "market_close_protection",
                "enabled": True,
                "params": {"timezone": "America/Chicago", "marketCloseTime": "15:10", "marketReopenTime": "17:00", "noEntryBeforeCloseMinutes": 5, "forceCloseBeforeCloseMinutes": 2, "forceClosePosition": True},
            }],
            "order": [{
                "ruleId": "position_limit",
                "type": "position_limit",
                "enabled": True,
                "params": {"classification": "compliance_breach", "maxMiniEquivalent": 5, "productMultipliers": TOPSTEP_PRODUCT_MULTIPLIERS},
            }],
            "position": [],
            "account": [
                {"ruleId": "equity_floor.trailing_eod_balance", "type": "equity_floor", "enabled": True, "params": {"classification": "hard_breach", "metric": "realtime_equity_after_fees", "thresholdMode": "trailing_eod_balance", "initialBalance": 50000, "amount": 2000, "upperLock": 50000, "operator": "lte", "warningBufferAmount": 300, "liquidationBufferAmount": 150, "includeEstimatedExitCost": True}},
                {"ruleId": "period_profit_objective.evaluation_phase", "type": "period_profit_objective", "enabled": True, "params": {"classification": "objective", "window": "evaluation_phase", "amount": 3000}},
                {"ruleId": "best_period_ratio.trading_session", "type": "best_period_ratio", "enabled": True, "params": {"classification": "objective", "numeratorPeriod": "trading_session", "denominator": "total_net_profit", "maxRatio": 0.5}},
                {"ruleId": "period_loss_limit.trading_session", "type": "period_loss_limit", "enabled": True, "params": {"classification": "session_lock", "window": "trading_session", "amount": 1000, "maximumLossLimitRatio": 0.5, "timezone": "America/Chicago", "sessionReopenTime": "17:00", "action": "flatten_and_lock_session"}},
                {"ruleId": "period_profit_objective.calendar_month", "type": "period_profit_objective", "enabled": False, "params": {"classification": "local_guard", "window": "calendar_month", "amount": 0}},
                {"ruleId": "period_loss_limit.calendar_month", "type": "period_loss_limit", "enabled": False, "params": {"classification": "local_guard", "window": "calendar_month", "amount": 0}},
                {"ruleId": "period_profit_cap.calendar_month", "type": "period_profit_cap", "enabled": False, "params": {"classification": "local_guard", "window": "calendar_month", "amount": 0}},
            ],
        },
        "arbitration": {"decisionPolicy": "most_restrictive", "blockOnCritical": True},
        "telemetry": {"emitDecisionTrace": True, "emitRuleBreakdown": True},
    }


def _topstep_ee_spec() -> dict[str, Any]:
    return {
        "schemaVersion": "ee.v2",
        "eeSpecId": "ee-spec-e53b8123-e338-431d-a59d-5f7e6ebd611b",
        "enabled": True,
        "mode": "strategy_first",
        "strategyEESpec": {
            "templateId": "ee_template.topstep_50k_combine",
            "scope": "strategy_position",
            "target": {"symbols": list(TOPSTEP_SUPPORTED_FUTURE_ROOTS), "positionScope": "strategy_symbol_position"},
            "runtime": {"evaluationFrequency": "on_price_update", "timeframe": "1m", "priceSource": "last", "allowIntrabarRiskExit": True, "allowIntrabarProfitUpdate": False},
            "layers": {
                "risk": [{
                    "ruleId": "hard_stop.fixed_points",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {
                        "mode": "fixed_points",
                        "value": 10,
                        "unit": "points",
                        "orderType": "stop_market",
                        "triggerMode": "realtime_price",
                        "orderLink": "broker_side_oco_preferred",
                    },
                }],
                "profit": [{
                    "ruleId": "take_profit.rr",
                    "layer": "profit",
                    "type": "takeProfit",
                    "enabled": True,
                    "params": {
                        "mode": "risk_reward",
                        "rr": 2,
                        "action": "exit_position",
                        "orderType": "limit",
                        "triggerMode": "realtime_price",
                        "orderLink": "broker_side_oco_preferred",
                    },
                }],
                "state": [{
                    "ruleId": "emergency_exit.account_risk_intent",
                    "layer": "state",
                    "type": "emergencyExit",
                    "enabled": True,
                    "params": {
                        "trigger": "account_risk_exit_intent",
                        "action": "exit_position",
                        "reduceOnly": True,
                    },
                }],
            },
            "arbitration": {"decisionPolicy": "highest_priority", "riskOverridesProfit": True, "profitLayerMayOnlyTightenRisk": True, "oneCloseActionPerEvaluation": True},
        },
    }


RISK_TOPSTEP_50K = SpecTemplate(
    templateId="risk_template.topstep_50k_combine",
    templateVersion="2026.08.02.1",
    kind="risk",
    name="Topstep 50K Combine",
    category="prop_firm",
    provider="topstep",
    program="trading_combine_50k",
    effectiveFrom=_VERIFIED_AT,
    reviewDueAt=datetime(2026, 10, 21, tzinfo=UTC),
    sourceRefs=TOPSTEP_RULE_SOURCES,
    spec=_topstep_risk_spec(),
)
_risk_topstep_spec = RISK_TOPSTEP_50K.materialize()
_risk_topstep_spec["target"]["templateRef"] = {
    "templateId": RISK_TOPSTEP_50K.template_id,
    "templateVersion": RISK_TOPSTEP_50K.template_version,
}
RISK_TOPSTEP_50K = SpecTemplate.model_validate(
    {
        **RISK_TOPSTEP_50K.model_dump(by_alias=True, exclude={"template_hash"}, mode="json"),
        "spec": _risk_topstep_spec,
    }
)

EE_TOPSTEP_50K = SpecTemplate(
    templateId="ee_template.topstep_50k_combine",
    templateVersion="2026.08.02.1",
    kind="ee",
    name="Topstep 50K Execution Protection",
    category="prop_firm",
    provider="topstep",
    program="trading_combine_50k",
    effectiveFrom=_VERIFIED_AT,
    reviewDueAt=datetime(2026, 10, 21, tzinfo=UTC),
    sourceRefs=TOPSTEP_RULE_SOURCES,
    spec=_topstep_ee_spec(),
)
_ee_topstep_spec = EE_TOPSTEP_50K.materialize()
_ee_topstep_spec["strategyEESpec"]["target"]["templateRef"] = {
    "templateId": EE_TOPSTEP_50K.template_id,
    "templateVersion": EE_TOPSTEP_50K.template_version,
}
EE_TOPSTEP_50K = SpecTemplate.model_validate(
    {
        **EE_TOPSTEP_50K.model_dump(by_alias=True, exclude={"template_hash"}, mode="json"),
        "spec": _ee_topstep_spec,
    }
)


FEE_PROFILE_TOPSTEP_MNQ = FeeProfile(
    feeProfileId="fee_profile.topstepx.2026_07_20",
    version="2026.07.20",
    name="TopstepX Futures — 2026-07-20",
    currency="USD",
    effectiveFrom=datetime(2026, 7, 20, tzinfo=UTC),
    components=[FeeComponent(type="product_round_turn", label="MNQ all-in round turn", productRates={"MNQ": Decimal("1.22")}, assetClasses=["FUT"], chargeTiming="per_side_fill", allocateToSides="half_each_side")],
    economics={"apiSubscriptionMonthly": 14.50, "includeSubscriptionInTradingPnl": False, "includeSubscriptionInNetEconomics": True},
    sourceRefs=[SourceRef(label="TopstepX Commissions and Fees", url="https://help.topstep.com/en/articles/8284213-topstepx-commissions-and-fees", verifiedAt=_LEGACY_VERIFIED_AT)],
)

FEE_PROFILE_TOPSTEP_FUTURES = FeeProfile(
    feeProfileId="fee_profile.topstepx_index_futures.2026_08_02",
    version="2026.08.02",
    name="TopstepX Index Futures — 2026-08-02",
    currency="USD",
    effectiveFrom=datetime(2026, 8, 2, tzinfo=UTC),
    components=[FeeComponent(
        type="product_round_turn",
        label="TopstepX all-in round turn",
        productRates=TOPSTEP_ROUND_TURN_RATES,
        assetClasses=["FUT"],
        chargeTiming="per_side_fill",
        allocateToSides="half_each_side",
    )],
    economics={"apiSubscriptionMonthly": 14.50, "includeSubscriptionInTradingPnl": False, "includeSubscriptionInNetEconomics": True},
    sourceRefs=[SourceRef(label="TopstepX Commissions and Fees", url="https://help.topstep.com/en/articles/8284213-topstepx-commissions-and-fees", verifiedAt=_VERIFIED_AT)],
)

FEE_PROFILE_ALPACA_US_EQUITY_PAPER = FeeProfile(
    feeProfileId="fee_profile.alpaca_us_equity_paper.2026_06",
    version="2026.06",
    name="Alpaca US Equity Paper — 2026-06",
    currency="USD",
    effectiveFrom=datetime(2026, 6, 1, tzinfo=UTC),
    components=[
        FeeComponent(type="fixed_per_order", label="base commission", amount=Decimal("0"), assetClasses=["STK"]),
        FeeComponent(type="sell_only_notional_rate", label="SEC fee", rate=Decimal("0.00002060"), assetClasses=["STK"], roundUpToCurrencyMinorUnit=True),
        FeeComponent(type="sell_only_per_share", label="FINRA TAF", rate=Decimal("0.000195"), assetClasses=["STK"], maxPerOrder=Decimal("9.79"), roundUpToCurrencyMinorUnit=True),
    ],
    sourceRefs=[SourceRef(label="Alpaca Brokerage Fee Schedule", url="https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf", verifiedAt=_VERIFIED_AT)],
)

FEE_PROFILE_IBKR_DEFAULT_V1 = FeeProfile(
    feeProfileId="fee_profile.ibkr_default.v1",
    version="1",
    name="IBKR Default",
    currency="USD",
    effectiveFrom=datetime(2026, 1, 1, tzinfo=UTC),
    components=[
        FeeComponent(type="product_round_turn", label="futures commission", productRates={"MNQ": Decimal("1.24"), "MES": Decimal("1.24"), "MYM": Decimal("1.24"), "M2K": Decimal("1.24"), "NQ": Decimal("1.70"), "ES": Decimal("1.70"), "YM": Decimal("1.70"), "RTY": Decimal("1.70")}, assetClasses=["FUT"], allocateToSides="half_each_side"),
        FeeComponent(type="per_share", label="stock commission", rate=Decimal("0.005"), assetClasses=["STK"], minPerOrder=Decimal("1"), maxOrderNotionalRate=Decimal("0.01")),
        FeeComponent(type="minimum_per_order", amount=Decimal("1"), assetClasses=["STK"]),
        FeeComponent(type="maximum_per_order", maxOrderNotionalRate=Decimal("0.01"), assetClasses=["STK"]),
    ],
)


# Never rewrite a registered fee table: persisted v1 requests must replay with
# their original economics. New default requests use the corrected MNQ/MES
# round-turn rates; all other instruments and stock caps remain unchanged.
_ibkr_default_v2 = FEE_PROFILE_IBKR_DEFAULT_V1.model_dump(
    by_alias=True, exclude={"profile_hash"}, mode="json",
)
_ibkr_default_v2.update(
    feeProfileId="fee_profile.ibkr_default.v2", version="2",
    effectiveFrom="2026-10-25T00:00:00Z",
)
_ibkr_default_v2["components"][0]["productRates"].update(MNQ="1.22", MES="1.22")
FEE_PROFILE_IBKR_DEFAULT = FeeProfile.model_validate(_ibkr_default_v2)

_CRYPTO_RESEARCH_FEES = tuple(
    FeeProfile(
        feeProfileId=f"fee_profile.crypto_{kind}_{currency.lower()}_dev_25bp.v1",
        version="1",
        name=f"Crypto {kind} DEV, 25 bp per side ({currency})",
        currency=currency,
        effectiveFrom=datetime(2026, 12, 15, tzinfo=UTC),
        components=[FeeComponent(type="notional_rate", rate=Decimal("0.0025"),
                                 label="REQ-193 research cost assumption", assetClasses=[asset_class])],
    )
    for currency in ("USDT", "USDC")
    for kind, asset_class in (("spot", "CRYPTO_SPOT"), ("perpetual", "CRYPTO_PERPETUAL"))
)


SPEC_TEMPLATE_REGISTRY: dict[str, SpecTemplate] = {
    RISK_TOPSTEP_50K.template_id: RISK_TOPSTEP_50K,
    EE_TOPSTEP_50K.template_id: EE_TOPSTEP_50K,
}

FEE_PROFILE_REGISTRY: dict[str, FeeProfile] = {
    profile.fee_profile_id: profile
    for profile in (FEE_PROFILE_IBKR_DEFAULT_V1, FEE_PROFILE_IBKR_DEFAULT, FEE_PROFILE_TOPSTEP_MNQ,
                    FEE_PROFILE_TOPSTEP_FUTURES, FEE_PROFILE_ALPACA_US_EQUITY_PAPER, *_CRYPTO_RESEARCH_FEES)
}

# The registry retains superseded profiles so persisted historical runs remain
# reproducible.  Only current profiles belong in the selectable task catalog.
FEE_PROFILE_CATALOG_IDS = (
    FEE_PROFILE_IBKR_DEFAULT.fee_profile_id,
    FEE_PROFILE_TOPSTEP_FUTURES.fee_profile_id,
    FEE_PROFILE_ALPACA_US_EQUITY_PAPER.fee_profile_id,
    *(profile.fee_profile_id for profile in _CRYPTO_RESEARCH_FEES),
)

RUN_TEMPLATE_DEFAULT_V1 = TaskTemplate(
    templateId="run_template.default",
    templateVersion="1",
    name="Default",
    appliesTo=["backtest", "simulation"],
    defaultsByRunType={
        "backtest": {"execution": {"initialCash": 100000, "defaultQuantity": 1, "feeProfileId": FEE_PROFILE_IBKR_DEFAULT_V1.fee_profile_id, "commissionModel": "IBKR_DEFAULT", "fillModel": "next_bar_open", "flattenAtEnd": True}, "monteCarlo": {"enabled": True, "profile": "deployment_readiness", "iterationCount": 2000}},
        "simulation": {"execution": {"initialCash": 100000, "defaultQuantity": 1, "feeProfileId": FEE_PROFILE_IBKR_DEFAULT_V1.fee_profile_id, "commissionModel": "IBKR_DEFAULT", "fillModel": "next_bar_open", "slippageTicks": [0, 1, 2]}, "monteCarloStress": {"enabled": True, "profile": "execution_readiness", "iterationCount": 1000}},
    },
    reportProfileRef={"profileId": "report_profile.default.v1"},
)

# Versioned default selection, separate from historical template resolution.
_run_template_default_v2 = RUN_TEMPLATE_DEFAULT_V1.model_dump(
    by_alias=True, exclude={"template_hash"}, mode="json",
)
_run_template_default_v2["templateVersion"] = "2"
for _run_defaults in _run_template_default_v2["defaultsByRunType"].values():
    _run_defaults["execution"]["feeProfileId"] = FEE_PROFILE_IBKR_DEFAULT.fee_profile_id
RUN_TEMPLATE_DEFAULT = TaskTemplate.model_validate(_run_template_default_v2)


RUN_TEMPLATE_TOPSTEP_50K = TaskTemplate(
    templateId="run_template.topstep_50k_combine",
    templateVersion="2026.08.03.1",
    name="Topstep 50K Combine",
    category="prop_firm",
    appliesTo=["backtest", "simulation"],
    adapterProfileId="projectx_topstep",
    riskTemplateRef=RISK_TOPSTEP_50K.ref(),
    executionDefaults={"initialCash": 50000, "defaultQuantity": 1, "currency": "USD", "feeProfileId": FEE_PROFILE_TOPSTEP_FUTURES.fee_profile_id, "fillModel": "next_bar_open", "slippageTicks": [0, 1, 2, 4], "flattenAtEnd": True},
    instrumentPolicy={"assetClasses": ["FUT"], "allowedRoots": list(TOPSTEP_SUPPORTED_FUTURE_ROOTS), "allowedSymbolsSource": "topstep_permitted_products_intersect_runtime_support", "activeContractsOnly": True, "allowOptions": False, "allowStocks": False, "allowFutures": True},
    monteCarloDefaults={"enabled": True, "profile": "prop_firm_compliance", "iterationCount": 10000, "horizonMonths": 12, "methods": ["observed_replay", "day_block_bootstrap", "execution_stress"]},
    programAnalysisDefaults={
        "schemaVersion": "topstep.lifecycle.v1",
        "provider": "topstep",
        "program": "trading_combine_50k",
        "horizonSessions": 252,
        "sessionsPerMonth": 21,
        "combine": {"initialBalance": 50000, "profitTarget": 3000, "consistencyLimit": 0.50, "maximumLossLimit": 2000},
        "expressFunded": {
            "maximumLossLimit": 2000,
            "profitSplit": 0.90,
            "minimumPayout": 125,
            "maximumBalanceFractionPerPayout": 0.50,
            "paths": {
                "standard": {"winningDayMinimum": 150, "winningDayCount": 5, "basePayoutCap": 2000, "responsiblePayoutCap": 4000},
                "consistency": {"minimumTradingDays": 3, "consistencyLimit": 0.40, "basePayoutCap": 3000, "responsiblePayoutCap": 6000},
            },
        },
        "purchasePlans": {
            "standard": {"monthlyFee": 49, "activationFee": 149, "resetFee": 49, "dailyLossLimit": None, "doublePayoutCaps": False},
            "noActivationFee": {"monthlyFee": 95, "activationFee": 0, "resetFee": 95, "dailyLossLimit": None, "doublePayoutCaps": False},
            "noActivationFeeResponsible": {"monthlyFee": 85, "activationFee": 0, "resetFee": 85, "dailyLossLimit": 1000, "doublePayoutCaps": True},
        },
        "projectXApiMonthly": 14.50,
        "assumptions": {"resetAttempts": 0, "taxesIncluded": False, "payoutRequestedAtFirstEligibility": True},
        "sourceRefs": [
            {"label": "Topstep pricing and payment questions", "url": "https://help.topstep.com/en/articles/14289835-topstep-pricing-and-payment-questions", "verifiedAt": "2026-08-01"},
            {"label": "Express Funded Account parameters", "url": "https://help.topstep.com/en/articles/8284215-express-funded-account-parameters", "verifiedAt": "2026-08-01"},
            {"label": "Topstep payout policy", "url": "https://help.topstep.com/en/articles/8284233-topstep-payout-policy", "verifiedAt": "2026-08-01"},
            {"label": "TopstepX API access", "url": "https://help.topstep.com/en/articles/11187768-topstepx-api-access", "verifiedAt": "2026-08-01"},
        ],
    },
    reportProfileRef={"profileId": "report_profile.prop_firm_evaluation.v1"},
    optimizationDefaults={"objective": "maximize_prop_monthly_target_success_probability"},
)

RUN_TEMPLATE_ALPACA_PAPER = TaskTemplate(
    templateId="run_template.alpaca_us_equity_paper",
    templateVersion="2026.06",
    name="Alpaca US Equity Paper",
    appliesTo=["backtest", "simulation"],
    adapterProfileId="alpaca_paper",
    executionDefaults={"initialCash": 100000, "defaultQuantity": 1, "currency": "USD", "feeProfileId": FEE_PROFILE_ALPACA_US_EQUITY_PAPER.fee_profile_id, "fillModel": "next_bar_open", "slippageTicks": [0, 1, 2]},
    instrumentPolicy={"assetClasses": ["STK"], "allowedSymbolsSource": "cloud_run_constraints_intersection", "allowOptions": False, "allowStocks": True, "allowFutures": False},
    reportProfileRef={"profileId": "report_profile.default.v1"},
)

TASK_TEMPLATE_REGISTRY: dict[str, TaskTemplate] = {
    template.template_id: template
    for template in (RUN_TEMPLATE_DEFAULT, RUN_TEMPLATE_TOPSTEP_50K, RUN_TEMPLATE_ALPACA_PAPER)
}

TOPSTEP_50K_SPEC_BUNDLE = SpecTemplateBundle(
    bundleId="spec_bundle.topstep_50k_combine",
    bundleVersion="2026.08.02.1",
    riskTemplateRef=RISK_TOPSTEP_50K.ref(),
    eeTemplateRef=EE_TOPSTEP_50K.ref(),
)


def get_spec_templates(kind: Literal["risk", "ee"] | None = None) -> list[SpecTemplate]:
    return [item.model_copy(deep=True) for item in SPEC_TEMPLATE_REGISTRY.values() if kind is None or item.kind == kind]


def get_task_templates(run_type: Literal["backtest", "simulation"] | None = None) -> list[TaskTemplate]:
    return [item.model_copy(deep=True) for item in TASK_TEMPLATE_REGISTRY.values() if run_type is None or run_type in item.applies_to]


def get_fee_profiles() -> list[FeeProfile]:
    return [FEE_PROFILE_REGISTRY[profile_id].model_copy(deep=True) for profile_id in FEE_PROFILE_CATALOG_IDS]


def resolve_spec_template(template_id: str, *, version: str | None = None) -> SpecTemplate:
    template = SPEC_TEMPLATE_REGISTRY.get(template_id)
    if template is None or (version is not None and template.template_version != version):
        raise KeyError(f"unknown spec template: {template_id}@{version or 'latest'}")
    return template.model_copy(deep=True)


def resolve_task_template(template_id: str, *, version: str | None = None) -> TaskTemplate:
    template = (RUN_TEMPLATE_DEFAULT_V1
        if template_id == RUN_TEMPLATE_DEFAULT_V1.template_id and version == "1"
        else TASK_TEMPLATE_REGISTRY.get(template_id))
    if template is None or (version is not None and template.template_version != version):
        raise KeyError(f"unknown task template: {template_id}@{version or 'latest'}")
    return template.model_copy(deep=True)


def resolve_fee_profile(profile_id: str, *, version: str | None = None) -> FeeProfile:
    profile = FEE_PROFILE_REGISTRY.get(profile_id)
    if profile is None or (version is not None and profile.version != version):
        raise UnknownFeeProfileError(f"unknown fee profile: {profile_id}@{version or 'latest'}")
    return profile.model_copy(deep=True)


def materialize_task_template(
    template_id: str,
    run_type: Literal["backtest", "simulation"],
    *,
    version: str | None = None,
) -> dict[str, Any]:
    template = resolve_task_template(template_id, version=version)
    payload = template.model_dump(by_alias=True, exclude_none=True, mode="json")
    payload["runType"] = run_type
    payload["defaults"] = template.defaults_for(run_type)
    if template.risk_template_ref is not None:
        payload["riskSpec"] = resolve_spec_template(
            template.risk_template_ref.template_id,
            version=template.risk_template_ref.template_version,
        ).materialize()
    if template.ee_template_ref is not None:
        payload["eeSpec"] = resolve_spec_template(
            template.ee_template_ref.template_id,
            version=template.ee_template_ref.template_version,
        ).materialize()
    fee_profile_id = str(template.execution_defaults.get("feeProfileId") or "")
    if not fee_profile_id:
        fee_profile_id = str(payload["defaults"].get("execution", {}).get("feeProfileId") or "")
    if fee_profile_id:
        payload["feeProfile"] = resolve_fee_profile(fee_profile_id).model_dump(
            by_alias=True,
            exclude_none=True,
            mode="json",
        )
    return payload
