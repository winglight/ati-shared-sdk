"""One Logistic fitting implementation used by native CPU research tasks."""
from __future__ import annotations
import math
import numpy as np

def _sigmoid(values: np.ndarray) -> np.ndarray:
    clipped = np.clip(values, -35.0, 35.0)
    return 1.0 / (1.0 + np.exp(-clipped))


def fit_logistic(
    features: np.ndarray,
    labels: np.ndarray,
    *,
    iterations: int = 800,
    regularization: float = 0.01,
    progress=None,
    error_type=ValueError,
) -> tuple[np.ndarray, float, np.ndarray, np.ndarray]:
    mean = features.mean(axis=0)
    scale = features.std(axis=0)
    scale[scale < 1e-12] = 1.0
    normalized = (features - mean) / scale
    weights = np.zeros(features.shape[1], dtype=np.float64)
    intercept = 0.0
    learning_rate = 0.15
    for iteration in range(iterations):
        if iteration % max(1, iterations // 20) == 0:
            progress("LOGISTIC_FIT", iteration, iterations, unit="iterations") if progress is not None else None
        probabilities = _sigmoid(normalized @ weights + intercept)
        residual = probabilities - labels
        weights -= learning_rate * (
            normalized.T @ residual / len(features) + regularization * weights
        )
        intercept -= learning_rate * float(np.mean(residual))
    if not np.all(np.isfinite(weights)) or not math.isfinite(intercept):
        raise error_type("training_numerical_failure")
    return weights, intercept, mean, scale

