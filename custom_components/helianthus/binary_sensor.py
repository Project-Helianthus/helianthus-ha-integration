"""Binary schedule/state mirror entities for Helianthus semantic targets."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import RADIO_STALE_GRACE_CYCLES
from .device_ids import (
    build_radio_bus_key,
    circuit_display_name,
    circuit_identifier,
    dhw_identifier,
    radio_device_identifier,
    should_export_radio_device,
    solar_identifier,
)
from .zone_parent import track_zone_entities
from .thermal_lens_entities import DHW_OVERRUN, MAINTENANCE, SYSTEM_RECORD, LensJoinedEntity, ResourceLens
from .semantic_freshness import (
    semantic_freshness_attributes,
    semantic_target_available,
)

if TYPE_CHECKING:
    from .entry_runtime import HelianthusConfigEntry, HelianthusRuntime

_BINARY_SENSOR_DEVICE_CLASS_PROBLEM = getattr(BinarySensorDeviceClass, "PROBLEM", None)


def _normalize_preset(value: Any) -> str:
    token = str(value or "").strip().lower()
    if token in {"auto", "schedule"}:
        return "schedule"
    if token in {"manual"}:
        return "manual"
    if token in {"quickveto", "quick_veto", "qv"}:
        return "quickveto"
    if token in {"away", "holiday"}:
        return "away"
    return token


def _parse_optional_int(value: object | None) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _circuit_name(circuit: dict[str, Any], index: int) -> str:
    return circuit_display_name(circuit, index)


def _radio_slot(device: dict[str, Any]) -> tuple[int, int] | None:
    group = _parse_optional_int(device.get("group"))
    instance = _parse_optional_int(device.get("instance"))
    if group is None or instance is None:
        return None
    if group < 0 or group > 0xFF or instance < 0 or instance > 0xFF:
        return None
    return (group, instance)


def _radio_bus_key(device: dict[str, Any]) -> str | None:
    slot = _radio_slot(device)
    if slot is None:
        return None
    explicit = str(device.get("radio_bus_key") or "").strip()
    if explicit:
        return explicit
    return build_radio_bus_key(slot[0], slot[1])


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
    token = normalized[5:] if normalized.startswith("zone-") else normalized
    if not token.isdigit():
        return None
    value = int(token, 10)
    if value <= 0:
        return None
    return value - 1


_SCHEDULE_ROWS = (
    ("schedule", "Daily Schedule Active"),
    ("quickveto", "Quick Veto Active"),
    ("away", "Away Schedule Active"),
)
_BOILER_STATE_ROWS = (
    ("flame_active", "Burner Flame Active"),
    ("gas_valve_active", "Burner Gas Valve Active"),
    ("central_heating_pump_active", "Hydraulics CH Pump"),
    ("external_pump_active", "Hydraulics External Pump"),
    ("circulation_pump_active", "Hydraulics Circulation Pump"),
)
_SOLAR_ROWS = (
    ("pump_active", "Solar Pump Active"),
    ("solar_enabled", "Solar Enabled"),
    ("function_mode", "Solar Function Mode"),
)
_SYSTEM_ROWS = (
    ("maintenance_active", "Maintenance Due"),
    ("adaptive_heating_curve_enabled", "Adaptive Heating Curve"),
)
_STATIC_BINARY_ROWS = (
    ("overrun_active", "Overrun Active"),
    ("circuit_pump_active", "Pump Active"),
    ("boiler_central_heating_pump", "Central Heating Pump Active"),
    ("zone_valve", "Valve"),
)
_RADIO_CONNECTED_ROWS = (
    ("device_connected", "Device Connected"),
    ("b524_connected", "B524 Connected"),
)


def _binary_pair(key: str) -> tuple[str, str]:
    for row_key, name in _STATIC_BINARY_ROWS:
        if row_key == key:
            return name, row_key
    raise KeyError(key)


def _radio_connected_key(label: str) -> str:
    for key, name in _RADIO_CONNECTED_ROWS:
        if name == label:
            return key
    raise KeyError(label)


def _zone_parent_device_id(
    zone: dict[str, Any],
    normalized_zone_id: str,
    zone_parent_device_ids: dict[str, tuple[str, str]],
    regulator_device_id: tuple[str, str] | None,
) -> tuple[str, str] | None:
    """Return the physical parent of a zone, or None when it must stay hidden."""
    parent_device_id = zone_parent_device_ids.get(normalized_zone_id)
    if parent_device_id is not None:
        return parent_device_id
    config = zone.get("config")
    mapping = _parse_optional_int(config.get("room_temperature_zone_mapping")) if isinstance(config, dict) else None
    if mapping in (1, 2, 3, 4):
        return None
    return regulator_device_id


def _zone_entities(data: HelianthusRuntime, entry_id: str, manufacturer: str) -> list[BinarySensorEntity]:
    """Build the schedule mirrors and the valve sensor of every parented zone."""
    coordinator = data.coordinators.semantic_coordinator
    zone_parent_device_ids = {**(data.listeners.zone_parent_device_ids or {}), **data.listeners.graph_zone_devices}
    regulator_device_id = data.identities.regulator_device_id
    zones = coordinator.data.get("zones", []) if coordinator.data else []
    entities: list[BinarySensorEntity] = []
    for zone in zones:
        zone_id = zone.get("id")
        normalized_zone_id = _normalize_zone_id(zone_id)
        if normalized_zone_id is None:
            continue
        parent_device_id = _zone_parent_device_id(
            zone, normalized_zone_id, zone_parent_device_ids, regulator_device_id
        )
        if parent_device_id is None:
            continue
        zone_name = str(zone.get("name") or f"Zone {zone_id}")
        zone_entities = [
            HelianthusScheduleBinarySensor(
                coordinator=coordinator,
                entry_id=entry_id,
                manufacturer=manufacturer,
                target_kind="zone",
                target_id=str(zone_id),
                target_name=zone_name,
                target_device_id=parent_device_id,
                schedule_key=schedule_key,
                schedule_label=schedule_label,
            )
            for schedule_key, schedule_label in _SCHEDULE_ROWS
        ]
        zone_entities.append(
            HelianthusZoneValveBinarySensor(
                coordinator=coordinator,
                entry_id=entry_id,
                manufacturer=manufacturer,
                zone_id=str(zone_id),
                zone_name=zone_name,
                target_device_id=parent_device_id,
            )
        )
        track_zone_entities(data, normalized_zone_id, "binary_sensor", *zone_entities)
        entities.extend(zone_entities)
    return entities


def _dhw_entities(data: HelianthusRuntime, entry_id: str, manufacturer: str) -> list[BinarySensorEntity]:
    """Build the DHW schedule mirrors and, when promoted, the overrun sensor."""
    coordinator = data.coordinators.semantic_coordinator
    dhw = coordinator.data.get("dhw") if coordinator.data else None
    if dhw is None:
        return []
    entities: list[BinarySensorEntity] = [
        HelianthusScheduleBinarySensor(
            coordinator=coordinator,
            entry_id=entry_id,
            manufacturer=manufacturer,
            target_kind="dhw",
            target_id=None,
            target_name="Domestic Hot Water",
            target_device_id=None,
            schedule_key=schedule_key,
            schedule_label=schedule_label,
        )
        for schedule_key, schedule_label in _SCHEDULE_ROWS
    ]
    dhw_state = dhw.get("state") if isinstance(dhw, dict) else None
    if isinstance(dhw_state, dict) and "overrun_active" in dhw_state:
        entities.append(
            HelianthusDhwOverrunBinarySensor(
                coordinator=coordinator,
                entry_id=entry_id,
                manufacturer=manufacturer,
                runtime=data,
            )
        )
    return entities


def _boiler_entities(data: HelianthusRuntime, entry_id: str, manufacturer: str) -> list[BinarySensorEntity]:
    """Build the boiler state sensors on the physical boiler device."""
    boiler_coordinator = data.coordinators.boiler_coordinator
    boiler_device_id = data.identities.boiler_device_id
    if not (boiler_coordinator and boiler_device_id):
        return []
    return [
        HelianthusBoilerStateBinarySensor(
            coordinator=boiler_coordinator,
            entry_id=entry_id,
            manufacturer=manufacturer,
            boiler_device_id=boiler_device_id,
            key=key,
            label=label,
        )
        for key, label in _BOILER_STATE_ROWS
    ]


def _circuit_entities(data: HelianthusRuntime, entry_id: str, manufacturer: str) -> list[BinarySensorEntity]:
    """Build one pump sensor per circuit with a valid index."""
    circuit_coordinator = data.coordinators.circuit_coordinator
    if not (circuit_coordinator and circuit_coordinator.data):
        return []
    entities: list[BinarySensorEntity] = []
    for circuit in circuit_coordinator.data.get("circuits", []) or []:
        if not isinstance(circuit, dict):
            continue
        circuit_index = _parse_optional_int(circuit.get("index"))
        if circuit_index is None or circuit_index < 0:
            continue
        entities.append(
            HelianthusCircuitPumpBinarySensor(
                coordinator=circuit_coordinator,
                entry_id=entry_id,
                manufacturer=manufacturer,
                circuit_index=circuit_index,
                initial_name=_circuit_name(circuit, circuit_index),
            )
        )
    return entities


def _solar_entities(data: HelianthusRuntime, entry_id: str, manufacturer: str) -> list[BinarySensorEntity]:
    """Build the solar sensors while the FM5 interpretation is active."""
    fm5_coordinator = data.coordinators.fm5_coordinator
    if not (fm5_coordinator and isinstance(fm5_coordinator.data, dict)):
        return []
    payload = fm5_coordinator.data
    mode = str(payload.get("fm5_semantic_mode") or "ABSENT").strip().upper()
    if mode != "INTERPRETED":
        return []
    solar = payload.get("solar") if isinstance(payload.get("solar"), dict) else None
    solar_device_id = solar_identifier(entry_id)
    parent_device_id = data.identities.vr71_device_id or data.identities.regulator_device_id
    return [
        HelianthusSolarBinarySensor(
            coordinator=fm5_coordinator,
            entry_id=entry_id,
            manufacturer=manufacturer,
            solar_device_id=solar_device_id,
            parent_device_id=parent_device_id,
            key=key,
            label=label,
            visible_by_default=bool(isinstance(solar, dict) and solar.get(key) is not None),
        )
        for key, label in _SOLAR_ROWS
    ]


def _system_entities(data: HelianthusRuntime, entry_id: str, manufacturer: str) -> list[BinarySensorEntity]:
    """Build the regulator-level system sensors."""
    system_coordinator = data.coordinators.system_coordinator
    regulator_device_id = data.identities.regulator_device_id
    if not (system_coordinator and system_coordinator.data and regulator_device_id):
        return []
    return [
        HelianthusSystemBinarySensor(
            coordinator=system_coordinator,
            entry_id=entry_id,
            manufacturer=manufacturer,
            regulator_device_id=regulator_device_id,
            source="state",
            key=_SYSTEM_ROWS[0][0],
            label=_SYSTEM_ROWS[0][1],
            device_class=_BINARY_SENSOR_DEVICE_CLASS_PROBLEM,
            entity_category=EntityCategory.DIAGNOSTIC,
            runtime=data,
        ),
        HelianthusSystemBinarySensor(
            coordinator=system_coordinator,
            entry_id=entry_id,
            manufacturer=manufacturer,
            regulator_device_id=regulator_device_id,
            source="config",
            key=_SYSTEM_ROWS[1][0],
            label=_SYSTEM_ROWS[1][1],
            device_class=None,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ]


def _radio_entities(data: HelianthusRuntime, entry_id: str, manufacturer: str) -> list[BinarySensorEntity]:
    """Build one connected-state sensor per exported remote slot."""
    radio_coordinator = data.coordinators.radio_coordinator
    if not (radio_coordinator and radio_coordinator.data):
        return []
    b524_merge_targets: dict[str, tuple[str, str]] = data.identities.b524_merge_targets or {}
    entities: list[BinarySensorEntity] = []
    for radio in radio_coordinator.data.get("radio_devices", []) or []:
        if not isinstance(radio, dict) or not should_export_radio_device(radio):
            continue
        slot = _radio_slot(radio)
        bus_key = _radio_bus_key(radio)
        if slot is None or bus_key is None:
            continue
        group, instance = slot
        # ADR-027: re-parent to physical bus device for merged B524 slots.
        merge_target = b524_merge_targets.get(bus_key)
        target_device_id = merge_target if merge_target is not None else radio_device_identifier(entry_id, bus_key)
        entities.append(
            HelianthusRadioConnectedBinarySensor(
                coordinator=radio_coordinator,
                entry_id=entry_id,
                manufacturer=manufacturer,
                radio_device_id=target_device_id,
                group=group,
                instance=instance,
                label="B524 Connected" if merge_target is not None else "Device Connected",
            )
        )
    return entities


_DOMAIN_BUILDERS = (
    _zone_entities,
    _dhw_entities,
    _boiler_entities,
    _circuit_entities,
    _solar_entities,
    _system_entities,
    _radio_entities,
)


async def async_setup_entry(
    hass, entry: HelianthusConfigEntry, async_add_entities
) -> None:
    """Add every domain's binary sensors in one call, in builder order."""
    data = entry.runtime_data
    manufacturer = data.identities.regulator_manufacturer or "Helianthus"
    entities: list[BinarySensorEntity] = []
    for build in _DOMAIN_BUILDERS:
        entities.extend(build(data, entry.entry_id, manufacturer))
    async_add_entities(entities)


class HelianthusScheduleBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Read-only schedule mirror binary sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        target_kind: str,
        target_id: str | None,
        target_name: str,
        target_device_id: tuple[str, str] | None,
        schedule_key: str,
        schedule_label: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._manufacturer = manufacturer
        self._target_kind = target_kind
        self._target_id = target_id
        self._target_name = target_name
        self._target_device_id = target_device_id
        self._schedule_key = schedule_key
        self._attr_translation_key = schedule_key
        unique_target = target_id or "dhw"
        self._attr_unique_id = f"{entry_id}-{target_kind}-{unique_target}-schedule-{schedule_key}"
        _SCHEDULE_ICONS: dict[str, str] = {
            "schedule": "mdi:calendar-clock",
            "quickveto": "mdi:timer-alert-outline",
            "away": "mdi:airplane",
        }
        schedule_icon = _SCHEDULE_ICONS.get(schedule_key)
        if schedule_icon is not None:
            self._attr_icon = schedule_icon

    def _target_payload(self) -> dict[str, Any]:
        if not self.coordinator.data:
            return {}
        if self._target_kind == "zone":
            for zone in self.coordinator.data.get("zones", []) or []:
                if str(zone.get("id")) == str(self._target_id):
                    return zone
            return {}
        return self.coordinator.data.get("dhw") or {}

    @property
    def available(self) -> bool:
        return semantic_target_available(
            self.coordinator, self._target_kind, self._target_id
        )

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        return semantic_freshness_attributes(
            self.coordinator, self._target_kind, self._target_id
        )

    @property
    def is_on(self) -> bool | None:
        payload = self._target_payload()
        if not payload:
            return None
        config = payload.get("config") or {}
        return _normalize_preset(config.get("preset")) == self._schedule_key

    def _dynamic_zone_name(self) -> str:
        if self.coordinator.data:
            for zone in self.coordinator.data.get("zones", []) or []:
                if str(zone.get("id")) == str(self._target_id):
                    zone_name = zone.get("name")
                    if zone_name and str(zone_name).strip():
                        return str(zone_name).strip()
        return self._target_name

    @property
    def device_info(self) -> DeviceInfo:
        if self._target_kind == "zone":
            identifier = self._target_device_id
            if identifier is None:
                raise RuntimeError("Zone schedule sensor created without a physical parent device")
            return DeviceInfo(
                identifiers={identifier},
                manufacturer=self._manufacturer,
            )
        identifier = dhw_identifier(self._entry_id)
        return DeviceInfo(
            identifiers={identifier},
            manufacturer=self._manufacturer,
            model="Virtual DHW",
            name="Domestic Hot Water",
        )


