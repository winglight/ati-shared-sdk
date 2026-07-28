from __future__ import annotations

from ati_shared_sdk.llm.service import (
    _builtin_prompt_templates,
    apply_module_output_guard,
)


def test_workflow_generation_runtime_guard_covers_known_validator_failures() -> None:
    prompt = apply_module_output_guard(
        "Generate the workflow.",
        "agents_strategy_studio_v2_workflow_generation",
        variables={"user_language": "en"},
    )

    assert "valid Python-style expression" in prompt
    assert "rsi, plusDi, and minusDi must be referenced directly" in prompt
    assert "WMA is not a registered derived-feature function" in prompt
    assert "a window named plusDI14 must use the expression 'plusDi'" in prompt
    assert "runtimeSpecs.riskSpec.enabled" in prompt
    assert "runtimeSpecs.eeSpec.enabled" in prompt
    assert "DSL v1/v2 accepts exactly one incoming features edge" in prompt
    assert "Multiple features edges require signal_rule_engine.dsl.v3" in prompt
    assert "node_registry.json item contains integrationGuide" in prompt
    assert "defaultRuleGroup" in prompt
    research_template = next(
        item
        for item in _builtin_prompt_templates()
        if item.module == "strategy_research_workflow"
    )
    assert "一旦存在多条 features 边" in research_template.template
    assert "market_bars -> market_regime_classifier.primary/contextFeatures" in research_template.template
    assert "integrationGuide" in research_template.template


def test_preset_runtime_guard_requires_complex_node_integration_contract() -> None:
    for module in (
        "agents_strategy_studio_v2_preset",
        "agents_strategy_studio_v2_preset_revision",
    ):
        prompt = apply_module_output_guard(
            "Use the database-backed preset template.",
            module,
            variables={"user_language": "en"},
        )
        assert "node_registry.json item contains integrationGuide" in prompt
        assert "defaultRuleGroup" in prompt
        assert "connected feature-set group with no enabled entry or exit rule is invalid" in prompt


def test_workflow_repair_has_dedicated_non_regeneration_template() -> None:
    template = next(
        item
        for item in _builtin_prompt_templates()
        if item.module == "agents_strategy_studio_v2_workflow_repair"
    )

    assert "invalid_workflow.json" in template.template
    assert "validation_errors.json" in template.template
    assert "完整 Workflow" in template.template
    assert "不得从 Strategy Intent 重新生成另一套策略" in template.template
