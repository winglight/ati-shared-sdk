"""Persistence helpers for recording strategy feedback signals."""

from __future__ import annotations

from asyncio import Lock
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any, Mapping, Sequence

from .repository import BaseRepository

__all__ = [
    "STRATEGY_FEEDBACK_SCHEMA",
    "StrategyFeedbackRecord",
    "StrategyFeedbackRepository",
]


STRATEGY_FEEDBACK_SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id INTEGER NULL,
    strategy_name VARCHAR(191) NULL,
    order_id BIGINT NULL,
    symbol VARCHAR(64) NULL,
    side VARCHAR(16) NULL,
    model_version VARCHAR(64) NULL,
    prediction_probability DOUBLE NULL,
    policy_score DOUBLE NULL,
    news_confidence DOUBLE NULL,
    signal_payload JSON NULL,
    signal_timestamp DATETIME NULL,
    filled_at DATETIME NULL,
    fill_price DOUBLE NULL,
    fill_quantity DOUBLE NULL,
    realized_pnl DOUBLE NULL,
    return_rate DOUBLE NULL,
    signal_deviation DOUBLE NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


@dataclass(slots=True)
class StrategyFeedbackRecord:
    """Serializable representation of a strategy feedback entry."""

    id: int
    strategy_id: int | None
    strategy_name: str | None
    order_id: int | None
    symbol: str | None
    side: str | None
    model_version: str | None
    prediction_probability: float | None
    policy_score: float | None
    news_confidence: float | None
    signal_payload: Mapping[str, Any] | None
    signal_timestamp: datetime | None
    filled_at: datetime | None
    fill_price: float | None
    fill_quantity: float | None
    realized_pnl: float | None
    return_rate: float | None
    signal_deviation: float | None
    created_at: datetime
    updated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "strategy_id": self.strategy_id,
            "strategy_name": self.strategy_name,
            "order_id": self.order_id,
            "symbol": self.symbol,
            "side": self.side,
            "model_version": self.model_version,
            "prediction_probability": self.prediction_probability,
            "policy_score": self.policy_score,
            "news_confidence": self.news_confidence,
            "signal_payload": dict(self.signal_payload or {}),
            "signal_timestamp": self.signal_timestamp.isoformat() if self.signal_timestamp else None,
            "filled_at": self.filled_at.isoformat() if self.filled_at else None,
            "fill_price": self.fill_price,
            "fill_quantity": self.fill_quantity,
            "realized_pnl": self.realized_pnl,
            "return_rate": self.return_rate,
            "signal_deviation": self.signal_deviation,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class StrategyFeedbackRepository(BaseRepository):
    """CRUD access for persisted strategy feedback signals."""

    def __init__(
        self,
        session_factory,
        retry_policy=None,
        *,
        ensure_schema: bool = False,
    ) -> None:
        super().__init__(session_factory, retry_policy)
        self._schema_initialized = False
        self._schema_lock = Lock()
        self._ensure_schema_flag = ensure_schema

    async def _ensure_schema(self) -> None:
        if not self._ensure_schema_flag:
            return
        if self._schema_initialized:
            return
        async with self._schema_lock:
            if self._schema_initialized:
                return
            await self.execute(STRATEGY_FEEDBACK_SCHEMA)
            self._schema_initialized = True

    async def record_signal(
        self,
        *,
        strategy_id: int | None,
        strategy_name: str | None,
        order_id: int | None,
        symbol: str | None,
        side: str | None,
        model_version: str | None,
        prediction_probability: float | None,
        policy_score: float | None,
        news_confidence: float | None,
        signal_payload: Mapping[str, Any] | None,
        signal_timestamp: datetime | None = None,
    ) -> None:
        await self._ensure_schema()
        now = datetime.now(timezone.utc)
        created_at = _serialize_datetime(now)
        signal_time = _serialize_datetime(signal_timestamp or now)
        await self.execute(
            (
                "INSERT INTO strategy_feedback "
                "(strategy_id, strategy_name, order_id, symbol, side, model_version, "
                "prediction_probability, policy_score, news_confidence, signal_payload, "
                "signal_timestamp, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            [
                strategy_id,
                strategy_name,
                order_id,
                symbol,
                side,
                model_version,
                prediction_probability,
                policy_score,
                news_confidence,
                _serialize_payload(signal_payload),
                signal_time,
                created_at,
                created_at,
            ],
        )

    async def record_fill(
        self,
        *,
        order_id: int | str | None,
        fill_price: float | None,
        fill_quantity: float | None,
        realized_pnl: float | None,
        filled_at: datetime | None,
    ) -> StrategyFeedbackRecord | None:
        await self._ensure_schema()
        identifier = _coerce_optional_int(order_id)
        if identifier is None:
            return None
        existing = await self.fetch_one(
            "SELECT * FROM strategy_feedback WHERE order_id = ? ORDER BY id DESC LIMIT 1",
            (identifier,),
        )
        if existing is None:
            return None

        predicted = _coerce_optional_float(existing.get("prediction_probability"))
        actual_outcome: float | None = None
        if realized_pnl is not None:
            actual_outcome = 1.0 if realized_pnl > 0 else 0.0
        signal_deviation = (
            actual_outcome - predicted
            if actual_outcome is not None and predicted is not None
            else None
        )

        return_rate = _compute_return_rate(fill_price, fill_quantity, realized_pnl)
        updated_at = _serialize_datetime(datetime.now(timezone.utc))
        filled_at_str = _serialize_datetime(filled_at)
        await self.execute(
            (
                "UPDATE strategy_feedback SET filled_at = ?, fill_price = ?, fill_quantity = ?, "
                "realized_pnl = ?, return_rate = ?, signal_deviation = ?, updated_at = ? "
                "WHERE id = ?"
            ),
            [
                filled_at_str,
                fill_price,
                fill_quantity,
                realized_pnl,
                return_rate,
                signal_deviation,
                updated_at,
                existing.get("id"),
            ],
        )
        refreshed = await self.fetch_one("SELECT * FROM strategy_feedback WHERE id = ?", (existing.get("id"),))
        if refreshed is None:
            return None
        return _row_to_record(refreshed)

    async def fetch_since(
        self,
        *,
        last_id: int,
        limit: int = 500,
    ) -> Sequence[Mapping[str, Any]]:
        await self._ensure_schema()
        limit_value = max(1, int(limit))
        rows = await self.fetch_all(
            (
                "SELECT * FROM strategy_feedback WHERE id > ? "
                "ORDER BY id ASC LIMIT ?"
            ),
            (int(last_id), limit_value),
        )
        return rows

    async def aggregate_model_telemetry(self) -> Sequence[Mapping[str, Any]]:
        """Aggregate per-model telemetry metrics for online monitoring."""

        await self._ensure_schema()
        rows = await self.fetch_all(
            (
                "SELECT model_version AS model_version, "
                "COUNT(*) AS call_count, "
                "SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) AS success_count, "
                "SUM(CASE WHEN realized_pnl <= 0 THEN 1 ELSE 0 END) AS failure_count, "
                "SUM(CASE WHEN realized_pnl IS NULL THEN 1 ELSE 0 END) AS open_count, "
                "SUM(CASE WHEN realized_pnl IS NOT NULL THEN realized_pnl ELSE 0 END) AS total_pnl, "
                "SUM(CASE WHEN return_rate IS NOT NULL THEN return_rate ELSE 0 END) AS total_return_rate, "
                "SUM(CASE WHEN return_rate IS NOT NULL THEN 1 ELSE 0 END) AS return_rate_count "
                "FROM strategy_feedback "
                "WHERE model_version IS NOT NULL AND model_version != '' "
                "GROUP BY model_version"
            )
        )

        aggregated: list[dict[str, Any]] = []
        for row in rows:
            model_version = row.get("model_version")
            if model_version in (None, ""):
                continue
            call_count = _coerce_optional_int(row.get("call_count")) or 0
            success_count = _coerce_optional_int(row.get("success_count")) or 0
            failure_count = _coerce_optional_int(row.get("failure_count")) or 0
            open_count = _coerce_optional_int(row.get("open_count")) or 0
            total_pnl = _coerce_optional_float(row.get("total_pnl")) or 0.0
            total_return_rate = _coerce_optional_float(row.get("total_return_rate")) or 0.0
            return_rate_count = _coerce_optional_int(row.get("return_rate_count")) or 0

            closed = success_count + failure_count
            win_rate = success_count / closed if closed > 0 else None
            avg_return_rate = (
                total_return_rate / return_rate_count if return_rate_count > 0 else None
            )

            aggregated.append(
                {
                    "model_version": str(model_version),
                    "call_count": call_count,
                    "success_count": success_count,
                    "failure_count": failure_count,
                    "open_count": open_count,
                    "total_pnl": total_pnl,
                    "avg_return_rate": avg_return_rate,
                    "win_rate": win_rate,
                }
            )

        return aggregated


