"""Options-flow tests for the disabled-by-default PV M2M consumer."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys

import pytest
from types import ModuleType, SimpleNamespace

from runtime_fixtures import attach_runtime


def _ensure_options_flow_stubs() -> None:
    voluptuous_module = sys.modules.setdefault("voluptuous", ModuleType("voluptuous"))
    voluptuous_module.Schema = lambda value: value
    voluptuous_module.Required = lambda key, default=None: key
    voluptuous_module.Optional = lambda key, default=None: key

    homeassistant_module = sys.modules.setdefault(
        "homeassistant", ModuleType("homeassistant")
    )
    config_entries_module = sys.modules.setdefault(
        "homeassistant.config_entries", ModuleType("homeassistant.config_entries")
    )
    setattr(homeassistant_module, "config_entries", config_entries_module)
    helpers_module = sys.modules.setdefault(
        "homeassistant.helpers", ModuleType("homeassistant.helpers")
    )
    update_coordinator_module = sys.modules.setdefault(
        "homeassistant.helpers.update_coordinator",
        ModuleType("homeassistant.helpers.update_coordinator"),
    )
    if not hasattr(update_coordinator_module, "DataUpdateCoordinator"):
        class _DataUpdateCoordinator:
            @classmethod
            def __class_getitem__(cls, _item):  # noqa: ANN202
                return cls

        update_coordinator_module.DataUpdateCoordinator = _DataUpdateCoordinator
    setattr(homeassistant_module, "helpers", helpers_module)

    if not hasattr(config_entries_module, "OptionsFlow"):
        class _OptionsFlow:
            def async_create_entry(self, *, title: str, data: dict) -> dict:
                return {"type": "create_entry", "title": title, "data": data}

            def async_show_form(self, **kwargs):  # noqa: ANN003, ANN202
                return {"type": "form", **kwargs}

            def async_show_menu(self, **kwargs):  # noqa: ANN003, ANN202
                return {"type": "menu", **kwargs}

        config_entries_module.OptionsFlow = _OptionsFlow
    if not hasattr(config_entries_module, "ConfigEntry"):
        config_entries_module.ConfigEntry = object
    config_entries_module.FlowResult = dict

    const_module = sys.modules.setdefault(
        "homeassistant.const", ModuleType("homeassistant.const")
    )
    const_module.CONF_SCAN_INTERVAL = "scan_interval"


_ensure_options_flow_stubs()

from custom_components.helianthus.const import (
    CONF_PV_M2M_ASSET_REF,
    CONF_PV_M2M_CA_CERT_FILE,
    CONF_PV_M2M_CLIENT_CERT_FILE,
    CONF_PV_M2M_CLIENT_KEY_FILE,
    CONF_PV_M2M_DESCRIPTORS,
    CONF_PV_M2M_ENABLED,
    CONF_PV_M2M_ENDPOINT,
    CONF_STORAGE_M2M_ASSET_REF,
    CONF_STORAGE_M2M_CA_CERT_FILE,
    CONF_STORAGE_M2M_CLIENT_CERT_FILE,
    CONF_STORAGE_M2M_CLIENT_KEY_FILE,
    CONF_STORAGE_M2M_ENABLED,
    CONF_STORAGE_M2M_ENDPOINT,
    CONF_EVSE_M2M_ASSET_REF,
    CONF_EVSE_M2M_CA_CERT_FILE,
    CONF_EVSE_M2M_CLIENT_CERT_FILE,
    CONF_EVSE_M2M_CLIENT_KEY_FILE,
    CONF_EVSE_M2M_DESCRIPTORS,
    CONF_EVSE_M2M_ENABLED,
    CONF_EVSE_M2M_ENDPOINT,
)
from custom_components.helianthus.options_flow import HelianthusOptionsFlow


def _complete_options() -> dict:
    return {
        "scan_interval": 30,
        "use_subscriptions": True,
        "zone_schedule_helpers": "",
        "dhw_schedule_helper": "",
        CONF_PV_M2M_ENABLED: True,
        CONF_PV_M2M_ENDPOINT: "https://pv.example.test/graphql/m2m/v1",
        CONF_PV_M2M_ASSET_REF: "pv-asset-01",
        CONF_PV_M2M_CA_CERT_FILE: "/config/pki/ca.pem",
        CONF_PV_M2M_CLIENT_CERT_FILE: "/config/pki/client.pem",
        CONF_PV_M2M_CLIENT_KEY_FILE: "/config/pki/client.key",
    }


def _complete_evse_options() -> dict:
    return {
        CONF_EVSE_M2M_ENABLED: True,
        CONF_EVSE_M2M_ENDPOINT: "https://evse.example.test/graphql/m2m/v1",
        CONF_EVSE_M2M_ASSET_REF: "asset:tesla-wc3-a",
        CONF_EVSE_M2M_CA_CERT_FILE: "/config/pki/ca.pem",
        CONF_EVSE_M2M_CLIENT_CERT_FILE: "/config/pki/client.pem",
        CONF_EVSE_M2M_CLIENT_KEY_FILE: "/config/pki/client.key",
    }


def test_options_form_contains_dedicated_mtls_file_reference_fields() -> None:
    flow = HelianthusOptionsFlow(SimpleNamespace(options={}))
    result = asyncio.run(flow.async_step_settings())
    schema = result["data_schema"]
    assert {
        CONF_PV_M2M_ENABLED,
        CONF_PV_M2M_ENDPOINT,
        CONF_PV_M2M_ASSET_REF,
        CONF_PV_M2M_CA_CERT_FILE,
        CONF_PV_M2M_CLIENT_CERT_FILE,
        CONF_PV_M2M_CLIENT_KEY_FILE,
    }.issubset(schema)
    assert CONF_PV_M2M_DESCRIPTORS not in schema


def test_options_form_contains_all_six_evse_mtls_fields() -> None:
    flow = HelianthusOptionsFlow(SimpleNamespace(options={}))
    result = asyncio.run(flow.async_step_settings())
    schema = result["data_schema"]
    assert {
        CONF_EVSE_M2M_ENABLED,
        CONF_EVSE_M2M_ENDPOINT,
        CONF_EVSE_M2M_ASSET_REF,
        CONF_EVSE_M2M_CA_CERT_FILE,
        CONF_EVSE_M2M_CLIENT_CERT_FILE,
        CONF_EVSE_M2M_CLIENT_KEY_FILE,
    }.issubset(schema)
    assert CONF_EVSE_M2M_DESCRIPTORS not in schema


def test_evse_options_reject_invalid_url_ports() -> None:
    for endpoint in (
        "https://evse.example.test:bad/graphql/m2m/v1",
        "https://evse.example.test:99999/graphql/m2m/v1",
    ):
        invalid = _complete_evse_options()
        invalid[CONF_EVSE_M2M_ENDPOINT] = endpoint
        result = asyncio.run(
            HelianthusOptionsFlow(SimpleNamespace(options={})).async_step_settings(
                invalid
            )
        )
        assert result["type"] == "form"
        assert result["errors"] == {"base": "semantic_m2m_invalid"}


def test_enabled_options_require_https_and_a_complete_configured_client_pair() -> None:
    flow = HelianthusOptionsFlow(SimpleNamespace(options={}))
    invalid = _complete_options()
    invalid[CONF_PV_M2M_ENDPOINT] = "http://pv.example.test/graphql/m2m/v1"
    result = asyncio.run(flow.async_step_settings(invalid))
    assert result["type"] == "form"
    assert result["errors"] == {"base": "pv_m2m_invalid"}

    invalid = _complete_options()
    invalid[CONF_PV_M2M_CLIENT_KEY_FILE] = ""
    result = asyncio.run(flow.async_step_settings(invalid))
    assert result["type"] == "form"
    assert result["errors"] == {"base": "pv_m2m_invalid"}


def test_valid_options_store_paths_not_certificate_or_key_bytes() -> None:
    flow = HelianthusOptionsFlow(SimpleNamespace(options={}))
    result = asyncio.run(flow.async_step_settings(_complete_options()))
    assert result["type"] == "create_entry"
    data = result["data"]
    assert data[CONF_PV_M2M_CLIENT_KEY_FILE] == "/config/pki/client.key"
    assert data[CONF_PV_M2M_CLIENT_CERT_FILE] == "/config/pki/client.pem"
    assert data[CONF_PV_M2M_CA_CERT_FILE] == "/config/pki/ca.pem"
    rendered = repr(data).lower()
    assert "-----begin" not in rendered
    assert "private key-----" not in rendered


def test_storage_asset_reference_is_not_normalized_by_options_flow() -> None:
    flow = HelianthusOptionsFlow(SimpleNamespace(options={}))
    invalid = _complete_options()
    invalid.update(
        {
            CONF_STORAGE_M2M_ENABLED: True,
            CONF_STORAGE_M2M_ENDPOINT: "https://storage.example.test/graphql/m2m/v1",
            CONF_STORAGE_M2M_ASSET_REF: " asset:growatt-bms-a ",
            CONF_STORAGE_M2M_CA_CERT_FILE: "/config/pki/ca.pem",
            CONF_STORAGE_M2M_CLIENT_CERT_FILE: "/config/pki/client.pem",
            CONF_STORAGE_M2M_CLIENT_KEY_FILE: "/config/pki/client.key",
        }
    )

    result = asyncio.run(flow.async_step_settings(invalid))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "semantic_m2m_invalid"}


def test_disabled_options_still_reject_inline_key_material() -> None:
    flow = HelianthusOptionsFlow(SimpleNamespace(options={}))
    invalid = _complete_options()
    invalid[CONF_PV_M2M_ENABLED] = False
    invalid[CONF_PV_M2M_CLIENT_KEY_FILE] = (
        "-----BEGIN PRIVATE KEY-----\nnot-a-file-reference"
    )
    result = asyncio.run(flow.async_step_settings(invalid))
    assert result["type"] == "form"
    assert result["errors"] == {"base": "pv_m2m_invalid"}


def test_options_submission_preserves_hidden_restart_descriptors() -> None:
    stored = {
        "schema_version": 1,
        "asset_ref": "pv-asset-01",
        "descriptors": [
            {
                "fact_id": "pv.ac.power.active",
                "dimension": {"scope": "total"},
                "unique_id": "entry-1-pv-published",
            }
        ],
    }
    flow = HelianthusOptionsFlow(
        SimpleNamespace(options={CONF_PV_M2M_DESCRIPTORS: stored})
    )
    result = asyncio.run(flow.async_step_settings(_complete_options()))
    assert result["data"][CONF_PV_M2M_DESCRIPTORS] == stored


def test_strings_describe_only_dedicated_m2m_configuration_fields() -> None:
    strings = json.loads(
        (Path(__file__).parents[1] / "custom_components/helianthus/strings.json").read_text(
            encoding="utf-8"
        )
    )
    data = strings["options"]["step"]["settings"]["data"]
    assert data[CONF_PV_M2M_ENABLED] == "Enable SemReg PV"
    assert data[CONF_PV_M2M_ENDPOINT] == "PV M2M HTTPS endpoint"
    assert data[CONF_PV_M2M_ASSET_REF] == "PV asset reference"
    assert "certificate" in data[CONF_PV_M2M_CLIENT_CERT_FILE].lower()
    assert "key file" in data[CONF_PV_M2M_CLIENT_KEY_FILE].lower()
    assert CONF_PV_M2M_DESCRIPTORS not in data


def test_strings_label_all_evse_options_without_exposing_descriptor_store() -> None:
    strings = json.loads(
        (Path(__file__).parents[1] / "custom_components/helianthus/strings.json").read_text(
            encoding="utf-8"
        )
    )
    data = strings["options"]["step"]["settings"]["data"]
    assert data[CONF_EVSE_M2M_ENABLED] == "Enable SemReg EVSE current limits"
    assert data[CONF_EVSE_M2M_ENDPOINT] == "EVSE M2M HTTPS endpoint"
    assert data[CONF_EVSE_M2M_ASSET_REF] == "EVSE asset reference"
    assert "ca certificate" in data[CONF_EVSE_M2M_CA_CERT_FILE].lower()
    assert "client certificate" in data[CONF_EVSE_M2M_CLIENT_CERT_FILE].lower()
    assert "client key" in data[CONF_EVSE_M2M_CLIENT_KEY_FILE].lower()
    assert CONF_EVSE_M2M_DESCRIPTORS not in data


def test_options_entry_is_a_native_menu_with_settings_and_ephemeral_pairing() -> None:
    flow = HelianthusOptionsFlow(SimpleNamespace(options={}))
    result = asyncio.run(flow.async_step_init())
    assert result == {
        "type": "menu",
        "step_id": "init",
        "menu_options": ["settings", "eebus_pairing"],
    }


def test_owned_pairing_action_is_resumable_from_status_and_transient_poll_error() -> None:
    from custom_components.helianthus.eebus_admin import EEBusAdminV1Error

    class Controller:
        has_active_action = True

        def __init__(self) -> None:
            self.polls = 0

        async def async_refresh_status(self) -> dict:
            return {
                "readiness": {
                    "process_readiness": "READY",
                    "eebus_readiness": "READY",
                },
                "pairing_window": "open",
                "trusted_count": 0,
                "connected_count": 0,
                "discovered_count": 0,
                "candidate_count": 0,
            }

        async def async_poll_active_action(self, **_kwargs):  # noqa: ANN202
            self.polls += 1
            if self.polls == 1:
                raise EEBusAdminV1Error("admin_boundary_unavailable")
            self.has_active_action = False
            return {
                "action_id": "a" * 64,
                "kind": "connect",
                "state": "terminal",
                "outcome": "connection_completed",
                "retryable": False,
                "expiry": "2026-08-15T12:00:00Z",
            }

    flow = HelianthusOptionsFlow(SimpleNamespace(options={}))
    controller = Controller()
    flow._eebus_controller = controller

    status = asyncio.run(flow.async_step_eebus_pairing())
    assert "eebus_action" in status["menu_options"]

    first = asyncio.run(flow.async_step_eebus_action())
    assert first["step_id"] == "eebus_action"
    assert first["errors"] == {"base": "admin_boundary_unavailable"}
    assert controller.has_active_action is True

    resumed = asyncio.run(flow.async_step_eebus_action({}))
    assert resumed["step_id"] == "eebus_connection_completed"
    assert resumed["errors"] == {}
    assert controller.has_active_action is False

    strings = json.loads(
        (
            Path(__file__).parents[1]
            / "custom_components"
            / "helianthus"
            / "strings.json"
        ).read_text(encoding="utf-8")
    )
    steps = strings["options"]["step"]
    assert "candidate" in steps["eebus_connection_completed"]["description"].lower()
    assert steps["eebus_pairing"]["menu_options"]["eebus_action"]
    assert "connection_completed" not in strings["options"]["error"]


def test_options_controller_uses_entry_shared_terminal_broker() -> None:
    from custom_components.helianthus.eebus_pairing import EEBusActionTerminalBroker

    broker = EEBusActionTerminalBroker()
    client = object()
    entry = SimpleNamespace(entry_id="entry-one", options={})
    hass = SimpleNamespace(
        data={},
        _helianthus_eebus_operator_entries={
            "entry-one": SimpleNamespace(client=client)
        },
    )
    attach_runtime(entry, {"eebus_admin_action_broker": broker})
    flow = HelianthusOptionsFlow(entry)
    flow.hass = hass
    controller = flow._pairing_controller()
    assert controller._client is client
    assert controller._action_broker is broker


@pytest.mark.parametrize("family", ["pv", "storage", "evse"])
@pytest.mark.parametrize("credentials", ["omitted", "blank", "configured", "cert_only", "key_only"])
def test_options_flow_accepts_optional_client_pair(family, credentials) -> None:
    prefix = f"{family}_m2m_"
    submitted = {
        prefix + "enabled": True,
        prefix + "endpoint": "https://gateway.example.test/graphql/m2m/v1",
        prefix + "asset_ref": "asset:synthetic-a",
        prefix + "ca_cert_file": "/config/pki/server-ca.pem",
    }
    if credentials in {"blank", "configured", "cert_only"}:
        submitted[prefix + "client_cert_file"] = (
            "" if credentials == "blank" else "/config/pki/client.pem"
        )
    if credentials in {"blank", "configured", "key_only"}:
        submitted[prefix + "client_key_file"] = (
            "" if credentials == "blank" else "/config/pki/client.key"
        )
    result = asyncio.run(
        HelianthusOptionsFlow(SimpleNamespace(options={})).async_step_settings(submitted)
    )
    if credentials in {"cert_only", "key_only"}:
        assert result["type"] == "form"
        assert result["errors"]["base"] == (
            "pv_m2m_invalid" if family == "pv" else "semantic_m2m_invalid"
        )
    else:
        assert result["type"] == "create_entry"
        assert result["data"] == submitted


def test_strings_label_client_credentials_optional_for_all_consumers() -> None:
    strings = json.loads(
        (Path(__file__).parents[1] / "custom_components/helianthus/strings.json").read_text()
    )
    labels = strings["options"]["step"]["settings"]["data"]
    for family in ("pv", "storage", "evse"):
        for field in ("client_cert_file", "client_key_file"):
            assert "optional" in labels[f"{family}_m2m_{field}"]


@pytest.mark.parametrize("finish", [False, True], ids=["settings", "eebus-finish"])
def test_saving_the_options_keeps_the_descriptors_of_every_consumer(finish) -> None:
    descriptors = {
        f"{family}_m2m_descriptors": {"schema_version": 1, "descriptors": [{"unique_id": f"synthetic-{family}"}]}
        for family in ("pv", "storage", "evse")
    }
    flow = HelianthusOptionsFlow(SimpleNamespace(options=dict(descriptors)))
    result = asyncio.run(flow.async_step_eebus_finish() if finish else flow.async_step_settings({"scan_interval": 41}))
    assert result["type"] == "create_entry"
    assert descriptors.items() <= result["data"].items()
