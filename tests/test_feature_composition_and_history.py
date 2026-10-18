import asyncio
from itertools import product
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.history_requirements import (
    HistoryCoveragePlanner,
    HistoryRequirement,
    SessionTimeHistoryWindow,
)
from ati_shared_sdk.common.strategy_semantics.volume_profile import VOLUME_PROFILE_OUTPUTS
from ati_shared_sdk.common.workflow_runtime.row_merge import (
    RowMergeError,
    compile_row_merge_config,
    merge_row_aligned_features,
)
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def _frame(rows):
    return {
        "type": "feature_set",
        "data": {"featureRows": rows, "latest": rows[-1], "rows": len(rows)},
    }


def _merge_config():
    return {
        "version": "row_merge.v1",
        "primaryInputAlias": "profile",
        "joinKeys": ["symbol", "timestamp"],
        "inputs": [
            {
                "inputAlias": "profile",
                "select": [
                    {"field": "poc"},
                    {"field": "vah"},
                    {"field": "val"},
                ],
            },
            {
                "inputAlias": "indicators",
                "select": [
                    {"field": "atr14"},
                    {"field": "close"},
                ],
            },
        ],
        "collisionPolicy": "error",
        "missingRowPolicy": "error",
    }


def _state_machine_merge_config():
    config = _merge_config()
    indicator_projection = config["inputs"][1]["select"]
    indicator_projection[:0] = [
        {"field": "timeframe"},
        {"field": "open"},
        {"field": "high"},
        {"field": "low"},
        {"field": "volume"},
    ]
    return config


def test_row_merge_is_strict_and_deterministic() -> None:
    profile = [
        {"symbol": "MNQ", "timestamp": f"2026-08-27T14:0{i}:00Z", "poc": 100 + i, "vah": 102 + i, "val": 98 + i}
        for i in range(2)
    ]
    indicators = [
        {"symbol": "MNQ", "timestamp": f"2026-08-27T14:0{i}:00Z", "atr14": 2.0, "close": 101 + i}
        for i in range(2)
    ]
    plan = compile_row_merge_config(_merge_config())

    merged = merge_row_aligned_features({"profile": profile, "indicators": indicators}, plan=plan)

    assert merged == [
        {"symbol": "MNQ", "timestamp": "2026-08-27T14:00:00Z", "poc": 100, "vah": 102, "val": 98, "atr14": 2.0, "close": 101},
        {"symbol": "MNQ", "timestamp": "2026-08-27T14:01:00Z", "poc": 101, "vah": 103, "val": 99, "atr14": 2.0, "close": 102},
    ]

    indicators[1]["timestamp"] = "2026-08-27T14:02:00Z"
    try:
        merge_row_aligned_features({"profile": profile, "indicators": indicators}, plan=plan)
    except RowMergeError as exc:
        assert exc.code == "row_merge_join_key_mismatch"
    else:
        raise AssertionError("timestamp mismatch must fail closed")


def test_row_merge_canonicalizes_equivalent_string_and_datetime_join_keys() -> None:
    timestamp = datetime(2026, 6, 29, 13, 35, tzinfo=UTC)
    profile = [
        {
            "symbol": "MNQ",
            "timestamp": timestamp.isoformat(),
            "poc": 100.0,
            "vah": 102.0,
            "val": 98.0,
        }
    ]
    indicators = [
        {
            "symbol": "mnq",
            "timestamp": timestamp,
            "atr14": 2.0,
            "close": 101.0,
        }
    ]

    merged = merge_row_aligned_features(
        {"profile": profile, "indicators": indicators},
        plan=compile_row_merge_config(_merge_config()),
    )

    assert merged == [
        {
            "symbol": "MNQ",
            "timestamp": timestamp.isoformat(),
            "poc": 100.0,
            "vah": 102.0,
            "val": 98.0,
            "atr14": 2.0,
            "close": 101.0,
        }
    ]


