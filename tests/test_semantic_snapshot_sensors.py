"""M33 synthetic shared GraphQL reads through the real sensor setup."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from decimal import Decimal, localcontext
import sys
from types import ModuleType, SimpleNamespace

import pytest

from runtime_fixtures import entry_runtime
from test_sensor import _FakeCoordinator, _FakeEntry, _FakeHass, sensor_platform
from test_semantic_snapshot_client import asset, value, digest, point
from homeassistant.helpers import device_registry
from custom_components.helianthus import pv_m2m, storage_m2m
from custom_components.helianthus.semantic_snapshot_coordinator import SemanticSnapshotCoordinator
from custom_components.helianthus.resource_identity import (
    resource_device_identifier, resource_entity_unique_id,
)
from custom_components.helianthus.semantic_snapshot_sensors import (
    DESCRIPTORS, SemanticSnapshotSensor, setup_semantic_snapshot_sensors,
)
from semantic_graph_fixtures import Graph, equipment_of


ROWS = (
    ("pv", "1.0.0", "pv.dc.power", "pv.dimension.input", "unit.watt"),
    ("storage", "1.1.0", "storage.pack.power", "storage.dimension.pack", "unit.watt"),
    ("infrastructure", "1.0.0", "infrastructure.ac.active_power", "infrastructure.dimension.phase", "unit.watt"),
)


def readable(pack, version, fact_id, dimension_id, unit, *, number="125", exponent=-1):
    record = asset(pack)
    key = {"pack_id": "helianthus.pack." + pack, "pack_version": version,
           "fact_id": fact_id, "dimensions": [{"id": dimension_id, "value": value("text", "resource:" + pack)} ]}
    fact = record["snapshot"]["facts"][0]
    fact["key"] = deepcopy(key)
    candidate = fact["candidates"][0]
    candidate["key"] = deepcopy(key)
    candidate["value"] = value(payload={"unit": unit, "number": {
        "coefficient": number, "exponent10": exponent}})
    candidate["quality"].update(qualification="qualified", promotion="promoted")
    evidence = {"owner": "synthetic.public", "kind": "evidence.test", "digest": digest("synthetic evidence"),
                "contract": "helianthus.semantic.kernel/v1", "access": "public", "redaction": "none"}
    candidate.update(binding_id="binding:synthetic", source_epoch_id="epoch:synthetic", driver_generation="1",
                     evidence=[deepcopy(evidence)])
    candidate["origin"].update(kind="native_observation", source_id="source:synthetic",
                                source_epoch_id="epoch:synthetic", binding_id="binding:synthetic",
                                evidence=[deepcopy(evidence)])
    record["snapshot"]["sources"] = [{
        "source_id": "source:synthetic", "source_epoch_id": "epoch:synthetic", "protocol_id": "protocol.synthetic",
        "profile_id": "profile.synthetic", "profile_version": "1", "registry_evidence": deepcopy(evidence),
        "started_at": point(), "state": "current", "revision": "1"}]
    record["snapshot"]["bindings"] = [{
        "binding_id": "binding:synthetic", "asset_id": record["asset_id"], "source_id": "source:synthetic",
        "source_epoch_id": "epoch:synthetic", "driver_generation": "1", "native_resource": deepcopy(evidence),
        "state": "current", "revision": "1"}]
    record["snapshot"]["identity_links"] = [{
        "asset_id": record["asset_id"], "binding_id": "binding:synthetic", "state": "qualified",
        "basis": [deepcopy(evidence)], "revision": "1"}]
    if not unit:
        descriptor = next(d for d in DESCRIPTORS if d.fact_id == fact_id)
        candidate["value"] = value("symbol", {"namespace": fact_id,
                                               "token": descriptor.symbols[0], "known": True})
    record["evaluation"]["facts"][0].update(freshness="fresh", effective_availability="available")
    projection = record["projection"]
    projection["manifest"]["pack_versions"][0]["version"] = version
    projection["requested"][0]["item_id"] = fact_id
    projection["dispositions"][0].update(item_id=fact_id, source_keys=[deepcopy(key)],
                                          outcome="exact", reason=None)
    return record


def readable_at_display_zero(descriptor):
    row = (descriptor.pack_id.rsplit(".", 1)[-1], descriptor.pack_version,
           descriptor.fact_id, descriptor.dimension_id, descriptor.unit)
    number, exponent = ("27315", -2) if descriptor.unit == "unit.kelvin" else ("0", 0)
    return readable(*row, number=number, exponent=exponent)


class Client:
    """Serve the records of ``payload`` and the graph documents derived from them."""

    def __init__(self, records, **graph):
        self.payload = {"semantic_snapshot": {"assets": records}}
        self.graph = graph
        self.calls = []

    async def execute(self, query, variables=None):
        self.calls.append((query, variables))
        if isinstance(self.payload, Exception):
            raise self.payload
        records = self.payload["semantic_snapshot"]["assets"]
        reply = Graph(records, **self.graph).answer(query, variables)
        if reply is not None:
            return reply
        return {"semantic_snapshot": {"assets": [
            record for record in records if record["asset_id"] in variables["asset_ids"]]}}

    @property
    def details(self):
        return [variables["asset_ids"] for query, variables in self.calls if "semantic_snapshot(" in query]


def setup(records, runtime=None, **graph):
    async def exercise():
        client = Client(records, **graph)
        ha = _FakeHass()
        ha.async_create_task = asyncio.create_task
        coordinator = SemanticSnapshotCoordinator(ha, client)
        await coordinator.async_request_refresh()
        assert coordinator.last_update_success, coordinator.last_exception
        entry = _FakeEntry("entry-1", {"device_coordinator": _FakeCoordinator([]),
                                       "status_coordinator": _FakeCoordinator({}),
                                       "semantic_snapshot_coordinator": coordinator,
                                       **(runtime or {})})
        entities = []
        await sensor_platform.async_setup_entry(ha, entry, entities.extend)
        return client, coordinator, entry, entities
    return asyncio.run(asyncio.wait_for(exercise(), 5))


def refresh(coordinator):
    asyncio.run(asyncio.wait_for(coordinator.async_request_refresh(), 5))


def shared(entities):
    return [e for e in entities if isinstance(e, SemanticSnapshotSensor)]


def test_real_setup_coherent_refresh_zero_unknown_loss_and_recovery():
    client, coordinator, _, entities = setup([readable(*row) for row in ROWS])
    sensors = shared(entities)
    assert len(sensors) == 3
    identities = [(id(e), e._attr_unique_id) for e in sensors]
    assert all(e.available and e.native_value == Decimal("12.5") for e in sensors)
    observed = []
    coordinator.async_add_listener(lambda: observed.append(tuple(e.native_value for e in sensors)))
    client.payload = {"semantic_snapshot": {"assets": [readable(*row, number="0", exponent=0) for row in ROWS]}}
    refresh(coordinator)
    assert observed == [(Decimal(0),) * 3]
    assert all(e.available for e in sensors)
    assert client.details == [["asset:pv", "asset:storage", "asset:infrastructure"]] * 2
    assert all(not hasattr(e, "async_set_native_value") for e in sensors)

    failed = deepcopy(client.payload)
    failed["semantic_snapshot"]["assets"][0] = {
        "asset_id": "asset:pv", "snapshot": None, "evaluation": None, "projection": None,
        "selections": [], "unavailable_reason": "semantic.read.reason.asset_unknown"}
    failed["semantic_snapshot"]["assets"][1]["evaluation"]["facts"][0].update(freshness="stale")
    client.payload = failed
    refresh(coordinator)
    assert [e.available for e in sensors] == [False, False, True]
    assert [e.native_value for e in sensors] == [None, None, Decimal(0)]
    retained = coordinator.data
    client.payload = RuntimeError("synthetic read failure")
    refresh(coordinator)
    assert coordinator.data is retained
    assert not any(e.available for e in sensors)
    client.payload = {"semantic_snapshot": {"assets": [readable(*row) for row in ROWS]}}
    refresh(coordinator)
    assert all(e.available for e in sensors)
    coordinator.supported = False
    assert not any(e.available for e in sensors)
    assert [(id(e), e._attr_unique_id) for e in sensors] == identities
    assert len(shared(entities)) == 3


@pytest.mark.parametrize("axis,invalid", [
    ("qualification", "unknown"), ("promotion", "unpromoted"), ("validity", "bad"),
    ("availability", "unavailable"), ("evaluatedFreshness", "unknown"),
    ("evaluatedAvailability", "withdrawn"), ("value", None),
    ("conflicts", True), ("alternatives", True), ("unit", "unit.volt"),
    ("range", "10000001"),
])
def test_admission_axes_fail_closed_without_identity_churn(axis, invalid):
    record = readable(*ROWS[0])
    client, coordinator, _, entities = setup([record])
    sensor = shared(entities)[0]
    identity = sensor._attr_unique_id
    record = deepcopy(record)
    fact = record["snapshot"]["facts"][0]
    candidate = fact["candidates"][0]
    if axis in candidate["quality"]:
        candidate["quality"][axis] = invalid
    elif axis == "value":
        candidate["value"] = invalid
    elif axis.startswith("evaluated"):
        record["evaluation"]["facts"][0][
            "freshness" if axis == "evaluatedFreshness" else "effective_availability"] = invalid
    elif axis == "conflicts":
        fact["conflicts"] = [{"conflict_id": "conflict:synthetic", "kind": "value",
                              "candidates": [candidate["candidate_id"]], "evidence": [], "state": "open"}]
    elif axis == "alternatives":
        other = deepcopy(candidate)
        other["candidate_id"] = "candidate:alternative"
        fact["candidates"].append(other)
        evaluated = deepcopy(record["evaluation"]["facts"][0])
        evaluated["candidate_id"] = other["candidate_id"]
        record["evaluation"]["facts"].append(evaluated)
    elif axis == "unit":
        candidate["value"]["quantity"]["unit"] = invalid
    else:
        candidate["value"]["quantity"]["number"] = {"coefficient": invalid, "exponent10": 0}
    client.payload = {"semantic_snapshot": {"assets": [record]}}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert sensor.native_value is None and not sensor.available
    assert sensor._attr_unique_id == identity and len(shared(entities)) == 1


@pytest.mark.parametrize("row", ROWS, ids=[row[0] for row in ROWS])
@pytest.mark.parametrize("qualification, promotion, admitted", [
    ("qualified", "promoted", True), ("candidate", "promoted", True),
    ("candidate", "unpromoted", False), ("unknown", "promoted", False)])
def test_a_promoted_candidate_is_admitted_like_a_qualified_reading_in_every_family(
    row, qualification, promotion, admitted,
):
    client, coordinator, _, entities = setup([readable(*row)])
    [sensor] = shared(entities)
    reading = sensor.native_value
    record = readable(*row)
    record["snapshot"]["facts"][0]["candidates"][0]["quality"].update(
        qualification=qualification, promotion=promotion)
    client.payload = {"semantic_snapshot": {"assets": [record]}}
    refresh(coordinator)
    assert sensor.available is admitted
    assert sensor.native_value == (reading if admitted else None)


def test_legacy_rows_never_create_duplicate_entities():
    from custom_components.helianthus import evse_m2m, pv_m2m, storage_m2m
    expected = {key[0] for key in pv_m2m._FACTS} | set(storage_m2m._FACTS) | set(evse_m2m._FACTS)
    assert {d.fact_id for d in DESCRIPTORS if d.legacy_covered} == expected
    for descriptor in DESCRIPTORS:
        if not descriptor.legacy_covered:
            continue
        record = readable_at_display_zero(descriptor)
        owner = {"helianthus.pack.pv": "pv_m2m_coordinator",
                 "helianthus.pack.storage": "storage_m2m_coordinator",
                 "helianthus.pack.evse": "evse_m2m_coordinator"}[descriptor.pack_id]
        _, _, _, entities = setup([record], {owner: _legacy(record["asset_id"])})
        assert shared(entities) == []
        _, _, _, entities = setup([record])
        assert len(shared(entities)) == 1


def test_discovery_after_empty_read_retains_omitted_keys_and_listener_cleanup():
    record = readable(*ROWS[0])
    empty = deepcopy(record)
    empty["snapshot"]["facts"] = []
    empty["evaluation"]["facts"] = []
    empty["projection"]["manifest"]["pack_versions"] = []
    empty["projection"]["dispositions"] = []
    empty["projection"]["requested"] = []
    client, coordinator, entry, entities = setup([empty])
    assert shared(entities) == []
    client.payload = {"semantic_snapshot": {"assets": [record]}}
    refresh(coordinator)
    sensor = shared(entities)[0]
    client.payload = {"semantic_snapshot": {"assets": [empty]}}
    refresh(coordinator)
    assert not sensor.available
    client.payload = {"semantic_snapshot": {"assets": [record]}}
    refresh(coordinator)
    assert shared(entities) == [sensor] and sensor.available
    for remove in entry_runtime(entry).listeners.unsub_listeners:
        remove()
    assert coordinator._listeners == []


def _identity(key, resource="resource:one", entry="entry"):
    return resource_entity_unique_id(entry, resource, key["fact_id"], key["dimensions"])


def test_the_pack_version_and_the_asset_are_not_part_of_the_entity_identity():
    """One entity survives a pack-version change, a restart and a new observing asset."""
    first = readable(*ROWS[1])
    client, coordinator, _, entities = setup([first])
    sensor, = shared(entities)
    key = sensor._key
    assert sensor._attr_unique_id == _identity(key, "resource:storage", "entry-1")
    upgraded = readable("storage", "1.2.0", *ROWS[1][2:], number="375")
    client.payload = {"semantic_snapshot": {"assets": [upgraded]}}
    refresh(coordinator)
    assert shared(entities) == [sensor]
    assert sensor.available and sensor.native_value == Decimal("37.5")
    _, _, _, restarted = setup([upgraded])
    again, = shared(restarted)
    assert again._attr_unique_id == sensor._attr_unique_id
    assert again.device_info == sensor.device_info
    observer = _as_asset(upgraded, "asset:observer", resource="resource:storage")
    moved, = shared(setup([observer])[3])
    assert (moved._attr_unique_id, moved.device_info) == (sensor._attr_unique_id, sensor.device_info)


@pytest.mark.parametrize(
    "pack, version, fact, dimension, wire_unit, coefficient, exponent, display, unit, device_class, state_class",
    [
        ("pv", "1.0.0", "pv.energy.generated", "pv.dimension.system", "unit.joule",
         "26316", 3, "7.31", "kWh", "energy", "total"),
        ("pv", "1.0.0", "pv.energy.generated", "pv.dimension.system", "unit.joule",
         "36", 17, "1000000000000", "kWh", "energy", "total"),
        ("pv", "1.0.0", "pv.temperature.inverter", "pv.dimension.inverter", "unit.kelvin",
         "22315", -2, "-50", "°C", "temperature", "measurement"),
        ("pv", "1.0.0", "pv.temperature.inverter", "pv.dimension.inverter", "unit.kelvin",
         "47315", -2, "200", "°C", "temperature", "measurement"),
        ("storage", "1.1.0", "storage.state.soc", "storage.dimension.pack", "unit.ratio",
         "125", -3, "12.5", "%", None, "measurement"),
        ("storage", "1.1.0", "storage.state.soh", "storage.dimension.pack", "unit.ratio",
         "1", 0, "100", "%", None, "measurement"),
        ("storage", "1.1.0", "storage.energy.charged", "storage.dimension.pack", "unit.joule",
         "36", 5, "1", "kWh", "energy", "total"),
        ("storage", "1.1.0", "storage.energy.discharged", "storage.dimension.pack", "unit.joule",
         "9", 5, "0.25", "kWh", "energy", "total"),
        ("storage", "1.1.0", "storage.temperature.pack", "storage.dimension.pack", "unit.kelvin",
         "23315", -2, "-40", "°C", "temperature", "measurement"),
        ("storage", "1.1.0", "storage.temperature.cell", "storage.dimension.cell", "unit.kelvin",
         "29815", -2, "25", "°C", "temperature", "measurement"),
        ("storage", "1.1.0", "storage.temperature.cell", "storage.dimension.cell", "unit.kelvin",
         "0", 0, "-273.15", "°C", "temperature", "measurement"),
        ("storage", "1.1.0", "storage.capacity.charge", "storage.dimension.pack", "unit.ampere_hour",
         "125", -1, "12.5", "Ah", None, "measurement"),
        ("infrastructure", "1.0.0", "infrastructure.energy.import", "infrastructure.dimension.meter", "unit.joule",
         "12", 5, "0.333333333333", "kWh", "energy", "total"),
        ("infrastructure", "1.0.0", "infrastructure.energy.export", "infrastructure.dimension.meter", "unit.joule",
         "24", 5, "0.666666666667", "kWh", "energy", "total"),
        ("evse", "1.0.0", "evse.energy.session", "evse.dimension.session", "unit.joule",
         "0", 0, "0", "kWh", "energy", "total"),
        ("evse", "1.0.0", "evse.energy.lifetime", "evse.dimension.meter", "unit.joule",
         "36", 17, "1000000000000", "kWh", "energy", "total"),
    ],
)
def test_generic_sensor_converts_canonical_wire_values(
    pack, version, fact, dimension, wire_unit, coefficient, exponent, display, unit, device_class, state_class,
):
    record = readable(pack, version, fact, dimension, wire_unit, number=coefficient, exponent=exponent)
    with localcontext() as context:
        context.prec = 2
        _, coordinator, _, entities = setup([record])
        sensor, = shared(entities)
        assert sensor.available
        assert sensor.native_value == Decimal(display)
        assert sensor._attr_native_unit_of_measurement == unit
        assert sensor._attr_device_class == device_class
        assert sensor._attr_state_class == state_class
        raw = coordinator.data.assets[0]["snapshot"]["facts"][0]["candidates"][0]["value"]
        assert raw["quantity"]["unit"] == wire_unit
        assert raw["quantity"]["number"] == Decimal(f"{coefficient}e{exponent}")


@pytest.mark.parametrize(
    "row, valid, invalid",
    [
        (("pv", "1.0.0", "pv.energy.generated", "pv.dimension.system"),
         ("unit.joule", "26316", 3), ("unit.kilowatt_hour", "731", -2)),
        (("pv", "1.0.0", "pv.energy.generated", "pv.dimension.system"),
         ("unit.joule", "26316", 3), ("unit.joule", "-1", -18)),
        (("pv", "1.0.0", "pv.energy.generated", "pv.dimension.system"),
         ("unit.joule", "26316", 3), ("unit.joule", "3600000000000000001", 0)),
        (("pv", "1.0.0", "pv.temperature.inverter", "pv.dimension.inverter"),
         ("unit.kelvin", "29815", -2), ("unit.celsius", "25", 0)),
        (("pv", "1.0.0", "pv.temperature.inverter", "pv.dimension.inverter"),
         ("unit.kelvin", "29815", -2), ("unit.kelvin", "223149", -3)),
        (("pv", "1.0.0", "pv.temperature.inverter", "pv.dimension.inverter"),
         ("unit.kelvin", "29815", -2), ("unit.kelvin", "473151", -3)),
        (("storage", "1.1.0", "storage.state.soc", "storage.dimension.pack"),
         ("unit.ratio", "125", -3), ("unit.percent", "125", -1)),
        (("storage", "1.1.0", "storage.state.soc", "storage.dimension.pack"),
         ("unit.ratio", "125", -3), ("unit.ratio", "1001", -3)),
        (("storage", "1.1.0", "storage.temperature.pack", "storage.dimension.pack"),
         ("unit.kelvin", "29815", -2), ("unit.kelvin", "-1", -18)),
        (("storage", "1.1.0", "storage.temperature.cell", "storage.dimension.cell"),
         ("unit.kelvin", "29815", -2), ("unit.kelvin", "-1", -18)),
    ],
)
def test_generic_sensor_rejects_bad_wire_value_without_disrupting_peer(row, valid, invalid):
    def record(values):
        unit, coefficient, exponent = values
        return readable(*row, unit, number=coefficient, exponent=exponent)

    peer = _as_asset(readable(*ROWS[2]), "asset:peer")
    client, coordinator, _, entities = setup([record(valid), peer])
    subject, other = shared(entities)
    identity = subject._attr_unique_id
    original = subject.native_value

    client.payload = {"semantic_snapshot": {"assets": [record(invalid), peer]}}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert subject.native_value is None and not subject.available
    assert other.native_value == Decimal("12.5") and other.available

    client.payload = {"semantic_snapshot": {"assets": [record(valid), peer]}}
    refresh(coordinator)
    assert subject.available and subject.native_value == original
    assert subject._attr_unique_id == identity


def test_decimal_is_exact_even_with_small_ambient_context():
    with localcontext() as context:
        context.prec = 2
        _, _, _, entities = setup([readable(*ROWS[0], number="1234567890123456789", exponent=-18)])
        sensor = shared(entities)[0]
        assert sensor.available
        assert sensor.native_value == Decimal("1.234567890123456789")


@pytest.mark.parametrize("axis", ["source", "binding", "link", "basis", "origin", "evidence", "assertion"])
def test_native_admission_is_independent_of_exact_projection(axis):
    record = readable(*ROWS[1])
    client, coordinator, _, entities = setup([record])
    sensor = shared(entities)[0]
    assert sensor.available
    record = deepcopy(record)
    snapshot = record["snapshot"]
    candidate = snapshot["facts"][0]["candidates"][0]
    if axis == "source":
        snapshot["sources"][0]["state"] = "retired"
    elif axis == "binding":
        snapshot["bindings"][0]["state"] = "fenced"
    elif axis == "link":
        snapshot["identity_links"][0]["state"] = "candidate"
    elif axis == "basis":
        snapshot["identity_links"][0]["basis"] = []
    elif axis == "origin":
        candidate["origin"]["source_id"] = "source:other"
    elif axis == "evidence":
        candidate["evidence"] = []
    else:
        candidate["quality"]["assertion"] = "inferred"
    client.payload = {"semantic_snapshot": {"assets": [record]}}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert not sensor.available and sensor.native_value is None


@pytest.mark.parametrize("descriptor", [d for d in DESCRIPTORS if not d.legacy_covered], ids=lambda d: d.fact_id)
def test_each_uncovered_public_mapping_has_a_read_only_sensor(descriptor):
    _, _, _, entities = setup([readable_at_display_zero(descriptor)])
    sensor, = shared(entities)
    assert sensor.available
    expected = Decimal(0) if descriptor.unit else descriptor.symbols[0]
    assert sensor.native_value == expected
    assert sensor._attr_native_unit_of_measurement == descriptor.display_unit
    assert sensor._attr_state_class == descriptor.state_class
    assert sensor._attr_device_class == descriptor.device_class


def test_same_fact_on_distinct_assets_and_dimensions_stays_distinct():
    first = readable(*ROWS[0])
    second = _as_asset(first, "asset:other")
    fact = deepcopy(first["snapshot"]["facts"][0])
    fact["key"]["dimensions"][0]["value"]["text"] = "resource:other-input"
    fact["candidates"][0]["key"] = deepcopy(fact["key"])
    fact["candidates"][0]["candidate_id"] = "candidate:other"
    first["snapshot"]["facts"].append(fact)
    evaluated = deepcopy(first["evaluation"]["facts"][0])
    evaluated["candidate_id"] = "candidate:other"
    first["evaluation"]["facts"].append(evaluated)
    first["projection"]["dispositions"][0]["source_keys"].append(deepcopy(fact["key"]))
    _, _, _, entities = setup([first, second])
    sensors = shared(entities)
    assert len(sensors) == len({e._attr_unique_id for e in sensors}) == 3
    assert all(e.available for e in sensors)
    names = {(e._attr_translation_key, e._attr_translation_placeholders["component"]) for e in sensors}
    assert names == {("pv_dc_power", component) for component in (
        "resource:pv", "resource:other-input", "resource:other")}
    devices = [e.device_info["identifiers"] for e in sensors]
    assert devices[0] == devices[1] == {resource_device_identifier("entry-1", equipment_of("asset:pv"))}
    assert devices[2] == {resource_device_identifier("entry-1", equipment_of("asset:other"))}


@pytest.mark.parametrize("member,invalid", [("namespace", "status.other"), ("token", "unknown"), ("known", False)])
def test_unknown_symbol_is_withheld(member, invalid):
    row = ("infrastructure", "1.0.0", "infrastructure.status.breaker", "infrastructure.dimension.circuit", "")
    record = readable(*row)
    client, coordinator, _, entities = setup([record])
    sensor = shared(entities)[0]
    assert sensor.native_value == "closed"
    record = deepcopy(record)
    record["snapshot"]["facts"][0]["candidates"][0]["value"]["symbol"][member] = invalid
    client.payload = {"semantic_snapshot": {"assets": [record]}}
    refresh(coordinator)
    assert coordinator.last_update_success
    assert not sensor.available and sensor.native_value is None


@pytest.mark.parametrize("left,right", [
    (value("text", ""), value("text", "0")),
    (value("boolean", False), value("boolean", True)),
    (value("boolean", False), value("quantity", {"number": Decimal(0), "unit": "unit.ratio"})),
    (value("quantity", {"number": Decimal(0), "unit": "unit.watt"}),
     value("quantity", {"number": Decimal(1), "unit": "unit.watt"})),
    (value("quantity", {"number": Decimal("0.1"), "unit": "unit.watt"}),
     value("quantity", {"number": Decimal("0.01"), "unit": "unit.watt"})),
    (value("quantity", {"number": Decimal(0), "unit": "unit.watt"}),
     value("quantity", {"number": Decimal(0), "unit": "unit.volt"})),
    *[(value("symbol", {"namespace": "symbol.synthetic", "token": "zero", "known": False}),
       value("symbol", {"namespace": "symbol.synthetic", "token": "zero", "known": False, **{member: other}}))
      for member, other in (("namespace", "symbol.other"), ("token", "other"), ("known", True))],
    *[(value("time", point()), value("time", {**point(), member: other}))
      for member, other in (("unix_nanoseconds", "1"), ("clock_id", "clock.other"), ("uncertainty_ns", "1"))],
    (value("symbols", [{"namespace": "symbol.synthetic", "token": "zero", "known": False}]),
     value("symbols", [{"namespace": "symbol.synthetic", "token": "other", "known": False}])),
])
def test_typed_dimension_values_are_lossless_identity_components(left, right):
    key = readable(*ROWS[0])["snapshot"]["facts"][0]["key"]
    key["dimensions"][0]["value"] = left
    changed = deepcopy(key)
    changed["dimensions"][0]["value"] = right
    assert _identity(key) != _identity(changed)


def test_refresh_provenance_changes_do_not_rekey_entity():
    record = readable(*ROWS[0])
    client, coordinator, _, entities = setup([record])
    sensor = shared(entities)[0]
    identity = sensor._attr_unique_id
    record = deepcopy(record)
    candidate = record["snapshot"]["facts"][0]["candidates"][0]
    candidate["candidate_id"] = "candidate:replacement"
    candidate["revision"] = "8"
    record["evaluation"]["facts"][0].update(candidate_id="candidate:replacement", candidate_revision="8")
    client.payload = {"semantic_snapshot": {"assets": [record]}}
    refresh(coordinator)
    assert sensor.available and sensor._attr_unique_id == identity
    assert shared(entities) == [sensor]


def test_shared_setup_keeps_existing_pv_entities_and_ids():
    from test_pv_unknown_zero import _PVConsumer, _pv_payload
    consumer = _PVConsumer()
    consumer.update(_pv_payload())
    assert len(consumer.coordinator.data.descriptors) == 2
    legacy = SimpleNamespace(data=consumer.coordinator.data, asset_ref="asset:pv",
                             async_add_listener=lambda listener: lambda: None)
    covered = readable("pv", "1.0.0", "pv.ac.aggregate_active_power", "pv.dimension.inverter", "unit.watt")
    _, _, _, entities = setup([covered], {"pv_m2m_coordinator": legacy})
    assert shared(entities) == []
    sensors = [e for e in entities if isinstance(e, sensor_platform.HelianthusPVM2MSensor)]
    assert {e._attr_unique_id for e in sensors} == {
        d.unique_id for d in consumer.coordinator.data.descriptors}
    assert len(sensors) == 2


def test_an_element_that_a_consumer_shows_is_not_created_again_for_another_observer():
    """Fields varied: the observing asset, and whether the consumer shows this key or another one."""
    row = ("pv", "1.0.0", "pv.ac.frequency", "pv.dimension.inverter", "unit.hertz")
    record = _as_asset(readable(*row), "asset:observer")
    sensor, = shared(setup([record])[3])
    for shown, count in ((sensor._attr_unique_id, 0), (sensor._attr_unique_id + "x", 1)):
        consumer = SimpleNamespace(
            asset_ref="asset:bound", data=SimpleNamespace(descriptors=(SimpleNamespace(unique_id=shown),)))
        runtime = SimpleNamespace(
            services=SimpleNamespace(pv_m2m_coordinator=consumer), listeners=SimpleNamespace(unsub_listeners=[]),
            semantic_snapshot_coordinator=sensor.coordinator)
        assert len(setup_semantic_snapshot_sensors(runtime, "entry-1", None)) == count


def test_fact_without_a_listed_resource_creates_no_entity():
    record = _as_asset(readable(*ROWS[2]), "asset:infrastructure", resource="")
    assert shared(setup([record])[3]) == []


@pytest.mark.parametrize("axis", ["qualification", "promotion", "value", "source", "freshness"])
def test_discovery_waits_for_the_promotion_of_an_element_but_not_for_its_reading(axis):
    admitted = readable(*ROWS[0])
    rejected = deepcopy(admitted)
    candidate = rejected["snapshot"]["facts"][0]["candidates"][0]
    if axis == "qualification":
        candidate["quality"][axis] = "unknown"
    elif axis == "promotion":
        candidate["quality"][axis] = "unpromoted"
    elif axis == "value":
        candidate["value"] = None
    elif axis == "source":
        rejected["snapshot"]["sources"][0]["state"] = "retired"
    else:
        rejected["evaluation"]["facts"][0]["freshness"] = "unknown"
    client, coordinator, _, entities = setup([rejected])
    first = shared(entities)
    assert len(first) == (0 if axis in ("qualification", "promotion") else 1)
    assert not any(entity.available or entity.native_value is not None for entity in first)
    refresh(coordinator)
    assert shared(entities) == first
    client.payload = {"semantic_snapshot": {"assets": [admitted]}}
    refresh(coordinator)
    sensor, = shared(entities)
    assert sensor.available and first in ([], [sensor])
    refresh(coordinator)
    assert shared(entities) == [sensor]
    client.payload = {"semantic_snapshot": {"assets": [rejected]}}
    refresh(coordinator)
    assert shared(entities) == [sensor] and not sensor.available


def test_operation_argument_fields_have_no_measurement_state_class():
    limits = [d for d in DESCRIPTORS if d.fact_id in (
        "pv.limit.active_power", "pv.limit.export_power")]
    assert len(limits) == 2
    assert all(d.state_class is None for d in limits)


def _as_asset(record, asset_id, *, resource=None):
    """Copy a record to another asset, whose fact then describes another resource."""
    record = deepcopy(record)
    text = "resource:" + asset_id.removeprefix("asset:") if resource is None else resource
    fact = record["snapshot"]["facts"][0]
    for key in (fact["key"], fact["candidates"][0]["key"],
                *record["projection"]["dispositions"][0]["source_keys"]):
        key["dimensions"][0]["value"]["text"] = text
    record["asset_id"] = record["snapshot"]["asset_id"] = asset_id
    record["snapshot"]["facts"][0]["asset_id"] = asset_id
    record["snapshot"]["bindings"][0]["asset_id"] = asset_id
    record["snapshot"]["identity_links"][0]["asset_id"] = asset_id
    return record


def _legacy(asset_ref):
    return SimpleNamespace(data=SimpleNamespace(descriptors=()), asset_ref=asset_ref,
                           async_add_listener=lambda listener: lambda: None)


PV_AC = ("pv", "1.0.0", "pv.ac.voltage", "pv.dimension.phase", "unit.volt")
STORAGE_SOC = ("storage", "1.1.0", "storage.state.soc", "storage.dimension.pack", "unit.ratio")
METER_ENERGY = ("infrastructure", "1.0.0", "infrastructure.energy.import",
                "infrastructure.dimension.meter", "unit.joule")
GRID_FREQUENCY = ("infrastructure", "1.0.0", "infrastructure.ac.frequency",
                  "infrastructure.dimension.grid_connection", "unit.hertz")


def _site():
    return [_as_asset(readable(*PV_AC), "asset:pv-1"), _as_asset(readable(*PV_AC), "asset:pv-2"),
            _as_asset(readable(*PV_AC), "asset:pv-3"),
            _as_asset(readable(*STORAGE_SOC, number="125", exponent=-3), "asset:battery"),
            _as_asset(readable(*METER_ENERGY, number="45", exponent=6), "asset:meter")]


def test_multi_asset_site_creates_one_entity_and_device_per_asset():
    _, _, _, entities = setup(_site())
    sensors = shared(entities)
    assert {e._asset_id: e.descriptor.fact_id for e in sensors} == {
        "asset:pv-1": "pv.ac.voltage", "asset:pv-2": "pv.ac.voltage", "asset:pv-3": "pv.ac.voltage",
        "asset:battery": "storage.state.soc", "asset:meter": "infrastructure.energy.import"}
    assert all(e.available for e in sensors)
    devices = {e._asset_id: e.device_info for e in sensors}
    assert len({tuple(sorted(d["identifiers"])) for d in devices.values()}) == 5
    assert {a: d["model"] for a, d in devices.items()} == {
        "asset:pv-1": "Equipment", "asset:pv-2": "Equipment", "asset:pv-3": "Equipment",
        "asset:battery": "Battery pack", "asset:meter": "Meter"}
    assert devices["asset:battery"] == {
        "identifiers": {resource_device_identifier("entry-1", "resource:battery")},
        "manufacturer": "Helianthus", "model": "Battery pack", "name": "Battery pack resource:battery"}


def test_grid_connection_asset_is_classed_separately_from_meter():
    _, _, _, entities = setup([_as_asset(readable(*GRID_FREQUENCY), "asset:grid")])
    assert [e.device_info["model"] for e in shared(entities)] == ["Grid connection"]


def test_legacy_suppression_is_per_asset_and_per_pack():
    site = _site()
    runtime = {"pv_m2m_coordinator": _legacy("asset:pv-2"),
               "storage_m2m_coordinator": _legacy("asset:battery")}
    _, _, _, entities = setup(site, runtime)
    assert {e._asset_id for e in shared(entities)} == {
        "asset:pv-1", "asset:pv-3", "asset:meter"}
    pv_only = {"pv_m2m_coordinator": _legacy("asset:pv-2")}
    _, _, _, entities = setup(site, pv_only)
    assert {e._asset_id for e in shared(entities)} == {
        "asset:pv-1", "asset:pv-3", "asset:battery", "asset:meter"}
    # A storage binding never suppresses a PV fact, even on the same asset ID.
    _, _, _, entities = setup(site, {"storage_m2m_coordinator": _legacy("asset:pv-1")})
    assert "asset:pv-1" in {e._asset_id for e in shared(entities)}


def test_legacy_bound_asset_keeps_its_uncovered_facts():
    covered = readable(*PV_AC)
    uncovered = readable("pv", "1.0.0", "pv.dc.power", "pv.dimension.input", "unit.watt")
    record = covered
    fact = deepcopy(uncovered["snapshot"]["facts"][0])
    fact["candidates"][0]["candidate_id"] = "candidate:uncovered"
    record["snapshot"]["facts"].append(fact)
    evaluated = deepcopy(record["evaluation"]["facts"][0])
    evaluated["candidate_id"] = "candidate:uncovered"
    record["evaluation"]["facts"].append(evaluated)
    record["projection"]["requested"].append({"kind": "fact", "item_id": "pv.dc.power"})
    record["projection"]["dispositions"].append(deepcopy(uncovered["projection"]["dispositions"][0]))
    _, _, _, entities = setup([record], {"pv_m2m_coordinator": _legacy(record["asset_id"])})
    assert [e.descriptor.fact_id for e in shared(entities)] == ["pv.dc.power"]


def test_unique_ids_are_unchanged_by_device_grouping_and_binding():
    site = _site()
    _, _, _, plain = setup(site)
    _, _, _, bound = setup(site, {"pv_m2m_coordinator": _legacy("asset:pv-2")})
    for sensor in shared(plain):
        resource = "resource:" + sensor._asset_id.removeprefix("asset:")
        assert sensor._attr_unique_id == _identity(sensor._key, resource, "entry-1")
    surviving = {e._asset_id: e._attr_unique_id for e in shared(bound)}
    assert surviving == {e._asset_id: e._attr_unique_id for e in shared(plain)
                         if e._asset_id in surviving}


@pytest.mark.parametrize("row,number,exponent", [
    (PV_AC, "125", -1),
    (STORAGE_SOC, "125", -3),
    (METER_ENERGY, "45", 6),
])
def test_withheld_fact_is_unavailable_never_zero(row, number, exponent):
    client, coordinator, _, entities = setup([readable(*row, number=number, exponent=exponent)])
    sensor = shared(entities)[0]
    assert sensor.available and sensor.native_value is not None
    for freshness, availability in (("stale", "available"), ("fresh", "unavailable")):
        client.payload["semantic_snapshot"]["assets"][0]["evaluation"]["facts"][0].update(
            freshness=freshness, effective_availability=availability)
        refresh(coordinator)
        assert not sensor.available and sensor.native_value is None


def test_details_are_read_in_requests_of_at_most_32_assets():
    records = [_as_asset(readable(*METER_ENERGY, number="45", exponent=6), f"asset:meter-{index}")
               for index in range(33)]
    client, _, _, entities = setup(records)
    assert [len(asset_ids) for asset_ids in client.details] == [32, 1]
    assert len(shared(entities)) == 33


def test_a_new_asset_appears_without_an_option_change():
    first, second = _site()[3:]
    client, coordinator, _, entities = setup([first])
    assert [e._asset_id for e in shared(entities)] == ["asset:battery"]
    client.payload = {"semantic_snapshot": {"assets": [first, second]}}
    refresh(coordinator)
    assert [e._asset_id for e in shared(entities)] == ["asset:battery", "asset:meter"]


@pytest.mark.parametrize("reason", ["source_unavailable", "publication_withheld", "excluded", "ungraphed"])
def test_an_asset_left_out_of_the_cut_is_unavailable_with_the_reason_of_the_cut(reason):
    first, second = _site()[3:]
    client, coordinator, _, entities = setup([first, second])
    battery, meter = shared(entities)
    assert battery.extra_state_attributes == {}
    client.payload = {"semantic_snapshot": {"assets": [second]}}
    client.graph = {"not_included": (("asset:battery", reason),)}
    refresh(coordinator)
    assert not battery.available and battery.native_value is None
    assert battery.extra_state_attributes == {"unavailable_reason": reason}
    assert meter.available and meter.extra_state_attributes == {}


def test_a_parent_equipment_is_registered_before_its_child_device():
    pack = _as_asset(readable(*STORAGE_SOC, number="125", exponent=-3), "asset:battery")
    parents = {"resource:battery": ("resource:bank", "resource.battery", "asset:battery")}
    device_registry.async_get(None).created.clear()
    _, _, _, entities = setup([pack], parents=parents)
    sensor, = shared(entities)
    bank = resource_device_identifier("entry-1", "resource:bank")
    assert sensor.device_info["via_device"] == bank
    created = [row["identifiers"] for row in device_registry.async_get(None).created]
    assert created == [{bank}, {resource_device_identifier("entry-1", "resource:battery")}]


def test_a_value_of_a_lower_source_never_replaces_the_withheld_home_value():
    """Another asset observes the same resource; only the home asset's value counts."""
    home = _as_asset(readable(*METER_ENERGY, number="45", exponent=6), "asset:meter")
    other = _as_asset(readable(*METER_ENERGY, number="9", exponent=6), "asset:other", resource="resource:meter")
    client, coordinator, _, entities = setup([home, other])
    sensor, = shared(entities)
    assert sensor.native_value == Decimal("12.5")
    client.payload = deepcopy(client.payload)
    client.payload["semantic_snapshot"]["assets"][0]["evaluation"]["facts"][0]["freshness"] = "stale"
    refresh(coordinator)
    assert not sensor.available and sensor.native_value is None


