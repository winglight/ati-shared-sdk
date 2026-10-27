import os,subprocess,sys

def test_legacy_normalizer_is_same_function_and_aliases():
    from ati_shared_sdk.common.asset_class import normalize_asset_class, _ASSET_ALIASES
    from ati_shared_sdk.common.broker.asset_capability import normalize_asset_class as old, _ASSET_ALIASES as aliases
    assert old is normalize_asset_class and aliases is _ASSET_ALIASES
    for value in [None,'',' STOCK ','futures','IOPT','crypto','crypto_spot',17,{},'custom']:
        assert old(value)==normalize_asset_class(value)


def test_pure_normalizer_never_imports_broker_package():
    code='''
import sys,importlib.abc
class Deny(importlib.abc.MetaPathFinder):
 def find_spec(self,name,path=None,target=None):
  if name.startswith(('ati_shared_sdk.common.broker','algo_trader_broker_sdk')):raise ImportError(name)
sys.meta_path.insert(0,Deny())
from ati_shared_sdk.common.asset_class import normalize_asset_class
assert normalize_asset_class('crypto')=='CRYPTO_SPOT'
'''
    result=subprocess.run([sys.executable,'-c',code],env=os.environ.copy(),capture_output=True,text=True)
    assert result.returncode==0,result.stderr
