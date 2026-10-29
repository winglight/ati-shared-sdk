from ati_shared_sdk.common.broker_switch import BrokerSwitchStore
from ati_shared_sdk.common.ib_account_mode import ib_account_mode_store
import pytest


def test_ib_environment_shares_admission_gate_but_not_provider_mode_or_selection():
    manager = object()
    normal = BrokerSwitchStore(manager)
    ib = ib_account_mode_store(manager)
    assert ib.keys.gate == normal.keys.gate
    assert ib.keys.lock == normal.keys.lock
    assert ib.keys.selection != normal.keys.selection
    assert ib.keys.selection != normal.execution_mode_key("ibkr_paper")
    assert ib.keys.current != normal.keys.current
    with pytest.raises(ValueError): ib_account_mode_store(manager, "other")
