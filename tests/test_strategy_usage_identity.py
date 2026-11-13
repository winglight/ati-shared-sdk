import hashlib
import json
from ati_shared_sdk.common.schemas.strategy_spec import StrategySpecDocument, canonical_strategy_spec_payload, compute_strategy_spec_hash


def test_optional_usage_preserves_existing_signed_spec_identity():
    spec = StrategySpecDocument.model_validate({"metadata": {"workflowId": "existing", "name": "Existing"}})
    payload = json.loads(canonical_strategy_spec_payload(spec))
    assert "usage" not in payload["metadata"]
    legacy = spec.model_dump(by_alias=True, exclude_none=True, mode="json")
    legacy.pop("specHash", None)
    legacy["metadata"].pop("usage", None)
    digest = hashlib.sha256(json.dumps(legacy, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert compute_strategy_spec_hash(spec) == digest


def test_usage_is_part_of_frozen_identity_and_survives_roundtrip():
    spec = StrategySpecDocument.model_validate({"metadata": {"workflowId": "new", "name": "New", "usage": "SCREENER"}})
    clone = StrategySpecDocument.model_validate(spec.model_dump(by_alias=True, mode="json"))
    assert clone.metadata.usage == "SCREENER"
    assert compute_strategy_spec_hash(clone) == compute_strategy_spec_hash(spec)
    clone.metadata.usage = "GENERAL"
    assert compute_strategy_spec_hash(clone) != compute_strategy_spec_hash(spec)
