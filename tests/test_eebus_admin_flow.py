"""RED contract tests: eeBUS AdminV1 must not alter HA authentication flows."""

import asyncio
import copy
import importlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from runtime_fixtures import attach_runtime
from test_eebus_driver_namespace import PIN, SKI, Gateway, answer_with, client_for, recorded


def test_eebus_admin_has_no_config_or_reauth_password_field_or_source() -> None:
    component = Path(__file__).parents[1] / "custom_components" / "helianthus"
    sources = {path.name: path.read_text() for path in (component / "config_flow.py", component / "const.py", component / "strings.json")}
    merged = "\n".join(sources.values()).lower()
    assert "eebus_admin_credential" not in merged
    assert "eebus admin credential" not in merged
    assert "eebus" not in sources["strings.json"].lower() or "reauth" not in sources["strings.json"].lower()


def test_generic_graphql_config_and_ha_auth_contract_remain_present() -> None:
    component = Path(__file__).parents[1] / "custom_components" / "helianthus"
    config = (component / "config_flow.py").read_text()
    entry_setup = (component / "entry_setup.py").read_text()
    entry_connection = (component / "entry_connection.py").read_text()
    assert "_async_validate_connection" in config
    assert "verify_gateway_identity" in config
    assert "GraphQLClient" in entry_connection
    assert "async_start_reauth" not in entry_setup
    assert "async_start_reauth" not in entry_connection


def test_legacy_eebus_secret_is_removed_idempotently_without_replacing_entry_state() -> None:
    component = importlib.import_module("custom_components.helianthus.entry_ownership")
    secret = "legacy-eeBUS-secret-must-not-render"

    class Entry:
        entry_id = "entry-one"
        data = {
            "host": "gateway.example.test",
            "port": 8443,
            "path": "/graphql",
            "transport": "https",
            "version": "v1",
            "instance_guid": "guid-one",
            "host_aliases": ["gateway-alt.example.test"],
            "eebus_admin_credential": secret,
        }
        options = {"scan_interval": 30}

    class Entries:
        def __init__(self) -> None:
            self.updates: list[dict] = []

        def async_update_entry(self, _entry: Entry, *, data: dict) -> None:
            self.updates.append(data)
            Entry.data = data

    class Hass:
        def __init__(self) -> None:
            self.config_entries = Entries()

    hass = Hass()
    entry = Entry()
    assert asyncio.run(component.async_sanitize_legacy_eebus_admin_entry(hass, entry)) is True
    assert hass.config_entries.updates == [{
        "host": "gateway.example.test", "port": 8443, "path": "/graphql", "transport": "https",
        "version": "v1", "instance_guid": "guid-one", "host_aliases": ["gateway-alt.example.test"],
    }]
    assert entry.options == {"scan_interval": 30}
    assert secret not in repr(hass.config_entries.updates)
    assert asyncio.run(component.async_sanitize_legacy_eebus_admin_entry(hass, entry)) is False
    assert len(hass.config_entries.updates) == 1


class _SyntheticDriver:
    """The driver's operator methods over one synthetic peer, each bound to the current revision."""

    def __init__(self) -> None:
        self.revision = 1
        self.window = "closed"
        self.candidate = False
        self.trusted = ["b" * 40]  # trusted before the gateway update
        self.action: dict[str, Any] | None = None

    def __call__(self, local: str, sent: dict[str, Any]) -> tuple[Any, str | None]:
        if local in {"status", "partners"}:
            data = self._status() if local == "status" else {"partners": self._rows(sent["view"])}
            return {
                "contract": "helianthus.eebus.operator-admin.v1", "request_id": "request",
                "state_revision": self.revision, "data": data, "error": None,
            }, None
        if sent["expected_state_revision"] != self.revision:
            return {"code": "state_conflict"}, "state_conflict"
        extra = getattr(self, "_" + local)(sent)
        self.revision += 1
        return {"state_revision": self.revision, "outcome": "accepted", **extra}, None

    def _status(self) -> dict[str, Any]:
        action, self.action = self.action, None
        return {
            "readiness": {"process_readiness": "READY", "eebus_readiness": "READY"},
            "status": "ready", "pairing_window": self.window, "register": "advertised",
            "listener": "listening", "discovery": "browsing", "trusted_count": len(self.trusted),
            "connected_count": 0, "discovered_count": 1 if self.window == "open" else 0,
            "candidate_count": int(self.candidate), **({"active_action": action} if action else {}),
        }

    def _rows(self, view: str) -> list[dict[str, Any]]:
        absent = {"last_seen": "2030-01-02T03:04:05Z", "candidate_expires_at": "0001-01-01T00:00:00Z"}
        if view == "trusted":
            return [{"partner_id": "partner-" + ski, "view": view, "remote_ski": ski,
                     "trust_state": "durably_trusted", **absent} for ski in self.trusted]
        if view == "discovered":
            return [{"observation_id": "observation", "view": view, "remote_ski": SKI,
                     "observation_revision": 3, **absent}]
        return [{"view": view, "remote_ski": SKI, "candidate_state": "tls_bound",
                 "candidate_expires_at": "2030-01-02T03:05:05Z"}] if self.candidate else []

    def _open_pairing_window(self, sent: dict[str, Any]) -> dict[str, Any]:
        assert sent["duration_ns"] == 120 * 10**9
        self.window = "open"
        return {}

    def _select(self, sent: dict[str, Any]) -> dict[str, Any]:
        assert (sent["observation_id"], sent["ski"]) == ("observation", SKI)
        return {"selection_id": "selection"}

    def _connect_with_pin(self, sent: dict[str, Any]) -> dict[str, Any]:
        assert (sent["selection_id"], sent["pin"]) == ("selection", PIN)
        self.candidate = True
        self.action = {"action_id": "c" * 64, "kind": "connect", "state": "terminal",
                       "outcome": "connection_completed", "retryable": False, "expiry": "2030-01-02T03:05:05Z"}
        return {"action_id": "c" * 64}

    def _confirm(self, sent: dict[str, Any]) -> dict[str, Any]:
        self.candidate = False
        self.trusted.append(sent["ski"])
        return {}

    def _untrust(self, sent: dict[str, Any]) -> dict[str, Any]:
        self.trusted.remove(sent["partner_id"].removeprefix("partner-"))
        return {}


