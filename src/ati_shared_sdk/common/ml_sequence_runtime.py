"""Shared safe ONNX kernel used by research and trading adapters.

Inputs are ordered feature windows. Scaling is applied exactly once here;
framework training and data transport remain outside the inference kernel.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
from functools import lru_cache
from typing import Any, Sequence

import numpy as np

from .ml_model_runtime import MlModelRuntimeError


@lru_cache(maxsize=8)
def _session(content: bytes, provider: str):
    try:
        import onnxruntime as ort
    except ImportError as exc:
        raise MlModelRuntimeError("local_sequence_onnxruntime_dependency_missing") from exc
    if provider not in ort.get_available_providers():
        raise MlModelRuntimeError("local_sequence_provider_unavailable")
    try:
        return ort.InferenceSession(content, providers=[provider])
    except Exception as exc:
        raise MlModelRuntimeError("local_sequence_onnx_inference_failed") from exc


def sequence_logits(content: bytes, values: Any, *, provider: str = "CPUExecutionProvider") -> np.ndarray:
    """Evaluate an already normalized tensor (the export/parity boundary)."""
    tensor = np.asarray(values, dtype=np.float32)
    if tensor.ndim != 3 or not tensor.size or not np.isfinite(tensor).all():
        raise MlModelRuntimeError("local_sequence_tensor_invalid")
    try:
        outputs = _session(content, provider).run(["score"], {"sequence": tensor})
        result = np.asarray(outputs[0], dtype=np.float32)
    except MlModelRuntimeError:
        raise
    except Exception as exc:
        raise MlModelRuntimeError("local_sequence_onnx_inference_failed") from exc
    if result.size != tensor.shape[0] or not np.isfinite(result).all():
        raise MlModelRuntimeError("local_sequence_score_non_finite")
    return result.reshape(-1)


def normalize_sequence_windows(input_contract: dict, values: Any, *, feature_names: Sequence[str]) -> np.ndarray:
    names = list(feature_names)
    length = input_contract.get("sequenceLength")
    if (type(length) is not int or length < 2
            or input_contract.get("tensorLayout") != "BATCH_TIME_FEATURE"
            or input_contract.get("featureNames") != names):
        raise MlModelRuntimeError("local_sequence_input_contract_invalid")
    try:
        tensor = np.asarray(values, dtype=np.float32)
        normalization = input_contract.get("normalization") or {}
        mean = np.asarray(normalization.get("mean"), dtype=np.float32)
        scale = np.asarray(normalization.get("scale"), dtype=np.float32)
    except (ValueError, TypeError) as exc:
        raise MlModelRuntimeError("local_sequence_normalization_invalid") from exc
    if (mean.shape != (len(names),) or scale.shape != mean.shape
            or not np.isfinite(mean).all() or not np.isfinite(scale).all() or np.any(scale <= 0)):
        raise MlModelRuntimeError("local_sequence_normalization_invalid")
    if (tensor.ndim != 3 or tensor.shape[1:] != (length, len(names))
            or not tensor.shape[0] or not np.isfinite(tensor).all()):
        raise MlModelRuntimeError("local_sequence_tensor_invalid")
    return (tensor - mean) / scale


def sequence_model_logits(model: dict, values: Any, *, feature_names: Sequence[str]) -> np.ndarray:
    """Validate portable model identity, normalize raw windows and return probabilities."""
    if model.get("format") != "ONNX" or model.get("pickleAllowed") is not False:
        raise MlModelRuntimeError("local_sequence_model_safe_format_required")
    contract = model.get("inputContract")
    if not isinstance(contract, dict):
        raise MlModelRuntimeError("local_sequence_input_contract_missing")
    try:
        content = base64.b64decode(str(model.get("contentBase64") or ""), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MlModelRuntimeError("local_sequence_model_content_invalid") from exc
    if not content or hashlib.sha256(content).hexdigest() != model.get("contentHash"):
        raise MlModelRuntimeError("local_sequence_model_content_hash_mismatch")
    return sequence_logits(content, normalize_sequence_windows(contract, values, feature_names=feature_names))


def sequence_probabilities(logits: Any) -> np.ndarray:
    logits = np.asarray(logits, dtype=np.float32)
    if not np.isfinite(logits).all():
        raise MlModelRuntimeError("local_sequence_score_non_finite")
    # Stable sigmoid; avoid overflow even for hostile finite model output.
    probabilities = np.empty_like(logits)
    positive = logits >= 0
    probabilities[positive] = 1 / (1 + np.exp(-logits[positive]))
    exp_values = np.exp(logits[~positive])
    probabilities[~positive] = exp_values / (1 + exp_values)
    return probabilities


def score_sequence_model(model: dict, values: Any, *, feature_names: Sequence[str]) -> np.ndarray:
    return sequence_probabilities(sequence_model_logits(model, values, feature_names=feature_names))


@lru_cache(maxsize=1)
def ml_kernel_identity() -> dict[str, str]:
    """Content identity, including transitive shared runtime sources.

    Checkout revisions alone cannot describe uncommitted mounted SDK changes.
    """
    from pathlib import Path
    root = Path(__file__).parents[1]
    digest = hashlib.sha256()
    paths = sorted(root.rglob("*.py"))
    for path in paths:
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return {"owner": "ati-shared-sdk", "contractVersion": "ml-kernel.v1", "sourceDigest": digest.hexdigest()}

# Freeze at import: changing a read-only source mount cannot relabel an old process.
_PROCESS_KERNEL_IDENTITY = ml_kernel_identity()
