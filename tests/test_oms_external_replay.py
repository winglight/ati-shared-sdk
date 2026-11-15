
from copy import deepcopy

import pytest

from ati_shared_sdk.common.schemas import (
    OrderIntentV2,
    RuntimeMarkObservationV1,
    UnifiedRuntimeContractError,
    compute_runtime_contract_hash,
)
from ati_shared_sdk.common.single_asset_oms import (
    SingleAssetOmsEventV1,
    SingleAssetPortfolioStateV1,
    apply_single_asset_oms_event,
    create_single_asset_portfolio_state,
    project_single_asset_portfolio_dtos,
    project_single_asset_oms_pnl_parity,
    project_single_asset_oms_parity_state,
    register_order_intent_v2,
    replay_single_asset_oms_lifecycle,
)

HASH_A = "a" * 64


def _state():
    return create_single_asset_portfolio_state(
        state_id="state:single:001",
        run_id="run:001",
        deployment_id="deployment:paper:001",
        position_group_id="position-group:paper:mnq",
        instrument_id="future:MNQ:202609:CME",
        execution_target_id="execution-target:paper:001",
        event_time="2026-08-02T00:00:00Z",
    )


def _intent(
    *,
    suffix: str,
    side: str,
    quantity: str,
    reduce_only: bool = False,
    available_at: str = "2026-08-02T00:00:01Z",
) -> OrderIntentV2:
    return OrderIntentV2.model_validate(
        {
            "schemaVersion": "order-intent.v2",
            "intentId": f"order-intent:{suffix}",
            "commandId": f"command:{suffix}",
            "clientOrderId": f"client-order:{suffix}",
            "strategyIntentId": f"strategy-intent:{suffix}",
            "positionGroupId": "position-group:paper:mnq",
            "instrumentId": "future:MNQ:202609:CME",
            "executionTargetId": "execution-target:paper:001",
            "side": side,
            "quantityDecimal": quantity,
            "orderType": "MARKET",
            "timeInForce": "DAY",
            "reduceOnly": reduce_only,
            "riskDecisionId": f"risk-decision:{suffix}",
            "riskReservationId": f"risk-reservation:{suffix}",
            "executionPolicyId": "execution-policy:paper:001",
            "effectiveRuntimePlanHash": HASH_A,
            "eventTime": available_at,
            "availableAt": available_at,
        }
    )


def _event(
    *,
    suffix: str,
    order_suffix: str,
    event_type: str,
    available_at: str,
    quantity: str | None = None,
    price: str | None = None,
    fee: str = "0",
    price_multiplier: str = "1",
) -> SingleAssetOmsEventV1:
    payload = {
        "schemaVersion": "single-asset-oms-event.v1",
        "eventId": f"event:{suffix}",
        "eventType": event_type,
        "commandId": f"command:{order_suffix}",
        "clientOrderId": f"client-order:{order_suffix}",
        "instrumentId": "future:MNQ:202609:CME",
        "executionTargetId": "execution-target:paper:001",
        "eventTime": available_at,
        "availableAt": available_at,
    }
    if event_type == "FILL":
        payload.update(
            {
                "fillId": f"fill:{suffix}",
                "fillQuantityDecimal": quantity,
                "fillPriceDecimal": price,
                "feeDecimal": fee,
                "priceMultiplierDecimal": price_multiplier,
            }
        )
    return SingleAssetOmsEventV1.model_validate(payload)



from copy import deepcopy
import asyncio
import pytest
import ati_shared_sdk.common.single_asset_oms as oms
from ati_shared_sdk.common.oms_replay_order import ordered_oms_operations



def old_replay():
 def original(state, *, intents, events):
  operations=[(item.available_at, kind, index, item) for kind, rows in enumerate((intents,events)) for index,item in enumerate(rows)]
  for _,kind,_,item in sorted(operations,key=lambda x:(oms.parse_utc_datetime(x[0]),x[1],x[2])):
   state=oms.register_order_intent_v2(state,item) if kind==0 else oms.apply_single_asset_oms_event(state,item)
  return state
 return original


