"""Explicit source-owner daily replay clocks, never a legacy label reinterpretation.

The formal preparation/reference reader validates the server-pinned source bytes.
This adapter rechecks that receipt/row/calendar agree, while keeping source rows
unchanged for feature computation. Full-day proof validation is offline integrity,
not information provided to opening decisions.
"""
from collections.abc import Mapping
from copy import deepcopy
from bisect import bisect_right

from ..market_data.daily_execution_clock import (
    _calendar, _stamp, _text, validate_daily_proof, digest,
)
from ..market_data.references import _decode_locator
from ..market_data.daily_clock_transport import manifest_owner, validate_clock_row


def daily_clock_for_request(request, bars=()):
    config = getattr(request.execution, 'dailyExecutionClock', None)
    if config is None:
        return None
    if request.timeframe != '1d' or len(request.symbols) != 1:
        raise ValueError('daily_clock_requires_single_daily_instrument')
    manifest = _decode_locator(getattr(request, 'market_data_snapshot_locator', None))
    receipt = manifest_owner(manifest, symbol=request.symbols[0], timeframe=request.timeframe,
        start=request.start_time, end=request.end_time, owner_ref=config.ownerRef)
    if receipt is None or receipt['sourceVersionId'] != config.sourceVersionId:
        raise ValueError('daily_clock_owner_receipt_mismatch')
    return DailyReplayClock(receipt, bars=bars)


class DailyReplayClock:
    def __init__(self, receipt, *, bars=()):
        self.receipt = receipt
        self.receipt_hash = digest(receipt)
        self.calendar = receipt['calendar']
        self.days = _calendar(self.calendar, receipt['calendarHash'], {_stamp(r['timestamp']).date().isoformat() for r in bars})
        self.rows = {d['tradeDate']: d for d in self.calendar['days']}
        self.chain = receipt['authorizedChain']
        self.next_labels = {}
        following = None
        for label, slots in reversed(list(self.days.items())):
            self.next_labels[label] = following
            if slots:
                following = label
        self.chain_starts, self.chain_ends = [], []
        prior = None
        for segment in self.chain:
            start, end = _stamp(segment['startTime']), _stamp(segment['endTime'])
            if start >= end or prior is not None and start != prior:
                raise ValueError('daily_clock_owner_roll_chain_invalid')
            prior = end
            self.chain_starts.append(start); self.chain_ends.append(end)

    def view(self, row, previous):
        key = _stamp(row['timestamp']).date().isoformat()
        if self.days.get(key) == {'hasSession': True}:
            self.days[key] = _calendar(self.calendar, self.receipt['calendarHash'], {key})[key]
        row = validate_clock_row(row, self.receipt, expected_days=self.days, owner_receipt_hash=self.receipt_hash)
        receipt = row.get('dailyClockReceipt')
        proof = row.get('dailyClockProof')
        if not isinstance(receipt, Mapping) or (
            receipt.get('ownerHash') != self.receipt['ownerHash']
            or receipt.get('calendarHash') != self.receipt['calendarHash']
            or receipt.get('proof') != proof
        ):
            raise ValueError('daily_clock_row_owner_mismatch')
        ohlcv = [float(row[k]) for k in ('open','high','low','close','volume')]
        proof = validate_daily_proof(proof, daily_ohlcv=ohlcv, **receipt['binding'])
        label = _stamp(proof['tradeDateLabel'])
        if label != _stamp(row['timestamp']):
            raise ValueError('daily_clock_label_mismatch')
        segment_index = bisect_right(self.chain_starts, label) - 1
        if segment_index < 0 or label >= self.chain_ends[segment_index] or self.chain[segment_index]['sourceContract'] != proof['sourceContract']:
            raise ValueError('daily_clock_source_contract_unbound')
        key = proof['tradeDateLabel'][:10]
        summary = self.days.get(key)
        if not summary or any(proof[k] != summary.get(k) for k in (
            'minuteCount','minuteTimesHash','firstMinuteTime','lastMinuteTime')):
            raise ValueError('daily_clock_expected_minutes_unavailable')
        if previous is not None:
            if previous['ownerHash'] != self.receipt['ownerHash']:
                raise ValueError('daily_clock_owner_changed_between_batches')
            previous_proof = validate_daily_proof(previous['proof'], daily_ohlcv=previous['ohlcv'], **previous['binding'])
            previous_key = previous_proof['tradeDateLabel'][:10]
            if self.next_labels.get(previous_key) != key:
                raise ValueError('daily_clock_next_session_missing')
            if _stamp(previous_proof['availableAt']) > _stamp(proof['firstMinuteTime']):
                raise ValueError('daily_clock_signal_unavailable_at_expected_open')
        next_key = self.next_labels.get(key)
        # No next session is guessed at the edge of the frozen calendar. Signals
        # demanding a pending fill fail closed when binding, not on a flat bar.
        expected = (_stamp(self.rows[next_key]['matchingIntervals'][0]['openTime']) if next_key else None)
        available = _stamp(proof['availableAt'])
        if expected is not None and available > expected:
            raise ValueError('daily_clock_signal_unavailable_at_expected_open')
        view = {**row, 'timestamp': _stamp(proof['firstMinuteTime']),
            'end': available, '_dailyClock': {'expected': expected,
                'available': available, 'sourceLabel': label,
                'ownerHash': self.receipt['ownerHash'], 'proofHash': proof['proofHash']}}
        checkpoint = dict(proof=proof,binding=receipt['binding'],ohlcv=ohlcv,ownerHash=self.receipt['ownerHash'])
        return view, checkpoint


