"""Home Assistant presentation for SemReg elements already mapped by HA."""

from __future__ import annotations

from collections.abc import Collection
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
    'evse.ac.total_active_power': HaPresentation('W', 'power', 'measurement'),
    'evse.ac.frequency': HaPresentation('Hz', 'frequency', 'measurement'),
    'evse.energy.session': HaPresentation('kWh', 'energy', 'total'),
    'evse.energy.lifetime': HaPresentation('kWh', 'energy', 'total'),
    'evse.limit.advertised_current': HaPresentation('A', 'current', 'measurement'),
    'evse.limit.configured_current': HaPresentation('A', 'current', 'measurement'),
    'evse.limit.allocated_current': HaPresentation('A', 'current', None),
    'evse.limit.actual_current': HaPresentation('A', 'current', 'measurement'),
}

_TEMPERATURE = HaPresentation('°C', 'temperature', 'measurement')
_TEMPERATURE_LIMIT = HaPresentation('°C', 'temperature', None)
_HUMIDITY = HaPresentation('%', 'humidity', 'measurement')
_LEVEL = HaPresentation('%', None, 'measurement')
_PRESSURE = HaPresentation('bar', 'pressure', 'measurement')
_PRESSURE_RATING = HaPresentation('bar', 'pressure', None)
_FLOW = HaPresentation('L/min', 'volume_flow_rate', 'measurement')
_FLOW_RATING = HaPresentation('L/min', 'volume_flow_rate', None)
_POWER = HaPresentation('W', 'power', 'measurement')
_ENERGY = HaPresentation('kWh', 'energy', 'total')
_DURATION = HaPresentation('s', 'duration', None)

