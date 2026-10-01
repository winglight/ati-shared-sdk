import base64
import copy
import json
import sqlite3
from dataclasses import replace

import pytest
from ati_shared_sdk.llm.credentials import ProviderCredentialCodec, ProviderCredentialError
from ati_shared_sdk.llm.provider_migration import upgrade_payload, restore_payload
from ati_shared_sdk.llm.service import LlmProviderConfigRepository, LlmProviderConfigStore


KEYS = {'old': base64.b64encode(b'a'*32).decode(), 'new': base64.b64encode(b'b'*32).decode()}
DOCUMENT = {'providers':[{'providerId':'one','provider':'openai','url':'https://provider.test/v1', 'token':'private-provider-token'}],
    'activeProviderId':'one', 'customExtension':{'keep': True}}


def test_authenticated_encryption_randomized_bound_to_provider_and_configuration():
    codec = ProviderCredentialCodec(KEYS, 'old')
    encrypted = codec.encode(DOCUMENT, config_key='config')
    assert 'private-provider-token' not in json.dumps(encrypted)
    assert 'token' not in encrypted['providers'][0]
    assert codec.decode(encrypted, config_key='config')['providers'][0]['token'] == 'private-provider-token'
    assert codec.encode(DOCUMENT, config_key='config') != encrypted
    with pytest.raises(ProviderCredentialError, match='DECRYPT_FAILED'):
        codec.decode(encrypted, config_key='another-config')
    forged = copy.deepcopy(encrypted)
    forged['providers'][0]['providerId'] = 'another-provider'
    with pytest.raises(ProviderCredentialError, match='DECRYPT_FAILED'):
        codec.decode(forged, config_key='config')
    forged = copy.deepcopy(encrypted)
    forged['providers'][0]['credential']['ciphertext'] = base64.b64encode(b'bad').decode()
    with pytest.raises(ProviderCredentialError, match='DECRYPT_FAILED') as error:
        codec.decode(forged, config_key='config')
    assert 'private-provider-token' not in str(error.value)


def test_missing_key_fails_closed_and_rotation_retains_old_read_key():
    codec = ProviderCredentialCodec({}, None)
    assert codec.decode(DOCUMENT, config_key='config') == DOCUMENT
    with pytest.raises(ProviderCredentialError, match='KEY_REQUIRED'):
        codec.encode(DOCUMENT, config_key='config')
    old = ProviderCredentialCodec(KEYS, 'old').encode(DOCUMENT, config_key='config')
    rotated = ProviderCredentialCodec(KEYS, 'new').encode(old, config_key='config')
    assert rotated['providers'][0]['credential']['keyId'] == 'new'
    assert ProviderCredentialCodec({'new':KEYS['new']}, 'new').decode(rotated, config_key='config')['providers'][0]['token'] == 'private-provider-token'
    with pytest.raises(ProviderCredentialError, match='DECRYPT_FAILED'):
        ProviderCredentialCodec({'new':KEYS['new']}, 'new').decode(old, config_key='config')


def test_upgrade_preserves_behavior_custom_fields_and_restore_refuses_policy_changes():
    migrated = upgrade_payload(DOCUMENT)
    assert migrated['providers'][0]['level'] == 'L2' and migrated['providers'][0]['stream'] is True
    assert not migrated['aiPolicy']['routingEnabled'] and not migrated['aiPolicy']['freeMembersL1Only']
    assert migrated['customExtension'] == DOCUMENT['customExtension']
    assert restore_payload(migrated, {**migrated,'registryVersion':4})['registryVersion'] == 4
    changed = copy.deepcopy(migrated)
    changed['aiPolicy']['version'] += 1
    with pytest.raises(ValueError, match='POLICY_CHANGED'):
        restore_payload(migrated, changed)


@pytest.mark.asyncio
async def test_database_upgrade_rotation_restore_and_cas_preserve_encryption(tmp_path):
    db = sqlite3.connect(':memory:')
    db.execute("CREATE TABLE config(config_key TEXT PRIMARY KEY, config_value TEXT, description TEXT, updated_at TEXT DEFAULT 'now')")
    class Repository(LlmProviderConfigRepository):
        def __init__(self, codec): self._credential_codec = codec
        async def execute(self, query, params): return db.execute(query, params)
        async def fetch_one(self, query, params):
            cursor = db.execute(query, params)
            row = cursor.fetchone()
            return dict(zip([c[0] for c in cursor.description], row)) if row else None
    repository = Repository(ProviderCredentialCodec(KEYS, 'old'))
    await repository.create_if_missing(upgrade_payload(DOCUMENT))
    stored = db.execute('SELECT config_value FROM config').fetchone()[0]
    assert 'private-provider-token' not in stored
    backup = json.loads(stored)
    store = LlmProviderConfigStore(tmp_path/'unused', repository=repository)
    await store.initialize()
    await store.save_provider(replace(store.get_config(), name='edited'))
    assert store.get_config().token == 'private-provider-token'
    repository._credential_codec = ProviderCredentialCodec(KEYS, 'new')
    current = (await repository.load())[0]
    await repository.save_registry(upgrade_payload(current), expected_version=1, expected_policy_version=1)
    assert json.loads(db.execute('SELECT config_value FROM config').fetchone()[0])['providers'][0]['credential']['keyId'] == 'new'
    restored = restore_payload(repository.decode_storage(backup), (await repository.load())[0])
    await repository.save_registry(restored, expected_version=2, expected_policy_version=1)
    assert (await repository.load())[0]['registryVersion'] == 3
    assert 'private-provider-token' not in db.execute('SELECT config_value FROM config').fetchone()[0]
    with pytest.raises(ValueError, match='VERSION_CONFLICT'):
        await repository.save_registry(restored, expected_version=2, expected_policy_version=1)
    repository._credential_codec = None
    with pytest.raises(ProviderCredentialError, match='KEY_REQUIRED'):
        await repository.load()
    db.close()
