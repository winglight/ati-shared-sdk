"""Frozen ADX v1 batch oracle from SDK 9618316b, before memory changes."""
from typing import Sequence

def adx_series(
    highs: Sequence[float | None],
    lows: Sequence[float | None],
    closes: Sequence[float | None],
    di_len: int,
    adx_smoothing: int,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    length = len(closes)
    plus_di: list[float | None] = [None] * length
    minus_di: list[float | None] = [None] * length
    adx: list[float | None] = [None] * length
    if di_len <= 0 or adx_smoothing <= 0 or length <= di_len:
        return plus_di, minus_di, adx

    tr_values: list[float] = [0.0] * length
    plus_dm_values: list[float] = [0.0] * length
    minus_dm_values: list[float] = [0.0] * length
    for index in range(1, length):
        prev_high = highs[index - 1]
        prev_low = lows[index - 1]
        prev_close = closes[index - 1]
        high = highs[index]
        low = lows[index]
        if None in {prev_high, prev_low, prev_close, high, low}:
            continue
        up_move = float(high) - float(prev_high)
        down_move = float(prev_low) - float(low)
        plus_dm_values[index] = up_move if up_move > down_move and up_move > 0 else 0.0
        minus_dm_values[index] = down_move if down_move > up_move and down_move > 0 else 0.0
        tr_values[index] = max(
            float(high) - float(low),
            abs(float(high) - float(prev_close)),
            abs(float(low) - float(prev_close)),
        )

    tr_smooth = sum(tr_values[1 : di_len + 1])
    plus_dm_smooth = sum(plus_dm_values[1 : di_len + 1])
    minus_dm_smooth = sum(minus_dm_values[1 : di_len + 1])
    dx_values: list[float | None] = [None] * length

    for index in range(di_len, length):
        if index > di_len:
            tr_smooth = tr_smooth - (tr_smooth / float(di_len)) + tr_values[index]
            plus_dm_smooth = plus_dm_smooth - (plus_dm_smooth / float(di_len)) + plus_dm_values[index]
            minus_dm_smooth = minus_dm_smooth - (minus_dm_smooth / float(di_len)) + minus_dm_values[index]
        if tr_smooth <= 0:
            continue
        plus_value = 100.0 * (plus_dm_smooth / tr_smooth)
        minus_value = 100.0 * (minus_dm_smooth / tr_smooth)
        plus_di[index] = plus_value
        minus_di[index] = minus_value
        total = plus_value + minus_value
        if total > 0:
            dx_values[index] = 100.0 * (abs(plus_value - minus_value) / total)

    valid_dx = [value for value in dx_values[di_len:] if value is not None]
    if len(valid_dx) < adx_smoothing:
        return plus_di, minus_di, adx
    first_adx_index = di_len + adx_smoothing - 1
    adx_value = sum(valid_dx[:adx_smoothing]) / float(adx_smoothing)
    adx[first_adx_index] = adx_value
    for index in range(first_adx_index + 1, length):
        dx = dx_values[index]
        if dx is None:
            continue
        adx_value = ((adx_value * (adx_smoothing - 1)) + dx) / float(adx_smoothing)
        adx[index] = adx_value
    return plus_di, minus_di, adx
