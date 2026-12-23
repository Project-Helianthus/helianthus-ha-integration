"""HA presentation and served catalog roles are tested as distinct contracts."""

from decimal import Decimal
import json

import pytest

from test_semantic_snapshot_client import value
from test_semantic_snapshot_sensors import readable, refresh, setup, shared
from test_thermal_lens_entities import (
    Installation, installation,
    isolated_home_assistant,  # noqa: F401
)


DIGEST = "sha256:" + "1" * 64
PACK = {"id": "helianthus.pack.pv", "version": "1.0.0"}


def ref(element_id):
    return {"id": element_id, "version": "1.0.0", "owner": {"kind": "pack", "pack": PACK}}


def catalog_entry(element_id, *, value_kind="quantity", symbols=None, operation=None):
    entry = dict.fromkeys(("ResourceKind", "Relation", "Dimension", "Service", "Fact", "Capability",
                           "Operation", "EffectRule", "KernelState", "Presentation", "Event"))
    entry.update(Ref=ref(element_id), ElementKind="fact", Disposition="member", Planes=["energy"],
                 Reason="", Tracking="", Admission={"Arm": "accepted_pack", "Evidence": ["fixture"],
                                                     "ResearchReport": ""})
    if operation is None:
        entry["Fact"] = {"ValueKind": value_kind, "Symbols": symbols, "Aggregation": "not_applicable",
                         "Direction": "not_applicable", "SignReference": None, "Qualifiers": None,
                         "Subject": {"Status": "resolved", "Kind": "resource.inverter",
                                     "Dimension": ref("pv.dimension.inverter"), "QualifierDimension": None}}
    else:
        entry.update(ElementKind="operation", Operation=operation)
    return entry


def catalog(*entries, field_metadata=()):
    from custom_components.helianthus.graph_read import decode_catalog_metadata

    return decode_catalog_metadata({"digest": DIGEST, "status": "accepted", "entries": list(entries),
                                    "lenses": [], "planes": [], "field_metadata": list(field_metadata)})


def test_catalog_keeps_an_unclassified_member_and_only_published_semantic_metadata():
    from custom_components.helianthus.ha_class_map import presentation_for

    decoded = catalog(catalog_entry("pv.accuracy.measured", value_kind="boolean"),
                      catalog_entry("pv.status.operating", value_kind="symbol"),
                      catalog_entry("pv.energy.generated"))
    fact = decoded.fact(PACK["id"], PACK["version"], "pv.accuracy.measured")
    assert fact.value_kind == "boolean"
    assert fact.disposition == "member"
    assert fact.subject_dimension.element_id == "pv.dimension.inverter"
    assert presentation_for(fact.definition.element_id).device_class is None
    status = decoded.fact(PACK["id"], PACK["version"], "pv.status.operating")
    assert status.symbols is None
    energy = decoded.fact(PACK["id"], PACK["version"], "pv.energy.generated")
    presentation = presentation_for(energy.definition.element_id)
    assert (presentation.display_unit, presentation.device_class, presentation.state_class) == ("kWh", "energy", "total")
    assert decoded.fact(PACK["id"], "1.1.0", "pv.energy.generated") is None


def test_catalog_argument_has_no_state_class_even_when_read_presentation_has_one():
    from custom_components.helianthus.ha_class_map import presentation_for

    argument = ref("pv.energy.generated")
    operation = {"Argument": argument, "Capability": ref("pv.capability.energize"),
                 "EffectRule": ref("pv.effect.energize"), "Parameters": None, "Release": None}
    decoded = catalog(catalog_entry("pv.energy.generated"),
                      catalog_entry("pv.operation.energize", operation=operation))
    fact = decoded.fact(PACK["id"], PACK["version"], "pv.energy.generated")
    assert fact.definition in decoded.operation_arguments
    assert presentation_for(fact.definition.element_id).state_class == "total"
    argument_presentation = presentation_for(fact.definition.element_id, operation_argument=True)
    assert argument_presentation.display_unit == "kWh"
    assert argument_presentation.state_class is None


def test_quantity_with_no_home_assistant_device_class_remains_an_entity():
    row = ("storage", "1.1.0", "storage.state.soc", "storage.dimension.pack", "unit.ratio")
    _, _, _, entities = setup([readable(*row, number="75", exponent=-2)])
    sensor, = shared(entities)
    assert sensor.available and sensor.native_value == Decimal("75")
    assert sensor._attr_device_class is None
    assert sensor._attr_native_unit_of_measurement == "%"
    assert sensor._attr_state_class == "measurement"


