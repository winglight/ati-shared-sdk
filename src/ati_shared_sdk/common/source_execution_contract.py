"""Opt-in source-owned historical execution. Never changes legacy EE defaults."""
from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import math
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SOURCE_HASH = 'ad71408260cc688413b66fc341059ac5b0261d4d05455fddc26dc993c8f55c0f'
SOURCE_CODE_HASH = '0f4e98c09228ff32e877b12671205d34337108cae71386cb82a2dc7a7fb684d2'


class SourceExecutionContract(BaseModel):
    """Exactly the recovered Pine v5 default variant, not a general Pine compiler.

    Source identity is mandatory. This contract proves supported semantics, not
    chart-history seed availability or economic readiness of an attached run.
    """
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    schemaVersion: Literal['pine-ema-reclaim.v1'] = 'pine-ema-reclaim.v1'
    sourceHash: Literal[SOURCE_HASH]
    sourceCodeHash: Literal[SOURCE_CODE_HASH]
    executionMode: Literal['historical_standard_ohlc.v1'] = 'historical_standard_ohlc.v1'
    entrySemantics: Literal['pine-ema-reclaim-defaults.v1'] = 'pine-ema-reclaim-defaults.v1'
    evaluationPolicy: Literal['historical_bar_close_no_fill_recalculation.v1'] = 'historical_bar_close_no_fill_recalculation.v1'
    processOrdersOnClose: Literal[True] = True
    calcOnEveryTick: Literal[True] = True  # Source declaration, NOT historical tick support.
    calcOnOrderFills: Literal[False] = False
    useBarMagnifier: Literal[False] = False
    emaTrendLength: Literal[100] = 100
    emaFastLength: Literal[21] = 21
    rsiLength: Literal[14] = 14
    rsiLongMin: Literal[52] = 52
    rsiShortMax: Literal[48] = 48
    atrLength: Literal[14] = 14
    atrAlgorithm: Literal['pine_rma_tr_true.v1'] = 'pine_rma_tr_true.v1'
    stopAtrMultiple: Literal[1.2] = 1.2
    targetAtrMultiple: Literal[1.6] = 1.6
    useTrail: Literal[False] = False
    useVWAP: Literal[False] = False
    useSession: Literal[True] = True
    session: Literal['0930-1600'] = '0930-1600'
    sessionTimezone: Literal['America/Chicago'] = 'America/Chicago'
    sessionTimezoneBasis: Literal['instrument_exchange'] = 'instrument_exchange'
    instrumentId: Literal['future.MNQ','future.NQ']
    quantity: Literal[1] = 1
    initialCapital: Literal[10000] = 10000
    commissionModel: Literal['cash_per_contract'] = 'cash_per_contract'
    commissionPerContract: Literal[0.5] = 0.5
    longEntryId: Literal['Long'] = 'Long'
    shortEntryId: Literal['Short'] = 'Short'
    longExitId: Literal['L-Exit'] = 'L-Exit'
    shortExitId: Literal['S-Exit'] = 'S-Exit'
    priceBasis: Literal['pre_fill_position_average'] = 'pre_fill_position_average'
    bracketUpdate: Literal['replace_both_at_evaluation'] = 'replace_both_at_evaluation'

    @model_validator(mode='before')
    @classmethod
    def exact_scalar_types(cls, value):
        if isinstance(value, dict):
            for key in ('processOrdersOnClose','calcOnEveryTick','calcOnOrderFills',
                        'useBarMagnifier','useTrail','useVWAP','useSession'):
                if key in value and type(value[key]) is not bool:
                    raise ValueError(f'{key} requires a boolean')
            for key in ('emaTrendLength','emaFastLength','rsiLength','rsiLongMin',
                        'rsiShortMax','atrLength','quantity','initialCapital'):
                if key in value and type(value[key]) is not int:
                    raise ValueError(f'{key} requires an integer')
        return value

    @property
    def contract_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(mode="json"),sort_keys=True,
            separators=(',',':'),allow_nan=False).encode()).hexdigest()


