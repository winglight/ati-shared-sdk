from types import SimpleNamespace as N

from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import OptionExecutionSpec, Fill, FeeRevision, Quote
from ati_shared_sdk.common.options.ownership import owned_lot_id
from ati_shared_sdk.common.options.position_value import position_value


def test_partial_round_separates_remaining_basis_realized_cash_and_missing_fees(golden):
    spec = OptionExecutionSpec.model_validate(golden['plan']['spec'])
    fills = [Fill.model_validate({**fill, 'source':spec.execution_target.broker, **({'contracts':1} if index>=2 else {})}) for index,fill in enumerate(golden['fills'])]
    query = N(context=spec.execution_target,basket_id=spec.basket_id,
        plan_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')))
    lots = [N(lot_id=owned_lot_id(query.context,fill.fill_id),leg_id=fill.leg_id,contract_id=fill.contract_id,
        signed_remaining_contracts=1 if fill.side=='BUY' else -1,reserved_close_contracts=0) for fill in fills[:2]]
    protection=N(query=query,lots=lots,groups=[N(order_group=N(order_group_id=g['order_group_id'],action=g['action'])) for g in golden['order_groups']],
        ownership=N(complete=True,quality_reasons=[],as_of='2026-10-05T14:00:00Z'),checkpoint='a'*64,financial_sequence=4,raw_sequence=4)
    evidence=N(protection=protection,fills=fills,fee_revisions=[FeeRevision.model_validate(fee) for fee in golden['fees']])
    quotes=[Quote.model_validate(dict(contract_id=leg.contract.contract_id,bid='2.5' if index==0 else '1.0',ask='2.6' if index==0 else '1.1',
        bid_size=10,ask_size=10,as_of='2026-10-05T14:00:00Z',received_at='2026-10-05T14:00:00Z',provider='ALPACA',feed='OPRA',quality='EXECUTABLE',delta=None,gamma=None,vega_per_vol_point=None,theta_per_day=None,iv_decimal=None,greeks_source=None,greeks_as_of=None,oi=None,oi_date=None)) for index,leg in enumerate(spec.legs)]
    result=position_value(spec,evidence,quotes,now=utc_datetime('2026-10-05T14:00:01Z'),feed='OPRA')
    assert result['matched_groups']==1 and result['liquidation_cash']=='140'
    assert result['unrealized_gross_cash']=='10' and result['realized_gross_cash']=='40'
    assert result['round_gross_cash']=='50' and result['round_net_cash']=='44.8' and result['fees_final']
    assert [item['entry_average'] for item in result['positions']]==['2.4','1.1']
    evidence.fee_revisions=[]
    missing=position_value(spec,evidence,quotes,now=utc_datetime('2026-10-05T14:00:01Z'),feed='OPRA')
    assert missing['round_net_cash'] is None and missing['fees_cash'] is None and missing['missing_fee_count']==4
    assert missing['unrealized_gross_cash']=='10'
    stale=position_value(spec,evidence,quotes,now=utc_datetime('2026-10-05T14:01:00Z'),feed='OPRA')
    assert stale['round_gross_cash'] is None and stale['liquidation_cash'] is None
    assert stale['realized_gross_cash']=='40'

    evidence.fills=[]
    evidence.protection.lots=[]
    empty=position_value(spec,evidence,[],now=utc_datetime('2026-10-05T14:01:00Z'),feed='OPRA')
    assert empty['fill_count']==0 and empty['round_net_cash'] is None and empty['unrealized_gross_cash'] is None
