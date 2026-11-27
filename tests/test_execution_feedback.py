"""Applied entries, immutable causal batches and fail-closed graph admission."""
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
import copy

import pytest

from ati_shared_sdk.common.execution_feedback import (
    EXECUTION_FEEDBACK_CAPABILITY,
    ExecutionFeedbackLedger,
    ExecutionFeedbackScope,
    execution_feedback_dependent_node_ids,
    ExecutionFeedbackReferenceError,
    execution_feedback_ref_from_signal,
    execution_feedback_workflow_hash,
    has_execution_feedback,
    validate_execution_feedback_ref,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.signal_feature_contract import declared_feature_output_fields
from ati_shared_sdk.common.workflow_runtime.row_merge import compile_row_merge_config, merge_row_aligned_features

ORIGIN = datetime(2026, 10, 19, 14, 30, tzinfo=UTC)


def scope(**overrides):
    return ExecutionFeedbackScope(**{
        "runtime_mode": "backtest", "run_id": "research-run-a", "workflow_hash": "workflow-a",
        "symbol": "QQQ", "timeframe": "5m", "source_identity": "frozen-origin-a", **overrides,
    })


def ledger(**kwargs):
    return ExecutionFeedbackLedger(scope(), **kwargs)


def fill(store, order="order-1", ref="producer:QQQ:2026-10-19T14:00Z:feature-1", **kwargs):
    return store.record_applied_entry(order, ref, kwargs.pop("quantity", 1.0), kwargs.pop("timestamp", ORIGIN), **kwargs)


def workflow(*, mode="stateful_bar"):
    return StrategyStudioWorkflowDefinition.model_validate({
        "workflowId": "feedback-test", "name": "Feedback Test",
        "executionProfile": {"mode": "backtest", "symbol": "QQQ", "timeframe": "5m"},
        "workflowConfig": {"stateful": True, "evaluationMode": mode},
        "nodes": [{"nodeId": "feedback", "type": "source.execution_feedback", "title": "Feedback",
                   "config": {"version": "execution_feedback.v1"}}],
        "edges": [], "outputNodeId": "feedback",
    })


def workflow_store(graph):
    return ExecutionFeedbackLedger(scope(workflow_hash=execution_feedback_workflow_hash(graph)))


def workflow_with_entry_ref(operand, *, feedback=True, enabled=True):
    document = workflow().model_dump(mode="json", by_alias=True)
    if not feedback:
        document["nodes"] = []
    document["nodes"].append({"nodeId": "entry", "type": "decision.signal_rule_engine",
        "title": "Entry", "enabled": enabled,
        "config": {"signalTemplate": {"metadata": {} if operand is None else {"executionFeedbackRef": operand}}}})
    return StrategyStudioWorkflowDefinition.model_validate(document)


@pytest.mark.parametrize("operand", [None, "untyped", {}, {"type": "constant", "value": None},
    {"type": "constant", "value": 123}, {"type": "constant", "value": ""},
    {"type": "constant", "value": " padded"}, {"type": "constant", "value": "a\nb"},
    {"type": "constant", "value": "a" * 513}, {"type": "feature", "ref": ""},
    {"type": "parameter"}, {"type": "unknown"}])
def test_feedback_rejects_missing_or_invalid_entry_ref_at_admission(operand):
    graph = workflow_with_entry_ref(operand)
    before = graph.model_dump()
    issues = StrategyStudioWorkflowEngine().validate(graph)
    ref_issues = [i for i in issues if i.code == "execution_feedback_ref_invalid"]
    assert len(ref_issues) == 1
    assert ref_issues[0].path == "nodes[1].config.signalTemplate.metadata.executionFeedbackRef"
    assert "new validated workflow revision" in ref_issues[0].message
    assert graph.model_dump() == before


@pytest.mark.parametrize("operand", [{"type": "constant", "value": "zone|QQQ|timestamp"},
    {"type": "feature", "ref": "feature.timestamp"}, {"type": "parameter", "ref": "entryRef"},
    {"type": "bar", "field": "timestamp"}])
def test_feedback_admission_preserves_typed_dynamic_and_valid_static_refs(operand):
    assert not StrategyStudioWorkflowEngine()._execution_feedback_validation_issues(workflow_with_entry_ref(operand))


def test_entry_ref_requirement_does_not_apply_without_feedback_or_to_disabled_producer():
    engine = StrategyStudioWorkflowEngine()
    assert not engine._execution_feedback_validation_issues(workflow_with_entry_ref(None, feedback=False))
    assert not engine._execution_feedback_validation_issues(workflow_with_entry_ref(None, enabled=False))


@pytest.mark.asyncio
async def test_trusted_replay_cannot_bypass_entry_ref_admission():
    run = await StrategyStudioWorkflowEngine().run(workflow_with_entry_ref(None),
        validate_workflow=False, trusted_internal_replay=True)
    assert run.status == "failed"
    assert any(i.code == "execution_feedback_ref_invalid" for i in run.validation_issues)


def test_fill_is_hidden_on_observation_bar_and_appears_once_next_bar():
    store = ledger()
    original = store.begin_bar(0, ORIGIN)
    assert original.entry_fill_refs == ()
    assert fill(store)
    assert store.begin_bar(0, ORIGIN) is original
    assert original.entry_fill_refs == ()
    store.commit_bar(0)
    snapshot = store.begin_bar(1, ORIGIN + timedelta(minutes=5))
    assert snapshot.entry_fill_refs == ("producer:QQQ:2026-10-19T14:00Z:feature-1",)
    receipt = snapshot.receipts[0]
    assert (receipt.observed_bar_index, receipt.visible_from_bar_index) == (0, 1)
    assert snapshot.entry_fill_sequence == 1
    store.commit_bar(1)
    empty = store.begin_bar(2, ORIGIN + timedelta(minutes=10))
    assert empty.entry_fill_refs == ()
    assert empty.entry_fill_sequence == 1


def test_partial_duplicate_and_cancel_after_partial_never_erase_or_double_count():
    store = ledger()
    store.begin_bar(0, ORIGIN)
    assert fill(store, quantity=0.25, event_id="execution-1")
    assert not fill(store, quantity=0.25, event_id="execution-1")
    assert not fill(store, quantity=0.75, event_id="execution-2")
    # Cancelling unfilled remainder has no journal deletion API; exit is ignored.
    assert not fill(store, ref="exit-ref", quantity=1, entry=False)
    store.commit_bar(0)
    snapshot = store.begin_bar(1, ORIGIN + timedelta(minutes=5))
    assert len(snapshot.receipts) == 1
    assert snapshot.receipts[0].quantity == 0.25
    store.commit_bar(1)
    store.begin_bar(2, ORIGIN + timedelta(minutes=10))
    assert not fill(store)


def test_multiple_fills_are_all_in_batch_and_shared_ref_is_side_independent():
    store = ledger()
    store.begin_bar(0, ORIGIN)
    assert fill(store, "a", "same-feature", side="long")
    assert fill(store, "b", "same-feature", side="short")
    assert fill(store, "c", "old-slot-feature")
    store.commit_bar(0)
    snapshot = store.begin_bar(1, ORIGIN + timedelta(minutes=5))
    assert snapshot.entry_fill_refs == ("same-feature", "old-slot-feature")
    assert "replacement-slot-feature" not in snapshot.entry_fill_refs
    assert snapshot.entry_fill_sequence == 3
    assert len(snapshot.receipts) == 3


@pytest.mark.parametrize("quantity", [0, -1])
def test_unfilled_attempts_do_not_count(quantity):
    store = ledger()
    store.begin_bar(0, ORIGIN)
    assert not fill(store, quantity=quantity)
    store.commit_bar(0)
    assert store.begin_bar(1, ORIGIN + timedelta(minutes=5)).entry_fill_refs == ()


@pytest.mark.parametrize("quantity", [True, float("nan"), float("inf"), "1"])
def test_malformed_quantities_fail_closed(quantity):
    store = ledger()
    store.begin_bar(0, ORIGIN)
    with pytest.raises(ValueError, match="quantity_invalid"):
        fill(store, quantity=quantity)


@pytest.mark.parametrize("value", [None, "", " ref", "ref ", "ref\n", "x" * 513, 42, {}, []])
def test_ref_is_a_bounded_immutable_string(value):
    with pytest.raises(ValueError, match="ref_invalid"):
        validate_execution_feedback_ref(value)
    with pytest.raises(ValueError, match="ref_invalid"):
        execution_feedback_ref_from_signal({"metadata": {"executionFeedbackRef": value}})


@pytest.mark.parametrize(("metadata", "reason"), [
    (None, "MISSING_SIGNAL_METADATA"),
    ({}, "MISSING_REFERENCE"),
    ({"executionFeedbackRef": 1}, "REFERENCE_NOT_STRING"),
    ({"executionFeedbackRef": ""}, "EMPTY_REFERENCE"),
    ({"executionFeedbackRef": "x" * 513}, "REFERENCE_TOO_LONG"),
    ({"executionFeedbackRef": "private\nvalue"}, "REFERENCE_HAS_CONTROL_CHARACTERS"),
    ({"executionFeedbackRef": " private-value"}, "REFERENCE_HAS_SURROUNDING_WHITESPACE"),
])
def test_ref_failure_captures_reason_and_producer_without_recording_value(metadata, reason):
    with pytest.raises(ExecutionFeedbackReferenceError) as error:
        execution_feedback_ref_from_signal({"metadata": metadata, "producerNodeId": "signals"})
    assert str(error.value) == "execution_feedback_ref_invalid"
    assert error.value.reason == reason
    assert error.value.producer_node_id == "signals"


def test_ref_helper_never_uses_slot_or_arbitrary_metadata_fallback():
    assert execution_feedback_ref_from_signal({"metadata": {"executionFeedbackRef": "stable-ref"}}) == "stable-ref"
    assert execution_feedback_ref_from_signal({}, required=False) is None
    with pytest.raises(ValueError, match="ref_invalid"):
        execution_feedback_ref_from_signal({"executionFeedbackRef": "top-level", "metadata": {"slot": 1}})


@pytest.mark.parametrize("change", [
    {"execution_feedback_ref": "different"}, {"symbol": "SPY"}, {"side": "short"}, {"entry_intent_id": "other"},
])
def test_order_binding_conflicts_fail_closed(change):
    store = ledger()
    store.begin_bar(0, ORIGIN)
    fill(store)
    values = {"order_id": "order-1", "execution_feedback_ref": "producer:QQQ:2026-10-19T14:00Z:feature-1",
              "quantity": 1, "timestamp": ORIGIN, **change}
    with pytest.raises(ValueError, match="(binding_conflict|scope_mismatch)"):
        store.record_applied_entry(**values)


def test_event_cannot_be_rebound_to_different_order_or_quantity():
    store = ledger()
    store.begin_bar(0, ORIGIN)
    fill(store, event_id="e")
    with pytest.raises(ValueError, match="event_conflict"):
        fill(store, "other", event_id="e")
    with pytest.raises(ValueError, match="event_conflict"):
        fill(store, quantity=2, event_id="e")


@pytest.mark.parametrize("change", [
    {"run_id": "other"}, {"workflow_hash": "other"}, {"source_identity": "other"},
    {"timeframe": "1m"}, {"runtime_mode": "simulation"}, {"symbol": "SPY"},
])
def test_receipt_scope_cannot_cross_execution_identity(change):
    store = ledger()
    store.begin_bar(0, ORIGIN)
    with pytest.raises(ValueError, match="scope_mismatch"):
        fill(store, scope=scope(**change))


def test_failure_keeps_same_snapshot_and_pending_current_bar_fills():
    store = ledger()
    store.begin_bar(0, ORIGIN)
    fill(store, "first", "first")
    store.commit_bar(0)
    snapshot = store.begin_bar(1, ORIGIN + timedelta(minutes=5))
    fill(store, "second", "second", timestamp=ORIGIN + timedelta(minutes=5))
    # Simulated evaluation failure after recording but before feature commit.
    with pytest.raises(ValueError, match="uncommitted_bar"):
        store.begin_bar(2, ORIGIN + timedelta(minutes=10))
    assert store.begin_bar(1, ORIGIN + timedelta(minutes=5)) is snapshot
    assert snapshot.entry_fill_refs == ("first",)
    store.commit_bar(1)
    assert store.begin_bar(2, ORIGIN + timedelta(minutes=10)).entry_fill_refs == ("second",)


def test_snapshot_is_immutable_and_projection_does_not_mutate_it():
    store = ledger()
    store.begin_bar(0, ORIGIN)
    fill(store)
    store.commit_bar(0)
    snapshot = store.begin_bar(1, ORIGIN + timedelta(minutes=5))
    with pytest.raises(FrozenInstanceError):
        snapshot.timestamp = "different"
    payload = snapshot.to_feature_set()
    payload["data"]["latest"]["entryFillRefs"].clear()
    assert len(snapshot.to_feature_set()["data"]["latest"]["entryFillRefs"]) == 1
    with pytest.raises(ValueError, match="receipt_invalid"):
        replace(snapshot, receipts=(replace(snapshot.receipts[0], quantity=0),))


def test_bar_clock_and_commit_boundaries_are_strict():
    store = ledger()
    with pytest.raises(ValueError, match="bar_not_started"):
        fill(store)
    with pytest.raises(ValueError, match="timestamp_invalid"):
        store.begin_bar(0, datetime(2026, 10, 19))
    store.begin_bar(0, ORIGIN)
    with pytest.raises(ValueError, match="commit_boundary_invalid"):
        store.commit_bar(True)
    store.commit_bar(0)
    with pytest.raises(ValueError, match="nonconsecutive_bar"):
        store.begin_bar(2, ORIGIN + timedelta(minutes=10))
    with pytest.raises(ValueError, match="clock_not_increasing"):
        store.begin_bar(1, ORIGIN)


def test_bar_close_and_late_observation_use_explicit_boundary():
    store = ledger()
    store.begin_bar(0, ORIGIN)
    fill(store, "close", "close", timestamp=ORIGIN + timedelta(minutes=5))
    store.commit_bar(0)
    snapshot = store.begin_bar(1, ORIGIN + timedelta(minutes=5))
    assert snapshot.entry_fill_refs == ("close",)
    # A historical fill reported during B1 cannot appear in its already-fixed row.
    fill(store, "late", "late", timestamp=ORIGIN, observed_at=ORIGIN + timedelta(minutes=5))
    assert snapshot.entry_fill_refs == ("close",)
    store.commit_bar(1)
    assert store.begin_bar(2, ORIGIN + timedelta(minutes=10)).entry_fill_refs == ("late",)


def test_projection_is_bounded_batch_not_historical_accumulation():
    store = ledger(max_pending_receipts=2)
    store.begin_bar(0, ORIGIN)
    fill(store, "a", "a")
    fill(store, "b", "b")
    with pytest.raises(ValueError, match="pending_capacity_exceeded"):
        fill(store, "c", "c")
    store.commit_bar(0)
    assert len(store.begin_bar(1, ORIGIN + timedelta(minutes=5)).receipts) == 2
    store.commit_bar(1)
    store.begin_bar(2, ORIGIN + timedelta(minutes=10))
    assert fill(store, "c", "c")
    store.commit_bar(2)
    snapshot = store.begin_bar(3, ORIGIN + timedelta(minutes=15))
    assert snapshot.entry_fill_refs == ("c",)
    assert snapshot.entry_fill_sequence == 3


def test_in_memory_session_copy_retains_pending_and_dedupe_while_flat():
    original = ledger()
    original.begin_bar(0, ORIGIN)
    fill(original)
    original.commit_bar(0)
    continued = copy.deepcopy(original)  # This is not a serialized economic resume.
    for store in (original, continued):
        snapshot = store.begin_bar(1, ORIGIN + timedelta(minutes=5))
        assert snapshot.entry_fill_sequence == 1
        assert not fill(store)
        store.commit_bar(1)
    assert original.begin_bar(2, ORIGIN + timedelta(minutes=10)) == continued.begin_bar(2, ORIGIN + timedelta(minutes=10))


@pytest.mark.asyncio
async def test_source_requires_verified_snapshot_and_exact_primary_clock():
    graph = workflow()
    engine = StrategyStudioWorkflowEngine()
    store = workflow_store(graph)
    snapshot = store.begin_bar(0, ORIGIN)
    inputs = {"executionFeedbackSnapshot": snapshot, "bar": {"symbol": "QQQ", "timestamp": ORIGIN}}
    run = await engine.run(graph, inputs=inputs)
    assert run.status == "completed", run.error
    assert run.output["data"]["latest"]["entryFillRefs"] == []
    assert run.output["data"]["latest"]["entryFillSequence"] == 0
    for provider in (None, {}, snapshot.to_feature_set()):
        run = await engine.run(graph, inputs={**inputs, "executionFeedbackSnapshot": provider})
        assert run.status == "failed"
        assert "provider_unavailable" in run.error
    for bad_bar in ({}, {"timestamp": ORIGIN + timedelta(minutes=5)}, {"symbol": "SPY", "timestamp": ORIGIN}):
        run = await engine.run(graph, inputs={**inputs, "bar": bad_bar})
        assert run.status == "failed"
        assert "primary_" in run.error


@pytest.mark.asyncio
async def test_source_scope_cannot_be_forged_with_public_variables():
    graph = workflow()
    store = ledger()
    snapshot = store.begin_bar(0, ORIGIN)
    run = await StrategyStudioWorkflowEngine().run(graph,
        inputs={"executionFeedbackSnapshot": snapshot, "bar": {"timestamp": ORIGIN}},
        variables={"__executionFeedbackWorkflowHash__": snapshot.scope.workflow_hash})
    assert run.status == "failed"
    assert "workflow_scope_mismatch" in run.error


@pytest.mark.asyncio
async def test_trusted_native_provider_does_not_rehash_large_graph_each_bar(monkeypatch):
    graph = workflow()
    store = workflow_store(graph)
    snapshot = store.begin_bar(0, ORIGIN)
    def fail_hash(*args):
        raise AssertionError("native replay must use its admission-time workflow hash")
    monkeypatch.setattr("ati_shared_sdk.common.workflow_runtime.workflow_engine.execution_feedback_workflow_hash", fail_hash)
    run = await StrategyStudioWorkflowEngine().run(graph,
        inputs={"executionFeedbackSnapshot": snapshot, "bar": {"timestamp": ORIGIN}},
        variables={"__executionFeedbackWorkflowHash__": snapshot.scope.workflow_hash},
        trusted_internal_replay=True, validate_workflow=False)
    assert run.status == "completed", run.error


@pytest.mark.asyncio
async def test_missing_provider_never_uses_inline_config_or_position_fallback():
    graph = workflow()
    graph.nodes[0].config["feedback"] = {"entryFillRefs": ["fake"]}
    run = await StrategyStudioWorkflowEngine().run(graph,
        inputs={"feedback": {"entryFillRefs": ["fake"]}, "positionContext": {"quantity": 1}},
        validate_workflow=False)
    assert run.status == "failed"
    assert any(i.code == "execution_feedback_config_invalid" for i in run.validation_issues)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "vectorized"])