class HelianthusDhwOverrunBinarySensor(LensJoinedEntity, CoordinatorEntity, BinarySensorEntity):
    """Read-only DHW overrun state on the existing virtual DHW device."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:water-alert"

    _lens_elements = (DHW_OVERRUN,)

    def __init__(self, *, coordinator, entry_id: str, manufacturer: str, runtime=None) -> None:
        super().__init__(coordinator)
        self._lens = ResourceLens(runtime, SYSTEM_RECORD)
        self._entry_id = entry_id
        self._manufacturer = manufacturer
        self._attr_translation_key = _binary_pair("overrun_active")[1]
        self._attr_unique_id = f"{entry_id}-dhw-binary-overrun_active"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={dhw_identifier(self._entry_id)},
            manufacturer=self._manufacturer,
            model="Virtual DHW",
            name="Domestic Hot Water",
        )

    @property
    def available(self) -> bool:
        return semantic_target_available(self.coordinator, "dhw") and self._lens.available(DHW_OVERRUN)

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        return semantic_freshness_attributes(self.coordinator, "dhw")

    @property
    def is_on(self) -> bool | None:
        payload = self.coordinator.data or {}
        dhw = payload.get("dhw") if isinstance(payload, dict) else None
        state = dhw.get("state") if isinstance(dhw, dict) else None
        value = state.get("overrun_active") if isinstance(state, dict) else None
        value = self._lens.value(DHW_OVERRUN, value, lambda token: token in ("active", "running"))
        return value if isinstance(value, bool) else None


class HelianthusBoilerStateBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Boiler read-only boolean state exposed on the physical boiler device."""

    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        boiler_device_id: tuple[str, str],
        key: str,
        label: str,
    ) -> None:
        super().__init__(coordinator)
        self._manufacturer = manufacturer
        self._boiler_device_id = boiler_device_id
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry_id}-boiler-binary-{key}"
        _BOILER_STATE_ICONS: dict[str, str] = {
            "flame_active": "mdi:fire",
            "gas_valve_active": "mdi:gas-cylinder",
            "central_heating_pump_active": "mdi:pump",
            "external_pump_active": "mdi:pump",
            "circulation_pump_active": "mdi:pump",
        }
        boiler_icon = _BOILER_STATE_ICONS.get(key)
        if boiler_icon is not None:
            self._attr_icon = boiler_icon

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={self._boiler_device_id},
            manufacturer=self._manufacturer,
        )

    @property
    def is_on(self) -> bool | None:
        payload = self.coordinator.data or {}
        boiler_status = payload.get("boiler_status") or {}
        state = boiler_status.get("state") if isinstance(boiler_status, dict) else {}
        value = state.get(self._key) if isinstance(state, dict) else None
        if isinstance(value, bool):
            return value
        return None


class HelianthusCircuitPumpBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Per-circuit pump active state."""

    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        circuit_index: int,
        initial_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._manufacturer = manufacturer
        self._circuit_index = circuit_index
        self._initial_name = initial_name
        self._attr_translation_key = _binary_pair("circuit_pump_active")[1]
        self._attr_unique_id = f"{entry_id}-circuit-{circuit_index}-binary-circuit_pump_unknown_8"

    def _circuit(self) -> dict[str, Any]:
        payload = self.coordinator.data or {}
        for circuit in payload.get("circuits", []) or []:
            if not isinstance(circuit, dict):
                continue
            if _parse_optional_int(circuit.get("index")) == self._circuit_index:
                return circuit
        return {}

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={circuit_identifier(self._entry_id, self._circuit_index)},
            manufacturer=self._manufacturer,
        )

    @property
    def is_on(self) -> bool | None:
        circuit = self._circuit()
        state = circuit.get("state") if isinstance(circuit.get("state"), dict) else {}
        value = state.get("circuit_pump_unknown_8") if isinstance(state, dict) else None
        if isinstance(value, bool):
            return value
        return None


class HelianthusSolarBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Sparse solar binary sensor, hidden by default when its value is absent at creation."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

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
        visible_by_default: bool,
    ) -> None:
        super().__init__(coordinator)
        self._manufacturer = manufacturer
        self._solar_device_id = solar_device_id
        self._parent_device_id = parent_device_id
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry_id}-solar-binary-{key}"
        self._attr_entity_registry_visible_default = visible_by_default
        _SOLAR_ICONS: dict[str, str] = {
            "pump_active": "mdi:pump",
            "solar_enabled": "mdi:solar-power",
            "function_mode": "mdi:solar-panel",
        }
        solar_icon = _SOLAR_ICONS.get(key)
        if solar_icon is not None:
            self._attr_icon = solar_icon

    @property
    def available(self) -> bool:
        payload = self.coordinator.data if isinstance(self.coordinator.data, dict) else None
        return str(payload.get("fm5_semantic_mode") or "ABSENT").strip().upper() == "INTERPRETED" if isinstance(payload, dict) else False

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


class HelianthusBoilerPumpBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Reduced-profile central heating pump state on physical BAI00."""

    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_has_entity_name = True

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        boiler_device_id: tuple[str, str],
    ) -> None:
        super().__init__(coordinator)
        self._boiler_device_id = boiler_device_id
        self._attr_translation_key = _binary_pair("boiler_central_heating_pump")[1]
        self._attr_unique_id = f"{entry_id}-boiler-central-heating-pump-active"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(identifiers={self._boiler_device_id})

    @property
    def is_on(self) -> bool | None:
        payload = self.coordinator.data or {}
        boiler_status = payload.get("boiler_status") or {}
        state = boiler_status.get("state") or {}
        value = state.get("central_heating_pump_active")
        if isinstance(value, bool):
            return value
        return None


