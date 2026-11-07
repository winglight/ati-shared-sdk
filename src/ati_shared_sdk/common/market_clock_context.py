"""Pure closed-bar clock, independent of execution/position/pending state.

No current-time reads, calendar synthesis, history filling or ledger snapshots.
The input FeatureFrame contract labels timestamps by the fixed bar's start.
"""
from collections.abc import Mapping, Sequence
from datetime import timedelta
from numbers import Real
from zoneinfo import ZoneInfo

from .workflow_timeframes import normalize_workflow_timeframe_token, require_fixed_bar_timeframe_seconds

MARKET_CLOCK_VERSION = 'bar_clock.v1'
MARKET_CLOCK_TIMEZONE = 'America/New_York'
MARKET_CLOCK_FEATURES = frozenset({
    'marketLocalDate', 'marketBarStartTime', 'marketBarCloseTime',
    'marketTimestampEpoch', 'marketBarEndEpoch', 'marketLocalWeekday',
})


def validate_market_clock_config(value):
    if (not isinstance(value, Mapping) or set(value) != {'version', 'timezone'}
            or value.get('version') != MARKET_CLOCK_VERSION
            or value.get('timezone') != MARKET_CLOCK_TIMEZONE):
        raise ValueError('market_clock_context_invalid')
    return value


def project_market_clock_rows(rows: Sequence[Mapping], config):
    from .strategy_semantics.feature_frame import parse_utc_timestamp
    validate_market_clock_config(config)
    zone = ZoneInfo(config['timezone'])
    output = []
    for source in rows:
        row = dict(source)
        flags = [row[key] for key in ('is_closed', 'isClosed') if key in row]
        if not flags or any(flag is not True for flag in flags):
            raise ValueError('market_clock_closed_bar_required')
        # Canonical feature rows are start-labelled; reject contradictory hints.
        for key in ('timestampRole', 'timestampLabel', 'clockLabel'):
            if key in row and row[key] not in ('start', 'bar_start'):
                raise ValueError('market_clock_start_label_required')
        start = parse_utc_timestamp(row.get('timestamp'), path='marketClock.timestamp')
        seconds = require_fixed_bar_timeframe_seconds(row.get('timeframe'))
        end = start + timedelta(seconds=seconds)
        for key, expected in (('start', start), ('end', end)):
            if key in row and parse_utc_timestamp(row[key], path=f'marketClock.{key}') != expected:
                raise ValueError('market_clock_interval_mismatch')
        local = start.astimezone(zone)
        projected = {
            'marketLocalDate': local.date().isoformat(),
            'marketBarStartTime': local.time().isoformat(timespec='seconds'),
            'marketBarCloseTime': end.astimezone(zone).time().isoformat(timespec='seconds'),
            'marketTimestampEpoch': start.timestamp(),
            'marketBarEndEpoch': end.timestamp(),
            'marketLocalWeekday': local.isoweekday(),
        }
        for key, expected in projected.items():
            if key in row:
                actual = row[key]
                if isinstance(expected, (float, int)):
                    # Numeric equality does not admit bool, truncation or NaN.
                    valid = not isinstance(actual, bool) and isinstance(actual, Real) and actual == expected
                else:
                    valid = type(actual) is str and actual == expected
                if not valid:
                    raise ValueError('market_clock_reserved_field_conflict')
        row.update(projected)
        output.append(row)
    return output


def market_clock_partition_scope(rows, config):
    """Retain original partitionBy but prohibit asset/TF changes across chunks."""
    validate_market_clock_config(config)
    scopes = {(str(row.get('symbol')), normalize_workflow_timeframe_token(row.get('timeframe'))) for row in rows}
    if len(scopes) != 1:
        raise ValueError('market_clock_partition_scope_mismatch')
    symbol, timeframe = next(iter(scopes))
    if not symbol or symbol == 'None' or not timeframe:
        raise ValueError('market_clock_partition_scope_mismatch')
    return {'symbol': symbol, 'timeframe': timeframe, **dict(config)}
