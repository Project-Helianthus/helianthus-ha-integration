"""Existing heating entities read the fact of their joined resource, and otherwise the driver value.

The module also builds the synthetic heating installation that the other
thermal test modules use: the gateway replies of one asset, the native eBUS
records that name its resources, and Home Assistant stand-ins that are active
only inside ``isolated_home_assistant``.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
import importlib
import importlib.abc
import importlib.machinery
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

from ebusreg_fixtures import EbusListingClient, call_reply, member_call
from runtime_fixtures import attach_runtime
from semantic_graph_fixtures import Graph, _evidence, _lens_facts, recorded_reply
from test_semantic_snapshot_client import value

ENTRY = "entry-1"
FIXTURE = Path(__file__).parent / "fixtures" / "gateway_semantic_thermal.json"
REGULATOR = ("helianthus", f"{ENTRY}-bus-regulator")
BOILER = ("helianthus", f"{ENTRY}-bus-boiler")
ADAPTER = ("helianthus", f"{ENTRY}-adapter")
THERMOSTAT = ("helianthus", f"{ENTRY}-radio-thermostat")
PLATFORMS = ("climate", "water_heater", "sensor", "binary_sensor", "number", "calendar")
THERMAL_PACK = {"id": "helianthus.pack.thermal", "version": "1.0.0"}
_CATALOG = json.loads(recorded_reply("semantic_element_catalog"))
_UNITS = {
    ("UnitOfTemperature", "CELSIUS"): "°C", ("UnitOfEnergy", "KILO_WATT_HOUR"): "kWh",
    ("UnitOfEnergy", "WATT_HOUR"): "Wh",
}


def installation() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


# --- Home Assistant stand-ins -------------------------------------------------

class _Names(type):
    """An enumeration whose every member is its lower-case name, as in Home Assistant."""

    def __getattr__(cls, name):
        if not name.isupper():
            raise AttributeError(name)
        return 1 if cls.__name__.endswith("Feature") else _UNITS.get((cls.__name__, name), name.lower())

    def __getitem__(cls, item):
        return cls


class _StandIn(ModuleType):
    __path__: list[str] = []

    def __getattr__(self, name):
        if name.startswith("__") or name[0].islower():
            raise AttributeError(name)
        made = name.lower() if name.isupper() else _Names(name, (), {})
        setattr(self, name, made)
        return made


class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    roots = {"homeassistant", "aiohttp", "voluptuous"}

    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] in self.roots:
            return importlib.machinery.ModuleSpec(fullname, self, is_package=True)
        return None

    def create_module(self, spec):
        return _StandIn(spec.name)

    def exec_module(self, module):
        return None


class _Entity:
    hass = None
    registry_entry = None

    @property
    def name(self):
        return getattr(self, "_attr_name", None)

    @property
    def unique_id(self):
        return self._attr_unique_id

    @property
    def device_info(self):
        return getattr(self, "_attr_device_info", None)

    async def async_added_to_hass(self):
        return None

    def async_on_remove(self, remove):
        self.__dict__.setdefault("removers", []).append(remove)

    def async_write_ha_state(self):
        self.__dict__.setdefault("writes", []).append(self.available)

    @property
    def available(self):
        return True


class _CoordinatorEntity(_Entity):
    def __init__(self, coordinator, context=None):
        self.coordinator = coordinator

    @property
    def available(self):
        return self.coordinator.last_update_success


class _DataUpdateCoordinator(metaclass=_Names):
    def __init__(self, hass, logger, *, name, update_interval=None):
        self.data, self.last_update_success = None, True

    async def async_config_entry_first_refresh(self):
        self.data = await self._async_update_data()

    def async_add_listener(self, listener, context=None):
        return lambda: None


class Devices:
    """A device registry with the identifier, parent and removal rules of Home Assistant."""

    def __init__(self):
        self.rows, self.count = {}, 0

    def async_get_device(self, identifiers):
        return next((row for row in self.rows.values() if row.identifiers & set(identifiers)), None)

    def async_get(self, device_id):
        return self.rows.get(device_id)

    def async_get_or_create(self, *, config_entry_id, identifiers, via_device=None, **info):
        row = self.async_get_device(identifiers)
        if row is None:
            self.count += 1
            row = SimpleNamespace(id=f"device-{self.count}", identifiers=set(), via_device_id=None,
                                  entry_id=config_entry_id, name=None, model=None, manufacturer=None)
            self.rows[row.id] = row
        row.identifiers |= set(identifiers)
        row.__dict__.update(info)
        if via_device is not None:
            parent = self.async_get_device({via_device})
            row.via_device_id = None if parent is None else parent.id
        return row

    def async_update_device(self, device_id, *, merge_identifiers=None, new_identifiers=None, **changes):
        row = self.rows[device_id]
        for identifier in merge_identifiers or ():
            assert self.async_get_device({identifier}) in (None, row), "identifier collision"
        row.identifiers |= set(merge_identifiers or ())
        if new_identifiers is not None:
            row.identifiers = set(new_identifiers)
        row.__dict__.update(changes)

    def async_remove_device(self, device_id):
        assert not [e for e in self.entities.rows.values() if e.device_id == device_id], "entity lost with its device"
        del self.rows[device_id]
        for row in self.rows.values():
            if row.via_device_id == device_id:
                row.via_device_id = None


class Entities:
    def __init__(self, devices):
        self.rows, self.devices = {}, devices
        devices.entities = self

    def add(self, domain, entity):
        info = entity.device_info
        device = None if info is None else self.devices.async_get_or_create(config_entry_id=ENTRY, **info)
        key = f"{domain}.{entity._attr_unique_id}"
        row = self.rows.setdefault(key, SimpleNamespace(entity_id=key, unique_id=entity._attr_unique_id))
        row.device_id = None if device is None else device.id
        entity.registry_entry = row

    def async_get_entity_id(self, domain, platform, unique_id):
        assert platform == "helianthus"
        return next((key for key, row in self.rows.items()
                     if key.startswith(domain + ".") and row.unique_id == unique_id), None)

    def async_get(self, entity_id):
        return self.rows.get(entity_id)

    def async_update_entity(self, entity_id, *, device_id):
        self.rows[entity_id].device_id = device_id


def _install_stand_ins() -> None:
    def module(name, **members):
        found = importlib.import_module(name)
        for member, made in members.items():
            setattr(found, member, made)
        return found

    module("homeassistant.const", PERCENTAGE="%", ATTR_TEMPERATURE="temperature")
    module("homeassistant.core", callback=lambda function: function)
    error = type("HomeAssistantError", (Exception,), {})
    module("homeassistant.exceptions", HomeAssistantError=error,
           ConfigEntryNotReady=type("ConfigEntryNotReady", (error,), {}))
    module("homeassistant.helpers.update_coordinator", CoordinatorEntity=_CoordinatorEntity,
           DataUpdateCoordinator=_DataUpdateCoordinator,
           UpdateFailed=type("UpdateFailed", (Exception,), {}))
    module("homeassistant.helpers.device_registry", DeviceInfo=dict, async_get=lambda hass: hass.devices,
           async_entries_for_config_entry=lambda registry, entry_id: list(registry.rows.values()))
    module("homeassistant.helpers.entity_registry", async_get=lambda hass: hass.entities,
           async_entries_for_device=lambda registry, device_id, include_disabled_entities=False: [
               row for row in registry.rows.values() if row.device_id == device_id])
    for platform, entity in (("sensor", "SensorEntity"), ("binary_sensor", "BinarySensorEntity"),
                             ("climate", "ClimateEntity"), ("water_heater", "WaterHeaterEntity"),
                             ("number", "NumberEntity"), ("calendar", "CalendarEntity")):
        module(f"homeassistant.components.{platform}", **{entity: type(entity, (), {})})
    for name in ("ClientError", "WSServerHandshakeError"):
        module("aiohttp", **{name: type(name, (Exception,), {})})


_CACHED: dict[str, ModuleType] = {}


def _isolated(name: str) -> bool:
    return name.partition(".")[0] in {*_Finder.roots, "custom_components"}


@pytest.fixture
def isolated_home_assistant():
    """Use this module's stand-ins and a separate copy of the integration for one test."""
    saved = {name: sys.modules.pop(name) for name in list(sys.modules) if _isolated(name)}
    sys.modules.update(_CACHED)
    finder = _Finder()
    sys.meta_path.insert(0, finder)
    try:
        if not _CACHED:
            _install_stand_ins()
        yield
    finally:
        sys.meta_path.remove(finder)
        _CACHED.update({name: sys.modules.pop(name) for name in list(sys.modules) if _isolated(name)})
        sys.modules.update(saved)


