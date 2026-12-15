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
    def active_strategy_positions(self, *, account: str, instrument: str, quantity: Any) -> list[dict[str, Any]]:
        """Replay the current broker episode, preserving historical accounting untouched.

        Walk real executions backwards from the observed net quantity to its
        latest flat boundary. Historical unresolved links cannot create inventory
        in a later episode. The caller must supply the broker's quantity, never a
        strategy target or an authored pre-trade position hint.
        """
        remaining = decimal(quantity)
        if remaining is None:
            raise ValueError("strategy_position_broker_quantity_unavailable")
        if remaining == 0:
            return []
        def inventory_fact(source):
            row = dict(source)
            if instrument.startswith("crypto-spot:") and row.get("instrument_id") == instrument:
                native = (decoded(row.get("adapter_metadata"), {}).get("native") or {})
                quantity = decimal(native.get("fillQuantityDecimal"))
                if quantity is None:
                    # A float-only historical fill cannot prove exact inventory.
                    row["quantity"] = None
                    return row
                fee = native.get("fee") or {}
                base = instrument.split(":", 2)[1].split("-", 1)[0]
                if fee.get("currency") == base:
                    amount = decimal(fee.get("amount"))
                    if amount is None or amount < 0:
                        row["quantity"] = None
                        return row
                    side = str(row.get("side") or row.get("action") or "").upper()
                    quantity += -amount if side in {"BUY", "BOT"} else amount
                row["quantity"] = quantity
            elif instrument.startswith("crypto-perpetual:") and row.get("instrument_id") == instrument:
                native = (decoded(row.get("adapter_metadata"), {}).get("native") or {})
                row["quantity"] = decimal(native.get("fillQuantityDecimal"))
            return row

        rows = [(row, self._normalize(row)) for row in map(inventory_fact, self._source_rows)]
        rows = [(row, fill) for row, fill in rows
                if fill["account"] == account and (fill["instrument"] == instrument
                    or (instrument.startswith("conid:") and str(fill["contractId"]) == instrument[6:]))]
        selected = []
        # Keep conflicting deliveries in the selected replay so the canonical
        # engine reports their evidence conflict instead of picking one silently.
        groups: dict[tuple[str, str], list[tuple[Mapping[str, Any], dict[str, Any]]]] = defaultdict(list)
        for row, fill in rows:
            groups[(fill["adapter"], fill["id"])].append((row, fill))
        ordered = sorted(groups.values(), key=lambda group: (
            group[0][1]["at"] or datetime.min.replace(tzinfo=timezone.utc), group[0][1]["id"]), reverse=True)
        for group in ordered:
            row, fill = group[0]
            if (not fill["id"] or fill["at"] is None or fill["qty"] is None or fill["qty"] <= 0
                    or fill["side"] not in {"BUY", "BOT", "SELL", "SLD"}):
                raise ValueError("strategy_position_execution_boundary_unavailable")
            selected.extend(group)
            remaining -= fill["qty"] * (1 if fill["side"] in {"BUY", "BOT"} else -1)
            if remaining == 0:
                opening_order = fill["orderId"]
                episode = [
                    self._restore_manual_open_at_flat_boundary(row, fact)
                    if (opening_order and fact["orderId"] == opening_order
                        and fact["adapter"] == fill["adapter"] and fact["side"] == fill["side"])
                    else row
                    for row, fact in selected
                ]
                return PerformanceLedger(episode).open_strategy_positions()
        raise ValueError("strategy_position_flat_boundary_unavailable")

    @staticmethod
    def _restore_manual_open_at_flat_boundary(row, fill):
        # The live broker quantity and native executions locate the last flat
        # boundary. A legacy attribution can label that first manual fill as a
        # close by consuming a stale historical lot. Only the live replay may
        # disregard that derived label, using evidence frozen with the fill.
        if (fill["adapter"] != "ibkr_paper" or fill["secType"] != "FUT"
                or not fill["closeOnly"] or fill["scopeConflict"]
                or str(row.get("order_source") or "").lower() != "manual"
                or row.get("parent_order_id") or row.get("reduce_only")):
            return row
        payload = decoded(row.get("raw_payload"), {})
        if not isinstance(payload, Mapping):
            return row
        metadata = payload.get("metadata") or {}
        if not isinstance(metadata, Mapping):
            return row
        for container in (payload, metadata):
            if (any(container.get(key) for key in (
                    "position_effect", "positionEffect", "order_intent", "orderIntent", "intent_type", "intentType",
                    "close_position", "closePosition", "close_only", "reduce_only", "reduceOnly",
                    "exit_id", "exitId", "strategy_position_scope", "performanceEntryLinks",
                )) or str(container.get("ibOpenClose") or "").upper() == "C"
                    or str(container.get("execution_kind") or container.get("executionKind") or "").lower() == "exit"):
                return row
        meta = decoded(row.get("adapter_metadata"), {})
        if not isinstance(meta, Mapping):
            return row
        accounting = (meta.get("extensions") or {}).get("accounting") or {}
        owner = accounting.get("ownership") or {}
        native = meta.get("native") or {}
        evidence = execution_evidence(meta)
        if (not isinstance(native, Mapping) or native.get("openClose") != "O"
                or owner.get("ownerId") != "MANUAL" or owner.get("entryLinks") != []
                or any(owner.get(key) for key in ("deploymentId", "workflowId", "specHash", "positionGroupId"))
                or evidence.get("account") != fill["account"] or not evidence.get("contractId")
                or f"conid:{evidence['contractId']}" != fill["instrument"]
                or evidence.get("sourceExecutionId") != row.get("adapter_execution_id")):
            return row
        return {**row, "position_effect": "OPEN", "strategy_name": "Manual", "workflow_id": None, "spec_hash": None}

    def open_strategy_positions(self) -> list[dict[str, Any]]:
        """Project surviving native lots; never reconstruct inventory from order status."""
        groups: dict[str, list[Lot]] = defaultdict(list)
        opening_specs: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for lots in self.lots.values():
            for lot in lots:
                opening_specs[lot.round_id].add((lot.fill["workflowId"], lot.fill["specHash"]))
                if lot.remaining > 0:
                    groups[lot.round_id].append(lot)
        result = []
        for identity, lots in sorted(groups.items()):
            first = lots[0].fill
            quantity = sum((lot.remaining for lot in lots), ZERO)
            links: dict[str, Decimal] = defaultdict(lambda: ZERO)
            for lot in lots:
                links[lot.fill["rootOrderId"]] += lot.remaining
            cycle = self.rounds[identity]
            hard_issues = {"CONFLICTING_EXECUTION_ID", "ACCOUNT_EVIDENCE_CONFLICT", "INCOMPLETE_EXECUTION_FACT",
                           "POSITION_EFFECT_EVIDENCE_CONFLICT", "OPEN_WITH_ENTRY_LINKS", "INVALID_ENTRY_LINK",
                           "UNRESOLVED_ENTRY_LINK", "MISSING_OPENING_LOT"}
            result.append({
                "positionId": hashlib.sha256(identity.encode()).hexdigest(), "ownerId": first["owner"],
                "deploymentId": first["deploymentId"], "strategyName": first["name"],
                "workflowId": first["workflowId"], "specHash": first["specHash"],
                "account": first["account"], "instrumentId": first["instrument"],
                "symbol": first["symbol"], "localSymbol": first["localSymbol"],
                "contractId": first["contractId"],
                "side": "LONG" if first["side"] in {"BUY", "BOT"} else "SHORT",
                "quantity": str(quantity),
                "avgCost": str(sum((lot.remaining * lot.fill["price"] for lot in lots), ZERO) / quantity),
                "openedAt": cycle.opened_at.isoformat(),
                "entryLinks": [{"order_id": key, "quantity": str(value)} for key, value in sorted(links.items())],
                "issues": sorted(({"OPENING_SPEC_IDENTITY_CONFLICT"}
                    if len(opening_specs[identity]) > 1 else set()) | {issue["code"] for issue in self.issues
                    if issue["code"] in hard_issues and issue["instrument"] == first["instrument"]
                    and issue["owner"] == first["owner"] and issue["at"] is not None
                    and issue["at"] >= cycle.opened_at}),
            })
        return result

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

        return json.loads(
            json.dumps(
                {
                    "calculationVersion": VERSION,
                    "ledgerRevision": self.revision,
                    "reportingPolicy": self.reporting_policy,
                    "events": self.events,
                    "rounds": [asdict(cycle) for cycle in self.rounds.values()],
                    "issues": self.issues,
                },
                default=encode,
            )
        )

    @classmethod
    def from_read_model(cls, payload: Mapping[str, Any]) -> PerformanceLedger:
        """Restore an Orders replay, preserving decimal precision and timestamps."""
        if not isinstance(payload, Mapping) or not isinstance(payload.get("ledgerRevision"), str):
            raise ValueError("Invalid performance ledger envelope")
        if payload["calculationVersion"] != VERSION:
            raise ValueError("Unsupported performance calculation version")
        for key in ("events", "issues", "rounds"):
            if not isinstance(payload[key], list) or any(
                not isinstance(row, Mapping) for row in payload[key]
            ):
                raise ValueError(f"Invalid performance ledger {key}")
        ledger = cls([])
        ledger.revision = payload["ledgerRevision"]
        policy = payload.get("reportingPolicy")
        if policy not in {None, "paper_matched_only"}:
            raise ValueError("Unsupported performance reporting policy")
        ledger.reporting_policy = policy
        ledger.events = [
            {
                key: timestamp(value)
                if key in {"at", "openedAt"}
                else Decimal(value)
                if value is not None
                and key
                in {
                    "qty",
                    "price",
                    "multiplier",
                    "fee",
                    "orderQty",
                    "reportedPnl",
                    "gross",
                    "net",
                }
                else value
                for key, value in event.items()
            }
            for event in payload["events"]
        ]
        ledger.issues = [{**issue, "at": timestamp(issue["at"])} for issue in payload["issues"]]
        for row in payload["rounds"]:
            cycle = Round(
                **{
                    **row,
                    "opened_at": timestamp(row["opened_at"]),
                    "closed_at": timestamp(row["closed_at"]),
                    "quantity": Decimal(row["quantity"]),
                    "gross": Decimal(row["gross"]),
                    "fees": Decimal(row["fees"]),
                    "issues": set(row["issues"]),
                }
            )
            ledger.rounds[cycle.id] = cycle
        return ledger

    def __init__(self, rows: Iterable[Mapping[str, Any]]) -> None:
        self._source_rows = [dict(row) for row in rows]
        self.reporting_policy: str | None = None
        self.events: list[dict[str, Any]] = []
        self.rounds: dict[str, Round] = {}
        self.lots: dict[tuple[str, ...], list[Lot]] = defaultdict(list)
        self.issues: list[dict[str, Any]] = []
        self._link_used: dict[tuple[str, ...], Decimal] = defaultdict(lambda: ZERO)
        self._active_rounds: dict[tuple[str, ...], str] = {}
        self._hint_consumed: dict[tuple[str, ...], Decimal] = defaultdict(lambda: ZERO)
        normalized = [self._normalize(dict(row)) for row in self._source_rows]
        self.recovered_manual_open_orders = self._recover_linked_manual_openings(normalized)
        self._openers = {
            (f["adapter"], f["account"], f["instrument"], f["currency"], f["orderId"]): f
            for f in normalized
            if f["orderId"]
        }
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

    @staticmethod
    def _position_round_key(fill):
        direction = "1" if fill["side"] in {"BUY", "BOT"} else "-1"
        return (fill["adapter"], fill["account"], fill["instrument"], fill["currency"],
                fill["owner"], str(fill["versionId"]), fill["group"], direction)

    def _recover_linked_manual_openings(self, normalized):
        """Use a filled exit's verified lifecycle to recover its manual opener."""
        candidates = defaultdict(list)
        for index, (row, fill) in enumerate(zip(self._source_rows, normalized, strict=True)):
            if not fill["orderId"] or fill["at"] is None or fill["qty"] is None or fill["qty"] <= 0:
                continue
            restored = self._restore_manual_open_at_flat_boundary(row, fill)
            if restored is not row:
                candidates[(*self._position_round_key(fill)[:4], fill["orderId"])].append(
                    (index, self._normalize(restored))
                )
        recovered = set()
        if not candidates:
            return recovered
        for row, close in zip(self._source_rows, normalized):
            if (close["adapter"] != "ibkr_paper" or close["scopeConflict"] or not close["closeOnly"]
                    or close["owner"] != "MANUAL" or close["at"] is None or len(close["links"]) != 1
                    or close["qty"] is None or close["qty"] <= 0 or row.get("order_source") != "risk"):
                continue
            link = close["links"][0]
            if not isinstance(link, Mapping):
                continue
            order_id = str(link.get("order_id") or "")
            key = (*self._position_round_key(close)[:4], order_id)
            matches = candidates.get(key)
            if not matches or key in recovered:
                continue
            payload = decoded(row.get("raw_payload"), {})
            metadata = payload.get("metadata") if isinstance(payload, Mapping) else None
            scope = metadata.get("strategy_position_scope") if isinstance(metadata, Mapping) else None
            meta = decoded(row.get("adapter_metadata"), {})
            accounting = ((meta.get("extensions") or {}).get("accounting") or {}) if isinstance(meta, Mapping) else {}
            owner = accounting.get("ownership") or {}
            native = meta.get("native") if isinstance(meta, Mapping) else None
            evidence = execution_evidence(meta)
            if (not isinstance(scope, Mapping) or scope.get("ownerId") != "MANUAL"
                    or owner.get("ownerId") != "MANUAL" or owner.get("entryLinks") != close["links"]
                    or not isinstance(native, Mapping) or native.get("openClose") != "C"
                    or evidence.get("account") != close["account"]
                    or f"conid:{evidence.get('contractId')}" != close["instrument"]
                    or not evidence.get("sourceExecutionId")
                    or evidence["sourceExecutionId"] != row.get("adapter_execution_id")):
                continue
            scope_links = scope.get("entryLinks")
            if not isinstance(scope_links, list) or len(scope_links) != 1 or not isinstance(scope_links[0], Mapping):
                continue
            quantity = decimal(link.get("quantity"))
            if (not order_id or str(scope_links[0].get("order_id")) != order_id or quantity is None
                    or quantity < close["qty"] or decimal(scope_links[0].get("quantity")) != quantity):
                continue
            openers = [opening for _, opening in matches]
            first = min(openers, key=lambda opening: (opening["at"], opening["id"]))
            round_key = self._position_round_key(first)
            identity = hashlib.sha256(":".join((*round_key, first["id"])).encode()).hexdigest()
            if (scope.get("positionId") != identity or self._position_round_key(close)[-1] == round_key[-1]
                    or any(opening["at"] >= close["at"] or self._position_round_key(opening) != round_key for opening in openers)
                    or sum({opening["id"]: opening["qty"] for opening in openers}.values(), ZERO) < quantity):
                continue
            for index, opening in matches:
                normalized[index] = opening
            recovered.add(key)
        return recovered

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
        # Authored intent is authoritative over derived order annotations, as
        # in Orders' legacy attribution adapter. Unknown legacy effects retain
        # the existing net-position matching behavior.
        effect = next(
            (
                normalized
                for candidate in (
                    payload.get("position_effect"),
                    payload.get("positionEffect"),
                    order_meta.get("position_effect"),
                    order_meta.get("positionEffect"),
                    row.get("position_effect"),
                )
                if (normalized := str(candidate or "").strip().lower())
                in {"open", "opening", "close", "closing", "reduce", "reverse"}
            ),
            "",
        )
        position_hint = next(
            (
                value
                for container in (payload, order_meta)
                for key in (
                    "current_position",
                    "currentPosition",
                    "position",
                    "net_position",
                    "netPosition",
                )
                if (value := decimal(container.get(key))) is not None
            ),
            None,
        )
        side = str(row.get("side") or row.get("action") or "").upper()
        opposing_position = position_hint is not None and (
            (side in {"SELL", "SLD"} and position_hint > 0)
            or (side in {"BUY", "BOT"} and position_hint < 0)
        )
        # A proven opposite pre-fill position means the authored entry actually
        # reduces/reverses net exposure. Preserve prior execution netting there.
        open_only = effect in {"open", "opening"} and not opposing_position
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
            "workflowId": str(ownership.get("workflowId") or row.get("workflow_id") or payload.get("workflow_id") or ""),
            "specHash": str(ownership.get("specHash") or row.get("spec_hash") or payload.get("spec_hash") or ""),
            "localSymbol": str(row.get("local_symbol") or evidence.get("localSymbol") or ""),
            "contractId": contract_id,
            "group": str(ownership.get("positionGroupId", row.get("position_group_id")) or ""),
            "openOnly": open_only,
            "openOpposingPosition": position_hint
            if effect in {"open", "opening"} and opposing_position
            else None,
            "closeOnly": not open_only
            and (
                effect in {"close", "closing", "reduce"}
                or bool(
                    payload.get("reduceOnly")
                    or payload.get("close_only")
                    or order_meta.get("close_position")
                    or order_meta.get("closePosition")
                )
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
                "symbol": fill["symbol"],
                "adapter": fill["adapter"],
                "account": fill["account"],
                "instrument": fill["instrument"],
                "currency": fill["currency"],
            }
        )
        if owner is None:
            for link in fill["links"]:
                opener = self._openers.get(
                    (
                        fill["adapter"],
                        fill["account"],
                        fill["instrument"],
                        fill["currency"],
                        str(link.get("order_id") or link.get("orderId") or ""),
                    )
                )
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
                            "symbol": fill["symbol"],
                            "adapter": fill["adapter"],
                            "account": fill["account"],
                            "instrument": fill["instrument"],
                            "currency": fill["currency"],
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
        opposing_hint = fill["openOpposingPosition"]
        if opposing_hint is not None:
            consumed = self._hint_consumed[(*key, fill["rootOrderId"])]
            expected = opposing_hint + direction * consumed
            observed = sum(
                (lot.remaining if lot.fill["side"] in {"BUY", "BOT"} else -lot.remaining)
                for lot in lots
            )
            if observed != expected:
                # A stale hint cannot manufacture a verified close/reversal.
                self._issue(fill, "POSITION_EFFECT_EVIDENCE_CONFLICT")
                return
            self._hint_consumed[(*key, fill["rootOrderId"])] += fill["qty"]
        remaining = fill["qty"]
        assigned_fee = ZERO
        links = fill["links"]
        targets: list[tuple[Lot, Decimal]] = []
        reserved: dict[str, Decimal] = defaultdict(lambda: ZERO)
        if fill["openOnly"]:
            # An explicit entry cannot realize an opposite lot left behind by
            # incomplete/unresolved close history. Retain that earlier issue
            # and the entry as separate inventory instead of compounding it.
            if links:
                self._issue(fill, "OPEN_WITH_ENTRY_LINKS")
        elif links:
            # Links are order-level totals. Consume each link across the close's
            # individual fills, never repeat the full link for every partial fill.
            for link in links:
                order_id = str(link.get("order_id") or link.get("orderId") or "")
                planned = decimal(link.get("quantity"))
                if planned is None or planned <= 0:
                    self._issue(fill, "INVALID_ENTRY_LINK")
                    continue
                left = planned - self._link_used[(*key, fill["rootOrderId"], order_id)]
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
                    self._link_used[(*key, fill["rootOrderId"], order_id)] += qty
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
            if not fill["openOnly"] and (links or fill["closeOnly"]):
                self._issue(fill, "MISSING_OPENING_LOT")
                self._event(fill, fill, remaining, None, fee)
                return
            round_key = self._position_round_key(fill)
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
        reporting_policy: str | None = None,
        symbols: set[str] | None = None,
    ) -> dict[str, Any]:
        reporting_policy = reporting_policy or self.reporting_policy
        if reporting_policy == "paper_matched_only":
            return _paper_matched_snapshot(
                self,
                start=start,
                end=end,
                owners=owners,
                package_id=package_id,
                version_id=version_id,
                symbol=symbol,
                symbols=symbols,
            )
        if reporting_policy not in {None, "strict"}:
            raise ValueError("Unsupported performance reporting policy")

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
                and (
                    symbols is None
                    or str(event.get("symbol") or "").upper() in {s.upper() for s in symbols}
                )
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
            and (symbol is None or not i.get("symbol") or i["symbol"].upper() == symbol.upper())
            and (
                symbols is None
                or not i.get("symbol")
                or i["symbol"].upper() in {s.upper() for s in symbols}
            )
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
                "issues": [
                    {
                        **{k: v for k, v in i.items() if k != "account"},
                        "at": i["at"].isoformat() if i["at"] else None,
                    }
                    for i in issues
                ],
            },
            "metrics": metrics,
            "byDay": daily,
            "contributions": contributions,
            "events": events,
            "rounds": rounds,
        }


