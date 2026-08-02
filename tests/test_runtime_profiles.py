from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.execution_templates import FEE_PROFILE_IBKR_DEFAULT
from ati_shared_sdk.common.runtime_profiles import (
    RuntimeModelProfileSnapshotV1,
    build_runtime_model_profile_snapshot,
    required_runtime_model_profile_refs,
    snapshot_fee_profile,
)


def test_existing_fee_profile_becomes_canonical_versioned_snapshot() -> None:
    snapshot = snapshot_fee_profile(FEE_PROFILE_IBKR_DEFAULT)

    assert snapshot.kind == "fee"
    assert snapshot.profile_id == "fee_profile.ibkr_default.v1"
    assert len(snapshot.content_hash) == 64
    assert snapshot.source_content_hash == FEE_PROFILE_IBKR_DEFAULT.profile_hash.removeprefix("sha256:")
    assert snapshot.to_ref().content_hash == snapshot.content_hash


def test_runtime_profile_snapshot_converts_float_and_decimal_without_binary_drift() -> None:
    snapshot = build_runtime_model_profile_snapshot(
        kind="cost",
        profile_id="cost:test:v1",
        version="1",
        config={"slippageTicks": 0.25, "impactRate": Decimal("0.0100")},
    )

    assert snapshot.config == {"impactRate": "0.01", "slippageTicks": "0.25"}

    payload = snapshot.model_dump(by_alias=True, mode="json")
    payload["contentHash"] = "a" * 64
    with pytest.raises(ValidationError, match="does not match"):
        RuntimeModelProfileSnapshotV1.model_validate(payload)


def test_required_profile_refs_fail_closed_without_every_model_kind() -> None:
    snapshots = [
        build_runtime_model_profile_snapshot(
            kind=kind,
            profile_id=f"{kind}:test:v1",
            version="1",
            config={"model": kind},
        )
        for kind in ("fee", "cost", "fill", "execution")
    ]
    refs = required_runtime_model_profile_refs(snapshots)
    assert [item.kind for item in refs] == ["cost", "execution", "fee", "fill"]

    with pytest.raises(ValueError, match="fill"):
        required_runtime_model_profile_refs(snapshots[:-2] + snapshots[-1:])

