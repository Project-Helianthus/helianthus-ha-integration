"""Tests for HA circuit entities after read-only actuator cleanup."""

from __future__ import annotations

import asyncio
import re
import sys
import types
from enum import IntFlag

import pytest

from ebusreg_fixtures import EbusListingClient, call_reply, member_call, view_response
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

    fan_module = sys.modules.setdefault(
        "homeassistant.components.fan",
        types.ModuleType("homeassistant.components.fan"),
    )
    if not hasattr(fan_module, "FanEntity"):
        class _FanEntity:
            pass

        fan_module.FanEntity = _FanEntity
    if not hasattr(fan_module, "FanEntityFeature"):
        class _FanEntityFeature(IntFlag):
            SET_SPEED = 1

        fan_module.FanEntityFeature = _FanEntityFeature

    valve_module = sys.modules.setdefault(
        "homeassistant.components.valve",
        types.ModuleType("homeassistant.components.valve"),
    )
    if not hasattr(valve_module, "ValveEntity"):
        class _ValveEntity:
            pass

        valve_module.ValveEntity = _ValveEntity

    binary_sensor_module = sys.modules.setdefault(
        "homeassistant.components.binary_sensor",
        types.ModuleType("homeassistant.components.binary_sensor"),
    )
    if not hasattr(binary_sensor_module, "BinarySensorEntity"):
        class _BinarySensorEntity:
            pass

        binary_sensor_module.BinarySensorEntity = _BinarySensorEntity
    if not hasattr(binary_sensor_module, "BinarySensorDeviceClass"):
        class _BinarySensorDeviceClass:
            RUNNING = "running"
            OPENING = "opening"

        binary_sensor_module.BinarySensorDeviceClass = _BinarySensorDeviceClass

    sensor_module = sys.modules.setdefault(
        "homeassistant.components.sensor",
        types.ModuleType("homeassistant.components.sensor"),
    )
    if not hasattr(sensor_module, "SensorEntity"):
        class _SensorEntity:
            pass

        sensor_module.SensorEntity = _SensorEntity
    if not hasattr(sensor_module, "SensorDeviceClass"):
        class _SensorDeviceClass:
            ENERGY = "energy"
            TEMPERATURE = "temperature"
            HUMIDITY = "humidity"
            DURATION = "duration"
            PRESSURE = "pressure"

        sensor_module.SensorDeviceClass = _SensorDeviceClass
    if not hasattr(sensor_module, "SensorStateClass"):
        class _SensorStateClass:
            TOTAL = "total"
            MEASUREMENT = "measurement"
            TOTAL_INCREASING = "total_increasing"

        sensor_module.SensorStateClass = _SensorStateClass

    number_module = sys.modules.setdefault(
        "homeassistant.components.number",
        types.ModuleType("homeassistant.components.number"),
    )
    if not hasattr(number_module, "NumberEntity"):
        class _NumberEntity:
            pass

        number_module.NumberEntity = _NumberEntity

    select_module = sys.modules.setdefault(
        "homeassistant.components.select",
        types.ModuleType("homeassistant.components.select"),
    )
    if not hasattr(select_module, "SelectEntity"):
        class _SelectEntity:
            pass

        select_module.SelectEntity = _SelectEntity

    switch_module = sys.modules.setdefault(
        "homeassistant.components.switch",
        types.ModuleType("homeassistant.components.switch"),
    )
    if not hasattr(switch_module, "SwitchEntity"):
        class _SwitchEntity:
            pass

        switch_module.SwitchEntity = _SwitchEntity

    const_module = sys.modules.setdefault("homeassistant.const", types.ModuleType("homeassistant.const"))
    if not hasattr(const_module, "EntityCategory"):
        class _EntityCategory:
            DIAGNOSTIC = "diagnostic"
            CONFIG = "config"

        const_module.EntityCategory = _EntityCategory
    if not hasattr(const_module, "PERCENTAGE"):
        const_module.PERCENTAGE = "%"
    if not hasattr(const_module, "UnitOfEnergy"):
        class _UnitOfEnergy:
            KILO_WATT_HOUR = "kWh"

        const_module.UnitOfEnergy = _UnitOfEnergy
    if not hasattr(const_module, "UnitOfTemperature"):
        class _UnitOfTemperature:
            CELSIUS = "C"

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
            def __class_getitem__(cls, _item):  # noqa: ANN206
                return cls

            def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
                return None

        update_coordinator_module.DataUpdateCoordinator = _DataUpdateCoordinator
    if not hasattr(update_coordinator_module, "UpdateFailed"):
        class _UpdateFailed(Exception):
            pass

        update_coordinator_module.UpdateFailed = _UpdateFailed

    setattr(helpers_module, "update_coordinator", update_coordinator_module)


