"""Shared JSON storage encryption helpers for workflow-derived payloads."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

WORKFLOW_ENCRYPTION_DEFAULT_POLICY_ID = "wfenc-default-v1"
WORKFLOW_DECRYPT_CONFIRM_TEXT = "DECRYPT_WORKFLOWS_TO_PLAINTEXT"


class WorkflowEncryptionUnavailable(RuntimeError):
    """Raised when encryption settings require a codec/key that is not configured."""


@dataclass(frozen=True)
class WorkflowEncryptionSettings:
    enabled: bool = False
    active_policy_id: str = WORKFLOW_ENCRYPTION_DEFAULT_POLICY_ID
    mode: str = "encrypt_on_save"
    updated_at: str | None = None
    updated_by: str | None = None


@dataclass(frozen=True)
class JsonStoragePayload:
    storage_mode: str
    payload_json: str | None
    encryption_policy_id: str | None = None
    encrypted_ref: str | None = None
    ciphertext_hash: str | None = None
    plaintext_hash: str | None = None


class WorkflowEncryptionSettingsProvider(Protocol):
    async def current(self) -> WorkflowEncryptionSettings:
        ...


class JsonStorageCodec(Protocol):
    async def encode_json_for_storage(
        self,
        payload: Mapping[str, Any],
        *,
        settings: WorkflowEncryptionSettings,
        context_id: str,
        ref_kind: str,
    ) -> JsonStoragePayload:
        ...

    async def decode_json_for_internal_use(
        self,
        row: Mapping[str, Any],
        *,
        payload_field: str,
        context_id_field: str | None = None,
    ) -> dict[str, Any]:
        ...


class StaticWorkflowEncryptionSettingsProvider:
    def __init__(self, settings: WorkflowEncryptionSettings | None = None) -> None:
        self._settings = settings or WorkflowEncryptionSettings()

    async def current(self) -> WorkflowEncryptionSettings:
        return self._settings


class CloudPlatformWorkflowEncryptionProvider:
    def __init__(
        self,
        *,
        platform_base_url: str,
        service_secret: str | None,
    ) -> None:
        self._platform_base_url = platform_base_url.rstrip("/")
        self._service_secret = service_secret
        self._cached_settings: WorkflowEncryptionSettings | None = None
        self._cached_key: bytes | None = None

    async def current(self) -> WorkflowEncryptionSettings:
        await self._ensure_loaded()
        return self._cached_settings or WorkflowEncryptionSettings()

    async def codec(self) -> JsonStorageCodec:
        await self._ensure_loaded()
        if self._cached_key is None:
            return UnconfiguredJsonStorageCodec()
        return InlineAesGcmJsonStorageCodec(master_key=self._cached_key)

    async def _ensure_loaded(self) -> None:
        headers = {}
        if self._service_secret:
            headers["X-Cloud-Service-Secret"] = self._service_secret
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{self._platform_base_url}/internal/security/workflow-encryption/storage-key",
                headers=headers,
            )
        response.raise_for_status()
        payload = response.json()
        settings_payload = payload.get("settings") if isinstance(payload, dict) else {}
        if not isinstance(settings_payload, dict):
            settings_payload = {}
        self._cached_settings = WorkflowEncryptionSettings(
            enabled=bool(settings_payload.get("enabled")),
            active_policy_id=str(settings_payload.get("activePolicyId") or WORKFLOW_ENCRYPTION_DEFAULT_POLICY_ID),
            mode=str(settings_payload.get("mode") or "encrypt_on_save"),
            updated_at=settings_payload.get("updatedAt"),
            updated_by=settings_payload.get("updatedBy"),
        )
        key = payload.get("storageKey") if isinstance(payload, dict) else None
        if isinstance(key, str) and key:
            self._cached_key = base64.b64decode(key)


class CloudPlatformJsonStorageCodec:
    def __init__(self, provider: CloudPlatformWorkflowEncryptionProvider) -> None:
        self._provider = provider

    async def encode_json_for_storage(
        self,
        payload: Mapping[str, Any],
        *,
        settings: WorkflowEncryptionSettings,
        context_id: str,
        ref_kind: str,
    ) -> JsonStoragePayload:
        codec = await self._provider.codec()
        return await codec.encode_json_for_storage(
            payload,
            settings=settings,
            context_id=context_id,
            ref_kind=ref_kind,
        )

    async def decode_json_for_internal_use(
        self,
        row: Mapping[str, Any],
        *,
        payload_field: str,
        context_id_field: str | None = None,
    ) -> dict[str, Any]:
        codec = await self._provider.codec()
        return await codec.decode_json_for_internal_use(
            row,
            payload_field=payload_field,
            context_id_field=context_id_field,
        )


class UnconfiguredJsonStorageCodec:
    async def encode_json_for_storage(
        self,
        payload: Mapping[str, Any],
        *,
        settings: WorkflowEncryptionSettings,
        context_id: str,
        ref_kind: str,
    ) -> JsonStoragePayload:
        if settings.enabled:
            raise WorkflowEncryptionUnavailable("workflow encryption codec is not configured")
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return JsonStoragePayload(
            storage_mode="plaintext",
            payload_json=payload_json,
            plaintext_hash=_sha256_text(payload_json),
        )

    async def decode_json_for_internal_use(
        self,
        row: Mapping[str, Any],
        *,
        payload_field: str,
        context_id_field: str | None = None,
    ) -> dict[str, Any]:
        storage_mode = str(row.get("bundle_storage_mode") or row.get("storage_mode") or "plaintext").strip().lower()
        if storage_mode == "encrypted":
            raise WorkflowEncryptionUnavailable("workflow encryption codec is not configured")
        return _json_object(row.get(payload_field))


class InlineAesGcmJsonStorageCodec:
    def __init__(self, *, master_key: bytes) -> None:
        if len(master_key) < 32:
            raise ValueError("workflow encryption master key must be at least 32 bytes")
        self._master_key = master_key

    async def encode_json_for_storage(
        self,
        payload: Mapping[str, Any],
        *,
        settings: WorkflowEncryptionSettings,
        context_id: str,
        ref_kind: str,
    ) -> JsonStoragePayload:
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if not settings.enabled:
            return JsonStoragePayload(
                storage_mode="plaintext",
                payload_json=payload_json,
                plaintext_hash=_sha256_text(payload_json),
            )
        policy_id = settings.active_policy_id or WORKFLOW_ENCRYPTION_DEFAULT_POLICY_ID
        key = self._derive_key(policy_id=policy_id, context_id=context_id)
        nonce = os.urandom(12)
        aad_payload = {
            "schemaVersion": "wfenc.inline.v1",
            "policyId": policy_id,
            "contextId": context_id,
            "refKind": ref_kind,
            "storageMode": "encrypted",
        }
        aad = _canonical_json(aad_payload).encode("utf-8")
        ciphertext = AESGCM(key).encrypt(nonce, payload_json.encode("utf-8"), aad)
        ciphertext_hash = _sha256_bytes(ciphertext)
        envelope = {
            **aad_payload,
            "nonce": _b64(nonce),
            "ciphertext": _b64(ciphertext),
            "aad": aad_payload,
        }
        encrypted_ref = f"wfenc://inline/{ref_kind}/{context_id}/{ciphertext_hash.removeprefix('sha256:')}"
        return JsonStoragePayload(
            storage_mode="encrypted",
            payload_json=json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
            encryption_policy_id=policy_id,
            encrypted_ref=encrypted_ref,
            ciphertext_hash=ciphertext_hash,
            plaintext_hash=_sha256_text(payload_json),
        )

    async def decode_json_for_internal_use(
        self,
        row: Mapping[str, Any],
        *,
        payload_field: str,
        context_id_field: str | None = None,
    ) -> dict[str, Any]:
        storage_mode = str(row.get("bundle_storage_mode") or row.get("storage_mode") or "plaintext").strip().lower()
        raw_json = str(row.get(payload_field) or "{}")
        if storage_mode != "encrypted":
            return _json_object(raw_json)
        envelope = json.loads(raw_json)
        context_id = str(
            envelope.get("contextId")
            or (row.get(context_id_field) if context_id_field else "")
            or ""
        )
        policy_id = str(envelope.get("policyId") or row.get("bundle_encryption_policy_id") or WORKFLOW_ENCRYPTION_DEFAULT_POLICY_ID)
        key = self._derive_key(policy_id=policy_id, context_id=context_id)
        aad_payload = envelope.get("aad") if isinstance(envelope.get("aad"), dict) else {
            "schemaVersion": "wfenc.inline.v1",
            "policyId": policy_id,
            "contextId": context_id,
            "refKind": str(envelope.get("refKind") or "payload"),
            "storageMode": "encrypted",
        }
        plaintext = AESGCM(key).decrypt(
            base64.b64decode(str(envelope["nonce"])),
            base64.b64decode(str(envelope["ciphertext"])),
            _canonical_json(aad_payload).encode("utf-8"),
        )
        return _json_object(plaintext.decode("utf-8"))

    def _derive_key(self, *, policy_id: str, context_id: str) -> bytes:
        return HKDF(
            algorithm=SHA256(),
            length=32,
            salt=hashlib.sha256(f"{policy_id}:{context_id}".encode("utf-8")).digest(),
            info=b"wfenc:v1:workflow-storage",
        ).derive(self._master_key)


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if value in (None, ""):
        return {}
    payload = json.loads(value if isinstance(value, str) else str(value))
    if not isinstance(payload, dict):
        raise ValueError("encrypted storage payload must decode to a JSON object")
    return payload


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _b64(payload: bytes) -> str:
    return base64.b64encode(payload).decode("ascii")


def _sha256_text(payload: str) -> str:
    return f"sha256:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def _sha256_bytes(payload: bytes) -> str:
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"
