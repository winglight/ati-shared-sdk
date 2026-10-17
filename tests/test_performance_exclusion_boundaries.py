from copy import deepcopy
from decimal import Decimal

from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from test_performance_matched_reporting import fill, link


def report(ledger, **kwargs):
    return ledger.snapshot(reporting_policy="paper_matched_only", **kwargs)


def test_read_model_same_execution_id_across_accounts_never_blends_quantity():
    models = []
    for account, qty, matched in [('PRIVATE_A', 3, 1), ('PRIVATE_B', 7, 2)]:
        rows = [fill(1, 'BUY', 'OPEN', qty=qty), fill(2, 'SELL', 'CLOSE', qty=matched, links=[link(1, matched)])]
        for row in rows:
            row['account'] = account
        models.append(PerformanceLedger(rows).to_read_model())
    model = deepcopy(models[0])
    for field in ('events', 'issues', 'rounds'):
        model[field] = [row for part in models for row in part[field]]
    ledger = PerformanceLedger.from_read_model(model)
    result = report(ledger)
    exclusions = result['reportingScope']['exclusions']
    assert [(x['fillQuantity'], x['quantity']) for x in exclusions] == [('3', '2'), ('7', '5')]
    assert all('account' not in x for x in exclusions)
    assert all('PRIVATE_' not in str(x) for x in exclusions)


def test_partial_fills_and_multi_owner_close_preserve_original_execution_size():
    rows = [fill(1, 'BUY', 'OPEN', owner='owner-A', qty='1.5', strategy_name='A'),
            fill(2, 'BUY', 'OPEN', owner='owner-B', qty='2.25', strategy_name='B'),
            fill(3, 'SELL', 'CLOSE', owner='owner-C', qty='2', strategy_name='C', links=[link(1, '1.5'), link(2, '2.25')]),
            fill(4, 'SELL', 'CLOSE', owner='owner-C', qty='3', strategy_name='C', links=[link(1, '1.5'), link(2, '2.25')])]
    rows[2]['order_id'] = rows[3]['order_id'] = 'same-order'
    result = report(PerformanceLedger(rows), owners={'owner-C'})
    item, = result['reportingScope']['exclusions']
    assert item['fillId'] == 'fill-4'
    assert Decimal(item['fillQuantity']) == Decimal('3')
    assert Decimal(item['quantity']) == Decimal('1.25')
    assert item['strategyName'] == 'C'


def test_reversal_total_includes_closing_slice_and_open_residue():
    ledger = PerformanceLedger([fill(1, 'BUY', 'OPEN', qty='1.25'), fill(2, 'SELL', qty='3.5')])
    result = report(ledger)
    item, = result['reportingScope']['exclusions']
    assert item['reason'] == 'UNMATCHED_OPENING_REMAINDER'
    assert Decimal(item['fillQuantity']) == Decimal('3.5')
    assert Decimal(item['quantity']) == Decimal('2.25')


def test_missing_owner_and_strategy_falls_back_without_guessing():
    for extra in ({}, {'order_source': 'manual'}):
        ledger = PerformanceLedger([fill(1, 'BUY', 'OPEN', owner=None, **extra)])
        item, = report(ledger)['reportingScope']['exclusions']
        assert item['strategyName'] is None
        assert item['versionId'] is None
        assert item['owner'] in {'MANUAL', 'UNATTRIBUTED'}