def test_row_merge_and_computation_transform_run_through_generic_workflow_executors() -> None:
    rows = [
        {
            "symbol": "MNQ",
            "timestamp": f"2026-08-27T14:0{i}:00Z",
            "poc": 100.0 + i,
            "vah": 102.0 + i,
            "val": 98.0 + i,
            "atr14": 2.0,
            "close": 99.0 + i,
        }
        for i in range(4)
    ]
    engine = StrategyStudioWorkflowEngine()
    merge_run = asyncio.run(
        engine.debug_node(
            node_type="feature.row_merge",
            config=_merge_config(),
            resolved_inputs={
                "featuresByAlias": {
                    "profile": _frame([{key: row[key] for key in ("symbol", "timestamp", "poc", "vah", "val")} for row in rows]),
                    "indicators": _frame([{key: row[key] for key in ("symbol", "timestamp", "atr14", "close")} for row in rows]),
                }
            },
        )
    )
    assert merge_run.status == "completed", merge_run.error

    transform_run = asyncio.run(
        engine.debug_node(
            node_type="feature.computation_transform",
            config={
                "version": "computation_transform.v1",
                "computations": [
                    {
                        "id": "value_width_normalized",
                        "kind": "formula",
                        "implementation": {"name": "feature_formula", "version": "2.0.0"},
                        "inputs": {
                            "vah": {"type": "series", "ref": "source.vah"},
                            "val": {"type": "series", "ref": "source.val"},
                            "atr": {"type": "series", "ref": "source.atr14"},
                        },
                        "parameters": {
                            "expression": "(input.vah - input.val) / input.atr",
                            "language": "feature_formula.v2",
                        },
                        "condition": {"type": "always"},
                        "outputs": {"value": "valueWidthNormalized"},
                    },
                    {
                        "id": "value_acceptance_ratio",
                        "kind": "indicator",
                        "implementation": {"name": "rolling_in_range_ratio", "version": "1.0.0"},
                        "inputs": {
                            "source": {"type": "series", "ref": "source.close"},
                            "lowerBound": {"type": "series", "ref": "source.val"},
                            "upperBound": {"type": "series", "ref": "source.vah"},
                        },
                        "parameters": {
                            "window": {"type": "rolling_bars", "bars": 3},
                            "minimumPeriods": 2,
                            "includeCurrent": True,
                            "boundsMode": "current_bounds",
                            "lowerInclusive": True,
                            "upperInclusive": True,
                        },
                        "condition": {"type": "always"},
                        "outputs": {
                            "ratio": "valueAcceptanceRatio",
                            "matchCount": "valueAcceptanceMatchCount",
                            "sampleCount": "valueAcceptanceSampleCount",
                        },
                    },
                ],
            },
            resolved_inputs={"features": merge_run.output},
        )
    )
    assert transform_run.status == "completed", transform_run.error
    transformed = transform_run.output["data"]["featureRows"]
    assert transformed[-1]["valueWidthNormalized"] == 2.0
    assert transformed[-1]["valueAcceptanceRatio"] == 2 / 3
    assert transformed[-1]["poc"] == rows[-1]["poc"]
    assert transform_run.output["meta"]["computationPlan"]["requiredHistory"]["barWarmup"] == 3


def _run_in_range_ratio(
    source: list[float | None],
    lower: list[float | None],
    upper: list[float | None],
    **parameters: object,
) -> list[dict[str, object]]:
    rows = [
        {
            "symbol": "MNQ",
            "timestamp": f"2026-08-27T14:0{index}:00Z",
            "source": value,
            "lower": lower[index],
            "upper": upper[index],
        }
        for index, value in enumerate(source)
    ]
    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.computation_transform",
            config={
                "version": "computation_transform.v1",
                "computations": [
                    {
                        "id": "ratio",
                        "kind": "indicator",
                        "implementation": {"name": "rolling_in_range_ratio", "version": "1.0.0"},
                        "inputs": {
                            "source": {"type": "series", "ref": "source.source"},
                            "lowerBound": {"type": "series", "ref": "source.lower"},
                            "upperBound": {"type": "series", "ref": "source.upper"},
                        },
                        "parameters": {
                            "window": {"type": "rolling_bars", "bars": parameters.get("bars", 3)},
                            "minimumPeriods": parameters.get("minimum_periods", 3),
                            "includeCurrent": parameters.get("include_current", True),
                            "boundsMode": parameters.get("bounds_mode", "current_bounds"),
                            "lowerInclusive": parameters.get("lower_inclusive", True),
                            "upperInclusive": parameters.get("upper_inclusive", True),
                        },
                        "condition": {"type": "always"},
                        "outputs": {
                            "ratio": "ratio",
                            "matchCount": "matches",
                            "sampleCount": "samples",
                        },
                    }
                ],
            },
            resolved_inputs={"features": _frame(rows)},
        )
    )
    assert run.status == "completed", run.error
    return run.output["data"]["featureRows"]


def test_rolling_in_range_ratio_distinguishes_current_and_row_aligned_bounds() -> None:
    current = _run_in_range_ratio(
        [1, 2, 3],
        [0, 2, 3],
        [1, 2, 3],
        bounds_mode="current_bounds",
    )
    aligned = _run_in_range_ratio(
        [1, 2, 3],
        [0, 2, 3],
        [1, 2, 3],
        bounds_mode="row_aligned_bounds",
    )

    assert (current[-1]["matches"], current[-1]["samples"], current[-1]["ratio"]) == (1, 3, 1 / 3)
    assert (aligned[-1]["matches"], aligned[-1]["samples"], aligned[-1]["ratio"]) == (3, 3, 1.0)


def test_rolling_in_range_ratio_honors_exclusive_bounds_nulls_minimum_and_include_current() -> None:
    exclusive = _run_in_range_ratio(
        [1, 2],
        [1, 1],
        [2, 2],
        bars=2,
        minimum_periods=2,
        lower_inclusive=False,
        upper_inclusive=False,
    )
    with_null = _run_in_range_ratio(
        [1, None, 2],
        [0, 0, 0],
        [3, 3, 3],
        bars=3,
        minimum_periods=3,
    )
    exclude_current = _run_in_range_ratio(
        [1, 2, 100],
        [0, 0, 0],
        [3, 3, 3],
        bars=2,
        minimum_periods=2,
        include_current=False,
    )

    assert (exclusive[-1]["matches"], exclusive[-1]["samples"], exclusive[-1]["ratio"]) == (0, 2, 0.0)
    assert (with_null[-1]["matches"], with_null[-1]["samples"], with_null[-1]["ratio"]) == (None, 2, None)
    assert (exclude_current[-1]["matches"], exclude_current[-1]["samples"], exclude_current[-1]["ratio"]) == (2, 2, 1.0)


