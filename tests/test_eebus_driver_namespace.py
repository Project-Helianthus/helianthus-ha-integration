"""Replay the driver's recorded replies through the eeBUS client.

``fixtures/eebus_driver_namespace.json`` is a byte copy of the reply set the
eeBUS driver records for its namespace. ``Gateway`` serves such replies the way
the gateway's namespace fields do: ``tree_list`` lists the installation and
``eebusreg_call`` answers with the base64 body and the error of the method.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from custom_components.helianthus import eebus_admin as admin

FIXTURE = Path(__file__).parent / "fixtures" / "eebus_driver_namespace.json"
RECORDED = json.loads(FIXTURE.read_text(encoding="utf-8"))
GRAPHQL_URL = "https://gateway.example.test/graphql"
NODE = "installations/lab/instances/eebusreg/eebus.primary"
SKI = "0123456789abcdef0123456789abcdef01234567"
PIN = "A1b2C3d4"
GRAPHQL_TEXT = "synthetic gateway text"


def graphql_errors(code: str | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"message": GRAPHQL_TEXT}
    if code is not None:
        error["extensions"] = {"code": code}
    return {"data": None, "errors": [error]}


def node_entry(driver: str, instance: str, node: str) -> dict[str, Any]:
    return {"node": {"descriptor": {"ref": "/" + node, "driver": driver, "instance": instance}}}


class _Content:
    """A body that arrives in small pieces, as a socket delivers it."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def read(self, size: int) -> bytes:
        piece, self._body = self._body[: min(size, 1000)], self._body[min(size, 1000):]
        return piece


class _Response:
    def __init__(self, payload: Any, status: int) -> None:
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status = status
        self.content = _Content(body)

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class Gateway:
    """Serve one driver instance; ``answer`` returns ``(reply, error)`` for a method call.

    An answer may instead be an exception to raise from the transport, or a
    whole GraphQL payload. A key other than the served one is refused as the
    gateway refuses it, before the driver is called.
    """

    def __init__(self, answer: Callable[[str, dict[str, Any]], Any]) -> None:
        self.answer = answer
        self.node = NODE
        self.instance = "eebus.primary"
        self.entries: list[dict[str, Any]] | None = None
        self.status = 200
        self.lists = 0
        self.sent: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, url: str, *, json: Any, headers: Any, allow_redirects: bool) -> _Response:
        assert url == GRAPHQL_URL and allow_redirects is False
        assert headers == {"Accept": "application/json"}
        variables = json["variables"]
        if json["query"] == admin.TREE_LIST_QUERY:
            assert variables == {}
            self.lists += 1
            entries = self.entries
            if entries is None:
                entries = [{"node": None}, node_entry("eebusreg", self.instance, self.node)]
            return _Response({"data": {"tree_list": {"entries": entries}}}, 200)
        assert json["query"] == admin.DRIVER_CALL_MUTATION
        return self._call(variables)

    def _call(self, variables: dict[str, Any]) -> _Response:
        key = dict(variables["key"])
        arguments = json.loads(base64.b64decode(variables["input"], validate=True))
        self.sent.append((dict(key), arguments))
        local = key.pop("local")
        if key != {"namespace": "eebusreg", "instance": self.instance, "node": self.node}:
            return _Response(graphql_errors("dangling_reference"), 200)
        self.calls.append((local, arguments))
        result = self.answer(local, arguments)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, tuple):
            reply, error = result
            native = None if reply is None else base64.b64encode(json.dumps(reply).encode()).decode()
            result = {"data": {"eebusreg_call": {"native": native, "error": error}}}
        return _Response(result, self.status)


def client_for(gateway: Gateway) -> admin.EEBusAdminV1Client:
    return admin.EEBusAdminV1Client(session=gateway, graphql_url=GRAPHQL_URL)


def recorded(name: str, caller: str = "ordinary") -> dict[str, Any]:
    """Return the first recorded entry of that name."""
    return next(row for row in RECORDED if row["name"] == name and row["caller"] == caller)


def answer_with(row: dict[str, Any]) -> Callable[[str, dict[str, Any]], Any]:
    return lambda _local, _arguments: (row["reply"], row["error"] or None)


def _precondition(row: dict[str, Any]) -> dict[str, Any]:
    """The precondition the entry records, or the one the client adds to it."""
    return {
        "expected_state_revision": row["input"].get("expected_state_revision", 25),
        "idempotency_key": row["input"].get("idempotency_key", "client-key"),
    }


