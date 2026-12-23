"""Maintenance and overrun facts are diagnostic entities; relay relations are in the download."""

from __future__ import annotations

import asyncio
import json

import pytest

from test_thermal_lens_entities import (
    DHW_OVERRUN, MAINTENANCE, Installation, component, installation,
    isolated_home_assistant,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("isolated_home_assistant")
SYSTEM = "resource:heating-system"
OVERRUNS = ["hvac_system_off", "one_day_at_home", "one_day_away", "one_time_ventilation", "party", "valve_kick"]


def shared(installed: Installation, element: str) -> list:
    return [entity for entity in installed.entities.values()
            if getattr(getattr(entity, "descriptor", None), "fact_id", None) == element]


def fact(element: str, symbol: str) -> dict:
    return {"element": element, "dimension": "thermal.dimension.system", "resource": SYSTEM, "symbol": symbol}


@pytest.mark.parametrize("overrun", OVERRUNS)
def test_an_overrun_fact_without_an_entity_becomes_one_diagnostic_entity(overrun):
    element = "thermal.overrun." + overrun
    plan = installation()
    plan["facts"] = [row for row in plan["facts"] if not row["element"].startswith("thermal.overrun.")]
    plan["facts"].append(fact(element, "active"))
    installed = Installation(plan).set_up()
    [entity] = shared(installed, element)
    assert entity.native_value == "active" and entity.available
    assert entity._attr_entity_category == "diagnostic"
    assert entity._attr_unique_id.startswith("entry-1|resource%3Aheating-system|" + element)
    # It belongs to the device of the joined system resource.
    assert installed.device_of("sensor." + entity._attr_unique_id) is installed.device_of(MAINTENANCE)

    installed.gateway.record["snapshot"]["facts"][-1]["candidates"][0]["quality"]["availability"] = "unavailable"
    installed.refresh()
    assert entity.native_value is None and not entity.available


@pytest.mark.parametrize("symbol, shown", [("due", True), ("clear", False)])
def test_the_maintenance_fact_is_shown_by_the_existing_diagnostic_entity(symbol, shown):
    plan = installation()
    next(row for row in plan["facts"] if row["element"] == "thermal.status.maintenance")["symbol"] = symbol
    installed = Installation(plan).set_up()
    entity = installed.entity(MAINTENANCE)
    assert entity.is_on is shown and entity._attr_entity_category == "diagnostic"
    assert shared(installed, "thermal.status.maintenance") == []


@pytest.mark.parametrize("symbol, shown", [("active", True), ("running", True), ("inactive", False), ("finished", False)])
def test_the_hot_water_overrun_fact_is_shown_by_the_existing_entity(symbol, shown):
    plan = installation()
    next(row for row in plan["facts"] if row["element"] == "thermal.overrun.one_time_dhw")["symbol"] = symbol
    installed = Installation(plan).set_up()
    assert installed.entity(DHW_OVERRUN).is_on is shown
    assert shared(installed, "thermal.overrun.one_time_dhw") == []


def test_maintenance_without_an_existing_entity_becomes_a_diagnostic_entity():
    installed = Installation(installation(), regulator=None).set_up()
    assert MAINTENANCE not in installed.entities
    [entity] = shared(installed, "thermal.status.maintenance")
    assert entity.native_value == "due" and entity._attr_entity_category == "diagnostic"


def test_other_facts_get_no_diagnostic_category():
    present = component("equipment_diagnostics").present_diagnostic
    entity = type("Entity", (), {})()
    present(entity, "thermal.measurement.air_temperature")
    assert vars(entity) == {}


def download(installed: Installation) -> dict:
    installed.entry.data = {}
    return asyncio.run(asyncio.wait_for(
        component("diagnostics")._semantic_graph(installed.runtime), 5))


def test_the_download_lists_relay_relations_only_when_the_reply_contains_them():
    assert "relays" not in download(Installation(installation()).set_up())
    plan = installation()
    plan["relations"].append({"id": "relation.relays", "core_type": "relays",
                              "from": "resource:heating-controller", "to": "resource:heating-generator"})
    installed = Installation(plan).set_up()
    reply = download(installed)
    assert reply["relays"] == [{"from": "resource:heating-controller", "to": "resource:heating-generator",
                                "state": "qualified"}]
    json.dumps(reply)
    assert not [key for key in installed.entities if "relay" in key]