def test_history_coverage_uses_real_prior_sessions_and_preserves_upstream_bar_warmup() -> None:
    requirement = HistoryRequirement(
        bar_warmup=2,
        calendar_windows=(
            SessionTimeHistoryWindow(
                sessions=3,
                session_timezone="America/New_York",
                bucket_minutes=5,
                include_current=False,
                minimum_comparable_sessions=3,
            ),
        ),
    )
    # Thursday, Friday, Monday and Tuesday at the same New York bucket. Weekend
    # elapsed time does not create fake comparable sessions.
    starts = [
        datetime(2026, 8, 27, 13, 25, tzinfo=UTC),
        datetime(2026, 8, 28, 13, 25, tzinfo=UTC),
        datetime(2026, 8, 31, 13, 25, tzinfo=UTC),
        datetime(2026, 9, 1, 13, 25, tzinfo=UTC),
    ]
    rows = []
    for session_start in starts:
        rows.extend(
            {"timestamp": (session_start + timedelta(minutes=5 * offset)).isoformat()}
            for offset in range(3)
        )
    planner = HistoryCoveragePlanner()

    ready = planner.evaluate(rows, requirement, evaluation_index=len(rows) - 1)
    not_ready = planner.evaluate(rows[:9], requirement, evaluation_index=8)

    assert ready.ready
    assert not not_ready.ready
    assert not_ready.gaps[0].requirement_type == "session_time"
    assert not_ready.gaps[0].missing == 1


def test_transform_validation_checks_exact_upstream_projection_and_output_collisions() -> None:
    missing_workflow = _composition_workflow()
    transform = next(node for node in missing_workflow.nodes if node.node_id == "transform")
    transform.config["computations"][0]["inputs"]["vah"]["ref"] = "source.notProjected"
    missing_issues = StrategyStudioWorkflowEngine().validate(missing_workflow)
    assert "capability_input_field_missing" in {item.code for item in missing_issues}

    collision_workflow = _composition_workflow()
    collision_transform = next(node for node in collision_workflow.nodes if node.node_id == "transform")
    collision_transform.config["computations"][0]["outputs"]["value"] = "poc"
    collision_issues = StrategyStudioWorkflowEngine().validate(collision_workflow)
    assert "computation_output_collision" in {item.code for item in collision_issues}


def test_validation_rejects_incomplete_row_merge_feature_frame_before_state_machine() -> None:
    workflow = _composition_workflow()
    merge = next(node for node in workflow.nodes if node.node_id == "merge")
    indicator_input = next(
        item for item in merge.config["inputs"] if item["inputAlias"] == "indicators"
    )
    indicator_input["select"] = [
        item for item in indicator_input["select"] if item["field"] != "timeframe"
    ]

    issues = StrategyStudioWorkflowEngine().validate(workflow)
    issue = next(
        item
        for item in issues
        if item.code == "row_merge_feature_frame_projection_incomplete"
    )

    assert issue.node_id == "merge"
    assert issue.path.endswith(".config.inputs")
    assert "State Machine `lifecycle`" in issue.message
    assert "timeframe" in issue.message
    assert issue.suggestion is not None
    assert "exact canonical name" in issue.suggestion


def test_complete_row_merge_feature_frame_is_accepted_before_state_machine() -> None:
    issues = StrategyStudioWorkflowEngine().validate(_composition_workflow())

    assert not any(
        item.code == "row_merge_feature_frame_projection_incomplete" for item in issues
    )


def test_row_merge_join_keys_are_fixed_and_output_metadata_describes_fields() -> None:
    invalid = _merge_config()
    invalid["joinKeys"] = ["timestamp"]
    with pytest.raises(RowMergeError, match="exactly") as error:
        compile_row_merge_config(invalid)
    assert error.value.code == "row_merge_join_keys_invalid"

    rows = [
        {"symbol": "MNQ", "timestamp": "2026-08-27T14:00:00Z", "poc": 100.0, "vah": 101.0, "val": 99.0, "atr14": 2.0, "close": 100.0},
        {"symbol": "MNQ", "timestamp": "2026-08-27T14:01:00Z", "poc": None, "vah": 102.0, "val": 100.0, "atr14": 2.0, "close": 101.0},
    ]
    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.row_merge",
            config=_merge_config(),
            resolved_inputs={
                "featuresByAlias": {
                    "profile": _frame([{key: row[key] for key in ("symbol", "timestamp", "poc", "vah", "val")} for row in rows]),
                    "indicators": _frame([{key: row[key] for key in ("symbol", "timestamp", "atr14", "close")} for row in rows]),
                }
            },
        )
    )
    assert run.status == "completed", run.error
    assert run.output["meta"]["fieldSchemas"]["poc"] == {
        "dataType": "number",
        "nullable": True,
    }
    assert run.output["meta"]["fieldOrigins"]["poc"] == {
        "inputAlias": "profile",
        "sourceField": "poc",
    }