class _Consumer:
    """A single-asset consumer bound to another asset than the one that the graph reads first."""

    asset_ref = "asset:bound"
    last_update_success = True

    def __init__(self, data):
        self.data, self.listeners = data, []

    def async_add_listener(self, listener):
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    def publish(self, data):
        self.data = data
        for listener in tuple(self.listeners):
            listener()


def _storage_data(value, freshness="FRESH"):
    fact = storage_m2m.StorageM2MFact(
        "storage.capacity.discharge", ("pack", "resource:pack"), value, None, None, "Ah", "GOOD",
        "AVAILABLE", freshness, "policy:synthetic", "origin:synthetic")
    descriptor = storage_m2m.StorageM2MDescriptor(
        fact.fact_id, fact.dimension,
        storage_m2m.build_storage_unique_id("entry-1", fact.fact_id, fact.dimension))
    return storage_m2m.StorageM2MCoordinatorData((descriptor,), {fact.key: fact}, True, None)


def _pv_data(value, freshness="FRESH"):
    fact = pv_m2m.PVM2MFact(
        "pv.energy.active_export_total", ("scope", "total"), "resource:system",
        ("pv.energy.generated", "pv.dimension.system", "resource:system"), value, None, None, "Wh", "GOOD",
        "AVAILABLE", freshness, "pv.accumulator.v1", "origin:synthetic")
    descriptor = pv_m2m.PVM2MDescriptor(
        fact.fact_id, fact.dimension, fact.resource_id, "resource:inverter",
        pv_m2m.build_pv_unique_id("entry-1", fact))
    return pv_m2m.PVM2MCoordinatorData((descriptor,), {fact.key: fact}, True, None)


