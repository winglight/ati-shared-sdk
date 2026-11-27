"""Opt-in, source-owned historical close execution; not a realtime Pine engine.

The v5 broker-emulator documentation defines nearest-extreme OHLC paths and
opening-gap fills. It does not resolve equidistant dual-touch paths or the
relative queue order of a newly marketable exit/reversal on the same closing
tick. Those cases fail explicitly rather than acquire invented executions.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
import math

from ati_shared_sdk.common.source_execution_contract import (
    SourceExecutionContract, SourceAtrBracket, PineAtrState, project_atr_bracket,
    SourceExecutionHistoryBinding, build_source_execution_ee_rule, PineSourceSignalState,
)


class SourceCloseOrderPriorityUnproven(ValueError):
    """A new protection order and an opposite entry both qualified at the close."""

    def __init__(self, *, position_side: str, protective_order: str, at_trigger: bool):
        super().__init__('source_execution_marketable_close_queue_unproven')
        self.position_side = position_side
        self.protective_order = protective_order
        self.at_trigger = at_trigger


def instant(value):
    value = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('source_execution_aware_clock_required')
    return value.astimezone(UTC)


def position_id(position):
    return None if position is None else f'{position.entry_time.isoformat()}:{position.side}'


from ati_shared_sdk.common.source_execution_fees import resolve_source_fee_override, source_fee_per_side


def require_execution(execution):
    contract = execution.sourceExecutionContract
    if contract is None:
        return
    fee_override = resolve_source_fee_override(contract, getattr(execution, 'sourceExecutionFeeOverride', None))
    if fee_override is not None and (getattr(execution,'fee_profile_id',None) != fee_override.feeProfileId or execution.commission_per_contract is not None):
        raise ValueError('source_fee_override_execution_mismatch')
    if fee_override is None and getattr(execution,'fee_profile_id',None) is not None:
        raise ValueError('source_fee_override_required')
    if (execution.fill_model.type != 'bar_close' or execution.default_quantity != 1
            or execution.initial_cash != 10000 or (fee_override is None and execution.commission_per_contract != 0.5)
            or execution.slippage_model.ticks != 0 or execution.allow_pyramiding
            or execution.flatten_at_end or execution.max_holding_bars != 0):
        raise ValueError('source_execution_cost_quantity_fill_mismatch')
    if execution.commission_model not in {'cash_per_contract', 'per_contract'} or any(
            getattr(execution, key, None) is not None for key in (
                'cost_profile_id', 'fill_profile_id', 'execution_profile_id',
                'strategyEntryGeometry', 'strategyEntryPriceBounds', 'strategySessionClose',
                'strategyEntryCountLimit', 'strategySessionEntryLimit', 'strategyNextOpenSchedule',
                'dailyExecutionClock', 'entryCapacitySpec', 'researchObservedBarPolicy',
                'researchSessionWindows', 'researchInputSessionContract', 'researchDataWindow')):
        raise ValueError('source_execution_conflicting_policy')
    if getattr(execution, 'hardLimits', None) or getattr(execution, 'intradayFlatPolicy', None):
        raise ValueError('source_execution_conflicting_task_limits')
    scoring=getattr(execution, 'sourceScoringContract', None)
    selection=getattr(execution,'sourceSelectionBinding',None)
    if selection is not None:
        from ati_shared_sdk.common.source_selection_binding import SourceSelectionBinding
        SourceSelectionBinding.model_validate(selection)
        if scoring is None:
            raise ValueError('source_selection_requires_scoring_contract')

    if scoring is not None:
        from ati_shared_sdk.common.source_scoring import SourceScoringContract
        scoring=SourceScoringContract.model_validate(scoring)
        if scoring.sourceFeeOverrideHash != (fee_override.override_hash if fee_override is not None else None):
            raise ValueError('source_scoring_fee_override_mismatch')
        binding=execution.sourceExecutionHistoryBinding
        calendar=getattr(execution,'sourceScoreCalendar',None)
        if scoring.sourceCalendarHash is not None:
            from ati_shared_sdk.common.canonical_json import canonical_hash
            if not isinstance(calendar,dict) or canonical_hash(calendar)!=scoring.sourceCalendarHash:
                raise ValueError('source_scoring_calendar_changed')
        elif calendar is not None:
            raise ValueError('source_scoring_calendar_without_binding')
        if (binding is None or scoring.historyBindingHash!=binding.binding_hash
                or scoring.historyOrigin!=binding.historyOrigin):
            raise ValueError('source_scoring_history_identity_mismatch')
    quantity = getattr(execution, 'researchQuantity', None)
    if quantity is not None and quantity != {'mode':'FIXED','fixed':1}:
        raise ValueError('source_execution_quantity_override')


class SourceExecutionState:
    def __init__(self, contract, binding, scoring=None, calendar=None, fee_override=None):
        if binding.contractHash != contract.contract_hash:
            raise ValueError("source_execution_history_contract_mismatch")
        self.fee_override = resolve_source_fee_override(contract, fee_override)
        self.fee_per_side = source_fee_per_side(contract, self.fee_override)
        self.contract = contract
        self.binding = binding
        self.atr = PineAtrState(length=contract.atrLength, identity=binding.binding_hash)
        self.signals = PineSourceSignalState(contract, identity=binding.binding_hash)
        self.bracket = None
        self.revision = 0
        self.accounting = None
        from ati_shared_sdk.common.source_scoring import SourceScoreLedger
        self.scoring = SourceScoreLedger(scoring,calendar=calendar,history_binding=binding,fee_override=self.fee_override) if scoring is not None else None

    def snapshot(self):
        return {**({'sourceFeeOverrideHash':self.fee_override.override_hash} if self.fee_override is not None else {}), 'schemaVersion':'pine-source-native-state.v1', 'contractHash':self.contract.contract_hash, 'bindingHash':self.binding.binding_hash,
                'atr':self.atr.snapshot(), 'signals':self.signals.snapshot(), 'bracket':self.bracket.model_dump(mode='json', by_alias=True) if self.bracket else None,
                'revision':self.revision, 'accounting':deepcopy(self.accounting),
                **({'scoring':self.scoring.snapshot()} if self.scoring is not None else {})}

    @classmethod
    def restore(cls, saved, contract, binding, scoring=None, calendar=None, fee_override=None):
        fee_override = resolve_source_fee_override(contract, fee_override)
        if (not isinstance(saved, dict) or set(saved) != ({'schemaVersion','contractHash','bindingHash','atr','signals','bracket','revision','accounting'} | ({'scoring'} if scoring is not None else set()) | ({'sourceFeeOverrideHash'} if fee_override is not None else set()))
                or saved['schemaVersion'] != 'pine-source-native-state.v1'
                or saved.get('sourceFeeOverrideHash') != (fee_override.override_hash if fee_override is not None else None)
                or saved['contractHash'] != contract.contract_hash
                or saved['bindingHash'] != binding.binding_hash
                or type(saved['revision']) is not int or saved['revision'] < 0):
            raise ValueError('source_execution_checkpoint_mismatch')
        result = cls(contract, binding, scoring,calendar,fee_override)
        if scoring is not None:
            from ati_shared_sdk.common.source_scoring import SourceScoreLedger
            result.scoring=SourceScoreLedger.restore(saved['scoring'],scoring,calendar=calendar,history_binding=binding,fee_override=fee_override)
        result.atr = PineAtrState.restore(saved['atr'], identity=binding.binding_hash, expected_length=contract.atrLength)
        result.signals = PineSourceSignalState.restore(saved['signals'], contract=contract, identity=binding.binding_hash)
        if result.signals.last_timestamp != result.atr.last_timestamp:
            raise ValueError('source_execution_checkpoint_clock_mismatch')
        result.revision = saved['revision']
        result.accounting = deepcopy(saved['accounting'])
        if result.accounting is not None:
            a = result.accounting
            if (not isinstance(a, dict) or a.get('schemaVersion') != 'source-execution-accounting.v1'
                    or a.get('contractHash') != contract.contract_hash or a.get('bindingHash') != binding.binding_hash
                    or any(type(a.get(k)) not in (int,float) or not math.isfinite(a[k]) for k in ('cash','equity','openEntryCommission','positionQuantity'))
                    or a.get('sourceFeeOverrideHash') != (fee_override.override_hash if fee_override is not None else None)
                    or a['openEntryCommission'] != result.fee_per_side*a['positionQuantity']
                    or a['positionQuantity'] not in (0,1)
                    or a.get('positionSide') not in ({'LONG','SHORT'} if a['positionQuantity'] else {None})
                    or result.atr.last_timestamp is None or instant(a.get('lastTimestamp')) <= result.atr.last_timestamp):
                raise ValueError('source_execution_accounting_checkpoint_mismatch')
            expected_point_value = 2 if contract.instrumentId == 'future.MNQ' else 20
            if (a.get('pointValue') != expected_point_value or type(a.get('lastMark')) not in (int,float)
                    or not math.isfinite(a['lastMark']) or a['lastMark'] <= 0
                    or (a['positionQuantity'] and (type(a.get('entryPrice')) not in (int,float)
                        or not math.isfinite(a['entryPrice']) or a['entryPrice'] <= 0))
                    or (not a['positionQuantity'] and a.get('entryPrice') is not None)):
                raise ValueError('source_execution_accounting_price_mismatch')
            expected_equity = a['cash'] + (a['positionQuantity'] * expected_point_value
                * (a['lastMark']-a['entryPrice']) * (1 if a['positionSide']=='LONG' else -1)
                if a['positionQuantity'] else 0)
            if not math.isclose(a['equity'],expected_equity,rel_tol=0,abs_tol=1e-8):
                raise ValueError('source_execution_accounting_equity_mismatch')
        if result.scoring is not None:
            a=result.accounting
            score=result.scoring
            if ((a is None)!=(score.last_close is None)
                    or (a is not None and score.last_close!=instant(a['lastTimestamp']))
                    or (score.ending is not None and (a is None
                        or score.ending['cash']!=a['cash'] or score.ending['equity']!=a['equity']))):
                raise ValueError('source_scoring_checkpoint_accounting_mismatch')
        if saved['bracket'] is not None:
            result.bracket = SourceAtrBracket.model_validate(saved['bracket'])
            if (result.bracket.contract_hash != contract.contract_hash
                    or result.bracket.source_hash != contract.sourceHash
                    or result.atr.last_timestamp is None
                    or result.bracket.evaluated_at < result.atr.last_timestamp):
                raise ValueError('source_execution_bracket_checkpoint_mismatch')
        return result

    def seed(self, bars, first):
        context = getattr(bars, 'history_context', None)
        origin = self.binding.historyOrigin
        if first < origin:
            raise ValueError('source_execution_before_history_origin')
        rows = context if context is not None else bars
        seen = False
        for row in rows:
            stamp = instant(row['timestamp'])
            if not seen:
                if stamp != origin:
                    raise ValueError('source_execution_history_origin_missing')
                seen = True
            if stamp >= first:
                break
            self.atr.update(stamp, row['high'], row['low'], row['close'])
            self.signals.update(stamp, row['close'])
        if not seen:
            raise ValueError('source_execution_history_origin_missing')

    def old_protection_fill(self, position, bar):
        """Only the bracket effective before this bar may see its OHLC path."""
        bracket = self.bracket
        if bracket is None:
            return None
        if position is None or bracket.position_id != position_id(position):
            raise ValueError('source_execution_bracket_position_mismatch')
        opened = instant(bar['timestamp'])
        if bracket.evaluated_at > opened:
            raise ValueError('source_execution_bracket_not_yet_effective')
        o,h,l,c = (float(bar[key]) for key in ('open','high','low','close'))
        if not all(math.isfinite(v) for v in (o,h,l,c)) or not l <= o <= h or not l <= c <= h:
            raise ValueError('source_execution_invalid_ohlc')
        stop, target = bracket.stop_price, bracket.target_price
        long = position.side == 'LONG'
        if (long and o <= stop) or (not long and o >= stop):
            return o, 'source_stop', opened
        if (long and o >= target) or (not long and o <= target):
            return o, 'source_target', opened
        stop_hit, target_hit = l <= stop <= h, l <= target <= h
        if not stop_hit and not target_hit:
            return None
        if stop_hit and target_hit:
            if h-o == o-l:
                raise ValueError('source_execution_ambiguous_ohlc_path')
            high_first = h-o < o-l
            take_profit = high_first if long else not high_first
        else:
            take_profit = target_hit
        # The exact intrabar wall-clock is not observed. The end timestamp is
        # a completed-bar accounting label, never a claimed exchange tick.
        return (target if take_profit else stop), ('source_target' if take_profit else 'source_stop'), None

    def evaluate_close(self, position, bar, closed):
        atr = self.atr.update(bar['timestamp'], bar['high'], bar['low'], bar['close'])
        projected = project_atr_bracket(self.contract, side=position.side.lower() if position else None,
            average_price=position.entry_price if position else None, atr=atr,
            position_id=position_id(position), evaluated_at=closed)
        observation = self.signals.update(bar['timestamp'], bar['close'])
        desired = 'LONG' if observation.long_signal else 'SHORT' if observation.short_signal else None
        signal = None
        if desired is not None and (position is None or position.side != desired):
            signal = {'action':'BUY' if desired == 'LONG' else 'SELL', 'side':desired,
                'intent':'OPEN', 'quantity':1, 'orderType':'MKT',
                'timestamp':bar['timestamp'], 'symbol':self.contract.instrumentId.split('.',1)[1],
                'producerNodeId':'source-pine-ema-reclaim',
                'metadata':{'sourceExecutionContractHash':self.contract.contract_hash,
                            'sourceExecutionHistoryBindingHash':self.binding.binding_hash}}
        if projected is not None:
            close = float(bar['close'])
            long = position.side == 'LONG'
            stop_hit = close <= projected.stop_price if long else close >= projected.stop_price
            target_hit = close >= projected.target_price if long else close <= projected.target_price
            if stop_hit or target_hit:
                # process_orders_on_close admits a lone eligible price order at
                # the close. A competing reversal has no proven queue priority.
                if signal is not None:
                    raise SourceCloseOrderPriorityUnproven(
                        position_side=position.side,
                        protective_order='STOP' if stop_hit else 'TARGET',
                        at_trigger=close == (projected.stop_price if stop_hit else projected.target_price),
                    )
                return None, None, 'source_stop' if stop_hit else 'source_target'
        return signal, projected, None

    def after_close(self, position, projected):
        self.revision += 1
        self.bracket = projected if projected is not None and projected.position_id == position_id(position) else None
        # Flat entries/reversals have no newly submitted opposite-side exit:
        # calc_on_order_fills=false means no immediate post-fill recalculation.


def bind_source_execution(session, workflow, request, bars, risk_spec, ee_spec, *, receipt=None):
    contract = getattr(request.execution, 'sourceExecutionContract', None)
    if contract is None:
        raw = getattr(getattr(workflow, 'runtime_specs', None), 'ee_spec', None)
        raw = raw.model_dump(mode='json', by_alias=True) if hasattr(raw, 'model_dump') else raw
        if isinstance(raw, Mapping) and any(r.get('enabled', True) and r.get('semantic') == 'source_execution.pine_atr_bracket.v1'
                                           for r in raw.get('rules', [])):
            raise ValueError('source_execution_owner_required')
        if session.source_execution is not None:
            raise ValueError('source_execution_contract_removed')
        return None
    require_execution(request.execution)
    binding = request.execution.sourceExecutionHistoryBinding
    scoring = getattr(request.execution,'sourceScoringContract',None)
    if scoring is not None and instant(request.end_time)>scoring.scoreEndExclusive:
        raise ValueError('source_scoring_request_outside_score_end')
    if binding is None or binding.contractHash != contract.contract_hash:
        raise ValueError("source_execution_history_binding_required")
    # A receipt describes the current native read. Older request-side source
    # identities are retained as history, not admission fences for fresh data.
    # Actual instrument scope and the reader's own integrity checks still apply.
    if (not isinstance(receipt, Mapping)
            or receipt.get('schemaVersion') != 'source-execution-history-receipt.v1'
            or receipt.get('symbol') != request.symbols[0]
            or receipt.get('timeframe') != request.timeframe):
        raise ValueError('source_execution_actual_history_receipt_mismatch')
    metadata = workflow.metadata or {}
    if metadata.get('sourceExecutionContractHash') != contract.contract_hash:
        raise ValueError('source_execution_workflow_binding_mismatch')
    embedded = SourceExecutionContract.model_validate(metadata.get('sourceExecutionContract'))
    if embedded.contract_hash != contract.contract_hash:
        raise ValueError('source_execution_workflow_binding_mismatch')
    if session.point_value != (2 if contract.instrumentId == 'future.MNQ' else 20):
        raise ValueError('source_execution_point_value_mismatch')
    if request.symbols != [contract.instrumentId.split('.',1)[1]]:
        raise ValueError('source_execution_instrument_mismatch')
    calendar=getattr(request.execution,'sourceScoreCalendar',None)
    if calendar is not None and calendar.get('datasetKey')!=request.symbols[0]+'|'+request.timeframe.lower().removeprefix('bar_'):
        raise ValueError('source_calendar_dataset_mismatch')
    rules = risk_spec.get('rules', {}) if isinstance(risk_spec, Mapping) else {}
    rows = [r for group in rules.values() for r in group] if isinstance(rules, Mapping) else rules
    if any(r.get('enabled',True) for r in rows):
        raise ValueError('source_execution_conflicting_risk')
    # The dedicated marker delegates protection to this owner, never legacy EE.
    expected = build_source_execution_ee_rule(contract)
    raw = workflow.runtime_specs.ee_spec
    spec = raw.model_dump(mode='json', by_alias=True) if hasattr(raw, 'model_dump') else raw
    enabled = [r for r in (spec or {}).get('rules', []) if r.get('enabled', True)]
    if len(enabled) != 1 or any(enabled[0].get(k) != v for k,v in expected.items()):
        raise ValueError('source_execution_ee_marker_mismatch')
    compiled = ee_spec.model_dump(mode='json', by_alias=True) if hasattr(ee_spec, 'model_dump') else ee_spec
    compiled = compiled or {}
    layers = (compiled.get('strategyEESpec') or {}).get('layers', {})
    compiled_enabled = [r for name in ('risk','profit','state') for r in layers.get(name, []) if r.get('enabled', True)]
    expected_compiled = dict(ruleId=expected['ruleId'], layer='state', type='sourceExecution',
                             enabled=True, params=expected['triggerParams'])
    if (compiled.get('enabled') is not True or compiled.get('legacyAssetEESpec')
            or compiled_enabled != [expected_compiled]):
        raise ValueError('source_execution_compiled_ee_marker_mismatch')
    if session.source_execution is None:
        if session.processed_bars:
            raise ValueError('source_execution_checkpoint_missing')
        session.source_execution = SourceExecutionState(contract, binding, scoring,getattr(request.execution,'sourceScoreCalendar',None),getattr(request.execution,'sourceExecutionFeeOverride',None))
        if bars:
            session.source_execution.seed(bars, instant(bars[0]['timestamp']))
    else:
        saved = session.source_execution if isinstance(session.source_execution, dict) else session.source_execution.snapshot()
        session.source_execution = SourceExecutionState.restore(saved, contract, binding, scoring,getattr(request.execution,'sourceScoreCalendar',None),getattr(request.execution,'sourceExecutionFeeOverride',None))
    accounting = session.source_execution.accounting
    if accounting is not None:
        actual_quantity = session.position.quantity if session.position else 0.0
        actual_side = session.position.side if session.position else None
        if (accounting['cash'] != session.cash or accounting['positionQuantity'] != actual_quantity
                or accounting['positionSide'] != actual_side
                or accounting['entryPrice'] != (session.position.entry_price if session.position else None)):
            raise ValueError('source_execution_accounting_position_mismatch')
    return session.source_execution


