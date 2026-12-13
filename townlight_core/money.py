# SPDX-License-Identifier: Apache-2.0
"""One money type for Townlight Core.

Amounts are whole cents held as an ``int`` alongside an ISO-style three-letter
upper-case currency code. Fractional input is rounded to cents exactly once,
using :data:`ROUNDING` (``decimal.ROUND_HALF_EVEN``). There is deliberately no
constructor from ``float``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

ROUNDING = ROUND_HALF_EVEN

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_CENT = Decimal(1)


def _check_cents(cents: Any) -> int:
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError(
            f"Money cents must be an int, not {type(cents).__name__}; "
            "use Money.from_decimal() for fractional amounts"
        )
    return cents


def _check_currency(currency: Any) -> str:
    if not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency):
        raise ValueError(
            f"Invalid currency code {currency!r}: expected three upper-case letters"
        )
    return currency


@dataclass(frozen=True, eq=False)
class Money:
    """An exact amount of money: integer cents plus a currency code."""

    cents: int
    currency: str = "USD"

    def __post_init__(self) -> None:
        _check_cents(self.cents)
        _check_currency(self.currency)

    # -- constructors -----------------------------------------------------
    @classmethod
    def from_decimal(cls, value: Decimal | str, currency: str = "USD") -> Money:
        """Round a ``Decimal`` or decimal string to the nearest cent."""
        if isinstance(value, (bool, float)):
            raise TypeError(
                "Money.from_decimal() accepts Decimal or str, not "
                f"{type(value).__name__}; pass float as a string to avoid binary error"
            )
        if not isinstance(value, (Decimal, str)):
            raise TypeError(
                f"Money.from_decimal() accepts Decimal or str, not {type(value).__name__}"
            )
        rounded = (Decimal(value) * 100).quantize(_CENT, rounding=ROUNDING)
        return cls(int(rounded), currency)

    @classmethod
    def from_cents(cls, cents: int, currency: str = "USD") -> Money:
        """Build from an exact integer number of cents."""
        return cls(_check_cents(cents), currency)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Money:
        """Rebuild from the ``to_json()`` shape."""
        if not isinstance(data, dict):
            raise TypeError("Money.from_json() expects a mapping")
        try:
            cents = data["cents"]
            currency = data.get("currency", "USD")
        except KeyError as exc:
            raise ValueError("Money JSON requires a 'cents' key") from exc
        return cls(cents, currency)

    # -- arithmetic -------------------------------------------------------
    def _same_currency(self, other: Money) -> str:
        if self.currency != other.currency:
            raise ValueError(
                f"Cannot combine {self.currency} with {other.currency}"
            )
        return self.currency

    def __add__(self, other: object) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        return Money(self.cents + other.cents, self._same_currency(other))

    def __sub__(self, other: object) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        return Money(self.cents - other.cents, self._same_currency(other))

    def __mul__(self, factor: object) -> Money:
        if isinstance(factor, bool) or not isinstance(factor, int):
            raise TypeError(
                f"Money can only be multiplied by an int, not {type(factor).__name__}"
            )
        return Money(self.cents * factor, self.currency)

    __rmul__ = __mul__

    def __neg__(self) -> Money:
        return Money(-self.cents, self.currency)

    def allocate(self, parts: list[int]) -> list[Money]:
        """Split by integer weights so the parts sum exactly to this total.

        Uses the largest-remainder method; ties go to the earlier part.
        """
        weights = list(parts)
        for weight in weights:
            if isinstance(weight, bool) or not isinstance(weight, int):
                raise TypeError("Allocate weights must be ints")
            if weight < 0:
                raise ValueError("Allocate weights must not be negative")
        if not weights:
            return []

        total_weight = sum(weights)
        if total_weight == 0:
            if self.cents == 0:
                return [Money(0, self.currency) for _ in weights]
            raise ValueError("Allocate weights must not sum to zero")

        sign = -1 if self.cents < 0 else 1
        magnitude = abs(self.cents)
        bases: list[int] = []
        remainders: list[int] = []
        for weight in weights:
            share = magnitude * weight
            bases.append(share // total_weight)
            remainders.append(share % total_weight)

        leftover = magnitude - sum(bases)
        # Ties go to the earlier part: sort by remainder desc, index asc.
        order = sorted(range(len(weights)), key=lambda i: (-remainders[i], i))
        for i in order[:leftover]:
            bases[i] += 1

        return [Money(sign * base, self.currency) for base in bases]

    # -- output -----------------------------------------------------------
    def to_decimal(self) -> Decimal:
        """The amount as an exact two-place ``Decimal``."""
        return Decimal(self.cents).scaleb(-2)

    def to_json(self) -> dict[str, Any]:
        return {"cents": self.cents, "currency": self.currency}

    def __str__(self) -> str:
        return f"{self.to_decimal():.2f} {self.currency}"

    def __repr__(self) -> str:
        return f"Money(cents={self.cents!r}, currency={self.currency!r})"

    # -- comparison (within one currency only) ----------------------------
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        return self.cents == other.cents and self.currency == other.currency

    def __hash__(self) -> int:
        return hash((self.cents, self.currency))

    def _compare(self, other: object) -> int:
        if not isinstance(other, Money):
            raise TypeError(f"Cannot compare Money with {type(other).__name__}")
        self._same_currency(other)
        return (self.cents > other.cents) - (self.cents < other.cents)

    def __lt__(self, other: object) -> bool:
        return self._compare(other) < 0

    def __le__(self, other: object) -> bool:
        return self._compare(other) <= 0

    def __gt__(self, other: object) -> bool:
        return self._compare(other) > 0

    def __ge__(self, other: object) -> bool:
        return self._compare(other) >= 0
