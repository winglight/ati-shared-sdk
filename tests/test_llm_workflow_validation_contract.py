from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from ati_shared_sdk.common.risk_ee_spec import (
    ee_requirement_materialization_issue,
    get_ee_requirement_materialization_contract,
)
from ati_shared_sdk.llm.service import (
    LlmPromptTemplateStore,
    _builtin_prompt_templates,
    apply_attachment_governed_prompt,
    apply_module_output_guard,
)
from ati_shared_sdk.common.workflow_runtime.llm_contract import build_workflow_llm_contract


def test_ee_exact_materialization_requires_valid_static_params() -> None:
    contract = get_ee_requirement_materialization_contract()

    assert contract["contractVersion"] == "ee_requirement_materialization.v2"
    assert "positive static contract" in contract["exactBindingPolicy"]
    assert "missing required static parameter" in str(
        ee_requirement_materialization_issue(
            "partial_take_profit.rr_ladder", {}, []
        )
    )
    assert "levels[0] is invalid" in str(
        ee_requirement_materialization_issue(
            "partial_take_profit.rr_ladder",
            {"levels": [{"atRR": 0, "closePercent": 1.5}]},
            [],
        )
    )
    assert (
        ee_requirement_materialization_issue(
            "partial_take_profit.rr_ladder",
            {"levels": [{"atRR": 1.0, "closePercent": 0.5}]},
            [],
        )
        is None
    )


def test_workflow_templates_delegate_all_rules_and_output_format_to_one_attachment() -> None:
    workflow_modules = {
        "agents_strategy_studio_v2_workflow_generation",
        "agents_strategy_studio_v2_workflow_revision",
        "agents_strategy_studio_v2_workflow_repair",
        "strategy_research_workflow",
    }
    templates = [
        item for item in _builtin_prompt_templates() if item.module in workflow_modules
    ]

    assert {item.module for item in templates} == workflow_modules
    for item in templates:
        assert "workflow_spec_contract.json" in item.template
        assert "{{latest_user_request}}" in item.template
        assert "{{attachment_context_hint}}" in item.template
        assert len(item.template) < 500
        assert item.output_schema_hint == "Defined by workflow_spec_contract.json."
        assert "runtimeSpecs.riskSpec.enabled" not in item.template
        assert "node_registry.json" not in item.template
        assert apply_module_output_guard(
            item.template,
            item.module,
            variables={"user_language": "zh"},
        ) == item.template


def test_backtest_optimization_has_an_isolated_template_and_strict_json_guard() -> None:
    template = next(
        item
        for item in _builtin_prompt_templates()
        if item.id == "strategy-backtest-optimization-v1"
    )

    assert template.module == "strategy_backtest_optimization"
    assert "backtest_optimization_context.json" in template.template
    assert "backtest_ai_optimization.v1" in template.template
    assert "merge_node_config" in template.template
    assert "merge_runtime_spec" in template.template
    assert "Agent conversations" in template.template
    assert "agents_strategy_studio_v2_workflow_revision" not in template.template
    assert "{{latest_user_request}}" not in template.template
    guarded = apply_module_output_guard(
        template.template,
        template.module,
        variables={"user_language": "zh"},
    )
    assert "JSON 输出完整性" in guarded


def test_simulation_optimization_keeps_structural_changes_advisory() -> None:
    template = next(
        item
        for item in _builtin_prompt_templates()
        if item.id == "strategy-simulation-optimization-v1"
    )

    assert template.module == "strategy_simulation_optimization"
    assert "simulation_optimization_context.json" in template.template
    assert "simulation_ai_optimization.v1" in template.template
    assert "structuralSuggestions" in template.template
    assert "advisory text only" in template.template
    assert "Never add or delete nodes" in template.template
    assert "confidence is confidence in the diagnosis" in template.template
    assert "insufficient-evidence hypothesis cannot have confidence above 0.6" in template.template
    assert "tested comparable candidate" in template.template
    assert "Never write generic instructions" in template.template