pytestmark = pytest.mark.usefixtures("isolated_home_assistant")


def component(name: str) -> ModuleType:
    return importlib.import_module(f"custom_components.helianthus.{name}")


# --- the gateway --------------------------------------------------------------

def _origin() -> dict:
    return {"origin_id": "origin:synthetic", "kind": "native_observation", "source_id": "source:synthetic",
            "source_epoch_id": "epoch:synthetic", "binding_id": "binding:synthetic", "evidence": [_evidence()]}


def heating_record(plan: dict) -> dict:
    """Return the snapshot record of the heating asset, with one candidate for each planned fact."""
    from test_semantic_snapshot_sensors import readable

    record = readable("thermal", "1.0.0", plan["facts"][0]["element"] if plan["facts"] else "thermal.none",
                      "thermal.dimension.zone", "unit.kelvin")
    snapshot, asset_id = record["snapshot"], plan["asset_id"]
    template, evaluated = snapshot["facts"][0], record["evaluation"]["facts"][0]
    record["asset_id"] = snapshot["asset_id"] = asset_id
    for row in (*snapshot["bindings"], *snapshot["identity_links"]):
        row["asset_id"] = asset_id
    snapshot["facts"], record["evaluation"]["facts"] = [], []
    for number, row in enumerate(plan["facts"]):
        dimensions = row.get("dimensions") or [{"id": row["dimension"], "value": value("text", row["resource"])}]
        key = {"pack_id": THERMAL_PACK["id"], "pack_version": "1.0.0", "fact_id": row["element"],
               "dimensions": deepcopy(dimensions)}
        fact = deepcopy(template)
        fact.update(asset_id=asset_id, key=deepcopy(key), conflicts=[])
        candidate = fact["candidates"][0]
        candidate.update(candidate_id=f"candidate:{number}", key=deepcopy(key), origin=_origin())
        candidate["value"] = deepcopy(row["value"]) if "value" in row else (
            value(payload=row["quantity"]) if "quantity" in row else value(
                "symbol", {"namespace": row["element"], "token": row["symbol"], "known": True}))
        candidate["quality"].update(qualification=row.get("qualification", "candidate"), promotion="promoted")
        snapshot["facts"].append(fact)
        record["evaluation"]["facts"].append({**evaluated, "candidate_id": f"candidate:{number}"})
    snapshot["services"] = [{
        "instance_id": f"service:{number}", "asset_id": asset_id, "definition": _definition(row["service"]),
        **_route()} for number, row in enumerate(plan["settings"])]
    snapshot["capabilities"] = [{
        "instance_id": f"capability:{number}", "asset_id": asset_id, "service_instance": f"service:{number}",
        "definition": _definition(row["capability"]), **_route(), "constraints": [],
        "activation_evidence": [_evidence()], "revision": str(40 + number)}
        for number, row in enumerate(plan["settings"])]
    projection = record["projection"]
    keys: dict[tuple, list] = {("capability", row["capability"]): [] for row in plan["settings"]}
    for fact in snapshot["facts"]:
        keys.setdefault(("fact", fact["key"]["fact_id"]), []).append(deepcopy(fact["key"]))
    projection["requested"] = [{"kind": kind, "item_id": item} for kind, item in keys]
    projection["dispositions"] = [
        {"kind": kind, "item_id": item, "outcome": "exact", "source_keys": rows, "loss": [], "reason": None}
        for (kind, item), rows in keys.items()]
    return record


