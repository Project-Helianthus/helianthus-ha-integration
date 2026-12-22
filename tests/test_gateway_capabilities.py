"""Gateway capability discovery: one schema read, then domain paths and drift.

The fixture is the published query-schema introspection document and its
response. Discovery sends that document once. A domain path the response does
not offer stops setup. A later rejection of a path the response did offer
fails the device inventory update and requests one reload.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import sys
import types
from pathlib import Path

import pytest

from custom_components.helianthus.gateway_capabilities import (
    async_discover_gateway_capabilities,
    capabilities_from_introspection,
    domain_queries,
    unsupported_domain_paths,
)
from custom_components.helianthus.graphql import SCHEMA_INTROSPECTION_QUERY, GraphQLRequestError
from ebusreg_fixtures import REPLIES, VIEW, EbusListingClient, view_response
from entry_setup_harness import config_entry, install_harness, install_module, run
from test_coordinator_status import without_path

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "gateway_query_schema_introspection.json"
_DEVICE_FIELDS = ("part_number", "serial_number", "mac_address", "addresses")


class ConfigEntryNotReadyError(Exception):
    """Stands in for Home Assistant's retry-later setup error."""


def _fixture() -> dict:
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert isinstance(raw.get("document"), str) and raw["document"]
    assert isinstance(raw.get("response"), dict) and "__schema" in raw["response"]
    return raw


def _without_device_field(payload: dict, field: str) -> dict:
    """Return a copy of an introspection payload whose view device type lacks ``field``."""
    updated = copy.deepcopy(payload)
    removed = 0
    for item in updated["__schema"]["types"]:
        if not isinstance(item, dict) or item.get("name") != "ebusreg_device":
            continue
        fields = item.get("fields")
        item["fields"] = [entry for entry in fields if entry.get("name") != field]
        removed += len(fields) - len(item["fields"])
    assert removed == 1
    return updated


class _RecordingClient:
    def __init__(self, response: dict) -> None:
        self.response = response
        self.queries: list[str] = []

    async def execute(self, query: str, variables: dict | None = None) -> dict:
        self.queries.append(query)
        return self.response


def _setup(monkeypatch, response: dict):
    from custom_components.helianthus import graphql

    harness = install_harness(monkeypatch)
    client = _RecordingClient(response)
    monkeypatch.setattr(graphql, "GraphQLClient", lambda **kwargs: client)
    entry = config_entry("entry-capabilities")
    return client, harness.build(entry), entry


def test_every_domain_query_path_is_offered() -> None:
    """An empty path reader or a walker that skips a nested field fails a path below."""
    capabilities = capabilities_from_introspection(_fixture()["response"])
    queries = domain_queries()
    assert len(queries) == 11
    assert unsupported_domain_paths(capabilities) == ()
    for domain, paths in queries.items():
        assert paths, domain
        assert set(paths) <= capabilities.paths
    expected = (
        f"{VIEW}.devices.part_number",
        "daemon_status.initiator_address",
        f"{VIEW}.zones.config.zone_holiday_start_date",
        f"{VIEW}.energy_totals.gas.dhw.monthly",
        f"{VIEW}.circuits.state.circuit_pump_unknown_8",
        f"{VIEW}.radio_devices.device_paired",
        f"{VIEW}.fm5_semantic_mode",
        f"{VIEW}.system.config.dhw_outdoor_bivalence_temperature_limit_bound.min_c",
        f"{VIEW}.boiler_status.state.flame_active",
        f"{VIEW}.schedules.programs.days.slots.temperature_c",
        f"{VIEW}.adapter_hardware_info.firmware_version",
    )
    assert set(expected) <= capabilities.paths


def test_setup_sends_the_recorded_introspection_document_once(monkeypatch) -> None:
    raw = _fixture()
    client, setup, entry = _setup(monkeypatch, raw["response"])
    assert run(setup, entry) is True
    assert client.queries == [raw["document"]]
    assert raw["document"] == SCHEMA_INTROSPECTION_QUERY
    assert async_discover_gateway_capabilities is not None


