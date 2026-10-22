from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.ivu_session_features import (
    DirectionLabelSpec,
    IvuFeatureState,
    MinuteVolumeBar,
    PriceObservation,
    SessionSpec,
    compute_direction_label,
    compute_ivu_feature,
)

NY = ZoneInfo("America/New_York")


def session(day="2026-10-22", close=16, symbol="SPY"):
    return SessionSpec(
        symbol=symbol,
        sessionId=day,
        start=datetime.fromisoformat(day + "T09:30:00").replace(tzinfo=NY),
        end=datetime.fromisoformat(day + f"T{close:02}:00:00").replace(tzinfo=NY),
        sourceRef="a" * 64,
        calendarRef="b" * 64,
    )


def bars(s, volume=None):
    return [
        MinuteVolumeBar(
            symbol=s.symbol,
            sourceRef=s.source_ref,
            start=s.start + timedelta(minutes=i),
            end=s.start + timedelta(minutes=i + 1),
            availableAt=s.start + timedelta(minutes=i + 1),
            volume=float(volume if volume is not None else 10 if i < 30 else 2),
        )
        for i in range(360)
    ]


def run(rows, s=None, decision=None):
    s = s or session()
    return compute_ivu_feature(rows, spec=s, decision_time=decision or s.window_end)


def test_hand_calculation_and_non_signal_contract():
    s = session()
    result = run(bars(s))
    assert (result["numerator"], result["denominator"], result["value"]) == (300, 960, 0.3125)
    assert result["status"] == "OK"
    assert not {"confidence", "signal", "action", "probability"} & result.keys()
    assert result["tradingAuthority"] == "NONE"


@pytest.mark.parametrize("cut", [1, 29, 30, 179, 359])
def test_batch_stream_page_parity(cut):
    s = session()
    rows = bars(s)
    state = IvuFeatureState(s)
    for page in (rows[:cut], rows[cut:]):
        for row in page:
            state.push(row)
    assert state.receipt(s.window_end) == run(rows)


@pytest.mark.parametrize(
    "date,utc_hour",
    [("2026-03-06", 20), ("2026-03-09", 19), ("2026-10-30", 19), ("2026-11-02", 20)],
)
def test_dst(date, utc_hour):
    s = session(date)
    assert datetime.fromisoformat(run(bars(s), s)["featureAvailableAt"]).hour == utc_hour


@pytest.mark.parametrize(
    "case,reason",
    [
        ("missing", "MISSING_BAR"),
        ("duplicate", "DUPLICATE_BAR"),
        ("order", "BAR_ORDER_INVALID"),
        ("zero", "ZERO_DENOMINATOR"),
        ("source", "SOURCE_BINDING_MISMATCH"),
        ("symbol", "SOURCE_BINDING_MISMATCH"),
        ("late", "DATA_NOT_AVAILABLE"),
        ("early", "WINDOW_NOT_CLOSED"),
        ("expired", "ENTRY_WINDOW_EXPIRED"),
        ("half", "SESSION_WINDOW_UNAVAILABLE"),
        ("grid", "BAR_GRID_INVALID"),
        ("overflow", "INVALID_VOLUME_SUM"),
    ],
)
def test_fail_closed(case, reason):
    s = session(close=13 if case == "half" else 16)
    rows = bars(s, 0 if case == "zero" else 1e308 if case == "overflow" else None)
    decision = s.window_end
    if case == "missing":
        rows.pop()
    if case == "duplicate":
        rows.append(rows[-1])
    if case == "order":
        rows[3], rows[4] = rows[4], rows[3]
    if case == "source":
        rows[0] = rows[0].model_copy(update={"source_ref": "c" * 64})
    if case == "symbol":
        rows[0] = rows[0].model_copy(update={"symbol": "QQQ"})
    if case == "late":
        rows[-1] = rows[-1].model_copy(update={"available_at": s.window_end + timedelta(seconds=1)})
    if case == "early":
        decision -= timedelta(microseconds=1)
    if case == "expired":
        decision = s.exit_time
    if case == "grid":
        rows[0] = rows[0].model_copy(
            update={
                "start": rows[0].start + timedelta(seconds=1),
                "end": rows[0].end + timedelta(seconds=1),
            }
        )
    result = run(rows, s, decision)
    assert result["reasonCode"] == reason
    assert result["value"] is None and result["featureAvailableAt"] is None


def test_future_perturbation_and_late_asof():
    s = session()
    rows = bars(s)
    future = MinuteVolumeBar(
        symbol=s.symbol,
        sourceRef=s.source_ref,
        start=s.window_end,
        end=s.window_end + timedelta(minutes=1),
        availableAt=s.window_end + timedelta(minutes=1),
        volume=1e100,
    )
    assert run([*rows, future]) == run(rows)
    rows[-1] = rows[-1].model_copy(update={"available_at": s.window_end + timedelta(minutes=1)})
    assert run(rows)["status"] == "NOT_READY"
    assert run(rows, decision=s.window_end + timedelta(minutes=1))["value"] == 0.3125


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, True, "10"])
def test_invalid_volume(bad):
    s = session()
    raw = bars(s)[0].model_dump()
    raw["volume"] = bad
    with pytest.raises(ValidationError):
        MinuteVolumeBar.model_validate(raw)