def _definition(definition_id: str) -> dict:
    return {"pack": dict(THERMAL_PACK), "id": definition_id, "version": "1.0.0"}


def _route() -> dict:
    return {"binding_id": "binding:synthetic", "source_epoch_id": "epoch:synthetic", "driver_generation": "1",
            "qualification": "qualified", "availability": "available", "revision": "1"}


class HeatingGraph(Graph):
    """The graph documents of the heating asset under the recorded element catalog."""

    def __init__(self, plan: dict, record: dict) -> None:
        omitted = plan.get("omit_asset", False)
        super().__init__([] if omitted else [record],
                         not_included=((plan["asset_id"], "source_unavailable"),) if omitted else ())
        self.plan = plan
        self.asset_id = plan["asset_id"]

    @property
    def catalog(self) -> str:
        return _CATALOG["digest"]

    def _rows(self, kinds=None) -> list[dict]:
        rows = []
        for row in self.plan["resources"]:
            if kinds is not None and row["kind"] not in kinds:
                continue
            anchor = {"class": row["anchor"], "basis": "native_slot", "slot": row["slot"], "evidence": [_evidence()]}
            if "parent" in row:
                anchor["parent"] = row["parent"]
            rows.append({"asset_id": self.asset_id, "depth": 0, "resource": {
                "resource_id": row["id"], "kind": row["kind"], "anchor": anchor, "state": "current",
                "revision": "1", "origin": {"origin_id": "origin:synthetic", "kind": "operator",
                                            "evidence": [_evidence()]}}})
        return rows

    def resources(self) -> dict:
        rows = [{"resource_id": row["id"], "kind": row["kind"], "asset_id": self.asset_id}
                for row in self.plan["resources"]]
        return {**self.cut, "catalog": self.catalog, "resources": rows}

    def _relations(self, core_types) -> list[dict]:
        return [{"asset_id": self.asset_id, "from": row["from"], "to": row["to"], "state": "qualified",
                 "coherence": "coherent", "in_plane": True, "core_type": row["core_type"], "orientation": "as_core",
                 "definition": {"id": row["id"], "version": "1.0.0",
                                "owner": {"kind": "pack", "pack": dict(THERMAL_PACK)}}, **row.get("edge", {})}
                for row in self.plan["relations"] if row["core_type"] in core_types]

    def lens_named(self, lens: str) -> dict:
        reply = {"contract": "helianthus.semantic.lens-result/v1", "lens": lens, "catalog": self.catalog,
                 "cut": self.cut, "entry": {"kind": "lens_roots", "lens": lens}, "resources": []}
        parts: dict[str, list] = {}
        if lens == "lens.installation_hierarchy":
            reply["resources"], parts["relations"] = self._rows(), self._relations(("groups",))
        elif lens == "lens.equipment_composition":
            reply["resources"] = self._rows(("resource.equipment", "resource.heat_generator",
                                             "resource.terminal_unit", "resource.thermal_store"))
        elif lens == "lens.communication" and self._relations(("relays",)):
            reply["resources"], parts["relations"] = self._rows(), self._relations(("groups", "relays"))
        elif lens == "lens.thermal":
            reply["resources"], parts["relations"] = self._rows(), self._relations(("supplies",))
            listed = {row["id"] for row in self.plan["resources"]}
            record = self.records[0] if self.records else {}
            parts["facts"] = [row for row in _lens_facts(record, listed)
                              if row["definition"]["id"] not in {"thermal.status.fault", "thermal.status.heat_generator_fault"}]
            snapshot = record.get("snapshot")
            parts["services"] = [] if snapshot is None else [
                {**service, "resource": row["resource"]}
                for service, row in zip(snapshot["services"], self.plan["settings"])]
        if lens == "lens.diagnostic" and self.records:
            reply["resources"] = self._rows()
            parts["facts"] = [row for row in _lens_facts(self.records[0], {r["id"] for r in self.plan["resources"]})
                              if row["definition"]["id"] in {"thermal.status.fault", "thermal.status.heat_generator_fault"}]
        if not reply["resources"]:
            reply["entry_status"] = "no_lens_root"
        return {**reply, **{name: rows for name, rows in parts.items() if rows}}

    def answer(self, query: str, variables: dict | None = None) -> dict | None:
        if "semantic_resources(" in query:
            return {"semantic_resources": json.dumps(self.resources())}
        if "semantic_lens(" in query:
            return {"semantic_lens": json.dumps(self.lens_named(variables["lens"]))}
        if "semantic_element_catalog" in query:
            return {"semantic_element_catalog": json.dumps(_CATALOG)}
        return None


