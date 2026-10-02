"""Database persistence helpers for risk rules."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any, Mapping

from ati_shared_sdk.database import BaseRepository
from .models import AtrTrailingConfig, LossLimit, PositionLimit, RiskRule, TrailingStopConfig

__all__ = ["RiskRuleRepository"]


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _coerce_optional_int(value: Any) -> int | None:
    if value in (None, "", b""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _load_mapping(raw: Any) -> Mapping[str, Any] | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, Mapping):
        return raw
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if isinstance(data, Mapping):
        return data
    return None


def _extract_exit_config_from_notes(notes: Any) -> Mapping[str, Any] | None:
    if not isinstance(notes, str):
        return None
    text = notes.strip()
    if not text.startswith("exit_config:"):
        return None
    payload = text.split(":", 1)[1].strip()
    if not payload:
        return None
    data = _load_mapping(payload)
    if isinstance(data, Mapping):
        return data
    return None


def _extract_strategy_identity_from_notes(notes: Any) -> str | None:
    payload = _extract_exit_config_from_notes(notes)
    if not isinstance(payload, Mapping):
        return None
    for key in ("strategy_id", "metrics_owner_id"):
        value = payload.get(key)
        if value is None:
            continue
        token = str(value).strip()
        if token:
            return token
    return None


def _extract_strategy_identity_from_rule_id(rule_id: Any) -> str | None:
    if not isinstance(rule_id, str):
        return None
    token = rule_id.strip()
    if not token or not token.endswith(":fixed-exit"):
        return None
    parts = token.split(":")
    if len(parts) < 3:
        return None
    identity = parts[0].strip()
    return identity or None


def _serialize_dataclass(instance: Any) -> str | None:
    if instance is None:
        return None
    payload = {key: value for key, value in asdict(instance).items() if value is not None}
    if not payload:
        return None
    return json.dumps(payload)


def _serialize_mapping(mapping: Mapping[str, Any] | None) -> str | None:
    if mapping is None:
        return None
    if not isinstance(mapping, Mapping):
        return None
    payload = {key: value for key, value in mapping.items() if value is not None}
    if not payload:
        return None
    return json.dumps(payload)


def _serialize_atr_params(
    params: AtrTrailingConfig | Mapping[str, Any] | None,
) -> str | None:
    if params is None:
        return None
    if isinstance(params, AtrTrailingConfig):
        payload = {
            key: value
            for key, value in asdict(params).items()
            if value is not None
        }
        if not payload:
            return None
        return json.dumps(payload)
    if isinstance(params, Mapping):
        return _serialize_mapping(params)
    return None


def _deserialize_position_limit(raw: Any) -> PositionLimit | None:
    data = _load_mapping(raw)
    if not data:
        return None
    return PositionLimit(
        max_net=_coerce_float(data.get("max_net")),
        max_long=_coerce_float(data.get("max_long")),
        max_short=_coerce_float(data.get("max_short")),
    )


def _deserialize_loss_limit(raw: Any) -> LossLimit | None:
    data = _load_mapping(raw)
    if not data:
        return None
    return LossLimit(
        max_unrealized=_coerce_float(data.get("max_unrealized")),
        max_unrealized_pct=_coerce_float(data.get("max_unrealized_pct")),
    )


def _deserialize_trailing_stop(raw: Any) -> TrailingStopConfig | None:
    data = _load_mapping(raw)
    if not data:
        return None
    return TrailingStopConfig(
        price_distance=_coerce_float(data.get("price_distance")),
        percent=_coerce_float(data.get("percent")),
        atr_multiplier=_coerce_float(
            data.get("atr_multiplier") or data.get("atrMultiplier")
        ),
    )


def _deserialize_atr_params(raw: Any) -> AtrTrailingConfig | None:
    data = _load_mapping(raw)
    if not data:
        return None
    return AtrTrailingConfig(
        multiplier=_coerce_float(
            data.get("multiplier")
            or data.get("multiplier_sl")
            or data.get("multiplierSl")
        ),
        take_profit_multiplier=_coerce_float(
            data.get("take_profit_multiplier")
            or data.get("multiplier_tp")
            or data.get("multiplierTp")
        ),
        lookback=_coerce_optional_int(data.get("lookback")),
        bar_minutes=_coerce_optional_int(
            data.get("bar_minutes") or data.get("barMinutes")
        ),
        stream_interval=_coerce_optional_int(
            data.get("stream_interval") or data.get("streamInterval")
        ),
        update_throttle=_coerce_float(
            data.get("update_throttle") or data.get("updateThrottle")
        ),
        delta_threshold=_coerce_float(
            data.get("delta_threshold") or data.get("deltaThreshold")
        ),
    )


class RiskRuleRepository(BaseRepository):
    """Persist and retrieve :class:`RiskRule` entities."""

    async def list_rules(self) -> list[RiskRule]:
        rows = await self.fetch_all("SELECT * FROM risk_rules ORDER BY id ASC")
        return [self._from_row(row) for row in rows]

    async def get_rule(self, rule_id: str) -> RiskRule | None:
        row = await self._fetch_by_identifier(rule_id)
        if row is None:
            return None
        return self._from_row(row)

    async def upsert_rule(self, rule: RiskRule) -> RiskRule:
        payload = self._serialize(rule)

        update_sql = (
            "UPDATE risk_rules SET "
            "symbol = ?, "
            "enabled = ?, "
            "position_limit = ?, "
            "loss_limit = ?, "
            "stop_loss_offset = ?, "
            "take_profit_offset = ?, "
            "stop_loss_price = ?, "
            "take_profit_price = ?, "
            "max_loss_percent = ?, "
            "max_time_span = ?, "
            "trailing_stop = ?, "
            "auto_trailing = ?, "
            "atr_params = ?, "
            "atr_day_percentage = ?, "
            "session_decay = ?, "
            "rule_type = ?, "
            "min_adx = ?, "
            "max_adx = ?, "
            "min_atr_ratio = ?, "
            "max_atr_ratio = ?, "
            "max_bullish_fractals = ?, "
            "max_bearish_fractals = ?, "
            "notes = ?, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE id = ?"
        )
        update_params = [
            payload["symbol"],
            payload["enabled"],
            payload["position_limit"],
            payload["loss_limit"],
            payload["stop_loss_offset"],
            payload["take_profit_offset"],
            payload["stop_loss_price"],
            payload["take_profit_price"],
            payload["max_loss_percent"],
            payload["max_time_span"],
            payload["trailing_stop"],
            payload["auto_trailing"],
            payload["atr_params"],
            payload["atr_day_percentage"],
            payload["session_decay"],
            payload["rule_type"],
            payload["min_adx"],
            payload["max_adx"],
            payload["min_atr_ratio"],
            payload["max_atr_ratio"],
            payload["max_bullish_fractals"],
            payload["max_bearish_fractals"],
            payload["notes"],
        ]

        target_id = rule.db_id
        if target_id is None:
            try:
                target_id = int(rule.id)
            except (TypeError, ValueError):
                target_id = None
        if (
            target_id is None
            and rule.symbol
            and (rule.rule_type or "").strip().lower() != "strategy_exit"
        ):
            existing = await self.get_rule(rule.symbol)
            if existing is not None:
                target_id = existing.db_id
        if (
            target_id is None
            and rule.symbol
            and (rule.rule_type or "").strip().lower() == "strategy_exit"
        ):
            strategy_identity = (
                _extract_strategy_identity_from_notes(rule.notes)
                or _extract_strategy_identity_from_rule_id(rule.id)
            )
            if strategy_identity:
                rows = await self.fetch_all(
                    "SELECT id, notes FROM risk_rules "
                    "WHERE symbol = ? AND rule_type = ? "
                    "ORDER BY id DESC",
                    (rule.symbol, "strategy_exit"),
                )
                for row in rows:
                    existing_identity = _extract_strategy_identity_from_notes(row.get("notes"))
                    if existing_identity != strategy_identity:
                        continue
                    target_id = _coerce_optional_int(row.get("id"))
                    if target_id is not None:
                        break

        if target_id is not None:
            result = await self.execute(update_sql, [*update_params, target_id])
            if result.rowcount:
                refreshed = await self.get_rule(str(target_id))
                if refreshed is None:  # pragma: no cover - defensive
                    raise RuntimeError(
                        f"Risk rule {target_id} failed to refresh after update"
                    )
                return refreshed

        insert_sql = (
            "INSERT INTO risk_rules ("
            "symbol, enabled, position_limit, loss_limit, "
            "stop_loss_offset, take_profit_offset, stop_loss_price, take_profit_price, "
            "max_loss_percent, max_time_span, trailing_stop, auto_trailing, atr_params, "
            "atr_day_percentage, session_decay, "
            "rule_type, min_adx, max_adx, min_atr_ratio, max_atr_ratio, max_bullish_fractals, "
            "max_bearish_fractals, notes"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        insert_params = [
            payload["symbol"],
            payload["enabled"],
            payload["position_limit"],
            payload["loss_limit"],
            payload["stop_loss_offset"],
            payload["take_profit_offset"],
            payload["stop_loss_price"],
            payload["take_profit_price"],
            payload["max_loss_percent"],
            payload["max_time_span"],
            payload["trailing_stop"],
            payload["auto_trailing"],
            payload["atr_params"],
            payload["atr_day_percentage"],
            payload["session_decay"],
            payload["rule_type"],
            payload["min_adx"],
            payload["max_adx"],
            payload["min_atr_ratio"],
            payload["max_atr_ratio"],
            payload["max_bullish_fractals"],
            payload["max_bearish_fractals"],
            payload["notes"],
        ]
        await self.execute(insert_sql, insert_params)

        refreshed = await self.get_rule(rule.id or (rule.symbol or ""))
        if refreshed is None:  # pragma: no cover - defensive
            fallback = await self.fetch_one(
                "SELECT * FROM risk_rules ORDER BY id DESC LIMIT 1"
            )
            if fallback is None:
                raise RuntimeError("Risk rule was not persisted")
            return self._from_row(fallback)
        return refreshed

    async def delete_rule(self, rule_id: str) -> None:
        row = await self._fetch_by_identifier(rule_id)
        if row is None:
            return
        identifier = row.get("id")
        if identifier is None:
            return
        await self.execute("DELETE FROM risk_rules WHERE id = ?", (identifier,))

    def _serialize(self, rule: RiskRule) -> dict[str, Any]:
        return {
            "symbol": rule.symbol,
            "enabled": 1 if rule.enabled else 0,
            "position_limit": _serialize_dataclass(rule.position_limit),
            "loss_limit": _serialize_dataclass(rule.loss_limit),
            "stop_loss_offset": rule.stop_loss_offset,
            "take_profit_offset": rule.take_profit_offset,
            "stop_loss_price": rule.stop_loss_price,
            "take_profit_price": rule.take_profit_price,
            "max_loss_percent": rule.max_loss_percent,
            "max_time_span": rule.max_time_span,
            "trailing_stop": _serialize_dataclass(rule.trailing_stop),
            "auto_trailing": 1 if rule.auto_trailing else 0,
            "atr_params": _serialize_atr_params(rule.atr_params),
            "atr_day_percentage": rule.atr_day_percentage,
            "session_decay": rule.session_decay,
            "rule_type": (rule.rule_type or "fixed").lower(),
            "min_adx": rule.min_adx,
            "max_adx": rule.max_adx,
            "min_atr_ratio": rule.min_atr_ratio,
            "max_atr_ratio": rule.max_atr_ratio,
            "max_bullish_fractals": rule.max_bullish_fractals,
            "max_bearish_fractals": rule.max_bearish_fractals,
            "notes": rule.notes,
        }

    def _from_row(self, row: Mapping[str, Any]) -> RiskRule:
        data = dict(row)
        enabled_raw = data.get("enabled", 1)
        enabled = bool(int(enabled_raw)) if not isinstance(enabled_raw, bool) else enabled_raw
        symbol = data.get("symbol") or None
        auto_raw = data.get("auto_trailing", 0)
        auto_trailing = bool(int(auto_raw)) if not isinstance(auto_raw, bool) else auto_raw
        max_time_span_raw = data.get("max_time_span")
        try:
            max_time_span = int(max_time_span_raw) if max_time_span_raw is not None else None
        except (TypeError, ValueError):
            max_time_span = None
        identifier = data.get("id")
        rule_identifier = str(identifier) if identifier is not None else str(data.get("symbol"))
        return RiskRule(
            id=rule_identifier,
            symbol=symbol,
            enabled=enabled,
            position_limit=_deserialize_position_limit(data.get("position_limit")),
            loss_limit=_deserialize_loss_limit(data.get("loss_limit")),
            stop_loss_offset=_coerce_float(data.get("stop_loss_offset")),
            take_profit_offset=_coerce_float(data.get("take_profit_offset")),
            stop_loss_price=_coerce_float(data.get("stop_loss_price")),
            take_profit_price=_coerce_float(data.get("take_profit_price")),
            max_loss_percent=_coerce_float(data.get("max_loss_percent")),
            max_time_span=max_time_span,
            trailing_stop=_deserialize_trailing_stop(data.get("trailing_stop")),
            auto_trailing=auto_trailing,
            atr_params=_deserialize_atr_params(data.get("atr_params")),
            atr_day_percentage=_coerce_float(data.get("atr_day_percentage")),
            session_decay=_coerce_float(data.get("session_decay")),
            rule_type=(data.get("rule_type") or "fixed").lower(),
            min_adx=_coerce_float(data.get("min_adx")),
            max_adx=_coerce_float(data.get("max_adx")),
            min_atr_ratio=_coerce_float(data.get("min_atr_ratio")),
            max_atr_ratio=_coerce_float(data.get("max_atr_ratio")),
            max_bullish_fractals=_coerce_optional_int(
                data.get("max_bullish_fractals")
            ),
            max_bearish_fractals=_coerce_optional_int(
                data.get("max_bearish_fractals")
            ),
            notes=data.get("notes") or None,
            db_id=_coerce_optional_int(data.get("id")),
        )

    async def _fetch_by_identifier(self, identifier: str) -> Mapping[str, Any] | None:
        if not identifier:
            return None
        row = None
        try:
            numeric_id = int(identifier)
        except (TypeError, ValueError):
            numeric_id = None
        if numeric_id is not None:
            row = await self.fetch_one("SELECT * FROM risk_rules WHERE id = ?", (numeric_id,))
        if row is None:
            row = await self.fetch_one("SELECT * FROM risk_rules WHERE symbol = ?", (identifier,))
        return row
