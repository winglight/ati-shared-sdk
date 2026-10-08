"""Restricted declarative policy templates shared by Studio and Local."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .canonical import decimal_string, decimal_value
from .errors import require
from .models import OptionEntryPolicy, OptionExitPolicy, OptionExperimentSpec, OptionOrderPolicy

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


class PolicyTemplateMetadata(OptionsModel):
    economic_hypothesis: str = Field(min_length=1, max_length=4000)
    falsification_conditions: list[str] = Field(min_length=1, max_length=100)
    underlying_scope: list[Literal["SPY", "QQQ"]] = Field(min_length=1, max_length=2)
    required_data: list[Literal["CONTRACT_MASTER", "CHAIN_SNAPSHOT", "QUOTE", "GREEKS", "DIVIDENDS", "RATES", "CALENDAR"]] = Field(min_length=1)
    editable_parameters: list[str] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def editable(self):
        kind = SCHEMA_KINDS[self.schema_]
        require(set(self.editable_parameters) <= EDITABLE[kind], "PARAMETER_NOT_EDITABLE", "Template declares an unsupported parameter path.")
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


class PricingTemplateDefinition(PolicyTemplateMetadata):
    schema_: Literal["option.pricing-template/v1"] = Field(alias="schema")
    algorithm_version: Literal["quote-boundary/1"] = "quote-boundary/1"
    defaults: PricingDefaults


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