_ensure_homeassistant_stubs()

from custom_components.helianthus import binary_sensor as binary_sensor_platform
from custom_components.helianthus import fan as fan_platform
from custom_components.helianthus import number as number_platform
from custom_components.helianthus import select as select_platform
from custom_components.helianthus import sensor as sensor_platform
from custom_components.helianthus import switch as switch_platform
from custom_components.helianthus import valve as valve_platform


@pytest.mark.parametrize(
    "circuit_name",
    [
        binary_sensor_platform._circuit_name,
        fan_platform._circuit_name,
        number_platform._circuit_name,
        select_platform._circuit_name,
        sensor_platform.circuit_name,
        switch_platform._circuit_name,
        valve_platform._circuit_name,
    ],
    ids=["binary_sensor", "fan", "number", "select", "sensor", "switch", "valve"],
)
def test_circuit_name_labels_dhw_pseudo_circuit_by_role(circuit_name) -> None:  # noqa: ANN001
    assert circuit_name({"circuit_type": "dhw"}, 9) == "DHW Circuit"
    assert circuit_name({"circuit_type": "dhw"}, 2) == "DHW Circuit 3"
    assert circuit_name({"circuit_type": "heating"}, 0) == "Circuit 1 (Heating)"


class _FakeCoordinator:
    def __init__(self, data) -> None:  # noqa: ANN001
        self.data = data
        self.refresh_requests = 0
        self.last_update_success = True

    async def async_request_refresh(self) -> None:
        self.refresh_requests += 1


class _FakeClient(EbusListingClient):
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def mutation(self, query: str, variables: dict):  # noqa: ANN201
        method, arguments = member_call(query, variables)
        assert method == "set_circuit_config"
        self.calls.append({"query": query, "variables": arguments})
        return call_reply({"success": True, "error": None})


class _FakeEntry:
    def __init__(self, entry_id: str, runtime_fields: dict) -> None:
        self.entry_id = entry_id
        attach_runtime(self, runtime_fields)


class _FakeHass:
    def __init__(self) -> None:
        self.data = {}


def _circuits() -> list[dict]:
    return [
        {
            "index": 0,
            "circuit_type": "heating",
            "has_mixer": True,
            "state": {
                "circuit_pump_unknown_8": True,
                "circuit_mixer_position": 37.8,
                "circuit_flow_temperature": 42.5,
                "circuit_flow_temperature_setpoint": 45.0,
                "calc_flow_temp_c": 44.0,
                "circuit_state": "heating",
                "circuit_room_humidity": 49.2,
                "circuit_dew_point_temperature": 11.1,
                "circuit_pump_operating_time_total": 120.0,
                "circuit_pump_start_count_total": 55,
            },
            "config": {
                "circuit_heating_curve_factor": 1.3,
                "heating_circuit_flow_temperature_setpoint_maximum": 70.0,
                "circuit_flow_temperature_setpoint_minimum": 20.0,
                "heating_circuit_outdoor_temperature_limit_maximum": 22.0,
                "circuit_room_temperature_influence_mode": "modulating",
            },
        },
        {
            "index": 1,
            "circuit_type": "fixed_value",
            "has_mixer": False,
            "state": {
                "circuit_pump_unknown_8": False,
                "circuit_mixer_position": None,
                "circuit_flow_temperature": 31.0,
                "circuit_flow_temperature_setpoint": 33.0,
                "calc_flow_temp_c": 32.5,
                "circuit_state": "standby",
                "circuit_room_humidity": None,
                "circuit_dew_point_temperature": None,
                "circuit_pump_operating_time_total": 10.0,
                "circuit_pump_start_count_total": 3,
            },
            "config": {
                "circuit_heating_curve_factor": 1.0,
                "heating_circuit_flow_temperature_setpoint_maximum": 55.0,
                "circuit_flow_temperature_setpoint_minimum": 15.0,
                "heating_circuit_outdoor_temperature_limit_maximum": 24.0,
                "circuit_room_temperature_influence_mode": "off",
            },
        },
    ]


