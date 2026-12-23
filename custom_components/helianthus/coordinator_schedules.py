"""Weekly timer schedules: the native read and its document, and the programs of the shared graph.

A program of the graph has the form of a program of the native reply, so that a
calendar builds the same events from both.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .coordinator_availability import recorded_document_absent
from .coordinator_ebusreg import lift_ebus_view
from .gateway_capabilities import GatewayCapabilities
from .graphql import GraphQLClient, GraphQLClientError
from .resource_identity import element_key
from .thermal_lens_entities import (
    PROGRAM_DAYS, PROGRAM_END, PROGRAM_ENTRY_ELEMENTS, PROGRAM_HEATING_SETPOINT, PROGRAM_START, program_key,
)

if TYPE_CHECKING:
    from .semantic_snapshot_coordinator import SemanticRead, SemanticSnapshotCoordinator

PROGRAM_MAXIMUM = "thermal.program.maximum_entries_per_day"
TIME_PROGRAM = "thermal.dimension.time_program"
_PROGRAM_ENTRY = "thermal.dimension.program_entry"
_SECONDS_PER_DAY = 86400


QUERY_SCHEDULES = """
query Schedules {
  ebusreg_view_ebusreg_query(instance: "primary") {
    schedules {
      programs {
        zone
        hc
        config {
          max_slots
          time_resolution
          min_duration
          has_temperature
          temp_slots
          min_temp_c
          max_temp_c
        }
        slots_used
        days {
          weekday
          slots {
            start_hour
            start_minute
            end_hour
            end_minute
            temperature_c
          }
        }
      }
    }
  }
}
"""


class HelianthusScheduleCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator fetching B555 timer schedule data."""

    def __init__(
        self,
        hass,
        client: GraphQLClient,
        scan_interval: int,
        capabilities: GatewayCapabilities | None = None,
    ) -> None:
        super().__init__(
            hass,
            logger=logging.getLogger(__name__),
            name="helianthus_schedule",
            update_interval=timedelta(seconds=max(scan_interval, 300)),
        )
        self._client = client
        self._capabilities = capabilities
        self._absence_warned = False

    async def _async_update_data(self) -> dict[str, Any]:
        empty: dict[str, Any] = {"programs": []}
        if recorded_document_absent(self, "schedules", QUERY_SCHEDULES):
            return empty

        try:
            payload = lift_ebus_view(await self._client.execute(QUERY_SCHEDULES))
        except GraphQLClientError as exc:
            raise UpdateFailed(str(exc)) from exc

        if not isinstance(payload, dict):
            return empty

        schedules = payload.get("schedules")
        if not isinstance(schedules, dict):
            return empty

        programs = schedules.get("programs")
        if not isinstance(programs, list):
            return empty

        return {"programs": programs}


def graph_program(
    coordinator: SemanticSnapshotCoordinator | None, resource_id: str, time_program: str,
) -> tuple[bool, dict[str, Any] | None]:
    """Return whether the graph states periods of one program, and the admitted program.

    The program is None while a fact of one of its periods is stale, refused or
    missing: a part of a program would look like days without a period.
    """
    read = _read_of(coordinator)
    if read is None:
        return False, None
    suffix = "|" + element_key("", (_text_dimension(TIME_PROGRAM, time_program),)).partition("|")[2]
    prefixes = {element_id: program_key(element_id, resource_id) + "|" for element_id in PROGRAM_ENTRY_ELEMENTS}
    stated = {
        element: (element_id, element[len(prefix):-len(suffix)])
        for _, element in read.expected if element.endswith(suffix)
        for element_id, prefix in prefixes.items() if element.startswith(prefix)}
    if not stated:
        return False, None
    values = _admitted_values(coordinator, resource_id, stated)
    if values is None:
        return True, None
    periods: dict[str, dict[str, Any]] = defaultdict(dict)
    for element, (number, value) in values.items():
        element_id, entry = stated[element]
        periods[entry][element_id] = value
        periods[entry]["number"] = number
    return True, _weekly_program(periods.values())


def program_offered(coordinator: SemanticSnapshotCoordinator | None, resource_id: str) -> bool:
    """Return whether the resource states an admitted largest number of periods in one day."""
    element = program_key(PROGRAM_MAXIMUM, resource_id)
    read = _read_of(coordinator)
    if read is None or not any(carried == element for _, carried in read.expected):
        return False
    return bool(_admitted_values(coordinator, resource_id, {element: (PROGRAM_MAXIMUM, "")}))


