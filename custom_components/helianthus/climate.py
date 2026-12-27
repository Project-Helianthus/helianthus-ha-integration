"""Climate entities for Helianthus zones."""

from __future__ import annotations

import struct
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import ClimateEntity, HVACMode
from homeassistant.components.climate.const import ClimateEntityFeature
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .admission import assert_admission_trusted, status_admission_trusted
from .coordinator_ebusreg import call_ebus_method
from .device_ids import build_radio_bus_key, radio_device_identifier
from .entity_updates import async_write_entity_state_if_enabled
from .graphql import GraphQLClient, GraphQLClientError, GraphQLResponseError
from .semantic_tokens import normalize_allowed_mode_tokens, normalize_preset_token
from .semantic_freshness import semantic_target_available, semantic_target_is_stale
from .semantic_operations import (
    ZONE_HOLD_SETTING, ZONE_MODE_SETTING, ZONE_TEMPERATURE, async_send_setting, duration_value, temperature_value,
)
from .thermal_lens_entities import (
    HOLD_DURATION, HOLD_SETPOINT, HOLD_STATE, ROOM_HUMIDITY, ROOM_TEMPERATURE, ZONE_MODE, LensJoinedEntity,
    ResourceLens, zone_record,
)
from .zone_parent import (
    normalize_radio_slot_candidate as _normalize_radio_slot_candidate,
    parse_optional_int as _parse_optional_int,
    select_zone_radio_candidate as _select_zone_radio_candidate,
    track_zone_entities,
    zone_via_device,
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

_ZONE_GROUP = 0x03
_ZONE_TARGET_TEMP_DESIRED_ADDR = 0x0022
_ZONE_MODE_ADDR = 0x0006
_ZONE_QUICK_VETO_TEMP_ADDR = 0x0008
_ZONE_QUICK_VETO_DURATION_ADDR = 0x0026
_ZONE_HOLIDAY_START_DATE_ADDR = 0x0003
_ZONE_HOLIDAY_END_DATE_ADDR = 0x0004
_ZONE_HOLIDAY_SETPOINT_ADDR = 0x0005
_ZONE_HOLIDAY_END_TIME_ADDR = 0x0020
_ZONE_HOLIDAY_START_TIME_ADDR = 0x0021
_QUICK_VETO_DEFAULT_DURATION_H = 3.0
_HOLIDAY_DEFAULT_DAYS = 1
_HOLIDAY_SENTINEL_DATE = [0x01, 0x01, 0x0F]

OPERATING_MODE_MAP = {
    "heating": HVACMode.HEAT,
    "heat": HVACMode.HEAT,
    "cooling": HVACMode.COOL,
    "cool": HVACMode.COOL,
    "heating_cooling": HVACMode.HEAT_COOL,
    "heat_cool": HVACMode.HEAT_COOL,
    "auto": HVACMode.AUTO,
    "off": HVACMode.OFF,
}

ALLOWED_ZONE_PRESETS = ["schedule", "manual", "quickveto", "away"]
# The zone modes that the graph's operation has a word for. Every other mode is
# written by the driver method.
_GRAPH_ZONE_MODES = {HVACMode.OFF: "off", HVACMode.AUTO: "auto"}

_ZONE_WRITABLE_REGISTERS: dict[int, str] = {
    _ZONE_MODE_ADDR: "configuration.heating.operation_mode",
    _ZONE_TARGET_TEMP_DESIRED_ADDR: "configuration.heating.desired_setpoint",
    _ZONE_QUICK_VETO_TEMP_ADDR: "configuration.heating.quick_veto_temperature",
    _ZONE_QUICK_VETO_DURATION_ADDR: "configuration.heating.quick_veto_duration",
    _ZONE_HOLIDAY_START_DATE_ADDR: "configuration.heating.holiday_start_date",
    _ZONE_HOLIDAY_END_DATE_ADDR: "configuration.heating.holiday_end_date",
    _ZONE_HOLIDAY_SETPOINT_ADDR: "configuration.heating.holiday_setpoint",
    _ZONE_HOLIDAY_END_TIME_ADDR: "configuration.heating.holiday_end_time",
    _ZONE_HOLIDAY_START_TIME_ADDR: "configuration.heating.holiday_start_time",
}

_ROOM_TEMPERATURE_ZONE_MAPPING_TEXT = {
    0: "none",
    1: "regulator",
    2: "thermostat_1",
    3: "thermostat_2",
    4: "thermostat_3",
}


def _normalize_zone_id(zone_id: object | None) -> str | None:
    if zone_id is None:
        return None
    token = str(zone_id).strip().lower()
    if not token:
        return None
    if token.startswith("zone-"):
        suffix = token[5:]
    else:
        suffix = token
    if suffix.isdigit():
        value = int(suffix, 10)
        if value > 0:
            return f"zone-{value}"
    return token


def _zone_instance(zone_id: object | None) -> int | None:
    normalized = _normalize_zone_id(zone_id)
    if normalized is None:
        return None
    token = normalized
    if token.startswith("zone-"):
        token = token[5:]
    try:
        parsed = int(token, 10)
    except ValueError:
        return None
    if parsed <= 0:
        return None
    return parsed - 1


def _zone_default_name(zone_id: object | None) -> str:
    instance = _zone_instance(zone_id)
    if instance is None:
        return f"Zone {zone_id}"
    return f"Zone {instance + 1}"


async def async_setup_entry(
    hass, entry: HelianthusConfigEntry, async_add_entities
) -> None:
    data = entry.runtime_data
    coordinator = data.coordinators.semantic_coordinator
    radio_coordinator = data.coordinators.radio_coordinator
    regulator_device_id = data.identities.regulator_device_id or data.identities.adapter_device_id
    zone_parent_device_ids = data.listeners.zone_parent_device_ids or {}
    manufacturer = data.identities.regulator_manufacturer or "Helianthus"
    client = data.connection.client
    regulator_bus_address = data.identities.regulator_bus_address
    status_coordinator = data.coordinators.status_coordinator

    zones = coordinator.data.get("zones", []) if coordinator.data else []
    entities = []
    for zone in zones:
        zone_id = _normalize_zone_id(zone.get("id"))
        if zone_id is None:
            continue
        config = zone.get("config")
        mapping = _parse_optional_int(config.get("room_temperature_zone_mapping")) if isinstance(config, dict) else None
        native_device_id = zone_parent_device_ids.get(zone_id)
        target_device_id = data.listeners.graph_zone_devices.get(zone_id, native_device_id)
        if target_device_id is None:
            if mapping in (1, 2, 3, 4):
                continue
            target_device_id = regulator_device_id
        if target_device_id is None:
            continue
        is_dedicated_device = native_device_id not in (None, regulator_device_id)
        entities.append(
            HelianthusZoneClimate(
                entry.entry_id,
                coordinator,
                radio_coordinator,
                target_device_id,
                manufacturer,
                client,
                regulator_bus_address,
                status_coordinator,
                zone_id,
                zone.get("name"),
                is_dedicated_device=is_dedicated_device,
                runtime=data,
            )
        )
        track_zone_entities(data, zone_id, "climate", entities[-1])
    entities = [entity for entity in entities if entity.zone_id]
    async_add_entities(entities)
    if entities and hasattr(status_coordinator, "async_add_listener"):
        def _handle_admission_update() -> None:
            for entity in entities:
                async_write_entity_state_if_enabled(entity)

        unsub = status_coordinator.async_add_listener(_handle_admission_update)
        data.listeners.unsub_listeners.append(unsub)


class HelianthusZoneClimate(LensJoinedEntity, CoordinatorEntity, ClimateEntity):
    """Zone climate entity."""

    _lens_elements = (ROOM_TEMPERATURE, ZONE_MODE)

    _attr_has_entity_name = True
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    )

    def __init__(
        self,
        entry_id: str,
        coordinator,
        radio_coordinator,
        target_device_id: tuple[str, str],
        manufacturer: str,
        client: GraphQLClient | None,
        regulator_bus_address: int | None,
        status_coordinator: object | None,
        zone_id: str | None,
        name: str | None,
        *,
        is_dedicated_device: bool = False,
        runtime: HelianthusRuntime | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._runtime = runtime
        self._lens = ResourceLens(runtime, zone_record(zone_id))
        self._entry_id = entry_id
        self._radio_coordinator = radio_coordinator
        self._target_device_id = target_device_id
        self._manufacturer = manufacturer
        self._client = client
        self._regulator_bus_address = regulator_bus_address
        self._status_coordinator = status_coordinator
        self._zone_id = _normalize_zone_id(zone_id)
        self._zone_instance = _zone_instance(self._zone_id)
        self._zone_name = name or _zone_default_name(self._zone_id)
        self._is_dedicated_device = is_dedicated_device
        if is_dedicated_device:
            self._attr_name = "Thermostat"
        else:
            self._attr_name = f"{self._zone_name} Thermostat"
        if self._zone_id:
            self._attr_unique_id = f"{entry_id}-zone-{self._zone_id}"

    @property
    def zone_id(self) -> str | None:
        return self._zone_id

    def _zone(self) -> dict[str, Any]:
        if not self.coordinator.data:
            return {}
        for zone in self.coordinator.data.get("zones", []) or []:
            if _normalize_zone_id(zone.get("id")) == self._zone_id:
                return zone
        return {}

    @property
    def name(self) -> str | None:
        if self._is_dedicated_device:
            return "Thermostat"
        zone_name = self._zone().get("name")
        if zone_name is not None and str(zone_name).strip():
            return f"{str(zone_name).strip()} Thermostat"
        return self._attr_name

    @property
    def available(self) -> bool:
        base_available = getattr(super(), "available", True)
        return (
            bool(base_available)
            and status_admission_trusted(self._status_coordinator)
            and semantic_target_available(self.coordinator, "zone", self._zone_id)
            and bool(self._zone())
        )

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={self._target_device_id},
            manufacturer=self._manufacturer,
        )

    def _zone_state(self) -> dict[str, Any]:
        return self._zone().get("state") or {}

    def _zone_config(self) -> dict[str, Any]:
        return self._zone().get("config") or {}

    def _zone_is_stale(self) -> bool:
        return semantic_target_is_stale(self.coordinator, "zone", self._zone_id)

    def _room_temperature_zone_mapping(self) -> int | None:
        return _parse_optional_int(self._zone_config().get("room_temperature_zone_mapping"))

    def _radio_zone_candidates(self) -> dict[int, list[dict[str, Any]]]:
        if self._radio_coordinator is None or not isinstance(self._radio_coordinator.data, dict):
            return {}
        raw_candidates = self._radio_coordinator.data.get("radio_zone_candidates")
        if not isinstance(raw_candidates, dict):
            return {}
        out: dict[int, list[dict[str, Any]]] = {}
        for raw_zone_instance, raw_items in raw_candidates.items():
            zone_instance = _parse_optional_int(raw_zone_instance)
            if zone_instance is None:
                continue
            if not isinstance(raw_items, list):
                continue
            normalized_items: list[dict[str, Any]] = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                normalized = _normalize_radio_slot_candidate(item)
                if normalized is not None:
                    normalized_items.append(normalized)
            if normalized_items:
                out[zone_instance] = normalized_items
        return out

    def _radio_devices(self) -> list[dict[str, Any]]:
        if self._radio_coordinator is None or not isinstance(self._radio_coordinator.data, dict):
            return []
        items = self._radio_coordinator.data.get("radio_devices")
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]

    def _radio_device_ids(self) -> dict[tuple[int, int], tuple[str, str]]:
        out: dict[tuple[int, int], tuple[str, str]] = {}
        for device in self._radio_devices():
            group = _parse_optional_int(device.get("group"))
            instance = _parse_optional_int(device.get("instance"))
            if group is None or instance is None:
                continue
            bus_key = str(device.get("radio_bus_key") or "").strip()
            if not bus_key:
                bus_key = build_radio_bus_key(group, instance)
            out[(group, instance)] = radio_device_identifier(self._entry_id, bus_key)
        return out

    def _radio_device_labels(self) -> dict[tuple[int, int], str]:
        out: dict[tuple[int, int], str] = {}
        for device in self._radio_devices():
            group = _parse_optional_int(device.get("group"))
            instance = _parse_optional_int(device.get("instance"))
            if group is None or instance is None:
                continue
            model = str(device.get("device_model") or "").strip()
            class_address = _parse_optional_int(device.get("device_class_address"))
            if not model:
                if class_address == 0x15:
                    model = "VRC720f/2"
                elif class_address == 0x35:
                    model = "VR92f"
                elif class_address == 0x26:
                    model = "VR71/FM5"
                elif class_address is not None and class_address >= 0:
                    model = f"Unknown Radio (0x{class_address:02X})"
                else:
                    model = "Unknown Radio"
            out[(group, instance)] = model
        return out

    def _selected_radio_candidate(self) -> dict[str, Any] | None:
        if self._zone_instance is None:
            return None
        return _select_zone_radio_candidate(
            self._zone_instance,
            self._room_temperature_zone_mapping(),
            self._radio_zone_candidates(),
            self._radio_devices(),
        )

    @property
    def hvac_mode(self) -> HVACMode | None:
        native = str(self._zone_config().get("operating_mode") or "").strip().lower()
        # A graph mode that the thermostat cannot name leaves the driver mode.
        mode = self._lens.value(ZONE_MODE, native, lambda token: token if token in OPERATING_MODE_MAP else native)
        if not mode:
            return None
        return OPERATING_MODE_MAP.get(mode, HVACMode.AUTO)

    @property
    def hvac_modes(self) -> list[HVACMode]:
        supported: list[HVACMode] = []
        for token in normalize_allowed_mode_tokens(self._zone_config().get("allowed_modes")):
            mapped = OPERATING_MODE_MAP.get(token)
            if mapped is not None and mapped not in supported:
                supported.append(mapped)
        if not supported:
            supported = [HVACMode.OFF, HVACMode.AUTO, HVACMode.HEAT]
        return supported

    @property
    def preset_mode(self) -> str | None:
        native = self._native_preset()
        # "" without a graph fact, None for a fact that is not admitted.
        veto = self._lens.value(HOLD_STATE, "", str)
        if veto == "on":
            return "quickveto"
        if veto == "" or native != "quickveto":
            return native
        if veto is None:
            return None
        return "manual" if self.hvac_mode == HVACMode.HEAT else "schedule"

    def _native_preset(self) -> str | None:
        return normalize_preset_token(self._zone_config().get("preset"))

    def _quick_veto_runs(self) -> bool:
        """Return whether a write goes to the quick veto; the driver decides where the graph cannot."""
        veto = self._lens.value(HOLD_STATE, None, str)
        return self._native_preset() == "quickveto" if veto is None else veto == "on"

    @property
    def preset_modes(self) -> list[str]:
        return ALLOWED_ZONE_PRESETS

    @property
    def current_temperature(self) -> float | None:
        value = self._lens.value(ROOM_TEMPERATURE, self._zone_state().get("zone_room_temperature"))
        return float(value) if value is not None else None

    @property
    def target_temperature(self) -> float | None:
        value = self._zone_config().get("target_temp_c")
        return float(value) if value is not None else None

    @property
    def current_humidity(self) -> float | None:
        value = self._lens.value(ROOM_HUMIDITY, self._zone_state().get("zone_room_humidity"))
        return float(value) if value is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "is_stale": self._zone_is_stale()
        }
        state = self._zone_state()
        config = self._zone_config()
        mapping = self._room_temperature_zone_mapping()
        demand = state.get("heating_demand_pct")
        if demand is not None:
            attrs["heating_demand_pct"] = demand
        for field, source, key in [
            ("hvac_action", state, "hvac_action"),
            ("special_function", state, "zone_special_function_mode"),
            ("valve_position_pct", state, "zone_valve_position"),
            ("circuit_type", config, "circuit_type"),
            ("associated_circuit", config, "associated_circuit"),
        ]:
            value = source.get(key)
            if value is not None and str(value).strip() != "":
                attrs[field] = value

        attrs["room_temperature_zone_mapping"] = mapping
        attrs["room_temperature_zone_mapping_text"] = (
            _ROOM_TEMPERATURE_ZONE_MAPPING_TEXT.get(mapping, "unknown")
            if mapping is not None
            else None
        )

        for field, key in [
            ("source_label", "source_label"),
            ("operation_mode_changeable", "operation_mode_changeable"),
            ("quick_veto", "quick_veto"),
            ("quick_veto_setpoint_c", "zone_room_temperature_setpoint_at_quick_veto"),
            ("quick_veto_duration_h", "zone_quick_veto_time"),
            ("quick_veto_expiry", "quick_veto_expiry"),
            ("holiday_start_date", "zone_holiday_start_date"),
            ("holiday_end_date", "zone_holiday_end_date"),
            ("holiday_setpoint_c", "zone_room_temperature_setpoint_at_holiday"),
            ("holiday_start_time", "zone_holiday_start_clock_time"),
            ("holiday_end_time", "zone_holiday_end_clock_time"),
        ]:
            value = config.get(key)
            if value is not None:
                attrs[field] = value

        for field, element, present in (
            ("quick_veto", HOLD_STATE, lambda token: token == "on"),
            ("quick_veto_setpoint_c", HOLD_SETPOINT, float),
            ("quick_veto_duration_h", HOLD_DURATION, lambda seconds: float(seconds) / 3600),
        ):
            value = self._lens.value(element, attrs.pop(field, None), present)
            if value is not None:
                attrs[field] = value

        selected = self._selected_radio_candidate()
        if selected is not None:
            slot = (
                int(selected.get("group") or 0),
                int(selected.get("instance") or 0),
            )
            labels = self._radio_device_labels()
            attrs["radio_device"] = labels.get(slot)
            attrs["radio_device_group"] = f"0x{slot[0]:02X}"
            attrs["radio_device_instance"] = slot[1]
        else:
            attrs["radio_device"] = None
            attrs["radio_device_group"] = None
            attrs["radio_device_instance"] = None
        return attrs

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            raise HomeAssistantError("temperature is required")
        payload = list(struct.pack("<f", float(temperature)))
        veto = self._quick_veto_runs()
        self._assert_zone_writable()
        if veto:
            if not await self._send_hold("on", {HOLD_SETPOINT: temperature_value(float(temperature))}):
                await self._write_ext_register(_ZONE_QUICK_VETO_TEMP_ADDR, payload)
                await self._lens.async_refresh()
        elif not await async_send_setting(
            self._runtime, zone_record(self._zone_id), ZONE_TEMPERATURE, float(temperature)
        ):
            await self._write_ext_register(_ZONE_TARGET_TEMP_DESIRED_ADDR, payload)
        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        mode_map = {
            HVACMode.OFF: 0,
            HVACMode.AUTO: 1,
            HVACMode.HEAT: 2,
            HVACMode.COOL: 2,
            HVACMode.HEAT_COOL: 2,
        }
        mode_value = mode_map.get(hvac_mode)
        if mode_value is None:
            raise HomeAssistantError(f"Unsupported HVAC mode: {hvac_mode}")
        await self._set_zone_mode(mode_value, _GRAPH_ZONE_MODES.get(hvac_mode))
        await self.coordinator.async_request_refresh()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        token = str(preset_mode or "").strip().lower()
        if token not in ALLOWED_ZONE_PRESETS:
            raise HomeAssistantError(f"Unsupported preset mode: {preset_mode}")
        if token == "schedule":
            await self._select_mode_preset(1, _GRAPH_ZONE_MODES[HVACMode.AUTO])
        elif token == "manual":
            await self._select_mode_preset(2, None)
        elif token == "quickveto":
            await self._activate_quick_veto()
        elif token == "away":
            await self._activate_away()
        else:
            raise HomeAssistantError(f"Unsupported preset mode: {preset_mode}")
        await self.coordinator.async_request_refresh()

    async def _select_mode_preset(self, mode_value: int, graph_mode: str | None) -> None:
        """Set the zone mode of a preset, then end a running quick veto.

        The end of a quick veto has no driver method of its own, so it comes
        last: no driver method can follow its operation.
        """
        veto = self._quick_veto_runs()
        await self._cancel_away()
        await self._set_zone_mode(mode_value, graph_mode)
        if veto:
            self._assert_zone_writable()
            await self._send_hold("off")

    async def _set_zone_mode(self, mode_value: int, graph_mode: str | None) -> None:
        if graph_mode is not None:
            self._assert_zone_writable()
            if await async_send_setting(self._runtime, zone_record(self._zone_id), ZONE_MODE_SETTING, graph_mode):
                return
        await self._write_ext_register(_ZONE_MODE_ADDR, [mode_value, 0x00])
        await self._lens.async_refresh()

    async def _send_hold(self, state: str, parameters: dict[str, Any] | None = None) -> bool:
        return await async_send_setting(
            self._runtime, zone_record(self._zone_id), ZONE_HOLD_SETTING, state, parameters)

    async def _activate_quick_veto(self) -> None:
        """Activate quick veto with the current target temperature and default duration."""
        config = self._zone_config()
        temp = config.get("target_temp_c")
        if temp is None:
            temp = config.get("zone_room_temperature_setpoint_at_quick_veto")
        if temp is None:
            temp = 20.0
        temp = max(5.0, min(30.0, float(temp)))
        duration = _QUICK_VETO_DEFAULT_DURATION_H
        parameters = {HOLD_SETPOINT: temperature_value(temp)}
        # Only a zone whose quick veto has a duration reports one; others refuse it.
        if self._lens.has(HOLD_DURATION):
            parameters[HOLD_DURATION] = duration_value(duration)
        self._assert_zone_writable()
        if await self._send_hold("on", parameters):
            return
        temp_payload = list(struct.pack("<f", temp))
        duration_payload = list(struct.pack("<f", duration))
        await self._write_ext_register(_ZONE_QUICK_VETO_TEMP_ADDR, temp_payload)
        await self._write_ext_register(_ZONE_QUICK_VETO_DURATION_ADDR, duration_payload)
        await self._lens.async_refresh()

    async def _activate_away(self) -> None:
        """Activate away/holiday mode with start=today, end=today+N days.

        Writes non-activating fields first; start_date last to minimise
        the window where the controller sees a partial holiday state.
        """
        config = self._zone_config()
        setpoint = config.get("zone_room_temperature_setpoint_at_holiday")
        if setpoint is None:
            setpoint = 10.0
        setpoint = max(5.0, min(30.0, float(setpoint)))
        today = date.today()
        end = today + timedelta(days=_HOLIDAY_DEFAULT_DAYS)
        start_date_payload = [today.day, today.month, today.year - 2000]
        end_date_payload = [end.day, end.month, end.year - 2000]
        setpoint_payload = list(struct.pack("<f", setpoint))
        await self._write_ext_register(_ZONE_HOLIDAY_END_DATE_ADDR, end_date_payload)
        await self._write_ext_register(_ZONE_HOLIDAY_SETPOINT_ADDR, setpoint_payload)
        await self._write_ext_register(_ZONE_HOLIDAY_START_TIME_ADDR, [0x00, 0x00, 0x00])
        await self._write_ext_register(_ZONE_HOLIDAY_END_TIME_ADDR, [0x00, 0x00, 0x00])
        await self._write_ext_register(_ZONE_HOLIDAY_START_DATE_ADDR, start_date_payload)

    async def _cancel_away(self) -> None:
        """Cancel away/holiday mode by writing sentinel dates.

        Checks both preset token and holiday date presence to avoid
        missing cancellation when coordinator state is stale.
        """
        config = self._zone_config()
        has_holiday_dates = bool(
            config.get("zone_holiday_start_date") or config.get("zone_holiday_end_date")
        )
        if self._native_preset() != "away" and not has_holiday_dates:
            return
        await self._write_ext_register(_ZONE_HOLIDAY_START_DATE_ADDR, list(_HOLIDAY_SENTINEL_DATE))
        await self._write_ext_register(_ZONE_HOLIDAY_END_DATE_ADDR, list(_HOLIDAY_SENTINEL_DATE))

    def _assert_zone_writable(self) -> None:
        """Refuse a write while the zone data or the admission is not current."""
        if self._zone_is_stale():
            raise HomeAssistantError("Zone semantic data is stale; write blocked")
        if not bool(getattr(self.coordinator, "last_update_success", True)) or not self._zone():
            raise HomeAssistantError("Current zone semantic data is unavailable; write blocked")
        try:
            assert_admission_trusted(status_admission_trusted(self._status_coordinator))
        except RuntimeError as exc:
            raise HomeAssistantError(str(exc)) from exc

    async def _write_ext_register(self, addr: int, data: list[int]) -> None:
        if addr not in _ZONE_WRITABLE_REGISTERS:
            raise HomeAssistantError(
                f"Write blocked for state register 0x{addr:04x}; only configuration registers are writable"
            )
        if self._client is None:
            raise HomeAssistantError("GraphQL client is unavailable")
        if self._regulator_bus_address is None:
            raise HomeAssistantError("Regulator address is unavailable")
        if self._zone_instance is None:
            raise HomeAssistantError(f"Invalid zone id: {self._zone_id}")
        self._assert_zone_writable()

        variables = {
            "address": int(self._regulator_bus_address),
            "plane": "system",
            "method": "set_ext_register",
            "params": {
                "opcode": 0x02,
                "group": _ZONE_GROUP,
                "instance": int(self._zone_instance),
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