def _build_payload() -> tuple[dict, _FakeCoordinator, _FakeClient]:
    circuit_coordinator = _FakeCoordinator({"circuits": _circuits()})
    client = _FakeClient()
    payload = {
        "device_coordinator": _FakeCoordinator([]),
        "status_coordinator": _FakeCoordinator({"admission": {"trusted": True}}),
        "semantic_coordinator": _FakeCoordinator({"zones": [], "dhw": None}),
        "energy_coordinator": None,
        "circuit_coordinator": circuit_coordinator,
        "boiler_coordinator": None,
        "graphql_client": client,
        "daemon_device_id": ("helianthus", "daemon-entry-1"),
        "adapter_device_id": ("helianthus", "adapter-entry-1"),
        "regulator_device_id": ("helianthus", "entry-1-bus-BASV-15"),
        "regulator_manufacturer": "Vaillant",
    }
    return payload, circuit_coordinator, client


def test_circuit_fan_platform_is_empty_after_read_only_cleanup() -> None:
    payload, _, _ = _build_payload()
    hass = _FakeHass()
    entry = _FakeEntry("entry-1", payload)
    entities: list = []

    asyncio.run(fan_platform.async_setup_entry(hass, entry, entities.extend))

    assert entities == []


def test_circuit_valve_platform_is_empty_after_read_only_cleanup() -> None:
    payload, _, _ = _build_payload()
    hass = _FakeHass()
    entry = _FakeEntry("entry-1", payload)
    entities: list = []

    asyncio.run(valve_platform.async_setup_entry(hass, entry, entities.extend))

    assert entities == []


def test_circuit_binary_sensor_platform_adds_one_pump_per_circuit() -> None:
    payload, _, _ = _build_payload()
    hass = _FakeHass()
    entry = _FakeEntry("entry-1", payload)
    entities: list = []

    asyncio.run(binary_sensor_platform.async_setup_entry(hass, entry, entities.extend))

    pump_entities = [
        entity
        for entity in entities
        if isinstance(entity, binary_sensor_platform.HelianthusCircuitPumpBinarySensor)
    ]
    assert len(pump_entities) == 2
    assert {entity._attr_unique_id for entity in pump_entities} == {
        "entry-1-circuit-0-binary-circuit_pump_unknown_8",
        "entry-1-circuit-1-binary-circuit_pump_unknown_8",
    }
    first = next(entity for entity in pump_entities if entity._attr_unique_id.endswith("0-binary-circuit_pump_unknown_8"))
    second = next(entity for entity in pump_entities if entity._attr_unique_id.endswith("1-binary-circuit_pump_unknown_8"))
    assert first.is_on is True
    assert second.is_on is False


