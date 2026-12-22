"""Writes and service calls of the entities, answered with recorded gateway replies.

The entities come from the real entry setup on the recorded complete installation. The
gateway double finds a reply by the driver method and the exact decoded arguments, so a
changed method, key or argument finds no recorded call.
"""
from __future__ import annotations

import asyncio
import base64
from copy import deepcopy
import datetime
import json
import sys
from typing import Any

import pytest

from custom_components.helianthus.coordinator_ebusreg import (
    call_ebus_member,
    call_ebus_method,
    ebus_member_keys,
)
from custom_components.helianthus.graphql import GraphQLClientError, GraphQLResponseError
from ebusreg_fixtures import KEYS, REPLIES, EbusListingClient, call_reply
from test_ebusreg_replay import loaded_entry

CALLS = {call["name"]: call for call in REPLIES["calls"]}


def _entity(loaded: Any, platform: str, unique_id: str) -> Any:
    return next(e for e in loaded.entities[platform] if e._attr_unique_id == f"entry-1-{unique_id}")


def _cooling_switch(loaded: Any) -> Any:
    module = sys.modules["custom_components.helianthus.switch"]
    runtime = loaded.entry.runtime_data
    return module.HelianthusCircuitCoolingEnabledSwitch(
        coordinator=runtime.coordinators.circuit_coordinator, entry_id="entry-1",
        manufacturer="Synthetic", client=runtime.connection.client, circuit_index=1,
        initial_name="Synthetic", status_coordinator=runtime.coordinators.status_coordinator)


def _writes() -> dict[str, tuple[str, str, Any]]:
    """Recorded call -> (operation name, coordinator that is refreshed, the entity action)."""
    return {
        "circuit number": ("SetCircuitConfig", "circuit_coordinator", lambda loaded: _entity(
            loaded, "number", "circuit-1-number-circuit_heating_curve_factor").async_set_native_value(0.9)),
        "circuit select": ("SetCircuitConfig", "circuit_coordinator", lambda loaded: _entity(
            loaded, "select", "circuit-1-circuit_room_temperature_influence_mode"
        ).async_select_option("thermostat")),
        "circuit switch": ("SetCircuitConfig", "circuit_coordinator",
                           lambda loaded: _cooling_switch(loaded).async_turn_on()),
        "system number": ("SetSystemConfig", "system_coordinator", lambda loaded: _entity(
            loaded, "number", "system-number-room_humidity_limit_maximum").async_set_native_value(55)),
        "system date": ("SetSystemConfig", "system_coordinator", lambda loaded: _entity(
            loaded, "date", "system-date-maintenance_date").async_set_value(datetime.date(2027, 5, 6))),
        "system text": ("SetSystemConfig", "system_coordinator", lambda loaded: _entity(
            loaded, "text", "system-text-installer_name").async_set_value("Synthetic")),
        "system access code": ("SetSystemConfig", "system_coordinator", lambda loaded: _entity(
            loaded, "text", "system-text-installer_access_code").async_set_value("123")),
        "boiler text": ("SetBoilerConfig", "boiler_coordinator", lambda loaded: _entity(
            loaded, "text", "boiler-text-installer_phone_number").async_set_value("00000000")),
        "boiler number": ("SetBoilerConfig", "boiler_coordinator", lambda loaded: _entity(
            loaded, "number", "boiler-number-maximum_heating_flow_temperature_setpoint"
        ).async_set_native_value(65)),
        "zone setpoint": ("SetExtRegister", "semantic_coordinator", lambda loaded: loaded.entities[
            "climate"][0].async_set_temperature(temperature=21.0)),
        "hot water setpoint": ("SetExtRegister", "semantic_coordinator", lambda loaded: loaded.entities[
            "water_heater"][0].async_set_temperature(temperature=50.0)),
        "zone helper": ("SetExtRegister", "semantic_coordinator", lambda loaded: _helper(
            loaded, "_async_apply_zone_schedule", zone_id="zone-1")),
        "hot water helper": ("SetExtRegister", "semantic_coordinator", lambda loaded: _helper(
            loaded, "_async_apply_dhw_schedule")),
    }


