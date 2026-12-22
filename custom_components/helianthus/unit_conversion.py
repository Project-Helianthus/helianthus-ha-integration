"""Exact wire-to-display conversions for promoted quantities."""

from decimal import Decimal
from enum import Enum, auto
from fractions import Fraction


class UnitConversion(Enum):
    """The reviewed conversions, selected by the consumer's descriptor."""

    JOULE_TO_KILOWATT_HOUR = auto()
    JOULE_TO_WATT_HOUR = auto()
    KELVIN_POINT_TO_CELSIUS = auto()
    KELVIN_DIFFERENCE_TO_CELSIUS = auto()
    RATIO_TO_PERCENT = auto()
    AMPERE_HOUR = auto()
    PASCAL_TO_BAR = auto()
    CUBIC_METRE_PER_SECOND_TO_LITRE_PER_MINUTE = auto()
    RECIPROCAL_SECOND_TO_REVOLUTION_PER_MINUTE = auto()


class NonterminatingWireValueError(ValueError):
    """The exact inverse result cannot be represented as a Decimal."""


_FACTORS = {
    UnitConversion.JOULE_TO_KILOWATT_HOUR: Fraction(1, 3_600_000),
    UnitConversion.JOULE_TO_WATT_HOUR: Fraction(1, 3_600),
    UnitConversion.KELVIN_POINT_TO_CELSIUS: Fraction(1),
    UnitConversion.KELVIN_DIFFERENCE_TO_CELSIUS: Fraction(1),
    UnitConversion.RATIO_TO_PERCENT: Fraction(100),
    UnitConversion.AMPERE_HOUR: Fraction(1),
    UnitConversion.PASCAL_TO_BAR: Fraction(1, 100_000),
    UnitConversion.CUBIC_METRE_PER_SECOND_TO_LITRE_PER_MINUTE: Fraction(60_000),
    UnitConversion.RECIPROCAL_SECOND_TO_REVOLUTION_PER_MINUTE: Fraction(60),
}
_OFFSETS = {UnitConversion.KELVIN_POINT_TO_CELSIUS: Fraction(-27_315, 100)}
_DISPLAY_PLACES = 12


def _scaled_decimal(coefficient: int, places: int, *, negative: bool) -> Decimal:
    digits = Decimal(abs(coefficient)).as_tuple().digits
    return Decimal((int(negative), digits, -places))


def _exact_decimal(value: Fraction) -> Decimal | None:
    """A reduced denominator divides a power of ten only if it is 2ᵃ·5ᵇ."""
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        return None
    places = max(twos, fives)
    coefficient = value.numerator * 2 ** (places - twos) * 5 ** (places - fives)
    return _scaled_decimal(coefficient, places, negative=value < 0)


def to_display(value: Decimal, conversion: UnitConversion) -> Decimal:
    """Convert from the wire unit, rounding only nonterminating results."""
    converted = Fraction(value) * _FACTORS[conversion] + _OFFSETS.get(conversion, 0)
    exact = _exact_decimal(converted)
    if exact is not None:
        return exact
    # Fraction's round uses exact integer arithmetic with ties to even.
    coefficient = round(converted * 10**_DISPLAY_PLACES)
    return _scaled_decimal(coefficient, _DISPLAY_PLACES, negative=converted < 0)


def to_wire(value: Decimal, conversion: UnitConversion) -> Decimal:
    """Convert to a Decimal wire value where the exact result terminates."""
    converted = (Fraction(value) - _OFFSETS.get(conversion, 0)) / _FACTORS[conversion]
    exact = _exact_decimal(converted)
    if exact is None:
        raise NonterminatingWireValueError(
            f"{conversion.name} produces a wire value with no exact Decimal representation"
        )
    return exact
