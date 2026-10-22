"""Synthetic-only fixtures: none declares a real source, study or asset choice."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.microstructure_features import (
    CARRIER_FIELDS, CONDITIONAL_POPULATION, FEATURE_IDS, HORIZON, OBJECTIVE_ID,
    MicrostructureAdapter, MicrostructureFeatureState, MicrostructureNotReady,
    SourceContract, clock, event_rows, feature_receipts, required_source_fields,
    validate_event_dataset, validate_source_bar,
)
from ati_shared_sdk.common.ml_signal import content_hash

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
MINUTE = timedelta(minutes=1)


def calendar(day="2026-10-22", close=16):
    start = datetime.fromisoformat(day + "T09:30:00").replace(tzinfo=NY).astimezone(UTC)
    end = datetime.fromisoformat(day + f"T{close:02}:00:00").replace(tzinfo=NY).astimezone(UTC)
    return [{"date": day, "sessionOpen": start.isoformat(), "sessionClose": end.isoformat()}]


def config(cal=None, features=FEATURE_IDS, **changes):
    data = {
        "sourceRef": "a" * 64, "calendarRef": content_hash({"sessions": cal or calendar()}),
        "sourceContract": {
            "projectionProfile": "microstructure-minute-v1", "timestampConvention": "BAR_START",
            "timestampTimezone": "UTC", "barDurationSeconds": 60,
            "quoteAvailability": "BAR_COMPLETE_AVAILABLE_AT", "tradeAvailability": "BAR_COMPLETE_AVAILABLE_AT",
            "volumeScope": "EXCHANGE_ONLY", "finraVolumeScope": "FINRA_SEPARATE_NONOVERLAPPING",
            "tradeLocationScope": "EXCHANGE_PLUS_FINRA", "vwapScope": "EXCHANGE_ONLY", "clockEvidenceRef": "c" * 64,
        },
        "featureIds": features, "staleCapBars": 5, "neutralBandBps": 0,
        "zeroReturnPolicy": "EXCLUDE", "upAction": "BUY", "downAction": "SELL",
    }
    data.update(changes)
    return MicrostructureAdapter.model_validate(data)


def bars(cal=None, adapter=None, count=40, symbol="SPY"):
    cal = cal or calendar()
    adapter = adapter or config(cal)
    start = clock(cal[0]["sessionOpen"])
    return [
        {
            "timestamp": start + i * MINUTE, "end": start + (i + 1) * MINUTE,
            "symbol": symbol, "timeframe": "1m", "sourceContractRef": adapter.source_contract.ref,
            "quoteAvailableAt": start + (i + 1) * MINUTE,
            "tradeAvailableAt": start + (i + 1) * MINUTE,
            "close_bid_price": 99.0, "close_ask_price": 101.0,
            "close_bid_size": 300, "close_ask_size": 100, "nbbo_quote_count": 1,
            "trade_at_ask": 7, "trade_at_mid_ask": 2, "trade_at_bid": 3, "trade_at_bid_mid": 1,
            "volume": 10, "finra_volume": 5, "vwap": 100.0 + i / 100,
        }
        for i in range(count)
    ]


def features(rows=None, adapter=None, cal=None, **kwargs):
    cal = cal or calendar()
    adapter = adapter or config(cal)
    return list(feature_receipts(bars(cal, adapter) if rows is None else rows, calendar=cal, adapter=adapter, symbol="SPY", **kwargs))


def events(rows=None, adapter=None, cal=None, **kwargs):
    cal = cal or calendar()
    adapter = adapter or config(cal)
    return list(event_rows(bars(cal, adapter) if rows is None else rows, calendar=cal, adapter=adapter, symbol="SPY", **kwargs))


def test_four_hand_calculated_members_and_units():
    output = features()
    assert all(x["status"] == "NOT_READY" for x in output[:15])
    result = output[15]
    assert result["status"] == "OK"
    assert result["features"] == pytest.approx([0.02, 0.5, 0.5, 5 / 15])
    assert result["featureValues"]["microprice_dev"] == 0.5  # dollars, not bps
    assert result["featureAvailableAt"] == result["sourceBarEndTime"]
    assert not {"confidence", "signal", "action", "probability"} & result.keys()
    assert result["tradingAuthority"] == "NONE"


def test_quote_only_does_not_inherit_full_case_warmup_or_read_tape():
    adapter = config(features=FEATURE_IDS[:3])
    rows = bars(adapter=adapter, count=1)
    for key in (*CARRIER_FIELDS, "tradeAvailableAt", "vwap"):
        rows[0].pop(key, None)
    output = features(rows, adapter)[0]
    assert output["status"] == "OK"
    assert output["features"] == pytest.approx([0.02, 0.5, 0.5])


def test_carrier_is_ratio_of_sums_with_per_bar_volume_floor():
    adapter = config(features=("signed_vol_share_15m",), staleCapBars=None)
    rows = bars(adapter=adapter, count=16)
    for row in rows[:14]:
        for key in CARRIER_FIELDS:
            row[key] = 0
    rows[14].update(volume=3, finra_volume=2, trade_at_ask=4, trade_at_mid_ask=0, trade_at_bid=1, trade_at_bid_mid=0)
    # The empty bars contribute 1 each, not 0. Floor-after-sum would give 3/5.
    assert features(rows, adapter)[15]["features"] == pytest.approx([3 / 19])


def test_carrier_reads_only_past_window_not_current_tape():
    adapter = config(features=("signed_vol_share_15m",), staleCapBars=None)
    rows = bars(adapter=adapter, count=17)
    for key in (*CARRIER_FIELDS, "tradeAvailableAt"):
        rows[15][key] = "MUST_NOT_BE_READ_AS_CURRENT_FEATURE"
    output = features(rows, adapter)
    assert output[15]["status"] == "OK"
    assert output[16]["status"] == "NOT_READY"


def test_dependency_clocks_not_family_lag_prove_availability():
    adapter = config(features=("signed_vol_share_15m",), staleCapBars=None)
    rows = bars(adapter=adapter)
    rows[14]["tradeAvailableAt"] = rows[15]["end"] + timedelta(seconds=1)
    feature = features(rows, adapter)[15]
    assert clock(feature["decisionTime"]) == rows[14]["tradeAvailableAt"]
    assert events(rows, adapter)[15]["reasonCode"] == "NO_CAUSALLY_FILLABLE_ROWS"


@pytest.mark.parametrize("quote_late", [1, 60, 3600])
def test_positive_quote_publication_latency_does_not_silently_shift_entry(quote_late):
    adapter = config(features=("rel_spread_close",))
    rows = bars(adapter=adapter)
    for row in rows:
        row["quoteAvailableAt"] += timedelta(seconds=quote_late)
    assert features(rows, adapter)[0]["status"] == "OK"
    assert {e["reasonCode"] for e in events(rows, adapter)} == {"NO_CAUSALLY_FILLABLE_ROWS"}


@pytest.mark.parametrize("cut", [1, 5, 15, 16, 17, 39])
def test_batch_stream_page_parity(cut):
    rows = bars()
    def paged():
        yield from rows[:cut]
        yield from rows[cut:]
    assert features(paged()) == features(rows)
    assert events(paged()) == events(rows)


def test_future_perturbations_do_not_change_prefix_features_or_completed_targets():
    rows = bars(count=50)
    changed = deepcopy(rows)
    for row in changed[35:]:
        row.update(close_bid_price=1, close_ask_price=999, vwap=1e100, trade_at_ask=1e10)
    assert features(rows)[:35] == features(changed)[:35]
    assert events(rows)[:19] == events(changed)[:19]


@pytest.mark.parametrize("day,utc_hour", [("2026-03-06", 14), ("2026-03-09", 13), ("2026-10-30", 13), ("2026-11-02", 14)])
def test_explicit_utc_source_follows_frozen_rth_calendar_across_dst(day, utc_hour):
    cal = calendar(day)
    adapter = config(cal, features=("depth_imb",))
    assert clock(features(adapter=adapter, cal=cal)[0]["decisionTime"]).hour == utc_hour


def test_half_day_target_does_not_cross_close():
    cal = calendar("2026-11-27", close=13)
    adapter = config(cal, features=("depth_imb",))
    output = events(bars(cal, adapter, 210), adapter, cal)
    assert output[193]["status"] == "OK"
    assert clock(output[193]["targetObservationEndTime"]) == clock(cal[0]["sessionClose"])
    assert all(row["reasonCode"] == "TARGET_WINDOW_INCOMPLETE" for row in output[194:])


def test_exact_vwap_target_t1_t16_and_minimum_t17_availability():
    adapter = config(features=("rel_spread_close",))
    rows = bars(adapter=adapter)
    result = events(rows, adapter)[0]
    assert result["status"] == "OK"
    assert result["targetStartTime"] == rows[1]["timestamp"].isoformat()
    assert result["targetEndTime"] == rows[16]["timestamp"].isoformat()
    assert result["targetAvailableAt"] == rows[16]["end"].isoformat()
    assert result["forwardReturn"] == pytest.approx(rows[16]["vwap"] / rows[1]["vwap"] - 1)
    assert result["conditionalPopulation"] == CONDITIONAL_POPULATION
    assert result["label"] == 1 and result["directionClass"] == "UP"


@pytest.mark.parametrize("exit_price,reason,label", [(100.0, "NEUTRAL_RETURN_EXCLUDED", None), (100.05, "NEUTRAL_RETURN_EXCLUDED", None), (99.95, "NEUTRAL_RETURN_EXCLUDED", None), (100.050001, "CONDITIONAL_DIRECTION_LABEL_ONLY", 1), (99.949999, "CONDITIONAL_DIRECTION_LABEL_ONLY", 0)])
def test_neutral_band_includes_both_boundaries_and_zero(exit_price, reason, label):
    adapter = config(features=("depth_imb",), neutralBandBps=5)
    rows = bars(adapter=adapter)
    rows[1]["vwap"], rows[16]["vwap"] = 100.0, exit_price
    result = events(rows, adapter)[0]
    assert result["reasonCode"] == reason
    assert result["label"] == label


@pytest.mark.parametrize("index", [1, 16])
@pytest.mark.parametrize("bad", [None, 0, -1, True, "100", float("nan"), float("inf")])
def test_missing_or_malformed_vwap_leg_is_never_down(index, bad):
    adapter = config(features=("depth_imb",))
    rows = bars(adapter=adapter)
    rows[index]["vwap"] = bad
    result = events(rows, adapter)[0]
    assert result["status"] == "NOT_READY" and result["label"] is None


def test_exchange_zero_volume_is_not_a_fill_and_missing_intermediate_vwap_is_not_a_leg():
    adapter = config(features=("depth_imb",))
    rows = bars(adapter=adapter)
    rows[5]["vwap"] = None
    assert events(rows, adapter)[0]["status"] == "OK"
    rows[1]["volume"] = 0
    assert events(rows, adapter)[0]["reasonCode"] == "TARGET_VWAP_NO_EXCHANGE_TRADE"


def test_label_uses_actual_availability_and_fit_cutoff():
    adapter = config(features=("depth_imb",))
    rows = bars(adapter=adapter)
    rows[16]["tradeAvailableAt"] += timedelta(minutes=2)
    result = events(rows, adapter)[0]
    assert clock(result["targetAvailableAt"]) == rows[16]["tradeAvailableAt"]
    result = events(rows, adapter, fit_cutoff=rows[16]["end"])[0]
    assert result["reasonCode"] == "LABEL_NOT_AVAILABLE_AT_FIT_CUTOFF"


def test_missing_minute_is_not_a_shift_over_survivors():
    rows = bars()
    rows.pop(10)
    output = events(rows)
    assert all(row["status"] == "NOT_READY" for row in output)
    assert features(rows)[10]["reasonCode"] == "BAR_GRID_INCOMPLETE"


@pytest.mark.parametrize("key,value,reason", [
    ("close_bid_price", True, "SOURCE_NUMERIC_INVALID"),
    ("close_ask_price", float("inf"), "SOURCE_NUMERIC_INVALID"),
    ("close_bid_size", -1, "SOURCE_NUMERIC_INVALID"),
    ("nbbo_quote_count", 1.0, "QUOTE_COUNT_INVALID"),
    ("nbbo_quote_count", None, "SOURCE_FIELD_MISSING"),
    ("close_ask_price", 98, "CROSSED_QUOTE"),
    ("quoteAvailableAt", None, "SOURCE_AVAILABILITY_MISSING"),
    ("sourceContractRef", "d" * 64, "SOURCE_CONTRACT_BINDING_MISMATCH"),
    ("sourceRef", "d" * 64, "SOURCE_BINDING_MISMATCH"),
    ("symbol", "QQQ", "SOURCE_IDENTITY_MISMATCH"),
    ("timeframe", "15m", "SOURCE_IDENTITY_MISMATCH"),
])
def test_source_fail_closed(key, value, reason):
    adapter = config(features=("depth_imb",))
    rows = bars(adapter=adapter, count=1)
    rows[0][key] = value
    result = features(rows, adapter)[0]
    assert result["reasonCode"] == reason and result["features"] is None


def test_zero_depth_and_no_fallback_availability():
    adapter = config(features=("depth_imb",))
    rows = bars(adapter=adapter, count=1)
    rows[0].update(close_bid_size=0, close_ask_size=0)
    assert features(rows, adapter)[0]["reasonCode"] == "ZERO_QUOTE_DEPTH"
    rows = bars(adapter=adapter, count=1)
    rows[0]["availableAt"] = rows[0].pop("quoteAvailableAt")
    assert features(rows, adapter)[0]["reasonCode"] == "SOURCE_AVAILABILITY_MISSING"


def test_stale_cap_counts_consecutive_same_session_minutes():
    adapter = config(features=("depth_imb",), staleCapBars=5)
    rows = bars(adapter=adapter, count=8)
    for row in rows[1:7]:
        row["nbbo_quote_count"] = 0
    output = features(rows, adapter)
    assert all(row["status"] == "OK" for row in output[:6])
    assert output[6]["reasonCode"] == "STALE_QUOTE"
    assert output[7]["status"] == "OK"
    rows[0]["nbbo_quote_count"] = 0
    assert features(rows, adapter)[0]["reasonCode"] == "QUOTE_FRESHNESS_UNPROVEN"


@pytest.mark.parametrize("bad", [1234567890, True, "2026-10-22T09:30:00", datetime(2026, 10, 22), "2026-10-22T09:30:00-04:00"])
def test_no_naive_or_non_utc_source_clock(bad):
    with pytest.raises(MicrostructureNotReady):
        clock(bad)


@pytest.mark.parametrize("field", ["sourceContract", "neutralBandBps", "upAction", "downAction", "zeroReturnPolicy", "featureIds", "sourceRef", "calendarRef"])
def test_no_default_research_configuration(field):
    raw = config().model_dump(mode="json", by_alias=True)
    raw.pop(field)
    with pytest.raises(ValidationError):
        MicrostructureAdapter.model_validate(raw)
    assert features([], adapter=raw)[0]["reasonCode"] == "CONFIG_NOT_READY"


@pytest.mark.parametrize("bad", [True, "5", -1, float("nan"), float("inf")])
def test_invalid_band_rejected(bad):
    with pytest.raises(ValidationError):
        config(neutralBandBps=bad)


def test_quote_stale_policy_and_feature_selection_are_explicit():
    with pytest.raises(ValidationError):
        config(staleCapBars=None)
    with pytest.raises(ValidationError):
        config(features=())
    with pytest.raises(ValidationError):
        config(features=("depth_imb", "depth_imb"))
    with pytest.raises(ValidationError):
        config(zeroReturnPolicy="FLAT_CLASS")
    with pytest.raises(ValidationError):
        config(downAction="BUY")


@pytest.mark.parametrize("field", ["volumeScope", "finraVolumeScope", "tradeLocationScope", "vwapScope", "clockEvidenceRef", "timestampConvention"])
def test_unknown_provider_semantics_cannot_be_inferred(field):
    raw = config().source_contract.model_dump(mode="json", by_alias=True)
    raw[field] = "UNKNOWN"
    with pytest.raises(ValidationError):
        SourceContract.model_validate(raw)


def test_projection_is_selected_dependency_only():
    quote = required_source_fields(("depth_imb",), include_target=False)
    assert "nbbo_quote_count" in quote and "finra_volume" not in quote and "tradeAvailableAt" not in quote
    carrier = required_source_fields(("signed_vol_share_15m",))
    assert "volume" in carrier and "finra_volume" in carrier and "quoteAvailableAt" not in carrier
    assert "sourceContractRef" in carrier and "sourceRef" not in carrier


def test_source_contract_ref_is_not_circular_manifest_hash():
    adapter = config()
    row = bars(adapter=adapter, count=1)[0]
    assert "sourceRef" not in row
    assert validate_source_bar(row, symbol="SPY", source_contract=adapter.source_contract)
    changed = adapter.model_copy(update={"source_ref": "e" * 64})
    assert changed.source_contract.ref == adapter.source_contract.ref


def test_state_bounded_and_restarts_every_session():
    cal = calendar()
    adapter = config(cal)
    session = {"sessionId": cal[0]["date"], "start": clock(cal[0]["sessionOpen"]), "end": clock(cal[0]["sessionClose"])}
    state = MicrostructureFeatureState(session=session, adapter=adapter, symbol="SPY")
    for i, raw in enumerate(bars(cal, adapter, 390)):
        state.push(raw, source_index=i)
        assert len(state._past) <= 15
    cal2 = calendar("2026-10-23")
    combined = cal + cal2
    adapter = config(combined)
    output = features(bars(cal, adapter, 390) + bars(cal2, adapter, 40), adapter, combined)
    assert all(row["reasonCode"] == "CARRIER_WARMUP_INCOMPLETE" for row in output[390:405])
    assert output[405]["status"] == "OK"


def test_iterators_close_on_early_consumer_stop():
    closed = []
    def source():
        try:
            yield from bars()
        finally:
            closed.append(True)
    generator = event_rows(source(), calendar=calendar(), adapter=config(), symbol="SPY")
    next(generator)
    generator.close()
    assert closed == [True]


def dataset(adapter=None):
    adapter = adapter or config(features=("depth_imb",))
    return {
        "objectiveId": OBJECTIVE_ID, "labelAdapterRef": adapter.ref,
        "labelHorizon": HORIZON.copy(), "labelHorizonBars": None,
        "rows": [row for row in events(adapter=adapter) if row["status"] == "OK"],
    }, adapter


def test_dataset_contract_and_population_are_validated():
    data, adapter = dataset()
    validate_event_dataset(data, adapter=adapter)
    data["rows"][0]["conditionalPopulation"] = "UNCONDITIONAL"
    with pytest.raises(MicrostructureNotReady, match="DATASET_EVENT_ROW_INVALID"):
        validate_event_dataset(data, adapter=adapter)


@pytest.mark.parametrize("field,value", [("label", True), ("label", 0), ("directionClass", "FLAT"), ("neutralBandBps", True), ("forwardReturn", 0)])
def test_dataset_cannot_change_classes_or_neutral_policy(field, value):
    data, adapter = dataset()
    data["rows"][0][field] = value
    with pytest.raises(MicrostructureNotReady):
        validate_event_dataset(data, adapter=adapter)


def test_empty_dataset_and_mismatched_horizon_fail_closed():
    data, adapter = dataset()
    data["labelHorizonBars"] = 15
    with pytest.raises(MicrostructureNotReady, match="DATASET_LABEL_CONTRACT_MISMATCH"):
        validate_event_dataset(data, adapter=adapter)
    data["labelHorizonBars"] = None
    data["rows"] = []
    with pytest.raises(MicrostructureNotReady, match="NO_CAUSALLY_FILLABLE_ROWS"):
        validate_event_dataset(data, adapter=adapter)


@pytest.mark.parametrize("key", ["sourceBarStartTime", "sourceBarEndTime", "targetObservationEndTime"])
def test_dataset_requires_exact_source_interval_not_an_inferred_start(key):
    data, adapter = dataset()
    data["rows"][0][key] = clock(data["rows"][0][key]) + MINUTE
    with pytest.raises(MicrostructureNotReady):
        validate_event_dataset(data, adapter=adapter)


def test_event_stream_retains_only_seventeen_target_rows_and_does_not_resample():
    consumed = []
    def source():
        for row in bars(count=40):
            consumed.append(row)
            yield row
    stream = event_rows(source(), calendar=calendar(), adapter=config(), symbol="SPY")
    first = next(stream)
    assert len(consumed) == 17 and first["sourceBarIndex"] == 0
    remaining = list(stream)
    assert [row["sourceBarIndex"] for row in [first, *remaining]] == list(range(40))


def test_target_ignores_unrelated_future_quote_and_intermediate_tape():
    adapter = config(features=("depth_imb",))
    rows = bars(adapter=adapter)
    rows[16]["close_bid_price"] = None
    rows[5]["tradeAvailableAt"] = "not a dependency for decision zero"
    rows[5]["volume"] = None
    assert events(rows, adapter)[0]["status"] == "OK"


@pytest.mark.parametrize("mode", ["duplicate", "order", "incomplete_prefix"])
def test_noncanonical_source_sequence_fails_closed(mode):
    adapter = config(features=("depth_imb",))
    rows = bars(adapter=adapter)
    if mode == "duplicate":
        rows.insert(5, rows[4].copy())
    elif mode == "order":
        rows[4], rows[5] = rows[5], rows[4]
    else:
        rows.pop(0)
    output = features(rows, adapter)
    assert any(row["status"] == "NOT_READY" for row in output)
    assert all(row["status"] == "NOT_READY" for row in output[6:])


def test_public_state_does_not_bypass_identity_validation():
    cal, adapter = calendar(), config()
    session = {"sessionId": cal[0]["date"], "start": clock(cal[0]["sessionOpen"]), "end": clock(cal[0]["sessionClose"])}
    state = MicrostructureFeatureState(session=session, adapter=adapter, symbol="SPY")
    row = bars(adapter=adapter)[0]
    row["sourceRef"] = "e" * 64
    assert state.push(row, source_index=0)["reasonCode"] == "SOURCE_BINDING_MISMATCH"


def test_invalid_frozen_calendar_is_an_explicit_not_ready_receipt():
    adapter = config()
    result = features([], adapter, calendar("2026-10-23"))
    assert result[0]["reasonCode"] == "CALENDAR_BINDING_MISMATCH"
    cal = calendar()
    cal[0]["sessionOpen"] = "2026-10-22T13:31:00+00:00"
    adapter = config(cal)
    assert events([], adapter, cal)[0]["reasonCode"] == "SESSION_CALENDAR_INVALID"


def test_bypassed_model_copy_is_revalidated_and_huge_numbers_fail_closed():
    bad = config().model_copy(update={"neutral_band_bps": float("nan")})
    assert features([], bad)[0]["reasonCode"] == "CONFIG_NOT_READY"
    with pytest.raises(ValidationError):
        config(neutralBandBps=10 ** 1000)
    adapter = config(features=("depth_imb",))
    rows = bars(adapter=adapter, count=1)
    rows[0].update(close_bid_size=1e308, close_ask_size=1e308)
    assert features(rows, adapter)[0]["reasonCode"] == "SOURCE_NUMERIC_INVALID"


def test_closed_flag_and_availability_must_not_contradict_source_interval():
    adapter = config(features=("depth_imb",))
    rows = bars(adapter=adapter, count=1)
    rows[0]["quoteAvailableAt"] = rows[0]["timestamp"]
    assert features(rows, adapter)[0]["reasonCode"] == "SOURCE_AVAILABILITY_BEFORE_CLOSE"
    rows = bars(adapter=adapter, count=1)
    rows[0]["isClosed"] = False
    assert features(rows, adapter)[0]["reasonCode"] == "BAR_NOT_CLOSED"
