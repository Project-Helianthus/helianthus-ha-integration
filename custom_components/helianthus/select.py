"""Select entities for Helianthus circuits."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .admission import assert_admission_trusted, status_admission_trusted
from .coordinator_ebusreg import call_ebus_method
from .device_ids import circuit_display_name, circuit_identifier
from .entity_updates import async_write_entity_state_if_enabled
from .graphql import GraphQLClient, GraphQLClientError, GraphQLResponseError
from .semantic_operations import symbol_value
from .semantic_setting_entities import SettingControl, setup_semantic_settings

if TYPE_CHECKING:
    from .entry_runtime import HelianthusConfigEntry

_SET_CIRCUIT_CONFIG_MUTATION = """
mutation SetCircuitConfig($key: member_key_input!, $input: String) {
  ebusreg_call(key: $key, input: $input) {
    native
    error
  }
}
"""

_OPTIONS = ["off", "modulating", "thermostat"]

# Names of the settings of shared devices, by operation; another operation takes
# the name of its argument.
_SEMANTIC_SETTING_SELECT_FIELDS = (
    ("storage_operation_set_control_mode", "Control mode {component}"),
    # Two operations of one argument, which its name alone does not tell apart.
    ("thermal_dhw_operation_start_one_time_overrun", "Start one-time hot water overrun"),
    ("thermal_dhw_operation_stop_one_time_overrun", "Stop one-time hot water overrun"),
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


async def async_setup_entry(
    hass, entry: HelianthusConfigEntry, async_add_entities
) -> None:
    data = entry.runtime_data
    coordinator = data.coordinators.circuit_coordinator
    manufacturer = data.identities.regulator_manufacturer or "Helianthus"
    client = data.connection.client
    status_coordinator = data.coordinators.status_coordinator
    setup_semantic_settings(hass, data, entry.entry_id, "select", HelianthusSettingSelect, async_add_entities)
    if coordinator is None or not coordinator.data:
        async_add_entities([])
        return

    entities: list[HelianthusCircuitRoomTempControlSelect] = []
    for circuit in coordinator.data.get("circuits", []) or []:
        if not isinstance(circuit, dict):
            continue
        index = _parse_circuit_index(circuit.get("index"))
        if index is None:
            continue
        entities.append(
            HelianthusCircuitRoomTempControlSelect(
                coordinator=coordinator,
                entry_id=entry.entry_id,
                manufacturer=manufacturer,
                client=client,
                status_coordinator=status_coordinator,
                circuit_index=index,
                initial_name=_circuit_name(circuit, index),
            )
        )
    async_add_entities(entities)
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


_SELECT_FIELDS = (
    ("room_temperature_control", "Room Temperature Control"),
)


class HelianthusCircuitRoomTempControlSelect(CoordinatorEntity, SelectEntity):
    """Circuit room temperature control select."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = _OPTIONS
    _attr_icon = "mdi:thermostat"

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
        self._attr_unique_id = f"{entry_id}-circuit-{circuit_index}-circuit_room_temperature_influence_mode"
        self._attr_translation_key = _SELECT_FIELDS[0][0]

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
    def current_option(self) -> str | None:
        circuit = self._circuit()
        config = circuit.get("config") if isinstance(circuit.get("config"), dict) else {}
        token = str(config.get("circuit_room_temperature_influence_mode") or "").strip().lower()
        if token in _OPTIONS:
            return token
        return None

    async def async_select_option(self, option: str) -> None:
        token = str(option or "").strip().lower()
        if token not in _OPTIONS:
            raise HomeAssistantError(f"Unsupported circuit_room_temperature_influence_mode option: {option}")
        if self._client is None:
            raise HomeAssistantError("GraphQL client is unavailable")
        _assert_admission_trusted(self._status_coordinator)

        variables = {
            "index": int(self._circuit_index),
            "field": "circuit_room_temperature_influence_mode",
            "value": token,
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


class HelianthusSettingSelect(SettingControl, SelectEntity):
    """One symbol setting of a shared device; its options are the declared symbols."""

    def __init__(self, discovery, setting, device, component) -> None:
        super().__init__(discovery, setting, device, component, dict(_SEMANTIC_SETTING_SELECT_FIELDS))

    @property
    def options(self) -> list[str]:
        return [symbol.token for symbol in self._setting.symbols]

    @property
    def current_option(self) -> str | None:
        return self.reported()

    async def async_select_option(self, option: str) -> None:
        symbol = next((item for item in self._setting.symbols if item.token == option), None)
        if symbol is None:
            raise HomeAssistantError(f"Unsupported option {option!r}")
        await self.async_send(symbol_value(symbol.namespace, symbol.token))