class Gateway(EbusListingClient):
    """The GraphQL client: graph reads, the native resource names, operations and driver methods."""

    def __init__(self, plan: dict) -> None:
        self.plan = plan
        self.record = heating_record(plan)
        self.failure: Exception | None = None
        self.names_failure: Exception | None = None
        self.results: list = []
        self.operations: list[dict] = []
        self.driver_calls: list[tuple[str, dict]] = []
        self.log: list[str] = []

    async def mutation(self, query, variables=None):
        method, arguments = member_call(query, variables)
        if method == "vaillant_capabilities":
            return call_reply({"vaillant_b503": {"available": True, "reason": "AVAILABLE"}})
        if method == "vaillant_errors":
            return call_reply({"first_active_error": None, "slots": []})
        self.log.append("driver")
        self.driver_calls.append((method, arguments))
        return call_reply({"ok": True, "success": True})

    async def execute(self, query, variables=None, retries=None):
        if "semantic_operation(" in query:
            assert retries == 0, "a retried request would send the operation again"
            self.log.append("operation")
            self.operations.append(variables["input"])
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return {"semantic_operation": result}
        if self.failure is not None:
            raise self.failure
        if "ebusreg_view_ebusreg_query" in query:
            if self.names_failure is not None:
                raise self.names_failure
            return {"ebusreg_view_ebusreg_query": deepcopy(self.plan["native"])}
        reply = HeatingGraph(self.plan, self.record).answer(query, variables)
        if reply is not None:
            return reply
        self.log.append("snapshot")
        return {"semantic_snapshot": {"assets": [deepcopy(self.record)]}}

    def fact(self, element: str) -> tuple[dict, dict]:
        """Return the served fact of one element and the evaluation of its candidate."""
        for fact, evaluated in zip(self.record["snapshot"]["facts"], self.record["evaluation"]["facts"]):
            if fact["key"]["fact_id"] == element:
                return fact, evaluated
        raise KeyError(element)