@pytest.mark.parametrize("field", _DEVICE_FIELDS)
def test_a_removed_device_field_stops_setup_and_names_the_path(monkeypatch, caplog, field) -> None:
    """Fields varied: part_number, serial_number, mac_address, addresses.

    Each field is removed from the device type of a copy of the recorded
    response. Naming another path, warning more than once, or sending a second
    introspection document fails one assertion.
    """
    raw = _fixture()
    payload = _without_device_field(raw["response"], field)
    path = f"{VIEW}.devices.{field}"
    client, setup, entry = _setup(monkeypatch, payload)
    install_module(
        monkeypatch,
        "homeassistant.exceptions",
        ConfigEntryNotReady=ConfigEntryNotReadyError,
    )
    caplog.set_level(logging.WARNING, logger="custom_components.helianthus.gateway_capabilities")
    with pytest.raises(ConfigEntryNotReadyError) as caught:
        run(setup, entry)
    assert path in str(caught.value)
    records = [
        record for record in caplog.records
        if record.name == "custom_components.helianthus.gateway_capabilities"
    ]
    assert len(records) == 1
    message = records[0].getMessage()
    assert "unavailable" in message and path in message
    assert client.queries == [raw["document"]]


class _ListingClient(_RecordingClient):
    """Answers discovery and lists ``members`` for the eBUS instance."""

    def __init__(self, response: dict, members: object) -> None:
        super().__init__(response)
        self.members = members

    async def query(self, document: str, variables: dict | None = None) -> object:
        if variables is None:
            return REPLIES["instances"]
        if isinstance(self.members, Exception):
            raise self.members
        return self.members


_NO_MEMBERS = {"tree_list": {"entries": []}}


@pytest.mark.parametrize(
    ("removed", "members"),
    [
        (VIEW, REPLIES["members"]),
        (VIEW, GraphQLRequestError("synthetic transport failure")),
        (VIEW, {}),
        (f"{VIEW}.zones", _NO_MEMBERS),
        ("daemon_status.initiator_address", _NO_MEMBERS),
    ],
    ids=["served instance", "failed listing", "malformed listing", "offered view", "gateway root"],
)
def test_a_missing_path_is_refused_unless_the_whole_instance_is_absent(
    monkeypatch, removed: str, members: object
) -> None:
    """Varied: the missing path and the listing. Each case misses one condition of absence.

    Accepting a missing view without the listing, on a listing that was not read, for a view
    that lacks one field, or for a field of the gateway's own roots fails one case.
    """
    install_module(
        monkeypatch, "homeassistant.exceptions", ConfigEntryNotReady=ConfigEntryNotReadyError
    )
    response = without_path(_fixture()["response"], removed)
    if removed == "daemon_status.initiator_address":
        response = without_path(response, VIEW)
    with pytest.raises(ConfigEntryNotReadyError) as caught:
        asyncio.run(async_discover_gateway_capabilities(_ListingClient(response, members)))
    assert removed in str(caught.value)


def test_a_missing_view_is_accepted_while_the_instance_serves_nothing() -> None:
    response = without_path(_fixture()["response"], VIEW)
    client = _ListingClient(response, _NO_MEMBERS)
    capabilities = asyncio.run(async_discover_gateway_capabilities(client))
    assert VIEW not in capabilities.paths
    assert "daemon_status.initiator_address" in capabilities.paths


def _coordinator_stubs() -> None:
    module = types.ModuleType("homeassistant.helpers.update_coordinator")

    class DataUpdateCoordinator:
        def __class_getitem__(cls, _item):
            return cls

        def __init__(self, *args, **kwargs) -> None:
            return None

    class UpdateFailedError(Exception):
        pass

    module.DataUpdateCoordinator = DataUpdateCoordinator
    module.UpdateFailed = UpdateFailedError
    home = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
    helpers = sys.modules.setdefault(
        "homeassistant.helpers", types.ModuleType("homeassistant.helpers")
    )
    sys.modules.setdefault("homeassistant.helpers.update_coordinator", module)
    helpers.update_coordinator = module
    home.helpers = helpers


class _ScriptedClient(EbusListingClient):
    def __init__(self, actions: list[object]) -> None:
        self._actions = list(actions)
        self.calls: list[str] = []

    async def execute(self, query: str, variables: dict | None = None):
        self.calls.append(query)
        action = self._actions.pop(0)
        if isinstance(action, Exception):
            raise action
        return view_response(query, action)


def _update_failed():
    from custom_components.helianthus import coordinator_devices

    return coordinator_devices.UpdateFailed


def _bound_coordinator(actions: list[object]):
    _coordinator_stubs()
    from custom_components.helianthus.coordinator_devices import (
        QUERY_EXTENDED_V3,
        HelianthusCoordinator,
    )

    coordinator = object.__new__(HelianthusCoordinator)
    coordinator._client = _ScriptedClient(actions)
    coordinator.bind_schema_drift(
        capabilities_from_introspection(_fixture()["response"]), []
    )
    return coordinator, QUERY_EXTENDED_V3