class SourceExecutionHistoryBinding(BaseModel):
    """Required frozen dataset seed evidence, separate from preparation semantics."""
    model_config = ConfigDict(extra='forbid',frozen=True,strict=True)
    schemaVersion: Literal['source-execution-history-binding.v1'] = 'source-execution-history-binding.v1'
    historyOrigin: datetime
    historySourceVersionId: str = Field(min_length=1)
    sourceManifestHash: str = Field(pattern=r'^[0-9a-f]{64}$')
    contractHash: str = Field(pattern=r'^[0-9a-f]{64}$')
    atrSeedPolicy: Literal['full_history_origin.v1'] = 'full_history_origin.v1'

    @field_validator('historyOrigin',mode='before')
    @classmethod
    def aware_history_origin(cls,value):
        return _stamp(value)

    @property
    def binding_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(mode='json'),sort_keys=True,
            separators=(',',':'),allow_nan=False).encode()).hexdigest()


def _stamp(value: Any) -> datetime:
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace('Z','+00:00'))
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError('naive timestamp')
        return dt.astimezone(UTC)
    except (AttributeError,TypeError,ValueError,OverflowError) as exc:
        raise ValueError('source execution requires an aware timestamp') from exc


def _finite(value: Any) -> float:
    if type(value) not in (int,float) or not math.isfinite(value):
        raise ValueError('source execution requires finite numeric values')
    return float(value)


class PineAtrState:
    """Streaming RMA(TR,true). Caller supplies the verified full seed origin.

    Validated OHLC bars only; missing/NaN records are rejected, not fabricated.
    No session-gap reset. The state must be carried across replay chunks.
    """
    def __init__(self, *, length: int = 14, identity: str):
        if type(length) is not int or length <= 0:
            raise ValueError('ATR length must be a positive integer')
        if not isinstance(identity,str) or not identity:
            raise ValueError('ATR seed/source identity is required')
        self.length, self.identity = length, identity
        self.count, self.seed_sum = 0, 0.0
        self.previous_close = self.atr = self.last_timestamp = None

    def update(self, timestamp: Any, high: float, low: float, close: float) -> float | None:
        stamp = _stamp(timestamp)
        high, low, close = map(_finite,(high,low,close))
        if high < low or not low <= close <= high:
            raise ValueError('source ATR requires valid OHLC bounds')
        if self.last_timestamp is not None and stamp <= self.last_timestamp:
            raise ValueError('source ATR bars must be strictly increasing')
        tr = _finite(high-low if self.previous_close is None else max(high-low,abs(high-self.previous_close),abs(low-self.previous_close)))
        next_seed = _finite(self.seed_sum + tr) if self.count < self.length else self.seed_sum
        next_atr = (next_seed/self.length if self.count+1 == self.length else None) if self.count < self.length else _finite((1/self.length)*tr+(1-1/self.length)*self.atr)
        self.seed_sum, self.atr = next_seed, next_atr
        self.count += 1
        self.previous_close, self.last_timestamp = close, stamp
        return self.atr

    def snapshot(self) -> dict[str, Any]:
        return dict(schemaVersion='pine-atr-state.v1',identity=self.identity,length=self.length,
            count=self.count,seedSum=self.seed_sum,previousClose=self.previous_close,atr=self.atr,
            lastTimestamp=self.last_timestamp.isoformat() if self.last_timestamp is not None else None)

    @classmethod
    def restore(cls, snapshot: dict[str, Any], *, identity: str, expected_length: int = 14) -> 'PineAtrState':
        if (not isinstance(snapshot,dict) or set(snapshot) != {'schemaVersion','identity','length',
                'count','seedSum','previousClose','atr','lastTimestamp'}
                or snapshot.get('schemaVersion') != 'pine-atr-state.v1' or snapshot.get('identity') != identity):
            raise ValueError('source ATR checkpoint identity mismatch')
        if type(expected_length) is not int or snapshot['length'] != expected_length:
            raise ValueError('source ATR checkpoint length mismatch')
        result = cls(length=snapshot['length'],identity=identity)
        count = snapshot['count']; seed = _finite(snapshot['seedSum'])
        if type(count) is not int or count < 0 or seed < 0:
            raise ValueError('source ATR checkpoint counters invalid')
        if count == 0:
            if seed != 0 or any(snapshot[k] is not None for k in ('previousClose','atr','lastTimestamp')):
                raise ValueError('source ATR empty checkpoint invalid')
        else:
            result.previous_close = _finite(snapshot['previousClose'])
            result.last_timestamp = _stamp(snapshot['lastTimestamp'])
            if count < result.length:
                if snapshot['atr'] is not None:
                    raise ValueError('source ATR checkpoint unseeded')
            else:
                result.atr = _finite(snapshot['atr'])
                if result.atr < 0 or count == result.length and result.atr != seed/result.length:
                    raise ValueError('source ATR checkpoint seed inconsistent')
        result.count, result.seed_sum = count, seed
        return result