def test_exact_lifecycle_state_and_input_immutability():
 intents=[_intent(suffix='b',side='SELL',quantity='1',reduce_only=True,available_at='2026-08-02T00:00:03Z'),_intent(suffix='a',side='BUY',quantity='1')]
 events=[_event(suffix='b-fill',order_suffix='b',event_type='FILL',available_at='2026-08-02T00:00:04Z',quantity='1',price='101'),_event(suffix='a-accept',order_suffix='a',event_type='ORDER_ACCEPTED',available_at='2026-08-02T00:00:01Z'),_event(suffix='a-fill',order_suffix='a',event_type='FILL',available_at='2026-08-02T00:00:02Z',quantity='1',price='100'),_event(suffix='b-accept',order_suffix='b',event_type='ORDER_ACCEPTED',available_at='2026-08-02T00:00:03Z')]
 original=deepcopy((intents,events));state=_state();before=state.model_dump()
 expected=old_replay()(state,intents=intents,events=events)
 actual=oms.replay_single_asset_oms_lifecycle(state,intents=iter(intents),events=iter(events))
 assert actual.model_dump()==expected.model_dump()
 assert (intents,events)==original and state.model_dump()==before


def test_exact_utc_order_ties_and_microseconds():
 times=['2026-08-02T01:00:01+01:00','2026-08-02T00:00:00.999999Z','1960-01-01T00:00:00Z']
 intents=[_intent(suffix=str(i),side='BUY',quantity='1',available_at=t) for i,t in enumerate(times)]
 events=[_event(suffix=str(i),order_suffix=str(i),event_type='ORDER_ACCEPTED',available_at=t) for i,t in enumerate(times)]
 with ordered_oms_operations(intents,events,parse_timestamp=oms.parse_utc_datetime) as out:
  assert [(k,x.client_order_id) for k,x in out]==[(k,'client-order:'+str(i)) for k,i in [(0,2),(1,2),(0,1),(1,1),(0,0),(1,0)]]


def test_cancelled_producer_cleans_temp_directory(monkeypatch,tmp_path):
 import ati_shared_sdk.common.oms_replay_order as module
 from tempfile import TemporaryDirectory
 monkeypatch.setattr(module,'_event_temp_root',lambda:str(tmp_path))
 def cancelled():
  yield _event(suffix='a',order_suffix='a',event_type='ORDER_ACCEPTED',available_at='2026-01-01T00:00:00Z')
  raise asyncio.CancelledError()
 with pytest.raises(asyncio.CancelledError):
  with ordered_oms_operations([],cancelled(),parse_timestamp=oms.parse_utc_datetime):pass
 assert list(tmp_path.iterdir())==[]

@pytest.mark.parametrize('kind',[0,1])
def test_wrong_type_rejected_before_attribute_or_serialization(kind,tmp_path):
 calls=[]
 class Bad:
  @property
  def available_at(self):calls.append('clock');return '2026-01-01T00:00:00Z'
  def __reduce__(self):calls.append('reduce');return (str,('bad',))
  def model_dump_json(self):calls.append('dump');return '{}'
 args=([Bad()],[]) if kind==0 else ([],[Bad()])
 with pytest.raises(ValueError,match='operation is invalid'):
  with ordered_oms_operations(*args,parse_timestamp=oms.parse_utc_datetime):pass
 assert not calls and list(tmp_path.iterdir())==[]


def test_uses_shared_disk_root_and_consumer_failure_cleanup(monkeypatch,tmp_path):
 import ati_shared_sdk.common.oms_replay_order as module
 from tempfile import TemporaryDirectory
 calls=[]
 def directory(**kwargs):
  calls.append(kwargs['dir'])
  assert kwargs['dir']=='/var/tmp'
  # Verify production selection without writing outside permitted workspace.
  return TemporaryDirectory(prefix=kwargs['prefix'],dir=tmp_path)
 monkeypatch.setattr(module,'_event_temp_root',lambda:'/var/tmp')
 monkeypatch.setattr(module,'TemporaryDirectory',directory)
 with pytest.raises(RuntimeError,match='consumer'):
  with ordered_oms_operations([_intent(suffix='a',side='BUY',quantity='1')],[],parse_timestamp=oms.parse_utc_datetime) as rows:
   assert next(rows)[0]==0
   raise RuntimeError('consumer failed')
 assert calls==['/var/tmp'] and list(tmp_path.iterdir())==[]

@pytest.fixture(autouse=True)
def test_owned_temp_storage(monkeypatch,tmp_path):
 import ati_shared_sdk.common.oms_replay_order as module
 monkeypatch.setattr(module,'_event_temp_root',lambda:str(tmp_path))
