"""Setup and polling while no eBUS instance serves the query view.

The gateway serves the view, the methods and the streams of an eBUS instance only after the
instance has started. Three states without it, as a gateway answers them:

- ``undeclared``: the listing has no node of the instance, and the schema has no view.
- ``waiting``: the node is listed without methods and streams, and the schema has no view.
- ``stopped``: the methods and streams are listed as withdrawn, and the view has no values.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
import importlib
from types import SimpleNamespace
from typing import Any

import pytest

from ebusreg_fixtures import REPLIES, VIEW
from test_coordinator_status import without_path
from test_ebusreg_replay import COORDINATORS, PACKAGE, _RecordedGateway, _snapshot, loaded_entry

ABSENCE = REPLIES["without_instance"]
STATES = ("undeclared", "waiting", "stopped")
DEVICES = "coordinator_devices.QUERY_EXTENDED_V3"


def _documents() -> dict[str, str]:
    documents = {}
    for name in ABSENCE["stopped"]:
        module, constant = name.split(".")
        documents[getattr(importlib.import_module(f"{PACKAGE}.{module}"), constant)] = name
    return documents


def _withdrawn(members: dict) -> dict:
    members = deepcopy(members)
    for entry in members["tree_list"]["entries"]:
        for kind in ("method", "stream"):
            if entry[kind]:
                entry[kind]["descriptor"]["withdrawn"] = True
    return members


class _Gateway(_RecordedGateway):
    """A gateway whose eBUS instance is ``running`` or in one of ``STATES``."""

    def __init__(self, stage: str, state: str) -> None:
        super().__init__(stage, "view")
        self.state = state
        self._names = _documents()

    async def query(self, document: str, variables: dict | None = None) -> Any:
        if "tree_list" not in document or self.state == "running":
            return await super().query(document, variables)
        if variables is None:
            entries = [{"node": None}]
            return {"tree_list": {"entries": entries}} if self.state == "undeclared" else REPLIES["instances"]
        return {"tree_list": {"entries": []}} if self.state == "waiting" else _withdrawn(REPLIES["members"])

    async def execute(self, query: str, _variables: object = None) -> Any:
        if self.state == "running":
            return await super().execute(query)
        if "__schema" in query:
            schema = await super().execute(query)
            return schema if self.state == "stopped" else without_path(schema, VIEW)
        name = self._names.get(query)
        reply = ABSENCE["stopped"].get(name, {"errors": [{"message": "synthetic"}]})
        if self.state != "stopped" and VIEW in query:
            reply = {"errors": [{"message": ABSENCE["rejection"]}]}
        if reply.get("errors"):
            raise importlib.import_module(f"{PACKAGE}.graphql").GraphQLResponseError(reply["errors"])
        return deepcopy(reply["data"])


class _FormerGateway(_RecordedGateway):
    """The former root fields without an eBUS instance, read by this integration's documents."""

    async def execute(self, query: str, _variables: object = None) -> Any:
        if "__schema" in query:
            return await super().execute(query)
        name = _documents().get(query)
        return {"devices": []} if name == DEVICES else deepcopy(ABSENCE["former"].get(name, {}))


@contextmanager
def _loaded(state: str, gateway_class: type = _Gateway) -> Iterator[SimpleNamespace]:
    """One entry that is set up in ``state``, with its reload requests."""
    with loaded_entry("complete", state, gateway_class) as loaded:
        reloads: list[str] = []
        original: Callable = loaded.hass.config_entries.async_reload

        def reload(entry_id: str) -> Any:
            reloads.append(entry_id)
            return original(entry_id)

        loaded.hass.config_entries.async_reload = reload
        loaded.reloads = reloads
        loaded.coordinators = loaded.entry.runtime_data.coordinators
        yield loaded


def _data(loaded: SimpleNamespace) -> dict[str, Any]:
    return {name: deepcopy(getattr(loaded.coordinators, name).data) for name in COORDINATORS}