class SourceAtrBracket(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True, populate_by_name=True)
    position_id: str = Field(alias='positionId', min_length=1)
    side: Literal['long','short']
    from_entry: Literal['Long','Short'] = Field(alias='entryId')
    source_order_id: Literal['L-Exit','S-Exit'] = Field(alias='exitId')
    stop_price: float = Field(alias='stop',allow_inf_nan=False)
    target_price: float = Field(alias='target',allow_inf_nan=False)
    atr: float = Field(ge=0,allow_inf_nan=False)
    evaluated_at: datetime = Field(alias='evaluatedAt')
    contract_hash: str = Field(alias='contractHash',pattern=r'^[0-9a-f]{64}$')
    source_hash: Literal[SOURCE_HASH] = Field(alias='sourceHash')

    @model_validator(mode='after')
    def order_identity(self):
        expected = ('Long','L-Exit') if self.side == 'long' else ('Short','S-Exit')
        if (self.from_entry,self.source_order_id) != expected:
            raise ValueError('source bracket side/order identity mismatch')
        return self

    @field_validator('evaluated_at',mode='before')
    @classmethod
    def aware_time(cls,value):
        return _stamp(value)


class SourceCloseOrderPriorityUnproven(ValueError):
    """A new protection order and an opposite entry both qualified at the close."""

    def __init__(self, *, position_side: str, protective_order: str, at_trigger: bool):
        super().__init__('source_execution_marketable_close_queue_unproven')
        self.position_side = position_side
        self.protective_order = protective_order
        self.at_trigger = at_trigger


def project_atr_bracket(contract: SourceExecutionContract, *, side: str | None,
                        average_price: float | None, atr: float | None,
                        position_id: str | None, evaluated_at: Any) -> SourceAtrBracket | None:
    """Pure pre-fill snapshot projection; never activates or fills an order."""
    contract = SourceExecutionContract.model_validate(contract.model_dump())
    if side is None:
        return None
    if side not in {'long','short'} or not isinstance(position_id,str) or not position_id:
        raise ValueError('source bracket requires an identified position')
    price = _finite(average_price)
    if price <= 0:
        raise ValueError('source bracket average price must be positive')
    stamp = _stamp(evaluated_at)
    if atr is None:
        return None  # Pine's unseeded ATR cannot produce finite bracket prices.
    volatility = _finite(atr)
    if volatility < 0:
        raise ValueError('source bracket ATR must be nonnegative')
    sign = 1 if side == 'long' else -1
    return SourceAtrBracket(positionId=position_id,side=side,
        entryId=contract.longEntryId if sign==1 else contract.shortEntryId,
        exitId=contract.longExitId if sign==1 else contract.shortExitId,
        stop=price-sign*volatility*contract.stopAtrMultiple,
        target=price+sign*volatility*contract.targetAtrMultiple,atr=volatility,
        evaluatedAt=stamp,contractHash=contract.contract_hash,sourceHash=contract.sourceHash)


