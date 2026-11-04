"""Removing UI whitelists preserves exact economic identity and deliverable checks."""
from copy import deepcopy
import pytest
from pydantic import ValidationError
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import CanonicalContract, OptionSelectionSpec
from ati_shared_sdk.common.options.symbols import UnderlyingSymbol
from pydantic import TypeAdapter


@pytest.mark.parametrize('symbol', ['AAPL', 'NVDA', 'IWM', 'BRK.B'])
def test_provider_selected_symbols_have_exact_canonical_identity(golden, symbol):
    raw = deepcopy(golden['plan']['spec']['legs'][0]['contract'])
    raw['underlying'] = symbol
    with pytest.raises(ValidationError, match='identity hash'):
        CanonicalContract.model_validate(raw)
    raw['contract_id'] = 'opt_'+content_hash('CanonicalContract', raw)
    parsed = CanonicalContract.model_validate(raw)
    assert parsed.underlying == symbol
    raw['multiplier'] = 150
    raw['contract_id'] = 'opt_'+content_hash('CanonicalContract', raw)
    with pytest.raises(ValidationError, match='standard USD 100-share'):
        CanonicalContract.model_validate(raw)


def test_selection_scope_is_not_limited_to_original_etfs(golden):
    raw = deepcopy(golden['strategy']['selection_spec'])
    raw['underlying_scope'] = ['AAPL', 'NVDA']
    assert OptionSelectionSpec.model_validate(raw).underlying_scope == ['AAPL', 'NVDA']


@pytest.mark.parametrize('symbol', ['aapl', '', '../AAPL', 'AAPL/../../', 'AAPL\n', '股票'])
def test_neutral_symbol_rejects_malformed_identifiers(symbol):
    with pytest.raises(ValidationError):
        TypeAdapter(UnderlyingSymbol).validate_python(symbol)