def _serialize_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _parse_datetime(value: Any) -> datetime | None:
    if value in (None, "", b""):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    text = str(value)
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _serialize_payload(payload: Mapping[str, Any] | None) -> str | None:
    if payload is None:
        return None
    try:
        return json.dumps(dict(payload), ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def _deserialize_payload(raw: Any) -> Mapping[str, Any] | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(parsed, Mapping):
        return dict(parsed)
    return None


def _coerce_optional_int(value: Any) -> int | None:
    if value in (None, "", b""):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _coerce_optional_float(value: Any) -> float | None:
    if value in (None, "", b""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _compute_return_rate(
    fill_price: float | None,
    fill_quantity: float | None,
    realized_pnl: float | None,
) -> float | None:
    if fill_price is None or fill_quantity is None or realized_pnl is None:
        return None
    notional = abs(fill_price * fill_quantity)
    if notional <= 0:
        return None
    return realized_pnl / notional


def _row_to_record(row: Mapping[str, Any]) -> StrategyFeedbackRecord:
    created_at = _parse_datetime(row.get("created_at")) or datetime.now(timezone.utc)
    updated_at = _parse_datetime(row.get("updated_at")) or datetime.now(timezone.utc)
    return StrategyFeedbackRecord(
        id=int(row.get("id")),
        strategy_id=_coerce_optional_int(row.get("strategy_id")),
        strategy_name=row.get("strategy_name"),
        order_id=_coerce_optional_int(row.get("order_id")),
        symbol=row.get("symbol"),
        side=row.get("side"),
        model_version=row.get("model_version"),
        prediction_probability=_coerce_optional_float(row.get("prediction_probability")),
        policy_score=_coerce_optional_float(row.get("policy_score")),
        news_confidence=_coerce_optional_float(row.get("news_confidence")),
        signal_payload=_deserialize_payload(row.get("signal_payload")),
        signal_timestamp=_parse_datetime(row.get("signal_timestamp")),
        filled_at=_parse_datetime(row.get("filled_at")),
        fill_price=_coerce_optional_float(row.get("fill_price")),
        fill_quantity=_coerce_optional_float(row.get("fill_quantity")),
        realized_pnl=_coerce_optional_float(row.get("realized_pnl")),
        return_rate=_coerce_optional_float(row.get("return_rate")),
        signal_deviation=_coerce_optional_float(row.get("signal_deviation")),
        created_at=created_at,
        updated_at=updated_at,
    )
