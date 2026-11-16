"""Synthetic source fee accounting; actual registered IB economics, no private graph."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
import hashlib
import json
import pytest
from ati_shared_sdk.common.source_scoring import SourceScoringContract, SourceScoreLedger
from ati_shared_sdk.common.source_execution_contract import SourceExecutionContract, SOURCE_HASH, SOURCE_CODE_HASH
from ati_shared_sdk.common.source_execution_fees import SourceExecutionFeeOverride, fee_override_per_side
from ati_shared_sdk.common.execution_templates import resolve_fee_profile

O=datetime(2024,1,2,tzinfo=UTC); D=timedelta(minutes=5)

def override(symbol='MNQ'):
    source=SourceExecutionContract(sourceHash=SOURCE_HASH,sourceCodeHash=SOURCE_CODE_HASH,instrumentId='future.'+symbol)
    profile=resolve_fee_profile('fee_profile.ibkr_default.v2')
    return SourceExecutionFeeOverride(sourceContractHash=source.contract_hash,instrumentId=source.instrumentId,
        feeProfileId=profile.fee_profile_id,feeProfileVersion=profile.version,feeProfileHash=profile.profile_hash)

def contract(fee=None, *, start=2, end=4):
    return SourceScoringContract(historyBindingHash='a'*64,frozenAuthorizationHash='b'*64,
        authorizedReadStart=O,authorizedReadEndExclusive=O+end*D,historyOrigin=O,
        scoreStart=O+start*D,scoreEndExclusive=O+end*D,
        **({'sourceFeeOverrideHash':fee.override_hash} if fee is not None else {}))

def bar(s,i,*,cash,equity,mark=100,p=None,trades=(),newfee=0,counts=None):
    s.before_bar(opened=O+i*D,closed=O+(i+1)*D,cash=cash,mark=mark,position=p,point_value=2)
    s.after_bar(closed=O+(i+1)*D,cash=cash,equity=equity,trades=trades,new_entry_commission=newfee,**(counts or {}))

def test_legacy_contract_hash_and_checkpoint_absence():
    c=contract(); raw=c.model_dump(mode='json')
    assert 'sourceFeeOverrideHash' not in raw
    assert c.contract_hash=='308277367761c89bfdb88589b2595455f7d4fd83b7b8847eff79d2579df2ab6a' # SDK 2351 baseline
    assert c.contract_hash==hashlib.sha256(json.dumps(raw,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    assert SourceScoreLedger.restore(SourceScoreLedger(c).snapshot(),c).snapshot()==SourceScoreLedger(c).snapshot()

@pytest.mark.parametrize('symbol',['MNQ','NQ'])
@pytest.mark.parametrize('side,mark',[('LONG',110),('SHORT',90)])
def test_registered_fee_carry_actual_window_and_restore(symbol,side,mark):
    ov=override(symbol);fee=fee_override_per_side(ov);c=contract(ov)
    s=SourceScoreLedger(c,fee_override=ov)
    p=NS(entry_time=O,entry_price=100,quantity=1,side=side,entry_order={'sourceEntryCommissionPaid':fee})
    bar(s,0,cash=10000-fee,equity=10000-fee,p=p)
    bar(s,1,cash=10000-fee,equity=10010-fee,p=p)
    s.before_bar(opened=O+2*D,closed=O+3*D,cash=10000-fee,mark=mark,position=p,point_value=2)
    trade=NS(entry_time=O,exit_time=O+3*D,side=side,pnl=30-2*fee,commission=2*fee)
    s.after_bar(closed=O+3*D,cash=10030-2*fee,equity=10030-2*fee,trades=[trade],filled_orders=1,entry_signals=0,emitted_signals=0)
    restored=SourceScoreLedger.restore(s.snapshot(),c,fee_override=ov)
    for ledger in (s,restored):bar(ledger,3,cash=10030-2*fee,equity=10030-2*fee)
    assert restored.report()==s.report()
    assert s.report()['netPnl']==pytest.approx(10-fee)
    assert s.report()['windowCommission']==pytest.approx(fee)
    assert trade.pnl==30-2*fee
    for fault in ('wrong_fee','wrong_count'):
        snap=s.snapshot()
        if fault=='wrong_fee':snap['windowCommission']+=.01
        else:snap['activityCounts']['filledOrders']=2
        with pytest.raises(ValueError):SourceScoreLedger.restore(snap,c,fee_override=ov)

def test_override_identity_cannot_be_omitted_or_replaced():
    ov=override();c=contract(ov)
    with pytest.raises(ValueError):SourceScoreLedger(c)
    with pytest.raises(ValueError):SourceScoreLedger(contract(),fee_override=ov)
    with pytest.raises(ValueError):SourceScoreLedger(c,fee_override=override('NQ'))
    old=SourceScoreLedger(contract()).snapshot()
    with pytest.raises(ValueError):SourceScoreLedger.restore(old,c,fee_override=ov)

def test_float_accumulation_does_not_fabricate_or_lose_counts():
    ov=override();fee=fee_override_per_side(ov);c=contract(ov,start=0,end=20)
    s=SourceScoreLedger(c,fee_override=ov);cash=10000
    for i in range(20):
        cash-=fee
        bar(s,i,cash=cash,equity=cash,newfee=fee,counts=dict(filled_orders=1,entry_signals=1,emitted_signals=1))
    assert SourceScoreLedger.restore(s.snapshot(),c,fee_override=ov).snapshot()==s.snapshot()
    snap=s.snapshot();snap['activityCounts']['filledOrders']=21
    with pytest.raises(ValueError):SourceScoreLedger.restore(snap,c,fee_override=ov)


@pytest.mark.parametrize('symbol',['MNQ','NQ'])
def test_long_window_fee_accumulation_restores_without_float_drift(symbol):
    ov=override(symbol);fee=fee_override_per_side(ov);c=contract(ov,start=0,end=50000)
    s=SourceScoreLedger(c,fee_override=ov);cash=100000
    for i in range(50000):
        cash-=fee
        bar(s,i,cash=cash,equity=cash,newfee=fee,counts=dict(filled_orders=1,entry_signals=1,emitted_signals=1))
    assert s.window_commission==50000*fee
    assert SourceScoreLedger.restore(s.snapshot(),c,fee_override=ov).activity_counts['filledOrders']==50000
