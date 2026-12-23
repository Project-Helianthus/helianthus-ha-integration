"""Water heater entity for Helianthus DHW."""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING, Any

from homeassistant.components.water_heater import WaterHeaterEntity
from homeassistant.components.water_heater import WaterHeaterEntityFeature
from homeassistant.const import ATTR_TEMPERATURE
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .admission import assert_admission_trusted, status_admission_trusted
from .coordinator_ebusreg import call_ebus_method
from .device_ids import dhw_identifier
from .entity_updates import async_write_entity_state_if_enabled
from .graphql import GraphQLClient, GraphQLClientError, GraphQLResponseError
from .semantic_freshness import semantic_target_available, semantic_target_is_stale
from .semantic_operations import DHW_MODE_SETTING, DHW_TEMPERATURE_SETTING, async_send_setting
from .thermal_lens_entities import (
    DHW_MODE, DHW_RECORD, DHW_SETPOINT, DHW_TEMPERATURE, LensJoinedEntity, ResourceLens,
)

if TYPE_CHECKING:
    from .entry_runtime import HelianthusConfigEntry, HelianthusRuntime

_INVOKE_SET_EXT_REGISTER = """
mutation SetExtRegister($key: member_key_input!, $input: String) {
  ebusreg_call(key: $key, input: $input) {
    native
    error
  }
}
"""

_DHW_GROUP = 0x01
_DHW_INSTANCE = 0x00
_DHW_OP_MODE_ADDR = 0x0003
_DHW_TARGET_TEMP_ADDR = 0x0004
_DHW_MODE_VALUES = {"off": 0, "auto": 1, "manual": 2}

_DHW_WRITABLE_REGISTERS: dict[int, str] = {
    _DHW_OP_MODE_ADDR: "configuration.domestic_hot_water.operation_mode",
    _DHW_TARGET_TEMP_ADDR: "configuration.domestic_hot_water.tapping_setpoint",
}


async def async_setup_entry(
    hass, entry: HelianthusConfigEntry, async_add_entities
) -> None:
    data = entry.runtime_data
    coordinator = data.coordinators.semantic_coordinator
    via_device = data.identities.regulator_device_id or data.identities.adapter_device_id
    manufacturer = data.identities.regulator_manufacturer or "Helianthus"
    client = data.connection.client
    regulator_bus_address = data.identities.regulator_bus_address
    status_coordinator = data.coordinators.status_coordinator

    current = coordinator.data if isinstance(coordinator.data, dict) else {}
    if not isinstance(current.get("dhw"), dict):
        return

    entity = HelianthusDhwWaterHeater(
        entry.entry_id,
        coordinator,
        via_device,
        manufacturer,
        client,
        regulator_bus_address,
        status_coordinator,
        runtime=data,
    )
    async_add_entities([entity])
    if hasattr(status_coordinator, "async_add_listener"):
        def _handle_admission_update() -> None:
            async_write_entity_state_if_enabled(entity)

        unsub = status_coordinator.async_add_listener(_handle_admission_update)
        data.listeners.unsub_listeners.append(unsub)


