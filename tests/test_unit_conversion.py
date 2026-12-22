"""Exact conversion at the Home Assistant display boundary."""

from decimal import Decimal, Inexact, ROUND_DOWN, Rounded, localcontext

import pytest

from custom_components.helianthus.unit_conversion import (
    NonterminatingWireValueError,
    UnitConversion,
    to_display,
    to_wire,
)


@pytest.mark.parametrize(
    ("conversion", "wire", "display"),
    [
        (UnitConversion.JOULE_TO_KILOWATT_HOUR, "900000", "0.25"),
        (UnitConversion.JOULE_TO_WATT_HOUR, "4500", "1.25"),
        (UnitConversion.KELVIN_POINT_TO_CELSIUS, "233.15", "-40"),
        (UnitConversion.KELVIN_DIFFERENCE_TO_CELSIUS, "-3.015", "-3.015"),
        (UnitConversion.RATIO_TO_PERCENT, "0.12345", "12.345"),
        (UnitConversion.AMPERE_HOUR, "12.345", "12.345"),
        (UnitConversion.PASCAL_TO_BAR, "123456", "1.23456"),
        (UnitConversion.CUBIC_METRE_PER_SECOND_TO_LITRE_PER_MINUTE, "0.000125", "7.5"),
        (UnitConversion.RECIPROCAL_SECOND_TO_REVOLUTION_PER_MINUTE, "0.0125", "0.75"),
    ],
)
def test_exact_conversions_in_both_directions(conversion, wire, display):
    wire = Decimal(wire)
    display = Decimal(display)
    with localcontext(prec=2, rounding=ROUND_DOWN) as context:
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        converted = to_display(wire, conversion)
        restored = to_wire(display, conversion)
    assert isinstance(converted, Decimal)
    assert isinstance(restored, Decimal)
    assert converted == display
    assert restored == wire


@pytest.mark.parametrize(
    ("conversion", "wire", "display"),
    [
        (UnitConversion.JOULE_TO_WATT_HOUR, "1200", "0.333333333333"),
        (UnitConversion.JOULE_TO_WATT_HOUR, "2400", "0.666666666667"),
        (UnitConversion.JOULE_TO_WATT_HOUR, "-2400", "-0.666666666667"),
        (UnitConversion.JOULE_TO_KILOWATT_HOUR, "2400000", "0.666666666667"),
        (UnitConversion.JOULE_TO_WATT_HOUR, "0.0000000017999", "0.000000000000"),
        (UnitConversion.JOULE_TO_WATT_HOUR, "0.0000000018001", "0.000000000001"),
        (
            UnitConversion.JOULE_TO_WATT_HOUR,
            "36000000000000000000000002400",
            "10000000000000000000000000.666666666667",
        ),
    ],
)
def test_only_nonterminating_display_results_round(conversion, wire, display):
    source = Decimal(wire)
    before = source.as_tuple()
    with localcontext(prec=2, rounding=ROUND_DOWN) as context:
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        result = to_display(source, conversion)
    assert result.as_tuple() == Decimal(display).as_tuple()
    assert source.as_tuple() == before


def test_exact_result_at_half_of_a_display_quantum_is_preserved():
    conversion = UnitConversion.JOULE_TO_WATT_HOUR
    wire = Decimal("0.0000000018")
    display = Decimal("0.0000000000005")
    with localcontext(prec=1, rounding=ROUND_DOWN) as context:
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        assert to_display(wire, conversion) == display
        assert to_wire(display, conversion) == wire


def test_exact_temperature_point_retains_small_fraction_at_low_precision():
    conversion = UnitConversion.KELVIN_POINT_TO_CELSIUS
    wire = Decimal("273.1500000000000000001")
    display = Decimal("0.0000000000000000001")
    with localcontext(prec=1, rounding=ROUND_DOWN) as context:
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        assert to_display(wire, conversion) == display
        assert to_wire(display, conversion) == wire


@pytest.mark.parametrize(
    "conversion",
    [
        UnitConversion.CUBIC_METRE_PER_SECOND_TO_LITRE_PER_MINUTE,
        UnitConversion.RECIPROCAL_SECOND_TO_REVOLUTION_PER_MINUTE,
    ],
)
def test_nonterminating_wire_result_has_no_display_rounding_policy(conversion):
    with pytest.raises(NonterminatingWireValueError):
        to_wire(Decimal("1"), conversion)
