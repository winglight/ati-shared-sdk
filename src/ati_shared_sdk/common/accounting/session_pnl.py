"""Combine already-attributed USD session results for a frozen portfolio scope."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext


ZERO = Decimal(0)


def _require_cash(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError('Session cash must be a finite decimal in USD')


@dataclass(frozen=True)
class SessionPnl:
    known_net: Decimal
    net: Decimal | None

    def __post_init__(self) -> None:
        _require_cash(self.known_net)
        if self.net is not None:
            _require_cash(self.net)
            if self.net != self.known_net:
                raise ValueError('A complete session must equal its known subtotal')

    @classmethod
    def from_marks(
        cls, *, realized: Decimal | None, previous_mark: Decimal | None,
        closing_mark: Decimal | None, trading_costs: Decimal | None,
    ) -> 'SessionPnl':
        values = (realized, closing_mark, previous_mark, trading_costs)
        for value in values:
            if value is not None:
                _require_cash(value)
        # The opening and closing marks must both be known before attributing
        # their difference to one day. One mark alone is not a gain or a loss.
        with localcontext() as arithmetic:
            arithmetic.prec = 160
            change = ZERO if previous_mark is None or closing_mark is None else closing_mark - previous_mark
            known = (realized or ZERO) + change - (trading_costs or ZERO)
        return cls(known, None if None in values else known)


@dataclass(frozen=True)
class SessionSeries:
    # The caller supplies a pinned deployment/version identity, or a historical
    # case identity. Account and environment are verified by the source reader.
    source_id: str
    planned_days: Sequence[date]
    results: Mapping[date, SessionPnl]


@dataclass(frozen=True)
class PortfolioDay:
    day: date
    trading: SessionPnl
    operating_cost: Decimal | None
    after_all_costs: Decimal | None
    incomplete_sources: tuple[str, ...]


@dataclass(frozen=True)
class DailyPortfolioPnl:
    days: tuple[PortfolioDay, ...]
    known_net: Decimal
    net: Decimal | None
    operating_cost: Decimal | None
    after_all_costs: Decimal | None
    average_net: Decimal | None
    average_after_all_costs: Decimal | None
    incomplete_days: int
    missing_operating_cost_days: int


def daily_portfolio_pnl(
    series: Sequence[SessionSeries], operating_costs: Mapping[date, Decimal],
) -> DailyPortfolioPnl:
    """Count the union of planned sessions once and keep missing evidence visible.

    Each included series supplies at most one current observation per session.
    A planned session without an observation remains partial. A source with no
    scheduled activity that day does not add a second session or a missing row.
    An explicit zero cost is evidence of zero; an absent cost is unknown.
    """
    by_day: dict[date, dict[str, SessionPnl | None]] = defaultdict(dict)
    source_ids = set()
    for source in series:
        planned = set(source.planned_days)
        if not source.source_id or source.source_id in source_ids:
            raise ValueError('Report sources require distinct identities')
        if len(planned) != len(source.planned_days) or source.results.keys() - planned:
            raise ValueError('Results must match the unique planned session dates')
        source_ids.add(source.source_id)
        for day in planned:
            by_day[day][source.source_id] = source.results.get(day)

    if operating_costs.keys() - by_day.keys():
        raise ValueError('Operating costs must be allocated to planned sessions')
    for cost in operating_costs.values():
        _require_cash(cost)
        if cost < 0:
            raise ValueError('An operating expense cannot be negative')

    with localcontext() as arithmetic:
        arithmetic.prec = 160
        days = []
        for day, contributions in sorted(by_day.items()):
            known = sum((row.known_net for row in contributions.values() if row is not None), ZERO)
            missing = tuple(sorted(key for key, row in contributions.items() if row is None or row.net is None))
            cost = operating_costs.get(day)
            days.append(PortfolioDay(day, SessionPnl(known, None if missing else known), cost,
                                     known - cost if not missing and cost is not None else None, missing))
        total = sum((row.trading.known_net for row in days), ZERO)
        incomplete = sum(bool(row.incomplete_sources) for row in days)
        missing_costs = sum(row.operating_cost is None for row in days)
        net = None if incomplete else total
        cost_total = None if missing_costs else sum(operating_costs.values(), ZERO)
        all_costs = net - cost_total if net is not None and cost_total is not None else None
        count = len(days)
        return DailyPortfolioPnl(tuple(days), total, net, cost_total, all_costs,
                                 net / count if count and net is not None else None,
                                 all_costs / count if count and all_costs is not None else None,
                                 incomplete, missing_costs)
