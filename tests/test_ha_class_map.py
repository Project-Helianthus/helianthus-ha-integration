"""HA presentation and served catalog roles are tested as distinct contracts."""

from decimal import Decimal
import json

import pytest

from test_semantic_snapshot_client import value
from test_semantic_snapshot_sensors import readable, refresh, setup, shared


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
