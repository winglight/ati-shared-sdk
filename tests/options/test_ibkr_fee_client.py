"""Typed current-bound Runner fee contract; no caller account selectors."""
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.broker.options_client import OptionsReadClientMixin
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.ibkr_fees import (
    IBKROptionFeeSourceResponse, IBKROptionFeeEstimateResponse, catalog, config_hash, estimate,
)
from test_profile_fee_evidence import sources


class Reader(OptionsReadClientMixin):
    def __init__(self, value):
        self._options_http=AsyncMock(return_value=value)


def wrapper(profile=None):
    return dict(configured=profile is not None, profile_id='synthetic-profile',profile_revision=7,connection_revision=2,
        config=None if profile is None else profile.config.model_dump(mode='json'),
        config_hash=None if profile is None else profile.config_hash,
        profile_source=None if profile is None else profile.model_dump(mode='json'))


@pytest.mark.asyncio
async def test_current_unconfigured_is_normal_and_accepts_no_profile_selector():
    client=Reader(wrapper())
    result=await client.current_option_fee_source()
    assert result.configured is False and result.config is result.profile_source is None
    client._options_http.assert_awaited_once_with('/fees/current',{})


@pytest.mark.asyncio
async def test_current_configured_revisions_and_catalog_are_exact(golden):
    profile=sources(golden)['profile_source'];wire=wrapper(profile);wire['catalog']=catalog()
    client=Reader(wire)
    result=await client.current_option_fee_source()
    assert result.profile_source==profile
    assert result.config_hash==config_hash(result.config)
    assert result.profile_revision==7 and result.connection_revision==2


@pytest.mark.parametrize('change',['partial','revision','config','hash','catalog'])
@pytest.mark.asyncio
async def test_current_wrapper_rejects_scope_or_config_tampering(golden,change):
    wire=wrapper(sources(golden)['profile_source'])
    if change=='partial':wire['config']=None
    elif change=='revision':wire['profile_revision']+=1
    elif change=='config':wire['config']['tax_rate']='0.1'
    elif change=='hash':wire['config_hash']='a'*64
    elif change=='catalog':wire['catalog']={**catalog(),'occ_per_contract':'0'}
    with pytest.raises(OptionDomainError,match='Invalid current IBKR'):
        await Reader(wire).current_option_fee_source()


@pytest.mark.asyncio
async def test_estimate_validates_exact_query_config_catalog_and_full_replay(golden):
    data=sources(golden);profile=data['profile_source'];fee=data['opening_fee_estimate']
    wire=dict(profile_source=profile.model_dump(mode='json'),estimate=fee.model_dump(mode='json'))
    client=Reader(wire)
    result=await client.estimate_option_fees(fee.query)
    assert result.estimate==fee and result.profile_source==profile
    client._options_http.assert_awaited_once_with('/fees/estimate',fee.query.model_dump(mode='json'))
    other=fee.query.model_copy(update=dict(groups=2))
    with pytest.raises(OptionDomainError,match='Invalid current-profile'):
        await Reader(wire).estimate_option_fees(other)


@pytest.mark.asyncio
async def test_native_business_error_is_not_hidden_as_response_parse_failure():
    client=Reader(None)
    client._options_http.side_effect=OptionDomainError('FEE_PROFILE_SOURCE_CHANGED','Original current source changed.',status=409)
    with pytest.raises(OptionDomainError) as caught:
        await client.current_option_fee_source()
    assert caught.value.code=='FEE_PROFILE_SOURCE_CHANGED'
    assert client._options_http.await_count==1
