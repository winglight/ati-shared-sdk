"""Prove an empty registered-source suffix without changing economic windows.

This is not source clipping: every registered row in the requested interval is
retained. Exact coverage/history validation still runs after this metadata proof.
"""
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Mapping

from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile, exact_session_schedule


def instant(value):
    result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('registered_empty_tail_requires_aware_bounds')
    return result.astimezone(UTC)


@dataclass(frozen=True)
class RegisteredEmptyTail:
    dataset_key: str
    source_version_id: str
    source_start: str
    source_end_exclusive: str
    logical_start: str
    logical_end_exclusive: str
    read_start: str
    read_end_exclusive: str
    final_required_session_close: str
    expected_session_dates: tuple[str, ...]
    schema_version: str = 'registered-empty-tail.v1'
    source_clock: Mapping[str, Any] | None = None

    def evidence(self):
        result = {**asdict(self), 'expected_session_dates': list(self.expected_session_dates)}
        if self.source_clock is None:
            result.pop('source_clock')  # Preserve existing RTH proof bytes.
        return result


def prove_empty_tail(source: Mapping[str, Any], *, dataset_key: str,
                     logical_start: datetime, logical_end: datetime,
                     read_start: datetime, read_end: datetime) -> RegisteredEmptyTail | None:
    lower, upper = instant(source['start']), instant(source['endExclusive'])
    logical_start, logical_end, read_start, read_end = map(instant, (logical_start, logical_end, read_start, read_end))
    if read_end <= upper:
        return None
    attributes = source.get('attributes') or {}
    if (attributes.get('timestampConvention') != 'bar_start' or attributes.get('timezone') != 'UTC'
            or attributes.get('calendar') != 'US_EQUITIES' or source.get('timeframe') not in {'1m','5m','15m','30m'}):
        raise ValueError('registered_empty_tail_unsupported_source_clock')
    if not lower <= read_start <= logical_start < logical_end or read_end != logical_end:
        raise ValueError('registered_empty_tail_uncovered_warmup_or_dependency')
    profile = exact_session_profile(attributes['calendar'], 'RTH', source['instrumentId'], source['timeframe'])
    schedule = exact_session_schedule(profile, source['instrumentId'], logical_start, logical_end)['sessions']
    required = [row for row in schedule if instant(row['sessionOpen']) < logical_end and instant(row['sessionClose']) > logical_start]
    if not required or any(instant(row['sessionClose']) > logical_end for row in required):
        raise ValueError('registered_empty_tail_partial_or_empty_session')
    last_close = max(instant(row['sessionClose']) for row in required)
    if not read_start < last_close <= upper < logical_end:
        raise ValueError('registered_empty_tail_missing_required_session')
    # upper, not last_close: never discard registered post-close context rows.
    return RegisteredEmptyTail(dataset_key, source['sourceVersionId'], lower.isoformat(), upper.isoformat(),
        logical_start.isoformat(), logical_end.isoformat(), read_start.isoformat(), upper.isoformat(),
        last_close.isoformat(), tuple(row['date'] for row in required))


def ordinary_bound_read(request):
    execution = getattr(request, 'execution', None)
    return (not (getattr(request, 'worker_context', None) or {}).get('__cloudStudyOperationId__')
        and getattr(request, 'market_data_pinned_read', False) is not True
        and all(getattr(execution, field, None) is None for field in (
            'researchDataWindow', 'researchSessionWindows', 'researchInputSessionContract')))


async def _bound_source(client, symbol, timeframe, binding, sources):
    key = f'{symbol}|{timeframe}'
    if key in sources:
        return sources[key]
    loader = client.source_bindings_catalog
    cursor, matches, seen = None, [], set()
    for _ in range(100):
        page = await loader(symbol=symbol, timeframe=timeframe, cursor=cursor, limit=100)
        if (not isinstance(page, Mapping) or not isinstance(page.get('items'), list)
                or any(not isinstance(row, Mapping) for row in page['items'])
                or 'nextCursor' not in page):
            raise ValueError('registered_empty_tail_malformed_catalog_page')
        matches.extend(row for row in page['items'] if row.get('sourceVersionId') == binding['sourceVersionId'] and row.get('datasetId') == binding['datasetId'])
        cursor = page.get('nextCursor')
        if cursor is None:
            break
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError('registered_empty_tail_invalid_catalog_cursor')
        seen.add(cursor)
    else:
        raise ValueError('registered_empty_tail_catalog_page_limit')
    if len(matches) != 1:
        raise ValueError('registered_empty_tail_source_identity_ambiguous')
    source = matches[0]
    asset = source.get('assetClass')
    instrument = source.get('instrumentId')
    if (source.get('symbol') != symbol or source.get('timeframe') != timeframe
            or not isinstance(asset, str) or instrument != f'{asset}.{symbol}'
            or source.get('datasetId') != f'bars:{instrument}:{timeframe}:raw'):
        raise ValueError('registered_empty_tail_source_identity_mismatch')
    sources[key] = source
    return source


