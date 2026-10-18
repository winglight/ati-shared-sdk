from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.closed_bar_trigger import check_closed_breakout
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryPage, UnderlyingSnapshot


def fixture(golden, direction='AT_OR_ABOVE'):
    spec=OptionExecutionSpec.model_validate(golden['plan']['spec'])
    now=datetime(2026,10,5,14,3,tzinfo=timezone.utc)
    raw=spec.model_dump(mode='json')
    raw['entry_policy']['valid_from']='2026-10-05T14:00:00Z'
    raw['entry_policy']['closed_bar_trigger']=dict(level='600',direction=direction,timeframe='1Min',confirmation_bars=2)
    spec=OptionExecutionSpec.model_validate(raw)
    closes=['599','601','602'] if direction=='AT_OR_ABOVE' else ['601','599','598']
    bars=[dict(time=utc_string(now-timedelta(minutes=3-i)),open=p,high=p,low=p,close=p,volume='100') for i,p in enumerate(closes)]
    history=UnderlyingHistoryPage(context=spec.execution_target,underlying='SPY',timeframe='1Min',
        time_from='2026-10-05T13:59:00Z',time_to=utc_string(now+timedelta(minutes=2)),bars=bars,
        source=spec.execution_target.broker+':native_stock_market',observed_at=utc_string(now),coverage='PARTIAL')
    mid='602' if direction=='AT_OR_ABOVE' else '598'
    quote=UnderlyingSnapshot(context=spec.execution_target,underlying='SPY',bid=mid,ask=mid,last=None,
        as_of=utc_string(now),observed_at=utc_string(now),source=history.source,price_quality='CURRENT',feed='SIP',
        quote_time_basis='PROVIDER_QUOTE',bid_size='10',ask_size='10')
    market=N(quotes=[N(as_of=utc_string(now)) for _ in spec.legs])
    return spec,history,quote,market,now


@pytest.mark.parametrize('direction',['AT_OR_ABOVE','AT_OR_BELOW'])
def test_only_contiguous_completed_bars_and_fresh_current_quote_confirm(golden,direction):
    spec,bars,quote,market,now=fixture(golden,direction)
    assert check_closed_breakout(spec,bars,quote,market,now=now)==now+timedelta(minutes=1)
    # An open/future bar on the other side cannot invalidate completed evidence
    # or itself count as a confirmation.
    raw=bars.model_dump(mode='json')
    raw['bars'].append(dict(time=utc_string(now),open='1',high='1',low='1',close='1',volume='1'))
    assert check_closed_breakout(spec,UnderlyingHistoryPage.model_validate(raw),quote,market,now=now)
    raw['bars']=raw['bars'][1:]
    with pytest.raises(OptionDomainError,match='CLOSED_BAR_EVIDENCE_REQUIRED'):
        check_closed_breakout(spec,UnderlyingHistoryPage.model_validate(raw),quote,market,now=now)


def test_gap_stale_and_unconfirmed_crossing_never_open(golden):
    spec,bars,quote,market,now=fixture(golden)
    raw=bars.model_dump(mode='json');raw['bars'][1]['time']='2026-10-05T14:00:30Z'
    with pytest.raises(OptionDomainError,match='CLOSED_BAR_GAP'):
        check_closed_breakout(spec,UnderlyingHistoryPage.model_validate(raw),quote,market,now=now)
    with pytest.raises(OptionDomainError,match='CLOSED_BAR_STALE'):
        check_closed_breakout(spec,bars,quote,market,now=now+timedelta(minutes=1))
    raw=bars.model_dump(mode='json');raw['bars'][0].update(open='601',high='601',low='601',close='601')
    with pytest.raises(OptionDomainError,match='ENTRY_BREAKOUT_NOT_CONFIRMED'):
        check_closed_breakout(spec,UnderlyingHistoryPage.model_validate(raw),quote,market,now=now)
    with pytest.raises(OptionDomainError,match='UNDERLYING_QUOTE_STALE'):
        check_closed_breakout(spec,bars,quote,market,now=now+timedelta(seconds=4))
