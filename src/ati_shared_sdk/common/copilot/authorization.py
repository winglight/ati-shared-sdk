"""Current Cloud binding owns conversation data; product rights gate new work."""
import asyncio
import hashlib
import json
import os
from ati_shared_sdk.common.license_state import LocalLicenseManager
from ati_shared_sdk.common.product_grants import verify_local_product, ProductGrantError
from .contracts import canonical
from .contracts import CopilotError


class ProductAuthority:
    def __init__(self, state_reader=None):
        self.manager=None if state_reader else LocalLicenseManager.default()
        self.state_reader = state_reader or self._snapshot

    def _snapshot(self):
        self.manager.invalidate_state_cache()
        return self.manager.snapshot()

    async def authorize(self, username, *, write=False, products=('copilot',)):
        state = await asyncio.to_thread(self.state_reader)
        lease = state.get('runtime_lease') or {}
        identity = [state.get('install_id'),lease.get('tenant_id'),lease.get('user_id'),username]
        if not state.get('environment_id') or not all(isinstance(value,str) and value for value in identity):
            raise CopilotError('PRODUCT_CLOUD_BINDING_REQUIRED',403)
        reason, active = None, False
        try:
            keys = json.loads(os.environ.get('ATI_PRODUCT_GRANT_PUBLIC_KEYS','{}'))
            if not isinstance(keys,dict) or not keys:
                raise ProductGrantError('PRODUCT_GRANT_TRUST_UNCONFIGURED')
            for product in products:
                verify_local_product(state,public_keys=keys,product=product)
            active = True
        except (ProductGrantError,ValueError,TypeError) as error:
            reason = str(error) if isinstance(error,ProductGrantError) else 'PRODUCT_GRANT_TRUST_UNCONFIGURED'
        if write and not active:
            raise CopilotError(reason,503 if reason=='PRODUCT_GRANT_TRUST_UNCONFIGURED' else 403)
        binding=dict(installationId=state.get('install_id'),environmentId=state.get('environment_id'),
                     tenantId=lease.get('tenant_id'),userId=lease.get('user_id'),leaseId=lease.get('cloud_lease_id'),bindingGeneration=lease.get('binding_generation'))
        return dict(binding=binding,owner=hashlib.sha256(canonical(identity).encode()).hexdigest(),authorized=active,reasonCode=reason,
                    revision=hashlib.sha256(canonical(identity+[state.get('environment_id'),lease.get('cloud_lease_id'),lease.get('binding_generation')]).encode()).hexdigest())