async def test_stateful_only_even_with_validation_disabled(mode):
    graph = workflow(mode=mode)
    run = await StrategyStudioWorkflowEngine().run(graph, validate_workflow=False)
    assert run.status == "failed"
    assert any(i.code == "execution_feedback_stateful_runtime_required" for i in run.validation_issues)


@pytest.mark.asyncio
async def test_feedback_precomputed_outputs_are_rejected_even_when_trusted():
    graph = workflow()
    run = await StrategyStudioWorkflowEngine().run(graph, validate_workflow=False,
        trusted_internal_replay=True, precomputed_node_outputs={"feedback": {"type": "feature_set"}})
    assert run.status == "failed"
    assert any(i.code == "execution_feedback_precompute_unsupported" for i in run.validation_issues)


def test_cached_or_conditional_consumers_fail_before_execution():
    graph = workflow()
    graph.nodes[0].config["useCache"] = True
    assert any(i.code == "execution_feedback_cache_unsupported" for i in StrategyStudioWorkflowEngine().validate(graph))
    graph = workflow()
    other = graph.nodes[0].model_copy(deep=True)
    other.node_id, other.type, other.config = "consumer", "feature.state_machine", {}
    graph.nodes.append(other)
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowEdge
    graph.edges.append(StrategyStudioWorkflowEdge.model_validate({
        "edgeId": "e", "fromNodeId": "feedback", "toNodeId": "consumer", "toInputKey": "features",
        "when": {"path": "$.data.ready", "operator": "equals", "value": True},
    }))
    assert execution_feedback_dependent_node_ids(graph) == {"feedback", "consumer"}
    assert any(i.code == "execution_feedback_conditional_consumer_unsupported" for i in StrategyStudioWorkflowEngine().validate(graph))


