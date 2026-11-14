from copy import deepcopy
from datetime import datetime, UTC
import pytest
from ati_shared_sdk.common.source_session_entry_budget import SourceSessionEntryBudget, ObservedStrategySessionEntryLimit
from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
from ati_shared_sdk.common.ml_canonical_contracts import StudioSimulationExecutionConfig

POLICY=dict(schemaVersion='strategy-session-entry-limit.v2',maxFilledEntriesPerSession=3,
            timezone='America/Chicago',sessionStartTime='17:00',instrumentId='future.MNQ')

@pytest.mark.parametrize('stamp,key',[
 ('2025-01-02T22:59:59Z','2025-01-01'),('2025-01-02T23:00:00Z','2025-01-02'),
 ('2025-06-02T21:59:59Z','2025-06-01'),('2025-06-02T22:00:00Z','2025-06-02'),
 ('2025-03-09T07:59:59Z','2025-03-08'),('2025-03-09T08:00:00Z','2025-03-08'),
 ('2025-11-02T06:30:00Z','2025-11-01'),('2025-11-02T07:30:00Z','2025-11-01'),
 ('2025-01-03T00:00:00Z','2025-01-02'),('2025-01-03T06:00:00Z','2025-01-02')])
def test_chicago_local_reset_not_utc_midnight_or_dst_fold(stamp,key):
    assert ObservedStrategySessionEntryLimit(**POLICY).session_key(stamp)==key


def test_no_calendar_import_or_holiday_authorization_needed(monkeypatch):
    import ati_shared_sdk.common.market_data.cme_calendar as cme
    monkeypatch.setattr(cme,'cme_equity_matching_sessions',lambda *a:pytest.fail('must not request calendar'))
    policy=ObservedStrategySessionEntryLimit(**POLICY)
    policy.require_window(['MNQ'],'2019-05-06T00:00:00Z','2026-01-01T00:00:00Z')
    ledger=SourceSessionEntryBudget(policy)
    assert ledger.snapshot()['firstFilledOrders']=={}  # no observed fill, no synthetic session
    assert ledger.record_fill('holiday-real-bar','2025-12-25T18:00:00Z',quantity=1)
    assert ledger.counts()=={'2025-12-24':1}


def test_first_actual_fill_only_partial_duplicate_cancel_checkpoint_and_reset():
    b=SourceSessionEntryBudget(POLICY);t='2025-01-02T23:00:00Z'
    assert b.reserve('cancel',t) and b.counts()=={}
    assert b.release('cancel')
    assert not b.record_fill('zero',t,quantity=0)
    assert b.reserve('one',t)
    assert b.record_fill('one',t,quantity=.4)
    assert not b.record_fill('one','2025-01-03T01:00:00Z',quantity=.6)
    assert not b.release('one')
    b=SourceSessionEntryBudget.restore(b.snapshot(),POLICY)
    for order in ['two','three']:
        assert b.reserve(order,t);assert b.record_fill(order,t,quantity=1)
    assert not b.has_capacity('2025-01-03T06:00:00Z')
    assert not b.reserve('four','2025-01-03T06:00:00Z')
    assert b.has_capacity('2025-01-03T23:00:00Z')
    assert b.counts()=={'2025-01-02':3}
    assert not b.record_fill('one','2025-01-03T23:00:00Z',quantity=1)
    assert b.counts()=={'2025-01-02':3}

@pytest.mark.parametrize('field,value',[('schemaVersion','source-session-entry-budget.v1'),('policyHash','0'*64),('firstFilledOrders',{'x':'not-a-date'})])
def test_checkpoint_tamper_rejected(field,value):
    b=SourceSessionEntryBudget(POLICY);snap=b.snapshot();snap[field]=value
    with pytest.raises(ValueError):SourceSessionEntryBudget.restore(snap,POLICY)

@pytest.mark.parametrize('model',[HistoricalExecutionConfig,StudioSimulationExecutionConfig])
def test_both_native_models_keep_typed_policy_and_legacy_absence(model):
    raw=model(strategySessionEntryLimit=POLICY).model_dump(mode='json',by_alias=True)
    assert raw['strategySessionEntryLimit']==POLICY
    assert 'strategySessionEntryLimit' not in model().model_dump(mode='json',by_alias=True)
    with pytest.raises(ValueError):model(strategySessionEntryLimit={**POLICY,'sessions':[]})
    with pytest.raises(ValueError):model(strategySessionEntryLimit={**POLICY,'maxFilledEntriesPerSession':True})

@pytest.mark.parametrize('reject_at_fill',[False,True])
@pytest.mark.parametrize('cross_midnight',[False,True])
@pytest.mark.parametrize('split',[False,True])
@pytest.mark.parametrize('daily_limit',[0,2])
def test_real_shared_replay_observed_budget_preserves_daily_risk_and_checkpoint(monkeypatch,split,daily_limit,cross_midnight,reject_at_fill):
    import test_source_session_entry_replay as original
    monkeypatch.setattr(original,'policy',lambda start,end,maximum=3: ObservedStrategySessionEntryLimit(**{**POLICY,'maxFilledEntriesPerSession':maximum}))
    # Existing native prepared-owner regression checks real fills, quantity=1,
    # account daily independence and pickle restore across a private batch.
    original.test_native_replay_counts_source_session_independent_of_account_daily(
        monkeypatch,split,daily_limit,cross_midnight,reject_at_fill)

@pytest.mark.parametrize('split',[False,True])
@pytest.mark.parametrize('new_period',[False,True])
def test_actual_next_observed_open_rechecks_new_session_capacity(monkeypatch,split,new_period):
    import test_next_observed_open as gap_fixture
    from ati_shared_sdk.common.historical_runtime import runner
    original=runner.HistoricalReplayRunner
    class ObservedBudgetRunner(original):
        def __init__(self,**kwargs):
            # Reuse the established real-row/real-price gap fixture, replacing
            # its calendar budget with v2 before native request validation.
            execution=deepcopy(kwargs['execution'])
            execution['strategySessionEntryLimit']={**POLICY,'maxFilledEntriesPerSession':1}
            super().__init__(**{**kwargs,'execution':execution})
    monkeypatch.setattr(runner,'HistoricalReplayRunner',ObservedBudgetRunner)
    gap_fixture.test_count_limit_checked_at_actual_open_not_signal_period('session',new_period,split)
