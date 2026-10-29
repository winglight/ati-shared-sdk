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
