"""Bitwise compatibility tests for the optimized statistics paths.

The reference helpers below are frozen from the unoptimized
``src/ati_shared_sdk/common/strategy_semantics/rolling_statistics.py`` snapshot
of 2026-10-14 (SHA-256
caebb8adcb70d25c9bde574cad70864f828ff8f3846a84626eafd79bdbfb4829).
Only helper names have changed. Keeping the oracle here makes the regression
suite independent of another checkout, and prevents implementation changes
from silently changing both sides of a differential assertion.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
import math
import random
import struct
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.strategy_semantics import rolling_statistics as subject


def _reference_rolling_statistic(
    values: Sequence[float | None],
    *,
    window: int,
    minimum_periods: int,
    include_current: bool,
    statistic: Callable[[Sequence[float]], float],
) -> list[float | None]:
    result: list[float | None] = []
    for index in range(len(values)):
        end = index + 1 if include_current else index
        start = max(0, end - window)
        sample = [float(value) for value in values[start:end] if value is not None and math.isfinite(float(value))]
        result.append(float(statistic(sample)) if len(sample) >= minimum_periods else None)
    return result


def _reference_rolling_stddev(values: Sequence[float | None], *, window: int, minimum_periods: int, include_current: bool) -> list[float | None]:
    def _std(sample: Sequence[float]) -> float:
        mean = math.fsum(sample) / len(sample)
        return math.sqrt(math.fsum((value - mean) ** 2 for value in sample) / len(sample))

    return _reference_rolling_statistic(values, window=window, minimum_periods=minimum_periods, include_current=include_current, statistic=_std)


def _reference_quantile_linear(sample: Sequence[float], quantile: float) -> float:
    ordered = sorted(float(value) for value in sample)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _reference_session_time_quantile(
    values: Sequence[float | None],
    rows: Sequence[Mapping[str, Any]],
    *,
    sessions: int,
    minimum_periods: int,
    include_current: bool,
    quantile: float,
    session_timezone: str,
    bucket_minutes: int,
) -> list[float | None]:
    timezone = ZoneInfo(session_timezone)
    history: dict[int, list[tuple[str, float]]] = defaultdict(list)
    result: list[float | None] = []
    for index, (value, row) in enumerate(zip(values, rows, strict=True)):
        timestamp = _reference_parse_timestamp(row.get("eventTime") or row.get("end") or row.get("timestamp"), index=index)
        local = timestamp.astimezone(timezone)
        bucket = (local.hour * 60 + local.minute) // bucket_minutes
        session = local.date().isoformat()
        if include_current and value is not None:
            _reference_upsert_session(history[bucket], session, float(value))
        sample = [item[1] for item in history[bucket][-sessions:]]
        result.append(_reference_quantile_linear(sample, quantile) if len(sample) >= minimum_periods else None)
        if not include_current and value is not None:
            _reference_upsert_session(history[bucket], session, float(value))
    return result


def _reference_upsert_session(items: list[tuple[str, float]], session: str, value: float) -> None:
    if items and items[-1][0] == session:
        items[-1] = (session, value)
    else:
        items.append((session, value))


def _reference_parse_timestamp(value: Any, *, index: int) -> datetime:
    token = str(value or "").strip()
    if token.endswith("Z"):
        token = token[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(token)
    except ValueError as exc:
        raise ValueError(f"rows[{index}] has an invalid timestamp.") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"rows[{index}] timestamp must include a timezone.")
    return parsed


def _bits(value: float) -> bytes:
    return struct.pack(">d", value)


def _assert_bitwise_equal(actual: Any, expected: Any) -> None:
    assert type(actual) is type(expected)
    if isinstance(expected, list):
        assert len(actual) == len(expected)
        for index, (actual_item, expected_item) in enumerate(zip(actual, expected, strict=True)):
            assert type(actual_item) is type(expected_item), index
            if expected_item is None:
                assert actual_item is None, index
            else:
                assert _bits(actual_item) == _bits(expected_item), (
                    index, actual_item, expected_item, _bits(actual_item).hex(), _bits(expected_item).hex()
                )
    else:
        assert _bits(actual) == _bits(expected)


def _exception_signature(error: Exception) -> tuple[Any, ...]:
    return (
        type(error),
        error.args,
        None if error.__cause__ is None else _exception_signature(error.__cause__),
    )


def _observe(function: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[str, Any]:
    try:
        return "result", function(*args, **kwargs)
    except Exception as error:
        return "exception", _exception_signature(error)


def _assert_observations_equal(actual: tuple[str, Any], expected: tuple[str, Any]) -> None:
    assert actual[0] == expected[0], (actual, expected)
    if expected[0] == "exception":
        assert actual[1] == expected[1]
    else:
        _assert_bitwise_equal(actual[1], expected[1])


def _assert_differential(reference: Callable[..., Any], actual: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    _assert_observations_equal(_observe(actual, *args, **kwargs), _observe(reference, *args, **kwargs))


def _rows(days: Sequence[int], *, hour: int = 14, minute: int = 30) -> list[dict[str, str]]:
    start = datetime(2026, 3, 1, hour, minute, tzinfo=timezone.utc)
    return [{"timestamp": (start + timedelta(days=day)).isoformat()} for day in days]


def _session_options(**overrides: Any) -> dict[str, Any]:
    return {
        "sessions": 3,
        "minimum_periods": 1,
        "include_current": True,
        "quantile": 0.5,
        "session_timezone": "America/New_York",
        "bucket_minutes": 5,
        **overrides,
    }


def _random_values(seed: int, length: int) -> list[float | int | bool | None]:
    rng = random.Random(seed)
    choices = [None, None, True, False, 0, -0.0, 0.0, 2**53 + 1, -(2**53 + 1)]
    result = []
    for _ in range(length):
        kind = rng.randrange(5)
        if kind == 0:
            result.append(rng.choice(choices))
        elif kind == 1:
            result.append(rng.randint(-10**12, 10**12))
        elif kind == 2:
            result.append(math.ldexp(rng.uniform(-1.0, 1.0), rng.randint(-500, 450)))
        else:
            result.append(rng.gauss(0.0, 100.0))
    return result


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("seed", range(8))
def test_rolling_stddev_random_finite_values_are_bitwise_identical(seed: int, include_current: bool) -> None:
    values = _random_values(seed, 101)
    for window in (1, 2, 5, 17, 128):
        for minimum_periods in sorted({1, 2, window, window + 1}):
            for container in (values, tuple(values)):
                _assert_differential(
                    _reference_rolling_stddev, subject.rolling_stddev, container,
                    window=window, minimum_periods=minimum_periods, include_current=include_current,
                )


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("values", [
    [], [None], [None] * 12, [True, False, None, True], [-0.0, 0.0, -0.0, 0.0],
    [1.0] * 20, [1e-320, -1e-320, 5e-324, -5e-324, None],
    [1e16, 1.0, -1e16, 2.0, 1e16, -1e16, -1.0],
    [1.0, math.nextafter(1.0, math.inf), math.nextafter(1.0, -math.inf)] * 4,
    [1e154, -1e154, 1e154], [1e308, 1e308], [1e308, -1e308],
    [2**1023, -(2**1023), None], [0.0, 10**400],
    [Decimal("0.1"), Fraction(1, 3), "2.5", None], [1.0, "invalid"],
])
def test_rolling_stddev_extremes_and_conversion_errors(values: list[Any], include_current: bool) -> None:
    for window in (1, 3, 25):
        for minimum_periods in (1, 2, 4):
            _assert_differential(
                _reference_rolling_stddev, subject.rolling_stddev, values,
                window=window, minimum_periods=minimum_periods, include_current=include_current,
            )


_NAN_PAYLOADS = [struct.unpack(">d", bytes.fromhex(bits))[0] for bits in (
    "7ff8000000000001", "7ff8000000000042", "fff8000000000007",
)]


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("nonfinite", [math.inf, -math.inf, *_NAN_PAYLOADS])
def test_nonfinite_rolling_values_keep_original_filtering(nonfinite: float, include_current: bool) -> None:
    for values in ([nonfinite], [1.0, nonfinite, None, -0.0, 3.0, nonfinite, 4.0]):
        for window in (1, 3, 20):
            _assert_differential(
                _reference_rolling_stddev, subject.rolling_stddev, values,
                window=window, minimum_periods=1, include_current=include_current,
            )


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("session_timezone", ["UTC", "America/New_York", "Asia/Kathmandu"])
def test_session_quantile_random_finite_values_are_bitwise_identical(seed: int, include_current: bool, session_timezone: str) -> None:
    rng = random.Random(seed + 973)
    values = _random_values(seed, 72)
    start = datetime(2026, 3, 5, tzinfo=timezone.utc)
    rows = []
    for index in range(len(values)):
        # Deliberately revisit old dates, replace same-date buckets, and use
        # differing timestamp fields. Chronological input is not required.
        timestamp = start + timedelta(days=rng.randrange(9), minutes=rng.choice((0, 4, 30, 870, 874, 900)))
        rows.append({("eventTime", "end", "timestamp")[index % 3]: timestamp.isoformat()})
    for bucket_minutes in (5, 60):
        for sessions in (1, 3, 12):
            for minimum_periods in sorted({1, sessions, sessions + 1}):
                for quantile in (0.0, 0.13, 0.5, 0.87, 1.0):
                    _assert_differential(
                        _reference_session_time_quantile, subject.session_time_quantile, values, rows,
                        **_session_options(sessions=sessions, minimum_periods=minimum_periods,
                                           include_current=include_current, quantile=quantile,
                                           session_timezone=session_timezone, bucket_minutes=bucket_minutes),
                    )


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("seed", range(3))
@pytest.mark.parametrize("session_timezone", ["UTC", "America/New_York", "Asia/Kathmandu"])
def test_unique_finite_sessions_exercise_fast_path_bitwise(
    seed: int, include_current: bool, session_timezone: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_fallback(*args: Any, **kwargs: Any) -> None:
        pytest.fail("ordinary unique finite sessions unexpectedly used scalar fallback")

    monkeypatch.setattr(subject, "_session_time_quantile_scalar", unexpected_fallback)
    values = _random_values(seed, 97)
    # Negative zero is deliberately a scalar-fallback input. Other tests guard
    # its stable-order semantics; this test must actually execute the fast path.
    values = [0.0 if value is not None and value == 0 else value for value in values]
    start = datetime(2026, 2, 20, 9, 30, tzinfo=ZoneInfo(session_timezone))
    encounter_days = list(range(len(values)))
    random.Random(770 + seed).shuffle(encounter_days)
    rows = [{("eventTime", "end", "timestamp")[index % 3]:
             (start + timedelta(days=day, hours=(index % 3) * 2)).isoformat()}
            for index, day in enumerate(encounter_days)]
    for sessions in (1, 2, 17, 120):
        for minimum_periods in sorted({1, sessions}):
            for quantile in (0.0, 0.1, 0.25, 0.5, 0.9, 1.0):
                _assert_differential(
                    _reference_session_time_quantile, subject.session_time_quantile,
                    values if seed % 2 else tuple(values), rows if seed % 2 else tuple(rows),
                    **_session_options(sessions=sessions, minimum_periods=minimum_periods,
                                       include_current=include_current, quantile=quantile,
                                       session_timezone=session_timezone,
                                       bucket_minutes=(5, 60, 1440)[seed]),
                )


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("quantile", [
    -0.0, 5e-324, math.nextafter(0.5, 0.0), 0.5,
    math.nextafter(0.5, 1.0), math.nextafter(1.0, 0.0), 1.0,
])
def test_fast_quantile_float_extremes_and_interpolation_rounding(
    include_current: bool, quantile: float, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_fallback(*args: Any, **kwargs: Any) -> None:
        pytest.fail("finite builtin values unexpectedly used scalar fallback")

    monkeypatch.setattr(subject, "_session_time_quantile_scalar", unexpected_fallback)
    values = [5e-324, -5e-324, 1e-320, -1e-320, 1e308, -1e308, 1.0,
              math.nextafter(1.0, 0.0), math.nextafter(1.0, math.inf),
              0.0, 2**1023, -(2**1023), True, False, None, None, 1.1]
    for sessions in (1, 2, 3, 8, 40):
        _assert_differential(
            _reference_session_time_quantile, subject.session_time_quantile,
            values, _rows(list(range(len(values)))),
            **_session_options(sessions=sessions, include_current=include_current,
                               quantile=quantile, bucket_minutes=1440),
        )


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("minimum_periods", [1, 128, 513])
def test_fast_quantile_keeps_global_window_counts_across_sort_batches(
    include_current: bool, minimum_periods: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_fallback(*args: Any, **kwargs: Any) -> None:
        pytest.fail("ordinary unique finite sessions unexpectedly used scalar fallback")

    monkeypatch.setattr(subject, "_session_time_quantile_scalar", unexpected_fallback)
    values = [None if index % 43 == 0 else math.sin(index) * 1e7 for index in range(1080)]
    _assert_differential(
        _reference_session_time_quantile, subject.session_time_quantile,
        values, _rows(list(range(len(values)))),
        **_session_options(sessions=513, minimum_periods=minimum_periods, include_current=include_current,
                           quantile=0.37, bucket_minutes=1440),
    )


@pytest.mark.parametrize("include_current, expected", [
    (True, [None, None, None, None, 1.5, 1.5, 1.5, 2.0, 2.0, 3.0, 3.0]),
    (False, [None, None, None, None, None, 1.5, 1.5, 1.5, 2.0, 2.0, 3.0]),
])
def test_fast_quantile_none_rows_reuse_history_without_advancing_session_window(
    include_current: bool, expected: list[float | None], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_fallback(*args: Any, **kwargs: Any) -> None:
        pytest.fail("unique sessions containing None unexpectedly used scalar fallback")

    monkeypatch.setattr(subject, "_session_time_quantile_scalar", unexpected_fallback)
    values = [None, None, 1.0, None, 2.0, None, None, 3.0, None, 4.0, None]
    options = _session_options(sessions=3, minimum_periods=2, include_current=include_current, bucket_minutes=1440)
    rows = _rows(list(range(len(values))))
    _assert_bitwise_equal(_reference_session_time_quantile(values, rows, **options), expected)
    _assert_bitwise_equal(subject.session_time_quantile(values, rows, **options), expected)


@pytest.mark.parametrize("nonfinite", [math.inf, -math.inf, *_NAN_PAYLOADS])
def test_late_nonfinite_value_selects_whole_call_scalar_fallback(nonfinite: float, monkeypatch: pytest.MonkeyPatch) -> None:
    original_scalar = subject._session_time_quantile_scalar
    calls = []

    def record_fallback(values: Any, rows: Any, **kwargs: Any) -> Any:
        calls.append((values, rows))
        return original_scalar(values, rows, **kwargs)

    monkeypatch.setattr(subject, "_session_time_quantile_scalar", record_fallback)
    values = [float(index) for index in range(12)] + [nonfinite, None, 4.0]
    rows = _rows(list(range(len(values))))
    _assert_differential(
        _reference_session_time_quantile, subject.session_time_quantile,
        values, rows, **_session_options(),
    )
    assert len(calls) == 1
    assert calls[0][0] is values
    assert calls[0][1] is rows


@pytest.mark.parametrize("include_current, expected", [
    (True, [10.0, 10.0, 15.0, 15.0, 25.0, 25.0, 35.0, 35.0]),
    (False, [None, 10.0, 10.0, 15.0, 15.0, 25.0, 25.0, 35.0]),
])
def test_none_rows_emit_prior_history_and_nonconsecutive_dates_append(include_current: bool, expected: list[float | None]) -> None:
    values = [10.0, None, 20.0, None, 30.0, None, 40.0, None]
    rows = _rows([0, 0, 1, 1, 0, 0, 1, 2])
    options = _session_options(sessions=2, include_current=include_current)
    _assert_bitwise_equal(_reference_session_time_quantile(values, rows, **options), expected)
    _assert_bitwise_equal(subject.session_time_quantile(values, rows, **options), expected)


@pytest.mark.parametrize("include_current, expected", [
    (True, [1.0, 10.0, 10.0, 6.0, 15.0, 15.0, 11.5]),
    (False, [None, 1.0, 10.0, 10.0, 6.0, 15.0, 15.0]),
])
def test_same_session_duplicates_replace_only_latest_bucket_entry(include_current: bool, expected: list[float | None]) -> None:
    values = [1.0, 10.0, None, 2.0, 20.0, None, 3.0]
    rows = _rows([0, 0, 0, 1, 1, 1, 2])
    options = _session_options(sessions=2, include_current=include_current)
    _assert_bitwise_equal(subject.session_time_quantile(values, rows, **options), expected)
    _assert_bitwise_equal(_reference_session_time_quantile(values, rows, **options), expected)


@pytest.mark.parametrize("timestamps, values, expected_including, expected_prior", [
    (
        ["2026-03-07T06:30:00Z", "2026-03-08T06:30:00Z", "2026-03-08T07:30:00Z",
         "2026-03-09T05:30:00Z", "2026-03-09T07:30:00Z"],
        [10.0, 20.0, 100.0, 30.0, 200.0],
        [10.0, 15.0, 100.0, 25.0, 150.0], [None, 10.0, None, 15.0, 100.0],
    ),
    (
        ["2026-10-31T05:30:00Z", "2026-11-01T05:30:00Z", "2026-11-01T06:30:00Z",
         "2026-11-02T06:30:00Z"],
        [10.0, 20.0, 40.0, 60.0], [10.0, 15.0, 25.0, 50.0], [None, 10.0, 15.0, 25.0],
    ),
])
@pytest.mark.parametrize("include_current", [False, True])
def test_new_york_dst_uses_local_clock_buckets_and_local_dates(
    timestamps: list[str], values: list[float], expected_including: list[float | None],
    expected_prior: list[float | None], include_current: bool,
) -> None:
    rows = [{"timestamp": timestamp} for timestamp in timestamps]
    options = _session_options(sessions=2, include_current=include_current, bucket_minutes=60)
    expected = expected_including if include_current else expected_prior
    _assert_bitwise_equal(_reference_session_time_quantile(values, rows, **options), expected)
    _assert_bitwise_equal(subject.session_time_quantile(values, rows, **options), expected)


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("quantile", [0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0])
def test_signed_zero_keeps_stable_sort_order_on_replace_and_expiry(include_current: bool, quantile: float) -> None:
    values = [-0.0, 0.0, -0.0, 0.0, None, -0.0, 0.0, -1.0, 1.0, -0.0, 0.0, None]
    rows = _rows([0, 1, 1, 2, 2, 3, 4, 5, 6, 0, 0, 7])
    for sessions in (1, 2, 3, 20):
        _assert_differential(
            _reference_session_time_quantile, subject.session_time_quantile, values, rows,
            **_session_options(sessions=sessions, include_current=include_current, quantile=quantile),
        )


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("quantile", [0.0, 0.25, 0.5, 0.75, 1.0])
@pytest.mark.parametrize("nonfinite", [math.inf, -math.inf, *_NAN_PAYLOADS])
def test_nonfinite_session_values_preserve_sorting_arithmetic_and_nan_payload(
    include_current: bool, quantile: float, nonfinite: float,
) -> None:
    # NaNs are intentionally retained by the original session statistic.
    # They do not define a total order, so a finite-only data structure must
    # fall back for the whole call rather than rebuilding history midstream.
    values = [1.0, 3.0, nonfinite, 2.0, None, -0.0, nonfinite, 4.0, 5.0]
    rows = _rows([0, 1, 2, 2, 3, 4, 5, 6, 7])
    for sessions in (1, 2, 3, 20):
        _assert_differential(
            _reference_session_time_quantile, subject.session_time_quantile, values, rows,
            **_session_options(sessions=sessions, include_current=include_current, quantile=quantile),
        )


def test_timestamp_field_precedence_and_falsey_fallbacks() -> None:
    good = "2026-03-01T14:30:00Z"
    rows = [
        {"eventTime": good, "end": "invalid", "timestamp": "invalid"},
        {"eventTime": None, "end": good, "timestamp": "invalid"},
        {"eventTime": "", "end": "", "timestamp": good},
        {"eventTime": 0, "end": False, "timestamp": good},
        {"eventTime": [], "end": {}, "timestamp": good},
        {"eventTime": " 2026-03-01T14:30:00Z ", "timestamp": "invalid"},
        {"eventTime": datetime(2026, 3, 1, 14, 30, tzinfo=timezone.utc)},
        {"timestamp": "2026-03-01T09:30:00-05:00"},
    ]
    values = list(range(1, len(rows) + 1))
    expected = [float(value) for value in values]
    _assert_bitwise_equal(subject.session_time_quantile(values, rows, **_session_options()), expected)
    _assert_bitwise_equal(_reference_session_time_quantile(values, rows, **_session_options()), expected)


@pytest.mark.parametrize("bad_row", [
    {}, {"timestamp": None}, {"timestamp": ""}, {"timestamp": "not a timestamp"},
    {"timestamp": "2026-03-01T14:30:00"}, {"timestamp": "2026-03-01"},
    {"eventTime": " ", "end": "2026-03-01T14:30:00Z"},
    {"eventTime": "invalid", "timestamp": "2026-03-01T14:30:00Z"},
    {"timestamp": 12}, None,
])
def test_timestamp_errors_keep_original_index_type_message_and_cause(bad_row: Any) -> None:
    _assert_differential(
        _reference_session_time_quantile, subject.session_time_quantile,
        [10.0, None], [*_rows([0]), bad_row], **_session_options(),
    )


@pytest.mark.parametrize("values, rows", [
    ([], []), ([None, None], _rows([0, 1])), ([1.0], []), ([], _rows([0])),
    ([1.0, 2.0], _rows([0])), ([1.0], _rows([0, 1])),
    ([1.0, 2.0], [{"timestamp": "invalid"}]),
    ([1.0], [{"timestamp": "2026-03-01T14:30:00"}, *_rows([1])]),
])
def test_empty_inputs_and_strict_zip_mismatch_order(values: list[Any], rows: list[Any]) -> None:
    _assert_differential(
        _reference_session_time_quantile, subject.session_time_quantile, values, rows,
        **_session_options(),
    )


@pytest.mark.parametrize("option, value", [
    ("window", 0), ("window", -1), ("window", True), ("window", False),
    ("window", 2.0), ("window", "2"), ("window", None),
    ("minimum_periods", 0), ("minimum_periods", -1), ("minimum_periods", False),
    ("minimum_periods", True), ("minimum_periods", 2.5), ("minimum_periods", math.nan),
    ("minimum_periods", "1"), ("minimum_periods", None),
    ("include_current", None), ("include_current", 0), ("include_current", 1),
    ("include_current", "yes"), ("include_current", []),
])
def test_rolling_direct_calls_retain_unvalidated_parameter_semantics(option: str, value: Any) -> None:
    for values in ([], [None, 1.0, 2.0, 3.0], [1.0, 2.0, 3.0]):
        options = {"window": 2, "minimum_periods": 1, "include_current": True, option: value}
        _assert_differential(_reference_rolling_stddev, subject.rolling_stddev, values, **options)


@pytest.mark.parametrize("option, value", [
    ("sessions", 0), ("sessions", -1), ("sessions", -3), ("sessions", True),
    ("sessions", False), ("sessions", 2.0), ("sessions", "2"), ("sessions", None),
    ("minimum_periods", 0), ("minimum_periods", -1), ("minimum_periods", False),
    ("minimum_periods", True), ("minimum_periods", 2.5), ("minimum_periods", math.nan),
    ("minimum_periods", "1"), ("minimum_periods", None),
    ("include_current", None), ("include_current", 0), ("include_current", 1),
    ("include_current", "yes"), ("include_current", []),
    ("quantile", -1.0), ("quantile", -0.1), ("quantile", 1.1), ("quantile", 2.0),
    ("quantile", math.nan), ("quantile", math.inf), ("quantile", -math.inf),
    ("quantile", False), ("quantile", True), ("quantile", "0.5"), ("quantile", None),
    ("quantile", Decimal("0.5")), ("quantile", Fraction(1, 2)),
    ("bucket_minutes", 0), ("bucket_minutes", -5), ("bucket_minutes", True),
    ("bucket_minutes", False), ("bucket_minutes", 5.5), ("bucket_minutes", 7),
    ("bucket_minutes", 1441), ("bucket_minutes", math.inf), ("bucket_minutes", math.nan),
    ("bucket_minutes", "5"), ("bucket_minutes", None),
    ("session_timezone", "Unknown/Timezone"), ("session_timezone", ""),
    ("session_timezone", None), ("session_timezone", 42),
])
def test_session_direct_calls_retain_unvalidated_parameter_semantics(option: str, value: Any) -> None:
    for values in ([], [None, 1.0, 2.0, 3.0], [1.0, 2.0, 3.0]):
        _assert_differential(
            _reference_session_time_quantile, subject.session_time_quantile,
            values, _rows(list(range(len(values)))), **_session_options(**{option: value}),
        )


class _RecordingSequence(Sequence[Any]):
    def __init__(self, values: list[Any], events: list[Any], name: str):
        self.values = values
        self.events = events
        self.name = name

    def __len__(self) -> int:
        self.events.append((self.name, "len"))
        return len(self.values)

    def __getitem__(self, key: Any) -> Any:
        self.events.append((self.name, "getitem", repr(key)))
        return self.values[key]


class _RecordingList(list[Any]):
    def __init__(self, values: list[Any], events: list[Any], name: str):
        super().__init__(values)
        self.events = events
        self.name = name

    def __len__(self) -> int:
        self.events.append((self.name, "len"))
        return super().__len__()

    def __iter__(self):
        self.events.append((self.name, "iter"))
        return super().__iter__()

    def __getitem__(self, key: Any) -> Any:
        self.events.append((self.name, "getitem", repr(key)))
        return super().__getitem__(key)


class _RecordingMapping(Mapping[str, Any]):
    def __init__(self, values: dict[str, Any], events: list[Any], name: str):
        self.values = values
        self.events = events
        self.name = name

    def __len__(self) -> int:
        self.events.append((self.name, "len"))
        return len(self.values)

    def __iter__(self):
        self.events.append((self.name, "iter"))
        return iter(self.values)

    def __getitem__(self, key: str) -> Any:
        self.events.append((self.name, "getitem", key))
        return self.values[key]


class _RecordingDict(dict[str, Any]):
    def __init__(self, values: dict[str, Any], events: list[Any], name: str):
        super().__init__(values)
        self.events = events
        self.name = name

    def get(self, key: str, default: Any = None) -> Any:
        self.events.append((self.name, "get", key))
        return super().get(key, default)


class _ChangingFloat(float):
    def __new__(cls, events: list[Any], name: str, *, fail_at: int | None = None):
        instance = super().__new__(cls, 10.0)
        instance.events = events
        instance.name = name
        instance.calls = 0
        instance.fail_at = fail_at
        return instance

    def __float__(self) -> float:
        self.calls += 1
        self.events.append((self.name, "float", self.calls))
        if self.calls == self.fail_at:
            raise RuntimeError("custom float conversion failed")
        return 10.0 + self.calls


class _FloatConvertible:
    def __init__(self, events: list[Any], *, first_nonfinite: bool = False):
        self.events = events
        self.calls = 0
        self.first_nonfinite = first_nonfinite

    def __float__(self) -> float:
        self.calls += 1
        self.events.append(("number", "float", self.calls))
        return math.inf if self.first_nonfinite and self.calls == 1 else float(self.calls)


class _RecordingTimestamp:
    def __init__(self, events: list[Any], token: str):
        self.events = events
        self.token = token

    def __bool__(self) -> bool:
        self.events.append(("timestamp", "bool"))
        return True

    def __str__(self) -> str:
        self.events.append(("timestamp", "str"))
        return self.token


class _ChangingTruth:
    def __init__(self, events: list[Any]):
        self.events = events
        self.calls = 0

    def __bool__(self) -> bool:
        self.calls += 1
        self.events.append(("include_current", "bool", self.calls))
        return self.calls % 3 != 0


class _RecordingInt(int):
    def __new__(cls, value: int, events: list[Any], name: str):
        instance = super().__new__(cls, value)
        instance.events = events
        instance.name = name
        return instance

    def __neg__(self) -> int:
        self.events.append((self.name, "neg"))
        return int.__neg__(self)

    def __rsub__(self, other: Any) -> Any:
        self.events.append((self.name, "rsub", other))
        return int.__rsub__(self, other)

    def __rfloordiv__(self, other: Any) -> Any:
        self.events.append((self.name, "rfloordiv", other))
        return int.__rfloordiv__(self, other)

    def __le__(self, other: Any) -> Any:
        self.events.append((self.name, "le", other))
        return int.__le__(self, other)


def _assert_effects_equal(
    reference: Callable[..., Any], actual: Callable[..., Any],
    factory: Callable[[list[Any]], tuple[tuple[Any, ...], dict[str, Any]]],
) -> None:
    expected_events: list[Any] = []
    expected_args, expected_kwargs = factory(expected_events)
    expected = _observe(reference, *expected_args, **expected_kwargs)
    actual_events: list[Any] = []
    actual_args, actual_kwargs = factory(actual_events)
    observed = _observe(actual, *actual_args, **actual_kwargs)
    _assert_observations_equal(observed, expected)
    assert actual_events == expected_events


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("container_type", [list, tuple, _RecordingSequence, _RecordingList])
@pytest.mark.parametrize("value_kind", ["plain", "float_subclass", "float_object", "nonfinite_first", "raising"])
def test_rolling_fallback_preserves_sequence_and_conversion_side_effects(
    include_current: bool, container_type: type, value_kind: str,
) -> None:
    def factory(events: list[Any]) -> tuple[tuple[Any, ...], dict[str, Any]]:
        special: Any = {
            "plain": lambda: 5.0,
            "float_subclass": lambda: _ChangingFloat(events, "number"),
            "float_object": lambda: _FloatConvertible(events),
            "nonfinite_first": lambda: _FloatConvertible(events, first_nonfinite=True),
            "raising": lambda: _ChangingFloat(events, "number", fail_at=2),
        }[value_kind]()
        values = [1.0, special, None, 2.0, special]
        container = container_type(values) if container_type in (list, tuple) else container_type(values, events, "values")
        return (container,), {"window": 3, "minimum_periods": 1, "include_current": include_current}

    _assert_effects_equal(_reference_rolling_stddev, subject.rolling_stddev, factory)


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("sequence_type", [list, tuple, _RecordingSequence, _RecordingList])
@pytest.mark.parametrize("mapping_type", [dict, _RecordingMapping, _RecordingDict])
def test_session_fallback_preserves_interleaved_mapping_sequence_and_float_effects(
    include_current: bool, sequence_type: type, mapping_type: type,
) -> None:
    def factory(events: list[Any]) -> tuple[tuple[Any, ...], dict[str, Any]]:
        values = [1.0, _ChangingFloat(events, "number"), None, 4.0]
        data = [
            {"eventTime": _RecordingTimestamp(events, "2026-03-01T14:30:00Z"), "end": "invalid"},
            {"eventTime": "", "end": "2026-03-02T14:30:00Z"},
            {"timestamp": "2026-03-03T14:30:00Z"},
            {"timestamp": "2026-03-03T14:30:00Z"},
        ]
        rows = [mapping_type(row) if mapping_type is dict else mapping_type(row, events, f"row{index}")
                for index, row in enumerate(data)]
        if sequence_type in (list, tuple):
            args = sequence_type(values), sequence_type(rows)
        else:
            args = sequence_type(values, events, "values"), sequence_type(rows, events, "rows")
        return args, _session_options(include_current=include_current)

    _assert_effects_equal(_reference_session_time_quantile, subject.session_time_quantile, factory)


@pytest.mark.parametrize("statistic", ["rolling", "session"])
def test_non_boolean_include_current_preserves_each_truth_test(statistic: str) -> None:
    def factory(events: list[Any]) -> tuple[tuple[Any, ...], dict[str, Any]]:
        values = [1.0, None, 2.0, 3.0]
        if statistic == "rolling":
            return (values,), {"window": 2, "minimum_periods": 1, "include_current": _ChangingTruth(events)}
        return (values, _rows([0, 1, 2, 3])), _session_options(include_current=_ChangingTruth(events))

    reference = _reference_rolling_stddev if statistic == "rolling" else _reference_session_time_quantile
    actual = subject.rolling_stddev if statistic == "rolling" else subject.session_time_quantile
    _assert_effects_equal(reference, actual, factory)


@pytest.mark.parametrize("statistic, option, value", [
    ("rolling", "window", 3), ("rolling", "minimum_periods", 1),
    ("session", "sessions", 3), ("session", "minimum_periods", 1),
    ("session", "bucket_minutes", 5),
])
def test_numeric_parameter_subclasses_preserve_operator_side_effects(statistic: str, option: str, value: int) -> None:
    def factory(events: list[Any]) -> tuple[tuple[Any, ...], dict[str, Any]]:
        values = [1.0, None, 2.0, 3.0]
        parameter = _RecordingInt(value, events, option)
        if statistic == "rolling":
            return (values,), {"window": 2, "minimum_periods": 1, "include_current": True, option: parameter}
        return (values, _rows([0, 1, 2, 3])), _session_options(**{option: parameter})

    reference = _reference_rolling_stddev if statistic == "rolling" else _reference_session_time_quantile
    actual = subject.rolling_stddev if statistic == "rolling" else subject.session_time_quantile
    _assert_effects_equal(reference, actual, factory)


def test_session_accepts_one_shot_iterators_without_preconsuming_them() -> None:
    def factory(events: list[Any]) -> tuple[tuple[Any, ...], dict[str, Any]]:
        def values():
            for index, value in enumerate([1.0, None, 2.0, 3.0]):
                events.append(("values", index))
                yield value

        def rows():
            for index, row in enumerate(_rows([0, 1, 2, 3])):
                events.append(("rows", index))
                yield row

        return (values(), rows()), _session_options()

    _assert_effects_equal(_reference_session_time_quantile, subject.session_time_quantile, factory)


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("bad_index", [0, 1, 2])
def test_session_failure_order_does_not_preconvert_values_or_preparse_rows(include_current: bool, bad_index: int) -> None:
    def factory(events: list[Any]) -> tuple[tuple[Any, ...], dict[str, Any]]:
        values = [_ChangingFloat(events, f"number{index}", fail_at=1 if index == 1 else None)
                  for index in range(3)]
        rows = _rows([0, 1, 2])
        rows[bad_index] = {"timestamp": "invalid"}
        return (values, rows), _session_options(include_current=include_current)

    _assert_effects_equal(_reference_session_time_quantile, subject.session_time_quantile, factory)


@pytest.mark.parametrize("sample", [[], [-0.0], [-0.0, 0.0], [0.0, -0.0], [1.0, 3.0, 2.0],
                                    [_NAN_PAYLOADS[0]], [1.0, _NAN_PAYLOADS[1], 2.0], [math.inf, -math.inf]])
@pytest.mark.parametrize("quantile", [0.0, 0.13, 0.5, 1.0, -0.1, 1.1, math.nan, math.inf])
def test_public_quantile_linear_contract_is_unchanged(sample: list[float], quantile: float) -> None:
    _assert_differential(_reference_quantile_linear, subject.quantile_linear, sample, quantile)
