"""Canonical attachment contract for Workflow-generating LLM tasks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ati_shared_sdk.common.risk_ee_spec import (
    get_ee_requirement_materialization_contract,
    get_strategy_risk_rule_registry,
)


WORKFLOW_LLM_CONTRACT_ID = "strategy_studio.workflow_llm_contract"
WORKFLOW_LLM_CONTRACT_VERSION = "2026-09-30.1"
WORKFLOW_LLM_CONTRACT_FILENAME = "workflow_spec_contract.json"
WORKFLOW_SCHEMA_VERSION = "strategy-studio-workflow.v3"


def build_workflow_llm_contract(
    *,
    operation: str,
    target_workflow_id: str,
    target_workflow_name: str,
    workflow_schema: Mapping[str, Any] | None,
    node_registry: Sequence[Mapping[str, Any]] | None,
    input_attachment_roles: Mapping[str, str],
    goal: str | None = None,
    specialized_contracts: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the single normative attachment used by every Workflow LLM path."""
    normalized_operation = str(operation or "").strip().lower()
    if normalized_operation not in {"generate", "revise", "repair", "research_generate"}:
        raise ValueError(f"Unsupported Workflow LLM operation: {operation}")
    # Imported lazily because workflow_generation publishes this contract's
    # version as its own generation contract version.
    from ati_shared_sdk.common.workflow_generation import strategy_v3_workflow_runtime_defaults

    system_required_defaults = strategy_v3_workflow_runtime_defaults()
    risk_registry = get_strategy_risk_rule_registry()
    risk_spec_contract = {
        "schemaVersion": "strategy-risk-overlay.v3",
        "schemaPath": "workflowSchema.properties.workflow.properties.runtimeSpecs.properties.riskSpec",
        "canonicalRuleFields": [
            "ruleId",
            "ruleType",
            "subjectScope",
            "phase",
            "action",
            "hardConstraint",
            "params",
        ],
        "forbiddenRuleFields": ["type", "enabled"],
        "ruleContracts": {
            rule_type: {
                "subjectScope": metadata["subjectScope"],
                "phase": metadata["phase"],
                "requiredParam": metadata["requiredParam"],
            }
            for rule_type, metadata in sorted(risk_registry.items())
        },
        "defaultPath": "systemRequiredDefaults.runtimeSpecs.riskSpec",
        "bindingPolicy": (
            "Materialize each EXACT runtimeSpecs.riskSpec binding with the canonical rule fields and its "
            "registered subjectScope, phase, and required param. If no binding supplies a supported Risk "
            "rule, copy systemRequiredDefaults.runtimeSpecs.riskSpec exactly. Never emit or repair legacy "
            "type/enabled rules under a V3 envelope."
        ),
    }
    full_ee_materialization = get_ee_requirement_materialization_contract()
    # Project the shared contract into the small set of facts the Workflow LLM
    # must act on.  The unsupported list is derived, rather than hand-authored,
    # so registered asset-owned rules can never look EXACT here.  Keep the one
    # detailed static shape that is not fully expressed by the generic schema.
    workflow_ee_materialization = {
        "graphProducerInputs": full_ee_materialization["graphProducerInputs"],
        "omittedSemanticPrefixes": sorted(
            {
                semantic.partition(".")[0] + "."
                for semantic in full_ee_materialization["workflowUnsupportedSemantics"]
            }
        ),
        "staticRuleContracts": {
            "partial_take_profit.rr_ladder": {
                "requiredParams": full_ee_materialization["staticRuleContracts"][
                    "partial_take_profit.rr_ladder"
                ]["requiredParams"],
            },
        },
    }

    output_contracts: dict[str, dict[str, Any]] = {
        "generate": {
            "shape": {
                "workflow": {
                    "schemaVersion": WORKFLOW_SCHEMA_VERSION,
                    "workflowId": target_workflow_id,
                    "name": target_workflow_name,
                    "specLayeringMode": "strategy_v3",
                    "nodes": "<complete generated Workflow core graph nodes>",
                    "edges": "<complete generated Workflow core graph edges>",
                    "outputNodeId": "<execution.trade_signal_batch nodeId>",
                    "outputContract": {
                        "type": "trade_signal_batch",
                        "publishable": True,
                    },
                    "runtimeSpecs": {
                        "riskSpec": "<runtimeSpecContracts.riskSpec.schema-compliant object>",
                    },
                },
                "summary": "<single-line summary>",
            },
            "requiredFields": ["workflow", "summary"],
            "forbiddenFields": ["changeSummary", "patch"],
            "failureShape": {
                "error": {
                    "code": "workflow_binding_materialization_inconsistent",
                    "message": "<the exact binding and normative node/runtime contract that contradict each other>",
                },
                "summary": "<single-line explanation of why generation failed>",
            },
            "workflowMode": "new_core_graph",
        },
        "research_generate": {
            "shape": {
                "workflow": {
                    "schemaVersion": WORKFLOW_SCHEMA_VERSION,
                    "workflowId": target_workflow_id,
                    "name": target_workflow_name,
                    "specLayeringMode": "strategy_v3",
                    "nodes": "<complete generated Workflow nodes>",
                    "edges": "<complete generated Workflow edges>",
                    "outputNodeId": "<execution.trade_signal_batch nodeId>",
                    "outputContract": {
                        "type": "trade_signal_batch",
                        "publishable": True,
                    },
                },
                "summary": "<single-line support and substitution summary>",
            },
            "failureShape": {
                "error": {
                    "code": "workflow_binding_materialization_inconsistent",
                    "message": "<the exact binding and normative node/runtime contract that contradict each other>",
                },
                "summary": "<single-line explanation of why generation failed>",
            },
            "workflowMode": "new_research_workflow",
        },
        "revise": {
            "shape": {
                "patch": "<changed fields only>",
                "summary": "<single-line summary>",
                "changeSummary": ["<single-line change>"],
                "migrationDiff": {
                    "changedPaths": ["<JSON path>"],
                    "warnings": ["<single-line warning>"],
                    "requiresReview": True,
                },
            },
            "workflowMode": "patch_existing",
            "mergeSemantics": {
                "objects": "recursive_merge",
                "nodes": "merge_by_nodeId",
                "edges": "merge_by_fromNodeId_toNodeId_toInputKey",
                "delete": "set _delete=true",
                "unchangedFields": "omit",
            },
        },
        "repair": {
            "shape": {
                "workflow": "<complete corrected Workflow JSON object>",
            },
            "workflowMode": "repair_validation_errors_only",
            "preserve": [
                "workflowId",
                "name",
                "strategy intent",
                "unaffected business logic",
            ],
        },
    }

    return {
        "contractId": WORKFLOW_LLM_CONTRACT_ID,
        "contractVersion": WORKFLOW_LLM_CONTRACT_VERSION,
        "authority": (
            "This is the sole normative source for output, Workflow/node/edge/DSL contracts, "
            "runtime-spec ownership, and repairs; others contain task facts."
        ),
        "operation": normalized_operation,
        "goal": goal,
        "target": {
            "workflowId": target_workflow_id,
            "workflowName": target_workflow_name,
        },
        "systemRequiredDefaults": system_required_defaults,
        "runtimeSpecContracts": {
            "riskSpec": risk_spec_contract,
        },
        "inputAttachments": dict(input_attachment_roles),
        "output": {
            "serialization": "one JSON.parse-compatible object",
            "markdown": False,
            "codeFence": False,
            "naturalLanguageWrapper": False,
            "strings": "single-line; escape JSON characters normally",
            "summaryContract": {
                "required": normalized_operation in {"generate", "research_generate", "revise"},
                "nonEmpty": True,
                "field": "summary",
                "acceptedAliases": [],
                "aliasPolicy": (
                    "Top-level string summary is required; changeSummary never substitutes."
                ),
                "success": (
                    "Compare the result with the original request; state each EXACT, SUBSTITUTED_EQUIVALENT, "
                    "DEGRADED, or OMITTED binding and why. Never exceed semantic_binding_plan.json."
                ),
                "failure": (
                    "Explain why no executable Workflow was generated; identify the blocking requirement or capability."
                ),
            },
            **output_contracts[normalized_operation],
        },
        "workflowSchema": dict(workflow_schema or {}),
        "nodeRegistry": [dict(item) for item in (node_registry or [])],
        "runtimeMaterializationContracts": {
            "eeSpec": workflow_ee_materialization,
        },
        "rules": _workflow_rules(),
        "knownFailurePrevention": _known_failure_prevention(),
        "specializedContracts": dict(specialized_contracts or {}),
        "validationPolicy": {
            "backendValidatorIsAuthoritative": True,
            "unknownOrUnsupportedFields": "fail; never invent",
            "missingRequiredSemantics": (
                "The deterministic resolver has already classified every requirement. Implement EXACT and "
                "SUBSTITUTED_EQUIVALENT bindings, apply only the declared DEGRADED semantics, omit only "
                "OMITTED bindings, and never reclassify requirement importance in this prompt."
            ),
            "validationRepair": "change only listed errors and necessary dependencies",
            "semanticBinding": (
                "When semantic_binding_plan.json is attached, it is the authoritative deterministic node and "
                "capability selection. Never choose nodes from requirement nouns, broaden a node's registered "
                "semantics, or alter binding statuses."
            ),
        },
    }


