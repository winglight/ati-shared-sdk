import json
import pytest
from ati_shared_sdk.common.position_limits import PositionQuantityLimits


def test_explicit_product_quantities_have_no_capital_or_margin_fields():
    policy=PositionQuantityLimits.from_json(json.dumps({'profileId':'ibkr_paper','environment':'PAPER','symbols':{'MNQ':1,'QQQ':40}}))
    assert policy.covers('ibkr_paper','PAPER','MNQ','FUT')
    assert policy.covers('ibkr_paper','PAPER','QQQ','STK')
    assert not policy.covers('ibkr_live','LIVE','MNQ','FUT')


@pytest.mark.parametrize('quantity',[0,-1,1.5,True])
def test_invalid_or_fractional_quantity_is_rejected(quantity):
    with pytest.raises(ValueError):
        PositionQuantityLimits.from_json(json.dumps({'profileId':'ibkr_paper','environment':'PAPER','symbols':{'MNQ':quantity}}))