def _poll(loaded: SimpleNamespace) -> set[str]:
    """Poll every coordinator as Home Assistant does and return the ones that failed."""
    failed = set()
    update_failed = importlib.import_module("homeassistant.helpers.update_coordinator").UpdateFailed
    for name in COORDINATORS:
        coordinator = getattr(loaded.coordinators, name)
        try:
            coordinator.data = asyncio.run(coordinator._async_update_data())
        except update_failed:
            failed.add(name)
    listeners = loaded.entry.runtime_data.listeners.listeners
    for part in ("status", "device", "semantic", "circuit", "radio", "fm5"):
        getattr(listeners, f"handle_{part}_update")()
    return failed


@pytest.mark.parametrize("state", STATES)
def test_setup_completes_without_the_instance(state: str) -> None:
    """Varied: the state. Every coordinator holds what the former empty answers gave.

    A setup that refuses the missing view, a coordinator whose first read fails, and a rule
    that takes a listed node or a withdrawn method for a started instance fail one state.
    """
    with _loaded("old", _FormerGateway) as former:
        expected = _data(former)
    with _loaded(state) as loaded:
        first = _data(loaded)
        assert _poll(loaded) == set()
        second = _data(loaded)
        assert loaded.reloads == []
        assert loaded.entry.runtime_data.semantic_snapshot_attached is True
        unique_ids = {entity._attr_unique_id for entity in loaded.entities["sensor"]}
        assert {"daemon-entry-1-status", "adapter-entry-1-status"} <= unique_ids
        assert loaded.download["gateway"] == ABSENCE["stopped"]["coordinator_status.QUERY_STATUS_MINIMAL"]["data"]
    if state != "stopped":
        # The shorter status document does not select the bus address of the daemon.
        assert expected["status_coordinator"]["daemon"].pop("initiator_address") == ""
    assert expected["device_coordinator"] == []
    assert first == expected
    assert second == expected


@pytest.mark.parametrize("state", STATES)
def test_the_next_poll_after_the_instance_appears_loads_its_data(state: str) -> None:
    """Varied: the state before. The filled device list reloads the entry once.

    A device coordinator that stops polling, or a recorded absence that outlives the reload,
    fails.
    """
    expected = _snapshot("complete", "view")["coordinators"]
    with _loaded(state) as loaded:
        loaded.gateway.state = "running"
        _poll(loaded)
        assert loaded.coordinators.device_coordinator.data == expected["device_coordinator"]
        assert loaded.reloads == ["entry-1"]
        setup = importlib.import_module(f"{PACKAGE}.entry_setup").async_setup_entry
        assert asyncio.run(setup(loaded.hass, loaded.entry)) is True
        loaded.coordinators = loaded.entry.runtime_data.coordinators
        assert _data(loaded) == expected


@pytest.mark.parametrize("state", STATES)
def test_only_the_ebus_data_is_affected_when_the_instance_leaves(state: str) -> None:
    """Varied: the state after. The daemon and adapter status is read, and nothing reloads.

    A status read that fails with the eBUS admission, or an emptied zone list or module mode
    that reloads the entry, fails.
    """
    with _loaded("running") as loaded:
        before = _data(loaded)
        loaded.gateway.state = state
        for _ in range(5):
            failed = _poll(loaded)
            assert "status_coordinator" not in failed
            assert {"device_coordinator", "fm5_coordinator", "semantic_coordinator"} <= failed
        after = _data(loaded)
        assert loaded.reloads == []
        for name in ("device_coordinator", "fm5_coordinator", "semantic_coordinator"):
            assert after[name] == before[name], name
        status = ABSENCE["former"]["coordinator_status.QUERY_STATUS"]
        assert after["status_coordinator"]["daemon"]["status"] == status["daemon_status"]["status"]
        assert after["status_coordinator"]["adapter"] == status["adapter_status"]
        assert after["status_coordinator"]["admission"]["trusted"] is False

        loaded.gateway.state = "running"
        assert _poll(loaded) == set()
        assert loaded.reloads == []
        assert _data(loaded) == before