# --- the installation ---------------------------------------------------------

class NativeCoordinator:
    def __init__(self, data) -> None:
        self.data, self.last_update_success, self.refreshes = data, True, 0

    def async_add_listener(self, listener, context=None):
        return lambda: None

    async def async_request_refresh(self):
        self.refreshes += 1


class Installation:
    """One entry whose platforms were set up before the semantic snapshot is attached."""

    def __init__(self, plan: dict, devices: Devices | None = None, *, regulator=REGULATOR, boiler=BOILER) -> None:
        self.plan, self.gateway = plan, Gateway(plan)
        self.devices = devices or Devices()
        self.registry = getattr(self.devices, "entities", None) or Entities(self.devices)
        self.entities: dict[str, object] = {}
        self.added: list = []
        self.hass = SimpleNamespace(
            data={}, devices=self.devices, entities=self.registry,
            async_create_task=asyncio.create_task,
            async_create_background_task=lambda task, name: asyncio.create_task(task))
        native = plan["native"]
        semantic = {"zones": native["zones"], "dhw": native["dhw"]}
        circuits = {"circuits": native["circuits"]}
        self.native = {
            "semantic_coordinator": semantic, "circuit_coordinator": circuits,
            "system_coordinator": native["system"], "boiler_coordinator": {"boiler_status": native["boiler_status"]},
            "fm5_coordinator": {"fm5_semantic_mode": "INTERPRETED", "cylinders": native["cylinders"]},
            "schedule_coordinator": {"programs": native["programs"]}, "device_coordinator": [],
            "status_coordinator": {"daemon": {}, "adapter": {}, "admission": {"trusted": True}},
        }
        self.coordinators = {name: NativeCoordinator(deepcopy(data)) for name, data in self.native.items()}
        self.entry = SimpleNamespace(entry_id=ENTRY, data={}, options={})
        self.runtime = attach_runtime(self.entry, {
            **self.coordinators, "graphql_client": self.gateway, "regulator_device_id": regulator,
            "boiler_device_id": boiler, "adapter_device_id": ADAPTER, "regulator_manufacturer": "Vaillant",
            "regulator_bus_address": 0x15, "unresolved_zone_ids": (),
            "zone_parent_device_ids": {"zone-1": THERMOSTAT, **({"zone-2": regulator} if regulator else {})}})
        for identifier, name, parent in ((ADAPTER, "Adapter", None), (regulator, "Regulator", ADAPTER),
                                         (boiler, "Boiler", ADAPTER), (THERMOSTAT, "Thermostat", ADAPTER)):
            if identifier is not None:
                self.devices.async_get_or_create(config_entry_id=ENTRY, identifiers={identifier}, name=name,
                                                 model=name, manufacturer="Vaillant", via_device=parent)

    def _add(self, domain):
        def add(entities, *_):
            for entity in entities:
                entity.hass = self.hass
                self.registry.add(domain, entity)
                self.entities[f"{domain}.{entity._attr_unique_id}"] = entity
                self.added.append(entity)
        return add

    async def _deliver(self) -> None:
        """Run the added-to-Home-Assistant step of every new entity."""
        while self.added:
            await self.added.pop(0).async_added_to_hass()

    async def _set_up(self, attach: bool) -> None:
        self.runtime.listeners.graph_zone_devices.update(component("zone_parent").registered_graph_zone_devices(
            self.runtime.coordinators.semantic_coordinator, ENTRY, self.devices))
        for platform in PLATFORMS:
            await component(platform).async_setup_entry(self.hass, self.entry, self._add(platform))
        await self._deliver()
        if attach:
            coordinator = component("semantic_snapshot_coordinator").SemanticSnapshotCoordinator(
                self.hass, self.gateway)
            await coordinator.async_request_refresh()
            assert coordinator.last_update_success, repr(coordinator.last_exception)
            self.runtime.semantic_snapshot_coordinator = coordinator
            self.runtime.semantic_snapshot_attached = True
            self.runtime.semantic_snapshot_sensors_setup()
            await self._deliver()

    def set_up(self, attach: bool = True) -> Installation:
        asyncio.run(asyncio.wait_for(self._set_up(attach), 20))
        return self

    def refresh(self) -> None:
        async def exercise():
            await self.runtime.semantic_snapshot_coordinator.async_request_refresh()
            await self._deliver()
        asyncio.run(asyncio.wait_for(exercise(), 20))

    def entity(self, key: str):
        return self.entities[key]

    def device_of(self, key: str):
        return self.devices.rows[self.registry.rows[key].device_id]