async def registered_source_start_limits(client, request, datasets, source_bindings, *, sources):
    """Bound optional acquisition hints; actual compiled warmup remains strict."""
    if (not ordinary_bound_read(request) or not source_bindings
            or not callable(getattr(client, 'source_bindings_catalog', None))):
        return {}
    result = {}
    for symbol, timeframe in datasets:
        binding = source_bindings.get(f'{symbol}|{timeframe}')
        if not binding:
            continue
        source = await _bound_source(client, symbol, timeframe, binding, sources)
        lower, upper = instant(source['start']), instant(source['endExclusive'])
        if source.get('assetClass') in {'stock', 'etf'} and lower <= request.start_time < upper:
            result[(symbol, timeframe)] = lower
    return result


async def registered_empty_tail_plan(client, request, datasets, starts, ends, source_bindings, *, sources=None):
    execution = getattr(request, 'execution', None)
    context = getattr(request, 'worker_context', None) or {}
    from ati_shared_sdk.common.market_data.preparation import request_uses_no_overnight_risk
    risk_calendar = request_uses_no_overnight_risk(request)
    ordinary = ordinary_bound_read(request)
    selected = getattr(execution, 'marketSession', None)
    rth = selected == 'RTH' and (context.get('__cloudStudyOperationId__') or ordinary and risk_calendar)
    sip = ordinary and not risk_calendar and selected in {None, 'ETH'}
    if (not source_bindings or not callable(getattr(client, 'source_bindings_catalog', None))
            or getattr(execution, 'flatten_at_end', None) is not True or not (rth or sip)):
        return {}
    sources = {} if sources is None else sources
    result = {}
    for symbol, timeframe in datasets:
        key = f'{symbol}|{timeframe}'
        binding = source_bindings.get(key)
        if not binding:
            raise ValueError('registered_empty_tail_unbound_input')
        source = await _bound_source(client, symbol, timeframe, binding, sources)
        read_start, read_end = starts.get((symbol,timeframe),request.start_time), ends.get((symbol,timeframe),request.end_time)
        if read_end <= instant(source['endExclusive']):
            # No suffix lies outside this exact registered source. Its native
            # query still enforces the full window, file bytes and coverage;
            # an equity-only empty-tail proof must not reject in-bounds futures.
            continue
        if source.get('assetClass') not in {'stock', 'etf'}:
            raise ValueError('registered_empty_tail_source_identity_mismatch')
        if rth:
            proof = prove_empty_tail(source, dataset_key=key, logical_start=request.start_time,
                logical_end=request.end_time, read_start=read_start, read_end=read_end)
        else:
            lower, upper = instant(source['start']), instant(source['endExclusive'])
            if read_end <= upper:
                continue
            if not lower <= read_start <= request.start_time < request.end_time or read_end != request.end_time:
                raise ValueError('registered_empty_tail_uncovered_warmup_or_dependency')
            from ati_shared_sdk.common.market_data.alpaca_source_clock import required_source_sessions
            required, clock = required_source_sessions(source, request.start_time, request.end_time, read_start)
            if not required or any(row['sessionClose'] > request.end_time for row in required):
                raise ValueError('registered_empty_tail_partial_or_empty_session')
            last = max(row['sessionClose'] for row in required)
            if not read_start < last <= upper < request.end_time:
                raise ValueError('registered_empty_tail_missing_required_session')
            proof = RegisteredEmptyTail(key, source['sourceVersionId'], lower.isoformat(), upper.isoformat(),
                request.start_time.isoformat(), request.end_time.isoformat(), read_start.isoformat(),
                upper.isoformat(), last.isoformat(), tuple(row['date'] for row in required),
                schema_version='registered-source-clock-tail.v1', source_clock=clock)
        if proof is not None:
            result[(symbol,timeframe)] = proof
    return result