def test_catalog_rejects_duplicate_entries_and_unknown_fact_metadata():
    from custom_components.helianthus.graph_read import GraphReadError

    entry = catalog_entry("pv.status.operating", value_kind="symbol", symbols=["generating", "standby"])
    assert catalog(entry).fact(PACK["id"], PACK["version"], entry["Ref"]["id"]).symbols == ("generating", "standby")
    with pytest.raises(GraphReadError, match="duplicate element"):
        catalog(entry, entry)
    entry["Fact"]["UnpublishedMetadata"] = True
    with pytest.raises(GraphReadError, match="unknown member"):
        catalog(entry)



def test_migration_uses_supplied_catalog_without_reclassifying_saved_metadata():
    from custom_components.helianthus.semantic_migration_plan import build_migration_plan
    from test_semantic_migration_plan import fixture

    data = fixture()
    element = data["requests"][0]["key"]["fact_id"]
    published = catalog_entry(element)
    published["Fact"]["Subject"]["Dimension"] = ref("pv.dimension.phase")
    declaration = {
        "definition": {"pack": PACK, "id": element, "version": "1.0.0"}, "value_kind": "quantity",
        "unit": {"state": "declared", "ref": {"pack": PACK, "id": "unit.volt", "version": "1.0.0"}},
        "minimum": {"state": "unknown"}, "maximum": {"state": "unbounded"},
        "symbols": {"state": "not_applicable"},
    }
    before = build_migration_plan(**data)
    assert len(before["proposed"]) == 1
    assert build_migration_plan(**data, catalog=catalog(published, field_metadata=[declaration])) == before
    result = build_migration_plan(**data, catalog=catalog(published))
    assert result == {"proposed": [], "rejected": [
        {"index": 0, "reason": "migration fact has no declared catalog unit"}]}
    declaration["unit"] = {"state": "unknown"}
    assert build_migration_plan(**data, catalog=catalog(published, field_metadata=[declaration])) == result

    wrong_dimension = catalog_entry(element)
    result = build_migration_plan(**data, catalog=catalog(wrong_dimension))
    assert result == {"proposed": [], "rejected": [
        {"index": 0, "reason": "migration fact has incompatible catalog subject dimension"}]}
    published["Fact"]["ValueKind"] = "boolean"
    result = build_migration_plan(**data, catalog=catalog(published))
    assert result == {"proposed": [], "rejected": [
        {"index": 0, "reason": "migration fact has incompatible catalog value kind"}]}


@pytest.mark.parametrize("declared", [False, True], ids=["no field metadata", "unit unknown"])
def test_a_promoted_quantity_without_a_mapping_or_a_declared_unit_is_shown_in_its_wire_unit(declared):
    element = "pv.accuracy.measured"
    record = readable("pv", "1.0.0", element, "pv.dimension.inverter", "unit.ohm")
    unknown = {"state": "unknown"}
    metadata = [{"definition": {"pack": PACK, "id": element, "version": "1.0.0"}, "value_kind": "quantity",
                 "unit": unknown, "minimum": unknown, "maximum": unknown, "symbols": {"state": "not_applicable"}}]
    graph = {"entries": [catalog_entry(element)], "field_metadata": metadata if declared else None}
    client, coordinator, _, entities = setup([record], **graph)
    sensor, = shared(entities)
    assert sensor.available and sensor.native_value == Decimal("12.5")
    assert (sensor._attr_native_unit_of_measurement, sensor._attr_device_class, sensor._attr_state_class) == (
        "Ω", None, None)
    # The unit of the entity is fixed: a reading in another unit is not shown under it.
    client.payload = {"semantic_snapshot": {"assets": [
        readable("pv", "1.0.0", element, "pv.dimension.inverter", "unit.volt")]}}
    refresh(coordinator)
    assert coordinator.last_update_success and not sensor.available


