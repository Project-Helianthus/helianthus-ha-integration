"""One equipment resource is one Home Assistant device for every consumer.

Every case drives the real sensor platform setup with synthetic coordinators:
the PV, Storage and EVSE consumers are fakes with one descriptor of their own
coordinator-data type, and the shared path runs through the real
``SemanticSnapshotCoordinator`` as ``test_semantic_snapshot_sensors`` does.
"""

from __future__ import annotations

import asyncio
import itertools

import pytest

from test_sensor import _FakeCoordinator, _FakeEntry, _FakeHass, sensor_platform
from test_semantic_snapshot_sensors import _as_asset, readable, refresh, setup, shared
from custom_components.helianthus import evse_m2m, pv_m2m, storage_m2m
from homeassistant.helpers import device_registry

ENTRY_ID = "entry-1"
ASSET = "asset:hybrid"
INVERTER = "resource:inverter"
PACK = "resource:pack"

# runtime key, entity class name, descriptor type, coordinator-data type, first and later fact
CONSUMERS = {
    "pv": ("pv_m2m_coordinator", "HelianthusPVM2MSensor",
           pv_m2m.PVM2MDescriptor, pv_m2m.PVM2MCoordinatorData,
           "pv.ac.power.active", "pv.energy.active_export_total"),
    "storage": ("storage_m2m_coordinator", "HelianthusStorageM2MSensor",
                storage_m2m.StorageM2MDescriptor, storage_m2m.StorageM2MCoordinatorData,
                "storage.state.soc", "storage.pack.voltage"),
    "evse": ("evse_m2m_coordinator", "HelianthusEVSEM2MSensor",
             evse_m2m.EVSEM2MDescriptor, evse_m2m.EVSEM2MCoordinatorData,
             "evse.limit.allocated_current", "evse.limit.configured_current"),
}
DEVICES = {
    "pv": {"identifiers": {("helianthus", "resource|entry-1|resource%3Ainverter")},
           "manufacturer": "Helianthus", "model": "Inverter", "name": "Inverter resource:inverter"},
    "storage": {"identifiers": {("helianthus", "resource|entry-1|resource%3Apack")},
                "manufacturer": "Helianthus", "model": "Battery pack", "name": "Battery pack resource:pack"},
    "evse": {"identifiers": {evse_m2m.build_evse_device_identifier(ENTRY_ID, ASSET)},
             "manufacturer": "Helianthus", "model": "Canonical EVSE Current Limits", "name": "EVSE"},
}
# Elements of the same two resources that no M2M consumer serves.
SHARED_ROWS = {
    "pv": ("pv", "1.0.0", "pv.dc.aggregate_power", "pv.dimension.inverter", "unit.watt"),
    "storage": ("storage", "1.1.0", "storage.pack.power", "storage.dimension.pack", "unit.watt"),
}


class _M2MCoordinator(_FakeCoordinator):
    """A consumer coordinator bound to one asset."""

    def __init__(self, family: str, *fact_ids: str) -> None:
        super().__init__(_data(family, *fact_ids))
        self.asset_ref = ASSET
        self.callback = None

    def async_add_listener(self, callback):  # noqa: ANN001, ANN201
        assert self.callback is None
        self.callback = callback
        return lambda: None


def _descriptor(family: str, fact_id: str):
    unique_id = f"{ENTRY_ID}|{family}|{fact_id}"
    if family == "pv":
        subject = "resource:system" if fact_id == "pv.energy.active_export_total" else INVERTER
        return pv_m2m.PVM2MDescriptor(fact_id, ("scope", "total"), subject, INVERTER, unique_id)
    dimension = ("pack", PACK) if family == "storage" else ("connector", "connector-1")
    return CONSUMERS[family][2](fact_id, dimension, unique_id)


def _data(family: str, *fact_ids: str):
    return CONSUMERS[family][3](
        descriptors=tuple(_descriptor(family, fact_id) for fact_id in fact_ids),
        facts={}, source_available=True, error=None)


def _runtime(families, *, empty: bool = False) -> dict:
    return {CONSUMERS[family][0]: _M2MCoordinator(family, *(() if empty else CONSUMERS[family][4:5]))
            for family in families}


def _record(family: str) -> dict:
    record = _as_asset(readable(*SHARED_ROWS[family]), f"asset:{family}",
                       resource={"pv": INVERTER, "storage": PACK}[family])
    return record


