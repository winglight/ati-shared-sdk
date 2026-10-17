"""Observed initial stop risk, distinct from realized PnL or portfolio risk."""
from math import isfinite


VERSION = 'initial-stop-risk.v1'


def _positive(value):
    return type(value) in (int, float) and isfinite(value) and value > 0


def closed_lot_risk(position, point_value):
    # The SDK keeps these initial fields immutable as a trailing stop moves.
    # Do not substitute the final stop or reconstruct risk from realized loss.
    risk = getattr(getattr(position, 'ee_context', None), 'risk', None)
    stop = getattr(risk, 'initial_stop_price', None)
    points = getattr(risk, 'initial_risk_points', None)
    quantity = position.quantity
    known = _positive(points) and _positive(quantity) and _positive(point_value)
    return {'schemaVersion': VERSION, 'basis': 'CLOSED_LOT_QUANTITY',
            'state': 'OBSERVED' if known else 'UNKNOWN',
            'initialStopPrice': stop if type(stop) in (int, float) and isfinite(stop) else None,
            'initialRiskPoints': points if known else None,
            'initialRiskAmount': points * quantity * point_value if known else None}


def summarize_stop_risk(trades):
    observed = []
    for trade in trades:
        item = getattr(trade, 'initial_stop_risk', None)
        if (isinstance(item, dict) and item.get('schemaVersion') == VERSION
                and item.get('state') == 'OBSERVED'
                and _positive(item.get('initialRiskPoints'))
                and _positive(item.get('initialRiskAmount')) and _positive(trade.quantity)):
            observed.append((trade.quantity, item['initialRiskPoints'], item['initialRiskAmount']))
    count = len(observed)
    quantity = sum(row[0] for row in observed)
    return {'schemaVersion': VERSION, 'basis': 'CLOSED_LOT_QUANTITY',
            'state': 'COMPLETE' if count and count == len(trades) else 'PARTIAL' if count else 'UNKNOWN',
            'closedLots': len(trades), 'observedLots': count, 'unknownLots': len(trades) - count,
            'meanInitialRiskPoints': sum(q * p for q, p, _ in observed) / quantity if quantity else None,
            'meanInitialRiskAmount': sum(row[2] for row in observed) / count if count else None,
            'maxInitialRiskAmount': max((row[2] for row in observed), default=None),
            'interpretation': 'DESCRIPTIVE_NOT_PAIRED_ENTRIES_OR_PORTFOLIO_RISK',
            'includesGapSlippageAndFees': False}

