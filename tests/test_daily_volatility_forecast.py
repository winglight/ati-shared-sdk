"""Synthetic engineering fixtures only; no fitted models or real market data."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import math
import pytest
from ati_shared_sdk.common.ml_forecast import (
    ForecastReceipt,
    Session,
    SessionSchedule,
    validate_forecast_context,
)
from ati_shared_sdk.common.daily_volatility import (
    ForecastBar,
    HarBundle,
    materialize_daily_rv,
    forecast_daily_rv,
    forecast_report,
)

NY = ZoneInfo("America/New_York")
UTC = timezone.utc


def session(day="2026-10-20", close=16):
    return Session(
        sessionId=day,
        start=datetime.fromisoformat(day).replace(hour=9, minute=30, tzinfo=NY),
        end=datetime.fromisoformat(day).replace(hour=close, tzinfo=NY),
    )


def schedule():
    # Explicit synthetic calendar; never used as an exchange holiday authority.
    days = [
        "2026-09-21",
        "2026-09-22",
        "2026-09-23",
        "2026-09-24",
        "2026-09-25",
        "2026-09-28",
        "2026-09-29",
        "2026-09-30",
        "2026-10-01",
        "2026-10-02",
        "2026-10-05",
        "2026-10-06",
        "2026-10-07",
        "2026-10-08",
        "2026-10-09",
        "2026-10-12",
        "2026-10-13",
        "2026-10-14",
        "2026-10-15",
        "2026-10-16",
        "2026-10-19",
        "2026-10-20",
        "2026-10-21",
        "2026-10-22",
    ]
    return SessionSchedule(
        calendarVersion="SYNTHETIC-CALENDAR-v1", sessions=tuple(session(d) for d in days)
    )


def bars(s=None, jump=1.0):
    s = s or session()
    return tuple(
        ForecastBar(
            symbol="MES",
            contractId="SYNTHETIC-MES",
            start=s.start + timedelta(minutes=5 * i),
            end=s.start + timedelta(minutes=5 * (i + 1)),
            availableAt=s.start + timedelta(minutes=5 * (i + 1), seconds=1),
            close=100 * jump * math.exp(i * 0.001),
            closed=True,
        )
        for i in range(int((s.end - s.start).total_seconds() / 300))
    )


def rv(s=None, rows=None):
    s = s or session()
    return materialize_daily_rv(
        bars(s) if rows is None else rows,
        symbol="MES",
        session=s,
        as_of=s.end + timedelta(seconds=2),
        data_version="synthetic-v1",
    )


def bundle(**kw):
    return HarBundle(
        **dict(
            dict(
                symbol="MES",
                coefficients=(0.0, 0.5, 0.3, 0.2),
                epsilon=1e-12,
                fitCutoff=datetime(2026, 9, 1, tzinfo=UTC),
                coefficientSource="SYNTHETIC_FIXTURE",
            ),
            **kw,
        )
    )


def prediction(history=None, sch=None, b=None, **kw):
    sch = sch or schedule()
    source = sch.sessions[21]
    return forecast_daily_rv(
        tuple(rv(s) for s in sch.sessions[:22]) if history is None else history,
        schedule=sch,
        source_session_id=source.session_id,
        bundle=b or bundle(),
        decision_time=kw.get("decision_time", source.end + timedelta(seconds=3)),
        available_at=kw.get("available_at", source.end + timedelta(seconds=4)),
    )


def changed(model, **updates):
    return type(model).model_validate(dict(model.model_dump(by_alias=True), **updates))


def test_complete_hand_calculated_rv_and_end_to_end_report():
    d = rv()
    assert d.status == "OK"
    assert d.expected_bars == 78
    assert d.value == pytest.approx(77 * 0.001**2, rel=1e-10)
    p = prediction()
    assert p.value == pytest.approx(d.value)
    assert not p.floor_applied
    report = forecast_report((p,))
    assert report["forecastCount"] == 1
    assert (
        report["economicEvaluation"] == "NOT_APPLICABLE"
        and report["qualityEvaluation"] == "NOT_EVALUATED"
    )
    assert "signal" not in report["rows"][0] and "confidence" not in report["rows"][0]
    validate_forecast_context(
        p, schedule=schedule(), symbol="MES", model_bundle_ref=bundle().ref, now=p.available_at
    )


def test_half_day_and_dst_offsets():
    half = session("2026-11-27", 13)
    assert rv(half).expected_bars == 42
    assert rv(half).value == pytest.approx(41 * 0.001**2)
    assert session("2026-10-30").start.astimezone(UTC).hour == 13
    assert session("2026-11-02").start.astimezone(UTC).hour == 14
    for s in (session("2026-10-30"), session("2026-11-02")):
        assert rv(s).status == "OK"


def test_no_overnight_jump_in_rv():
    assert rv(rows=bars(jump=100)).value == pytest.approx(rv().value, rel=1e-10)


@pytest.mark.parametrize(
    "mutation,reason",
    [
        (lambda b: b[:-1], "INCOMPLETE_COVERAGE"),
        (lambda b: b + (b[0],), "DUPLICATE_BAR"),
        (
            lambda b: b[:20] + (changed(b[20], contractId="other"),) + b[21:],
            "ROLLOVER_WITHIN_SESSION",
        ),
        (lambda b: (changed(b[0], symbol="MNQ"),) + b[1:], "SYMBOL_MISMATCH"),
        (
            lambda b: b[:-1]
            + (changed(b[-1], availableAt=b[-1].available_at + timedelta(minutes=1)),),
            "INCOMPLETE_COVERAGE",
        ),
    ],
)
def test_exclude_bad_sessions(mutation, reason):
    r = rv(rows=mutation(bars()))
    assert r.status == "NOT_READY" and r.value is None and r.reason_code == reason


def test_bar_order_does_not_change_rv_or_input_hash():
    assert rv(rows=tuple(reversed(bars()))) == rv()


def test_future_bar_cannot_change_asof_result():
    s = session()
    a = rv(rows=bars()[:-1])
    future = changed(bars()[-1], availableAt=s.end + timedelta(days=1), close=999.0)
    assert rv(rows=bars()[:-1] + (future,)) == a


@pytest.mark.parametrize("v", [True, "100", 0, -1, float("nan"), float("inf")])
def test_invalid_price(v):
    with pytest.raises(ValueError):
        changed(bars()[0], close=v)


@pytest.mark.parametrize("v", [False, 1, "true"])
def test_bar_must_be_explicitly_closed(v):
    with pytest.raises(ValueError):
        changed(bars()[0], closed=v)


@pytest.mark.parametrize("v", [None, 3, True, datetime(2026, 10, 20, 20)])
def test_invalid_timestamp(v):
    with pytest.raises(ValueError):
        changed(bars()[0], availableAt=v)


def test_window_must_cover_22_consecutive_sessions():
    h = tuple(rv(s) for s in schedule().sessions[:22])
    p = prediction(h[1:])
    assert p.status == "NOT_READY" and p.reason_code == "INSUFFICIENT_COMPLETE_SESSIONS"
    h2 = h[:3] + (rv(h[3].session, rows=bars(h[3].session)[:-1]),) + h[4:]
    assert prediction(h2).reason_code == "INCOMPLETE_HISTORY"
    assert prediction(h + (h[0],)).reason_code == "DUPLICATE_SESSION"


def test_future_history_invariance_and_no_future_available_join():
    sch = schedule()
    h = tuple(rv(s) for s in sch.sessions[:22])
    before = prediction(h)
    assert prediction(h + (rv(sch.sessions[22]),)) == before
    future = changed(h[-1], asOf=sch.sessions[22].end)
    assert prediction(h[:-1] + (future,)).reason_code == "INSUFFICIENT_COMPLETE_SESSIONS"


def test_no_cross_asset_or_data_version():
    h = tuple(rv(s) for s in schedule().sessions[:22])
    assert prediction(h[:-1] + (changed(h[-1], symbol="MNQ"),)).reason_code == "SYMBOL_MISMATCH"
    assert (
        prediction(h[:-1] + (changed(h[-1], dataVersion="v2"),)).reason_code
        == "DATA_VERSION_MISMATCH"
    )


def test_floor_provenance_in_receipt_and_report():
    p = prediction(b=bundle(coefficients=(-1.0, 0.0, 0.0, 0.0)))
    assert p.raw_value == -1 and p.value == p.epsilon and p.floor_applied is True
    r = forecast_report((p,))
    assert r["floorAppliedCount"] == r["negativeRawCount"] == 1
    with pytest.raises(ValueError):
        changed(p, rawValue=1.0)
    with pytest.raises(ValueError):
        changed(p, floorApplied=False)


def test_publish_strictly_before_next_session():
    target = schedule().sessions[22]
    with pytest.raises(ValueError):
        prediction(available_at=target.start)
    with pytest.raises(ValueError):
        prediction(available_at=target.start + timedelta(seconds=1))
    with pytest.raises(ValueError):
        prediction(b=bundle(fitCutoff=target.start))


def test_context_expiry_symbol_model_calendar_and_target():
    p = prediction()
    args = dict(
        schedule=schedule(), symbol="MES", model_bundle_ref=bundle().ref, now=p.available_at
    )
    for k, v in [
        ("symbol", "MNQ"),
        ("model_bundle_ref", "a" * 64),
        ("now", p.valid_until),
        ("now", p.available_at - timedelta(seconds=1)),
        ("schedule", changed(schedule(), calendarVersion="other")),
    ]:
        with pytest.raises(ValueError):
            validate_forecast_context(p, **dict(args, **{k: v}))
    wrong = changed(p, targetSession=schedule().sessions[23])
    with pytest.raises(ValueError):
        validate_forecast_context(wrong, **args)


def test_wrong_units_confidence_action_rejected():
    p = prediction()
    for k, v in [
        ("unit", "PROBABILITY"),
        ("confidence", 0.002),
        ("action", "BUY"),
        ("rawValue", float("nan")),
        ("value", True),
    ]:
        with pytest.raises(ValueError):
            changed(p, **{k: v})


def test_report_keeps_exclusions_distinct_and_rejects_duplicates():
    p = prediction(())
    assert p.value is None
    r = forecast_report((p,))
    assert r["forecastCount"] == 0 and r["exclusions"]["INSUFFICIENT_COMPLETE_SESSIONS"] == 1
    with pytest.raises(ValueError):
        forecast_report((p, p))


def test_serialized_roundtrip():
    p = prediction()
    assert ForecastReceipt.model_validate_json(p.model_dump_json(by_alias=True)) == p


def test_calendar_does_not_infer_missing_days_or_accept_wrong_session_boundaries():
    s = session()
    with pytest.raises(ValueError):
        changed(s, start=s.start + timedelta(minutes=5))
    with pytest.raises(ValueError):
        changed(s, sessionId="not-the-date")
    with pytest.raises(ValueError):
        changed(schedule(), sessions=(s, s))


def test_contract_reference_and_source_feature_time_binding():
    p = prediction()
    with pytest.raises(ValueError):
        changed(p, forecastContractRef="f" * 64)
    wrong = changed(p, featureAsOf=p.feature_as_of - timedelta(days=1))
    with pytest.raises(ValueError):
        validate_forecast_context(
            wrong,
            schedule=schedule(),
            symbol="MES",
            model_bundle_ref=bundle().ref,
            now=p.available_at,
        )


def test_nonfinite_and_unrepresentable_frozen_parameters():
    for v in (float("nan"), float("inf"), 10**1000, True):
        with pytest.raises(ValueError):
            bundle(coefficients=(v, 0.0, 0.0, 0.0))
        with pytest.raises(ValueError):
            bundle(epsilon=v)


def test_numeric_failure_is_not_zero_or_quality_failure():
    sch = schedule()
    history = tuple(changed(rv(s), value=1e308) for s in sch.sessions[:22])
    p = prediction(history, b=bundle(coefficients=(0.0, 1e308, 0.0, 0.0)))
    assert p.status == "ERROR" and p.reason_code == "NUMERIC_FAILURE" and p.value is None
    assert forecast_report((p,))["forecastCount"] == 0


def test_nonconstant_rv_confirms_exact_1_5_22_features():
    history = tuple(
        changed(rv(s), value=float(i + 1)) for i, s in enumerate(schedule().sessions[:22])
    )
    p = prediction(history, b=bundle(coefficients=(1.0, 2.0, 3.0, 4.0)))
    assert p.raw_value == 1 + 2 * 22 + 3 * 20 + 4 * 11.5 == 151


def test_forecast_receipt_cannot_parse_as_signal_receipt():
    from ati_shared_sdk.common.ml_signal import MlSignalReceipt

    with pytest.raises(ValueError):
        MlSignalReceipt.model_validate(prediction().model_dump(by_alias=True))
