"""Only a fresh, available and unopposed reading of the served cut is shown."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

import pytest

from custom_components.helianthus.graph_read import LENS_QUERY
from semantic_graph_fixtures import FACT_LENS, LENS
from test_semantic_snapshot_sensors import _as_asset, readable, refresh, setup, shared

METER = ("infrastructure", "1.0.0", "infrastructure.energy.import", "infrastructure.dimension.meter", "unit.joule")


def record(asset_id="asset:meter", number="45", resource=None):
    return _as_asset(readable(*METER, number=number, exponent=6), asset_id, resource=resource)


def _conflict(row):
    fact = row["snapshot"]["facts"][0]
    fact["conflicts"] = [{"conflict_id": "conflict:synthetic", "kind": "value", "state": "open",
                          "candidates": [fact["candidates"][0]["candidate_id"]], "evidence": []}]


def _evaluated(**changes):
    return lambda row: row["evaluation"]["facts"][0].update(changes)


@pytest.mark.parametrize("withhold", [
    _evaluated(freshness="stale"), _evaluated(freshness="expired"), _evaluated(freshness="unknown"),
    _evaluated(effective_availability="unavailable"), _evaluated(effective_availability="withdrawn"),
    _conflict,
], ids=["stale", "expired", "freshness-unknown", "unavailable", "withdrawn", "conflict"])
def test_a_withheld_reading_is_unavailable_and_recovers_on_the_same_entity(withhold):
    first, other = record(), record("asset:meter-2")
    client, coordinator, _, entities = setup([first, other])
    sensor, sibling = shared(entities)
    assert sensor.native_value == Decimal("12.5")
    changed = deepcopy(first)
    withhold(changed)
    client.payload = {"semantic_snapshot": {"assets": [changed, other]}}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert not sensor.available and sensor.native_value is None
    assert sibling.available
    client.payload = {"semantic_snapshot": {"assets": [first, other]}}
    refresh(coordinator)
    assert shared(entities) == [sensor, sibling] and sensor.native_value == Decimal("12.5")


def test_the_projection_target_of_the_reply_does_not_decide_admission():
    """The kernel evaluation admits a reading; a projection target cannot withhold it."""
    row = record()
    row["projection"]["manifest"].update(target_id="target:other", target_version="9")
    sensor, = shared(setup([row])[3])
    assert sensor.available and sensor.native_value == Decimal("12.5")


def test_only_the_home_asset_of_a_resource_supplies_its_value():
    home, observer = record(), record("asset:observer", number="9", resource="resource:meter")
    client, coordinator, _, entities = setup([home, observer])
    sensor, = shared(entities)
    assert sensor.native_value == Decimal("12.5")
    changed = deepcopy(home)
    _evaluated(freshness="stale")(changed)
    client.payload = {"semantic_snapshot": {"assets": [changed, observer]}}
    refresh(coordinator)
    assert not sensor.available and sensor.native_value is None


@pytest.mark.parametrize("loss", ["left out of the cut", "snapshot unavailable", "fact missing"])
def test_another_observer_never_replaces_a_lost_home_reading(loss):
    """The observer reports the same element throughout; only the home asset changes."""
    home, observer = record(), record("asset:observer", number="9", resource="resource:meter")
    client, coordinator, _, entities = setup([home, observer])
    sensor, = shared(entities)
    assert sensor.native_value == Decimal("12.5")
    records, reason = [observer], {"unavailable_reason": "source_unavailable"}
    if loss == "left out of the cut":
        client.graph = {"not_included": (("asset:meter", "source_unavailable"),)}
    elif loss == "snapshot unavailable":
        reason = {"unavailable_reason": "semantic.read.reason.asset_unknown"}
        records.insert(0, {"asset_id": "asset:meter", "snapshot": None, "evaluation": None, "projection": None,
                           "selections": [], **reason})
    else:
        reason, empty = {}, deepcopy(home)
        empty["snapshot"]["facts"] = empty["evaluation"]["facts"] = []
        empty["projection"]["manifest"]["pack_versions"] = []
        empty["projection"]["dispositions"] = empty["projection"]["requested"] = []
        records.insert(0, empty)
    client.payload = {"semantic_snapshot": {"assets": records}}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert not sensor.available and sensor.native_value is None
    assert sensor.extra_state_attributes == reason
    client.payload, client.graph = {"semantic_snapshot": {"assets": [home, observer]}}, {}
    refresh(coordinator)
    assert shared(entities) == [sensor] and sensor.native_value == Decimal("12.5")


def _lens_evaluation(**changes):
    def change(facts):
        for fact in facts:
            if fact["asset_id"] == "asset:meter":
                fact["evaluation"][0].update(changes)
        return facts
    return change


def _lens_conflict(facts):
    for fact in facts:
        if fact["asset_id"] == "asset:meter":
            fact["conflicts"] = [{"conflict_id": "conflict:synthetic", "kind": "value", "state": "open",
                                  "candidates": [fact["candidates"][0]["candidate_id"]], "evidence": []}]
    return facts


@pytest.mark.parametrize("lens_facts", [
    lambda facts: [fact for fact in facts if fact["asset_id"] != "asset:meter"],
    _lens_evaluation(freshness="stale"), _lens_evaluation(effective_availability="unavailable"), _lens_conflict,
], ids=["not carried", "stale", "unavailable", "conflict"])
def test_a_fresh_detail_value_that_no_lens_admits_is_never_shown(lens_facts):
    """Only the lens changes; the detail read of both assets stays fresh and available.

    A fact that a lens carries has its entity from the start, unavailable.
    """
    records = [record(), record("asset:meter-2")]
    client, coordinator, _, entities = setup(records, lens_facts=lens_facts)
    first = {entity._asset_id: entity for entity in shared(entities)}
    sibling = first.pop("asset:meter-2")
    assert sibling.available
    carried = any(fact["asset_id"] == "asset:meter" for fact in lens_facts(
        [{"asset_id": "asset:meter", "evaluation": [{}], "candidates": [{"candidate_id": "candidate:any"}]}]))
    assert list(first) == (["asset:meter"] if carried else [])
    assert not any(entity.available for entity in first.values())
    client.graph = {}
    refresh(coordinator)
    sensor, = [entity for entity in shared(entities) if entity is not sibling]
    assert not first or first["asset:meter"] is sensor
    assert sensor.available and sensor.native_value == Decimal("12.5")
    client.graph = {"lens_facts": lens_facts}
    refresh(coordinator)
    assert coordinator.last_update_success, coordinator.last_exception
    assert not sensor.available and sensor.native_value is None
    assert sibling.available


def test_every_declared_lens_is_read_at_the_cut_of_the_listing():
    client, coordinator, _, _ = setup([record()])
    reads = [variables for query, variables in client.calls if query == LENS_QUERY]
    assert [(read["lens"], read["depth"]) for read in reads] == [(LENS, 8), (FACT_LENS, 32)]
    assert {read["cut_id"] for read in reads} == {coordinator.data.listing.cut_id}
