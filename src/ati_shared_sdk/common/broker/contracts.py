"""Broker contract compatibility helpers.

Services should import contract helpers from this module so contract metadata
construction stays inside the common broker boundary.
"""

from __future__ import annotations

from ati_shared_sdk.common.broker.contract_builder import (
    ContractDefaults,
    ContractParams,
    FUTURE_EXCHANGE_FALLBACKS,
    FUTURE_SYMBOL_CODE_PATTERN,
    IBContractFactory,
    INDEX_FUTURE_DEFAULT_EXCHANGES,
    INDEX_FUTURE_EXCHANGE_OVERRIDES,
    INDEX_FUTURE_ROOTS,
    INDEX_FUTURE_SYMBOLS,
    infer_security_type,
    normalize_contract_local_symbol,
    normalize_index_future_exchange,
    resolve_index_future_root,
)
from ati_shared_sdk.common.broker.errors import IBError

__all__ = [
    "ContractDefaults",
    "ContractParams",
    "FUTURE_EXCHANGE_FALLBACKS",
    "FUTURE_SYMBOL_CODE_PATTERN",
    "IBContractFactory",
    "IBError",
    "INDEX_FUTURE_DEFAULT_EXCHANGES",
    "INDEX_FUTURE_EXCHANGE_OVERRIDES",
    "INDEX_FUTURE_ROOTS",
    "INDEX_FUTURE_SYMBOLS",
    "infer_security_type",
    "normalize_contract_local_symbol",
    "normalize_index_future_exchange",
    "resolve_index_future_root",
]