# Heating values. They present the read-only sensors only; a setting control
# keeps the presentation of its wire unit. A temperature difference has no row.
_HEATING = {
    **dict.fromkeys((
        'thermal.measurement.air_temperature', 'thermal.measurement.circuit_flow_temperature',
        'thermal.measurement.circuit_return_temperature', 'thermal.measurement.coil_temperature',
        'thermal.measurement.collector_temperature', 'thermal.measurement.dew_point',
        'thermal.measurement.dhw_circuit_flow_temperature', 'thermal.measurement.dhw_circuit_return_temperature',
        'thermal.measurement.dhw_temperature', 'thermal.measurement.exhaust_air_temperature',
        'thermal.measurement.extract_air_temperature', 'thermal.measurement.heat_generator_flow_temperature',
        'thermal.measurement.heat_generator_return_temperature', 'thermal.measurement.outdoor_air_temperature',
        'thermal.measurement.outdoor_air_temperature_average',
        'thermal.measurement.outdoor_intake_air_temperature', 'thermal.measurement.pump_medium_temperature',
        'thermal.measurement.refrigerant_condensing_temperature',
        'thermal.measurement.refrigerant_evaporating_temperature', 'thermal.measurement.sensor_temperature',
        'thermal.measurement.solar_flow_temperature', 'thermal.measurement.solar_return_temperature',
        'thermal.measurement.store_bottom_temperature', 'thermal.measurement.store_temperature',
        'thermal.measurement.store_top_temperature', 'thermal.measurement.supply_air_temperature',
        'thermal.measurement.system_flow_temperature', 'thermal.measurement.terminal_unit_air_temperature',
        'thermal.room.measurement_air_temperature',
        'thermal.dhw.setpoint_temperature_value', 'thermal.room.setpoint_cooling_value',
        'thermal.room.setpoint_heating_value', 'thermal.room.setpoint_occupied_cooling',
        'thermal.room.setpoint_occupied_heating', 'thermal.room.setpoint_temperature_setpoint',
        'thermal.setpoint.circuit_fixed_flow_temperature', 'thermal.setpoint.circuit_flow_temperature',
        'thermal.setpoint.dhw_temperature_setpoint', 'thermal.setpoint.heat_generator_flow_temperature',
        'thermal.setpoint.occupied_cooling', 'thermal.setpoint.occupied_heating',
        'thermal.setpoint.temperature_setpoint', 'thermal.setpoint.terminal_unit_cooling',
        'thermal.setpoint.terminal_unit_heating', 'thermal.setpoint.unoccupied_cooling',
        'thermal.setpoint.unoccupied_heating',
    ), _TEMPERATURE),
    **dict.fromkeys((
        'thermal.dhw.boost_temporary_setpoint', 'thermal.dhw.setpoint_temperature_maximum',
        'thermal.dhw.setpoint_temperature_minimum', 'thermal.hold.setpoint',
        'thermal.limit.absolute_maximum_cooling_setpoint', 'thermal.limit.absolute_maximum_heating_setpoint',
        'thermal.limit.absolute_minimum_cooling_setpoint', 'thermal.limit.absolute_minimum_heating_setpoint',
        'thermal.limit.circuit_flow_temperature_maximum', 'thermal.limit.circuit_flow_temperature_minimum',
        'thermal.limit.heat_generator_dhw_charging_flow_temperature_maximum',
        'thermal.limit.heat_generator_heating_flow_temperature_maximum',
        'thermal.limit.maximum_cooling_setpoint', 'thermal.limit.maximum_heating_setpoint',
        'thermal.limit.minimum_cooling_setpoint', 'thermal.limit.minimum_heating_setpoint',
        'thermal.nameplate.pump_maximum_constant_temperature',
        'thermal.nameplate.pump_minimum_constant_temperature', 'thermal.preset.cooling_setpoint',
        'thermal.preset.heating_setpoint', 'thermal.program.entry_cooling_setpoint',
        'thermal.program.entry_heating_setpoint', 'thermal.room.limit_absolute_maximum_cooling_setpoint',
        'thermal.room.limit_absolute_maximum_heating_setpoint',
        'thermal.room.limit_absolute_minimum_cooling_setpoint',
        'thermal.room.limit_absolute_minimum_heating_setpoint',
        'thermal.room.limit_maximum_cooling_setpoint', 'thermal.room.limit_maximum_heating_setpoint',
        'thermal.room.limit_minimum_cooling_setpoint', 'thermal.room.limit_minimum_heating_setpoint',
        'thermal.room.setpoint_cooling_maximum', 'thermal.room.setpoint_cooling_minimum',
        'thermal.room.setpoint_heating_maximum', 'thermal.room.setpoint_heating_minimum',
    ), _TEMPERATURE_LIMIT),
    **dict.fromkeys((
        'thermal.measurement.circuit_humidity', 'thermal.measurement.humidity',
        'thermal.measurement.sensor_humidity', 'thermal.measurement.terminal_unit_humidity',
    ), _HUMIDITY),
    **dict.fromkeys((
        'thermal.air.volume_fraction', 'thermal.demand.cooling', 'thermal.demand.heating', 'thermal.demand.level',
        'thermal.dhw.charge_ratio', 'thermal.fan.speed_ratio', 'thermal.filter.condition',
        'thermal.measurement.pump_capacity', 'thermal.measurement.valve_level',
        'thermal.measurement.valve_position', 'thermal.setpoint.pump_level', 'thermal.setpoint.valve_target_level',
        'thermal.water_tank.condition',
    ), _LEVEL),
    **dict.fromkeys((
        'thermal.measurement.circuit_water_pressure', 'thermal.measurement.pump_pressure',
        'thermal.measurement.refrigerant_high_side_pressure',
        'thermal.measurement.refrigerant_low_side_pressure', 'thermal.measurement.system_water_pressure',
        'thermal.measurement.water_pressure',
    ), _PRESSURE),
    **dict.fromkeys((
        'thermal.nameplate.pump_maximum_compensated_pressure', 'thermal.nameplate.pump_maximum_constant_pressure',
        'thermal.nameplate.pump_maximum_pressure', 'thermal.nameplate.pump_minimum_compensated_pressure',
        'thermal.nameplate.pump_minimum_constant_pressure',
    ), _PRESSURE_RATING),
    **dict.fromkeys((
        'thermal.measurement.dhw_flow_rate', 'thermal.measurement.extract_air_flow',
        'thermal.measurement.flow_rate', 'thermal.measurement.heat_generator_flow_rate',
        'thermal.measurement.pump_flow_rate', 'thermal.measurement.supply_air_flow',
        'thermal.measurement.valve_flow_rate',
    ), _FLOW),
    **dict.fromkeys((
        'thermal.nameplate.pump_maximum_constant_flow', 'thermal.nameplate.pump_maximum_flow',
        'thermal.nameplate.pump_minimum_constant_flow',
    ), _FLOW_RATING),
    **dict.fromkeys((
        'thermal.measurement.electrical_power', 'thermal.measurement.pump_power',
        'thermal.measurement.solar_power', 'thermal.measurement.thermal_power',
    ), _POWER),
    'thermal.nameplate.cooling_capacity': HaPresentation('W', 'power', None),
    **dict.fromkeys((
        'thermal.energy.electrical_consumed', 'thermal.energy.heat_output', 'thermal.energy.pump_consumed',
        'thermal.energy.solar_yield',
    ), _ENERGY),
    # Heat still needed rises and falls; the energy class is for a total.
    'thermal.dhw.estimated_heat_required': HaPresentation('kWh', None, 'measurement'),
    **dict.fromkeys((
        'thermal.configuration.valve_default_open_duration', 'thermal.dhw.boost_duration',
        'thermal.hold.duration', 'thermal.valve.open_duration',
    ), _DURATION),
    'thermal.valve.remaining_duration': HaPresentation('s', 'duration', 'measurement'),
    'thermal.measurement.pump_running_time': HaPresentation('s', 'duration', 'total'),
    'thermal.nameplate.store_volume': HaPresentation('m³', 'volume', None),
    # Quantities without a Home Assistant class, which still have statistics.
    'thermal.air.mass_concentration': HaPresentation('kg/m³', None, 'measurement'),
    'thermal.air.radon_concentration': HaPresentation('Bq/m³', None, 'measurement'),
    'thermal.fan.speed_step': HaPresentation(None, None, 'measurement'),
    'thermal.measurement.compressor_speed': HaPresentation('rpm', None, 'measurement'),
    'thermal.measurement.pump_speed': HaPresentation('rpm', None, 'measurement'),
}