def test_output_contract_static_fields_and_exact_row_merge():
    graph = workflow()
    assert {"entryFillRefs", "entryFillSequence"} <= declared_feature_output_fields(graph, "feedback")
    store = workflow_store(graph)
    feedback = store.begin_bar(0, ORIGIN).to_feature_set()["data"]["featureRows"]
    market = [{"symbol": "QQQ", "timestamp": ORIGIN.isoformat(), "close": 10}]
    plan = compile_row_merge_config({"version": "row_merge.v1", "primaryInputAlias": "market", "inputs": [
        {"inputAlias": "market", "select": [{"field": "close"}]},
        {"inputAlias": "feedback", "select": [{"field": "entryFillRefs"}, {"field": "entryFillSequence"}]},
    ]})
    merged = merge_row_aligned_features({"market": market, "feedback": feedback}, plan=plan)
    assert merged[0]["entryFillRefs"] == []
    feedback[0]["timestamp"] = (ORIGIN + timedelta(minutes=5)).isoformat()
    with pytest.raises(ValueError, match="keys differ"):
        merge_row_aligned_features({"market": market, "feedback": feedback}, plan=plan)


def test_unsupported_target_detector_includes_disabled_package_graph():
    graph = workflow().model_dump(mode="json", by_alias=True)
    graph["nodes"][0]["enabled"] = False
    assert has_execution_feedback({"manifest": {"signalGraph": graph}})
    assert has_execution_feedback({"normalizedSpec": {"stageGraphSpec": graph}})
    assert not has_execution_feedback({"metadata": {"nodes": graph["nodes"]}})
    assert EXECUTION_FEEDBACK_CAPABILITY == "source.execution_feedback@execution_feedback.v1"


