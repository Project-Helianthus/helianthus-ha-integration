"""Discover synthetic storage measurements through the graph and sensor platform."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from decimal import Decimal
import json

import pytest

from custom_components.helianthus.graph_read import LENS_QUERY, PAGE_SIZE, RESOURCE_QUERY
from custom_components.helianthus.graphql import GraphQLResponseError
from custom_components.helianthus.resource_identity import resource_device_identifier, resource_entity_unique_id
from custom_components.helianthus.semantic_snapshot import SEMANTIC_SNAPSHOT_QUERY
from custom_components.helianthus.semantic_snapshot_coordinator import SemanticSnapshotCoordinator
from semantic_graph_fixtures import ALL_LENSES, FACT_LENS, Graph, _lens_facts, _resource, digest, recorded_reply
from test_semantic_snapshot_sensors import (
    _FakeCoordinator, _FakeEntry, _FakeHass, readable, refresh, sensor_platform, shared,
)

ELECTRICAL = "lens.electrical"
SOC = "storage.state.soc"
CYCLES = "storage.state.cycle_count"
PACK_KIND = "resource.battery_pack"
PACK_DIMENSION = "storage.dimension.pack"
ENTRY = "entry-1"
CATALOG = json.loads(recorded_reply("semantic_element_catalog"))


def pack_record(asset_id, resource_id, element, coefficient):
    unit = "unit.ratio" if element == SOC else "unit.one"
    number = coefficient.rstrip("0")
    exponent = (-2 if element == SOC else -1) + len(coefficient) - len(number)
    record = readable("storage", "1.1.0", element, PACK_DIMENSION, unit, number=number, exponent=exponent)
    instance = asset_id.removeprefix("asset:")
    snapshot = record["snapshot"]
    record["asset_id"] = snapshot["asset_id"] = asset_id
    for section in ("snapshot", "evaluation", "projection"):
        record[section]["snapshot_id"] = digest(f"{asset_id} {coefficient}")
    fact, = snapshot["facts"]
    fact["asset_id"] = asset_id
    fact["key"]["dimensions"][0]["value"]["text"] = resource_id
    candidate, = fact["candidates"]
    candidate["key"] = deepcopy(fact["key"])
    candidate["freshness_policy"]["retain_for_ns"] = "300000000000"
    route = {"binding_id": f"binding:{instance}", "source_id": f"source:{instance}",
             "source_epoch_id": f"epoch:{instance}"}
    candidate.update(binding_id=route["binding_id"], source_epoch_id=route["source_epoch_id"])
    candidate["origin"].update(route)
    snapshot["bindings"][0].update(route, asset_id=asset_id)
    snapshot["sources"][0].update(source_id=route["source_id"], source_epoch_id=route["source_epoch_id"])
    snapshot["identity_links"][0].update(asset_id=asset_id, binding_id=route["binding_id"])
    record["projection"]["dispositions"][0]["source_keys"] = [deepcopy(fact["key"])]
    return record


class PackGraph(Graph):
    """Keep resource listing and rooted reachability independent of direct reads."""

    def __init__(self, records, *, electrical=(), flow=(), parents=None, not_included=(), extra=()):
        self.electrical, self.flow, self.extra = electrical, flow, extra
        super().__init__(
            records, not_included=not_included, parents=parents,
            lenses=(*ALL_LENSES, {**ALL_LENSES[-1], "ID": ELECTRICAL, "MaxDepth": 8}),
            entries=[row for row in CATALOG["entries"] if row["Ref"]["id"] in (SOC, CYCLES)],
            field_metadata=[row for row in CATALOG["field_metadata"] if row["definition"]["id"] in (SOC, CYCLES)],
        )

    @property
    def cut(self):
        cut = super().cut
        return {**cut, "cut_id": digest(json.dumps(cut["members"]))}

    def resources(self):
        reply = super().resources()
        for item in reply["resources"]:
            item["planes"] = ["energy"]
        reply["resources"].extend(self.extra)
        return reply

    def energy_lens(self, lens, entry, reached):
        listed = {row["resource_id"]: row for row in self.resources()["resources"]}
        resources = [{"asset_id": listed[r]["asset_id"], "planes": ["energy"], "depth": 0,
                      "resource": _resource(r, listed[r]["kind"], "equipment")} for r in reached]
        facts = [fact for record in self.records for fact in _lens_facts(record, listed)
                 if fact["subject"] in reached]
        return {"contract": "helianthus.semantic.lens-result/v1", "lens": lens, "catalog": self.catalog,
                "cut": self.cut, "entry": entry, "resources": resources, "relations": [], "facts": facts}


class Gateway:
    def __init__(self, graph):
        self.graph = graph
        self.direct = []
        self.modify_direct = {}
        self.details = []
        self.pending = []

    async def execute(self, query, variables=None):
        if query == RESOURCE_QUERY and self.pending:
            self.graph, self.detail_records = self.pending.pop(0)
        if query == SEMANTIC_SNAPSHOT_QUERY:
            self.details.append(variables["asset_ids"])
            records = getattr(self, "detail_records", self.graph.records)
            return {"semantic_snapshot": {"assets": [
                row for row in records if row["asset_id"] in variables["asset_ids"]]}}
        if query != LENS_QUERY or variables["lens"] not in (ELECTRICAL, FACT_LENS):
            return self.graph.answer(query, variables)
        lens, entry = variables["lens"], variables["entry"]
        if entry["kind"] == "resource":
            self.direct.append(variables)
            resource = entry["resource"]
            reply = self.graph.energy_lens(lens, entry, (resource,))
            if resource in self.modify_direct:
                self.modify_direct[resource](reply)
        else:
            reached = self.graph.electrical if lens == ELECTRICAL else self.graph.flow
            reply = self.graph.energy_lens(lens, entry, reached)
        return {"semantic_lens": json.dumps(reply)}


def install(gateway):
    async def exercise():
        hass = _FakeHass()
        hass.async_create_task = asyncio.create_task
        coordinator = SemanticSnapshotCoordinator(hass, gateway)
        await coordinator.async_request_refresh()
        assert coordinator.last_update_success, coordinator.last_exception
        entry = _FakeEntry(ENTRY, {"device_coordinator": _FakeCoordinator([]),
                                   "status_coordinator": _FakeCoordinator({}),
                                   "semantic_snapshot_coordinator": coordinator})
        entities = []
        await sensor_platform.async_setup_entry(hass, entry, entities.extend)
        return coordinator, entities

    return asyncio.run(asyncio.wait_for(exercise(), 5))


@pytest.fixture(params=[
    ("bms", SOC, ("80", "41"), ("80", "41"), "unit.ratio", "%"),
    ("pcs", SOC, ("75", "41"), ("75", "41"), "unit.ratio", "%"),
    ("link", CYCLES, ("25", "28"), ("2.5", "2.8"), "unit.one", None),
], ids=["bms", "pcs", "link"])
def profile(request):
    family, element, coefficients, display, wire_unit, display_unit = request.param
    resources = (f"resource:{family}-pack-a", f"resource:{family}-pack-b")
    assets = (f"asset:{family}-source-a", f"asset:{family}-source-b")
    records = [pack_record(a, r, element, c) for a, r, c in zip(assets, resources, coefficients)]
    return resources, records, element, tuple(map(Decimal, display)), wire_unit, display_unit


def request_for(graph, resource):
    return {"lens": ELECTRICAL, "entry": {"kind": "resource", "resource": resource},
            "direction": "both", "depth": 0, "cut_id": graph.cut["cut_id"], "page_size": PAGE_SIZE}


def test_standalone_packs_are_admitted_from_the_listing_cut(profile):
    resources, records, element, display, wire_unit, display_unit = profile
    graph = PackGraph(records)
    gateway = Gateway(graph)
    coordinator, entities = install(gateway)

    # The rooted electrical and energy-flow reads carry neither pack.
    assert not coordinator.data.lenses[ELECTRICAL].facts
    assert not coordinator.data.lenses[FACT_LENS].facts
    sensors = shared(entities)
    assert len(sensors) == 2
    assert gateway.direct == [request_for(graph, r) for r in resources]
    for sensor, resource, record, expected in zip(sensors, resources, records, display):
        key = record["snapshot"]["facts"][0]["key"]
        assert sensor.available and sensor.native_value == expected
        assert (sensor.descriptor.unit, sensor._attr_native_unit_of_measurement) == (wire_unit, display_unit)
        assert sensor._attr_unique_id == resource_entity_unique_id(ENTRY, resource, element, key["dimensions"])
        assert sensor.device_info["identifiers"] == {resource_device_identifier(ENTRY, resource)}
        assert sensor.device_info.get("via_device") is None
        _, fact = sensor._observed()
        candidate, = fact["candidates"]
        wire = candidate["value"]["quantity"]
        assert wire["unit"] == wire_unit
        assert wire["number"] == (expected / 100 if wire_unit == "unit.ratio" else expected)
        quality = candidate["quality"]
        assert (quality["qualification"], quality["promotion"], quality["validity"],
                quality["availability"], quality["freshness"]) == (
                    "qualified", "promoted", "good", "available", "fresh")

    # Withdrawing only one source makes only its sensor unavailable, with the
    # same IDs and devices when it comes back.
    gateway.graph = PackGraph(records[1:], not_included=((records[0]["asset_id"], "source_unavailable"),))
    refresh(coordinator)
    assert [(s.available, s.native_value) for s in sensors] == [(False, None), (True, display[1])]
    assert sensors[0].extra_state_attributes == {"unavailable_reason": "source_unavailable"}
    assert gateway.direct[-1:] == [request_for(gateway.graph, resources[1])]
    gateway.graph = graph
    refresh(coordinator)
    assert shared(entities) == sensors
    assert [s.native_value for s in sensors] == list(display)


@pytest.mark.parametrize("root", [ELECTRICAL, FACT_LENS])
def test_reached_packs_keep_their_parent_and_avoid_extra_reads(root):
    connected, standalone = "resource:connected", "resource:standalone"
    owner = "asset:connected"
    records = [pack_record(owner, connected, SOC, "80"),
               pack_record("asset:standalone", standalone, SOC, "41")]
    parent = "resource:bank"
    unrelated = (
        {"resource_id": "resource:other", "kind": "resource.meter", "asset_id": owner, "planes": ["energy"]},
        {"resource_id": "resource:physical", "kind": PACK_KIND, "asset_id": owner, "planes": ["physical"]},
    )
    graph_options = {"electrical" if root == ELECTRICAL else "flow": (connected,)}
    graph = PackGraph(records, parents={connected: (parent, "resource.battery", owner)},
                      extra=unrelated, **graph_options)
    gateway = Gateway(graph)
    coordinator, entities = install(gateway)
    assert gateway.direct == [request_for(graph, standalone)]
    sensors = shared(entities)
    assert [s.native_value for s in sensors] == [80, 41]
    assert sensors[0].device_info["via_device"] == resource_device_identifier(ENTRY, parent)
    assert sensors[1].device_info.get("via_device") is None
    assert [s._attr_unique_id for s in sensors] == [
        resource_entity_unique_id(ENTRY, resource, SOC, record["snapshot"]["facts"][0]["key"]["dimensions"])
        for resource, record in zip((connected, standalone), records)]

    # The same element can later be carried by both rooted lenses.
    gateway.graph = PackGraph(records, electrical=(connected, standalone), flow=(standalone,))
    gateway.direct.clear()
    refresh(coordinator)
    assert gateway.direct == []
    assert shared(entities) == sensors
    assert [s.native_value for s in sensors] == [80, 41]


def _refuse(_reply):
    raise GraphQLResponseError([{"message": "synthetic cut unavailable"}])


@pytest.mark.parametrize("modify", [
    _refuse,
    lambda reply: reply["cut"].update(cut_id=digest("different cut")),
    lambda reply: reply.update(catalog=digest("different catalog")),
    lambda reply: reply["entry"].update(resource="resource:unrequested"),
    lambda reply: reply.update(lens=FACT_LENS),
    lambda reply: reply["resources"][0].update(depth=1),
    lambda reply: reply["resources"][0].update(asset_id="asset:right"),
    lambda reply: reply["resources"][0]["resource"].update(kind="resource.meter"),
    lambda reply: reply["resources"].append(deepcopy(reply["resources"][0])),
    lambda reply: reply["resources"][0]["resource"].update(state="retired"),
    lambda reply: reply.update(resources=[], facts=[]),
    lambda reply: reply["facts"].append(deepcopy(reply["facts"][0])),
    lambda reply: reply["facts"][0]["evaluation"][0].update(freshness="stale"),
], ids=["refused", "other-cut", "other-catalog", "other-entry", "other-lens", "depth", "other-home-asset",
        "other-kind", "duplicate-resource", "retired", "empty", "duplicate-fact", "stale-lens-fact"])
def test_unusable_direct_read_withholds_only_its_pack(modify):
    left, right = "resource:left", "resource:right"
    graph = PackGraph([pack_record("asset:left", left, SOC, "80"), pack_record("asset:right", right, SOC, "41")])
    gateway = Gateway(graph)
    coordinator, entities = install(gateway)
    sensors = shared(entities)
    assert [s.native_value for s in sensors] == [80, 41]

    gateway.modify_direct[left] = modify
    refresh(coordinator)
    assert coordinator.last_update_success
    assert shared(entities) == sensors
    assert [(s.available, s.native_value) for s in sensors] == [(False, None), (True, 41)]


def test_fresh_lens_fact_does_not_override_source_admission():
    left = pack_record("asset:left", "resource:left", SOC, "80")
    right = pack_record("asset:right", "resource:right", SOC, "41")
    left["snapshot"]["sources"][0]["state"] = "retired"
    _, entities = install(Gateway(PackGraph([left, right])))
    assert [(s.available, s.native_value) for s in shared(entities)] == [(False, None), (True, 41)]


def test_advancing_pack_keeps_its_last_cut_while_a_settled_pack_refreshes():
    def left(number):
        return pack_record("asset:left", "resource:left", SOC, number)

    def right(number):
        return pack_record("asset:right", "resource:right", SOC, number)

    gateway = Gateway(PackGraph([left("80"), right("41")]))
    coordinator, entities = install(gateway)
    sensors = shared(entities)
    first = PackGraph([left("80"), right("42")])
    second = PackGraph([left("81"), right("42")])
    gateway.pending = [(first, [left("81"), right("42")]), (second, [left("82"), right("42")])]
    gateway.direct.clear()
    gateway.details.clear()
    refresh(coordinator)
    assert gateway.direct == [request_for(first, "resource:left"), request_for(first, "resource:right"),
                              request_for(second, "resource:left")]
    assert gateway.details == [["asset:left", "asset:right"], ["asset:left"]]
    assert coordinator.data.kept == {"asset:left"}
    assert shared(entities) == sensors
    assert [s.native_value for s in sensors] == [80, 42]