def test_history_coverage_uses_exchange_local_bucket_across_dst() -> None:
    requirement = HistoryRequirement(
        calendar_windows=(
            SessionTimeHistoryWindow(
                sessions=3,
                session_timezone="America/New_York",
                bucket_minutes=5,
                include_current=False,
                minimum_comparable_sessions=3,
            ),
        )
    )
    rows = [
        {"timestamp": "2026-10-29T13:30:00Z"},
        {"timestamp": "2026-10-30T13:30:00Z"},
        # DST ended on Nov 1; 09:30 New York is now 14:30 UTC.
        {"timestamp": "2026-11-02T14:30:00Z"},
        {"timestamp": "2026-11-03T14:30:00Z"},
    ]

    report = HistoryCoveragePlanner().evaluate(rows, requirement, evaluation_index=3)

    assert report.ready


def test_conservative_start_places_bar_warmup_before_calendar_window() -> None:
    requirement = HistoryRequirement(
        bar_warmup=99,
        calendar_windows=(
            SessionTimeHistoryWindow(
                sessions=20,
                session_timezone="America/New_York",
                bucket_minutes=5,
                include_current=False,
                minimum_comparable_sessions=20,
            ),
        ),
    )
    end = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)

    calendar_only = HistoryCoveragePlanner.conservative_start(end, requirement)
    with_warmup = HistoryCoveragePlanner.conservative_start(
        end,
        requirement,
        bar_interval_seconds=300,
    )

    assert calendar_only == end - timedelta(days=60)
    assert with_warmup == calendar_only - timedelta(seconds=99 * 300 * 3)


def test_conservative_start_rejects_invalid_bar_interval() -> None:
    with pytest.raises(ValueError, match="bar_interval_seconds"):
        HistoryCoveragePlanner.conservative_start(
            datetime(2026, 9, 2, tzinfo=UTC),
            HistoryRequirement(bar_warmup=1),
            bar_interval_seconds=0,
        )


def test_history_requirement_rejects_unknown_contract_versions() -> None:
    with pytest.raises(ValueError, match="contractVersion"):
        HistoryRequirement.coerce(
            {
                "contractVersion": "history_requirement.v999",
                "barWarmup": 2,
                "calendarWindows": [],
            }
        )


def test_paper_inline_market_rows_cannot_bypass_session_history_readiness() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "inline-session-history",
            "name": "Inline session history",
            "executionProfile": {"mode": "paper", "symbol": "MNQ", "timeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
                },
                {
                    "nodeId": "quantile",
                    "type": "feature.indicator_pack",
                    "title": "Same-time quantile",
                    "config": {
                        "version": "indicator_pack.v3",
                        "computations": [
                            {
                                "id": "same_time",
                                "kind": "indicator",
                                "implementation": {"name": "session_time_quantile", "version": "1.0.0"},
                                "inputs": {
                                    "source": {"type": "series", "ref": "bar.close"},
                                    "timestamp": {"type": "series", "ref": "bar.timestamp"},
                                },
                                "parameters": {
                                    "window": {
                                        "type": "session_time",
                                        "sessions": 3,
                                        "sessionTimezone": "America/New_York",
                                        "bucketMinutes": 5,
                                    },
                                    "minimumPeriods": 3,
                                    "includeCurrent": False,
                                    "quantile": 0.95,
                                    "interpolation": "linear",
                                },
                                "condition": {"type": "always"},
                                "outputs": {"value": "sameTimeQuantile"},
                            }
                        ],
                    },
                },
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "quantile", "toInputKey": "bars", "fromPath": "$.data.bars"}
            ],
            "outputNodeId": "quantile",
        }
    )
    start = datetime(2026, 8, 27, 13, 30, tzinfo=UTC)
    rows = [
        {
            "symbol": "MNQ",
            "timeframe": "5m",
            "timestamp": (start + timedelta(minutes=5 * index)).isoformat(),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 1.0,
        }
        for index in range(50)
    ]

    run = asyncio.run(
        StrategyStudioWorkflowEngine().run(
            workflow,
            inputs={"bars": rows},
            variables={"runtimeMode": "paper"},
            emit_events=False,
        )
    )

    assert run.status == "failed"
    assert "history_coverage_insufficient" in str(run.error)


