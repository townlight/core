"""Unit tests for townlight_core.money.

Pure unit tests — no DB, no skips.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from townlight_core.money import ROUNDING, Money


def test_from_decimal_half_even_rounds_down() -> None:
    assert Money.from_decimal("0.125").cents == 12


def test_from_decimal_half_even_rounds_up() -> None:
    assert Money.from_decimal("0.135").cents == 14


def test_from_decimal_accepts_decimal_and_rounds_with_rounding() -> None:
    assert ROUNDING == "ROUND_HALF_EVEN"
    assert Money.from_decimal(Decimal("1.005")).cents == 100
    assert Money.from_decimal("12.344").cents == 1234


def test_float_input_raises_type_error() -> None:
    with pytest.raises(TypeError):
        Money(1234.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Money.from_decimal(1.5)  # type: ignore[arg-type]


def test_bool_cents_raises() -> None:
    with pytest.raises(TypeError):
        Money(True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Money.from_cents(False)  # type: ignore[arg-type]


def test_bad_currency_code_raises() -> None:
    with pytest.raises(ValueError):
        Money(100, "usd")
    with pytest.raises(ValueError):
        Money(100, "US")
    with pytest.raises(ValueError):
        Money(100, "USDX")


def test_add_and_subtract_same_currency() -> None:
    assert Money(100) + Money(250) == Money(350)
    assert Money(300) - Money(125) == Money(175)


def test_add_different_currency_raises() -> None:
    with pytest.raises(ValueError):
        Money(100, "USD") + Money(100, "EUR")
    with pytest.raises(ValueError):
        Money(100, "USD") - Money(100, "EUR")


def test_multiply_by_int() -> None:
    assert Money(333) * 3 == Money(999)
    assert 3 * Money(333) == Money(999)
    with pytest.raises(TypeError):
        Money(100) * 1.5  # type: ignore[operator]
    with pytest.raises(TypeError):
        Money(100) * True  # type: ignore[operator]


def test_allocate_splits_and_sums_to_total() -> None:
    parts = Money(100).allocate([1, 1, 1])
    assert [p.cents for p in parts] == [34, 33, 33]
    assert sum(p.cents for p in parts) == 100


def test_allocate_ties_go_to_earlier_part() -> None:
    assert [p.cents for p in Money(101).allocate([1, 1, 1])] == [34, 34, 33]
    assert [p.cents for p in Money(5).allocate([1, 0, 1])] == [3, 0, 2]


def test_allocate_weighted() -> None:
    assert [p.cents for p in Money(1000).allocate([3, 1])] == [750, 250]


def test_allocate_empty_and_zero() -> None:
    assert Money(100).allocate([]) == []
    assert [p.cents for p in Money(0).allocate([1, 2])] == [0, 0]


def test_to_decimal_and_str() -> None:
    assert Money(1234).to_decimal() == Decimal("12.34")
    assert Money(1234).currency == "USD"
    assert str(Money(1234)) == "12.34 USD"
    assert str(Money(-1234)) == "-12.34 USD"


def test_json_round_trip() -> None:
    money = Money(1234, "EUR")
    payload = money.to_json()
    assert payload == {"cents": 1234, "currency": "EUR"}
    assert Money.from_json(payload) == money


def test_comparison_within_currency() -> None:
    assert Money(100) < Money(200)
    assert Money(200) >= Money(200)
    assert Money(100) != Money(101)
    with pytest.raises(ValueError):
        _ = Money(100, "USD") < Money(100, "EUR")