# runtime key, consumer data, its empty data, the shared record of the same element
SHARED_WITH_CONSUMER = {
    "storage": ("storage_m2m_coordinator", _storage_data,
                storage_m2m.StorageM2MCoordinatorData((), {}, True, None),
                ("storage", "1.1.0", "storage.capacity.discharge", "storage.dimension.pack", "unit.ampere_hour"),
                "resource:pack"),
    "pv": ("pv_m2m_coordinator", _pv_data, pv_m2m.PVM2MCoordinatorData((), {}, True, None),
           ("pv", "1.0.0", "pv.energy.generated", "pv.dimension.system", "unit.joule"), "resource:system"),
}


def _shown(entity):
    return (entity._attr_unique_id, entity.available, entity.native_value, entity.extra_state_attributes,
            *(getattr(entity, name, None) for name in (
                "_attr_native_unit_of_measurement", "_attr_device_class", "_attr_state_class")))


@pytest.mark.parametrize("family", list(SHARED_WITH_CONSUMER))
def test_the_discovery_order_and_a_restart_never_change_the_one_entity_of_an_element(family):
    """The graph reads 36 in the wire unit; the consumer reads 7. The consumer always decides."""
    key, data, empty, row, resource = SHARED_WITH_CONSUMER[family]
    record = _as_asset(readable(*row, number="36", exponent=0), "asset:observer", resource=resource)

    graph_first = _Consumer(empty)
    _, _, _, entities = setup([record], {key: graph_first})
    first, = entities_of_elements(entities)
    assert isinstance(first, SemanticSnapshotSensor) and first.available
    assert first.native_value != Decimal(7)
    graph_first.publish(data(Decimal(7)))
    assert entities_of_elements(entities) == [first]

    consumer_first = _Consumer(empty)
    unpromoted = deepcopy(record)
    _candidate(unpromoted)["quality"].update(promotion="unpromoted")
    client, coordinator, _, entities = setup([unpromoted], {key: consumer_first})
    assert entities_of_elements(entities) == []
    consumer_first.publish(data(Decimal(7)))
    client.payload = {"semantic_snapshot": {"assets": [record]}}
    refresh(coordinator)
    second, = entities_of_elements(entities)

    restarted = _Consumer(data(Decimal(7)))
    after_restart, = entities_of_elements(setup([record], {key: restarted})[3])

    assert not isinstance(second, SemanticSnapshotSensor)
    assert first.native_value == Decimal(7)
    assert _shown(first) == _shown(second) == _shown(after_restart)
    assert first.device_info["identifiers"] == {resource_device_identifier("entry-1", resource)}
    assert first.device_info == second.device_info == after_restart.device_info
    # A stale reading of the consumer is never replaced by the reading of the graph.
    for consumer in (graph_first, consumer_first, restarted):
        consumer.publish(data(Decimal(7), "STALE"))
    assert not first.available and first.native_value is None
    assert _shown(first) == _shown(second) == _shown(after_restart)