def _helper(loaded: Any, name: str, **arguments: str) -> Any:
    runtime = loaded.entry.runtime_data
    apply = getattr(sys.modules["custom_components.helianthus.entry_schedule_helpers"], name)
    return apply(
        client=runtime.connection.client, semantic_coordinator=runtime.coordinators.semantic_coordinator,
        status_coordinator=runtime.coordinators.status_coordinator,
        regulator_bus_address=runtime.identities.regulator_bus_address, **arguments)


def test_every_recorded_write_is_exercised() -> None:
    recorded = {name for name, call in CALLS.items() if "old" in call and not name.endswith("refused")}
    assert set(_writes()) == recorded


@pytest.mark.parametrize("name", sorted(_writes()))
def test_an_accepted_write_sends_the_recorded_call_and_refreshes(name: str) -> None:
    """Varied: the entity. Compared: operation, method and every argument."""
    operation, coordinator, action = _writes()[name]
    with loaded_entry("complete", "view") as loaded:
        loaded.gateway.calls.clear()
        asyncio.run(action(loaded))
        assert loaded.gateway.calls == [(operation, CALLS[name]["method"], CALLS[name]["arguments"])]
        assert getattr(loaded.entry.runtime_data.coordinators, coordinator).refreshes == 1


REFUSED = {
    "circuit number refused": ("circuit number", "invalid float value"),
    "system number refused": ("system number", "unknown system field"),
    "boiler number refused": ("boiler number", "value 650 out of range"),
    "zone setpoint refused": ("zone setpoint", r"missing device 0x63.*\(INVALID_PAYLOAD, INVALID\)"),
    "hot water setpoint refused": ("hot water setpoint", r"missing device 0x63.*\(INVALID_PAYLOAD, INVALID\)"),
}


def test_every_recorded_refusal_is_exercised() -> None:
    assert set(REFUSED) == {name for name in CALLS if name.endswith("refused")}


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_a_refused_write_raises_the_gateway_text_and_does_not_refresh(name: str) -> None:
    """Varied: the write path. Dropping the result's error text or its refusal fails its case."""
    write, message = REFUSED[name]
    _operation, coordinator, action = _writes()[write]
    with loaded_entry("complete", "view") as loaded:
        loaded.gateway.refusal = name
        error = sys.modules["homeassistant.exceptions"].HomeAssistantError
        with pytest.raises(error, match=message):
            asyncio.run(action(loaded))
        assert not hasattr(getattr(loaded.entry.runtime_data.coordinators, coordinator), "refreshes")


@pytest.mark.parametrize("name", sorted(name for name, call in CALLS.items() if "old" in call))
def test_a_recorded_result_holds_the_reply_of_the_former_mutation(name: str) -> None:
    call = CALLS[name]
    former = call["old"][call["method"]]
    assert {field: call["result"][field] for field in former} == former


class _OneReply(EbusListingClient):
    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.variables: list[dict] = []

    async def mutation(self, _document: str, variables: dict) -> Any:
        self.variables.append(variables)
        return self.reply


def test_the_error_of_an_undecodable_input_is_a_response_error() -> None:
    recorded = CALLS["undecodable input"]
    with pytest.raises(json.JSONDecodeError):
        json.loads(base64.b64decode(recorded["input"]))
    client = _OneReply(call_reply(error=recorded["error"]))
    with pytest.raises(GraphQLResponseError) as raised:
        asyncio.run(call_ebus_method(client, "document", recorded["method"], {}))
    assert raised.value.errors == [{"message": recorded["error"]}]


