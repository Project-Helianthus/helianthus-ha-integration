"""GraphQL subscription client."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urlparse, urlunparse

import aiohttp

from .coordinator_ebusreg import decode_native, ebus_member_keys, view_root_value
from .graphql import GraphQLClient

_LOGGER = logging.getLogger(__name__)

SUBSCRIPTION = """
subscription EbusUpdates($key: member_key_input!) {
  ebusreg_subscribe(key: $key) {
    native
  }
}
"""

_ENERGY_CHANNEL = {
    "dhw": dict.fromkeys(("today", "yearly")),
    "climate": dict.fromkeys(("today", "yearly")),
}

# Per subscription: the driver's stream, the view root that its events repeat, and
# the fields that the integration takes from an event.
SUBSCRIPTIONS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "zones": ("zone_update", "zones", {
        "id": None,
        "name": None,
        "state": dict.fromkeys((
            "zone_room_temperature",
            "zone_room_humidity",
            "hvac_action",
            "zone_special_function_mode",
            "heating_demand_pct",
            "zone_valve_position",
        )),
        "config": dict.fromkeys((
            "operating_mode",
            "preset",
            "target_temp_c",
            "allowed_modes",
            "circuit_type",
            "associated_circuit",
            "room_temperature_zone_mapping",
        )),
    }),
    "dhw": ("dhw_update", "dhw", {
        "state": dict.fromkeys((
            "dhw_temperature",
            "dhw_special_function_mode",
            "heating_demand_pct",
        )),
        "config": dict.fromkeys((
            "dhw_operating_mode",
            "preset",
            "dhw_temperature_setpoint",
        )),
    }),
    "energy": ("energy_update", "energy_totals", {
        "gas": _ENERGY_CHANNEL,
        "electric": _ENERGY_CHANNEL,
        "solar": _ENERGY_CHANNEL,
    }),
    "boiler": ("boiler_status_update", "boiler_status", {
        "state": dict.fromkeys((
            "flow_temperature",
            "return_temperature_c",
            "central_heating_pump_active",
        )),
        "diagnostics": {"heating_status_raw": None},
    }),
    "radio_devices": ("radio_devices_update", "radio_devices", dict.fromkeys((
        "group",
        "instance",
        "slot_mode",
        "device_connected",
        "device_class_address",
        "device_model",
        "firmware_version",
        "hardware_identifier",
        "remote_control_address",
        "device_paired",
        "reception_strength",
        "zone_assignment",
        "room_temperature_c",
        "room_humidity_pct",
    ))),
}


def _selected_fields(value: Any, fields: dict[str, Any] | None) -> Any:
    if fields is None:
        return value
    if isinstance(value, list):
        return [_selected_fields(item, fields) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        name: _selected_fields(value[name], nested)
        for name, nested in fields.items()
        if name in value
    }


def _stream_update(subscription: object, data: dict[str, Any]) -> dict[str, Any]:
    """Return one stream event as the update that the consumers below read."""
    if subscription not in SUBSCRIPTIONS or not isinstance(data.get("ebusreg_subscribe"), dict):
        return {}
    stream, root, fields = SUBSCRIPTIONS[subscription]
    try:
        event = decode_native(data["ebusreg_subscribe"].get("native"))
    except ValueError:
        return {}
    return {stream: view_root_value(root, _selected_fields(event, fields))}


def _to_ws_url(url: str) -> str:
    parsed = urlparse(url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    path = parsed.path or ""
    if not path.endswith("/subscriptions"):
        path = path.rstrip("/") + "/subscriptions"
    return urlunparse(parsed._replace(scheme=scheme, path=path))


def _merge_dicts(current: dict[str, Any] | None, update: dict[str, Any] | None) -> dict[str, Any]:
    merged: dict[str, Any] = dict(current or {})
    if not isinstance(update, dict):
        return merged

    for key, value in update.items():
        existing = merged.get(key)
        if value is None and key in merged:
            continue
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _merge_dicts(existing, value)
            continue
        merged[key] = value
    return merged


def _merge_zone_update(
    current_zones: list[Any],
    zone_update: dict[str, Any],
) -> list[Any]:
    zone_id = zone_update.get("id")
    if zone_id is None:
        return list(current_zones)

    merged_zones: list[Any] = []
    merged_existing = False
    for zone in current_zones:
        if not isinstance(zone, dict):
            merged_zones.append(zone)
            continue
        if zone.get("id") != zone_id:
            merged_zones.append(zone)
            continue
        merged_zones.append(_merge_dicts(zone, zone_update))
        merged_existing = True

    if not merged_existing:
        merged_zones.append(zone_update)

    return merged_zones


async def start_subscriptions(
    session: aiohttp.ClientSession,
    url: str,
    semantic_coordinator,
    energy_coordinator,
    boiler_coordinator,
    radio_coordinator,
) -> asyncio.Task:
    ws_url = _to_ws_url(url)
    return asyncio.create_task(
        _subscription_loop(
            session,
            GraphQLClient(session=session, url=url),
            ws_url,
            semantic_coordinator,
            energy_coordinator,
            boiler_coordinator,
            radio_coordinator,
        )
    )


async def _subscription_loop(
    session: aiohttp.ClientSession,
    client: GraphQLClient,
    ws_url: str,
    semantic_coordinator,
    energy_coordinator,
    boiler_coordinator,
    radio_coordinator,
) -> None:
    try:
        keys = await ebus_member_keys(client, "stream")
        async with session.ws_connect(ws_url, protocols=["graphql-transport-ws"]) as ws:
            await ws.send_json({"type": "connection_init"})
            await _wait_for_ack(ws)

            subscriptions = ["zones", "dhw", "energy"]
            if boiler_coordinator is not None:
                subscriptions.append("boiler")
            if radio_coordinator is not None:
                subscriptions.append("radio_devices")

            for name in subscriptions:
                key = keys.get(SUBSCRIPTIONS[name][0])
                if key is None:
                    _LOGGER.warning("Helianthus gateway serves no eBUS stream for %s", name)
                    continue
                payload = {"query": SUBSCRIPTION, "variables": {"key": key}}
                await ws.send_json({"id": name, "type": "subscribe", "payload": payload})

            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await _handle_message(
                        msg.json(),
                        semantic_coordinator,
                        energy_coordinator,
                        boiler_coordinator,
                        radio_coordinator,
                    )
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                    break
    except Exception as exc:  # pragma: no cover - defensive
        _LOGGER.warning("GraphQL subscription loop failed: %s", exc)


async def _wait_for_ack(ws: aiohttp.ClientWebSocketResponse) -> None:
    while True:
        msg = await ws.receive()
        if msg.type != aiohttp.WSMsgType.TEXT:
            continue
        payload = msg.json()
        if payload.get("type") == "connection_ack":
            return


async def _handle_message(
    message: dict[str, Any],
    semantic_coordinator,
    energy_coordinator,
    boiler_coordinator,
    radio_coordinator,
) -> None:
    if message.get("type") == "error":
        _LOGGER.debug("GraphQL subscription error frame: %s", message)
        return
    if message.get("type") != "next":
        return
    payload = message.get("payload")
    if not isinstance(payload, dict):
        return
    data = payload.get("data")
    if not isinstance(data, dict):
        return
    data = _stream_update(message.get("id"), data)

    if "zone_update" in data:
        zone = data.get("zone_update")
        if not isinstance(zone, dict):
            zone = {}
        if semantic_coordinator and isinstance(semantic_coordinator.data, dict):
            current = semantic_coordinator.data
            zones = current.get("zones", [])
            if isinstance(zones, list):
                merged_zones = _merge_zone_update(zones, zone)
                if hasattr(semantic_coordinator, "apply_zone_subscription"):
                    semantic_coordinator.apply_zone_subscription(
                        merged_zones, zone.get("id")
                    )
                else:
                    semantic_coordinator.async_set_updated_data(
                        {"zones": merged_zones, "dhw": current.get("dhw")}
                    )

    if "dhw_update" in data:
        dhw = data.get("dhw_update")
        if semantic_coordinator and isinstance(semantic_coordinator.data, dict) and (
            dhw is None or isinstance(dhw, dict)
        ):
            current = semantic_coordinator.data
            zones = current.get("zones", [])
            current_dhw = current.get("dhw")
            merged_dhw = (
                _merge_dicts(current_dhw, dhw)
                if isinstance(current_dhw, dict) and isinstance(dhw, dict)
                else dhw if dhw is None or isinstance(dhw, dict)
                else current_dhw
            )
            if hasattr(semantic_coordinator, "apply_dhw_subscription"):
                semantic_coordinator.apply_dhw_subscription(merged_dhw)
            else:
                semantic_coordinator.async_set_updated_data(
                    {
                        "zones": zones if isinstance(zones, list) else [],
                        "dhw": merged_dhw,
                    }
                )

    if "energy_update" in data and energy_coordinator:
        energy = data.get("energy_update")
        if isinstance(energy, dict):
            energy_coordinator.async_set_updated_data({"energy_totals": energy})

    if "boiler_status_update" in data and boiler_coordinator:
        boiler = data.get("boiler_status_update")
        if isinstance(boiler, dict):
            current = boiler_coordinator.data if isinstance(boiler_coordinator.data, dict) else {}
            boiler_coordinator.async_set_updated_data(_merge_dicts(current, {"boiler_status": boiler}))

    if "radio_devices_update" in data and radio_coordinator:
        radio_devices = data.get("radio_devices_update")
        if hasattr(radio_coordinator, "apply_radio_update"):
            radio_coordinator.apply_radio_update(radio_devices)
        elif isinstance(radio_devices, list):
            radio_coordinator.async_set_updated_data(
                {"radio_devices": radio_devices, "radio_zone_candidates": {}}
            )
