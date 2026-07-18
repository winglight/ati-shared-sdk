"""Deterministic futures contract resolution shared by backfill services."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterable

QUARTERLY_CONTRACT_MONTHS: tuple[int, ...] = (3, 6, 9, 12)
INDEX_FUTURE_ROOTS: frozenset[str] = frozenset(
    {"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K"}
)


class FuturesContractResolutionError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class FutureContractCandidate:
    contract_id: str
    expiration_at: datetime
    contract_month: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    exchange: str | None = None

    def __post_init__(self) -> None:
        if self.expiration_at.tzinfo is None:
            raise ValueError("expiration_at must be timezone-aware")


def third_friday(year: int, month: int) -> date:
    first_day = date(year, month, 1)
    days_until_friday = (4 - first_day.weekday()) % 7
    return first_day + timedelta(days=days_until_friday + 14)


def normalize_future_root(symbol: str) -> str:
    token = str(symbol or "").strip().upper()
    if token.startswith("FUT:"):
        token = token[4:]
    return re.sub(r"\d+.*", "", token)


def is_index_future_root(symbol: str) -> bool:
    return normalize_future_root(symbol) in INDEX_FUTURE_ROOTS


def nearest_index_future_contract_month(reference_at: datetime) -> str:
    if reference_at.tzinfo is None:
        raise ValueError("reference_at must be timezone-aware")
    reference_utc = reference_at.astimezone(timezone.utc)
    year = reference_utc.year
    while True:
        for month in QUARTERLY_CONTRACT_MONTHS:
            expiry_date = third_friday(year, month)
            expiry_at = datetime(
                expiry_date.year,
                expiry_date.month,
                expiry_date.day,
                tzinfo=timezone.utc,
            )
            if reference_utc <= expiry_at:
                return f"{year}{month:02d}"
        year += 1


def nearest_expiring_contract(
    reference_at: datetime,
    candidates: Iterable[FutureContractCandidate],
) -> FutureContractCandidate:
    if reference_at.tzinfo is None:
        raise ValueError("reference_at must be timezone-aware")
    reference_utc = reference_at.astimezone(timezone.utc)
    eligible = [
        candidate
        for candidate in candidates
        if candidate.expiration_at.astimezone(timezone.utc) >= reference_utc
    ]
    if not eligible:
        raise FuturesContractResolutionError(
            "no verified futures contract expires at or after the chunk reference time"
        )
    return min(
        eligible,
        key=lambda candidate: (
            candidate.expiration_at.astimezone(timezone.utc),
            candidate.contract_id,
        ),
    )
