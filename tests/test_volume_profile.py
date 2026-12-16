import pytest
import asyncio

from ati_shared_sdk.common.strategy_semantics.price_distribution import (
    PriceBinningSpec,
    PriceDistributionError,
    compute_profile_metrics,
    contribution_for_bar,
    merge_distributions,
)
from ati_shared_sdk.common.strategy_semantics.volume_profile import (
    VOLUME_PROFILE_OUTPUTS,
    compile_volume_profile_config,
    evaluate_volume_profile,
)
from decimal import Decimal
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition


def _config(*, mode: str = "anchor_bars", bars: int = 2, minimum: int = 2, allocation: str = "close"):
    return {
        "version": "volume_profile.v1",
        "distributionInputMode": mode,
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
            "bars": bars,
            "minimumPeriods": minimum,
            "includeCurrentAnchorBar": False,
        },
        "allocation": {
            "mode": allocation,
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


def _bar(index: int, *, timeframe: str = "1m", volume: float = 10.0, close: float | None = None):
    value = float(100 + index if close is None else close)
    return {
        "timestamp": f"2026-08-01T00:{index:02d}:00Z",
        "symbol": "TEST",
        "timeframe": timeframe,
        "open": value,
        "high": value,
        "low": value,
        "close": value,
        "volume": volume,
        "is_closed": True,
    }


def test_anchor_profile_is_causal_and_preserves_cardinality() -> None:
    bars = [_bar(index, volume=10.0 * (index + 1)) for index in range(4)]
    evaluation = evaluate_volume_profile(bars, None, compile_volume_profile_config(_config()))

    assert len(evaluation.feature_rows) == len(bars)
    assert [row["profileReady"] for row in evaluation.feature_rows] == [False, False, True, True]
    ready = evaluation.feature_rows[2]
    assert ready["poc"] == 101.0
    assert ready["val"] == 100.0
    assert ready["vah"] == 101.0
    assert ready["totalVolume"] == 30.0
    assert ready["distanceToPoc"] == 1.0
    assert evaluation.required_anchor_bars == 3
    assert evaluation.artifact["volumeProfile"]["anchorEnd"].endswith("+00:00")


def test_rolling_profile_matches_full_window_recomputation() -> None:
    bars = [
        {
            **_bar(index, volume=10.0 + index, close=101 + index % 3),
            "open": 101 + index % 3,
            "low": 100 + index % 3,
            "high": 102 + index % 3,
        }
        for index in range(12)
    ]
    config = _config(bars=4, minimum=4, allocation="uniform_range")
    spec = compile_volume_profile_config(config)
    evaluation = evaluate_volume_profile(bars, None, spec)
    contributions = [
        contribution_for_bar(
            bar,
            spec.binning,
            allocation_mode=spec.allocation_mode,
            row_index=index,
        )
        for index, bar in enumerate(bars)
    ]

    for index, row in enumerate(evaluation.feature_rows):
        if index < spec.minimum_periods:
            assert row["profileReady"] is False
            continue
        reference_profile = merge_distributions(contributions[index - spec.window_bars : index])
        reference = compute_profile_metrics(
            reference_profile,
            spec.binning,
            close=bars[index]["close"],
            value_area_percentage=spec.value_area_percentage,
        )
        assert reference is not None
        for output in spec.outputs:
            expected = reference.values[output]
            if isinstance(expected, float):
                assert row[output] == pytest.approx(expected, rel=1e-12, abs=1e-12)
            else:
                assert row[output] == expected


def test_poc_tie_break_chooses_lower_bin_after_weighted_mean_distance() -> None:
    metrics = compute_profile_metrics(
        {100: 5.0, 102: 5.0},
        PriceBinningSpec(Decimal("1"), 1),
        close=101,
        value_area_percentage=0.7,
    )

    assert metrics is not None
    assert metrics.poc_bin == 100


def test_typical_price_uses_floor_bins_for_negative_prices() -> None:
    contribution = contribution_for_bar(
        {"open": "-1", "high": "0", "low": "-1", "close": "0", "volume": 3},
        PriceBinningSpec(Decimal("1"), 1),
        allocation_mode="typical_price",
        row_index=0,
    )

    assert contribution == {-1: 3.0}


def test_uniform_range_allocation_conserves_volume() -> None:
    contribution = contribution_for_bar(
        {"open": 100, "high": 102, "low": 100, "close": 101, "volume": 9},
        PriceBinningSpec(Decimal("1"), 1),
        allocation_mode="uniform_range",
        row_index=0,
    )

    assert contribution == {100: 3.0, 101: 3.0, 102: 3.0}


def test_single_bar_bin_span_honors_resource_limit() -> None:
    with pytest.raises(PriceDistributionError) as error:
        contribution_for_bar(
            {"open": 0, "high": 5, "low": 0, "close": 1, "volume": 9},
            PriceBinningSpec(Decimal("1"), 1),
            allocation_mode="uniform_range",
            row_index=0,
            max_active_bins=4,
        )

    assert error.value.code == "volume_profile_bin_limit_exceeded"


def test_off_tick_grid_fails_instead_of_rounding() -> None:
    bars = [_bar(0, close=100.5), _bar(1), _bar(2)]

    with pytest.raises(PriceDistributionError) as error:
        evaluate_volume_profile(bars, None, compile_volume_profile_config(_config()))

    assert error.value.code == "volume_profile_price_off_grid"


def test_lower_timeframe_mapping_requires_complete_coverage_and_volume_reconciliation() -> None:
    anchors = [
        {**_bar(0, timeframe="2m", volume=30), "close": 101.0, "high": 101.0, "open": 101.0, "low": 101.0},
        {**_bar(2, timeframe="2m", volume=70), "close": 103.0, "high": 103.0, "open": 103.0, "low": 103.0},
        {**_bar(4, timeframe="2m", volume=110), "close": 105.0, "high": 105.0, "open": 105.0, "low": 105.0},
    ]
    lower = [
        _bar(0, volume=10), _bar(1, volume=20),
        _bar(2, volume=30), _bar(3, volume=40),
        _bar(4, volume=50), _bar(5, volume=60),
    ]
    spec = compile_volume_profile_config(_config(mode="distribution_bars", bars=1, minimum=1))

    evaluation = evaluate_volume_profile(anchors, lower, spec)

    assert evaluation.required_distribution_bars == 4
    assert evaluation.feature_rows[1]["profileReady"] is True
    assert evaluation.feature_rows[1]["distributionCoverageRatio"] == 1.0
    assert evaluation.feature_rows[1]["totalVolume"] == 30.0


def test_lower_timeframe_missing_bar_fails_explicitly() -> None:
    anchors = [{**_bar(0, timeframe="2m", volume=10), "close": 100.0}]
    lower = [_bar(0, volume=10)]

    with pytest.raises(PriceDistributionError) as error:
        evaluate_volume_profile(
            anchors,
            lower,
            compile_volume_profile_config(_config(mode="distribution_bars", bars=1, minimum=1)),
        )

    assert error.value.code == "volume_profile_distribution_incomplete"


def test_trade_only_databento_volume_profile_requires_exact_sparse_ohlcv() -> None:
    from ati_shared_sdk.common.market_data.read_semantics import DATABENTO_TRADE_BARS_FIELD, DATABENTO_TRADE_BARS_VERSION

    marker = {DATABENTO_TRADE_BARS_FIELD: DATABENTO_TRADE_BARS_VERSION}
    anchors = [
        {**_bar(0, timeframe="5m", close=100, volume=1), **marker},
        {**_bar(5, timeframe="5m", close=105, volume=2), **marker},
    ]
    detail = [
        {**_bar(0, close=100, volume=1), **marker},
        {**_bar(7, close=105, volume=2), **marker},
    ]
    spec = compile_volume_profile_config(_config(mode="distribution_bars", bars=1, minimum=1))
    report = evaluate_volume_profile(anchors, detail, spec)
    assert report.feature_rows[1]["distributionCoverageRatio"] == 1
    assert report.feature_rows[1]["poc"] == 100
    assert report.feature_rows[1]["totalVolume"] == 1

    for wrong_minute in [
        _bar(7, close=105, volume=2),
        {**detail[1], "volume": 1},
        {**detail[1], "high": 106},
    ]:
        with pytest.raises(PriceDistributionError, match="coverage") as error:
            evaluate_volume_profile(anchors, [detail[0], wrong_minute], spec)
        assert error.value.code == "volume_profile_distribution_incomplete"


def test_lower_timeframe_leading_unavailable_history_warms_up_without_failing() -> None:
    anchors = [
        {**_bar(0, timeframe="2m", volume=30), "close": 101.0, "high": 101.0, "open": 101.0, "low": 101.0},
        {**_bar(2, timeframe="2m", volume=70), "close": 103.0, "high": 103.0, "open": 103.0, "low": 103.0},
        {**_bar(4, timeframe="2m", volume=110), "close": 105.0, "high": 105.0, "open": 105.0, "low": 105.0},
    ]
    lower = [
        _bar(2, volume=30), _bar(3, volume=40),
        _bar(4, volume=50), _bar(5, volume=60),
    ]
    spec = compile_volume_profile_config(
        _config(mode="distribution_bars", bars=1, minimum=1)
    )

    evaluation = evaluate_volume_profile(anchors, lower, spec)

    assert [row["profileReady"] for row in evaluation.feature_rows] == [False, False, True]
    assert evaluation.feature_rows[1]["distributionCoverageRatio"] == 0.0
    assert evaluation.feature_rows[2]["distributionCoverageRatio"] == 1.0
    assert evaluation.feature_rows[2]["totalVolume"] == 70.0


def test_lower_timeframe_rows_from_missing_anchor_bucket_do_not_bleed_forward() -> None:
    anchors = [
        {**_bar(0, timeframe="2m", volume=30), "close": 101.0, "high": 101.0, "open": 101.0, "low": 101.0},
        {**_bar(4, timeframe="2m", volume=70), "close": 105.0, "high": 105.0, "open": 105.0, "low": 105.0},
        {**_bar(6, timeframe="2m", volume=110), "close": 107.0, "high": 107.0, "open": 107.0, "low": 107.0},
    ]
    lower = [
        _bar(0, volume=10), _bar(1, volume=20),
        _bar(2, volume=999),
        _bar(4, volume=30), _bar(5, volume=40),
        _bar(6, volume=50), _bar(7, volume=60),
    ]
    spec = compile_volume_profile_config(
        _config(mode="distribution_bars", bars=1, minimum=1)
    )

    evaluation = evaluate_volume_profile(anchors, lower, spec)

    assert evaluation.feature_rows[2]["profileReady"] is True
    assert evaluation.feature_rows[2]["totalVolume"] == 70.0


def test_workflow_volume_profile_node_uses_shared_batch_engine() -> None:
    bars = [_bar(index, volume=10.0 * (index + 1)) for index in range(4)]

    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.volume_profile",
            config=_config(),
            resolved_inputs={"anchorBars": bars},
        )
    )

    assert run.status == "completed", run.error
    assert run.output["data"]["featureRows"][2]["poc"] == 101.0
    assert run.output["meta"]["requiredHistory"] == {"anchorBars": 3, "distributionBars": None}
    assert run.output["artifacts"]["volumeProfile"]["quality"] == "APPROX_CLOSE"