def _composition_workflow() -> StrategyStudioWorkflowDefinition:
    return StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "rvp-far-composition-parity",
            "name": "RVP FAR composition parity",
            "workflowConfig": {"runtimeMode": "research", "stateful": True},
            "executionProfile": {"mode": "research", "symbol": "MNQ", "timeframe": "1m"},
            "runtimeSpecs": {
                "riskSpec": {"enabled": True},
                "eeSpec": {"enabled": True},
            },
            "runtimeSemanticsSpec": {
                "schemaVersion": "runtime_semantics.v1",
                "statefulFeatureRuntime": {
                    "checkpointScope": "deployment_node_partition",
                    "outOfOrderPolicy": "fail",
                    "gapPolicy": "require_replay",
                    "versionMismatchPolicy": "require_replay",
                },
            },
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "MNQ 1m bars",
                    "config": {"symbol": "MNQ", "timeframe": "1m", "limit": 100},
                },
                {
                    "nodeId": "profile",
                    "type": "feature.volume_profile",
                    "title": "Profile",
                    "config": {
                        "version": "volume_profile.v1",
                        "distributionInputMode": "anchor_bars",
                        "priceBinning": {
                            "mode": "ticks",
                            "tickSizeDecimal": "0.25",
                            "ticksPerBin": 1,
                            "alignment": "instrument_tick_grid",
                            "levelPriceConvention": "bin_center",
                            "offGridPricePolicy": "error",
                        },
                        "window": {
                            "type": "rolling_bars",
                            "bars": 3,
                            "minimumPeriods": 2,
                            "includeCurrentAnchorBar": False,
                        },
                        "allocation": {
                            "mode": "close",
                            "coveragePolicy": "require_complete",
                            "minimumCoverageRatio": 1.0,
                            "volumeReconciliationTolerancePct": 0.0,
                        },
                        "valueArea": {
                            "enabled": True,
                            "percentage": 0.7,
                            "method": "contiguous_from_poc",
                            "pocTieBreak": "closest_to_weighted_mean_then_lower",
                            "expansionTieBreak": "include_both",
                        },
                        "outputs": list(VOLUME_PROFILE_OUTPUTS),
                        "artifactPolicy": {"mode": "latest"},
                    },
                },
                {
                    "nodeId": "indicators",
                    "type": "feature.indicator_pack",
                    "title": "Indicators",
                    "config": {
                        "version": "indicator_pack.v2",
                        "features": [
                            {
                                "id": "atr14",
                                "type": "atr",
                                "params": {"length": 14},
                                "outputs": ["atr14"],
                            }
                        ],
                    },
                },
                {
                    "nodeId": "merge",
                    "type": "feature.row_merge",
                    "title": "Same-clock merge",
                    "config": _state_machine_merge_config(),
                },
                {
                    "nodeId": "transform",
                    "type": "feature.computation_transform",
                    "title": "Profile formulas",
                    "config": {
                        "version": "computation_transform.v1",
                        "computations": [
                            {
                                "id": "normalized_width",
                                "kind": "formula",
                                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                                "inputs": {
                                    "vah": {"type": "series", "ref": "source.vah"},
                                    "val": {"type": "series", "ref": "source.val"},
                                    "atr": {"type": "series", "ref": "source.atr14"},
                                },
                                "parameters": {
                                    "language": "feature_formula.v2",
                                    "expression": "(input.vah - input.val) / input.atr",
                                },
                                "condition": {"type": "always"},
                                "outputs": {"value": "valueWidthNormalized"},
                            },
                            {
                                "id": "acceptance",
                                "kind": "indicator",
                                "implementation": {"name": "rolling_in_range_ratio", "version": "1.0.0"},
                                "inputs": {
                                    "source": {"type": "series", "ref": "source.close"},
                                    "lowerBound": {"type": "series", "ref": "source.val"},
                                    "upperBound": {"type": "series", "ref": "source.vah"},
                                },
                                "parameters": {
                                    "window": {"type": "rolling_bars", "bars": 3},
                                    "minimumPeriods": 2,
                                    "includeCurrent": True,
                                    "boundsMode": "current_bounds",
                                    "lowerInclusive": True,
                                    "upperInclusive": True,
                                },
                                "condition": {"type": "always"},
                                "outputs": {
                                    "ratio": "valueAcceptanceRatio",
                                    "matchCount": "valueAcceptanceMatchCount",
                                    "sampleCount": "valueAcceptanceSampleCount",
                                },
                            },
                        ],
                    },
                },
                {
                    "nodeId": "lifecycle",
                    "type": "feature.state_machine",
                    "title": "Failed auction lifecycle",
                    "config": {
                        "version": "feature_state_machine.v1",
                        "partitionBy": ["symbol"],
                        "orderBy": "timestamp",
                        "evaluation": {
                            "trigger": "bar_close",
                            "transitionPolicy": "first_match",
                            "assignments": "simultaneous",
                            "nullConditionPolicy": "false",
                        },
                        "machines": [
                            {
                                "id": "setup",
                                "initialState": "WAITING",
                                "variables": {},
                                "stores": {},
                                "transitions": [
                                    {
                                        "id": "activate",
                                        "from": "WAITING",
                                        "to": "ACTIVE",
                                        "when": "valueAcceptanceRatio >= 0.5 and valueWidthNormalized >= 1",
                                        "set": {},
                                    }
                                ],
                            }
                        ],
                        "exports": {"setupActive": "machine.setup.state == 'ACTIVE'"},
                    },
                },
            ],
            "edges": [
                {
                    "fromNodeId": "bars",
                    "toNodeId": "profile",
                    "toInputKey": "anchorBars",
                    "fromPath": "$.data.bars",
                },
                {
                    "fromNodeId": "bars",
                    "toNodeId": "indicators",
                    "toInputKey": "bars",
                    "fromPath": "$.data.bars",
                },
                {
                    "fromNodeId": "profile",
                    "toNodeId": "merge",
                    "toInputKey": "features",
                    "toInputAlias": "profile",
                    "fromPath": "$",
                },
                {
                    "fromNodeId": "indicators",
                    "toNodeId": "merge",
                    "toInputKey": "features",
                    "toInputAlias": "indicators",
                    "fromPath": "$",
                },
                {"fromNodeId": "merge", "toNodeId": "transform", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "transform", "toNodeId": "lifecycle", "toInputKey": "features", "fromPath": "$"},
            ],
            "outputNodeId": "lifecycle",
        }
    )