CLIMATE = f"climate.{ENTRY}-zone-zone-1"
WATER = f"water_heater.{ENTRY}-dhw"
OUTDOOR = f"sensor.{ENTRY}-system-sensor-outdoor_temperature"
SYSTEM_FLOW = f"sensor.{ENTRY}-system-sensor-flow_temperature"
CIRCUIT_FLOW = f"sensor.{ENTRY}-circuit-0-sensor-circuit_flow_temperature"
MAINTENANCE = f"binary_sensor.{ENTRY}-system-binary-maintenance_active"
DHW_OVERRUN = f"binary_sensor.{ENTRY}-dhw-binary-overrun_active"
HEATING_MAXIMUM = f"number.{ENTRY}-boiler-number-maximum_heating_flow_temperature_setpoint"
DHW_MAXIMUM = f"number.{ENTRY}-boiler-number-maximum_dhw_flow_temperature_setpoint"

# Entity, the property that shows the quantity, element, driver value, fact in the present unit.
JOINED = [
    (CLIMATE, "current_temperature", "thermal.measurement.air_temperature", 20.5, 21.4375),
    (CLIMATE, "current_humidity", "thermal.measurement.humidity", 41.0, 47.5),
    (WATER, "current_temperature", "thermal.measurement.dhw_temperature", 48.5, 50.0),
    (WATER, "current_operation", "thermal.mode.dhw", "auto", "manual"),
    (OUTDOOR, "native_value", "thermal.measurement.outdoor_air_temperature", 4.0, 5.5),
    (SYSTEM_FLOW, "native_value", "thermal.measurement.system_flow_temperature", 36.0, 38.25),
    (CIRCUIT_FLOW, "native_value", "thermal.measurement.circuit_flow_temperature", 34.0, 35.25),
    (MAINTENANCE, "is_on", "thermal.status.maintenance", False, True),
    (DHW_OVERRUN, "is_on", "thermal.overrun.one_time_dhw", None, True),
    (HEATING_MAXIMUM, "native_value", "thermal.limit.heat_generator_heating_flow_temperature_maximum", 70.0, 75.0),
    (DHW_MAXIMUM, "native_value", "thermal.limit.heat_generator_dhw_charging_flow_temperature_maximum", 58.0, 60.0),
]
CASES = pytest.mark.parametrize("key, member, element, native, shown", JOINED, ids=[row[2] for row in JOINED])


@CASES
def test_a_joined_fact_supplies_the_value_in_the_present_display_unit(key, member, element, native, shown):
    before = Installation(installation()).set_up(attach=False)
    assert getattr(before.entity(key), member) == native
    joined = Installation(installation()).set_up()
    reading = getattr(joined.entity(key), member)
    assert reading == shown and type(reading) is type(shown)
    assert joined.entity(key).available
    assert getattr(joined.entity(key), "_attr_native_unit_of_measurement", None) == getattr(
        before.entity(key), "_attr_native_unit_of_measurement", None)