def test_strategy_intent_templates_delegate_all_rules_and_output_format_to_one_attachment() -> None:
    intent_modules = {
        "agents_strategy_studio_v2_intent",
        "agents_strategy_studio_v2_intent_with_algorithm",
    }
    templates = [
        item for item in _builtin_prompt_templates() if item.module in intent_modules
    ]

    assert {item.module for item in templates} == intent_modules
    for item in templates:
        assert "strategy_intent_spec_contract.json" in item.template
        assert "{{latest_user_request}}" in item.template
        assert "{{attachment_context_hint}}" in item.template
        assert "先逐条保留来源已经明确定义的 entry、exit 与 risk 规则" in item.template
        assert "workflow` 只能包含 `dataSources" in item.template
        assert "不得补写替代交易规则" in item.template
        assert "behavior.mode" in item.template
        assert "不得自造别名" in item.template
        assert "rule_labeled_state" in item.template
        assert "feature_computation/reusable_boolean" in item.template
        assert "decision_gate" in item.template
        assert len(item.template) < 1_500
        assert item.output_schema_hint == "Defined by strategy_intent_spec_contract.json."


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
        assert "combine=n_of_all requires minimumMatches>=1" in prompt
        assert "entryCombine/entryMinimumMatches/entryMust" in prompt


def test_workflow_repair_has_dedicated_non_regeneration_template() -> None:
    template = next(
        item
        for item in _builtin_prompt_templates()
        if item.module == "agents_strategy_studio_v2_workflow_repair"
    )

    assert "{{target_workflow_id}}" not in template.template
    assert "{{target_workflow_name}}" not in template.template
    assert "workflow_spec_contract.json" in template.template


def test_attachment_governed_prompt_discards_database_template_rule_buildup() -> None:
    prompt = apply_attachment_governed_prompt(
        "Legacy rules that must not leak into the prompt.",
        "agents_strategy_studio_v2_intent",
        {
            "latest_user_request": "Build an MNQ 5m workflow.",
            "attachment_context_hint": "Read strategy_intent_spec_contract.json.",
            "conversation": "A very long historical transcript.",
        },
    )

    assert "Build an MNQ 5m workflow." in prompt
    assert "Read strategy_intent_spec_contract.json." in prompt
    assert "Legacy rules" not in prompt
    assert "historical transcript" not in prompt
    assert "output format" not in prompt
    assert "entry、exit 与 risk 规则" in prompt
    assert "workflow` 只能包含 `dataSources" in prompt
    assert "不得补写替代交易规则" in prompt
    assert "behavior.mode" in prompt
    assert "不得自造别名" in prompt
    assert "rule_labeled_state" in prompt
    assert "rolling_in_range_ratio" in prompt
    assert "session_time_quantile" in prompt
    assert "只有开仓信号及其因果上游依赖是 identity" in prompt
    assert "已注册设置精确保留" in prompt
    assert "quality/allowDegradation=true" in prompt
    assert "producerRequirementId" in prompt
    assert "producerOutput" in prompt
    assert "不得在 Intent 中指定 row_merge" in prompt
    assert "feature_computation/reusable_boolean" in prompt
    assert "decision_gate 只用于最终开仓决策" in prompt


def test_both_builtin_intent_templates_preserve_cross_requirement_identity_contract() -> None:
    templates = {
        item.id: item.template
        for item in _builtin_prompt_templates()
        if item.id in {
            "agents-strategy-studio-v2-intent-default",
            "agents-strategy-studio-v2-intent-with-algorithm-default",
        }
    }

    assert len(templates) == 2
    for template in templates.values():
        assert "registered_indicator/rolling_in_range_ratio" in template
        assert "registered_indicator/session_time_quantile" in template
        assert "只有开仓信号及其因果上游依赖是 identity" in template
        assert "已注册设置精确保留" in template
        assert "quality/allowDegradation=true" in template
        assert "producerRequirementId" in template
        assert "producerOutput" in template
        assert "不得在 Intent 中指定 row_merge" in template
        assert "feature_computation/reusable_boolean" in template
        assert "decision_gate 只用于最终开仓决策" in template


def test_all_builtin_workflow_templates_preserve_materialization_steps_contract() -> None:
    templates = {
        item.id: item.template
        for item in _builtin_prompt_templates()
        if item.id in {
            "agents-strategy-studio-v2-workflow-generation-default",
            "agents-strategy-studio-v2-workflow-revision-default",
            "agents-strategy-studio-v2-workflow-repair-default",
        }
    }

    assert len(templates) == 3
    for template in templates.values():
        assert "materializationSteps" in template
        assert "workflow_spec_contract.json" in template


