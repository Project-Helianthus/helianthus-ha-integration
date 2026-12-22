"""Tests for DHW write admission in water heater entities."""

from __future__ import annotations

import asyncio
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

    water_module = sys.modules.setdefault(
        "homeassistant.components.water_heater",
        types.ModuleType("homeassistant.components.water_heater"),
    )

    class _WaterHeaterEntity:
        pass

    class _WaterHeaterEntityFeature:
        TARGET_TEMPERATURE = 1
        OPERATION_MODE = 2

    water_module.WaterHeaterEntity = _WaterHeaterEntity
    water_module.WaterHeaterEntityFeature = _WaterHeaterEntityFeature

    const_module = sys.modules.setdefault("homeassistant.const", types.ModuleType("homeassistant.const"))
    const_module.ATTR_TEMPERATURE = "temperature"

    class _UnitOfTemperature:
        CELSIUS = "degC"

    const_module.UnitOfTemperature = _UnitOfTemperature

    exceptions_module = sys.modules.setdefault(
        "homeassistant.exceptions",
        types.ModuleType("homeassistant.exceptions"),
    )

    class _HomeAssistantError(Exception):
        pass

    exceptions_module.HomeAssistantError = _HomeAssistantError

    device_registry_module = sys.modules.setdefault(
        "homeassistant.helpers.device_registry",
        types.ModuleType("homeassistant.helpers.device_registry"),
    )

    class _DeviceInfo(dict):
        def __init__(self, **kwargs) -> None:  # noqa: ANN003
            super().__init__(**kwargs)

    device_registry_module.DeviceInfo = _DeviceInfo

    update_coordinator_module = sys.modules.setdefault(
        "homeassistant.helpers.update_coordinator",
        types.ModuleType("homeassistant.helpers.update_coordinator"),
    )

    class _CoordinatorEntity:
        def __init__(self, coordinator) -> None:  # noqa: ANN001
            self.coordinator = coordinator

    update_coordinator_module.CoordinatorEntity = _CoordinatorEntity
    setattr(helpers_module, "update_coordinator", update_coordinator_module)


_ensure_homeassistant_stubs()

from custom_components.helianthus import water_heater as water_heater_platform
from custom_components.helianthus.water_heater import HelianthusDhwWaterHeater


class _FakeCoordinator:
    def __init__(self) -> None:
        self.data = {
            "dhw": {
                "state": {},
                "config": {"dhw_temperature_setpoint": 50.0, "dhw_operating_mode": "auto"},
            }
        }
        self.dhw_is_stale = False
        self.last_update_success = True

    async def async_request_refresh(self) -> None:
        return None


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


def _make_entity(*, admission_trusted: bool = True) -> tuple[HelianthusDhwWaterHeater, _FakeClient]:
    client = _FakeClient()
    return (
        HelianthusDhwWaterHeater(
            "entry-1",
            _FakeCoordinator(),
            ("helianthus", "entry-1-bus-BASV-15"),
            "Vaillant",
            client,
            0x15,
            _FakeStatusCoordinator(admission_trusted),
        ),
        client,
    )


def test_water_heater_write_omits_source_parameter() -> None:
    entity, client = _make_entity()

    asyncio.run(entity.async_set_operation_mode("manual"))

    assert "source" not in client.calls[0]["variables"]["params"]


def test_water_heater_promoted_metadata_preserves_false_zero_and_nil() -> None:
    entity, _client = _make_entity()
    entity.coordinator.data["dhw"] = {
        "state": {"dhw_temperature": 0.0, "overrun_active": False},
        "config": {"dhw_temperature_setpoint": 0.0, "operation_mode_changeable": False},
    }

    assert entity.current_temperature == 0.0
    assert entity.target_temperature == 0.0
    assert entity.extra_state_attributes["operation_mode_changeable"] is False
    assert entity.extra_state_attributes["overrun_active"] is False
    entity.coordinator.data["dhw"]["state"]["overrun_active"] = None
    assert entity.extra_state_attributes["overrun_active"] is None
    assert entity._attr_unique_id == "entry-1-dhw"


def test_water_heater_write_fails_closed_when_admission_untrusted() -> None:
    entity, client = _make_entity(admission_trusted=False)

    with pytest.raises(Exception, match="source admission is not trusted"):
        asyncio.run(entity.async_set_operation_mode("manual"))

    assert client.calls == []


