"""Synthetic composition records and real shared sensor device presentation."""

from dataclasses import replace
from decimal import Decimal

import pytest

from test_semantic_snapshot_sensors import readable, setup, shared
from custom_components.helianthus.graph_read import (
    FactIdentity, GraphCut, GraphEntry, GraphReadError, LensResource, LensResult, Resource, ResourceEntry,
    decode_lens_relation,
)
from custom_components.helianthus.semantic_equipment_devices import (
    bind_equipment_device, equipment_devices,
)


PACK = "resource:pack"
BATTERY = "resource:battery"
ASSET_PACK = "helianthus.pack.storage"
FACT = "storage.state.soh"
DIMENSION = "storage.dimension.pack"
ENTRY = "entry-1"


def endpoint(resource_id, kind, anchor_class="equipment", anchor_parent=None, state="current"):
    resource = Resource(resource_id, kind, anchor_class, anchor_parent, state)
    return LensResource(resource, "asset:equipment", 0, ("physical",))


def containment(relation_id="storage.relation.battery_pack", parent=BATTERY, child=PACK):
    return decode_lens_relation({
        "asset_id": "asset:equipment",
        "definition": {"id": relation_id, "version": "1.1.0",
                       "owner": {"kind": "pack", "pack": {"id": ASSET_PACK, "version": "1.1.0"}}},
        "from": parent, "to": child, "state": "qualified", "coherence": "coherent",
        "in_plane": True, "core_type": "contains", "orientation": "as_core",
    })


def pack_resources():
    return (endpoint(BATTERY, "resource.battery"), endpoint(PACK, "resource.battery_pack"))


def composition(resources, relations=()):
    """The equipment-composition lens result over the given records."""
    cut = GraphCut("cut:one", "complete", (), (), ())
    return LensResult("lens.equipment_composition", "catalog:one", cut, GraphEntry("lens_roots"), None,
                      tuple(resources), tuple(relations), (), (), (), (), (), (), None)


KINDS = {"resource.battery_cell": "component", "resource.battery_pack": "equipment",
         "resource.heating_circuit": "function"}


def bind(resources, relations, resource_id=PACK, kind="resource.battery_pack", element=FACT, dimension=DIMENSION):
    fact = FactIdentity("asset:observer", resource_id, element,
                        ({"id": dimension, "value": {"kind": "text", "text": resource_id}},))
    listed = ResourceEntry(resource_id, kind, "asset:observer", ())
    return bind_equipment_device(ENTRY, fact, listed, composition(resources, relations), KINDS)


def test_shared_sensor_keeps_its_device_and_identity_on_pack_change_and_restart():
    observed = []
    for version in ("1.1.0", "1.2.0"):
        wire = readable("storage", version, FACT, DIMENSION, "unit.ratio", number="75", exponent=-2)
        for key in (wire["snapshot"]["facts"][0]["key"],
                    wire["snapshot"]["facts"][0]["candidates"][0]["key"],
                    wire["projection"]["dispositions"][0]["source_keys"][0]):
            key["dimensions"][0]["value"]["text"] = PACK
        _, _, _, entities = setup([wire], parents={PACK: (BATTERY, "resource.battery", wire["asset_id"])})
        sensor, = shared(entities)
        assert sensor._key["pack_version"] == version
        assert sensor.available and sensor.native_value == Decimal("75")
        observed.append((sensor._attr_unique_id, sensor.device_info["identifiers"], sensor.device_info["via_device"]))
    first, restarted = observed
    assert first == restarted
    unique, device, parent = first
    assert unique.startswith("entry-1|resource%3Apack|storage.state.soh|storage.dimension.pack|")
    assert device == {("helianthus", "resource|entry-1|resource%3Apack")}
    assert parent == ("helianthus", "resource|entry-1|resource%3Abattery")


@pytest.mark.parametrize("changes", [
    {"in_plane": False},
    {"coherence": "conflict"},
    {"state": "candidate"},
    {"core_type": "groups"},
    {"orientation": None},
])
def test_unqualified_or_unrelated_edge_never_supplies_a_parent(changes):
    device, component = bind(pack_resources(), (replace(containment(), **changes),))
    assert "via_device" not in device.device_info()
    assert component is None


def test_an_inverse_containment_names_the_same_parent():
    edge = replace(containment(parent=PACK, child=BATTERY), orientation="inverse")
    device, _ = bind(pack_resources(), (edge,))
    assert device.device_info()["via_device"] == ("helianthus", "resource|entry-1|resource%3Abattery")


