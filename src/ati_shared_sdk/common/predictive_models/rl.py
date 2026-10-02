"""Lightweight reinforcement learning agent used to fine-tune the trend model."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, MutableSequence, Sequence

import numpy as np
import torch
from torch import nn
from torch.utils.data import DataLoader, TensorDataset

from .config import RLConfig


@dataclass
class PolicyState:
    """Represents the running state of the reinforcement learning policy."""

    value: float
    exploration: float


class RLAgent:
    """A deterministic policy gradient style agent tailored for testing."""

    def __init__(self, config: RLConfig) -> None:
        self._config = config
        self._trajectory: MutableSequence[float] = []
        self._state = PolicyState(value=0.0, exploration=config.exploration_rate)
        self._model: nn.Module = self._build_network()

    @property
    def trajectory(self) -> Sequence[float]:
        return tuple(self._trajectory)

    @property
    def state(self) -> PolicyState:
        return self._state

    @property
    def config(self) -> RLConfig:
        return self._config

    def save(self, path: str) -> str:
        payload = {
            "state_dict": self._model.state_dict(),
            "config": self._config.__dict__,
        }
        torch.save(payload, path)
        return path

    def improve_policy(
        self,
        probabilities: Sequence[float],
        rewards: Sequence[float],
    ) -> Mapping[str, float]:
        """Update the deterministic policy using the provided rewards."""

        if not probabilities:
            return {"policy_score": 0.0, "episodes": 0, "exploration": self._state.exploration}

        self._set_seed()
        self._model = self._build_network()

        prob_values = np.asarray(probabilities, dtype=np.float32)
        reward_values = self._align_rewards(probabilities, rewards)

        dataset = TensorDataset(
            torch.tensor(prob_values.reshape(-1, 1), dtype=torch.float32, device=self._device),
            torch.tensor(reward_values, dtype=torch.float32, device=self._device),
        )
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
        criterion = nn.MSELoss()

        self._trajectory.clear()

        for _ in range(self._config.episodes):
            epoch_loss = 0.0
            self._model.train()
            for batch_probs, batch_rewards in loader:
                optimiser.zero_grad()
                outputs = self._model(batch_probs).squeeze(-1)
                loss = criterion(outputs, batch_rewards)
                loss.backward()
                optimiser.step()
                epoch_loss += float(loss.detach().cpu().item()) * batch_probs.size(0)
            epoch_loss /= max(len(dataset), 1)
            self._trajectory.append(epoch_loss)

        policy_score = self._evaluate_policy(dataset)
        exploration = max(0.01, self._state.exploration * (1.0 - self._config.learning_rate * 0.1))
        self._state = PolicyState(value=policy_score, exploration=exploration)
        return {
            "policy_score": float(round(policy_score, 6)),
            "episodes": self._config.episodes,
            "exploration": float(round(exploration, 6)),
        }

    def select_action(self, probability: float) -> str:
        """Translate a probability estimate into a trading action."""

        self._model.eval()
        with torch.no_grad():
            tensor = torch.tensor([[probability]], dtype=torch.float32, device=self._device)
            score = float(self._model(tensor).squeeze().cpu().item())

        threshold = 0.0 + (self._state.exploration * 0.1)
        if score >= threshold:
            return "long"
        if score <= -threshold:
            return "short"
        return "hold"

    def _build_network(self) -> nn.Module:
        return nn.Sequential(
            nn.Linear(1, self._config.hidden_size),
            nn.Tanh(),
            nn.Linear(self._config.hidden_size, 1),
        ).to(self._device)

    def _align_rewards(self, probabilities: Sequence[float], rewards: Sequence[float]) -> np.ndarray:
        if not rewards:
            return np.zeros((len(probabilities),), dtype=np.float32)
        reward_values = []
        for idx in range(len(probabilities)):
            reward_values.append(float(rewards[idx % len(rewards)]))
        return np.asarray(reward_values, dtype=np.float32)

    def _evaluate_policy(self, dataset: TensorDataset) -> float:
        if len(dataset) == 0:
            return 0.0
        loader = DataLoader(dataset, batch_size=self._config.batch_size, shuffle=False)
        self._model.eval()
        outputs: list[float] = []
        with torch.no_grad():
            for batch_probs, _ in loader:
                scores = self._model(batch_probs).squeeze(-1)
                outputs.extend(scores.cpu().tolist())
        return float(np.mean(outputs)) if outputs else 0.0

    def _set_seed(self) -> None:
        torch.manual_seed(self._config.seed)
        np.random.seed(self._config.seed)

    @property
    def _device(self) -> torch.device:
        return torch.device(self._config.device)