def test_a_promoted_symbol_without_field_metadata_shows_only_the_symbols_of_its_catalog_entry():
    element = "pv.accuracy.state"
    record = readable("pv", "1.0.0", element, "pv.dimension.inverter", "unit.ohm")
    symbol = {"namespace": element, "token": "exact", "known": True}
    record["snapshot"]["facts"][0]["candidates"][0]["value"] = value("symbol", symbol)
    entry = catalog_entry(element, value_kind="symbol", symbols=[element + ".exact", element + ".rough"])
    client, coordinator, _, entities = setup([record], entries=[entry])
    sensor, = shared(entities)
    assert sensor.available and sensor.native_value == "exact"
    symbol["token"] = "other"
    refresh(coordinator)
    assert coordinator.last_update_success and not sensor.available


def test_an_element_that_the_catalog_does_not_promote_gets_no_entity():
    element = "pv.accuracy.measured"
    record = readable("pv", "1.0.0", element, "pv.dimension.inverter", "unit.ohm")
    entry = {**catalog_entry(element), "Disposition": "unsupported"}
    assert shared(setup([record], entries=[entry])[3]) == []
    assert shared(setup([record])[3]) == []


@pytest.mark.parametrize("wire_unit, coefficient, exponent, display, unit", [
    ("unit.joule", "9", 5, "0.25", "kWh"),
    ("unit.joule", "12", 5, "0.333333333333", "kWh"),
    ("unit.kelvin", "29815", -2, "25", "°C"),
    ("unit.ratio", "125", -3, "12.5", "%"),
    ("unit.pascal", "15", 4, "1.5", "bar"),
    ("unit.cubic_metre_per_second", "2", -4, "12", "L/min"),
    ("unit.reciprocal_second", "25", 0, "1500", "rpm"),
])
def test_a_quantity_without_a_mapping_is_shown_in_the_display_unit_of_its_kind(
        wire_unit, coefficient, exponent, display, unit):
    element = "pv.accuracy.measured"
    record = readable("pv", "1.0.0", element, "pv.dimension.inverter", wire_unit, number=coefficient, exponent=exponent)
    sensor, = shared(setup([record], entries=[catalog_entry(element)])[3])
    assert sensor.available and sensor.native_value == Decimal(display)
    assert (sensor._attr_native_unit_of_measurement, sensor._attr_device_class, sensor._attr_state_class) == (
        unit, None, None)


def test_every_recorded_element_of_a_converted_kind_has_its_display_unit():
    """A temperature difference keeps its magnitude; the zero point applies to temperatures only."""
    from custom_components.helianthus.graph_read import decode_catalog_metadata
    from custom_components.helianthus.ha_class_map import element_presentation
    from custom_components.helianthus.unit_conversion import UnitConversion
    from semantic_graph_fixtures import recorded_reply

    recorded = decode_catalog_metadata(json.loads(recorded_reply("semantic_element_catalog")))
    shown, differences = {}, set()
    for ref, declared in recorded.field_metadata.items():
        if declared.unit.definition is not None:
            presentation, conversion = element_presentation(ref.element_id, declared.unit.definition.element_id)
            shown.setdefault(declared.unit.definition.element_id, set()).add(presentation.display_unit)
            if conversion is UnitConversion.KELVIN_DIFFERENCE_TO_CELSIUS:
                differences.add(ref.element_id)
    assert (shown["unit.joule"], shown["unit.kelvin"]) == ({"kWh"}, {"°C"})
    # The mapped power factors keep their number without a unit.
    assert shown["unit.ratio"] == {"%", None}
    assert differences == {
        "thermal.calibration.temperature_offset", "thermal.configuration.emergency_heat_delta",
        "thermal.dhw.setpoint_temperature_step", "thermal.limit.minimum_setpoint_deadband",
        "thermal.limit.setpoint_step", "thermal.room.limit_setpoint_step", "thermal.room.setpoint_cooling_step",
        "thermal.room.setpoint_heating_step", "thermal.setpoint.change_amount"}


def test_the_total_charging_power_is_a_measured_power_in_watts():
    from custom_components.helianthus.ha_class_map import HaPresentation, sensor_presentation, visible_by_default

    element = "evse.ac.total_active_power"
    assert sensor_presentation(element, "unit.watt") == (HaPresentation("W", "power", "measurement"), None)
    assert visible_by_default(element, ("energy",))


