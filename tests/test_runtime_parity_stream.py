from collections.abc import Sequence

import pytest
from ati_shared_sdk.common.runtime_parity import (
    REQUIRED_PARITY_LAYERS,
    build_runtime_parity_artifact,
    canonicalize_runtime_parity_value,
)
from ati_shared_sdk.common.runtime_parity_stream import StreamedRuntimeParityPayload
from ati_shared_sdk.common.schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    compute_runtime_contract_hash,
)
from test_runtime_parity import _layer_payloads, _plan_and_manifest


class GeneratedRows(Sequence):
    def __len__(self):
        return 1000

    def __getitem__(self, index):
        if not isinstance(index, int):
            raise AssertionError("No full slices")
        if index >= len(self):
            raise IndexError(index)
        return {"index": index, "value": index / 10}


def test_generated_sequence_hash_matches_materialized_canonical_hash():
    values = GeneratedRows()
    streamed = StreamedRuntimeParityPayload(values)
    assert streamed.item_count == len(values)
    assert streamed.content_hash == compute_runtime_contract_hash(
        canonicalize_runtime_parity_value(list(values))
    )


def test_real_artifact_builder_preserves_all_layer_hashes_and_artifact_hash():
    plan, manifest = _plan_and_manifest()
    payloads = _layer_payloads()
    args = dict(
        artifact_id="stream-test",
        run_manifest=manifest,
        effective_plan=plan,
        runner_environment="simulation",
        evidence_levels={k: "native_trace" for k in REQUIRED_PARITY_LAYERS},
        captured_at="2026-08-02T00:00:00Z",
    )
    old = build_runtime_parity_artifact(layer_payloads=payloads, **args)
    new = build_runtime_parity_artifact(
        layer_payloads={
            k: StreamedRuntimeParityPayload(v) for k, v in payloads.items()
        },
        **args,
    )
    assert new.model_dump() == old.model_dump()
    assert new.artifact_hash == new.compute_artifact_hash()
    args["evidence_levels"]["features"] = "missing"
    with pytest.raises(UnifiedRuntimeContractError, match="missing layer"):
        build_runtime_parity_artifact(
            layer_payloads={
                k: StreamedRuntimeParityPayload(v) for k, v in payloads.items()
            },
            **args,
        )


@pytest.mark.parametrize("value", [float("nan"), object(), b"not-a-canonical-value"])
def test_no_unvalidated_json_or_nonfinite_hash_claim(value):
    with pytest.raises(UnifiedRuntimeContractError):
        StreamedRuntimeParityPayload(value)