def test_workflow_history_is_derived_per_anchor_and_distribution_source() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate({
        "workflowId": "volume-profile-history",
        "name": "Volume profile history",
        "nodes": [
            {"nodeId": "anchor", "type": "source.market_bars", "title": "2m", "config": {"symbol": "TEST", "timeframe": "2m", "lookbackBars": 3}},
            {"nodeId": "lower", "type": "source.market_bars", "title": "1m", "config": {"symbol": "TEST", "timeframe": "1m", "lookbackBars": 6}},
            {"nodeId": "profile", "type": "feature.volume_profile", "title": "Profile", "config": _config(mode="distribution_bars")},
        ],
        "edges": [
            {"edgeId": "anchor-profile", "fromNodeId": "anchor", "toNodeId": "profile", "toInputKey": "anchorBars", "fromPath": "$.data.bars"},
            {"edgeId": "lower-profile", "fromNodeId": "lower", "toNodeId": "profile", "toInputKey": "distributionBars", "fromPath": "$.data.bars"},
        ],
    })
    engine = StrategyStudioWorkflowEngine()

    assert engine._required_lookback_for_node(workflow, "anchor") == 3
    assert engine._required_lookback_for_node(workflow, "lower") == 6
    assert not {issue.code for issue in engine.validate(workflow)} & {
        "volume_profile_history_insufficient",
        "volume_profile_timeframe_invalid",
        "volume_profile_symbol_mismatch",
    }

    workflow.nodes[1].config["lookbackBars"] = 5
    assert "volume_profile_history_insufficient" in {issue.code for issue in engine.validate(workflow)}