@pytest.mark.parametrize(
    "module",
    [
        "agents_strategy_studio_v2_workflow_generation",
        "agents_strategy_studio_v2_workflow_revision",
        "agents_strategy_studio_v2_workflow_repair",
    ],
)
def test_workflow_runtime_rewrite_preserves_materialization_steps_contract(module: str) -> None:
    prompt = apply_attachment_governed_prompt(
        "Stale database prompt.",
        module,
        {
            "latest_user_request": "Keep the strategy semantics.",
            "attachment_context_hint": "Read workflow_spec_contract.json.",
        },
    )

    assert "semantic_binding_plan.v2" in prompt
    assert "materializationSteps" in prompt
    assert "共享" in prompt
    assert "Stale database prompt" not in prompt


def test_workflow_generation_prompt_requires_success_or_failure_summary() -> None:
    prompt = apply_attachment_governed_prompt(
        "Database text is replaced by the attachment-governed prompt.",
        "agents_strategy_studio_v2_workflow_generation",
        {
            "latest_user_request": "Build an MNQ 5m workflow.",
            "attachment_context_hint": "Read workflow_spec_contract.json.",
        },
    )

    assert "summaryContract" in prompt
    assert "非空顶层字符串字段 summary" in prompt
    assert "changeSummary 不能替代 summary" in prompt
    assert "EXACT、等价替代、降级或舍弃" in prompt
    assert "失败时说明阻塞原因" in prompt


def test_legacy_research_workflow_template_is_an_exact_canonical_alias() -> None:
    templates = {item.id: item for item in _builtin_prompt_templates()}

    assert templates["strategy-research-workflow-default"].template == templates[
        "agents-strategy-studio-v2-workflow-generation-default"
    ].template


@pytest.mark.asyncio
async def test_prompt_store_upgrades_persisted_generation_templates_to_builtin_contract() -> None:
    builtins = _builtin_prompt_templates()
    managed_ids = {
        "agents-strategy-studio-v2-intent-default",
        "agents-strategy-studio-v2-intent-with-algorithm-default",
        "agents-strategy-studio-v2-workflow-generation-default",
        "agents-strategy-studio-v2-workflow-revision-default",
        "agents-strategy-studio-v2-workflow-repair-default",
        "strategy-research-workflow-default",
        "strategy-simulation-optimization-v1",
    }
    managed = {item.id: item for item in builtins if item.id in managed_ids}
    assert set(managed) == managed_ids

    class Repository:
        def __init__(self) -> None:
            self.saved = None

        async def load(self):
            return ([replace(item, template=f"stale rules for {item.id}") for item in managed.values()], "old")

        async def save(self, templates):
            self.saved = list(templates)
            return "new"

    repository = Repository()
    store = LlmPromptTemplateStore(Path("unused.json"), repository=repository)  # type: ignore[arg-type]
    await store.initialize()

    templates = {item.id: item for item in store.list_templates()}
    for template_id, canonical in managed.items():
        assert templates[template_id].template == canonical.template
    assert repository.saved is not None
    assert store.updated_at == "new"


