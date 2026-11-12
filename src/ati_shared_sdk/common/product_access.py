"""Current local optional-product authority, shared by native service boundaries."""
import json
import os
from threading import Lock
from .license_state import LocalLicenseManager
from .product_grants import ProductGrantError,verify_local_product


class ProductAccess:
    def __init__(self,state_reader=None,keys_reader=None):
        self._manager=None
        self._lock=Lock()
        self.state_reader=state_reader or self._snapshot
        self.keys_reader=keys_reader or (lambda:json.loads(os.environ.get('ATI_PRODUCT_GRANT_PUBLIC_KEYS','{}')))

    def _snapshot(self):
        with self._lock:
            if self._manager is None:
                self._manager=LocalLicenseManager.default()
            self._manager.invalidate_state_cache()
            return self._manager.snapshot()

    def require(self,product):
        try:
            keys=self.keys_reader()
            if not isinstance(keys,dict) or not keys:
                raise ProductGrantError('PRODUCT_GRANT_TRUST_UNCONFIGURED')
            return verify_local_product(self.state_reader(),public_keys=keys,product=product)
        except ProductGrantError:
            raise
        except Exception:
            raise ProductGrantError('PRODUCT_AUTHORITY_UNAVAILABLE') from None

    def allowed(self,product):
        try:
            self.require(product)
            return True
        except ProductGrantError:
            return False