def _workflow_rules() -> dict[str, Any]:
    return {
        "identityAndVersioning": [
            "The canonical protocol object and wrapper name is workflow. Strategy is a UI display label only; never return a top-level strategy property or rename workflow, workflowId, workflowConfig, or other protocol fields.",
            f"Every complete workflow object must include schemaVersion={WORKFLOW_SCHEMA_VERSION}; never omit it even when the JSON Schema or baseline is also attached.",
            "Preserve workflowId for revisions; one strategy identity uses one Workflow and Workflow versions.",
            "Every new executable Workflow uses specLayeringMode=strategy_v3; never emit legacy_v2, risk.v2, ee.v2, order.v2, or simulation.v2.",
            "A generated workflow object must include workflowId and name exactly as declared in target; workflowName is context-only and must never appear inside the returned workflow object.",
            "Use a concise descriptive noun phrase for the Workflow title, typically 3 to 10 words, combining the primary market or symbol, timeframe context, and strategy concept.",
            "riskSpecId and eeSpecId are server-owned opaque identities. Order and simulation settings are not part of the Workflow strategy definition.",
            "Never derive behavior from a SPEC ID and never replace an existing SPEC ID during a revision.",
            "Internal Risk/EE ruleId values are stable readable semantic identifiers, never UUIDs.",
        ],
        "graph": [
            "workflow must be a non-empty complete graph object; never return workflow={} as an error or refusal envelope.",
            "A BLOCKED binding plan is rejected before this prompt. Use output.failureShape only if an ostensibly resolved binding cannot be materialized under the attached normative node/runtime contracts; never return workflow={} or a partial boundary graph.",
            "A backtestable graph starts at source.market_bars or input.market_bars and ends at execution.trade_signal_batch.",
            "outputNodeId points to execution.trade_signal_batch; outputContract is trade_signal_batch and publishable=true.",
            "Every edge declares fromNodeId, toNodeId, toInputKey, and a registry-supported fromPath.",
            "Market bars normally use $.data.bars; a decision connects to trade_signal_batch through decision.",
            "Only registry inputs marked for multiple connections may receive repeated edges; preserve stable toInputAlias.",
            "Reuse one market-bars source through fan-out when subscription identity is the same.",
            "Every expression reference comes from its exact upstream node or runtime scope. feature.row_merge and computation_transform accept feature_set only; never route decision_result through them or invent feature names.",
            "A generated strategy must contain at least one reachable executable BUY or SELL entry path into execution.trade_signal_batch. A syntactically valid graph that can only emit HOLD is not an executable trading strategy.",
            "When semantic_binding_plan.json is present, every active strategy behavior must trace to one of its bindings and only selectedNodeTypes plus required structural dependencies may appear in the graph.",
            "Node names and recommended topology are implementation facts, not strategy identity. A node may be mandatory only because semantic_binding_plan.json selected it for an identity requirement.",
        ],
        "generationDefaults": [
            "Emit only runtime-spec fields exposed by workflowSchema. For core_graph, the model materializes runtimeSpecs.riskSpec and the server supplies the non-exposed EE default from systemRequiredDefaults. Never emit runtimeSpecs.orderSpec or simulationSpec.",
            "If no supported Risk binding is selected, copy the strategy-risk-overlay.v3 value at systemRequiredDefaults.runtimeSpecs.riskSpec exactly; never omit Risk or invent a legacy shape.",
            "When workflowSchema exposes EE, it must be non-empty and executable. When it does not, leave EE to server defaults; strategy EXIT/CLOSE signals are never an EE fallback.",
            "Never emit identity-only or legacy-shaped Risk or EE specs.",
            "Never generate an empty or identity-only Risk/EE object as business configuration.",
            "runtimeSemanticsSpec is not server-inferred for enabled stateful nodes and must follow the registry contract.",
        ],
        "runtimeOwnership": [
            "riskOwner=risk_management_spec requires an enabled complete Risk Spec after normalization.",
            "exitOwner=exit_engine_spec requires an enabled complete EE Spec after normalization.",
            "Do not enable graph Risk/Exit owners and Runtime Spec owners for the same responsibility.",
            "Feature-only revisions preserve existing Risk/EE ownership and omit unrelated runtimeSpecs from the patch.",
            "Entry eligibility by local market-time windows belongs to the Risk Spec time_window_gate, which supports a timezone and multiple windows; do not duplicate that gate in the Workflow graph.",
        ],
        "runtimeSpecResponsibility": [
            "Entry signal discovery belongs in the Workflow graph; position exits belong in eeSpec; strategy entry, order-intent, and position guardrails belong in riskSpec. Order placement policy belongs to the separate execution plan.",
            "Only opening signals and causal graph dependencies are identity. Risk/EE semantic bindings are optional: keep supported EXACT bindings; disclose DEGRADED/OMITTED and never fail solely for their absence.",
            "Workflow EXIT/CLOSE/reverse signals are diagnostic inputs to EE. They may close a position only through an explicitly enabled reverse_signal.* EE rule and never bypass EE directly.",
            "Do not force stop loss, take profit, break-even, trailing protection, or account loss halts into graph nodes when registered Runtime Spec semantics can represent them.",
            "EE supports exactly the semantics enumerated by workflowSchema; never use a hand-maintained subset.",
            "runtimeSpecs.eeSpec is static: omit and disclose feature-dependent EE bindings classified OMITTED; never force producerRequirementId inputs into a similarly named rule.",
            "partial_take_profit.rr_ladder accepts only static levels[{atRR,closePercent}]; hard_stop.reference_price reads authoritative position/entry state, not graph-input names.",
            "Risk V3 rules require ruleType/subjectScope/phase/action/hardConstraint/params and forbid type/enabled. max_open_positions(maxOpenPositions=1) owns no-pyramid/no-open-position; Signal has no runtime_state operand. max_symbol_position limits quantity.",
            "The execution policy owns entry/exit order type, time in force, protective-order execution, OCO preference, slippage bounds, and live-order permissions; it does not define the business condition that triggers an exit.",
            "Assess strategy capability against the union of graph nodes and registered Risk/EE semantics.",
            "Disclose partial coverage; it does not block a registered runtime rule.",
            "Binding-plan importance is authoritative; other graph requirements are optional only when their binding says so.",
        ],
        "graphRiskNodes": [
            "For every new or research-generated graph, explicitly evaluate the applicable registered graph Risk nodes; do not omit them merely because a minimal strategy-level Risk Spec will be materialized.",
            "Graph Risk nodes own feature-derived entry-signal qualification, while Risk Spec owns strategy portfolio, order-intent, and position hard boundaries. Account and Global controls belong to the adapter/account layer. These responsibilities remain distinct when runtimeSemanticsSpec is absent.",
            "Use risk.trend_guardrails when the strategy requires higher-timeframe trend, regime, entry-location, or execution-quality confirmation. Connect the strategy decision_result to decision, connect each genuine higher-timeframe feature_set to the shared multi-connection features input, and route its decision_result downstream.",
            "Use risk.volatility_range_gate when the strategy should reject low-volatility compression or insufficient range expansion. Connect the incoming decision_result to decision, source.market_bars $.data.bars to bars, and route its decision_result downstream.",
            "A matching feature_set object type is not sufficient for risk.trend_guardrails: every connected set must expose the node's canonical trend vocabulary. Do not connect arbitrary custom indicator packs or classifier outputs and assume their domain-specific names will be inferred.",
            "Do not add a generic graph Risk node when regime-specific signal branches already enforce the same EMA, ADX, structure, regime, entry-location, or volatility condition. Redundant generic scoring changes the accepted strategy semantics and may turn a valid entry into HOLD.",
            "Chain every selected graph Risk node between the strategy decision node and execution.trade_signal_batch. Include only nodes supported by the strategy intent and available inputs; never add a decorative or disconnected Risk node.",
            "When runtimeSemanticsSpec is present, preserve its declared Risk/EE ownership and do not add conflicting enabled risk.* or exit.* graph nodes.",
        ],
        "indicatorExpressions": [
            "Every indicator causally derivable from current-and-prior OHLCV is supported, including indicators without a dedicated named registry entry.",
            "Implement OHLCV-derived indicators through a registered declarative or coded feature path using only declared inputs and causal history.",
            "Allowed raw bar fields are symbol, timestamp, time, timeframe, open, high, low, close, and volume.",
            "Intraday VWAP is supported by the session_vwap computationCatalog item; for new workflows copy its defaultInstance into indicator_pack.v3 config.computations and preserve typed inputs, parameters, and port-to-alias outputs.",
            "session_vwap is calculated causally from current-and-prior OHLCV bars and resets at the declared local session boundary.",
            "time is America/New_York HH:MM:SS; timestamp remains UTC.",
            "timeframe is a market-bar interval such as 5m; DTE, expiry, and holding period are different domains and must never be compared to timeframe.",
            "Never use Pine Script, prose, fabricated indicator functions, future references, or undeclared names.",
        ],
        "assetAndDataCapabilities": [
            "Market selection and indispensable identity semantics can block during deterministic resolution; a resolved plan reaching this prompt contains no BLOCKED binding.",
            "Use the symbol/timeframe selected by Strategy Intent, which has already been normalized against the Studio market catalog.",
            "When the original asset or symbol was substituted, preserve the selected same-class Studio instrument and disclose the substitution in summary.",
            "Do not invent equivalent semantics for unavailable option, multi-leg, external-data, or microstructure conditions.",
            "DTE, option delta, strike, premium, implied volatility, and multi-leg position rules require authoritative option-chain and option-position inputs.",
            "VWAP is available from OHLCV bars through the registered session_vwap indicator; never reject a strategy merely because it requires VWAP.",
            "True trade CVD requires classified trade ticks and contemporaneous Bid/Ask data; DOM cumulative OFI and candle-direction volume are different features and must never be substituted or labeled CVD.",
            "CVD, Bid/Ask ratios, order-flow/order-book history, and scheduled economic-event filters require registered historical inputs.",
            "If a non-market condition is OMITTED or DEGRADED by semantic_binding_plan.json, follow that disposition exactly and state the limitation in summary.",
            "The summary is mandatory and must enumerate symbol/timeframe substitutions plus unsupported or limited conditions, including distinctions such as paper/live support versus backtest/simulation support.",
            "Multiple timeframes do not imply ASOF alignment. Use feature.asof_join only for slower closed context; route lower-timeframe intrabar detail directly to a declared many-to-one consumer such as feature.volume_profile.distributionBars.",
        ],
        "stateMachine": [
            "Use the closed feature_state_machine.v1 schema from nodeRegistry; never invent states/actions/events or pseudo operations.",
            "evaluation is bar_close, first_match, simultaneous, and nullConditionPolicy=false.",
            "Config parameters are referenced only as parameters.<name> in windows, transitions, storeOps, and exports.",
            "Machine variables are bare inside that machine's transitions; an export may also use a bare variable when exactly one machine declares it and it does not collide with an upstream field, window, parameter, or reserved name.",
            "Exports reference variables as machine.<machineId>.variables.<name>; use subscript syntax for a non-identifier machine id.",
            "Every transition has a unique id/from/to/when; assignments use set and bounded-store mutations use storeOps.",
            "Higher numeric priority values are evaluated first. Specific entry/exit transitions must outrank broader tracking, continue, reset, and fallback transitions from the same state.",
            "Upstream Decimal-string feature fields are numeric operands in state-machine comparisons, arithmetic, windows, assignments, and exports. Reference the exact field directly and compare it with JSON numeric constants; do not quote thresholds or manually parse/cast the field.",
            "For transition set assignments, use a string only for an actual expression. Emit boolean constants as native JSON true/false, numeric constants as JSON numbers, and null as JSON null; never emit quoted literal strings such as 'true', 'false', or 'null'.",
            "A state-machine output preserves every upstream feature-row field and appends its exports. When a decision needs both, connect only feature.state_machine -> decision.signal_rule_engine as one feature path; never also connect the state machine's direct upstream producer to that decision.",
            "Chain multiple lifecycle state machines on the same causal feature path before the decision (or losslessly merge them), and put side-specific long/short rules in the one resulting featureSets group. Never create parallel long-only and short-only groups under featureSetCombine.entry=all; groups without an enabled rule applicable to the evaluated side do not participate in that side's aggregation.",
            "An enabled state machine requires the canonical runtimeSemanticsSpec.statefulFeatureRuntime contract.",
            "Every window, transition, assignment, store expression, and export must reference only exact upstream declared fields, declared window outputs, the current machine's variables in transition scope, or documented parameters/machine/barIndex scope names.",
            "time is not an implicit state-machine variable. Use a time/session field only when the selected upstream contract explicitly declares it for that state-machine path; do not invent a session-reset predicate or replace it with timestamp as a proxy.",
            "Every computation id must match ^[a-z][a-z0-9_]*$; output aliases may preserve downstream-required casing, but computation ids are lowercase snake_case.",
        ],
        "signalRuleEngine": [
            "Use only DSL versions and operands supported by nodeRegistry.",
            "Every enabled entry rule is machine-executable and references a feature produced by the flattened same-clock feature inputs.",
            "Multiple feature inputs require unique aliases, the registry-required Signal DSL version, and one featureSets group whose inputAliases lists all inputs.",
            "Do not model a lossless feature.state_machine pass-through as a second feature set: its output already contains the upstream fields plus exports, so one state-machine edge and one matching alias are sufficient.",
            "A feature ref is an exact case-sensitive materialized name, not a semantic label. Never add or replace a namespace unless that exact name is declared by the upstream node.",
            "Operand type, bar field, side, direction, combine, and operator are closed node-registry enums. A constant operand value is a declared JSON scalar: emit numeric thresholds as JSON numbers (never quoted strings), string states as strings, and booleans as booleans.",
            "For a direct feature.asof_join input, every custom Signal Rule feature ref must exactly match one of that ASOF node's config.outputFeatures values.",
            "feature.asof_join context prefixes come from actual row timeframe values when prefixByTimeframe=true (for example 1d. by default, or 1d__ when prefixSeparator='__'); edge toInputAlias values such as daily are routing aliases and never feature namespaces.",
            "Preserve existing user rules during migrations; default rule groups are used only when the target group is empty.",
            "Rules with required=false are diagnostic-only: they never gate all/any, never count toward n_of_all, and a group with no required applicable rule evaluates true.",
            "For DSL v1/v2, combine=n_of_all requires integer minimumMatches>=1 and may declare unique must rule ids. Every enabled required side-applicable rule counts toward minimumMatches; every applicable must rule must also pass and counts toward the threshold.",
            "minimumMatches and must are invalid with combine=all/any. must ids must resolve to enabled required entryRules or exitRules, and minimumMatches must not exceed the applicable enabled required rule count for either evaluated phase/side.",
            "DSL v3 does not use top-level combine/minimumMatches/must; configure entryCombine/entryMinimumMatches/entryMust and exitCombine/exitMinimumMatches/exitMust inside the single flattened featureSets item, using the same n_of_all counting and must semantics, and never emit inert top-level aggregation fields.",
        ],
        "asofJoin": [
            "Use feature_asof_join.v1 with leftTime=end, rightTime=end, direction=backward, requireClosed=true, and a non-empty partitionBy such as [symbol].",
            "Every upstream feature_set row entering this join must expose a non-null causal bar-close end field. source.market_bars, feature.indicator_pack, and feature.market_regime_classifier preserve this field; do not substitute timestamp for end or route an incompatible envelope.",
            "Set prefixByTimeframe=true for multi-timeframe joins; choose prefixLeading='tf_' and prefixSeparator='__' when downstream expressions require identifier-safe names, and declare outputFeatures as the exact downstream-visible names.",
            "Primary custom features remain unprefixed; context features use their actual timeframe prefix, for example 1d.close, 1d.ema50, and 1d.bullish_regime.",
            "When repairing an unknown Signal Rule ref, select an exact declared outputFeatures value or update the upstream producer and outputFeatures together; never guess a prefix.",
        ],
        "riskExitOrderSimulation": [
            "Risk and EE behavior comes from type plus params; params are local to each rule.",
            "A standard Trail ATR owns trailingStop with activateAtRR=0, atrMultiple=1, and riskRatio=2.",
            "Live slippage, backtest/simulation costs, and fill ordering use task execution settings; validation_requirement bindings are external_configuration and emit no Workflow fields.",
            "next_bar_open and historical fill models belong to the execution plan, never EE or the Workflow strategy definition.",
            "Simulation validation belongs to the research policy and validation plan; never emit simulationSpec in a Workflow.",
        ],
        "revisionAndRepair": [
            "Revision output contains only requested changed paths; the server preserves omitted fields.",
            "Nodes merge by nodeId and edges by fromNodeId/toNodeId/toInputKey.",
            "Repair preserves strategy intent and changes only validator-listed errors plus required dependencies.",
            "Never replace a Workflow with a newly invented strategy during validation repair.",
        ],
        "strategyTimeframeCoverage": [
            "Enumerate every timeframe explicitly required by the accepted Strategy Intent before constructing nodes.",
            "Each required timeframe must have a source.market_bars subscription and a causal feature path to the consuming rule, join, classifier, or guardrail; never silently collapse a required 15m structure layer into 5m or 1h proxies.",
            "A market-regime classifier has exactly one primary input; that is valid when it matches the intent's regime timeframe. Missing strategy timeframes are a graph-fidelity error, not a reason to add unrelated classifier inputs.",
        ],
        "conditionalRouting": [
            "Any control.conditional_router requires workflowConfig.conditionalRoutingEnabled=true, stateful=true, and evaluationMode=stateful_bar so backtests and simulations select a route independently on every causal bar.",
            "Connect the shared feature context into the Router, then connect Router $.data.context to each branch with a conditional edge on $.data.effectiveRouteKey.",
            "Merge branch decisions with decision.route_merge and provide the same Router output as routeContext; do not invent route.signal_merge or compute branches unconditionally.",
        ],
    }