@pytest.mark.parametrize("family", list(SHARED_WITH_CONSUMER))
def test_the_discovery_order_never_changes_the_category_of_a_diagnostic_element_with_a_consumer(family):
    """The consumer entity has no category, so the shared entity that follows it has none either."""
    key, data, empty, row, resource = SHARED_WITH_CONSUMER[family]
    record = _as_asset(readable(*row, number="36", exponent=0), "asset:observer", resource=resource)
    pack = {"id": "helianthus.pack." + row[0], "version": row[1]}

    def ref(element_id):
        return {"id": element_id, "version": row[1], "owner": {"kind": "pack", "pack": pack}}

    entry = dict.fromkeys(("ResourceKind", "Relation", "Dimension", "Service", "Capability", "Operation",
                           "EffectRule", "KernelState", "Presentation", "Event"))
    entry.update(Ref=ref(row[2]), ElementKind="fact", Disposition="member", Planes=["diagnostic"], Reason="",
                 Tracking="", Admission={"Arm": "accepted_pack", "Evidence": ["fixture"], "ResearchReport": ""},
                 Fact={"ValueKind": "quantity", "Symbols": None, "Aggregation": "not_applicable",
                       "Direction": "not_applicable", "SignReference": None, "Qualifiers": None,
                       "Subject": {"Status": "resolved", "Kind": "resource.inverter", "QualifierDimension": None,
                                   "Dimension": ref(row[3])}})

    graph_only, = entities_of_elements(setup([record], entries=[entry])[3])
    assert str(graph_only._attr_entity_category).lower().endswith("diagnostic")

    consumer = _Consumer(empty)
    _, _, _, entities = setup([record], {key: consumer}, entries=[entry])
    consumer.publish(data(Decimal(7)))
    graph_first, = entities_of_elements(entities)
    restarted, = entities_of_elements(setup([record], {key: _Consumer(data(Decimal(7)))}, entries=[entry])[3])
    assert isinstance(graph_first, SemanticSnapshotSensor) and not isinstance(restarted, SemanticSnapshotSensor)
    assert graph_first.native_value == restarted.native_value == Decimal(7)
    assert getattr(graph_first, "_attr_entity_category", None) is None
    assert getattr(restarted, "_attr_entity_category", None) is None


