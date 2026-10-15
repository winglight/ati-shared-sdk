"""Canonical fill/lot performance accounting, independent of runners and storage.

Never infer economic profit from an order status, a strategy name, or a broker's
aggregate PnL. Replay complete execution history before applying query filters.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.pricing_defaults import resolve_index_future_point_value

VERSION = "fill-lot-performance.v2"
MARKET_TZ = ZoneInfo("America/New_York")
ZERO = Decimal(0)


def decimal(value: Any) -> Decimal | None:
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        result = (
            value
            if isinstance(value, datetime)
            else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        )
        return (
            result.replace(tzinfo=timezone.utc)
            if result.tzinfo is None
            else result.astimezone(timezone.utc)
        )
    except ValueError:
        return None


def decoded(value: Any, default: Any = None) -> Any:
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return default
    return value if value is not None else default


def execution_evidence(metadata: Any) -> Mapping[str, Any]:
    meta = decoded(metadata, {})
    if not isinstance(meta, Mapping):
        return {}
    extensions = meta.get("extensions")
    accounting = extensions.get("accounting") if isinstance(extensions, Mapping) else None
    evidence = accounting.get("executionEvidence") if isinstance(accounting, Mapping) else None
    return evidence if isinstance(evidence, Mapping) else {}


def period_bounds(grain: str, anchor: date) -> tuple[datetime, datetime]:
    if grain == "day":
        start, end = anchor, anchor + timedelta(days=1)
    elif grain == "week":
        start = anchor - timedelta(days=anchor.weekday())
        end = start + timedelta(days=7)
    elif grain == "month":
        start = anchor.replace(day=1)
        end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    elif grain == "year":
        start, end = date(anchor.year, 1, 1), date(anchor.year + 1, 1, 1)
    else:
        raise ValueError("grain must be day, week, month or year")
    return tuple(
        datetime.combine(d, datetime.min.time(), MARKET_TZ).astimezone(timezone.utc)
        for d in (start, end)
    )


@dataclass
class Lot:
    fill: dict[str, Any]
    remaining: Decimal
    round_id: str


@dataclass
class Round:
    id: str
    owner: str
    opened_at: datetime
    symbol: str
    currency: str
    quantity: Decimal = ZERO
    gross: Decimal = ZERO
    fees: Decimal = ZERO
    closed_at: datetime | None = None
    issues: set[str] = field(default_factory=set)


class PerformanceLedger:
    def to_read_model(self) -> dict[str, Any]:
        """Export a frozen replay for consumers to filter without database access."""
        def encode(value):
            if isinstance(value, Decimal):
                return str(value)
            if isinstance(value, datetime):
                return value.isoformat()
            if isinstance(value, set):
                return sorted(value)
            raise TypeError(f"Unsupported ledger value: {type(value).__name__}")

        return json.loads(json.dumps({
            "calculationVersion": VERSION,
            "ledgerRevision": self.revision,
            "events": self.events,
            "rounds": [asdict(cycle) for cycle in self.rounds.values()],
            "issues": self.issues,
        }, default=encode))

    @classmethod
    def from_read_model(cls, payload: Mapping[str, Any]) -> PerformanceLedger:
        """Restore an Orders replay, preserving decimal precision and timestamps."""
        if not isinstance(payload, Mapping) or not isinstance(payload.get("ledgerRevision"), str):
            raise ValueError("Invalid performance ledger envelope")
        if payload["calculationVersion"] != VERSION:
            raise ValueError("Unsupported performance calculation version")
        for key in ("events", "issues", "rounds"):
            if not isinstance(payload[key], list) or any(not isinstance(row, Mapping) for row in payload[key]):
                raise ValueError(f"Invalid performance ledger {key}")
        ledger = cls([])
        ledger.revision = payload["ledgerRevision"]
        ledger.events = [
            {key: timestamp(value) if key in {"at", "openedAt"}
             else Decimal(value) if value is not None and key in {
                 "qty", "price", "multiplier", "fee", "orderQty", "reportedPnl", "gross", "net",
             } else value for key, value in event.items()}
            for event in payload["events"]
        ]
        ledger.issues = [{**issue, "at": timestamp(issue["at"])} for issue in payload["issues"]]
        for row in payload["rounds"]:
            cycle = Round(**{
                **row,
                "opened_at": timestamp(row["opened_at"]),
                "closed_at": timestamp(row["closed_at"]),
                "quantity": Decimal(row["quantity"]),
                "gross": Decimal(row["gross"]),
                "fees": Decimal(row["fees"]),
                "issues": set(row["issues"]),
            })
            ledger.rounds[cycle.id] = cycle
        return ledger

    def __init__(self, rows: Iterable[Mapping[str, Any]]) -> None:
        self.events: list[dict[str, Any]] = []
        self.rounds: dict[str, Round] = {}
        self.lots: dict[tuple[str, ...], list[Lot]] = defaultdict(list)
        self.issues: list[dict[str, Any]] = []
        self._link_used: dict[tuple[str, str], Decimal] = defaultdict(lambda: ZERO)
        self._active_rounds: dict[tuple[str, ...], str] = {}
        normalized = [self._normalize(dict(row)) for row in rows]
        self._openers = {f["orderId"]: f for f in normalized if f["orderId"]}
        # Database row order and repeated delivery do not define a revision.
        self.revision = hashlib.sha256(
            json.dumps(
                sorted(
                    {
                        json.dumps(f, default=str, sort_keys=True, separators=(",", ":"))
                        for f in normalized
                    }
                ),
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        seen: dict[tuple[str, str], str] = {}
        for fill in sorted(
            normalized,
            key=lambda f: (f["at"] or datetime.min.replace(tzinfo=timezone.utc), f["id"]),
        ):
            identity = (fill["adapter"], fill["id"])
            digest = hashlib.sha256(
                json.dumps(fill, default=str, sort_keys=True).encode()
            ).hexdigest()
            if identity in seen:
                if seen[identity] != digest:
                    self._issue(fill, "CONFLICTING_EXECUTION_ID")
                continue
            seen[identity] = digest
            self._apply(fill)

    def _normalize(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = decoded(row.get("raw_payload"), {})
        payload = payload if isinstance(payload, Mapping) else {}
        order_meta = payload.get("metadata") or {}
        order_meta = order_meta if isinstance(order_meta, Mapping) else {}
        meta = decoded(row.get("adapter_metadata"), {})
        accounting = (
            (meta.get("extensions") or {}).get("accounting") or {}
            if isinstance(meta, Mapping)
            else {}
        )
        policy = accounting.get("realizedPnl") or {}
        ownership = accounting.get("ownership") or {}
        evidence = execution_evidence(meta)
        proven_account = str(evidence.get("account") or "")
        contract_id = (
            evidence.get("contractId")
            or payload.get("contract_id")
            or order_meta.get("contractId")
            or order_meta.get("contract_id")
        )
        multiplier = decimal(
            row.get("price_multiplier")
            or row.get("multiplier")
            or policy.get("priceMultiplier")
            or payload.get("multiplier")
        )
        sec = str(
            row.get("sec_type") or row.get("asset_class") or payload.get("secType") or ""
        ).upper()
        if multiplier is None:
            known = resolve_index_future_point_value(str(row.get("symbol") or ""))
            multiplier = (
                decimal(known)
                if known is not None
                else Decimal(1)
                if sec in {"STK", "CASH", "CRYPTO", "EQUITY", "ETF", "CRYPTO_SPOT"}
                else None
            )
        deployment = ownership.get("deploymentId", row.get("deployment_id"))
        owner = str(
            ownership.get("ownerId")
            or row.get("metrics_owner_id")
            or (f"spec-deployment:{deployment}" if deployment else row.get("strategy") or "")
        )
        owner = owner or (
            "MANUAL"
            if str(row.get("order_source") or "").lower() in {"manual", "user"}
            else "UNATTRIBUTED"
        )
        links = decoded(ownership.get("entryLinks", row.get("entry_order_links")), [])
        return {
            "id": str(evidence.get("sourceExecutionId") or row.get("adapter_execution_id") or ""),
            "orderId": str(row.get("order_id") or ""),
            "rootOrderId": str(row.get("parent_order_id") or row.get("order_id") or ""),
            "adapter": str(row.get("adapter_id") or ""),
            "account": str(row.get("account") or proven_account),
            "scopeConflict": bool(
                proven_account and row.get("account") and str(row["account"]) != proven_account
            ),
            "instrument": str(
                row.get("instrument_id")
                or row.get("contract_fingerprint")
                or (f"conid:{contract_id}" if contract_id else None)
                or row.get("local_symbol")
                or evidence.get("localSymbol")
                or ""
            ),
            "symbol": str(row.get("symbol") or ""),
            "secType": sec,
            "at": timestamp(row.get("fill_time")),
            "qty": decimal(row.get("quantity")),
            "price": decimal(row.get("price")),
            "multiplier": multiplier,
            "fee": decimal(row.get("commission")),
            "currency": str(
                row.get("pnl_currency")
                or policy.get("currency")
                or evidence.get("currency")
                or row.get("currency")
                or ""
            ),
            "feeCurrency": str(row.get("commission_currency") or row.get("currency") or ""),
            "side": str(row.get("side") or row.get("action") or "").upper(),
            "owner": owner,
            "name": str(row.get("strategy_name") or owner),
            "packageId": ownership.get("packageId", row.get("package_id")),
            "versionId": ownership.get("versionId", row.get("package_version_id")),
            "deploymentId": deployment,
            "group": str(ownership.get("positionGroupId", row.get("position_group_id")) or ""),
            "closeOnly": str(
                row.get("position_effect")
                or payload.get("positionEffect")
                or order_meta.get("position_effect")
                or ""
            ).lower()
            in {"close", "closing", "reduce"}
            or bool(
                payload.get("reduceOnly")
                or payload.get("close_only")
                or order_meta.get("close_position")
                or order_meta.get("closePosition")
            ),
            "links": links if isinstance(links, list) else [],
            "orderQty": decimal(row.get("order_filled_quantity")),
            "reportedPnl": decimal(row.get("realized_pnl")),
            "reportedIncludesFees": policy.get("includeCommission"),
        }

    def _issue(self, fill: dict[str, Any], code: str, owner: str | None = None) -> None:
        self.issues.append(
            {
                "fillId": fill["id"],
                "orderId": fill["orderId"],
                "at": fill["at"],
                "owner": owner or fill["owner"],
                "packageId": fill["packageId"],
                "versionId": fill["versionId"],
                "code": code,
            }
        )
        if owner is None:
            for link in fill["links"]:
                opener = self._openers.get(str(link.get("order_id") or link.get("orderId") or ""))
                linked_owner = (
                    (opener or {}).get("owner") or link.get("strategy_id") or link.get("strategyId")
                )
                if linked_owner and linked_owner != fill["owner"]:
                    source = opener or fill
                    self.issues.append(
                        {
                            "fillId": fill["id"],
                            "orderId": fill["orderId"],
                            "at": fill["at"],
                            "owner": str(linked_owner),
                            "packageId": source["packageId"],
                            "versionId": source["versionId"],
                            "code": code,
                        }
                    )

    def _event(
        self,
        fill: dict[str, Any],
        owner_fill: dict[str, Any],
        qty: Decimal,
        gross: Decimal | None,
        fee: Decimal | None,
        *,
        entry: Lot | None = None,
    ) -> None:
        self.events.append(
            {
                **owner_fill,
                "id": fill["id"],
                "at": fill["at"],
                "orderId": fill["orderId"],
                "qty": qty,
                "gross": gross,
                "fee": fee,
                "net": gross - fee if gross is not None and fee is not None else None,
                "price": fill["price"],
                "entryId": entry.fill["id"] if entry else None,
                "openedAt": entry.fill["at"] if entry else None,
                "roundId": entry.round_id if entry else None,
                "side": fill["side"],
                "openingSide": owner_fill["side"],
                "executedBy": fill["owner"],
            }
        )

    def _apply(self, fill: dict[str, Any]) -> None:
        if fill["scopeConflict"]:
            self._issue(fill, "ACCOUNT_EVIDENCE_CONFLICT")
            return
        required = (
            fill["id"],
            fill["adapter"],
            fill["account"],
            fill["instrument"],
            fill["currency"],
            fill["at"],
        )
        if (
            not all(required)
            or fill["qty"] is None
            or fill["qty"] <= 0
            or fill["price"] is None
            or fill["price"] <= 0
            or fill["multiplier"] is None
            or fill["multiplier"] <= 0
            or fill["side"] not in {"BUY", "SELL", "BOT", "SLD"}
        ):
            self._issue(fill, "INCOMPLETE_EXECUTION_FACT")
            return
        if fill["fee"] is not None and (
            fill["fee"] != 0 and fill["feeCurrency"] != fill["currency"]
        ):
            self._issue(fill, "FEE_CURRENCY_OR_AMOUNT_UNSUPPORTED")
            fill["fee"] = None
        if fill["fee"] is None:
            self._issue(fill, "PENDING_FEES")
        direction = 1 if fill["side"] in {"BUY", "BOT"} else -1
        key = (fill["adapter"], fill["account"], fill["instrument"], fill["currency"])
        lots = self.lots[key]
        remaining = fill["qty"]
        assigned_fee = ZERO
        links = fill["links"]
        targets: list[tuple[Lot, Decimal]] = []
        reserved: dict[str, Decimal] = defaultdict(lambda: ZERO)
        if links:
            # Links are order-level totals. Consume each link across the close's
            # individual fills, never repeat the full link for every partial fill.
            for link in links:
                order_id = str(link.get("order_id") or link.get("orderId") or "")
                planned = decimal(link.get("quantity"))
                if planned is None or planned <= 0:
                    self._issue(fill, "INVALID_ENTRY_LINK")
                    continue
                left = planned - self._link_used[(fill["rootOrderId"], order_id)]
                for lot in lots:
                    opposite = (lot.fill["side"] in {"BUY", "BOT"}) != (direction == 1)
                    if (
                        order_id not in {lot.fill["orderId"], lot.fill["rootOrderId"]}
                        or not opposite
                        or lot.remaining <= 0
                        or left <= 0
                        or remaining <= 0
                    ):
                        continue
                    qty = min(lot.remaining - reserved[lot.fill["id"]], left, remaining)
                    if qty <= 0:
                        continue
                    reserved[lot.fill["id"]] += qty
                    targets.append((lot, qty))
                    left -= qty
                    remaining -= qty
                    self._link_used[(fill["rootOrderId"], order_id)] += qty
            if remaining > 0:
                self._issue(fill, "UNRESOLVED_ENTRY_LINK")
        else:
            for lot in lots:
                opposite = (lot.fill["side"] in {"BUY", "BOT"}) != (direction == 1)
                if not opposite or lot.remaining <= 0 or remaining <= 0:
                    continue
                if fill["closeOnly"] and fill["group"] and lot.fill["group"] != fill["group"]:
                    continue
                qty = min(remaining, lot.remaining)
                targets.append((lot, qty))
                remaining -= qty
        for index, (lot, qty) in enumerate(targets):
            fee = None if fill["fee"] is None else fill["fee"] * qty / fill["qty"]
            if fee is not None:
                if index == len(targets) - 1 and remaining == 0:
                    fee = fill["fee"] - assigned_fee
                assigned_fee += fee
            gross = (
                (fill["price"] - lot.fill["price"])
                * (1 if lot.fill["side"] in {"BUY", "BOT"} else -1)
                * qty
                * lot.fill["multiplier"]
            )
            lot.remaining -= qty
            self._event(fill, lot.fill, qty, gross, fee, entry=lot)
            cycle = self.rounds[lot.round_id]
            cycle.quantity -= qty
            cycle.gross += gross
            if fee is None:
                cycle.issues.add("PENDING_FEES")
                self._issue(fill, "PENDING_FEES", lot.fill["owner"])
            else:
                cycle.fees += fee
            if cycle.quantity == 0:
                cycle.closed_at = fill["at"]
        if remaining > 0:
            fee = None if fill["fee"] is None else fill["fee"] - assigned_fee
            if links or fill["closeOnly"]:
                self._issue(fill, "MISSING_OPENING_LOT")
                self._event(fill, fill, remaining, None, fee)
                return
            round_key = (*key, fill["owner"], str(fill["versionId"]), fill["group"], str(direction))
            round_id = self._active_rounds.get(round_key)
            if round_id is None or self.rounds[round_id].closed_at is not None:
                round_id = ":".join((*round_key, fill["id"]))
                self._active_rounds[round_key] = round_id
                self.rounds[round_id] = Round(
                    round_id, fill["owner"], fill["at"], fill["symbol"], fill["currency"]
                )
            cycle = self.rounds[round_id]
            cycle.quantity += remaining
            if fee is None:
                cycle.issues.add("PENDING_FEES")
            else:
                cycle.fees += fee
            lots.append(Lot(fill, remaining, round_id))
            self._event(fill, fill, remaining, ZERO, fee)

    def snapshot(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        owners: set[str] | None = None,
        package_id: int | None = None,
        version_id: int | None = None,
        symbol: str | None = None,
    ) -> dict[str, Any]:
        def selected(event: Mapping[str, Any], *, check_time: bool = True) -> bool:
            at = event.get("at")
            return (
                (
                    not check_time
                    or (
                        at is not None
                        and (start is None or at >= start)
                        and (end is None or at < end)
                    )
                )
                and (owners is None or event.get("owner") in owners)
                and (package_id is None or event.get("packageId") == package_id)
                and (version_id is None or event.get("versionId") == version_id)
                and (symbol is None or str(event.get("symbol") or "").upper() == symbol.upper())
            )

        events = [e for e in self.events if selected(e)]
        relevant_owners = {e["owner"] for e in self.events if selected(e, check_time=False)}
        issues = [
            i
            for i in self.issues
            if (i["at"] is None or end is None or i["at"] < end)
            and (owners is None or i["owner"] in owners)
            and (
                package_id is None or i["packageId"] == package_id or i["owner"] in relevant_owners
            )
            and (version_id is None or i["versionId"] == version_id)
        ]
        rounds = []
        representatives = {e["roundId"]: e for e in self.events if e.get("roundId")}
        for cycle in self.rounds.values():
            representative = representatives.get(cycle.id)
            if (
                cycle.closed_at
                and representative
                and selected({**representative, "at": cycle.closed_at})
            ):
                rounds.append(
                    {
                        "id": cycle.id,
                        "owner": cycle.owner,
                        "at": cycle.closed_at,
                        "openedAt": cycle.opened_at,
                        "symbol": cycle.symbol,
                        "net": cycle.gross - cycle.fees if not cycle.issues else None,
                    }
                )
        by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for event in events:
            by_day[event["at"].astimezone(MARKET_TZ).date().isoformat()].append(event)
        daily = []
        for day, items in sorted(by_day.items()):
            day_rounds = [
                r for r in rounds if r["at"].astimezone(MARKET_TZ).date().isoformat() == day
            ]
            daily.append({"date": day, **aggregate(items, day_rounds)})
        contributions = []
        contribution_keys = {(e["owner"], e["packageId"], e["versionId"]) for e in events}
        for owner, package, version in sorted(contribution_keys, key=str):
            items = [
                e
                for e in events
                if (e["owner"], e["packageId"], e["versionId"]) == (owner, package, version)
            ]
            first = items[0]
            scoped_rounds = [
                r
                for r in rounds
                if r["owner"] == owner and representatives[r["id"]]["versionId"] == version
            ]
            totals = aggregate(items, scoped_rounds)
            owner_issues = [i for i in issues if i["owner"] == owner]
            if owner_issues:
                for field_name in (
                    "grossRealizedPnl",
                    "fees",
                    "netRealizedPnl",
                    "netPnl",
                    "winRate",
                    "profitFactor",
                ):
                    totals[field_name] = None
            contributions.append(
                {
                    "ownerId": owner,
                    "name": first["name"],
                    "packageId": first["packageId"],
                    "versionId": first["versionId"],
                    "deploymentId": first["deploymentId"],
                    "quality": "INCOMPLETE" if owner_issues else "COMPLETE",
                    **totals,
                }
            )
        metrics = aggregate(events, rounds)
        if issues:
            for key in (
                "grossRealizedPnl",
                "fees",
                "netRealizedPnl",
                "netPnl",
                "winRate",
                "profitFactor",
            ):
                metrics[key] = None
        cumulative = peak = drawdown = ZERO
        curve_complete = not issues
        for day in daily:
            if day["netRealizedPnl"] is None or not curve_complete:
                day["cumulativePnl"] = None
                day["drawdown"] = None
                curve_complete = False
                continue
            cumulative += Decimal(day["netRealizedPnl"])
            peak = max(peak, cumulative)
            drawdown = max(drawdown, peak - cumulative)
            day["cumulativePnl"] = str(cumulative)
            day["drawdown"] = str(peak - cumulative)
        metrics["maxDrawdown"] = (
            None if issues or metrics["netRealizedPnl"] is None else str(drawdown)
        )
        metrics["sharpe"] = None
        return {
            "schemaVersion": 2,
            "calculationVersion": VERSION,
            "ledgerRevision": self.revision,
            "dateBasis": "NEW_YORK_CALENDAR_DATE",
            "timezone": str(MARKET_TZ),
            "quality": {
                "status": "INCOMPLETE"
                if issues or metrics["netRealizedPnl"] is None
                else "COMPLETE",
                "issues": [{**i, "at": i["at"].isoformat() if i["at"] else None} for i in issues],
            },
            "metrics": metrics,
            "byDay": daily,
            "contributions": contributions,
            "events": events,
            "rounds": rounds,
        }


def aggregate(events: list[dict[str, Any]], rounds: list[dict[str, Any]]) -> dict[str, Any]:
    currencies = {e["currency"] for e in events}
    complete = len(currencies) <= 1 and all(e["net"] is not None for e in events)
    values = [r["net"] for r in rounds if r["net"] is not None]
    profit = sum((v for v in values if v > 0), ZERO)
    loss = -sum((v for v in values if v < 0), ZERO)
    return {
        "currency": next(iter(currencies)) if len(currencies) == 1 else None,
        "grossRealizedPnl": str(sum((e["gross"] for e in events), ZERO)) if complete else None,
        "fees": str(sum((e["fee"] for e in events), ZERO)) if complete else None,
        "netRealizedPnl": str(sum((e["net"] for e in events), ZERO)) if complete else None,
        "netPnl": str(sum((e["net"] for e in events), ZERO)) if complete else None,
        "unrealizedPnl": None,
        "tradeCount": len(rounds),
        "fillCount": len({e["id"] for e in events}),
        "filledOrderCount": len({e["orderId"] for e in events}),
        "winCount": sum(v > 0 for v in values),
        "lossCount": sum(v < 0 for v in values),
        "flatCount": sum(v == 0 for v in values),
        "winRate": sum(v > 0 for v in values) / len(rounds)
        if rounds and len(values) == len(rounds)
        else None,
        "profitFactor": float(profit / loss) if loss and len(values) == len(rounds) else None,
    }