@pytest.mark.parametrize("runtime_mode", ["research", "backtest", "simulation", "paper", "live", "replay"])
def test_composition_chain_is_identical_across_runtime_modes(runtime_mode: str) -> None:
    rows = [
        {
            "symbol": "MNQ",
            "timestamp": f"2026-08-27T14:0{i}:00Z",
            "poc": 100.0 + i,
            "vah": 102.0 + i,
            "val": 98.0 + i,
            "atr14": 2.0,
            "close": 99.0 + i,
        }
        for i in range(4)
    ]
    profile = _frame(
        [{key: row[key] for key in ("symbol", "timestamp", "poc", "vah", "val")} for row in rows]
    )
    indicators = _frame(
        [
            {
                **{key: row[key] for key in ("symbol", "timestamp", "atr14", "close")},
                "timeframe": "1m",
                "open": row["close"],
                "high": row["close"],
                "low": row["close"],
                "volume": 1.0,
            }
            for row in rows
        ]
    )

    run = asyncio.run(
        StrategyStudioWorkflowEngine().run(
            _composition_workflow(),
            variables={"runtimeMode": runtime_mode},
            precomputed_node_outputs={
                "bars": {
                    "type": "market_bars",
                    "data": {"bars": [], "rows": 0, "latest": None},
                    "meta": {},
                    "trace": {},
                    "artifacts": {},
                    "stats": {"rows": 0},
                },
                "profile": profile,
                "indicators": indicators,
            },
            emit_events=False,
        )
    )

    assert run.status == "completed", run.error
    assert run.output["data"]["featureRows"][-1]["valueWidthNormalized"] == 2.0
    assert run.output["data"]["featureRows"][-1]["valueAcceptanceRatio"] == 2 / 3
    assert run.output["data"]["featureRows"][-1]["setupActive"] is True


