"""Strategy-domain Spec models for unified configuration and validation."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator
from ..screener_strategy import ScreenerStrategyContract
from .crypto_market import CryptoMarketContract


def build_subscription_item_id(stream: str, symbol: str, timeframe: str | None = None) -> str:
    normalized_stream = str(stream or "").strip().lower()
    normalized_symbol = str(symbol or "").strip().upper()
    from ati_shared_sdk.common.workflow_timeframes import normalize_workflow_timeframe_token

    normalized_timeframe = normalize_workflow_timeframe_token(timeframe) or str(timeframe or "").strip().lower()
    if normalized_stream == "bars":
        timeframe_token = normalized_timeframe or "unknown"
        if not timeframe_token.startswith("bar_"):
            timeframe_token = f"bar_{timeframe_token}"
        return f"{normalized_symbol}|{timeframe_token}"
    return f"{normalized_symbol}|{normalized_stream}"


def canonical_strategy_spec_payload(spec: "StrategySpecDocument") -> str:
    payload = spec.model_dump(by_alias=True, exclude_none=True, mode="json")
    payload.pop("specHash", None)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_strategy_spec_hash(spec: "StrategySpecDocument") -> str:
    return hashlib.sha256(canonical_strategy_spec_payload(spec).encode("utf-8")).hexdigest()


def build_strategy_spec_identity(workflow_id: str, spec_kind: str) -> str:
    """Build an opaque, stable identity without encoding runtime behavior."""
    normalized_workflow_id = str(workflow_id or "").strip()
    normalized_kind = str(spec_kind or "").strip().lower()
    if not normalized_workflow_id or normalized_kind not in {"risk", "ee"}:
        raise ValueError("workflow_id and a supported spec_kind are required")
    return f"{normalized_kind}-spec-{uuid5(NAMESPACE_URL, f'algo-trader:strategy-spec:{normalized_workflow_id}:{normalized_kind}')}"


_SPEC_IDENTITY_PATTERN = re.compile(
    r"^(risk|ee)-spec-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def is_opaque_strategy_spec_identity(value: Any, spec_kind: str) -> bool:
    """Return whether value is a supported opaque top-level SPEC identity."""
    normalized_kind = str(spec_kind or "").strip().lower()
    match = _SPEC_IDENTITY_PATTERN.fullmatch(str(value or "").strip().lower())
    return bool(match and match.group(1) == normalized_kind)


class StrategySpecMetadata(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workflow_id: str = Field(alias="workflowId")
    name: str
    # Nullable additions preserve historical SPEC hashes (exclude_none=True).
    usage: Literal["GENERAL", "SCREENER"] | None = None
    schema_version: str = Field(default="2020-12", alias="schemaVersion")
    owner: str | None = None
    tags: list[str] = Field(default_factory=list)
    generated_at: str | None = Field(default=None, alias="generatedAt")


class DataSubscriptionTargetSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    subscription_id: str = Field(alias="subscriptionId")
    symbol: str
    stream: Literal["bars", "ticker", "latest_price", "dom", "news", "calendar", "custom"]
    timeframe: str | None = None
    history_lookback: str | None = Field(default=None, alias="historyLookback")
    realtime_required: bool = Field(default=True, alias="realtimeRequired")
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_timeframe(self) -> "DataSubscriptionTargetSpec":
        if self.stream == "bars" and not self.timeframe:
            raise ValueError("bars subscriptions require timeframe")
        if self.stream != "bars" and self.timeframe:
            raise ValueError("only bars subscriptions may define timeframe")
        return self


class DataSubscriptionSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    subscriptions: list[DataSubscriptionTargetSpec] = Field(default_factory=list)


class HistoricalStorageSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    root_path: str = Field(default="data/market-data", alias="rootPath")
    partitioning: Literal["natural_month"] = "natural_month"
    filename_pattern: str = Field(
        default="{yyyymm}_{symbol}_{timeframe}.parquet",
        alias="filenamePattern",
    )
    enforce_full_month_for_past: bool = Field(default=True, alias="enforceFullMonthForPast")
    allow_current_month_incremental: bool = Field(default=True, alias="allowCurrentMonthIncremental")


class RealtimeCacheRuleSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    stream: Literal["bars", "ticker", "latest_price", "dom"]
    key_template: str = Field(alias="keyTemplate")
    ttl_seconds: int = Field(alias="ttlSeconds", ge=1)
    max_items: int | None = Field(default=None, alias="maxItems", ge=1)


class RealtimeCacheSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    rules: list[RealtimeCacheRuleSpec] = Field(default_factory=list)


class CodeInjectionPluginSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    plugin_id: str = Field(alias="pluginId")
    language: Literal["python"] = "python"
    module_path: str = Field(alias="modulePath")
    callable_name: str = Field(alias="callableName")
    static_load: bool = Field(default=True, alias="staticLoad")
    version: str = "v0"


class CodeInjectionSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    plugins: list[CodeInjectionPluginSpec] = Field(default_factory=list)


class StageGraphNodeSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    node_id: str = Field(alias="nodeId")
    type: str
    title: str
    enabled: bool = True
    input_keys: list[str] = Field(default_factory=list, alias="inputKeys")
    output_object_type: str = Field(default="GenericObject", alias="outputObjectType")
    config: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _migrate_indicator_pack_config(self) -> "StageGraphNodeSpec":
        if self.type == "feature.indicator_pack":
            from ati_shared_sdk.common.workflow_runtime.signal_feature_contract import (
                migrate_indicator_pack_config_v1_to_v2,
            )

            self.config = migrate_indicator_pack_config_v1_to_v2(self.config)
        return self


class StageGraphEdgeSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    from_node_id: str = Field(alias="fromNodeId")
    to_node_id: str = Field(alias="toNodeId")
    to_input_key: str = Field(alias="toInputKey")
    to_input_alias: str | None = Field(default=None, alias="toInputAlias")
    from_path: str = Field(default="$", alias="fromPath")


class StageGraphSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    nodes: list[StageGraphNodeSpec] = Field(default_factory=list)
    edges: list[StageGraphEdgeSpec] = Field(default_factory=list)
    output_node_id: str | None = Field(default=None, alias="outputNodeId")


class RiskRuleSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    rule_id: str = Field(alias="ruleId", min_length=1)
    scope: Literal["strategy", "asset", "global"]
    symbol: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class RiskManagementSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    schema_version: str | None = Field(default=None, alias="schemaVersion")
    risk_spec_id: str | None = Field(default=None, alias="riskSpecId")
    enabled: bool = True
    mode: Literal["strategy_first", "legacy_first", "global_only"] | None = None
    scope: Literal["strategy", "asset", "global"] | None = None
    target: dict[str, Any] = Field(default_factory=dict)
    rules: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    arbitration: dict[str, Any] = Field(default_factory=dict)
    telemetry: dict[str, Any] = Field(default_factory=dict)
    strategy_rules: list[RiskRuleSpec] = Field(default_factory=list, alias="strategyRules")
    asset_rules: list[RiskRuleSpec] = Field(default_factory=list, alias="assetRules")
    global_rules: list[RiskRuleSpec] = Field(default_factory=list, alias="globalRules")


class EERuleSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    rule_id: str = Field(alias="ruleId", min_length=1)
    layer: Literal["risk", "profit", "state"]
    type: str
    enabled: bool = True
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_main_protection(self) -> "EERuleSpec":
        if 'valueBySide' in self.params:
            from ati_shared_sdk.common.risk_ee_spec import require_executable_ee_rule
            require_executable_ee_rule(self.type,self.params,rule_id=self.rule_id,layer=self.layer)
        elif self.type.replace("_", "").lower() == "takeprofit" and self.params.get("mode") in {"fixed_points", "atr_multiple"}:
            value = self.params.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError("Fixed/ATR take profit requires a finite positive value")
        if self.type.replace("_", "").lower() == "mainprotection":
            from ati_shared_sdk.common.exit_protection import MainProtectionPlan

            if self.layer != "profit":
                raise ValueError("mainProtection belongs to the profit layer")
            self.params = MainProtectionPlan.model_validate(self.params).model_dump(by_alias=True)
        return self


class EELayersSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    risk: list[EERuleSpec] = Field(default_factory=list)
    profit: list[EERuleSpec] = Field(default_factory=list)
    state: list[EERuleSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_one_main_protection(self) -> "EELayersSpec":
        enabled = [rule for rule in self.profit if rule.enabled]
        staged = [rule for rule in enabled if rule.type.replace("_", "").lower() == "mainprotection"]
        if staged and (
            len(staged) > 1 or any(
                rule.type.replace("_", "").lower() in {"trailingstop", "profitgiveback"}
                for rule in enabled
            )
        ):
            raise ValueError("mainProtection owns the single active tracker; configure successors as stages")
        return self

    @model_validator(mode="before")
    @classmethod
    def _coerce_layer_rules(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        coerced: dict[str, Any] = {}
        for layer in ("risk", "profit", "state"):
            raw = value.get(layer, [])
            if isinstance(raw, dict):
                raw = raw.get("rules", [])
            coerced[layer] = raw if isinstance(raw, list) else []
        return coerced


class StrategyEERuntimeSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    evaluation_frequency: Literal["on_bar_close", "on_tick", "on_price_update"] = Field(
        default="on_bar_close",
        alias="evaluationFrequency",
    )
    timeframe: str | None = None
    price_source: Literal["last", "mid", "bid", "ask", "close"] = Field(default="last", alias="priceSource")
    allow_intrabar_risk_exit: bool = Field(default=True, alias="allowIntrabarRiskExit")
    allow_intrabar_profit_update: bool = Field(default=False, alias="allowIntrabarProfitUpdate")


class StrategyEESpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    template_id: str | None = Field(default=None, alias="templateId")
    scope: Literal["strategy_position", "asset", "strategy"] = "strategy_position"
    target: dict[str, Any] = Field(default_factory=dict)
    runtime: StrategyEERuntimeSpec = Field(default_factory=StrategyEERuntimeSpec)
    layers: EELayersSpec = Field(default_factory=EELayersSpec)
    arbitration: dict[str, Any] = Field(default_factory=dict)
    telemetry: dict[str, Any] = Field(default_factory=dict)


class ExitEngineSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    schema_version: Literal["ee.v2"] = Field(default="ee.v2", alias="schemaVersion")
    ee_spec_id: str | None = Field(default=None, alias="eeSpecId")
    enabled: bool = True
    mode: Literal["strategy_first"] = "strategy_first"
    # A legacy asset EE can deliberately omit the strategy-level spec while it
    # is being migrated.  Keep this nullable so old persisted packages remain
    # readable; runtime code already treats a missing strategy EE as inactive.
    strategy_ee_spec: StrategyEESpec | None = Field(default=None, alias="strategyEESpec")
    legacy_asset_ee_spec: dict[str, Any] | None = Field(default=None, alias="legacyAssetEESpec")
    fallback_policy: dict[str, Any] = Field(default_factory=dict, alias="fallbackPolicy")

    @model_validator(mode="before")
    @classmethod
    def require_strategy_ee_or_declared_legacy_compatibility(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        strategy_ee_spec = value.get("strategyEESpec", value.get("strategy_ee_spec"))
        if strategy_ee_spec is not None:
            return value
        legacy_spec = value.get("legacyAssetEESpec", value.get("legacy_asset_ee_spec"))
        fallback_policy = value.get("fallbackPolicy", value.get("fallback_policy"))
        legacy_enabled = (
            isinstance(legacy_spec, dict)
            and isinstance(fallback_policy, dict)
            and fallback_policy.get("whenStrategyEEMissing") == "use_legacy_asset_ee"
        )
        if not legacy_enabled:
            raise ValueError(
                "strategyEESpec is required unless declared legacy asset EE compatibility is enabled"
            )
        return value

    @model_serializer(mode="wrap")
    def serialize_declared_legacy_compatibility(self, handler: Any, info: Any) -> dict[str, Any]:
        payload = handler(self)
        if self.strategy_ee_spec is not None:
            legacy_key = "legacyAssetEESpec" if info.by_alias else "legacy_asset_ee_spec"
            fallback_key = "fallbackPolicy" if info.by_alias else "fallback_policy"
            payload.pop(legacy_key, None)
            payload.pop(fallback_key, None)
        return payload


class StatefulFeatureRuntimeSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    checkpoint_scope: Literal["deployment_node_partition"] = Field(
        default="deployment_node_partition", alias="checkpointScope"
    )
    out_of_order_policy: Literal["fail"] = Field(default="fail", alias="outOfOrderPolicy")
    gap_policy: Literal["require_replay"] = Field(default="require_replay", alias="gapPolicy")
    version_mismatch_policy: Literal["require_replay"] = Field(
        default="require_replay", alias="versionMismatchPolicy"
    )


class RuntimeSemanticsSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    schema_version: Literal["runtime_semantics.v1"] = Field(
        default="runtime_semantics.v1", alias="schemaVersion"
    )
    feature_owner: Literal["stage_graph"] = Field(default="stage_graph", alias="featureOwner")
    signal_owner: Literal["stage_graph"] = Field(default="stage_graph", alias="signalOwner")
    risk_owner: Literal["risk_management_spec"] = Field(
        default="risk_management_spec", alias="riskOwner"
    )
    exit_owner: Literal["exit_engine_spec"] = Field(default="exit_engine_spec", alias="exitOwner")
    stateful_feature_runtime: StatefulFeatureRuntimeSpec | None = Field(
        default=None, alias="statefulFeatureRuntime"
    )


class ExecutionWiringSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    spec_deploy_topic: str = Field(default="studio.spec.deploy", alias="specDeployTopic")
    risk_score_topic: str = Field(default="risk.score", alias="riskScoreTopic")
    exit_signal_topic: str = Field(default="risk.exit", alias="exitSignalTopic")
    order_intent_route: str = Field(default="/orders/intent", alias="orderIntentRoute")
    exit_signal_route: str = Field(default="/orders/exit", alias="exitSignalRoute")
    market_data_topic_prefix: str = Field(default="md", alias="marketDataTopicPrefix")
    market_data_cache_key_prefix: str = Field(default="md", alias="marketDataCacheKeyPrefix")
    bars_topic_template: str = Field(default="md.bar.{symbol}.{timeframe}", alias="barsTopicTemplate")
    ticker_topic_template: str = Field(default="md.ticker.{symbol}", alias="tickerTopicTemplate")
    latest_price_topic_template: str = Field(
        default="md.latest_price.{symbol}",
        alias="latestPriceTopicTemplate",
    )
    dom_topic_template: str = Field(default="md.dom.{symbol}", alias="domTopicTemplate")
    bars_cache_key_template: str = Field(
        default="md:bars:{symbol}:{timeframe}",
        alias="barsCacheKeyTemplate",
    )
    ticker_cache_key_template: str = Field(
        default="md:ticker:{symbol}",
        alias="tickerCacheKeyTemplate",
    )
    latest_price_cache_key_template: str = Field(
        default="md:latest_price:{symbol}",
        alias="latestPriceCacheKeyTemplate",
    )
    dom_cache_key_template: str = Field(default="md:dom:{symbol}", alias="domCacheKeyTemplate")


class StrategySpecDocument(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    api_version: str = Field(default="winglight.trade/v0", alias="apiVersion")
    kind: Literal["StrategySpec"] = "StrategySpec"
    metadata: StrategySpecMetadata
    screener_strategy_spec: "ScreenerStrategyContract | None" = Field(default=None, alias="screenerStrategySpec")
    primary_timeframe: str | None = Field(default=None, alias="primaryTimeframe")
    crypto_market: CryptoMarketContract | None = Field(default=None, alias="cryptoMarket")
    data_subscription_spec: DataSubscriptionSpec = Field(
        default_factory=DataSubscriptionSpec,
        alias="dataSubscriptionSpec",
    )
    historical_storage_spec: HistoricalStorageSpec = Field(
        default_factory=HistoricalStorageSpec,
        alias="historicalStorageSpec",
    )
    realtime_cache_spec: RealtimeCacheSpec = Field(
        default_factory=RealtimeCacheSpec,
        alias="realtimeCacheSpec",
    )
    code_injection_spec: CodeInjectionSpec = Field(
        default_factory=CodeInjectionSpec,
        alias="codeInjectionSpec",
    )
    stage_graph_spec: StageGraphSpec = Field(
        default_factory=StageGraphSpec,
        alias="stageGraphSpec",
    )
    risk_management_spec: RiskManagementSpec = Field(
        default_factory=RiskManagementSpec,
        alias="riskManagementSpec",
    )
    exit_engine_spec: ExitEngineSpec | None = Field(default=None, alias="exitEngineSpec")
    runtime_semantics_spec: RuntimeSemanticsSpec | None = Field(
        default=None,
        alias="runtimeSemanticsSpec",
    )
    spec_layering_mode: Literal["legacy_v2", "strategy_v3"] | None = Field(
        default=None,
        alias="specLayeringMode",
    )
    strategy_v3_projection: dict[str, Any] | None = Field(
        default=None,
        alias="strategyV3Projection",
    )
    execution_wiring_spec: ExecutionWiringSpec = Field(
        default_factory=ExecutionWiringSpec,
        alias="executionWiringSpec",
    )
    spec_hash: str | None = Field(default=None, alias="specHash")

    @model_serializer(mode="wrap")
    def preserve_legacy_payload(self, handler):
        payload = handler(self)
        if self.crypto_market is None:
            payload.pop("cryptoMarket", None)
            payload.pop("crypto_market", None)
        return payload

    @model_validator(mode="before")
    @classmethod
    def _assign_stable_spec_identities(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        if str(value.get("protocol", "")).startswith("option-execution/"):
            raise ValueError("OptionExecutionSpec must use the independent options execution API")
        normalized = dict(value)
        metadata = normalized.get("metadata")
        if not isinstance(metadata, dict):
            return normalized
        workflow_id = metadata.get("workflowId") or metadata.get("workflow_id")
        if not workflow_id:
            return normalized
        field_specs = (
            ("riskManagementSpec", "risk_management_spec", "riskSpecId", "risk"),
            ("exitEngineSpec", "exit_engine_spec", "eeSpecId", "ee"),
        )
        for alias, name, identity_field, kind in field_specs:
            source_key = alias if alias in normalized else name
            raw_spec = normalized.get(source_key)
            if raw_spec is None and kind == "ee":
                continue
            spec = dict(raw_spec) if isinstance(raw_spec, dict) else {}
            if not is_opaque_strategy_spec_identity(spec.get(identity_field), kind):
                spec[identity_field] = build_strategy_spec_identity(str(workflow_id), kind)
            normalized[source_key] = spec
        return normalized

    @model_validator(mode="after")
    def _ensure_stable_spec_identities(self) -> "StrategySpecDocument":
        if self.crypto_market is not None:
            if self.metadata.usage == "SCREENER" or self.screener_strategy_spec is not None:
                raise ValueError("A signed crypto market requires a fixed strategy instrument")
            feeds = [item for item in self.data_subscription_spec.subscriptions if item.stream == "bars"]
            if not feeds or any(feed.metadata.get("instrumentId") != self.crypto_market.market_data_instrument_id for feed in feeds):
                raise ValueError("Crypto Spec bar feeds must identify the signed historical instrument")
        if self.screener_strategy_spec is not None:
            if self.metadata.usage != "SCREENER" or self.primary_timeframe != "5m":
                raise ValueError("SCREENER_STRATEGY_DOMAIN_MISMATCH")
            if self.data_subscription_spec.subscriptions or self.stage_graph_spec.nodes:
                raise ValueError("SCREENER_STRATEGY_REQUIRES_DYNAMIC_CANDIDATE_INPUT")
            if (self.stage_graph_spec.edges or self.stage_graph_spec.output_node_id
                    or self.code_injection_spec.plugins or self.exit_engine_spec is not None
                    or self.runtime_semantics_spec is not None or self.strategy_v3_projection is not None
                    or self.spec_layering_mode is not None
                    or self.risk_management_spec.model_dump(exclude={"risk_spec_id"}) != RiskManagementSpec().model_dump(exclude={"risk_spec_id"})
                    or self.execution_wiring_spec != ExecutionWiringSpec()):
                raise ValueError("SCREENER_STRATEGY_CONFLICTING_EXECUTION_OVERLAY")
            if self.screener_strategy_spec.workflow_id != self.metadata.workflow_id:
                raise ValueError("SCREENER_STRATEGY_WORKFLOW_ID_MISMATCH")
        workflow_id = self.metadata.workflow_id
        if not is_opaque_strategy_spec_identity(self.risk_management_spec.risk_spec_id, "risk"):
            self.risk_management_spec.risk_spec_id = build_strategy_spec_identity(workflow_id, "risk")
        if self.exit_engine_spec is not None and not is_opaque_strategy_spec_identity(self.exit_engine_spec.ee_spec_id, "ee"):
            self.exit_engine_spec.ee_spec_id = build_strategy_spec_identity(workflow_id, "ee")
        if self.spec_layering_mode == "strategy_v3":
            if self.strategy_v3_projection is None:
                raise ValueError("strategy_v3 requires strategyV3Projection")
            from ati_shared_sdk.common.spec_layering import StrategySpecV3ProjectionV1

            self.strategy_v3_projection = StrategySpecV3ProjectionV1.model_validate(
                self.strategy_v3_projection
            ).model_dump(by_alias=True, mode="json")
        elif self.strategy_v3_projection is not None:
            raise ValueError("strategyV3Projection requires specLayeringMode=strategy_v3")
        return self