def test_workflow_contract_covers_all_previously_observed_generation_failures() -> None:
    contract = build_workflow_llm_contract(
        operation="generate",
        target_workflow_id="wf-test",
        target_workflow_name="Test",
        workflow_schema={"type": "object"},
        node_registry=[],
        input_attachment_roles={"strategy_intent.json": "Strategy facts."},
    )

    failures = {
        item["failure"]: item["prevention"]
        for item in contract["knownFailurePrevention"]
    }
    signal_rules = contract["rules"]["signalRuleEngine"]
    assert any("combine=n_of_all" in rule for rule in signal_rules)
    assert any("entryCombine/entryMinimumMatches/entryMust" in rule for rule in signal_rules)
    assert any(
        "explicit non-empty runtimeSpecs.eeSpec" in rule
        for rule in contract["rules"]["generationDefaults"]
    )
    assert any(
        "explicitly enabled reverse_signal" in rule
        for rule in contract["rules"]["runtimeSpecResponsibility"]
    )
    ee_materialization = contract["runtimeMaterializationContracts"]["eeSpec"]
    assert ee_materialization["graphProducerInputs"] == "unsupported"
    assert ee_materialization["staticRuleContracts"]["partial_take_profit.rr_ladder"][
        "requiredParams"
    ] == ["levels"]
    runtime_rules = " ".join(contract["rules"]["runtimeSpecResponsibility"])
    assert "producerRequirementId inputs" in runtime_rules
    assert "Only opening signals" in runtime_rules
    assert "never fail solely" in runtime_rules
    assert {
        "vwap_misclassified_as_unavailable",
        "cvd_proxy_semantic_substitution",
        "runtime_spec_rule_rejected_as_graph_capability",
        "empty_workflow_refusal_accepted_as_graph",
        "risk_or_ee_owner_conflict",
        "identity_only_spec_stub",
        "empty_node_config_projection",
        "state_machine_bare_parameter",
        "state_machine_bare_export_variable",
        "state_machine_pseudo_dsl",
        "state_machine_quoted_scalar_assignment",
        "state_machine_specific_transition_shadowed",
        "signal_feature_ref_not_materialized",
        "asof_required_config_omitted",
        "asof_edge_alias_used_as_feature_namespace",
        "dte_misused_as_bar_timeframe",
        "unsupported_option_strategy_faked_as_underlying_signal",
        "graph_cannot_emit_orders",
        "edge_path_or_alias_mismatch",
        "spec_id_rewritten_or_used_as_behavior",
        "order_simulation_exit_semantics_mixed",
        "market_regime_lossy_v3_migration",
    } <= failures.keys()
    assert "parameters.<name>" in failures["state_machine_bare_parameter"]
    assert "machine.<machineId>.variables.<name>" in failures[
        "state_machine_bare_export_variable"
    ]
    assert any(
        "native JSON true/false" in rule
        for rule in contract["rules"]["stateMachine"]
    )
    assert any(
        "Higher numeric priority" in rule
        for rule in contract["rules"]["stateMachine"]
    )
    assert contract["output"]["shape"]["workflow"]
    assert contract["output"]["shape"]["workflow"]["workflowId"] == "wf-test"
    assert contract["output"]["shape"]["workflow"]["name"] == "Test"
    assert contract["output"]["requiredFields"] == ["workflow", "summary"]
    assert contract["output"]["forbiddenFields"] == ["changeSummary", "patch"]
    assert "changeSummary" not in contract["output"]["shape"]
    assert contract["output"]["summaryContract"]["required"] is True
    assert contract["output"]["summaryContract"]["field"] == "summary"
    assert contract["output"]["summaryContract"]["acceptedAliases"] == []
    assert "changeSummary never substitutes" in contract["output"]["summaryContract"]["aliasPolicy"]
    assert "original request" in contract["output"]["summaryContract"]["success"]
    assert "why no executable Workflow" in contract["output"]["summaryContract"]["failure"]
    assert "workflowName" not in contract["output"]
    identity_rules = " ".join(contract["rules"]["identityAndVersioning"])
    assert "Strategy is a UI display label only" in identity_rules
    assert "top-level strategy property" in identity_rules
    assert "workflowId and name" in identity_rules
    assert "workflowName is context-only" in identity_rules
    assert "concise descriptive noun phrase" in identity_rules
    assert "primary market or symbol, timeframe context, and strategy concept" in identity_rules
    signal_rules = " ".join(contract["rules"]["signalRuleEngine"])
    asof_rules = " ".join(contract["rules"]["asofJoin"])
    assert "config.outputFeatures values" in signal_rules
    assert "toInputAlias values such as daily" in signal_rules
    assert "leftTime=end" in asof_rules
    assert "never guess a prefix" in asof_rules
    assert (
        contract["output"]["failureShape"]["error"]["code"]
        == "workflow_binding_materialization_inconsistent"
    )
    assert "resolved_binding_contradicts_materialization_contract" in failures
    assert "strategy-risk-overlay.v3" in contract["rules"]["generationDefaults"][1]
    capability_rules = " ".join(contract["rules"]["assetAndDataCapabilities"])
    indicator_rules = " ".join(contract["rules"]["indicatorExpressions"])
    assert "VWAP is available from OHLCV bars" in capability_rules
    assert "DOM cumulative OFI" in capability_rules
    assert "config.features type=session_vwap" in indicator_rules
    runtime_rules = " ".join(contract["rules"]["runtimeSpecResponsibility"])
    assert "union of graph nodes" in runtime_rules
    assert "partial coverage" in runtime_rules
    graph_risk_rules = " ".join(contract["rules"]["graphRiskNodes"])
    assert "risk.trend_guardrails" in graph_risk_rules
    assert "risk.volatility_range_gate" in graph_risk_rules
    assert "shared multi-connection features input" in graph_risk_rules
    assert "execution.trade_signal_batch" in graph_risk_rules
    graph_rules = " ".join(contract["rules"]["graph"])
    assert "feature_set only" in graph_rules
    assert "never route decision_result" in graph_rules
