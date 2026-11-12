from copy import deepcopy
import pytest
from ati_shared_sdk.common.options.connection_recovery import OptionConnectionRecovery
from ati_shared_sdk.common.options.models import ExecutionTarget

@pytest.mark.parametrize('broker',['ALPACA','IBKR'])
def test_same_paper_scope_keeps_original_identity_and_requires_newer_connection(broker):
    old=ExecutionTarget(broker=broker,environment='PAPER',account_id='synthetic',profile_id='synthetic',expected_generation=1)
    original=old.model_dump(mode='json')
    recovery=OptionConnectionRecovery(original=old,current=old.model_copy(update={'expected_generation':2}))
    assert recovery.original.model_dump(mode='json')==original
    for change in [dict(account_id='other'),dict(profile_id='other'),dict(environment='LIVE'),dict(expected_generation=1),dict(broker='OTHER')]:
        with pytest.raises(ValueError,match='RECOVERY_CONTEXT_INVALID'):
            OptionConnectionRecovery(original=old,current=old.model_copy(update={'expected_generation':2,**change}))
