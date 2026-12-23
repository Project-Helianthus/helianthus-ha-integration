"""Calendars show the weekly programs of the shared graph, and otherwise those of the native reply."""

from __future__ import annotations

import asyncio
import importlib
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from test_semantic_snapshot_client import value
from test_thermal_lens_entities import (
    ENTRY, Installation, component, heating_record, installation, isolated_home_assistant,  # noqa: F401
)

FIXTURE = Path(__file__).parent / "fixtures" / "gateway_semantic_programs.json"
# A synthetic location with daylight saving time: it starts on 2028-03-12 and ends on 2028-11-05.
TZ = ZoneInfo("America/New_York")
ZONE_RESOURCE = "resource:heating-zone-a"
WATER_RESOURCE = "resource:heating-hot-water"
# A listed resource that no native record names.
FURTHER = "resource:heating-valve-a"
ZONE = f"calendar.{ENTRY}-schedule-zone-1-heating"
WATER = f"calendar.{ENTRY}-schedule-dhw-dhw"
DAYS, START, END, SETPOINT, MAXIMUM = (
    f"thermal.program.{name}" for name in
    ("entry_days", "entry_start", "entry_end", "entry_heating_setpoint", "maximum_entries_per_day"))
# Ranges over the end of a week: a plain one, and one with each change of daylight saving time.
RANGES = [
    (datetime(2028, 6, 5, tzinfo=TZ), datetime(2028, 6, 12, tzinfo=TZ)),
    (datetime(2028, 3, 10, tzinfo=TZ), datetime(2028, 3, 14, tzinfo=TZ)),
    (datetime(2028, 11, 3, tzinfo=TZ), datetime(2028, 11, 7, tzinfo=TZ)),
]


@dataclass
class _Event:
    summary: str
    start: datetime
    end: datetime


@pytest.fixture(autouse=True)
def calendar_stand_ins(isolated_home_assistant):  # noqa: F811
    component("calendar")
    importlib.import_module("homeassistant.components.calendar").CalendarEvent = _Event
    component("calendar").CalendarEvent = _Event
    clock = importlib.import_module("homeassistant.util.dt")
    clock.DEFAULT_TIME_ZONE = TZ
    clock.now = lambda: datetime(2028, 6, 5, 7, tzinfo=TZ)
    yield clock


def fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def graph_facts(resource: str | None = None, *, source: str = ZONE_RESOURCE, program: str | None = None) -> list[dict]:
    """Return the recorded facts as planned rows; ``source`` rows can move to another resource or program."""
    rows = []
    for fact in fixture()["facts"]:
        dimensions = [{"id": item["id"], "value": value(item["value"]["kind"], item["value"][item["value"]["kind"]])}
                      for item in fact["dimensions"]]
        if resource is not None:
            # A resource states one maximum for all its programs.
            if dimensions[0]["value"]["text"] != source or (program == "dhw" and fact["element"] == MAXIMUM):
                continue
            dimensions[0]["value"]["text"] = resource
            for item in dimensions:
                if program is not None and item["id"] == "thermal.dimension.time_program":
                    item["value"]["text"] = program
        served = fact["value"]
        rows.append({"element": fact["element"], "dimensions": dimensions,
                     "value": value(served["kind"], served[served["kind"]]),
                     "qualification": fact["qualification"]})
    return rows


def plan(*extra: list[dict], facts: bool = True, programs: list | None = None) -> dict:
    out = installation()
    out["native"]["programs"] = fixture()["programs"] if programs is None else programs
    if facts:
        out["facts"] += graph_facts()
    for rows in extra:
        out["facts"] += rows
    return out


def events(entity, start: datetime, end: datetime) -> list[tuple[str, str, str]]:
    found = asyncio.run(entity.async_get_events(None, start, end))
    return [(event.summary, event.start.isoformat(), event.end.isoformat()) for event in found]


def calendars(installed: Installation) -> set[str]:
    return {key for key in installed.entities if key.startswith("calendar.")}


def without_native_periods(installed: Installation) -> None:
    """Leave the native programs without a period, so that only the graph can state one."""
    for program in installed.coordinators["schedule_coordinator"].data["programs"]:
        program["days"] = []


