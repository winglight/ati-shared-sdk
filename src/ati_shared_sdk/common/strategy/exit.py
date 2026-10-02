"""Common exit configuration helpers for strategies."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Deque, Dict, List, Mapping, Sequence

__all__ = [
    "ExitMode",
    "ExitConfig",
    "ExitRuntimeState",
    "ExitEvaluationResult",
]


class ExitMode(str, Enum):
    """Supported exit evaluation modes."""

    FIXED_RR = "fixed_rr"
    ATR = "atr"
    TRAILING_ATR = "trailing_atr"
    NONE = "none"


@dataclass(slots=True)
class ExitConfig:
    """Configuration describing a strategy's exit logic."""

    mode: ExitMode = ExitMode.NONE
    rr_ratio: float = 2.0
    risk_amount: float | None = None
    atr_length: int = 14
    atr_multiplier: float = 1.0
    trailing_multiplier: float = 1.5

    def describe(self) -> List[Dict[str, object]]:
        """Serialise metadata for front-end configuration editors."""

        return [
            {
                "name": "mode",
                "label": "退出方式",
                "type": "select",
                "choices": [mode.value for mode in ExitMode],
                "value": self.mode.value,
            },
            {
                "name": "risk_amount",
                "label": "风险金额",
                "type": "float",
                "value": self.risk_amount,
                "placeholder": "固定 RR 模式下作为价格差",
            },
            {
                "name": "rr_ratio",
                "label": "RR 比例",
                "type": "float",
                "value": self.rr_ratio,
                "min": 0.1,
                "step": 0.1,
            },
            {
                "name": "atr_length",
                "label": "ATR 长度",
                "type": "int",
                "value": self.atr_length,
                "min": 1,
            },
            {
                "name": "atr_multiplier",
                "label": "ATR 倍数",
                "type": "float",
                "value": self.atr_multiplier,
                "min": 0.1,
                "step": 0.1,
            },
            {
                "name": "trailing_multiplier",
                "label": "跟踪 ATR 倍数",
                "type": "float",
                "value": self.trailing_multiplier,
                "min": 0.1,
                "step": 0.1,
            },
        ]

    @classmethod
    def from_mapping(cls, payload: Mapping[str, object] | None) -> "ExitConfig":
        if not payload:
            return cls()
        values: Dict[str, object] = dict(payload)
        mode_value = values.get("mode")
        if isinstance(mode_value, str):
            for mode in ExitMode:
                if mode.value == mode_value:
                    values["mode"] = mode
                    break
        return cls(**values)  # type: ignore[arg-type]


@dataclass(slots=True)
class ExitRuntimeState:
    """Mutable state retained while evaluating exit levels."""

    true_ranges: Deque[float] = field(default_factory=lambda: deque(maxlen=100))
    last_close: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    last_position: float = 0.0
    last_entry_price: float | None = None

    def reset_levels(self) -> None:
        self.stop_loss = None
        self.take_profit = None

    def register_close(self, close_price: float) -> None:
        self.last_close = close_price

    def push_true_range(self, high: float, low: float, close: float) -> float | None:
        prev_close = self.last_close
        tr_candidates: List[float] = [high - low]
        if prev_close is not None:
            tr_candidates.append(abs(high - prev_close))
            tr_candidates.append(abs(low - prev_close))
        tr = max(tr_candidates)
        self.true_ranges.append(tr)
        self.last_close = close
        return tr

    def current_atr(self, length: int) -> float | None:
        if length <= 0:
            return None
        if not self.true_ranges:
            return None
        window: Sequence[float]
        if len(self.true_ranges) < length:
            window = tuple(self.true_ranges)
        else:
            window = tuple(list(self.true_ranges)[-length:])
        if not window:
            return None
        return sum(window) / len(window)


@dataclass(slots=True)
class ExitEvaluationResult:
    """Computed exit targets for a given evaluation cycle."""

    stop_loss: float | None
    take_profit: float | None
    changed: bool
    mode: ExitMode
    details: Mapping[str, object] | None = None
