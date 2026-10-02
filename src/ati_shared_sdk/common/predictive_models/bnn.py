"""Simplified Bayesian neural network approximation used for early development."""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Iterable, Mapping, MutableSequence, Sequence

import numpy as np
import torch
from torch import nn
from torch.utils.data import DataLoader, TensorDataset

from .config import BNNConfig


@dataclass
class BayesianPosterior:
    """Represents the approximate posterior parameters produced during training."""

    mean: float
    std: float


class BNNModel:
    """Deterministic approximation of a Bayesian neural network."""

    def __init__(self, config: BNNConfig) -> None:
        self._config = config
        self._posterior = BayesianPosterior(mean=0.0, std=max(config.prior_std, 1e-6))
        self._loss_history: MutableSequence[float] = []
        self._model: nn.Module = self._build_network()
        self._feature_mean: np.ndarray | None = None
        self._feature_std: np.ndarray | None = None

    @property
    def posterior(self) -> BayesianPosterior:
        return self._posterior

    @property
    def config(self) -> BNNConfig:
        return self._config

    @property
    def loss_history(self) -> Sequence[float]:
        return tuple(self._loss_history)

    @property
    def feature_fields(self) -> Sequence[str]:
        return tuple(self._config.feature_fields)

    @property
    def input_size(self) -> int:
        return self._config.input_size

    def save(self, path: str) -> str:
        """Persist model weights and preprocessing parameters."""

        payload = {
            "state_dict": self._model.state_dict(),
            "config": self._config.__dict__,
            "feature_mean": self._feature_mean.tolist() if self._feature_mean is not None else None,
            "feature_std": self._feature_std.tolist() if self._feature_std is not None else None,
        }
        torch.save(payload, path)
        return path

    def preprocessor_state(self) -> Mapping[str, object]:
        """Return the fitted preprocessing parameters."""

        return {
            "feature_mean": self._feature_mean.tolist() if self._feature_mean is not None else None,
            "feature_std": self._feature_std.tolist() if self._feature_std is not None else None,
            "feature_fields": list(self._config.feature_fields),
            "use_feature_scaling": self._config.use_feature_scaling,
        }

    def train(
        self,
        train_split: Sequence[Mapping[str, object]],
        validation_split: Sequence[Mapping[str, object]],
    ) -> Mapping[str, float]:
        """Train the approximation and return aggregated metrics."""
        self._set_seed()
        self._model = self._build_network()

        train_features, train_targets = self._build_dataset(train_split)
        val_features, val_targets = self._build_dataset(validation_split)

        if train_features.size == 0:
            metrics = {
                "train_loss": 0.0,
                "validation_loss": 0.0,
                "posterior_mean": 0.0,
                "posterior_std": self._posterior.std,
            }
            return metrics

        self._fit_scaler(train_features)
        train_features = self._apply_scaler(train_features)
        val_features = self._apply_scaler(val_features)

        train_tensor = torch.tensor(train_features, dtype=torch.float32, device=self._device)
        train_target_tensor = torch.tensor(train_targets, dtype=torch.float32, device=self._device)
        val_tensor = torch.tensor(val_features, dtype=torch.float32, device=self._device)
        val_target_tensor = torch.tensor(val_targets, dtype=torch.float32, device=self._device)

        dataset = TensorDataset(train_tensor, train_target_tensor)
        generator = torch.Generator().manual_seed(self._config.seed)
        loader = DataLoader(
            dataset,
            batch_size=self._config.batch_size,
            shuffle=True,
            generator=generator,
        )

        optimiser = torch.optim.Adam(
            self._model.parameters(),
            lr=self._config.learning_rate,
            weight_decay=self._config.weight_decay,
        )
        criterion = nn.BCEWithLogitsLoss()

        self._loss_history.clear()
        for _ in range(self._config.epochs):
            epoch_loss = 0.0
            self._model.train()
            for batch_features, batch_targets in loader:
                optimiser.zero_grad()
                logits = self._model(batch_features).squeeze(-1)
                loss = criterion(logits, batch_targets)
                loss.backward()
                optimiser.step()
                epoch_loss += float(loss.detach().cpu().item()) * batch_features.size(0)
            epoch_loss /= max(len(dataset), 1)
            self._loss_history.append(epoch_loss)

        train_loss = float(self._loss_history[-1]) if self._loss_history else 0.0
        validation_loss = self._evaluate_loss(val_tensor, val_target_tensor, criterion)

        with torch.no_grad():
            self._model.eval()
            train_logits = self._model(train_tensor).squeeze(-1)
            train_probs = torch.sigmoid(train_logits).cpu().numpy()

        posterior_mean = float(np.mean(train_probs)) if train_probs.size else 0.0
        posterior_std = float(np.std(train_probs)) if train_probs.size else max(self._config.prior_std, 1e-6)
        posterior_std = max(posterior_std, 1e-6)
        self._posterior = BayesianPosterior(mean=posterior_mean, std=posterior_std)

        metrics = {
            "train_loss": float(round(train_loss, 6)),
            "validation_loss": float(round(validation_loss, 6)),
            "posterior_mean": float(round(self._posterior.mean, 6)),
            "posterior_std": float(round(self._posterior.std, 6)),
        }
        return metrics

    def predict(self, records: Sequence[Mapping[str, object]]) -> Sequence[float]:
        """Return probability-style predictions based on the approximate posterior."""
        if not records:
            return tuple()

        features, _ = self._build_dataset(records)
        if features.size == 0:
            return tuple()
        features = self._apply_scaler(features)
        tensor = torch.tensor(features, dtype=torch.float32, device=self._device)
        self._model.eval()
        with torch.no_grad():
            logits = self._model(tensor).squeeze(-1)
            probs = torch.sigmoid(logits).cpu().numpy()
        probabilities = [max(0.0, min(1.0, float(value))) for value in probs.tolist()]
        return tuple(probabilities)

    def _build_network(self) -> nn.Module:
        return nn.Sequential(
            nn.Linear(self._config.input_size, self._config.hidden_size),
            nn.ReLU(),
            nn.Dropout(self._config.dropout_rate),
            nn.Linear(self._config.hidden_size, self._config.output_size),
        ).to(self._device)

    def _build_dataset(self, split: Sequence[Mapping[str, object]]) -> tuple[np.ndarray, np.ndarray]:
        if not split:
            return np.zeros((0, self._config.input_size), dtype=np.float32), np.zeros((0,), dtype=np.float32)

        fields = list(self._config.feature_fields)
        if len(fields) != self._config.input_size:
            fields = fields[: self._config.input_size] + ["return_rate"] * max(
                0, self._config.input_size - len(fields)
            )

        features: list[list[float]] = []
        targets: list[float] = []
        for row in split:
            row_features: list[float] = []
            for field in fields:
                value = row.get(field, 0.0)
                try:
                    row_features.append(float(value))
                except (TypeError, ValueError):
                    row_features.append(0.0)
            features.append(row_features)
            returns = float(row.get("return_rate", 0.0))
            targets.append(1.0 if returns >= 0 else 0.0)

        feature_array = np.asarray(features, dtype=np.float32)
        target_array = np.asarray(targets, dtype=np.float32)
        return feature_array, target_array

    def _fit_scaler(self, features: np.ndarray) -> None:
        if not self._config.use_feature_scaling or features.size == 0:
            self._feature_mean = None
            self._feature_std = None
            return
        self._feature_mean = features.mean(axis=0)
        std = features.std(axis=0)
        std[std < 1e-6] = 1.0
        self._feature_std = std

    def _apply_scaler(self, features: np.ndarray) -> np.ndarray:
        if not self._config.use_feature_scaling or self._feature_mean is None or self._feature_std is None:
            return features
        return (features - self._feature_mean) / self._feature_std

    def _evaluate_loss(
        self,
        features: torch.Tensor,
        targets: torch.Tensor,
        criterion: nn.Module,
    ) -> float:
        if features.numel() == 0:
            return 0.0
        self._model.eval()
        with torch.no_grad():
            logits = self._model(features).squeeze(-1)
            loss = criterion(logits, targets)
        return float(loss.detach().cpu().item())

    def _set_seed(self) -> None:
        torch.manual_seed(self._config.seed)
        np.random.seed(self._config.seed)

    @property
    def _device(self) -> torch.device:
        return torch.device(self._config.device)


def summarise_predictions(predictions: Iterable[float]) -> Mapping[str, float]:
    """Summarise a sequence of probabilities for logging or monitoring."""

    values = tuple(predictions)
    if not values:
        return {"mean": 0.0, "variance": 0.0}
    mean_value = statistics.fmean(values)
    variance = statistics.pvariance(values) if len(values) > 1 else 0.0
    return {
        "mean": float(round(mean_value, 6)),
        "variance": float(round(variance, 6)),
    }
