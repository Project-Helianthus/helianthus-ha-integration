"""Tests for quick veto activation and temperature routing in climate entities."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import importlib
import struct
import sys
import types

import pytest

from ebusreg_fixtures import EbusListingClient, call_reply, member_call
from runtime_fixtures import attach_runtime

def _ensure_homeassistant_stubs() -> None:
    homeassistant_module = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
    components_module = sys.modules.setdefault(
        "homeassistant.components",
        types.ModuleType("homeassistant.components"),
    )
    setattr(homeassistant_module, "components", components_module)
    helpers_module = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
    setattr(homeassistant_module, "helpers", helpers_module)

    climate_module = sys.modules.setdefault(
        "homeassistant.components.climate",
        types.ModuleType("homeassistant.components.climate"),
    )

    class _ClimateEntity:
        pass

    class _HVACMode:
        OFF = "off"
        AUTO = "auto"
        HEAT = "heat"
        COOL = "cool"
        HEAT_COOL = "heat_cool"

    climate_module.ClimateEntity = _ClimateEntity
    climate_module.HVACMode = _HVACMode

    climate_const_module = sys.modules.setdefault(
        "homeassistant.components.climate.const",
        types.ModuleType("homeassistant.components.climate.const"),
    )

    class _ClimateEntityFeature:
        TARGET_TEMPERATURE = 1
        PRESET_MODE = 16

    climate_const_module.ClimateEntityFeature = _ClimateEntityFeature

    const_module = sys.modules.setdefault("homeassistant.const", types.ModuleType("homeassistant.const"))
    if not hasattr(const_module, "ATTR_TEMPERATURE"):
        const_module.ATTR_TEMPERATURE = "temperature"

    class _UnitOfTemperature:
        CELSIUS = "°C"

    const_module.UnitOfTemperature = _UnitOfTemperature

    exceptions_module = sys.modules.setdefault(
        "homeassistant.exceptions",
        types.ModuleType("homeassistant.exceptions"),
    )
    if not hasattr(exceptions_module, "HomeAssistantError"):
        class _HomeAssistantError(Exception):
            pass

        exceptions_module.HomeAssistantError = _HomeAssistantError

    device_registry_module = sys.modules.setdefault(
        "homeassistant.helpers.device_registry",
        types.ModuleType("homeassistant.helpers.device_registry"),
    )
    if not hasattr(device_registry_module, "DeviceInfo"):
        class _DeviceInfo(dict):
            def __init__(self, **kwargs) -> None:  # noqa: ANN003
                super().__init__(**kwargs)

        device_registry_module.DeviceInfo = _DeviceInfo

    update_coordinator_module = sys.modules.setdefault(
        "homeassistant.helpers.update_coordinator",
        types.ModuleType("homeassistant.helpers.update_coordinator"),
    )
    if not hasattr(update_coordinator_module, "CoordinatorEntity"):
        class _CoordinatorEntity:
            def __init__(self, coordinator) -> None:  # noqa: ANN001
                self.coordinator = coordinator

        update_coordinator_module.CoordinatorEntity = _CoordinatorEntity

    if not hasattr(update_coordinator_module, "DataUpdateCoordinator"):
        class _DataUpdateCoordinator:
            def __class_getitem__(cls, _item):  # noqa: ANN206, D401
                return cls

            def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003, D401
                return None

        update_coordinator_module.DataUpdateCoordinator = _DataUpdateCoordinator

    if not hasattr(update_coordinator_module, "UpdateFailed"):
        class _UpdateFailed(Exception):
            pass

        update_coordinator_module.UpdateFailed = _UpdateFailed

    setattr(helpers_module, "update_coordinator", update_coordinator_module)



@contextmanager
def _isolated_entity_modules():
    """Detach imported HA/entity modules, then restore their exact identities."""
    prefixes = ("homeassistant", "custom_components.helianthus")

    def selected(name):
        return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)

    saved = {name: module for name, module in sys.modules.copy().items() if selected(name)}
    parent = sys.modules.get("custom_components")
    missing = object()
    parent_attribute = getattr(parent, "helianthus", missing)
    for name in saved:
        del sys.modules[name]
    if parent is not None and parent_attribute is not missing:
        delattr(parent, "helianthus")
    try:
        yield
    finally:
        for name in tuple(sys.modules):
            if selected(name):
                del sys.modules[name]
        sys.modules.update(saved)
        current_parent = sys.modules.get("custom_components")
        if current_parent is not None:
            if parent_attribute is missing:
                current_parent.__dict__.pop("helianthus", None)
            else:
                current_parent.helianthus = parent_attribute
        restored = {name: module for name, module in sys.modules.copy().items() if selected(name)}
        assert restored.keys() == saved.keys()
        assert all(restored[name] is module for name, module in saved.items())
        assert getattr(current_parent, "helianthus", missing) is parent_attribute
        if parent is None:
            sys.modules.pop("custom_components", None)


@pytest.fixture(autouse=True)
def _isolated_climate_imports(monkeypatch):
    with _isolated_entity_modules():
        _ensure_homeassistant_stubs()
        platform = importlib.import_module("custom_components.helianthus.climate")
        names = (
            "HelianthusZoneClimate", "_ZONE_MODE_ADDR", "_ZONE_QUICK_VETO_DURATION_ADDR",
            "_ZONE_QUICK_VETO_TEMP_ADDR",
            "_ZONE_TARGET_TEMP_DESIRED_ADDR",
        )
        # Existing cases use these names; keep them local to the fixture lifetime.
        with monkeypatch.context() as scoped:
            scoped.setitem(globals(), "climate_platform", platform)
            for name in names:
                scoped.setitem(globals(), name, getattr(platform, name))
            scoped.setitem(globals(), "HomeAssistantError", sys.modules[
                "homeassistant.exceptions"
            ].HomeAssistantError)
            yield


class _FakeCoordinator:
    def __init__(self, data: dict) -> None:
        self.data = data
        self.refresh_requests = 0
        self.zones_is_stale = False
        self.last_update_success = True
        self.stale_zone_ids: set[str] = set()

    def zone_is_stale(self, zone_id: str | None) -> bool:
        return zone_id in self.stale_zone_ids

    async def async_request_refresh(self) -> None:
        self.refresh_requests += 1


class _FakeStatusCoordinator:
    def __init__(self, trusted: bool = True) -> None:
        self.data = {"admission": {"trusted": trusted}}
        self.listeners: list = []

    def async_add_listener(self, listener):  # noqa: ANN001, ANN201
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)


class _FakeHass:
    def __init__(self) -> None:
        self.data = {}


class _FakeEntry:
    entry_id = "entry-1"

    def __init__(self, runtime_fields: dict) -> None:
        attach_runtime(self, runtime_fields)


class _FakeClient(EbusListingClient):
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def mutation(self, query: str, variables: dict):  # noqa: ANN201
        method, arguments = member_call(query, variables)
        assert method == "invoke"
        self.calls.append({"query": query, "variables": arguments})
        return call_reply({"ok": True, "error": None})


def _make_entity(
    *,
    preset: str = "schedule",
    target_temp: float = 21.5,
    qv_setpoint: float | None = 16.0,
    qv_duration: float | None = 3.0,
    qv_active: bool = False,
) -> tuple[HelianthusZoneClimate, _FakeClient, _FakeCoordinator]:
    config = {
        "operating_mode": "auto",
        "preset": preset,
        "target_temp_c": target_temp,
        "allowed_modes": ["off", "auto", "heat"],
        "circuit_type": "heating",
        "associated_circuit": 0,
        "room_temperature_zone_mapping": 1,
        "quick_veto": qv_active,
    }
    if qv_setpoint is not None:
        config["zone_room_temperature_setpoint_at_quick_veto"] = qv_setpoint
    if qv_duration is not None:
        config["zone_quick_veto_time"] = qv_duration
    zone_data = {
        "zones": [
            {
                "id": "zone-1",
                "name": "Living Room",
                "state": {"zone_room_temperature": 20.0},
                "config": config,
            }
        ],
        "dhw": None,
    }
    client = _FakeClient()
    coordinator = _FakeCoordinator(zone_data)
    entity = HelianthusZoneClimate(
        "entry-1",
        coordinator,
        None,
        ("helianthus", "entry-1-bus-BASV-15"),
        "Vaillant",
        client,
        21,
        _FakeStatusCoordinator(True),
        "zone-1",
        "Living Room",
    )
    return entity, client, coordinator


def _extract_addr(call: dict) -> int:
    return call["variables"]["params"]["addr"]


def _extract_data(call: dict) -> list[int]:
    return call["variables"]["params"]["data"]


def test_climate_write_omits_source_parameter() -> None:
    entity, client, _coord = _make_entity(preset="manual")

    asyncio.run(entity.async_set_temperature(temperature=22.0))

    assert "source" not in client.calls[0]["variables"]["params"]


def test_climate_promoted_metadata_preserves_false_and_source_label() -> None:
    entity, _client, _coord = _make_entity(preset="manual")
    entity.coordinator.data["zones"][0]["config"].update(
        {"source_label": "Zone 1", "operation_mode_changeable": False}
    )

    attrs = entity.extra_state_attributes

    assert attrs["source_label"] == "Zone 1"
    assert attrs["operation_mode_changeable"] is False
    assert entity._attr_unique_id == "entry-1-zone-zone-1"


def test_climate_write_fails_closed_when_admission_untrusted() -> None:
    entity, client, _coord = _make_entity(preset="manual")
    entity._status_coordinator.data["admission"]["trusted"] = False

    with pytest.raises(HomeAssistantError, match="source admission is not trusted"):
        asyncio.run(entity.async_set_temperature(temperature=22.0))

    assert client.calls == []


def test_climate_write_uses_live_admission_transition() -> None:
    entity, client, _coord = _make_entity(preset="manual")
    assert entity.available is True

    entity._status_coordinator.data["admission"]["trusted"] = False

    assert entity.available is False
    with pytest.raises(HomeAssistantError, match="source admission is not trusted"):
        asyncio.run(entity.async_set_temperature(temperature=22.0))
    assert client.calls == []


def test_climate_retained_zone_is_readable_but_not_writable() -> None:
    entity, client, coordinator = _make_entity(preset="manual")
    coordinator.zones_is_stale = True
    coordinator.stale_zone_ids.add("zone-1")

    assert entity.available is True
    assert entity.current_temperature == 20.0
    assert entity.extra_state_attributes["is_stale"] is True
    with pytest.raises(HomeAssistantError, match="semantic data is stale"):
        asyncio.run(entity.async_set_temperature(temperature=22.0))
    assert client.calls == []


def test_climate_partial_zone_refresh_does_not_authorize_stale_sibling_write() -> None:
    entity, client, coordinator = _make_entity(preset="manual")
    coordinator.data["zones"].append(
        {
            "id": "zone-2",
            "name": "Office",
            "state": {"zone_room_temperature": 19.0},
            "config": {"operating_mode": "manual"},
        }
    )
    coordinator.stale_zone_ids.add("zone-2")
    sibling = HelianthusZoneClimate(
        "entry-1",
        coordinator,
        None,
        ("helianthus", "entry-1-bus-BASV-15"),
        "Vaillant",
        client,
        21,
        _FakeStatusCoordinator(True),
        "zone-2",
        "Office",
    )

    assert entity.extra_state_attributes["is_stale"] is False
    assert sibling.extra_state_attributes["is_stale"] is True
    with pytest.raises(HomeAssistantError, match="semantic data is stale"):
        asyncio.run(sibling.async_set_temperature(temperature=20.0))
    assert client.calls == []


def test_climate_explicit_zone_absence_is_unavailable() -> None:
    entity, _client, coordinator = _make_entity()
    coordinator.data = {"zones": [], "dhw": None}

    assert entity.available is False
    assert entity.extra_state_attributes["is_stale"] is False


def test_climate_setup_refreshes_state_on_admission_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    writes = []
    monkeypatch.setattr(
        climate_platform.HelianthusZoneClimate,
        "async_write_ha_state",
        lambda self: writes.append(self.zone_id),
        raising=False,
    )
    status = _FakeStatusCoordinator(True)
    payload = {
        "semantic_coordinator": _FakeCoordinator(
            {
                "zones": [
                    {"id": "zone-1", "name": "Living", "state": {}, "config": {}}
                ],
                "dhw": None,
            }
        ),
        "radio_coordinator": _FakeCoordinator({}),
        "status_coordinator": status,
        "regulator_device_id": ("helianthus", "entry-1-bus-BASV-15"),
        "zone_parent_device_ids": {"zone-1": ("helianthus", "entry-1-bus-BASV-15")},
        "adapter_device_id": ("helianthus", "adapter-entry-1"),
        "regulator_manufacturer": "Vaillant",
        "graphql_client": None,
        "regulator_bus_address": 0x15,
        "unsub_listeners": [],
    }
    entities = []

    asyncio.run(climate_platform.async_setup_entry(_FakeHass(), _FakeEntry(payload), entities.extend))
    for entity in entities:
        entity.hass = object()
    status.listeners[0]()

    assert writes == ["zone-1"]
    assert len(status.listeners) == 1
    assert len(payload["unsub_listeners"]) == 1


def test_quickveto_preset_writes_temp_then_duration() -> None:
    entity, client, coordinator = _make_entity(target_temp=22.0)

    asyncio.run(entity.async_set_preset_mode("quickveto"))

    assert len(client.calls) == 2
    assert _extract_addr(client.calls[0]) == _ZONE_QUICK_VETO_TEMP_ADDR
    assert _extract_addr(client.calls[1]) == _ZONE_QUICK_VETO_DURATION_ADDR
    expected_temp = list(struct.pack("<f", 22.0))
    expected_dur = list(struct.pack("<f", 3.0))
    assert _extract_data(client.calls[0]) == expected_temp
    assert _extract_data(client.calls[1]) == expected_dur
    assert coordinator.refresh_requests == 1


def test_quickveto_preset_uses_fallback_when_no_target_temp() -> None:
    entity, client, _coord = _make_entity(target_temp=None, qv_setpoint=18.0)

    asyncio.run(entity.async_set_preset_mode("quickveto"))

    expected_temp = list(struct.pack("<f", 18.0))
    assert _extract_data(client.calls[0]) == expected_temp


def test_quickveto_preset_uses_default_when_no_temps() -> None:
    entity, client, _coord = _make_entity(target_temp=None, qv_setpoint=None)

    asyncio.run(entity.async_set_preset_mode("quickveto"))

    expected_temp = list(struct.pack("<f", 20.0))
    assert _extract_data(client.calls[0]) == expected_temp


def test_quickveto_preset_clamps_temperature() -> None:
    entity, client, _coord = _make_entity(target_temp=50.0)

    asyncio.run(entity.async_set_preset_mode("quickveto"))

    expected_temp = list(struct.pack("<f", 30.0))
    assert _extract_data(client.calls[0]) == expected_temp


def test_set_temperature_during_quickveto_writes_veto_register() -> None:
    entity, client, coordinator = _make_entity(preset="quickveto", qv_active=True)

    asyncio.run(entity.async_set_temperature(temperature=23.5))

    assert len(client.calls) == 1
    assert _extract_addr(client.calls[0]) == _ZONE_QUICK_VETO_TEMP_ADDR
    expected = list(struct.pack("<f", 23.5))
    assert _extract_data(client.calls[0]) == expected
    assert coordinator.refresh_requests == 1


_EFFECTIVE_SETPOINT_ADDR = 0x0014
_MANUAL_SETPOINT_ADDR = 0x0022


def _home_assistant_error() -> type[Exception]:
    return sys.modules["homeassistant.exceptions"].HomeAssistantError


@pytest.mark.parametrize("preset", ["schedule", "manual"])
def test_set_temperature_outside_quickveto_writes_normal_registers(preset: str) -> None:
    entity, client, coordinator = _make_entity(preset=preset)

    asyncio.run(entity.async_set_temperature(temperature=21.0))

    assert _ZONE_TARGET_TEMP_DESIRED_ADDR == _MANUAL_SETPOINT_ADDR
    assert [_extract_addr(call) for call in client.calls] == [_MANUAL_SETPOINT_ADDR]
    assert _extract_data(client.calls[0]) == list(struct.pack("<f", 21.0))
    assert coordinator.refresh_requests == 1


def test_effective_setpoint_register_is_not_writable() -> None:
    entity, client, _coord = _make_entity(preset="manual")

    platform = sys.modules["custom_components.helianthus.climate"]
    assert _EFFECTIVE_SETPOINT_ADDR not in platform._ZONE_WRITABLE_REGISTERS
    with pytest.raises(_home_assistant_error(), match="0x0014"):
        asyncio.run(entity._write_ext_register(_EFFECTIVE_SETPOINT_ADDR, [0, 0, 0, 0]))
    assert client.calls == []


class _RefusingClient(_FakeClient):
    async def mutation(self, query: str, variables: dict):  # noqa: ANN201
        self.calls.append({"query": query, "variables": member_call(query, variables)[1]})
        return call_reply(
            {"ok": False, "error": {"message": "refused", "code": "NACK", "category": "PROTOCOL"}}
        )


def test_refused_manual_setpoint_write_reports_error_and_target_follows_read_back() -> None:
    entity, _client, coordinator = _make_entity(preset="manual", target_temp=19.5)
    refusing = _RefusingClient()
    entity._client = refusing

    with pytest.raises(_home_assistant_error(), match=r"refused \(NACK, PROTOCOL\)"):
        asyncio.run(entity.async_set_temperature(temperature=23.0))

    assert [_extract_addr(call) for call in refusing.calls] == [_MANUAL_SETPOINT_ADDR]
    assert coordinator.refresh_requests == 0
    assert entity.target_temperature == 19.5
    coordinator.data["zones"][0]["config"]["target_temp_c"] = 20.5
    assert entity.target_temperature == 20.5


def test_schedule_preset_writes_mode_auto() -> None:
    entity, client, _coord = _make_entity(preset="quickveto")

    asyncio.run(entity.async_set_preset_mode("schedule"))

    assert len(client.calls) == 1
    assert _extract_addr(client.calls[0]) == _ZONE_MODE_ADDR
    assert _extract_data(client.calls[0]) == [1, 0x00]


def test_manual_preset_writes_mode_manual() -> None:
    entity, client, _coord = _make_entity()

    asyncio.run(entity.async_set_preset_mode("manual"))

    assert len(client.calls) == 1
    assert _extract_addr(client.calls[0]) == _ZONE_MODE_ADDR
    assert _extract_data(client.calls[0]) == [2, 0x00]


def test_extra_state_attributes_include_quick_veto() -> None:
    entity, _client, _coord = _make_entity(
        qv_active=True, qv_setpoint=22.0, qv_duration=2.0
    )

    attrs = entity.extra_state_attributes

    assert attrs["quick_veto"] is True
    assert attrs["quick_veto_setpoint_c"] == 22.0
    assert attrs["quick_veto_duration_h"] == 2.0


def test_extra_state_attributes_omit_quick_veto_when_absent() -> None:
    entity, _client, _coord = _make_entity(
        qv_active=None, qv_setpoint=None, qv_duration=None
    )

    attrs = entity.extra_state_attributes

    assert "quick_veto_setpoint_c" not in attrs
    assert "quick_veto_duration_h" not in attrs


# Attribute -> (bucket, published field, previous published name, value).
ZONE_ATTRIBUTE_READS = {
    "special_function": ("state", "zone_special_function_mode", "special_function", "veto"),
    "valve_position_pct": ("state", "zone_valve_position", "valve_position_pct", 42.0),
    "quick_veto_setpoint_c": (
        "config", "zone_room_temperature_setpoint_at_quick_veto", "quick_veto_setpoint", 22.5
    ),
    "quick_veto_duration_h": ("config", "zone_quick_veto_time", "quick_veto_duration", 2.5),
    "holiday_start_date": ("config", "zone_holiday_start_date", "holiday_start_date", "2026-12-20"),
    "holiday_end_date": ("config", "zone_holiday_end_date", "holiday_end_date", "2026-12-27"),
    "holiday_setpoint_c": (
        "config", "zone_room_temperature_setpoint_at_holiday", "holiday_setpoint", 12.0
    ),
    "holiday_start_time": ("config", "zone_holiday_start_clock_time", "holiday_start_time", "08:30"),
    "holiday_end_time": ("config", "zone_holiday_end_clock_time", "holiday_end_time", "18:45"),
}


@pytest.mark.parametrize("attribute", sorted(ZONE_ATTRIBUTE_READS))
def test_zone_attribute_reads_the_published_field_of_its_zone_and_bucket(attribute: str) -> None:
    bucket, published, previous, value = ZONE_ATTRIBUTE_READS[attribute]
    other = "config" if bucket == "state" else "state"

    def attributes(zone_bucket: str, field: str, zone_id: str = "zone-1") -> dict:
        entity, _client, coordinator = _make_entity(qv_setpoint=None, qv_duration=None)
        zone = coordinator.data["zones"][0]
        if zone_id != "zone-1":
            zone = {"id": zone_id, "name": "Office", "state": {}, "config": {}}
            coordinator.data["zones"].append(zone)
        zone[zone_bucket][field] = value
        return entity.extra_state_attributes

    assert attributes(bucket, published)[attribute] == value
    # The previous name, the other bucket and another zone leave the attribute out.
    assert attribute not in attributes(bucket, previous)
    assert attribute not in attributes(other, published)
    assert attribute not in attributes(bucket, published, zone_id="zone-2")


def _write_payload(client: _FakeClient, addr: int) -> list[int]:
    writes = [_extract_data(call) for call in client.calls if _extract_addr(call) == addr]
    assert len(writes) == 1, addr
    return writes[0]


@pytest.mark.parametrize(
    ("field", "expected"),
    [("zone_room_temperature_setpoint_at_holiday", 12.0), ("holiday_setpoint", 10.0)],
)
def test_away_preset_writes_the_published_holiday_setpoint(field: str, expected: float) -> None:
    entity, client, coordinator = _make_entity()
    coordinator.data["zones"][0]["config"][field] = 12.0

    asyncio.run(entity.async_set_preset_mode("away"))

    holiday_setpoint_addr = sys.modules[type(entity).__module__]._ZONE_HOLIDAY_SETPOINT_ADDR
    assert _write_payload(client, holiday_setpoint_addr) == list(struct.pack("<f", expected))


@pytest.mark.parametrize(
    ("field", "cancels"),
    [
        ("zone_holiday_start_date", True),
        ("zone_holiday_end_date", True),
        ("holiday_start_date", False),
        ("holiday_end_date", False),
    ],
)
def test_schedule_preset_cancels_a_holiday_named_by_the_published_dates(field: str, cancels: bool) -> None:
    entity, client, coordinator = _make_entity()
    coordinator.data["zones"][0]["config"][field] = "2026-12-20"

    asyncio.run(entity.async_set_preset_mode("schedule"))

    climate_module = sys.modules[type(entity).__module__]
    holiday_addrs = {
        climate_module._ZONE_HOLIDAY_START_DATE_ADDR,
        climate_module._ZONE_HOLIDAY_END_DATE_ADDR,
    }
    written = {_extract_addr(call) for call in client.calls}
    assert (holiday_addrs <= written) is cancels


def test_u09_real_write_fences_survive_import_scope_teardown() -> None:
    parent = sys.modules["custom_components.helianthus"]
    original_class = HelianthusZoneClimate
    original_write = original_class.async_set_temperature
    original_base = sys.modules["homeassistant.components.climate"].ClimateEntity
    original_feature = sys.modules["homeassistant.components.climate.const"].ClimateEntityFeature
    entity, client, coordinator = _make_entity(preset="manual")
    asyncio.run(entity.async_set_temperature(temperature=22.0))
    assert len(client.calls) == 1

    with _isolated_entity_modules():
        _ensure_homeassistant_stubs()
        isolated = importlib.import_module("custom_components.helianthus.climate")
        assert isolated.HelianthusZoneClimate is not original_class
        sys.modules["homeassistant"].helpers = types.ModuleType("u09_temporary_helpers")

    assert parent.climate is climate_platform
    assert sys.modules["custom_components"].helianthus is parent
    assert sys.modules["homeassistant"].helpers is sys.modules["homeassistant.helpers"]
    assert sys.modules["homeassistant.components.climate"].ClimateEntity is original_base
    assert sys.modules["homeassistant.components.climate.const"].ClimateEntityFeature is original_feature
    assert climate_platform.HelianthusZoneClimate is original_class
    assert original_class.async_set_temperature is original_write
    entity._status_coordinator.data["admission"]["trusted"] = False
    with pytest.raises(HomeAssistantError, match="source admission is not trusted"):
        asyncio.run(entity.async_set_temperature(temperature=22.0))
    assert len(client.calls) == 1

    entity._status_coordinator.data["admission"]["trusted"] = True
    coordinator.zones_is_stale = True
    coordinator.stale_zone_ids.add("zone-1")
    assert entity.current_temperature == 20.0
    with pytest.raises(HomeAssistantError, match="semantic data is stale"):
        asyncio.run(entity.async_set_temperature(temperature=22.0))
    assert len(client.calls) == 1