# The ordinary heating values, which are visible. Limits, ratings, programs,
# presets and configuration values are advanced.
_ORDINARY_HEATING = frozenset((
    *(element for element, presentation in _HEATING.items() if presentation in (
        _TEMPERATURE, _HUMIDITY, _PRESSURE, _FLOW, _POWER, _ENERGY)),
    'thermal.action.state', 'thermal.action.zone_state', 'thermal.air.level', 'thermal.air.mass_concentration',
    'thermal.air.radon_concentration', 'thermal.air.volume_fraction', 'thermal.demand.cooling',
    'thermal.demand.heating', 'thermal.demand.level', 'thermal.dhw.boost_state', 'thermal.dhw.charge_ratio',
    'thermal.dhw.estimated_heat_required', 'thermal.fan.mode', 'thermal.fan.speed_ratio',
    'thermal.fan.speed_step', 'thermal.hold.state', 'thermal.measurement.air_quality',
    'thermal.measurement.louver_position', 'thermal.measurement.valve_level',
    'thermal.measurement.valve_position', 'thermal.mode.dhw', 'thermal.mode.pump_operation',
    'thermal.mode.system', 'thermal.mode.terminal_unit', 'thermal.mode.ventilation', 'thermal.mode.zone',
    'thermal.mode.zone_cooling', 'thermal.room.mode_zone', 'thermal.room.mode_zone_cooling',
    'thermal.setpoint.pump_level', 'thermal.setpoint.valve_target_level', 'thermal.setpoint.valve_target_state',
    'thermal.status.occupancy', 'thermal.status.pump_running', 'thermal.status.terminal_unit_power',
    'thermal.status.valve_state', 'thermal.status.window', 'thermal.status.zone_running_state',
))

