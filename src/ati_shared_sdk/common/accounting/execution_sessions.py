"""Attribute ordinary order executions to frozen USD trading sessions."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, localcontext

from .performance import PerformanceLedger
from .pnl import Position, UnrealizedPnlCalculator
from .session_pnl import ZERO, SessionPnl, SessionSeries


@dataclass(frozen=True)
class ExecutionSession:
    day: date
    opens_at: datetime
    closes_at: datetime

    def __post_init__(self) -> None:
        if (self.opens_at.utcoffset() is None or self.closes_at.utcoffset() is None
                or self.opens_at >= self.closes_at):
            raise ValueError('Expected a timezone-aware trading session')


@dataclass(frozen=True)
class ClosingPrice:
    price: Decimal
    as_of: datetime

    def __post_init__(self) -> None:
        if not self.price.is_finite() or self.price <= 0 or self.as_of.utcoffset() is None:
            raise ValueError('Expected a positive price and a timezone-aware observation')


def ledger_session_series(
    ledger: PerformanceLedger, *, source_id: str, owner: str, version_id: int,
    sessions: Sequence[ExecutionSession], complete_days: set[date],
    closing_prices: Mapping[date, Mapping[str, ClosingPrice]],
    opening_mark: Decimal | None = None,
) -> SessionSeries:
    """Use verified closing observations and the ordinary ledger's original lot links.

    The ledger has already deduplicated native executions and allocated partial
    fills. Its events can share one native execution ID across several lot
    slices, so this projection consumes every attributed slice. It sums only
    the selected strategy version in the already account-scoped ledger.
    """
    if owner in {'', 'MANUAL', 'UNKNOWN'} or not isinstance(version_id, int) or isinstance(version_id, bool):
        raise ValueError('Expected an owned ordinary strategy version')
    if any(a.day >= b.day or a.closes_at >= b.opens_at for a, b in zip(sessions, sessions[1:])):
        raise ValueError('Trading sessions must be ordered and disjoint')
    planned = tuple(session.day for session in sessions)
    if not sessions:
        return SessionSeries(source_id, planned, {})

    def possibly_in_scope(event):
        return event.get('owner') == owner and event.get('versionId') in (version_id, None)

    events = iter(event for event in ledger.events if possibly_in_scope(event))
    event = next(events, None)
    issues = [issue for issue in ledger.issues if possibly_in_scope(issue) or issue.get('owner') is None]
    positions: dict[str, tuple[str, Position]] = {}
    results = {}
    inventory_unknown = False
    last_close = None
    calculator = UnrealizedPnlCalculator()

    def apply_execution(event):
        if event.get('currency') != 'USD' or event.get('gross') is None:
            return False
        instrument, quantity = event['instrument'], event['qty']
        if entry_id := event.get('entryId'):
            if entry_id not in positions:
                return False
            original_instrument, position = positions[entry_id]
            if original_instrument != instrument or abs(position.quantity) < quantity:
                return False
            position.quantity += -quantity if position.quantity > 0 else quantity
            if not position.quantity:
                del positions[entry_id]
        elif event['id'] not in positions:
            signed = quantity if event['side'] in {'BUY', 'BOT'} else -quantity
            positions[event['id']] = instrument, Position(signed, event['price'], event['multiplier'])
        else:
            return False
        return True

    with localcontext() as arithmetic:
        arithmetic.prec = 160
        # Executions preceding the first reporting window establish the opening
        # inventory but never contribute cashflows to the selected report.
        while event is not None and event['at'] < sessions[0].opens_at:
            inventory_unknown |= event.get('versionId') is None or not apply_execution(event)
            event = next(events, None)
        previous = opening_mark if positions or inventory_unknown else ZERO
        for session in sessions:
            realized = fees = ZERO
            cash_partial = session.day not in complete_days
            while event is not None and event['at'] <= session.closes_at:
                if event['at'] < session.opens_at:
                    # An execution in a gap cannot silently disappear from the
                    # period or use a different venue's trading day.
                    inventory_unknown = True
                elif event.get('versionId') is None:
                    # The deployment is known, but this lot cannot be attributed to a version.
                    inventory_unknown = True
                elif apply_execution(event):
                    realized += event['gross']
                    fees += event['fee'] or ZERO
                    cash_partial |= event['fee'] is None
                else:
                    inventory_unknown = True
                event = next(events, None)

            for issue in issues:
                at = issue.get('at')
                if at is not None and at > session.closes_at:
                    continue
                if issue.get('code') in {'PENDING_FEES', 'FEE_CURRENCY_OR_AMOUNT_UNSUPPORTED'}:
                    cash_partial |= at is None or (last_close is None and at >= session.opens_at or
                                                  last_close is not None and at > last_close)
                else:
                    inventory_unknown = True

            marks = closing_prices.get(session.day, {})
            closing = None if inventory_unknown or session.day not in complete_days else ZERO
            if closing is not None:
                for instrument, position in positions.values():
                    mark = marks.get(instrument)
                    if mark is None or mark.as_of != session.closes_at:
                        closing = None
                        break
                    closing += calculator.compute(position, mark.price)
            result = SessionPnl.from_marks(realized=realized, previous_mark=previous,
                                           closing_mark=closing, trading_costs=fees)
            results[session.day] = SessionPnl(result.known_net, None) if cash_partial else result
            previous, last_close = closing, session.closes_at
    return SessionSeries(source_id, planned, results)