def _rvp_far_market_rows() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    start = datetime(2026, 8, 27, 13, 30, tzinfo=UTC)
    anchors: list[dict[str, object]] = []
    distribution: list[dict[str, object]] = []
    for anchor_index in range(36):
        anchor_time = start + timedelta(minutes=5 * anchor_index)
        close = float(100 + anchor_index // 3)
        anchors.append(
            {
                "symbol": "MNQ",
                "timeframe": "5m",
                "timestamp": anchor_time.isoformat(),
                "open": close - 1,
                "high": close + 1,
                "low": close - 1,
                "close": close,
                "volume": 50.0,
                "is_closed": True,
            }
        )
        for detail_index in range(5):
            timestamp = anchor_time + timedelta(minutes=detail_index)
            detail_close = close + float((detail_index % 3) - 1)
            distribution.append(
                {
                    "symbol": "MNQ",
                    "timeframe": "1m",
                    "timestamp": timestamp.isoformat(),
                    "open": detail_close,
                    "high": detail_close,
                    "low": detail_close,
                    "close": detail_close,
                    "volume": 10.0,
                    "is_closed": True,
                }
            )
    return anchors, distribution


def _market_output(rows: list[dict[str, object]]) -> dict[str, object]:
    return {
        "type": "market_bars",
        "data": {"bars": rows, "rows": len(rows), "latest": rows[-1]},
        "meta": {},
        "trace": {},
        "artifacts": {},
        "stats": {"rows": len(rows)},
    }


def _rvp_far_golden_workflow() -> StrategyStudioWorkflowDefinition:
    profile_config = {
        "version": "volume_profile.v1",
        "distributionInputMode": "distribution_bars",
        "priceBinning": {
            "mode": "ticks",
            "tickSizeDecimal": "1",
            "ticksPerBin": 1,
            "alignment": "instrument_tick_grid",
            "levelPriceConvention": "bin_center",
            "offGridPricePolicy": "error",
        },
        "window": {
            "type": "rolling_bars",
            "bars": 10,
            "minimumPeriods": 5,
            "includeCurrentAnchorBar": False,
        },
        "allocation": {
            "mode": "close",
            "coveragePolicy": "require_complete",
            "minimumCoverageRatio": 1.0,
            "volumeReconciliationTolerancePct": 0.0,
        },
        "valueArea": {
            "enabled": True,
            "percentage": 0.7,
            "method": "contiguous_from_poc",
            "pocTieBreak": "closest_to_weighted_mean_then_lower",
            "expansionTieBreak": "include_both",
        },
        "outputs": list(VOLUME_PROFILE_OUTPUTS),
        "artifactPolicy": {"mode": "latest"},
    }
    merge_config = {
        "version": "row_merge.v1",
        "primaryInputAlias": "indicators",
        "joinKeys": ["symbol", "timestamp"],
        "inputs": [
            {
                "inputAlias": "indicators",
                "select": [
                    {"field": "timeframe"}, {"field": "open"}, {"field": "high"}, {"field": "low"},
                    {"field": "close"}, {"field": "volume"}, {"field": "atr14"},
                    {"field": "medianVolume20"},
                ],
            },
            {
                "inputAlias": "profile",
                "select": [{"field": "poc"}, {"field": "vah"}, {"field": "val"}],
            },
        ],
        "collisionPolicy": "error",
        "missingRowPolicy": "error",
    }
    transform_config = {
        "version": "computation_transform.v1",
        "computations": [
            {
                "id": "poc_drift_normalized",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {
                    "poc": {"type": "series", "ref": "source.poc"},
                    "atr": {"type": "series", "ref": "source.atr14"},
                },
                "parameters": {
                    "expression": "abs(input.poc - input.poc[-12]) / input.atr",
                    "language": "feature_formula.v2",
                },
                "condition": {"type": "always"},
                "outputs": {"value": "pocDriftNormalized"},
            },
            {
                "id": "value_width_normalized",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {
                    "vah": {"type": "series", "ref": "source.vah"},
                    "val": {"type": "series", "ref": "source.val"},
                    "atr": {"type": "series", "ref": "source.atr14"},
                },
                "parameters": {
                    "expression": "(input.vah - input.val) / input.atr",
                    "language": "feature_formula.v2",
                },
                "condition": {"type": "always"},
                "outputs": {"value": "valueWidthNormalized"},
            },
            {
                "id": "value_acceptance_ratio",
                "kind": "indicator",
                "implementation": {"name": "rolling_in_range_ratio", "version": "1.0.0"},
                "inputs": {
                    "source": {"type": "series", "ref": "source.close"},
                    "lowerBound": {"type": "series", "ref": "source.val"},
                    "upperBound": {"type": "series", "ref": "source.vah"},
                },
                "parameters": {
                    "window": {"type": "rolling_bars", "bars": 20},
                    "minimumPeriods": 20,
                    "includeCurrent": True,
                    "boundsMode": "current_bounds",
                    "lowerInclusive": True,
                    "upperInclusive": True,
                },
                "condition": {"type": "always"},
                "outputs": {
                    "ratio": "valueAcceptanceRatio",
                    "matchCount": "valueAcceptanceMatchCount",
                    "sampleCount": "valueAcceptanceSampleCount",
                },
            },
        ],
    }
    return StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "rvp-far-golden",
            "name": "RVP FAR Golden",
            "workflowConfig": {"runtimeMode": "research", "stateful": True},
            "executionProfile": {"mode": "research", "symbol": "MNQ", "timeframe": "5m"},
            "outputContract": {"type": "trade_signal_batch", "publishable": True},
            "runtimeSpecs": {
                "riskSpec": {"enabled": True},
                "eeSpec": {"enabled": True},
            },
            "runtimeSemanticsSpec": {
                "schemaVersion": "runtime_semantics.v1",
                "statefulFeatureRuntime": {
                    "checkpointScope": "deployment_node_partition",
                    "outOfOrderPolicy": "fail",
                    "gapPolicy": "require_replay",
                    "versionMismatchPolicy": "require_replay",
                },
            },
            "nodes": [
                {"nodeId": "bars_5m", "type": "source.market_bars", "title": "MNQ 5m", "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 250}},
                {"nodeId": "bars_1m", "type": "source.market_bars", "title": "MNQ 1m", "config": {"symbol": "MNQ", "timeframe": "1m", "lookbackBars": 1250}},
                {"nodeId": "profile", "type": "feature.volume_profile", "title": "Profile", "config": profile_config},
                {
                    "nodeId": "indicators",
                    "type": "feature.indicator_pack",
                    "title": "Indicators",
                    "config": {
                        "version": "indicator_pack.v3",
                        "computations": [
                            {
                                "id": "atr14",
                                "kind": "indicator",
                                "implementation": {"name": "atr", "version": "1.0.0"},
                                "inputs": {
                                    "high": {"type": "series", "ref": "bar.high"},
                                    "low": {"type": "series", "ref": "bar.low"},
                                    "close": {"type": "series", "ref": "bar.close"},
                                    "timestamp": {"type": "series", "ref": "bar.timestamp"},
                                },
                                "parameters": {"length": 14},
                                "condition": {"type": "always"},
                                "outputs": {"value": "atr14"},
                            },
                            {
                                "id": "median_volume20",
                                "kind": "indicator",
                                "implementation": {"name": "rolling_median", "version": "1.0.0"},
                                "inputs": {"source": {"type": "series", "ref": "bar.volume"}},
                                "parameters": {
                                    "window": {"type": "rolling_bars", "bars": 20},
                                    "minimumPeriods": 20,
                                    "includeCurrent": True,
                                },
                                "condition": {"type": "always"},
                                "outputs": {"value": "medianVolume20"},
                            },
                        ],
                    },
                },
                {"nodeId": "merge", "type": "feature.row_merge", "title": "Merge", "config": merge_config},
                {"nodeId": "transform", "type": "feature.computation_transform", "title": "Transform", "config": transform_config},
                {
                    "nodeId": "lifecycle",
                    "type": "feature.state_machine",
                    "title": "Lifecycle",
                    "config": {
                        "version": "feature_state_machine.v1",
                        "partitionBy": ["symbol"],
                        "orderBy": "timestamp",
                        "evaluation": {"trigger": "bar_close", "transitionPolicy": "first_match", "assignments": "simultaneous", "nullConditionPolicy": "false"},
                        "machines": [
                            {
                                "id": "setup",
                                "initialState": "WAITING",
                                "variables": {},
                                "stores": {},
                                "transitions": [
                                    {
                                        "id": "activate",
                                        "from": "WAITING",
                                        "to": "ACTIVE",
                                        "when": "valueAcceptanceRatio >= 0.4 and valueWidthNormalized >= 0 and pocDriftNormalized >= 0",
                                        "set": {},
                                    }
                                ],
                            }
                        ],
                        "exports": {"failedAuctionSetupActive": "machine.setup.state == 'ACTIVE'"},
                    },
                },
                {
                    "nodeId": "decision",
                    "type": "decision.signal_rule_engine",
                    "title": "Decision",
                    "config": {
                        "version": "signal_rule_engine.dsl.v2",
                        "direction": "long_only",
                        "combine": "all",
                        "entryRules": [
                            {
                                "id": "setup_active",
                                "side": "long",
                                "left": {"type": "feature", "ref": "failedAuctionSetupActive"},
                                "operator": "is_true",
                            }
                        ],
                        "exitRules": [],
                    },
                },
                {"nodeId": "output", "type": "execution.trade_signal_batch", "title": "Output", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "bars_5m", "toNodeId": "profile", "toInputKey": "anchorBars", "fromPath": "$.data.bars"},
                {"fromNodeId": "bars_1m", "toNodeId": "profile", "toInputKey": "distributionBars", "fromPath": "$.data.bars"},
                {"fromNodeId": "bars_5m", "toNodeId": "indicators", "toInputKey": "bars", "fromPath": "$.data.bars"},
                {"fromNodeId": "profile", "toNodeId": "merge", "toInputKey": "features", "toInputAlias": "profile", "fromPath": "$"},
                {"fromNodeId": "indicators", "toNodeId": "merge", "toInputKey": "features", "toInputAlias": "indicators", "fromPath": "$"},
                {"fromNodeId": "merge", "toNodeId": "transform", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "transform", "toNodeId": "lifecycle", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "lifecycle", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "decision", "toNodeId": "output", "toInputKey": "decision", "fromPath": "$"},
            ],
            "outputNodeId": "output",
        }
    )


