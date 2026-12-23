"""Settings of batteries, inverters and chargers are numbers, selects and switches."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest

from semantic_graph_fixtures import Graph, _evidence, _lens_facts, recorded_reply
from test_semantic_snapshot_client import value
from test_thermal_lens_entities import (
    ENTRY, PLATFORMS, Installation, component, installation as heating_installation,
    isolated_home_assistant,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("isolated_home_assistant")
FIXTURE = Path(__file__).parent / "fixtures" / "gateway_semantic_settings.json"
_CATALOG = json.loads(recorded_reply("semantic_element_catalog"))
_UNBOUNDED = 1e300


def plant() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _version(pack: str) -> str:
    return "1.1.0" if pack == "storage" else "1.0.0"


def _pack(pack: str) -> dict:
    return {"id": "helianthus.pack." + pack, "version": _version(pack)}


def _definition(pack: str, definition_id: str) -> dict:
    return {"pack": _pack(pack), "id": definition_id, "version": _version(pack)}


def _route() -> dict:
    return {"binding_id": "binding:synthetic", "source_epoch_id": "epoch:synthetic", "driver_generation": "1",
            "qualification": "qualified", "availability": "available", "revision": "1"}


def _value(row: dict) -> dict:
    if "quantity" in row:
        return value(payload=row["quantity"])
    if "boolean" in row:
        return value("boolean", row["boolean"])
    return value("symbol", {"namespace": row["element"], "token": row["symbol"], "known": True})


def plant_record(plan: dict) -> dict:
    """Return the snapshot record of the plant, with one candidate for each planned fact."""
    from test_semantic_snapshot_sensors import readable

    record = readable("storage", "1.1.0", "storage.pack.power", "storage.dimension.pack", "unit.watt")
    snapshot, asset_id = record["snapshot"], plan["asset_id"]
    template, evaluated = snapshot["facts"][0], record["evaluation"]["facts"][0]
    record["asset_id"] = snapshot["asset_id"] = asset_id
    for row in (*snapshot["bindings"], *snapshot["identity_links"]):
        row["asset_id"] = asset_id
    snapshot["facts"], record["evaluation"]["facts"] = [], []
    for number, row in enumerate(plan["facts"]):
        key = {"pack_id": _pack(row["pack"])["id"], "pack_version": _version(row["pack"]), "fact_id": row["element"],
               "dimensions": [{"id": row["dimension"], "value": value("text", row["resource"])}]}
        fact = deepcopy(template)
        fact.update(asset_id=asset_id, key=deepcopy(key), conflicts=[])
        candidate = fact["candidates"][0]
        candidate.update(candidate_id=f"candidate:{number}", key=deepcopy(key), value=_value(row))
        snapshot["facts"].append(fact)
        record["evaluation"]["facts"].append({**evaluated, "candidate_id": f"candidate:{number}"})
    rows = plan["capabilities"]
    snapshot["services"] = [{
        "instance_id": f"service:{number}", "asset_id": asset_id,
        "definition": _definition(row["pack"], row["service"]), **_route()} for number, row in enumerate(rows)]
    snapshot["capabilities"] = [{
        "instance_id": f"capability:{number}", "asset_id": asset_id, "service_instance": f"service:{number}",
        "definition": _definition(row["pack"], row["capability"]), **_route(), "constraints": [],
        "activation_evidence": [_evidence()], "revision": str(40 + number)} for number, row in enumerate(rows)]
    projection = record["projection"]
    keys: dict[tuple, list] = {("capability", row["capability"]): [] for row in rows}
    for fact in snapshot["facts"]:
        keys.setdefault(("fact", fact["key"]["fact_id"]), []).append(deepcopy(fact["key"]))
    packs = {row["pack"] for row in (*plan["facts"], *rows)} | {"storage"}
    projection["manifest"]["pack_versions"] = [_pack(pack) for pack in sorted(packs)]
    projection["requested"] = [{"kind": kind, "item_id": item} for kind, item in keys]
    projection["dispositions"] = [
        {"kind": kind, "item_id": item, "outcome": "exact", "source_keys": found, "loss": [], "reason": None}
        for (kind, item), found in keys.items()]
    return record


class PlantGraph(Graph):
    """The graph documents of the plant under the recorded element catalog."""

    def __init__(self, plan: dict, record: dict) -> None:
        super().__init__([record])
        self.plan = plan

    @property
    def catalog(self) -> str:
        return _CATALOG["digest"]

    def _rows(self) -> list[dict]:
        rows = []
        for row in self.plan["resources"]:
            anchor = {"class": row["anchor"], "basis": "native_slot", "slot": row.get("slot", "unit"),
                      "evidence": [_evidence()]}
            if "parent" in row:
                anchor["parent"] = row["parent"]
            rows.append({"asset_id": self.plan["asset_id"], "depth": 0, "resource": {
                "resource_id": row["id"], "kind": row["kind"], "anchor": anchor, "state": "current",
                "revision": "1", "origin": {"origin_id": "origin:synthetic", "kind": "operator",
                                            "evidence": [_evidence()]}}})
        return rows

    def resources(self) -> dict:
        rows = [{"resource_id": row["id"], "kind": row["kind"], "asset_id": self.plan["asset_id"]}
                for row in self.plan["resources"]]
        return {**self.cut, "catalog": self.catalog, "resources": rows}

    def lens_named(self, lens: str) -> dict:
        reply = {"contract": "helianthus.semantic.lens-result/v1", "lens": lens, "catalog": self.catalog,
                 "cut": self.cut, "entry": {"kind": "lens_roots", "lens": lens}, "resources": []}
        if lens == "lens.equipment_composition":
            reply["resources"] = self._rows()
            reply["relations"] = [{
                "asset_id": self.plan["asset_id"], "from": row["parent"], "to": row["id"], "state": "qualified",
                "coherence": "coherent", "in_plane": True, "core_type": "contains", "orientation": "as_core",
                "definition": {"id": "infrastructure.relation.synthetic", "version": "1.0.0",
                               "owner": {"kind": "pack", "pack": _pack("infrastructure")}}}
                for row in self.plan["resources"] if "parent" in row]
        elif lens == "lens.energy_flow":
            reply["resources"] = self._rows()
            reply["facts"] = _lens_facts(self.records[0], {row["id"] for row in self.plan["resources"]})
            reply["services"] = [
                {**service, "resource": row["resource"]}
                for service, row in zip(self.records[0]["snapshot"]["services"], self.plan["capabilities"])]
        if not reply["resources"]:
            reply["entry_status"] = "no_lens_root"
        return reply

    def answer(self, query: str, variables: dict | None = None) -> dict | None:
        if "semantic_resources(" in query:
            return {"semantic_resources": json.dumps(self.resources())}
        if "semantic_lens(" in query:
            return {"semantic_lens": json.dumps(self.lens_named(variables["lens"]))}
        if "semantic_element_catalog" in query:
            return {"semantic_element_catalog": json.dumps(_CATALOG)}
        return None


def _bound(stated: list) -> dict:
    unit, coefficient, exponent = stated
    return {"unit": unit, "number": {"coefficient": str(coefficient), "exponent10": exponent}}


class PlantGateway:
    """The GraphQL client of the plant: graph reads, driver methods and operations."""

    def __init__(self, plan: dict) -> None:
        self.plan = plan
        self.record = plant_record(plan)
        self.results: list = []
        self.operations: list[dict] = []
        self.log: list[str] = []
        self.failure: Exception | None = None
        self.limits_failure: Exception | None = None

    def _tree(self, node: str | None) -> dict:
        if node is None:
            entries = [{"node": {"descriptor": {"ref": "/" + name, "instance": name.rsplit("/", 1)[1]}},
                        "method": None} for name in self.plan["drivers"]]
        else:
            entries = [{"node": None, "method": {"descriptor": {
                "withdrawn": row.get("withdrawn", False), "key": {"local": row["local"]},
                "bounds": {name: _bound(row[name]) for name in ("min", "max", "step") if name in row} or None}}}
                for row in self.plan["drivers"][node[1:]]]
        return {"tree_list": {"next": None, "entries": entries}}

    async def execute(self, query, variables=None, retries=None):
        if "semantic_operation(" in query:
            assert retries == 0, "a retried request would send the operation again"
            self.log.append("operation")
            self.operations.append(variables["input"])
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return {"semantic_operation": result}
        if "tree_list(" in query:
            if self.limits_failure is not None:
                raise self.limits_failure
            return self._tree(variables["node"])
        if self.failure is not None:
            raise self.failure
        reply = PlantGraph(self.plan, self.record).answer(query, variables)
        if reply is not None:
            return reply
        self.log.append("snapshot")
        return {"semantic_snapshot": {"assets": [deepcopy(self.record)]}}

    def fact(self, element: str) -> dict:
        return next(fact for fact in self.record["snapshot"]["facts"] if fact["key"]["fact_id"] == element)


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


class Plant(Installation):
    """One entry of the plant, set up through the real sensor, number, select and switch platforms."""

    def __init__(self, plan: dict, devices=None) -> None:
        native = {"zones": [], "dhw": None, "circuits": [], "system": {}, "boiler_status": None,
                  "cylinders": [], "programs": []}
        super().__init__({"asset_id": plan["asset_id"], "resources": [], "facts": [], "settings": [],
                          "native": native}, devices, regulator=None, boiler=None)
        self.gateway = PlantGateway(plan)
        self.runtime.connection = replace(self.runtime.connection, client=self.gateway)

    async def _set_up(self, attach: bool) -> None:
        for platform in (*PLATFORMS, "select", "switch"):
            await component(platform).async_setup_entry(self.hass, self.entry, self._add(platform))
        await self._deliver()
        coordinator = component("semantic_snapshot_coordinator").SemanticSnapshotCoordinator(
            self.hass, self.gateway)
        await coordinator.async_request_refresh()
        assert coordinator.last_update_success, repr(coordinator.last_exception)
        self.runtime.semantic_snapshot_coordinator = coordinator
        self.runtime.semantic_snapshot_attached = True
        self.runtime.semantic_snapshot_sensors_setup()
        await _settle()
        await self._deliver()

    def refresh(self) -> None:
        async def exercise():
            await self.runtime.semantic_snapshot_coordinator.async_request_refresh()
            await _settle()
            await self._deliver()
        asyncio.run(asyncio.wait_for(exercise(), 20))

    def controls(self) -> dict:
        module = component("semantic_setting_entities")
        return {key: entity for key, entity in self.entities.items() if isinstance(entity, module.SettingControl)}

    def control(self, domain: str, resource: str, operation: str):
        return self.entities[f"{domain}.{_unique_id(resource, operation)}"]

    def call(self, action):
        """Run one service call and return the reported error, if any."""
        self.gateway.log.clear()
        error = component("number").HomeAssistantError

        async def exercise():
            await action()

        try:
            asyncio.run(asyncio.wait_for(exercise(), 5))
        except error as exc:
            return str(exc)
        return None


def _unique_id(resource: str, operation: str, entry: str = ENTRY) -> str:
    return component("resource_identity").resource_entity_unique_id(entry, f"resource:{resource}", operation)


def _device(resource: str) -> tuple:
    return component("resource_identity").resource_device_identifier(ENTRY, f"resource:{resource}")


# domain, resource, operation -> minimum, maximum, step, unit, device class, equipment, value, name.
NUMBERS = {
    ("battery-interface", "storage.operation.set_charge_limit"):
        (0.0, 5000.0, 100.0, "W", "power", "battery", 3000.0, "storage_operation_set_charge_limit"),
    ("battery-interface", "storage.operation.set_discharge_limit"):
        (0.0, _UNBOUNDED, None, "W", "power", "battery", 2500.0, "storage_operation_set_discharge_limit"),
    ("inverter", "pv.operation.set_active_power_limit"):
        (0.0, 8000.0, None, "W", "power", "inverter", 4000.0, "pv_operation_set_active_power_limit"),
    ("pv-system", "pv.operation.set_export_limit"):
        (0.0, 1e7, None, "W", "power", "pv-system", 1000.0, "pv_operation_set_export_limit"),
    ("connector", "evse.operation.set_allocated_current"):
        (0.0, 16.0, None, "A", "current", "charger", 10.0, "evse_operation_set_allocated_current"),
    ("charger", "energy.operation.set_consumption_limit"):
        (100.0, 11000.0, None, "W", None, "charger", 7000.0, "energy_operation_set_consumption_limit"),
}
SELECT = ("battery-interface", "storage.operation.set_control_mode")
RELEASES = {("inverter", "pv.operation.set_active_power_limit"): "inverter",
            ("connector", "evse.operation.set_allocated_current"): "charger"}
BOOLEAN = ("inverter", "energy.operation.set_local_generation_available")


def test_the_controls_of_a_battery_an_inverter_and_a_charger():
    installed = Plant(plant()).set_up()
    expected = {f"number.{_unique_id(*key)}" for key in NUMBERS}
    expected |= {f"switch.{_unique_id(*key)}" for key in (*RELEASES, BOOLEAN)}
    expected.add(f"select.{_unique_id(*SELECT)}")
    assert set(installed.controls()) == expected
    for key, (low, high, step, unit, device_class, equipment, shown, name) in NUMBERS.items():
        number = installed.control("number", *key)
        assert (number.native_min_value, number.native_max_value, number.native_step) == (low, high, step), key
        assert (number._attr_native_unit_of_measurement, number._attr_device_class) == (unit, device_class), key
        assert number.device_info["identifiers"] == {_device(equipment)}, key
        assert (number.native_value, number._attr_translation_key) == (shown, name), key
    select = installed.control("select", *SELECT)
    assert (select.options, select.current_option) == (["auto", "pcc", "power"], "auto")
    assert select.device_info["identifiers"] == {_device("battery")}
    for key, equipment in {**RELEASES, BOOLEAN: "inverter"}.items():
        switch = installed.control("switch", *key)
        assert switch.is_on is True and switch.device_info["identifiers"] == {_device(equipment)}, key
    for entity in installed.controls().values():
        assert entity.available and entity._attr_entity_registry_visible_default
        assert getattr(entity, "_attr_entity_registry_enabled_default", True) is True
    charger = installed.control("number", "connector", "evse.operation.set_allocated_current")
    assert charger._attr_translation_placeholders == {"component": "connector"}


def test_a_control_is_on_the_device_of_the_shared_sensor_of_its_element():
    installed = Plant(plant()).set_up()
    element_key = component("resource_identity").resource_entity_unique_id
    checked = 0
    for domain, resource, operation, element, dimension in (
        ("number", "battery-interface", "storage.operation.set_charge_limit",
         "storage.limit.charge_power", "storage.dimension.interface"),
        ("number", "connector", "evse.operation.set_allocated_current",
         "evse.limit.allocated_current", "evse.dimension.connector"),
        ("number", "pv-system", "pv.operation.set_export_limit", "pv.limit.export_power", "pv.dimension.system"),
    ):
        qualifier = {"id": dimension, "value": {"kind": "text", "text": f"resource:{resource}", **dict.fromkeys(
            ("quantity", "boolean", "symbol", "symbols", "time", "records"))}}
        sensor = installed.entities[f"sensor.{element_key(ENTRY, f'resource:{resource}', element, (qualifier,))}"]
        control = installed.control(domain, resource, operation)
        assert sensor.device_info["identifiers"] == control.device_info["identifiers"]
        assert installed.device_of(f"{domain}.{control._attr_unique_id}").identifiers == {
            *sensor.device_info["identifiers"]}
        checked += 1
    assert checked == 3


def test_every_part_of_a_unique_id_changes_it_and_a_restart_does_not():
    """Fields varied: entry (another prefix), resource (two currents), operation (two limits of one resource)."""
    first = Plant(plant()).set_up()
    again = Plant(plant(), first.devices).set_up()
    assert set(again.controls()) == set(first.controls()) and len(first.controls()) == 10
    charge = ("battery-interface", "storage.operation.set_charge_limit")
    assert len({_unique_id(*charge), _unique_id(*charge, entry="entry-2"),
                _unique_id("inverter", charge[1]),
                _unique_id(charge[0], "storage.operation.set_discharge_limit")}) == 4


DONE = {"status": "readback_confirmed", "delivery": "sent", "reason": None}
CONFLICT = {"status": "failed", "delivery": "not_sent", "reason": "revision_conflict"}


def watts(coefficient: str, exponent: int, unit: str = "unit.watt") -> dict:
    return {"kind": "quantity", "quantity": {"unit": unit, "number": {
        "coefficient": coefficient, "exponent10": exponent}}}


# call, row of the capability in the fixture, operation, argument, wire value.
CHANGES = {
    "number": (("number", "battery-interface", "storage.operation.set_charge_limit"),
               lambda e: e.async_set_native_value(4500.0), 0, "storage.limit.charge_power", watts("45", 2)),
    "zero": (("number", "battery-interface", "storage.operation.set_discharge_limit"),
             lambda e: e.async_set_native_value(0.0), 1, "storage.limit.discharge_power", watts("0", 0)),
    "current": (("number", "connector", "evse.operation.set_allocated_current"),
                lambda e: e.async_set_native_value(12.5), 5, "evse.limit.allocated_current",
                watts("125", -1, "unit.ampere")),
    "select": (("select", *SELECT), lambda e: e.async_select_option("pcc"), 2,
               "storage.configuration.control_mode", {"kind": "symbol", "symbol": {
                   "namespace": "storage.configuration.control_mode", "token": "pcc", "known": True}}),
    "switch_off": (("switch", *BOOLEAN), lambda e: e.async_turn_off(), 7,
                   "energy.grid.local_generation_available", {"kind": "boolean", "boolean": False}),
    "switch_on": (("switch", *BOOLEAN), lambda e: e.async_turn_on(), 7,
                  "energy.grid.local_generation_available", {"kind": "boolean", "boolean": True}),
    "release": (("switch", "inverter", "pv.operation.set_active_power_limit"), lambda e: e.async_turn_off(), 3,
                "pv.limit.active_power", {"kind": "boolean", "boolean": False}),
    "apply_again": (("switch", "inverter", "pv.operation.set_active_power_limit"), lambda e: e.async_turn_on(), 3,
                    "pv.limit.active_power", watts("4", 3)),
}
ALL = pytest.mark.parametrize("change", CHANGES)


def _change(installed: Plant, change: str):
    target, call = CHANGES[change][:2]
    return installed.call(lambda: call(installed.control(*target)))


@ALL
def test_a_change_sends_one_operation_with_the_revisions_read_just_before_it(change):
    target, _, row, argument, wire = CHANGES[change]
    installed = Plant(plant()).set_up()
    record = installed.gateway.record
    # These revisions exist only since the last refresh of the coordinator.
    for part in ("snapshot", "evaluation", "projection"):
        record[part]["revisions"].update(semantic="91", capabilities="95")
    capability = record["snapshot"]["capabilities"][row]
    capability["revision"] = "77"
    installed.gateway.results = [DONE]
    assert _change(installed, change) is None
    assert installed.gateway.log[:2] == ["snapshot", "operation"]
    pack = plant()["capabilities"][row]["pack"]
    assert installed.gateway.operations == [{
        "asset_id": "asset:plant", "binding_id": "binding:synthetic",
        "capability_instance_id": f"capability:{row}",
        "operation": {"pack": _pack(pack), "id": target[2], "version": _version(pack)},
        "arguments": [{"id": argument, "value": wire}],
        "expected_semantic_revision": "91", "expected_capability_revision": "95",
        "expected_capability_instance_revision": "77", "expected_source_epoch_id": "epoch:synthetic",
        "expected_driver_generation": "1", "preconditions": [], "timeout_ms": 5000}]


@ALL
def test_a_revision_conflict_causes_one_new_read_and_one_new_request(change):
    installed = Plant(plant()).set_up()
    installed.gateway.results = [CONFLICT, CONFLICT]
    assert "revision_conflict" in _change(installed, change)
    assert installed.gateway.log == ["snapshot", "operation", "snapshot", "operation"]
    assert len(installed.gateway.operations) == 2


@ALL
@pytest.mark.parametrize("outcome", ["timeout", "refused", "unknown", "failed"])
def test_a_refusal_or_an_unknown_result_is_reported_and_sends_nothing_more(change, outcome):
    graphql = component("graphql")
    result, message = {
        "timeout": (graphql.GraphQLTimeoutError("synthetic"), "result is unknown"),
        "refused": (graphql.GraphQLResponseError([{"message": "no", "extensions": {"code": "UNAVAILABLE"}}]),
                    "refused by the gateway: UNAVAILABLE"),
        "unknown": ({"status": "unknown", "delivery": "unknown", "reason": "synthetic"}, "result is unknown"),
        "failed": ({"status": "failed", "delivery": "sent", "reason": "device_busy"}, "write failed: device_busy"),
    }[outcome]
    installed = Plant(plant()).set_up()
    installed.gateway.results = [result]
    assert message in _change(installed, change)
    assert installed.gateway.log == ["snapshot", "operation"]


def test_the_control_shows_the_next_read_and_never_the_requested_value():
    installed = Plant(plant()).set_up()
    number = installed.control("number", "battery-interface", "storage.operation.set_charge_limit")
    installed.gateway.results = [DONE]
    assert installed.call(lambda: number.async_set_native_value(4500.0)) is None
    assert number.native_value == 3000.0
    installed.gateway.fact("storage.limit.charge_power")["candidates"][0]["value"] = value(
        payload={"unit": "unit.watt", "number": {"coefficient": "44", "exponent10": 2}})
    installed.refresh()
    assert number.native_value == 4400.0


def test_a_limit_that_the_device_no_longer_reports_is_unknown_and_can_still_be_set():
    installed = Plant(plant()).set_up()
    number = installed.control("number", "inverter", "pv.operation.set_active_power_limit")
    release = installed.control("switch", "inverter", "pv.operation.set_active_power_limit")
    installed.gateway.fact("pv.limit.active_power")["candidates"][0]["quality"]["availability"] = "unavailable"
    installed.refresh()
    assert number.available and release.available
    assert number.native_value is None and release.is_on is None
    assert "reports no limit value" in installed.call(release.async_turn_on)
    assert installed.gateway.operations == []
    installed.gateway.results = [DONE]
    assert installed.call(lambda: number.async_set_native_value(100.0)) is None


def test_a_resource_without_the_capability_has_no_control_and_a_lost_one_is_unavailable():
    plan = plant()
    removed = plan["capabilities"].pop(4)
    assert removed["capability"] == "pv.capability.set_export_limit"
    installed = Plant(plan).set_up()
    assert f"number.{_unique_id('pv-system', 'pv.operation.set_export_limit')}" not in installed.entities
    number = installed.control("number", "battery-interface", "storage.operation.set_charge_limit")
    installed.gateway.record["snapshot"]["capabilities"][0]["availability"] = "withdrawn"
    installed.refresh()
    assert not number.available and number.native_value is None
    without = plant()
    without["capabilities"] = without["capabilities"][1:]
    installed.gateway.plan.update(without)
    installed.gateway.record = plant_record(without)
    installed.refresh()
    assert not number.available
    assert "no longer has the capability" in installed.call(lambda: number.async_set_native_value(1.0))
    assert installed.gateway.operations == []


def test_a_capability_that_appears_later_gets_its_control():
    plan = plant()
    later = plan["capabilities"].pop(4)
    installed = Plant(plan).set_up()
    assert len(installed.controls()) == 9
    installed.gateway.plan["capabilities"].append(later)
    installed.gateway.record = plant_record(installed.gateway.plan)
    installed.refresh()
    number = installed.control("number", "pv-system", "pv.operation.set_export_limit")
    assert number.native_max_value == 1e7 and len(installed.controls()) == 10


def _limits(installed: Plant, resource: str, operation: str) -> tuple:
    number = installed.control("number", resource, operation)
    return number.native_min_value, number.native_max_value


def test_a_driver_limit_counts_only_in_the_unit_and_when_every_instance_states_the_same():
    plan = plant()
    first, second = plan["drivers"].values()
    first[0]["max"] = ["unit.kilowatt", 5, 0]
    second.append({"local": "pv.operation.set_active_power_limit", "max": ["unit.watt", 9, 3]})
    second.append({"local": "storage.operation.set_charge_limit", "withdrawn": True, "max": ["unit.watt", 1, 0]})
    installed = Plant(plan).set_up()
    # Another unit leaves the catalog maximum, which this argument does not declare.
    assert _limits(installed, "battery-interface", "storage.operation.set_charge_limit") == (0.0, _UNBOUNDED)
    # Two instances that disagree leave the catalog limits.
    assert _limits(installed, "inverter", "pv.operation.set_active_power_limit") == (0.0, 1e7)


def test_the_charger_current_without_an_installed_maximum_has_the_catalog_maximum():
    plan = plant()
    plan["facts"] = [row for row in plan["facts"] if row["element"] != "evse.limit.configured_current"]
    installed = Plant(plan).set_up()
    assert _limits(installed, "connector", "evse.operation.set_allocated_current") == (0.0, 1000.0)


def test_unread_driver_limits_leave_the_catalog_limits_until_they_are_read():
    installed = Plant(plant())
    installed.gateway.limits_failure = component("graphql").GraphQLRequestError("synthetic")
    installed.set_up()
    charge = ("battery-interface", "storage.operation.set_charge_limit")
    assert _limits(installed, *charge) == (0.0, _UNBOUNDED)
    installed.gateway.limits_failure = None
    installed.refresh()
    assert _limits(installed, *charge) == (0.0, 5000.0)
    installed.gateway.limits_failure = component("graphql").GraphQLTimeoutError("synthetic")
    installed.refresh()
    assert _limits(installed, *charge) == (0.0, 5000.0)


def test_a_ratio_setting_is_shown_in_percent_and_sent_as_a_ratio():
    plan = plant()
    plan["capabilities"].append({"resource": "resource:inverter", "pack": "thermal",
                                 "service": "thermal.service.fan", "capability": "thermal.capability.set_fan_speed"})
    installed = Plant(plan).set_up()
    number = installed.control("number", "inverter", "thermal.operation.set_fan_speed")
    assert (number._attr_native_unit_of_measurement, number.native_max_value) == ("%", 100.0)
    assert number.native_value is None and number._attr_entity_registry_visible_default is False
    installed.gateway.results = [DONE]
    assert installed.call(lambda: number.async_set_native_value(50.0)) is None
    assert installed.gateway.operations[0]["arguments"][0]["value"] == watts("5", -1, "unit.ratio")


def test_a_setting_of_an_existing_heating_entity_gets_no_second_control():
    plan = heating_installation()
    plan["settings"].append({"resource": "resource:heating-circuit-a", "service": "thermal.service.circuit",
                             "capability": "thermal.capability.set_circuit_flow_temperature_maximum"})
    installed = Installation(plan).set_up()
    identities = component("resource_identity")
    for platform in ("select", "switch"):
        asyncio.run(component(platform).async_setup_entry(installed.hass, installed.entry, installed._add(platform)))
    module = component("semantic_setting_entities")
    assert not [e for e in installed.entities.values() if isinstance(e, module.SettingControl)]
    read = installed.runtime.semantic_snapshot_coordinator.data
    assert module.device_settings(installed.runtime, ENTRY, read) == {}
    # Without a native record that names the resource, no existing entity offers the setting.
    unnamed = replace(read, native={})
    offered = module.device_settings(installed.runtime, ENTRY, unnamed)
    assert identities.resource_entity_unique_id(
        ENTRY, "resource:heating-circuit-a", "thermal.operation.set_circuit_flow_temperature_maximum") in offered
