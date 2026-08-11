"""Vendor-neutral broker asset/order capability validation."""

from __future__ import annotations

from typing import Any, Mapping

from .errors import BrokerCapabilityError, BrokerContractError


_ASSET_ALIASES = {
    "STOCK": "STK",
    "EQUITY": "STK",
    "US_EQUITY": "STK",
    "FUTURE": "FUT",
    "FUTURES": "FUT",
    "OPTION": "OPT",
    "OPTIONS": "OPT",
    "IOPT": "OPT",
    # Legacy symbol inference emits CRYPTO for USD/USDT spot pairs. The
    # manifest vocabulary is explicit about spot versus perpetual products.
    "CRYPTO": "CRYPTO_SPOT",
}


def normalize_asset_class(value: Any) -> str:
    token = str(value or "").strip().upper()
    return _ASSET_ALIASES.get(token, token)


def require_broker_capability(
    capabilities: Mapping[str, Any],
    *,
    asset_class: str,
    order_type: str | None = None,
    time_in_force: str | None = None,
) -> None:
    """Fail closed when a requested asset/order is outside the manifest."""

    normalized_asset = normalize_asset_class(asset_class)
    if not normalized_asset:
        raise BrokerContractError("asset class is required for broker capability validation")
    supported_assets = {
        normalize_asset_class(item) for item in capabilities.get("asset_classes", ())
    }
    if normalized_asset not in supported_assets:
        raise BrokerCapabilityError(
            f"Active broker adapter does not support asset class {normalized_asset}",
            code="broker_asset_class_not_supported",
            details={
                "requested_asset_class": normalized_asset,
                "supported_asset_classes": sorted(supported_assets),
            },
        )

    if order_type is not None:
        requested_order_type = str(order_type).strip().upper().replace("_", " ")
        supported_order_types = {
            str(item).strip().upper().replace("_", " ")
            for item in capabilities.get("order_types", ())
        }
        if requested_order_type not in supported_order_types:
            raise BrokerCapabilityError(
                f"Active broker adapter does not support order type {requested_order_type}",
                code="broker_order_type_not_supported",
                details={
                    "requested_order_type": requested_order_type,
                    "supported_order_types": sorted(supported_order_types),
                },
            )

    if time_in_force is not None:
        requested_tif = str(time_in_force).strip().upper()
        supported_tif = {
            str(item).strip().upper() for item in capabilities.get("time_in_force", ())
        }
        if requested_tif not in supported_tif:
            raise BrokerCapabilityError(
                f"Active broker adapter does not support time in force {requested_tif}",
                code="broker_time_in_force_not_supported",
                details={
                    "requested_time_in_force": requested_tif,
                    "supported_time_in_force": sorted(supported_tif),
                },
            )
