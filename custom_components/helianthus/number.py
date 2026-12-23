"""Number entities for Helianthus circuits."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import TYPE_CHECKING, Any

from homeassistant.components.number import NumberEntity

if TYPE_CHECKING:
    from .entry_runtime import HelianthusConfigEntry, HelianthusRuntime

try:
    from homeassistant.components.number import NumberMode
except ImportError:
    class NumberMode:  # type: ignore[no-redef]
        BOX = "box"
        SLIDER = "slider"
from homeassistant.const import EntityCategory, PERCENTAGE, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .admission import assert_admission_trusted, status_admission_trusted
from .coordinator_ebusreg import call_ebus_method
from .device_ids import circuit_display_name, circuit_identifier, cylinder_identifier
from .entity_updates import async_write_entity_state_if_enabled
from .graphql import GraphQLClient, GraphQLClientError, GraphQLResponseError
from .semantic_operations import HEATING_FLOW_MAXIMUM_SETTING, async_send_setting
from .semantic_setting_entities import SettingControl, setup_semantic_settings
from .thermal_lens_entities import (
    BOILER_RECORD, DHW_FLOW_MAXIMUM, HEATING_FLOW_MAXIMUM, LensJoinedEntity, ResourceLens,
)

_SET_CIRCUIT_CONFIG_MUTATION = """
mutation SetCircuitConfig($key: member_key_input!, $input: String) {
  ebusreg_call(key: $key, input: $input) {
    native
    error
  }
}
"""

_SET_SYSTEM_CONFIG_MUTATION = """
mutation SetSystemConfig($key: member_key_input!, $input: String) {
  ebusreg_call(key: $key, input: $input) {
    native
    error
  }
}
"""

_SET_BOILER_CONFIG_MUTATION = """
mutation SetBoilerConfig($key: member_key_input!, $input: String) {
  ebusreg_call(key: $key, input: $input) {
    native
    error
  }
}
"""

_FM5_MODE_INTERPRETED = "INTERPRETED"

# Names of the settings of shared devices, by operation; another operation takes
# the name of its argument.
_SEMANTIC_SETTING_NUMBER_FIELDS = (
    ("pv_operation_set_active_power_limit", "Active power limit"),
    ("pv_operation_set_export_limit", "Export power limit"),
    ("storage_operation_set_charge_limit", "Charge power limit {component}"),
    ("storage_operation_set_discharge_limit", "Discharge power limit {component}"),
    ("evse_operation_set_allocated_current", "Allocated current limit {component}"),
    ("evse_operation_set_allocated_current_with_expiry", "Allocated current limit with expiry {component}"),
    ("energy_operation_set_consumption_limit", "Consumption power limit {component}"),
    ("energy_operation_set_production_limit", "Production power limit {component}"),
)


@dataclass(frozen=True)
class CircuitNumberField:
    key: str
    label: str
    minimum: float
    maximum: float
    step: float
    unit: str | None = None
    icon: str | None = None
    config_key: str | None = None
    translation_key: str | None = None


@dataclass(frozen=True)
class SystemNumberField:
    mutation_field: str
    config_key: str
    label: str
    minimum: float
    maximum: float
    step: float
    unit: str | None = None
    cast_int: bool = False
    icon: str | None = None
    sensitive: bool = False
    translation_key: str | None = None


@dataclass(frozen=True)
class CylinderNumberField:
    key: str
    label: str
    minimum: float
    maximum: float
    step: float
    unit: str | None = None
    icon: str | None = None
    translation_key: str | None = None


@dataclass(frozen=True)
class BoilerNumberField:
    mutation_field: str
    config_key: str
    label: str
    minimum: float
    maximum: float
    step: float
    unit: str | None = None
    icon: str | None = None
    sensitive: bool = False
    translation_key: str | None = None


def _number_translation_key(
    field: CircuitNumberField | SystemNumberField | CylinderNumberField | BoilerNumberField,
) -> str:
    if field.translation_key:
        return field.translation_key
    key = getattr(field, "key", None)
    if isinstance(key, str) and key:
        return key
    return field.mutation_field


_CIRCUIT_NUMBER_FIELDS = [
    CircuitNumberField("circuit_heating_curve_factor", "Heating Curve", 0.1, 4.0, 0.1, config_key="circuit_heating_curve_factor", icon="mdi:chart-bell-curve-cumulative"),
    CircuitNumberField(
        "heating_circuit_flow_temperature_setpoint_maximum",
        "Flow Temperature Maximum",
        15.0,
        80.0,
        1.0,
        UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer-chevron-up",
        config_key="heating_circuit_flow_temperature_setpoint_maximum",
    ),
    CircuitNumberField(
        "circuit_flow_temperature_setpoint_minimum",
        "Flow Temperature Minimum",
        5.0,
        30.0,
        1.0,
        UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer-chevron-down",
        config_key="circuit_flow_temperature_setpoint_minimum",
    ),
    CircuitNumberField(
        "heating_circuit_outdoor_temperature_limit_maximum",
        "Summer Limit",
        15.0,
        30.0,
        1.0,
        UnitOfTemperature.CELSIUS,
        icon="mdi:weather-sunny",
        config_key="heating_circuit_outdoor_temperature_limit_maximum",
    ),
]

_SYSTEM_NUMBER_FIELDS = [
    SystemNumberField(
        mutation_field="heating_outdoor_bivalence_temperature_limit",
        config_key="heating_outdoor_bivalence_temperature_limit",
        label="HC Bivalence Point",
        minimum=-20.0,
        maximum=30.0,
        step=1.0,
        unit=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer",
    ),
    SystemNumberField(
        mutation_field="dhw_outdoor_bivalence_temperature_limit",
        config_key="dhw_outdoor_bivalence_temperature_limit",
        label="DHW Bivalence Point",
        minimum=-20.0,
        maximum=20.0,
        step=1.0,
        unit=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer",
    ),
    SystemNumberField(
        mutation_field="heating_flow_temperature_setpoint_maximum_at_heat_pump_fault",
        config_key="heating_flow_temperature_setpoint_maximum_at_heat_pump_fault",
        label="HC Emergency Temperature",
        minimum=20.0,
        maximum=80.0,
        step=1.0,
        unit=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer-alert",
    ),
    SystemNumberField(
        mutation_field="dhw_flow_temperature_setpoint_maximum",
        config_key="dhw_flow_temperature_setpoint_maximum",
        label="HWC Max Flow Temperature",
        minimum=15.0,
        maximum=80.0,
        step=1.0,
        unit=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer-chevron-up",
    ),
    SystemNumberField(
        mutation_field="room_humidity_limit_maximum",
        config_key="room_humidity_limit_maximum",
        label="Max Room Humidity",
        minimum=30.0,
        maximum=80.0,
        step=1.0,
        unit=PERCENTAGE,
        cast_int=True,
        icon="mdi:water-percent",
    ),
]

_CYLINDER_NUMBER_FIELDS = [
    CylinderNumberField(
        key="max_setpoint_c",
        label="Max Setpoint",
        minimum=20.0,
        maximum=80.0,
        step=1.0,
        unit=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer-high",
    ),
    CylinderNumberField(
        key="charge_hysteresis_c",
        label="Charge Hysteresis",
        minimum=0.0,
        maximum=30.0,
        step=1.0,
        unit=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer",
    ),
    CylinderNumberField(
        key="charge_offset_c",
        label="Charge Offset",
        minimum=-20.0,
        maximum=20.0,
        step=1.0,
        unit=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer",
    ),
]

_BOILER_NUMBER_FIELDS = [
    BoilerNumberField(
        mutation_field="maximum_heating_flow_temperature_setpoint",
        config_key="maximum_heating_flow_temperature_setpoint",
        label="CH Max Flow Setpoint",
        minimum=20.0,
        maximum=80.0,
        step=1.0,
        unit=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer-chevron-up",
    ),
    BoilerNumberField(
        mutation_field="maximum_dhw_flow_temperature_setpoint",
        config_key="maximum_dhw_flow_temperature_setpoint",
        label="DHW Max Flow Setpoint",
        minimum=30.0,
        maximum=65.0,
        step=1.0,
        unit=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer-chevron-up",
    ),
    BoilerNumberField(
        mutation_field="heating_partial_load_power",
        config_key="heating_partial_load_power",
        label="CH Partload",
        minimum=0.0,
        maximum=40.0,
        step=0.1,
        unit="kW",
        icon="mdi:lightning-bolt",
    ),
    BoilerNumberField(
        mutation_field="dhw_partial_load_power",
        config_key="dhw_partial_load_power",
        label="DHW Partload",
        minimum=0.0,
        maximum=40.0,
        step=0.1,
        unit="kW",
        icon="mdi:lightning-bolt",
    ),
]


def _parse_circuit_index(value: object | None) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed < 0:
        return None
    return parsed


def _circuit_name(circuit: dict[str, Any], index: int) -> str:
    return circuit_display_name(circuit, index)


def _fm5_mode(payload: dict[str, Any] | None) -> str:
    if not isinstance(payload, dict):
        return "ABSENT"
    mode = str(payload.get("fm5_semantic_mode") or "ABSENT").strip().upper()
    if mode not in {"INTERPRETED", "GPIO_ONLY", "ABSENT"}:
        return "ABSENT"
    return mode

_BOILER_NUMBER_ELEMENTS = {
    "maximum_heating_flow_temperature_setpoint": HEATING_FLOW_MAXIMUM,
    "maximum_dhw_flow_temperature_setpoint": DHW_FLOW_MAXIMUM,
}


async def async_setup_entry(
    hass, entry: HelianthusConfigEntry, async_add_entities
) -> None:
    data = entry.runtime_data
    coordinator = data.coordinators.circuit_coordinator
    system_coordinator = data.coordinators.system_coordinator
    fm5_coordinator = data.coordinators.fm5_coordinator
    boiler_coordinator = data.coordinators.boiler_coordinator
    boiler_device_id = data.identities.boiler_device_id
    manufacturer = data.identities.regulator_manufacturer or "Helianthus"
    client = data.connection.client
    status_coordinator = data.coordinators.status_coordinator
    regulator_device_id = data.identities.regulator_device_id
    vr71_device_id = data.identities.vr71_device_id or regulator_device_id

    entities: list[NumberEntity] = []
    if boiler_coordinator and boiler_device_id:
        for field in _BOILER_NUMBER_FIELDS:
            entities.append(
                HelianthusBoilerNumber(
                    coordinator=boiler_coordinator,
                    entry_id=entry.entry_id,
                    manufacturer=manufacturer,
                    client=client,
                    status_coordinator=status_coordinator,
                    boiler_device_id=boiler_device_id,
                    field=field,
                    runtime=data,
                )
            )

    if coordinator and coordinator.data:
        for circuit in coordinator.data.get("circuits", []) or []:
            if not isinstance(circuit, dict):
                continue
            index = _parse_circuit_index(circuit.get("index"))
            if index is None:
                continue
            initial_name = _circuit_name(circuit, index)
            for field in _CIRCUIT_NUMBER_FIELDS:
                entities.append(
                    HelianthusCircuitNumber(
                        coordinator=coordinator,
                        entry_id=entry.entry_id,
                        manufacturer=manufacturer,
                        client=client,
                        status_coordinator=status_coordinator,
                        circuit_index=index,
                        initial_name=initial_name,
                        field=field,
                    )
                )

    if system_coordinator and system_coordinator.data and regulator_device_id:
        for field in _SYSTEM_NUMBER_FIELDS:
            entities.append(
                HelianthusSystemNumber(
                    coordinator=system_coordinator,
                    entry_id=entry.entry_id,
                    manufacturer=manufacturer,
                    client=client,
                    status_coordinator=status_coordinator,
                    regulator_device_id=regulator_device_id,
                    field=field,
                )
            )

    async_add_entities(entities)
    setup_semantic_settings(hass, data, entry.entry_id, "number", HelianthusSettingNumber, async_add_entities)
    if entities and hasattr(status_coordinator, "async_add_listener"):
        def _handle_admission_update() -> None:
            for entity in entities:
                async_write_entity_state_if_enabled(entity)

        unsub = status_coordinator.async_add_listener(_handle_admission_update)
        data.listeners.unsub_listeners.append(unsub)


def _assert_admission_trusted(status_coordinator: object | None) -> None:
    try:
        assert_admission_trusted(status_admission_trusted(status_coordinator))
    except RuntimeError as exc:
        raise HomeAssistantError(str(exc)) from exc


class HelianthusBoilerNumber(LensJoinedEntity, CoordinatorEntity, NumberEntity):
    """Writable boiler configuration number on the physical BAI00 device."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        client: GraphQLClient | None,
        boiler_device_id: tuple[str, str],
        field: BoilerNumberField,
        status_coordinator: object | None = None,
        runtime: HelianthusRuntime | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._runtime = runtime
        self._lens = ResourceLens(runtime, BOILER_RECORD)
        element = _BOILER_NUMBER_ELEMENTS.get(field.mutation_field)
        self._lens_elements = () if element is None else (element,)
        self._manufacturer = manufacturer
        self._client = client
        self._status_coordinator = status_coordinator
        self._boiler_device_id = boiler_device_id
        self._field = field
        self._attr_unique_id = f"{entry_id}-boiler-number-{field.mutation_field}"
        self._attr_translation_key = _number_translation_key(field)
        self._attr_native_min_value = field.minimum
        self._attr_native_max_value = field.maximum
        self._attr_native_step = field.step
        if field.unit is not None:
            self._attr_native_unit_of_measurement = field.unit
        if field.icon is not None:
            self._attr_icon = field.icon
        self._attr_entity_registry_visible_default = (
            not field.sensitive and self.native_value is not None
        )

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={self._boiler_device_id},
            manufacturer=self._manufacturer,
        )

    @property
    def available(self) -> bool:
        base_available = getattr(super(), "available", True)
        return bool(base_available) and status_admission_trusted(self._status_coordinator)

    @property
    def native_value(self) -> float | None:
        payload = self.coordinator.data or {}
        boiler_status = payload.get("boiler_status") if isinstance(payload, dict) else None
        config = boiler_status.get("config") if isinstance(boiler_status, dict) else {}
        value = self._joined_value(config.get(self._field.config_key))
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        if value < self._field.minimum or value > self._field.maximum:
            raise HomeAssistantError(
                f"Value {value} outside allowed range [{self._field.minimum}, {self._field.maximum}]"
            )
        if self._client is None:
            raise HomeAssistantError("GraphQL client is unavailable")
        _assert_admission_trusted(self._status_coordinator)
        if HEATING_FLOW_MAXIMUM in self._lens_elements and await async_send_setting(
            self._runtime, BOILER_RECORD, HEATING_FLOW_MAXIMUM_SETTING, float(value)
        ):
            await self.coordinator.async_request_refresh()
            return

        variables = {"field": self._field.mutation_field, "value": str(float(value))}
        try:
            result = await call_ebus_method(
                self._client, _SET_BOILER_CONFIG_MUTATION, "set_boiler_config", variables
            )
        except (GraphQLClientError, GraphQLResponseError) as exc:
            raise HomeAssistantError(f"Helianthus write failed: {exc}") from exc

        if isinstance(result, dict) and result.get("success"):
            await self.coordinator.async_request_refresh()
            return

        error = ""
        if isinstance(result, dict):
            error = str(result.get("error") or "")
        message = error or "unknown error"
        raise HomeAssistantError(f"Helianthus write failed: {message}")


