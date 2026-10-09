from datetime import UTC, datetime, timedelta
import math
import pytest
from ati_shared_sdk.common.h1_ml_features import (
    H1_FEATURE_NAMES, batch_h1_candidate_features, stream_h1_candidate_features,
)


def fixture():
    rows = []; sessions = []; candidates = []
    for sid, minutes in enumerate((390, 210)):
        op = datetime(2023, 11, 22+sid*2, 14, 30, tzinfo=UTC)
        cl = op+timedelta(minutes=minutes)
        sessions.append({"sessionOpen": op.isoformat(), "sessionClose": cl.isoformat()})
        for i in range(minutes):
            price = 100+sid*40+i*.007+math.sin(i/11)*.05
            rows.append({"timestamp": op+timedelta(minutes=i), "open": price,
                         "high": price+.05, "low": price-.04, "close": price+.015,
                         "volume": 100+i})
        for i, side in ((100,"LONG"),(150,"SHORT")):
            candidates.append({"candidateId": f"{sid}-{side}", "side": side,
                "eventTime": op+timedelta(minutes=i), "availableAt": op+timedelta(minutes=i+5)})
    return rows, candidates, sessions


def run(fn, rows, candidates, sessions):
    return fn(rows, candidates=candidates, session_calendar=sessions)


def test_batch_stream_parity_direction_body_opening_and_early_close():
    rows, candidates, sessions = fixture()
    batch = run(batch_h1_candidate_features, rows, candidates, sessions)
    stream = run(stream_h1_candidate_features, rows, candidates, sessions)
    for a, b in zip(batch, stream, strict=True):
        assert tuple(a) == H1_FEATURE_NAMES
        assert a == pytest.approx(b, abs=1e-12)
    assert batch[0]["f_direction"] == 1 and batch[1]["f_direction"] == -1
    assert batch[1]["f_body_atr"] > 0  # raw body keeps its sign for shorts
    assert batch[0]["f_session_fraction"] == pytest.approx(105/390)
    assert batch[2]["f_session_fraction"] == pytest.approx(105/210)
    assert batch[2]["f_range_atr"] > 1  # opening range, not latest candle


@pytest.mark.parametrize("fn", [batch_h1_candidate_features, stream_h1_candidate_features])
def test_future_truncation_and_no_train_oos_backflow(fn):
    rows, candidates, sessions = fixture()
    full = run(fn, rows, candidates, sessions)
    cutoff = candidates[1]["availableAt"]
    prefix = [r for r in rows if r["timestamp"]+timedelta(minutes=1) <= cutoff]
    assert run(fn, prefix, candidates[:2], sessions) == full[:2]
    poisoned = [{**r,"high":r["high"]*3,"volume":r["volume"]*2} if r["timestamp"] >= cutoff else r for r in rows]
    assert run(fn, poisoned, candidates, sessions)[:2] == full[:2]


@pytest.mark.parametrize("fn", [batch_h1_candidate_features, stream_h1_candidate_features])
def test_missing_minute_and_wrong_clock_fail_closed(fn):
    rows, candidates, sessions = fixture()
    with pytest.raises(ValueError, match="causal_prefix_incomplete"):
        run(fn, rows[:104]+rows[105:], candidates, sessions)
    with pytest.raises(ValueError, match="clock_invalid"):
        run(fn, rows, [{**candidates[0], "eventTime":candidates[0]["eventTime"]+timedelta(seconds=1)}], sessions)
    with pytest.raises(ValueError, match="outside_bound_session"):
        run(fn, rows, candidates, sessions[1:])


@pytest.mark.parametrize("fn", [batch_h1_candidate_features, stream_h1_candidate_features])
def test_zero_current_range_and_missing_opening(fn):
    rows, candidates, sessions = fixture()
    for i in range(100,105):
        rows[i].update(open=101,high=101,low=101,close=101)
    assert run(fn, rows, candidates[:1], sessions)[0]["f_close_location"] == .5
    with pytest.raises(ValueError, match="causal_prefix_incomplete"):
        run(fn, rows[1:], candidates[:1], sessions)


@pytest.mark.parametrize("fn", [batch_h1_candidate_features, stream_h1_candidate_features])
def test_boundary_warmup_and_zero_volume(fn):
    rows, candidates, sessions = fixture()
    op = datetime.fromisoformat(sessions[0]["sessionOpen"])
    early = {"candidateId":"early", "side":"LONG", "eventTime":op+timedelta(minutes=15), "availableAt":op+timedelta(minutes=20)}
    assert all(v is None for v in run(fn, rows, [early], sessions)[0].values())
    zero = [{**r,"volume":0} for r in rows]
    assert all(v is None for v in run(fn, zero, candidates, sessions)[0].values())
    cl = datetime.fromisoformat(sessions[0]["sessionClose"])
    with pytest.raises(ValueError, match="closed_bar_unavailable"):
        run(fn, rows, [{"candidateId":"at-close", "side":"LONG", "eventTime":cl-timedelta(minutes=5), "availableAt":cl}], sessions)


@pytest.mark.parametrize("fn", [batch_h1_candidate_features, stream_h1_candidate_features])
def test_wrong_session_profile_fails_before_feature_evaluation(fn):
    rows, candidates, sessions = fixture()
    bad = [{**sessions[0], "sessionOpen": datetime.fromisoformat(sessions[0]["sessionOpen"])-timedelta(minutes=5)}]
    with pytest.raises(ValueError, match="profile_mismatch"):
        run(fn, rows, candidates, bad)


@pytest.mark.parametrize("fn", [batch_h1_candidate_features, stream_h1_candidate_features])
def test_missing_early_prefix_and_whole_session_cannot_certify_later_features(fn):
    rows, candidates, sessions = fixture()
    for incomplete in (rows[:50]+rows[51:],rows[390:]):
        with pytest.raises(ValueError,match="causal_prefix_incomplete"):
            run(fn,incomplete,candidates[2:],sessions)


@pytest.mark.parametrize("fn", [batch_h1_candidate_features, stream_h1_candidate_features])
@pytest.mark.parametrize("field",["isClosed","is_closed","closed","availableAt","available_at","end"])
def test_explicit_open_or_wrong_completion_clock_rejected(fn,field):
    rows,candidates,sessions=fixture()
    rows[50][field]=False if field in {"isClosed","is_closed","closed"} else rows[50]['timestamp']+timedelta(minutes=2)
    with pytest.raises(ValueError,match="not_closed|availability_invalid"):
        run(fn,rows,candidates,sessions)