_NO_PRESENTATION = HaPresentation()

# Wire unit -> the unit shown when no display unit applies.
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
# Wire unit of a quantity kind -> display unit and conversion of every element
# without a mapped presentation.
_QUANTITY_KINDS = {
    "unit.joule": ("kWh", UnitConversion.JOULE_TO_KILOWATT_HOUR),
    "unit.kelvin": ("°C", UnitConversion.KELVIN_POINT_TO_CELSIUS),
    "unit.ratio": ("%", UnitConversion.RATIO_TO_PERCENT),
    "unit.pascal": ("bar", UnitConversion.PASCAL_TO_BAR),
    "unit.cubic_metre_per_second": ("L/min", UnitConversion.CUBIC_METRE_PER_SECOND_TO_LITRE_PER_MINUTE),
    "unit.reciprocal_second": ("rpm", UnitConversion.RECIPROCAL_SECOND_TO_REVOLUTION_PER_MINUTE),
}
# The catalog declares kelvin for a temperature and for a temperature
# difference alike; only the last word of the element ID tells them apart.
_TEMPERATURE_DIFFERENCES = ("_step", "_offset", "_delta", "_deadband", "_amount")


def presentation_for(element_id: str, *, operation_argument: bool = False) -> HaPresentation:
    """Return HA presentation without using class availability as a filter."""
    presentation = _PRESENTATION.get(element_id, _NO_PRESENTATION)
    if operation_argument and presentation.state_class is not None:
        return replace(presentation, state_class=None)
    return presentation


def visible_by_default(element_id: str, planes: Collection[str]) -> bool:
    """Return whether an element is an ordinary one, which is not hidden.

    An element that the catalog puts on the diagnostic plane is diagnostic. An
    element that is neither mapped nor an ordinary heating value is advanced.
    """
    return ((element_id in _PRESENTATION or element_id in _ORDINARY_HEATING)
            and "diagnostic" not in planes)


def _quantity_kind(element_id: str, wire_unit: str) -> tuple[HaPresentation, UnitConversion | None]:
    """Return the display unit that the wire unit alone decides, without HA classes."""
    if wire_unit == "unit.kelvin" and element_id.endswith(_TEMPERATURE_DIFFERENCES):
        return HaPresentation("°C"), UnitConversion.KELVIN_DIFFERENCE_TO_CELSIUS
    unit, conversion = _QUANTITY_KINDS.get(wire_unit, (_WIRE_UNITS.get(wire_unit), None))
    return HaPresentation(unit), conversion


def element_presentation(
    element_id: str, wire_unit: str, *, operation_argument: bool = False,
) -> tuple[HaPresentation, UnitConversion | None]:
    """Return the presentation of one element and its wire-to-display conversion."""
    presentation = presentation_for(element_id, operation_argument=operation_argument)
    conversion = _CONVERSIONS.get((wire_unit, presentation.display_unit))
    mapped = conversion is not None or _WIRE_UNITS.get(wire_unit) in (None, presentation.display_unit)
    if element_id not in _PRESENTATION or not mapped:
        return _quantity_kind(element_id, wire_unit)
    return presentation, conversion


def sensor_presentation(
    element_id: str, wire_unit: str, *, operation_argument: bool = False,
) -> tuple[HaPresentation, UnitConversion | None]:
    """Return the presentation and conversion of the read-only sensor of one element.

    A heating class applies only while the wire unit gives its display unit.
    """
    heating = _HEATING.get(element_id)
    if heating is None:
        return element_presentation(element_id, wire_unit, operation_argument=operation_argument)
    shown, conversion = _quantity_kind(element_id, wire_unit)
    if shown.display_unit != heating.display_unit:
        return shown, conversion
    return (replace(heating, state_class=None) if operation_argument else heating), conversion
