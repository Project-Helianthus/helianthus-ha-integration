"""An existing installation keeps its entities, devices, units and classes after the update.

``registry_before`` of the fixture was recorded from the release before the
join, for the same installation: every entity with its unique ID, device, unit,
device class and state class, and every device with its identifiers and parent.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from test_thermal_lens_entities import (
    ENTRY, JOINED, Devices, Entities, Installation, installation,
    isolated_home_assistant,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("isolated_home_assistant")
PARTY = (f"sensor.{ENTRY}|resource%3Aheating-system|thermal.overrun.party|thermal.dimension.system|"
         "%7B%22kind%22%3A%22text%22%2C%22text%22%3A%22resource%3Aheating-system%22%7D")


def previous_registry(plan: dict) -> Devices:
    """Return the registry that the release before the join left behind."""
    devices, before = Devices(), plan["registry_before"]
    registry = Entities(devices)
    for identifiers, name, parent in before["devices"]:
        row = devices.async_get_or_create(
            config_entry_id=ENTRY, identifiers={("helianthus", item) for item in identifiers}, name=name)
        if parent is not None:
            row.via_device_id = devices.async_get_device({("helianthus", parent)}).id
    for key, identifier, *_ in before["entities"]:
        device = None if identifier is None else devices.async_get_device({("helianthus", identifier)}).id
        registry.rows[key] = SimpleNamespace(entity_id=key, unique_id=key.partition(".")[2], device_id=device)
    return devices


@pytest.fixture
def updated(isolated_home_assistant):  # noqa: F811
    plan = installation()
    return Installation(plan, previous_registry(plan)).set_up()


def described(installed: Installation, key: str) -> list:
    entity = installed.entity(key)
    unit = getattr(entity, "_attr_native_unit_of_measurement", getattr(entity, "_attr_temperature_unit", None))
    return [key, unit, getattr(entity, "_attr_device_class", None), getattr(entity, "_attr_state_class", None)]


def test_every_entity_keeps_its_unique_id_unit_device_class_and_state_class(updated):
    before = updated.plan["registry_before"]["entities"]
    assert len(before) > 100
    assert [described(updated, row[0]) for row in before] == [[row[0], *row[2:]] for row in before]
    # The registry gains exactly the one fact that had no entity.
    assert set(updated.registry.rows) - {row[0] for row in before} == {PARTY}
    assert set(updated.entities) == set(updated.registry.rows)


def test_native_device_identifiers_and_zone_entity_placement(updated):
    before = updated.plan["registry_before"]
    for identifiers, name, _ in before["devices"]:
        row = updated.devices.async_get_device({("helianthus", identifiers[0])})
        assert {("helianthus", item) for item in identifiers} <= row.identifiers
        if not identifiers[0].startswith("resource|"):
            assert row.name == name
    for key, identifier, *_ in before["entities"]:
        if identifier is not None:
            moved = f".{ENTRY}-zone-zone-2" in key
            expected = f"{ENTRY}-zone-zone-2" if moved else identifier
            assert ("helianthus", expected) in updated.device_of(key).identifiers
    names = [item for row in updated.devices.rows.values() for item in row.identifiers]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("qualification", ["qualified", "candidate"])
def test_no_second_entity_shows_a_quantity_that_an_existing_entity_shows(qualification):
    plan = installation()
    # The hot-water resource can carry the same overrun under its own element.
    plan["facts"].append({"element": "thermal.dhw.one_time_overrun", "dimension": "thermal.dimension.dhw",
                          "resource": "resource:heating-hot-water", "symbol": "active"})
    # A zone and a circuit whose own entities show the quantity by the driver value as well.
    for element, dimension, name in (("thermal.measurement.air_temperature", "zone", "zone-b"),
                                     ("thermal.measurement.circuit_flow_temperature", "circuit", "circuit-b")):
        plan["facts"].append({"element": element, "dimension": "thermal.dimension." + dimension,
                              "resource": "resource:heating-" + name,
                              "quantity": {"unit": "unit.kelvin", "number": {"coefficient": "29465", "exponent10": -2}}})
    for row in plan["facts"]:
        row["qualification"] = qualification
    installed = Installation(plan).set_up()
    shown = {entity.descriptor.fact_id for entity in installed.entities.values() if hasattr(entity, "descriptor")}
    assert shown == {"thermal.overrun.party"}
    assert installed.entity(f"climate.{ENTRY}-zone-zone-2").current_temperature == 21.5
    assert {row[0] for row in JOINED} <= set(installed.entities)


def test_a_restart_keeps_the_updated_registry(updated):
    entities = {key: row.device_id for key, row in updated.registry.rows.items()}
    devices = {key: (set(row.identifiers), row.via_device_id) for key, row in updated.devices.rows.items()}
    again = Installation(installation(), updated.devices).set_up()
    assert {key: row.device_id for key, row in again.registry.rows.items()} == entities
    assert {key: (set(row.identifiers), row.via_device_id) for key, row in again.devices.rows.items()} == devices