def source_code_hash(content: str) -> str:
    if not isinstance(content,str):
        raise ValueError('source code must be text')
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def canonical_source_execution_contract(value: Any) -> dict[str, Any]:
    # Revalidate serialized models too: model_copy(update=...) must not bypass
    # strict fixed-source validation at a worker boundary.
    if isinstance(value,SourceExecutionContract):
        value=value.model_dump()
    return SourceExecutionContract.model_validate(value).model_dump(mode='json')


SOURCE_EE_SEMANTIC = 'source_execution.pine_atr_bracket.v1'


def validate_source_execution_ee_params(params: Any) -> dict[str, Any]:
    if not isinstance(params,dict) or set(params) != {'schemaVersion','sourceHash',
            'sourceCodeHash','contractHash','instrumentId'}:
        raise ValueError('source execution EE requires exact source binding parameters')
    contract = SourceExecutionContract.model_validate({key:value for key,value in params.items() if key != 'contractHash'})
    if params['contractHash'] != contract.contract_hash:
        raise ValueError('source execution EE contract hash mismatch')
    return dict(params)


def build_source_execution_ee_rule(contract: SourceExecutionContract) -> dict[str, Any]:
    contract = SourceExecutionContract.model_validate(canonical_source_execution_contract(contract))
    params = dict(schemaVersion=contract.schemaVersion,sourceHash=contract.sourceHash,
        sourceCodeHash=contract.sourceCodeHash,contractHash=contract.contract_hash,
        instrumentId=contract.instrumentId)
    return dict(ruleId='source-pine-atr-bracket',layer='state',semantic=SOURCE_EE_SEMANTIC,
        enabled=True,triggerParams=validate_source_execution_ee_params(params))


from dataclasses import dataclass
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class SourceSignalObservation:
    ema_trend: float
    ema_fast: float
    rsi: float | None
    allow_trade: bool
    long_signal: bool
    short_signal: bool