def _run(runtime: dict, records=()):
    """Run the real platform setup; the shared path only when records are given."""
    if records:
        return setup(list(records), runtime)[3]
    entry = _FakeEntry(ENTRY_ID, {"device_coordinator": _FakeCoordinator([]),
                                  "status_coordinator": _FakeCoordinator({}),
                                  "semantic_snapshot_coordinator": None, **runtime})
    entities: list = []
    asyncio.run(sensor_platform.async_setup_entry(_FakeHass(), entry, entities.extend))
    return entities


def _owners(entities) -> list[tuple[str, str, dict]]:
    """Return (path, family of the resource, device) of every semantic entity."""
    rows = []
    for entity in entities:
        for family, (_, name, *_rest) in CONSUMERS.items():
            if isinstance(entity, getattr(sensor_platform, name)):
                rows.append((family, family, dict(entity.device_info)))
    for entity in shared(entities):
        family = next(f for f, row in SHARED_ROWS.items() if row[2] == entity.descriptor.fact_id)
        rows.append(("shared", family, dict(entity.device_info)))
    return rows


@pytest.mark.parametrize("family", list(CONSUMERS))
def test_each_consumer_reports_the_device_of_its_equipment(family):
    assert _owners(_run(_runtime((family,)))) == [(family, family, DEVICES[family])]


def test_one_asset_with_two_equipment_resources_is_two_devices():
    owners = _owners(_run(_runtime(("pv", "storage"))))
    assert [device for _, _, device in owners] == [DEVICES["pv"], DEVICES["storage"]]


@pytest.mark.parametrize("family", list(SHARED_ROWS))
def test_a_shared_entity_reports_the_same_device_as_the_consumer_of_its_resource(family):
    owners = _owners(_run(_runtime((family,)), [_record(family)]))
    assert sorted(path for path, _, _ in owners) == sorted((family, "shared"))
    assert all(device == DEVICES[family] for _, _, device in owners)


@pytest.mark.parametrize("order", list(itertools.permutations((*CONSUMERS, "shared"))),
                         ids=lambda order: "-".join(order))
def test_setup_order_of_the_paths_never_changes_a_device(order):
    runtime = _runtime(CONSUMERS, empty=True)
    record = _record("pv")
    withheld = _record("pv")
    # An element that no source promotes yet has no entity.
    withheld["snapshot"]["facts"][0]["candidates"][0]["quality"].update(promotion="unpromoted")
    client, coordinator, _, entities = setup([withheld], runtime)
    assert _owners(entities) == []
    for path in order:
        if path == "shared":
            client.payload = {"semantic_snapshot": {"assets": [record]}}
            refresh(coordinator)
        else:
            consumer = runtime[CONSUMERS[path][0]]
            consumer.data = _data(path, CONSUMERS[path][4])
            consumer.callback()
    owners = _owners(entities)
    assert sorted(path for path, _, _ in owners) == sorted(order)
    assert all(device == DEVICES[family] for _, family, device in owners)


def test_entities_added_later_join_the_device_of_their_equipment():
    runtime = _runtime(CONSUMERS)
    entities = _run(runtime)
    for family, (key, _, _, _, first, later) in CONSUMERS.items():
        runtime[key].data = _data(family, first, later)
        runtime[key].callback()
    owners = _owners(entities)
    assert len(owners) == 6
    assert all(device == DEVICES[family] for _, family, device in owners)


def test_identities_do_not_depend_on_which_consumers_are_set_up():
    def observe(families):
        entities = _run(_runtime(families), [_record("pv"), _record("storage")])
        return {e._attr_unique_id: dict(e.device_info) for e in entities
                if isinstance(e, tuple(getattr(sensor_platform, c[1]) for c in CONSUMERS.values()))
                or shared([e])}

    every = observe(CONSUMERS)
    assert len(every) == 5
    for families in (("pv",), ("storage",), ("evse",), ()):
        some = observe(families)
        assert len(some) == 2 + len(families)
        assert some.items() <= every.items()


def test_only_the_shared_path_registers_devices_and_only_by_creating_them(monkeypatch):
    calls: list[str] = []

    class Recorder:
        def __getattr__(self, name):
            return lambda *args, **kwargs: calls.append(name)

    monkeypatch.setattr(device_registry, "async_get", lambda hass: Recorder())
    _run(_runtime(CONSUMERS))
    assert calls == []
    _run(_runtime(CONSUMERS), [_record("pv")])
    assert set(calls) == {"async_get_or_create"}