def _stale(row):
    row["evaluation"]["facts"][0].update(freshness="stale")


def _conflicted(row):
    row["snapshot"]["facts"][0]["conflicts"] = [{
        "conflict_id": "conflict:synthetic", "kind": "value", "state": "open", "evidence": [],
        "candidates": [_candidate(row)["candidate_id"]]}]


@pytest.mark.parametrize("withhold", [
    _stale, _conflicted, lambda row: _quantity(row).update(unit="unit.volt"), lambda row: _candidate(row).pop("value"),
], ids=["stale", "conflict", "wrong unit", "malformed"])
@pytest.mark.parametrize("graph_first", [True, False])
@pytest.mark.parametrize("family", list(SHARED_WITH_CONSUMER))
def test_a_reading_that_the_cut_withholds_is_unavailable_while_the_consumer_reads_fresh(
        family, graph_first, withhold):
    key, data, empty, row, resource = SHARED_WITH_CONSUMER[family]
    record = _as_asset(readable(*row, number="36", exponent=0), "asset:observer", resource=resource)
    withheld = deepcopy(record)
    withhold(withheld)
    consumer = _Consumer(empty if graph_first else data(Decimal(7)))
    client, coordinator, _, entities = setup([withheld], {key: consumer})
    consumer.publish(data(Decimal(7)))
    entity, = entities_of_elements(entities)
    assert isinstance(entity, SemanticSnapshotSensor) is graph_first
    assert not entity.available and entity.native_value is None
    client.payload = {"semantic_snapshot": {"assets": [record]}}
    refresh(coordinator)
    assert entity.available and entity.native_value == Decimal(7)
    client.payload = {"semantic_snapshot": {"assets": [withheld]}}
    refresh(coordinator)
    assert not entity.available and entity.native_value is None
    assert entities_of_elements(entities) == [entity]