def opening_view(bar):
    if '_dailyClock' not in bar:
        return bar
    # A fill/risk admission at the open cannot see future range or volume.
    return {'timestamp':bar['timestamp'], 'open':bar['open'],
        'high':bar['open'], 'low':bar['open'], 'close':bar['open'], 'volume':0.0,
        **{k:bar[k] for k in ('symbol','timeframe') if k in bar}}



def bind_daily_signal(signal, bar, *, require_expected=False):
    if signal is None or '_dailyClock' not in bar:
        return signal
    result = deepcopy(dict(signal))
    if require_expected and str(result.get('orderType') or 'MKT').upper() not in {'MKT','MARKET'}:
        raise ValueError('daily_clock_only_market_next_open_supported')
    clock = bar['_dailyClock']
    if clock['expected'] is None:
        if require_expected:
            raise ValueError('daily_clock_next_calendar_scope_missing')
        return result
    metadata = dict(result.get('metadata') or {})
    if 'nextOpenScheduleBinding' in metadata:
        raise ValueError('daily_clock_signal_already_schedule_bound')
    metadata.update(nextBarOpenContract='exact_next_open.v1',
        expectedNextBarOpenEpoch=clock['expected'].timestamp(),
        dailyExecutionClock={'schemaVersion':'daily-execution-clock.v1',
            'ownerHash':clock['ownerHash'], 'sourceProofHash':clock['proofHash'],
            'signalAvailableAt':_text(clock['available']), 'sourceTradeDateLabel':_text(clock['sourceLabel'])})
    result['metadata'] = metadata
    result['timestamp'] = clock['available'].isoformat()
    if '_backtestCandidates' in result:
        result['_backtestCandidates'] = [bind_daily_signal(s, bar) for s in result['_backtestCandidates']]
    return result


def require_daily_execution_capabilities(request, risk_spec, ee_spec):
    """Reject exact intraday deadlines lacking an execution-minute stream.

    This is not a Risk ON gate: quantity/position-count and other causal admission
    rules remain supported. No session-close price is synthesized from daily OHLC.
    """
    if getattr(request.execution, 'dailyExecutionClock', None) is None:
        return
    execution = request.execution
    if getattr(execution, 'strategySessionClose', None) is not None:
        raise ValueError('daily_clock_unsupported_intraday_session_close_requires_execution_minutes')
    limits = getattr(execution, 'hardLimits', None)
    if isinstance(limits, Mapping) and (limits.get('overnightAllowed') is False or limits.get('rthOnly') is True):
        raise ValueError('daily_clock_unsupported_intraday_session_limits_requires_execution_minutes')
    groups = risk_spec.get('rules') if isinstance(risk_spec, Mapping) and risk_spec.get('enabled') is not False else {}
    if isinstance(groups, Mapping):
        for rules in groups.values():
            for rule in rules if isinstance(rules, list) else []:
                if not isinstance(rule, Mapping) or rule.get('enabled') is False:
                    continue
                kind = rule.get('type') or rule.get('ruleType')
                if kind in {'no_overnight_positions', 'market_close_protection', 'max_position_age'}:
                    raise ValueError(f'daily_clock_unsupported_intraday_{kind}_requires_execution_minutes')
    strategy = getattr(ee_spec, 'strategy_ee_spec', None)
    layers = getattr(strategy, 'layers', None)
    for name in ('risk','profit','state'):
        for rule in getattr(layers, name, []) if layers is not None else []:
            if not rule.enabled:
                continue
            from ..risk_ee_spec import resolve_ee_rule_semantic
            from ..ee_engine import _rule_trigger_mode
            semantic = resolve_ee_rule_semantic(rule.type, rule.params)
            seconds = float(rule.params.get('maxSeconds') or rule.params.get('maxHoldingSeconds') or 0)
            if (semantic == 'session_close.flatten'
                    or _rule_trigger_mode(rule) in {'fixed_time', 'scheduled_time'}
                    or semantic == 'time_stop.max_holding' and seconds > 0):
                raise ValueError('daily_clock_unsupported_intraday_ee_deadline_requires_execution_minutes')
