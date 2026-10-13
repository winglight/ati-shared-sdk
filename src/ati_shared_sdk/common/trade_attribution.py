from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

__all__ = [
    "AttributedEntryLink",
    "CloseOrderAttribution",
    "FilledOrderSnapshot",
    "build_close_order_attributions",
]

_EPSILON = 1e-9


def _normalise_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalise_side(value: Any) -> str | None:
    text = _normalise_text(value)
    if text is None:
        return None
    upper = text.upper()
    if upper in {"BUY", "BOT"}:
        return "BUY"
    if upper in {"SELL", "SLD"}:
        return "SELL"
    return None


def _coerce_quantity(value: Any) -> float | None:
    if value is None:
        return None
    try:
        quantity = abs(float(value))
    except (TypeError, ValueError):
        return None
    if quantity <= _EPSILON:
        return None
    return quantity


def _position_side_from_entry(entry_side: str | None) -> str | None:
    if entry_side == "BUY":
        return "Long"
    if entry_side == "SELL":
        return "Short"
    return None


def _signed_quantity(side: str, quantity: float) -> float:
    return quantity if side == "BUY" else -quantity


def _planned_close_quantity(
    *,
    side: str,
    quantity: float,
    current_position: float | None,
    close_only: bool,
) -> tuple[float, bool]:
    if current_position is not None:
        position = float(current_position)
        if abs(position) <= _EPSILON:
            return 0.0, True
        if side == "SELL" and position > _EPSILON:
            return min(quantity, position), True
        if side == "BUY" and position < -_EPSILON:
            return min(quantity, abs(position)), True
        return 0.0, True
    if close_only:
        return quantity, True
    return 0.0, False


def _account_match_priority(
    target_account: str | None,
    lot_account: str | None,
) -> int | None:
    if target_account and lot_account:
        return 0 if target_account == lot_account else None
    # Legacy order annotations may lack an account. Canonical financial reads
    # use the fill ledger, which requires a proven account and never trusts this
    # annotation as evidence for cross-account matching.
    if target_account is None or lot_account is None:
        return 1
    return None


def _find_matching_lot_index(
    lots: Sequence[dict[str, Any]],
    *,
    remaining: float,
    account: str | None,
) -> int | None:
    fallback_index: int | None = None
    for index in range(len(lots)):
        lot = lots[index]
        lot_remaining = float(lot.get("remaining") or 0.0)
        if abs(lot_remaining) <= _EPSILON:
            continue
        if lot_remaining * remaining >= 0:
            continue
        priority = _account_match_priority(account, _normalise_text(lot.get("account")))
        if priority is None:
            continue
        if priority == 0:
            return index
        if fallback_index is None:
            fallback_index = index
    return fallback_index


@dataclass(slots=True)
class FilledOrderSnapshot:
    order_id: int | str | None
    symbol: str | None
    account: str | None
    side: str | None
    quantity: float | None
    executed_at: datetime | None
    realized_pnl: float | None = None
    strategy_id: str | None = None
    strategy_name: str | None = None
    current_position: float | None = None
    close_only: bool = False
    local_symbol: str | None = None
    contract_fingerprint: str | None = None
    last_trade_date: str | None = None


def _contract_group_key(record: FilledOrderSnapshot) -> str | None:
    fingerprint = _normalise_text(record.contract_fingerprint)
    if fingerprint:
        return f"contract:{fingerprint.upper()}"
    local_symbol = _normalise_text(record.local_symbol)
    if local_symbol:
        return f"local:{local_symbol.upper()}"
    symbol = _normalise_text(record.symbol)
    if symbol is None:
        return None
    last_trade_date = _normalise_text(record.last_trade_date)
    if last_trade_date:
        return f"symbol:{symbol.upper()}:{last_trade_date.upper()}"
    return f"symbol:{symbol.upper()}"


@dataclass(slots=True)
class AttributedEntryLink:
    order_id: str | None
    strategy_id: str | None
    strategy_name: str | None
    quantity: float
    opened_at: datetime | None
    side: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "strategy_id": self.strategy_id,
            "strategy_name": self.strategy_name,
            "quantity": self.quantity,
            "opened_at": self.opened_at.isoformat()
            if self.opened_at is not None
            else None,
            "side": self.side,
        }


@dataclass(slots=True)
class CloseOrderAttribution:
    close_order_id: str | None
    position_side: str | None
    opened_at: datetime | None
    entry_links: list[AttributedEntryLink]
    strategy_ids: list[str]
    strategy_names: list[str]

    def as_persistence_payload(self) -> dict[str, Any]:
        return {
            "position_side": self.position_side,
            "position_opened_at": self.opened_at,
            "entry_order_links": [link.as_dict() for link in self.entry_links],
            "entry_strategy_ids": list(self.strategy_ids),
            "entry_strategy_names": list(self.strategy_names),
        }


