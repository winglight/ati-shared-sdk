"""Utilities for Strategy SPEC bundle release metadata signing."""

from __future__ import annotations

import hashlib
import hmac
import json

from ati_shared_sdk.common.schemas import StrategySpecReleaseMetadata, StrategySpecReleaseSignature

__all__ = [
    "SUPPORTED_BUNDLE_SIGNATURE_ALGORITHM",
    "build_release_signature_payload",
    "sign_release_metadata",
    "verify_release_metadata_signature",
]


SUPPORTED_BUNDLE_SIGNATURE_ALGORITHM = "HMAC-SHA256"


def build_release_signature_payload(metadata: StrategySpecReleaseMetadata) -> bytes:
    payload = metadata.model_dump(
        by_alias=True,
        mode="json",
        exclude={"signature"},
    )
    return json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sign_release_metadata(
    metadata: StrategySpecReleaseMetadata,
    *,
    key_id: str,
    secret: str,
    algorithm: str = SUPPORTED_BUNDLE_SIGNATURE_ALGORITHM,
) -> StrategySpecReleaseSignature:
    normalized_algorithm = str(algorithm or "").strip().upper()
    if normalized_algorithm != SUPPORTED_BUNDLE_SIGNATURE_ALGORITHM:
        raise ValueError(f"unsupported bundle signature algorithm: {algorithm}")
    digest = hmac.new(
        secret.encode("utf-8"),
        build_release_signature_payload(metadata),
        hashlib.sha256,
    ).hexdigest()
    return StrategySpecReleaseSignature(
        algorithm=SUPPORTED_BUNDLE_SIGNATURE_ALGORITHM,
        keyId=str(key_id or "").strip() or "studio-default",
        value=digest,
    )


def verify_release_metadata_signature(
    metadata: StrategySpecReleaseMetadata,
    *,
    secret: str,
) -> tuple[bool, str]:
    signature = metadata.signature
    if signature is None:
        return False, "bundle release signature is missing"
    if str(signature.algorithm or "").strip().upper() != SUPPORTED_BUNDLE_SIGNATURE_ALGORITHM:
        return False, f"unsupported bundle signature algorithm: {signature.algorithm}"
    expected = sign_release_metadata(
        metadata,
        key_id=signature.key_id,
        secret=secret,
        algorithm=signature.algorithm,
    )
    if not hmac.compare_digest(expected.value, signature.value):
        return False, "bundle release signature verification failed"
    return True, "ok"
