import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.execution_identity import option_execution_key
from ati_shared_sdk.common.options.models import ExecutionTarget


def target(**overrides):
    return ExecutionTarget(**{**dict(broker="IBKR", environment="PAPER", account_id="a", profile_id="p", expected_generation=1), **overrides})


def test_full_native_id_and_complete_account_contract_identity_determine_the_financial_key():
    contract = "opt_" + "a" * 64
    native = "000123.abcdef.01.01"
    result = option_execution_key(target(), native, contract)
    assert result == "opt:" + digest([digest(["IBKR", "PAPER", "a"]), native, contract])
    assert option_execution_key(target(profile_id="other", expected_generation=8), native, contract) == result
    assert option_execution_key(target(account_id="other"), native, contract) != result
    assert option_execution_key(target(environment="LIVE"), native, contract) != result
    assert option_execution_key(target(), native, "opt_" + "b" * 64) != result
    assert option_execution_key(target(), "000123.abcdef.01.02", contract) != result
    assert option_execution_key(target(), "FILL::uuid", contract) != option_execution_key(target(), "uuid", contract)


@pytest.mark.parametrize("native,contract", [("", "opt_"+"a"*64), (" id ", "opt_"+"a"*64), ("x"*129, "opt_"+"a"*64), ("id", "SPY")])
def test_incomplete_or_modified_identities_are_rejected(native, contract):
    with pytest.raises(OptionDomainError):
        option_execution_key(target(), native, contract)