def _options_flow(gateway: Gateway, monkeypatch: pytest.MonkeyPatch) -> Any:
    from test_pv_m2m_options import HelianthusOptionsFlow

    from custom_components.helianthus import eebus_admin_services, options_flow
    from custom_components.helianthus.eebus_pairing import EEBusActionTerminalBroker

    monkeypatch.setattr(options_flow.vol, "In", lambda choices: choices, raising=False)
    hass = SimpleNamespace(services=SimpleNamespace(async_register=lambda *_args, **_kwargs: None))
    eebus_admin_services.register_eebus_admin_services(hass, entry_id="entry-1", client=client_for(gateway))
    entry = SimpleNamespace(entry_id="entry-1", options={})
    attach_runtime(entry, {"eebus_admin_action_broker": EEBusActionTerminalBroker()})
    flow = HelianthusOptionsFlow(entry)
    flow.hass = hass
    return flow


def test_recorded_connect_that_completed_opens_the_completion_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recording's outcome ``connected`` is a stand-in; the runtime sends ``connection_completed``."""
    rows = {
        "status": recorded("status"),
        "partners": recorded("partners discovered"),
        "select": recorded("select"),
        "connect_with_pin": recorded("connect_with_pin"),
    }
    rows["status"] = copy.deepcopy(rows["status"])
    rows["status"]["reply"]["data"]["active_action"]["outcome"] = "connection_completed"
    gateway = Gateway(lambda local, sent: answer_with(rows[local])(local, sent))
    flow = _options_flow(gateway, monkeypatch)
    observation = rows["select"]["input"]["observation_id"]

    async def scenario() -> dict[str, Any]:
        await flow.async_step_eebus_discovered()
        await flow.async_step_eebus_discovered({"observation_id": observation})
        await flow.async_step_eebus_compare_observation({"expected_ski": SKI})
        return await flow.async_step_eebus_connect({"pin": PIN})

    completed = asyncio.run(scenario())
    assert (completed["step_id"], completed["errors"]) == ("eebus_connection_completed", {})
    assert [key for key, _ in gateway.sent] == [
        rows[name]["member"] for name in ("partners", "select", "connect_with_pin", "status")]


def test_options_flow_pairs_and_untrusts_a_synthetic_peer_through_the_driver_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _SyntheticDriver()
    gateway = Gateway(driver)
    flow = _options_flow(gateway, monkeypatch)

    async def scenario() -> None:
        menu = await flow.async_step_eebus_pairing()
        assert menu["description_placeholders"]["trusted_count"] == "1"
        listed = await flow.async_step_eebus_trusted()
        assert listed["data_schema"] == {"partner_id": {"partner-" + "b" * 40: "b" * 40}}

        opened = await flow.async_step_eebus_open_window({"duration_seconds": 120})
        assert "eebus_close_window" in opened["menu_options"]
        await flow.async_step_eebus_discovered()
        compare = await flow.async_step_eebus_discovered({"observation_id": "observation"})
        assert compare["step_id"] == "eebus_compare_observation"
        connect = await flow.async_step_eebus_compare_observation({"expected_ski": SKI})
        assert connect["step_id"] == "eebus_connect"
        completed = await flow.async_step_eebus_connect({"pin": PIN})
        assert completed["step_id"] == "eebus_connection_completed"
        candidate = await flow.async_step_eebus_connection_completed({})
        assert candidate["description_placeholders"] == {"remote_ski": SKI}
        confirmed = await flow.async_step_eebus_confirm_candidate({"expected_ski": SKI})
        assert confirmed["step_id"] == "eebus_pairing"
        assert driver.trusted == ["b" * 40, SKI]

        await flow.async_step_eebus_trusted()
        await flow.async_step_eebus_trusted({"partner_id": "partner-" + SKI})
        untrusted = await flow.async_step_eebus_untrust({"confirm": True})
        assert untrusted["step_id"] == "eebus_pairing"

    asyncio.run(scenario())
    assert driver.trusted == ["b" * 40]
    mutations = [local for local, _ in gateway.calls if local not in {"status", "partners"}]
    assert mutations == ["open_pairing_window", "select", "connect_with_pin", "confirm", "untrust"]
    assert PIN not in repr(vars(flow))
