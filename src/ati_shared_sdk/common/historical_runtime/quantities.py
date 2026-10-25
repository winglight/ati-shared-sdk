"""Contract quantities at the shared historical execution boundary.

An EE percentage is a strategy instruction, not a fractional futures fill.
Round reductions down to executable contracts; never enlarge a reduction or
silently change a fixed entry size. Equities retain fractional-share semantics.
"""
from decimal import Decimal, ROUND_FLOOR
import math
import re

from ati_shared_sdk.common.pricing_defaults import extract_index_future_root, resolve_index_future_point_value
from .instrument_context import frozen_instrument_value


def requires_whole_contracts(symbol: str) -> bool:
    # Authoritative equity metadata wins over an ambiguous ticker/root name.
    asset_class = frozen_instrument_value(symbol, "assetClass")
    if asset_class in {"equity", "etf"}:
        return False
    if asset_class in {"future", "futures"}:
        return True
    token = str(symbol).strip().upper()
    if token.startswith("FUT:"):
        return True
    root = extract_index_future_root(token)
    # The legacy pricing helper accepts arbitrary root prefixes (ICLN -> IC).
    # Quantity validation must not mistake equity/ETF tickers for contracts.
    return resolve_index_future_point_value(root) is not None and bool(
        token == root or re.fullmatch(re.escape(root) + r"[FGHJKMNQUVXZ]\d{1,4}", token)
    )


def executable_quantity(symbol: str, quantity: float, *, reduction: bool = False) -> float:
    if not requires_whole_contracts(symbol):
        return quantity
    if not math.isfinite(quantity) or quantity < 0:
        raise ValueError("Futures execution quantity must be finite and non-negative")
    nearest = round(quantity)
    if math.isclose(quantity, nearest, rel_tol=0, abs_tol=1e-9):
        return float(nearest)
    if reduction:
        return float(Decimal(str(quantity)).to_integral_value(rounding=ROUND_FLOOR))
    raise ValueError("Futures execution quantity must be a whole number of contracts")