@CASES
def test_a_quantity_without_a_fact_or_without_a_named_resource_keeps_its_driver_value(
    key, member, element, native, shown,
):
    without_fact = installation()
    without_fact["facts"] = [row for row in without_fact["facts"] if row["element"] != element]
    unnamed = installation()
    for rows in unnamed["native"].values():
        for row in rows if isinstance(rows, list) else [rows]:
            if "resource_id" in row:
                row["resource_id"] = None
    for plan in (without_fact, unnamed):
        entity = Installation(plan).set_up().entity(key)
        assert getattr(entity, member) == native and entity.available


def _stale(fact, evaluated):
    evaluated["freshness"] = "stale"


def _conflicting(fact, evaluated):
    candidate = fact["candidates"][0]["candidate_id"]
    fact["conflicts"] = [{"conflict_id": "conflict:synthetic", "kind": "value", "candidates": [candidate],
                          "evidence": [], "state": "open"}]


def _unavailable(fact, evaluated):
    fact["candidates"][0]["quality"]["availability"] = "unavailable"
    evaluated["effective_availability"] = "unavailable"


@CASES
@pytest.mark.parametrize("refuse", [_stale, _conflicting, _unavailable])
def test_a_refused_fact_makes_only_its_own_entity_unavailable(refuse, key, member, element, native, shown):
    installed = Installation(installation()).set_up()
    available = {name: entity.available for name, entity in installed.entities.items()}
    refuse(*installed.gateway.fact(element))
    installed.refresh()
    assert getattr(installed.entity(key), member) is None
    # Humidity is an attribute of the thermostat, which stays usable without it.
    changed = set() if element == "thermal.measurement.humidity" else {key}
    assert {name for name, entity in installed.entities.items() if entity.available != available[name]} == changed

    installed.gateway.record = heating_record(installed.plan)
    installed.refresh()
    assert getattr(installed.entity(key), member) == shown and installed.entity(key).available


def test_an_unavailable_source_and_a_failed_read_withhold_the_known_facts():
    installed = Installation(installation()).set_up()
    record = installed.gateway.record
    installed.gateway.record = {"asset_id": record["asset_id"], "snapshot": None, "evaluation": None,
                                "projection": None, "selections": [],
                                "unavailable_reason": "semantic.read.reason.source_unavailable"}
    installed.refresh()
    assert not installed.entity(OUTDOOR).available
    # The second circuit never had a fact, so its driver value stays.
    second = installed.entity(f"sensor.{ENTRY}-circuit-1-sensor-circuit_flow_temperature")
    assert second.available and second.native_value == 28.5
    installed.gateway.record = record
    installed.refresh()
    assert installed.entity(OUTDOOR).native_value == 5.5
    installed.gateway.failure = component("graphql").GraphQLRequestError("synthetic")
    installed.refresh()
    assert not installed.entity(OUTDOOR).available and second.available


def test_a_failed_read_of_the_native_names_keeps_the_join():
    installed = Installation(installation()).set_up()
    installed.gateway.names_failure = component("graphql").GraphQLTimeoutError("synthetic")
    installed.refresh()
    assert installed.entity(OUTDOOR).native_value == 5.5


def test_unknown_native_names_create_no_second_entity_and_keep_the_driver_values():
    installed = Installation(installation())
    installed.gateway.names_failure = component("graphql").GraphQLTimeoutError("synthetic")
    installed.set_up()
    assert installed.entity(OUTDOOR).native_value == 4.0
    assert not [key for key in installed.entities if "outdoor_air_temperature" in key]
    installed.gateway.names_failure = None
    installed.refresh()
    assert installed.entity(OUTDOOR).native_value == 5.5


def test_the_join_uses_only_the_resource_that_the_record_names():
    """The fact follows ``resource_id``: neither the zone number nor the list position decides."""
    plan = installation()
    first, second = plan["native"]["zones"]
    first["resource_id"], second["resource_id"] = second["resource_id"], first["resource_id"]
    installed = Installation(plan).set_up()
    assert installed.entity(CLIMATE).current_temperature == 20.5
    assert installed.entity(f"climate.{ENTRY}-zone-zone-2").current_temperature == 21.4375


def test_the_zone_setpoint_and_the_valve_stay_native():
    installed = Installation(installation()).set_up()
    climate = installed.entity(CLIMATE)
    assert climate.target_temperature == 20.0 and climate.hvac_mode == "auto"
    assert climate.extra_state_attributes["valve_position_pct"] == 100.0
    assert installed.entity(WATER).target_temperature == 55.0
    assert installed.entity(f"sensor.{ENTRY}-zone-zone-1-sensor-zone_valve_position").native_value == 100.0


