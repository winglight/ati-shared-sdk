"""Shared linear discrete IQL/CQL fitting on explicit Torch CPU or CUDA.

Only TRAIN transitions enter this core. The portable snapshot is consumed by
ml_model_runtime on research replay and independent inference alike. Device
selection never falls back: CUDA requests must complete CUDA tensor operations.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any


def fit_discrete_offline_policy(
    transitions: Sequence[dict[str, Any]], *, algorithm: str, discount: float,
    expectile: float, seed: int, accelerator: str,
    progress: Callable[[str, int, int], None] | None = None,
) -> dict[str, Any]:
    import numpy as np
    import torch

    if algorithm not in {"IQL", "CQL"} or accelerator not in {"CPU", "GPU"}:
        raise ValueError("offline_rl_training_configuration_invalid")
    if not 0 <= discount < 1 or not .5 <= expectile < 1:
        raise ValueError("offline_rl_training_configuration_invalid")
    if not transitions or any(row.get("split") != "TRAIN" for row in transitions):
        raise ValueError("offline_rl_training_requires_train_only_transitions")
    if accelerator == "GPU" and not torch.cuda.is_available():
        raise ValueError("offline_rl_training_cuda_runtime_unavailable")
    device = torch.device("cuda:0" if accelerator == "GPU" else "cpu")
    dtype = torch.float64
    # Identical seeded initialization across CPU/CUDA, independent of Torch's
    # device-specific random generators. All optimization is Torch on device.
    rng = np.random.default_rng(seed)
    def tensor(value):
        return torch.tensor(value, dtype=dtype, device=device)
    with torch.no_grad():
        raw = tensor([row["state"] for row in transitions])
        next_raw = tensor([row["nextState"] for row in transitions])
        rewards = tensor([row["reward"] for row in transitions])
        terminals = tensor([row["terminal"] for row in transitions])
        actions = torch.tensor([row["action"] + 1 for row in transitions], dtype=torch.long, device=device)
        if raw.ndim != 2 or raw.shape != next_raw.shape or raw.shape[1] < 1:
            raise ValueError("offline_rl_training_feature_shape_invalid")
        if set(actions.cpu().tolist()) != {0, 1, 2}:
            raise ValueError("offline_rl_training_action_support_incomplete")
        if not all(bool(torch.isfinite(v).all()) for v in (raw, next_raw, rewards)):
            raise ValueError("offline_rl_training_non_finite_input")
        mean = raw.mean(dim=0)
        scale = raw.std(dim=0, correction=0)
        scale = torch.where(scale < 1e-12, torch.ones_like(scale), scale)
        states, next_states = (raw - mean) / scale, (next_raw - mean) / scale
        count, width = states.shape
        indexes = torch.arange(count, device=device)
        one_hot = torch.nn.functional.one_hot(actions, 3).to(dtype)
        def softmax(logits):
            values = torch.exp(torch.clamp(logits - logits.amax(dim=1, keepdim=True), -50., 50.))
            return values / values.sum(dim=1, keepdim=True)
        q_weights = tensor(rng.normal(0., .01, (3, width)))
        q_bias = torch.zeros(3, dtype=dtype, device=device)
        value_weights = tensor(rng.normal(0., .01, width))
        value_bias = tensor(0.)
        conservative_weight = .1 if algorithm == "CQL" else 0.
        for iteration in range(600):
            if progress and iteration % 30 == 0:
                progress("OFFLINE_RL_FIT", iteration, 600)
            q_values = states @ q_weights.T + q_bias
            chosen_q = q_values[indexes, actions]
            values = states @ value_weights + value_bias
            targets = rewards + discount * (1. - terminals) * (next_states @ value_weights + value_bias)
            q_error = chosen_q - targets
            q_gradient = torch.zeros_like(q_values)
            q_gradient[indexes, actions] = q_error
            if conservative_weight:
                q_gradient += conservative_weight * (softmax(q_values) - one_hot)
            q_weights -= .025 * (q_gradient.T @ states / count + .001 * q_weights)
            q_bias -= .025 * q_gradient.mean(dim=0)
            advantage = chosen_q - values
            expectile_weight = torch.where(advantage >= 0., expectile, 1. - expectile)
            value_error = expectile_weight * (values - chosen_q)
            value_weights -= .025 * (states.T @ value_error / count + .001 * value_weights)
            value_bias -= .025 * value_error.mean()
        q_loss = float(q_error.square().mean().item())
        value_loss = float((expectile_weight * advantage.square()).mean().item())
        advantages = (states @ q_weights.T + q_bias)[indexes, actions] - (states @ value_weights + value_bias)
        advantage_weights = torch.exp(torch.clamp(3. * advantages, -5., 5.))
        normalizer = advantage_weights.sum().clamp_min(1e-12)
        policy_weights = tensor(rng.normal(0., .01, (3, width)))
        policy_bias = torch.zeros(3, dtype=dtype, device=device)
        for actor_iterations in range(1, 5001):
            if progress and (actor_iterations == 1 or actor_iterations % 100 == 0):
                progress("OFFLINE_RL_ACTOR_FIT", actor_iterations, 5000)
            probabilities = softmax(states @ policy_weights.T + policy_bias)
            residual = (probabilities - one_hot) * advantage_weights[:, None]
            weight_gradient = residual.T @ states / normalizer + .001 * policy_weights
            bias_gradient = residual.sum(dim=0) / normalizer
            gradient_norm = torch.sqrt(weight_gradient.square().sum() + bias_gradient.square().sum())
            policy_weights -= .08 * weight_gradient
            policy_bias -= .08 * bias_gradient
            if gradient_norm.item() < 1e-6:
                break
        train_tensors = {"states": states, "nextStates": next_states, "actions": actions,
            "rewards": rewards, "qWeights": q_weights, "valueWeights": value_weights,
            "policyWeights": policy_weights, "policyBias": policy_bias}
        if not all(bool(torch.isfinite(v).all()) for v in train_tensors.values()):
            raise ValueError("offline_rl_training_numerical_failure")
        if accelerator == "GPU":
            torch.cuda.synchronize(device)
        devices = {name: str(v.device) for name, v in train_tensors.items()}
        if any(value != str(device) for value in devices.values()):
            raise ValueError("offline_rl_training_tensor_device_mismatch")
        def portable(value):
            return np.round(value.detach().cpu().numpy(), 14).tolist()
        return {
            "implementation": f"LINEAR_DISCRETE_{algorithm}_V1",
            "normalization": {"mean": portable(mean), "scale": portable(scale)},
            "critic": {"qWeights": portable(q_weights), "qBias": portable(q_bias),
                "valueWeights": portable(value_weights), "valueBias": portable(value_bias)},
            "policy": {"weights": portable(policy_weights), "bias": portable(policy_bias)},
            "trainingDiagnostics": {"iterations": 600, "qLoss": round(q_loss, 10),
                "expectileValueLoss": round(value_loss, 10), "conservativeWeight": conservative_weight,
                "actorIterations": actor_iterations, "actorGradientNorm": gradient_norm.item(),
                "actorStoppingRule": "TRAIN_GRADIENT_NORM_1E-6_OR_5000_UPDATES",
                "execution": {"backend": "TORCH", "core": "ati_shared_sdk.common.ml_offline_rl_training",
                    "requestedAccelerator": accelerator, "device": str(device), "dtype": str(dtype),
                    "tensorDevices": devices, "torchVersion": str(torch.__version__),
                    "cudaVersion": torch.version.cuda, "cudaSynchronized": accelerator == "GPU",
                    "deviceName": torch.cuda.get_device_name(device) if accelerator == "GPU" else "CPU",
                    "cudaPeakAllocatedBytes": torch.cuda.max_memory_allocated(device) if accelerator == "GPU" else 0}},
        }