@pytest.mark.parametrize("reply", [
    None, {}, {"ebusreg_call": None}, {"ebusreg_call": {}}, {"ebusreg_call": {"native": None, "error": None}},
    {"ebusreg_call": {"native": "%", "error": None}}, {"ebusreg_call": {"native": "bm8=", "error": None}},
    {"set_boiler_config": {"success": True, "error": None}},
])
def test_a_malformed_reply_has_no_result(reply: Any) -> None:
    client = _OneReply(reply)
    assert asyncio.run(call_ebus_method(client, "document", "set_boiler_config", {"field": "f"})) is None
    encoded = client.variables[0]["input"]
    assert client.variables == [{"key": KEYS["set_boiler_config"], "input": encoded}]
    assert json.loads(base64.b64decode(encoded)) == {"field": "f"}


def test_a_method_the_gateway_does_not_list_is_not_called() -> None:
    client = _OneReply(call_reply({"success": True}))
    with pytest.raises(GraphQLClientError, match="does not serve this eBUS method"):
        asyncio.run(call_ebus_method(client, "document", "no_such_method", {}))
    with pytest.raises(GraphQLClientError, match="does not serve this eBUS method"):
        asyncio.run(call_ebus_member(client, "document", None, {}))
    assert client.variables == []


class _TreeClient:
    """Lists several nodes; each node lists its own members."""

    def __init__(self, nodes: list[dict], members: dict[str, list[dict]]) -> None:
        self.nodes = nodes
        self.members = members
        self.opened: list[str] = []

    async def query(self, _document: str, variables: dict | None = None) -> dict:
        if variables is None:
            return {"tree_list": {"entries": [{"node": None}, *(
                {"node": {"descriptor": node}} for node in self.nodes)]}}
        self.opened.append(variables["node"])
        return {"tree_list": {"entries": deepcopy(self.members[variables["node"]])}}


def _member(kind: str, **key: str) -> dict:
    return {"method": None, "stream": None, kind: {"descriptor": {"key": key}}}


KEY = {"namespace": "ebusreg", "instance": "primary", "node": "a", "local": "invoke"}


@pytest.mark.parametrize(("field", "value"), [("namespace", "other"), ("instance", "secondary")])
def test_members_of_another_driver_or_instance_are_not_used(field: str, value: str) -> None:
    """Varied: namespace and instance, of the listed node and of the listed member key.

    Not comparing the field opens the other node or returns the other key.
    """
    nodes = [{"ref": "/b", "namespace": "ebusreg", "instance": "primary", field: value},
             {"ref": "/a", "namespace": "ebusreg", "instance": "primary"}]
    client = _TreeClient(nodes, {"/a": [
        _member("method", **KEY), _member("method", **{**KEY, field: value, "node": "b"})]})
    assert asyncio.run(ebus_member_keys(client, "method")) == {"invoke": KEY}
    assert client.opened == ["/a"]


@pytest.mark.parametrize("kind", ["method", "stream"])
def test_a_key_is_returned_unchanged_by_local_name_and_kind(kind: str) -> None:
    """Varied: node, local name and member kind.

    A node name built by the client, a lookup by another field or a mixed-up kind fails.
    """
    other = {"method": "stream", "stream": "method"}[kind]
    first = {**KEY, "node": "installations/x", "local": "one"}
    second = {**KEY, "node": "installations/x", "local": "two"}
    client = _TreeClient(
        [{"ref": "/installations/x", "namespace": "ebusreg", "instance": "primary"}],
        {"/installations/x": [_member(kind, **first), _member(kind, **second),
                              _member(other, **{**KEY, "local": "three"})]})
    assert asyncio.run(ebus_member_keys(client, kind)) == {"one": first, "two": second}


@pytest.mark.parametrize("payload", [None, {}, {"tree_list": None}, {"tree_list": {"entries": None}},
                                     {"tree_list": {"entries": [None, {}, {"node": {}}]}}])
def test_a_listing_without_the_instance_gives_no_keys(payload: Any) -> None:
    class Client:
        async def query(self, _document: str, _variables: dict | None = None) -> Any:
            return payload

    assert asyncio.run(ebus_member_keys(Client(), "method")) == {}
