from copy import deepcopy

import pytest

from ati_shared_sdk.common.market_data.preparation_progress import prepared_manifest_total_rows


def manifest(**patch):
    return {'referencePreparationComplete': True, 'datasets': [('MNQ', '1m'), ('MNQ', '1d')],
            'datasetRowCounts': {'MNQ|1m': 2670862, 'MNQ|1d': 1305}, **patch}


def test_total_uses_complete_dataset_counts_once_without_mutating_manifest():
    value=manifest()
    before=deepcopy(value)
    assert prepared_manifest_total_rows(value)==2672167
    assert value==before
    # Repeated subscriptions do not duplicate a dataset's rows.
    value['datasets'].append(('MNQ','1m'))
    assert prepared_manifest_total_rows(value)==2672167


def test_empty_complete_dataset_is_known_zero_not_pending():
    assert prepared_manifest_total_rows(manifest(datasetRowCounts={'MNQ|1m':0,'MNQ|1d':0}))==0


@pytest.mark.parametrize('patch',[
    {'referencePreparationComplete':False}, {'referencePreparationComplete':1},
    {'datasetRowCounts':None}, {'datasetRowCounts':{'MNQ|1m':42}},
    {'datasetRowCounts':{'MNQ|1m':42,'MNQ|1d':True}},
    {'datasetRowCounts':{'MNQ|1m':42,'MNQ|1d':-1}},
    {'datasetRowCounts':{'MNQ|1m':42,'MNQ|1d':1.0}},
    {'datasetRowCounts':{'MNQ|1m':42,'MNQ|1d':'1'}},
    {'datasetRowCounts':{'MNQ|1m':42,'MNQ|1d':1,'other':100}},
    {'datasets':[]}, {'datasets':[('MNQ',)]},
])
def test_incomplete_or_invalid_counts_never_invent_a_total(patch):
    assert prepared_manifest_total_rows(manifest(**patch)) is None
