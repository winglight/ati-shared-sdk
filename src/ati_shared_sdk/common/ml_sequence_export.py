"""Safe ONNX engineering export from native frozen sequence weights."""
from __future__ import annotations
import base64,hashlib
import numpy as np
from .ml_sequence_training import build_sequence_model
from .ml_signal import select_signal

def export_sequence_smoke(model, dataset, contract, *, normalization):
    """Engineering-only ONNX verification before opening confirmation data."""
    import tempfile
    from pathlib import Path
    try:
        import torch
        from torch import nn
        import onnx
        import onnxruntime
    except ImportError as exc:
        raise ValueError("ml_sequence_export_smoke_dependency_missing") from exc
    reference = build_sequence_model(nn, model["family"], len(dataset["featureNames"])).cpu()
    reference.load_state_dict({name: torch.tensor(value, dtype=reference.state_dict()[name].dtype)
        for name, value in model["modelState"].items()}, strict=True)
    reference.eval()
    shape = (8, dataset["sequenceLength"], len(dataset["featureNames"]))
    sample = torch.from_numpy(np.linspace(-2, 2, num=int(np.prod(shape)), dtype=np.float32).reshape(shape))
    with tempfile.TemporaryDirectory(prefix="ml-output-smoke-") as directory:
        path = Path(directory)/"model.onnx"
        torch.onnx.export(reference, sample, path, export_params=True, opset_version=17,
            input_names=["sequence"], output_names=["score"],
            dynamic_axes={"sequence": {0: "batch"}, "score": {0: "batch"}}, dynamo=False)
        onnx.checker.check_model(onnx.load(str(path)), full_check=True)
        target = onnxruntime.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        from ati_shared_sdk.common.ml_sequence_runtime import sequence_logits
        observed = sequence_logits(path.read_bytes(), sample.numpy())
        with torch.no_grad():
            expected = reference(sample).numpy().reshape(-1)
        maximum = float(np.max(np.abs(expected-observed)))
        exact = all(select_signal(contract, float(left))[:2] == select_signal(contract, float(right))[:2]
            and (select_signal(contract, float(left))[2].action if select_signal(contract, float(left))[2] else None)
                == (select_signal(contract, float(right))[2].action if select_signal(contract, float(right))[2] else None)
            for left, right in zip(expected, observed, strict=True))
        if not np.isfinite(observed).all() or maximum > 1e-5 or not exact:
            raise ValueError("ml_sequence_export_smoke_parity_failed")
        return {"evidencePurpose": "ENGINEERING_FIXTURE", "sampleCount": 8,
            "onnxCheckerPassed": True, "cpuRuntimeLoadPassed": True,
            "maximumLogitError": maximum, "actionStateExactMatch": exact,
            "modelContentHash": hashlib.sha256(path.read_bytes()).hexdigest(), "gatePassed": True,
            "researchModel": {"format":"ONNX", "pickleAllowed":False,
                "contentBase64":base64.b64encode(path.read_bytes()).decode("ascii"),
                "contentHash":hashlib.sha256(path.read_bytes()).hexdigest(),
                "inferenceFixture":{"purpose":"ISOLATED_ENGINEERING_ONLY",
                    "normalizedInputs":sample.numpy().tolist(),
                    "expectedLogits":expected.tolist(),"maximumAbsoluteError":1e-5},
                "inputContract":{"featureNames":list(dataset["featureNames"]),
                    "sequenceLength":dataset["sequenceLength"],"tensorLayout":"BATCH_TIME_FEATURE",
                    "normalization":normalization}}}
