"""The response-only semantic graph actions against the gateway's served replies."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import sys
from types import ModuleType, SimpleNamespace

import pytest

from semantic_graph_fixtures import LENS, recorded_reply, served_read
from test_sensor import _ensure_homeassistant_stubs

_ensure_homeassistant_stubs()

from custom_components.helianthus import async_setup, graph_read_services  # noqa: E402
from custom_components.helianthus.graph_read import PAGE_SIZE  # noqa: E402
from custom_components.helianthus.graphql import GraphQLRequestError, GraphQLResponseError  # noqa: E402

WALK = {"entry": {"kind": "lens_roots"}, "direction": "both", "depth": 2}
CALLS = {
    "list_resources": ("semantic_resources", {}),
    "traverse": ("semantic_traversal", {**WALK, "planes": ["energy"]}),
    "get_lens": ("semantic_lens", {**WALK, "lens": LENS}),
    "get_element_catalog": ("semantic_element_catalog", {}),
}


class NotLoadedError(Exception):
    pass


@pytest.fixture(autouse=True)
def home_assistant(monkeypatch):
    def module(name, **attributes):
        loaded = ModuleType(name)
        loaded.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, loaded)

    class Marker(str):
        required = True

    class OptionalMarker(Marker):
        required = False

    module("voluptuous", Schema=lambda fields: fields, Required=Marker, Optional=OptionalMarker,
           Coerce=lambda kind: ("coerce", kind))
    module("homeassistant.core", SupportsResponse=SimpleNamespace(ONLY="only"))
    module("homeassistant.exceptions", ServiceValidationError=NotLoadedError)


class Hass:
    def __init__(self):
        self.registered, self.entries = {}, {}
        self.services = self.config_entries = self

    def load(self, entry_id, client, domain="helianthus"):
        runtime = SimpleNamespace(connection=SimpleNamespace(client=client))
        self.entries[entry_id] = SimpleNamespace(domain=domain, runtime_data=runtime)

    def async_register(self, domain, name, handler, *, schema, supports_response):
        assert domain == "helianthus" and name not in self.registered
        self.registered[name] = (handler, schema, supports_response)

    def async_get_entry(self, entry_id):
        return self.entries.get(entry_id)

    def call(self, name, **data):
        return asyncio.run(self.registered[name][0](SimpleNamespace(data=data)))


class Client:
    def __init__(self, error=None, change=None):
        self.error, self.change, self.requests = error, change or {}, []

    async def execute(self, query, variables=None):
        self.requests.append(variables)
        if self.error is not None:
            raise self.error
        field = re.search(r"\{\s*(\w+)", query[query.index("{"):]).group(1)
        return {field: json.dumps({**served_read(field), **self.change})}


def offered(client):
    hass = Hass()
    assert asyncio.run(async_setup(hass, {})) is True
    hass.load("entry-1", client)
    return hass


@pytest.mark.parametrize("name", list(CALLS))
def test_an_action_returns_the_served_record_unchanged(name):
    field, arguments = CALLS[name]
    client = Client()
    hass = offered(client)
    assert hass.registered[name][2] == "only"
    assert hass.call(name, config_entry_id="entry-1", **arguments) == served_read(field)
    paged = {} if name == "get_element_catalog" else {"page_size": PAGE_SIZE}
    assert client.requests == [{**arguments, **paged}]


def test_a_later_page_is_read_at_the_given_cut():
    client = Client()
    offered(client).call("list_resources", config_entry_id="entry-1", cut_id="cut:one", page_token="next",
                            kind="resource.inverter", plane="physical")
    assert client.requests == [{"cut_id": "cut:one", "page_token": "next", "kind": "resource.inverter",
                                "plane": "physical", "page_size": PAGE_SIZE}]


@pytest.mark.parametrize("client, code", [
    (Client(GraphQLResponseError([{"message": "x", "extensions": {"code": "cut_unavailable"}}])), "cut_unavailable"),
    (Client(GraphQLResponseError([{"message": "x"}])), "UNAVAILABLE"),
    (Client(GraphQLRequestError("synthetic")), "UNAVAILABLE"),
    (Client(change={"future_member": 1}), "INVALID_REPLY"),
])
@pytest.mark.parametrize("name", list(CALLS))
def test_a_refused_read_returns_its_stable_code(name, client, code):
    hass = offered(client)
    assert hass.call(name, config_entry_id="entry-1", **CALLS[name][1]) == {"error": {"code": code}}


def test_an_action_reads_through_the_client_of_the_chosen_entry():
    first, second = Client(), Client()
    hass = offered(first)
    hass.load("entry-2", second)
    hass.call("list_resources", config_entry_id="entry-2")
    assert (len(first.requests), len(second.requests)) == (0, 1)


@pytest.mark.parametrize("name", list(CALLS))
def test_an_entry_that_is_not_loaded_here_is_refused(name):
    """Cases: an unknown entry, an unloaded entry and an entry of another integration."""
    client = Client()
    hass = offered(client)
    hass.entries["unloaded"] = SimpleNamespace(domain="helianthus")
    hass.load("foreign", client, domain="other")
    for entry_id in ("missing", "unloaded", "foreign"):
        with pytest.raises(NotLoadedError):
            hass.call(name, config_entry_id=entry_id, **CALLS[name][1])
    assert client.requests == []


@pytest.mark.parametrize("name", list(CALLS))
def test_the_description_lists_the_fields_of_the_schema(name):
    """Fields varied: every field name and whether it is required."""
    text = (Path(graph_read_services.__file__).parent / "services.yaml").read_text(encoding="utf-8")
    section = re.search(rf"(?ms)^{name}:\n(.*?)(?=^[a-z0-9_]+:|\Z)", text).group(1)
    described = dict(re.findall(r"(?m)^    ([a-z_]+):\n      required: (true|false)", section))
    _, schema, _ = offered(Client()).registered[name]
    assert described == {str(key): str(key.required).lower() for key in schema}


@pytest.mark.parametrize("spoil", [
    lambda reply: reply["facts"].append(reply["facts"][0]),
    lambda reply: reply.update(resources=[]),
], ids=["duplicate fact", "subject missing"])
def test_a_lens_with_a_repeated_or_unbound_fact_is_an_invalid_reply(spoil):
    """The served reply passes unchanged; only the fault makes it invalid."""
    reply = json.loads(recorded_reply("semantic_lens_composition"))
    for expected in (reply, {"error": {"code": "INVALID_REPLY"}}):
        hass = offered(Client(change=reply))
        assert hass.call("get_lens", config_entry_id="entry-1", **CALLS["get_lens"][1]) == expected
        spoil(reply)


def test_a_catalog_with_a_wrong_type_in_an_unused_member_is_an_invalid_reply():
    lens = {**served_read("semantic_element_catalog")["lenses"][0], "RootKinds": False}
    hass = offered(Client(change={"lenses": [lens]}))
    assert hass.call("get_element_catalog", config_entry_id="entry-1") == {"error": {"code": "INVALID_REPLY"}}
