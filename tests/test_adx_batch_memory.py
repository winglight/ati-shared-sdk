"""Preserve the frozen batch oracle, including its noncausal seed backfill."""
from copy import deepcopy
from pathlib import Path
import random
import runpy
import tracemalloc
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.strategy_semantics.indicators import adx_series
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import adx, dmi

legacy = runpy.run_path(str(Path(__file__).parent/'fixtures/adx_v1_reference.py'))['adx_series']


def prices(count, shape):
    rng=random.Random(795)
    high,low,close=[],[],[]
    for index in range(count):
        value=100.0 + index*.01 + rng.random()
        if shape=='flat' or (shape=='late_seed' and index<80):value=100.0
        if shape=='large':value+=1e12
        h,l,c=value+1.0,value-1.0,value
        if shape=='seed_gaps' and index<24:h=None
        if shape=='later_gaps' and index%19==0:c=None
        high.append(h);low.append(l);close.append(c)
    return high,low,close


@pytest.mark.parametrize('shape',['random','flat','late_seed','seed_gaps','later_gaps','large'])
@pytest.mark.parametrize('count',[0,1,14,32,511])
@pytest.mark.parametrize('length,smoothing',[(-1,14),(0,0),(1,1),(4,9),(14,7),(14,14),(90,31),(500,700)])
def test_all_values_are_exactly_equal_to_the_frozen_batch_implementation(shape,count,length,smoothing):
    data=prices(count,shape);before=deepcopy(data)
    assert adx_series(*data,length,smoothing)==legacy(*data,length,smoothing)
    assert data==before


def test_legacy_seed_still_backfills_the_nominal_index_from_later_valid_dx():
    data=prices(200,'late_seed')
    plus,minus,values=adx_series(*data,4,9)
    assert values[12] is not None and plus[12]==minus[12]==0.0
    assert (plus,minus,values)==legacy(*data,4,9)


@pytest.mark.parametrize('shape',['random','late_seed','seed_gaps'])
def test_actual_dmi_and_adx_kernels_keep_all_output_ports(shape):
    high,low,close=prices(511,shape)
    inputs={'high':high,'low':low,'close':close}
    context=SimpleNamespace(replay_state=None)
    expected=legacy(high,low,close,14,7)
    assert dmi._compute(context,inputs,{'length':14,'smoothing':7})==dict(zip(('plusDi','minusDi','adx'),expected))
    assert adx._compute(context,inputs,{'length':14})=={'value':legacy(high,low,close,14,14)[2]}


def peak(function,data):
    tracemalloc.start()
    try:
        result=function(*data,14,14)
        memory=tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return result,memory


def test_full_result_is_retained_while_intermediate_peak_memory_is_reduced():
    data=prices(24000,'random')
    expected,old_peak=peak(legacy,data)
    actual,new_peak=peak(adx_series,data)
    assert actual==expected and all(len(column)==24000 for column in actual)
    assert new_peak<old_peak*.70,(new_peak,old_peak)