def _known_failure_prevention() -> list[dict[str, str]]:
    return [
        {
            "failure": "vwap_misclassified_as_unavailable",
            "prevention": "Generate registered session_vwap from OHLCV with explicit priceSource, sessionTimezone, resetTime, and outputs.",
        },
        {
            "failure": "cvd_proxy_semantic_substitution",
            "prevention": "Never substitute candle-direction volume or DOM cumulative OFI for true aggressor-classified trade CVD.",
        },
        {
            "failure": "runtime_spec_rule_rejected_as_graph_capability",
            "prevention": "Evaluate Workflow graph plus Risk/EE/Order capabilities before rejecting; preserve supported runtime-only rules and disclose backtest coverage separately.",
        },
        {
            "failure": "empty_workflow_refusal_accepted_as_graph",
            "prevention": "Never return workflow={}; a refusal is an error result and must not be represented as a Workflow.",
        },
        {
            "failure": "risk_or_ee_owner_conflict",
            "prevention": "Omit missing specs for server defaults or provide complete enabled specs consistent with runtime ownership.",
        },
        {
            "failure": "identity_only_spec_stub",
            "prevention": "Never treat riskSpecId/eeSpecId alone as an enabled business spec.",
        },
        {
            "failure": "empty_node_config_projection",
            "prevention": "Revision facts come from current_workflow.json; never infer deletion from absent unrelated fields.",
        },
        {
            "failure": "indicator_collection_discriminator_confused",
            "prevention": (
                "New feature.indicator_pack nodes use indicator_pack.v3 config.computations only. "
                "Copy the matching computationCatalog.defaultInstance and preserve its exact implementation "
                "version, typed inputs, parameters, condition, and port-to-alias outputs. config.features, "
                "config.indicators, and builtInIndicatorRegistry.defaultConfig are legacy v2 materialization only."
            ),
        },
        {
            "failure": "state_machine_bare_parameter",
            "prevention": "Use parameters.<name>; a bare config parameter is invalid.",
        },
        {
            "failure": "state_machine_bare_export_variable",
            "prevention": "Prefer machine.<machineId>.variables.<name>; bare export variables require a unique machine owner and no upstream/window/parameter/reserved-name collision.",
        },
        {
            "failure": "state_machine_pseudo_dsl",
            "prevention": "Use only the closed registry schema and registered expression/store operations.",
        },
        {
            "failure": "state_machine_quoted_scalar_assignment",
            "prevention": "In transition set assignments, emit boolean, numeric, and null constants as native JSON scalars; use strings only for actual expressions.",
        },
        {
            "failure": "state_machine_decimal_string_type_mismatch",
            "prevention": "Reference upstream Decimal-string fields directly as numeric operands and use JSON numeric constants; the runtime performs the registered numeric-boundary conversion.",
        },
        {
            "failure": "state_machine_specific_transition_shadowed",
            "prevention": "Higher numeric priority runs first; specific entry/exit transitions must outrank broader tracking or fallback transitions from the same state.",
        },
        {
            "failure": "state_machine_signal_duplicate_alias",
            "prevention": "Connect only the state-machine output to Signal Rule Engine when it needs upstream fields plus lifecycle exports; never duplicate the state machine's direct upstream feature edge.",
        },
        {
            "failure": "signal_side_specific_groups_mutually_block",
            "prevention": "Chain same-path lifecycle state machines and place long-only and short-only rules in one final featureSets group; never place parallel side-only groups under featureSetCombine.entry=all.",
        },
        {
            "failure": "signal_feature_ref_not_materialized",
            "prevention": "Every rule feature ref must exactly match a name declared and emitted by the matching upstream node; for ASOF joins it must be an exact config.outputFeatures value.",
        },
        {
            "failure": "asof_required_config_omitted",
            "prevention": "Copy the feature.asof_join registry constants exactly: version=feature_asof_join.v1, leftTime=end, rightTime=end, direction=backward, requireClosed=true, and non-empty partitionBy.",
        },
        {
            "failure": "asof_edge_alias_used_as_feature_namespace",
            "prevention": "Never use toInputAlias as a feature prefix. With prefixByTimeframe=true, use the actual context timeframe token plus prefixSeparator, such as 1d. or 1d__, and declare the exact names in outputFeatures.",
        },
        {
            "failure": "dte_misused_as_bar_timeframe",
            "prevention": "Use timeframe only for market-bar intervals such as 5m; DTE and expiry require option-domain fields.",
        },
        {
            "failure": "unsupported_option_strategy_faked_as_underlying_signal",
            "prevention": "Use the Strategy Intent's supported same-class market selection, omit unavailable option semantics from active execution, and disclose the limitation in summary.",
        },
        {
            "failure": "optional_capability_rejected_as_whole_workflow",
            "prevention": "Follow semantic_binding_plan.json: OMITTED auxiliary guardrails do not block, while indispensable identity gaps are rejected before Workflow prompting.",
        },
        {
            "failure": "resolved_binding_contradicts_materialization_contract",
            "prevention": "Return workflow_binding_materialization_inconsistent with one bounded diagnostic; never repeat the same reason for every downstream reference.",
        },
        {
            "failure": "ohlcv_indicator_misclassified_as_unsupported",
            "prevention": "Treat every causal OHLCV-derived indicator as supported and implement it through a registered declarative or coded feature path.",
        },
        {
            "failure": "graph_cannot_emit_orders",
            "prevention": "End at execution.trade_signal_batch with the registry-supported decision edge.",
        },
        {
            "failure": "edge_path_or_alias_mismatch",
            "prevention": "Use nodeRegistry input/output contracts, fromPath, toInputKey, and stable aliases.",
        },
        {
            "failure": "spec_id_rewritten_or_used_as_behavior",
            "prevention": "Preserve server-owned IDs and derive runtime behavior only from semantic fields.",
        },
        {
            "failure": "order_simulation_exit_semantics_mixed",
            "prevention": "Keep task execution models and simulation validation in the execution/research policy; keep only Risk/EE strategy semantics in the Workflow.",
        },
        {
            "failure": "market_regime_lossy_v3_migration",
            "prevention": "Apply the specialized marketRegime contract, preserve user rules, and map every aliased feature input.",
        },
    ]
