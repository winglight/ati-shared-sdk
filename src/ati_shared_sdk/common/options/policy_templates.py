"""Restricted declarative policy templates shared by Studio and Local."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .canonical import decimal_string, decimal_value
from .errors import require
from .models import OptionEntryPolicy, OptionExitPolicy, OptionExperimentSpec, OptionOrderPolicy
from .model_pricing import UnderlyingThreshold, TargetProfitCap

class OptionsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

TEMPLATE_KINDS = ("SELECTION", "PRICING", "TIMING", "EXIT", "EXPERIMENT_PROTOCOL")
SCHEMA_KINDS = {"option." + name.lower().replace("_", "-") + "-template/v1": name for name in TEMPLATE_KINDS}
EDITABLE = {
    "PRICING": {"adverse_buffer", "order_policy.entry_signed_limit", "order_policy.max_adverse_slippage",
        "order_policy.max_attempts", "order_policy.cancel_timeout_ms"},
    "TIMING": {"entry_policy." + field for field in OptionEntryPolicy.model_fields},
    "EXIT": {"exit_policy." + field for field in OptionExitPolicy.model_fields},
    "EXPERIMENT_PROTOCOL": {"experiment_spec.protocol.budget.max_cases", "experiment_spec.protocol.budget.max_runtime_seconds",
        "experiment_spec.protocol.metric_protocol.top_k", "experiment_spec.protocol.metric_protocol.min_closed_samples"},
}
QUOTE_PRICING_EDITABLE = frozenset(EDITABLE["PRICING"])
MODEL_PRICING_EDITABLE = {
    "T03": {"threshold." + field for field in UnderlyingThreshold.model_fields},
    "T05": {"profit_cap." + field for field in TargetProfitCap.model_fields
            if field not in {"target_prices", "cash_basis"}},
}
EDITABLE["PRICING"] |= set().union(*MODEL_PRICING_EDITABLE.values())


class PolicyTemplateMetadata(OptionsModel):
    economic_hypothesis: str = Field(min_length=1, max_length=4000)
    falsification_conditions: list[str] = Field(min_length=1, max_length=100)
    underlying_scope: list[Literal["SPY", "QQQ"]] = Field(min_length=1, max_length=2)
    required_data: list[Literal["CONTRACT_MASTER", "CHAIN_SNAPSHOT", "QUOTE", "GREEKS", "DIVIDENDS", "RATES", "CALENDAR"]] = Field(min_length=1)
    editable_parameters: list[str] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def editable(self):
        kind = SCHEMA_KINDS[self.schema_]
        allowed = EDITABLE[kind]
        if kind == "PRICING":
            allowed = QUOTE_PRICING_EDITABLE | MODEL_PRICING_EDITABLE.get(getattr(self.defaults, "proposal_kind", None), set())
        require(set(self.editable_parameters) <= allowed, "PARAMETER_NOT_EDITABLE", "Template declares an unsupported parameter path.")
        require(len(set(self.editable_parameters)) == len(self.editable_parameters), "SPEC_INVALID", "Editable parameter paths must be unique.")
        require(len(set(self.underlying_scope)) == len(self.underlying_scope), "SPEC_INVALID", "Underlying scope must be unique.")
        return self


class PricingDefaults(OptionsModel):
    adverse_buffer: str
    order_policy: OptionOrderPolicy

    @model_validator(mode="after")
    def buffer(self):
        require(decimal_value(self.adverse_buffer) >= 0, "PRICE_INPUT_INVALID", "Adverse buffer must be nonnegative.")
        self.adverse_buffer = decimal_string(decimal_value(self.adverse_buffer))
        require(decimal_value(self.order_policy.max_adverse_slippage) == 0, "PRICE_INPUT_INVALID", "Quote-boundary buffer must not be charged again as slippage.")
        return self


class TimingDefaults(OptionsModel):
    entry_policy: OptionEntryPolicy


class ExitDefaults(OptionsModel):
    exit_policy: OptionExitPolicy


class ExperimentDefaults(OptionsModel):
    experiment_spec: OptionExperimentSpec


class ThresholdPricingDefaults(PricingDefaults):
    proposal_kind: Literal["T03"] = "T03"
    model_version: Literal["american_escrowed_crr.v1"] = "american_escrowed_crr.v1"
    threshold: UnderlyingThreshold


class ProfitCapPricingDefaults(PricingDefaults):
    proposal_kind: Literal["T05"] = "T05"
    model_version: Literal["american_escrowed_crr.v1"] = "american_escrowed_crr.v1"
    profit_cap: TargetProfitCap


class PricingTemplateDefinition(PolicyTemplateMetadata):
    schema_: Literal["option.pricing-template/v1"] = Field(alias="schema")
    algorithm_version: Literal["quote-boundary/1", "model-pricing/1"] = "quote-boundary/1"
    defaults: PricingDefaults | ThresholdPricingDefaults | ProfitCapPricingDefaults

    @model_validator(mode="after")
    def algorithm_matches(self):
        model = isinstance(self.defaults, (ThresholdPricingDefaults, ProfitCapPricingDefaults))
        require(model == (self.algorithm_version == "model-pricing/1"), "TEMPLATE_ALGORITHM_MISMATCH",
                "Model pricing requires T03/T05 terms and the pinned model-pricing algorithm.")
        return self


def require_execution_template(definition):
    """Publication/signature integrity does not certify a model for execution."""
    require(not isinstance(definition, PricingTemplateDefinition) or definition.algorithm_version == "quote-boundary/1",
            "MODEL_NOT_CERTIFIED_FOR_ENTRY", "T03/T05 templates remain research-only until model execution is certified.")


class TimingTemplateDefinition(PolicyTemplateMetadata):
    schema_: Literal["option.timing-template/v1"] = Field(alias="schema")
    algorithm_version: Literal["option-entry-1.0.0"] = "option-entry-1.0.0"
    defaults: TimingDefaults


class ExitTemplateDefinition(PolicyTemplateMetadata):
    schema_: Literal["option.exit-template/v1"] = Field(alias="schema")
    algorithm_version: Literal["option-exit-1.0.0"] = "option-exit-1.0.0"
    defaults: ExitDefaults


class ExperimentTemplateDefinition(PolicyTemplateMetadata):
    schema_: Literal["option.experiment-protocol-template/v1"] = Field(alias="schema")
    algorithm_version: Literal["option-experiment-protocol/1"] = "option-experiment-protocol/1"
    defaults: ExperimentDefaults

