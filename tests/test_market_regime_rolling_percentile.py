from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.market_regime import _rolling_percentile_rank


def _naive(values: list[float | None], lookback: int) -> list[float | None]:
    output: list[float | None] = [None] * len(values)
    for index in range(lookback - 1, len(values)):
        window = values[index - lookback + 1 : index + 1]
        if any(value is None for value in window):
            continue
        current = float(window[-1])  # type: ignore[arg-type]
        lower = sum(1 for value in window if float(value) < current)  # type: ignore[arg-type]
        equal = sum(1 for value in window if float(value) == current)  # type: ignore[arg-type]
        output[index] = (lower + (0.5 * equal)) / len(window)
    return output


def test_sliding_percentile_rank_matches_reference_semantics() -> None:
    values = [
        None,
        3.0,
        1.0,
        2.0,
        2.0,
        5.0,
        None,
        4.0,
        4.0,
        1.0,
        6.0,
        2.0,
    ]

    for lookback in (1, 2, 3, 5, 8):
        assert _rolling_percentile_rank(values, lookback) == _naive(values, lookback)
