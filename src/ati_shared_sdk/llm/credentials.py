"""Authenticated encryption for persisted Provider tokens; keys stay in process env."""
from __future__ import annotations

import base64
import copy
import json
import os
import re
from typing import Any, Mapping

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class ProviderCredentialError(ValueError):
    """Safe error without credential, ciphertext, or key material."""


class ProviderCredentialCodec:
    def __init__(self, keys: Mapping[str, str], active_key_id: str | None) -> None:
        self._keys: dict[str, bytes] = {}
        try:
            for key_id, encoded in keys.items():
                if not isinstance(key_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', key_id):
                    raise ValueError()
                key = base64.b64decode(encoded, validate=True)
                if len(key) != 32:
                    raise ValueError()
                self._keys[key_id] = key
            if active_key_id is not None and active_key_id not in self._keys:
                raise ValueError()
        except Exception:
            raise ProviderCredentialError('AI_CREDENTIAL_KEY_CONFIG_INVALID') from None
        self.active_key_id = active_key_id

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ProviderCredentialCodec:
        try:
            keys = json.loads(env.get('AI_PROVIDER_CREDENTIAL_KEYS') or '{}')
            if not isinstance(keys, dict):
                raise ValueError()
        except Exception:
            raise ProviderCredentialError('AI_CREDENTIAL_KEY_CONFIG_INVALID') from None
        return cls(keys, env.get('AI_PROVIDER_CREDENTIAL_ACTIVE_KEY') or None)

    @staticmethod
    def _aad(config_key: str, provider_id: str) -> bytes:
        return json.dumps(['ati.llm.credentials', 1, config_key, provider_id], separators=(',', ':')).encode()

    def encode(self, payload: Mapping[str, Any], *, config_key: str) -> dict[str, Any]:
        document = self.decode(payload, config_key=config_key)
        document['credentialStorageVersion'] = 1
        for provider in document.get('providers', []):
            token = str(provider.pop('token', '') or '')
            provider.pop('credential', None)
            if not token:
                continue
            if not self.active_key_id:
                raise ProviderCredentialError('AI_CREDENTIAL_KEY_REQUIRED')
            provider_id = str(provider.get('providerId') or '')
            if not provider_id:
                raise ProviderCredentialError('AI_CREDENTIAL_PROVIDER_ID_REQUIRED')
            nonce = os.urandom(12)
            encrypted = AESGCM(self._keys[self.active_key_id]).encrypt(nonce, token.encode(), self._aad(config_key, provider_id))
            provider['credential'] = {'version': 1, 'keyId': self.active_key_id,
                'nonce': base64.b64encode(nonce).decode(), 'ciphertext': base64.b64encode(encrypted).decode()}
        return document

    def decode(self, payload: Mapping[str, Any], *, config_key: str) -> dict[str, Any]:
        document = copy.deepcopy(dict(payload))
        storage_version = document.get('credentialStorageVersion', 1)
        if type(storage_version) is not int or storage_version != 1:
            raise ProviderCredentialError('AI_CREDENTIAL_STORAGE_VERSION_UNSUPPORTED')
        for provider in document.get('providers', []):
            envelope = provider.pop('credential', None)
            if envelope is None:
                continue  # Legacy plaintext is readable until the explicit upgrade.
            try:
                if not isinstance(envelope, Mapping) or type(envelope.get('version')) is not int or envelope.get('version') != 1 or provider.get('token'):
                    raise ValueError()
                key = self._keys[envelope['keyId']]
                nonce = base64.b64decode(envelope['nonce'], validate=True)
                encrypted = base64.b64decode(envelope['ciphertext'], validate=True)
                if len(nonce) != 12:
                    raise ValueError()
                provider['token'] = AESGCM(key).decrypt(nonce, encrypted,
                    self._aad(config_key, str(provider.get('providerId') or ''))).decode()
            except Exception:
                raise ProviderCredentialError('AI_CREDENTIAL_DECRYPT_FAILED') from None
        return document