@pytest.mark.parametrize("graph_first", [True, False])
def test_a_cut_that_decides_nothing_leaves_the_reading_to_the_consumer(graph_first):
    """Cases: no lens carries the fact, and the graph read fails."""
    key, data, empty, row, resource = SHARED_WITH_CONSUMER["storage"]
    record = _as_asset(readable(*row), "asset:observer", resource=resource)
    consumer = _Consumer(empty if graph_first else data(Decimal(7)))
    client, coordinator, _, entities = setup([record], {key: consumer})
    consumer.publish(data(Decimal(7)))
    entity, = entities_of_elements(entities)
    client.graph = {"lens_facts": lambda facts: []}
    refresh(coordinator)
    assert coordinator.last_update_success and coordinator.data.carried == frozenset()
    assert entity.available and entity.native_value == Decimal(7)
    client.payload = RuntimeError("synthetic read failure")
    refresh(coordinator)
    assert not coordinator.last_update_success
    assert entity.available and entity.native_value == Decimal(7)


@pytest.mark.parametrize("added_first", [True, False])
def test_an_added_consumer_entity_joins_the_device_that_the_graph_names(monkeypatch, added_first):
    """Fields varied: whether Home Assistant adds the entity before or after the graph serves its element."""
    async def added(self):
        return None

    moves = []
    entities_module = ModuleType("homeassistant.helpers.entity_registry")
    entities_module.async_get = lambda hass: SimpleNamespace(
        async_update_entity=lambda entity_id, **changes: moves.append((entity_id, changes)))
    monkeypatch.setitem(sys.modules, entities_module.__name__, entities_module)
    monkeypatch.setattr(sys.modules["homeassistant.helpers"], "entity_registry", entities_module, raising=False)
    monkeypatch.setattr(device_registry, "async_get", lambda hass: SimpleNamespace(
        async_get_or_create=lambda **device: SimpleNamespace(id=next(iter(device["identifiers"]))[1])))
    monkeypatch.setattr(sensor_platform.CoordinatorEntity, "async_added_to_hass", added, raising=False)

    key, data, _, row, resource = SHARED_WITH_CONSUMER["pv"]
    record = _as_asset(readable(*row), "asset:observer", resource=resource)
    empty_cut = _as_asset(readable(*ROWS[1]), "asset:other")
    client, coordinator, _, entities = setup([empty_cut], {key: _Consumer(data(Decimal(7)))})
    entity, = [e for e in entities if isinstance(e, sensor_platform.HelianthusPVM2MSensor)]
    inverter = resource_device_identifier("entry-1", "resource:inverter")
    system = resource_device_identifier("entry-1", resource)
    assert entity.device_info["identifiers"] == {inverter}
    written = []
    entity.hass = None
    entity.registry_entry = SimpleNamespace(entity_id="sensor.synthetic", device_id=inverter[1])
    entity.async_write_ha_state = lambda: written.append(entity.available)
    entity.async_on_remove = lambda remove: None
    if added_first:
        asyncio.run(entity.async_added_to_hass())
    assert moves == []
    client.payload = {"semantic_snapshot": {"assets": [empty_cut, record]}}
    refresh(coordinator)
    if not added_first:
        assert moves == [] and written == []
        asyncio.run(entity.async_added_to_hass())
    assert moves == [("sensor.synthetic", {"device_id": system[1]})]
    assert entity.device_info["identifiers"] == {system}
    _stale(record)
    written.clear()
    refresh(coordinator)
    assert written == [False]


def entities_of_elements(entities):
    return [e for e in entities if isinstance(e, (
        SemanticSnapshotSensor, sensor_platform.HelianthusPVM2MSensor, sensor_platform.HelianthusStorageM2MSensor))]


@pytest.mark.parametrize("added_first", [True, False])
def test_a_shared_entity_writes_its_state_when_the_deciding_consumer_updates(monkeypatch, added_first):
    async def added(self):
        return None

    base = SemanticSnapshotSensor.__mro__[1]
    monkeypatch.setattr(base, "async_added_to_hass", added, raising=False)
    key, data, empty, row, resource = SHARED_WITH_CONSUMER["storage"]
    consumer = _Consumer(empty)
    record = _as_asset(readable(*row), "asset:observer", resource=resource)
    sensor, = shared(setup([record], {key: consumer})[3])
    written, removers = [], []
    monkeypatch.setattr(sensor, "async_write_ha_state", lambda: written.append(sensor.native_value), raising=False)
    monkeypatch.setattr(sensor, "async_on_remove", removers.append, raising=False)
    if added_first:
        asyncio.run(sensor.async_added_to_hass())
        consumer.publish(data(Decimal(7)))
        assert written == [Decimal(7)]
    else:
        # An entity that Home Assistant has not added must not write a state.
        consumer.publish(data(Decimal(7)))
        assert written == [] and removers == []
        asyncio.run(sensor.async_added_to_hass())
    written.clear()
    consumer.publish(data(Decimal(8)))
    assert written == [Decimal(8)]
    remove, = removers
    remove()
    consumer.publish(data(Decimal(9)))
    assert written == [Decimal(8)]


def test_a_parent_that_arrives_or_changes_later_reaches_the_registry_and_the_entity():
    pack = _as_asset(readable(*STORAGE_SOC, number="125", exponent=-3), "asset:battery")
    device_registry.async_get(None).created.clear()
    client, coordinator, _, entities = setup([pack])
    sensor, = shared(entities)
    battery = resource_device_identifier("entry-1", "resource:battery")
    assert "via_device" not in sensor.device_info
    for name in ("resource:bank", "resource:other-bank"):
        created = device_registry.async_get(None).created
        created.clear()
        client.graph = {"parents": {"resource:battery": (name, "resource.battery", "asset:battery")}}
        refresh(coordinator)
        assert coordinator.last_update_success, coordinator.last_exception
        bank = resource_device_identifier("entry-1", name)
        assert [(row["identifiers"], row.get("via_device")) for row in created] == [({bank}, None), ({battery}, bank)]
        assert sensor.device_info["identifiers"] == {battery}
        assert sensor.device_info["via_device"] == bank
        refresh(coordinator)
        assert len(created) == 2
    assert shared(entities) == [sensor]


def _quantity(row):
    return _candidate(row)["value"]["quantity"]


def _candidate(row):
    return row["snapshot"]["facts"][0]["candidates"][0]


@pytest.mark.parametrize("spoil", [
    lambda row: _quantity(row).pop("unit"),
    lambda row: _quantity(row).update(unit=7),
    lambda row: _quantity(row)["number"].update(coefficient="1.5"),
    lambda row: _candidate(row).pop("value"),
    lambda row: _candidate(row)["quality"].pop("validity"),
    lambda row: _candidate(row).update(origin=None),
], ids=["unit missing", "unit type", "number", "value missing", "quality member missing", "origin missing"])
def test_one_malformed_reading_leaves_its_siblings_available_and_is_logged_once(caplog, spoil):
    records = [readable(*ROWS[0]), readable(*ROWS[1])]
    client, coordinator, _, entities = setup(records)
    sensor, sibling = shared(entities)
    malformed = deepcopy(records)
    spoil(malformed[0])
    client.payload = {"semantic_snapshot": {"assets": malformed}}
    for _ in range(2):
        refresh(coordinator)
        assert coordinator.last_update_success, coordinator.last_exception
        assert not sensor.available and sensor.native_value is None
        assert sibling.available and sibling.native_value == Decimal("12.5")
    warning, = [entry.getMessage() for entry in caplog.records if "reading unavailable" in entry.getMessage()]
    assert "pv.dc.power" in warning
    # A new setup finds the element without a value. Without a decoded quality
    # nothing says that the element is promoted, so it waits for the next reading.
    client, coordinator, _, entities = setup(malformed)
    unread = [] if "validity" not in _candidate(malformed[0])["quality"] else [("pv.dc.power", False)]
    assert [(entity.descriptor.fact_id, entity.available) for entity in shared(entities)] == [
        *unread, ("storage.pack.power", True)]
    client.payload = {"semantic_snapshot": {"assets": records}}
    refresh(coordinator)
    assert [entity.available for entity in shared(entities)] == [True, True]