READS = {
    "status": lambda client, _sent: client.fetch_status(),
    **{
        f"partners {view}": lambda client, sent: client.fetch_partners(sent["view"])
        for view in ("candidate", "trusted", "connected", "discovered")
    },
    "spine root": lambda client, sent: client.fetch_spine_root(sent["partner_id"]),
    "spine children": lambda client, sent: client.fetch_spine_page(**sent),
    "spine continuation": lambda client, sent: client.fetch_spine_page(**sent),
}


def _expected_data(name: str, reply: dict[str, Any]) -> dict[str, Any]:
    """The recorded data as the contract publishes it."""
    data = json.loads(json.dumps(reply["data"]))
    if name.startswith("partners ") and name != "partners candidate":
        for row in data["partners"]:
            assert row.pop("candidate_expires_at") == "0001-01-01T00:00:00Z"
    return data


@pytest.mark.parametrize("name", READS)
def test_read_sends_the_recorded_key_and_input_and_accepts_the_reply(name: str) -> None:
    row = recorded(name)
    gateway = Gateway(answer_with(row))
    envelope = asyncio.run(READS[name](client_for(gateway), row["input"]))
    assert gateway.sent == [(row["member"], row["input"])]
    assert envelope.state_revision == row["reply"]["state_revision"]
    assert envelope.request_id == row["reply"]["request_id"]
    assert envelope.data == _expected_data(name, row["reply"])


def test_recorded_connection_completed_is_an_accepted_outcome() -> None:
    row = recorded("status")
    assert row["reply"]["data"]["active_action"]["outcome"] == "connection_completed"
    envelope = asyncio.run(client_for(Gateway(answer_with(row))).fetch_status())
    assert envelope.data["active_action"]["outcome"] == "connection_completed"


def test_outcome_outside_the_closed_set_is_published_as_unknown_state() -> None:
    row = copy.deepcopy(recorded("status"))
    row["reply"]["data"]["active_action"]["outcome"] = "connected"
    envelope = asyncio.run(client_for(Gateway(answer_with(row))).fetch_status())
    assert envelope.data["active_action"]["outcome"] == "unknown_state"