def test_prepared_report_admission_rejects_feedback_before_compile():
    from ati_shared_sdk.common.historical_runtime.prepared import capability, run_prepared
    assert capability(workflow(), {})["reason"] == "execution_feedback_runtime_unsupported:prepared_report"
    with pytest.raises(ValueError, match="execution_feedback_runtime_unsupported:prepared_report"):
        run_prepared(workflow=workflow(), execution={}, instrument={}, bars=[], warmup_bars=[], session={}, selected_at=None, expected_manifest={})


def test_runtime_plan_registers_and_enforces_feedback_capability():
    from ati_shared_sdk.common.runtime_plan import compile_strategy_runtime_plan, RuntimePlanCompilationError
    spec = {"metadata": {"workflowId": "feedback", "name": "Feedback"},
            "stageGraphSpec": {"nodes": [{"nodeId": "feedback", "type": "source.execution_feedback", "title": "Feedback", "config": {"version": "execution_feedback.v1"}}], "edges": [], "outputNodeId": "feedback"}}
    result = compile_strategy_runtime_plan(spec)
    assert EXECUTION_FEEDBACK_CAPABILITY in result.capability_requirements
    assert {"entryFillRefs", "entryFillSequence"} <= result.feature_catalog
    with pytest.raises(RuntimePlanCompilationError, match="capabilities are missing"):
        compile_strategy_runtime_plan(spec, capabilities=[])
    assert compile_strategy_runtime_plan(spec, capabilities=[EXECUTION_FEEDBACK_CAPABILITY])