def rows_of(installed: Installation, resource: str, element: str | None = None, entry: str | None = None):
    """Return the served program facts of one resource with their evaluations."""
    snapshot = installed.gateway.record["snapshot"]
    evaluated = installed.gateway.record["evaluation"]["facts"]
    found = []
    for fact, row in zip(snapshot["facts"], evaluated):
        dimensions = {item["id"]: item["value"] for item in fact["key"]["dimensions"]}
        if (fact["key"]["fact_id"].startswith("thermal.program.")
                and dimensions["thermal.dimension.function"]["text"] == resource
                and element in (None, fact["key"]["fact_id"])
                and entry in (None, _entry(dimensions))):
            found.append((fact, row))
    return found


def _entry(dimensions: dict) -> str | None:
    number = dimensions.get("thermal.dimension.program_entry")
    if number is None:
        return None
    number = number["quantity"]["number"]
    return str(int(number["coefficient"]) * 10 ** number["exponent10"])


def withdraw(installed: Installation, pairs) -> None:
    """Remove served facts, as a driver does for a period that no longer exists."""
    record = installed.gateway.record
    dropped = [fact for fact, _ in pairs]
    candidates = {fact["candidates"][0]["candidate_id"] for fact in dropped}
    record["snapshot"]["facts"] = [fact for fact in record["snapshot"]["facts"] if fact not in dropped]
    record["evaluation"]["facts"] = [
        row for row in record["evaluation"]["facts"] if row["candidate_id"] not in candidates]
    keys = [fact["key"] for fact in record["snapshot"]["facts"]]
    for disposition in record["projection"]["dispositions"]:
        if disposition["kind"] == "fact":
            disposition["source_keys"] = [key for key in disposition["source_keys"] if key in keys]
    empty = [row["item_id"] for row in record["projection"]["dispositions"] if not row["source_keys"]
             and row["kind"] == "fact"]
    for name in ("requested", "dispositions"):
        record["projection"][name] = [
            row for row in record["projection"][name] if row["kind"] != "fact" or row["item_id"] not in empty]


@pytest.mark.parametrize("key", [ZONE, WATER])
@pytest.mark.parametrize("start, end", RANGES, ids=["week-end", "clock-forward", "clock-back"])
def test_the_graph_gives_the_events_of_the_native_reply(key, start, end):
    native = events(Installation(plan(facts=False)).set_up().entity(key), start, end)
    joined = Installation(plan()).set_up()
    assert native and events(joined.entity(key), start, end) == native
    if key == ZONE:
        # The events come from the graph, not from the reply that happens to agree.
        without_native_periods(joined)
        assert events(joined.entity(key), start, end) == native


def test_the_periods_across_midnight_the_week_end_and_the_clock_change():
    joined = Installation(plan()).set_up()
    without_native_periods(joined)
    assert events(joined.entity(ZONE), datetime(2028, 3, 12, tzinfo=TZ), datetime(2028, 3, 13, tzinfo=TZ)) == [
        ("Heating 17°C", "2028-03-12T02:00:00-05:00", "2028-03-12T04:30:00-04:00"),
        ("Heating 20°C", "2028-03-12T20:00:00-04:00", "2028-03-13T00:00:00-04:00"),
        ("Heating 16°C", "2028-03-13T00:00:00-04:00", "2028-03-13T05:30:00-04:00"),
        ("Heating 21.5°C", "2028-03-13T06:30:00-04:00", "2028-03-13T08:10:00-04:00"),
        ("Heating 21°C", "2028-03-13T17:00:00-04:00", "2028-03-13T22:00:00-04:00"),
    ]


def test_the_active_event_is_the_same_from_both_sources(calendar_stand_ins):
    native = Installation(plan(facts=False)).set_up()
    joined = Installation(plan()).set_up()
    instants = [datetime(2028, 6, 11, 23, 59, 59, tzinfo=TZ), datetime(2028, 6, 12, tzinfo=TZ),
                datetime(2028, 6, 13, 12, tzinfo=TZ), datetime(2028, 3, 12, 3, 30, tzinfo=TZ),
                datetime(2028, 11, 5, 1, 30, fold=1, tzinfo=TZ)]
    seen = []
    for instant in instants:
        calendar_stand_ins.now = lambda instant=instant: instant
        assert joined.entity(ZONE).event == native.entity(ZONE).event, instant
        seen.append(joined.entity(ZONE).event)
    assert [None if event is None else event.summary for event in seen[:3]] == ["Heating 20°C", "Heating 16°C", None]


def test_a_day_without_a_period_gives_no_event():
    joined = Installation(plan()).set_up()
    without_native_periods(joined)
    tuesday = datetime(2028, 6, 6, tzinfo=TZ)
    assert joined.entity(ZONE).available and events(joined.entity(ZONE), tuesday, tuesday) == []


