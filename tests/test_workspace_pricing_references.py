"""One-cent option allocation references must not collapse to their entry."""
from types import SimpleNamespace as N
from decimal import Decimal
import pytest
from ati_shared_sdk.common.options.workspace_pricing import default_references
from ati_shared_sdk.common.options.models import OptionExitRule
from ati_shared_sdk.common.options.errors import OptionDomainError


def legs():
    return [N(leg_id='L1',ratio=1,contract=N(strike='100',right='C')),
        N(leg_id='L2',ratio=-1,contract=N(strike='101',right='C'))]


def test_one_cent_reference_retains_direction_without_changing_entry():
    refs=default_references(legs(),{'L1':'0.5','L2':'0.01'})
    rule=OptionExitRule(mode='net',leg_prices=refs,keep_take_profit=True,underlying_direction=None,underlying_stop=None)
    short=rule.leg_prices[1]
    assert short.entry=='0.01'
    assert Decimal(short.take_profit)<Decimal(short.entry)<Decimal(short.stop)
    assert short.take_profit=='0.0067' and short.stop=='0.0132'


def test_zero_profit_room_is_reported_without_manufacturing_a_target():
    with pytest.raises(OptionDomainError,match='PRICE_REFERENCE_UNAVAILABLE'):
        default_references(legs(),{'L1':'1.01','L2':'0.01'})
