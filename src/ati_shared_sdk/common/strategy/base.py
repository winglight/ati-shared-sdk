"""Strategy service base abstractions and manager."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import logging
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Mapping, MutableMapping, Optional, Sequence

from .exit import ExitConfig, ExitEvaluationResult, ExitMode, ExitRuntimeState

from ati_shared_sdk.common.strategy_schedule import StrategyRuntimeConfig, StrategySchedule, TimeWindow
from ati_shared_sdk.common.strategy_types import StrategyIdentifier, normalize_strategy_identifier
from ati_shared_sdk.common.orders import OrderSide

__all__ = [
    "StrategyError",
    "StrategyRegistrationError",
    "BaseStrategy",
    "StrategyManager",
]


class StrategyError(RuntimeError):
    """Base error raised for strategy lifecycle issues."""


class StrategyRegistrationError(StrategyError):
    """Raised when a strategy cannot be registered with the manager."""


@dataclass(slots=True)
class BaseStrategy:
    """Common lifecycle and configuration scaffolding for strategies."""

    name: str
    description: str = ""
    runtime_config: StrategyRuntimeConfig | None = None
    enabled: bool = True
    active: bool = False
    identifier: StrategyIdentifier | None = None
    exit_config: ExitConfig = field(default_factory=ExitConfig)
    strategy_manager: "StrategyManager" | None = field(default=None, init=False, repr=False)
    ml_signal_filter: Callable[[Mapping[str, Any]], Awaitable[float] | float] | None = field(
        default=None, init=False, repr=False
    )

    # Internal state fields
    _logger: logging.Logger = field(init=False, repr=False, default=None)  # type: ignore
    _parameter_definitions: Dict[str, Dict[str, Any]] = field(default_factory=dict, init=False, repr=False)
    _dependencies: Dict[str, Any] = field(default_factory=dict, init=False, repr=False)
    _exit_state: ExitRuntimeState = field(default_factory=ExitRuntimeState, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.description:
            object.__setattr__(self, "description", self.name)
        if self.runtime_config is None:
            object.__setattr__(
                self,
                "runtime_config",
                StrategyRuntimeConfig(name=self.name, schedule=StrategySchedule()),
            )
        self._logger = logging.getLogger(f"strategy.{self.name}")
        self._parameter_definitions: Dict[str, Dict[str, Any]] = {}
        self._dependencies: Dict[str, Any] = {}
        self._exit_state = ExitRuntimeState()

    # ------------------------------------------------------------------
    @property
    def logger(self) -> logging.Logger:
        return self._logger

    # ------------------------------------------------------------------
    def set_dependencies(self, **dependencies: Any) -> None:
        """Inject runtime dependencies into the strategy."""

        if not dependencies:
            return
        self._dependencies.update(dependencies)
        for key, value in dependencies.items():
            if key == "ml_signal_filter" and value is not None and not callable(value):
                raise TypeError("ml_signal_filter dependency must be callable")
            setattr(self, key, value)

    # ------------------------------------------------------------------
    async def on_start(self) -> None:
        """Hook executed when a strategy runner starts the strategy."""

    # ------------------------------------------------------------------
    async def on_stop(self) -> None:
        """Hook executed when a strategy runner stops the strategy."""

    # ------------------------------------------------------------------
    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        """Handle an incoming market event dispatched by the runner."""

    # ------------------------------------------------------------------
    async def generate_orders(self) -> Sequence[Mapping[str, Any]]:
        signals = getattr(self, "_signals", None)
        if not signals:
            return []

        orders: list[Mapping[str, Any]] = []
        current_position = 0.0
        current_position_provider = getattr(self, "current_position", None)
        if callable(current_position_provider):
            try:
                resolved = current_position_provider()
                if inspect.isawaitable(resolved):
                    resolved = await resolved
                current_position = float(resolved)
            except Exception:
                current_position = 0.0
        else:
            fallback_position, _ = self._resolve_position_state(use_strategy_position=True)
            current_position = float(fallback_position)

        virtual_position = float(current_position)
        has_opened_in_batch = False

        while signals:
            signal = signals.popleft()
            if hasattr(signal, "as_dict"):
                payload = signal.as_dict()
            else:
                payload = dict(signal or {})

            metadata = payload.get("metadata")
            if isinstance(metadata, Mapping):
                metadata = dict(metadata)
            else:
                metadata = {}
            payload["metadata"] = metadata

            if metadata.get("close_position"):
                if abs(virtual_position) <= 1e-9:
                    fallback_position, _ = self._resolve_position_state(
                        use_strategy_position=False
                    )
                    virtual_position = float(fallback_position)

                if abs(virtual_position) <= 1e-9:
                    fallback_quantity = self._coerce_float(payload.get("quantity") or 0.0)
                    side_value = str(payload.get("side", "")).strip().upper()
                    if fallback_quantity and side_value in {
                        OrderSide.BUY.value,
                        OrderSide.SELL.value,
                    }:
                        virtual_position = (
                            -fallback_quantity
                            if side_value == OrderSide.BUY.value
                            else fallback_quantity
                        )

                if abs(virtual_position) <= 1e-9:
                    continue

                payload["side"] = (
                    OrderSide.SELL.value if virtual_position > 0 else OrderSide.BUY.value
                )
                payload["quantity"] = abs(float(virtual_position))
                metadata.setdefault("close_position", True)
                metadata.setdefault("exit_intent", "close_position")
                orders.append(payload)
                virtual_position = 0.0
                continue

            raw_quantity = float(payload.get("quantity", 0) or 0.0)
            if raw_quantity <= 0:
                continue

            side_value = str(payload.get("side", "")).strip().upper()
            is_buy = side_value == OrderSide.BUY.value
            signed_change = raw_quantity if is_buy else -raw_quantity

            is_increasing = False
            if virtual_position == 0:
                is_increasing = True
            elif virtual_position > 0 and is_buy:
                is_increasing = True
            elif virtual_position < 0 and not is_buy:
                is_increasing = True

            if is_increasing:
                if has_opened_in_batch:
                    continue
                has_opened_in_batch = True

            entry_hint = metadata.get("entry_price_hint")
            exit_targets = self.evaluate_exit_signal(
                position=signed_change,
                entry_price=self._coerce_float(entry_hint),
                account_equity=getattr(self, "account_equity", None),
                is_dom=getattr(self, "_is_dom_strategy", False),
            )

            if exit_targets is not None:
                metadata["exit_mode"] = exit_targets.mode.value
                if exit_targets.stop_loss is not None:
                    metadata["evaluated_stop_loss"] = float(exit_targets.stop_loss)
                if exit_targets.take_profit is not None:
                    metadata["evaluated_take_profit"] = float(exit_targets.take_profit)

            orders.append(payload)
            virtual_position += signed_change

            self.logger.info(
                "Strategy generated order",
                extra={
                    "symbol": payload.get("symbol"),
                    "side": payload.get("side"),
                    "quantity": payload.get("quantity"),
                    "reason": payload.get("reason"),
                },
            )

        return orders

    # ------------------------------------------------------------------
    async def recover_streams(self, streams: set[str], reason: str | None = None) -> None:
        """Optional hook to recover market data streams after inactivity."""
        return None

    # ------------------------------------------------------------------
    def reset_signals(self, reason: str) -> None:
        """Optional hook used by guardrails to clear stale signal state."""
        return None

    # ------------------------------------------------------------------
    def start(self) -> bool:
        """Activate the strategy runtime."""

        if self.active:
            return False
        if not self.enabled:
            raise StrategyError(f"Strategy '{self.name}' is disabled")
        self.active = True
        self.logger.info("Strategy started")
        return True

    # ------------------------------------------------------------------
    def stop(self) -> bool:
        """Deactivate the strategy runtime."""

        if not self.active:
            return False
        self.active = False
        self.logger.info("Strategy stopped")
        return True


    # ------------------------------------------------------------------
    def enable(self) -> None:
        """Enable the strategy."""

        self.enabled = True

    # ------------------------------------------------------------------
    def disable(self) -> None:
        """Disable the strategy and stop it if active."""

        self.enabled = False
        if self.active:
            self.stop()

    # ------------------------------------------------------------------
    def on_registered(self) -> None:
        """Hook executed after the strategy is registered with the manager."""

    # ------------------------------------------------------------------
    def set_parameter_definitions(self, definitions: Mapping[str, Mapping[str, Any]]) -> None:
        """Register editable parameter definitions for the strategy."""

        cleaned: Dict[str, Dict[str, Any]] = {}
        for name, metadata in (definitions or {}).items():
            if not isinstance(metadata, MutableMapping):
                continue
            entry = dict(metadata)
            entry.setdefault("type", "float")
            cleaned[name] = entry
        self._parameter_definitions = cleaned

    # ------------------------------------------------------------------
    def get_parameter_definitions(self) -> Dict[str, Dict[str, Any]]:
        return {name: dict(meta) for name, meta in self._parameter_definitions.items()}

    # ------------------------------------------------------------------
    def describe_parameters(self) -> List[Dict[str, Any]]:
        descriptions: List[Dict[str, Any]] = []
        for name, meta in self._parameter_definitions.items():
            entry = dict(meta)
            entry["name"] = name
            entry["value"] = getattr(self, name, entry.get("default"))
            descriptions.append(entry)
        return descriptions

    def apply_parameter_updates(self, updates: Mapping[str, Any]) -> Dict[str, Any]:
        if not updates:
            return {}

        applied: Dict[str, Any] = {}
        definitions = self._parameter_definitions
        if not definitions:
            return {}
        for key, raw_value in updates.items():
            if key not in definitions:
                raise StrategyError(f"Parameter '{key}' is not configurable for {self.name}")
            definition = definitions[key]
            coerced = self._coerce_parameter_value(key, raw_value, definition)
            normalised = self._normalise_parameter_value(key, coerced)
            setattr(self, key, normalised)
            applied[key] = normalised
        return applied

    # ------------------------------------------------------------------
    def _coerce_parameter_value(self, name: str, value: Any, definition: Mapping[str, Any]) -> Any:
        allow_null = bool(definition.get("allow_null"))
        if value == "":
            value = None

        if value is None:
            if allow_null:
                return None
            if "default" in definition:
                return definition["default"]
            current = getattr(self, name, None)
            if current is not None:
                return current
            raise StrategyError(f"Parameter '{name}' does not allow null values")

        param_type = str(definition.get("type", "float")).lower()

        try:
            if param_type == "int":
                coerced: Any = int(float(value))
            elif param_type == "float":
                coerced = float(value)
            elif param_type == "bool":
                if isinstance(value, str):
                    lowered = value.strip().lower()
                    if lowered in {"true", "1", "yes", "on"}:
                        coerced = True
                    elif lowered in {"false", "0", "no", "off"}:
                        coerced = False
                    else:
                        raise ValueError
                else:
                    coerced = bool(value)
            else:
                coerced = value
        except (TypeError, ValueError) as exc:
            raise StrategyError(f"Parameter '{name}' expects {param_type} values") from exc

        if param_type in {"int", "float"}:
            minimum = definition.get("min")
            maximum = definition.get("max")
            if minimum is not None and coerced < minimum:
                raise StrategyError(f"Parameter '{name}' must be >= {minimum}")
            if maximum is not None and coerced > maximum:
                raise StrategyError(f"Parameter '{name}' must be <= {maximum}")

        choices: Optional[Sequence[Any]] = definition.get("choices")  # type: ignore[assignment]
        if choices is not None and coerced not in choices:
            raise StrategyError(
                f"Parameter '{name}' value {coerced!r} not in allowed choices {list(choices)}"
            )

        return coerced

    # ------------------------------------------------------------------
    def _normalise_parameter_value(self, name: str, value: Any) -> Any:
        """Hook for subclasses to post-process coerced parameter values."""

        return value

    # ------------------------------------------------------------------
    def configure_exit(self, config: Mapping[str, Any] | ExitConfig | None) -> ExitConfig:
        """Update the strategy exit configuration.

        Parameters supplied as plain mappings will be coerced into an
        :class:`ExitConfig` instance.
        """

        if config is None:
            self.exit_config = ExitConfig()
        elif isinstance(config, ExitConfig):
            self.exit_config = config
        elif isinstance(config, Mapping):
            current = self.exit_config if isinstance(self.exit_config, ExitConfig) else ExitConfig()
            values = dict(config)
            if "mode" in values:
                mv = values.get("mode")
                if isinstance(mv, ExitMode):
                    current.mode = mv
                elif isinstance(mv, str):
                    for m in ExitMode:
                        if m.value == mv:
                            current.mode = m
                            break
            if "rr_ratio" in values:
                try:
                    current.rr_ratio = float(values.get("rr_ratio"))
                except Exception:
                    pass
            if "risk_amount" in values:
                rv = values.get("risk_amount")
                if rv is None:
                    current.risk_amount = None
                else:
                    try:
                        current.risk_amount = float(rv)
                    except Exception:
                        pass
            if "atr_length" in values:
                try:
                    current.atr_length = int(values.get("atr_length"))
                except Exception:
                    pass
            if "atr_multiplier" in values:
                try:
                    current.atr_multiplier = float(values.get("atr_multiplier"))
                except Exception:
                    pass
            if "trailing_multiplier" in values:
                try:
                    current.trailing_multiplier = float(values.get("trailing_multiplier"))
                except Exception:
                    pass
            self.exit_config = current
        else:  # pragma: no cover - defensive
            raise StrategyError("Invalid exit configuration payload")
        data_mode = getattr(self, "data_feed_mode", None)
        is_dom = isinstance(data_mode, str) and data_mode.lower() == "dom"
        if is_dom and self.exit_config.mode != ExitMode.FIXED_RR:
            self.logger.debug(
                "DOM strategy exit mode forced to fixed_rr", extra={"strategy": self.name}
            )
            self.exit_config.mode = ExitMode.FIXED_RR
        return self.exit_config

    # ------------------------------------------------------------------
    def describe_exit_config(self) -> List[Dict[str, Any]]:
        """Expose exit parameters for UI editors."""

        data_mode = getattr(self, "data_feed_mode", None)
        is_dom = isinstance(data_mode, str) and data_mode.lower() == "dom"
        description = self.exit_config.describe()
        if not is_dom:
            return description

        filtered: List[Dict[str, Any]] = []
        for item in description:
            name = item.get("name")
            if name == "mode":
                item = dict(item)
                item["choices"] = [ExitMode.FIXED_RR.value]
                item["value"] = ExitMode.FIXED_RR.value
            elif name in {"atr_length", "atr_multiplier", "trailing_multiplier"}:
                continue
            filtered.append(item)
        return filtered

    # ------------------------------------------------------------------
    def evaluate_exit_signal(
        self,
        *,
        position: float,
        entry_price: float | None,
        account_equity: float | None = None,
        bar: Mapping[str, Any] | None = None,
        is_dom: bool | None = None,
    ) -> ExitEvaluationResult | None:
        """Compute exit targets based on the configured exit logic."""

        config = self.exit_config or ExitConfig()
        if is_dom is None:
            data_mode = getattr(self, "data_feed_mode", None)
            is_dom = isinstance(data_mode, str) and data_mode.lower() == "dom"
        if is_dom and config.mode != ExitMode.FIXED_RR:
            self.logger.debug(
                "Skipping exit evaluation for %s; DOM strategies only allow fixed RR exits",
                self.name,
            )
            return None

        state = self._exit_state
        if position == 0 or entry_price is None:
            cleared = state.stop_loss is not None or state.take_profit is not None
            if cleared:
                state.reset_levels()
                self._record_exit_telemetry(None, None, config.mode, changed=True)
            state.last_position = float(position)
            state.last_entry_price = entry_price
            return ExitEvaluationResult(
                stop_loss=None,
                take_profit=None,
                changed=cleared,
                mode=config.mode,
                details={"reason": "empty_position"},
            )

        close_price: float | None = None
        atr_value: float | None = None
        if isinstance(bar, Mapping):
            close_price = self._coerce_float(bar.get("close"))
            high = self._coerce_float(bar.get("high"), default=close_price)
            low = self._coerce_float(bar.get("low"), default=close_price)
            if close_price is not None and high is not None and low is not None:
                state.push_true_range(high, low, close_price)
                atr_value = state.current_atr(max(config.atr_length, 1))

        direction = 1.0 if position > 0 else -1.0
        stop_loss = state.stop_loss
        take_profit = state.take_profit
        changed = False

        def _assign_levels(sl: float | None, tp: float | None) -> None:
            nonlocal stop_loss, take_profit, changed
            if sl is not None:
                if stop_loss is None or abs(stop_loss - sl) > 1e-9:
                    stop_loss = sl
                    changed = True
            if tp is not None:
                if take_profit is None or abs(take_profit - tp) > 1e-9:
                    take_profit = tp
                    changed = True

        def _positive(value: Any) -> float | None:
            try:
                if value is None:
                    return None
                candidate = abs(float(value))
            except (TypeError, ValueError):
                return None
            return candidate if candidate > 1e-9 else None

        def _resolve_configured_risk() -> float | None:
            nonlocal atr_value
            if config.mode == ExitMode.FIXED_RR:
                risk_val = _positive(config.risk_amount)
                if risk_val is None:
                    return None
                return risk_val
            atr_source = atr_value
            if atr_source is None:
                atr_source = state.current_atr(max(config.atr_length, 1))
                atr_value = atr_source
            if atr_source is None or atr_source <= 0:
                return None
            multiplier: float | None = None
            if config.mode == ExitMode.ATR:
                multiplier = _positive(config.atr_multiplier or 0.0)
            elif config.mode == ExitMode.TRAILING_ATR:
                multiplier = _positive(config.trailing_multiplier or 0.0)
            return atr_source * (multiplier or 1.0)

        def _fallback_risk() -> float | None:
            nonlocal atr_value
            per_unit_risk: float | None = None
            if account_equity is not None and abs(position) > 0:
                try:
                    per_unit_risk = (abs(float(account_equity)) * 0.001) / abs(position)
                except Exception:
                    per_unit_risk = None
            if per_unit_risk is None and close_price is not None and entry_price is not None:
                delta = abs(close_price - entry_price) * 0.5
                per_unit_risk = delta if delta > 1e-9 else None
            if per_unit_risk is None:
                if atr_value is None:
                    atr_value = state.current_atr(max(config.atr_length, 1))
                if atr_value is not None and atr_value > 0:
                    per_unit_risk = atr_value
            if per_unit_risk is None and entry_price is not None:
                fallback_pct = 0.001
                candidate = abs(entry_price) * fallback_pct
                per_unit_risk = candidate if candidate > 1e-9 else None
            return per_unit_risk

        configured_risk = _resolve_configured_risk()
        per_unit_risk = configured_risk if configured_risk is not None else _fallback_risk()

        if config.mode == ExitMode.NONE:
            if stop_loss is not None or take_profit is not None:
                stop_loss = None
                take_profit = None
                changed = True
        elif per_unit_risk is not None and per_unit_risk > 0 and entry_price is not None:
            rr_scale = max(config.rr_ratio, 0.0)
            take_offset = per_unit_risk * rr_scale
            anchor_price = entry_price
            if config.mode == ExitMode.TRAILING_ATR:
                anchor_price = close_price or entry_price
            stop_candidate = None
            if anchor_price is not None:
                stop_candidate = anchor_price - direction * per_unit_risk
                if config.mode == ExitMode.TRAILING_ATR and stop_loss is not None:
                    if direction > 0:
                        stop_candidate = max(stop_candidate, stop_loss)
                    else:
                        stop_candidate = min(stop_candidate, stop_loss)
            take_candidate = (
                entry_price + direction * take_offset if take_offset > 0 else take_profit
            )
            _assign_levels(stop_candidate, take_candidate)

        state.stop_loss = stop_loss
        state.take_profit = take_profit
        state.last_position = float(position)
        state.last_entry_price = entry_price

        if changed:
            self._record_exit_telemetry(stop_loss, take_profit, config.mode, changed)

        return ExitEvaluationResult(
            stop_loss=stop_loss,
            take_profit=take_profit,
            changed=changed,
            mode=config.mode,
            details={
                "close": close_price,
                "atr": atr_value,
                "position": position,
                 "risk_delta": per_unit_risk,
                 "reason": "none" if config.mode == ExitMode.NONE else "computed",
            },
        )

    # ------------------------------------------------------------------
    def _resolve_position_state(
        self,
        *,
        position: float | None = None,
        entry_price: float | None = None,
        use_strategy_position: bool = True,
    ) -> tuple[float, float | None]:
        resolved_position = position
        resolved_entry = entry_price
        strategy_position = None
        strategy_entry = None
        if use_strategy_position:
            strategy_position = (
                self._coerce_float(getattr(self, "_position", 0.0), default=0.0) or 0.0
            )
            strategy_entry = self._coerce_float(getattr(self, "_entry_price", None))
        risk = getattr(self, "risk_manager", None)
        if risk is not None:
            identifier = getattr(self, "identifier", None) or self.name
            try:
                state = risk.current_state(identifier)
            except Exception:
                state = None
            if isinstance(state, Mapping):
                if resolved_position is None:
                    try:
                        resolved_position = float(state.get("net_position", 0.0) or 0.0)
                    except Exception:
                        resolved_position = 0.0
                if resolved_entry is None:
                    try:
                        entry_value = state.get("avg_entry_price") or state.get("entry_price")
                        resolved_entry = (
                            float(entry_value) if entry_value is not None else None
                        )
                    except Exception:
                        resolved_entry = None
        if (
            use_strategy_position
            and strategy_position is not None
            and abs(float(strategy_position)) > 1e-9
            and (resolved_position is None or abs(float(resolved_position)) <= 1e-9)
        ):
            resolved_position = float(strategy_position)
            if resolved_entry is None and strategy_entry is not None:
                resolved_entry = strategy_entry
        if resolved_position is None:
            if use_strategy_position and strategy_position is not None:
                resolved_position = strategy_position
            else:
                resolved_position = 0.0
        if resolved_entry is None:
            resolved_entry = strategy_entry if strategy_entry is not None else self._coerce_float(getattr(self, "_entry_price", None))
        return resolved_position, resolved_entry

    # ------------------------------------------------------------------
    def _resolve_exit_quantity(self, *, fallback_quantity: float | None = None) -> float:
        position, _ = self._resolve_position_state()
        if abs(position) > 1e-9:
            return abs(float(position))
        current_position = getattr(self, "_current_position", None)
        if callable(current_position):
            try:
                resolved = self._resolve_maybe_awaitable_float(
                    current_position(),
                    default=0.0,
                    label=f"{self.name}.current_position",
                )
            except Exception:
                resolved = 0.0
            if resolved is not None and abs(resolved) > 1e-9:
                return abs(resolved)
        if fallback_quantity is None:
            return 0.0
        try:
            return abs(float(fallback_quantity))
        except (TypeError, ValueError):
            return 0.0

    # ------------------------------------------------------------------
    def _build_exit_order_payload(
        self,
        *,
        position: float,
        entry_price: float | None,
        exit_targets: ExitEvaluationResult,
        triggered_tp: bool,
        triggered_sl: bool,
        reason_prefix: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str]:
        qty = abs(float(position))
        side = "SELL" if position > 0 else "BUY"
        prefix = reason_prefix or getattr(self, "strategy_type", None) or self.name or "strategy"
        try:
            prefix = str(prefix).strip().lower().replace(" ", "_")
        except Exception:
            prefix = "strategy"
        reason = f"{prefix}_exit_tp" if triggered_tp else f"{prefix}_exit_sl"
        payload_metadata: dict[str, Any] = {
            "symbol": getattr(self, "symbol", "") or "",
            "entry_price": entry_price if entry_price is not None else None,
            "exit_mode": exit_targets.mode.value,
            "close_position": True,
        }
        stop_price = exit_targets.stop_loss
        if stop_price is not None:
            payload_metadata["evaluated_stop_loss"] = float(stop_price)
        take_profit = exit_targets.take_profit
        if take_profit is not None:
            payload_metadata["evaluated_take_profit"] = float(take_profit)
        if metadata:
            payload_metadata.update(dict(metadata))
        mode_label = str(getattr(exit_targets.mode, "value", exit_targets.mode or "")).upper()
        trigger_label = "止盈" if triggered_tp else "止损"
        exit_label = f"{('固定RR' if mode_label == 'FIXED_RR' else mode_label)}-{trigger_label}"
        payload_metadata["exit_label"] = exit_label
        order_payload: dict[str, Any] = {
            "side": side,
            "quantity": float(qty),
            "order_type": "MARKET",
            "symbol": getattr(self, "symbol", "") or "",
            "reason": reason,
            "metadata": payload_metadata,
        }
        return order_payload, exit_label

    # ------------------------------------------------------------------
    def _resolve_exit_trigger(
        self,
        *,
        position: float,
        market_price: float,
        stop_price: float | None,
        take_profit: float | None,
    ) -> tuple[bool, bool]:
        direction = 1.0 if position > 0 else -1.0
        triggered_sl = False
        triggered_tp = False
        if direction > 0:
            if stop_price is not None and market_price <= stop_price:
                triggered_sl = True
            if take_profit is not None and market_price >= take_profit:
                triggered_tp = True
        else:
            if stop_price is not None and market_price >= stop_price:
                triggered_sl = True
            if take_profit is not None and market_price <= take_profit:
                triggered_tp = True
        return triggered_sl, triggered_tp

    # ------------------------------------------------------------------
    def _process_exit_trigger(
        self,
        *,
        position: float,
        entry_price: float | None,
        exit_targets: ExitEvaluationResult | None,
        trigger_price: float | None = None,
        trigger_evaluator: Callable[[], tuple[bool, bool, float | None]] | None = None,
        dispatch_flag_attr: str = "_base_exit_dispatched",
        reason_prefix: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> bool:
        if abs(float(position)) <= 1e-9:
            try:
                setattr(self, dispatch_flag_attr, False)
            except Exception:
                pass
            return False

        if exit_targets is None:
            return False

        stop_price = exit_targets.stop_loss
        take_profit = exit_targets.take_profit
        if stop_price is None and take_profit is None:
            return False

        if trigger_evaluator is not None:
            triggered_sl, triggered_tp, estimated_fill = trigger_evaluator()
        else:
            if trigger_price is None:
                return False
            triggered_sl, triggered_tp = self._resolve_exit_trigger(
                position=float(position),
                market_price=float(trigger_price),
                stop_price=stop_price,
                take_profit=take_profit,
            )
            estimated_fill = float(trigger_price)

        if not (triggered_sl or triggered_tp):
            return False
        if bool(getattr(self, dispatch_flag_attr, False)):
            return False

        order_payload, exit_label = self._build_exit_order_payload(
            position=position,
            entry_price=entry_price,
            exit_targets=exit_targets,
            triggered_tp=triggered_tp,
            triggered_sl=triggered_sl,
            reason_prefix=reason_prefix,
            metadata=metadata,
        )
        if not self.queue_order(order_payload):  # type: ignore[attr-defined]
            return False

        try:
            setattr(self, dispatch_flag_attr, True)
        except Exception:
            pass
        telemetry_payload = {
            "side": order_payload.get("side"),
            "quantity": float(order_payload.get("quantity") or 0.0),
            "trigger": "take_profit" if triggered_tp else "stop_loss",
        }
        if estimated_fill is not None:
            telemetry_payload["estimated_fill"] = estimated_fill
        log_telemetry = getattr(self, "_telemetry_log", None)
        if callable(log_telemetry):
            try:
                log_telemetry(
                    exit_label,
                    level="INFO",
                    tone="positive",
                    phase=getattr(self, "_PHASE_SIGNALS", None),
                    details=telemetry_payload,
                    deduplicate=False,
                )
            except Exception:
                pass
        return True

    # ------------------------------------------------------------------
    def _schedule_background_task(
        self,
        awaitable: Awaitable[Any],
        *,
        label: str = "background task",
    ) -> None:
        try:
            task = asyncio.ensure_future(awaitable)
        except RuntimeError:
            return

        def _consume(task_ref: asyncio.Future[Any]) -> None:
            try:
                task_ref.result()
            except asyncio.CancelledError:
                return
            except Exception:
                self.logger.debug("%s failed", label, exc_info=True)

        task.add_done_callback(_consume)

    def _resolve_maybe_awaitable_float(
        self,
        value: Any,
        *,
        default: float | None = 0.0,
        label: str = "value",
    ) -> float | None:
        if inspect.isawaitable(value):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                try:
                    return float(asyncio.run(value))
                except Exception:
                    if inspect.iscoroutine(value) and hasattr(value, "close"):
                        try:
                            value.close()
                        except Exception:
                            pass
                    return default
            else:
                if asyncio.isfuture(value):
                    self._schedule_background_task(value, label=label)
                elif inspect.iscoroutine(value) and hasattr(value, "close"):
                    try:
                        value.close()
                    except Exception:
                        pass
                else:
                    self._schedule_background_task(value, label=label)
                return default
        try:
            return float(value)
        except Exception:
            return default

    # ------------------------------------------------------------------
    def _coerce_float(self, value: Any, *, default: float | None = None) -> float | None:
        try:
            if value is None:
                return default
            coerced = float(value)
        except (TypeError, ValueError):
            return default
        if coerced != coerced:  # NaN guard
            return default
        return coerced

    # ------------------------------------------------------------------
    def _record_exit_telemetry(
        self,
        stop_loss: float | None,
        take_profit: float | None,
        mode: ExitMode,
        changed: bool,
    ) -> None:
        telemetry = getattr(self, "runtime_telemetry", None)
        if telemetry is not None:
            candidates: list[StrategyIdentifier] = []
            ident = normalize_strategy_identifier(getattr(self, "identifier", None))
            if ident is not None:
                candidates.append(ident)
            name_key = normalize_strategy_identifier(self.name)
            if name_key is not None and name_key not in candidates:
                candidates.append(name_key)
            symbol = getattr(self, "symbol", None)
            interval = getattr(self, "interval", None)
            symbol_text = symbol.strip().upper() if isinstance(symbol, str) else None
            interval_text = interval.strip() if isinstance(interval, str) else None
            if symbol_text and interval_text:
                composite = normalize_strategy_identifier(
                    f"{self.name}:{symbol_text}:{interval_text}"
                )
                if composite is not None and composite not in candidates:
                    candidates.append(composite)
            last_success: StrategyIdentifier | None = None
            for key in candidates:
                try:
                    telemetry.record_stop_levels(
                        key,
                        stop_loss_enabled=stop_loss is not None,
                        stop_loss_price=stop_loss,
                        take_profit_enabled=take_profit is not None,
                        take_profit_price=take_profit,
                    )
                except Exception:
                    continue
                else:
                    last_success = key
                    break
            if changed and last_success is not None:
                try:
                    telemetry.log_event(
                        last_success,
                        "Exit targets updated",
                        details={
                            "stop_loss": stop_loss,
                            "take_profit": take_profit,
                            "mode": mode.value,
                        },
                    )
                except Exception:
                    pass
        if changed:
            self.logger.info(
                "Updated exit targets | mode=%s stop_loss=%s take_profit=%s",
                mode.value,
                stop_loss,
                take_profit,
            )

    # ------------------------------------------------------------------
    def describe(self) -> Dict[str, Any]:
        schedule = self.runtime_config.schedule
        payload: Dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "enabled": self.enabled,
            "active": self.active,
            "skip_weekends": schedule.skip_weekends,
            "windows": schedule.describe(),
            "timezone": schedule.timezone,
            "parameters": self.describe_parameters(),
            "exit_config": self.describe_exit_config(),
            "symbol": getattr(self, "symbol", None),
            "primary_symbol": getattr(self, "primary_symbol", None)
            or (self.runtime_config.primary_symbol if self.runtime_config else None),
            "instrument": getattr(self, "instrument", None),
            "file_path": getattr(self, "file_path", None),
        }

        if schedule.was_timezone_inferred():
            payload["timezone_notice"] = (
                "Schedule timezone defaulted to %s; please verify configured windows."
                % schedule.timezone
            )

        optional_fields = (
            "is_kline_strategy",
            "data_feed_mode",
        )
        for field_name in optional_fields:
            if hasattr(self, field_name):
                value = getattr(self, field_name)
                if value is not None:
                    payload[field_name] = value

        return payload


class StrategyManager:
    """Registry and lifecycle controller for strategies."""

    def __init__(
        self,
        *,
        dependencies: Optional[Dict[str, Any]] = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._strategies: Dict[str, BaseStrategy] = {}
        self._dependencies = dict(dependencies or {})
        if clock is None:
            def _now_utc() -> datetime:
                return datetime.now(timezone.utc)
            clock = _now_utc
        self._clock = clock
        self._logger = logging.getLogger("strategy.manager")

    # ------------------------------------------------------------------
    def register(self, strategy: BaseStrategy, *, auto_start: bool = False) -> None:
        name = strategy.name
        if name in self._strategies:
            raise StrategyRegistrationError(f"Strategy '{name}' already registered")

        self._strategies[name] = strategy
        strategy.strategy_manager = self
        strategy.set_dependencies(**self._dependencies, strategy_manager=self)
        strategy.on_registered()
        self._logger.info("Registered strategy '%s'", name)

        if auto_start:
            self.start(name)

    # ------------------------------------------------------------------
    def unregister(self, name: str) -> None:
        strategy = self._strategies.pop(name, None)
        if strategy is None:
            raise StrategyRegistrationError(f"Strategy '{name}' is not registered")
        if strategy.active:
            strategy.stop()
        strategy.strategy_manager = None
        self._logger.info("Unregistered strategy '%s'", name)

    # ------------------------------------------------------------------
    def get(self, name: str) -> BaseStrategy:
        try:
            return self._strategies[name]
        except KeyError as exc:
            raise StrategyRegistrationError(f"Strategy '{name}' is not registered") from exc

    # ------------------------------------------------------------------
    def list_descriptions(self) -> List[Dict[str, Any]]:
        return [strategy.describe() for strategy in self._strategies.values()]

    def iter_strategies(self) -> Iterable[BaseStrategy]:
        return tuple(self._strategies.values())

    # ------------------------------------------------------------------
    def start(self, name: str, *, ignore_schedule: bool = False) -> bool:
        strategy = self.get(name)
        if hasattr(strategy, "symbol"):
            symbol = getattr(strategy, "symbol")
            symbol_missing = symbol is None
            if isinstance(symbol, str):
                symbol_missing = not symbol.strip()
            if symbol_missing:
                fallback_identifier = getattr(strategy, "subscription_id", None)
                if isinstance(fallback_identifier, str):
                    if fallback_identifier.strip():
                        symbol_missing = False
                elif fallback_identifier:
                    symbol_missing = False
            if symbol_missing:
                if strategy.active:
                    strategy.stop()
                message = f"Cannot start '{name}': symbol is not configured"
                self._logger.warning(message)
                raise StrategyError(message)
        runtime_symbol = getattr(strategy, "symbol", None) or getattr(
            strategy.runtime_config, "primary_symbol", None
        )
        runtime_exchange = getattr(strategy, "exchange", None) or getattr(
            strategy.runtime_config, "primary_exchange", None
        )
        runtime_sec_type = getattr(strategy, "sec_type", None) or getattr(
            strategy.runtime_config, "primary_sec_type", None
        )
        if (not ignore_schedule) and not strategy.runtime_config.is_available(
            self._clock(),
            symbol=runtime_symbol,
            exchange=runtime_exchange,
            sec_type=runtime_sec_type,
        ):
            message = f"Cannot start '{name}': outside configured schedule"
            self._logger.info(message)
            raise StrategyError(message)
        return strategy.start()

    # ------------------------------------------------------------------
    def stop(self, name: str) -> bool:
        strategy = self.get(name)
        return strategy.stop()

    # ------------------------------------------------------------------
    def enable(self, name: str) -> None:
        strategy = self.get(name)
        strategy.enable()

    # ------------------------------------------------------------------
    def disable(self, name: str) -> None:
        strategy = self.get(name)
        strategy.disable()

    # ------------------------------------------------------------------
    def apply_parameters(self, name: str, updates: Mapping[str, Any]) -> Dict[str, Any]:
        strategy = self.get(name)
        return strategy.apply_parameter_updates(updates)

    # ------------------------------------------------------------------
    def update_schedule(
        self,
        name: str,
        *,
        windows: Iterable[TimeWindow | Sequence[Any]] | None = None,
        skip_weekends: Optional[bool] = None,
        timezone: Optional[str] = None,
    ) -> None:
        strategy = self.get(name)
        strategy.runtime_config.update_schedule(
            windows=windows, skip_weekends=skip_weekends, timezone=timezone
        )

    # ------------------------------------------------------------------
    def synchronize(self, moment: Optional[datetime] = None) -> Dict[str, str]:
        """Ensure strategies align with their schedules.

        Returns a dict of strategy name to performed action: "started", "stopped".
        """

        moment = moment or self._clock()
        actions: Dict[str, str] = {}
        for name, strategy in self._strategies.items():
            if not strategy.enabled:
                if strategy.active:
                    strategy.stop()
                    actions[name] = "stopped"
                continue
            runtime_symbol = getattr(strategy, "symbol", None) or getattr(
                strategy.runtime_config, "primary_symbol", None
            )
            runtime_exchange = getattr(strategy, "exchange", None) or getattr(
                strategy.runtime_config, "primary_exchange", None
            )
            runtime_sec_type = getattr(strategy, "sec_type", None) or getattr(
                strategy.runtime_config, "primary_sec_type", None
            )
            should_run = strategy.runtime_config.is_available(
                moment,
                symbol=runtime_symbol,
                exchange=runtime_exchange,
                sec_type=runtime_sec_type,
            )
            if should_run and not strategy.active:
                try:
                    strategy.start()
                except StrategyError as exc:
                    self._logger.warning(
                        "Failed to start '%s' during synchronize: %s", name, exc
                    )
                else:
                    actions[name] = "started"
            elif not should_run and strategy.active:
                strategy.stop()
                actions[name] = "stopped"
        return actions

    # ------------------------------------------------------------------
    def set_shared_dependencies(self, **dependencies: Any) -> None:
        resolved: Dict[str, Any] = dict(dependencies or {})

        if "data_layer_manager" not in resolved:
            try:
                from ati_shared_sdk.data_layer import get_data_source_manager
            except ImportError:  # pragma: no cover - optional dependency path
                get_data_source_manager = None  # type: ignore[assignment]
            if get_data_source_manager is not None:
                try:
                    manager = get_data_source_manager()
                except RuntimeError:
                    manager = None
                if manager is not None:
                    resolved["data_layer_manager"] = manager

        if not resolved:
            return

        self._dependencies.update(resolved)
        for strategy in self._strategies.values():
            strategy.set_dependencies(**resolved)

Strategy = BaseStrategy
