from __future__ import annotations

import pytest

from ati_shared_sdk.common.broker.asset_capability import (
    normalize_asset_class,
    require_broker_capability,
)
from ati_shared_sdk.common.broker.errors import BrokerCapabilityError


def test_legacy_crypto_symbol_class_maps_to_spot_manifest_class() -> None:
    assert normalize_asset_class("crypto") == "CRYPTO_SPOT"
    require_broker_capability(
        {"asset_classes": ["CRYPTO_SPOT"]}, asset_class="CRYPTO"
    )


def test_crypto_perpetual_remains_a_distinct_capability() -> None:
    with pytest.raises(BrokerCapabilityError):
        require_broker_capability(
            {"asset_classes": ["CRYPTO_SPOT"]},
            asset_class="CRYPTO_PERPETUAL",
        )
