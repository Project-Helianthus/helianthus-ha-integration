"""Switch entities for Helianthus circuits."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .admission import assert_admission_trusted, status_admission_trusted
from .const import DOMAIN
from .coordinator_ebusreg import call_ebus_method
from .device_ids import circuit_display_name, circuit_identifier, solar_identifier
from .graphql import GraphQLClient, GraphQLClientError, GraphQLResponseError
from .semantic_setting_entities import SettingControl, setup_semantic_settings

_SET_CIRCUIT_CONFIG_MUTATION = """
mutation SetCircuitConfig($key: member_key_input!, $input: String) {
  ebusreg_call(key: $key, input: $input) {
    native
    error
  }
}
"""

_FM5_MODE_INTERPRETED = "INTERPRETED"

# Names of the settings of shared devices, by operation; another operation takes
# the name of its argument. The first two switches release a limit.
_SEMANTIC_SETTING_SWITCH_FIELDS = (
    ("pv_operation_set_active_power_limit", "Active power limit enabled"),
    ("evse_operation_set_allocated_current", "Allocated current limit enabled {component}"),
)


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


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    async_add_entities([])
    setup_semantic_settings(hass, entry.runtime_data, entry.entry_id, "switch", _setting_switch, async_add_entities)


def _assert_admission_trusted(status_coordinator: object | None) -> None:
    try:
        assert_admission_trusted(status_admission_trusted(status_coordinator))
    except RuntimeError as exc:
        raise HomeAssistantError(str(exc)) from exc


_SWITCH_FIELDS = (
    ("cooling_enabled", "Cooling Enabled"),
    ("solar_switch", "{label}"),
)


class HelianthusCircuitCoolingEnabledSwitch(CoordinatorEntity, SwitchEntity):
    """Writable switch for circuit cooling mode."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:snowflake"

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        client: GraphQLClient | None,
        circuit_index: int,
        initial_name: str,
        status_coordinator: object | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._manufacturer = manufacturer
        self._client = client
        self._status_coordinator = status_coordinator
        self._circuit_index = circuit_index
        self._initial_name = initial_name
        self._attr_unique_id = f"{entry_id}-circuit-{circuit_index}-circuit_cooling_enabled"
        self._attr_translation_key = _SWITCH_FIELDS[0][0]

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
    def is_on(self) -> bool | None:
        circuit = self._circuit()
        config = circuit.get("config") if isinstance(circuit.get("config"), dict) else {}
        value = config.get("circuit_cooling_enabled")
        if isinstance(value, bool):
            return value
        return None

    async def _write(self, enabled: bool) -> None:
        if self._client is None:
            raise HomeAssistantError("GraphQL client is unavailable")
        _assert_admission_trusted(self._status_coordinator)

        variables = {
            "index": int(self._circuit_index),
            "field": "circuit_cooling_enabled",
            "value": "true" if enabled else "false",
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

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._write(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._write(False)


class HelianthusSolarSwitch(CoordinatorEntity, SwitchEntity):
    """Read-only interpreted solar config switch."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:solar-power"

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        solar_device_id: tuple[str, str],
        parent_device_id: tuple[str, str] | None,
        key: str,
        label: str,
    ) -> None:
        super().__init__(coordinator)
        self._manufacturer = manufacturer
        self._solar_device_id = solar_device_id
        self._parent_device_id = parent_device_id
        self._key, self._label = key, label
        self._attr_translation_key = _SWITCH_FIELDS[1][0]
        self._attr_translation_placeholders = {"label": self._label}
        self._attr_unique_id = f"{entry_id}-solar-switch-{key}"

    @property
    def available(self) -> bool:
        payload = self.coordinator.data if isinstance(self.coordinator.data, dict) else None
        return _fm5_mode(payload) == _FM5_MODE_INTERPRETED

    @property
    def device_info(self) -> DeviceInfo:
        info = {
            "identifiers": {self._solar_device_id},
            "manufacturer": self._manufacturer,
            "model": "Solar Circuit",
            "name": "Solar Circuit",
        }
        if self._parent_device_id is not None:
            info["via_device"] = self._parent_device_id
        return DeviceInfo(**info)

    @property
    def is_on(self) -> bool | None:
        payload = self.coordinator.data or {}
        solar = payload.get("solar") if isinstance(payload, dict) else None
        if not isinstance(solar, dict):
            return None
        value = solar.get(self._key)
        if isinstance(value, bool):
            return value
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        raise HomeAssistantError("Helianthus solar switches are read-only in this profile")

    async def async_turn_off(self, **kwargs: Any) -> None:
        raise HomeAssistantError("Helianthus solar switches are read-only in this profile")


class HelianthusSettingSwitch(SettingControl, SwitchEntity):
    """One boolean setting of a shared device."""

    def __init__(self, discovery, setting, device, component) -> None:
        super().__init__(discovery, setting, device, component, dict(_SEMANTIC_SETTING_SWITCH_FIELDS))

    @property
    def is_on(self) -> bool | None:
        value = self.reported()
        return None if value is None else value == "true"

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_send({"kind": "boolean", "boolean": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_send({"kind": "boolean", "boolean": False})


class HelianthusReleaseSwitch(HelianthusSettingSwitch):
    """The release of a limit: off ends it, on applies the reported value again.

    No published fact states whether a limit is in force, so the switch is on
    while the device reports a limit value and unknown otherwise.
    """

    @property
    def is_on(self) -> bool | None:
        return None if self.reported() is None else True

    async def async_turn_on(self, **kwargs: Any) -> None:
        value = self.reported()
        if value is None:
            raise HomeAssistantError(
                "Helianthus write not sent: the device reports no limit value; set the number to apply one")
        await self.async_send(self.wire_quantity(value))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_send(dict(self._setting.release))


def _setting_switch(discovery, setting, device, component) -> HelianthusSettingSwitch:
    switch = HelianthusReleaseSwitch if setting.kind == "quantity" else HelianthusSettingSwitch
    return switch(discovery, setting, device, component)