def _without_timeframe_labels(rows):
    return [
        {k: v for k, v in row.items() if k not in {"timeframe", "interval"}}
        for row in rows
    ]


def test_profile_accepts_timeframe_aliases_without_changing_results() -> None:
    anchors = [_bar(i, timeframe="2m", volume=30 + i * 20) for i in (0, 2, 4)]
    lower = [_bar(i, volume=(i + 1) * 10) for i in range(6)]
    spec = compile_volume_profile_config(
        _config(mode="distribution_bars", bars=1, minimum=1)
    )
    expected = evaluate_volume_profile(anchors, lower, spec)
    anchors[-1]["timeframe"] = "bar_2m"
    lower[-1]["timeframe"] = "bar_1m"

    actual = evaluate_volume_profile(anchors, lower, spec)

    assert _without_timeframe_labels(actual.feature_rows) == _without_timeframe_labels(
        expected.feature_rows
    )
    assert actual.artifact == expected.artifact


@pytest.mark.parametrize("bad_timeframe", ["5m", None, "invalid"])
@pytest.mark.parametrize("path", ["anchorBars", "distributionBars"])
def test_profile_still_rejects_mixed_missing_and_invalid_periods(
    bad_timeframe, path
) -> None:
    anchors = [_bar(i, timeframe="2m", volume=30 + i * 20) for i in (0, 2, 4)]
    lower = [_bar(i, volume=(i + 1) * 10) for i in range(6)]
    target = anchors if path == "anchorBars" else lower
    target[-1]["timeframe"] = bad_timeframe
    spec = compile_volume_profile_config(
        _config(mode="distribution_bars", bars=1, minimum=1)
    )

    with pytest.raises(PriceDistributionError) as exc:
        evaluate_volume_profile(anchors, lower, spec)

    assert exc.value.code == "volume_profile_timeframe_invalid"
    assert exc.value.path == path


