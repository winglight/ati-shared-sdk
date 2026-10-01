"""Local execution settings, independent of strategy definitions.

Resolution is deterministic and keeps field provenance. Broker capabilities
and global ceilings are constraints, never inheritance layers.
"""
from __future__ import annotations

from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ExecutionSettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, allow_inf_nan=False)


class OrderPreferences(ExecutionSettingsModel):
    entry_order_type: Literal["MKT", "LMT"] = Field(default="MKT", alias="entryOrderType")
    exit_order_type: Literal["MKT", "LMT"] = Field(default="MKT", alias="exitOrderType")
    time_in_force: Literal["BROKER_DEFAULT", "DAY", "GTC", "IOC", "FOK"] = Field(default="BROKER_DEFAULT", alias="timeInForce")
    limit_offset_ticks: int = Field(default=0, alias="limitOffsetTicks", ge=0, le=100)
    quote_max_age_seconds: float = Field(default=5, alias="quoteMaxAgeSeconds", gt=0, le=300)
    market_fallback: bool = Field(default=False, alias="marketFallback")


class OrderPreferenceOverrides(ExecutionSettingsModel):
    entry_order_type: Literal["MKT", "LMT"] | None = Field(default=None, alias="entryOrderType")
    exit_order_type: Literal["MKT", "LMT"] | None = Field(default=None, alias="exitOrderType")
    time_in_force: Literal["BROKER_DEFAULT", "DAY", "GTC", "IOC", "FOK"] | None = Field(default=None, alias="timeInForce")
    limit_offset_ticks: int | None = Field(default=None, alias="limitOffsetTicks", ge=0, le=100)
    quote_max_age_seconds: float | None = Field(default=None, alias="quoteMaxAgeSeconds", gt=0, le=300)
    market_fallback: bool | None = Field(default=None, alias="marketFallback")

    @model_validator(mode="before")
    @classmethod
    def reject_explicit_null(cls, value):
        if isinstance(value, dict) and any(item is None for item in value.values()):
            raise ValueError("omit an override to inherit; explicit null is not an order setting")
        return value


class DeploymentExecutionPreferences(ExecutionSettingsModel):
    """Only ordinary order preferences may be changed by a deployment."""

    entry_order_type: Literal["MKT", "LMT"] | None = Field(default=None, alias="entryOrderType")
    exit_order_type: Literal["MKT", "LMT"] | None = Field(default=None, alias="exitOrderType")
    time_in_force: Literal["BROKER_DEFAULT", "DAY", "GTC", "IOC", "FOK"] | None = Field(default=None, alias="timeInForce")
    limit_offset_ticks: int | None = Field(default=None, alias="limitOffsetTicks", ge=0, le=100)


class GlobalExecutionSettings(ExecutionSettingsModel):
    defaults: OrderPreferences = Field(default_factory=OrderPreferences)
    quote_age_ceiling_seconds: float = Field(default=30, alias="quoteAgeCeilingSeconds", gt=0, le=300)
    allow_market_fallback: bool = Field(default=False, alias="allowMarketFallback")
    request_timeout_seconds: float = Field(default=10, alias="requestTimeoutSeconds", gt=0, le=120)

    @model_validator(mode="after")
    def validate_defaults(self):
        enforce_execution_limits(self, self.defaults)
        return self


class AssetOrderRule(ExecutionSettingsModel):
    rule_id: str = Field(alias="ruleId", min_length=1, max_length=100)
    asset_class: str | None = Field(default=None, alias="assetClass", min_length=1)
    instrument_id: str | None = Field(default=None, alias="instrumentId", min_length=1)
    preferences: OrderPreferenceOverrides

    @field_validator('rule_id', 'asset_class', 'instrument_id')
    @classmethod
    def require_canonical_selector(cls, value):
        if value is not None and (not value.strip() or value != value.strip()):
            raise ValueError('rule identities and selectors must not contain surrounding whitespace')
        return value

    @model_validator(mode="after")
    def validate_selector(self):
        if (self.asset_class is None) == (self.instrument_id is None):
            raise ValueError("asset rule must match exactly one assetClass or instrumentId")
        return self


class AccountOrderSettings(ExecutionSettingsModel):
    preferences: OrderPreferenceOverrides = Field(default_factory=OrderPreferenceOverrides)
    asset_rules: list[AssetOrderRule] = Field(default_factory=list, alias="assetRules", max_length=200)

    @model_validator(mode="after")
    def reject_ambiguous_rules(self):
        ids, selectors = set(), set()
        for rule in self.asset_rules:
            selector = (rule.asset_class, rule.instrument_id)
            if rule.rule_id in ids or selector in selectors:
                raise ValueError("duplicate asset rule identity or same-level selector")
            ids.add(rule.rule_id)
            selectors.add(selector)
        return self


