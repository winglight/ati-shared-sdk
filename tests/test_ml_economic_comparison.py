import pytest
from ati_shared_sdk.common.ml_economic_comparison import paired_net_comparison


def test_paired_constant_gain_has_positive_lower_and_zero_gain_rejected():
    baseline={f'{i:04}':(-1.)**i*10 for i in range(300)}
    candidate={k:v+2 for k,v in baseline.items()}
    out=paired_net_comparison(candidate,baseline)
    assert out['passed'] and out['simultaneousLowerUsd']==pytest.approx(2)
    assert not paired_net_comparison(baseline,baseline)['passed']
    assert not paired_net_comparison(baseline,candidate)['passed']


def test_alignment_and_sample_count_are_required():
    with pytest.raises(ValueError):paired_net_comparison({'a':1},{'b':1})
    with pytest.raises(ValueError):paired_net_comparison({'a':1},{'a':1})