class HelianthusCircuitNumber(CoordinatorEntity, NumberEntity):
    """Writable circuit configuration number."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        client: GraphQLClient | None,
        circuit_index: int,
        initial_name: str,
        field: CircuitNumberField,
        status_coordinator: object | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._manufacturer = manufacturer
        self._client = client
        self._status_coordinator = status_coordinator
        self._circuit_index = circuit_index
        self._initial_name = initial_name
        self._field = field
        self._attr_unique_id = f"{entry_id}-circuit-{circuit_index}-number-{field.key}"
        self._attr_translation_key = _number_translation_key(field)
        self._attr_native_min_value = field.minimum
        self._attr_native_max_value = field.maximum
        self._attr_native_step = field.step
        if field.unit is not None:
            self._attr_native_unit_of_measurement = field.unit
        if field.icon is not None:
            self._attr_icon = field.icon
        self._attr_entity_registry_visible_default = self.native_value is not None

    def _circuit(self) -> dict[str, Any]:
        payload = self.coordinator.data or {}
        for circuit in payload.get("circuits", []) or []:
            if not isinstance(circuit, dict):
                continue
            if _parse_circuit_index(circuit.get("index")) == self._circuit_index:
                return circuit
        return {}

    def _device_name(self) -> str:
        circuit = self._circuit()
        if circuit:
            return _circuit_name(circuit, self._circuit_index)
        return self._initial_name

    @property
    def device_info(self) -> DeviceInfo:
        identifier = circuit_identifier(self._entry_id, self._circuit_index)
        return DeviceInfo(
            identifiers={identifier},
            manufacturer=self._manufacturer,
            model="Circuit",
            name=self._device_name(),
        )

    @property
    def available(self) -> bool:
        base_available = getattr(super(), "available", True)
        return bool(base_available) and status_admission_trusted(self._status_coordinator)

    @property
    def native_value(self) -> float | None:
        circuit = self._circuit()
        config = circuit.get("config") if isinstance(circuit.get("config"), dict) else {}
        value = config.get(self._field.config_key or self._field.key)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        if value < self._field.minimum or value > self._field.maximum:
            raise HomeAssistantError(
                f"Value {value} outside allowed range [{self._field.minimum}, {self._field.maximum}]"
            )
        if self._field.key not in {field.key for field in _CIRCUIT_NUMBER_FIELDS}:
            raise HomeAssistantError("Unsupported circuit control")
        if self._client is None:
            raise HomeAssistantError("GraphQL client is unavailable")
        _assert_admission_trusted(self._status_coordinator)

        variables = {
            "index": int(self._circuit_index),
            "field": self._field.key,
            "value": str(float(value)),
        }
        try:
            result = await call_ebus_method(
                self._client, _SET_CIRCUIT_CONFIG_MUTATION, "set_circuit_config", variables
            )
        except (GraphQLClientError, GraphQLResponseError) as exc:
            raise HomeAssistantError(f"Helianthus write failed: {exc}") from exc

        if isinstance(result, dict) and result.get("success"):
            await self.coordinator.async_request_refresh()
            return

        error = ""
        if isinstance(result, dict):
            error = str(result.get("error") or "")
        message = error or "unknown error"
        raise HomeAssistantError(f"Helianthus write failed: {message}")


class HelianthusSystemNumber(CoordinatorEntity, NumberEntity):
    """Writable system configuration number for supported controller families."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        client: GraphQLClient | None,
        regulator_device_id: tuple[str, str],
        field: SystemNumberField,
        status_coordinator: object | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._manufacturer = manufacturer
        self._client = client
        self._status_coordinator = status_coordinator
        self._regulator_device_id = regulator_device_id
        self._field = field
        self._attr_unique_id = f"{entry_id}-system-number-{field.mutation_field}"
        self._attr_translation_key = _number_translation_key(field)
        self._attr_native_min_value = field.minimum
        self._attr_native_max_value = field.maximum
        self._attr_native_step = field.step
        if field.unit is not None:
            self._attr_native_unit_of_measurement = field.unit
        if field.icon is not None:
            self._attr_icon = field.icon
        if field.sensitive:
            self._attr_entity_registry_visible_default = False

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={self._regulator_device_id},
            manufacturer=self._manufacturer,
        )

    @property
    def available(self) -> bool:
        base_available = getattr(super(), "available", True)
        return bool(base_available) and status_admission_trusted(self._status_coordinator)

    def _effective_bounds(self) -> tuple[float, float]:
        fallback = (self._field.minimum, self._field.maximum)
        if self._field.mutation_field != "dhw_outdoor_bivalence_temperature_limit":
            return fallback
        payload = self.coordinator.data
        config = payload.get("config") if isinstance(payload, dict) else None
        bound = config.get("dhw_outdoor_bivalence_temperature_limit_bound") if isinstance(config, dict) else None
        if not isinstance(bound, dict) or bound.get("source") not in (
            "controller_profile", "unmatched_policy"
        ):
            return fallback
        minimum, maximum = bound.get("min_c"), bound.get("max_c")
        if any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            for value in (minimum, maximum)
        ):
            return fallback
        try:
            minimum, maximum = float(minimum), float(maximum)
        except OverflowError:
            return fallback
        if not math.isfinite(minimum) or not math.isfinite(maximum) or minimum > maximum:
            return fallback
        return minimum, maximum

    @property
    def native_min_value(self) -> float:
        return self._effective_bounds()[0]

    @property
    def native_max_value(self) -> float:
        return self._effective_bounds()[1]

    @property
    def native_value(self) -> float | None:
        payload = self.coordinator.data or {}
        config = payload.get("config") if isinstance(payload.get("config"), dict) else {}
        value = config.get(self._field.config_key)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        minimum, maximum = self._effective_bounds()
        if value < minimum or value > maximum or (
            self._field.mutation_field == "dhw_outdoor_bivalence_temperature_limit" and not math.isfinite(value)
        ):
            raise HomeAssistantError(
                f"Value {value} outside allowed range [{minimum}, {maximum}]"
            )
        if self._client is None:
            raise HomeAssistantError("GraphQL client is unavailable")
        _assert_admission_trusted(self._status_coordinator)

        payload_value = (
            str(int(round(value)))
            if self._field.cast_int
            else str(float(value))
        )
        variables = {
            "field": self._field.mutation_field,
            "value": payload_value,
        }
        try:
            result = await call_ebus_method(
                self._client, _SET_SYSTEM_CONFIG_MUTATION, "set_system_config", variables
            )
        except (GraphQLClientError, GraphQLResponseError) as exc:
            raise HomeAssistantError(f"Helianthus write failed: {exc}") from exc

        if isinstance(result, dict) and result.get("success"):
            await self.coordinator.async_request_refresh()
            return

        error = ""
        if isinstance(result, dict):
            error = str(result.get("error") or "")
        message = error or "unknown error"
        raise HomeAssistantError(f"Helianthus write failed: {message}")


