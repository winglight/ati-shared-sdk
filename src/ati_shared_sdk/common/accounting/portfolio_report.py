"""Read-only portfolio statement from an explicit, versioned evidence bundle."""

import argparse
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path

from .execution_sessions import ClosingPrice, ExecutionSession, ledger_session_series
from .performance import PerformanceLedger
from .session_pnl import SessionPnl, SessionSeries, daily_portfolio_pnl


def _amount(value):
    if not isinstance(value, str):
        raise ValueError('Portfolio evidence cash values must be decimal strings')
    value = Decimal(value)
    if not value.is_finite():
        raise ValueError('Portfolio evidence cash values must be finite')
    return value


def _optional_amount(value):
    return None if value is None else _amount(value)


def _ordinary(source):
    payload = source['ledger']
    ledger = PerformanceLedger.from_read_model(payload)
    # Orders can include the persisted account fingerprint in its export.
    # Verify it against the selected account, never join by ticker or nickname.
    expected = source['account_fingerprint']
    observed = payload.get('accountScope') or {}
    if observed.get('fingerprint') != expected or not observed.get('adapterId') or not expected:
        raise ValueError('Ordinary ledger differs from the frozen account scope')
    if any(event['adapter'] != observed['adapterId'] or not event['account']
           or hashlib.sha256(event['account'].encode()).hexdigest() != expected for event in ledger.events):
        raise ValueError('Ordinary ledger contains executions outside the frozen account scope')

    sessions = [ExecutionSession(date.fromisoformat(row['day']), datetime.fromisoformat(row['opens_at']),
                                 datetime.fromisoformat(row['closes_at'])) for row in source['sessions']]
    marks = {date.fromisoformat(day): {key: ClosingPrice(_amount(mark['price']), datetime.fromisoformat(mark['as_of']))
                                     for key, mark in values.items()} for day, values in source['closing_prices'].items()}
    return ledger_session_series(ledger, source_id=source['source_id'], owner=source['owner'],
        version_id=source['version_id'], sessions=sessions,
        complete_days=set(map(date.fromisoformat, source['observed_days'])),
        closing_prices=marks, opening_mark=_optional_amount(source.get('opening_mark')))


def _options(source):
    dates = tuple(map(date.fromisoformat, source['planned_days']))
    values = {}
    for observation in source['observations']:
        day = date.fromisoformat(observation['day'])
        if day in values:
            raise ValueError('Option observations must contain only the current revision per session')
        values[day] = SessionPnl(_amount(observation['known_net_cash']), _optional_amount(observation['net_cash']))
    return SessionSeries(source['source_id'], dates, values)


def report(bundle):
    if bundle['schema'] != 'ati.portfolio-evidence/v1' or not bundle['portfolio_id']:
        raise ValueError('Expected an identified portfolio evidence bundle')
    environment = bundle['environment']
    if environment not in {'HISTORICAL', 'PAPER', 'LIVE'}:
        raise ValueError('Portfolio evidence requires one declared environment')
    ordinary, options = bundle['ordinary'], bundle['options']
    if not ordinary or not options or any(row['environment'] != environment for row in (*ordinary, *options)):
        raise ValueError('Both trading domains must match the portfolio environment')
    ordinary_scopes = {(source['account_fingerprint'], source['owner'], source['version_id']) for source in ordinary}
    option_scopes = {(source['account_fingerprint'], source['strategy_version']) for source in options}
    if len(ordinary_scopes) != len(ordinary) or len(option_scopes) != len(options):
        raise ValueError('Portfolio inputs contain the same strategy scope more than once')
    if any(not account or not version for account, version in option_scopes):
        raise ValueError('Option session results require a frozen account and strategy version')

    series = [*map(_ordinary, ordinary), *map(_options, options)]
    costs = {date.fromisoformat(day): _amount(value) for day, value in bundle['operating_costs'].items()}
    result = daily_portfolio_pnl(series, costs)
    return {'schema': 'ati.portfolio-session-pnl/v1', 'portfolio_id': bundle['portfolio_id'],
            'environment': environment, 'basis': 'SUPPLIED_RETAINED_EVIDENCE', 'currency': 'USD',
            'target_average_trading_net': Decimal(200),
            'meets_target': None if result.average_net is None else result.average_net >= Decimal(200),
            'planned_days': len(result.days), **asdict(result)}


def _unique_json(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Portfolio evidence contains duplicate JSON fields')
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence', type=Path)
    args = parser.parse_args()
    wire = args.evidence.read_bytes()
    bundle = json.loads(wire, object_pairs_hook=_unique_json)
    statement = report(bundle)
    statement['evidence_sha256'] = hashlib.sha256(wire).hexdigest()
    print(json.dumps(statement, default=str, sort_keys=True, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