@pytest.mark.parametrize("element, dimension, unit, planes, stale, visible", [
    ("pv.ac.power_factor", "pv.dimension.inverter", "unit.ratio", ["energy"], False, True),
    ("pv.limit.active_power", "pv.dimension.inverter", "unit.watt", ["energy", "control"], False, True),
    ("pv.ac.power_factor", "pv.dimension.inverter", "unit.ratio", ["energy"], True, False),
    ("pv.temperature.inverter", "pv.dimension.inverter", "unit.kelvin", ["diagnostic"], False, False),
    ("pv.status.fault", "pv.dimension.inverter", "", ["diagnostic"], False, False),
    ("pv.accuracy.measured", "pv.dimension.inverter", "unit.watt", ["energy"], False, False),
], ids=["ordinary", "ordinary limit", "sparse", "diagnostic", "diagnostic status", "advanced"])
def test_only_an_ordinary_element_with_a_reading_is_visible_and_every_entity_is_enabled(
        element, dimension, unit, planes, stale, visible):
    number, exponent = ("29815", -2) if unit == "unit.kelvin" else ("1", 0)
    record = readable("pv", "1.0.0", element, dimension, unit, number=number, exponent=exponent)
    if stale:
        record["evaluation"]["facts"][0]["freshness"] = "stale"
    entry = {**catalog_entry(element, value_kind="quantity" if unit else "symbol"), "Planes": planes}
    sensor, = shared(setup([record], entries=[entry])[3])
    assert sensor.available is not stale
    assert sensor._attr_entity_registry_visible_default is visible
    assert getattr(sensor, "_attr_entity_registry_enabled_default", True) is True


# Why an element has no device class, no state class or neither.
STATE = "a state, not a number"
TEXT = "a text"
TIME = "a point in time, shown as ISO text"
COUNT = "a count, index or key"
DIFFERENCE = "a temperature difference, not a temperature"
ARGUMENT = "the argument of an operation has no state class"
NOT_A_READING = "a limit, rating, program, preset or configured duration, not a reading"
NOT_A_DURATION = "a time of day or a statistics window, not a duration"
ESTIMATE = "an estimate that rises and falls; the energy class is for a total"
NO_CLASS = "Home Assistant has no class for this quantity"
SETTING_WITHOUT_CLASS = "a configured value or rating, for which Home Assistant has no class"