def count_realized_trades(events: Iterable[Mapping[str, Any]]) -> int:
    """Count each proven cycle with a realized allocation once in this scope.

    A fractional/partial exit is a trade, even while inventory remains open.
    Split fills/entry-lot allocations share the canonical round ID. Pure entries
    and unproven closes never manufacture a realized cycle identity.
    """
    return len({event['roundId'] for event in events
                if event.get('entryId') and event.get('roundId')
                and event.get('gross') is not None})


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
        # Keep the legacy closed-cycle field for existing qualification and
        # win-rate consumers; reports use the explicit realized count instead.
        "tradeCount": len(rounds),
        "realizedTradeCount": count_realized_trades(events),
        "completedTradeCount": len(rounds),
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


def _paper_matched_snapshot(ledger: PerformanceLedger, **filters: Any) -> dict[str, Any]:
    """Derived PAPER report; never mutate replay facts or hide hard data errors.

    The caller must establish a trusted PAPER account before opting in. Pairing
    remains the canonical replay's responsibility; this only selects its proven
    matched quantities and allocates their opening fees at realization time.
    """
    eligible = {"UNRESOLVED_ENTRY_LINK", "MISSING_OPENING_LOT"}
    end = filters.get("end")

    def in_scope(event: Mapping[str, Any], *, check_time: bool = True) -> bool:
        at = event.get("at")
        return (
            (
                not check_time
                or (
                    at is not None
                    and (filters.get("start") is None or at >= filters["start"])
                    and (end is None or at < end)
                )
            )
            and (filters.get("owners") is None or event.get("owner") in filters["owners"])
            and (
                filters.get("package_id") is None or event.get("packageId") == filters["package_id"]
            )
            and (
                filters.get("version_id") is None or event.get("versionId") == filters["version_id"]
            )
            and (
                filters.get("symbol") is None
                or str(event.get("symbol") or "").upper() == filters["symbol"].upper()
            )
            and (
                filters.get("symbols") is None
                or str(event.get("symbol") or "").upper() in {s.upper() for s in filters["symbols"]}
            )
        )

    def identity(event: Mapping[str, Any], entry_id: str | None = None) -> tuple[str, ...]:
        return tuple(
            str(event.get(k) or "") for k in ("adapter", "account", "instrument", "currency")
        ) + (entry_id or str(event.get("id") or event.get("fillId") or ""),)

    opening = {
        identity(e): e for e in ledger.events if e.get("gross") is not None and not e.get("entryId")
    }
    consumed: dict[tuple[str, ...], Decimal] = defaultdict(lambda: ZERO)
    matched = []
    for event in ledger.events:
        entry_id = event.get("entryId")
        if not entry_id:
            continue
        if end is None or event["at"] < end:
            consumed[identity(event, entry_id)] += event["qty"]
        opener = opening.get(identity(event, entry_id))
        entry_fee = (
            opener["fee"] * event["qty"] / opener["qty"]
            if opener is not None and opener["fee"] is not None and opener["qty"] > 0
            else None
        )
        fee = (
            event["fee"] + entry_fee if event["fee"] is not None and entry_fee is not None else None
        )
        matched.append(
            {
                **event,
                "fee": fee,
                "net": event["gross"] - fee
                if event["gross"] is not None and fee is not None
                else None,
            }
        )

    # Use the ordinary report aggregation/filtering on an isolated read model.
    # Retain all hard errors, including fee/identity/invalid-link ambiguity.
    # Snapshot aggregation is read-only. Reuse immutable replay facts rather
    # than JSON-encoding/decoding every event for every strategy scope.
    report_ledger = PerformanceLedger([])
    report_ledger.revision = ledger.revision
    report_ledger.rounds = ledger.rounds
    report_ledger.reporting_policy = None
    report_ledger.events = matched
    report_ledger.issues = [i for i in ledger.issues if i["code"] not in eligible]
    report = report_ledger.snapshot(**filters)
    original = ledger.snapshot(reporting_policy="strict", **filters)
    excluded_issues = [i for i in original["quality"]["issues"] if i["code"] in eligible]
    exclusions = []
    # A single execution can produce several matched lots and an unmatched
    # remainder. Display its actual total size, not only the final lot slice.
    execution_quantities: dict[tuple[str, ...], Decimal] = defaultdict(lambda: ZERO)
    for event in ledger.events:
        execution_quantities[identity(event)] += event["qty"]
    eligible_identities = {identity(i) for i in ledger.issues if i["code"] in eligible}
    for event in ledger.events:
        if not in_scope(event):
            continue
        quantity = ZERO
        reason = ""
        if not event.get("entryId") and event.get("gross") is not None:
            quantity = max(event["qty"] - consumed[identity(event)], ZERO)
            reason = "UNMATCHED_OPENING_REMAINDER"
        elif not event.get("entryId") and event.get("gross") is None:
            # Only missing-lot remainders are eligible. Hard invalid facts do
            # not become exclusions or available PnL.
            if identity(event) in eligible_identities:
                quantity = event["qty"]
                reason = "UNMATCHED_CLOSING_REMAINDER"
        if quantity > 0:
            exclusions.append(
                {
                    "fillId": event["id"],
                    "orderId": event["orderId"],
                    "owner": event["owner"],
                    "at": event["at"].isoformat(),
                    "reason": reason,
                    "quantity": str(quantity),
                    "fillQuantity": str(execution_quantities[identity(event)]),
                    "symbol": event.get("symbol") or None,
                    "side": {"BOT": "BUY", "SLD": "SELL"}.get(event.get("side"), event.get("side")),
                    "price": str(event["price"]) if event.get("price") is not None else None,
                    "strategyName": event.get("name") if event.get("name") != event.get("owner") else None,
                    "versionId": event.get("versionId"),
                    "adapter": event["adapter"],
                    "account": event["account"],
                    "instrument": event["instrument"],
                    "currency": event["currency"],
                }
            )
    selected_matches = [e for e in matched if in_scope(e)]
    has_matches = bool(selected_matches)
    hard_errors = bool(report["quality"]["issues"])
    available = has_matches and not hard_errors and report["metrics"]["netRealizedPnl"] is not None
    status = (
        "INCOMPLETE"
        if hard_errors or (has_matches and not available)
        else "EMPTY"
        if not has_matches
        else "PARTIAL"
        if exclusions or excluded_issues
        else "COMPLETE"
    )
    if not has_matches:
        for key in (
            "grossRealizedPnl",
            "fees",
            "netRealizedPnl",
            "netPnl",
            "winRate",
            "profitFactor",
            "maxDrawdown",
        ):
            report["metrics"][key] = None
    report["quality"] = {
        **report["quality"],
        "status": status,
        "metricStatus": "AVAILABLE" if available else "UNAVAILABLE",
        "excludedIssues": excluded_issues,
    }
    report["reportingScope"] = {
        "policy": "paper_matched_only",
        "mode": "PAPER",
        "hasMatchedTrades": has_matches,
        "matchedExecutionCount": len({identity(e) for e in selected_matches}),
        "matchedQuantity": str(sum((e["qty"] for e in selected_matches), ZERO)),
        "excludedExecutionCount": len({identity(e) for e in exclusions}),
        "excludedQuantity": str(sum((Decimal(e["quantity"]) for e in exclusions), ZERO)),
        "exclusions": [{k: v for k, v in item.items() if k != "account"} for item in exclusions],
    }
    # Contributions must not advertise whole-history completeness when the
    # account report deliberately omits orphan portions.
    excluded_owners = {e["owner"] for e in exclusions} | {i["owner"] for i in excluded_issues}
    for contribution in report["contributions"]:
        if contribution["quality"] == "COMPLETE" and contribution["ownerId"] in excluded_owners:
            contribution["quality"] = "PARTIAL"
    return report