@pytest.mark.asyncio
async def test_disabled_source_and_partial_evaluation_fail_closed():
    graph = workflow()
    graph.nodes[0].enabled = False
    run = await StrategyStudioWorkflowEngine().run(graph, validate_workflow=False)
    assert any(i.code == "execution_feedback_skipped_consumer_unsupported" for i in run.validation_issues)
    graph = workflow()
    run = await StrategyStudioWorkflowEngine().run(graph, validate_workflow=False,
                                                   stop_before_node_types=frozenset({"source.execution_feedback"}))
    assert any(i.code == "execution_feedback_partial_evaluation_unsupported" for i in run.validation_issues)


@pytest.mark.asyncio
async def test_market_geometry_warmup_excludes_feedback_usage_machine():
    from ati_shared_sdk.common.historical_runtime.stateful_warmup import prime_state_machine_features
    config = {
        "version": "feature_state_machine.v1", "partitionBy": ["symbol"], "orderBy": "timestamp",
        "evaluation": {"trigger": "bar_close", "transitionPolicy": "first_match", "assignments": "simultaneous", "nullConditionPolicy": "false"},
        "machines": [{"id": "count", "initialState": "TRACK", "variables": {"n": {"type": "number", "initial": 0}},
                      "transitions": [{"id": "tick", "from": "*", "to": "TRACK", "when": "true", "set": {"n": "n+1"}}]}],
        "exports": {"count": "machine.count.variables.n"},
    }
    raw = workflow().model_dump(by_alias=True)
    raw["nodes"] += [
        {"nodeId": "market", "type": "feature.indicator_pack", "title": "Market"},
        {"nodeId": "geometry", "type": "feature.state_machine", "title": "Geometry", "config": config},
        {"nodeId": "usage", "type": "feature.state_machine", "title": "Usage", "config": config},
    ]
    raw["edges"] = [
        {"fromNodeId": "market", "toNodeId": "geometry", "toInputKey": "features", "fromPath": "$"},
        {"fromNodeId": "feedback", "toNodeId": "usage", "toInputKey": "features", "fromPath": "$"},
    ]
    graph = StrategyStudioWorkflowDefinition.model_validate(raw)
    rows = [{"symbol": "QQQ", "timestamp": ORIGIN.isoformat(), "timeframe": "5m", "open": 10, "high": 11, "low": 9, "close": 10, "volume": 1}]
    engine = StrategyStudioWorkflowEngine()
    async def forbidden(*args):
        raise AssertionError("Warmup must not read an execution source")
    engine._executors["source.execution_feedback"] = forbidden
    state = await prime_state_machine_features(engine, graph,
        precomputed_node_outputs={"market": {"data": {"featureRows": rows, "latest": rows[-1]}}},
        before=ORIGIN + timedelta(minutes=5))
    assert state.previous_rows["geometry"]["count"] == 1
    assert state.unprimed_nodes == ["usage"]



