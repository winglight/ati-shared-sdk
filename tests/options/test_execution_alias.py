import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.execution_alias import alpaca_match_candidate

ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def test_candidate_is_source_scoped_and_preserves_full_native_input():
    native = "20261005140000::" + ID
    assert alpaca_match_candidate("ALPACA_ACTIVITY_FILL", native) == ID
    assert native.startswith("20261005140000::")
    assert alpaca_match_candidate("ALPACA_TRADE_UPDATES", ID) == ID


@pytest.mark.parametrize("source,native", [("OPASN", "date::" + ID), ("ALPACA_ACTIVITY_FILL", ID),
    ("ALPACA_ACTIVITY_FILL", "::" + ID), ("ALPACA_ACTIVITY_FILL", "prefix::extra::" + ID),
    ("ALPACA_ACTIVITY_FILL", "prefix::invalid"), ("ALPACA_TRADE_UPDATES", "prefix::" + ID)])
def test_match_candidate_is_not_generic_activity_suffix_truncation(source, native):
    with pytest.raises(OptionDomainError): alpaca_match_candidate(source, native)