class HelianthusDhwWaterHeater(LensJoinedEntity, CoordinatorEntity, WaterHeaterEntity):
    """DHW water heater entity."""

    _lens_elements = (DHW_TEMPERATURE, DHW_MODE, DHW_SETPOINT)

    _attr_has_entity_name = True
    _attr_icon = "mdi:water-boiler"
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        WaterHeaterEntityFeature.TARGET_TEMPERATURE | WaterHeaterEntityFeature.OPERATION_MODE
    )

    def __init__(
        self,
        entry_id: str,
        coordinator,
        via_device: tuple[str, str] | None,
        manufacturer: str,
        client: GraphQLClient | None,
        regulator_bus_address: int | None,
        status_coordinator: object | None,
        *,
        runtime: HelianthusRuntime | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._runtime = runtime
        self._lens = ResourceLens(runtime, DHW_RECORD)
        self._entry_id = entry_id
        self._via_device = via_device
        self._manufacturer = manufacturer
        self._client = client
        self._regulator_bus_address = regulator_bus_address
        self._status_coordinator = status_coordinator
        self._attr_name = None
        self._attr_unique_id = f"{entry_id}-dhw"

    def _dhw(self) -> dict[str, Any]:
        if not self.coordinator.data:
            return {}
        return self.coordinator.data.get("dhw") or {}

    def _dhw_state(self) -> dict[str, Any]:
        return self._dhw().get("state") or {}

    def _dhw_config(self) -> dict[str, Any]:
        return self._dhw().get("config") or {}

    @property
    def available(self) -> bool:
        base_available = getattr(super(), "available", True)
        return (
            bool(base_available)
            and status_admission_trusted(self._status_coordinator)
            and semantic_target_available(self.coordinator, "dhw")
            and bool(self._dhw())
        )

    @property
    def device_info(self) -> DeviceInfo:
        identifier = dhw_identifier(self._entry_id)
        via = self._via_device
        return DeviceInfo(
            identifiers={identifier},
            manufacturer=self._manufacturer,
            model="Virtual DHW",
            name=self.name,
            via_device=via,
        )

    @property
    def current_temperature(self) -> float | None:
        value = self._lens.value(DHW_TEMPERATURE, self._dhw_state().get("dhw_temperature"))
        return float(value) if value is not None else None

    @property
    def target_temperature(self) -> float | None:
        value = self._lens.value(DHW_SETPOINT, self._dhw_config().get("dhw_temperature_setpoint"))
        return float(value) if value is not None else None

    @property
    def current_operation(self) -> str | None:
        native = self._dhw_config().get("dhw_operating_mode")
        mode = str(self._lens.value(DHW_MODE, native, str) or "").strip().lower()
        if mode in {"off", "auto", "manual"}:
            return mode
        if mode == "heat":
            return "manual"
        return mode or None

    @property
    def operation_list(self) -> list[str]:
        return ["off", "auto", "manual"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "is_stale": semantic_target_is_stale(self.coordinator, "dhw")
        }
        config = self._dhw_config()
        state = self._dhw_state()
        preset = str(config.get("preset") or "").strip().lower()
        if preset in {"auto", "schedule"}:
            attrs["preset"] = "schedule"
        elif preset in {"manual"}:
            attrs["preset"] = "manual"
        elif preset in {"quickveto", "quick_veto", "qv"}:
            attrs["preset"] = "quickveto"
        elif preset in {"holiday", "away"}:
            attrs["preset"] = "away"
        elif preset:
            attrs["preset"] = preset
        demand = state.get("heating_demand_pct")
        if demand is not None:
            attrs["heating_demand_pct"] = demand
        special = state.get("dhw_special_function_mode")
        if special is not None and str(special).strip() != "":
            attrs["special_function"] = special
        for field in ("operation_mode_changeable",):
            if field in config:
                attrs[field] = config[field]
        if "overrun_active" in state:
            attrs["overrun_active"] = state["overrun_active"]
        return attrs

    async def async_set_temperature(self, **kwargs: Any) -> None:
        value = kwargs.get(ATTR_TEMPERATURE)
        if value is None:
            raise HomeAssistantError("temperature is required")
        payload = list(struct.pack("<f", float(value)))
        self._assert_dhw_writable()
        if not await async_send_setting(self._runtime, DHW_RECORD, DHW_TEMPERATURE_SETTING, float(value)):
            await self._write_ext_register(_DHW_TARGET_TEMP_ADDR, payload)
            await self._lens.async_refresh()
        await self.coordinator.async_request_refresh()

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        token = str(operation_mode or "").strip().lower()
        mode = "manual" if token == "heat" else token
        if mode not in _DHW_MODE_VALUES:
            raise HomeAssistantError(f"Unsupported operation mode: {operation_mode}")
        self._assert_dhw_writable()
        if not await async_send_setting(self._runtime, DHW_RECORD, DHW_MODE_SETTING, mode):
            await self._write_ext_register(_DHW_OP_MODE_ADDR, [_DHW_MODE_VALUES[mode], 0x00])
        await self.coordinator.async_request_refresh()

    def _assert_dhw_writable(self) -> None:
        """Refuse a write while the DHW data or the admission is not current."""
        if bool(getattr(self.coordinator, "dhw_is_stale", False)):
            raise HomeAssistantError("DHW semantic data is stale; write blocked")
        if not bool(getattr(self.coordinator, "last_update_success", True)) or not self._dhw():
            raise HomeAssistantError("Current DHW semantic data is unavailable; write blocked")
        try:
            assert_admission_trusted(status_admission_trusted(self._status_coordinator))
        except RuntimeError as exc:
            raise HomeAssistantError(str(exc)) from exc

    async def _write_ext_register(self, addr: int, data: list[int]) -> None:
        if addr not in _DHW_WRITABLE_REGISTERS:
            raise HomeAssistantError(
                f"Write blocked for state register 0x{addr:04x}; only configuration registers are writable"
            )
        if self._client is None:
            raise HomeAssistantError("GraphQL client is unavailable")
        if self._regulator_bus_address is None:
            raise HomeAssistantError("Regulator address is unavailable")
        self._assert_dhw_writable()

        variables = {
            "address": int(self._regulator_bus_address),
            "plane": "system",
            "method": "set_ext_register",
            "params": {
                "opcode": 0x02,
                "group": _DHW_GROUP,
                "instance": int(_DHW_INSTANCE),
                "addr": int(addr),
                "data": [int(v) & 0xFF for v in data],
            },
        }
        try:
            invoke = await call_ebus_method(
                self._client, _INVOKE_SET_EXT_REGISTER, "invoke", variables
            )
        except (GraphQLClientError, GraphQLResponseError) as exc:
            raise HomeAssistantError(f"Helianthus write failed: {exc}") from exc

        if not isinstance(invoke, dict):
            raise HomeAssistantError("Helianthus write failed: malformed response")
        if invoke.get("ok"):
            return
        error = invoke.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "unknown error")
            code = str(error.get("code") or "")
            category = str(error.get("category") or "")
            details = ", ".join([part for part in [code, category] if part])
            if details:
                raise HomeAssistantError(f"Helianthus write failed: {message} ({details})")
            raise HomeAssistantError(f"Helianthus write failed: {message}")
        raise HomeAssistantError("Helianthus write failed")