def test_default_observed_time_compares_datetimes_not_iso_text():
    store = ledger()
    store.begin_bar(0, ORIGIN)
    actual_fill = ORIGIN + timedelta(microseconds=1)
    fill(store, timestamp=actual_fill)
    store.commit_bar(0)
    receipt = store.begin_bar(1, ORIGIN + timedelta(minutes=5)).receipts[0]
    assert receipt.observed_at == actual_fill.isoformat()


@pytest.mark.parametrize("which", ["timestamp", "observed_at"])
def test_future_fill_or_observation_cannot_enter_a_visible_snapshot(which):
    store = ledger()
    store.begin_bar(0, ORIGIN)
    fill(store, **{which: ORIGIN + timedelta(minutes=6)})
    store.commit_bar(0)
    with pytest.raises(ValueError, match="receipt_clock_invalid"):
        store.begin_bar(1, ORIGIN + timedelta(minutes=5))
    # Repeated failed observation does not acknowledge/remove a pending receipt.
    with pytest.raises(ValueError, match="receipt_clock_invalid"):
        store.begin_bar(1, ORIGIN + timedelta(minutes=5))


def test_forged_typed_snapshot_cannot_claim_future_receipt():
    store = ledger()
    store.begin_bar(0, ORIGIN)
    fill(store)
    store.commit_bar(0)
    snapshot = store.begin_bar(1, ORIGIN + timedelta(minutes=5))
    receipt = replace(snapshot.receipts[0], timestamp=(ORIGIN + timedelta(minutes=6)).isoformat())
    with pytest.raises(ValueError, match="receipt_clock_invalid"):
        replace(snapshot, receipts=(receipt,))