def test_every_joined_entity_writes_its_state_after_a_semantic_read():
    installed = Installation(installation()).set_up()
    keys = {row[0] for row in JOINED}
    written = {key: len(installed.entity(key).writes) for key in keys}
    installed.refresh()
    assert {key: len(installed.entity(key).writes) - written[key] for key in keys} == dict.fromkeys(keys, 1)


def test_a_partial_cut_without_heating_resources_keeps_the_known_source():
    installed = Installation(installation()).set_up()
    resources, relations = installed.plan["resources"], installed.plan["relations"]
    installed.plan.update(omit_asset=True, resources=[], relations=[])
    for _ in range(2):
        installed.refresh()
        assert installed.entity(OUTDOOR).native_value is None
        assert not installed.entity(OUTDOOR).available
        assert installed.entity(CIRCUIT_FLOW).native_value is None
        assert installed.entity(f"sensor.{ENTRY}-circuit-1-sensor-circuit_flow_temperature").native_value == 28.5
    installed.plan.update(omit_asset=False, resources=resources, relations=relations)
    installed.refresh()
    assert installed.entity(OUTDOOR).native_value == 5.5


@pytest.mark.parametrize("binding", ["generator", "system", "controller", None])
def test_a_generator_fault_shares_the_native_boiler_device_only_with_its_binding(binding):
    plan = installation()
    plan["facts"].extend([
        {"element": "thermal.status.heat_generator_fault", "dimension": "thermal.dimension.heat_generator",
         "resource": "resource:heating-generator", "symbol": "present", "qualification": "qualified"},
        {"element": "thermal.status.fault", "dimension": "thermal.dimension.system",
         "resource": "resource:heating-system", "symbol": "clear"},
    ])
    plan["native"]["boiler_status"]["resource_id"] = None if binding is None else f"resource:heating-{binding}"
    installed = Installation(plan).set_up()
    found = {entity.descriptor.fact_id: key for key, entity in installed.entities.items()
             if hasattr(entity, "descriptor")}
    fault = found["thermal.status.heat_generator_fault"]
    system_fault = found["thermal.status.fault"]
    active_error = f"sensor.{ENTRY}-boiler-active-error"
    service = f"sensor.{ENTRY}-boiler-sensor-service_time_remaining"
    assert installed.entity(fault).native_value == "present"
    assert installed.entity(system_fault).native_value == "clear"
    assert installed.entity(active_error).available and installed.entity(active_error).native_value is None
    boiler = installed.device_of(active_error)
    assert boiler is installed.device_of(service)
    assert BOILER in boiler.identifiers
    assert (installed.device_of(fault) is boiler) == (binding == "generator")
    assert REGULATOR in installed.device_of(system_fault).identifiers
    assert installed.device_of(system_fault) is not boiler


@pytest.mark.parametrize("generator_state", [None, "clear"], ids=["controller-only", "boiler-clear"])
def test_an_active_aggregate_fault_does_not_set_the_boiler_fault(generator_state):
    plan = installation()
    plan["facts"].append(
        {"element": "thermal.status.fault", "dimension": "thermal.dimension.system",
         "resource": "resource:heating-system", "symbol": "present", "qualification": "qualified"}
    )
    if generator_state is not None:
        plan["facts"].append(
            {"element": "thermal.status.heat_generator_fault", "dimension": "thermal.dimension.heat_generator",
             "resource": "resource:heating-generator", "symbol": generator_state, "qualification": "qualified"}
        )
    installed = Installation(plan).set_up()
    faults = {entity.descriptor.fact_id: key for key, entity in installed.entities.items()
              if hasattr(entity, "descriptor") and entity.descriptor.fact_id.startswith("thermal.status.")}
    aggregate = faults["thermal.status.fault"]
    boiler = installed.device_of(f"sensor.{ENTRY}-boiler-active-error")
    assert installed.entity(aggregate).native_value == "present"
    assert installed.device_of(aggregate) is not boiler
    generator = faults.get("thermal.status.heat_generator_fault")
    if generator_state is None:
        assert generator is None
    else:
        assert installed.entity(generator).native_value == generator_state
        assert installed.device_of(generator) is boiler
