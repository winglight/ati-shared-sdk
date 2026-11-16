"""The saved guardrail switch affects entry alignment only, with stable defaults."""

import pytest

from ati_shared_sdk.common.risk_semantics import market_regime_filter_enabled
from ati_shared_sdk.risk.pre_entry import evaluate_pre_entry_trend_risk
from ati_shared_sdk.common.risk.pre_entry import evaluate_pre_entry_trend_risk as legacy_evaluate
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition


@pytest.mark.parametrize("evaluate", [evaluate_pre_entry_trend_risk, legacy_evaluate])
def test_omitted_switch_is_identical_to_enabled_and_disabled_only_removes_alignment(evaluate):
    config = {"requireMtfAlignment": True, "blockOnMissingHtf": True}
    inputs = dict(
        decision={"data": {"action": "BUY"}},
        signal={"side": "BUY", "intendedQty": 1},
        features={"data": {"latest": {"direction": "long", "adx": 40}}},
        trend_features=[{"data": {"latest": {"direction": "short"}}}],
    )
    default = evaluate(**inputs, config=config).to_payload()
    enabled = evaluate(
        **inputs, config={**config, "marketRegimeFilter": {"enabled": True}}
    ).to_payload()
    disabled = evaluate(
        **inputs, config={**config, "marketRegimeFilter": {"enabled": False}}
    ).to_payload()
    assert default == enabled
    assert enabled["decision"] == "block"
    assert enabled["ruleResults"]["mtf_alignment"] == "fail"
    assert disabled["decision"] != "block"
    assert disabled["ruleResults"]["mtf_alignment"] == "neutral"
    assert not disabled["diagnostics"]["hardFailures"]
    assert disabled["scores"]["regime_quality"] == enabled["scores"]["regime_quality"]


@pytest.mark.parametrize("evaluate", [evaluate_pre_entry_trend_risk, legacy_evaluate])
def test_disabled_regime_switch_keeps_other_execution_guards(evaluate):
    result = evaluate(
        decision={"data": {"action": "BUY"}},
        signal={"side": "BUY", "intendedQty": 1},
        execution={"spreadTicks": 100},
        config={
            "requireMtfAlignment": True,
            "marketRegimeFilter": {"enabled": False},
            "maxSpreadTicks": 2,
        },
    )
    assert result.decision == "block"
    assert result.rule_results["mtf_alignment"] == "neutral"
    assert result.diagnostics["hardFailures"]


@pytest.mark.parametrize("value", [None, False, "false", {"enabled": "false"}, {"enabled": 0}])
def test_malformed_nested_switch_is_rejected_at_shared_validation(value):
    with pytest.raises(ValueError, match="marketRegimeFilter"):
        market_regime_filter_enabled({"marketRegimeFilter": value})
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "invalid-regime-switch",
            "name": "Invalid switch",
            "nodes": [
                {
                    "nodeId": "guard",
                    "type": "risk.trend_guardrails",
                    "title": "Guard",
                    "config": {"marketRegimeFilter": value},
                }
            ],
        }
    )
    assert any(
        item.code == "trend_guardrails_regime_filter_invalid"
        for item in StrategyStudioWorkflowEngine().validate(workflow)
    )


def test_catalog_declares_the_same_optional_switch_as_the_executor():
    definition = StrategyStudioWorkflowEngine().get_node_definition("risk.trend_guardrails")
    enabled = definition.config_schema["properties"]["marketRegimeFilter"]["properties"]["enabled"]
    assert enabled["type"] == "boolean" and enabled["default"] is True
    assert market_regime_filter_enabled({})
    assert market_regime_filter_enabled({"marketRegimeFilter": {}})


@pytest.mark.parametrize("evaluate", [evaluate_pre_entry_trend_risk, legacy_evaluate])
@pytest.mark.parametrize("higher", [["long"], ["long", "short"], [None, None]])
def test_disabling_higher_confirmation_preserves_known_primary_conflict(evaluate, higher):
    inputs = dict(decision={"data": {"action": "BUY"}}, signal={"side": "BUY", "intendedQty": 1},
        features={"data": {"latest": {"direction": "short", "adx": 40}}},
        trend_features=[{"data": {"latest": {"direction": bias}}} for bias in higher])
    config = {"requireMtfAlignment": True, "marketRegimeFilter": {"enabled": False}, "blockOnMissingHtf": True}
    blocked = evaluate(**inputs, config=config)
    assert blocked.decision == "block"
    assert blocked.rule_results["mtf_alignment"] == "fail"
    assert blocked.diagnostics["hardFailures"] == ["MTF primary trend conflicts with entry direction."]
    # Existing explicit requireMtfAlignment=false still disables the entire
    # alignment check, independently of the new narrower nested switch.
    disabled_all = evaluate(**inputs, config={**config, "requireMtfAlignment": False})
    assert disabled_all.rule_results["mtf_alignment"] == "neutral"
    assert not disabled_all.diagnostics["hardFailures"]