class HelianthusSystemBinarySensor(LensJoinedEntity, CoordinatorEntity, BinarySensorEntity):
    """System-level BASV2 binary sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        regulator_device_id: tuple[str, str],
        source: str,
        key: str,
        label: str,
        device_class: str | None,
        entity_category: str | None,
        runtime=None,
    ) -> None:
        super().__init__(coordinator)
        self._lens = ResourceLens(runtime, SYSTEM_RECORD)
        self._lens_elements = (MAINTENANCE,) if key == "maintenance_active" else ()
        self._manufacturer = manufacturer
        self._regulator_device_id = regulator_device_id
        self._source = source
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry_id}-system-binary-{key}"
        if device_class is not None:
            self._attr_device_class = device_class
        if entity_category is not None:
            self._attr_entity_category = entity_category
        _SYSTEM_BINARY_ICONS: dict[str, str] = {
            "adaptive_heating_curve_enabled": "mdi:chart-bell-curve-cumulative",
        }
        system_icon = _SYSTEM_BINARY_ICONS.get(key)
        if system_icon is not None:
            self._attr_icon = system_icon

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={self._regulator_device_id},
            manufacturer=self._manufacturer,
        )

    @property
    def is_on(self) -> bool | None:
        payload = self.coordinator.data or {}
        source = payload.get(self._source)
        if not isinstance(source, dict):
            return None
        value = source.get(self._key)
        for element in self._lens_elements:
            value = self._lens.value(element, value, lambda token: token == "due")
        if isinstance(value, bool):
            return value
        return None


class HelianthusRadioConnectedBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Remote-slot connected-state binary sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_icon = "mdi:radio-tower"

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        radio_device_id: tuple[str, str],
        group: int,
        instance: int,
        label: str = "Device Connected",
    ) -> None:
        super().__init__(coordinator)
        self._manufacturer = manufacturer
        self._radio_device_id = radio_device_id
        self._group = group
        self._instance = instance
        self._attr_translation_key = _radio_connected_key(label)
        self._attr_unique_id = f"{entry_id}-radio-{group:02x}-{instance:02d}-connected"

    def _device(self) -> dict[str, Any] | None:
        payload = self.coordinator.data or {}
        for device in payload.get("radio_devices", []) or []:
            if not isinstance(device, dict):
                continue
            if _radio_slot(device) == (self._group, self._instance):
                return device
        return None

    @property
    def available(self) -> bool:
        device = self._device()
        if device is None:
            return False
        stale = _parse_optional_int(device.get("stale_cycles")) or 0
        return stale < RADIO_STALE_GRACE_CYCLES

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={self._radio_device_id},
            manufacturer=self._manufacturer,
        )

    @property
    def is_on(self) -> bool | None:
        device = self._device()
        if not isinstance(device, dict):
            return None
        value = device.get("device_connected")
        if isinstance(value, bool):
            return value
        return None


class HelianthusZoneValveBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Zone valve open/closed derived from zone_valve_position."""

    _attr_device_class = BinarySensorDeviceClass.OPENING
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        *,
        coordinator,
        entry_id: str,
        manufacturer: str,
        zone_id: str,
        zone_name: str,
        target_device_id: tuple[str, str] | None,
    ) -> None:
        super().__init__(coordinator)
        self._manufacturer = manufacturer
        self._zone_id = zone_id
        self._target_device_id = target_device_id
        self._attr_translation_key = _binary_pair("zone_valve")[1]
        self._attr_unique_id = f"{entry_id}-zone-{zone_id}-binary-valve"

    def _zone(self) -> dict[str, Any]:
        payload = self.coordinator.data or {}
        for zone in payload.get("zones", []) or []:
            if not isinstance(zone, dict):
                continue
            if str(zone.get("id")) == self._zone_id:
                return zone
        return {}

    @property
    def device_info(self) -> DeviceInfo:
        identifier = self._target_device_id
        if identifier is None:
            raise RuntimeError("Zone valve binary sensor created without a physical parent device")
        return DeviceInfo(
            identifiers={identifier},
            manufacturer=self._manufacturer,
        )

    @property
    def available(self) -> bool:
        return semantic_target_available(self.coordinator, "zone", self._zone_id)

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        return semantic_freshness_attributes(self.coordinator, "zone", self._zone_id)

    @property
    def is_on(self) -> bool | None:
        zone = self._zone()
        state = zone.get("state") if isinstance(zone.get("state"), dict) else {}
        value = state.get("zone_valve_position") if isinstance(state, dict) else None
        if value is None:
            return None
        try:
            return float(value) > 0
        except (TypeError, ValueError):
            return None
