"""Entry setup on recorded gateway replies: the query view gives the former entities.

``fixtures/gateway_ebusreg_replies.json`` holds, for three stages of one synthetic
installation, the reply to each read document with the former root fields (``old``) and
with the query view (``view``). The whole entry setup runs on each: every coordinator,
every device and every platform. Coordinator data, device identifiers and each entity's
unique ID, unit, state class, device class and value must be equal.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from ebusreg_fixtures import (
    GATEWAY_ROOTS,
    REPLIES,
    VIEW,
    EbusListingClient,
    call_reply,
    load_subscriptions,
    member_call,
    subscription_message,
)
from test_climate_quickveto import _isolated_entity_modules

FIXTURES = Path(__file__).parent / "fixtures"
PACKAGE = "custom_components.helianthus"
PLATFORMS = (
    "binary_sensor", "calendar", "climate", "date", "fan", "number", "select", "sensor",
    "switch", "text", "valve", "water_heater",
)
COORDINATORS = (
    "adapter_info_coordinator", "boiler_coordinator", "circuit_coordinator", "device_coordinator",
    "energy_coordinator", "fm5_coordinator", "radio_coordinator", "schedule_coordinator",
    "semantic_coordinator", "status_coordinator", "system_coordinator",
)
ENTITY_FACTS = (
    "_attr_unique_id", "_attr_native_unit_of_measurement", "_attr_state_class", "_attr_device_class",
    "_attr_translation_key", "native_value", "is_on", "current_option", "options", "available",
    "extra_state_attributes", "current_temperature", "target_temperature", "hvac_mode", "hvac_action",
    "preset_mode", "current_operation", "native_min_value", "native_max_value",
)


class _Name(str):
    def __or__(self, other: object) -> _Name:
        return _Name(f"{self}|{other}")


class _Names(type):
    """A Home Assistant class whose unknown constants are their own dotted names."""

    def __getattr__(cls, name: str) -> _Name:
        if name.startswith("_") or not name.isupper():
            raise AttributeError(name)
        return _Name(f"{cls.__name__}.{name}")

    def __call__(cls, *args: object, **kwargs: object) -> Any:
        if cls.__name__.endswith("Feature"):
            return _Name(f"{cls.__name__}{args}")
        return super().__call__(*args, **kwargs)


class _HomeAssistantModule(ModuleType):
    __path__: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        base = Exception if name.endswith(("Error", "Failed", "NotReady")) else object
        value = _Name(name) if name.isupper() else (_Names if base is object else type)(name, (base,), {})
        setattr(self, name, value)
        return value


class _DataUpdateCoordinator:
    def __class_getitem__(cls, _item: object) -> type:
        return cls

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        self.data: Any = None
        self.last_update_success = True
        self.last_exception = None

    async def async_config_entry_first_refresh(self) -> None:
        self.data = await self._async_update_data()

    def async_add_listener(self, *_args: object):
        return lambda: None

    async def async_request_refresh(self) -> None:
        self.refreshes = getattr(self, "refreshes", 0) + 1

    def async_set_updated_data(self, data: object) -> None:
        self.data = data

    def async_update_listeners(self) -> None:
        return None


class _CoordinatorEntity(metaclass=_Names):
    def __class_getitem__(cls, _item: object) -> type:
        return cls

    def __init__(self, coordinator: _DataUpdateCoordinator, *_args: object) -> None:
        self.coordinator = coordinator

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


class _DeviceInfo(dict):
    pass


class _Registry:
    """Holds nothing at the start and records the created devices."""

    def __init__(self) -> None:
        self.devices: dict[str, SimpleNamespace] = {}
        self.entities: dict[str, SimpleNamespace] = {}

    def async_get_or_create(self, **facts: Any) -> SimpleNamespace:
        name = ",".join(sorted(token for _domain, token in facts["identifiers"]))
        device = self.devices.setdefault(name, SimpleNamespace(
            id=name, area_id=None, config_entries={"entry-1"}, manufacturer=None, model=None,
            serial_number=None, facts={}, **{"identifiers": set()}))
        device.identifiers |= set(facts["identifiers"])
        device.facts.update(facts)
        return device

    def async_update_device(self, device_id: str, **facts: Any) -> None:
        self.devices[device_id].facts.update(facts)

    def async_get(self, device_id: str) -> SimpleNamespace | None:
        return self.devices.get(device_id)

    def async_get_device(self, *, identifiers: set[tuple[str, str]]) -> SimpleNamespace | None:
        return next((device for device in self.devices.values() if device.identifiers & identifiers), None)


def _install_home_assistant(registry: _Registry) -> None:
    modules = {
        name: _HomeAssistantModule(name)
        for name in (
            "homeassistant", "homeassistant.components", "homeassistant.config_entries",
            "homeassistant.const", "homeassistant.core", "homeassistant.exceptions",
            "homeassistant.helpers", "homeassistant.helpers.aiohttp_client",
            "homeassistant.helpers.device_registry", "homeassistant.helpers.entity_platform",
            "homeassistant.helpers.entity_registry", "homeassistant.helpers.event",
            "homeassistant.helpers.update_coordinator", "homeassistant.util", "homeassistant.util.dt",
            "homeassistant.components.climate.const", "homeassistant.components.diagnostics",
            *(f"homeassistant.components.{platform}" for platform in PLATFORMS),
        )
    }
    helpers = "homeassistant.helpers"
    modules["homeassistant.const"].__dict__.update(
        ATTR_TEMPERATURE="temperature", CONF_HOST="host", CONF_PORT="port", CONF_SCAN_INTERVAL="scan_interval")
    modules["homeassistant.components.diagnostics"].async_redact_data = lambda data, _keys: data
    modules["homeassistant.core"].callback = lambda function: function
    modules["homeassistant.util.dt"].__dict__.update(
        now=lambda: datetime(2026, 1, 5, 12, tzinfo=timezone.utc),
        utcnow=lambda: datetime(2026, 1, 5, 12, tzinfo=timezone.utc))
    modules[f"{helpers}.update_coordinator"].__dict__.update(
        DataUpdateCoordinator=_DataUpdateCoordinator, CoordinatorEntity=_CoordinatorEntity)
    modules[f"{helpers}.device_registry"].__dict__.update(
        DeviceInfo=_DeviceInfo, async_get=lambda _hass: registry,
        async_entries_for_config_entry=lambda *_args: list(registry.devices.values()))
    modules[f"{helpers}.entity_registry"].__dict__.update(
        async_get=lambda _hass: registry, async_entries_for_config_entry=lambda *_args: [])
    modules[f"{helpers}.aiohttp_client"].async_get_clientsession = lambda _hass: object()
    modules[f"{helpers}.event"].async_track_state_change_event = lambda *_args: lambda: None
    for name, module in modules.items():
        sys.modules[name] = module
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(modules[parent], child, module)


class _RecordedGateway(EbusListingClient):
    """Answers each read document and each method call with its recorded reply."""

    def __init__(self, stage: str, form: str) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.refusal: str | None = None
        self.answered: set[str] = set()
        self._replies: dict[str, tuple[str, Any]] = {}
        # The status document is recorded once, with a populated bus store.
        for name, reply in {**REPLIES["reads"]["complete"], **REPLIES["reads"][stage]}.items():
            if name in REPLIES["reads"][stage] or "QUERY_STATUS" in name:
                module, constant = name.split(".")
                document = getattr(importlib.import_module(f"{PACKAGE}.{module}"), constant)
                self._replies[document] = (name, reply[form])

    async def execute(self, query: str, _variables: object = None) -> Any:
        if "__schema" in query:
            return json.loads(
                (FIXTURES / "gateway_query_schema_introspection.json").read_text(encoding="utf-8")
            )["response"]
        if query not in self._replies:
            return {}
        name, reply = self._replies[query]
        self.answered.add(name)
        return deepcopy(reply)

    async def query(self, document: str, variables: dict | None = None) -> Any:
        if document in self._replies or "tree_list" not in document:
            return await self.execute(document)
        return await super().query(document, variables)

    async def mutation(self, document: str, variables: dict) -> dict:
        """Answer the recorded call with these arguments, or the refusal that a test selects."""
        method, arguments = member_call(document, variables)
        self.calls.append((document.split("(")[0].split()[-1], method, arguments))
        recorded = next(
            call for call in REPLIES["calls"]
            if call["method"] == method and "input" not in call
            and (call["name"] == self.refusal if self.refusal else call["arguments"] == arguments)
        )
        return call_reply(recorded["result"], recorded["error"])


def _entity_facts(entity: Any) -> dict[str, Any]:
    facts = {"class": type(entity).__name__}
    for name in ENTITY_FACTS:
        value = getattr(entity, name, None)
        facts[name.removeprefix("_attr_")] = value() if callable(value) else value
    device = getattr(entity, "device_info", None) or getattr(entity, "_attr_device_info", None)
    facts["device_identifiers"] = sorted(token for _domain, token in (device or {}).get("identifiers", ()))
    return facts


@contextmanager
def loaded_entry(stage: str, form: str, gateway_class: Any = None) -> Iterator[SimpleNamespace]:
    """Set up one entry against the recorded gateway and every platform on it."""
    with _isolated_entity_modules():
        registry = _Registry()
        _install_home_assistant(registry)
        module = {name: importlib.import_module(f"{PACKAGE}.{name}") for name in (
            "diagnostics", "entry_services", "entry_setup", "graphql", "identity", *PLATFORMS)}
        gateway = (gateway_class or _RecordedGateway)(stage, form)
        module["graphql"].GraphQLClient = lambda **_kwargs: gateway

        async def nothing(*_args: object, **_kwargs: object) -> None:
            return None

        async def unverified(**_kwargs: object) -> None:
            raise ValueError("synthetic")

        async def no_admin(*_args: object, **_kwargs: object) -> tuple:
            lifecycle = SimpleNamespace(clear=lambda: None, action_broker=None)
            return SimpleNamespace(lifecycle=lifecycle), None, False

        module["identity"].verify_gateway_identity = unverified
        module["entry_services"].async_setup_optional_eebus_admin_service = no_admin
        module["entry_setup"].async_setup_semantic_snapshot = nothing
        # The websocket library is absent here; the stream tests below cover the module.
        subscriptions = ModuleType(f"{PACKAGE}.subscriptions")
        subscriptions.start_subscriptions = nothing
        sys.modules[subscriptions.__name__] = subscriptions
        entities: dict[str, list] = {platform: [] for platform in PLATFORMS}
        entry = SimpleNamespace(
            entry_id="entry-1", data={"host": "gateway.invalid", "port": 1},
            options={"use_subscriptions": False}, unique_id=None, title="Synthetic", disabled_by=None,
            add_update_listener=lambda _listener: lambda: None, async_on_unload=lambda _unload: None)

        async def forward(_entry: object, platforms: list[str]) -> None:
            assert set(platforms) <= set(PLATFORMS)
            for platform in platforms:
                await module[platform].async_setup_entry(
                    hass, entry, lambda added, *_args, _to=entities[platform]: _to.extend(added))

        hass = SimpleNamespace(
            data={}, async_create_task=lambda coroutine, *_args: coroutine.close(),
            services=SimpleNamespace(has_service=lambda *_args: True, async_register=lambda *_args, **_kw: None),
            config_entries=SimpleNamespace(
                async_entries=lambda _domain: [entry], async_update_entry=lambda *_args, **_kwargs: None,
                async_forward_entry_setups=forward, async_reload=nothing,
                async_unload_platforms=nothing, async_get_entry=lambda _entry_id: entry))
        assert asyncio.run(module["entry_setup"].async_setup_entry(hass, entry)) is True
        download = asyncio.run(module["diagnostics"].async_get_config_entry_diagnostics(hass, entry))
        yield SimpleNamespace(
            hass=hass, entry=entry, gateway=gateway, registry=registry, entities=entities, download=download)


def _snapshot(stage: str, form: str) -> dict[str, Any]:
    with loaded_entry(stage, form) as loaded:
        coordinators = loaded.entry.runtime_data.coordinators
        return {
            "coordinators": {name: deepcopy(getattr(coordinators, name).data) for name in COORDINATORS},
            "devices": {
                name: {key: value for key, value in device.facts.items() if key != "config_entry_id"}
                for name, device in loaded.registry.devices.items()
            },
            "entities": {
                platform: [_entity_facts(entity) for entity in added]
                for platform, added in loaded.entities.items()
            },
            "diagnostics": loaded.download["gateway"],
            "answered": sorted(loaded.gateway.answered),
        }


@pytest.mark.parametrize("stage", sorted(REPLIES["reads"]))
def test_the_query_view_gives_the_same_coordinators_devices_and_entities(stage: str) -> None:
    """Varied: the installation stage, from an unread one to a complete one.

    A document whose reply is not unwrapped, an empty text or null of the view that reaches a
    reader, or a list root that stays null changes one of the compared parts.
    """
    former = _snapshot(stage, "old")
    current = _snapshot(stage, "view")

    if stage == "complete":
        assert set(current["answered"]) == set(REPLIES["reads"][stage]), "a recorded document was not sent"
    for part, value in former.items():
        assert current[part] == value, part


def test_the_complete_installation_keeps_every_former_entity_identity() -> None:
    """The list comes from the integration before it read the query view.

    Fields compared: platform, unique ID, unit, state class and device identifiers. Changing one
    of them for any entity, losing an entity or adding one fails.
    """
    entities = _snapshot("complete", "view")["entities"]
    current = [
        [platform, facts["unique_id"], facts["native_unit_of_measurement"], facts["state_class"],
         facts["device_identifiers"]]
        for platform in sorted(entities)
        for facts in entities[platform]
    ]
    assert len(current) > 100
    assert current == REPLIES["former_entities"]


def test_every_moved_document_has_a_recorded_reply_in_the_query_view() -> None:
    for name, reply in REPLIES["reads"]["complete"].items():
        assert set(reply["old"]) - GATEWAY_ROOTS == set(reply["view"][VIEW]), name
        assert set(reply["view"]) - {VIEW} == set(reply["old"]) & GATEWAY_ROOTS, name


EMPTY_TEXT = [
    *(("circuits", field) for field in ("circuit_state", "circuit_room_temperature_influence_mode")),
    *(("dhw", field) for field in (
        "dhw_special_function_mode", "dhw_operating_mode", "preset", "dhw_holiday_start_date",
        "dhw_holiday_end_date")),
    ("fm5_interpretation", "degraded_reason"),
    ("radio_devices", "device_model"),
    *(("zones", field) for field in (
        "hvac_action", "zone_special_function_mode", "operating_mode", "preset", "circuit_type",
        "quick_veto_expiry", "zone_holiday_start_date", "zone_holiday_end_date",
        "zone_holiday_start_clock_time", "zone_holiday_end_clock_time")),
]


@pytest.mark.parametrize(
    ("root", "field", "empty", "former"),
    [
        *((root, field, "", None) for root, field in EMPTY_TEXT),
        ("adapter_hardware_info", "jumper_flags", None, []),
        ("schedules", "programs", None, []),
        ("schedules", "days", None, []),
        ("zones", "allowed_modes", None, ["off", "auto", "heat"]),
    ],
)
def test_an_empty_view_value_reads_as_the_former_empty_value(root, field, empty, former) -> None:  # noqa: ANN001
    """Varied: the view root and the field. Leaving either out of the table fails its case."""
    from custom_components.helianthus.coordinator_ebusreg import lift_ebus_view

    record = {"mode": "INTERPRETED", "config": {field: empty, "other": ""}}
    lifted = lift_ebus_view({VIEW: {root: [record], "solar": {field: empty}}, "daemon_status": {field: ""}})
    assert lifted[root] == [{"mode": "INTERPRETED", "config": {field: former, "other": ""}}]
    assert lifted["solar"] == {field: empty}
    assert lifted["daemon_status"] == {field: ""}


@pytest.mark.parametrize(("root", "former"), [
    ("circuits", []), ("cylinders", []), ("radio_devices", []), ("zones", []),
    ("boiler_status", None), ("dhw", None), ("schedules", None),
])
def test_a_null_view_root_reads_as_the_former_empty_root(root: str, former: list | None) -> None:
    """Varied: the root. The former list roots were empty lists; the smoke profile requires one."""
    from custom_components.helianthus.coordinator_ebusreg import lift_ebus_view

    assert lift_ebus_view({VIEW: {root: None}}) == {root: former}


class _Consumer:
    """One coordinator double that records which callback receives what."""

    def __init__(self, data: Any) -> None:
        self.data = data
        self.received: list[tuple] = []

    def async_set_updated_data(self, data: Any) -> None:
        self.received.append(("async_set_updated_data", deepcopy(data)))
        self.data = data

    def apply_zone_subscription(self, zones: list, updated_zone_id: object) -> None:
        self.received.append(("apply_zone_subscription", deepcopy(zones), updated_zone_id))
        self.data = {**self.data, "zones": zones}

    def apply_dhw_subscription(self, dhw: Any) -> None:
        self.received.append(("apply_dhw_subscription", deepcopy(dhw)))

    def apply_radio_update(self, devices: Any) -> None:
        self.received.append(("apply_radio_update", deepcopy(devices)))


def _deliver(messages: list[dict]) -> dict[str, list[tuple]]:
    consumers = {
        "semantic": _Consumer({"zones": [], "dhw": None}),
        "energy": _Consumer({"energy_totals": None}),
        "boiler": _Consumer({"boiler_status": None}),
        "radio": _Consumer({}),
    }
    module = load_subscriptions()
    for message in messages:
        asyncio.run(module._handle_message(
            message, consumers["semantic"], consumers["energy"], consumers["boiler"],
            radio_coordinator=consumers["radio"]))
    return {name: consumer.received for name, consumer in consumers.items() if consumer.received}


def test_recorded_stream_events_reach_the_same_callbacks_as_the_former_updates() -> None:
    """Each event is a full driver record; ``old`` is what the former subscription delivered."""
    old = {
        name: [next(iter(event["old"].values())) for event in events]
        for name, events in REPLIES["events"].items()
    }
    received = _deliver([
        subscription_message(name, event["event"])
        for name, events in REPLIES["events"].items() for event in events
    ])

    zones = old["zones"]
    assert len({zone["id"] for zone in zones}) == len(zones) == 2
    assert [call for call in received["semantic"] if call[0] == "apply_zone_subscription"] == [
        ("apply_zone_subscription", zones[:count], zones[count - 1]["id"]) for count in (1, 2)]
    assert [call for call in received["semantic"] if call[0] != "apply_zone_subscription"] == [
        ("apply_dhw_subscription", dhw) for dhw in old["dhw"]]
    assert received["energy"] == [
        ("async_set_updated_data", {"energy_totals": totals}) for totals in old["energy"]]
    assert received["radio"] == [("apply_radio_update", devices) for devices in old["radio_devices"]]
    assert [call[1]["boiler_status"] for call in received["boiler"]] == old["boiler"]