class PineSourceSignalState:
    """Exact recovered default signal equations on validated historical closes.

    Source timestamps are BAR OPEN instants for time(...,session), not closing
    evaluation timestamps. Neither this state nor ATR admits warmup economics.
    RSI's all-zero seed has no defined ratio; it cannot produce a reclaim while
    prices remain flat. The first nonzero change resolves the ratio normally.
    """
    def __init__(self, contract: SourceExecutionContract, *, identity: str):
        self.contract=SourceExecutionContract.model_validate(canonical_source_execution_contract(contract))
        if not isinstance(identity,str) or not identity:
            raise ValueError('source signal seed identity required')
        self.identity=identity
        self.count=0
        self.previous_close=self.ema_trend=self.ema_fast=self.last_timestamp=None
        self.up_sum=self.down_sum=0.0
        self.up=self.down=None

    def update(self, timestamp: Any, close: float) -> SourceSignalObservation:
        stamp=_stamp(timestamp);price=_finite(close)
        if price <= 0 or self.last_timestamp is not None and stamp <= self.last_timestamp:
            raise ValueError('source signal requires positive close and increasing bar times')
        c=self.contract
        ema_trend=price if self.ema_trend is None else _finite((2/(c.emaTrendLength+1))*price+(1-2/(c.emaTrendLength+1))*self.ema_trend)
        ema_fast=price if self.ema_fast is None else _finite((2/(c.emaFastLength+1))*price+(1-2/(c.emaFastLength+1))*self.ema_fast)
        up_sum,down_sum,up,down=self.up_sum,self.down_sum,self.up,self.down
        if self.previous_close is not None:
            change=_finite(price-self.previous_close)
            gain,loss=max(change,0.),max(-change,0.)
            if self.count <= c.rsiLength:
                up_sum,down_sum=_finite(up_sum+gain),_finite(down_sum+loss)
                if self.count == c.rsiLength:
                    up,down=up_sum/c.rsiLength,down_sum/c.rsiLength
            else:
                alpha=1/c.rsiLength
                up,down=_finite(alpha*gain+(1-alpha)*up),_finite(alpha*loss+(1-alpha)*down)
        rsi=None if up is None or (up==0 and down==0) else 100. if down==0 else 100.-100./(1.+up/down)
        local=stamp.astimezone(ZoneInfo(c.sessionTimezone))
        minute=local.hour*60+local.minute
        allowed=9*60+30 <= minute < 16*60
        # Source has a strict previous-side condition in addition to crossover;
        # equality on previous close/EMA is explicitly NOT a reclaim.
        long=bool(allowed and self.previous_close is not None and self.previous_close < self.ema_fast
            and price > ema_fast and price > ema_trend and rsi is not None and rsi >= c.rsiLongMin)
        short=bool(allowed and self.previous_close is not None and self.previous_close > self.ema_fast
            and price < ema_fast and price < ema_trend and rsi is not None and rsi <= c.rsiShortMax)
        self.previous_close,self.ema_trend,self.ema_fast,self.last_timestamp=price,ema_trend,ema_fast,stamp
        self.up_sum,self.down_sum,self.up,self.down=up_sum,down_sum,up,down
        self.count+=1
        return SourceSignalObservation(ema_trend,ema_fast,rsi,allowed,long,short)

    def snapshot(self) -> dict[str,Any]:
        return dict(schemaVersion='pine-source-signals.v1',identity=self.identity,
            contractHash=self.contract.contract_hash,count=self.count,previousClose=self.previous_close,
            emaTrend=self.ema_trend,emaFast=self.ema_fast,upSum=self.up_sum,downSum=self.down_sum,
            up=self.up,down=self.down,lastTimestamp=self.last_timestamp.isoformat() if self.last_timestamp else None)

    @classmethod
    def restore(cls,snapshot:dict[str,Any],*,contract:SourceExecutionContract,identity:str) -> 'PineSourceSignalState':
        result=cls(contract,identity=identity)
        if (not isinstance(snapshot,dict) or set(snapshot)!=set(result.snapshot())
                or snapshot.get('schemaVersion')!='pine-source-signals.v1'
                or snapshot.get('identity')!=identity or snapshot.get('contractHash')!=result.contract.contract_hash):
            raise ValueError('source signal checkpoint identity mismatch')
        count=snapshot['count']
        if type(count) is not int or count<0:
            raise ValueError('source signal checkpoint count invalid')
        if count==0:
            if snapshot!=result.snapshot():raise ValueError('source signal empty checkpoint invalid')
            return result
        for key,attr in [('previousClose','previous_close'),('emaTrend','ema_trend'),('emaFast','ema_fast')]:
            value=_finite(snapshot[key])
            if value<=0:raise ValueError('source signal checkpoint price invalid')
            setattr(result,attr,value)
        result.last_timestamp=_stamp(snapshot['lastTimestamp'])
        result.up_sum,result.down_sum=_finite(snapshot['upSum']),_finite(snapshot['downSum'])
        if min(result.up_sum,result.down_sum)<0:raise ValueError('source RSI sums invalid')
        length=result.contract.rsiLength
        if count<=length:
            if snapshot['up'] is not None or snapshot['down'] is not None:
                raise ValueError('source RSI premature seed')
            if count==1 and (result.up_sum or result.down_sum):raise ValueError('source RSI first bar has no delta')
        else:
            result.up,result.down=_finite(snapshot['up']),_finite(snapshot['down'])
            if min(result.up,result.down)<0:raise ValueError('source RSI average invalid')
            if count==length+1 and (result.up!=result.up_sum/length or result.down!=result.down_sum/length):
                raise ValueError('source RSI seed inconsistent')
        result.count=count
        return result
