"""Causal state, calendar, bounded storage and replay acceptance tests."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import math

import pytest

from ati_shared_sdk.common.strategy_semantics.regime_indicators import ACF_NAME, DFA_NAME, VR_NAME
from ati_shared_sdk.common.strategy_semantics.regime_runtime import (
    EXAMPLE_DATA_CONFIG, RegimeRuntime, RegimeRuntimeError, normalize_regime_data_config,
)


def config(**changes):
    return {**EXAMPLE_DATA_CONFIG, **changes}


def specs(n=4, delay=0, boundary="reset"):
    return [
        {"name": VR_NAME, "parameters": {"n": n, "q": 2, "lagBars": delay, "sessionBoundary": boundary}},
        {"name": ACF_NAME, "parameters": {"n": n, "lag": 1, "lagBars": delay, "sessionBoundary": boundary}},
    ]


def rows(count=20):
    start = datetime(2026, 1, 2, 14, 31, tzinfo=timezone.utc)
    price = 100.0
    result = []
    for index in range(count):
        end = start + timedelta(minutes=index)
        price *= math.exp((index % 7 - 2.5) * .003)
        result.append({"barEnd": end.isoformat(), "availableAt": end.isoformat(), "closed": True,
                       "sessionId": "2026-01-02", "sequence": index, "close": price,
                       "symbol": "TEST", "contract": "FIXTURE", "timeframe": "1m"})
    return result


def test_shared_stream_batch_incremental_chunks_replay_and_checkpoint_identical():
    items = specs(n=120)
    items.append({"name": DFA_NAME, "parameters": {"n": 120}})
    data = rows(280)
    expected = RegimeRuntime(items, config()).run(data)
    live = RegimeRuntime(items, config())
    actual = [live.push(row) for row in data]
    assert actual == expected
    chunked = RegimeRuntime(items, config())
    actual = chunked.run(data[:17]) + chunked.run(data[17:122]) + chunked.run(data[122:])
    assert actual == expected
    first = RegimeRuntime(items, config())
    actual = first.run(data[:151])
    checkpoint = json.loads(json.dumps(first.checkpoint(), allow_nan=False))
    second = RegimeRuntime(items, config()).restore(checkpoint)
    actual += second.run(data[151:])
    assert actual == expected
    assert RegimeRuntime(items, config()).run(data) == expected
    assert expected[119][VR_NAME]["value"] is None
    assert expected[120][VR_NAME]["status"] == "valid"
    assert expected[120][DFA_NAME]["status"] == "valid"
    assert len(second.checkpoint()["returns"]) == 120


@pytest.mark.parametrize("delay", [0, 1, 3])
def test_price_and_lag_warmup_positions(delay):
    output = RegimeRuntime(specs(delay=delay), config()).run(rows(12))
    assert all(item[VR_NAME]["value"] is None for item in output[:4 + delay])
    assert output[4 + delay][VR_NAME]["status"] == "valid"
    assert output[4 + delay][VR_NAME]["requiredBars"] == 5 + delay
    if delay:
        assert output[4 + delay][VR_NAME]["sourceBarEnd"] == output[4][VR_NAME]["barEnd"]
        assert output[4 + delay][VR_NAME]["availableAt"] == output[4 + delay][VR_NAME]["barEnd"]


@pytest.mark.parametrize("price,reason", [(0, "non_positive_price"), (-1, "non_positive_price"),
                                         (float("nan"), "non_finite_input"), (float("inf"), "non_finite_input"),
                                         (None, "missing_input"), ("100", "non_finite_input"), (True, "non_finite_input")])
def test_bad_price_clears_previous_and_no_stale_lagged_values(price, reason):
    data = rows(20)
    data[9]["close"] = price
    output = RegimeRuntime(specs(delay=2), config()).run(data)
    assert output[8][VR_NAME]["status"] == "valid"
    assert output[9][VR_NAME]["value"] is None
    assert output[9][VR_NAME]["reason"] == reason
    assert output[9][VR_NAME]["validN"] == 0
    assert output[10][VR_NAME]["returnInput"]["reason"] == "previous_price_invalid"
    assert all(item[VR_NAME]["value"] is None for item in output[9:16])
    assert output[16][VR_NAME]["status"] == "valid"


def test_tiny_representable_return_is_shared_nonzero():
    data = rows(2)
    data[0]["close"] = 2.0 ** 60
    data[1]["close"] = 2.0 ** 60 + 2.0 ** 8
    output = RegimeRuntime(specs(), config()).run(data)[1]
    actual = output[VR_NAME]["returnInput"]["value"]
    assert actual != 0
    assert actual == math.log1p(2.0 ** -52)
    assert actual == output[ACF_NAME]["returnInput"]["value"]


def test_multiple_parameterizations_use_one_return_stream():
    requested = [{"id": "vr2", "name": "vr", "parameters": {"n": 4, "q": 2}},
                 {"id": "vr3", "name": VR_NAME, "parameters": {"n": 6, "q": 3}}]
    runtime = RegimeRuntime(requested, config())
    result = runtime.run(rows(10))[-1]
    assert set(result) == {"vr2", "vr3"}
    assert result["vr2"]["definitionVersion"] == VR_NAME
    assert len(runtime.checkpoint()["returns"]) == 6
    assert result["vr2"]["returnInput"] == result["vr3"]["returnInput"]
    clone = RegimeRuntime(requested, config()).restore(runtime.checkpoint())
    assert clone.checkpoint() == runtime.checkpoint()


def test_immediate_and_older_duplicates_never_advance():
    data = rows(20)
    runtime = RegimeRuntime(specs(delay=2), config())
    output = runtime.run(data[:10])
    prior = runtime.checkpoint()
    assert runtime.push(data[9]) == output[9]
    assert runtime.checkpoint() == prior
    assert runtime.push(data[8])[VR_NAME]["reason"] == "duplicate_ignored"
    assert runtime.checkpoint() == prior
    assert runtime.run(data[10:]) == RegimeRuntime(specs(delay=2), config()).run(data)[10:]


def test_conflicting_duplicate_and_out_of_order_reset():
    data = rows(20)
    runtime = RegimeRuntime(specs(delay=2), config())
    runtime.run(data[:10])
    conflict = {**data[9], "close": 200}
    out = runtime.push(conflict)[VR_NAME]
    assert out["value"] is None and "duplicate_conflict" in out["reasons"]
    assert runtime.push(data[10])[VR_NAME]["returnInput"]["value"] is None
    runtime.run(data[11:18])
    old = {**data[0], "barEnd": "2025-12-31T12:00:00Z", "availableAt": "2025-12-31T12:00:00Z"}
    out = runtime.push(old)[VR_NAME]
    assert out["value"] is None and "out_of_order" in out["reasons"]


def test_gap_resets_and_no_compressed_time_axis():
    data = rows(18)
    del data[8]
    output = RegimeRuntime(specs(), config()).run(data)
    assert output[7][VR_NAME]["status"] == "valid"
    assert output[8][VR_NAME]["value"] is None
    assert "unexpected_gap" in output[8][VR_NAME]["reasons"]
    assert output[8][VR_NAME]["validN"] == 0
    assert output[9][VR_NAME]["reason"] == "insufficient_history"
    assert output[12][VR_NAME]["status"] == "valid"


def test_calendar_supplied_weekend_dst_early_close_is_contiguous():
    data = rows(10)
    # Irregular real-time spacing is intentional. Only the versioned exchange
    # calendar determines adjacency; neither timeframe nor wall hours infer it.
    ends = ["2026-03-06T20:58:00Z", "2026-03-06T20:59:00Z", "2026-03-06T21:00:00Z",
            "2026-03-09T13:31:00Z", "2026-03-09T13:32:00Z", "2026-03-09T13:33:00Z",
            "2026-11-27T18:00:00Z", "2026-11-30T14:31:00Z", "2026-11-30T14:32:00Z", "2026-11-30T14:33:00Z"]
    for i, row in enumerate(data):
        row.pop("sequence")
        row.update(barEnd=ends[i], availableAt=ends[i], expectedPreviousEnd=ends[i - 1] if i else None)
        row["sessionId"] = ends[i][:10]
    out = RegimeRuntime(specs(boundary="carry"), config(timezone="America/New_York", calendarId="XNYS")).run(data)
    assert all(item[VR_NAME]["status"] == "valid" for item in out[4:])
    reset = RegimeRuntime(specs(), config()).run(data)
    assert reset[3][VR_NAME]["reason"] == "discontinuity_reset"
    assert reset[3][VR_NAME]["validN"] == 0


@pytest.mark.parametrize("label", ["end", "start"])
def test_unclosed_and_future_bars_never_advance(label):
    runtime = RegimeRuntime(specs(), config(timestampLabel=label))
    data = rows(10)
    for row in data:
        row["start"] = (datetime.fromisoformat(row["barEnd"]) - timedelta(minutes=1)).isoformat()
    runtime.run(data[:7])
    state = runtime.checkpoint()
    assert runtime.push({**data[7], "closed": False})[VR_NAME]["reason"] == "bar_not_closed"
    assert runtime.checkpoint() == state
    assert runtime.push(data[7], decision_time=data[6]["barEnd"])[VR_NAME]["reason"] == "not_yet_available"
    assert runtime.checkpoint() == state
    assert runtime.push(data[7])[VR_NAME]["status"] == "valid"


def test_start_label_requires_explicit_resolved_end_and_closure():
    runtime = RegimeRuntime(specs(), config(timestampLabel="start"))
    row = rows(1)[0]
    row["timestamp"] = row.pop("barEnd")
    out = runtime.push(row)[VR_NAME]
    assert out["value"] is None and "invalid_timestamp" in out["reasons"]
    assert runtime.checkpoint()["processedBars"] == 0


def test_existing_aliases_do_not_treat_false_closure_as_true():
    data = rows(2)
    for row in data:
        row["end"] = row.pop("barEnd")
        row["is_closed"] = row.pop("closed")
    data[1]["is_closed"] = False
    out = RegimeRuntime(specs(), config()).run(data)
    assert out[1][VR_NAME]["reason"] == "bar_not_closed"


def test_revision_requires_replay_without_mutating_and_future_revision_rejected():
    runtime = RegimeRuntime(specs(), config())
    data = rows(10)
    runtime.run(data[:8])
    state = runtime.checkpoint()
    revision = {**data[4], "revisionVersion": "v2", "revisionAvailableAt": data[9]["availableAt"], "close": 200}
    out = runtime.push(revision, decision_time=data[8]["availableAt"])
    assert out[VR_NAME]["reason"] == "not_yet_available"
    assert runtime.checkpoint() == state
    with pytest.raises(RegimeRuntimeError, match="replay") as exc:
        runtime.push(revision)
    assert exc.value.code == "replay_required"
    assert runtime.checkpoint() == state


def test_output_availability_includes_every_window_input_and_shift_position():
    data = rows(10)
    data[2]["availableAt"] = "2026-01-02T14:40:00.123456Z"
    out = RegimeRuntime(specs(delay=1), config()).run(data)
    assert out[5][VR_NAME]["availableAt"] == "2026-01-02T14:40:00.123456Z"
    assert out[5][VR_NAME]["value"] is not None
    # A subsequent earlier decision cannot see the held late input.
    runtime = RegimeRuntime(specs(), config())
    runtime.run(data[:3])
    result = runtime.push(data[3], decision_time=data[3]["availableAt"])[VR_NAME]
    assert result["availableAt"] >= data[2]["availableAt"]
    assert result["value"] is None


@pytest.mark.parametrize("field,value", [("symbol", "OTHER"), ("contract", "OTHER"), ("timeframe", "5m"), ("session", "RTH")])
def test_data_identity_mismatches_cannot_mix_streams(field, value):
    runtime = RegimeRuntime(specs(), config())
    data = rows(10)
    runtime.run(data[:6])
    out = runtime.push({**data[6], field: value})[VR_NAME]
    assert out["value"] is None and out["reason"] == "discontinuity_reset"
    assert runtime.checkpoint()["returns"] == []


def test_unadjusted_continuous_roll_and_split_reset():
    data = rows(16)
    for row in data[7:]:
        row["contract"] = "NEXT"
    out = RegimeRuntime(specs(), config(continuousContractMethod="front-month-calendar-v1")).run(data)
    assert "contract_roll_reset" in out[7][VR_NAME]["reasons"]
    assert out[7][VR_NAME]["returnInput"]["value"] is None
    data[13]["split"] = True
    out = RegimeRuntime(specs(), config(continuousContractMethod="front-month-calendar-v1")).run(data)
    assert "unadjusted_corporate_action" in out[13][VR_NAME]["reasons"]


def test_adjustment_version_availability_and_retrospective_label_are_evidence():
    cfg = config(adjustmentMethod="back-adjusted", adjustmentVersion="v2", adjustmentRevisionAvailableAt="2026-02-01T00:00:00Z")
    data = rows(8)
    runtime = RegimeRuntime(specs(), cfg)
    assert runtime.push(data[0], decision_time=data[0]["barEnd"])[VR_NAME]["reason"] == "not_yet_available"
    out = RegimeRuntime(specs(), {**cfg, "snapshotMode": "retrospective"}).run(data)[-1][VR_NAME]
    assert out["snapshotMode"] == "retrospective"
    assert out["availableAt"] == "2026-01-02T14:38:00.000000Z"
    assert out["sourceRevisionAvailableAt"] == "2026-02-01T00:00:00.000000Z"
    assert out["actualPIT"] is False
    assert out["availabilityBasis"] == "logical_bar_close_retrospective_snapshot"


@pytest.mark.parametrize("change,path", [({"symbol": None}, "dataConfig.symbol"), ({"calendarVersion": ""}, "dataConfig.calendarVersion"),
    ({"extra": 1}, "dataConfig.extra"), ({"periodSeconds": True}, "dataConfig.periodSeconds"),
    ({"timezone": "not/a-zone"}, "dataConfig.timezone"), ({"priceField": "open"}, "dataConfig.priceField"),
    ({"adjustmentMethod": "split-adjusted"}, "dataConfig.adjustmentVersion")])
def test_data_config_validation_has_stable_path_and_code(change, path):
    with pytest.raises(RegimeRuntimeError) as exc:
        normalize_regime_data_config(config(**change))
    assert exc.value.path == path
    assert exc.value.code


def test_missing_continuity_evidence_is_invalid_not_an_assumed_minute():
    data = rows(8)
    del data[6]["sequence"]
    out = RegimeRuntime(specs(), config()).run(data)
    assert out[6][VR_NAME]["value"] is None
    assert "missing_continuity_evidence" in out[6][VR_NAME]["reasons"]
    assert out[7][VR_NAME]["returnInput"]["value"] is None


def test_data_and_policy_hashes_isolate_eth_rth_session_parameters():
    a = RegimeRuntime(specs(), config())
    b = RegimeRuntime(specs(), config(session="RTH"))
    c = RegimeRuntime(specs(boundary="carry"), config())
    assert len({a.config_hash, b.config_hash, c.config_hash}) == 3
    with pytest.raises(RegimeRuntimeError) as exc:
        b.restore(a.checkpoint())
    assert exc.value.code == "checkpoint_incompatible"


def test_checkpoint_rejects_unknown_versions_tampering_and_incompatible_parameters():
    runtime = RegimeRuntime(specs(), config())
    runtime.run(rows(8))
    saved = runtime.checkpoint()
    tampered = deepcopy(saved)
    tampered["previousPrice"] = 1
    with pytest.raises(RegimeRuntimeError):
        RegimeRuntime(specs(), config()).restore(tampered)
    for key in ("stateVersion", "algorithmVersion", "returnDefinition"):
        broken = deepcopy(saved)
        broken[key] = "unknown"
        with pytest.raises(RegimeRuntimeError) as exc:
            RegimeRuntime(specs(), config()).restore(broken)
        assert exc.value.code == "checkpoint_incompatible"
    with pytest.raises(RegimeRuntimeError):
        RegimeRuntime(specs(n=8), config()).restore(saved)


def test_state_remains_bounded_and_future_extension_preserves_prefix():
    data = rows(2000)
    short = RegimeRuntime(specs(delay=3), config()).run(data[:30])
    runtime = RegimeRuntime(specs(delay=3), config())
    long = runtime.run(data)
    assert short == long[:30]
    saved = runtime.checkpoint()
    assert len(saved["returns"]) == 4
    assert len(saved["seenEvents"]) == 8
    assert all(len(buffer) == 4 for buffer in saved["lagBuffers"].values())
    assert "prices" not in saved


@pytest.mark.parametrize("flag", ["split", "rollover"])
def test_corporate_action_change_on_duplicate_cannot_return_cached_valid_value(flag):
    runtime = RegimeRuntime(specs(), config())
    data = rows(6)
    assert runtime.run(data[:5])[-1][VR_NAME]["status"] == "valid"
    out = runtime.push({**data[4], flag: True})[VR_NAME]
    assert out["value"] is None
    assert "duplicate_conflict" in out["reasons"]
    assert runtime.checkpoint()["processedBars"] == 5
    assert runtime.checkpoint()["returns"] == []


def test_event_identity_cannot_be_reused_for_another_timestamp():
    runtime = RegimeRuntime(specs(), config())
    data = rows(8)
    for row in data:
        row["eventId"] = "SAME"
    runtime.push(data[0])
    out = runtime.push(data[1])[VR_NAME]
    assert out["value"] is None
    assert "duplicate_conflict" in out["reasons"]
    assert runtime.checkpoint()["processedBars"] == 1
    assert runtime.checkpoint()["lastEnd"].startswith("2026-01-02T14:31")


def test_late_prior_input_cannot_leak_into_earlier_decision_or_return_evidence():
    data = rows(12)
    data[4]["availableAt"] = "2026-01-02T15:00:00Z"
    runtime = RegimeRuntime(specs(), config())
    runtime.run(data[:5])
    before = runtime.checkpoint()
    out = runtime.push(data[5], decision_time=data[5]["barEnd"])[VR_NAME]
    assert out["reason"] == "not_yet_available"
    assert out["value"] is None
    assert out["returnInput"]["value"] is None
    assert runtime.checkpoint() == before


def test_lagged_rewarming_has_no_stale_bad_price_or_reset_reasons():
    data = rows(18)
    data[8]["close"] = 0
    out = RegimeRuntime(specs(delay=2), config()).run(data)
    assert out[8][VR_NAME]["reason"] == "non_positive_price"
    assert out[9][VR_NAME]["reason"] == "previous_price_invalid"
    assert out[10][VR_NAME]["reason"] == "insufficient_history"
    assert out[11][VR_NAME]["reason"] == "insufficient_history"


@pytest.mark.parametrize("field,value", [("timestampLabel", []), ("snapshotMode", {}), ("timestampLabel", True), ("snapshotMode", 1)])
def test_nonstring_enums_are_structured_errors(field, value):
    with pytest.raises(RegimeRuntimeError) as exc:
        normalize_regime_data_config(config(**{field: value}))
    assert exc.value.code == "unsupported_value"
    assert exc.value.path == f"dataConfig.{field}"


@pytest.mark.parametrize("problem", ["identity", "metadata", "out_of_order"])
def test_duplicate_after_any_reset_cannot_recover_a_stale_valid_output(problem):
    data = rows(10)
    runtime = RegimeRuntime(specs(), config())
    assert runtime.run(data[:7])[-1][VR_NAME]["status"] == "valid"
    bad = deepcopy(data[7])
    if problem == "identity":
        bad["symbol"] = "OTHER"
    elif problem == "metadata":
        del bad["sequence"]
    else:
        bad.update(barEnd="2026-01-01T00:00:00Z", availableAt="2026-01-01T00:00:00Z")
    assert runtime.push(bad)[VR_NAME]["value"] is None
    repeated = runtime.push(data[6])[VR_NAME]
    assert repeated["value"] is None
    assert repeated["reason"] == "duplicate_ignored"


def test_previous_bad_price_reason_wins_over_simultaneous_gap_reset():
    data = rows(9)
    data[5]["close"] = 0
    del data[6]
    out = RegimeRuntime(specs(), config()).run(data)
    assert out[6][VR_NAME]["reason"] == "previous_price_invalid"
    assert "discontinuity_reset" in out[6][VR_NAME]["reasons"]


def test_data_and_frame_schema_examples_match_runtime_and_closed_field_contract():
    from ati_shared_sdk.common.strategy_semantics.regime_runtime import REGIME_DATA_CONFIG_SCHEMA, REGIME_FRAME_SCHEMA
    assert REGIME_DATA_CONFIG_SCHEMA["additionalProperties"] is False
    assert REGIME_FRAME_SCHEMA["items"]["additionalProperties"] is True
    cfg = REGIME_DATA_CONFIG_SCHEMA["examples"][0]
    assert normalize_regime_data_config(cfg) == EXAMPLE_DATA_CONFIG
    assert set(cfg) <= set(REGIME_DATA_CONFIG_SCHEMA["properties"])
    assert set(REGIME_DATA_CONFIG_SCHEMA["required"]) <= set(cfg)
    for required in REGIME_DATA_CONFIG_SCHEMA["required"]:
        broken = {key: value for key, value in cfg.items() if key != required}
        with pytest.raises(RegimeRuntimeError) as exc:
            normalize_regime_data_config(broken)
        assert exc.value.path == f"dataConfig.{required}"
    with pytest.raises(RegimeRuntimeError) as exc:
        normalize_regime_data_config({**cfg, "undocumented": True})
    assert exc.value.code == "unknown_field"
    for frame in REGIME_FRAME_SCHEMA["examples"]:
        output = RegimeRuntime(specs(), cfg).run(frame)
        assert output[0][VR_NAME]["status"] == "warmup"
        assert output[0][VR_NAME]["reason"] == "insufficient_history"
        for row in frame:
            assert set(REGIME_FRAME_SCHEMA["items"]["required"]) <= set(row)
    assert json.loads(json.dumps(REGIME_FRAME_SCHEMA)) == REGIME_FRAME_SCHEMA


def test_conflicting_closure_aliases_cannot_override_a_false_source_flag():
    row = rows(1)[0]
    row["is_closed"] = False
    result = RegimeRuntime(specs(), config()).push(row)[VR_NAME]
    assert result["reason"] == "bar_not_closed"
