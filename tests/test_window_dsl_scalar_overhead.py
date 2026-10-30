"""Preserve numeric/categorical boundaries and eager error semantics."""
from decimal import Decimal
import math

import pytest

from ati_shared_sdk.common.strategy_semantics.window_dsl import (
    coerce_expression_number, evaluate_expression,
)


@pytest.mark.parametrize('value,expected', [
    ('2022-12-01T14:30:00+00:00', None), ('1234-56-78', None), ('', None),
    ('  ', None), ('nan', None), ('+Infinity', None), ('1e999', None),
    ('    -1e-7', -1e-7), ('+12.5', 12.5), ('1_000.25', 1000.25),
    ('١٢.٥', 12.5), ('-.25E+2', -25.), ('-0.0', -0.),
])
def test_casting_keeps_original_non_numeric_values_and_valid_float_grammar(value, expected):
    actual = coerce_expression_number(value)
    if expected is None:
        assert actual is value
    else:
        assert type(actual) is float and actual == expected  # noqa: E721 - exact built-in numeric contract
        if actual == 0:
            assert math.copysign(1, actual) == math.copysign(1, expected)


def test_custom_string_conversion_preserves_the_existing_protocol():
    class Custom(str):
        calls = 0
        def strip(self):
            self.calls += 1
            return '1' if self.calls == 1 else '2'
    value = Custom('2022-12-01')
    assert coerce_expression_number(value) == 2.0
    assert value.calls == 2
    number = Decimal('1.25')
    assert coerce_expression_number(number) is number
    assert coerce_expression_number(True) is True


@pytest.mark.parametrize('expression', ["false and ('a' < 1)", "true or ('a' < 1)"])
def test_boolean_expressions_keep_eager_errors(expression):
    with pytest.raises(TypeError):
        evaluate_expression(expression, [{}], 0)


def test_causal_labels_numeric_strings_and_extra_scope_keep_results():
    rows = [{'input': {'timestamp': '2022-12-01T14:30:00+00:00'}, 'price': '10'},
            {'input': {'timestamp': '2022-12-02T14:30:00+00:00'}, 'price': '20'}]
    expression = "input.timestamp >= '2022-12-01T14:30:00+00:00' and price > '5'"
    assert [evaluate_expression(expression, rows, i) for i in range(2)] == [True, True]
    assert evaluate_expression('price[-1]', rows, 0) is None
    assert evaluate_expression('price[-1]', rows, 1) == '10'
    assert evaluate_expression('price', rows, 1, extra={'price': 7}) == 7