def test_circuit_sensor_platform_adds_expected_sensors_without_zone_link_attrs() -> None:
    payload, _, _ = _build_payload()
    hass = _FakeHass()
    entry = _FakeEntry("entry-1", payload)
    entities: list = []

    asyncio.run(sensor_platform.async_setup_entry(hass, entry, entities.extend))

    circuit_entities = [
        entity
        for entity in entities
        if isinstance(entity, sensor_platform.HelianthusCircuitSensor)
    ]
    assert len(circuit_entities) == len(_circuits()) * len(sensor_platform.CIRCUIT_SENSOR_FIELDS)

    state_sensor = next(
        entity
        for entity in circuit_entities
        if entity._attr_unique_id == "entry-1-circuit-0-sensor-circuit_state"
    )
    attrs = state_sensor.extra_state_attributes
    assert attrs["circuit_index"] == 0
    assert attrs["circuit_type"] == "heating"
    assert "connected_zone_indices" not in attrs
    assert "connected_zone_names" not in attrs


def test_circuit_sparse_sensors_are_enabled_and_hidden_when_value_null() -> None:
    payload, _, _ = _build_payload()
    payload["circuit_coordinator"].data["circuits"][0]["state"]["calc_flow_temp_c"] = None
    hass = _FakeHass()
    entry = _FakeEntry("entry-1", payload)
    sensor_entities: list = []

    asyncio.run(sensor_platform.async_setup_entry(hass, entry, sensor_entities.extend))

    calc_flow = next(
        entity
        for entity in sensor_entities
        if isinstance(entity, sensor_platform.HelianthusCircuitSensor)
        and entity._attr_unique_id == "entry-1-circuit-0-sensor-calc_flow_temp_c"
    )
    assert getattr(calc_flow, "_attr_entity_registry_enabled_default", True) is True
    assert calc_flow._attr_entity_registry_visible_default is False


def test_circuit_number_select_entities_call_circuit_config_mutation_without_cooling_enabled() -> None:
    payload, circuit_coordinator, client = _build_payload()
    hass = _FakeHass()
    entry = _FakeEntry("entry-1", payload)

    number_entities: list = []
    select_entities: list = []
    switch_entities: list = []
    asyncio.run(number_platform.async_setup_entry(hass, entry, number_entities.extend))
    asyncio.run(select_platform.async_setup_entry(hass, entry, select_entities.extend))
    asyncio.run(switch_platform.async_setup_entry(hass, entry, switch_entities.extend))

    heating_curve = next(
        entity
        for entity in number_entities
        if isinstance(entity, number_platform.HelianthusCircuitNumber) and entity._field.key == "circuit_heating_curve_factor"
    )
    room_temp_control = next(
        entity
        for entity in select_entities
        if isinstance(entity, select_platform.HelianthusCircuitRoomTempControlSelect)
        and entity._attr_unique_id == "entry-1-circuit-0-circuit_room_temperature_influence_mode"
    )

    asyncio.run(heating_curve.async_set_native_value(1.7))
    asyncio.run(room_temp_control.async_select_option("thermostat"))

    fields_written = [call["variables"]["field"] for call in client.calls]
    assert fields_written == ["circuit_heating_curve_factor", "circuit_room_temperature_influence_mode"]
    assert switch_entities == []
    assert circuit_coordinator.refresh_requests == 2


def test_circuit_writable_entities_fail_closed_when_admission_untrusted() -> None:
    payload, circuit_coordinator, client = _build_payload()
    payload["status_coordinator"].data["admission"]["trusted"] = False
    hass = _FakeHass()
    entry = _FakeEntry("entry-1", payload)

    number_entities: list = []
    select_entities: list = []
    asyncio.run(number_platform.async_setup_entry(hass, entry, number_entities.extend))
    asyncio.run(select_platform.async_setup_entry(hass, entry, select_entities.extend))

    heating_curve = next(
        entity
        for entity in number_entities
        if isinstance(entity, number_platform.HelianthusCircuitNumber) and entity._field.key == "circuit_heating_curve_factor"
    )
    room_temp_control = next(
        entity
        for entity in select_entities
        if isinstance(entity, select_platform.HelianthusCircuitRoomTempControlSelect)
    )
    cooling_enabled = switch_platform.HelianthusCircuitCoolingEnabledSwitch(
        coordinator=circuit_coordinator,
        entry_id="entry-1",
        manufacturer="Vaillant",
        client=client,
        circuit_index=0,
        initial_name="Circuit 1",
        status_coordinator=payload["status_coordinator"],
    )

    with pytest.raises(number_platform.HomeAssistantError, match="source admission is not trusted"):
        asyncio.run(heating_curve.async_set_native_value(1.7))
    with pytest.raises(select_platform.HomeAssistantError, match="source admission is not trusted"):
        asyncio.run(room_temp_control.async_select_option("thermostat"))
    with pytest.raises(switch_platform.HomeAssistantError, match="source admission is not trusted"):
        asyncio.run(cooling_enabled.async_turn_on())

    assert client.calls == []