def test_existing_calendars_keep_their_unique_ids_and_devices_and_no_other_is_added():
    native, joined = Installation(plan(facts=False)).set_up(), Installation(plan()).set_up()
    assert calendars(joined) == calendars(native) == {ZONE, WATER}
    for key in (ZONE, WATER):
        assert joined.entity(key)._attr_name == native.entity(key)._attr_name
        assert joined.entity(key).device_info == native.entity(key).device_info
        assert native.device_of(key).identifiers <= joined.device_of(key).identifiers


def test_the_period_facts_have_no_second_entity_and_the_maximum_keeps_its_sensor():
    joined = Installation(plan()).set_up()
    sensors = [key for key in joined.entities if "thermal.program." in key]
    assert len(sensors) == 2 and all(MAXIMUM in key for key in sensors)


def _stale(fact, evaluated):
    evaluated["freshness"] = "stale"


def _conflicting(fact, evaluated):
    candidate = fact["candidates"][0]["candidate_id"]
    fact["conflicts"] = [{"conflict_id": "conflict:synthetic", "kind": "value", "candidates": [candidate],
                          "evidence": [], "state": "open"}]


def _unavailable(fact, evaluated):
    fact["candidates"][0]["quality"]["availability"] = "unavailable"
    evaluated["effective_availability"] = "unavailable"


@pytest.mark.parametrize("element", [DAYS, START, END, SETPOINT])
@pytest.mark.parametrize("refuse", [_stale, _conflicting, _unavailable])
def test_a_refused_period_fact_makes_only_its_calendar_unavailable(refuse, element):
    installed = Installation(plan()).set_up()
    available = {name: entity.available for name, entity in installed.entities.items()}
    refuse(*rows_of(installed, ZONE_RESOURCE, element)[-1])
    installed.refresh()
    assert {name for name, entity in installed.entities.items() if entity.available != available[name]} == {ZONE}
    assert installed.entity(ZONE).event is None and events(installed.entity(ZONE), *RANGES[0]) == []

    installed.gateway.record = heating_record(installed.plan)
    installed.refresh()
    assert installed.entity(ZONE).available and events(installed.entity(ZONE), *RANGES[0])


@pytest.mark.parametrize("element", [START, END])
def test_an_incomplete_period_makes_the_calendar_unavailable(element):
    installed = Installation(plan()).set_up()
    withdraw(installed, rows_of(installed, ZONE_RESOURCE, element, "1"))
    installed.refresh()
    assert not installed.entity(ZONE).available and installed.entity(WATER).available


def test_a_missing_program_makes_only_its_calendar_unavailable():
    cooling = {"zone": 0, "hc": "cooling", "days": []}
    installed = Installation(plan(programs=fixture()["programs"] + [cooling])).set_up()
    installed.coordinators["schedule_coordinator"].data["programs"] = [cooling]
    withdraw(installed, rows_of(installed, ZONE_RESOURCE))
    installed.refresh()
    assert not installed.entity(ZONE).available
    assert installed.entity(WATER).available
    assert installed.entity(f"calendar.{ENTRY}-schedule-zone-1-cooling").available


def test_without_program_facts_the_native_reader_stays():
    installed = Installation(plan()).set_up()
    withdraw(installed, rows_of(installed, ZONE_RESOURCE))
    installed.coordinators["schedule_coordinator"].data["programs"][0]["days"] = [
        {"weekday": "monday", "slots": [{"start_hour": 9, "start_minute": 0, "end_hour": 10, "end_minute": 0,
                                         "temperature_c": 19}]}]
    installed.refresh()
    assert installed.entity(ZONE).available
    assert [summary for summary, *_ in events(installed.entity(ZONE), *RANGES[0])] == ["Heating 19°C"] * 2


def test_a_failed_native_read_leaves_the_graph_program_and_a_failed_graph_read_does_not_fall_back():
    cooling = {"zone": 0, "hc": "cooling", "days": []}
    installed = Installation(plan(programs=fixture()["programs"] + [cooling])).set_up()
    native_only = installed.entity(f"calendar.{ENTRY}-schedule-zone-1-cooling")
    before = events(installed.entity(ZONE), *RANGES[0])
    installed.coordinators["schedule_coordinator"].last_update_success = False
    assert installed.entity(ZONE).available and not native_only.available
    assert events(installed.entity(ZONE), *RANGES[0]) == before

    installed.coordinators["schedule_coordinator"].last_update_success = True
    installed.gateway.failure = component("graphql").GraphQLRequestError("synthetic")
    installed.refresh()
    assert not installed.entity(ZONE).available and not installed.entity(WATER).available
    assert native_only.available


