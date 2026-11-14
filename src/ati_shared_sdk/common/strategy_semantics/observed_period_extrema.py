"""Day/week grouping from the current input bar, without source-identity gates.

This is an explicitly configured calendar grouping assumption, not a claim about
provider/exchange sessions. It never reads an HTF bar or changes observed prices.
"""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from .level_events import (_config, _checkpoint, _bar, _stamp, _minutes,
                           _check_extrema, _extrema, _update, _emit)

CONFIG_SPEC = {
 'period': {'type':'enum','default':'day','values':['day','week']},
 'timezone': {'type':'string','default':'UTC'},
 'timeField': {'type':'enum','default':'auto','values':['auto','start','timestamp','end']},
 'dayBoundary': {'type':'string','default':'00:00'},
 'weekStartsOn': {'type':'integer','default':0,'minimum':0,'maximum':6},
 'highKind': {'type':'string','default':'PH'},
 'lowKind': {'type':'string','default':'PL'},
 'emitEvents': {'type':'boolean','default':True},
 'sourceClass': {'type':'integer','default':3,'minimum':0,'maximum':1000000},
}
OUTPUTS = ('levelEvents', 'periodGrouping')
VERSION = '2.0.0'
DESCRIPTION = 'Group actual current-bar times into configured day/week periods. Auto prefers start, then timestamp/end; UTC midnight/Monday defaults are explicit grouping assumptions, not provider/exchange identity. No source-authority binding required.'
DESCRIPTION_ZH = '按实际当前bar时刻及显式配置做日周分组。auto优先start，其次timestamp/end；默认UTC午夜/周一是明确分组假设，不是来源或交易所身份，不要求authority绑定。'
GROUPING_CONTRACT = {'basis':'input_bar_time', 'sourceAuthorityRequired':False,
                     'autoFieldOrder':['start','timestamp','end'], 'defaultTimezone':'UTC',
                     'defaultDayBoundary':'00:00', 'weekStartEncoding':'Monday=0 through Sunday=6',
                     'boundaryDstPolicy':'first_occurrence_shift_forward_by_gap',
                     'noUnobservedPeriodFill':True, 'noPriceModification':True}



def configuration(raw):
    config = _config(raw, CONFIG_SPEC)
    # level_events' scalar validator has no enum case; keep this exact allowlist.
    for name in ('period', 'timeField'):
        if config[name] not in CONFIG_SPEC[name]['values']:
            raise ValueError(f'invalid observed-period {name}')
    if any(len(config[name]) > 128 for name in ('highKind', 'lowKind')):
        raise ValueError('observed-period event kind is too long')
    ZoneInfo(config['timezone'])
    _minutes(config['dayBoundary'])
    return config


def _boundary_instant(day, zone, minutes):
    """One boundary per civil date, even during a repeated/missing wall hour.

    Ambiguous boundary: first absolute occurrence. Missing boundary: move by
    the timezone gap (02:30 -> 03:30 for a one-hour spring gap). This is a
    grouping policy only; no missing market bar is ever synthesized.
    """
    wall = datetime.combine(day, time(minutes // 60, minutes % 60))
    choices = [wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
               for fold in (0, 1)]
    valid = [instant for instant in choices
             if instant.astimezone(zone).replace(tzinfo=None) == wall]
    if valid:
        return min(valid)
    forward = [instant for instant in choices
               if instant.astimezone(zone).replace(tzinfo=None) > wall]
    if not forward:
        raise ValueError('unable to resolve configured civil boundary')
    return min(forward)


def _identity(row, config):
    fields = ('start', 'timestamp', 'end') if config['timeField'] == 'auto' else (config['timeField'],)
    field = next((field for field in fields if row.get(field) is not None), None)
    if field is None:
        raise ValueError('observed-period grouping requires an actual bar timestamp')
    instant = _stamp(row[field])
    # Check only actual time ordering; no provider/calendar admission is added.
    if row.get('start') is not None and row.get('end') is not None:
        if _stamp(row['start']) >= _stamp(row['end']):
            raise ValueError('invalid observed bar interval')
    known_at = row.get('availableAt') or row.get('end') or row.get('timestamp')
    if known_at is not None and instant > _stamp(known_at):
        raise ValueError('grouping instant is after the observed bar availability')
    zone = ZoneInfo(config['timezone'])
    local = instant.astimezone(zone)
    day = local.date()
    if instant < _boundary_instant(day, zone, _minutes(config['dayBoundary'])):
        day -= timedelta(days=1)
    if config['period'] == 'week':
        day -= timedelta(days=(day.weekday() - config['weekStartsOn']) % 7)
    return day.isoformat(), field


def scan_observed_period_extrema(rows, config, checkpoint=None):
    config = configuration(config)
    cp = _checkpoint('observed_period_extrema.v2', config, checkpoint)
    result = []
    for row in rows:
        key, stamp, index, high, low, events, data = _bar(row, cp['partitions'])
        identity, field = _identity(row, config)
        if data is not None:
            if not isinstance(data, dict) or set(data) != {'identity', 'extrema'}:
                raise ValueError('invalid observed-period state')
            if not isinstance(data['identity'], str):
                raise ValueError('invalid restored grouping identity')
            # Keys are derived ISO dates; validate instead of trusting malformed state.
            from datetime import date
            if date.fromisoformat(data['identity']).isoformat() != data['identity']:
                raise ValueError('invalid restored grouping date')
            if identity < data['identity']:
                raise ValueError('observed-period grouping clock moved backwards')
            data['extrema'] = _check_extrema(data['extrema'], index - 1)
        if data is None or identity != data['identity']:
            if data is not None and config['emitEvents']:
                _emit(events, data['extrema'], config['sourceClass'], config['highKind'], config['lowKind'])
            data = {'identity':identity, 'extrema':_extrema(high, low, index)}
        else:
            _update(data['extrema'], high, low, index)
        cp['partitions'][key] = {'timestamp':stamp.isoformat(), 'index':index, 'data':data}
        result.append({**row, 'barIndex':index, 'levelEvents':events,
                       'periodGrouping':{'schemaVersion':'observedPeriodGrouping.v1',
                            'basis':'input_bar_time', 'period':config['period'],
                            'groupKey':identity, 'timeFieldUsed':field,
                            'timezone':config['timezone'], 'dayBoundary':config['dayBoundary'],
                            'weekStartsOn':config['weekStartsOn'],
                            'boundaryDstPolicy':'first_occurrence_shift_forward_by_gap',
                            'isSourceProvidedIdentity':False, 'isExchangeCalendar':False}})
    return result, cp