def _gateway_golden_circuits() -> list[dict]:
    """Circuits from the gateway #1004 / PR #1010 semantic_circuits_state golden envelope."""
    import json
    from pathlib import Path

    path = Path(__file__).parent / "fixtures" / "gateway_semantic_circuits_state.golden.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    assert envelope["error"] is None
    return envelope["data"]


def test_circuit_state_token_set_of_gateway_1004_is_exposed_raw_and_fail_safe() -> None:
    circuits = _gateway_golden_circuits()
    payload, circuit_coordinator, _ = _build_payload()
    circuit_coordinator.data = {"circuits": circuits}
    hass = _FakeHass()
    entry = _FakeEntry("entry-1", payload)

    sensors: list = []
    asyncio.run(sensor_platform.async_setup_entry(hass, entry, sensors.extend))
    state_by_index = {
        entity._circuit_index: entity.native_value
        for entity in sensors
        if isinstance(entity, sensor_platform.HelianthusCircuitSensor)
        and entity._field.key == "circuit_state"
    }
    # Tokens are surfaced verbatim: dhw is accepted and unknown_N does not raise.
    assert state_by_index == {
        0: "standby",
        1: "heating",
        2: "cooling",
        3: "dhw",
        4: "unknown_7",
    }

    binaries: list = []
    asyncio.run(binary_sensor_platform.async_setup_entry(hass, entry, binaries.extend))
    pump_by_index = {
        entity._circuit_index: entity.is_on
        for entity in binaries
        if isinstance(entity, binary_sensor_platform.HelianthusCircuitPumpBinarySensor)
    }
    assert pump_by_index == {0: False, 1: True, 2: False, 3: True, 4: False}


class _CircuitSchemaClient:
    """Answers the circuit query like a gateway whose circuit configuration has no frost field."""

    def __init__(self, circuits: list[dict]) -> None:
        self._circuits = circuits
        self.calls: list[str] = []

    async def execute(self, query: str):  # noqa: ANN201
        from custom_components.helianthus.graphql import GraphQLResponseError

        self.calls.append(query)
        if re.search(r"\bfrost_prot_c\b", query):
            raise GraphQLResponseError(
                [{"message": 'Cannot query field "frost_prot_c" on type "CircuitConfig".'}]
            )
        return view_response(query, {"circuits": self._circuits})


def test_circuit_query_does_not_select_the_withdrawn_frost_field() -> None:
    from custom_components.helianthus import coordinator_circuits as coordinator_module

    assert re.search(r"\bfrost_prot_c\b", coordinator_module.QUERY_CIRCUITS) is None


def test_circuit_coordinator_returns_circuits_when_config_has_no_frost_field() -> None:
    from custom_components.helianthus import coordinator_circuits as coordinator_module

    circuits = _circuits()
    for circuit in circuits:
        assert "frost_prot_c" not in circuit["config"]
    client = _CircuitSchemaClient(circuits)
    coordinator = object.__new__(coordinator_module.HelianthusCircuitCoordinator)
    coordinator._client = client  # type: ignore[attr-defined]

    data = asyncio.run(coordinator._async_update_data())

    assert data == {"circuits": circuits}
    assert [circuit["index"] for circuit in data["circuits"]] == [0, 1]
    assert client.calls == [coordinator_module.QUERY_CIRCUITS]
