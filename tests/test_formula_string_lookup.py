"""Finite timestamp tables must remain the ordinary formula language."""
import ast
import random
from decimal import Decimal

import pytest

from ati_shared_sdk.common.workflow_runtime import formula_vectorized as vector
from ati_shared_sdk.common.workflow_runtime.formula_feature_engine import evaluate_formula_expression


def parity(expression, values, count=None):
    tree = ast.parse(expression, mode="eval")
    series = {"timestamp": values}
    count = len(values) if count is None else count
    expected = [evaluate_formula_expression(tree, {}, series=series, index=i) for i in range(count)]
    actual = vector.try_evaluate_formula_vectorized(tree, series, count)
    assert actual == expected
    assert [type(value) for value in actual] == [type(value) for value in expected]
    return actual


@pytest.mark.parametrize("expression", [
    "timestamp == 'a' or timestamp == 'b' or timestamp == 'a'",
    "'a' == timestamp or 'b' == timestamp",
    "bar.timestamp == 'a' and bar.timestamp == 'b'",
    "count_true(timestamp == 'a', timestamp == 'a', timestamp == 'b')",
    "count_true(timestamp == 'a' or timestamp == 'b') * 20261101",
    "count_true(timestamp == 'a') * 9007199254740993 + count_true(timestamp == 'a') * 9007199254740995",
    "count_true(timestamp == 'a') * 4 - count_true(timestamp == 'b') * 7",
    "count_true(timestamp == 'a', 1, True, False)",
    "(timestamp == 'a' or 3) and count_true(timestamp == 'b', True)",
    "timestamp == '2022-11-04T13:59:00+00:00' or timestamp == '2022-11-07T14:59:00+00:00'",
])
def test_string_lookup_exact_types_nulls_duplicates_and_integer_arithmetic(expression):
    parity(expression, ['a', 'b', 'c', '', None, 0, True, False, 1.0, float('nan'), float('inf'),
                        '2022-11-04T13:59:00+00:00', '2022-11-07T14:59:00+00:00'], 16)


def test_sparse_timestamp_table_does_not_scan_every_literal_for_every_row(monkeypatch):
    expression = ' + '.join(f"count_true(timestamp == 'morning{i}' or timestamp == 'entry{i}') * {20260101+i}" for i in range(8))
    def forbidden(*args):
        raise AssertionError("Finite string predicates must not perform a per-literal row scan")
    monkeypatch.setitem(vector._COMPARISON_UFUNCS, ast.Eq, forbidden)
    actual = parity(expression, ['none', None, *[f'entry{i}' for i in range(8)], 'morning4'])
    assert actual == [0, 0, *range(20260101, 20260109), 20260105]


def test_random_overlapping_weighted_tables_match_scalar_without_deduplicating_contributions():
    rng = random.Random(20261021)
    for _ in range(30):
        terms = []
        for _ in range(8):
            a, b = rng.randrange(12), rng.randrange(12)
            weight = rng.randrange(10**10)
            terms.append(f"count_true(timestamp == 't{a}' or timestamp == 't{b}') * {weight}")
        parity(' + '.join(terms), [None, '', *[f't{i}' for i in range(13)]])


@pytest.mark.parametrize('expression', [
    "timestamp[-1] == 'a' or timestamp == 'b'",  # History is not a constant lookup.
    "timestamp == 'a' or open == 'b'",  # Independent sources are not merged.
    "count_true(timestamp == 'a') / 3",  # Floating arithmetic stays on the original path.
    "timestamp == 0 or timestamp == False",  # Numeric equality is not string identity.
    "timestamp < 'a' or timestamp > 'c'",
])
def test_non_finite_string_language_keeps_original_vector_or_scalar_path(expression):
    tree = ast.parse(expression, mode='eval')
    with pytest.raises(vector._UnsupportedFormula):
        vector._string_lookup(tree)


def test_custom_source_equality_and_hash_are_never_called_speculatively():
    class Custom(str):
        def __hash__(self):
            raise AssertionError('custom hash executed')
        def __eq__(self, other):
            raise AssertionError('custom equality executed')
    tree = ast.parse("timestamp == 'a' or timestamp == 'b'", mode='eval')
    for value in [Custom('a'), Decimal(1), [], {}]:
        assert vector.try_evaluate_formula_vectorized(tree, {'timestamp': [value]}, 1) is None


def test_large_count_true_remains_exact_beyond_numpy_operand_limit():
    expression = 'count_true(' + ', '.join(f"timestamp == 't{i}'" for i in range(40)) + ')'
    assert parity(expression, ['t0', 't39', 'other', None]) == [1, 1, 0, 0]
