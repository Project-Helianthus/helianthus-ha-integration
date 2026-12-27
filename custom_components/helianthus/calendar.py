"""Calendar platform for the weekly programs of zones, hot water and other resources.

A zone or hot-water calendar shows the program facts of its joined resource
when the graph has them, and the native schedule reply otherwise. A resource
that no zone or hot-water record names has a calendar of its graph program.
"""

from __future__ import annotations

from datetime import datetime, date, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .coordinator_schedules import (
    TIME_PROGRAM, graph_program, program_offered, weekly_programs, with_native_temperatures,
)
from .device_ids import zone_identifier, dhw_identifier
from .resource_identity import resource_entity_unique_id
from .thermal_lens_entities import (
    DHW_RECORD, SYSTEM_RECORD, NativeRecord, ResourceLens, when_snapshot_attached, zone_record,
)
from .zone_parent import track_zone_entities, zone_instance_from_id

if TYPE_CHECKING:
    from .entry_runtime import HelianthusConfigEntry, HelianthusRuntime

_LOGGER = logging.getLogger(__name__)
# The zone number with which the native reply names hot water.
_DHW_ZONE = 255

_WEEKDAY_INDEX = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

_HC_LABELS = {
    "heating": "Heating",
    "cooling": "Cooling",
    "dhw": "DHW",
    "circulation": "Circulation",
    "silent": "Silent",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HelianthusConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Helianthus schedule calendar entities."""
    data = entry.runtime_data
    schedule_coordinator = data.coordinators.schedule_coordinator
    if schedule_coordinator is None:
        return

    programs = (schedule_coordinator.data or {}).get("programs") or []
    entities: list[CalendarEntity] = []
    known: set[tuple[Any, str]] = set()

    for program in programs:
        if not isinstance(program, dict):
            continue
        zone = program.get("zone")
        hc = program.get("hc")
        if zone is None or hc is None:
            continue
        known.add((zone, hc))
        entities.append(_record_calendar(data, entry.entry_id, zone, hc))

    async_add_entities(entities)

    def discover() -> None:
        coordinator = data.semantic_snapshot_coordinator
        if coordinator is None:
            return
        programs = _GraphCalendars(hass, data, entry.entry_id, known, async_add_entities)
        data.listeners.unsub_listeners.append(coordinator.async_add_listener(programs.add_new))
        programs.add_new()

    when_snapshot_attached(data, discover)


def _record_calendar(data: HelianthusRuntime, entry_id: str, zone: int, hc: str) -> HelianthusScheduleCalendar:
    """Return the calendar of a zone or of hot water, on the device of that record."""
    if zone == _DHW_ZONE:
        target_device_id = dhw_identifier(entry_id)
    else:
        zone_id = f"zone-{zone + 1}"
        target_device_id = (data.listeners.zone_parent_device_ids or {}).get(
            zone_id, zone_identifier(entry_id, zone_id)
        )
    calendar = HelianthusScheduleCalendar(
        coordinator=data.coordinators.schedule_coordinator,
        entry_id=entry_id,
        zone=zone,
        hc=hc,
        target_device_id=target_device_id,
        regulator_device_id=data.identities.regulator_device_id,
        runtime=data,
    )
    if zone != _DHW_ZONE:
        track_zone_entities(data, zone_id, "calendar", calendar)
    return calendar


def _record_zone(record: NativeRecord | None) -> int | None:
    """Return the zone number of a native zone or hot-water record, else None."""
    if record == DHW_RECORD:
        return _DHW_ZONE
    return zone_instance_from_id(record[1]) if record is not None and record[0] == "zones" else None


class _GraphCalendars:
    """Add a calendar for each weekly program of the graph that has none yet.

    ``known`` holds the zone or resource and the program of every calendar.
    """

    def __init__(self, hass, data: HelianthusRuntime, entry_id: str, known: set, async_add_entities) -> None:
        self._hass = hass
        self._data = data
        self._entry_id = entry_id
        self._known = known
        self._add = async_add_entities

    def add_new(self) -> None:
        coordinator = self._data.semantic_snapshot_coordinator
        read = coordinator.data
        # While the native names are not known, a resource may be a zone or hot water.
        if (coordinator.supported is not True or not coordinator.last_update_success
                or read is None or read.native is None):
            return
        records = {resource_id: record for record, resource_id in read.native.items()
                   if _record_zone(record) is not None}
        added = []
        for resource_id, hc in sorted(weekly_programs(read)):
            zone = _record_zone(records.get(resource_id))
            key = (resource_id if zone is None else zone, hc)
            if key in self._known:
                continue
            entity = (self._resource_calendar(read, resource_id, hc) if zone is None
                      else _record_calendar(self._data, self._entry_id, zone, hc))
            if entity is not None:
                self._known.add(key)
                added.append(entity)
        if added:
            self._add(added)

    def _resource_calendar(self, read, resource_id: str, hc: str) -> HelianthusResourceCalendar | None:
        """Return the calendar of a further resource, on the device of its shared sensors."""
        from .graph_read import FactIdentity, GraphReadError
        from .semantic_equipment_devices import bind_equipment_device
        from .thermal_resource_devices import HeatingDevices

        listed = next(entry for entry in read.listing.resources if entry.resource_id == resource_id)
        try:
            device, component = bind_equipment_device(
                self._entry_id, FactIdentity(listed.asset_id, resource_id, "thermal.program", ()), listed,
                read.composition, read.catalog.resource_kinds)
        except GraphReadError as exc:
            _LOGGER.debug("Weekly program has no device: %s", exc)
            return None
        heating = HeatingDevices(self._data, self._entry_id, self._hass)
        heating.join(read)
        device = heating.placed(device)
        self._register_parents(read, heating, device)
        return HelianthusResourceCalendar(
            self._data, self._entry_id, resource_id, hc, device, component)

    def _register_parents(self, read, heating, device) -> None:
        """Register the equipment above a device before an entity names it as its parent."""
        from homeassistant.helpers import device_registry as dr

        from .semantic_equipment_devices import equipment_devices

        parent_identifier = getattr(device, "via_device", None)
        if parent_identifier is None:
            return
        registry = dr.async_get(self._hass)
        if registry.async_get_device(identifiers={parent_identifier}) is not None:
            return
        for parent in equipment_devices(self._entry_id, read.composition):
            if registry.async_get_device(identifiers={parent.identifier}) is None:
                registry.async_get_or_create(config_entry_id=self._entry_id, **heating.placed(parent).device_info())


class HelianthusScheduleCalendar(CoordinatorEntity, CalendarEntity):
    """Calendar of the weekly program of a zone or of hot water."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-clock"

    def __init__(
        self,
        coordinator,
        entry_id: str,
        zone: int,
        hc: str,
        target_device_id: tuple[str, str] | None,
        regulator_device_id: tuple[str, str] | None,
        runtime: HelianthusRuntime | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._zone = zone
        self._hc = hc
        self._entry_id = entry_id
        self._target_device_id = target_device_id or regulator_device_id
        self._runtime = runtime
        self._record = DHW_RECORD if zone == _DHW_ZONE else zone_record(f"zone-{zone + 1}")

        hc_label = _HC_LABELS.get(hc, hc)
        self._attr_name = f"{hc_label} Schedule"
        if zone == _DHW_ZONE:
            zone_tag = "dhw"
        else:
            zone_tag = f"zone-{zone + 1}"

        self._attr_unique_id = (
            f"{entry_id}-schedule-{zone_tag}-{hc}"
        )
        self._hc_label = hc_label

    @property
    def device_info(self):
        if self._target_device_id is None:
            return None
        from homeassistant.helpers.device_registry import DeviceInfo
        return DeviceInfo(identifiers={self._target_device_id})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        ResourceLens(self._runtime, self._record).follow(self)

    def _semantic_coordinator(self):
        return None if self._runtime is None else self._runtime.semantic_snapshot_coordinator

    def _program(self) -> tuple[bool, dict[str, Any] | None]:
        """Return whether the graph decides, and the program; None when it is missing or stale."""
        coordinator = self._semantic_coordinator()
        read = None if coordinator is None else coordinator.data
        resource_id = None if read is None else (read.native or {}).get(self._record)
        if resource_id is not None:
            found, program = graph_program(coordinator, resource_id, self._hc)
            if found:
                if program is not None and self.coordinator.last_update_success:
                    program = with_native_temperatures(program, self._find_program())
                return True, program
        return False, self._find_program()

    @property
    def available(self) -> bool:
        from_graph, program = self._program()
        if from_graph:
            return program is not None
        return program is not None and super().available

    def _find_program(self) -> dict[str, Any] | None:
        programs = (self.coordinator.data or {}).get("programs") or []
        for prog in programs:
            if not isinstance(prog, dict):
                continue
            if prog.get("zone") == self._zone and prog.get("hc") == self._hc:
                return prog
        return None

    def _get_day_slots(
        self, program: dict[str, Any], weekday_index: int
    ) -> list[dict[str, Any]]:
        days = program.get("days") or []
        for day in days:
            if not isinstance(day, dict):
                continue
            wd = _WEEKDAY_INDEX.get(str(day.get("weekday", "")).lower())
            if wd == weekday_index:
                return day.get("slots") or []
        return []

    @property
    def event(self) -> CalendarEvent | None:
        """Return the currently active event."""
        _, program = self._program()
        if program is None:
            return None

        now = dt_util.now()
        today = now.date()
        weekday_index = today.weekday()
        slots = self._get_day_slots(program, weekday_index)

        for slot in slots:
            if not isinstance(slot, dict):
                continue
            ev = self._make_event(slot, today)
            if ev is not None and ev.start <= now < ev.end:
                return ev

        return None

    async def async_get_events(
        self,
        hass: HomeAssistant,
        start_date: datetime,
        end_date: datetime,
    ) -> list[CalendarEvent]:
        """Return events in the requested date range."""
        _, program = self._program()
        if program is None:
            return []

        events: list[CalendarEvent] = []
        current = start_date.date() if isinstance(start_date, datetime) else start_date
        end = end_date.date() if isinstance(end_date, datetime) else end_date

        while current <= end:
            weekday_index = current.weekday()
            slots = self._get_day_slots(program, weekday_index)

            for slot in slots:
                if not isinstance(slot, dict):
                    continue
                ev = self._make_event(slot, current)
                if ev is not None:
                    events.append(ev)

            current += timedelta(days=1)

        return events

    def _make_event(
        self, slot: dict[str, Any], day: date
    ) -> CalendarEvent | None:
        start_h = slot.get("start_hour", 0)
        start_m = slot.get("start_minute", 0)
        end_h = slot.get("end_hour", 0)
        end_m = slot.get("end_minute", 0)
        temp_c = slot.get("temperature_c")

        tz = dt_util.DEFAULT_TIME_ZONE
        start_dt = datetime.combine(day, datetime.min.time().replace(
            hour=min(start_h, 23), minute=min(start_m, 59), second=slot.get("start_second", 0)
        ), tzinfo=tz)
        if end_h >= 24:
            end_dt = datetime.combine(
                day + timedelta(days=1), datetime.min.time(), tzinfo=tz
            )
        else:
            end_dt = datetime.combine(day, datetime.min.time().replace(
                hour=min(end_h, 23), minute=min(end_m, 59), second=slot.get("end_second", 0)
            ), tzinfo=tz)

        if start_dt >= end_dt:
            return None

        if temp_c is not None:
            summary = f"{self._hc_label} {temp_c}°C"
        else:
            summary = self._hc_label

        return CalendarEvent(
            summary=summary,
            start=start_dt,
            end=end_dt,
        )


class HelianthusResourceCalendar(HelianthusScheduleCalendar):
    """Calendar of the weekly program of a resource that no zone or hot-water record names."""

    def __init__(self, runtime: HelianthusRuntime, entry_id: str, resource_id: str, hc: str,
                 device, component: str | None) -> None:
        CoordinatorEntity.__init__(self, runtime.coordinators.schedule_coordinator)
        self._runtime = runtime
        self._record = SYSTEM_RECORD  # Unused: the resource is named directly.
        self._resource_id = resource_id
        self._device = device
        self._hc = hc
        self._hc_label = _HC_LABELS.get(hc, hc)
        label = f"{self._hc_label} Schedule"
        self._attr_name = label if component is None else f"{component} {label}"
        self._attr_unique_id = resource_entity_unique_id(
            entry_id, resource_id, "thermal.program", ({"id": TIME_PROGRAM, "value": {"kind": "text", "text": hc}},))

    @property
    def device_info(self):
        return self._device.device_info()

    def _program(self) -> tuple[bool, dict[str, Any] | None]:
        coordinator = self._semantic_coordinator()
        found, program = graph_program(coordinator, self._resource_id, self._hc)
        if not found and program_offered(coordinator, self._resource_id):
            program = {"days": []}
        return True, program
