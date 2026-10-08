"""Reconstruct versioned public lifecycle cash without private account identities."""

from types import SimpleNamespace as N
from zoneinfo import ZoneInfo

from .canonical import decimal_value as D, utc_datetime
from .errors import require
from .round_cashflows import project_execution_cashflows


def lifecycle_projection(details, selection, actions):
    fills = {fill.fill_id: fill for fill in details.actual_fills}
    require(len(fills) == len(details.actual_fills), 'SAMPLE_FILL_MISMATCH',
            'Lifecycle samples retain one current revision per option execution.')
    effects, retired, delivered = [], {}, {}
    activities = set()
    for effect in details.lifecycle_effects:
        identity = (effect.source, effect.activity_id)
        require(identity not in activities and (effect.effective_at is None) != (effect.effective_date is None),
                'SAMPLE_LIFECYCLE_MISMATCH', 'Return one current native activity and its original time precision.')
        activities.add(identity)
        attributed = set()
        for item in effect.attributions:
            opening = fills.get(item.opening_fill_id)
            require(opening is not None and not opening.is_bust and actions[opening.order_group_id] == 'OPEN'
                    and (item.leg_id, item.contract_id) == (opening.leg_id, opening.contract_id)
                    and item.opening_fill_id not in attributed,
                    'SAMPLE_LIFECYCLE_MISMATCH', 'Native retirement must reference its actual opening execution once.')
            attributed.add(item.opening_fill_id)
            direction = 1 if opening.side == 'BUY' else -1
            quantity = -direction * item.signed_option_contracts_delta
            require(quantity > 0 and (effect.kind != 'EXERCISE' or direction > 0)
                    and (effect.kind != 'ASSIGNMENT' or direction < 0),
                    'SAMPLE_LIFECYCLE_MISMATCH', 'Retirement must reduce its original owned option direction.')
            retired[item.opening_fill_id] = retired.get(item.opening_fill_id, 0) + quantity
            require(retired[item.opening_fill_id] <= opening.contracts,
                    'SAMPLE_LIFECYCLE_MISMATCH', 'Native retirements exceed this opening execution.')
            key = (*identity, item.opening_fill_id)
            delivered[key] = item.delivered_shares
            require(effect.kind != 'EXPIRATION' or item.delivered_shares == 0 and D(item.cash_delta) == 0,
                    'SAMPLE_LIFECYCLE_MISMATCH', 'Expiry cannot invent delivery or cash.')
        effects.append(effect)
    exits, closed, exit_ids, execution_ids, fill_ids = [], {}, set(), {fill.broker_execution_id for fill in fills.values()}, set(fills)
    for exit in details.delivery_exits:
        key = (exit.source, exit.activity_id, exit.opening_fill_id)
        shares = delivered.get(key, 0)
        require(exit.exit_id not in exit_ids and shares != 0 and exit.side == ('SELL' if shares > 0 else 'BUY'),
                'SAMPLE_DELIVERY_MISMATCH', 'Stock exit must reduce one attributed native delivery.')
        exit_ids.add(exit.exit_id)
        for fill in exit.executions:
            require(fill.fill_id not in fill_ids and fill.broker_execution_id not in execution_ids
                    and (fill.fee_cash is None) == (fill.fee_status == 'UNKNOWN'),
                    'SAMPLE_DELIVERY_MISMATCH', 'Stock executions must be unique with explicit fee quality.')
            fill_ids.add(fill.fill_id)
            execution_ids.add(fill.broker_execution_id)
            closed[key] = closed.get(key, 0) + fill.quantity
        require(closed.get(key, 0) <= abs(shares), 'SAMPLE_DELIVERY_MISMATCH', 'Stock exits exceed attributed shares.')
        exits.append(N(lot=N(signed_delivered_shares=shares), executions=exit.executions, phase='SETTLED'))
    balances = [N(signed_remaining_shares=(1 if shares > 0 else -1) * (abs(shares)-closed.get(key, 0)),
                  reserved_close_shares=0) for key, shares in delivered.items() if shares]
    balances.append(N(signed_remaining_shares=0, reserved_close_shares=details.delivery_reserved_shares))
    projection = project_execution_cashflows(details.actual_fills, details.fee_revisions, actions=actions,
        lifecycle_effects=effects, delivery_exits=exits, delivery_lots=balances)
    if details.pending_delivery_exit:
        from dataclasses import replace
        projection = replace(projection, delivery_flat=False)
    return projection


def validate_lifecycle_sample(sample, projection):
    require((D(sample.option_exit_cashflow), D(sample.lifecycle_cashflow), D(sample.delivery_exit_cashflow),
             sample.stock_fill_count, sample.closed_stock_shares) ==
            (projection.option_exit_cashflow, projection.lifecycle_cashflow, projection.delivery_exit_cashflow,
             projection.stock_fill_count, projection.closed_stock_shares),
            'CASHFLOW_MISMATCH', 'Lifecycle cash components must match actual attributed facts.')
    require(sample.status == 'CLOSED' or sample.net_pnl is None,
            'CASHFLOW_MISMATCH', 'Unfinished lifecycle rounds cannot report realized net profit.')
    if sample.status == 'CLOSED':
        require(projection.delivery_flat and not any(projection.quantities.values()),
                'SAMPLE_NOT_FLAT', 'Closed rounds require flat option and delivery quantities with no pending exits.')
        require((sample.closed_at, sample.closed_ny_date) == (projection.closing_at, projection.closing_ny_date)
                and sample.closed_ny_date >= utc_datetime(sample.opened_at).astimezone(ZoneInfo('America/New_York')).date().isoformat(),
                'SAMPLE_TIME_MISMATCH', 'Closure must retain the final actual time or native date precision.')
