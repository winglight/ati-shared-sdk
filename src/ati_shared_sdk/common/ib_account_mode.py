"""Durable IB environment selection using the shared broker switch lock/gate."""
from dataclasses import replace

from .broker_switch import BrokerSwitchStore
from .broker_switch.store import BrokerSwitchStoreKeys


def ib_account_mode_store(redis_manager, profile_id="ibkr_paper"):
    if profile_id != "ibkr_paper":
        raise ValueError("IB account mode is available only for the installed IB singleton")
    return BrokerSwitchStore(redis_manager, keys=replace(
        BrokerSwitchStoreKeys(), selection=f"broker_runner:ib_account_mode:{profile_id}",
        current="broker_ib_account_mode:current", operation_prefix="broker_ib_account_mode:operation:",
        idempotency_prefix="broker_ib_account_mode:idempotency:"))