def test_reordered_qualifiers_name_the_same_reading():
    """Fields varied: the qualifier order of the whole reply, then of the detail read alone."""
    def record(order):
        row = readable(*ROWS[0])
        fact = row["snapshot"]["facts"][0]
        for key in (fact["key"], fact["candidates"][0]["key"],
                    *row["projection"]["dispositions"][0]["source_keys"]):
            key["dimensions"].append({"id": "pv.dimension.limit", "value": value("boolean", False)})
            key["dimensions"] = key["dimensions"][::order]
        return row

    def reorder(facts):
        for fact in facts:
            for key in (fact["key"], fact["candidates"][0]["key"]):
                key["dimensions"].reverse()
        return facts

    client, coordinator, _, entities = setup([record(1)])
    sensor, = shared(entities)
    for graph in ({}, {"lens_facts": reorder}):
        client.payload, client.graph = {"semantic_snapshot": {"assets": [record(-1)]}}, graph
        refresh(coordinator)
        assert coordinator.last_update_success, coordinator.last_exception
        assert shared(entities) == [sensor]
        assert sensor.available and sensor.native_value == Decimal("12.5")


class _HaDevices:
    """A device registry that, like Home Assistant, keeps a parent while a registration names none."""

    def __init__(self):
        self.rows, self.registrations = {}, 0

    def async_get_or_create(self, **device):
        self.registrations += 1
        identifier, = device["identifiers"]
        row = self.rows.setdefault(identifier, SimpleNamespace(id=identifier[1], via_device_id=None))
        if "via_device" in device:
            row.via_device_id = device["via_device"][1]
        return row

    def async_update_device(self, device_id, *, via_device_id):
        next(row for row in self.rows.values() if row.id == device_id).via_device_id = via_device_id

    def parent_of(self, resource):
        return self.rows[resource_device_identifier("entry-1", resource)].via_device_id


def _ha_devices(monkeypatch):
    registry = _HaDevices()
    monkeypatch.setattr(device_registry, "async_get", lambda hass: registry)
    return registry


def _device_id(resource):
    return resource_device_identifier("entry-1", resource)[1]


@pytest.mark.parametrize("functions", [(), ("resource:circuit",)], ids=["equipment", "function"])
def test_a_parent_that_leaves_a_complete_cut_is_removed_from_the_registry(monkeypatch, functions):
    """Fields varied: the anchor class of the child, the completeness of the cut, and a restart."""
    registry = _ha_devices(monkeypatch)
    child, row = ("resource:circuit", GRID_FREQUENCY) if functions else ("resource:battery", STORAGE_SOC)
    record = _as_asset(readable(*row, number="1", exponent=0), "asset:child", resource=child)
    contained = {"parents": {child: ("resource:bank", "resource.battery", "asset:child")}, "functions": functions}
    client, coordinator, _, entities = setup([record], **contained)
    refresh(coordinator)
    sensor, = shared(entities)
    bank = _device_id("resource:bank")
    assert registry.parent_of(child) == bank and sensor.device_info["via_device"][1] == bank

    client.graph = {"functions": functions, "not_included": (("asset:parent", "source_unavailable"),)}
    refresh(coordinator)
    assert registry.parent_of(child) == bank, "a partial cut decides nothing about the parent"
    client.graph = {"functions": functions}
    refresh(coordinator)
    assert registry.parent_of(child) is None and "via_device" not in sensor.device_info
    registrations = registry.registrations
    refresh(coordinator)
    assert registry.registrations == registrations
    client.graph = contained
    refresh(coordinator)
    assert registry.parent_of(child) == bank and sensor.device_info["via_device"][1] == bank
    # The registry of an earlier run still names the parent that the new cut does not show.
    _, coordinator, _, entities = setup([record], functions=functions)
    refresh(coordinator)
    assert registry.parent_of(child) is None
    assert shared(entities)[0]._attr_unique_id == sensor._attr_unique_id


@pytest.mark.parametrize("kind", ["resource.electrical_circuit", "resource.evse"])
def test_a_child_that_leaves_the_lens_with_its_relation_loses_its_parent(monkeypatch, kind):
    """Fields varied: the completeness of the cut, and a restart before any later update."""
    registry = _ha_devices(monkeypatch)
    child = "resource:circuit"
    record = _as_asset(readable(*GRID_FREQUENCY, number="50", exponent=0), "asset:child", resource=child)
    contained = {"parents": {child: ("resource:bank", "resource.battery", "asset:child")}, "functions": (child,)}
    client, coordinator, _, entities = setup([record], **contained)
    sensor, = shared(entities)
    bank = _device_id("resource:bank")
    assert registry.parent_of(child) == bank and sensor.device_info["via_device"][1] == bank

    client.graph = {"unplaced": (child,), "not_included": (("asset:parent", "source_unavailable"),)}
    refresh(coordinator)
    assert registry.parent_of(child) == bank and sensor.device_info["via_device"][1] == bank
    client.graph = {"unplaced": (child,)}
    refresh(coordinator)
    assert registry.parent_of(child) is None and "via_device" not in sensor.device_info
    registrations = registry.registrations
    refresh(coordinator)
    assert registry.registrations == registrations

    # A restart: the registry of the earlier run still names the parent.
    registry.rows[resource_device_identifier("entry-1", child)].via_device_id = bank
    _, _, _, entities = setup([record], unplaced=(child,))
    assert registry.parent_of(child) is None and "via_device" not in shared(entities)[0].device_info


def test_a_component_of_a_device_that_leaves_the_lens_does_not_keep_its_parent(monkeypatch):
    registry = _ha_devices(monkeypatch)
    row = ("storage", "1.1.0", "storage.temperature.cell", "storage.dimension.cell", "unit.kelvin")
    record = _as_asset(readable(*row, number="300", exponent=0), "asset:observer", resource="resource:cell")
    client, coordinator, _, entities = setup(
        [record], owners={"resource:cell": "resource:pack"},
        parents={"resource:pack": ("resource:bank", "resource.battery", "asset:observer")})
    sensor, = shared(entities)
    assert registry.parent_of("resource:pack") == _device_id("resource:bank")
    client.graph = {"unplaced": ("resource:cell", "resource:pack")}
    refresh(coordinator)
    assert sensor.device_info["identifiers"] == {resource_device_identifier("entry-1", "resource:pack")}
    assert "via_device" not in sensor.device_info and registry.parent_of("resource:pack") is None


def test_a_function_resource_takes_a_parent_that_arrives_or_changes_later(monkeypatch):
    registry = _ha_devices(monkeypatch)
    record = _as_asset(readable(*GRID_FREQUENCY, number="50", exponent=0), "asset:child", resource="resource:circuit")
    client, coordinator, _, entities = setup([record], functions=("resource:circuit",))
    sensor, = shared(entities)
    assert "via_device" not in sensor.device_info
    for parent in ("resource:bank", "resource:other-bank"):
        client.graph = {"functions": ("resource:circuit",),
                        "parents": {"resource:circuit": (parent, "resource.battery", "asset:child")}}
        refresh(coordinator)
        assert sensor.device_info["via_device"] == resource_device_identifier("entry-1", parent)
        assert registry.parent_of("resource:circuit") == _device_id(parent)
    assert shared(entities) == [sensor]


def _ha_entities(monkeypatch):
    """Record the moves that an added entity makes in the entity registry."""
    async def added(self):
        return None

    moves = []
    module = ModuleType("homeassistant.helpers.entity_registry")
    module.async_get = lambda hass: SimpleNamespace(
        async_update_entity=lambda entity_id, **changes: moves.append(changes["device_id"]))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(sys.modules["homeassistant.helpers"], "entity_registry", module, raising=False)
    monkeypatch.setattr(sensor_platform.CoordinatorEntity, "async_added_to_hass", added, raising=False)
    return moves


def _add(entity, device_id):
    """Add one entity as Home Assistant does, keeping its registry row current after a move."""
    row = SimpleNamespace(entity_id="sensor.synthetic", device_id=device_id)
    entity.hass, entity.registry_entry = None, row
    entity.async_on_remove = lambda remove: None
    entity.async_write_ha_state = lambda: None
    asyncio.run(entity.async_added_to_hass())
    return row


def test_an_added_component_sensor_follows_its_component_to_another_equipment(monkeypatch):
    moves = _ha_entities(monkeypatch)
    registry = _ha_devices(monkeypatch)
    row = ("storage", "1.1.0", "storage.temperature.cell", "storage.dimension.cell", "unit.kelvin")
    record = _as_asset(readable(*row, number="300", exponent=0), "asset:observer", resource="resource:cell")
    client, coordinator, _, entities = setup([record], owners={"resource:cell": "resource:pack-a"})
    sensor, = shared(entities)
    identity = sensor._attr_unique_id
    assert sensor.device_info["identifiers"] == {resource_device_identifier("entry-1", "resource:pack-a")}
    _add(sensor, _device_id("resource:pack-a"))
    client.graph = {"owners": {"resource:cell": "resource:pack-b"}}
    refresh(coordinator)
    assert sensor.device_info["identifiers"] == {resource_device_identifier("entry-1", "resource:pack-b")}
    assert moves == [_device_id("resource:pack-b")]
    assert _device_id("resource:pack-b") in {entry.id for entry in registry.rows.values()}
    assert sensor._attr_unique_id == identity and shared(entities) == [sensor]
    # Without a resolved owner the last known device stays.
    client.graph = {"owners": {"resource:cell": "resource:pack-b"}, "parents": {
        "resource:cell": ("resource:pack-a", "resource.battery_pack", "asset:observer")}}
    refresh(coordinator)
    assert sensor.device_info["identifiers"] == {resource_device_identifier("entry-1", "resource:pack-b")}
    assert moves == [_device_id("resource:pack-b")]


