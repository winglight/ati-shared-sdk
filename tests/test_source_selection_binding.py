from copy import deepcopy
from datetime import timedelta

import pytest

from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
from ati_shared_sdk.common.historical_runtime.source_execution import require_execution
from ati_shared_sdk.common.source_selection_binding import SourceSelectionBinding
from ati_shared_sdk.common.source_scoring import SourceScoringContract, SourceScoreLedger
from test_source_execution_replay import contract, binding, ORIGIN
from test_source_scoring import contract as score_contract, O, D


def selected():
    return SourceSelectionBinding(policyHash='a'*64,selectionHash='b'*64,
        selectionId='train',stage='R05')


def execution(with_score=True):
    source=contract();history=binding(source)
    fields=dict(sourceExecutionContract=source,sourceExecutionHistoryBinding=history,
        initialCash=10000.,flattenAtEnd=False,commissionModel='cash_per_contract',
        commissionPerContract=.5,fillModel={'type':'bar_close'},sourceSelectionBinding=selected())
    if with_score:
        fields['sourceScoringContract']=SourceScoringContract(historyBindingHash=history.binding_hash,
            frozenAuthorizationHash='c'*64,authorizedReadStart=ORIGIN,historyOrigin=ORIGIN,
            authorizedReadEndExclusive=ORIGIN+timedelta(hours=2),scoreStart=ORIGIN+timedelta(hours=1),
            scoreEndExclusive=ORIGIN+timedelta(hours=2))
    return fields


def test_binding_is_typed_optional_and_requires_source_scoring():
    assert 'sourceSelectionBinding' not in HistoricalExecutionConfig().model_dump(mode='json')
    valid=HistoricalExecutionConfig(**execution())
    assert valid.sourceSelectionBinding==selected()
    with pytest.raises(ValueError,match='requires_scoring'):
        HistoricalExecutionConfig(**execution(False))
    with pytest.raises(ValueError,match='without_contract'):
        HistoricalExecutionConfig(sourceSelectionBinding=selected())


@pytest.mark.parametrize('field,value', [('policyHash','not-a-hash'),('selectionHash','bad'),
    ('selectionId',''),('stage','FINAL'),('schemaVersion','unregistered.v2')])
def test_binding_model_copy_does_not_bypass_validation(field,value):
    config=HistoricalExecutionConfig(**execution())
    config.sourceSelectionBinding=selected().model_copy(update={field:value})
    with pytest.raises(ValueError):
        require_execution(config)


def zero_bar(ledger,index,counts):
    ledger.before_bar(opened=O+index*D,closed=O+(index+1)*D,cash=10000.,mark=100.,
        position=None,point_value=2.)
    ledger.after_bar(closed=O+(index+1)*D,cash=10000.,equity=10000.,trades=[],
        emitted_signals=counts[0],entry_signals=counts[1],filled_orders=counts[2])


def test_prefix_activity_is_not_copied_to_window_and_old_checkpoint_is_unknown():
    ledger=SourceScoreLedger(score_contract())
    zero_bar(ledger,0,(7,7,7));zero_bar(ledger,1,(3,3,3))
    zero_bar(ledger,2,(0,0,0));zero_bar(ledger,3,(0,0,0))
    assert ledger.report()['activityCounts']=={'signals':0,'entrySignals':0,'filledOrders':0}
    restored=SourceScoreLedger.restore(ledger.snapshot(),score_contract())
    assert restored.report()==ledger.report()
    old=deepcopy(ledger.snapshot());old.pop('activityCounts')
    # Legacy observations are unknown, not invented zero activity.
    legacy=SourceScoreLedger.restore(old,score_contract())
    assert legacy.report()['activityCounts']=={'signals':None,'entrySignals':None,'filledOrders':None}


@pytest.mark.parametrize('bad', [True,-1,1.5,'1'])
def test_window_counts_reject_non_integer_or_negative_values(bad):
    ledger=SourceScoreLedger(score_contract())
    zero_bar(ledger,0,(0,0,0));zero_bar(ledger,1,(0,0,0))
    with pytest.raises(ValueError,match='activity_count_invalid'):
        zero_bar(ledger,2,(bad,0,0))