@pytest.mark.parametrize(
    "bad", [1234567890, 1234567890000, datetime(2026, 10, 22, 9, 30), "2026-10-22T09:30:00"]
)
def test_bad_clock(bad):
    raw = session().model_dump()
    raw["start"] = bad
    with pytest.raises(ValidationError):
        SessionSpec.model_validate(raw)


def config(**changes):
    return DirectionLabelSpec(
        priceRule="ONE_MINUTE_OPEN_PROXY",
        zeroReturnPolicy="FLAT_CLASS",
        maxDataLatenessSeconds=120,
        **changes,
    )


def prices(s, end_price=101):
    return [
        PriceObservation(
            symbol=s.symbol,
            sourceRef=s.source_ref,
            eventTime=s.window_end + timedelta(minutes=i),
            availableAt=s.window_end + timedelta(minutes=i + 1),
            price=float(end_price if i == 25 else 100),
            priceRule="ONE_MINUTE_OPEN_PROXY",
        )
        for i in range(1, 26)
    ]


def label(rows=None, s=None, spec=None, **kw):
    s = s or session()
    args = dict(
        session=s,
        spec=spec or config(),
        decision_time=s.window_end,
        feature_available_at=s.window_end,
        fit_cutoff=s.exit_time + timedelta(minutes=1),
    )
    args.update(kw)
    return compute_direction_label(rows if rows is not None else prices(s), **args)


@pytest.mark.parametrize("end,expected", [(101, "UP"), (99, "DOWN"), (100, "FLAT")])
def test_direction_label(end, expected):
    s = session()
    r = label(prices(s, end))
    assert r["label"] == expected and r["status"] == "OK"
    assert r["entryTime"].endswith("19:31:00+00:00") and r["exitTime"].endswith("19:55:00+00:00")
    assert r["targetAvailableAt"].endswith("19:56:00+00:00")
    assert not {"confidence", "signal", "action", "probability", "netReturn"} & r.keys()


def test_missing_spec_and_required_fields():
    s = session()
    assert (
        compute_direction_label(
            [],
            session=s,
            spec=None,
            decision_time=s.window_end,
            feature_available_at=s.window_end,
            fit_cutoff=s.exit_time,
        )["reasonCode"]
        == "LABEL_SPEC_NOT_FROZEN"
    )
    with pytest.raises(ValidationError):
        DirectionLabelSpec()


@pytest.mark.parametrize(
    "case,reason",
    [
        ("gap", "PRICE_GRID_INCOMPLETE"),
        ("duplicate", "PRICE_ORDER_OR_DUPLICATE"),
        ("source", "PRICE_BINDING_MISMATCH"),
        ("noexit", "TARGET_PRICE_UNAVAILABLE"),
        ("earlycutoff", "LABEL_NOT_AVAILABLE_AT_FIT_CUTOFF"),
        ("late", "DATA_LATENESS_EXCEEDED"),
        ("badfeature", "FEATURE_DECISION_CLOCK_INVALID"),
        ("zeroexclude", "ZERO_RETURN_EXCLUDED"),
        ("executable", "PRICE_RULE_NOT_IMPLEMENTED"),
    ],
)
def test_label_fail_closed(case, reason):
    s = session()
    rows = prices(s, 100 if case == "zeroexclude" else 101)
    args = {}
    if case == "gap":
        rows.pop(3)
    if case == "duplicate":
        rows.insert(2, rows[1])
    if case == "source":
        rows[0] = rows[0].model_copy(update={"source_ref": "c" * 64})
    if case == "noexit":
        rows.pop()
    if case == "earlycutoff":
        args["fit_cutoff"] = s.exit_time
    if case == "late":
        args["decision_time"] = s.window_end + timedelta(minutes=3)
    if case == "badfeature":
        args["feature_available_at"] = s.window_end + timedelta(seconds=1)
    if case == "zeroexclude":
        args["spec"] = config().model_copy(update={"zero_return_policy": "EXCLUDE"})
    if case == "executable":
        args["spec"] = config().model_copy(update={"price_rule": "EXECUTABLE_EVENT"})
    assert label(rows, **args)["reasonCode"] == reason


def test_delayed_entry_actual_target_bounds():
    s = session()
    r = label(decision_time=s.window_end + timedelta(minutes=1))
    assert r["entryTime"].endswith("19:32:00+00:00")
    assert r["exitTime"].endswith("19:55:00+00:00")
