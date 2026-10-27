from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.historical_runtime.models import StudioBacktestExecutionConfig, ResearchObservedBarPolicy
from ati_shared_sdk.common.market_data.observed_bar_sessions import policy_for_request, strategy_windows, MARKER
from ati_shared_sdk.common.session_risk import historical_session_liquidation, SessionPolicyError


POLICY = {"schemaVersion": "research-observed-bar-days.v1", "timezone": "America/New_York", "flatTime": "03:00:00"}


def request():
    return SimpleNamespace(worker_context={"__cloudStudyOperationId__": "owned", "__cloudStudyDataPolicy__": MARKER},
        data_source=SimpleNamespace(type="market_data_service", require_complete_coverage=False),
        market_data_source_bindings={"MES|5m": {"sourceVersionId": "pinned"}},
        execution=StudioBacktestExecutionConfig(researchObservedBarPolicy=POLICY))


@pytest.mark.parametrize("fault", ["owner", "marker", "complete", "binding", "policy", "zone", "clock"])
def test_owned_observed_policy_fail_closed(fault):
    r = request()
    if fault == "owner": r.worker_context.pop("__cloudStudyOperationId__")
    elif fault == "marker": r.worker_context.pop("__cloudStudyDataPolicy__")
    elif fault == "complete": r.data_source.require_complete_coverage = True
    elif fault == "binding": r.market_data_source_bindings = {}
    elif fault == "policy": r.execution.researchObservedBarPolicy = None
    else:
        raw = deepcopy(POLICY)
        raw["timezone" if fault == "zone" else "flatTime"] = "unknown/zone" if fault == "zone" else "03:00:01"
        r.execution.researchObservedBarPolicy = raw
    with pytest.raises(ValueError): policy_for_request(r)


def test_policy_dto_is_optional_and_does_not_change_old_execution_serialization():
    raw = StudioBacktestExecutionConfig().model_dump(mode="json", by_alias=True)
    assert "researchObservedBarPolicy" not in raw
    r = request()
    assert policy_for_request(r) == POLICY
    assert r.execution.model_dump(mode="json")["researchObservedBarPolicy"] == POLICY
    assert ResearchObservedBarPolicy(**{**POLICY, "flatTime": None}).flatTime is None
    for patch in ({"timezone": "bad"}, {"flatTime": "03:00:01"}, {"flatTime": "25:00:00"}, {"unused": True}):
        with pytest.raises(ValueError): ResearchObservedBarPolicy(**{**POLICY, **patch})


def test_causal_exact_fixed_clock_uses_actual_open_and_missing_target_fails():
    windows = strategy_windows(POLICY, datetime(2025, 9, 1, 4, tzinfo=UTC), datetime(2025, 9, 2, 4, tzinfo=UTC),
        ["MES"], [{"forceCloseBeforeCloseMinutes": 5.}])
    entered = datetime(2025, 9, 1, 6, tzinfo=UTC)
    before = {"timestamp": datetime(2025, 9, 1, 6, 55, tzinfo=UTC), "open": 100., "close": 999.}
    options = dict(symbol="MES", force_close_before_close_minutes=5.)
    assert historical_session_liquidation(windows, before, "5m", entered, deadline_bar_open=True, **options) is None
    # Old exchange-close semantics still consume the completed prior close.
    assert historical_session_liquidation(windows, before, "5m", entered, **options)["price"] == 999.
    target = {"timestamp": datetime(2025, 9, 1, 7, tzinfo=UTC), "open": 101., "close": 888.}
    selected = historical_session_liquidation(windows, target, "5m", entered, deadline_bar_open=True, **options)
    assert selected["price"] == 101. and selected["priceSource"] == "open" and selected["timestamp"] == target["timestamp"]
    with pytest.raises(SessionPolicyError, match="no bar was available"):
        historical_session_liquidation(windows, {**target, "timestamp": target["timestamp"]+timedelta(minutes=5)},
            "5m", entered, deadline_bar_open=True, **options)


@pytest.mark.parametrize("offset", [0., 5.])
def test_zero_or_existing_offset_has_same_actual_flat_clock(offset):
    rows = strategy_windows(POLICY, datetime(2025, 11, 2, 4, tzinfo=UTC), datetime(2025, 11, 3, 5, tzinfo=UTC),
        ["MES"], [{"forceCloseBeforeCloseMinutes": offset}])
    bar = {"timestamp": datetime(2025, 11, 2, 8, tzinfo=UTC), "open": 105., "close": 999.}
    selected = historical_session_liquidation(rows, bar, "5m", datetime(2025,11,2,7,tzinfo=UTC),
        symbol="MES", force_close_before_close_minutes=offset, deadline_bar_open=True)
    assert selected["timestamp"] == bar["timestamp"] and selected["price"] == 105.



def default_request():
    r=request();r.market_data_source_bindings={}
    r.worker_context.update({k:'offline-fixture' for k in ('__cloudTenantId__','__cloudUserId__',
      '__cloudStudyId__','__cloudStudyEvaluationId__','__cloudStudyAttemptId__','__cloudStudyDataPolicyApprovalRef__')})
    return r


def test_owned_default_market_service_policy_does_not_require_auxiliary_registry():
    r=default_request()
    assert policy_for_request(r)==POLICY
    assert r.market_data_source_bindings=={}


@pytest.mark.parametrize('key',['__cloudTenantId__','__cloudUserId__','__cloudStudyId__',
  '__cloudStudyEvaluationId__','__cloudStudyAttemptId__','__cloudStudyDataPolicyApprovalRef__'])
def test_default_route_requires_complete_internal_study_identity(key):
    r=default_request();r.worker_context.pop(key)
    with pytest.raises(ValueError):policy_for_request(r)


@pytest.mark.parametrize('source',['uploaded_dataset','inline',None,'unknown'])
def test_default_observed_route_does_not_admit_non_market_sources(source):
    r=default_request();r.data_source.type=source
    with pytest.raises(ValueError):policy_for_request(r)


@pytest.mark.parametrize('bindings',[None,[],False,'',42])
def test_malformed_source_contract_cannot_select_default(bindings):
    r=default_request();r.market_data_source_bindings=bindings
    with pytest.raises(ValueError):policy_for_request(r)

@pytest.mark.asyncio
@pytest.mark.parametrize('manifest',[{}, {'sourceDatasetVersions':{'MES|5m':'v'}},
    {'sourceManifestHashes':{'MES|5m':'h'}}])
async def test_default_binding_still_requires_real_prepared_source_identity(manifest):
    from ati_shared_sdk.common.market_data.observed_bar_sessions import bind_prepared
    r=default_request();r.symbols=['MES'];r.timeframe='5m'
    with pytest.raises(ValueError,match='primary_source_missing'):
        await bind_prepared(r,manifest,None,params=[])
