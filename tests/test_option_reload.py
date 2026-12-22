"""Offline execution of production runtime signatures and options listener."""

from __future__ import annotations

import ast
import asyncio
import sys
from copy import deepcopy
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.helianthus import const, entry_services, entry_setup
from custom_components.helianthus.entry_cleanup import EntryResources

COMPONENT = Path(entry_setup.__file__).parent
FAMILIES = ("pv", "storage", "evse")


def entry(options=None, data=None, entry_id="synthetic-primary"):
    listeners = []

    def register(listener):
        listeners.append(listener)
        return lambda: listeners.remove(listener)

    return SimpleNamespace(
        options=deepcopy(options or {}), data=deepcopy(data or {}),
        entry_id=entry_id, add_update_listener=register, listeners=listeners,
    )


@pytest.fixture(autouse=True)
def family_signatures(monkeypatch):
    """Serve each family's shipped option signature without its Home Assistant imports."""
    for family in FAMILIES:
        name = f"{family}_m2m_option_signature"
        family_tree = ast.parse((COMPONENT / f"{family}_m2m.py").read_text())
        signature = next(n for n in family_tree.body
                         if isinstance(n, ast.FunctionDef) and n.name == name)
        namespace = dict(vars(const))
        module = ast.Module(body=[
            ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
            signature,
        ], type_ignores=[])
        exec(compile(ast.fix_missing_locations(module), f"{family}_m2m.py", "exec"), namespace)
        stub = ModuleType(f"custom_components.helianthus.{family}_m2m")
        setattr(stub, name, namespace[name])
        monkeypatch.setitem(sys.modules, stub.__name__, stub)


class _Unset:
    """A phase result whose every field is absent; publication reads ``None``."""

    def __getattr__(self, name):
        return None


def install(hass, configured):
    """Publish through the shipped setup functions, then add the shipped listener."""
    admin = (SimpleNamespace(lifecycle=SimpleNamespace(action_broker=None)), None, False)
    unset = _Unset()
    resources = EntryResources(configured.entry_id)
    entry_setup.publish_entry_runtime(
        configured, connection=unset, coordinators=unset, gateway_devices=unset,
        identities=unset, reconciliation=SimpleNamespace(admission={}), listeners=unset,
        services=entry_services.service_boundaries(
            configured, admin, entry_services.M2MBoundaries(pv=None, storage=None, evse=None)),
        resources=resources,
    )
    entry_services.register_option_reload_listener(configured, resources=resources)
    assert len(configured.listeners) == 1
    return configured.runtime_data.services


def harness(options=None, data=None, entry_id="synthetic-primary"):
    hass = SimpleNamespace(data={}, config_entries=SimpleNamespace(async_reload=AsyncMock()))
    configured = entry(options, data, entry_id)
    runtime = install(hass, configured)
    return hass, configured, runtime


def invoke(hass, owner, updated=None, *, reload=False):
    target = updated if updated is not None else owner
    hass.config_entries.async_reload.reset_mock()
    before = deepcopy(hass.data)
    runtime = getattr(target, "runtime_data", None)
    services = getattr(runtime, "services", None)
    asyncio.run(asyncio.wait_for(owner.listeners[0](hass, target), timeout=5))
    assert getattr(target, "runtime_data", None) is runtime
    assert getattr(runtime, "services", None) is services
    if reload:
        hass.config_entries.async_reload.assert_awaited_once_with(target.entry_id)
        assert hass.config_entries.async_reload.call_count == 1
    else:
        hass.config_entries.async_reload.assert_not_called()
    assert hass.data == before


@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("field", ["enabled", "endpoint", "asset_ref", "ca_cert_file",
                                   "client_cert_file", "client_key_file", "scan_interval"])
def test_existing_family_signature_fields_still_reload(family, field):
    # Synthetic option tokens exercise comparison only; no transport is created.
    fields = ["enabled", "endpoint", "asset_ref", "ca_cert_file",
              "client_cert_file", "client_key_file"]
    options = {"scan_interval": 41}
    options.update({f"{family}_m2m_{name}": f"synthetic-{name}" for name in fields})
    hass, configured, runtime = harness(options)
    expected = (41, *(f"synthetic-{name}" for name in fields))
    assert getattr(runtime, f"{family}_m2m_option_signature") == expected
    key = "scan_interval" if field == "scan_interval" else f"{family}_m2m_{field}"
    configured.options[key] = 43 if field == "scan_interval" else "synthetic-changed"
    invoke(hass, configured, reload=True)


def test_an_unrelated_option_does_not_reload():
    hass, configured, _ = harness({"scan_interval": 41})
    configured.options["unrelated_synthetic_setting"] = True
    invoke(hass, configured)


def test_combined_changes_issue_only_one_reload():
    hass, configured, _ = harness()
    configured.options.update({"pv_m2m_enabled": True, "storage_m2m_enabled": True, "evse_m2m_enabled": True})
    invoke(hass, configured, reload=True)


def test_updated_entry_controls_runtime_lookup_and_reload_target():
    hass, owner, _ = harness({"scan_interval": 41})
    other = entry({"scan_interval": 42}, entry_id="synthetic-other")
    install(hass, other)
    other.options["scan_interval"] = 43
    invoke(hass, owner, other, reload=True)
    invoke(hass, owner)
    # The other entry's unchanged state is inert even if the owner changed.
    other.options["scan_interval"] = 42
    owner.options["scan_interval"] = 44
    invoke(hass, owner, other)


@pytest.mark.parametrize("runtime", [None, [], "not-runtime"])
def test_missing_or_unloaded_runtime_is_inert(runtime):
    hass, configured, _ = harness({"scan_interval": 41})
    configured.options["scan_interval"] = 43
    configured.runtime_data = runtime
    invoke(hass, configured)
    del configured.runtime_data
    invoke(hass, configured)
