"""Home Assistant presentation for SemReg elements already mapped by HA."""

from __future__ import annotations

from dataclasses import dataclass, replace

from .unit_conversion import UnitConversion


@dataclass(frozen=True)
class HaPresentation:
    display_unit: str | None = None
    device_class: str | None = None
    state_class: str | None = None


# Only HA presentation lives here. The SemReg catalog owns value kinds and
# dimensions, independently of whether a device or state class is available.
_PRESENTATION = {
    'pv.dc.voltage': HaPresentation('V', 'voltage', 'measurement'),
    'pv.dc.current': HaPresentation('A', 'current', 'measurement'),
    'pv.dc.power': HaPresentation('W', 'power', 'measurement'),
    'pv.ac.voltage': HaPresentation('V', 'voltage', 'measurement'),
    'pv.ac.current': HaPresentation('A', 'current', 'measurement'),
    'pv.ac.active_power': HaPresentation('W', 'power', 'measurement'),
    'pv.ac.frequency': HaPresentation('Hz', 'frequency', 'measurement'),
    'pv.ac.power_factor': HaPresentation(None, None, 'measurement'),
    'pv.energy.generated': HaPresentation('kWh', 'energy', 'total'),
    'pv.temperature.inverter': HaPresentation('°C', 'temperature', 'measurement'),
    'pv.limit.active_power': HaPresentation('W', 'power', None),
    'pv.limit.export_power': HaPresentation('W', 'power', None),
    'pv.dc.aggregate_voltage': HaPresentation('V', 'voltage', 'measurement'),
    'pv.dc.aggregate_current': HaPresentation('A', 'current', 'measurement'),
    'pv.dc.aggregate_power': HaPresentation('W', 'power', 'measurement'),
    'pv.ac.aggregate_voltage': HaPresentation('V', 'voltage', 'measurement'),
    'pv.ac.aggregate_current': HaPresentation('A', 'current', 'measurement'),
    'pv.ac.aggregate_active_power': HaPresentation('W', 'power', 'measurement'),
    'storage.state.soc': HaPresentation('%', None, 'measurement'),
    'storage.state.soh': HaPresentation('%', None, 'measurement'),
    'storage.pack.voltage': HaPresentation('V', 'voltage', 'measurement'),
    'storage.pack.current': HaPresentation('A', 'current', 'measurement'),
    'storage.pack.power': HaPresentation('W', 'power', 'measurement'),
    'storage.energy.charged': HaPresentation('kWh', 'energy', 'total'),
    'storage.energy.discharged': HaPresentation('kWh', 'energy', 'total'),
    'storage.capacity.charge': HaPresentation('Ah', None, 'measurement'),
    'storage.capacity.discharge': HaPresentation('Ah', None, 'measurement'),
    'storage.temperature.pack': HaPresentation('°C', 'temperature', 'measurement'),
    'storage.temperature.cell': HaPresentation('°C', 'temperature', 'measurement'),
    'storage.cell.voltage_minimum': HaPresentation('V', 'voltage', 'measurement'),
    'storage.cell.voltage_maximum': HaPresentation('V', 'voltage', 'measurement'),
    'storage.limit.charge_power': HaPresentation('W', 'power', 'measurement'),
    'storage.limit.discharge_power': HaPresentation('W', 'power', 'measurement'),
    'infrastructure.ac.active_power': HaPresentation('W', 'power', 'measurement'),
    'infrastructure.ac.apparent_power': HaPresentation('VA', 'apparent_power', 'measurement'),
    'infrastructure.ac.current': HaPresentation('A', 'current', 'measurement'),
    'infrastructure.ac.frequency': HaPresentation('Hz', 'frequency', 'measurement'),
    'infrastructure.ac.power_factor': HaPresentation(None, None, 'measurement'),
    'infrastructure.ac.reactive_power': HaPresentation('var', 'reactive_power', 'measurement'),
    'infrastructure.ac.voltage': HaPresentation('V', 'voltage', 'measurement'),
    'infrastructure.energy.export': HaPresentation('kWh', 'energy', 'total'),
    'infrastructure.energy.import': HaPresentation('kWh', 'energy', 'total'),
    'infrastructure.power.apparent': HaPresentation('VA', 'apparent_power', 'measurement'),
    'infrastructure.power.export_active': HaPresentation('W', 'power', 'measurement'),
    'infrastructure.power.export_reactive': HaPresentation('var', 'reactive_power', 'measurement'),
    'infrastructure.power.import_active': HaPresentation('W', 'power', 'measurement'),
    'infrastructure.power.import_reactive': HaPresentation('var', 'reactive_power', 'measurement'),
    'evse.ac.voltage': HaPresentation('V', 'voltage', 'measurement'),
    'evse.ac.current': HaPresentation('A', 'current', 'measurement'),
    'evse.ac.active_power': HaPresentation('W', 'power', 'measurement'),
    'evse.ac.frequency': HaPresentation('Hz', 'frequency', 'measurement'),
    'evse.energy.session': HaPresentation('kWh', 'energy', 'total'),
    'evse.energy.lifetime': HaPresentation('kWh', 'energy', 'total'),
    'evse.limit.advertised_current': HaPresentation('A', 'current', 'measurement'),
    'evse.limit.configured_current': HaPresentation('A', 'current', 'measurement'),
    'evse.limit.allocated_current': HaPresentation('A', 'current', None),
    'evse.limit.actual_current': HaPresentation('A', 'current', 'measurement'),
}