def test_an_asset_that_the_cut_cannot_read_does_not_fall_back_to_the_reply():
    installed = Installation(plan()).set_up()
    record = installed.gateway.record
    installed.gateway.record = {"asset_id": record["asset_id"], "snapshot": None, "evaluation": None,
                                "projection": None, "selections": [],
                                "unavailable_reason": "semantic.read.reason.source_unavailable"}
    installed.refresh()
    assert not installed.entity(ZONE).available and not installed.entity(WATER).available


def test_the_calendar_shows_what_was_read_back_and_writes_nothing():
    installed = Installation(plan()).set_up()
    monday = datetime(2028, 6, 5, tzinfo=TZ)
    # The driver wrote Monday as one period and read it back; the native reply is older.
    for entry in ("1", "2"):
        withdraw(installed, rows_of(installed, ZONE_RESOURCE, entry=entry))
    (end, _), = rows_of(installed, ZONE_RESOURCE, END, "0")
    end["candidates"][0]["value"]["quantity"]["number"] = {"coefficient": "36", "exponent10": 3}
    installed.refresh()
    assert events(installed.entity(ZONE), monday, monday) == [
        ("Heating 16°C", "2028-06-05T00:00:00-04:00", "2028-06-05T10:00:00-04:00")]
    assert installed.gateway.driver_calls == [] and installed.gateway.operations == []


def test_a_hot_water_period_takes_the_native_temperature_of_the_same_period():
    installed = Installation(plan()).set_up()
    monday = datetime(2028, 6, 5, tzinfo=TZ)
    assert [summary for summary, *_ in events(installed.entity(WATER), monday, monday)] == ["DHW 55°C"]
    without_native_periods(installed)
    assert [summary for summary, *_ in events(installed.entity(WATER), monday, monday)] == ["DHW"]


# The match of a native period: weekday, start_hour, start_minute, end_hour and end_minute. A match
# that leaves one of them out gives the temperature of another period.
@pytest.mark.parametrize("field", ["weekday", "start_hour", "start_minute", "end_hour", "end_minute"])
def test_a_native_temperature_belongs_to_one_period(field):
    schedules = component("coordinator_schedules")
    slot = {"start_hour": 6, "start_minute": 10, "end_hour": 8, "end_minute": 20}
    native = {"weekday": "monday", **slot, "temperature_c": 55}
    native[field] = "tuesday" if field == "weekday" else native[field] + 1
    weekday = native.pop("weekday")
    merged = schedules.with_native_temperatures(
        {"days": [{"weekday": "monday", "slots": [slot]}]}, {"days": [{"weekday": weekday, "slots": [native]}]})
    assert merged["days"][0]["slots"] == [slot]


def test_a_period_of_several_weekdays_and_one_of_no_weekday():
    installed = Installation(plan()).set_up()
    without_native_periods(installed)
    (days, _), = rows_of(installed, ZONE_RESOURCE, DAYS, "0")
    days["candidates"][0]["value"]["symbols"] = [
        {"namespace": DAYS, "token": token, "known": True} for token in ("away", "tuesday", "wednesday")]
    installed.refresh()
    tuesday = datetime(2028, 6, 6, tzinfo=TZ)
    assert events(installed.entity(ZONE), tuesday, tuesday) == [
        ("Heating 16°C", "2028-06-06T00:00:00-04:00", "2028-06-06T05:30:00-04:00")]


def test_a_program_that_the_native_reply_lacks_has_the_identity_of_its_record():
    installed = Installation(plan(programs=[])).set_up()
    assert calendars(installed) == {ZONE, WATER}
    assert installed.entity(ZONE)._attr_name == "Heating Schedule"
    reference = Installation(plan(facts=False)).set_up()
    for key in (ZONE, WATER):
        assert reference.device_of(key).identifiers <= installed.device_of(key).identifiers
    installed.refresh()
    assert calendars(installed) == {ZONE, WATER} and len(installed.entity(ZONE).writes) > 0


def further_key(installed: Installation, resource: str, program: str) -> str:
    identity = component("resource_identity")
    return "calendar." + identity.resource_entity_unique_id(
        ENTRY, resource, "thermal.program", ({"id": "thermal.dimension.time_program",
                                              "value": {"kind": "text", "text": program}},))


