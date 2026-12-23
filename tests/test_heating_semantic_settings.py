"""Zone mode, quick veto and hot-water target temperature use the shared operations and graph facts."""

from __future__ import annotations

import asyncio

import pytest

from test_semantic_operations import DONE, OUTCOMES, quantity
from test_thermal_lens_entities import (
    CLIMATE, ENTRY, WATER, Installation, _conflicting, _stale, component, heating_record, installation,
    isolated_home_assistant,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("isolated_home_assistant")

ZONE = "resource:heating-zone-a"
OTHER_ZONE = "resource:heating-zone-b"
HOT_WATER = "resource:heating-hot-water"
MODE_ADDR, VETO_TEMP_ADDR, VETO_DURATION_ADDR, DHW_TEMP_ADDR = 0x06, 0x08, 0x26, 0x04
HOLIDAY_ADDRS = [0x04, 0x05, 0x21, 0x20, 0x03]
CAPABILITIES = {
    "zone_mode": ("thermal.service.zone", "thermal.capability.set_zone_mode", ZONE),
    "hold": ("thermal.service.zone", "thermal.capability.set_hold", ZONE),
    "dhw_temperature": ("thermal.service.dhw", "thermal.capability.set_dhw_temperature", HOT_WATER),
}


def symbol(element: str, token: str) -> dict:
    return {"kind": "symbol", "symbol": {"namespace": element, "token": token, "known": True}}


def seconds(coefficient: str, exponent: int) -> dict:
    return {"kind": "quantity", "quantity": {"unit": "unit.second", "number": {
        "coefficient": coefficient, "exponent10": exponent}}}


def argument(name: str, value: dict) -> dict:
    return {"id": name, "value": value}


def hold(state: str, *parameters: dict) -> list[dict]:
    """Return the arguments of a hold request, in the order of their IDs."""
    return [*parameters, argument("thermal.hold.state", symbol("thermal.hold.state", state))]


def duration(value: dict) -> dict:
    return argument("thermal.hold.duration", value)


def setpoint(value: dict) -> dict:
    return argument("thermal.hold.setpoint", value)


ZONE_OFF = [argument("thermal.mode.zone", symbol("thermal.mode.zone", "off"))]
ZONE_AUTO = [argument("thermal.mode.zone", symbol("thermal.mode.zone", "auto"))]


def _fact(element: str, resource: str, dimension: str = "zone", **reading) -> dict:
    return {"element": element, "dimension": f"thermal.dimension.{dimension}", "resource": resource, **reading}


def heating(*, veto: str | None = "off", preset: str = "schedule", veto_duration: bool = True,
            capabilities: tuple[str, ...] = tuple(CAPABILITIES)) -> dict:
    """Return the installation whose zone and hot water offer the named capabilities."""
    plan = installation()
    if veto is not None:
        plan["facts"].append(_fact("thermal.hold.state", ZONE, symbol=veto))
        plan["facts"].append(_fact("thermal.hold.setpoint", ZONE, quantity={
            "unit": "unit.kelvin", "number": {"coefficient": "29615", "exponent10": -2}}))
        if veto_duration:
            plan["facts"].append(_fact("thermal.hold.duration", ZONE, quantity={
                "unit": "unit.second", "number": {"coefficient": "72", "exponent10": 2}}))
    plan["settings"] += [dict(zip(("service", "capability", "resource"), CAPABILITIES[name])) for name in capabilities]
    plan["native"]["zones"][0]["config"]["preset"] = preset
    return plan


def running(**options) -> dict:
    return heating(veto="on", preset="quickveto", **options)


def installed(plan: dict) -> Installation:
    built = Installation(plan).set_up()
    built.gateway.results = [DONE, DONE]
    built.gateway.log.clear()
    return built


def act(built: Installation, key: str, method: str, *args, **kwargs) -> str | None:
    """Run one action of an entity and return the reported error, if any."""
    error = component("water_heater").HomeAssistantError
    try:
        asyncio.run(asyncio.wait_for(getattr(built.entity(key), method)(*args, **kwargs), 5))
    except error as exc:
        return str(exc)
    return None


def sent(built: Installation) -> list[tuple[str, list]]:
    return [(row["operation"]["id"], row["arguments"]) for row in built.gateway.operations]


def written(built: Installation) -> list[int]:
    assert {method for method, _ in built.gateway.driver_calls} <= {"invoke"}
    return [arguments["params"]["addr"] for _, arguments in built.gateway.driver_calls]


# Setting: installation, action, capability, operation, arguments, driver registers.
SETTINGS = {
    "zone_mode_off": (heating, (CLIMATE, "async_set_hvac_mode", "off"), "zone_mode",
                      "thermal.operation.set_zone_mode", ZONE_OFF, [MODE_ADDR]),
    "zone_mode_auto": (heating, (CLIMATE, "async_set_hvac_mode", "auto"), "zone_mode",
                       "thermal.operation.set_zone_mode", ZONE_AUTO, [MODE_ADDR]),
    "schedule_preset": (heating, (CLIMATE, "async_set_preset_mode", "schedule"), "zone_mode",
                        "thermal.operation.set_zone_mode", ZONE_AUTO, [MODE_ADDR]),
    "quick_veto_start": (heating, (CLIMATE, "async_set_preset_mode", "quickveto"), "hold",
                         "thermal.operation.set_hold",
                         hold("on", duration(seconds("108", 2)), setpoint(quantity("29315", -2))),
                         [VETO_TEMP_ADDR, VETO_DURATION_ADDR]),
    "quick_veto_temperature": (running, (CLIMATE, "async_set_temperature"), "hold",
                               "thermal.operation.set_hold", hold("on", setpoint(quantity("29565", -2))),
                               [VETO_TEMP_ADDR]),
    "dhw_temperature": (heating, (WATER, "async_set_temperature"), "dhw_temperature",
                        "thermal.operation.set_dhw_temperature",
                        [argument("thermal.setpoint.dhw_temperature_setpoint", quantity("32315", -2))],
                        [DHW_TEMP_ADDR]),
}
TEMPERATURES = {"quick_veto_temperature": 22.5, "dhw_temperature": 50.0}
ALL = pytest.mark.parametrize("setting", SETTINGS)


def change(built: Installation, setting: str) -> str | None:
    action = SETTINGS[setting][1]
    return act(built, *action, **({"temperature": TEMPERATURES[setting]} if setting in TEMPERATURES else {}))


@ALL
def test_a_setting_with_its_capability_sends_one_operation_and_no_driver_method(setting):
    make, _, capability, operation, arguments, _ = SETTINGS[setting]
    built = installed(make())
    assert change(built, setting) is None
    assert built.gateway.log[:2] == ["snapshot", "operation"]
    assert sent(built) == [(operation, arguments)]
    row = list(CAPABILITIES).index(capability) + 3
    assert built.gateway.operations[0]["capability_instance_id"] == f"capability:{row}"
    assert written(built) == []


@ALL
def test_a_setting_without_its_capability_uses_the_driver_method(setting):
    make, _, capability, _, _, registers = SETTINGS[setting]
    built = installed(make(capabilities=tuple(name for name in CAPABILITIES if name != capability)))
    assert change(built, setting) is None
    assert sent(built) == [] and written(built) == registers


@ALL
def test_a_capability_of_another_resource_is_not_used(setting):
    make, _, _, _, _, registers = SETTINGS[setting]
    plan = make()
    for row in plan["settings"]:
        row["resource"] = OTHER_ZONE
    built = installed(plan)
    assert change(built, setting) is None
    assert sent(built) == [] and written(built) == registers


@ALL
@pytest.mark.parametrize("outcome", OUTCOMES)
def test_no_driver_method_follows_an_operation_that_confirms_nothing(setting, outcome):
    make, message = SETTINGS[setting][0], OUTCOMES[outcome][1]
    built = installed(make())
    built.gateway.results = [OUTCOMES[outcome][0]()]
    assert message in change(built, setting)
    assert len(built.gateway.operations) == 1 and written(built) == []


@pytest.mark.parametrize("method, chosen", [
    ("async_set_hvac_mode", "heat"), ("async_set_hvac_mode", "cool"), ("async_set_hvac_mode", "heat_cool"),
    ("async_set_preset_mode", "manual"),
])
def test_a_mode_without_a_word_in_the_graph_is_written_by_the_driver_without_a_read(method, chosen):
    built = installed(heating())
    assert act(built, CLIMATE, method, chosen) is None
    assert sent(built) == [] and written(built) == [MODE_ADDR]
    assert built.gateway.log[0] == "driver"


def test_a_quick_veto_without_a_duration_in_the_graph_sends_none():
    built = installed(heating(veto_duration=False))
    assert act(built, CLIMATE, "async_set_preset_mode", "quickveto") is None
    assert sent(built) == [("thermal.operation.set_hold", hold("on", setpoint(quantity("29315", -2))))]


def test_a_revision_conflict_sends_the_hold_again_with_the_same_arguments():
    built = installed(heating())
    built.gateway.results = [{"status": "failed", "delivery": "not_sent", "reason": "revision_conflict"}, DONE]
    assert act(built, CLIMATE, "async_set_preset_mode", "quickveto") is None
    first, second = built.gateway.operations
    assert first["arguments"] == second["arguments"] and len(first["arguments"]) == 3
    assert written(built) == []


END_VETO = ("thermal.operation.set_hold", hold("off"))
MODE_AUTO = ("thermal.operation.set_zone_mode", ZONE_AUTO)
# Preset chosen during a quick veto: capabilities, operations, driver registers.
ENDINGS = {
    "schedule": ("schedule", ("zone_mode", "hold"), [MODE_AUTO, END_VETO], []),
    "schedule_with_driver_mode": ("schedule", ("hold",), [END_VETO], [MODE_ADDR]),
    "schedule_without_hold": ("schedule", ("zone_mode",), [MODE_AUTO], []),
    "schedule_without_any": ("schedule", (), [], [MODE_ADDR]),
    "manual": ("manual", ("zone_mode", "hold"), [END_VETO], [MODE_ADDR]),
    "manual_without_hold": ("manual", ("zone_mode",), [], [MODE_ADDR]),
}


@pytest.mark.parametrize("case", ENDINGS)
def test_leaving_a_quick_veto_ends_it_and_no_driver_method_follows_an_operation(case):
    preset, capabilities, operations, registers = ENDINGS[case]
    built = installed(running(capabilities=capabilities))
    assert act(built, CLIMATE, "async_set_preset_mode", preset) is None
    assert sent(built) == operations and written(built) == registers
    calls = [entry for entry in built.gateway.log if entry != "snapshot"]
    assert calls == ["driver"] * len(registers) + ["operation"] * len(operations)


def test_a_refused_mode_stops_before_the_quick_veto_is_ended():
    built = installed(running())
    built.gateway.results = [OUTCOMES["failed"][0]()]
    assert "write failed" in act(built, CLIMATE, "async_set_preset_mode", "schedule")
    assert sent(built) == [MODE_AUTO] and written(built) == []


@pytest.mark.parametrize("preset", ["schedule", "manual"])
def test_a_refused_end_of_a_quick_veto_is_followed_by_no_driver_method(preset):
    built = installed(running())
    mode_operations = 1 if preset == "schedule" else 0
    built.gateway.results = [DONE] * mode_operations + [OUTCOMES["failed"][0]()]
    assert "write failed" in act(built, CLIMATE, "async_set_preset_mode", preset)
    assert built.gateway.log[-1] == "operation" and built.gateway.operations[-1]["arguments"] == hold("off")
    assert written(built) == ([] if mode_operations else [MODE_ADDR])


def test_a_mode_change_by_hvac_mode_leaves_the_quick_veto():
    built = installed(running())
    assert act(built, CLIMATE, "async_set_hvac_mode", "off") is None
    assert sent(built) == [("thermal.operation.set_zone_mode", ZONE_OFF)]


@pytest.mark.parametrize("preset", ["schedule", "manual"])
def test_a_holiday_is_cancelled_by_the_driver_before_the_mode_is_set(preset):
    plan = heating(preset="away")
    plan["native"]["zones"][0]["config"]["zone_holiday_start_date"] = "2026-01-02"
    built = installed(plan)
    assert act(built, CLIMATE, "async_set_preset_mode", preset) is None
    registers = [0x03, 0x04] + ([MODE_ADDR] if preset == "manual" else [])
    assert written(built) == registers
    calls = [entry for entry in built.gateway.log if entry != "snapshot"]
    assert calls == ["driver"] * len(registers) + ["operation"] * (preset == "schedule")


def test_a_holiday_is_written_by_the_driver():
    built = installed(heating())
    assert act(built, CLIMATE, "async_set_preset_mode", "away") is None
    assert sent(built) == [] and written(built) == HOLIDAY_ADDRS


@ALL
def test_an_untrusted_admission_blocks_the_setting(setting):
    built = installed(SETTINGS[setting][0]())
    built.coordinators["status_coordinator"].data["admission"] = {"trusted": False}
    assert change(built, setting)
    assert sent(built) == [] and written(built) == []


def shape(built: Installation) -> dict:
    """Return what Home Assistant shows of the two entities apart from their readings."""
    climate, water = built.entity(CLIMATE), built.entity(WATER)
    limits = ("min_temp", "max_temp", "target_temperature_step", "precision")
    return {
        "unique_ids": (climate._attr_unique_id, water._attr_unique_id),
        "modes": (climate.hvac_modes, water.operation_list), "presets": climate.preset_modes,
        "features": (climate._attr_supported_features, water._attr_supported_features),
        "limits": [getattr(entity, prefix + name, None) for entity in (climate, water)
                   for name in limits for prefix in ("", "_attr_")],
    }


def test_identities_modes_presets_and_steps_do_not_change():
    before = shape(Installation(installation()).set_up(attach=False))
    assert before["unique_ids"] == (f"{ENTRY}-zone-zone-1", f"{ENTRY}-dhw")
    assert before["modes"] == (["off", "auto", "heat"], ["off", "auto", "manual"])
    assert before["presets"] == ["schedule", "manual", "quickveto", "away"]
    assert before["limits"] == [None] * 16
    assert shape(installed(running())) == before


def quick_veto(climate) -> dict:
    attributes = climate.extra_state_attributes
    return {name: attributes[name] for name in attributes if name.startswith("quick_veto")}


def test_the_thermostat_shows_the_quick_veto_of_the_graph():
    climate = installed(heating(veto="on")).entity(CLIMATE)
    assert climate.preset_mode == "quickveto"
    assert quick_veto(climate) == {
        "quick_veto": True, "quick_veto_setpoint_c": 23.0, "quick_veto_duration_h": 2.0}


@pytest.mark.parametrize("mode, preset", [("auto", "schedule"), ("heat", "manual")])
def test_a_quick_veto_that_the_graph_reports_as_ended_is_not_shown(mode, preset):
    plan = heating(veto="off", preset="quickveto")
    plan["facts"] = [row for row in plan["facts"] if row["element"] != "thermal.mode.zone"]
    plan["native"]["zones"][0]["config"]["operating_mode"] = mode
    built = installed(plan)
    climate = built.entity(CLIMATE)
    assert climate.preset_mode == preset and quick_veto(climate)["quick_veto"] is False
    # The setting follows: the temperature is the manual setpoint again.
    assert act(built, CLIMATE, "async_set_temperature", temperature=21.0) is None
    assert written(built) == [] and sent(built)[0][0] == "thermal.operation.set_temperature"


def test_without_a_quick_veto_fact_the_driver_quick_veto_is_shown():
    plan = heating(veto=None, preset="quickveto")
    plan["native"]["zones"][0]["config"].update(
        quick_veto=True, zone_room_temperature_setpoint_at_quick_veto=19.0, zone_quick_veto_time=1.5)
    climate = installed(plan).entity(CLIMATE)
    assert climate.preset_mode == "quickveto"
    assert quick_veto(climate) == {
        "quick_veto": True, "quick_veto_setpoint_c": 19.0, "quick_veto_duration_h": 1.5}


@pytest.mark.parametrize("refuse", [_stale, _conflicting])
@pytest.mark.parametrize("preset, shown", [("quickveto", None), ("away", "away")])
def test_a_refused_quick_veto_fact_shows_no_quick_veto_and_keeps_the_thermostat(refuse, preset, shown):
    plan = running()
    plan["native"]["zones"][0]["config"].update(preset=preset, quick_veto=True)
    built = installed(plan)
    refuse(*built.gateway.fact("thermal.hold.state"))
    built.refresh()
    climate = built.entity(CLIMATE)
    assert climate.available and climate.preset_mode == shown and "quick_veto" not in climate.extra_state_attributes
    # A write still goes where the driver says the zone is.
    assert act(built, CLIMATE, "async_set_temperature", temperature=21.0) is None
    expected = "thermal.operation.set_hold" if preset == "quickveto" else "thermal.operation.set_temperature"
    assert [operation for operation, _ in sent(built)] == [expected] and written(built) == []


def _with_mode(token: str) -> dict:
    plan = heating()
    next(row for row in plan["facts"] if row["element"] == "thermal.mode.zone")["symbol"] = token
    return plan


@pytest.mark.parametrize("token, shown", [("off", "off"), ("auto", "auto"), ("comfort", "heat")])
def test_the_thermostat_shows_the_zone_mode_of_the_graph(token, shown):
    plan = _with_mode(token)
    plan["native"]["zones"][0]["config"]["operating_mode"] = "heat"
    assert installed(plan).entity(CLIMATE).hvac_mode == shown


@pytest.mark.parametrize("key, element, member", [
    (CLIMATE, "thermal.mode.zone", "hvac_mode"),
    (WATER, "thermal.setpoint.dhw_temperature_setpoint", "target_temperature"),
])
def test_a_refused_mode_or_target_fact_makes_its_entity_unavailable(key, element, member):
    built = installed(heating())
    _stale(*built.gateway.fact(element))
    built.refresh()
    assert getattr(built.entity(key), member) is None and not built.entity(key).available
    built.gateway.record = heating_record(built.plan)
    built.refresh()
    assert built.entity(key).available


def test_the_water_heater_shows_the_target_temperature_of_the_graph():
    plan = heating()
    plan["native"]["dhw"]["config"]["dhw_temperature_setpoint"] = 45.0
    assert installed(plan).entity(WATER).target_temperature == 55.0
    plan["facts"] = [row for row in plan["facts"]
                     if row["element"] != "thermal.setpoint.dhw_temperature_setpoint"]
    assert installed(plan).entity(WATER).target_temperature == 45.0


@pytest.mark.parametrize("key, method, value", [
    (CLIMATE, "async_set_hvac_mode", "heat"), (WATER, "async_set_temperature", None),
])
def test_a_driver_write_of_a_shown_value_reads_the_graph_again(key, method, value):
    built = installed(heating(capabilities=()))
    kwargs = {} if value else {"temperature": 50.0}
    assert act(built, key, method, *([value] if value else []), **kwargs) is None
    assert "snapshot" in built.gateway.log[built.gateway.log.index("driver") + 1:]


def test_the_quick_veto_facts_of_a_shown_zone_get_no_shared_sensor():
    built = installed(running())
    assert not [key for key in built.entities if "thermal.hold" in key or "thermal%2Ehold" in key]