def build_close_order_attributions(
    records: Sequence[FilledOrderSnapshot],
) -> dict[str, CloseOrderAttribution]:
    sorted_records = sorted(
        records,
        key=lambda item: (
            item.executed_at or datetime.min,
            _normalise_text(item.order_id) or "",
        ),
    )
    open_lots: dict[str, list[dict[str, Any]]] = {}
    attributions: dict[str, CloseOrderAttribution] = {}

    for record in sorted_records:
        order_id = _normalise_text(record.order_id)
        symbol_key = _contract_group_key(record)
        side = _normalise_side(record.side)
        quantity = _coerce_quantity(record.quantity)
        executed_at = record.executed_at
        if (
            order_id is None
            or symbol_key is None
            or side is None
            or quantity is None
            or executed_at is None
        ):
            continue

        account = _normalise_text(record.account)
        lots = open_lots.setdefault(symbol_key, [])
        remaining = _signed_quantity(side, quantity)
        matched_links: list[AttributedEntryLink] = []
        planned_close_quantity, used_position_hint = _planned_close_quantity(
            side=side,
            quantity=quantity,
            current_position=record.current_position,
            close_only=bool(record.close_only),
        )
        if used_position_hint:
            close_remaining = _signed_quantity(side, planned_close_quantity)
        else:
            close_remaining = remaining

        while lots and abs(close_remaining) > _EPSILON:
            match_index = _find_matching_lot_index(
                lots,
                remaining=close_remaining,
                account=account,
            )
            if match_index is None:
                break
            lot = lots[match_index]
            lot_remaining = float(lot.get("remaining") or 0.0)
            if abs(lot_remaining) <= _EPSILON:
                lots.pop(match_index)
                continue

            matched_quantity = min(abs(close_remaining), abs(lot_remaining))
            matched_links.append(
                AttributedEntryLink(
                    order_id=_normalise_text(lot.get("order_id")),
                    strategy_id=_normalise_text(lot.get("strategy_id")),
                    strategy_name=_normalise_text(lot.get("strategy_name")),
                    quantity=matched_quantity,
                    opened_at=lot.get("opened_at"),
                    side=_normalise_side(lot.get("side")),
                )
            )

            if lot_remaining > 0:
                lot_remaining -= matched_quantity
                close_remaining += matched_quantity
            else:
                lot_remaining += matched_quantity
                close_remaining -= matched_quantity
            lot["remaining"] = lot_remaining
            if abs(lot_remaining) <= _EPSILON:
                lots.pop(match_index)

        if matched_links:
            matched_links.sort(
                key=lambda link: (
                    link.opened_at or datetime.min,
                    link.order_id or "",
                )
            )
            strategy_ids: list[str] = []
            strategy_names: list[str] = []
            seen_ids: set[str] = set()
            seen_names: set[str] = set()
            opened_at: datetime | None = None
            position_side: str | None = None

            for link in matched_links:
                if opened_at is None or (
                    link.opened_at is not None and link.opened_at < opened_at
                ):
                    opened_at = link.opened_at
                if position_side is None:
                    position_side = _position_side_from_entry(link.side)
                if link.strategy_id and link.strategy_id not in seen_ids:
                    seen_ids.add(link.strategy_id)
                    strategy_ids.append(link.strategy_id)
                if link.strategy_name and link.strategy_name not in seen_names:
                    seen_names.add(link.strategy_name)
                    strategy_names.append(link.strategy_name)

            attributions[order_id] = CloseOrderAttribution(
                close_order_id=order_id,
                position_side=position_side,
                opened_at=opened_at,
                entry_links=matched_links,
                strategy_ids=strategy_ids,
                strategy_names=strategy_names,
            )

        if used_position_hint:
            opening_quantity = max(quantity - planned_close_quantity, 0.0)
            remaining = (
                0.0 if record.close_only else _signed_quantity(side, opening_quantity)
            )
        else:
            remaining = close_remaining

        if abs(remaining) > _EPSILON:
            lots.append(
                {
                    "remaining": remaining,
                    "order_id": order_id,
                    "account": account,
                    "strategy_id": _normalise_text(record.strategy_id),
                    "strategy_name": _normalise_text(record.strategy_name),
                    "opened_at": executed_at,
                    "side": side,
                }
            )

    return attributions