class HelianthusCylinderConfigNumber(CoordinatorEntity, NumberEntity):
    """Read-only interpreted cylinder configuration number."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        parent_device_id: tuple[str, str] | None,
        cylinder_index: int,
        field: CylinderNumberField,
    ) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._manufacturer = manufacturer
        self._parent_device_id = parent_device_id
        self._cylinder_index = cylinder_index
        self._field = field
        self._attr_unique_id = f"{entry_id}-cylinder-{cylinder_index}-number-{field.key}"
        self._attr_translation_key = _number_translation_key(field)
        self._attr_native_min_value = field.minimum
        self._attr_native_max_value = field.maximum
        self._attr_native_step = field.step
        if field.unit is not None:
            self._attr_native_unit_of_measurement = field.unit
        if field.icon is not None:
            self._attr_icon = field.icon

    def _cylinder(self) -> dict[str, Any]:
        payload = self.coordinator.data or {}
        for cylinder in payload.get("cylinders", []) if isinstance(payload, dict) else []:
            if not isinstance(cylinder, dict):
                continue
            index = _parse_circuit_index(cylinder.get("index"))
            if index == self._cylinder_index:
                return cylinder
        return {}

    @property
    def available(self) -> bool:
        payload = self.coordinator.data if isinstance(self.coordinator.data, dict) else None
        return _fm5_mode(payload) == _FM5_MODE_INTERPRETED

    @property
    def device_info(self) -> DeviceInfo:
        info = {
            "identifiers": {cylinder_identifier(self._entry_id, self._cylinder_index)},
            "manufacturer": self._manufacturer,
            "model": "Cylinder",
            "name": f"Cylinder {self._cylinder_index + 1}",
        }
        if self._parent_device_id is not None:
            info["via_device"] = self._parent_device_id
        return DeviceInfo(**info)

    @property
    def native_value(self) -> float | None:
        value = self._cylinder().get(self._field.key)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        raise HomeAssistantError("Helianthus cylinder config numbers are read-only in this profile")


class HelianthusSettingNumber(SettingControl, NumberEntity):
    """One quantity setting of a shared device, with the limits of the device."""

    _attr_mode = NumberMode.BOX

    def __init__(self, discovery, setting, device, component) -> None:
        super().__init__(discovery, setting, device, component, dict(_SEMANTIC_SETTING_NUMBER_FIELDS))
        presentation = self.presentation()[0]
        self._attr_native_unit_of_measurement = presentation.display_unit
        self._attr_device_class = presentation.device_class

    @property
    def native_min_value(self) -> float:
        return self.limits()[0]

    @property
    def native_max_value(self) -> float:
        return self.limits()[1]

    @property
    def native_step(self) -> float | None:
        return self.step()

    @property
    def native_value(self) -> float | None:
        value = self.reported()
        return None if value is None else float(value)

    async def async_set_native_value(self, value: float) -> None:
        await self.async_send(self.wire_quantity(value))
