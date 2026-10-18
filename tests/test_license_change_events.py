import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from ati_shared_sdk.common.license_state import LocalLicenseManager


def test_license_authority_and_change_hint_commit_in_one_transaction():
    operations = []
    class Pipeline:
        def set(self, *args, **kwargs): operations.append(('set', args, kwargs))
        def xadd(self, *args, **kwargs): operations.append(('xadd', args, kwargs))
        def execute(self): operations.append(('commit',))
    redis = Mock()
    redis.pipeline.return_value = Pipeline()
    manager = LocalLicenseManager(redis_client=redis)
    manager._write_state_unlocked({'install_secret': 'synthetic', 'runtime_lease': {}})
    redis.pipeline.assert_called_once_with(transaction=True)
    assert [row[0] for row in operations] == ['set', 'xadd', 'commit']
    assert operations[1][1][1]['topic'] == 'license.state'
    assert 'install_secret' not in json.dumps(operations[1])
    redis.set.assert_not_called()


@pytest.mark.asyncio
async def test_known_license_cache_keepalive_does_not_reread_authority(monkeypatch):
    from unittest.mock import AsyncMock
    manager = LocalLicenseManager(redis_client=Mock())
    load = Mock(side_effect=AssertionError('cache keepalive must not read'))
    monkeypatch.setattr(LocalLicenseManager, 'load_state', load)
    state = {'machine_fingerprint_hash': 'synthetic', 'allowed_services': ['risk'], 'runtime_lease': {
        'expires_at': '2026-10-19T12:00:00+00:00',
        'offline_hard_deadline_at': (datetime.now(timezone.utc)+timedelta(days=2)).isoformat()}}
    redis = Mock(set=AsyncMock())
    assert await manager.cache_runtime_state(redis, state=state)
    payload = json.loads(redis.set.call_args.args[1])
    assert payload['expires_at'] == state['runtime_lease']['expires_at']
    load.assert_not_called()
