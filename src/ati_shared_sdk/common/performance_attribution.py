"""Allocate realized results to the entry lots consumed by a close order."""
from __future__ import annotations

import json
import math
import logging
from typing import Any, Mapping

from ati_shared_sdk.common.pricing_defaults import resolve_index_future_point_value


LOGGER = logging.getLogger(__name__)

def decode_json(value: Any) -> Any:
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return None
    return value


def value(row: Mapping[str, Any], *keys: str) -> Any:
    payload = decode_json(row.get("raw_payload"))
    payload = payload if isinstance(payload, Mapping) else {}
    metadata = payload.get("metadata")
    for source in (row, payload, metadata if isinstance(metadata, Mapping) else {}):
        for key in keys:
            if source.get(key) is not None:
                return source[key]
    return None


def number(raw: Any) -> float | None:
    try:
        result = float(raw)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def entry_links(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    links = decode_json(value(row, "entry_order_links", "entryOrderLinks"))
    return [dict(link) for link in links if isinstance(link, Mapping)] if isinstance(links, list) else []


def entry_ids(rows: list[dict[str, Any]]) -> list[int]:
    result = set()
    for row in rows:
        for link in entry_links(row):
            try:
                result.add(int(link.get("order_id") or link.get("orderId")))
            except (TypeError, ValueError):
                continue
    return sorted(identifier for identifier in result if identifier > 0)


async def load_entries(fetch_all, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Read linked entries independently of the close-date and strategy filters."""
    entries = {str(row["id"]): row for row in rows if row.get("id") is not None}
    missing = [identifier for identifier in entry_ids(rows) if str(identifier) not in entries]
    for start in range(0, len(missing), 500):
        batch = missing[start:start + 500]
        fetched = await fetch_all(
            f"SELECT * FROM orders WHERE id IN ({', '.join('?' for _ in batch)})",
            tuple(batch),
        )
        entries.update({str(row["id"]): dict(row) for row in fetched})
    return entries


def allocate_order(
    row: dict[str, Any], owner_ids: set[str], entries: Mapping[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Return gross lot PnL and this scope's share of the close commission.

    Entry commission remains on the entry order, so it is charged once to its
    owner even when the entry is closed by several different orders.
    """
    links = entry_links(row)
    if not links or not owner_ids:
        return row
    close_price = number(value(row, "avg_fill_price", "fill_price", "avgFillPrice"))
    multiplier = number(value(row, "multiplier", "price_multiplier", "point_value", "pointValue"))
    adapter = decode_json(row.get("adapter_metadata"))
    if multiplier is None and isinstance(adapter, Mapping):
        policy = ((adapter.get("extensions") or {}).get("accounting") or {}).get("realizedPnl") or {}
        multiplier = number(policy.get("priceMultiplier"))
    if multiplier is None:
        multiplier = resolve_index_future_point_value(str(value(row, "symbol") or ""))
    if multiplier is None and str(value(row, "sec_type", "secType") or "").upper() in {"STK", "CASH", "CRYPTO"}:
        multiplier = 1.0
    total = owned = gross = 0.0
    complete_prices = close_price is not None and multiplier is not None and multiplier > 0
    for link in links:
        quantity = number(link.get("quantity"))
        if quantity is None or quantity <= 0:
            continue
        total += quantity
        entry = entries.get(str(link.get("order_id") or link.get("orderId")), {})
        owner = str(link.get("strategy_id") or link.get("strategyId") or value(entry, "metrics_owner_id", "strategy") or "")
        if owner not in owner_ids:
            continue
        owned += quantity
        price = number(value(entry, "avg_fill_price", "fill_price", "avgFillPrice"))
        side = str(value(entry, "side", "action") or link.get("side") or "").upper()
        if price is None or side not in {"BUY", "SELL", "BOT", "SLD"}:
            complete_prices = False
        elif complete_prices:
            direction = 1 if side in {"BUY", "BOT"} else -1
            gross += (close_price - price) * direction * quantity * multiplier
    if total <= 0:
        LOGGER.warning("Cannot attribute close order %s: invalid linked quantities", value(row, "id", "orderId"))
        return None
    if owned <= 0:
        return None
    ratio = owned / total
    allocated = dict(row)
    if not complete_prices:
        LOGGER.warning("Cannot calculate matched-lot PnL for order %s: missing entry/close fill price, side or multiplier", value(row, "id", "orderId"))
        return None
    allocated["realized_pnl"] = gross
    allocated["commission"] = (number(value(row, "commission")) or 0.0) * ratio
    allocated["unrealized_pnl"] = (number(value(row, "unrealized_pnl", "unrealizedPnl")) or 0.0) * ratio
    allocated["filled_quantity"] = owned
    allocated["quantity"] = owned
    return allocated
