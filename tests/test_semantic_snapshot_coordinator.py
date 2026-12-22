"""M32 synthetic snapshot/lifecycle acceptance with explicit completion barriers."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime_fixtures import attach_runtime
from custom_components.helianthus import DOMAIN, entry_cleanup
from custom_components.helianthus.entry_cleanup import EntryResources
from custom_components.helianthus.graph_read import RESOURCE_QUERY, GraphReadError
from custom_components.helianthus.semantic_snapshot import SEMANTIC_SNAPSHOT_QUERY
from custom_components.helianthus.semantic_snapshot_coordinator import (
    SemanticSnapshotCoordinator,
    async_setup_semantic_snapshot,
)
from semantic_graph_fixtures import Graph, digest


def owned_runtime(configured, fields, releases):
    """Attach a runtime whose resources own ``releases`` (name, release), in acquisition order."""
    runtime = attach_runtime(configured, fields)
    runtime.resources = EntryResources(configured.entry_id)
    for name, release in releases:
        runtime.resources.own(name, release)
    return runtime


def entry(data=None, options=None):
    return SimpleNamespace(entry_id="synthetic-entry", data=data or {}, options=options or {})


def hass():
    return SimpleNamespace(
        async_create_task=asyncio.create_task,
        async_create_background_task=lambda coro, name: asyncio.create_task(coro, name=name),
    )


def unavailable(*ids):
    return {"semantic_snapshot": {"assets": [
        {"asset_id": aid, "snapshot": None, "evaluation": None,
         "projection": None, "selections": [],
         "unavailable_reason": "semantic.read.reason.asset_unknown"}
        for aid in ids
    ]}}


_INTROSPECTION_RESPONSE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "gateway_query_schema_introspection.json")
    .read_text(encoding="utf-8")
)["response"]


class Client:
    """Serve one payload and the graph documents that list its assets."""

    def __init__(self, payload):
        self.payload = payload
        self.calls = []
        self.listings = 0
        self.catalogs = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.finished = asyncio.Event()
        self.schema = _INTROSPECTION_RESPONSE

    async def execute(self, query, variables=None):
        graph = Graph([]).answer(query) if isinstance(query, str) else None
        if graph is None:
            self.calls.append((query, variables))
        else:
            self.listings += "semantic_resources" in graph
            self.catalogs += "semantic_element_catalog" in graph
        self.entered.set()
        try:
            await self.release.wait()
            if isinstance(query, str) and "__schema" in query:
                return self.schema
            if isinstance(self.payload, Exception):
                raise self.payload
            if graph is not None:
                return Graph(self.payload["semantic_snapshot"]["assets"]).answer(query, variables)
            return self.payload
        finally:
            self.finished.set()


def test_whole_snapshot_once_retention_failure_and_recovery():
    async def exercise():
        ids = ("asset:a", "asset:b")
        client = Client(unavailable(*ids))
        coordinator = SemanticSnapshotCoordinator(hass(), client)
        seen = []
        coordinator.async_add_listener(lambda: seen.append(
            (coordinator.data, coordinator.last_update_success)))
        await coordinator.async_request_refresh()
        retained = coordinator.data
        assert seen == [(retained, True)]
        assert tuple(a["asset_id"] for a in retained.assets) == ids
        assert client.calls == [(SEMANTIC_SNAPSHOT_QUERY, {"asset_ids": list(ids)})]
        assert (client.listings, client.catalogs) == (1, 1)
        # A valid first sibling cannot leak out of a malformed whole response.
        client.payload = unavailable(*ids)
        client.payload["semantic_snapshot"]["assets"][1]["snapshot"] = {}
        await coordinator.async_request_refresh()
        assert coordinator.data is retained
        assert seen == [(retained, True), (retained, False)]
        client.payload = RuntimeError("synthetic server detail")
        await coordinator.async_request_refresh()
        assert coordinator.data is retained and not coordinator.last_update_success
        assert coordinator.last_exception is client.payload
        client.payload = unavailable(*ids)
        await coordinator.async_request_refresh()
        assert len(seen) == 4 and seen[-1][1] is True
        # Every refresh lists the cut; an unchanged catalog digest is not read again.
        assert (client.listings, client.catalogs) == (4, 1)
        assert coordinator.last_exception is None
        await coordinator.async_close()
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_overlapping_refresh_requests_share_one_query_and_notification():
    async def exercise():
        client = Client(unavailable("a"))
        client.release.clear()
        coordinator = SemanticSnapshotCoordinator(hass(), client)
        seen = []
        coordinator.async_add_listener(lambda: seen.append(coordinator.data))
        first = asyncio.create_task(coordinator.async_request_refresh())
        await client.entered.wait()
        second_entered = asyncio.Event()
        async def second_request():
            second_entered.set()
            await coordinator.async_request_refresh()
        second = asyncio.create_task(second_request())
        await second_entered.wait()
        client.release.set()
        await asyncio.gather(first, second)
        assert len(client.calls) == len(seen) == 1
        await coordinator.async_close()
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_start_restart_and_unload_join_tasks_and_preserve_other_entry():
    async def exercise():
        client = Client(unavailable("a"))
        ha = hass()
        configured = entry()
        coordinator = await async_setup_semantic_snapshot(ha, client)
        poll = coordinator._poll_task
        await coordinator.async_start()
        assert coordinator._poll_task is poll and len(client.calls) == 1
        retained = coordinator.data
        client.entered.clear()
        client.finished.clear()
        client.release.clear()
        refresh = asyncio.create_task(coordinator.async_request_refresh())
        await client.entered.wait()
        results = iter((False, True))
        async def unload_platforms(*args):
            return next(results)
        order = []
        def boundary(name):
            async def close():
                assert coordinator._closed
                assert coordinator._poll_task is coordinator._refresh_task is None
                order.append(name)
            return SimpleNamespace(async_close=close)
        boundaries = {name + "_m2m_boundary": boundary(name) for name in ("pv", "storage", "evse")}
        runtime = owned_runtime(
            configured, {"semantic_snapshot_coordinator": coordinator, **boundaries},
            [*((name, value.async_close) for name, value in boundaries.items()),
             ("semantic snapshot coordinator", coordinator.async_close)])
        other = SimpleNamespace(entry_id="other")
        other_runtime = attach_runtime(other, {"semantic_snapshot_coordinator": object()})
        ha.data = {DOMAIN: {}}
        ha.config_entries = SimpleNamespace(async_unload_platforms=unload_platforms)
        assert not await entry_cleanup.async_unload_entry(ha, configured)
        assert not poll.done() and not refresh.done()
        assert await entry_cleanup.async_unload_entry(ha, configured)
        await asyncio.gather(refresh, return_exceptions=True)
        assert client.finished.is_set() and poll.done()
        assert coordinator._refresh_task is coordinator._poll_task is None
        assert not coordinator.last_update_success and coordinator.data is retained
        # The snapshot coordinator was acquired last and is released first.
        assert order == ["evse", "storage", "pv"]
        assert configured.runtime_data is runtime and other.runtime_data is other_runtime
        assert ha.data[DOMAIN] == {}
        # Restart after joined teardown creates one new owner, no old read survives.
        client.release.set()
        await coordinator.async_start()
        assert coordinator._poll_task is not poll
        assert coordinator.last_update_success and client.listings == 3
        await coordinator.async_close()
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_one_poll_timer_refreshes_once_per_release(monkeypatch):
    async def exercise():
        import custom_components.helianthus.semantic_snapshot_coordinator as module
        timer_entered = asyncio.Event()
        tick = asyncio.Event()
        intervals = []
        async def wait_interval(interval):
            intervals.append(interval)
            timer_entered.set()
            await tick.wait()
            tick.clear()
        monkeypatch.setattr(module.asyncio, "sleep", wait_interval)
        client = Client(unavailable("a"))
        coordinator = SemanticSnapshotCoordinator(hass(), client, 19)
        updated = asyncio.Event()
        notifications = []
        def listener():
            notifications.append(coordinator.data)
            updated.set()
        coordinator.async_add_listener(listener)
        await coordinator.async_start()
        await timer_entered.wait()
        assert intervals == [19] and len(client.calls) == 1
        updated.clear()
        timer_entered.clear()
        tick.set()
        await updated.wait()
        assert len(client.calls) == len(notifications) == 2
        await timer_entered.wait()
        assert intervals == [19, 19]
        poll = coordinator._poll_task
        await coordinator.async_close()
        assert poll.done()
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_cancelled_start_joins_the_initial_read():
    async def exercise():
        client = Client(unavailable("a"))
        client.release.clear()
        coordinator = SemanticSnapshotCoordinator(hass(), client)
        start = asyncio.create_task(coordinator.async_start())
        await client.entered.wait()
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        assert client.finished.is_set()
        assert coordinator._refresh_task is coordinator._poll_task is None
        assert coordinator.data is None and not coordinator.last_update_success
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_five_pack_value_quality_and_evaluation_published_together():
    from test_semantic_snapshot_client import PACKS, response
    async def exercise():
        client = Client(response())
        coordinator = SemanticSnapshotCoordinator(hass(), client)
        seen = []
        coordinator.async_add_listener(lambda: seen.append(coordinator.data))
        await coordinator.async_request_refresh()
        assert len(client.calls) == len(seen) == 1
        assert seen[0] is coordinator.data
        assert [asset["asset_id"] for asset in coordinator.data.assets] == ["asset:" + pack for pack in PACKS]
        for asset in coordinator.data.assets:
            candidate = asset["snapshot"]["facts"][0]["candidates"][0]
            assert candidate["quality"]["qualification"] == "candidate"
            assert candidate["quality"]["promotion"] == "unpromoted"
            assert asset["evaluation"]["facts"][0]["freshness"] == "stale"
            assert asset["projection"]["dispositions"][0]["outcome"] == "withheld"
        # Successful transport/read does not promote or admit any candidate.
        assert coordinator.last_update_success
        await coordinator.async_close()
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


@pytest.mark.parametrize("field, change", [
    ("semantic_lens", lambda record: record["cut"].update(cut_id=digest("other cut"))),
    ("semantic_lens", lambda record: record.update(catalog=digest("other catalog"))),
    ("semantic_element_catalog", lambda record: record.update(digest=digest("other catalog"))),
])
def test_documents_of_another_cut_or_catalog_fail_the_update_and_keep_the_state(field, change):
    """Fields varied: the lens cut ID, the lens catalog digest and the digest of the catalog itself."""
    class OtherCut(Client):
        changed = False

        async def execute(self, query, variables=None):
            reply = await super().execute(query, variables)
            if self.changed and field in reply:
                record = json.loads(reply[field])
                change(record)
                return {field: json.dumps(record)}
            return reply

    async def exercise():
        client = OtherCut(unavailable("asset:a"))
        client.changed = True
        coordinator = SemanticSnapshotCoordinator(hass(), client)
        await coordinator.async_request_refresh()
        assert not coordinator.last_update_success and coordinator.data is None
        assert isinstance(coordinator.last_exception, GraphReadError)
        client.changed = False
        await coordinator.async_request_refresh()
        assert coordinator.last_update_success and coordinator.data is not None
        await coordinator.async_close()
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


MOVING, STILL = "asset:pv", "asset:storage"


def published(asset_id, number):
    """One cut of an asset: its snapshot ID and its reading both follow ``number``.

    The reading is 30 seconds old in the cut and has a retention of 100 seconds.
    """
    from test_semantic_snapshot_sensors import ROWS, readable

    row, = [row for row in ROWS if "asset:" + row[0] == asset_id]
    record = readable(*row, number=str(number), exponent=0)
    for member in ("snapshot", "evaluation", "projection"):
        record[member]["snapshot_id"] = digest(f"{asset_id} {number}")
    record["snapshot"]["facts"][0]["candidates"][0]["freshness_policy"]["retain_for_ns"] = str(100 * 10**9)
    record["evaluation"]["context"]["evaluate_monotonic"]["nanoseconds"] = str(30 * 10**9)
    return record


class Publishing:
    """Serve each lens at the listed cut and each detail as it is now.

    ``pending`` holds what is published after the next listings, one batch of
    records for each listing. Before the second listing of an update,
    ``leaving`` leaves the cut, and ``failure`` is raised instead of a reply.
    """

    def __init__(self, *records):
        self.now = {record["asset_id"]: record for record in records}
        self.pending, self.not_included = [], ()
        self.leaving = self.failure = None
        self.listings, self.details = 0, []

    async def execute(self, query, variables=None):
        if query == RESOURCE_QUERY:
            if self.failure is not None and self.listings:
                raise self.failure
            if self.leaving is not None and self.listings:
                del self.now[self.leaving]
                self.not_included = ((self.leaving, "source_unavailable"),)
            self.listings += 1
            self.cut = Graph(list(self.now.values()), not_included=self.not_included)
            reply = self.cut.answer(query, variables)
            for record in self.pending.pop(0) if self.pending else ():
                self.now[record["asset_id"]] = record
            return reply
        reply = self.cut.answer(query, variables)
        if reply is not None:
            return reply
        self.details.append(variables["asset_ids"])
        return {"semantic_snapshot": {"assets": [self.now[asset_id] for asset_id in variables["asset_ids"]]}}

    def update(self, coordinator, *pending):
        """Run one update during which the batches of ``pending`` are published."""
        self.pending, self.listings, self.details = list(pending), 0, []
        asyncio.run(asyncio.wait_for(coordinator.async_request_refresh(), 5))
        assert coordinator.last_update_success, coordinator.last_exception


@pytest.fixture
def clock(monkeypatch):
    """The monotonic seconds that the consumer reads."""
    from custom_components.helianthus import semantic_snapshot_coordinator as module

    now = SimpleNamespace(seconds=1000.0)
    monkeypatch.setattr(module, "monotonic", lambda: now.seconds)
    return now


def discovered(client, *pending):
    """Set up the sensor platform and return the state of each sensor by asset ID."""
    from test_semantic_snapshot_sensors import _FakeCoordinator, _FakeEntry, _FakeHass, sensor_platform, shared

    ha = _FakeHass()
    ha.async_create_task = asyncio.create_task
    coordinator = SemanticSnapshotCoordinator(ha, client)
    client.update(coordinator, *pending)
    entities = []
    asyncio.run(sensor_platform.async_setup_entry(ha, _FakeEntry("entry-1", {
        "device_coordinator": _FakeCoordinator([]), "status_coordinator": _FakeCoordinator({}),
        "semantic_snapshot_coordinator": coordinator}), entities.extend))
    return coordinator, lambda: {sensor._asset_id: sensor.native_value for sensor in shared(entities)}


@pytest.mark.usefixtures("sensor_setup_loaded")
def test_an_asset_that_publishes_during_a_read_is_read_again_in_the_same_update():
    client = Publishing(published(MOVING, 1), published(STILL, 1))
    coordinator, values = discovered(client)
    assert values() == {MOVING: 1, STILL: 1}
    assert (client.listings, client.details) == (1, [[MOVING, STILL]])
    client.now[STILL] = published(STILL, 2)
    client.update(coordinator, [published(MOVING, 2)])
    assert values() == {MOVING: 2, STILL: 2}
    # Only the asset that advanced has a second detail read, at the new listing.
    assert (client.listings, client.details) == (2, [[MOVING, STILL], [MOVING]])
    assert dict(coordinator.data.listing.members)[MOVING] == digest(f"{MOVING} 2")
    assert coordinator.data.kept == frozenset()


@pytest.mark.usefixtures("sensor_setup_loaded")
def test_an_asset_that_advances_again_keeps_its_last_cut_until_the_retention_of_the_reading(clock):
    """The kept cut was read at 1000 seconds, so its reading is retained for 70 seconds more."""
    client = Publishing(published(MOVING, 1), published(STILL, 1))
    coordinator, values = discovered(client)
    number = 1
    for elapsed, expected in ((60, 1), (70, 1), (71, None)):
        clock.seconds = 1000.0 + elapsed
        client.now[STILL] = published(STILL, number + 1)
        client.update(coordinator, [published(MOVING, number + 1)], [published(MOVING, number + 2)])
        number += 2
        # The values of the cuts that were not settled are never shown.
        assert values() == {MOVING: expected, STILL: number - 1}
        assert client.listings == 2 and coordinator.data.kept == {MOVING}
    kept, = [asset for asset in coordinator.data.assets if asset["asset_id"] == MOVING]
    assert kept["snapshot"]["snapshot_id"] == digest(f"{MOVING} 1")
    client.update(coordinator)
    assert values() == {MOVING: number, STILL: number - 1} and coordinator.data.kept == frozenset()


@pytest.mark.usefixtures("sensor_setup_loaded")
def test_an_asset_that_never_settles_on_the_first_read_is_left_out_until_it_settles():
    client = Publishing(published(MOVING, 1), published(STILL, 1))
    coordinator, values = discovered(client, [published(MOVING, 2)], [published(MOVING, 3)])
    assert values() == {STILL: 1} and coordinator.supported is True
    assert [asset["asset_id"] for asset in coordinator.data.assets] == [STILL]
    client.update(coordinator)
    assert values() == {MOVING: 3, STILL: 1}


@pytest.mark.usefixtures("sensor_setup_loaded")
def test_a_failed_second_read_keeps_the_settled_assets():
    client = Publishing(published(MOVING, 1), published(STILL, 1))
    coordinator, values = discovered(client)
    client.now[STILL] = published(STILL, 2)
    client.failure = RuntimeError("synthetic read failure")
    client.update(coordinator, [published(MOVING, 2)])
    assert values() == {MOVING: 1, STILL: 2}


@pytest.mark.usefixtures("sensor_setup_loaded")
def test_an_asset_that_the_second_listing_does_not_include_is_not_kept():
    client = Publishing(published(MOVING, 1), published(STILL, 1))
    coordinator, values = discovered(client)
    client.leaving = MOVING
    client.update(coordinator, [published(MOVING, 2)])
    assert values() == {MOVING: None, STILL: 1}
    assert coordinator.data.listing.not_included == ((MOVING, "source_unavailable"),)


@pytest.mark.parametrize("initial_success", [False, True])
@pytest.mark.parametrize("missing", ["semantic_snapshot", "assets", None])
def test_graphql_support_state_and_poll_suppression(monkeypatch, caplog, initial_success, missing):
    from custom_components.helianthus import semantic_snapshot_coordinator as module
    from custom_components.helianthus.graphql import GraphQLResponseError

    async def exercise():
        timer = asyncio.Event()
        tick = asyncio.Event()
        async def wait_interval(_interval):
            timer.set()
            await tick.wait()
            tick.clear()
        monkeypatch.setattr(module.asyncio, "sleep", wait_interval)
        error = GraphQLResponseError([{"message": (
            f'Cannot query field "{missing}" on type "Query".' if missing
            else "synthetic execution failure") }])
        client = Client(unavailable("a") if initial_success else error)
        coordinator = SemanticSnapshotCoordinator(hass(), client)
        updated = asyncio.Event()
        coordinator.async_add_listener(updated.set)
        await coordinator.async_start()
        retained = coordinator.data
        client.payload = error
        if coordinator._poll_task is not None:
            await timer.wait()
            timer.clear()
            updated.clear()
            tick.set()
            await updated.wait()
        expected = True if initial_success else None
        assert coordinator.supported is expected
        assert not coordinator.last_update_success
        assert coordinator.last_exception is error
        assert coordinator.last_exception.errors is error.errors
        assert coordinator.data is retained
        reads = client.listings
        if expected is False:
            if coordinator._poll_task is not None:
                await coordinator._poll_task
                assert coordinator._poll_task.done()
            for _ in range(3):
                await coordinator.async_request_refresh()
            assert client.listings == reads
        else:
            for _ in range(3):
                await timer.wait()
                timer.clear()
                updated.clear()
                tick.set()
                await updated.wait()
            assert client.listings == reads + 3
            client.payload = unavailable("a")
            await coordinator.async_request_refresh()
            assert coordinator.supported is True and coordinator.last_update_success
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        await coordinator.async_close()
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


@pytest.mark.parametrize("root", [
    "semantic_resources", "semantic_lens", "semantic_element_catalog", "semantic_snapshot"])
def test_a_missing_root_does_not_read(caplog, root):
    """Each root of the read, removed alone, leaves the consumer unsupported.

    Sending a read, logging more than one warning, or omitting the path from
    that warning fails this test. A later refresh does not read or warn again.
    """
    from test_coordinator_status import without_path
    from custom_components.helianthus.gateway_capabilities import capabilities_from_introspection

    capabilities = capabilities_from_introspection(
        without_path(_INTROSPECTION_RESPONSE, root)
    )
    assert root not in capabilities.paths

    async def exercise():
        client = Client(unavailable("a"))
        coordinator = SemanticSnapshotCoordinator(hass(), client)
        coordinator._capabilities = capabilities
        caplog.set_level(
            logging.WARNING,
            logger="custom_components.helianthus.semantic_snapshot_coordinator",
        )
        await coordinator.async_request_refresh()
        await coordinator.async_request_refresh()
        assert client.calls == [] and client.listings == 0
        assert coordinator.supported is False
        assert coordinator.data is None
        assert coordinator.last_exception is None
        assert not coordinator.last_update_success
        records = [
            record for record in caplog.records
            if record.name == "custom_components.helianthus.semantic_snapshot_coordinator"
        ]
        assert len(records) == 1
        message = records[0].getMessage()
        prefix = (
            "Helianthus semantic snapshot domain is unavailable for this connection; "
            "unsupported path "
        )
        assert message.startswith(prefix)
        assert message.removeprefix(prefix) == root
        await coordinator.async_close()

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


COORDINATOR_MODULES = (
    ("coordinator_adapter_info", "HelianthusAdapterInfoCoordinator"),
    ("coordinator_boiler", "HelianthusBoilerCoordinator"),
    ("coordinator_circuits", "HelianthusCircuitCoordinator"),
    ("coordinator_devices", "HelianthusCoordinator"),
    ("coordinator_energy", "HelianthusEnergyCoordinator"),
    ("coordinator_fm5", "HelianthusFM5Coordinator"),
    ("coordinator_radio", "HelianthusRadioDeviceCoordinator"),
    ("coordinator_schedules", "HelianthusScheduleCoordinator"),
    ("coordinator_semantic", "HelianthusSemanticCoordinator"),
    ("coordinator_status", "HelianthusStatusCoordinator"),
    ("coordinator_system", "HelianthusSystemCoordinator"),
)


def _install_coordinator_doubles(install, coordinator_class):
    """Replace every domain coordinator module by one serving ``coordinator_class``."""
    for module_name, class_name in COORDINATOR_MODULES:
        install(f"custom_components.helianthus.{module_name}", **{class_name: coordinator_class})


@pytest.fixture
def sensor_setup_loaded():
    """Load the on-demand sensor setup module while the full Home Assistant doubles are in place."""
    importlib.import_module("test_semantic_snapshot_sensors")
    return importlib.import_module("custom_components.helianthus.sensor_setup")


def _snapshot_publication_client(readable_snapshot, readable):
    """Build the publication client: a readable snapshot, or a schema without the root."""
    from test_coordinator_status import without_path
    from test_semantic_snapshot_sensors import ROWS

    client = Client(unavailable("a"))
    if readable_snapshot:
        client.payload = {"semantic_snapshot": {"assets": [readable(*ROWS[0])]}}
    else:
        client.schema = without_path(_INTROSPECTION_RESPONSE, "semantic_snapshot")
    return client


@pytest.mark.parametrize("readable_snapshot", [False, True])
@pytest.mark.usefixtures("sensor_setup_loaded")
def test_entry_setup_publication_unload_and_fresh_setup(monkeypatch, readable_snapshot):
    """Execute the real setup function with fake HA registries and legacy owners."""
    import sys
    from types import ModuleType
    from unittest.mock import AsyncMock
    from custom_components.helianthus import entry_ownership, entry_setup
    from custom_components.helianthus import graphql, identity
    from test_semantic_snapshot_sensors import ROWS, readable, shared, sensor_platform
    from decimal import Decimal

    def install(name, **attrs):
        mod = ModuleType(name)
        mod.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, mod)
        parent, _, child = name.rpartition(".")
        if parent in sys.modules:
            monkeypatch.setattr(sys.modules[parent], child, mod, raising=False)
        return mod

    # Stub only external HA services and independent owners, never the shared path.
    install("homeassistant.core", callback=lambda fn: fn)
    registry = SimpleNamespace(entities={}, devices={},
                               async_get_or_create=lambda **kw: SimpleNamespace(id="synthetic-device"))
    dr = install("homeassistant.helpers.device_registry", async_get=lambda ha: registry,
                 async_entries_for_config_entry=lambda *args: [])
    er = install("homeassistant.helpers.entity_registry", async_get=lambda ha: registry,
                 async_entries_for_config_entry=lambda *args: [])
    install("homeassistant.helpers", device_registry=dr, entity_registry=er)
    install("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda ha: object())
    install("homeassistant.helpers.event", async_track_state_change_event=lambda *args: lambda: None)
    install("homeassistant.const", CONF_HOST="host", CONF_PORT="port", CONF_SCAN_INTERVAL="scan_interval")

    class LegacyCoordinator:
        def __init__(self, *args):
            self.data = {}
        async def async_config_entry_first_refresh(self):
            pass
        def async_add_listener(self, *args):
            return lambda: None

    # Module doubles keep this test independent of HA's DataUpdateCoordinator.
    _install_coordinator_doubles(install, LegacyCoordinator)
    install("custom_components.helianthus.subscriptions", start_subscriptions=AsyncMock())
    for family in ("pv", "storage", "evse"):
        install(f"custom_components.helianthus.{family}_m2m", **{
            f"async_setup_{family}_m2m_boundary": AsyncMock(return_value=None),
            f"{family}_m2m_option_signature": lambda options: (),
        })
    admin = SimpleNamespace(lifecycle=SimpleNamespace(clear=lambda: None, action_broker=object()))
    install("custom_components.helianthus.entry_services",
            async_setup_optional_eebus_admin_service=AsyncMock(return_value=(admin, None, False)))
    monkeypatch.setattr(entry_ownership, "async_sanitize_legacy_eebus_admin_entry", AsyncMock())
    monkeypatch.setattr(identity, "verify_gateway_identity", AsyncMock(side_effect=ValueError()))

    async def exercise():
        configured = entry(data={"host": "synthetic.invalid", "port": 1},
                           options={"use_subscriptions": False, "scan_interval": 17})
        configured.unique_id = None
        client = _snapshot_publication_client(readable_snapshot, readable)
        monkeypatch.setattr(graphql, "GraphQLClient", lambda **kw: client)
        tracked = []
        def create_task(coro):
            task = asyncio.create_task(coro)
            tracked.append(task)
            return task
        forwarded = []
        entities = []
        async def forward(entry, platforms):
            runtime = entry.runtime_data
            assert not runtime.semantic_snapshot_attached
            forwarded.append(tuple(platforms))
            await sensor_platform.async_setup_entry(ha, entry, entities.extend)
            assert shared(entities) == []
        def update(entry, **kw):
            entry.__dict__.update(kw)
        ha = SimpleNamespace(data={}, async_create_task=create_task,
            async_create_background_task=lambda coro, name: asyncio.create_task(coro, name=name),
            config_entries=SimpleNamespace(
            async_entries=lambda domain: [configured], async_update_entry=update,
            async_forward_entry_setups=forward, async_unload_platforms=AsyncMock(return_value=True)))
        assert await entry_setup.async_setup_entry(ha, configured)
        first = configured.runtime_data.semantic_snapshot_coordinator
        assert first.client is client and first.supported is readable_snapshot
        assert first.update_interval == 17 and len(client.calls) == (2 if readable_snapshot else 1)
        assert configured.runtime_data.semantic_snapshot_sensors_setup is None
        if readable_snapshot:
            sensor, = shared(entities)
            assert sensor.available and sensor.native_value == Decimal("12.5")
            client.payload = {"semantic_snapshot": {"assets": [
                readable(*ROWS[0], number="0", exponent=0)]}}
            await first.async_request_refresh()
            assert shared(entities) == [sensor]
            assert sensor.available and sensor.native_value == Decimal(0)
        else:
            assert shared(entities) == []
        assert all(task.done() for task in tracked)
        assert await entry_cleanup.async_unload_entry(ha, configured)
        del configured.runtime_data  # Home Assistant discards it after the unload
        assert first._closed and first._refresh_task is first._poll_task is None
        entities.clear()
        client.payload = unavailable("asset:pv" if readable_snapshot else "a")
        client.schema = _INTROSPECTION_RESPONSE
        assert await entry_setup.async_setup_entry(ha, configured)
        second = configured.runtime_data.semantic_snapshot_coordinator
        assert second is not first and second.supported is True
        assert len(client.calls) == (5 if readable_snapshot else 3) and len(forwarded) == 2
        # HA waits only for tracked finite work; the poll must not be in this set.
        await asyncio.gather(*tracked)
        assert second._poll_task not in tracked and not second._poll_task.done()
        assert await entry_cleanup.async_unload_entry(ha, configured)
        assert second._closed and second._poll_task is second._refresh_task is None
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


@pytest.mark.parametrize("services_registered", [False, True])
def test_snapshot_joined_despite_admin_teardown_failure(monkeypatch, services_registered):
    async def exercise():
        from unittest.mock import AsyncMock

        ha = hass()
        configured = entry()
        client = Client(unavailable("a"))
        coordinator = await async_setup_semantic_snapshot(ha, client)
        poll = coordinator._poll_task
        client.entered.clear()
        client.finished.clear()
        client.release.clear()
        refresh = asyncio.create_task(coordinator.async_request_refresh())
        await client.entered.wait()
        read = coordinator._refresh_task
        error = RuntimeError("synthetic admin teardown failure")
        close_admin = AsyncMock(side_effect=error)
        unregistered = []
        session = object()
        releases = [("eeBUS admin session", lambda: close_admin(session))]
        if services_registered:
            releases.append(("eeBUS admin services", lambda: unregistered.append(session)))
        releases.append(("semantic snapshot coordinator", coordinator.async_close))
        runtime = owned_runtime(configured, {
            "semantic_snapshot_coordinator": coordinator,
            "eebus_admin_session": session,
            "eebus_admin_services_registered": services_registered,
        }, releases)
        ha.data = {DOMAIN: {}}
        ha.config_entries = SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True))
        try:
            with pytest.raises(RuntimeError) as raised:
                await entry_cleanup.async_unload_entry(ha, configured)
            assert raised.value is error
            # A failed unload keeps the runtime; Home Assistant does not unload it again.
            assert configured.runtime_data is runtime
            assert coordinator._closed and poll.done() and read.done()
            assert client.finished.is_set()
            assert coordinator._poll_task is coordinator._refresh_task is None
            assert not coordinator.last_update_success
            close_admin.assert_awaited_once_with(session)
            assert unregistered == ([session] if services_registered else [])
        finally:
            await coordinator.async_close()
            await asyncio.gather(refresh, return_exceptions=True)
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


@pytest.mark.parametrize("failing_boundary", ["pv", "storage", "evse"])
def test_snapshot_closed_before_a_boundary_teardown_failure(failing_boundary):
    async def exercise():
        from unittest.mock import AsyncMock
        ha = hass()
        configured = entry()
        coordinator = await async_setup_semantic_snapshot(ha, Client(unavailable("a")))
        poll = coordinator._poll_task
        boundaries = {name + "_m2m_boundary": SimpleNamespace(async_close=AsyncMock(
            side_effect=RuntimeError("synthetic teardown failure") if name == failing_boundary else None
        )) for name in ("pv", "storage", "evse")}
        owned_runtime(
            configured, {"semantic_snapshot_coordinator": coordinator, **boundaries},
            [*((name, value.async_close) for name, value in boundaries.items()),
             ("semantic snapshot coordinator", coordinator.async_close)])
        ha.data = {DOMAIN: {}}
        ha.config_entries = SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True))
        with pytest.raises(RuntimeError, match="synthetic teardown failure"):
            await entry_cleanup.async_unload_entry(ha, configured)
        assert coordinator._closed and poll.done()
        assert coordinator._poll_task is coordinator._refresh_task is None
        # A failing boundary close does not keep the other boundaries open.
        for boundary in boundaries.values():
            boundary.async_close.assert_awaited_once_with()
    asyncio.run(asyncio.wait_for(exercise(), timeout=5))