def test_rvp_far_golden_executes_complete_feature_state_decision_chain_in_every_runtime_mode() -> None:
    anchors, distribution = _rvp_far_market_rows()
    workflow = _rvp_far_golden_workflow()
    engine = StrategyStudioWorkflowEngine()
    validation_codes = {item.code for item in engine.validate(workflow) if item.severity == "error"}
    assert not validation_codes, validation_codes
    snapshots: list[dict[str, object]] = []

    for runtime_mode, trigger_timeframe in product(
        ("research", "backtest", "simulation", "paper", "live", "replay"), ("1m", "5m")
    ):
        run = asyncio.run(
            engine.run(
                workflow,
                variables={"runtimeMode": runtime_mode, "timeframe": trigger_timeframe},
                precomputed_node_outputs={
                    "bars_5m": _market_output(anchors),
                    "bars_1m": _market_output(distribution),
                },
                emit_events=False,
            )
        )
        assert run.status == "completed", run.error
        outputs = {item.node_id: item.output for item in run.node_runs}
        transform_rows = outputs["transform"]["data"]["featureRows"]
        state_rows = outputs["lifecycle"]["data"]["featureRows"]
        decision_rows = outputs["decision"]["signals"]
        assert transform_rows[-1]["medianVolume20"] == 50.0
        assert transform_rows[-1]["pocDriftNormalized"] is not None
        assert transform_rows[-1]["valueWidthNormalized"] is not None
        assert transform_rows[-1]["valueAcceptanceRatio"] is not None
        assert state_rows[-1]["failedAuctionSetupActive"] is True
        assert decision_rows
        assert run.output["type"] == "trade_signal_batch"
        snapshots.append(
                {
                    "features": transform_rows,
                    "state": state_rows,
                    "decision": decision_rows,
                }
            )

    assert all(snapshot == snapshots[0] for snapshot in snapshots[1:])
