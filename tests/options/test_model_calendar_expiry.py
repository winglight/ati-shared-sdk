"""An ended option session is distinct from missing calendar coverage."""
from types import SimpleNamespace as N
import pytest
from ati_shared_sdk.common.options.model_sources import request_for
from ati_shared_sdk.common.options.errors import OptionDomainError


@pytest.mark.parametrize('last_trade,as_of',[
    ('2026-11-04T21:15:00Z','2026-11-04T21:15:00Z'),
    ('2026-11-04T21:15:00Z','2026-11-05T01:00:00Z'),
    ('2026-11-27T18:00:00Z','2026-11-27T18:01:00Z'),
])
@pytest.mark.parametrize('covered',[True,False])
def test_expired_and_uncovered_sessions_have_distinct_original_failures(last_trade,as_of,covered):
    day=last_trade[:10]
    context=dict(documents=dict(RATES={},DIVIDENDS={},TRADING_CALENDAR=dict(
        valid_from=day+'T00:00:00Z',valid_to=day+('T23:59:59Z' if covered else 'T17:00:00Z'),
        sessions=[dict(trade_date=day,closed=False,option_last_trade_at=last_trade)])),spot=dict(quote_at=as_of))
    with pytest.raises(OptionDomainError) as error:
        request_for(context,N(expiry=day),as_of,dict(max_age_ms=5000),'50',1,research_observation=True)
    assert error.value.code==('CONTRACT_EXPIRED' if covered else 'MODEL_CALENDAR_MISSING')