_NO_PRESENTATION = HaPresentation()

# Wire unit -> the unit shown when an element has no mapped presentation.
_WIRE_UNITS = {
    "unit.ampere": "A", "unit.ampere_hour": "Ah", "unit.becquerel_per_cubic_metre": "Bq/m³",
    "unit.cubic_metre": "m³", "unit.cubic_metre_per_second": "m³/s", "unit.hertz": "Hz",
    "unit.joule": "J", "unit.kelvin": "K", "unit.kilogram_per_cubic_metre": "kg/m³",
    "unit.kilogram_per_joule": "kg/J", "unit.metre": "m", "unit.ohm": "Ω", "unit.pascal": "Pa",
    "unit.radian": "rad", "unit.reciprocal_second": "1/s", "unit.second": "s", "unit.volt": "V",
    "unit.volt_ampere": "VA", "unit.volt_ampere_reactive": "var",
    "unit.volt_ampere_reactive_second": "var·s", "unit.volt_ampere_second": "VA·s", "unit.watt": "W",
}
# (wire unit, display unit) -> exact conversion. Other pairs show the wire number.
_CONVERSIONS = {
    ("unit.joule", "kWh"): UnitConversion.JOULE_TO_KILOWATT_HOUR,
    ("unit.joule", "Wh"): UnitConversion.JOULE_TO_WATT_HOUR,
    ("unit.kelvin", "°C"): UnitConversion.KELVIN_POINT_TO_CELSIUS,
    ("unit.ratio", "%"): UnitConversion.RATIO_TO_PERCENT,
}


def presentation_for(element_id: str, *, operation_argument: bool = False) -> HaPresentation:
    """Return HA presentation without using class availability as a filter."""
    presentation = _PRESENTATION.get(element_id, _NO_PRESENTATION)
    if operation_argument and presentation.state_class is not None:
        return replace(presentation, state_class=None)
    return presentation


def element_presentation(
    element_id: str, wire_unit: str, *, operation_argument: bool = False,
) -> tuple[HaPresentation, UnitConversion | None]:
    """Return the presentation of one element and its wire-to-display conversion."""
    presentation = presentation_for(element_id, operation_argument=operation_argument)
    conversion = _CONVERSIONS.get((wire_unit, presentation.display_unit))
    wire_symbol = _WIRE_UNITS.get(wire_unit)
    if conversion is None and wire_symbol not in (None, presentation.display_unit):
        # Without a mapped unit pair the number stays a wire number, in the wire unit.
        return HaPresentation(display_unit=wire_symbol), None
    return presentation, conversion