def test_an_added_consumer_entity_moves_when_the_graph_later_names_another_owner(monkeypatch):
    moves = _ha_entities(monkeypatch)
    _ha_devices(monkeypatch)
    key, data, _, row, resource = SHARED_WITH_CONSUMER["pv"]
    record = _as_asset(readable(*row), "asset:observer", resource=resource)
    client, coordinator, _, entities = setup([record], {key: _Consumer(data(Decimal(7)))})
    entity, = entities_of_elements(entities)
    _add(entity, _device_id("resource:inverter"))
    assert moves == [_device_id(resource)]
    entity.registry_entry.device_id = moves[-1]
    for owner in ("resource:inverter", "resource:other-inverter"):
        client.graph = {"owners": {resource: owner}}
        refresh(coordinator)
        assert entity.device_info["identifiers"] == {resource_device_identifier("entry-1", owner)}
        assert moves[-1] == _device_id(owner)
        entity.registry_entry.device_id = moves[-1]
        refresh(coordinator)
    assert len(moves) == 3


def _declared(element_id, **changes):
    """One catalog field declaration of a PV element on the inverter."""
    pack = {"id": "helianthus.pack.pv", "version": "1.0.0"}

    def reference(name):
        return {"pack": pack, "id": name, "version": "1.0.0"}

    zero = {"state": "declared", "inclusive": True, "value": {"coefficient": "0", "exponent10": 0}}
    declaration = {
        "definition": reference(element_id), "value_kind": "quantity",
        "unit": {"state": "declared", "ref": reference("unit.watt")},
        "minimum": zero, "maximum": {"state": "unbounded"}, "symbols": {"state": "not_applicable"}}
    declaration.update(changes)
    if "unit" in changes:
        declaration["unit"] = {"state": "declared", "ref": reference(changes["unit"])}
    return declaration


def _bounded(coefficient, *, inclusive=True):
    return {"state": "declared", "inclusive": inclusive, "value": {"coefficient": coefficient, "exponent10": 1}}


@pytest.mark.parametrize("changes", [
    {"maximum": _bounded("1")},
    {"minimum": _bounded("2")},
    {"minimum": {"state": "declared", "inclusive": False, "value": {"coefficient": "125", "exponent10": -1}}},
    {"maximum": {"state": "declared", "inclusive": False, "value": {"coefficient": "125", "exponent10": -1}}},
    {"unit": "unit.kelvin"},
], ids=["maximum", "minimum", "minimum exclusive", "maximum exclusive", "unit"])
def test_an_existing_sensor_validates_against_the_current_declaration(changes):
    element = "pv.limit.active_power"
    record = readable("pv", "1.0.0", element, "pv.dimension.inverter", "unit.watt")
    before = {"entries": [_catalog_entry(element)], "field_metadata": [_declared(element)]}
    client, coordinator, _, entities = setup([record], **before)
    sensor, = shared(entities)
    identity = sensor._attr_unique_id
    assert sensor.available and sensor.native_value == Decimal("12.5")
    after = {"entries": [_catalog_entry(element)], "field_metadata": [_declared(element, **changes)]}
    client.graph = after
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert not sensor.available and sensor.native_value is None
    fresh, = shared(setup([record], **after)[3])
    assert sensor.descriptor == fresh.descriptor
    assert _presented(sensor) == _presented(fresh)
    assert sensor._attr_unique_id == identity and shared(entities) == [sensor]
    client.graph = before
    refresh(coordinator)
    assert sensor.available and sensor.native_value == Decimal("12.5")


def _catalog_entry(element_id, **options):
    from test_ha_class_map import catalog_entry

    return catalog_entry(element_id, **options)


def _presented(entity):
    return tuple(getattr(entity, name) for name in (
        "_attr_native_unit_of_measurement", "_attr_device_class", "_attr_state_class"))


def test_an_existing_sensor_takes_the_current_presentation_and_vocabulary():
    frequency, status = "pv.ac.frequency", "pv.status.operating"
    records = [readable("pv", "1.0.0", frequency, "pv.dimension.inverter", "unit.hertz"),
               _as_asset(readable("pv", "1.0.0", status, "pv.dimension.inverter", ""), "asset:status")]
    client, coordinator, _, entities = setup(records)
    measured, symbol = shared(entities)
    assert measured._attr_state_class == "measurement" and symbol.native_value == "generating"
    operation = _catalog_entry("pv.operation.set_frequency", operation={
        "Argument": _catalog_entry(frequency)["Ref"], "Capability": _catalog_entry("pv.capability.frequency")["Ref"],
        "EffectRule": _catalog_entry("pv.effect.frequency")["Ref"], "Parameters": None, "Release": None})
    unused = {"state": "not_applicable"}
    vocabulary = {"state": "declared", "values": [{"namespace": status, "token": "idle"}]}
    client.graph = {
        "entries": [_catalog_entry(frequency), operation, _catalog_entry(status, value_kind="symbol")],
        "field_metadata": [_declared(frequency, unit="unit.hertz"), _declared(
            status, value_kind="symbol", minimum=unused, maximum=unused, symbols=vocabulary) | {"unit": unused}]}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert _presented(measured) == ("Hz", "frequency", None) and measured.native_value == Decimal("12.5")
    assert symbol.descriptor.symbols == ("idle",) and not symbol.available
    assert shared(entities) == [measured, symbol]


def test_a_followed_sensor_keeps_the_consumer_presentation_under_a_new_declaration():
    key, data, empty, row, resource = SHARED_WITH_CONSUMER["pv"]
    element = "pv.energy.generated"
    record = _as_asset(readable(*row, number="36", exponent=0), "asset:observer", resource=resource)
    consumer = _Consumer(empty)
    client, coordinator, _, entities = setup([record], {key: consumer})
    consumer.publish(data(Decimal(7)))
    entity, = entities_of_elements(entities)
    presented = _presented(entity)
    client.graph = {"entries": [_catalog_entry(element)], "field_metadata": [
        _declared(element, unit="unit.joule", maximum=_bounded("1"))]}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert not entity.available and entity.native_value is None
    assert _presented(entity) == presented


def test_a_consumer_entity_added_before_the_graph_attaches_sees_the_updated_graph(monkeypatch):
    """The graph attaches after platform setup, when the consumer entity is already in Home Assistant."""
    moves = _ha_entities(monkeypatch)
    _ha_devices(monkeypatch)
    key, data, _, row, resource = SHARED_WITH_CONSUMER["pv"]
    record = _as_asset(readable(*row), "asset:observer", resource=resource)
    graph_client = Client([record])

    async def attach():
        ha = _FakeHass()
        ha.async_create_task = asyncio.create_task
        entry = _FakeEntry("entry-1", {"device_coordinator": _FakeCoordinator([]),
                                       "status_coordinator": _FakeCoordinator({}),
                                       key: _Consumer(data(Decimal(7)))})
        entities = []
        await sensor_platform.async_setup_entry(ha, entry, entities.extend)
        entity, = entities_of_elements(entities)
        written = []
        entity.hass = None
        entity.registry_entry = SimpleNamespace(entity_id="sensor.synthetic", device_id="consumer device")
        entity.async_on_remove = lambda remove: None
        entity.async_write_ha_state = lambda: written.append(
            (entity.available, entity.device_info["identifiers"], moves[-1]))
        await entity.async_added_to_hass()
        coordinator = SemanticSnapshotCoordinator(ha, graph_client)
        await coordinator.async_request_refresh()
        entry.runtime_data.semantic_snapshot_coordinator = coordinator
        entry.runtime_data.semantic_snapshot_attached = True
        entry.runtime_data.semantic_snapshot_sensors_setup()
        written.clear()
        graph_client.graph = {"owners": {resource: "resource:inverter"}}
        await coordinator.async_request_refresh()
        return written

    written = asyncio.run(asyncio.wait_for(attach(), 5))
    inverter = resource_device_identifier("entry-1", "resource:inverter")
    assert written == [(True, {inverter}, inverter[1])]


def test_an_existing_sensor_takes_a_new_value_kind():
    element = "pv.limit.active_power"
    record = readable("pv", "1.0.0", element, "pv.dimension.inverter", "unit.watt")
    client, coordinator, _, entities = setup([record])
    sensor, = shared(entities)
    assert sensor.available
    unused = {"state": "not_applicable"}
    after = {"entries": [_catalog_entry(element, value_kind="boolean")], "field_metadata": [
        _declared(element, value_kind="boolean", minimum=unused, maximum=unused) | {"unit": unused}]}
    client.graph = after
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    fresh, = shared(setup([record], **after)[3])
    assert sensor.descriptor == fresh.descriptor and sensor.descriptor.kind == "boolean"
    assert not sensor.available and not fresh.available
    assert _presented(sensor) == _presented(fresh)


def test_the_declaration_of_the_home_reading_decides_across_pack_versions():
    """Fields varied: the pack version of the fact key, and the asset that observes it."""
    element = "pv.limit.active_power"
    later = {"id": "helianthus.pack.pv", "version": "1.1.0"}

    def at(version, asset_id):
        record = readable("pv", version, element, "pv.dimension.inverter", "unit.watt")
        return _as_asset(record, asset_id, resource="resource:pv")

    entry = _catalog_entry(element)
    entry["Ref"]["owner"]["pack"] = later
    declaration = _declared(element, maximum=_bounded("1"))
    declaration["definition"]["pack"] = later
    graph = {"entries": [_catalog_entry(element), entry], "field_metadata": [_declared(element), declaration]}
    client, coordinator, _, entities = setup([at("1.0.0", "asset:pv")])
    sensor, = shared(entities)
    client.graph = graph
    client.payload = {"semantic_snapshot": {"assets": [at("1.0.0", "asset:pv"), at("1.1.0", "asset:other")]}}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert sensor.descriptor.pack_version == "1.0.0" and sensor.available
    client.payload = {"semantic_snapshot": {"assets": [at("1.1.0", "asset:pv"), at("1.0.0", "asset:other")]}}
    refresh(coordinator)
    assert sensor.descriptor.pack_version == "1.1.0" and sensor.descriptor.maximum == "1E+1"
    assert not sensor.available and shared(entities) == [sensor]
