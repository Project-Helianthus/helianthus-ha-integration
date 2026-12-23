"""Zone temperature, hot-water mode and boiler flow maximum are sent as one semantic operation."""

from __future__ import annotations

import asyncio
from copy import deepcopy

import pytest

from test_thermal_lens_entities import (
    CLIMATE, DHW_MAXIMUM, HEATING_MAXIMUM, WATER, Installation, component, installation,
    isolated_home_assistant,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("isolated_home_assistant")
KELVIN = "unit.kelvin"
FLOW_MAXIMUM = "thermal.limit.heat_generator_heating_flow_temperature_maximum"


def quantity(coefficient: str, exponent: int) -> dict:
    return {"kind": "quantity", "quantity": {"unit": KELVIN, "number": {
        "coefficient": coefficient, "exponent10": exponent}}}


# Setting: entity, call, capability row of the fixture, operation, argument, value, driver method.
SETTINGS = {
    "zone_temperature": (CLIMATE, lambda e: e.async_set_temperature(temperature=21.5), 0,
                         "thermal.operation.set_temperature", "thermal.setpoint.temperature_setpoint",
                         quantity("29465", -2), "set_ext_register"),
    "dhw_mode": (WATER, lambda e: e.async_set_operation_mode("off"), 1, "thermal.operation.set_dhw_mode",
                 "thermal.mode.dhw", {"kind": "symbol", "symbol": {
                     "namespace": "thermal.mode.dhw", "token": "off", "known": True}}, "set_ext_register"),
    "heating_flow_maximum": (HEATING_MAXIMUM, lambda e: e.async_set_native_value(65.0), 2,
                             "thermal.operation.set_heat_generator_heating_flow_temperature_maximum", FLOW_MAXIMUM,
                             quantity("33815", -2), "set_boiler_config"),
}
ALL = pytest.mark.parametrize("setting", SETTINGS)
DONE = {"status": "readback_confirmed", "delivery": "sent", "reason": None}
CONFLICT = {"status": "failed", "delivery": "not_sent", "reason": "revision_conflict"}


def change(installed: Installation, setting: str) -> str | None:
    """Change one setting after setup and return the reported error, if any."""
    key, call = SETTINGS[setting][:2]
    installed.gateway.log.clear()
    error = component("water_heater").HomeAssistantError
    try:
        asyncio.run(asyncio.wait_for(call(installed.entity(key)), 5))
    except error as exc:
        return str(exc)
    return None


def revise(record: dict, **revisions: str) -> None:
    """Give every part of the record the same new revisions, as one new snapshot has them."""
    for part in ("snapshot", "evaluation", "projection"):
        record[part]["revisions"].update(revisions)


@ALL
@pytest.mark.parametrize("status", ["readback_confirmed", "protocol_ack"])
def test_a_setting_sends_one_operation_with_the_revisions_read_just_before_it(setting, status):
    _, _, row, operation, argument, wire, _ = SETTINGS[setting]
    installed = Installation(installation()).set_up()
    record = installed.gateway.record
    # These revisions exist only since the last refresh of the coordinator.
    revise(record, semantic="91", capabilities="95")
    capability = record["snapshot"]["capabilities"][row]
    capability["revision"] = "77"
    for name in ("bindings", "services", "capabilities"):
        for item in record["snapshot"][name]:
            item["driver_generation"] = "3"
    for fact in record["snapshot"]["facts"]:
        fact["candidates"][0]["driver_generation"] = "3"
    installed.gateway.results = [{**DONE, "status": status}]
    assert change(installed, setting) is None
    assert installed.gateway.log[:2] == ["snapshot", "operation"]
    assert installed.gateway.operations == [{
        "asset_id": "asset:heating", "binding_id": "binding:synthetic",
        "capability_instance_id": capability["instance_id"],
        "operation": {"pack": {"id": "helianthus.pack.thermal", "version": "1.0.0"}, "id": operation,
                      "version": "1.0.0"},
        "arguments": [{"id": argument, "value": wire}],
        "expected_semantic_revision": "91", "expected_capability_revision": "95",
        "expected_capability_instance_revision": "77", "expected_source_epoch_id": "epoch:synthetic",
        "expected_driver_generation": "3", "preconditions": [], "timeout_ms": 5000}]
    assert installed.gateway.driver_calls == []


@ALL
@pytest.mark.parametrize("reason", ["revision_conflict", "semantic.operation.reason.admission:revision_conflict"])
def test_a_revision_conflict_causes_one_new_read_and_one_new_request(setting, reason):
    installed = Installation(installation()).set_up()
    installed.gateway.results = [{**CONFLICT, "reason": reason}, DONE]
    execute = installed.gateway.execute

    async def execute_with_a_newer_snapshot(query, variables=None, retries=None):
        reply = await execute(query, variables, retries)
        if len(installed.gateway.operations) == 1:
            revise(installed.gateway.record, semantic="92")
        return reply

    installed.gateway.execute = execute_with_a_newer_snapshot
    assert change(installed, setting) is None
    assert installed.gateway.log[:4] == ["snapshot", "operation", "snapshot", "operation"]
    first, second = installed.gateway.operations
    assert (first["expected_semantic_revision"], second["expected_semantic_revision"]) == ("1", "92")
    assert {**first, "expected_semantic_revision": "92"} == second
    assert installed.gateway.driver_calls == []


@ALL
def test_a_second_revision_conflict_is_reported_and_sends_nothing_more(setting):
    installed = Installation(installation()).set_up()
    installed.gateway.results = [CONFLICT, CONFLICT]
    assert "revision_conflict" in change(installed, setting)
    assert len(installed.gateway.operations) == 2 and installed.gateway.driver_calls == []


def timeout():
    return component("graphql").GraphQLTimeoutError("synthetic timeout")


def refused():
    return component("graphql").GraphQLResponseError([{"message": "no", "extensions": {"code": "UNAVAILABLE"}}])


OUTCOMES = {
    "timeout": (timeout, "result is unknown"),
    "refused": (refused, "refused by the gateway: UNAVAILABLE"),
    "unknown": (lambda: {"status": "unknown", "delivery": "unknown", "reason": "synthetic"}, "result is unknown"),
    "accepted": (lambda: {"status": "accepted", "delivery": "unknown", "reason": None}, "result is unknown"),
    "failed": (lambda: {"status": "failed", "delivery": "sent", "reason": "synthetic"}, "write failed: synthetic"),
    # The gateway did send this one, so a new request could apply the setting twice.
    "sent_conflict": (lambda: {**CONFLICT, "delivery": "sent"}, "write failed: revision_conflict"),
    "malformed": (lambda: {}, "result is unknown"),
}


@ALL
@pytest.mark.parametrize("outcome", OUTCOMES)
def test_a_result_that_confirms_nothing_is_reported_and_sends_nothing_more(setting, outcome):
    made, message = OUTCOMES[outcome]
    installed = Installation(installation()).set_up()
    installed.gateway.results = [made()]
    assert message in change(installed, setting)
    assert len(installed.gateway.operations) == 1 and installed.gateway.driver_calls == []


def without_capability(plan):
    plan["settings"] = []


def capability_of_another_resource(plan):
    for row in plan["settings"]:
        row["resource"] = "resource:heating-circuit-b"


def another_capability_of_the_resource(plan):
    for row in plan["settings"]:
        row["capability"] = "thermal.capability.set_overrun_party"


def without_native_name(plan):
    for rows in plan["native"].values():
        for row in rows if isinstance(rows, list) else [rows]:
            row.pop("resource_id", None)


def without_heating_resource(plan):
    plan.update(resources=[], relations=[], facts=[], settings=[])


@ALL
@pytest.mark.parametrize("missing", [
    without_capability, capability_of_another_resource, another_capability_of_the_resource, without_native_name,
    without_heating_resource])
def test_a_resource_without_the_capability_uses_the_driver_method(setting, missing):
    plan = installation()
    missing(plan)
    installed = Installation(plan).set_up()
    assert change(installed, setting) is None
    assert [method for method, _ in installed.gateway.driver_calls] == ["invoke" if SETTINGS[setting][6] ==
                                                                       "set_ext_register" else SETTINGS[setting][6]]
    assert installed.gateway.operations == []


@ALL
def test_a_failed_read_before_the_request_sends_nothing(setting):
    installed = Installation(installation()).set_up()
    installed.gateway.failure = timeout()
    assert "not sent" in change(installed, setting)
    assert installed.gateway.operations == [] and installed.gateway.driver_calls == []


@ALL
def test_an_untrusted_admission_blocks_the_operation(setting):
    installed = Installation(installation()).set_up()
    installed.coordinators["status_coordinator"].data["admission"] = {"trusted": False}
    assert change(installed, setting)
    assert installed.gateway.operations == [] and installed.gateway.driver_calls == []


def test_other_writes_of_these_entities_stay_driver_methods():
    plan = installation()
    plan["native"]["zones"][0]["config"]["preset"] = "quickveto"
    installed = Installation(plan).set_up()

    async def exercise():
        await installed.entity(CLIMATE).async_set_temperature(temperature=22.0)
        await installed.entity(CLIMATE).async_set_hvac_mode("auto")
        await installed.entity(WATER).async_set_temperature(temperature=50.0)
        await installed.entity(DHW_MAXIMUM).async_set_native_value(55.0)

    asyncio.run(asyncio.wait_for(exercise(), 5))
    calls = deepcopy(installed.gateway.driver_calls)
    assert [method for method, _ in calls] == ["invoke", "invoke", "invoke", "set_boiler_config"]
    assert [arguments["params"]["addr"] for _, arguments in calls[:3]] == [0x0008, 0x0006, 0x0004]
    assert installed.gateway.operations == []