def validate_account_execution_limits(global_settings: GlobalExecutionSettings, account: AccountOrderSettings) -> None:
    """Validate every selectable preference layer before persisting an account draft."""
    base = global_settings.defaults.model_dump(by_alias=True)
    base.update(account.preferences.model_dump(by_alias=True, exclude_none=True))
    enforce_execution_limits(global_settings, OrderPreferences.model_validate(base))
    for rule in account.asset_rules:
        values = {**base, **rule.preferences.model_dump(by_alias=True, exclude_none=True)}
        enforce_execution_limits(global_settings, OrderPreferences.model_validate(values))


class ExecutionCapabilities(ExecutionSettingsModel):
    order_types: list[str] = Field(alias="orderTypes", min_length=1)
    time_in_force: list[str] = Field(alias="timeInForce", min_length=1)
    default_time_in_force: str = Field(alias="defaultTimeInForce", min_length=1)

    @model_validator(mode="after")
    def valid_broker_default(self):
        if self.default_time_in_force not in self.time_in_force:
            raise ValueError("broker default time-in-force is not supported")
        return self


class ResolvedExecutionSettings(ExecutionSettingsModel):
    account_id: str | None = Field(default=None, alias="accountId", min_length=1)
    preferences: OrderPreferences
    sources: dict[str, str]
    global_revision: int = Field(alias="globalRevision", ge=0)
    account_revision: int = Field(alias="accountRevision", ge=0)
    fingerprint: str


def enforce_execution_limits(global_settings: GlobalExecutionSettings, preferences: OrderPreferences) -> None:
    if preferences.quote_max_age_seconds > global_settings.quote_age_ceiling_seconds:
        raise ValueError("quoteMaxAgeSeconds exceeds the global quote age ceiling")
    if preferences.market_fallback and not global_settings.allow_market_fallback:
        raise ValueError("market fallback is not permitted by global execution settings")


def resolve_execution_settings(
    global_settings: GlobalExecutionSettings,
    account_settings: AccountOrderSettings,
    *,
    account_id: str | None,
    asset_class: str,
    instrument_id: str,
    capabilities: ExecutionCapabilities,
    deployment: DeploymentExecutionPreferences | None = None,
    global_revision: int = 0,
    account_revision: int = 0,
) -> ResolvedExecutionSettings:
    if account_id is not None and (not account_id or account_id != account_id.strip()):
        raise ValueError("account identity must be nonempty and trimmed")
    values = global_settings.defaults.model_dump(by_alias=True)
    sources = {key: "global" for key in values}

    def apply(overrides: ExecutionSettingsModel, source: str):
        for key, value in overrides.model_dump(by_alias=True, exclude_none=True).items():
            values[key] = value
            sources[key] = source

    apply(account_settings.preferences, "account")
    for selector, match in (("asset_class", asset_class), ("instrument_id", instrument_id)):
        matching = [rule for rule in account_settings.asset_rules if getattr(rule, selector) == match]
        if len(matching) > 1:
            raise ValueError("ambiguous same-level asset execution rules")
        if matching:
            apply(matching[0].preferences, "asset:" + matching[0].rule_id)
    if deployment is not None:
        apply(deployment, "deployment")
    if values["timeInForce"] == "BROKER_DEFAULT":
        values["timeInForce"] = capabilities.default_time_in_force
        sources["timeInForce"] += ":broker_default"
    preferences = OrderPreferences.model_validate(values)
    enforce_execution_limits(global_settings, preferences)
    for order_type in (preferences.entry_order_type, preferences.exit_order_type):
        if order_type not in capabilities.order_types:
            raise ValueError(f"broker does not support order type {order_type}")
    if preferences.time_in_force not in capabilities.time_in_force:
        raise ValueError(f"broker does not support time-in-force {preferences.time_in_force}")
    import json

    identity = {"preferences": values, "sources": sources, "globalRevision": global_revision,
                "accountRevision": account_revision, "accountId": account_id,
                "globalSettings": global_settings.model_dump(by_alias=True),
                "assetClass": asset_class, "instrumentId": instrument_id}
    return ResolvedExecutionSettings(
        accountId=account_id,
        preferences=preferences, sources=sources, globalRevision=global_revision,
        accountRevision=account_revision,
        fingerprint=sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
    )
