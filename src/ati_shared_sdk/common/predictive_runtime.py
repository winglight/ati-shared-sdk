"""Shared predictive runtime types used outside the strategy template."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Mapping, MutableSequence, Optional

__all__ = [
    "FusionStrategy",
    "FusionConfig",
    "PredictiveModelState",
    "PredictiveModelRepository",
]


class FusionStrategy(str, Enum):
    EARLY = "early"
    MID = "mid"
    LATE = "late"


@dataclass(slots=True)
class FusionConfig:
    enable_news_features: bool = False
    strategy: FusionStrategy | str = FusionStrategy.LATE
    confidence_threshold: float = 0.6
    news_weight: float = 0.5
    weights: Mapping[str, float] | None = None
    news_model_version: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.strategy, str):
            try:
                self.strategy = FusionStrategy(self.strategy)
            except ValueError:
                self.strategy = FusionStrategy.LATE
        if self.news_model_version:
            cleaned = self.news_model_version.strip()
            self.news_model_version = cleaned or None
        if not self.enable_news_features:
            self.strategy = FusionStrategy.LATE
            if self.news_model_version:
                self.news_model_version = None

    def resolved_news_weight(self) -> float:
        if self.weights and "news" in self.weights:
            try:
                value = float(self.weights["news"])
            except (TypeError, ValueError):
                value = self.news_weight
            else:
                if value < 0.0:
                    value = 0.0
                if value > 1.0:
                    value = 1.0
            return value
        return self.news_weight

    def is_default(self) -> bool:
        if self.enable_news_features:
            return False
        if self.strategy is not FusionStrategy.LATE:
            return False
        if self.confidence_threshold != 0.6:
            return False
        if self.news_weight != 0.5:
            return False
        if self.news_model_version is not None:
            return False
        if self.weights:
            return False
        return True


@dataclass(frozen=True)
class PredictiveModelState:
    """Holds parameters required to project probabilities at runtime."""

    version: str
    posterior_mean: float
    posterior_std: float
    policy_score: float
    fusion_config: FusionConfig
    metrics: Mapping[str, float] = field(default_factory=dict)

    @classmethod
    def empty(cls) -> "PredictiveModelState":
        return cls(
            version="uninitialised",
            posterior_mean=0.0,
            posterior_std=1.0,
            policy_score=0.0,
            fusion_config=FusionConfig(),
            metrics={},
        )

    def project_probability(self, return_rate: float) -> float:
        std = max(self.posterior_std, 1e-6)
        scaled = (return_rate + self.posterior_mean) / std
        probability = 0.5 * (1.0 + math.tanh(scaled))
        return max(0.0, min(1.0, probability))


class PredictiveModelRepository:
    """In-memory repository of predictive model states."""

    def __init__(self) -> None:
        self._states: dict[str, PredictiveModelState] = {}
        self._active_version: Optional[str] = None
        self._listeners: MutableSequence[Callable[[PredictiveModelState], None]] = []

    def upsert(self, state: PredictiveModelState) -> None:
        self._states[state.version] = state
        if self._active_version is None:
            self._active_version = state.version
            self._notify(state)

    def activate(self, version: str) -> None:
        if version not in self._states:
            raise KeyError(f"model version {version!r} unknown")
        self._active_version = version
        self._notify(self._states[version])

    def get_active(self) -> PredictiveModelState:
        if not self._active_version:
            raise LookupError("no predictive model version has been activated")
        return self._states[self._active_version]

    def get(self, version: str) -> PredictiveModelState | None:
        return self._states.get(version)

    def subscribe(self, listener: Callable[[PredictiveModelState], None]) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def unsubscribe(self, listener: Callable[[PredictiveModelState], None]) -> None:
        try:
            self._listeners.remove(listener)
        except ValueError:  # pragma: no cover - defensive guard
            return

    def _notify(self, state: PredictiveModelState) -> None:
        for listener in tuple(self._listeners):
            try:
                listener(state)
            except Exception:  # pragma: no cover - listeners are optional hooks
                continue