def weekly_programs(read: SemanticRead) -> set[tuple[str, str]]:
    """Return the resource and program of every weekly program that a lens of the cut carries.

    Only the home asset of a resource states its programs, and a source has to
    promote the weekdays of a period.
    """
    homes = {entry.resource_id: entry.asset_id for entry in read.listing.resources}
    found = set()
    for asset in read.assets:
        for fact in () if asset["snapshot"] is None else asset["snapshot"]["facts"]:
            key = fact["key"]
            if key["fact_id"] != PROGRAM_DAYS:
                continue
            texts = {item["id"]: item["value"]["text"] for item in key["dimensions"]}
            resource_id, program = texts.get("thermal.dimension.function"), texts.get(TIME_PROGRAM)
            if (program and homes.get(resource_id) == asset["asset_id"]
                    and (asset["asset_id"], element_key(PROGRAM_DAYS, key["dimensions"])) in read.carried
                    and any(item["quality"] is not None and item["quality"]["promotion"] == "promoted"
                            for item in fact["candidates"])):
                found.add((resource_id, program))
    return found


def with_native_temperatures(program: dict[str, Any], native: Mapping[str, Any] | None) -> dict[str, Any]:
    """Give each period without a temperature the one of the same period of the native program.

    The graph states no temperature for a hot-water period.
    """
    known = {(str(day.get("weekday", "")).lower(), *_bounds(slot)): slot.get("temperature_c")
             for day in (native or {}).get("days") or [] if isinstance(day, dict)
             for slot in day.get("slots") or [] if isinstance(slot, dict)}
    return {"days": [{"weekday": day["weekday"], "slots": [
        slot if "temperature_c" in slot or known.get((day["weekday"], *_bounds(slot))) is None
        else {**slot, "temperature_c": known[(day["weekday"], *_bounds(slot))]}
        for slot in day["slots"]]} for day in program["days"]]}


def _bounds(slot: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(slot.get(member, 0) for member in ("start_hour", "start_minute", "end_hour", "end_minute"))


def _text_dimension(dimension_id: str, text: str) -> dict[str, Any]:
    return {"id": dimension_id, "value": {"kind": "text", "text": text}}


def _read_of(coordinator: SemanticSnapshotCoordinator | None) -> SemanticRead | None:
    return None if coordinator is None or coordinator.supported is not True else coordinator.data


def _admitted_values(
    coordinator: SemanticSnapshotCoordinator, resource_id: str, stated: Mapping[str, tuple[str, str]],
) -> dict[str, tuple[Decimal, Any]] | None:
    """Return the period number and display value of each stated fact; None when one is not admitted.

    An envelope without a candidate states nothing and is left out.
    """
    from .semantic_snapshot_sensors import admitted_reading, descriptor_for

    read = coordinator.data
    home = next((entry.asset_id for entry in read.listing.resources if entry.resource_id == resource_id), None)
    asset = next((item for item in read.assets
                  if item["asset_id"] == home and item["snapshot"] is not None), None)
    if not coordinator.last_update_success or asset is None:
        return None
    element_ids = {element_id for element_id, _ in stated.values()}
    facts = {element_key(fact["key"]["fact_id"], fact["key"]["dimensions"]): fact
             for fact in asset["snapshot"]["facts"] if fact["key"]["fact_id"] in element_ids}
    values = {}
    for element in stated:
        fact = facts.get(element)
        if fact is not None and not fact["candidates"]:
            continue
        if fact is None or (home, element) not in read.readable:
            return None
        descriptor = descriptor_for(fact["key"], read.catalog)
        value = None if descriptor is None else admitted_reading(read, asset, fact, descriptor)
        if value is None:
            return None
        number = next((item["value"]["quantity"]["number"] for item in fact["key"]["dimensions"]
                       if item["id"] == _PROGRAM_ENTRY), Decimal(0))
        values[element] = (number, value)
    return values


def _weekly_program(periods: Any) -> dict[str, Any] | None:
    """Return the periods by weekday in period order; None when a period is incomplete."""
    days: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for period in sorted(periods, key=lambda period: period["number"]):
        start, end = period.get(PROGRAM_START), period.get(PROGRAM_END)
        if PROGRAM_DAYS not in period or any(
                value is None or not 0 <= value <= _SECONDS_PER_DAY for value in (start, end)):
            return None
        slot: dict[str, Any] = {}
        for bound, seconds in (("start", start), ("end", end)):
            hour, rest = divmod(int(seconds), 3600)
            slot[f"{bound}_hour"] = hour
            slot[f"{bound}_minute"], slot[f"{bound}_second"] = divmod(rest, 60)
        temperature = period.get(PROGRAM_HEATING_SETPOINT)
        if temperature is not None:
            # Written as the native reply writes it: a whole number has no fraction.
            whole = temperature == temperature.to_integral_value()
            slot["temperature_c"] = int(temperature) if whole else float(temperature)
        for weekday in period[PROGRAM_DAYS].split(", "):
            days[weekday].append(slot)
    return {"days": [{"weekday": weekday, "slots": slots} for weekday, slots in days.items()]}
