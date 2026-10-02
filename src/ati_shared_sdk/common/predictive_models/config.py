"""Configuration objects for trend probability models."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class BNNConfig:
    """Hyper-parameters for the Bayesian neural network approximation."""

    input_size: int
    hidden_size: int = 32
    output_size: int = 1
    learning_rate: float = 0.01
    weight_decay: float = 0.0
    prior_std: float = 0.05
    dropout_rate: float = 0.1
    epochs: int = 5
    batch_size: int = 32
    feature_fields: Tuple[str, ...] = (
        "open",
        "high",
        "low",
        "close",
        "volume",
        "return_rate",
    )
    use_feature_scaling: bool = True
    device: str = "cpu"
    seed: int = 7


@dataclass(frozen=True)
class RLConfig:
    """Configuration for the lightweight reinforcement learning agent."""

    state_size: int
    action_size: int = 3
    hidden_size: int = 16
    learning_rate: float = 0.05
    weight_decay: float = 0.0
    discount_factor: float = 0.95
    exploration_rate: float = 0.1
    episodes: int = 10
    batch_size: int = 32
    device: str = "cpu"
    seed: int = 11


@dataclass(frozen=True)
class TrainingLoopConfig:
    """Runtime configuration shared across the trend probability training loop."""

    synthetic_rows: int = 256
    validation_split: float = 0.2
    minimum_rows: int = 32
    data_seed: int = 13
    artifact_subdir: str = "trend_probability"
