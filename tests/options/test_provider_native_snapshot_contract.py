import pytest
from pydantic import ValidationError
from ati_shared_sdk.common.options.models import CreateSnapshot

@pytest.mark.parametrize('feed',['OPRA','INDICATIVE','PROVIDER_NATIVE'])
def test_current_provider_feed_round_trip(feed):
    value=CreateSnapshot(underlying='SPY',expiry_from='2026-10-29',expiry_to='2026-10-29',feed=feed,purpose='RESEARCH')
    assert CreateSnapshot.model_validate(value.model_dump()).feed==feed

def test_unknown_feed_is_still_rejected():
    with pytest.raises(ValidationError):
        CreateSnapshot(underlying='SPY',expiry_from='2026-10-29',expiry_to='2026-10-29',feed='ANY',purpose='RESEARCH')

@pytest.mark.parametrize('feeds', [['PROVIDER_NATIVE'], ['OPRA','INDICATIVE','PROVIDER_NATIVE']])
def test_quote_policy_accepts_native_without_relaxing_quality(feeds):
    from ati_shared_sdk.common.options.models import OptionSelectionSpecQuotePolicy
    policy=OptionSelectionSpecQuotePolicy(allowed_feed_classes=feeds,max_age_ms=5000,
        max_cross_leg_skew_ms=1000,min_leg_open_interest=100,max_relative_spread='0.2',
        missing_oi='REJECT',zero_bid='REJECT')
    assert policy.allowed_feed_classes==feeds
    assert policy.missing_oi=='REJECT' and policy.zero_bid=='REJECT'