def test_only_current_unambiguous_equipment_parents_are_presented():
    edge = containment()
    pack = endpoint(PACK, "resource.battery_pack")
    for resources, edges in (
        ((pack,), (edge,)),
        ((pack, endpoint(BATTERY, "resource.battery", state="retired")), (edge,)),
        ((*pack_resources(), endpoint("resource:other", "resource.battery")),
         (edge, replace(edge, from_resource="resource:other"))),
        ((pack_resources()[0], endpoint(PACK, "resource.battery_pack", anchor_parent="resource:other")), (edge,)),
    ):
        device, _ = bind(resources, edges)
        assert "via_device" not in device.device_info()


@pytest.mark.parametrize("second", [
    {},
    {"asset_id": "asset:member"},
    {"definition": containment("storage.relation.battery_bank_pack").definition},
    {"from_resource": PACK, "to_resource": BATTERY, "orientation": "inverse"},
], ids=["repeated", "another asset", "another relation", "inverse"])
def test_agreeing_containment_observations_name_one_parent(second):
    edge = containment()
    observations = (edge, replace(edge, **second))
    battery = ("helianthus", "resource|entry-1|resource%3Abattery")
    device, _ = bind(pack_resources(), observations)
    assert device.via_device == battery
    listed = equipment_devices(ENTRY, composition(pack_resources(), observations))
    assert [item.via_device for item in listed] == [None, battery]
    # A third observation that names another parent is still ambiguous.
    other = endpoint("resource:other", "resource.battery")
    device, _ = bind((*pack_resources(), other), (*observations, replace(edge, from_resource="resource:other")))
    assert device.via_device is None


def test_a_component_observed_by_two_assets_keeps_its_equipment():
    cell = "resource:cell"
    resources = (*pack_resources(), endpoint(cell, "resource.battery_cell", "component", PACK))
    edge = containment("storage.relation.pack_cell", PACK, cell)
    device, component = bind(resources, (containment(), edge, replace(edge, asset_id="asset:member")), cell,
                             "resource.battery_cell", "storage.temperature.cell", "storage.dimension.cell")
    assert component == cell
    assert device.identifier == ("helianthus", "resource|entry-1|resource%3Apack")


def test_components_flatten_to_equipment_and_name_their_component():
    cells = ("resource:cell-a", "resource:cell-b")
    module = "resource:module"
    slotted = replace(endpoint(cells[1], "resource.battery_cell", "component", module).resource, slot="cell 2")
    resources = (*pack_resources(), endpoint(module, "resource.battery_module", "component", PACK),
                 endpoint(cells[0], "resource.battery_cell", "component", module),
                 LensResource(slotted, "asset:equipment", 0, ("physical",)))
    edges = (containment(), containment("storage.relation.pack_module", PACK, module),
             *(containment("storage.relation.module_cell", module, cell) for cell in cells))
    cell = ("resource.battery_cell", "storage.temperature.cell", "storage.dimension.cell")
    with pytest.raises(GraphReadError, match="component equipment unresolved"):
        bind(resources, edges[:1], cells[0], *cell)
    bound = [bind(resources, edges, resource_id, *cell) for resource_id in cells]
    assert [component for _, component in bound] == ["resource:cell-a", "cell 2"]
    assert bound[0][0] == bound[1][0]
    info = bound[0][0].device_info()
    assert info["identifiers"] == {("helianthus", "resource|entry-1|resource%3Apack")}
    assert info["via_device"] == ("helianthus", "resource|entry-1|resource%3Abattery")


def test_a_resource_outside_the_composition_is_its_own_device_unless_it_is_a_component():
    device, component = bind((), (), "resource:circuit", "resource.heating_circuit")
    assert component is None
    assert device.device_info() == {
        "identifiers": {("helianthus", "resource|entry-1|resource%3Acircuit")},
        "manufacturer": "Helianthus", "model": "Heating circuit", "name": "Heating circuit resource:circuit"}
    with pytest.raises(GraphReadError, match="component equipment unresolved"):
        bind((), (), "resource:cell", "resource.battery_cell")


def test_devices_are_listed_parents_first_and_a_cycle_still_lists_every_device():
    child_first = tuple(reversed(pack_resources()))
    devices = equipment_devices(ENTRY, composition(child_first, (containment(),)))
    assert [device.model for device in devices] == ["Battery", "Battery pack"]
    assert devices[1].via_device == devices[0].identifier
    cycle = (containment(), containment(parent=PACK, child=BATTERY))
    devices = equipment_devices(ENTRY, composition(pack_resources(), cycle))
    assert len(devices) == 2 and all(device.via_device is None for device in devices)