# (display unit, device class, state class), the reason for a missing class, and
# the elements without their "thermal." prefix. The eBUS, eeBUS and CAN drivers
# can publish only catalog elements, so every thermal fact of the recorded
# element catalog is listed.
THERMAL = (
    (('%', None, None), ARGUMENT, """
        demand.level setpoint.pump_level setpoint.valve_target_level
    """),
    (('°C', 'temperature', None), ARGUMENT, """
        dhw.setpoint_temperature_value room.setpoint_cooling_value room.setpoint_heating_value
        room.setpoint_occupied_cooling room.setpoint_occupied_heating room.setpoint_temperature_setpoint
        setpoint.circuit_fixed_flow_temperature setpoint.dhw_temperature_setpoint
        setpoint.heat_generator_flow_temperature setpoint.occupied_cooling setpoint.occupied_heating
        setpoint.temperature_setpoint setpoint.terminal_unit_cooling setpoint.terminal_unit_heating
        setpoint.unoccupied_cooling setpoint.unoccupied_heating
    """),
    ((None, None, 'measurement'), COUNT, """
        fan.speed_step
    """),
    ((None, None, None), COUNT, """
        detector.default_sensitivity_level detector.sensitivity_level detector.supported_sensitivity_levels
        dhw.key_temperature_setpoint fan.speed_step_maximum fan.speed_step_setting preset.maximum_count
        program.maximum_count program.maximum_entries program.maximum_entries_per_day room.key_cooling_setpoint
        room.key_heating_setpoint suggestion.current suggestion.maximum_count
    """),
    (('°C', None, None), DIFFERENCE, """
        calibration.temperature_offset configuration.emergency_heat_delta dhw.setpoint_temperature_step
        limit.minimum_setpoint_deadband limit.setpoint_step room.limit_setpoint_step room.setpoint_cooling_step
        room.setpoint_heating_step setpoint.change_amount
    """),
    (('kWh', None, 'measurement'), ESTIMATE, """
        dhw.estimated_heat_required
    """),
    (('s', None, None), NOT_A_DURATION, """
        air.statistic_window program.entry_end program.entry_start
    """),
    (('L/min', 'volume_flow_rate', None), NOT_A_READING, """
        nameplate.pump_maximum_constant_flow nameplate.pump_maximum_flow nameplate.pump_minimum_constant_flow
    """),
    (('W', 'power', None), NOT_A_READING, """
        nameplate.cooling_capacity
    """),
    (('bar', 'pressure', None), NOT_A_READING, """
        nameplate.pump_maximum_compensated_pressure nameplate.pump_maximum_constant_pressure
        nameplate.pump_maximum_pressure nameplate.pump_minimum_compensated_pressure
        nameplate.pump_minimum_constant_pressure
    """),
    (('m³', 'volume', None), NOT_A_READING, """
        nameplate.store_volume
    """),
    (('s', 'duration', None), NOT_A_READING, """
        configuration.valve_default_open_duration dhw.boost_duration hold.duration valve.open_duration
    """),
    (('°C', 'temperature', None), NOT_A_READING, """
        dhw.boost_temporary_setpoint dhw.setpoint_temperature_maximum dhw.setpoint_temperature_minimum hold.setpoint
        limit.absolute_maximum_cooling_setpoint limit.absolute_maximum_heating_setpoint
        limit.absolute_minimum_cooling_setpoint limit.absolute_minimum_heating_setpoint
        limit.circuit_flow_temperature_maximum limit.circuit_flow_temperature_minimum
        limit.heat_generator_dhw_charging_flow_temperature_maximum
        limit.heat_generator_heating_flow_temperature_maximum limit.maximum_cooling_setpoint
        limit.maximum_heating_setpoint limit.minimum_cooling_setpoint limit.minimum_heating_setpoint
        nameplate.pump_maximum_constant_temperature nameplate.pump_minimum_constant_temperature
        preset.cooling_setpoint preset.heating_setpoint program.entry_cooling_setpoint
        program.entry_heating_setpoint room.limit_absolute_maximum_cooling_setpoint
        room.limit_absolute_maximum_heating_setpoint room.limit_absolute_minimum_cooling_setpoint
        room.limit_absolute_minimum_heating_setpoint room.limit_maximum_cooling_setpoint
        room.limit_maximum_heating_setpoint room.limit_minimum_cooling_setpoint room.limit_minimum_heating_setpoint
        room.setpoint_cooling_maximum room.setpoint_cooling_minimum room.setpoint_heating_maximum
        room.setpoint_heating_minimum
    """),
    (('%', None, 'measurement'), NO_CLASS, """
        air.volume_fraction demand.cooling demand.heating dhw.charge_ratio fan.speed_ratio filter.condition
        measurement.pump_capacity measurement.valve_level measurement.valve_position water_tank.condition
    """),
    (('Bq/m³', None, 'measurement'), NO_CLASS, """
        air.radon_concentration
    """),
    (('kg/m³', None, 'measurement'), NO_CLASS, """
        air.mass_concentration
    """),
    (('rpm', None, 'measurement'), NO_CLASS, """
        measurement.compressor_speed measurement.pump_speed
    """),
    (('%', 'humidity', 'measurement'), None, """
        measurement.circuit_humidity measurement.humidity measurement.sensor_humidity
        measurement.terminal_unit_humidity
    """),
    (('L/min', 'volume_flow_rate', 'measurement'), None, """
        measurement.dhw_flow_rate measurement.extract_air_flow measurement.flow_rate
        measurement.heat_generator_flow_rate measurement.pump_flow_rate measurement.supply_air_flow
        measurement.valve_flow_rate
    """),
    (('W', 'power', 'measurement'), None, """
        measurement.electrical_power measurement.pump_power measurement.solar_power measurement.thermal_power
    """),
    (('bar', 'pressure', 'measurement'), None, """
        measurement.circuit_water_pressure measurement.pump_pressure measurement.refrigerant_high_side_pressure
        measurement.refrigerant_low_side_pressure measurement.system_water_pressure measurement.water_pressure
    """),
    (('kWh', 'energy', 'total'), None, """
        energy.electrical_consumed energy.heat_output energy.pump_consumed energy.solar_yield
    """),
    (('s', 'duration', 'measurement'), None, """
        valve.remaining_duration
    """),
    (('s', 'duration', 'total'), None, """
        measurement.pump_running_time
    """),
    (('°C', 'temperature', 'measurement'), None, """
        measurement.air_temperature measurement.circuit_flow_temperature measurement.circuit_return_temperature
        measurement.coil_temperature measurement.collector_temperature measurement.dew_point
        measurement.dhw_circuit_flow_temperature measurement.dhw_circuit_return_temperature
        measurement.dhw_temperature measurement.exhaust_air_temperature measurement.extract_air_temperature
        measurement.heat_generator_flow_temperature measurement.heat_generator_return_temperature
        measurement.outdoor_air_temperature measurement.outdoor_air_temperature_average
        measurement.outdoor_intake_air_temperature measurement.pump_medium_temperature
        measurement.refrigerant_condensing_temperature measurement.refrigerant_evaporating_temperature
        measurement.sensor_temperature measurement.solar_flow_temperature measurement.solar_return_temperature
        measurement.store_bottom_temperature measurement.store_temperature measurement.store_top_temperature
        measurement.supply_air_temperature measurement.system_flow_temperature
        measurement.terminal_unit_air_temperature room.measurement_air_temperature setpoint.circuit_flow_temperature
    """),
    (('%', None, None), SETTING_WITHOUT_CLASS, """
        air.uncertainty configuration.valve_default_open_level configuration.valve_level_step dhw.boost_target_ratio
        dhw.boost_target_reheat_ratio fan.speed_setting
    """),
    (('rpm', None, None), SETTING_WITHOUT_CLASS, """
        nameplate.pump_maximum_constant_speed nameplate.pump_maximum_speed nameplate.pump_minimum_constant_speed
    """),
    ((None, None, None), STATE, """
        action.state action.zone_state air.level air.measurement_medium configuration.ac_type
        configuration.compressor_type configuration.control_sequence configuration.display_unit
        configuration.keypad_lockout configuration.refrigerant_type configuration.remote_sensing
        configuration.schedule_programming detector.alarms_active detector.alarms_enabled detector.alarms_supported
        detector.alarms_suppressed detector.sensor_fault dhw.boost_emergency dhw.boost_one_shot dhw.boost_state
        dhw.heat_demand dhw.heater_types dhw.one_time_overrun dhw.setpoint_temperature_modes
        dhw.setpoint_temperature_relation_complete fan.airflow_direction fan.mode fan.mode_sequence fan.rock_setting
        fan.rock_support fan.wind_setting fan.wind_support filter.change_indication filter.degradation_direction
        filter.in_place filter.kind filter.replacement_product_kind hold.state measurement.air_quality
        measurement.louver_position mode.dhw mode.dhw_supported mode.pump_control mode.pump_effective_control
        mode.pump_effective_operation mode.pump_operation mode.system mode.terminal_unit mode.ventilation mode.zone
        mode.zone_cooling overrun.hvac_system_off overrun.one_day_at_home overrun.one_day_away overrun.one_time_dhw
        overrun.one_time_ventilation overrun.party overrun.sg_ready_condition_1 overrun.sg_ready_condition_3
        overrun.sg_ready_condition_4 overrun.valve_kick preset.built_in preset.scenario preset.supported_scenarios
        program.built_in program.entry_days program.entry_state program.entry_system_mode program.supported_types
        program.system_mode room.mode_zone room.mode_zone_cooling room.mode_zone_cooling_supported
        room.mode_zone_supported room.setpoint_cooling_modes room.setpoint_cooling_relation_complete
        room.setpoint_heating_modes room.setpoint_heating_relation_complete setpoint.change_source
        setpoint.valve_target_state status.fault status.freeze status.heat_generator_fault
        status.heat_generator_operation status.leak status.maintenance status.occupancy status.operation status.pump
        status.pump_alarms status.pump_running status.terminal_unit_errors status.terminal_unit_fault
        status.terminal_unit_operation status.terminal_unit_power status.valve_faults status.valve_state
        status.window status.zone_running_state suggestion.active suggestion.not_following_reason
        water_tank.change_indication water_tank.degradation_direction water_tank.in_place
    """),
    ((None, None, None), TEXT, """
        filter.replacement_product_identifier preset.active_handle preset.name program.active_handle
        program.entry_preset program.name program.preset suggestion.preset water_tank.replacement_product_identifier
    """),
    ((None, None, None), TIME, """
        filter.last_changed hold.expiry setpoint.change_time suggestion.effective_time suggestion.expiration
        valve.auto_close_time water_tank.last_changed
    """),
)