def test_water_heater_uses_live_admission_transition() -> None:
    entity, client = _make_entity(admission_trusted=True)
    assert entity.available is True

    entity._status_coordinator.data["admission"]["trusted"] = False

    assert entity.available is False
    with pytest.raises(Exception, match="source admission is not trusted"):
        asyncio.run(entity.async_set_operation_mode("manual"))
    assert client.calls == []


def test_water_heater_retained_data_is_readable_but_not_writable() -> None:
    entity, client = _make_entity()
    entity.coordinator.dhw_is_stale = True

    assert entity.available is True
    assert entity.current_temperature is None
    assert entity.extra_state_attributes["is_stale"] is True
    with pytest.raises(Exception, match="semantic data is stale"):
        asyncio.run(entity.async_set_operation_mode("manual"))
    assert client.calls == []


def test_water_heater_explicit_absence_is_unavailable() -> None:
    entity, _client = _make_entity()
    entity.coordinator.data = {"zones": [], "dhw": None}

    assert entity.available is False
    assert entity.extra_state_attributes["is_stale"] is False


def test_water_heater_setup_waits_for_first_dhw_payload() -> None:
    coordinator = _FakeCoordinator()
    coordinator.data = {"zones": [], "dhw": None}
    payload = {
        "semantic_coordinator": coordinator,
        "status_coordinator": _FakeStatusCoordinator(True),
        "regulator_device_id": ("helianthus", "entry-1-bus-BASV-15"),
        "adapter_device_id": ("helianthus", "adapter-entry-1"),
        "regulator_manufacturer": "Vaillant",
        "graphql_client": None,
        "regulator_bus_address": 0x15,
        "unsub_listeners": [],
    }
    entities = []

    asyncio.run(
        water_heater_platform.async_setup_entry(_FakeHass(), _FakeEntry(payload), entities.extend)
    )

    assert entities == []
    assert payload["unsub_listeners"] == []


def test_water_heater_setup_refreshes_state_on_admission_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    writes = []
    monkeypatch.setattr(
        water_heater_platform.HelianthusDhwWaterHeater,
        "async_write_ha_state",
        lambda self: writes.append(self._attr_unique_id),
        raising=False,
    )
    status = _FakeStatusCoordinator(True)
    payload = {
        "semantic_coordinator": _FakeCoordinator(),
        "status_coordinator": status,
        "regulator_device_id": ("helianthus", "entry-1-bus-BASV-15"),
        "adapter_device_id": ("helianthus", "adapter-entry-1"),
        "regulator_manufacturer": "Vaillant",
        "graphql_client": None,
        "regulator_bus_address": 0x15,
        "unsub_listeners": [],
    }
    entities = []

    asyncio.run(
        water_heater_platform.async_setup_entry(_FakeHass(), _FakeEntry(payload), entities.extend)
    )
    for entity in entities:
        entity.hass = object()
    status.listeners[0]()

    assert writes == ["entry-1-dhw"]
    assert len(status.listeners) == 1
    assert len(payload["unsub_listeners"]) == 1


# Reader -> (bucket, published field, previous published name, value, value read).
DHW_READS = {
    "current_temperature": ("state", "dhw_temperature", "current_temp_c", 47.5, 47.5),
    "target_temperature": ("config", "dhw_temperature_setpoint", "target_temp_c", 52.0, 52.0),
    "current_operation": ("config", "dhw_operating_mode", "operating_mode", "manual", "manual"),
    "special_function": ("state", "dhw_special_function_mode", "special_function", "charging", "charging"),
}


def _dhw_read(entity: HelianthusDhwWaterHeater, reader: str):  # noqa: ANN202
    if reader == "special_function":
        return entity.extra_state_attributes.get("special_function")
    return getattr(entity, reader)


@pytest.mark.parametrize("reader", sorted(DHW_READS))
def test_water_heater_reads_the_published_field_of_its_bucket(reader: str) -> None:
    bucket, published, previous, value, expected = DHW_READS[reader]
    other = "config" if bucket == "state" else "state"

    def read(dhw_bucket: str, field: str):  # noqa: ANN202
        entity, _client = _make_entity()
        entity.coordinator.data["dhw"] = {"state": {}, "config": {}}
        entity.coordinator.data["dhw"][dhw_bucket][field] = value
        return _dhw_read(entity, reader)

    assert read(bucket, published) == expected
    # The previous name and the other bucket leave the entity without a value.
    assert read(bucket, previous) is None
    assert read(other, published) is None
