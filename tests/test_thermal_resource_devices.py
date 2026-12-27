"""Heating devices follow the graph's installation hierarchy and join the native devices."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from test_thermal_lens_entities import (
    ADAPTER, BOILER, ENTRY, REGULATOR, THERMOSTAT, Devices, Installation, component, installation,
    isolated_home_assistant,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("isolated_home_assistant")
HEATING = "resource:heating-"


def resource(name: str) -> tuple[str, str]:
    return component("resource_identity").resource_device_identifier(ENTRY, HEATING + name)


def native(name: str) -> tuple[str, str]:
    return ("helianthus", f"{ENTRY}-{name}")


def device(installed: Installation, identifier):
    return installed.devices.async_get_device({identifier})


def table(installed: Installation) -> dict[frozenset, frozenset | None]:
    """Return the identifiers of every device with the identifiers of its parent."""
    rows = installed.devices.rows
    return {frozenset(row.identifiers): None if row.via_device_id is None else
            frozenset(rows[row.via_device_id].identifiers) for row in rows.values()}


JOINED = {
    "system": REGULATOR, "controller": REGULATOR, "generator": BOILER,
    "zone-a": THERMOSTAT, "circuit-a": native("circuit-0"), "circuit-b": native("circuit-1"),
    "cylinder-a": native("cylinder-0"), "hot-water": native("dhw"),
}


def test_native_devices_keep_their_identifiers_and_gain_their_resource():
    before = Installation(installation()).set_up(attach=False)
    old = {row.id: (set(row.identifiers), row.name, row.model) for row in before.devices.rows.values()}
    installed = Installation(installation()).set_up()
    for device_id, (identifiers, name, model) in old.items():
        row = installed.devices.rows[device_id]
        assert identifiers <= row.identifiers and (row.name, row.model) == (name, model)
    for name, identifier in JOINED.items():
        assert device(installed, resource(name)) is device(installed, identifier), name


def test_parents_follow_the_relations_of_the_hierarchy():
    installed = Installation(installation()).set_up()
    regulator = device(installed, REGULATOR)
    assert regulator.via_device_id == device(installed, ADAPTER).id
    for name in ("generator", "zone-a", "zone-b", "circuit-a", "circuit-b", "cylinder-a", "hot-water", "valve-a"):
        assert device(installed, resource(name)).via_device_id == regulator.id, name
    # The terminal unit has no native record, so it has a device of its own.
    assert device(installed, resource("valve-a")).identifiers == {resource("valve-a")}


EDGES = {
    "state": {"edge": {"state": "candidate", "in_plane": False}},
    "coherence": {"edge": {"coherence": "stale", "in_plane": False}},
    "in_plane": {"edge": {"in_plane": False}}, "core_type": {"edge": {"core_type": "supplies"}},
    "from": {"from": HEATING + "zone-b"}, "to": {"to": HEATING + "circuit-b"},
}


@pytest.mark.parametrize("field", EDGES)
def test_a_relation_decides_a_parent_only_when_each_of_its_fields_holds(field):
    plan = installation()
    edge = next(row for row in plan["relations"] if row["to"] == HEATING + "circuit-a")
    edge.update(EDGES[field])
    installed = Installation(plan).set_up()
    assert device(installed, resource("circuit-a")).via_device_id is None
    assert device(installed, resource("circuit-a")) is device(installed, native("circuit-0"))


def test_an_inverse_relation_names_the_same_parent():
    plan = installation()
    edge = next(row for row in plan["relations"] if row["to"] == HEATING + "circuit-a")
    edge.update({"from": edge["to"], "to": edge["from"], "edge": {"orientation": "inverse"}})
    installed = Installation(plan).set_up()
    assert device(installed, resource("circuit-a")).via_device_id == device(installed, REGULATOR).id


def test_a_member_of_two_systems_gets_no_parent():
    plan = installation()
    second = {**plan["resources"][1], "id": HEATING + "system-2", "slot": "system 2"}
    plan["resources"].append(second)
    plan["relations"].append({"id": "thermal.relation.system_member", "core_type": "groups",
                              "from": second["id"], "to": HEATING + "circuit-a"})
    installed = Installation(plan).set_up()
    assert device(installed, resource("circuit-a")).via_device_id is None


def earlier_release(plan: dict) -> tuple[Devices, dict[str, str]]:
    """Return the registry of a release that gave each equipment resource a device of its own."""
    installed = Installation(plan).set_up(attach=False)
    owners = {}
    for name in ("controller", "generator", "cylinder-a", "valve-a"):
        row = installed.devices.async_get_or_create(
            config_entry_id=ENTRY, identifiers={resource(name)}, name=name, model=name, manufacturer=None)
        key = f"sensor.shared-{name}"
        installed.registry.rows[key] = SimpleNamespace(entity_id=key, unique_id=key, device_id=row.id)
        owners[key] = name
    child = installed.devices.async_get_or_create(
        config_entry_id=ENTRY, identifiers={("helianthus", "child")}, name="child", via_device=resource("controller"))
    owners["child"] = child.id
    return installed.devices, owners


def test_a_device_that_was_registered_for_the_resource_alone_is_merged_without_losing_an_entity():
    fresh = Installation(installation()).set_up()
    devices, owners = earlier_release(installation())
    child = owners.pop("child")
    before = set(devices.entities.rows)
    upgraded = Installation(installation(), devices).set_up()
    assert before <= set(upgraded.registry.rows)
    for key, name in owners.items():
        assert upgraded.device_of(key) is device(upgraded, resource(name))
    assert devices.rows[child].via_device_id == device(upgraded, REGULATOR).id
    assert {row: parent for row, parent in table(upgraded).items() if ("helianthus", "child") not in row} == table(fresh)


def test_a_second_setup_and_a_refresh_change_nothing():
    installed = Installation(installation()).set_up()
    first = deepcopy(table(installed))
    installed.refresh()
    assert table(installed) == first
    assert table(Installation(installation(), installed.devices).set_up()) == first


def test_the_resource_identifier_follows_the_record_that_names_it():
    installed = Installation(installation()).set_up()
    first, second = installed.plan["native"]["circuits"]
    first["resource_id"], second["resource_id"] = second["resource_id"], first["resource_id"]
    installed.refresh()
    assert device(installed, resource("circuit-a")).identifiers == {native("circuit-1"), resource("circuit-a")}
    assert device(installed, resource("circuit-b")).identifiers == {native("circuit-0"), resource("circuit-b")}


def test_a_generator_that_anchors_the_system_does_not_become_its_own_parent():
    """Without a controller, the system is anchored to the generator that it also groups."""
    plan = installation()
    plan["resources"] = [row for row in plan["resources"] if row["id"] != HEATING + "controller"]
    for row in plan["resources"]:
        row["parent"] = HEATING + "generator"
        if row["id"] == HEATING + "generator":
            del row["parent"]
    installed = Installation(plan).set_up()
    regulator, boiler = device(installed, resource("system")), device(installed, resource("generator"))
    assert regulator is device(installed, REGULATOR) and boiler is device(installed, BOILER)
    assert boiler.via_device_id == regulator.id
    assert regulator.via_device_id == device(installed, ADAPTER).id


def test_a_resource_whose_record_has_no_device_gets_its_own_device():
    installed = Installation(installation(), boiler=None).set_up()
    generator = device(installed, resource("generator"))
    assert generator.identifiers == {resource("generator")}
    assert generator.via_device_id == device(installed, REGULATOR).id


def test_an_installation_without_a_heating_resource_keeps_its_present_devices():
    plan = installation()
    plan.update(resources=[], relations=[], facts=[], settings=[])
    before = Installation(plan).set_up(attach=False)
    installed = Installation(plan).set_up()
    assert table(installed) == table(before)
    assert set(installed.entities) == set(before.entities)


def test_calendars_belong_to_the_joined_zone_and_hot_water_devices():
    installed = Installation(installation()).set_up()
    owners = {key: installed.device_of(key) for key in installed.entities if key.startswith("calendar.")}
    assert {frozenset(row.identifiers) for row in owners.values()} == {
        frozenset(device(installed, resource("zone-a")).identifiers), frozenset({native("dhw"), resource("hot-water")})}


def test_a_zone_sharing_the_system_device_moves_only_when_grouped():
    plan = installation()
    element = "thermal.status.occupancy"
    plan["facts"].append({"element": element, "dimension": "thermal.dimension.zone",
                          "resource": HEATING + "zone-b", "symbol": "occupied"})
    operation = "thermal.operation.set_occupied_heating"
    plan["settings"].append({"resource": HEATING + "zone-b", "service": "thermal.service.zone",
                             "capability": "thermal.capability.set_occupied_heating"})
    group = next(row for row in plan["relations"] if row["to"] == HEATING + "zone-b")
    plan["relations"].remove(group)
    installed = Installation(plan).set_up()
    climate = f"climate.{ENTRY}-zone-zone-2"
    [occupancy] = [key for key, entity in installed.entities.items()
                   if getattr(getattr(entity, "descriptor", None), "fact_id", None) == element]
    setting = "number." + component("resource_identity").resource_entity_unique_id(ENTRY, HEATING + "zone-b", operation)
    assert installed.device_of(climate) is device(installed, REGULATOR)
    assert installed.device_of(occupancy) is device(installed, REGULATOR)
    assert installed.device_of(setting) is device(installed, REGULATOR)
    assert device(installed, resource("zone-b")) is device(installed, REGULATOR)
    name = installed.entity(climate).name
    entry = installed.registry.rows[climate]
    entry.disabled_by = "user"
    second = {**plan["resources"][1], "id": HEATING + "system-2", "slot": "system 2"}
    plan["resources"].append(second)
    plan["relations"].append({**group, "from": second["id"]})
    installed.refresh()

    zone = device(installed, resource("zone-b"))
    parent = device(installed, resource("system-2"))
    assert zone is installed.device_of(climate)
    assert zone is installed.device_of(occupancy)
    assert zone is installed.device_of(setting)
    assert zone.via_device_id == parent.id
    assert zone.id != parent.id
    assert entry.disabled_by == "user"

    plan["relations"][-1] = group
    installed.refresh()
    assert zone.via_device_id == device(installed, REGULATOR).id
    plan["relations"].remove(group)
    installed.refresh()
    assert zone.via_device_id == device(installed, REGULATOR).id
    restarted = Installation(plan, installed.devices).set_up()
    assert restarted.device_of(climate) is zone
    assert zone.via_device_id == device(restarted, REGULATOR).id
    assert restarted.entity(climate).name == name
    assert restarted.registry.rows[climate] is entry
    assert entry.disabled_by == "user"


def test_a_persisted_graph_zone_survives_an_unresolved_radio_mapping():
    plan = installation()
    installed = Installation(plan).set_up()
    climate = f"climate.{ENTRY}-zone-zone-2"
    own = installed.device_of(climate)

    plan["native"]["zones"][1]["config"]["room_temperature_zone_mapping"] = 2
    restarted = Installation(plan, installed.devices)
    del restarted.runtime.listeners.zone_parent_device_ids["zone-2"]
    restarted.set_up(attach=False)
    assert restarted.device_of(climate) is own
    assert own.via_device_id == device(restarted, REGULATOR).id