def test_every_thermal_element_has_its_unit_and_classes_or_the_reason_for_none():
    from custom_components.helianthus.graph_read import decode_catalog_metadata
    from custom_components.helianthus.ha_class_map import element_presentation, sensor_presentation
    from semantic_graph_fixtures import recorded_reply

    recorded = decode_catalog_metadata(json.loads(recorded_reply("semantic_element_catalog")))
    units = {ref.element_id: "" if declared.unit.definition is None else declared.unit.definition.element_id
             for ref, declared in recorded.field_metadata.items()}
    arguments = {ref.element_id for ref in recorded.operation_arguments}
    listed = [("thermal." + name, shown, reason) for shown, reason, names in THERMAL for name in names.split()]
    assert sorted(element for element, _, _ in listed) == sorted(
        ref.element_id for ref in recorded.facts if ref.element_id.startswith("thermal."))
    for element, shown, reason in listed:
        presentation, _ = sensor_presentation(element, units[element], operation_argument=element in arguments)
        assert (presentation.display_unit, presentation.device_class, presentation.state_class) == shown, element
        assert (reason is None) == (None not in shown[1:]), element
        # A setting control keeps the presentation without a class.
        control, _ = element_presentation(element, units[element])
        assert (control.display_unit, control.device_class, control.state_class) == (shown[0], None, None), element