@pytest.mark.parametrize("field", _DEVICE_FIELDS)
def test_schema_drift_fails_the_update_and_reloads_once(field: str) -> None:
    """Fields varied: part_number, serial_number, mac_address, addresses.

    Each field is the last component of a device path that the recorded schema
    offers in the query view. The recorded schema has no ``devices`` root: a
    path taken from that root finds no offered field, so the update names no
    path and requests no reload. A second query, a second reload, or a reload
    for a different path fails one assertion.
    """
    from custom_components.helianthus.graphql import GraphQLResponseError

    error = GraphQLResponseError(
        [{"message": f'Cannot query field "{field}" on type "ebusreg_device".'}]
    )
    coordinator, query = _bound_coordinator([error, error])
    reloads: list[str] = []
    capabilities = capabilities_from_introspection(
        without_path(_fixture()["response"], "devices")
    )
    path = f"{VIEW}.devices.{field}"
    assert path in capabilities.paths
    assert f"devices.{field}" not in capabilities.paths
    coordinator.bind_schema_drift(capabilities, reloads.append)
    failed = _update_failed()
    with pytest.raises(failed) as first:
        asyncio.run(coordinator._async_update_data())
    assert str(first.value) == path
    with pytest.raises(failed):
        asyncio.run(coordinator._async_update_data())
    assert reloads == [path]
    assert coordinator._client.calls == [query, query]


def test_a_rejection_of_a_field_offered_only_at_the_former_root_does_not_reload() -> None:
    """The offered path is varied from the query view to the former ``devices`` root.

    Matching a rejection against the former root reloads for a document that
    does not select it, and fails this test.
    """
    from custom_components.helianthus.graphql import GraphQLResponseError

    message = 'Cannot query field "part_number" on type "ebusreg_device".'
    coordinator, query = _bound_coordinator([GraphQLResponseError([{"message": message}])])
    reloads: list[str] = []
    capabilities = capabilities_from_introspection(
        without_path(_fixture()["response"], f"{VIEW}.devices")
    )
    assert "devices.part_number" in capabilities.paths
    coordinator.bind_schema_drift(capabilities, reloads.append)
    with pytest.raises(_update_failed()):
        asyncio.run(coordinator._async_update_data())
    assert reloads == []
    assert coordinator._client.calls == [query]


def test_a_response_error_that_names_no_offered_field_does_not_reload() -> None:
    from custom_components.helianthus.graphql import GraphQLResponseError

    coordinator, query = _bound_coordinator([
        GraphQLResponseError([{"message": "boom"}]),
    ])
    reloads: list[str] = []
    coordinator.bind_schema_drift(coordinator._capabilities, reloads.append)
    with pytest.raises(_update_failed()):
        asyncio.run(coordinator._async_update_data())
    assert reloads == []
    assert coordinator._client.calls == [query]


def test_a_transport_error_fails_the_update_without_a_reload() -> None:
    from custom_components.helianthus.graphql import GraphQLRequestError

    coordinator, query = _bound_coordinator([
        GraphQLRequestError("synthetic transport failure"),
    ])
    reloads: list[str] = []
    coordinator.bind_schema_drift(coordinator._capabilities, reloads.append)
    with pytest.raises(_update_failed()):
        asyncio.run(coordinator._async_update_data())
    assert reloads == []
    assert coordinator._client.calls == [query]


def test_the_recorded_response_agrees_with_the_recorded_schema() -> None:
    """The two recordings of one gateway schema: every type of the response, field by field.

    A field, an argument or a type that changes in only one recording fails.
    """
    def name(ref: dict) -> str:
        if ref["kind"] == "NON_NULL":
            return name(ref["ofType"]) + "!"
        return f"[{name(ref['ofType'])}]" if ref["kind"] == "LIST" else ref["name"]

    recorded = json.loads((FIXTURE.parent / "gateway_graphql_schema.json").read_text(encoding="utf-8"))["types"]
    served = [row for row in _fixture()["response"]["__schema"]["types"] if not row["name"].startswith("__")]
    assert {"query", "semantic_graph_entry_input"} <= {row["name"] for row in served}
    for row in served:
        expected = recorded[row["name"]]
        fields = {field["name"]: (name(field["type"]), {arg["name"]: name(arg["type"]) for arg in field["args"]})
                  for field in row["fields"] or []}
        inputs = {field["name"]: name(field["type"]) for field in row["inputFields"] or []}
        assert fields == {key: (field["type"], field.get("args", {}))
                          for key, field in expected.get("fields", {}).items()}, row["name"]
        assert inputs == expected.get("input_fields", {}), row["name"]