MUTATIONS: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {
    "open_pairing_window": ("open_pairing_window", lambda sent: {"duration_seconds": sent["duration_ns"] // 10**9}),
    "close_pairing_window": ("close_pairing_window", lambda _sent: {}),
    "select": ("select_observation", lambda sent: {"observation_id": sent["observation_id"], "expected_ski": sent["ski"]}),
    "select replay": ("select_observation", lambda sent: {"observation_id": sent["observation_id"], "expected_ski": sent["ski"]}),
    "connect": ("connect_selection", lambda sent: {"selection_id": sent["selection_id"]}),
    "connect_with_pin": ("connect_selection", lambda sent: {"selection_id": sent["selection_id"], "pin": PIN}),
    "confirm": ("confirm_candidate", lambda sent: {"expected_ski": sent["ski"]}),
    "retry_trusted": ("retry_trusted_partner", lambda sent: {"partner_id": sent["partner_id"]}),
    "untrust": ("untrust_partner", lambda sent: {"partner_id": sent["partner_id"]}),
}
# The fixture records these without a precondition; the client always sends one.
WITHOUT_PRECONDITION = {"open_pairing_window", "close_pairing_window", "confirm", "cancel"}


@pytest.mark.parametrize("name", MUTATIONS)
def test_mutation_sends_the_recorded_key_and_input_and_accepts_the_reply(name: str) -> None:
    row = recorded(name)
    operation, arguments = MUTATIONS[name]
    precondition = _precondition(row)
    gateway = Gateway(answer_with(row))
    result = asyncio.run(
        getattr(client_for(gateway), operation)(**arguments(row["input"]), **precondition)
    )
    [(key, sent)] = gateway.sent
    assert key == row["member"]
    if "pin" in row["input"]:
        assert sent.pop("pin") == PIN
        sent["pin"] = "<PIN>"
    if name in WITHOUT_PRECONDITION:
        assert not set(precondition) & set(row["input"])
        assert sent == {**row["input"], **precondition}
    else:
        assert sent == row["input"]
    reply = row["reply"]
    assert result == admin.HAAdminMutationResultV1(
        reply["state_revision"], reply["outcome"], reply.get("replayed", False),
        reply.get("selection_id"), reply.get("action_id"),
    )


def test_cancel_reads_the_candidate_and_sends_its_recorded_ski() -> None:
    rows = {"partners": recorded("partners candidate"), "cancel": recorded("cancel")}
    gateway = Gateway(lambda local, sent: answer_with(rows[local])(local, sent))
    precondition = {"expected_state_revision": 21, "idempotency_key": "client-key"}
    result = asyncio.run(client_for(gateway).cancel_candidate(**precondition))
    assert gateway.sent == [
        (rows["partners"]["member"], {"view": "candidate"}),
        (rows["cancel"]["member"], {**rows["cancel"]["input"], **precondition}),
    ]
    assert (result.state_revision, result.outcome) == (28, "cancelled")


@pytest.mark.parametrize(
    ("name", "call", "code"),
    [
        ("spine used continuation", lambda c, sent: c.fetch_spine_page(**sent), "snapshot_expired"),
        ("select conflict", lambda c, sent: c.select_observation(
            observation_id=sent["observation_id"], expected_ski=sent["ski"],
            expected_state_revision=21, idempotency_key="fixture-select"), "idempotency_conflict"),
        ("status read-only", lambda c, _sent: c.fetch_status(), "admin_boundary_unavailable"),
        ("partners read-only", lambda c, sent: c.fetch_partners(sent["view"]), "admin_boundary_unavailable"),
    ],
)
def test_recorded_refusal_raises_the_code_of_its_reply(name: str, call: Any, code: str) -> None:
    row = recorded(name)
    gateway = Gateway(answer_with(row))
    with pytest.raises(admin.EEBusAdminV1Error) as captured:
        asyncio.run(call(client_for(gateway), row["input"]))
    assert captured.value.code == code == row["error"]
    assert gateway.sent == [(row["member"], row["input"])]


def test_instance_node_comes_from_the_listing_and_is_matched_on_driver_and_instance() -> None:
    row = recorded("partners trusted")
    gateway = Gateway(answer_with(row))
    gateway.node = "installations/other/instances/eebusreg/eebus.primary"
    gateway.entries = [
        node_entry("modbusreg", "eebus.primary", "installations/other/instances/modbusreg/eebus.primary"),
        node_entry("eebusreg", "eebus.second", "installations/other/instances/eebusreg/eebus.second"),
        node_entry("eebusreg", "eebus.primary", gateway.node),
    ]
    client = client_for(gateway)
    asyncio.run(client.fetch_partners("trusted"))
    asyncio.run(client.fetch_partners("trusted"))
    assert [key["node"] for key, _ in gateway.sent] == [gateway.node] * 2
    assert gateway.lists == 1


def test_the_only_instance_of_the_driver_is_used_under_the_name_the_host_gives_it() -> None:
    gateway = Gateway(answer_with(recorded("partners trusted")))
    gateway.instance = "primary"
    gateway.node = "installations/lab/instances/eebusreg/primary"
    gateway.entries = [
        node_entry("modbusreg", "eebus.primary", "installations/lab/instances/modbusreg/eebus.primary"),
        node_entry("eebusreg", "primary", gateway.node),
    ]
    asyncio.run(client_for(gateway).fetch_partners("trusted"))
    [(key, _)] = gateway.sent
    assert key == {
        "namespace": "eebusreg", "instance": "primary", "node": gateway.node, "local": "partners"}


@pytest.mark.parametrize("instances", [(), ("primary", "second")])
def test_no_or_an_ambiguous_driver_instance_is_an_unavailable_boundary(instances: tuple[str, ...]) -> None:
    gateway = Gateway(lambda *_args: pytest.fail("no call is expected"))
    gateway.entries = [node_entry("modbusreg", "eebus.primary", NODE)] + [
        node_entry("eebusreg", name, "installations/lab/instances/eebusreg/" + name) for name in instances]
    with pytest.raises(admin.EEBusAdminV1Error, match="^admin_boundary_unavailable$"):
        asyncio.run(client_for(gateway).fetch_status())
    assert gateway.lists == 1 and gateway.sent == []


def test_missing_key_looks_the_node_up_again_and_repeats_the_identical_mutation() -> None:
    row = recorded("untrust")
    gateway = Gateway(answer_with(row))
    client = client_for(gateway)
    asyncio.run(client.untrust_partner(partner_id="p-1", expected_state_revision=30, idempotency_key="one"))
    gateway.node = "installations/new/instances/eebusreg/eebus.primary"
    asyncio.run(client.untrust_partner(partner_id="p-2", expected_state_revision=31, idempotency_key="two"))
    second = {"partner_id": "p-2", "expected_state_revision": 31, "idempotency_key": "two"}
    assert [(key["node"], sent) for key, sent in gateway.sent[1:]] == [(NODE, second), (gateway.node, second)]
    assert [sent for _, sent in gateway.calls[1:]] == [second]
    assert gateway.lists == 2


@pytest.mark.parametrize(
    ("answer", "status", "code"),
    [
        (asyncio.TimeoutError(GRAPHQL_TEXT), 200, "invalid_response"),
        (graphql_errors(), 200, "admin_boundary_unavailable"),
        (graphql_errors("unavailable"), 200, "admin_boundary_unavailable"),
        ({"data": None}, 503, "admin_boundary_unavailable"),
        ({"data": {"eebusreg_call": None}}, 200, "invalid_response"),
        ({"data": {"eebusreg_call": {"native": "@", "error": None}}}, 200, "invalid_response"),
        (b"not json", 200, "invalid_response"),
        (b" " * (2 * admin.MAX_BODY_BYTES + 1), 200, "invalid_response"),
    ],
)
def test_failed_mutation_is_sent_once_and_its_text_and_pin_stay_out(
    answer: Any, status: int, code: str, caplog: pytest.LogCaptureFixture
) -> None:
    gateway = Gateway(lambda _local, _sent: answer)
    gateway.status = status
    client = client_for(gateway)
    with caplog.at_level(logging.DEBUG), pytest.raises(admin.EEBusAdminV1Error) as captured:
        asyncio.run(client.connect_selection(
            selection_id="s-1", pin=PIN, expected_state_revision=7, idempotency_key="one"))
    assert captured.value.code == code
    assert len(gateway.sent) == 1
    shown = caplog.text + repr(captured.value) + str(captured.value) + repr(vars(client))
    encoded = base64.b64encode(PIN.encode()).decode().rstrip("=")
    assert PIN not in shown and encoded not in shown and GRAPHQL_TEXT not in shown


def test_missing_namespace_is_reported_as_an_unavailable_boundary() -> None:
    class NoNamespace(Gateway):
        def post(self, *_args: Any, **_kwargs: Any) -> _Response:
            return _Response(graphql_errors(), 200)

    with pytest.raises(admin.EEBusAdminV1Error, match="^admin_boundary_unavailable$"):
        asyncio.run(client_for(NoNamespace(answer_with(recorded("status")))).fetch_status())


def test_existing_trusted_partner_is_shown_without_pairing(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_sensor import _ensure_homeassistant_stubs

    _ensure_homeassistant_stubs()
    from custom_components.helianthus import (
        eebus_admin_coordinator,
        eebus_admin_services,
        entry_services,
    )
    from custom_components.helianthus.sensor import HelianthusEEBusAdminSensor

    class Coordinator(eebus_admin_coordinator.EEBusAdminV1Coordinator):
        def __init__(self, _hass: Any, client: Any, lifecycle: Any, _interval: int) -> None:
            self._client, self.lifecycle = client, lifecycle

        async def async_refresh(self) -> None:
            self.data = await self._async_update_data()

    rows = {"status": recorded("status"), "partners": recorded("partners trusted")}
    gateway = Gateway(lambda local, sent: answer_with(rows[local])(local, sent))
    monkeypatch.setattr(eebus_admin_coordinator, "EEBusAdminV1Coordinator", Coordinator)
    monkeypatch.setattr(eebus_admin_coordinator, "create_admin_session", lambda _hass: gateway)
    handlers: dict[str, Any] = {}
    hass = SimpleNamespace(services=SimpleNamespace(
        async_register=lambda _domain, name, handler, **_kwargs: handlers.update({name: handler})))

    async def scenario() -> tuple[Any, bool, dict[str, Any]]:
        coordinator, _session, registered = await entry_services.async_setup_optional_eebus_admin_service(
            hass, entry_id="entry-1", origin="https://gateway.example.test", graphql_url=GRAPHQL_URL,
            instance_guid="guid-1", scan_interval=30,
            resources=SimpleNamespace(own=lambda *_args: None))
        shown = await handlers[eebus_admin_services.SERVICE_NAMES["snapshot"]](
            {"entry_id": "entry-1", "view": "trusted"})
        return coordinator, registered, shown

    coordinator, registered, shown = asyncio.run(scenario())
    assert registered is True
    [partner] = shown["data"]["partners"]
    assert (partner["remote_ski"], partner["trust_state"]) == (SKI, "durably_trusted")
    sensor = HelianthusEEBusAdminSensor(coordinator, "entry-1", "https://gateway.example.test")
    assert sensor._attr_unique_id == "entry-1-eebus-admin-available"
    assert sensor.native_value == "ready"
    assert sensor.extra_state_attributes["trusted_count"] == 1
    assert sensor.extra_state_attributes["fresh"] is True
    assert {local for local, _ in gateway.calls} == {"status", "partners"}