def test_a_further_resource_with_a_weekly_program_gets_a_calendar_on_its_device():
    installed = Installation(plan(graph_facts(FURTHER))).set_up()
    key = further_key(installed, FURTHER, "heating")
    assert calendars(installed) == {ZONE, WATER, key}
    entity = installed.entity(key)
    assert entity.available and entity._attr_name == "Heating Schedule"
    identity = component("resource_identity")
    assert identity.resource_device_identifier(ENTRY, FURTHER) in installed.device_of(key).identifiers
    assert events(entity, *RANGES[1]) == events(installed.entity(ZONE), *RANGES[1])
    installed.refresh()
    assert calendars(installed) == {ZONE, WATER, key}


def test_a_program_that_appears_later_gets_its_calendar_without_a_reload():
    installed = Installation(plan(facts=False)).set_up()
    assert calendars(installed) == {ZONE, WATER}
    installed.plan["facts"] += graph_facts(FURTHER)
    installed.gateway.record = heating_record(installed.plan)
    installed.refresh()
    assert further_key(installed, FURTHER, "heating") in calendars(installed)


# The identity of a further calendar: entry, resource and time program. Without the resource the two
# resources share a calendar; without the program the two programs of one resource do.
def test_each_resource_and_program_has_its_own_stable_identity():
    cylinder = "resource:heating-cylinder-a"
    # One period of each: an asset's reply accounts for at most 32 facts of one element.
    extra = [[row for row in graph_facts(resource, source=source, program=program)
              if len(row["dimensions"]) == 1
              or row["dimensions"][1]["value"]["quantity"]["number"]["coefficient"] == "0"]
             for resource in (FURTHER, cylinder)
             for source, program in ((ZONE_RESOURCE, "heating"), (WATER_RESOURCE, "dhw"))]
    first, second = (Installation(plan(*extra)).set_up() for _ in range(2))
    wanted = {further_key(first, resource, program) for resource in (FURTHER, cylinder)
              for program in ("heating", "dhw")}
    assert len(wanted) == 4 and calendars(first) == calendars(second) == wanted | {ZONE, WATER}
    assert all(f"calendar.{ENTRY}|" in key for key in wanted)


@pytest.mark.parametrize("field", ["entry_id", "resource_id", "hc"])
def test_every_field_of_a_further_calendar_identity_separates_it(field):
    from types import SimpleNamespace

    runtime = SimpleNamespace(coordinators=SimpleNamespace(schedule_coordinator=SimpleNamespace()))
    identity = {"entry_id": ENTRY, "resource_id": FURTHER, "hc": "heating"}

    def unique_id(**fields):
        return component("calendar").HelianthusResourceCalendar(
            runtime, device=None, component=None, **fields)._attr_unique_id

    assert unique_id(**identity) == unique_id(**identity)
    assert unique_id(**{**identity, field: identity[field] + "-other"}) != unique_id(**identity)


def test_a_further_calendar_is_unavailable_without_its_program_and_empty_without_periods():
    installed = Installation(plan(graph_facts(FURTHER))).set_up()
    key = further_key(installed, FURTHER, "heating")
    withdraw(installed, [pair for pair in rows_of(installed, FURTHER) if pair[0]["key"]["fact_id"] != MAXIMUM])
    installed.refresh()
    assert installed.entity(key).available and events(installed.entity(key), *RANGES[0]) == []
    withdraw(installed, rows_of(installed, FURTHER))
    installed.refresh()
    assert not installed.entity(key).available and installed.entity(ZONE).available


def test_unknown_native_names_create_no_calendar_from_the_graph():
    installed = Installation(plan(graph_facts(FURTHER), programs=[]))
    installed.gateway.names_failure = component("graphql").GraphQLTimeoutError("synthetic")
    installed.set_up()
    assert calendars(installed) == set()
    installed.gateway.names_failure = None
    installed.refresh()
    assert calendars(installed) == {ZONE, WATER, further_key(installed, FURTHER, "heating")}


def test_the_fixture_states_the_same_program_in_both_forms():
    recorded = fixture()
    for program, resource in zip(recorded["programs"], (ZONE_RESOURCE, WATER_RESOURCE)):
        periods = sum(len(day["slots"]) for day in program["days"])
        stated = [fact for fact in recorded["facts"]
                  if fact["element"] == DAYS and fact["dimensions"][0]["value"]["text"] == resource]
        assert len(stated) == periods