@pytest.mark.parametrize("element, wire_unit, unit", [
    ("thermal.measurement.air_temperature", "unit.pascal", "bar"),
    ("thermal.measurement.system_water_pressure", "unit.kelvin", "°C"),
    ("thermal.measurement.humidity", "unit.watt", "W"),
])
def test_a_heating_class_needs_the_wire_unit_of_its_display_unit(element, wire_unit, unit):
    from custom_components.helianthus.ha_class_map import sensor_presentation

    presentation, _ = sensor_presentation(element, wire_unit)
    assert (presentation.display_unit, presentation.device_class, presentation.state_class) == (unit, None, None)


# element, resource, subject dimension, reading; value, unit, device class, state class, visible.
GRAPH_ONLY = (
    ("thermal.measurement.heat_generator_flow_temperature", "generator", "heat_generator", ("unit.kelvin", "31315", -2),
     ("40", "°C", "temperature", "measurement", True)),
    ("thermal.measurement.system_water_pressure", "system", "system", ("unit.pascal", "15", 4),
     ("1.5", "bar", "pressure", "measurement", True)),
    ("thermal.measurement.dhw_flow_rate", "hot-water", "dhw", ("unit.cubic_metre_per_second", "2", -4),
     ("12", "L/min", "volume_flow_rate", "measurement", True)),
    ("thermal.energy.heat_output", "generator", "heat_generator", ("unit.joule", "9", 5),
     ("0.25", "kWh", "energy", "total", True)),
    ("thermal.limit.setpoint_step", "zone-a", "zone", ("unit.kelvin", "5", -1),
     ("0.5", "°C", None, None, False)),
)


@pytest.mark.usefixtures("isolated_home_assistant")
def test_a_heating_value_that_only_the_graph_has_looks_like_a_home_assistant_entity():
    plan = installation()
    plan["facts"] += [
        {"element": element, "dimension": "thermal.dimension." + dimension, "resource": "resource:heating-" + resource,
         "quantity": {"unit": unit, "number": {"coefficient": coefficient, "exponent10": exponent}}}
        for element, resource, dimension, (unit, coefficient, exponent), _ in GRAPH_ONLY]
    installed = Installation(plan).set_up()
    shown = {entity.descriptor.fact_id: entity for entity in installed.entities.values()
             if hasattr(entity, "descriptor")}
    for element, _, _, _, (number, unit, device_class, state_class, visible) in GRAPH_ONLY:
        entity = shown[element]
        assert (entity.native_value, entity._attr_native_unit_of_measurement, entity._attr_device_class,
                entity._attr_state_class) == (Decimal(number), unit, device_class, state_class), element
        assert entity._attr_entity_registry_visible_default is visible, element
        assert getattr(entity, "_attr_entity_registry_enabled_default", True) is True, element
