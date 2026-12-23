"""Existing heating entities that read the semantic fact of their joined resource.

An entity keeps its unique ID, unit and classes. While its native record names a
resource and a lens of the cut carries the fact, the fact decides the value; a
fact that is not admitted makes the entity unavailable. Without such a fact the
entity keeps its driver value.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from .coordinator_ebusreg import lift_ebus_view
from .resource_identity import element_key
from .zone_parent import normalize_zone_id, parse_optional_int

if TYPE_CHECKING:
    from .entry_runtime import HelianthusRuntime
    from .graph_read import ResourceEntry, ResourcePage
    from .semantic_snapshot_coordinator import SemanticRead, SemanticSnapshotCoordinator

# A native record: its view root and its own key there, None for a single record.
NativeRecord = tuple[str, object]
SYSTEM_RECORD: NativeRecord = ("system", None)
DHW_RECORD: NativeRecord = ("dhw", None)
BOILER_RECORD: NativeRecord = ("boiler_status", None)

THERMAL_SYSTEM = "resource.thermal_system"
HEATING_KINDS = frozenset({
    THERMAL_SYSTEM, "resource.heat_generator", "resource.zone", "resource.terminal_unit",
    "resource.thermal_circuit", "resource.thermal_store", "resource.domestic_hot_water",
})

QUERY_NATIVE_RESOURCES = """
query NativeResources {
  ebusreg_view_ebusreg_query(instance: "primary") {
    zones {
      id
      resource_id
    }
    circuits {
      index
      resource_id
    }
    cylinders {
      index
      resource_id
    }
    dhw {
      resource_id
    }
    system {
      resource_id
    }
    boiler_status {
      resource_id
    }
  }
}
"""

ROOM_TEMPERATURE = "thermal.measurement.air_temperature"
ROOM_HUMIDITY = "thermal.measurement.humidity"
CIRCUIT_FLOW_TEMPERATURE = "thermal.measurement.circuit_flow_temperature"
OUTDOOR_TEMPERATURE = "thermal.measurement.outdoor_air_temperature"
SYSTEM_FLOW_TEMPERATURE = "thermal.measurement.system_flow_temperature"
DHW_TEMPERATURE = "thermal.measurement.dhw_temperature"
DHW_MODE = "thermal.mode.dhw"
DHW_SETPOINT = "thermal.setpoint.dhw_temperature_setpoint"
ZONE_MODE = "thermal.mode.zone"
HOLD_STATE = "thermal.hold.state"
HOLD_SETPOINT = "thermal.hold.setpoint"
HOLD_DURATION = "thermal.hold.duration"
MAINTENANCE = "thermal.status.maintenance"
DHW_OVERRUN = "thermal.overrun.one_time_dhw"
HEATING_FLOW_MAXIMUM = "thermal.limit.heat_generator_heating_flow_temperature_maximum"
DHW_FLOW_MAXIMUM = "thermal.limit.heat_generator_dhw_charging_flow_temperature_maximum"
PROGRAM_DAYS = "thermal.program.entry_days"
PROGRAM_START = "thermal.program.entry_start"
PROGRAM_END = "thermal.program.entry_end"
PROGRAM_HEATING_SETPOINT = "thermal.program.entry_heating_setpoint"
# The facts of a period of a weekly program. The calendar of its resource shows them.
PROGRAM_ENTRY_ELEMENTS = (PROGRAM_DAYS, PROGRAM_START, PROGRAM_END, PROGRAM_HEATING_SETPOINT)

# Element -> its subject dimension, for the facts that an existing entity reads.
_DIMENSIONS = {
    ROOM_TEMPERATURE: "thermal.dimension.zone",
    ROOM_HUMIDITY: "thermal.dimension.zone",
    CIRCUIT_FLOW_TEMPERATURE: "thermal.dimension.circuit",
    OUTDOOR_TEMPERATURE: "thermal.dimension.system",
    SYSTEM_FLOW_TEMPERATURE: "thermal.dimension.system",
    DHW_TEMPERATURE: "thermal.dimension.dhw",
    DHW_MODE: "thermal.dimension.dhw",
    DHW_SETPOINT: "thermal.dimension.dhw",
    ZONE_MODE: "thermal.dimension.zone",
    HOLD_STATE: "thermal.dimension.zone",
    HOLD_SETPOINT: "thermal.dimension.zone",
    HOLD_DURATION: "thermal.dimension.zone",
    MAINTENANCE: "thermal.dimension.system",
    DHW_OVERRUN: "thermal.dimension.system",
    HEATING_FLOW_MAXIMUM: "thermal.dimension.heat_generator",
    DHW_FLOW_MAXIMUM: "thermal.dimension.heat_generator",
}
# Element -> view root whose existing entities already show the quantity. The
# valve and the zone setpoint keep their driver value.
_SHOWN = {
    ROOM_TEMPERATURE: "zones",
    ROOM_HUMIDITY: "zones",
    "thermal.setpoint.temperature_setpoint": "zones",
    ZONE_MODE: "zones",
    HOLD_STATE: "zones",
    HOLD_SETPOINT: "zones",
    HOLD_DURATION: "zones",
    "thermal.measurement.valve_position": "zones",
    CIRCUIT_FLOW_TEMPERATURE: "circuits",
    OUTDOOR_TEMPERATURE: "system",
    SYSTEM_FLOW_TEMPERATURE: "system",
    MAINTENANCE: "system",
    DHW_TEMPERATURE: "dhw",
    DHW_SETPOINT: "dhw",
    DHW_MODE: "dhw",
    "thermal.mode.dhw_supported": "dhw",
    DHW_OVERRUN: "dhw",
    "thermal.dhw.one_time_overrun": "dhw",
    HEATING_FLOW_MAXIMUM: "boiler_status",
    DHW_FLOW_MAXIMUM: "boiler_status",
}


def zone_record(zone_id: object) -> NativeRecord:
    return "zones", normalize_zone_id(zone_id)


def circuit_record(index: object) -> NativeRecord:
    return "circuits", parse_optional_int(index)


def lists_heating(listing: ResourcePage) -> bool:
    """Return whether a cut has a heating resource."""
    return any(entry.kind in HEATING_KINDS for entry in listing.resources)


async def read_native_resources(client: Any) -> dict[NativeRecord, str]:
    """Return the resource ID that each native record names; a record without one is left out."""
    view = lift_ebus_view(await client.execute(QUERY_NATIVE_RESOURCES))
    if not isinstance(view, dict):
        return {}
    rows: list[tuple[NativeRecord, Any]] = [
        *((zone_record(row.get("id")), row) for row in _records(view.get("zones"))),
        *((circuit_record(row.get("index")), row) for row in _records(view.get("circuits"))),
        *((("cylinders", parse_optional_int(row.get("index"))), row) for row in _records(view.get("cylinders"))),
        *(((root, None), view.get(root)) for root in ("dhw", "system", "boiler_status")),
    ]
    return {record: row["resource_id"] for record, row in rows
            if isinstance(row, dict) and isinstance(row.get("resource_id"), str) and row["resource_id"]}


def _records(rows: object) -> list[dict[str, Any]]:
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def shown_by_existing_entity(
    data: HelianthusRuntime, read: SemanticRead, subject: ResourceEntry, element_id: str,
) -> bool:
    """Return whether an existing heating entity or a calendar already shows this quantity.

    This holds for every resource of an asset that a native record names. While
    the names are not known, such a fact is not shown by a second entity either.
    The periods of a weekly program are shown by the calendar of their resource.
    """
    if element_id in PROGRAM_ENTRY_ELEMENTS:
        return data.coordinators.schedule_coordinator is not None and has_weekly_program(read, subject.resource_id)
    root = _SHOWN.get(element_id)
    if root is None or not _has_entity(data, root):
        return False
    if read.native is None:
        return True
    joined = set(read.native.values())
    return any(entry.asset_id == subject.asset_id and entry.resource_id in joined
               for entry in read.listing.resources)


def program_key(element_id: str, resource_id: str) -> str:
    """Return the element key of a program fact of a resource, without further qualifiers."""
    return element_key(element_id, ({"id": "thermal.dimension.function",
                                     "value": {"kind": "text", "text": resource_id}},))


def has_weekly_program(read: SemanticRead, resource_id: str) -> bool:
    """Return whether the resource states the weekdays of a program period."""
    prefix = program_key(PROGRAM_DAYS, resource_id) + "|"
    return any(element.startswith(prefix) for _, element in read.expected)


def _has_entity(data: HelianthusRuntime, root: str) -> bool:
    if root == "system":
        return data.identities.regulator_device_id is not None
    if root == "boiler_status":
        return data.identities.boiler_device_id is not None
    coordinators = data.coordinators
    coordinator = coordinators.circuit_coordinator if root == "circuits" else coordinators.semantic_coordinator
    payload = getattr(coordinator, "data", None)
    return isinstance(payload, dict) and bool(payload.get(root))


def when_snapshot_attached(runtime: HelianthusRuntime, action: Callable[[], None]) -> None:
    """Run ``action`` now, or when the entry attaches its semantic snapshot coordinator."""
    if runtime.semantic_snapshot_attached:
        action()
        return
    earlier = runtime.semantic_snapshot_sensors_setup

    def run() -> None:
        if earlier is not None:
            earlier()
        action()

    runtime.semantic_snapshot_sensors_setup = run


class ResourceLens:
    """The facts of the resource that one native record names."""

    def __init__(self, runtime: HelianthusRuntime | None, record: NativeRecord) -> None:
        self._runtime = runtime
        self._record = record

    def follow(self, entity: Any) -> None:
        """Write the state of an added entity after every semantic read."""
        runtime = self._runtime
        if runtime is None:
            return

        def listen() -> None:
            coordinator = runtime.semantic_snapshot_coordinator
            if coordinator is not None and getattr(entity, "hass", None) is not None:
                entity.async_on_remove(coordinator.async_add_listener(entity.async_write_ha_state))
                entity.async_write_ha_state()

        when_snapshot_attached(runtime, listen)

    def _reading(self, element_id: str) -> tuple[bool, Any]:
        """Return whether the resource has the fact, and its admitted display value or None."""
        coordinator = None if self._runtime is None else self._runtime.semantic_snapshot_coordinator
        read = None if coordinator is None else coordinator.data
        if read is None or coordinator.supported is not True:
            return False, None
        resource_id = (read.native or {}).get(self._record)
        if resource_id is None:
            return False, None
        subject = {"id": _DIMENSIONS[element_id], "value": {"kind": "text", "text": resource_id}}
        element = element_key(element_id, (subject,))
        if not any(carried == element for _, carried in read.expected):
            return False, None
        return True, _admitted(coordinator, resource_id, element_id, element)

    def value(self, element_id: str, native: Any, present: Callable[[Any], Any] = float) -> Any:
        """Return the presented fact, None for a fact that is not admitted, or the driver value without a fact."""
        found, reading = self._reading(element_id)
        if not found:
            return native
        return None if reading is None else present(reading)

    def available(self, element_id: str) -> bool:
        """Return false only for a fact that exists and is not admitted."""
        found, reading = self._reading(element_id)
        return not found or reading is not None

    def has(self, element_id: str) -> bool:
        """Return whether the resource has the fact, admitted or not."""
        return self._reading(element_id)[0]

    async def async_refresh(self) -> None:
        """Read the graph again after a driver write of a value that the entity shows from it."""
        coordinator = None if self._runtime is None else self._runtime.semantic_snapshot_coordinator
        if coordinator is not None:
            await coordinator.async_request_refresh()


def _admitted(
    coordinator: SemanticSnapshotCoordinator, resource_id: str, element_id: str, element: str,
) -> Decimal | str | None:
    """Return the display value of one fact of the resource's home asset."""
    from .semantic_snapshot_sensors import admitted_reading, descriptor_for

    read = coordinator.data
    home = next((entry.asset_id for entry in read.listing.resources if entry.resource_id == resource_id), None)
    if not coordinator.last_update_success or (home, element) not in read.readable:
        return None
    for asset in read.assets:
        if asset["asset_id"] != home or asset["snapshot"] is None:
            continue
        for fact in asset["snapshot"]["facts"]:
            if fact["key"]["fact_id"] == element_id and _element(fact["key"]) == element:
                descriptor = descriptor_for(fact["key"], read.catalog)
                return None if descriptor is None else admitted_reading(read, asset, fact, descriptor)
    return None


def _element(key: Mapping[str, Any]) -> str:
    return element_key(key["fact_id"], key["dimensions"])


class LensJoinedEntity:
    """An existing entity whose availability follows the facts it shows.

    ``_lens_elements`` names the facts that the entity needs to be available.
    """

    _lens = ResourceLens(None, SYSTEM_RECORD)
    _lens_elements: tuple[str, ...] = ()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._lens.follow(self)

    def _joined_value(self, native: Any) -> Any:
        """Return the value of the one fact this entity shows, or the driver value without one."""
        for element in self._lens_elements:
            native = self._lens.value(element, native)
        return native

    @property
    def available(self) -> bool:
        return bool(getattr(super(), "available", True)) and all(
            self._lens.available(element) for element in self._lens_elements)