def test_profile_accepts_interval_aliases() -> None:
    rows = [_bar(i) for i in range(4)]
    spec = compile_volume_profile_config(_config())
    expected = evaluate_volume_profile(rows, None, spec)
    for index, row in enumerate(rows):
        row.pop("timeframe")
        row["interval"] = "bar_1m" if index % 2 else "1 minute"

    actual = evaluate_volume_profile(rows, None, spec)
    assert _without_timeframe_labels(actual.feature_rows) == _without_timeframe_labels(
        expected.feature_rows
    )
    assert actual.artifact == expected.artifact


def test_workflow_profile_handles_history_and_live_cache_metadata() -> None:
    engine = StrategyStudioWorkflowEngine()
    rows = [_bar(i) for i in range(4)]
    for row in rows[:-1]:
        row.pop("timeframe")
    rows[-1]["timeframe"] = "bar_1m"
    rows[-1]["interval"] = "1m"
    output = engine._build_market_bars_output(
        {"symbol": "TEST", "timeframe": "1m", "bars": rows}
    )
    assert {row["timeframe"] for row in output["data"]["bars"]} == {"1m", "bar_1m"}

    result = asyncio.run(
        engine.debug_node(
            node_type="feature.volume_profile",
            config=_config(),
            resolved_inputs={"anchorBars": output["data"]["bars"]},
        )
    )

    assert result.status == "completed", result.error
    assert result.output["data"]["latest"]["profileReady"] is True
