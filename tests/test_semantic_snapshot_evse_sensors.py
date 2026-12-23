"""The EVSE fixture through the real shared sensor setup."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path

import pytest

from semantic_graph_fixtures import equipment_of, recorded_reply
from test_semantic_snapshot_client import value
from test_semantic_snapshot_sensors import _legacy, readable, refresh, setup, shared
from custom_components.helianthus.semantic_snapshot import normalize_semantic_snapshot
from custom_components.helianthus.resource_identity import (
    resource_device_identifier, resource_entity_unique_id,
)
from custom_components.helianthus.semantic_snapshot_sensors import DESCRIPTORS


FIXTURE = Path(__file__).parent / "fixtures" / "gateway_semantic_snapshot_evse.json"
EVSE_PACK = "helianthus.pack.evse"
CONFIGURED = "evse.limit.configured_current"
ALLOCATED = "evse.limit.allocated_current"
PHASE_POWER = "evse.ac.active_power"
TOTAL_POWER = "evse.ac.total_active_power"


def recorded():
    """Return the EVSE asset from the active fixture."""
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    record, = payload["data"]["semantic_snapshot"]["assets"]
    return record


def _fact(record, fact_id):
    fact, = [f for f in record["snapshot"]["facts"] if f["key"]["fact_id"] == fact_id]
    return fact


def with_fact(record, fact_id, dimension_id, text, fact_value):
    """Publish one more pack fact on the recorded asset, admitted like its siblings."""
    record = deepcopy(record)
    template = _fact(record, CONFIGURED)
    key = {"pack_id": EVSE_PACK, "pack_version": "1.0.0", "fact_id": fact_id,
           "dimensions": [{"id": dimension_id, "value": value("text", text)}]}
    fact = deepcopy(template)
    fact["key"] = deepcopy(key)
    candidate = fact["candidates"][0]
    candidate.update(key=deepcopy(key), candidate_id="candidate:" + fact_id, value=fact_value)
    record["snapshot"]["facts"].append(fact)
    evaluated, = [deepcopy(e) for e in record["evaluation"]["facts"]
                  if e["candidate_id"] == template["candidates"][0]["candidate_id"]]
    evaluated["candidate_id"] = candidate["candidate_id"]
    record["evaluation"]["facts"].append(evaluated)
    disposition, = [d for d in record["projection"]["dispositions"]
                    if d["kind"] == "fact" and d["item_id"] == fact_id]
    disposition.update(outcome="exact", reason=None, loss=[], source_keys=[deepcopy(key)])
    return record


def symbol(namespace, token, known=True):
    return value("symbol", {"namespace": namespace, "token": token, "known": known})


def test_recorded_fixture_decodes_with_the_shared_decoder():
    record = recorded()
    decoded = normalize_semantic_snapshot({"semantic_snapshot": {"assets": [record]}},
                                          (record["asset_id"],))
    asset, = decoded["assets"]
    assert {f["key"]["fact_id"] for f in asset["snapshot"]["facts"]} == {CONFIGURED, ALLOCATED}
    for section in ("requested", "dispositions"):
        assert "evse.status.interlock" not in {
            item["item_id"] for item in asset["projection"][section]
        }


@pytest.mark.parametrize("pack,version,dimension_id", [
    ("storage", "1.1.0", "storage.dimension.interface"),
    ("evse", "1.0.0", "evse.dimension.connector"),
    ("infrastructure", "1.0.0", "infrastructure.dimension.circuit"),
])
def test_retired_interlock_facts_do_not_create_sensors(pack, version, dimension_id):
    fact_id = f"{pack}.status.interlock"
    record = readable(pack, version, fact_id, dimension_id, "unit.watt")
    _fact(record, fact_id)["candidates"][0]["value"] = symbol(fact_id, "active")
    _, _, _, entities = setup([record])

    assert not shared(entities)


def test_recorded_read_yields_the_two_limit_sensors_on_the_charging_equipment():
    record = recorded()
    asset_id = record["asset_id"]
    _, _, _, entities = setup([record])
    sensors = {e.descriptor.fact_id: e for e in shared(entities)}
    assert set(sensors) == {CONFIGURED, ALLOCATED}
    assert len(shared(entities)) == 2
    assert sensors[CONFIGURED]._key["dimensions"][0]["id"] == "evse.dimension.evse"
    assert sensors[ALLOCATED]._key["dimensions"][0]["id"] == "evse.dimension.connector"
    assert sensors[CONFIGURED].native_value == Decimal(16)
    assert sensors[ALLOCATED].native_value == Decimal(12)
    for fact_id, sensor in sensors.items():
        assert sensor.available
        dimensions = _fact(record, fact_id)["key"]["dimensions"]
        assert sensor._attr_unique_id == resource_entity_unique_id(
            "entry-1", dimensions[0]["value"]["text"], fact_id, dimensions)
        assert sensor._attr_native_unit_of_measurement == "A"
        assert sensor._attr_device_class == "current"
        assert sensor.device_info["identifiers"] == {
            resource_device_identifier("entry-1", equipment_of(asset_id))}
        assert not hasattr(sensor, "async_set_native_value")
    assert sensors[CONFIGURED]._attr_state_class == "measurement"
    assert sensors[ALLOCATED]._attr_state_class is None


def test_bound_evse_consumer_keeps_its_facts_and_adds_no_duplicate():
    record = with_fact(recorded(), "evse.status.charging", "evse.dimension.connector",
                       "connector-a", symbol("evse.status.charging", "charging"))
    asset_id = record["asset_id"]
    _, _, _, entities = setup([record])
    assert {e.descriptor.fact_id for e in shared(entities)} == {
        CONFIGURED, ALLOCATED, "evse.status.charging"}
    _, _, _, entities = setup([record], {"evse_m2m_coordinator": _legacy(asset_id)})
    sensor, = shared(entities)
    assert sensor.descriptor.fact_id == "evse.status.charging"
    assert sensor.available and sensor.native_value == "charging"
    assert sensor.device_info["identifiers"] == {
        resource_device_identifier("entry-1", equipment_of(asset_id))}
    _, _, _, entities = setup([record], {"evse_m2m_coordinator": _legacy("asset:other")})
    assert len(shared(entities)) == 3


STATUS_ROWS = [(d.fact_id, d.dimension_id, token)
               for d in DESCRIPTORS if d.pack_id == EVSE_PACK and not d.unit
               for token in d.symbols]


def test_every_evse_status_field_has_its_pack_symbols():
    assert {d.fact_id: d.symbols for d in DESCRIPTORS
            if d.pack_id == EVSE_PACK and not d.unit} == {
        "evse.status.connection": ("connected", "disconnected"),
        "evse.status.charging": ("charging", "complete", "idle"),
        "evse.status.readiness": ("not_ready", "ready"),
        "evse.status.fault": ("clear", "present")}


def test_evse_energy_counters_are_totals_never_increasing():
    energy = {d.fact_id: (d.unit, d.display_unit, d.state_class) for d in DESCRIPTORS
              if d.pack_id == EVSE_PACK and d.fact_id.startswith("evse.energy.")}
    assert energy == {
        "evse.energy.session": ("unit.joule", "kWh", "total"),
        "evse.energy.lifetime": ("unit.joule", "kWh", "total"),
    }


@pytest.mark.parametrize("fact_id,dimension_id,token", STATUS_ROWS,
                         ids=[f"{row[0]}={row[2]}" for row in STATUS_ROWS])
def test_status_tokens_map_and_unknown_or_foreign_symbols_withhold(fact_id, dimension_id, token):
    record = with_fact(recorded(), fact_id, dimension_id, "scope-a", symbol(fact_id, token))
    client, coordinator, _, entities = setup([record])
    sensor, = [e for e in shared(entities) if e.descriptor.fact_id == fact_id]
    assert sensor.available and sensor.native_value == token
    for invalid in (symbol(fact_id, "unknown"), symbol("evse.status.other", token),
                    symbol(fact_id, token, known=False)):
        changed = deepcopy(record)
        _fact(changed, fact_id)["candidates"][0]["value"] = invalid
        client.payload = {"semantic_snapshot": {"assets": [changed]}}
        refresh(coordinator)
        assert coordinator.last_update_success, coordinator.last_exception
        assert not sensor.available and sensor.native_value is None
        client.payload = {"semantic_snapshot": {"assets": [record]}}
        refresh(coordinator)
        assert sensor.available and sensor.native_value == token


@pytest.mark.parametrize("fact_id", [CONFIGURED, ALLOCATED])
@pytest.mark.parametrize("freshness,availability", [("stale", "available"), ("fresh", "unavailable")])
def test_withheld_evaluation_is_unavailable_never_zero(fact_id, freshness, availability):
    record = recorded()
    client, coordinator, _, entities = setup([record])
    sensors = {e.descriptor.fact_id: e for e in shared(entities)}
    candidate_id = _fact(record, fact_id)["candidates"][0]["candidate_id"]
    changed = deepcopy(record)
    evaluated, = [e for e in changed["evaluation"]["facts"] if e["candidate_id"] == candidate_id]
    evaluated.update(freshness=freshness, effective_availability=availability)
    client.payload = {"semantic_snapshot": {"assets": [changed]}}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert not sensors[fact_id].available and sensors[fact_id].native_value is None
    other, = [s for f, s in sensors.items() if f != fact_id]
    assert other.available and other.native_value is not None


def watts(coefficient, exponent=0):
    return value("quantity", {"unit": "unit.watt",
                              "number": {"coefficient": coefficient, "exponent10": exponent}})


def with_total_power(record, fact_value):
    """Publish the total power of the charger, which the recorded projection does not request."""
    record = deepcopy(record)
    projection = record["projection"]
    projection["requested"].append({"item_id": TOTAL_POWER, "kind": "fact"})
    projection["dispositions"].append({"item_id": TOTAL_POWER, "kind": "fact"})
    for section in ("requested", "dispositions"):
        projection[section].sort(key=lambda item: (item["kind"], item["item_id"]))
    return with_fact(record, TOTAL_POWER, "evse.dimension.evse", "evse-a", fact_value)


def served_catalog():
    recorded_catalog = json.loads(recorded_reply("semantic_element_catalog"))
    return {"entries": recorded_catalog["entries"], "field_metadata": recorded_catalog["field_metadata"]}


@pytest.mark.parametrize("graph", [served_catalog, dict], ids=["served catalog", "static declaration"])
def test_total_power_is_one_enabled_power_sensor_on_the_charger_device(graph):
    record = with_total_power(recorded(), watts("74", 2))
    client, coordinator, _, entities = setup([record], **graph())
    sensor, = [e for e in shared(entities) if e.descriptor.fact_id == TOTAL_POWER]
    assert sensor.available and sensor.native_value == Decimal(7400)
    assert (sensor._attr_native_unit_of_measurement, sensor._attr_device_class, sensor._attr_state_class) == (
        "W", "power", "measurement")
    assert sensor._attr_entity_registry_visible_default is True
    assert getattr(sensor, "_attr_entity_registry_enabled_default", True) is True
    assert sensor.device_info["identifiers"] == {
        resource_device_identifier("entry-1", equipment_of(record["asset_id"]))}
    assert sensor._attr_unique_id == resource_entity_unique_id(
        "entry-1", "evse-a", TOTAL_POWER, _fact(record, TOTAL_POWER)["key"]["dimensions"])
    # The element is signed and the pack declares no bounds.
    for coefficient, exponent in (("-125", -1), ("3", 8)):
        client.payload = {"semantic_snapshot": {"assets": [
            with_total_power(recorded(), watts(coefficient, exponent))]}}
        refresh(coordinator)
        assert sensor.native_value == Decimal(coefficient).scaleb(exponent)


@pytest.mark.parametrize("later", [
    lambda: with_total_power(recorded(), None),
    recorded,
], ids=["a fact without a value", "no fact"])
def test_total_power_without_a_value_shows_no_value_and_not_zero(later):
    record = with_total_power(recorded(), watts("74", 2))
    client, coordinator, _, entities = setup([record], **served_catalog())
    sensor, = [e for e in shared(entities) if e.descriptor.fact_id == TOTAL_POWER]
    client.payload = {"semantic_snapshot": {"assets": [later()]}}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert not sensor.available and sensor.native_value is None
    client.payload = {"semantic_snapshot": {"assets": [record]}}
    refresh(coordinator)
    assert sensor.available and sensor.native_value == Decimal(7400)


def test_phase_power_keeps_its_own_sensor_beside_the_total():
    phase_only = with_fact(recorded(), PHASE_POWER, "evse.dimension.phase", "phase-a", watts("23", 2))
    before, = [e for e in shared(setup([phase_only], **served_catalog())[3])
               if e.descriptor.fact_id == PHASE_POWER]
    both = with_total_power(phase_only, watts("74", 2))
    sensors = {e.descriptor.fact_id: e for e in shared(setup([both], **served_catalog())[3])}
    assert set(sensors) == {CONFIGURED, ALLOCATED, PHASE_POWER, TOTAL_POWER}
    after = sensors[PHASE_POWER]
    assert after.native_value == before.native_value == Decimal(2300)
    assert after.descriptor == before.descriptor
    assert after._attr_unique_id == before._attr_unique_id != sensors[TOTAL_POWER]._attr_unique_id
    assert after.device_info == before.device_info
